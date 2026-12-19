"""Admin overview/audit/metrics router."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from octop.api.deps import get_server, require_metrics_access, require_permission

logger = logging.getLogger(__name__)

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


class InstanceMetricsOut(BaseModel):
    instance_id: str
    role: str
    version: str
    started_at: int
    updated_at: int
    metrics: dict[str, int]
    local: bool = False


class ClusterMetricsOut(BaseModel):
    aggregated: dict[str, int] = Field(
        description="Cluster-wide counters; gauges are the max across live replicas."
    )
    instances: list[InstanceMetricsOut]
    local_instance_id: str
    ttl_seconds: int = Field(
        description="Seconds a replica snapshot stays live without a successful flush."
    )


def _local_instance_snapshot(server: Any, snapshot: dict[str, int]) -> dict[str, Any]:
    from octop import __version__  # noqa: PLC0415
    from octop.infra.ha import ha_enabled  # noqa: PLC0415

    now = int(time.time())
    return {
        "instance_id": server.instance_id,
        "role": "ha" if ha_enabled() else "single",
        "version": __version__,
        "started_at": int(getattr(server, "_started_at", None) or now),
        "updated_at": now,
        "metrics": dict(snapshot),
        "local": True,
    }


async def _collect_metrics(server: Any) -> tuple[dict[str, int], list[dict[str, Any]], int]:
    from octop.infra.metrics import METRICS  # noqa: PLC0415

    METRICS.set("agent_active", len(server.app_runtime.agent_registry.list_rows()))
    reporter = getattr(server, "metrics_reporter", None)
    services = getattr(server, "services", None)
    db = getattr(services, "db", None)
    if reporter is None or db is None or getattr(db, "dialect", None) != "postgresql":
        snapshot = METRICS.snapshot()
        return snapshot, [_local_instance_snapshot(server, snapshot)], 0
    try:
        aggregated, instances = await asyncio.to_thread(reporter.cluster_view)
    except Exception:  # noqa: BLE001 - admin metrics should stay available on DB errors
        logger.warning("cluster metrics aggregation failed", exc_info=True)
        snapshot = METRICS.snapshot()
        return snapshot, [_local_instance_snapshot(server, snapshot)], 0
    rows = [
        InstanceMetricsOut(
            instance_id=item.instance_id,
            role=item.role,
            version=item.version,
            started_at=item.started_at,
            updated_at=item.updated_at,
            metrics=item.metrics,
            local=item.instance_id == server.instance_id,
        ).model_dump()
        for item in instances
    ]
    return aggregated, rows, int(reporter.ttl_seconds)


@router.get("/metrics", summary="Cluster metrics snapshot")
async def metrics(
    _: Any = Depends(require_permission("admin_console")), server: Any = Depends(get_server)
) -> dict[str, int]:
    """Return cluster-wide counter totals and live gauge maxima (admin only)."""
    assert server.app_runtime is not None
    snapshot, _instances, _ttl = await _collect_metrics(server)
    return snapshot


@router.get(
    "/metrics/prometheus",
    summary="Prometheus metrics export",
    response_class=PlainTextResponse,
)
async def metrics_prometheus(
    _: Any = Depends(require_metrics_access), server: Any = Depends(get_server)
) -> PlainTextResponse:
    """Export this replica's metrics in Prometheus text format.

    Accepts an admin JWT (``admin_console``) or the read-only
    ``OCTOP_METRICS_TOKEN`` bearer token.
    """
    from octop import __version__  # noqa: PLC0415
    from octop.infra.ha import ha_enabled  # noqa: PLC0415
    from octop.infra.metrics import METRICS  # noqa: PLC0415
    from octop.infra.metrics_prometheus import build_prometheus_text  # noqa: PLC0415

    assert server.app_runtime is not None
    METRICS.set("agent_active", len(server.app_runtime.agent_registry.list_rows()))
    services = getattr(server, "services", None)
    db = getattr(services, "db", None)
    text = await asyncio.to_thread(
        build_prometheus_text,
        instance_id=server.instance_id,
        role="ha" if ha_enabled() else "single",
        version=__version__,
        db=db,
    )
    return PlainTextResponse(
        text,
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


@router.get(
    "/metrics/instances",
    response_model=ClusterMetricsOut,
    summary="Metrics by replica",
)
async def metrics_instances(
    _: Any = Depends(require_permission("admin_console")), server: Any = Depends(get_server)
) -> ClusterMetricsOut:
    """Return the aggregated snapshot plus each live replica's own counters/gauges."""
    assert server.app_runtime is not None
    aggregated, instances, ttl_seconds = await _collect_metrics(server)
    return ClusterMetricsOut(
        aggregated=aggregated,
        instances=[InstanceMetricsOut.model_validate(item) for item in instances],
        local_instance_id=server.instance_id,
        ttl_seconds=ttl_seconds,
    )


class MaintenanceModeBody(BaseModel):
    enabled: bool = Field(description="True enters maintenance (drain) mode; false resumes.")
    reason: str = Field(default="", description="Optional operator note recorded in the audit log.")


@router.get("/maintenance", summary="Maintenance (drain) mode status")
async def get_maintenance(
    _: Any = Depends(require_permission("admin_console")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    """Whether this replica is in maintenance mode and therefore not ready."""
    return {
        "enabled": bool(getattr(server, "is_draining", False)),
        "reason": str(getattr(server, "_draining_reason", "") or ""),
        "instance_id": server.instance_id,
    }


@router.post("/maintenance", summary="Enable or disable maintenance (drain) mode")
async def set_maintenance(
    body: MaintenanceModeBody,
    _: Any = Depends(require_permission("admin_console")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    """Drain one replica: readiness turns 503 and it rejects new chat turns."""
    from octop.infra.db.repos.audit import ACTOR_ADMIN  # noqa: PLC0415

    server.set_draining(body.enabled, reason=body.reason)
    if server.services is not None and hasattr(server.services, "audit_repo"):
        server.services.audit_repo.write(
            actor=ACTOR_ADMIN,
            action="admin.maintenance",
            target=server.instance_id,
            payload=f"enabled={bool(body.enabled)} reason={body.reason.strip()}",
        )
    return {
        "ok": True,
        "enabled": bool(getattr(server, "is_draining", False)),
        "reason": str(getattr(server, "_draining_reason", "") or ""),
        "instance_id": server.instance_id,
    }
