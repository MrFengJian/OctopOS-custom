"""Cross-replica single-flight lease for one conversation turn.

Reuses the existing ``job_claims`` table (migration 053) and its DB-clock
claim/renew/release helpers. The lease owner is a unique ``instance:token``
string so a stale owner cannot renew or release a newer holder's lease.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from typing import Any

from octop.infra.db.lease import LEASE_SECONDS, RENEW_SECONDS
from octop.infra.db.repos.ha_state import HaStateRepo

logger = logging.getLogger(__name__)

THREAD_TURN_KEY_PREFIX = "thread_turn:"


class ThreadTurnBusy(Exception):
    """Another replica or turn already holds the thread's turn lease."""

    def __init__(self, thread_id: str) -> None:
        super().__init__(f"thread {thread_id!r} is already running a turn")
        self.thread_id = thread_id


def thread_turn_key(thread_id: str) -> str:
    tid = thread_id.strip()
    if not tid:
        raise ValueError("thread_id is required for a thread turn lease")
    return f"{THREAD_TURN_KEY_PREFIX}{tid}"


class ThreadTurnLease:
    """Held thread turn lease with a background renewal heartbeat."""

    def __init__(
        self,
        manager: ThreadTurnLeaseManager,
        *,
        thread_id: str,
        key: str,
        token: str,
        on_lost: Callable[[], None] | None = None,
    ) -> None:
        self._manager = manager
        self.thread_id = thread_id
        self._key = key
        self._token = token
        self._on_lost = on_lost
        self.lost = False
        self._released = False
        self._task: asyncio.Task[None] | None = None

    def start_heartbeat(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(
                self._heartbeat(),
                name=f"thread-turn-heartbeat-{self.thread_id}",
            )

    async def _heartbeat(self) -> None:
        while not self._released:
            await asyncio.sleep(self._manager.renew_seconds)
            if self._released:
                return
            try:
                renewed = await asyncio.to_thread(
                    self._manager.renew,
                    self._key,
                    self._token,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "thread turn lease heartbeat failed thread=%s",
                    self.thread_id,
                    exc_info=True,
                )
                continue
            if not renewed:
                self.lost = True
                logger.warning("thread turn lease lost thread=%s", self.thread_id)
                callback = self._on_lost
                if callback is not None:
                    try:
                        callback()
                    except Exception:
                        logger.warning(
                            "thread turn lease on_lost callback failed thread=%s",
                            self.thread_id,
                            exc_info=True,
                        )
                return

    async def release(self) -> None:
        if self._released:
            return
        self._released = True
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.debug("thread turn heartbeat task ended with error", exc_info=True)
        try:
            await asyncio.to_thread(self._manager.release, self._key, self._token)
        except Exception:
            logger.warning(
                "thread turn lease release failed thread=%s",
                self.thread_id,
                exc_info=True,
            )


class ThreadTurnLeaseManager:
    def __init__(
        self,
        *,
        db: Any,
        instance_id: str,
        lease_seconds: int = LEASE_SECONDS,
        renew_seconds: float = RENEW_SECONDS,
    ) -> None:
        self._db = db
        self._instance_id = instance_id
        self._lease_seconds = max(1, int(lease_seconds))
        self.renew_seconds = max(0.05, float(renew_seconds))
        self._ha = HaStateRepo(db)

    def renew(self, key: str, token: str) -> bool:
        return self._ha.renew_job(key, token, lease_seconds=self._lease_seconds)

    def release(self, key: str, token: str) -> bool:
        return self._ha.release_job(key, token)

    async def acquire(
        self,
        thread_id: str,
        *,
        on_lost: Callable[[], None] | None = None,
    ) -> ThreadTurnLease:
        key = thread_turn_key(thread_id)
        token = f"{self._instance_id}:{uuid.uuid4().hex}"
        claimed = await asyncio.to_thread(
            self._ha.claim_job,
            key,
            token,
            lease_seconds=self._lease_seconds,
        )
        if not claimed:
            raise ThreadTurnBusy(thread_id)
        lease = ThreadTurnLease(
            self,
            thread_id=thread_id,
            key=key,
            token=token,
            on_lost=on_lost,
        )
        lease.start_heartbeat()
        return lease

    async def is_busy(self, thread_id: str) -> bool:
        key = thread_turn_key(thread_id)
        return await asyncio.to_thread(self._ha.job_live, key)


__all__ = [
    "THREAD_TURN_KEY_PREFIX",
    "ThreadTurnBusy",
    "ThreadTurnLease",
    "ThreadTurnLeaseManager",
    "thread_turn_key",
]
