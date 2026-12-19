"""Login-record retention cleanup job (process-level CronManager job)."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from octop.infra.cron.manager import CronManager
    from octop.infra.users.manager import UserManager

logger = logging.getLogger(__name__)

LOGIN_RECORD_CLEANUP_JOB_ID = "octop_login_record_cleanup"


def install_login_record_cleanup_job(
    cron_manager: CronManager,
    *,
    user_manager: UserManager,
) -> None:
    """Purge login records past the retention window once a day."""

    async def _run() -> None:
        deleted = await asyncio.to_thread(user_manager.purge_expired_login_records)
        if deleted:
            logger.info("purged %d expired login records", deleted)

    cron_manager.schedule_system_job(
        LOGIN_RECORD_CLEANUP_JOB_ID,
        trigger="cron:30 3 * * *",
        func=_run,
    )
