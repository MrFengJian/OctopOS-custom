"""Cross-replica write lease for non-turn agent workspace mutations.

Turns already hold ``agent_turn:{agent_id}`` in HA mode (see
:mod:`octop.infra.gateway.thread_turn_lease`). Seeding, skill sync, dashboard
edits, checkpoint rewind and snapshot export take the same lease so they never
overlap a live turn or another replica's workspace write. In non-HA mode these
helpers are no-ops because the harness and process-local locks already serialize
single-instance execution.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any

from octop.infra.db.lease import LEASE_SECONDS
from octop.infra.db.repos.ha_state import HaStateRepo
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.gateway.thread_turn_lease import (
    ThreadTurnLease,
    ThreadTurnLeaseManager,
    agent_turn_key,
)

logger = logging.getLogger(__name__)

WORKSPACE_LEASE_POLL_SECONDS = 0.1
_ASYNC_HELD: ContextVar[tuple[asyncio.Task[Any] | None, str, str, ThreadTurnLease] | None] = (
    ContextVar("octop_workspace_write_lease", default=None)
)
_SYNC_HELD: ContextVar[tuple[int, str, str] | None] = ContextVar(
    "octop_workspace_write_lease_sync", default=None
)


class AgentWorkspaceBusy(OctopError):
    """Another turn or workspace write owns this agent's workspace lease."""

    def __init__(self, agent_id: str) -> None:
        super().__init__(
            ErrorCode.AGENT_BUSY,
            f"agent {agent_id!r} is busy writing its workspace",
            details={"agent_id": agent_id},
        )
        self.agent_id = agent_id


def _lease_enabled(db: Any) -> bool:
    from octop.infra.ha import ha_enabled  # noqa: PLC0415

    return ha_enabled() and getattr(db, "dialect", None) in {"sqlite", "postgresql"}


@asynccontextmanager
async def agent_workspace_write_lease(
    agent_id: str,
    *,
    db: Any,
    instance_id: str,
    wait_seconds: float = 0.0,
    poll_seconds: float = WORKSPACE_LEASE_POLL_SECONDS,
) -> AsyncIterator[ThreadTurnLease | None]:
    """Hold ``agent_turn:{agent_id}`` for one workspace write.

    Nested entries in the same task reuse the outer lease. If another turn or
    writer owns the lease, this waits up to ``wait_seconds`` and then raises
    :class:`AgentWorkspaceBusy` (HTTP 409 through :class:`OctopError`).
    """
    if not _lease_enabled(db):
        yield None
        return
    task = asyncio.current_task()
    held = _ASYNC_HELD.get()
    if (
        held is not None
        and held[0] is task
        and held[1] == agent_id
        and held[2] == instance_id
        and held[3].held
    ):
        yield held[3]
        return

    repo = HaStateRepo(db)
    key = agent_turn_key(agent_id)
    token = f"{instance_id}:{uuid.uuid4().hex}"
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    poll = max(0.01, min(float(poll_seconds), 0.5))
    while True:
        claimed = await asyncio.to_thread(
            repo.claim_job,
            key,
            token,
            lease_seconds=LEASE_SECONDS,
        )
        if claimed:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AgentWorkspaceBusy(agent_id)
        await asyncio.sleep(min(poll, remaining))

    manager = ThreadTurnLeaseManager(db=db, instance_id=instance_id)
    lease = ThreadTurnLease(
        manager,
        thread_id=agent_id,
        key=key,
        token=token,
        label=f"workspace {agent_id}",
    )
    lease.start_heartbeat()
    ctx_token = _ASYNC_HELD.set((task, agent_id, instance_id, lease))
    try:
        yield lease
    finally:
        _ASYNC_HELD.reset(ctx_token)
        await lease.release()


@contextmanager
def agent_workspace_write_lease_sync(
    agent_id: str,
    *,
    db: Any,
    instance_id: str,
) -> Iterator[None]:
    """Short synchronous variant for manifest/staging writers.

    It has no heartbeat because callers only perform a bounded write. Async
    callers should use :func:`agent_workspace_write_lease`.
    """
    if not _lease_enabled(db):
        yield
        return
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    held = _ASYNC_HELD.get()
    if (
        held is not None
        and task is not None
        and held[0] is task
        and held[1] == agent_id
        and held[2] == instance_id
        and held[3].held
    ):
        yield
        return
    thread = threading.get_ident()
    held_sync = _SYNC_HELD.get()
    if held_sync == (thread, agent_id, instance_id):
        yield
        return
    repo = HaStateRepo(db)
    key = agent_turn_key(agent_id)
    token = f"{instance_id}:{uuid.uuid4().hex}"
    if not repo.claim_job(key, token, lease_seconds=LEASE_SECONDS):
        raise AgentWorkspaceBusy(agent_id)
    ctx_token = _SYNC_HELD.set((thread, agent_id, instance_id))
    try:
        yield
    finally:
        _SYNC_HELD.reset(ctx_token)
        with contextlib.suppress(Exception):
            repo.release_job(key, token)


__all__ = [
    "AgentWorkspaceBusy",
    "WORKSPACE_LEASE_POLL_SECONDS",
    "agent_workspace_write_lease",
    "agent_workspace_write_lease_sync",
]
