"""Cross-replica thread turn lease and processor single-flight."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from octop_gateway.models import ChannelSubject, InboundMessage, TextContent

from octop.i18n import tr
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.gateway.hitl.coordinator import HitlChannelCoordinator
from octop.infra.gateway.process.processor import GlobalProcessor
from octop.infra.gateway.slash.dispatcher import SlashDispatcher
from octop.infra.gateway.thread_turn_lease import (
    ThreadTurnBusy,
    ThreadTurnLeaseManager,
)
from octop.infra.gateway.ws import WS_CHANNEL_ID


@pytest.fixture
def pool(tmp_path: Path) -> SqlitePool:
    db = SqlitePool(tmp_path / "octop.db")
    run_migrations(db)
    return db


async def test_thread_turn_lease_is_exclusive_across_managers(pool: SqlitePool) -> None:
    manager_a = ThreadTurnLeaseManager(db=pool, instance_id="replica-a")
    manager_b = ThreadTurnLeaseManager(db=pool, instance_id="replica-b")
    lease = await manager_a.acquire("thr_1")
    try:
        assert await manager_a.is_busy("thr_1")
        assert await manager_b.is_busy("thr_1")
        with pytest.raises(ThreadTurnBusy):
            await manager_b.acquire("thr_1")
    finally:
        await lease.release()
    assert not await manager_b.is_busy("thr_1")
    lease_b = await manager_b.acquire("thr_1")
    try:
        assert await manager_a.is_busy("thr_1")
    finally:
        await lease_b.release()


async def test_agent_workspace_lease_serializes_same_agent_threads(
    pool: SqlitePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOP_HA", "1")
    manager_a = ThreadTurnLeaseManager(db=pool, instance_id="replica-a")
    manager_b = ThreadTurnLeaseManager(db=pool, instance_id="replica-b")
    lease = await manager_a.acquire("thr_a", agent_id="agent-1")
    try:
        assert await manager_b.is_busy("thr_b", agent_id="agent-1")
        with pytest.raises(ThreadTurnBusy):
            await manager_b.acquire("thr_b", agent_id="agent-1")
        # A different agent can still run on another thread concurrently.
        other = await manager_b.acquire("thr_c", agent_id="agent-2")
        try:
            assert await manager_b.is_busy("thr_c", agent_id="agent-2")
        finally:
            await other.release()
    finally:
        await lease.release()
    follow = await manager_b.acquire("thr_b", agent_id="agent-1")
    await follow.release()


async def test_expired_lease_can_be_taken_over_and_old_release_is_fenced(pool: SqlitePool) -> None:
    manager_a = ThreadTurnLeaseManager(db=pool, instance_id="replica-a")
    manager_b = ThreadTurnLeaseManager(db=pool, instance_id="replica-b")
    old = await manager_a.acquire("thr_2")
    try:
        assert await manager_b.is_busy("thr_2")
        with pool.transaction() as conn:
            conn.execute(
                "UPDATE job_claims SET lease_until = 0 WHERE job_key = ?",
                ("thread_turn:thr_2",),
            )
        assert not await manager_b.is_busy("thr_2")
        new = await manager_b.acquire("thr_2")
        try:
            # The stale owner's release cannot delete the new owner's row.
            await old.release()
            assert await manager_b.is_busy("thr_2")
        finally:
            await new.release()
    finally:
        await old.release()


async def test_lost_lease_triggers_cancel_callback(pool: SqlitePool) -> None:
    manager = ThreadTurnLeaseManager(db=pool, instance_id="replica-a", renew_seconds=0.05)
    lost = asyncio.Event()

    def _on_lost() -> None:
        lost.set()

    lease = await manager.acquire("thr_lost", on_lost=_on_lost)
    try:
        with pool.transaction() as conn:
            conn.execute(
                "UPDATE job_claims SET lease_until = 0 WHERE job_key = ?",
                ("thread_turn:thr_lost",),
            )
        await asyncio.wait_for(lost.wait(), timeout=2.0)
        assert lease.lost is True
    finally:
        await lease.release()


def _make_processor(
    manager: ThreadTurnLeaseManager,
    *,
    agent_manager: Any,
) -> GlobalProcessor:
    gateway = MagicMock()
    gateway.thread_turn_leases = manager
    gateway.list_channels = MagicMock(return_value=[])
    return GlobalProcessor(
        agent_manager=agent_manager,
        thread_registry=MagicMock(),
        audit_repo=MagicMock(),
        agent_repo=MagicMock(),
        user_repo=MagicMock(),
        connector_repo=MagicMock(),
        dispatcher=SlashDispatcher(),
        usage_repo=None,
        gateway=gateway,
        hitl=HitlChannelCoordinator(),
    )


async def test_processor_returns_busy_while_other_replica_runs_turn(pool: SqlitePool) -> None:
    manager_a = ThreadTurnLeaseManager(db=pool, instance_id="replica-a")
    manager_b = ThreadTurnLeaseManager(db=pool, instance_id="replica-b")
    started = asyncio.Event()
    gate = asyncio.Event()
    stream_calls: list[str] = []

    async def _stream(*_args: object, **_kwargs: object) -> AsyncIterator[dict[str, Any]]:
        stream_calls.append("call")
        started.set()
        await gate.wait()
        yield {"type": "token", "content": "done"}
        yield {"type": "done"}

    agent_manager = MagicMock()
    agent_manager.stream = _stream
    agent_manager.merge_turn_mcp_servers = MagicMock(return_value=None)
    agent_manager.prepare_chat_mcp = AsyncMock(return_value=[])
    agent_manager.get_row = MagicMock(return_value=MagicMock(user_id=1, config_json="{}"))

    proc_a = _make_processor(manager_a, agent_manager=agent_manager)
    proc_b = _make_processor(manager_b, agent_manager=agent_manager)
    msg = InboundMessage(
        channel_id=WS_CHANNEL_ID,
        channel_type="dashboard",
        tenant_id="agent-1",
        channel_subject=ChannelSubject(subject_id="1"),
        content=[TextContent(text="hello")],
        metadata={"session_key": "sk", "thread_id": "thr_busy"},
    )

    async def _collect(proc: GlobalProcessor) -> list[dict[str, Any]]:
        return [chunk async for chunk in proc.iter_turn_chunks(msg)]

    first = asyncio.create_task(_collect(proc_a))
    await asyncio.wait_for(started.wait(), timeout=2.0)

    second = await asyncio.wait_for(_collect(proc_b), timeout=2.0)
    assert len(stream_calls) == 1
    busy_messages = {tr("threads.busy", "en"), tr("threads.busy", "zh")}
    assert any(
        chunk.get("type") == "token" and chunk.get("content") in busy_messages for chunk in second
    ), second
    assert any(chunk.get("type") == "done" for chunk in second)

    gate.set()
    first_chunks = await asyncio.wait_for(first, timeout=2.0)
    assert any(
        chunk.get("type") == "token" and chunk.get("content") == "done" for chunk in first_chunks
    )

    third = await asyncio.wait_for(_collect(proc_b), timeout=2.0)
    assert len(stream_calls) == 2
    assert any(chunk.get("type") == "token" and chunk.get("content") == "done" for chunk in third)
