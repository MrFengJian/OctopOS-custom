"""Health probes: legacy liveness, liveness (no deps) and readiness (no auth)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from octop.api.deps import get_server

router = APIRouter()


@router.get("", summary="Health check")
async def health(server: Any = Depends(get_server)) -> dict[str, Any]:
    """Liveness probe: minimal availability status and process start timestamp. No auth required."""
    return {
        "ok": True,
        "started_at": server._started_at,
        "db": server.database_bound,
    }


@router.get("/live", summary="Liveness probe")
async def health_live() -> dict[str, Any]:
    """Always 200 while the process is alive; must not touch the DB or server state."""
    return {"ok": True}


def _not_ready(reason: str, detail: str = "") -> JSONResponse:
    from octop.infra.metrics_prometheus import set_readiness_state  # noqa: PLC0415

    set_readiness_state(False, reason)
    body: dict[str, Any] = {"ok": False, "reason": reason}
    if detail:
        body["detail"] = detail
    return JSONResponse(status_code=503, content=body)


@router.get("/ready", summary="Readiness probe")
async def health_ready(request: Request) -> Any:
    """200 when the server booted, the DB is reachable and schemas are at least this build's.

    A shared database may be newer than an old replica during a rolling upgrade;
    migrations are additive/backward-compatible, so ``current >= expected`` is
    ready while ``current < expected`` means this build still has migrations to run.
    """
    server = getattr(request.app.state, "octop_server", None)
    if server is None or not getattr(server, "_started", False):
        return _not_ready("starting")
    root = getattr(getattr(server, "paths", None), "root", None)
    marker = Path(root) / ".maintenance" if root is not None else None
    if getattr(server, "is_draining", False) is True or (marker is not None and marker.exists()):
        detail = str(getattr(server, "_draining_reason", "") or "")
        if not detail and marker is not None and marker.exists():
            detail = "maintenance marker file present"
        return _not_ready("draining", detail or "replica is draining for maintenance")
    if not server.database_bound or server.services is None or server.app_runtime is None:
        return _not_ready("database_not_bound")

    db = server.services.db

    def ping() -> None:
        with db.connect() as conn:
            conn.execute("SELECT 1").fetchone()

    try:
        await asyncio.wait_for(asyncio.to_thread(ping), timeout=2.0)
    except Exception:
        return _not_ready("database_unreachable")

    try:
        from octop.infra.db.migrate import (  # noqa: PLC0415
            current_core_schema_version,
            max_core_schema_version,
        )
        from octop.infra.db.octopos_migrations import (  # noqa: PLC0415
            current_version,
            max_discovered_version,
        )

        core_ok = current_core_schema_version(db) >= max_core_schema_version(db.dialect)
        fork_ok = current_version(db) >= max_discovered_version(db.dialect)
    except Exception:
        return _not_ready("schema_unavailable")
    if not (core_ok and fork_ok):
        return _not_ready("schema_mismatch")

    checker = getattr(server, "ha_checker", None)
    if checker is not None:
        try:
            report = await asyncio.wait_for(
                asyncio.to_thread(checker.validate, probe=True),
                timeout=6.0,
            )
        except Exception:
            return _not_ready("ha_config_unavailable")
        if not report.ok:
            return _not_ready(report.reason, report.detail)
        from octop.infra.metrics_prometheus import set_readiness_state  # noqa: PLC0415

        set_readiness_state(True)
        if report.warnings:
            return {"ok": True, "warnings": list(report.warnings)}
    from octop.infra.metrics_prometheus import set_readiness_state  # noqa: PLC0415

    set_readiness_state(True)
    return {"ok": True}
