"""End-to-end checks for the built-in OAuth 2.1 authorization server."""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

ISSUER = "http://testserver"
REDIRECT_URI = "https://connector.workbuddy.cn/oauth/callback"
SCOPE = "miniapp.read miniapp.write"


def _pkce() -> tuple[str, str]:
    verifier = "v" * 40 + "abcDEF123-_~" * 2
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


async def _register(
    client: httpx.AsyncClient,
    *,
    name: str = "WorkBuddy Connector",
    redirect_uri: str = REDIRECT_URI,
    auth_method: str = "none",
) -> dict[str, Any]:
    response = await client.post(
        "/oauth/register",
        json={
            "client_name": name,
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": auth_method,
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
    redirect_uri: str = REDIRECT_URI,
    scope: str = SCOPE,
    decision: str = "allow",
) -> httpx.Response:
    return await client.post(
        "/api/oauth/authorize",
        headers=auth,
        json={
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": scope,
            "state": "state-123",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "decision": decision,
        },
    )


async def _token(client: httpx.AsyncClient, data: dict[str, str]) -> httpx.Response:
    return await client.post(
        "/oauth/token",
        data=data,
        headers={"content-type": "application/x-www-form-urlencoded"},
    )


def _code_from_redirect(redirect_to: str) -> str:
    parsed = urlparse(redirect_to)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == REDIRECT_URI
    query = parse_qs(parsed.query)
    assert query["state"] == ["state-123"]
    assert query["iss"] == [ISSUER]
    return query["code"][0]


@pytest.mark.asyncio
async def test_metadata_and_registration_whitelist(
    env: tuple[httpx.AsyncClient, Any, dict[str, str]],
) -> None:
    client, _server, _auth = env

    resource = await client.get("/.well-known/oauth-protected-resource")
    assert resource.status_code == 200
    body = resource.json()
    assert body["resource"] == f"{ISSUER}/api/mcp/miniapps"
    assert body["authorization_servers"] == [ISSUER]
    assert set(body["scopes_supported"]) == {"miniapp.read", "miniapp.write"}

    path_resource = await client.get("/.well-known/oauth-protected-resource/api/mcp/miniapps")
    assert path_resource.status_code == 200
    assert path_resource.json()["resource"] == f"{ISSUER}/api/mcp/miniapps"

    server_meta = await client.get("/.well-known/oauth-authorization-server")
    assert server_meta.status_code == 200
    meta = server_meta.json()
    assert meta["issuer"] == ISSUER
    assert meta["authorization_endpoint"] == f"{ISSUER}/oauth/authorize"
    assert meta["token_endpoint"] == f"{ISSUER}/oauth/token"
    assert meta["registration_endpoint"] == f"{ISSUER}/oauth/register"
    assert meta["code_challenge_methods_supported"] == ["S256"]

    registered = await _register(client)
    assert registered["client_id"].startswith("oac_")
    assert "client_secret" not in registered
    assert registered["token_endpoint_auth_method"] == "none"

    confidential = await _register(client, auth_method="client_secret_post")
    assert confidential["client_secret"]
    assert confidential["token_endpoint_auth_method"] == "client_secret_post"

    bad_name = await client.post(
        "/oauth/register",
        json={
            "client_name": "Not A Partner",
            "redirect_uris": [REDIRECT_URI],
            "token_endpoint_auth_method": "none",
        },
    )
    assert bad_name.status_code == 400
    assert bad_name.json()["error"] == "invalid_client_metadata"

    bad_host = await client.post(
        "/oauth/register",
        json={
            "client_name": "WorkBuddy Connector",
            "redirect_uris": ["https://evil.example.com/cb"],
            "token_endpoint_auth_method": "none",
        },
    )
    assert bad_host.status_code == 400
    assert bad_host.json()["error"] == "invalid_redirect_uri"

    nested = await _register(client, redirect_uri="https://a.b.workbuddy.cn/oauth/callback")
    assert nested["redirect_uris"] == ["https://a.b.workbuddy.cn/oauth/callback"]


@pytest.mark.asyncio
async def test_authorization_code_flow_and_token_boundary(
    env: tuple[httpx.AsyncClient, Any, dict[str, str]],
) -> None:
    client, _server, auth = env
    registered = await _register(client)
    client_id = registered["client_id"]
    verifier, challenge = _pkce()

    page = await client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "scope": SCOPE,
            "state": "state-123",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
    )
    assert page.status_code == 200
    assert "WorkBuddy Connector" in page.text

    # PKCE is mandatory: missing challenge is rejected before any login.
    no_pkce = await client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
        },
    )
    assert no_pkce.status_code == 400

    approved = await _authorize(client, auth, client_id=client_id, challenge=challenge)
    assert approved.status_code == 200, approved.text
    code = _code_from_redirect(approved.json()["redirect_to"])

    # Wrong verifier must not burn the code.
    bad_verifier = await _token(
        client,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "client_id": client_id,
            "code_verifier": verifier + "x",
        },
    )
    assert bad_verifier.status_code == 400
    assert bad_verifier.json()["error"] == "invalid_grant"

    issued = await _token(
        client,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    assert issued.status_code == 200, issued.text
    tokens = issued.json()
    assert tokens["token_type"] == "Bearer"
    assert tokens["scope"] == SCOPE
    assert tokens["expires_in"] == 3600
    access_token = tokens["access_token"]
    refresh_token = tokens["refresh_token"]
    assert refresh_token.startswith("ort_")

    # Authorization codes are single-use.
    reused = await _token(
        client,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    assert reused.status_code == 400

    # The OAuth access token cannot be used as a dashboard token.
    dashboard = await client.get("/api/apps", headers={"Authorization": f"Bearer {access_token}"})
    assert dashboard.status_code in (401, 403)

    # Refresh rotates; replaying the old refresh token revokes the whole family.
    refreshed = await _token(
        client,
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        },
    )
    assert refreshed.status_code == 200, refreshed.text
    new_refresh = refreshed.json()["refresh_token"]
    assert new_refresh != refresh_token

    replay = await _token(
        client,
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        },
    )
    assert replay.status_code == 400
    after_replay = await _token(
        client,
        {
            "grant_type": "refresh_token",
            "refresh_token": new_refresh,
            "client_id": client_id,
        },
    )
    assert after_replay.status_code == 400


@pytest.mark.asyncio
async def test_deny_and_revoke(
    env: tuple[httpx.AsyncClient, Any, dict[str, str]],
) -> None:
    client, _server, auth = env
    client_id = (await _register(client))["client_id"]
    verifier, challenge = _pkce()

    denied = await _authorize(
        client, auth, client_id=client_id, challenge=challenge, decision="deny"
    )
    assert denied.status_code == 200
    query = parse_qs(urlparse(denied.json()["redirect_to"]).query)
    assert query["error"] == ["access_denied"]
    assert "code" not in query

    approved = await _authorize(client, auth, client_id=client_id, challenge=challenge)
    code = _code_from_redirect(approved.json()["redirect_to"])
    issued = await _token(
        client,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    tokens = issued.json()

    revoked = await client.post(
        "/oauth/revoke",
        data={"token": tokens["refresh_token"], "client_id": client_id},
    )
    assert revoked.status_code == 200

    after = await _token(
        client,
        {
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id": client_id,
        },
    )
    assert after.status_code == 400
    assert after.json()["error"] == "invalid_grant"


@pytest.mark.asyncio
async def test_oauth_token_is_rejected_after_password_change(
    env: tuple[httpx.AsyncClient, Any, dict[str, str]],
) -> None:
    from octop.infra.auth.tokens import decode_token

    client, server, auth = env
    client_id = (await _register(client))["client_id"]
    verifier, challenge = _pkce()
    approved = await _authorize(client, auth, client_id=client_id, challenge=challenge)
    code = _code_from_redirect(approved.json()["redirect_to"])
    issued = await _token(
        client,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    tokens = issued.json()

    assert server.services is not None
    secret = server.services.secret_repo.get("jwt")
    assert secret is not None
    payload = decode_token(secret, tokens["access_token"])
    assert payload["purpose"] == "oauth"
    assert payload["client_id"] == client_id
    assert payload["oauth_scope"] == SCOPE
    assert payload["resource"] == f"{ISSUER}/api/mcp/miniapps"

    changed = await client.post(
        "/api/auth/change-password",
        headers=auth,
        json={"old_password": "TestPass12", "new_password": "NewPass123"},
    )
    assert changed.status_code == 204

    # Password change bumps password_version: access token and refresh die.
    refused = await _token(
        client,
        {
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id": client_id,
        },
    )
    assert refused.status_code == 400
    assert refused.json()["error"] == "invalid_grant"

    # Sanity: the token payload is JSON-serialisable for debugging assertions.
    assert json.loads(json.dumps(payload))["jti"]
