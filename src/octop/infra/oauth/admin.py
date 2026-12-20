"""Admin operations for OAuth clients and authorized refresh-token families."""

from __future__ import annotations

import time
from typing import Any

from octop.infra.errors import ErrorCode, OctopError


def list_clients(services: Any) -> list[dict[str, Any]]:
    repo = services.oauth_repo
    now = int(time.time())
    counts = repo.active_connection_counts(now=now)
    return [
        {
            "client_id": client.client_id,
            "client_name": client.client_name,
            "redirect_uris": list(client.redirect_uris),
            "grant_types": list(client.grant_types),
            "response_types": list(client.response_types),
            "token_endpoint_auth_method": client.token_endpoint_auth_method,
            "scope": client.scope,
            "created_at": client.created_at,
            "created_ip": client.created_ip,
            "disabled_at": client.disabled_at,
            "active_connections": counts.get(client.client_id, 0),
        }
        for client in repo.list_clients()
    ]


def list_connections(
    services: Any,
    *,
    active_only: bool = True,
    client_id: str | None = None,
    user_id: int | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    rows = services.oauth_repo.list_connections(
        active_only=active_only,
        client_id=client_id,
        user_id=user_id,
        limit=limit,
    )
    return [
        {
            "family_id": row.family_id,
            "client_id": row.client_id,
            "user_id": row.user_id,
            "username": row.username,
            "scope": row.scope,
            "created_at": row.created_at,
            "expires_at": row.expires_at,
            "revoked_at": row.revoked_at,
            "active": row.active,
        }
        for row in rows
    ]


def revoke_client(services: Any, *, client_id: str) -> int:
    repo = services.oauth_repo
    if repo.get_client(client_id) is None:
        raise OctopError(ErrorCode.NOT_FOUND, "OAuth client not found")
    return int(repo.revoke_client_families(client_id, "revoked_by_admin"))


def disable_client(services: Any, *, client_id: str) -> int:
    repo = services.oauth_repo
    if repo.get_client(client_id) is None:
        raise OctopError(ErrorCode.NOT_FOUND, "OAuth client not found")
    repo.set_client_disabled(client_id, int(time.time()))
    return int(repo.revoke_client_families(client_id, "client_disabled"))


def enable_client(services: Any, *, client_id: str) -> None:
    if not services.oauth_repo.set_client_disabled(client_id, None):
        raise OctopError(ErrorCode.NOT_FOUND, "OAuth client not found")


def revoke_connection(services: Any, *, family_id: str) -> int:
    count = int(services.oauth_repo.revoke_family(family_id, "revoked_by_admin"))
    if count == 0:
        raise OctopError(ErrorCode.NOT_FOUND, "OAuth connection not found")
    return count
