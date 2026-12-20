"""One-time passwordless links that open the MiniApp workspace (/apps/all).

Unlike the app-scoped access links, a portal link exchanges for a regular
user session with the ``apps`` scope. Codes are stored hashed in
``apps_portal_links`` and are single-use.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from typing import Any

from octop.infra.auth.guest_sessions import APP_TOKEN_TTL_SECONDS
from octop.infra.auth.tokens import sign_token
from octop.infra.errors import ErrorCode, OctopError

PORTAL_REDIRECT = "/apps/all"
PORTAL_LINK_TTL_SECONDS = 600
MAX_PORTAL_LINK_TTL_SECONDS = 3600
_PORTAL_LINK_CLEANUP_SECONDS = 86400


def hash_portal_code(code: str) -> str:
    return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()


def clamp_portal_ttl(raw: Any, *, default: int = PORTAL_LINK_TTL_SECONDS) -> int:
    try:
        ttl = int(raw) if raw is not None else default
    except (TypeError, ValueError):
        ttl = default
    return max(60, min(ttl, MAX_PORTAL_LINK_TTL_SECONDS))


def create_portal_link(
    services: Any, *, user_id: int, ttl_seconds: int = PORTAL_LINK_TTL_SECONDS
) -> tuple[str, int]:
    """Mint a single-use code that signs the member ``user_id`` in."""
    user = services.user_repo.get(user_id)
    if user is None or int(user.disabled) or str(user.kind or "member") != "member":
        raise OctopError(ErrorCode.USER_DISABLED, "user not active")
    ttl = clamp_portal_ttl(ttl_seconds)
    now = int(time.time())
    expires_at = now + ttl
    raw = secrets.token_urlsafe(32)
    services.apps_portal_link_repo.delete_expired(before=now - _PORTAL_LINK_CLEANUP_SECONDS)
    services.apps_portal_link_repo.create(
        code_hash=hash_portal_code(raw),
        user_id=int(user_id),
        expires_at=expires_at,
    )
    services.audit_repo.write(
        actor=f"user:{user_id}",
        action="auth.portal_link.create",
        target="apps",
        payload=json.dumps({"expires_at": expires_at, "redirect": PORTAL_REDIRECT}),
    )
    return raw, expires_at


def preview_portal_link(services: Any, code: str) -> Any | None:
    """Read a live portal code without consuming it."""
    clean = code.strip()
    if not clean:
        return None
    row = services.apps_portal_link_repo.get_by_hash(hash_portal_code(clean))
    if row is None:
        return None
    if row.consumed_at is not None or row.expires_at <= int(time.time()):
        return None
    return row


def consume_portal_link(services: Any, code: str) -> Any | None:
    """Consume a live portal code atomically."""
    clean = code.strip()
    if not clean:
        return None
    return services.apps_portal_link_repo.consume(hash_portal_code(clean), now=int(time.time()))


def mint_apps_scope_token(services: Any, *, user_row: Any) -> tuple[str, int]:
    """Mint a workspace-scoped session token for portal links.

    Scope ``apps`` allows the MiniApp routes plus the read-only dashboard
    bootstrap calls; everything else (chat, experts, settings, …) stays
    blocked, so passwordless list links never expose the full dashboard.
    """
    secret = services.secret_repo.get("jwt")
    if secret is None:
        raise OctopError(ErrorCode.INTERNAL_ERROR, "jwt secret missing")
    token = sign_token(
        secret,
        sub=int(user_row.id),
        uname=str(user_row.username),
        role=str(user_row.role),
        ttl_seconds=APP_TOKEN_TTL_SECONDS,
        extra={"scope": "apps", "kind": str(user_row.kind or "member")},
    )
    return token, APP_TOKEN_TTL_SECONDS
