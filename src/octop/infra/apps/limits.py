"""Traffic limits for MiniApp LLM calls, public links, services and events.

When a :class:`~octop.infra.db.repos.quotas.QuotaRepo` is supplied, concurrency
slots and per-minute windows live in the shared database (``quota_slots`` /
``quota_hits``) so every replica draws from the same budget. Slots carry a
short lease (renewed while held) so a crashed replica releases capacity within
``LEASE_SECONDS``. Without a repo (unit tests, standalone helpers) the original
process-local windows are used.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import Any

from octop.infra.db.repos.quotas import QuotaRepo
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.metrics import METRICS

logger = logging.getLogger(__name__)

MAX_CONCURRENT_LLM = 2
MAX_LLM_PER_MINUTE = 30
PUBLIC_CONCURRENCY = 20
PUBLIC_PER_MINUTE = 120
CSP_VIOLATION_CONCURRENCY = 5
MAX_CSP_VIOLATIONS_PER_MINUTE = 30
EVENT_EMIT_CONCURRENCY = 4
EVENT_EMIT_PER_MINUTE = 60
WINDOW_SECONDS = 60.0
LEASE_SECONDS = 90
RENEW_SECONDS = 30


@dataclass
class _Window:
    active: int = 0
    calls: deque[float] = field(default_factory=deque)

    def prune(self, now: float) -> None:
        cutoff = now - WINDOW_SECONDS
        while self.calls and self.calls[0] <= cutoff:
            self.calls.popleft()


_LOCAL_WINDOWS: dict[tuple[str, str], _Window] = {}


def _reject(metric: str) -> OctopError:
    METRICS.inc(metric)
    return OctopError(
        ErrorCode.APP_BUSY,
        "too many requests; try again shortly",
        details={"retry_after": 60},
    )


def _local_enter(
    scope: str,
    key: str,
    *,
    concurrency: int,
    per_minute: int,
    metric: str,
) -> None:
    window = _LOCAL_WINDOWS.setdefault((scope, key), _Window())
    now = time.monotonic()
    window.prune(now)
    if window.active >= concurrency or len(window.calls) >= per_minute:
        raise _reject(metric)
    window.active += 1
    window.calls.append(now)


def _local_leave(scope: str, key: str) -> None:
    window = _LOCAL_WINDOWS.get((scope, key))
    if window is not None:
        window.active = max(0, window.active - 1)


@dataclass
class SlotLease:
    """Held concurrency slot; release is idempotent and heartbeats while open."""

    scope: str
    key: str
    metric: str
    quota_repo: QuotaRepo | None = None
    token: str | None = None
    _released: bool = False
    _heartbeat_task: asyncio.Task[None] | None = None

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        repo = self.quota_repo
        token = self.token
        if repo is not None and token:
            try:
                repo.release_slot(token)
            except Exception:
                # A failed release must not turn a finished request into an
                # error; the lease TTL reclaims the slot on its own.
                logger.warning(
                    "quota slot release failed for %s:%s",
                    self.scope,
                    self.key,
                    exc_info=True,
                )
        else:
            _local_leave(self.scope, self.key)

    async def _heartbeat(self) -> None:
        while not self._released:
            await asyncio.sleep(RENEW_SECONDS)
            repo = self.quota_repo
            token = self.token
            if self._released or repo is None or not token:
                return
            try:
                renewed = await asyncio.to_thread(
                    repo.renew_slot,
                    token,
                    ttl_seconds=LEASE_SECONDS,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                METRICS.inc("lease_renewal_failures_total")
                logger.warning(
                    "quota slot heartbeat failed for %s:%s",
                    self.scope,
                    self.key,
                    exc_info=True,
                )
                continue
            if not renewed:
                METRICS.inc("quota_slot_lease_lost_total")
                logger.warning("quota slot lease lost for %s:%s", self.scope, self.key)
                return

    async def __aenter__(self) -> SlotLease:
        if self.quota_repo is not None and self.token:
            self._heartbeat_task = asyncio.create_task(
                self._heartbeat(),
                name=f"quota-heartbeat-{self.scope}",
            )
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        task = self._heartbeat_task
        self._heartbeat_task = None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        if self.quota_repo is not None:
            await asyncio.to_thread(self.release)
        else:
            self.release()


async def _acquire(
    scope: str,
    key: str,
    *,
    concurrency: int,
    per_minute: int,
    metric: str,
    quota_repo: QuotaRepo | None = None,
    now: int | None = None,
) -> SlotLease:
    if quota_repo is None:
        _local_enter(
            scope,
            key,
            concurrency=concurrency,
            per_minute=per_minute,
            metric=metric,
        )
        return SlotLease(scope=scope, key=key, metric=metric)
    token = uuid.uuid4().hex
    try:
        acquired = await asyncio.to_thread(
            quota_repo.acquire,
            scope=scope,
            key=key,
            concurrency=concurrency,
            per_minute=per_minute,
            window_seconds=int(WINDOW_SECONDS),
            ttl_seconds=LEASE_SECONDS,
            token=token,
            now=now,
        )
    except Exception:
        METRICS.inc("quota_db_fail_closed_total")
        raise
    if not acquired:
        raise _reject(metric)
    return SlotLease(
        scope=scope,
        key=key,
        metric=metric,
        quota_repo=quota_repo,
        token=token,
    )


def quota_repo_for_services(services: Any) -> QuotaRepo | None:
    """Resolve the shared quota repo from a SharedServices-like object."""
    if services is None:
        return None
    repo = getattr(getattr(services, "repos", None), "quota_repo", None)
    if repo is None:
        repo = getattr(services, "quota_repo", None)
    return repo if isinstance(repo, QuotaRepo) else None


async def acquire_app_llm(
    app_id: str,
    *,
    quota_repo: QuotaRepo | None = None,
    now: int | None = None,
) -> SlotLease:
    """Take one of the app's LLM slots; raises APP_BUSY when none is free."""
    return await _acquire(
        "app_llm",
        app_id,
        concurrency=MAX_CONCURRENT_LLM,
        per_minute=MAX_LLM_PER_MINUTE,
        metric="light_app_llm_rejected_total",
        quota_repo=quota_repo,
        now=now,
    )


def release_app_llm(lease: SlotLease) -> None:
    lease.release()


@asynccontextmanager
async def app_llm_slot(
    app_id: str,
    *,
    quota_repo: QuotaRepo | None = None,
) -> AsyncIterator[None]:
    """Hold one of the app's LLM slots; rejects immediately with APP_BUSY."""
    lease = await acquire_app_llm(app_id, quota_repo=quota_repo)
    async with lease:
        yield


@asynccontextmanager
async def public_slot(
    key: str,
    *,
    quota_repo: QuotaRepo | None = None,
) -> AsyncIterator[None]:
    """Hold one public-link slot for one token + client address."""
    lease = await _acquire(
        "public",
        key,
        concurrency=PUBLIC_CONCURRENCY,
        per_minute=PUBLIC_PER_MINUTE,
        metric="light_app_public_rate_limited_total",
        quota_repo=quota_repo,
    )
    async with lease:
        yield


@asynccontextmanager
async def service_slot(
    service_id: str,
    *,
    per_minute: int,
    concurrency: int = 2,
    quota_repo: QuotaRepo | None = None,
) -> AsyncIterator[None]:
    """Hold one slot for a declared external service call."""
    lease = await _acquire(
        "service",
        service_id,
        concurrency=concurrency,
        per_minute=per_minute,
        metric="light_app_service_rate_limited_total",
        quota_repo=quota_repo,
    )
    async with lease:
        yield


@asynccontextmanager
async def event_emit_slot(
    app_id: str,
    *,
    quota_repo: QuotaRepo | None = None,
) -> AsyncIterator[None]:
    """Limit page-originated outbound events per app."""
    lease = await _acquire(
        "event_emit",
        app_id,
        concurrency=EVENT_EMIT_CONCURRENCY,
        per_minute=EVENT_EMIT_PER_MINUTE,
        metric="light_app_event_emit_rejected_total",
        quota_repo=quota_repo,
    )
    async with lease:
        yield


@asynccontextmanager
async def csp_violation_slot(
    key: str,
    *,
    quota_repo: QuotaRepo | None = None,
) -> AsyncIterator[None]:
    """Hold a slot for one app/user's CSP violation reports.

    Violations are telemetry, not work: the limit keeps a misbehaving (or
    malicious) page from filling the audit log.
    """
    lease = await _acquire(
        "csp",
        key,
        concurrency=CSP_VIOLATION_CONCURRENCY,
        per_minute=MAX_CSP_VIOLATIONS_PER_MINUTE,
        metric="light_app_csp_violation_rejected_total",
        quota_repo=quota_repo,
    )
    async with lease:
        yield


def reset_for_tests() -> None:
    _LOCAL_WINDOWS.clear()


__all__ = [
    "CSP_VIOLATION_CONCURRENCY",
    "EVENT_EMIT_CONCURRENCY",
    "EVENT_EMIT_PER_MINUTE",
    "LEASE_SECONDS",
    "MAX_CONCURRENT_LLM",
    "MAX_CSP_VIOLATIONS_PER_MINUTE",
    "MAX_LLM_PER_MINUTE",
    "PUBLIC_CONCURRENCY",
    "PUBLIC_PER_MINUTE",
    "RENEW_SECONDS",
    "SlotLease",
    "acquire_app_llm",
    "app_llm_slot",
    "csp_violation_slot",
    "event_emit_slot",
    "public_slot",
    "quota_repo_for_services",
    "release_app_llm",
    "reset_for_tests",
    "service_slot",
]
