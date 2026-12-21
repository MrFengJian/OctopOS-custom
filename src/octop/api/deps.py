"""FastAPI Depends, JWT helpers, and auth routing."""

from __future__ import annotations

import re
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, cast

from fastapi import Depends, Header, Query, Request

from octop.infra.auth.agent_access import agent_request_allowed
from octop.infra.auth.apps_portal_access import apps_portal_request_allowed
from octop.infra.auth.guest_sessions import AppSessionService
from octop.infra.auth.oauth_access import normalize_request_path, oauth_request_allowed
from octop.infra.auth.tokens import (
    PURPOSE_ACCESS,
    PURPOSE_AGENT,
    PURPOSE_OAUTH,
    signed_token_purpose,
    token_mfa_version,
    token_password_version,
    token_purpose,
)
from octop.infra.auth.tokens import InvalidToken as InvalidToken
from octop.infra.auth.tokens import TokenExpired as TokenExpired
from octop.infra.auth.tokens import decode_token as decode_token
from octop.infra.auth.tokens import sign_token as sign_token
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.extensions import extension_public_paths
from octop.infra.users.permissions import PERMISSIONS, user_has_permission
from octop.infra.users.principals import Principal, PrincipalDirectory

if TYPE_CHECKING:
    from octop.infra.server import OctopServer
    from octop.infra.users.identity import User
else:
    from octop.infra.users.identity import User


# Sliding renew: when remaining life is below this fraction of configured TTL,
# middleware issues a fresh access token via ACCESS_TOKEN_RESPONSE_HEADER.
# 2/3 means a 24h token renews after about 8h of use, so a workday's last
# request still covers the next morning. A full day idle still expires.
ACCESS_TOKEN_RESPONSE_HEADER = "X-Octop-Access-Token"
_SLIDING_RENEW_REMAINING_FRACTION = 2 / 3


# Paths that bypass JWT middleware (setup wizard, health, login).
_JWT_EXEMPT_PREFIXES = (
    "/api/setup/",
    "/api/i18n/",
    "/api/connectors/oauth/callback",
    "/api/internal/mcp/",
    # Short-lived download links: the unguessable token is the credential.
    "/api/downloads/link/",
    # Public read-only light-app links: the unguessable token is the credential.
    "/api/public/apps/",
    # Workspace HTML previews: the scoped, short-lived preview token is the credential.
    "/api/workspace-preview/",
    # External game result writes: the scoped, short-lived session token is the credential.
    "/api/game-sessions/",
    # Public webhook ingress: HMAC signature and source id are the credentials.
    "/api/hooks/",
    # Read-only conversation links: the unguessable token is the credential.
    "/api/shares/",
    # External IM platform webhooks (verified by channel signature / verify_token).
    "/api/channels/webhook/",
)
# Same-origin media proxies: the short-lived scoped token is the credential.
_JWT_EXEMPT_PATTERNS = (re.compile(r"^/api/apps/[^/]+/services/[^/]+/media/[^/]+$"),)
_JWT_EXEMPT_EXACT = (
    "/api/health",
    "/api/health/",
    "/api/health/live",
    "/api/health/live/",
    "/api/health/ready",
    "/api/health/ready/",
    "/api/memory-mcp/codex-review",  # Checks live Memory credential and per-token model grant.
    "/api/memory-mcp/codex-config",  # Authenticated through the live Memory space token.
    "/api/auth/login",
    # Desktop shells renew an expired session here; the device token is the
    # credential and the router enforces shell-flag + loopback + digest match.
    "/api/auth/device/token",
    "/api/auth/captcha",
    "/api/auth/mfa/verify",
    "/api/auth/mfa/passkey/options",
    "/api/auth/passkey/status",
    "/api/auth/passkey/login/options",
    "/api/auth/passkey/login/verify",
    "/api/auth/oidc/status",
    "/api/auth/oidc/start",
    "/api/auth/oidc/callback",
    "/api/auth/oidc/exchange",
    "/api/auth/app-access/preview",
    "/api/auth/app-access/exchange",
    "/api/auth/app-access/portal/preview",
    "/api/auth/app-access/portal/exchange",
    "/api/apps/join/preview",
    "/api/apps/join/redeem",
    "/api/apps/invites/preview",
    "/api/apps/invites/redeem",
    "/api/guest/session/refresh",
    # OAuth 2.1 resource endpoint: returns its own 401 + WWW-Authenticate.
    "/api/mcp/miniapps",
    "/api/auth/oauth/status",
    "/api/auth/oauth/start",
    "/api/auth/oauth/callback",
    "/api/auth/oauth/exchange",
    "/api/auth/ldap/status",
    "/api/auth/invite/validate",
    "/api/auth/invite/redeem",
    "/api/docs",
    "/api/openapi.json",
)


def is_jwt_exempt_path(path: str) -> bool:
    if (
        path in _JWT_EXEMPT_EXACT
        or any(path.startswith(p) for p in _JWT_EXEMPT_PREFIXES)
        or any(pattern.match(path) for pattern in _JWT_EXEMPT_PATTERNS)
    ):
        return True
    ext = extension_public_paths()
    return path in ext.exact or any(path.startswith(p) for p in ext.prefixes)


def enforce_agent_token_boundary(request: Request, server: OctopServer) -> None:
    """Refuse an ``agent`` token outside its boundary, on every route.

    Runs before the JWT exemptions: sign-in and other public routes ignore the
    bearer token, so they would otherwise accept a request the agent boundary
    forbids.
    """
    raw = extract_raw_token(
        authorization=request.headers.get("authorization"),
        access_token=request.query_params.get("access_token"),
    )
    if not raw or server.services is None:
        return
    secret = server.services.secret_repo.get("jwt")
    if secret is None or signed_token_purpose(secret, raw) != PURPOSE_AGENT:
        return
    if not agent_request_allowed(request.method, request.url.path):
        raise OctopError(ErrorCode.FORBIDDEN, "not available to agents")


def is_jwt_exempt_request(request: Request) -> bool:
    return is_jwt_exempt_path(request.url.path)


def get_server(request: Request) -> OctopServer:
    server: OctopServer = request.app.state.octop_server
    if not getattr(server, "_started", False):
        raise OctopError(ErrorCode.INTERNAL_ERROR, "server not started")
    return server


def require_database(server: OctopServer) -> None:
    """Raise when the control-plane DB has not been bound yet (deferred setup)."""
    if not server.database_bound:
        raise OctopError(
            ErrorCode.SETUP_REQUIRED,
            "control-plane database not configured yet",
            status=503,
        )


def extract_raw_token(
    *,
    authorization: str | None = None,
    access_token: str | None = None,
) -> str | None:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    if access_token:
        return access_token
    return None


def _decode(server: OctopServer, token: str) -> dict[str, Any]:
    assert server.services is not None
    secret = server.services.secret_repo.get("jwt")
    if secret is None:
        raise OctopError(ErrorCode.INTERNAL_ERROR, "jwt secret missing")
    try:
        return decode_token(secret, token)
    except TokenExpired as exc:
        raise OctopError(ErrorCode.TOKEN_EXPIRED, "token expired") from exc
    except InvalidToken as exc:
        raise OctopError(ErrorCode.AUTH_FAILED, "invalid token") from exc


_APP_SCOPE_READ_PATHS = frozenset(
    {
        "/api/auth/me",
        "/api/settings/timezone",
        "/api/preferences",
        "/api/notifications",
    }
)
_APP_SCOPE_READ_PREFIXES = ("/api/i18n/",)
_GUEST_APP_SCOPE_READ_PATHS = frozenset(
    {
        "/api/auth/me",
        "/api/settings/timezone",
    }
)
_GUEST_SCOPE_READ_PATHS = frozenset(
    {
        "/api/auth/me",
        "/api/settings/timezone",
    }
)
_GUEST_SCOPE_PREFIXES = ("/api/i18n/", "/api/guest/")


def _app_scope_forbidden() -> OctopError:
    return OctopError.localized(ErrorCode.APP_SCOPE_FORBIDDEN)


def _guest_scope_forbidden() -> OctopError:
    return OctopError.localized(ErrorCode.GUEST_SCOPE_FORBIDDEN)


def _app_scope_allows(
    *,
    method: str | None,
    path: str,
    app_id: str,
    user_id: int,
    guest: bool = False,
) -> bool:
    """Paths a MiniApp-scoped session may use.

    The app's own subtree is fully allowed (its routes still apply their own
    ACL). Everything else is limited to read-only bootstrap calls the SPA
    makes before rendering; the rest of the dashboard stays out of reach.
    Guests get a smaller bootstrap set: no notifications or preferences until
    the guest portal exists.
    """
    prefix = f"/api/apps/{app_id}"
    if path == prefix or path.startswith(f"{prefix}/"):
        return True
    if method is None or method.upper() != "GET":
        return False
    read_paths = _GUEST_APP_SCOPE_READ_PATHS if guest else _APP_SCOPE_READ_PATHS
    if path in read_paths:
        return True
    if any(path.startswith(item) for item in _APP_SCOPE_READ_PREFIXES):
        return True
    avatar = f"/api/users/{user_id}/avatar"
    return path == avatar or path.startswith(f"{avatar}/")


def _guest_scope_allows(*, method: str | None, path: str, user_id: int) -> bool:
    """Paths a guest-scoped session may use (portal only, no app data)."""
    if path.startswith("/api/guest/"):
        # Portal POST/DELETE (refresh, logout, leave app) are route-checked.
        return True
    if method is None or method.upper() != "GET":
        return False
    if path in _GUEST_SCOPE_READ_PATHS:
        return True
    if any(path.startswith(item) for item in _GUEST_SCOPE_PREFIXES):
        return True
    avatar = f"/api/users/{user_id}/avatar"
    return path == avatar or path.startswith(f"{avatar}/")


def _check_app_scope(payload: dict[str, Any], *, method: str | None, path: str | None) -> None:
    if payload.get("scope") != "app":
        return
    app_id = str(payload.get("app_id") or "")
    subject = payload.get("sub")
    if not app_id or subject is None or path is None:
        raise _app_scope_forbidden()
    if not _app_scope_allows(
        method=method,
        path=path,
        app_id=app_id,
        user_id=int(subject),
        guest=str(payload.get("kind") or "") == "guest",
    ):
        raise _app_scope_forbidden()


def _check_guest_scope(payload: dict[str, Any], *, method: str | None, path: str | None) -> None:
    if payload.get("scope") != "guest":
        return
    subject = payload.get("sub")
    if subject is None or path is None:
        raise _guest_scope_forbidden()
    if not _guest_scope_allows(method=method, path=path, user_id=int(subject)):
        raise _guest_scope_forbidden()


_APPS_SCOPE_READ_PATHS = frozenset(
    {
        "/api/auth/me",
        "/api/setup/status",
        "/api/update/status",
        "/api/settings/timezone",
        "/api/settings/capabilities",
        "/api/preferences",
        "/api/agents",
        "/api/boards",
        "/api/bridge/connections",
        "/api/notifications",
    }
)
_APPS_SCOPE_READ_PREFIXES = ("/api/i18n/", "/api/notifications/")
_APPS_SCOPE_THREADS_RE = re.compile(r"^/api/agents/[^/]+/threads$")


def _apps_scope_allows(*, method: str | None, path: str, user_id: int) -> bool:
    """Paths a passwordless apps-portal session (scope ``apps``) may use.

    MiniApp routes are read-only (see ``octop.infra.auth.apps_portal_access``);
    everything else is limited to the read-only bootstrap calls a sidebar-less
    dashboard shell needs. Chat, experts, settings, plugins and the rest of the
    dashboard stay blocked.
    """
    normalized = normalize_request_path(path)
    if normalized is None:
        return False
    path = normalized
    if apps_portal_request_allowed(method=method, path=path):
        return True
    if method is None or method.upper() != "GET":
        return False
    if path in _APPS_SCOPE_READ_PATHS:
        return True
    if any(path.startswith(item) for item in _APPS_SCOPE_READ_PREFIXES):
        return True
    if _APPS_SCOPE_THREADS_RE.match(path):
        return True
    avatar = f"/api/users/{user_id}/avatar"
    return path == avatar or path.startswith(f"{avatar}/")


def _check_apps_scope(payload: dict[str, Any], *, method: str | None, path: str | None) -> None:
    if payload.get("scope") != "apps":
        return
    subject = payload.get("sub")
    if subject is None or path is None:
        raise OctopError(ErrorCode.FORBIDDEN, "not available to this session")
    if not _apps_scope_allows(method=method, path=path, user_id=int(subject)):
        raise OctopError(ErrorCode.FORBIDDEN, "not available to this session")


def _principal_directory(server: OctopServer) -> PrincipalDirectory:
    if server.services is None:
        raise OctopError(ErrorCode.INTERNAL_ERROR, "server is not started")
    return PrincipalDirectory(
        server.services.repos,
        user_manager=server.user_manager,
        guest_sessions=AppSessionService(server.services.repos),
    )


def resolve_user_from_token(
    server: OctopServer,
    token: str,
    *,
    method: str | None = None,
    path: str | None = None,
) -> User:
    """Resolve the user of an access token.

    ``agent`` tokens (minted by the ``octop_api`` tool) are accepted too, but only
    when the caller passes the request ``method`` and ``path`` and they fall inside
    :func:`octop.infra.auth.agent_access.agent_request_allowed`.
    """
    payload = _decode(server, token)
    try:
        purpose = token_purpose(payload)
    except InvalidToken as exc:
        raise OctopError(ErrorCode.AUTH_FAILED, "invalid token") from exc
    if purpose == PURPOSE_AGENT and (
        method is None or path is None or not agent_request_allowed(method, path)
    ):
        raise OctopError(ErrorCode.FORBIDDEN, "not available to agents")
    if purpose == PURPOSE_OAUTH and not oauth_request_allowed(path):
        raise OctopError(ErrorCode.FORBIDDEN, "not available to oauth tokens")
    # Fail closed: only access tokens are accepted on normal API paths.
    # Missing purpose ≡ access only while the user's mfa_version is still 0.
    assert server.services is not None
    assert server.user_manager is not None
    sub = payload.get("sub")
    if not isinstance(sub, int):
        raise OctopError(ErrorCode.AUTH_FAILED, "invalid token")
    user = server.user_manager.get_by_id(sub)
    if user is None:
        # Guest users are not in the manager cache; resolve them via principals.
        user = _principal_directory(server).resolve_claims(payload).user
    if user is None:
        raise OctopError(ErrorCode.USER_DISABLED, "user not active")
    row = server.services.user_repo.get(user.id)
    current_version = int(row.mfa_version) if row is not None else 0
    if purpose is None:
        if current_version != 0:
            raise OctopError(ErrorCode.AUTH_FAILED, "invalid token")
    elif purpose not in (PURPOSE_ACCESS, PURPOSE_AGENT, PURPOSE_OAUTH):
        raise OctopError(ErrorCode.AUTH_FAILED, "invalid token")
    try:
        claim_version = token_mfa_version(payload)
        claim_password_version = token_password_version(payload)
    except InvalidToken as exc:
        raise OctopError(ErrorCode.AUTH_FAILED, "invalid token") from exc
    if claim_version != current_version:
        raise OctopError(ErrorCode.AUTH_FAILED, "invalid token")
    current_password_version = int(row.password_version) if row is not None else 0
    if claim_password_version != current_password_version:
        raise OctopError(ErrorCode.AUTH_FAILED, "invalid token")
    scope = str(payload.get("scope") or "platform")
    if scope == "guest":
        _check_guest_scope(payload, method=method, path=path)
    elif scope == "app":
        _check_app_scope(payload, method=method, path=path)
    elif scope == "apps":
        _check_apps_scope(payload, method=method, path=path)
    elif str(payload.get("kind") or "") == "guest":
        # Guests never receive platform tokens; fail closed if one is forged.
        raise OctopError(ErrorCode.AUTH_FAILED, "guest token cannot be a platform token")
    principal = _principal_directory(server).resolve_claims(payload)
    if principal.user is None:
        raise OctopError(ErrorCode.AUTH_FAILED, "not an access token")
    return principal.user


def maybe_sliding_renew_token(server: OctopServer, token: str, user: User) -> str | None:
    """Return a fresh access token when ``token`` is past the sliding renew threshold.

    Threshold is two-thirds of ``access_token_ttl_seconds`` remaining. Active clients
    that pick up ``ACCESS_TOKEN_RESPONSE_HEADER`` stay signed in without re-login.
    """
    assert server.services is not None
    payload = _decode(server, token)
    if payload.get("scope") in {"app", "guest", "apps"}:
        # A scoped MiniApp / guest / apps-portal session must not be upgraded
        # into a full dashboard token by sliding renewal.
        return None
    try:
        purpose = token_purpose(payload)
    except InvalidToken as exc:
        raise OctopError(ErrorCode.AUTH_FAILED, "invalid token") from exc
    if purpose is not None and purpose != PURPOSE_ACCESS:
        return None
    if purpose is None:
        row = server.services.user_repo.get(user.id)
        if row is not None and int(row.mfa_version) != 0:
            return None
    ttl = int(server.services.config.access_token_ttl_seconds)
    remaining = int(payload["exp"]) - int(time.time())
    threshold = max(1, int(ttl * _SLIDING_RENEW_REMAINING_FRACTION))
    if remaining >= threshold:
        return None
    secret = server.services.secret_repo.get("jwt")
    if secret is None:
        raise OctopError(ErrorCode.INTERNAL_ERROR, "jwt secret missing")
    row = server.services.user_repo.get(user.id)
    mfa_version = int(row.mfa_version) if row is not None else 0
    password_version = int(row.password_version) if row is not None else 0
    return sign_token(
        secret,
        sub=user.id,
        uname=user.username,
        role=user.role,
        purpose=PURPOSE_ACCESS,
        ttl_seconds=ttl,
        mfa_version=mfa_version,
        password_version=password_version,
    )


def authenticate_request(request: Request, server: OctopServer) -> User:
    raw = extract_raw_token(
        authorization=request.headers.get("authorization"),
        access_token=request.query_params.get("access_token"),
    )
    if not raw:
        raise OctopError(ErrorCode.MISSING_CREDENTIALS, "missing credentials")
    return resolve_user_from_token(
        server,
        raw,
        method=request.method,
        path=request.url.path,
    )


async def current_user(
    request: Request,
    server: OctopServer = Depends(get_server),
    authorization: str | None = Header(None),
    access_token: str | None = Query(None),
) -> User:
    cached = getattr(request.state, "octop_user", None)
    if cached is not None:
        return cast("User", cached)
    raw = extract_raw_token(authorization=authorization, access_token=access_token)
    if not raw:
        raise OctopError(ErrorCode.MISSING_CREDENTIALS, "missing credentials")
    return resolve_user_from_token(
        server,
        raw,
        method=request.method,
        path=request.url.path,
    )


async def current_principal(
    request: Request,
    server: OctopServer = Depends(get_server),
    authorization: str | None = Header(None),
    access_token: str | None = Query(None),
) -> Principal:
    """Resolve the token into a Principal, including guest session id."""
    raw = extract_raw_token(authorization=authorization, access_token=access_token)
    if not raw:
        raise OctopError(ErrorCode.AUTH_FAILED, "missing credentials")
    return _principal_directory(server).resolve_token(
        raw,
        method=request.method,
        path=request.url.path,
    )


async def optional_principal(
    request: Request,
    server: OctopServer = Depends(get_server),
    authorization: str | None = Header(None),
    access_token: str | None = Query(None),
) -> Principal | None:
    """Resolve any valid token without applying route-scope allowlists.

    Public join / invite redemption uses this to reuse an existing guest
    session; an invalid token is treated as anonymous.
    """
    raw = extract_raw_token(authorization=authorization, access_token=access_token)
    if not raw:
        return None
    try:
        return _principal_directory(server).resolve_token(
            raw,
            method=request.method,
            path=request.url.path,
        )
    except OctopError as exc:
        if exc.code in {
            ErrorCode.AUTH_FAILED,
            ErrorCode.TOKEN_EXPIRED,
            ErrorCode.USER_DISABLED,
            ErrorCode.APP_GUEST_DISABLED,
            ErrorCode.APP_SESSION_INVALID,
            ErrorCode.APP_SCOPE_FORBIDDEN,
            ErrorCode.GUEST_SCOPE_FORBIDDEN,
        }:
            return None
        raise


def require_permission(key: str) -> Callable[..., Awaitable[User]]:
    """Dependency factory: require the module permission ``key``.

    ``admin`` is bypassed inside ``user_has_permission``. Unknown keys fail
    fast at construction so typos cannot silently grant access.
    """
    if key not in PERMISSIONS:
        raise RuntimeError(f"unknown permission key: {key}")

    async def _dep(user: User = Depends(current_user)) -> User:
        if getattr(user, "kind", "member") == "guest" or not user_has_permission(user, key):
            raise OctopError(
                ErrorCode.FORBIDDEN,
                "permission required",
                details={"permission": key},
            )
        return user

    return _dep


def require_any_permission(*keys: str) -> Callable[..., Awaitable[User]]:
    """Dependency factory: require at least one of ``keys``."""
    for key in keys:
        if key not in PERMISSIONS:
            raise RuntimeError(f"unknown permission key: {key}")

    async def _dep(user: User = Depends(current_user)) -> User:
        if not any(user_has_permission(user, key) for key in keys):
            raise OctopError(
                ErrorCode.FORBIDDEN,
                "permission required",
                details={"permission": keys[0] if keys else ""},
            )
        return user

    return _dep


def require_admin() -> Callable[..., Awaitable[User]]:
    """Dependency factory: require the admin role (no module key)."""

    async def _dep(user: User = Depends(current_user)) -> User:
        if getattr(user, "kind", "member") == "guest" or not user.is_admin:
            raise OctopError(ErrorCode.FORBIDDEN, "admin required")
        return user

    return _dep
