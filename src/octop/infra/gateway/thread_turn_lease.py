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
AGENT_TURN_KEY_PREFIX = "agent_turn:"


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


def agent_turn_key(agent_id: str) -> str:
    aid = agent_id.strip()
    if not aid:
        raise ValueError("agent_id is required for an agent turn lease")
    return f"{AGENT_TURN_KEY_PREFIX}{aid}"


class ThreadTurnLease:
    """Held thread (and HA agent) turn lease with a background renewal heartbeat."""

    def __init__(
        self,
        manager: ThreadTurnLeaseManager,
        *,
        thread_id: str,
        key: str,
        agent_key: str | None = None,
        token: str,
        on_lost: Callable[[], None] | None = None,
        label: str | None = None,
    ) -> None:
        self._manager = manager
        self.thread_id = thread_id
        self._label = label or thread_id
        self._key = key
        self._agent_key = agent_key
        self._keys = (key, agent_key) if agent_key else (key,)
        self._token = token
        self._on_lost = on_lost
        self.lost = False
        self._released = False
        self._task: asyncio.Task[None] | None = None

    @property
    def held(self) -> bool:
        """True while this object still owns its lease and has not been released."""
        return not self._released and not self.lost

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
                renewed = True
                for key in self._keys:
                    if not await asyncio.to_thread(
                        self._manager.renew,
                        key,
                        self._token,
                    ):
                        renewed = False
                        break
            except asyncio.CancelledError:
                raise
            except Exception:
                from octop.infra.metrics import METRICS  # noqa: PLC0415

                METRICS.inc("lease_renewal_failures_total")
                logger.warning(
                    "turn lease heartbeat failed for %s",
                    self._label,
                    exc_info=True,
                )
                continue
            if not renewed:
                from octop.infra.metrics import METRICS  # noqa: PLC0415

                METRICS.inc("thread_turn_lease_lost_total")
                self.lost = True
                logger.warning("turn lease lost for %s", self._label)
                callback = self._on_lost
                if callback is not None:
                    try:
                        callback()
                    except Exception:
                        logger.warning(
                            "turn lease on_lost callback failed for %s",
                            self._label,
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
        for key in self._keys:
            try:
                await asyncio.to_thread(self._manager.release, key, self._token)
            except Exception:
                logger.warning(
                    "turn lease release failed key=%s owner=%s",
                    key,
                    self._label,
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
        agent_id: str | None = None,
        on_lost: Callable[[], None] | None = None,
    ) -> ThreadTurnLease:
        key = thread_turn_key(thread_id)
        agent_key: str | None = None
        if agent_id:
            from octop.infra.ha import ha_enabled  # noqa: PLC0415

            if ha_enabled():
                agent_key = agent_turn_key(agent_id)
        token = f"{self._instance_id}:{uuid.uuid4().hex}"
        claimed_keys: list[str] = []
        try:
            if agent_key:
                claimed = await asyncio.to_thread(
                    self._ha.claim_job,
                    agent_key,
                    token,
                    lease_seconds=self._lease_seconds,
                )
                if not claimed:
                    raise ThreadTurnBusy(thread_id)
                claimed_keys.append(agent_key)
            claimed = await asyncio.to_thread(
                self._ha.claim_job,
                key,
                token,
                lease_seconds=self._lease_seconds,
            )
            if not claimed:
                raise ThreadTurnBusy(thread_id)
            claimed_keys.append(key)
        except BaseException:
            for held in reversed(claimed_keys):
                try:
                    await asyncio.to_thread(self._ha.release_job, held, token)
                except Exception:
                    logger.warning("failed releasing partial turn lease key=%s", held)
            raise
        lease = ThreadTurnLease(
            self,
            thread_id=thread_id,
            key=key,
            agent_key=agent_key,
            token=token,
            on_lost=on_lost,
        )
        lease.start_heartbeat()
        return lease

    async def is_busy(self, thread_id: str, *, agent_id: str | None = None) -> bool:
        key = thread_turn_key(thread_id)
        if await asyncio.to_thread(self._ha.job_live, key):
            return True
        if agent_id:
            from octop.infra.ha import ha_enabled  # noqa: PLC0415

            if ha_enabled() and await asyncio.to_thread(
                self._ha.job_live, agent_turn_key(agent_id)
            ):
                return True
        return False

    def live_owner_instance(self, thread_id: str) -> str | None:
        """Return the replica instance id holding this thread's turn lease, if live."""
        key = thread_turn_key(thread_id)
        if not self._ha.job_live(key):
            return None
        owner = self._ha.job_owner(key)
        if not owner or ":" not in owner:
            return None
        return owner.split(":", 1)[0]


__all__ = [
    "AGENT_TURN_KEY_PREFIX",
    "THREAD_TURN_KEY_PREFIX",
    "ThreadTurnBusy",
    "ThreadTurnLease",
    "ThreadTurnLeaseManager",
    "agent_turn_key",
    "thread_turn_key",
]
