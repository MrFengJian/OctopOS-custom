"""End-to-end checks for the external MiniApp MCP endpoint (/api/mcp/miniapps)."""

from __future__ import annotations

import base64
import hashlib
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from octop.infra.auth.tokens import decode_token, sign_token

REDIRECT_URI = "https://connector.workbuddy.cn/oauth/callback"


def _pkce() -> tuple[str, str]:
    verifier = "v" * 40 + "abcDEF123-_~" * 2
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


async def _oauth_tokens(
    client: httpx.AsyncClient, auth: dict[str, str], *, scope: str = "miniapp.read miniapp.write"
) -> dict[str, Any]:
    reg = await client.post(
        "/oauth/register",
        json={
            "client_name": "WorkBuddy Connector",
            "redirect_uris": [REDIRECT_URI],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": scope,
        },
    )
    assert reg.status_code == 201, reg.text
    client_id = reg.json()["client_id"]
    verifier, challenge = _pkce()
    approved = await client.post(
        "/api/oauth/authorize",
        headers=auth,
        json={
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": scope,
            "state": "s",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "decision": "allow",
        },
    )
    assert approved.status_code == 200, approved.text
    code = parse_qs(urlparse(approved.json()["redirect_to"]).query)["code"][0]
    issued = await client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    assert issued.status_code == 200, issued.text
    return {"client_id": client_id, **issued.json()}


async def _oauth_token(
    client: httpx.AsyncClient, auth: dict[str, str], *, scope: str = "miniapp.read miniapp.write"
) -> str:
    tokens = await _oauth_tokens(client, auth, scope=scope)
    return str(tokens["access_token"])


def _rpc(
    method: str, *, request_id: int = 1, params: dict[str, Any] | None = None
) -> dict[str, Any]:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        body["params"] = params
    return body


def _call(name: str, arguments: dict[str, Any], *, request_id: int = 5) -> dict[str, Any]:
    return _rpc("tools/call", request_id=request_id, params={"name": name, "arguments": arguments})


@pytest.mark.asyncio
async def test_miniapp_mcp_requires_bearer_with_resource_metadata(
    env_with_main_agent: tuple[httpx.AsyncClient, Any, dict[str, str], str],
) -> None:
    client, _server, _auth, _agent_id = env_with_main_agent
    response = await client.post("/api/mcp/miniapps", json=_rpc("tools/list"))
    assert response.status_code == 401
    challenge = response.headers["www-authenticate"]
    assert "resource_metadata=" in challenge
    assert "/.well-known/oauth-protected-resource" in challenge

    bad = await client.post(
        "/api/mcp/miniapps",
        headers={"Authorization": "Bearer not-a-token"},
        json=_rpc("tools/list"),
    )
    assert bad.status_code == 401
    assert "invalid_token" in bad.headers["www-authenticate"]


@pytest.mark.asyncio
async def test_miniapp_oauth_token_cannot_call_agent_mcp(
    env_with_main_agent: tuple[httpx.AsyncClient, Any, dict[str, str], str],
) -> None:
    client, _server, auth, _agent_id = env_with_main_agent
    token = await _oauth_token(client, auth)
    response = await client.post(
        "/api/mcp/agents",
        headers={"Authorization": f"Bearer {token}"},
        json=_rpc("tools/list"),
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_miniapp_mcp_rejects_mismatched_oauth_resource(
    env_with_main_agent: tuple[httpx.AsyncClient, Any, dict[str, str], str],
) -> None:
    client, server, auth, _agent_id = env_with_main_agent
    token = await _oauth_token(client, auth)
    assert server.services is not None
    secret = server.services.secret_repo.get("jwt")
    assert secret is not None
    claims = decode_token(secret, token)
    wrong_resource = sign_token(
        secret,
        sub=int(claims["sub"]),
        uname=str(claims["uname"]),
        role=str(claims["role"]),
        ttl_seconds=300,
        extra={
            "scope": "oauth",
            "client_id": claims["client_id"],
            "oauth_scope": claims["oauth_scope"],
            "resource": "https://evil.example/api/mcp/miniapps",
        },
    )
    response = await client.post(
        "/api/mcp/miniapps",
        headers={"Authorization": f"Bearer {wrong_resource}"},
        json=_rpc("tools/list"),
    )
    assert response.status_code == 401
    assert response.json() == {"error": "invalid_token"}


@pytest.mark.asyncio
async def test_miniapp_mcp_full_flow_over_oauth(
    env_with_main_agent: tuple[httpx.AsyncClient, Any, dict[str, str], str],
) -> None:
    client, _server, auth, _agent_id = env_with_main_agent
    token = await _oauth_token(client, auth)
    oauth = {"Authorization": f"Bearer {token}"}

    initialized = await client.post(
        "/api/mcp/miniapps",
        headers=oauth,
        json=_rpc(
            "initialize",
            params={
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        ),
    )
    assert initialized.status_code == 200, initialized.text
    assert initialized.headers["mcp-session-id"]
    assert initialized.headers["mcp-protocol-version"] == "2025-03-26"
    init_result = initialized.json()["result"]
    assert init_result["protocolVersion"] == "2025-03-26"
    assert init_result["serverInfo"]["name"] == "octopos-miniapps"

    listed = await client.post(
        "/api/mcp/miniapps", headers=oauth, json=_rpc("tools/list", request_id=2)
    )
    tools = {tool["name"]: tool for tool in listed.json()["result"]["tools"]}
    assert {
        "miniapp_list",
        "miniapp_list_agents",
        "miniapp_get",
        "miniapp_get_html",
        "miniapp_create",
        "miniapp_write_html",
        "miniapp_read_rows",
        "miniapp_append_row",
        "miniapp_update_row",
        "miniapp_delete_row",
        "miniapp_delete",
    }.issubset(tools)
    assert tools["miniapp_list"]["annotations"]["readOnlyHint"] is True
    assert tools["miniapp_delete"]["annotations"]["destructiveHint"] is True
    assert "agent_id" in tools["miniapp_create"]["inputSchema"]["properties"]
    assert not any(name.startswith("app_") for name in tools)

    agents = await client.post(
        "/api/mcp/miniapps", headers=oauth, json=_call("miniapp_list_agents", {}, request_id=3)
    )
    agent_list = agents.json()["result"]["structuredContent"]["agents"]
    assert agent_list and agent_list[0]["agent_id"]

    created = await client.post(
        "/api/mcp/miniapps",
        headers=oauth,
        json=_call(
            "miniapp_create",
            {
                "name": "Follow-ups",
                "columns": [
                    {"name": "customer", "label": "客户", "type": "string", "required": True},
                    {"name": "stage", "label": "阶段", "type": "enum", "values": ["new", "done"]},
                ],
            },
            request_id=4,
        ),
    )
    created_body = created.json()["result"]
    assert created_body["isError"] is False, created_body
    app_id = created_body["structuredContent"]["app_id"]
    assert app_id.startswith("app_")
    assert created_body["structuredContent"]["url"] == f"http://testserver/apps/{app_id}"

    html = (
        "<!doctype html><html><head><meta charset='utf-8'><title>Follow-ups</title></head>"
        "<body><h1>Follow-ups</h1><ul id='list'></ul><script>"
        "async function load(){const r=await octopApp.listRows();"
        "document.getElementById('list').innerHTML=r.rows.map(x=>'<li>'+x.customer+'</li>').join('');}"
        "load();</script></body></html>"
    )
    written = await client.post(
        "/api/mcp/miniapps",
        headers=oauth,
        json=_call("miniapp_write_html", {"app_id": app_id, "html": html}, request_id=5),
    )
    assert written.json()["result"]["isError"] is False, written.text

    appended = await client.post(
        "/api/mcp/miniapps",
        headers=oauth,
        json=_call(
            "miniapp_append_row",
            {
                "app_id": app_id,
                "row": {"customer": "Acme", "stage": "new"},
                "client_request_id": "e2e-1",
            },
            request_id=6,
        ),
    )
    assert appended.json()["result"]["isError"] is False, appended.text

    rows = await client.post(
        "/api/mcp/miniapps",
        headers=oauth,
        json=_call("miniapp_read_rows", {"app_id": app_id}, request_id=7),
    )
    rows_data = rows.json()["result"]["structuredContent"]
    assert rows_data["rows"][0]["customer"] == "Acme"

    detail = await client.post(
        "/api/mcp/miniapps",
        headers=oauth,
        json=_call("miniapp_get", {"app_id": app_id}, request_id=8),
    )
    detail_data = detail.json()["result"]["structuredContent"]
    assert detail_data["name"] == "Follow-ups"
    assert {col["name"] for col in detail_data["tables"][0]["columns"]} == {"customer", "stage"}
    assert detail_data["has_html"] is True

    fetched_html = await client.post(
        "/api/mcp/miniapps",
        headers=oauth,
        json=_call("miniapp_get_html", {"app_id": app_id}, request_id=9),
    )
    html_data = fetched_html.json()["result"]["structuredContent"]
    assert "octopApp.listRows" in html_data["html"]
    assert html_data["truncated"] is False

    listing = await client.post(
        "/api/mcp/miniapps", headers=oauth, json=_call("miniapp_list", {}, request_id=10)
    )
    apps = listing.json()["result"]["structuredContent"]["apps"]
    assert any(item["app_id"] == app_id for item in apps)

    shared = await client.post(
        "/api/mcp/miniapps",
        headers=oauth,
        json=_call("miniapp_share_link", {"app_id": app_id, "mode": "public"}, request_id=11),
    )
    shared_body = shared.json()["result"]
    assert shared_body["isError"] is False, shared.text
    blocks = shared_body["structuredContent"]["result"]
    assert any("/p/" in str(item.get("text", "")) for item in blocks if isinstance(item, dict))

    access = await client.post(
        "/api/mcp/miniapps",
        headers=oauth,
        json=_call("miniapp_access_link", {"app_id": app_id}, request_id=12),
    )
    access_body = access.json()["result"]
    assert access_body["isError"] is False, access.text
    access_url = access_body["structuredContent"]["url"]
    assert "/login/app-access?code=" in access_url
    access_code = parse_qs(urlparse(access_url).query)["code"][0]

    exchange = await client.post("/api/auth/app-access/exchange", json={"code": access_code})
    assert exchange.status_code == 200, exchange.text
    exchanged = exchange.json()
    assert exchanged["scope"] == "app"
    assert exchanged["app_id"] == app_id
    assert exchanged["redirect"] == f"/apps/{app_id}"
    app_scoped = {"Authorization": f"Bearer {exchanged['access_token']}"}
    opened = await client.get(f"/api/apps/{app_id}", headers=app_scoped)
    assert opened.status_code == 200
    assert opened.json()["app_id"] == app_id

    # The personal access link is single-use.
    replay = await client.post("/api/auth/app-access/exchange", json={"code": access_code})
    assert replay.status_code in (400, 401, 403, 410)

    deleted = await client.post(
        "/api/mcp/miniapps",
        headers=oauth,
        json=_call("miniapp_delete", {"app_id": app_id}, request_id=13),
    )
    assert deleted.json()["result"]["isError"] is False, deleted.text


@pytest.mark.asyncio
async def test_read_only_scope_cannot_write(
    env_with_main_agent: tuple[httpx.AsyncClient, Any, dict[str, str], str],
) -> None:
    client, _server, auth, _agent_id = env_with_main_agent
    token = await _oauth_token(client, auth, scope="miniapp.read")
    oauth = {"Authorization": f"Bearer {token}"}

    allowed = await client.post("/api/mcp/miniapps", headers=oauth, json=_call("miniapp_list", {}))
    assert allowed.status_code == 200
    assert allowed.json()["result"]["isError"] is False

    listed = await client.post(
        "/api/mcp/miniapps", headers=oauth, json=_rpc("tools/list", request_id=2)
    )
    names = {tool["name"] for tool in listed.json()["result"]["tools"]}
    assert "miniapp_list" in names
    assert "miniapp_create" not in names

    denied = await client.post(
        "/api/mcp/miniapps",
        headers=oauth,
        json=_call("miniapp_create", {"name": "x", "columns": []}),
    )
    assert denied.status_code == 403
    assert denied.json()["error"] == "insufficient_scope"
    assert "insufficient_scope" in denied.headers["www-authenticate"]
    assert 'scope="miniapp.write"' in denied.headers["www-authenticate"]

    unknown = await client.post(
        "/api/mcp/miniapps", headers=oauth, json=_call("miniapp_missing", {}, request_id=3)
    )
    assert unknown.json()["error"]["code"] == -32602


@pytest.mark.asyncio
async def test_revoked_oauth_access_token_is_rejected(
    env_with_main_agent: tuple[httpx.AsyncClient, Any, dict[str, str], str],
) -> None:
    client, _server, auth, _agent_id = env_with_main_agent
    tokens = await _oauth_tokens(client, auth)
    access = {"Authorization": f"Bearer {tokens['access_token']}"}

    before = await client.post(
        "/api/mcp/miniapps", headers=access, json=_rpc("tools/list", request_id=1)
    )
    assert before.status_code == 200

    revoked = await client.post(
        "/oauth/revoke",
        data={"token": tokens["access_token"], "client_id": tokens["client_id"]},
    )
    assert revoked.status_code == 200

    after = await client.post(
        "/api/mcp/miniapps", headers=access, json=_rpc("tools/list", request_id=2)
    )
    assert after.status_code == 401
    assert after.json() == {"error": "invalid_token"}


@pytest.mark.asyncio
async def test_miniapp_apps_link_signs_in_and_opens_app_list(
    env_with_main_agent: tuple[httpx.AsyncClient, Any, dict[str, str], str],
) -> None:
    client, _server, auth, _agent_id = env_with_main_agent
    token = await _oauth_token(client, auth)
    oauth = {"Authorization": f"Bearer {token}"}

    issued = await client.post(
        "/api/mcp/miniapps", headers=oauth, json=_call("miniapp_apps_link", {})
    )
    result = issued.json()["result"]
    assert result["isError"] is False, issued.text
    link = result["structuredContent"]
    assert link["redirect"] == "/apps/all"
    assert link["single_use"] is True
    assert "/login/app-access?code=" in link["url"]
    assert "target=apps" in link["url"]
    code = parse_qs(urlparse(link["url"]).query)["code"][0]

    # Preview does not consume the code.
    for _ in range(2):
        preview = await client.post("/api/auth/app-access/portal/preview", json={"code": code})
        assert preview.status_code == 200, preview.text
        assert preview.json()["username"] == "admin"
        assert preview.json()["app_id"] == "apps"

    exchange = await client.post("/api/auth/app-access/portal/exchange", json={"code": code})
    assert exchange.status_code == 200, exchange.text
    exchanged = exchange.json()
    assert exchanged["scope"] == "apps"
    assert exchanged["redirect"] == "/apps/all"
    assert exchanged["user"]["username"] == "admin"
    session = {"Authorization": f"Bearer {exchanged['access_token']}"}

    # Apps-scoped session: MiniApp list + read-only bootstrap work, the rest of
    # the dashboard (sidebar features, providers, …) stays blocked.
    listed = await client.get("/api/apps", headers=session)
    assert listed.status_code == 200
    agents = await client.get("/api/agents", headers=session)
    assert agents.status_code == 200
    blocked = await client.get("/api/providers", headers=session)
    assert blocked.status_code == 403

    # Read-only portal: GET detail/runtime endpoints are in scope (404 for an
    # unknown app), but writes and management endpoints stay forbidden.
    detail = await client.get("/api/apps/app_abcdef", headers=session)
    assert detail.status_code == 404
    for method, path in (
        ("POST", "/api/apps/app_abcdef/rows"),
        ("PATCH", "/api/apps/app_abcdef/rows/row_1"),
        ("DELETE", "/api/apps/app_abcdef"),
        ("POST", "/api/apps/restore"),
        ("POST", "/api/apps/quick/create"),
        ("GET", "/api/apps/app_abcdef/backup"),
    ):
        response = await client.request(method, path, headers=session)
        assert response.status_code == 403, (method, path, response.text)

    replay = await client.post("/api/auth/app-access/portal/exchange", json={"code": code})
    assert replay.status_code in (400, 401, 403, 410)


@pytest.mark.asyncio
async def test_disabled_oauth_client_loses_mcp_access_immediately(
    env_with_main_agent: tuple[httpx.AsyncClient, Any, dict[str, str], str],
) -> None:
    client, _server, auth, _agent_id = env_with_main_agent
    tokens = await _oauth_tokens(client, auth)
    client_id = tokens["client_id"]
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    before = await client.post(
        "/api/mcp/miniapps", headers=headers, json=_rpc("tools/list", request_id=1)
    )
    assert before.status_code == 200

    disabled = await client.post(f"/api/admin/oauth/clients/{client_id}/disable", headers=auth)
    assert disabled.status_code == 200, disabled.text

    after = await client.post(
        "/api/mcp/miniapps", headers=headers, json=_rpc("tools/list", request_id=2)
    )
    assert after.status_code == 401
    refresh = await client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id": client_id,
        },
    )
    assert refresh.status_code == 401
    assert refresh.json()["error"] == "invalid_client"

    enabled = await client.post(f"/api/admin/oauth/clients/{client_id}/enable", headers=auth)
    assert enabled.status_code == 200, enabled.text
