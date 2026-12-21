"""User-facing OAuth connection listing and revocation."""

from __future__ import annotations

from typing import Any

from octop.infra.errors import ErrorCode, OctopError


def list_user_connections(
    services: Any,
    *,
    user_id: int,
    limit: int = 100,
) -> list[dict[str, Any]]:
    repo = services.oauth_repo
    rows = repo.list_connections(active_only=True, user_id=user_id, limit=limit)
    if not rows:
        return []
    clients = {client.client_id: client for client in repo.list_clients()}
    result: list[dict[str, Any]] = []
    for row in rows:
        client = clients.get(row.client_id)
        client_name = client.client_name if client and client.client_name else row.client_id
        result.append(
            {
                "family_id": row.family_id,
                "client_id": row.client_id,
                "client_name": client_name,
                "scope": row.scope,
                "created_at": row.created_at,
                "expires_at": row.expires_at,
            }
        )
    return result


def revoke_user_connection(services: Any, *, user_id: int, family_id: str) -> int:
    count = int(
        services.oauth_repo.revoke_user_family(
            family_id,
            user_id,
            "revoked_by_user",
        )
    )
    if count == 0:
        raise OctopError(ErrorCode.NOT_FOUND, "OAuth connection not found")
    return count
