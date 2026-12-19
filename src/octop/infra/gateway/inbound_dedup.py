"""Cross-replica inbound message idempotency for IM channels.

Runs at Octop's GlobalProcessor boundary so it works without modifying
octop-gateway adapters: every normalized InboundMessage carrying a stable
platform message id is claimed in the control-plane DB before any turn, slash
command, HITL action, or transcript write happens.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

from octop.infra.db.repos.ha_state import HaStateRepo
from octop.infra.db.repos.inbound_dedup import InboundDedupRepo, InboundDedupRow
from octop.infra.gateway.threads import ThreadRegistry
from octop.infra.instance import PRESENCE_TTL_SECONDS

logger = logging.getLogger(__name__)

INBOUND_DEDUP_LEASE_SECONDS = 90
INBOUND_DEDUP_RENEW_SECONDS = 30.0
INBOUND_DEDUP_TTL_SECONDS = 24 * 60 * 60

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})
_MESSAGE_ID_KEYS = (
    "message_id",
    "msg_id",
    "msgid",
    "_weixin_msg_id",
    "event_id",
    "update_id",
)


def inbound_dedup_enabled() -> bool:
    """Enable by default for HA; env ``OCTOP_INBOUND_DEDUP`` overrides."""
    raw = os.environ.get("OCTOP_INBOUND_DEDUP", "").strip().lower()
    if raw in _TRUTHY:
        return True
    if raw in _FALSY:
        return False
    from octop.infra.ha import ha_enabled  # noqa: PLC0415

    return ha_enabled()


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def extract_inbound_dedup_key(msg: Any) -> tuple[str, str] | None:
    """Return ``(channel_id, message_key)`` for a deliverable IM message, or None."""
    channel_type = _text(getattr(msg, "channel_type", "")).lower()
    if not channel_type or ThreadRegistry.is_virtual_channel(channel_type):
        return None
    channel_id = _text(getattr(msg, "channel_id", ""))
    if not channel_id:
        return None
    meta = getattr(msg, "metadata", None)
    if not isinstance(meta, dict):
        meta = {}
    message_id = ""
    for key in _MESSAGE_ID_KEYS:
        candidate = _text(meta.get(key))
        if candidate:
            message_id = candidate
            break
    if not message_id:
        return None

    subject = getattr(msg, "channel_subject", None)
    subject_id = _text(getattr(subject, "subject_id", "")) if subject is not None else ""
    scope = ""
    for candidate in (
        _text(meta.get("chat_id")),
        _text(meta.get("conversation_id")),
        _text(meta.get("channel_id_native")),
        _text(getattr(msg, "channel_session_id", "")),
        subject_id,
    ):
        if candidate:
            scope = candidate
            break
    key = f"{scope}:{message_id}" if scope else message_id
    if channel_type == "telegram" and meta.get("edited"):
        digest = hashlib.sha256(_text(getattr(msg, "text", "")).encode("utf-8")).hexdigest()[:16]
        key = f"{key}:edited:{digest}"
    return channel_id, key


def _inc_metric(name: str) -> None:
    try:
        from octop.infra.metrics import METRICS  # noqa: PLC0415

        METRICS.inc(name)
    except Exception:  # noqa: BLE001 - metrics must not break ingress
        logger.debug("inbound dedup metric update failed", exc_info=True)


class InboundDedupLease:
    def __init__(
        self,
        guard: InboundDedupGuard,
        *,
        channel_id: str,
        message_key: str,
        token: str,
    ) -> None:
        self._guard = guard
        self.channel_id = channel_id
        self.message_key = message_key
        self._token = token
        self.lost = False
        self._released = False
        self._task: asyncio.Task[None] | None = None

    def start_heartbeat(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(
                self._heartbeat(),
                name=f"inbound-dedup-{self.channel_id}",
            )

    async def _heartbeat(self) -> None:
        while not self._released:
            await asyncio.sleep(self._guard.renew_seconds)
            if self._released:
                return
            try:
                renewed = await asyncio.to_thread(
                    self._guard.repo.renew,
                    self.channel_id,
                    self.message_key,
                    token=self._token,
                    lease_seconds=self._guard.lease_seconds,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                _inc_metric("lease_renewal_failures_total")
                logger.warning(
                    "inbound dedup lease heartbeat failed channel=%s key=%s",
                    self.channel_id,
                    self.message_key,
                    exc_info=True,
                )
                continue
            if not renewed:
                self.lost = True
                _inc_metric("inbound_dedup_lease_lost_total")
                logger.warning(
                    "inbound dedup lease lost channel=%s key=%s",
                    self.channel_id,
                    self.message_key,
                )
                return

    async def _stop_heartbeat(self) -> None:
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.debug("inbound dedup heartbeat ended with error", exc_info=True)

    async def mark_processed(self) -> None:
        if self._released:
            return
        self._released = True
        await self._stop_heartbeat()
        try:
            await asyncio.to_thread(
                self._guard.repo.mark_processed,
                self.channel_id,
                self.message_key,
                token=self._token,
            )
        except Exception:
            logger.warning(
                "inbound dedup mark_processed failed channel=%s key=%s",
                self.channel_id,
                self.message_key,
                exc_info=True,
            )

    async def release(self) -> None:
        if self._released:
            return
        self._released = True
        await self._stop_heartbeat()
        try:
            await asyncio.to_thread(
                self._guard.repo.release,
                self.channel_id,
                self.message_key,
                token=self._token,
            )
        except Exception:
            logger.warning(
                "inbound dedup release failed channel=%s key=%s",
                self.channel_id,
                self.message_key,
                exc_info=True,
            )


@dataclass
class InboundDedupGuard:
    repo: InboundDedupRepo
    db: Any | None = None
    instance_id: str | None = None
    lease_seconds: int = INBOUND_DEDUP_LEASE_SECONDS
    renew_seconds: float = INBOUND_DEDUP_RENEW_SECONDS
    ttl_seconds: int = INBOUND_DEDUP_TTL_SECONDS
    presence_ttl_seconds: int = PRESENCE_TTL_SECONDS
    purge_interval_seconds: float = 3600.0
    last_purge_at: float = 0.0

    def __post_init__(self) -> None:
        if not self.instance_id:
            from octop.infra.instance import get_instance_id  # noqa: PLC0415

            self.instance_id = get_instance_id()
        self.renew_seconds = max(0.05, float(self.renew_seconds))

    def _owner_alive(self, owner: str) -> bool:
        if self.db is None:
            return True
        try:
            return HaStateRepo(self.db).presence_alive(
                owner,
                ttl_seconds=self.presence_ttl_seconds,
            )
        except Exception:
            logger.debug("inbound dedup presence check failed owner=%s", owner, exc_info=True)
            return True

    def _claim_sync(self, channel_id: str, message_key: str) -> str | None:
        now_wall = time.time()
        if now_wall - self.last_purge_at >= self.purge_interval_seconds:
            self.last_purge_at = now_wall
            try:
                self.repo.purge_expired()
            except Exception:
                logger.debug("inbound dedup purge failed", exc_info=True)
        for _attempt in range(2):
            token = f"{self.instance_id}:{uuid.uuid4().hex}"
            claimed = self.repo.claim(
                channel_id,
                message_key,
                owner_instance_id=str(self.instance_id),
                token=token,
                lease_seconds=self.lease_seconds,
                ttl_seconds=self.ttl_seconds,
            )
            if claimed:
                return token
            row: InboundDedupRow | None = self.repo.get(channel_id, message_key)
            if row is None:
                continue
            if (
                row.status == "processing"
                and row.owner_instance_id
                and row.owner_instance_id != self.instance_id
                and row.owner_token
                and not self._owner_alive(row.owner_instance_id)
            ):
                taken = self.repo.takeover(
                    channel_id,
                    message_key,
                    owner_instance_id=str(self.instance_id),
                    token=token,
                    expected_token=row.owner_token,
                    lease_seconds=self.lease_seconds,
                    ttl_seconds=self.ttl_seconds,
                )
                if taken:
                    _inc_metric("inbound_dedup_takeover_total")
                    return token
                continue
            return None
        return None

    async def claim(self, channel_id: str, message_key: str) -> InboundDedupLease | None:
        token = await asyncio.to_thread(self._claim_sync, channel_id, message_key)
        if token is None:
            _inc_metric("inbound_dedup_duplicate_total")
            return None
        lease = InboundDedupLease(
            self,
            channel_id=channel_id,
            message_key=message_key,
            token=token,
        )
        lease.start_heartbeat()
        return lease


async def iter_with_inbound_dedup(
    guard: InboundDedupGuard | None,
    msg: Any,
    stream: AsyncIterator[Any],
    *,
    is_completed: Callable[[Any], bool],
    is_error: Callable[[Any], bool],
    duplicate_event: Callable[[], Any],
) -> AsyncIterator[Any]:
    """Pass *stream* through the DB-backed inbound dedup gate."""
    if guard is None:
        async for event in stream:
            yield event
        return
    channel_type = _text(getattr(msg, "channel_type", "")).lower()
    key = extract_inbound_dedup_key(msg)
    if key is None:
        if channel_type and not ThreadRegistry.is_virtual_channel(channel_type):
            _inc_metric("inbound_dedup_missing_key_total")
        async for event in stream:
            yield event
        return
    lease = await guard.claim(*key)
    if lease is None:
        yield duplicate_event()
        return
    saw_completed = False
    saw_error = False
    try:
        async for event in stream:
            if is_completed(event):
                saw_completed = True
            elif is_error(event):
                saw_error = True
            yield event
    finally:
        if saw_completed and not saw_error:
            await lease.mark_processed()
        else:
            await lease.release()


__all__ = [
    "INBOUND_DEDUP_LEASE_SECONDS",
    "INBOUND_DEDUP_RENEW_SECONDS",
    "INBOUND_DEDUP_TTL_SECONDS",
    "InboundDedupGuard",
    "InboundDedupLease",
    "extract_inbound_dedup_key",
    "inbound_dedup_enabled",
    "iter_with_inbound_dedup",
]
