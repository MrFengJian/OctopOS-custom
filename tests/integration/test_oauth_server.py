"""End-to-end checks for the built-in OAuth 2.1 authorization server."""

from __future__ import annotations

import base64
import hashlib
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from octop.infra.oauth import limits as oauth_limits
from tests.support.auth import TEST_PASSWORD, create_user, login, resolve_user_id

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


async def _issue_tokens(
    client: httpx.AsyncClient,
    auth: dict[str, str],
    *,
    scope: str = SCOPE,
) -> tuple[dict[str, Any], dict[str, Any]]:
    registered = await _register(client)
    client_id = registered["client_id"]
    verifier, challenge = _pkce()
    approved = await _authorize(
        client,
        auth,
        client_id=client_id,
        challenge=challenge,
        scope=scope,
    )
    assert approved.status_code == 200, approved.text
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
    assert issued.status_code == 200, issued.text
    return registered, issued.json()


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

    for bad_name in ("NotWorkBuddyEvil", "WorkBuddy Phishing", "CodeBuddyX", "Not A Partner"):
        response = await client.post(
            "/oauth/register",
            json={
                "client_name": bad_name,
                "redirect_uris": [REDIRECT_URI],
                "token_endpoint_auth_method": "none",
            },
        )
        assert response.status_code == 400, bad_name
        assert response.json()["error"] == "invalid_client_metadata"

    for bad_uri in (
        "http://connector.workbuddy.cn/oauth/callback",
        "ftp://127.0.0.1:8080/callback",
        "http://127.0.0.1:8080/callback#frag",
    ):
        response = await client.post(
            "/oauth/register",
            json={
                "client_name": "WorkBuddy Connector",
                "redirect_uris": [bad_uri],
                "token_endpoint_auth_method": "none",
            },
        )
        assert response.status_code == 400, bad_uri
        assert response.json()["error"] == "invalid_redirect_uri"

    for loopback_uri in (
        "http://127.0.0.1:8080/callback",
        "http://localhost:8080/callback",
        "http://[::1]:8080/callback",
    ):
        registered_loopback = await _register(client, redirect_uri=loopback_uri)
        assert registered_loopback["redirect_uris"] == [loopback_uri]

    nested = await _register(client, redirect_uri="https://a.b.workbuddy.cn/oauth/callback")
    assert nested["redirect_uris"] == ["https://a.b.workbuddy.cn/oauth/callback"]


@pytest.mark.asyncio
async def test_loopback_redirect_allows_variable_port(
    env: tuple[httpx.AsyncClient, Any, dict[str, str]],
) -> None:
    client, _server, auth = env
    registered_uri = "http://127.0.0.1:53682/oauth/callback"
    registered = await _register(client, redirect_uri=registered_uri)
    client_id = registered["client_id"]
    verifier, challenge = _pkce()

    wrong_host = await _authorize(
        client,
        auth,
        client_id=client_id,
        challenge=challenge,
        redirect_uri="http://localhost:53682/oauth/callback",
    )
    assert wrong_host.status_code == 400

    userinfo = await _authorize(
        client,
        auth,
        client_id=client_id,
        challenge=challenge,
        redirect_uri="http://evil@127.0.0.1:53682/oauth/callback",
    )
    assert userinfo.status_code == 400

    requested_uri = "http://127.0.0.1:61000/oauth/callback"
    approved = await _authorize(
        client,
        auth,
        client_id=client_id,
        challenge=challenge,
        redirect_uri=requested_uri,
    )
    assert approved.status_code == 200, approved.text
    redirect_to = approved.json()["redirect_to"]
    assert redirect_to.startswith(requested_uri + "?")
    code = parse_qs(urlparse(redirect_to).query)["code"][0]
    issued = await _token(
        client,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": requested_uri,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    assert issued.status_code == 200, issued.text
    assert issued.json()["access_token"]


@pytest.mark.asyncio
async def test_registration_is_rate_limited(
    env: tuple[httpx.AsyncClient, Any, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _server, _auth = env
    monkeypatch.setattr(oauth_limits, "REGISTER_LIMIT_PER_HOUR", 1)
    await _register(client)
    blocked = await client.post(
        "/oauth/register",
        json={
            "client_name": "WorkBuddy Connector",
            "redirect_uris": [REDIRECT_URI],
            "token_endpoint_auth_method": "none",
        },
    )
    assert blocked.status_code == 429
    assert blocked.json()["error"] == "rate_limited"
    assert int(blocked.headers["retry-after"]) >= 1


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

    wrong_resource = await client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "scope": SCOPE,
            "state": "state-123",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": "https://evil.example/api/mcp/miniapps",
        },
    )
    assert wrong_resource.status_code == 400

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

    # Non-ASCII verifiers must be rejected as invalid_grant, not crash with 500,
    # and must not consume the authorization code.
    bad_unicode = await _token(
        client,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "client_id": client_id,
            "code_verifier": "你" * 43,
        },
    )
    assert bad_unicode.status_code == 400
    assert bad_unicode.json()["error"] == "invalid_grant"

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
async def test_oauth_token_claims_and_boundary(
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
    assert payload["scope"] == "oauth"
    assert payload["client_id"] == client_id
    assert payload["oauth_scope"] == SCOPE
    assert payload["resource"] == f"{ISSUER}/api/mcp/miniapps"
    assert payload["family_id"]

    # OAuth access tokens are limited to the MCP resource path; the rest of
    # the API rejects them.
    blocked = await client.get(
        "/api/apps", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )
    assert blocked.status_code == 403


@pytest.mark.asyncio
async def test_authorize_page_security_headers_and_i18n(
    env: tuple[httpx.AsyncClient, Any, dict[str, str]],
) -> None:
    client, _server, _auth = env
    client_id = (await _register(client))["client_id"]
    _verifier, challenge = _pkce()
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPE,
        "state": "state-123",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    page = await client.get("/oauth/authorize", params=params, headers={"Accept-Language": "en"})
    assert page.status_code == 200
    csp = page.headers["content-security-policy"]
    assert "default-src 'none'" in csp
    assert "script-src 'nonce-" in csp
    assert "frame-ancestors 'none'" in csp
    assert "connect-src 'self'" in csp
    assert page.headers["x-frame-options"] == "DENY"
    assert page.headers["referrer-policy"] == "no-referrer"
    assert page.headers["cache-control"] == "no-store"
    assert "Authorize access to OctopOS" in page.text
    assert "connector.workbuddy.cn" in page.text
    assert 'type="password"' not in page.text
    assert "octop_oauth_return" in page.text
    assert "consent-session" in page.text

    zh_page = await client.get(
        "/oauth/authorize", params=params, headers={"Accept-Language": "zh-CN"}
    )
    assert "授权访问 OctopOS" in zh_page.text


@pytest.mark.asyncio
async def test_consent_token_is_scoped_and_can_approve(
    env: tuple[httpx.AsyncClient, Any, dict[str, str]],
) -> None:
    client, _server, auth = env
    client_id = (await _register(client))["client_id"]
    _verifier, challenge = _pkce()
    session = await client.post("/api/oauth/consent-session", headers=auth)
    assert session.status_code == 200, session.text
    body = session.json()
    assert body["expires_in"] == 300
    consent = {"Authorization": f"Bearer {body['consent_token']}"}

    blocked = await client.get("/api/auth/me", headers=consent)
    assert blocked.status_code == 403

    approved = await client.post(
        "/api/oauth/authorize",
        headers=consent,
        json={
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": SCOPE,
            "state": "state-123",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "decision": "allow",
        },
    )
    assert approved.status_code == 200, approved.text
    assert _code_from_redirect(approved.json()["redirect_to"]).startswith("oac_code_")


@pytest.mark.asyncio
async def test_authorization_code_only_client_gets_no_refresh_token(
    env: tuple[httpx.AsyncClient, Any, dict[str, str]],
) -> None:
    client, _server, auth = env
    registered = await client.post(
        "/oauth/register",
        json={
            "client_name": "WorkBuddy Connector",
            "redirect_uris": [REDIRECT_URI],
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": SCOPE,
        },
    )
    assert registered.status_code == 201, registered.text
    client_id = registered.json()["client_id"]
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
    assert issued.status_code == 200, issued.text
    assert "refresh_token" not in issued.json()

    refresh = await _token(
        client,
        {
            "grant_type": "refresh_token",
            "refresh_token": "ort_not-issued",
            "client_id": client_id,
        },
    )
    assert refresh.status_code == 400
    assert refresh.json()["error"] == "unauthorized_client"


@pytest.mark.asyncio
async def test_confidential_client_auth_method_is_enforced(
    env: tuple[httpx.AsyncClient, Any, dict[str, str]],
) -> None:
    client, _server, auth = env
    registered = await _register(client, auth_method="client_secret_post")
    client_id = registered["client_id"]
    secret = registered["client_secret"]
    verifier, challenge = _pkce()
    approved = await _authorize(client, auth, client_id=client_id, challenge=challenge)
    code = _code_from_redirect(approved.json()["redirect_to"])

    basic = "Basic " + base64.b64encode(f"{client_id}:{secret}".encode()).decode()
    wrong_method = await client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "client_id": client_id,
            "code_verifier": verifier,
        },
        headers={"authorization": basic},
    )
    assert wrong_method.status_code == 401
    assert wrong_method.json()["error"] == "invalid_client"

    # The rejected attempt must not consume the authorization code.
    issued = await _token(
        client,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "client_id": client_id,
            "client_secret": secret,
            "code_verifier": verifier,
        },
    )
    assert issued.status_code == 200, issued.text


@pytest.mark.asyncio
async def test_admin_can_list_and_revoke_oauth_connections_and_clients(
    env: tuple[httpx.AsyncClient, Any, dict[str, str]],
) -> None:
    client, _server, auth = env
    registered = await _register(client)
    client_id = registered["client_id"]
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

    clients = await client.get("/api/admin/oauth/clients", headers=auth)
    assert clients.status_code == 200, clients.text
    listed = next(item for item in clients.json() if item["client_id"] == client_id)
    assert listed["active_connections"] == 1
    assert listed["disabled_at"] is None

    connections = await client.get("/api/admin/oauth/connections", headers=auth)
    assert connections.status_code == 200, connections.text
    connection = next(item for item in connections.json() if item["client_id"] == client_id)
    assert connection["active"] is True
    family_id = connection["family_id"]

    revoked = await client.post(f"/api/admin/oauth/connections/{family_id}/revoke", headers=auth)
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["revoked"] >= 1

    refresh = await _token(
        client,
        {
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id": client_id,
        },
    )
    assert refresh.status_code == 400
    assert refresh.json()["error"] == "invalid_grant"

    disabled = await client.post(f"/api/admin/oauth/clients/{client_id}/disable", headers=auth)
    assert disabled.status_code == 200, disabled.text
    rejected = await _token(
        client,
        {
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id": client_id,
        },
    )
    assert rejected.status_code == 401
    assert rejected.json()["error"] == "invalid_client"

    enabled = await client.post(f"/api/admin/oauth/clients/{client_id}/enable", headers=auth)
    assert enabled.status_code == 200, enabled.text
    audit = await client.get("/api/admin/audit-log?action=oauth.admin.client.disable", headers=auth)
    assert audit.status_code == 200
    assert any(row["target"] == client_id for row in audit.json())


@pytest.mark.asyncio
async def test_user_can_list_and_revoke_only_their_own_oauth_connections(
    env: tuple[httpx.AsyncClient, Any, dict[str, str]],
) -> None:
    client, _server, admin_auth = env
    registered, tokens = await _issue_tokens(client, admin_auth)
    client_id = registered["client_id"]
    alice_auth = await create_user(client, admin_auth, username="alice")

    listed = await client.get("/api/oauth/connections", headers=admin_auth)
    assert listed.status_code == 200, listed.text
    connection = next(item for item in listed.json() if item["client_id"] == client_id)
    assert connection["client_name"] == "WorkBuddy Connector"
    assert connection["scope"] == SCOPE
    assert connection["created_at"] > 0
    assert connection["expires_at"] > connection["created_at"]
    family_id = connection["family_id"]

    alice_listed = await client.get("/api/oauth/connections", headers=alice_auth)
    assert alice_listed.status_code == 200
    assert all(item["family_id"] != family_id for item in alice_listed.json())

    foreign = await client.post(f"/api/oauth/connections/{family_id}/revoke", headers=alice_auth)
    assert foreign.status_code == 404
    still_listed = await client.get("/api/oauth/connections", headers=admin_auth)
    assert any(item["family_id"] == family_id for item in still_listed.json())

    revoked = await client.post(f"/api/oauth/connections/{family_id}/revoke", headers=admin_auth)
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["revoked"] >= 1

    after = await client.get("/api/oauth/connections", headers=admin_auth)
    assert all(item["family_id"] != family_id for item in after.json())
    refresh = await _token(
        client,
        {
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id": client_id,
        },
    )
    assert refresh.status_code == 400
    assert refresh.json()["error"] == "invalid_grant"
    mcp = await client.post(
        "/api/mcp/miniapps",
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert mcp.status_code == 401
    assert mcp.json() == {"error": "invalid_token"}

    audit = await client.get(
        "/api/admin/audit-log?action=oauth.user.connection.revoke", headers=admin_auth
    )
    assert audit.status_code == 200
    assert any(row["target"] == family_id for row in audit.json())


@pytest.mark.asyncio
async def test_password_change_revokes_oauth_families(
    env: tuple[httpx.AsyncClient, Any, dict[str, str]],
) -> None:
    client, _server, auth = env
    registered, tokens = await _issue_tokens(client, auth)
    changed = await client.post(
        "/api/auth/change-password",
        headers=auth,
        json={"old_password": TEST_PASSWORD, "new_password": "NewPass12"},
    )
    assert changed.status_code == 204, changed.text

    listed = await client.get("/api/oauth/connections", headers=auth)
    assert listed.status_code == 200
    assert listed.json() == []

    refresh = await _token(
        client,
        {
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id": registered["client_id"],
        },
    )
    assert refresh.status_code == 400
    assert refresh.json()["error"] == "invalid_grant"
    mcp = await client.post(
        "/api/mcp/miniapps",
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert mcp.status_code == 401
    assert mcp.json() == {"error": "invalid_token"}


@pytest.mark.asyncio
async def test_password_reset_and_disable_revoke_oauth_families(
    env: tuple[httpx.AsyncClient, Any, dict[str, str]],
) -> None:
    client, _server, admin_auth = env
    alice_auth = await create_user(client, admin_auth, username="alice")
    alice_id = await resolve_user_id(client, admin_auth, "alice")

    registered, tokens = await _issue_tokens(client, alice_auth)
    client_id = registered["client_id"]
    reset = await client.post(
        f"/api/users/{alice_id}/reset-password",
        headers=admin_auth,
        json={"new_password": "ResetPass12"},
    )
    assert reset.status_code == 204, reset.text

    refresh = await _token(
        client,
        {
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id": client_id,
        },
    )
    assert refresh.status_code == 400
    assert refresh.json()["error"] == "invalid_grant"
    mcp = await client.post(
        "/api/mcp/miniapps",
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert mcp.status_code == 401

    relogin = await login(client, username="alice", password="ResetPass12")
    alice_auth = {"Authorization": f"Bearer {relogin}"}
    registered2, tokens2 = await _issue_tokens(client, alice_auth)
    disabled = await client.patch(
        f"/api/users/{alice_id}", headers=admin_auth, json={"disabled": True}
    )
    assert disabled.status_code == 200, disabled.text
    rejected = await _token(
        client,
        {
            "grant_type": "refresh_token",
            "refresh_token": tokens2["refresh_token"],
            "client_id": registered2["client_id"],
        },
    )
    assert rejected.status_code == 400
    assert rejected.json()["error"] == "invalid_grant"

    enabled = await client.patch(
        f"/api/users/{alice_id}", headers=admin_auth, json={"disabled": False}
    )
    assert enabled.status_code == 200, enabled.text
    after_enable = await _token(
        client,
        {
            "grant_type": "refresh_token",
            "refresh_token": tokens2["refresh_token"],
            "client_id": registered2["client_id"],
        },
    )
    assert after_enable.status_code == 400
    assert after_enable.json()["error"] == "invalid_grant"
    mcp_after = await client.post(
        "/api/mcp/miniapps",
        headers={"Authorization": f"Bearer {tokens2['access_token']}"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert mcp_after.status_code == 401
