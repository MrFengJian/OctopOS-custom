"""One-time passwordless links that open the MiniApp workspace (/apps/all).

Unlike the app-scoped access links, a portal link exchanges for a regular
user session, so the dashboard behaves normally. Codes are stored hashed as
an ``auth_challenges`` row (kind ``apps_portal``) and are single-use.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from typing import Any

from octop.infra.auth.guest_sessions import APP_TOKEN_TTL_SECONDS
from octop.infra.auth.tokens import PURPOSE_ACCESS, sign_token
from octop.infra.errors import ErrorCode, OctopError

KIND_APPS_PORTAL = "apps_portal"
PORTAL_REDIRECT = "/apps/all"
PORTAL_LINK_TTL_SECONDS = 600
MAX_PORTAL_LINK_TTL_SECONDS = 3600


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
    expires_at = int(time.time()) + ttl
    raw = secrets.token_urlsafe(32)
    services.auth_challenge_repo.insert(
        kind=KIND_APPS_PORTAL,
        expires_at=expires_at,
        challenge=hash_portal_code(raw),
        user_id=int(user_id),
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
    row = services.auth_challenge_repo.get_by_challenge(hash_portal_code(clean))
    if row is None or row.kind != KIND_APPS_PORTAL:
        return None
    if row.consumed_at is not None or row.expires_at <= int(time.time()):
        return None
    return row


def consume_portal_link(services: Any, code: str) -> Any | None:
    """Consume a live portal code atomically."""
    clean = code.strip()
    if not clean:
        return None
    row = services.auth_challenge_repo.get_by_challenge(hash_portal_code(clean))
    if row is None or row.kind != KIND_APPS_PORTAL:
        return None
    return services.auth_challenge_repo.try_consume_id(row.id)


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
        purpose=PURPOSE_ACCESS,
        ttl_seconds=APP_TOKEN_TTL_SECONDS,
        extra={"scope": "apps", "kind": str(user_row.kind or "member")},
        mfa_version=int(getattr(user_row, "mfa_version", 0) or 0),
        password_version=int(getattr(user_row, "password_version", 0) or 0),
    )
    return token, APP_TOKEN_TTL_SECONDS
