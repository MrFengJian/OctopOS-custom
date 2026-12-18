"""HA orphan recovery for HITL pauses and their waiting cron runs."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, cast

from octop.infra.db.repos.hitl_pending import HitlPendingRow

logger = logging.getLogger(__name__)

HITL_REAP_INTERVAL_SECONDS = 15.0


async def reap_orphaned_hitl(
    gateway: Any,
    repos: Any,
    *,
    presence_ttl_seconds: int | None = None,
) -> list[HitlPendingRow]:
    """Expire HITL pauses owned by a gone replica; close waiting cron runs; notify users."""
    processor = getattr(gateway, "processor", None)
    coordinator = getattr(processor, "hitl_coordinator", None)
    store = getattr(coordinator, "store", None)
    if store is None or not hasattr(store, "reap_orphaned"):
        return []
    rows = cast(
        "list[HitlPendingRow]",
        await asyncio.to_thread(
            store.reap_orphaned,
            presence_ttl_seconds=presence_ttl_seconds,
        ),
    )
    if not rows:
        return []
    run_repo = getattr(repos, "cron_run_repo", None)
    hub = getattr(gateway, "ws_hub", None)
    for row in rows:
        reason = "owner_instance_lost" if row.status == "interrupted" else "lease_expired"
        if run_repo is not None and hasattr(run_repo, "finish_by_pending"):
            try:
                await asyncio.to_thread(
                    run_repo.finish_by_pending,
                    row.pending_id,
                    status="failed",
                    error=f"hitl approval {row.status}: {reason}",
                )
            except Exception:
                logger.warning(
                    "failed closing cron run for orphaned HITL pending=%s",
                    row.pending_id,
                    exc_info=True,
                )
        if hub is not None:
            frame = {
                "type": "hitl_pending_expired",
                "pending_id": row.pending_id,
                "thread_id": row.thread_id,
                "agent_id": row.agent_id,
                "session_key": row.session_key,
                "status": row.status,
                "reason": reason,
            }
            try:
                await hub.push_to_user(row.user_id, frame)
            except Exception:
                logger.warning(
                    "failed notifying orphaned HITL pending=%s",
                    row.pending_id,
                    exc_info=True,
                )
    logger.info("reaped %d orphaned HITL pending card(s)", len(rows))
    return rows


__all__ = ["HITL_REAP_INTERVAL_SECONDS", "reap_orphaned_hitl"]
