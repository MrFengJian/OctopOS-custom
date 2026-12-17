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
import json
import logging
import threading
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
    ) -> None:
        self._repo = repo
        self._hub = hub
        self._instance_id = instance_id
        self._conninfo = conninfo
        self._poll_seconds = max(0.05, float(poll_seconds))
        self._retention_seconds = max(1, int(retention_seconds))
        self._task: asyncio.Task[None] | None = None
        self._listen_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._listening = threading.Event()
        self._wake: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._last_id = 0

    def replace_repo(self, repo: RealtimeFrameRepo) -> None:
        self._repo = repo

    async def publish(self, target_kind: str, target_key: str, frame: dict[str, Any]) -> None:
        frame_json = json.dumps(frame, ensure_ascii=False, separators=(",", ":"), default=str)
        await asyncio.to_thread(
            self._repo.publish,
            origin_instance_id=self._instance_id,
            target_kind=target_kind,
            target_key=target_key,
            frame_json=frame_json,
        )

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        self._stop.clear()
        self._listening.clear()
        self._last_id = await asyncio.to_thread(self._repo.max_id)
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
                import psycopg  # noqa: PLC0415

                with psycopg.connect(
                    self._conninfo,
                    autocommit=True,
                    connect_timeout=5,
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
                self._stop.wait(LISTEN_RETRY_SECONDS)
            finally:
                self._listening.clear()

    async def _poll_loop(self) -> None:
        while True:
            try:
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
                await self._dispatch(row)
            if len(rows) < BATCH_LIMIT:
                return

    async def _dispatch(self, row: RealtimeFrameRow) -> None:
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
    "RealtimeRelay",
]
