"""Async helpers around AppBudgetRepo daily budget reservations."""

from __future__ import annotations

import asyncio
import logging

from octop.infra.db.repos.app_budget import AppBudgetRepo, AppBudgetReservation
from octop.infra.errors import ErrorCode, OctopError

logger = logging.getLogger(__name__)


async def reserve_app_budget(
    repo: AppBudgetRepo | None,
    *,
    app_id: str,
    tokens: int,
    budget: int,
    source: str = "",
    task_id: str = "",
) -> AppBudgetReservation | None:
    if repo is None or not app_id:
        return None
    try:
        return await asyncio.to_thread(
            repo.reserve,
            app_id=app_id,
            tokens=tokens,
            budget=budget,
            source=source,
            task_id=task_id,
        )
    except OctopError as exc:
        if exc.code is ErrorCode.APP_BUSY:
            from octop.infra.metrics import METRICS  # noqa: PLC0415

            METRICS.inc("app_budget_rejected_total")
        raise
    except Exception:
        from octop.infra.metrics import METRICS  # noqa: PLC0415

        METRICS.inc("quota_db_fail_closed_total")
        raise


async def release_app_budget(
    repo: AppBudgetRepo | None,
    reservation: AppBudgetReservation | None,
) -> None:
    if repo is None or reservation is None:
        return
    try:
        await asyncio.to_thread(repo.release, reservation.reservation_id)
    except Exception:
        logger.warning(
            "failed releasing app budget reservation app=%s reservation=%s",
            reservation.app_id,
            reservation.reservation_id,
            exc_info=True,
        )


__all__ = ["release_app_budget", "reserve_app_budget"]
