"""Cross-replica WebSocket frame relay over PostgreSQL LISTEN/NOTIFY + polling.

Publisher path: local hub delivery is unchanged; on PostgreSQL the hub also
appends a short-lived ``realtime_frames`` row and emits a notification that
carries only the row id. Each replica keeps a dedicated LISTEN connection in a
daemon thread; notifications are just wakeups that make the polling loop drain
new rows immediately. The loop also polls every ``POLL_SECONDS`` as a fallback
when LISTEN is unavailable or disconnected.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
from collections import OrderedDict
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from octop.infra.db.repos.realtime import REALTIME_CHANNEL, RealtimeFrameRepo, RealtimeFrameRow

if TYPE_CHECKING:
    from octop.infra.gateway.ws.ws_hub import WebSocketHub

logger = logging.getLogger(__name__)

POLL_SECONDS = 3.0
RETENTION_SECONDS = 120
BATCH_LIMIT = 200
LISTEN_TIMEOUT_SECONDS = 0.5
LISTEN_RETRY_SECONDS = 5.0
SEEN_FRAMES_LIMIT = 4096


class RealtimeRelay:
    def __init__(
        self,
        *,
        repo: RealtimeFrameRepo,
        hub: WebSocketHub,
        instance_id: str,
        conninfo: str | None = None,
        poll_seconds: float = POLL_SECONDS,
        retention_seconds: int = RETENTION_SECONDS,
        connect_timeout_seconds: float = 5.0,
        listen_retry_seconds: float = LISTEN_RETRY_SECONDS,
        application_name: str = "octop-realtime-relay",
    ) -> None:
        self._repo = repo
        self._hub = hub
        self._instance_id = instance_id
        self._conninfo = conninfo
        self._poll_seconds = max(0.05, float(poll_seconds))
        self._retention_seconds = max(1, int(retention_seconds))
        self._connect_timeout_seconds = max(1, int(round(float(connect_timeout_seconds))))
        self._listen_retry_seconds = max(0.05, float(listen_retry_seconds))
        self._application_name = str(application_name or "octop-realtime-relay")
        self._task: asyncio.Task[None] | None = None
        self._listen_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._listening = threading.Event()
        self._wake: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._last_id = 0
        self._sequence_watermark = 0
        self._seen: OrderedDict[tuple[int, int, str, str, str, str], None] = OrderedDict()
        self._pending: list[tuple[str, str, str, str, asyncio.Future[None]]] = []
        self._flush_task: asyncio.Task[None] | None = None

    def replace_repo(self, repo: RealtimeFrameRepo) -> None:
        self._repo = repo

    async def publish(self, target_kind: str, target_key: str, frame: dict[str, Any]) -> None:
        frame_json = json.dumps(frame, ensure_ascii=False, separators=(",", ":"), default=str)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        self._pending.append((self._instance_id, target_kind, target_key, frame_json, fut))
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = asyncio.create_task(
                self._flush_pending(), name="realtime-relay-publish"
            )
        await fut

    async def _flush_pending(self) -> None:
        # Let concurrent pushes in the same event-loop turn join this batch.
        await asyncio.sleep(0)
        while self._pending:
            batch = self._pending[:]
            self._pending.clear()
            rows = [(origin, kind, key, payload) for origin, kind, key, payload, _ in batch]
            try:
                await asyncio.to_thread(self._repo.publish_many, rows)
            except asyncio.CancelledError:
                for *_rest, fut in batch:
                    if not fut.done():
                        fut.cancel()
                raise
            except Exception as exc:
                for *_rest, fut in batch:
                    if not fut.done():
                        fut.set_exception(exc)
            else:
                for *_rest, fut in batch:
                    if not fut.done():
                        fut.set_result(None)

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        self._stop.clear()
        self._listening.clear()
        self._seen.clear()
        self._last_id = await asyncio.to_thread(self._repo.max_id)
        sequence = await asyncio.to_thread(self._repo.sequence_value)
        self._sequence_watermark = max(int(sequence), self._last_id)
        self._task = asyncio.create_task(self._poll_loop(), name="realtime-relay")
        if self._conninfo:
            self._listen_thread = threading.Thread(
                target=self._listen_worker,
                name="realtime-relay-listen",
                daemon=True,
            )
            self._listen_thread.start()

    async def wait_listening(self, timeout: float = 5.0) -> bool:
        if not self._conninfo:
            return True
        return await asyncio.to_thread(self._listening.wait, timeout)

    async def stop(self) -> None:
        self._stop.set()
        wake = self._wake
        if wake is not None:
            wake.set()
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        thread = self._listen_thread
        self._listen_thread = None
        if thread is not None:
            await asyncio.to_thread(thread.join, 2.0)
        flush_task = self._flush_task
        self._flush_task = None
        if flush_task is not None and not flush_task.done():
            flush_task.cancel()
            with suppress(asyncio.CancelledError):
                await flush_task
        for *_rest, fut in self._pending:
            if not fut.done():
                fut.cancel()
        self._pending.clear()
        self._wake = None
        self._loop = None
        self._listening.clear()

    def _signal_wakeup(self) -> None:
        loop = self._loop
        wake = self._wake
        if loop is None or wake is None:
            return
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(wake.set)

    def _listen_worker(self) -> None:
        if not self._conninfo:
            return
        while not self._stop.is_set():
            try:
                from octop.infra.db.pg_runtime import connect_postgres_dsn  # noqa: PLC0415

                with connect_postgres_dsn(
                    self._conninfo,
                    autocommit=True,
                    connect_timeout=self._connect_timeout_seconds,
                    application_name=self._application_name,
                ) as conn:
                    conn.execute(f"LISTEN {REALTIME_CHANNEL}")
                    self._listening.set()
                    while not self._stop.is_set():
                        for _notify in conn.notifies(timeout=LISTEN_TIMEOUT_SECONDS):
                            self._signal_wakeup()
            except Exception:
                if self._stop.is_set():
                    break
                self._listening.clear()
                logger.warning(
                    "realtime relay listener unavailable; using polling fallback",
                    exc_info=True,
                )
                self._stop.wait(self._listen_retry_seconds)
            finally:
                self._listening.clear()

    async def _poll_loop(self) -> None:
        while True:
            try:
                await self._sync_sequence()
                await self._drain()
                await asyncio.to_thread(
                    self._repo.purge_expired,
                    retention_seconds=self._retention_seconds,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("realtime relay drain failed", exc_info=True)
            wake = self._wake
            if wake is None:
                return
            with suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), timeout=self._poll_seconds)
            wake.clear()

    async def _sync_sequence(self) -> None:
        """Detect a failover that rewound the frame id sequence.

        After an asynchronous failover the identity sequence can be behind the
        cursor a replica already observed. Resetting the read cursor and
        de-duplicating already delivered rows replays the overlap instead of
        silently skipping new frames with reused lower ids.
        """
        sequence = await asyncio.to_thread(self._repo.sequence_value)
        if self._sequence_watermark > 0 and sequence < self._sequence_watermark:
            logger.warning(
                "realtime relay frame id sequence regressed (%s < %s); resyncing cursor",
                sequence,
                self._sequence_watermark,
            )
            self._last_id = 0
            self._sequence_watermark = max(0, sequence)
        else:
            self._sequence_watermark = max(self._sequence_watermark, sequence)

    async def _drain(self) -> None:
        while True:
            rows = await asyncio.to_thread(
                self._repo.list_after,
                self._last_id,
                exclude_origin=self._instance_id,
                limit=BATCH_LIMIT,
            )
            if not rows:
                return
            for row in rows:
                self._last_id = max(self._last_id, row.frame_id)
                self._sequence_watermark = max(self._sequence_watermark, self._last_id)
                await self._dispatch(row)
            if len(rows) < BATCH_LIMIT:
                return

    def _frame_key(self, row: RealtimeFrameRow) -> tuple[int, int, str, str, str, str]:
        digest = hashlib.blake2b(row.frame_json.encode("utf-8"), digest_size=8).hexdigest()
        return (
            row.frame_id,
            row.created_at,
            row.origin_instance_id,
            row.target_kind,
            row.target_key,
            digest,
        )

    async def _dispatch(self, row: RealtimeFrameRow) -> None:
        key = self._frame_key(row)
        if key in self._seen:
            return
        self._seen[key] = None
        while len(self._seen) > SEEN_FRAMES_LIMIT:
            self._seen.popitem(last=False)
        try:
            frame = json.loads(row.frame_json)
        except (TypeError, ValueError):
            logger.warning("realtime relay: invalid frame json id=%s", row.frame_id)
            return
        if not isinstance(frame, dict):
            return
        try:
            if row.target_kind == "user":
                await self._hub.push_to_user_local(int(row.target_key), frame)
            elif row.target_kind == "thread":
                await self._hub.push_to_thread_local(row.target_key, frame)
        except Exception:
            logger.warning(
                "realtime relay: dispatch failed id=%s target=%s:%s",
                row.frame_id,
                row.target_kind,
                row.target_key,
                exc_info=True,
            )


__all__ = [
    "BATCH_LIMIT",
    "LISTEN_RETRY_SECONDS",
    "LISTEN_TIMEOUT_SECONDS",
    "POLL_SECONDS",
    "RETENTION_SECONDS",
    "SEEN_FRAMES_LIMIT",
    "RealtimeRelay",
]
