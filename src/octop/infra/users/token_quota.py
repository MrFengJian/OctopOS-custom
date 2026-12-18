"""Async helpers around TokenQuotaRepo reservations."""

from __future__ import annotations

import asyncio
import logging
from contextvars import ContextVar
from dataclasses import dataclass

from octop.infra.db.repos.token_quota import TokenQuotaRepo, TokenQuotaReservation
from octop.infra.errors import ErrorCode, OctopError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PendingTurnQuota:
    """A completed agent turn's reservation waiting to settle with its usage row."""

    reservation_id: str
    repo: TokenQuotaRepo


_PENDING_TURN_QUOTA: ContextVar[PendingTurnQuota | None] = ContextVar(
    "octop_pending_turn_quota",
    default=None,
)


def set_pending_turn_quota(repo: TokenQuotaRepo, reservation_id: str) -> None:
    """Hand a finished stream's reservation to the caller's usage recorder."""
    _PENDING_TURN_QUOTA.set(PendingTurnQuota(reservation_id=reservation_id, repo=repo))


def take_pending_turn_quota() -> PendingTurnQuota | None:
    """Consume the pending turn reservation for the current task context."""
    pending = _PENDING_TURN_QUOTA.get()
    if pending is not None:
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
    "release_pending_turn_quota",
    "release_token_quota",
    "reserve_token_quota",
    "set_pending_turn_quota",
    "take_pending_turn_quota",
]
