"""Admin overview/audit/metrics/OAuth management router."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from octop.api.deps import get_server, require_permission
from octop.infra.db.repos.audit import ACTOR_ADMIN
from octop.infra.oauth import admin as oauth_admin

router = APIRouter()


@router.get("/overview")
async def overview(
    _: Any = Depends(require_permission("admin_console")), server: Any = Depends(get_server)
) -> dict[str, Any]:
    assert server.app_runtime is not None
    users = []
    for user in server.user_manager.list():
        users.append(
            {
                "username": user.username,
                "role": user.role,
                "agents": [],  # agents are now global, not per-user
            }
        )
    agents = [
        {
            "id": r.id,
            "agent_id": r.agent_id,
            "name": r.name,
            "state": r.last_state or "unknown",
        }
        for r in server.app_runtime.agent_registry.list_rows()
    ]
    return {
        "users": users,
        "agents": agents,
        "totals": {
            "users": len(users),
            "agents": len(agents),
        },
    }


# The largest page the Settings → Security audit panel offers.
AUDIT_LOG_MAX_LIMIT = 500


@router.get("/audit-log")
async def audit_log(
    since: int | None = None,
    actor: str | None = None,
    action: str | None = None,
    limit: int = Query(
        default=100,
        ge=1,
        le=AUDIT_LOG_MAX_LIMIT,
        description=f"Maximum rows to return, between 1 and {AUDIT_LOG_MAX_LIMIT}.",
    ),
    _: Any = Depends(require_permission("admin_console")),
    server: Any = Depends(get_server),
) -> list[dict[str, Any]]:
    rows = server.services.audit_repo.query(since=since, actor=actor, action=action, limit=limit)
    return [
        {
            "id": r.id,
            "ts": r.ts,
            "actor": r.actor,
            "action": r.action,
            "target": r.target,
            "payload": r.payload,
        }
        for r in rows
    ]


@router.get("/metrics")
async def metrics(
    _: Any = Depends(require_permission("admin_console")), server: Any = Depends(get_server)
) -> dict[str, Any]:
    from octop.infra.metrics import METRICS

    assert server.app_runtime is not None
    METRICS.set(
        "agent_active",
        len(server.app_runtime.agent_registry.list_rows()),
    )
    return METRICS.snapshot()


# ----- OAuth clients / authorized connections -----------------------------


class OAuthClientOut(BaseModel):
    client_id: str
    client_name: str
    redirect_uris: list[str]
    grant_types: list[str]
    response_types: list[str]
    token_endpoint_auth_method: str
    scope: str
    created_at: int
    created_ip: str
    disabled_at: int | None
    active_connections: int


class OAuthConnectionOut(BaseModel):
    family_id: str
    client_id: str
    user_id: int
    username: str
    scope: str
    created_at: int
    expires_at: int
    revoked_at: int | None
    active: bool


class OAuthActionOut(BaseModel):
    ok: bool = True
    revoked: int = 0


@router.get(
    "/oauth/clients",
    response_model=list[OAuthClientOut],
    summary="List OAuth clients",
    description="Dynamic clients registered against the built-in OAuth 2.1 server.",
)
async def list_oauth_clients(
    _: Any = Depends(require_permission("admin_console")),
    server: Any = Depends(get_server),
) -> list[OAuthClientOut]:
    return [
        OAuthClientOut.model_validate(item) for item in oauth_admin.list_clients(server.services)
    ]


@router.get(
    "/oauth/connections",
    response_model=list[OAuthConnectionOut],
    summary="List OAuth authorized connections",
    description="Refresh-token families grouped by client and user; active families grant MCP access.",
)
async def list_oauth_connections(
    active_only: bool = Query(default=True, description="Only return active, unrevoked families."),
    client_id: str | None = Query(default=None, description="Filter by OAuth client id."),
    user_id: int | None = Query(default=None, description="Filter by OctopOS user id."),
    limit: int = Query(default=200, ge=1, le=500, description="Maximum families to return."),
    _: Any = Depends(require_permission("admin_console")),
    server: Any = Depends(get_server),
) -> list[OAuthConnectionOut]:
    return [
        OAuthConnectionOut.model_validate(item)
        for item in oauth_admin.list_connections(
            server.services,
            active_only=active_only,
            client_id=client_id,
            user_id=user_id,
            limit=limit,
        )
    ]


@router.post(
    "/oauth/clients/{client_id}/revoke",
    response_model=OAuthActionOut,
    summary="Revoke all tokens for an OAuth client",
)
async def revoke_oauth_client(
    client_id: str,
    actor: Any = Depends(require_permission("admin_console")),
    server: Any = Depends(get_server),
) -> OAuthActionOut:
    revoked = oauth_admin.revoke_client(server.services, client_id=client_id)
    server.services.audit_repo.write(
        actor=ACTOR_ADMIN,
        action="oauth.admin.client.revoke",
        target=client_id,
        payload=json.dumps({"admin": actor.username, "revoked": revoked}),
    )
    return OAuthActionOut(revoked=revoked)


@router.post(
    "/oauth/clients/{client_id}/disable",
    response_model=OAuthActionOut,
    summary="Disable an OAuth client and revoke its tokens",
)
async def disable_oauth_client(
    client_id: str,
    actor: Any = Depends(require_permission("admin_console")),
    server: Any = Depends(get_server),
) -> OAuthActionOut:
    revoked = oauth_admin.disable_client(server.services, client_id=client_id)
    server.services.audit_repo.write(
        actor=ACTOR_ADMIN,
        action="oauth.admin.client.disable",
        target=client_id,
        payload=json.dumps({"admin": actor.username, "revoked": revoked}),
    )
    return OAuthActionOut(revoked=revoked)


@router.post(
    "/oauth/clients/{client_id}/enable",
    response_model=OAuthActionOut,
    summary="Enable a disabled OAuth client",
)
async def enable_oauth_client(
    client_id: str,
    actor: Any = Depends(require_permission("admin_console")),
    server: Any = Depends(get_server),
) -> OAuthActionOut:
    oauth_admin.enable_client(server.services, client_id=client_id)
    server.services.audit_repo.write(
        actor=ACTOR_ADMIN,
        action="oauth.admin.client.enable",
        target=client_id,
        payload=json.dumps({"admin": actor.username}),
    )
    return OAuthActionOut()


@router.post(
    "/oauth/connections/{family_id}/revoke",
    response_model=OAuthActionOut,
    summary="Revoke one OAuth authorized connection",
    description="Revokes every refresh token in the family, invalidating its access tokens too.",
)
async def revoke_oauth_connection(
    family_id: str,
    actor: Any = Depends(require_permission("admin_console")),
    server: Any = Depends(get_server),
) -> OAuthActionOut:
    revoked = oauth_admin.revoke_connection(server.services, family_id=family_id)
    server.services.audit_repo.write(
        actor=ACTOR_ADMIN,
        action="oauth.admin.connection.revoke",
        target=family_id,
        payload=json.dumps({"admin": actor.username, "revoked": revoked}),
    )
    return OAuthActionOut(revoked=revoked)
