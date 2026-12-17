"""Async helpers around TokenQuotaRepo reservations."""

from __future__ import annotations

import asyncio
import logging

from octop.infra.db.repos.token_quota import TokenQuotaRepo, TokenQuotaReservation

logger = logging.getLogger(__name__)


async def reserve_token_quota(
    repo: TokenQuotaRepo | None,
    *,
    user_id: int,
    tokens: int | None = None,
    source: str = "",
) -> TokenQuotaReservation | None:
    if repo is None or user_id <= 0:
        return None
    return await asyncio.to_thread(
        repo.reserve,
        user_id=user_id,
        tokens=tokens,
        source=source,
    )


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


__all__ = ["release_token_quota", "reserve_token_quota"]
