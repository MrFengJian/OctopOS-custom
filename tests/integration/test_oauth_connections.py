"""Checks for the ported OAuth 2.1 additions: loopback redirects, connection
revocation, admin client management, and rate limiting."""

from __future__ import annotations

import base64
import hashlib
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

ISSUER = "http://testserver"
SCOPE = "miniapp.read miniapp.write"
LOOPBACK_REDIRECT = "http://127.0.0.1:53124/oauth/callback"


def _pkce() -> tuple[str, str]:
    verifier = "v" * 40 + "abcDEF123-_~" * 2
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


async def _register(
    client: httpx.AsyncClient,
    *,
    name: str = "WorkBuddy Connector",
    redirect_uri: str = "https://connector.workbuddy.cn/oauth/callback",
) -> dict[str, Any]:
    response = await client.post(
        "/oauth/register",
        json={
            "client_name": name,
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": SCOPE,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _authorize(
    client: httpx.AsyncClient,
    auth: dict[str, str],
    *,
    client_id: str,
    challenge: str,
    redirect_uri: str,
) -> httpx.Response:
    return await client.post(
        "/api/oauth/authorize",
        headers=auth,
        json={
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": SCOPE,
            "state": "state-123",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "decision": "allow",
        },
    )


async def _token(client: httpx.AsyncClient, data: dict[str, str]) -> httpx.Response:
    return await client.post(
        "/oauth/token",
        data=data,
        headers={"content-type": "application/x-www-form-urlencoded"},
    )


@pytest.mark.asyncio
async def test_loopback_redirect_may_change_port(
    env: tuple[httpx.AsyncClient, Any, dict[str, str]],
) -> None:
    """RFC 8252 §7.3: a native client may redirect to a different local port."""
    client, _server, auth = env
    registered = await _register(client, redirect_uri=LOOPBACK_REDIRECT)
    client_id = registered["client_id"]
    verifier, challenge = _pkce()

    # The port differs from the registered one, on the same host and path.
    other_port_redirect = "http://127.0.0.1:41235/oauth/callback"
    approved = await _authorize(
        client,
        auth,
        client_id=client_id,
        challenge=challenge,
        redirect_uri=other_port_redirect,
    )
    assert approved.status_code == 200, approved.text

    parsed = urlparse(approved.json()["redirect_to"])
    assert parsed.netloc == "127.0.0.1:41235"
    code = parse_qs(parsed.query)["code"][0]

    token = await _token(
        client,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": other_port_redirect,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    assert token.status_code == 200, token.text
    assert token.json()["access_token"]


@pytest.mark.asyncio
async def test_non_loopback_redirect_must_match_exactly(
    env: tuple[httpx.AsyncClient, Any, dict[str, str]],
) -> None:
    client, _server, auth = env
    registered = await _register(client)
    client_id = registered["client_id"]
    _verifier, challenge = _pkce()

    approved = await _authorize(
        client,
        auth,
        client_id=client_id,
        challenge=challenge,
        redirect_uri="https://connector.workbuddy.cn:8443/oauth/callback",
    )
    assert approved.status_code == 400
    assert approved.json()["error"] == "invalid_request"


@pytest.mark.asyncio
async def test_user_can_list_and_revoke_own_connections(
    env: tuple[httpx.AsyncClient, Any, dict[str, str]],
) -> None:
    client, _server, auth = env
    registered = await _register(client)
    client_id = registered["client_id"]
    verifier, challenge = _pkce()
    redirect_uri = "https://connector.workbuddy.cn/oauth/callback"

    approved = await _authorize(
        client, auth, client_id=client_id, challenge=challenge, redirect_uri=redirect_uri
    )
    code = parse_qs(urlparse(approved.json()["redirect_to"]).query)["code"][0]
    token = await _token(
        client,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    assert token.status_code == 200, token.text

    connections = await client.get("/api/oauth/connections", headers=auth)
    assert connections.status_code == 200, connections.text
    items = connections.json()
    assert len(items) == 1
    assert items[0]["client_id"] == client_id
    family_id = items[0]["family_id"]

    revoked = await client.post(f"/api/oauth/connections/{family_id}/revoke", headers=auth)
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["revoked"] >= 1

    after = await client.get("/api/oauth/connections", headers=auth)
    assert after.json() == []


@pytest.mark.asyncio
async def test_admin_can_list_clients_and_revoke_a_client(
    env: tuple[httpx.AsyncClient, Any, dict[str, str]],
) -> None:
    client, _server, auth = env
    registered = await _register(client)
    client_id = registered["client_id"]

    listed = await client.get("/api/admin/oauth/clients", headers=auth)
    assert listed.status_code == 200, listed.text
    clients = listed.json()
    assert any(item["client_id"] == client_id for item in clients)

    connections = await client.get("/api/admin/oauth/connections", headers=auth)
    assert connections.status_code == 200, connections.text

    disabled = await client.post(f"/api/admin/oauth/clients/{client_id}/disable", headers=auth)
    assert disabled.status_code == 200, disabled.text

    after = await client.get("/api/admin/oauth/clients", headers=auth)
    entry = next(item for item in after.json() if item["client_id"] == client_id)
    assert entry["disabled_at"] is not None

    enabled = await client.post(f"/api/admin/oauth/clients/{client_id}/enable", headers=auth)
    assert enabled.status_code == 200, enabled.text

    revoked = await client.post(f"/api/admin/oauth/clients/{client_id}/revoke", headers=auth)
    assert revoked.status_code == 200, revoked.text


@pytest.mark.asyncio
async def test_authorization_code_only_client_gets_a_usable_access_token(
    env: tuple[httpx.AsyncClient, Any, dict[str, str]],
) -> None:
    """A client without the refresh_token grant still gets a working access token."""
    client, _server, auth = env
    redirect_uri = "https://connector.workbuddy.cn/oauth/callback"
    registered = await client.post(
        "/oauth/register",
        json={
            "client_name": "WorkBuddy Connector",
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": SCOPE,
        },
    )
    assert registered.status_code == 201, registered.text
    client_id = registered.json()["client_id"]

    verifier, challenge = _pkce()
    approved = await _authorize(
        client, auth, client_id=client_id, challenge=challenge, redirect_uri=redirect_uri
    )
    code = parse_qs(urlparse(approved.json()["redirect_to"]).query)["code"][0]
    token = await _token(
        client,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    assert token.status_code == 200, token.text
    payload = token.json()
    assert "refresh_token" not in payload

    listed = await client.post(
        "/api/mcp/miniapps",
        headers={"authorization": f"Bearer {payload['access_token']}"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert listed.status_code == 200, listed.text
    assert listed.json()["result"]["tools"]


@pytest.mark.asyncio
async def test_registration_is_rate_limited(
    env: tuple[httpx.AsyncClient, Any, dict[str, str]],
) -> None:
    client, _server, _auth = env
    statuses = []
    for _ in range(25):
        response = await client.post(
            "/oauth/register",
            json={
                "client_name": "WorkBuddy Connector",
                "redirect_uris": ["https://connector.workbuddy.cn/oauth/callback"],
                "token_endpoint_auth_method": "none",
            },
        )
        statuses.append(response.status_code)
        if response.status_code == 429:
            assert response.headers.get("Retry-After")
            break
    assert 429 in statuses, statuses
