"""Cross-replica owner command bus for turn cancellation and HITL resume."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from octop.infra.db.repos.replica_commands import ReplicaCommandRepo, ReplicaCommandRow
from octop.infra.instance import PRESENCE_TTL_SECONDS

logger = logging.getLogger(__name__)

CMD_CANCEL_TURN = "cancel_turn"
CMD_HITL_RESUME = "hitl_resume"

REPLICA_COMMAND_TTL_SECONDS = 60
REPLICA_COMMAND_RETENTION_SECONDS = 600
REPLICA_COMMAND_MAX_CLAIMED_SECONDS = 3600
REPLICA_COMMAND_POLL_SECONDS = 0.25
REPLICA_COMMAND_EVENT_POLL_SECONDS = 0.05
REPLICA_COMMAND_EVENT_TIMEOUT_SECONDS = 300.0


class ReplicaCommandBus:
    """Poll commands targeted at this instance and relay streamed events back."""

    def __init__(
        self,
        *,
        repo: ReplicaCommandRepo,
        instance_id: str,
        db: Any | None = None,
        poll_seconds: float = REPLICA_COMMAND_POLL_SECONDS,
        event_poll_seconds: float = REPLICA_COMMAND_EVENT_POLL_SECONDS,
        event_timeout_seconds: float = REPLICA_COMMAND_EVENT_TIMEOUT_SECONDS,
    ) -> None:
        self._repo = repo
        self._db = db
        self.instance_id = str(instance_id)
        self._poll_seconds = max(0.02, float(poll_seconds))
        self._event_poll_seconds = max(0.01, float(event_poll_seconds))
        self._event_timeout_seconds = max(1.0, float(event_timeout_seconds))
        self._handlers: dict[str, Callable[[ReplicaCommandRow], Awaitable[None]]] = {}
        self._last_purge = 0.0

    def register(
        self,
        kind: str,
        handler: Callable[[ReplicaCommandRow], Awaitable[None]],
    ) -> None:
        self._handlers[kind] = handler

    async def enqueue(
        self,
        kind: str,
        target_instance_id: str,
        payload: dict[str, Any],
        *,
        ttl_seconds: int = REPLICA_COMMAND_TTL_SECONDS,
    ) -> str:
        command_id = uuid.uuid4().hex
        await asyncio.to_thread(
            self._repo.enqueue,
            command_id=command_id,
            kind=kind,
            target_instance_id=str(target_instance_id),
            payload_json=json.dumps(payload, ensure_ascii=False, default=str),
            ttl_seconds=ttl_seconds,
        )
        return command_id

    async def append_event(
        self,
        command_id: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> int:
        return await asyncio.to_thread(
            self._repo.append_event,
            command_id,
            event_type=event_type,
            payload_json=json.dumps(payload, ensure_ascii=False, default=str),
        )

    async def get(self, command_id: str) -> ReplicaCommandRow | None:
        return await asyncio.to_thread(self._repo.get, command_id)

    def _owner_alive(self, instance_id: str) -> bool:
        if self._db is None:
            return True
        try:
            from octop.infra.db.repos.ha_state import HaStateRepo  # noqa: PLC0415

            return HaStateRepo(self._db).presence_alive(
                instance_id,
                ttl_seconds=PRESENCE_TTL_SECONDS,
            )
        except Exception:
            return True

    async def run_forever(self) -> None:
        while True:
            try:
                await self._maybe_purge()
                row = await asyncio.to_thread(self._repo.claim_next, self.instance_id)
                if row is None:
                    await asyncio.sleep(self._poll_seconds)
                    continue
                handler = self._handlers.get(row.kind)
                if handler is None:
                    await asyncio.to_thread(
                        self._repo.mark_failed,
                        row.command_id,
                        f"unknown command kind {row.kind!r}",
                    )
                    continue
                try:
                    await handler(row)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.exception(
                        "replica command failed id=%s kind=%s",
                        row.command_id,
                        row.kind,
                    )
                    await asyncio.to_thread(self._repo.mark_failed, row.command_id, str(exc))
                else:
                    await asyncio.to_thread(self._repo.mark_done, row.command_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("replica command loop error", exc_info=True)
                await asyncio.sleep(self._poll_seconds)

    async def _maybe_purge(self) -> None:
        now = time.monotonic()
        if now - self._last_purge < 60.0:
            return
        self._last_purge = now
        try:
            await asyncio.to_thread(
                self._repo.fail_orphaned,
                presence_ttl_seconds=PRESENCE_TTL_SECONDS,
                max_claimed_seconds=REPLICA_COMMAND_MAX_CLAIMED_SECONDS,
            )
            await asyncio.to_thread(
                self._repo.purge_expired,
                retention_seconds=REPLICA_COMMAND_RETENTION_SECONDS,
            )
        except Exception:
            logger.debug("replica command purge failed", exc_info=True)

    async def iter_events(
        self,
        command_id: str,
        *,
        after_seq: int = 0,
        timeout_seconds: float | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield command events until the command terminates or times out."""
        timeout = self._event_timeout_seconds if timeout_seconds is None else timeout_seconds
        deadline = time.monotonic() + max(0.1, float(timeout))
        seq = max(0, int(after_seq))
        last_presence_check = 0.0
        missing_owner_checks = 0
        while True:
            events = await asyncio.to_thread(
                self._repo.list_events,
                command_id,
                after_seq=seq,
            )
            for event in events:
                seq = event.seq
                try:
                    payload = json.loads(event.payload_json)
                except (TypeError, ValueError):
                    continue
                if isinstance(payload, dict):
                    yield payload
            row = await asyncio.to_thread(self._repo.get, command_id)
            if row is None:
                yield {"type": "error", "message": "replica command not found"}
                return
            if row.status in {"done", "failed"}:
                # Drain events appended before the terminal status write.
                events = await asyncio.to_thread(
                    self._repo.list_events,
                    command_id,
                    after_seq=seq,
                )
                for event in events:
                    seq = event.seq
                    try:
                        payload = json.loads(event.payload_json)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(payload, dict):
                        yield payload
                if row.status == "failed" and row.error:
                    yield {
                        "type": "error",
                        "message": f"replica command failed: {row.error}",
                    }
                return
            now = time.monotonic()
            if now >= deadline:
                yield {
                    "type": "error",
                    "message": "replica command timed out waiting for owner",
                }
                return
            if row.status == "pending" and time.time() > row.expires_at:
                await asyncio.to_thread(
                    self._repo.mark_failed,
                    command_id,
                    "command expired before claim",
                )
                yield {
                    "type": "error",
                    "message": "owner replica unavailable for command",
                }
                return
            if self._db is not None and now - last_presence_check >= 1.0:
                last_presence_check = now
                if self._owner_alive(row.target_instance_id):
                    missing_owner_checks = 0
                else:
                    missing_owner_checks += 1
                    if missing_owner_checks >= 2:
                        await asyncio.to_thread(
                            self._repo.mark_failed,
                            command_id,
                            "owner replica is no longer alive",
                        )
                        yield {
                            "type": "error",
                            "message": "owner replica is no longer alive",
                        }
                        return
            await asyncio.sleep(self._event_poll_seconds)


__all__ = [
    "CMD_CANCEL_TURN",
    "CMD_HITL_RESUME",
    "REPLICA_COMMAND_EVENT_POLL_SECONDS",
    "REPLICA_COMMAND_EVENT_TIMEOUT_SECONDS",
    "REPLICA_COMMAND_MAX_CLAIMED_SECONDS",
    "REPLICA_COMMAND_POLL_SECONDS",
    "REPLICA_COMMAND_RETENTION_SECONDS",
    "REPLICA_COMMAND_TTL_SECONDS",
    "ReplicaCommandBus",
]
