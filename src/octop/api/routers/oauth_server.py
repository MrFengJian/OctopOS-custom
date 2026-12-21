"""Built-in OAuth 2.1 authorization server for external MCP connectors.

Public endpoints live at the site root (``/.well-known/oauth-*``, ``/oauth/*``)
as WorkBuddy expects; the consent decision reuses the normal dashboard session
via ``POST /api/oauth/authorize`` (Bearer JWT) and the ``/oauth/authorize``
page logs in through the ordinary ``/api/auth/login`` (+ MFA) flow.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import secrets
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from octop.api.common.client_ip import resolve_client_ip
from octop.api.deps import current_user, get_server
from octop.infra.oauth.connections import list_user_connections, revoke_user_connection
from octop.infra.oauth.limits import OAuthRateLimited, check_oauth_rate_limit
from octop.infra.oauth.service import AuthorizeRequest, OAuthError, OAuthService

logger = logging.getLogger(__name__)

router = APIRouter()


def _service(server: Any) -> OAuthService:
    if server.services is None:
        raise OAuthError("server_error", "server is not started", 503)
    return OAuthService(repos=server.services.repos, config=server.services.config)


def _issuer(request: Request, server: Any) -> str:
    base = ""
    if server.services is not None:
        base = str(getattr(server.services.config, "public_base_url", "") or "").strip()
    if base:
        return base.rstrip("/")
    return str(request.base_url).rstrip("/")


def _error_response(exc: OAuthError) -> JSONResponse:
    body: dict[str, Any] = {"error": exc.error}
    if exc.description:
        body["error_description"] = exc.description
    headers = {"Cache-Control": "no-store", "Pragma": "no-cache"}
    if exc.status_code == 401 and exc.error == "invalid_client":
        headers["WWW-Authenticate"] = 'Basic realm="octop-oauth"'
    return JSONResponse(status_code=exc.status_code, content=body, headers=headers)


def _rate_limit_response(exc: OAuthRateLimited) -> JSONResponse:
    response = _error_response(OAuthError("rate_limited", "too many requests", 429))
    response.headers["Retry-After"] = str(exc.retry_after)
    return response


def _token_response(payload: dict[str, Any]) -> JSONResponse:
    return JSONResponse(
        content=payload,
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


def _audit(
    server: Any, *, actor: str, action: str, target: str, payload: dict[str, Any] | None = None
) -> None:
    if server.services is None:
        return
    try:
        server.services.audit_repo.write(
            actor=actor,
            action=action,
            target=target,
            payload=json.dumps(payload, ensure_ascii=False) if payload else None,
        )
    except Exception:  # pragma: no cover - audit must never break auth
        logger.exception("oauth audit write failed")


def _append_query(uri: str, extra: dict[str, str]) -> str:
    parts = urlsplit(uri)
    query = parse_qsl(parts.query, keep_blank_values=True)
    query.extend((k, v) for k, v in extra.items() if v is not None and v != "")
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def _authorize_params(params: Any) -> dict[str, Any]:
    names = (
        "response_type",
        "client_id",
        "redirect_uri",
        "scope",
        "state",
        "code_challenge",
        "code_challenge_method",
        "resource",
    )
    out: dict[str, Any] = {}
    for name in names:
        value = params.get(name)
        if value is not None:
            out[name] = value
    return out


# ----- discovery -----------------------------------------------------------


@router.get("/.well-known/oauth-protected-resource", include_in_schema=False)
async def protected_resource_metadata(
    request: Request, server: Any = Depends(get_server)
) -> JSONResponse:
    svc = _service(server)
    return JSONResponse(svc.protected_resource_metadata(_issuer(request, server)))


@router.get(
    "/.well-known/oauth-protected-resource/api/mcp/miniapps",
    include_in_schema=False,
)
async def protected_resource_metadata_for_path(
    request: Request, server: Any = Depends(get_server)
) -> JSONResponse:
    svc = _service(server)
    return JSONResponse(svc.protected_resource_metadata(_issuer(request, server)))


@router.get("/.well-known/oauth-authorization-server", include_in_schema=False)
async def authorization_server_metadata(
    request: Request, server: Any = Depends(get_server)
) -> JSONResponse:
    svc = _service(server)
    return JSONResponse(svc.authorization_server_metadata(_issuer(request, server)))


# ----- dynamic client registration ----------------------------------------


@router.post("/oauth/register", include_in_schema=False)
async def register_client(request: Request, server: Any = Depends(get_server)) -> JSONResponse:
    client_ip = resolve_client_ip(request)
    try:
        check_oauth_rate_limit("register", client_ip)
    except OAuthRateLimited as exc:
        return _rate_limit_response(exc)
    try:
        body = await request.json()
    except Exception:
        return _error_response(
            OAuthError("invalid_client_metadata", "body must be valid JSON", 400)
        )
    svc = _service(server)
    try:
        result = svc.register_client(body, created_ip=client_ip)
    except OAuthError as exc:
        return _error_response(exc)
    _audit(
        server,
        actor=f"client:{result['client_id']}",
        action="oauth.client.register",
        target=result["client_id"],
        payload={
            "client_name": result.get("client_name"),
            "redirect_uris": result.get("redirect_uris"),
            "scope": result.get("scope"),
            "token_endpoint_auth_method": result.get("token_endpoint_auth_method"),
        },
    )
    return JSONResponse(
        status_code=201,
        content=result,
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


# ----- authorization page + consent decision ------------------------------


def _json_for_script(value: Any) -> str:
    """Serialize *value* for embedding inside a <script> block."""
    return (
        json.dumps(value, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace(" ", "\\u2028")
        .replace(" ", "\\u2029")
    )


def _page_headers(nonce: str) -> dict[str, str]:
    csp = (
        "default-src 'none'; "
        f"script-src 'nonce-{nonce}'; "
        f"style-src 'nonce-{nonce}'; "
        "connect-src 'self'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )
    return {
        "Content-Security-Policy": csp,
        "X-Frame-Options": "DENY",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
        "Pragma": "no-cache",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    }


def _render_authorize_page(req: AuthorizeRequest, *, nonce: str) -> str:
    data = {
        "client_id": req.client.client_id,
        "client_name": req.client.client_name,
        "redirect_uri": req.redirect_uri,
        "scope": req.scope,
        "state": req.state,
        "code_challenge": req.code_challenge,
        "code_challenge_method": "S256",
        "resource": req.resource,
    }
    return (
        _AUTHORIZE_PAGE.replace("__NONCE__", nonce)
        .replace("__OAUTH_REQUEST__", _json_for_script(data))
    )


def _render_error_page(message: str, *, nonce: str) -> str:
    safe = (
        message.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
    return _ERROR_PAGE.replace("__NONCE__", nonce).replace("__MESSAGE__", safe)


@router.get("/oauth/authorize", include_in_schema=False)
async def authorize_page(request: Request, server: Any = Depends(get_server)) -> HTMLResponse:
    svc = _service(server)
    nonce = secrets.token_urlsafe(16)
    try:
        req = svc.validate_authorize_request(
            _authorize_params(request.query_params), issuer=_issuer(request, server)
        )
    except OAuthError as exc:
        return HTMLResponse(
            _render_error_page(exc.description or exc.error, nonce=nonce),
            status_code=400,
            headers=_page_headers(nonce),
        )
    return HTMLResponse(
        _render_authorize_page(req, nonce=nonce),
        headers=_page_headers(nonce),
    )


class AuthorizeDecisionBody(BaseModel):
    client_id: str = Field(min_length=1)
    redirect_uri: str = Field(min_length=1)
    response_type: str = "code"
    scope: str | None = None
    state: str | None = None
    code_challenge: str = Field(min_length=1)
    code_challenge_method: str = "S256"
    resource: str | None = None
    decision: Literal["allow", "deny"]


@router.post("/api/oauth/authorize", include_in_schema=False)
async def authorize_decision(
    body: AuthorizeDecisionBody,
    request: Request,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> JSONResponse:
    svc = _service(server)
    try:
        req = svc.validate_authorize_request(
            body.model_dump(exclude={"decision"}),
            issuer=_issuer(request, server),
        )
    except OAuthError as exc:
        return _error_response(exc)
    if body.decision == "deny":
        _audit(
            server,
            actor=f"user:{user.id}",
            action="oauth.authorize.deny",
            target=req.client.client_id,
            payload={"scope": req.scope},
        )
        return JSONResponse(
            {
                "redirect_to": _append_query(
                    req.redirect_uri,
                    {
                        "error": "access_denied",
                        "error_description": "The user denied the authorization request",
                        "state": req.state,
                        "iss": _issuer(request, server),
                    },
                )
            }
        )
    code = svc.create_authorization_code(user_id=int(user.id), request=req)
    _audit(
        server,
        actor=f"user:{user.id}",
        action="oauth.authorize.allow",
        target=req.client.client_id,
        payload={"scope": req.scope},
    )
    return JSONResponse(
        {
            "redirect_to": _append_query(
                req.redirect_uri,
                {"code": code, "state": req.state, "iss": _issuer(request, server)},
            )
        }
    )


# ----- token + revocation endpoints --------------------------------------


def _basic_client_credentials(request: Request) -> tuple[str, str | None]:
    header = request.headers.get("authorization") or ""
    if not header.lower().startswith("basic "):
        return "", None
    try:
        decoded = base64.b64decode(header[6:].strip()).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        raise OAuthError("invalid_client", "invalid Basic authorization header", 401) from None
    client_id, sep, secret = decoded.partition(":")
    if not sep:
        raise OAuthError("invalid_client", "invalid Basic authorization header", 401)
    return client_id, secret


def _client_auth(request: Request, form: Any) -> tuple[str, str | None, str]:
    """Return ``(client_id, client_secret, auth_method)`` for the token endpoint."""
    basic_id, basic_secret = _basic_client_credentials(request)
    body_id_raw = form.get("client_id")
    body_id = str(body_id_raw or "")
    body_secret = form.get("client_secret")
    if basic_id:
        if body_secret is not None:
            raise OAuthError("invalid_client", "multiple client authentication methods", 401)
        if body_id and body_id != basic_id:
            raise OAuthError("invalid_client", "client_id mismatch", 401)
        return basic_id, basic_secret, "client_secret_basic"
    if body_secret is not None:
        return body_id, str(body_secret), "client_secret_post"
    return body_id, None, "none"


@router.post("/oauth/token", include_in_schema=False)
async def token_endpoint(request: Request, server: Any = Depends(get_server)) -> JSONResponse:
    try:
        check_oauth_rate_limit("token", resolve_client_ip(request))
    except OAuthRateLimited as exc:
        return _rate_limit_response(exc)
    svc = _service(server)
    try:
        form = await request.form()
        client_id, client_secret, auth_method = _client_auth(request, form)
        svc.authenticate_client(client_id, client_secret, auth_method=auth_method)
        grant_type = str(form.get("grant_type") or "")
        if grant_type == "authorization_code":
            result = svc.exchange_authorization_code(
                client_id=client_id,
                code=str(form.get("code") or ""),
                redirect_uri=str(form.get("redirect_uri") or ""),
                code_verifier=str(form.get("code_verifier") or ""),
            )
            _audit(
                server,
                actor=f"client:{client_id}",
                action="oauth.token.issue",
                target=client_id,
                payload={"grant_type": grant_type},
            )
        elif grant_type == "refresh_token":
            result = svc.refresh_token_grant(
                client_id=client_id,
                refresh_token=str(form.get("refresh_token") or ""),
            )
            _audit(
                server,
                actor=f"client:{client_id}",
                action="oauth.token.refresh",
                target=client_id,
                payload={"grant_type": grant_type},
            )
        else:
            raise OAuthError("unsupported_grant_type", "unsupported grant_type")
    except OAuthError as exc:
        return _error_response(exc)
    return _token_response(result)


@router.post("/oauth/revoke", include_in_schema=False)
async def revoke_endpoint(request: Request, server: Any = Depends(get_server)) -> JSONResponse:
    try:
        check_oauth_rate_limit("revoke", resolve_client_ip(request))
    except OAuthRateLimited as exc:
        return _rate_limit_response(exc)
    svc = _service(server)
    try:
        form = await request.form()
        client_id, client_secret, auth_method = _client_auth(request, form)
        svc.authenticate_client(client_id, client_secret, auth_method=auth_method)
        token = str(form.get("token") or "")
        svc.revoke(client_id=client_id, token=token)
    except OAuthError as exc:
        return _error_response(exc)
    _audit(
        server,
        actor=f"client:{client_id}",
        action="oauth.token.revoke",
        target=client_id,
    )
    return JSONResponse(content={}, headers={"Cache-Control": "no-store"})


# ----- user self-service connections --------------------------------------


class UserOAuthConnectionOut(BaseModel):
    family_id: str
    client_id: str
    client_name: str
    scope: str
    created_at: int
    expires_at: int


class UserOAuthRevokeOut(BaseModel):
    ok: bool = True
    revoked: int = 0


@router.get(
    "/api/oauth/connections",
    response_model=list[UserOAuthConnectionOut],
    summary="List my authorized OAuth connections",
    description="Active OAuth refresh-token families authorized by the signed-in user.",
)
async def list_my_oauth_connections(
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> list[UserOAuthConnectionOut]:
    return [
        UserOAuthConnectionOut(**item)
        for item in list_user_connections(server.services, user_id=int(user.id))
    ]


@router.post(
    "/api/oauth/connections/{family_id}/revoke",
    response_model=UserOAuthRevokeOut,
    summary="Revoke one of my OAuth connections",
    description="Revokes the refresh-token family, immediately invalidating its access tokens.",
)
async def revoke_my_oauth_connection(
    family_id: str,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> UserOAuthRevokeOut:
    revoked = revoke_user_connection(
        server.services,
        user_id=int(user.id),
        family_id=family_id,
    )
    _audit(
        server,
        actor=f"user:{user.id}",
        action="oauth.user.connection.revoke",
        target=family_id,
    )
    return UserOAuthRevokeOut(revoked=revoked)


# ----- static pages --------------------------------------------------------


_AUTHORIZE_PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>授权访问 OctopOS</title>
<style nonce="__NONCE__">
  * { box-sizing: border-box; }
  body { margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
    background: #f5f7fb; color: #1f2328; font-family: "PingFang SC", "Microsoft YaHei", system-ui, sans-serif; }
  .card { width: min(440px, calc(100vw - 32px)); background: #fff; border: 1px solid #e3e8f0;
    border-radius: 14px; padding: 28px; box-shadow: 0 10px 30px rgba(31, 35, 40, .08); }
  h1 { margin: 0 0 12px; font-size: 20px; }
  p { line-height: 1.65; color: #5b6675; margin: 0 0 14px; }
  strong { color: #1f2328; }
  ul { margin: 0 0 18px; padding-left: 20px; color: #384252; line-height: 1.7; }
  label { display: block; margin: 0 0 12px; font-size: 13px; color: #5b6675; }
  input, select { width: 100%; margin-top: 6px; padding: 10px 12px; font-size: 14px;
    border: 1px solid #d5dce8; border-radius: 8px; background: #fff; color: #1f2328; }
  button { padding: 10px 18px; font-size: 14px; border-radius: 8px; border: 1px solid #4f7cff;
    background: #4f7cff; color: #fff; cursor: pointer; }
  button.ghost { background: #fff; color: #384252; border-color: #d5dce8; }
  button:disabled { opacity: .6; cursor: default; }
  .actions { display: flex; gap: 10px; margin-top: 8px; }
  .error { color: #c0392b; font-size: 13px; margin-top: 14px; }
  .who { font-size: 13px; color: #5b6675; margin-bottom: 12px; }
  [hidden] { display: none !important; }
</style>
</head>
<body>
<main class="card">
  <h1>授权访问 OctopOS</h1>
  <p><strong id="clientName"></strong> 请求以你的身份访问 OctopOS（仅限下列权限）：</p>
  <ul id="scopeList"></ul>
  <div id="loginStep">
    <label>账号<input id="username" autocomplete="username" autocapitalize="none"></label>
    <label>密码<input id="password" type="password" autocomplete="current-password"></label>
    <button id="loginBtn" type="button">登录并继续</button>
  </div>
  <div id="mfaStep" hidden>
    <label>验证码<input id="mfaCode" inputmode="numeric" autocomplete="one-time-code"></label>
    <label>方式<select id="mfaMethod"><option value="totp">验证器 / 短信码</option><option value="recovery">恢复码</option></select></label>
    <button id="mfaBtn" type="button">验证</button>
  </div>
  <div id="consentStep" hidden>
    <p class="who">当前登录：<strong id="whoami"></strong></p>
    <div class="actions">
      <button id="allowBtn" type="button">允许</button>
      <button id="denyBtn" type="button" class="ghost">拒绝</button>
    </div>
  </div>
  <p id="error" class="error" hidden></p>
</main>
<script nonce="__NONCE__">
(function () {
  var REQ = __OAUTH_REQUEST__;
  var SCOPE_LABELS = {
    "miniapp.read": "读取你的 MiniApp 与数据",
    "miniapp.write": "创建和修改 MiniApp"
  };
  var token = null;
  var mfaToken = null;
  var $ = function (id) { return document.getElementById(id); };
  function showError(msg) { var el = $("error"); el.textContent = msg; el.hidden = false; }
  function clearError() { $("error").hidden = true; }
  function apiError(data) {
    if (data && data.error && data.error.message) return data.error.message;
    if (data && data.error_description) return data.error_description;
    if (data && data.error && typeof data.error === "string") return data.error;
    return "请求失败";
  }
  $("clientName").textContent = REQ.client_name || REQ.client_id;
  var list = $("scopeList");
  REQ.scope.split(/\\s+/).filter(Boolean).forEach(function (s) {
    var li = document.createElement("li");
    li.textContent = SCOPE_LABELS[s] || s;
    list.appendChild(li);
  });
  function showConsent(who) {
    $("loginStep").hidden = true;
    $("mfaStep").hidden = true;
    $("whoami").textContent = who || "";
    $("consentStep").hidden = false;
  }
  async function post(url, body, bearer) {
    var headers = { "Content-Type": "application/json" };
    if (bearer) headers["Authorization"] = "Bearer " + bearer;
    var resp = await fetch(url, { method: "POST", headers: headers, body: JSON.stringify(body) });
    var data = {};
    try { data = await resp.json(); } catch (e) {}
    return { ok: resp.ok, data: data };
  }
  $("loginBtn").addEventListener("click", async function () {
    clearError();
    var username = $("username").value.trim();
    var password = $("password").value;
    if (!username || !password) { showError("请输入账号和密码"); return; }
    var r = await post("/api/auth/login", { username: username, password: password });
    if (!r.ok) { showError(apiError(r.data)); return; }
    if (r.data.mfa_required) {
      mfaToken = r.data.mfa_token;
      $("loginStep").hidden = true;
      $("mfaStep").hidden = false;
      return;
    }
    token = r.data.access_token;
    showConsent((r.data.user && (r.data.user.display_name || r.data.user.username)) || username);
  });
  $("mfaBtn").addEventListener("click", async function () {
    clearError();
    var code = $("mfaCode").value.trim();
    if (!code) { showError("请输入验证码"); return; }
    var r = await post("/api/auth/mfa/verify", {
      mfa_token: mfaToken, method: $("mfaMethod").value, code: code
    });
    if (!r.ok) { showError(apiError(r.data)); return; }
    token = r.data.access_token;
    showConsent((r.data.user && (r.data.user.display_name || r.data.user.username)) || "");
  });
  async function decide(decision) {
    clearError();
    var body = JSON.parse(JSON.stringify(REQ));
    body.response_type = "code";
    body.decision = decision;
    var r = await post("/api/oauth/authorize", body, token);
    if (!r.ok) { showError(apiError(r.data)); return; }
    window.location.href = r.data.redirect_to;
  }
  $("allowBtn").addEventListener("click", function () { decide("allow"); });
  $("denyBtn").addEventListener("click", function () { decide("deny"); });
})();
</script>
</body>
</html>
"""

_ERROR_PAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>授权请求无效</title>
<style nonce="__NONCE__">body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#f5f7fb;color:#1f2328;font-family:"PingFang SC","Microsoft YaHei",system-ui,sans-serif}
.card{width:min(440px,calc(100vw - 32px));background:#fff;border:1px solid #e3e8f0;border-radius:14px;padding:28px}
h1{margin:0 0 12px;font-size:20px}p{margin:0;color:#5b6675;line-height:1.65}</style></head>
<body><main class="card"><h1>授权请求无效</h1><p>__MESSAGE__</p></main></body></html>
"""
