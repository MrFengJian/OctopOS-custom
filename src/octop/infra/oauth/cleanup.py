"""Retention cleanup for OAuth and apps-portal one-time credentials."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from octop.infra.cron.manager import CronManager

logger = logging.getLogger(__name__)

AUTH_CODE_RETENTION_SECONDS = 24 * 3600
REFRESH_EXPIRED_RETENTION_SECONDS = 24 * 3600
REFRESH_REVOKED_RETENTION_SECONDS = 30 * 24 * 3600
PORTAL_LINK_RETENTION_SECONDS = 24 * 3600

OAUTH_CLEANUP_JOB_ID = "octop_oauth_cleanup"


def purge_expired_oauth_artifacts(services: Any, *, now: int | None = None) -> dict[str, int]:
    """Delete expired authorization codes, stale refresh tokens and portal links."""
    current = int(time.time()) if now is None else int(now)
    counts = {
        "authorization_codes": services.oauth_repo.delete_expired_codes(
            before=current - AUTH_CODE_RETENTION_SECONDS
        ),
        "refresh_tokens": services.oauth_repo.delete_stale_refresh_tokens(
            expired_before=current - REFRESH_EXPIRED_RETENTION_SECONDS,
            revoked_before=current - REFRESH_REVOKED_RETENTION_SECONDS,
        ),
        "portal_links": services.apps_portal_link_repo.delete_expired(
            before=current - PORTAL_LINK_RETENTION_SECONDS
        ),
    }
    return counts


def install_oauth_cleanup_job(cron_manager: CronManager, *, services: Any) -> None:
    """Purge expired OAuth/portal credentials once a day."""

    async def _run() -> None:
        counts = await asyncio.to_thread(purge_expired_oauth_artifacts, services)
        if any(counts.values()):
            logger.info("purged expired OAuth artifacts: %s", counts)

    cron_manager.schedule_system_job(
        OAUTH_CLEANUP_JOB_ID,
        trigger="cron:45 3 * * *",
        func=_run,
    )
