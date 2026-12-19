"""Async helpers around TokenQuotaRepo reservations."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from octop.infra.db.repos.token_quota import TokenQuotaRepo, TokenQuotaReservation
from octop.infra.errors import ErrorCode, OctopError

logger = logging.getLogger(__name__)


RESERVATION_RENEW_SECONDS = 30.0


@dataclass(frozen=True)
class PendingTurnQuota:
    """A completed agent turn's reservation waiting to settle with its usage row."""

    reservation_id: str
    repo: TokenQuotaRepo
    thread_id: str = ""


_PENDING_TURN_QUOTA: ContextVar[PendingTurnQuota | None] = ContextVar(
    "octop_pending_turn_quota",
    default=None,
)


def set_pending_turn_quota(
    repo: TokenQuotaRepo,
    reservation_id: str,
    *,
    thread_id: str = "",
) -> None:
    """Hand a finished stream's reservation to the same turn's usage recorder.

    ``thread_id`` scopes the handoff: a child task or another concurrent turn
    calling ``take_pending_turn_quota(thread_id=...)`` cannot settle a
    reservation that belongs to a different thread.
    """
    _PENDING_TURN_QUOTA.set(
        PendingTurnQuota(
            reservation_id=reservation_id,
            repo=repo,
            thread_id=str(thread_id or ""),
        )
    )


def take_pending_turn_quota(*, thread_id: str | None = None) -> PendingTurnQuota | None:
    """Consume the pending turn reservation for the current task context."""
    pending = _PENDING_TURN_QUOTA.get()
    if pending is None:
        return None
    if thread_id and pending.thread_id and pending.thread_id != thread_id:
        return None
    _PENDING_TURN_QUOTA.set(None)
    return pending


async def release_pending_turn_quota(pending: PendingTurnQuota | None = None) -> None:
    """Release an unconsumed turn reservation (no-op when already settled)."""
    item = pending if pending is not None else take_pending_turn_quota()
    if item is None:
        return
    try:
        await asyncio.to_thread(item.repo.release, item.reservation_id)
    except Exception:
        logger.warning(
            "failed releasing pending turn token quota reservation reservation=%s",
            item.reservation_id,
            exc_info=True,
        )


@asynccontextmanager
async def reservation_heartbeat(
    repo: Any | None,
    reservation_id: str | None,
    *,
    interval_seconds: float = RESERVATION_RENEW_SECONDS,
    ttl_seconds: int | None = None,
) -> AsyncIterator[None]:
    """Renew a live quota reservation while a long model/turn call is running.

    ``repo`` is any reservation repository with ``renew(reservation_id, ...)``
    (token quota or app daily budget). Expiry remains the crash fence; a
    normally running turn keeps its hold alive instead of expiring at 600s.
    """
    if repo is None or not reservation_id:
        yield
        return

    async def _beat() -> None:
        while True:
            await asyncio.sleep(max(0.05, float(interval_seconds)))
            try:
                if ttl_seconds is None:
                    renewed = await asyncio.to_thread(repo.renew, reservation_id)
                else:
                    renewed = await asyncio.to_thread(
                        repo.renew, reservation_id, ttl_seconds=ttl_seconds
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "failed renewing quota reservation reservation=%s",
                    reservation_id,
                    exc_info=True,
                )
                continue
            if not renewed:
                logger.warning(
                    "quota reservation is no longer active reservation=%s",
                    reservation_id,
                )
                return

    task = asyncio.create_task(_beat(), name="quota-reservation-heartbeat")
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def reserve_token_quota(
    repo: TokenQuotaRepo | None,
    *,
    user_id: int,
    tokens: int | None = None,
    source: str = "",
) -> TokenQuotaReservation | None:
    if repo is None or user_id <= 0:
        return None
    try:
        return await asyncio.to_thread(
            repo.reserve,
            user_id=user_id,
            tokens=tokens,
            source=source,
        )
    except OctopError as exc:
        if exc.code is ErrorCode.TOKEN_QUOTA_EXCEEDED:
            from octop.infra.metrics import METRICS  # noqa: PLC0415

            METRICS.inc("token_quota_rejected_total")
        raise
    except Exception:
        from octop.infra.metrics import METRICS  # noqa: PLC0415

        METRICS.inc("quota_db_fail_closed_total")
        raise


async def release_token_quota(
    repo: TokenQuotaRepo | None,
    reservation: TokenQuotaReservation | None,
) -> None:
    if repo is None or reservation is None:
        return
    try:
        await asyncio.to_thread(repo.release, reservation.reservation_id)
    except Exception:
        logger.warning(
            "failed releasing token quota reservation user=%s reservation=%s",
            reservation.user_id,
            reservation.reservation_id,
            exc_info=True,
        )


__all__ = [
    "PendingTurnQuota",
    "RESERVATION_RENEW_SECONDS",
    "release_pending_turn_quota",
    "release_token_quota",
    "reservation_heartbeat",
    "reserve_token_quota",
    "set_pending_turn_quota",
    "take_pending_turn_quota",
]
