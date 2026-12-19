"""Cross-replica owner command bus (migration 063)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.ha_state import HaStateRepo
from octop.infra.db.repos.replica_commands import ReplicaCommandRepo
from octop.infra.gateway.replica_command_bus import ReplicaCommandBus


def _pool(tmp_path: Path) -> SqlitePool:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    return pool


def test_repo_enqueue_claim_events_and_purge(tmp_path: Path) -> None:
    pool = _pool(tmp_path)
    try:
        repo = ReplicaCommandRepo(pool)
        repo.enqueue(
            command_id="cmd-1",
            kind="cancel_turn",
            target_instance_id="owner",
            payload_json=json.dumps({"thread_id": "t1"}),
            ttl_seconds=60,
        )
        assert repo.claim_next("other") is None
        row = repo.claim_next("owner")
        assert row is not None and row.command_id == "cmd-1" and row.status == "claimed"
        seq1 = repo.append_event("cmd-1", event_type="chunk", payload_json='{"type":"token"}')
        seq2 = repo.append_event("cmd-1", event_type="chunk", payload_json='{"type":"done"}')
        assert (seq1, seq2) == (1, 2)
        events = repo.list_events("cmd-1", after_seq=1)
        assert [e.seq for e in events] == [2]
        assert repo.mark_done("cmd-1")
        assert repo.get("cmd-1").status == "done"  # type: ignore[union-attr]
        with pool.transaction() as conn:
            conn.execute(
                "UPDATE replica_commands SET expires_at = 1, finished_at = 1 "
                "WHERE command_id = 'cmd-1'"
            )
        assert repo.purge_expired() == 1
        assert repo.get("cmd-1") is None
        assert repo.list_events("cmd-1") == []
    finally:
        pool.close()


def test_fail_orphaned_cleans_dead_claimed_commands_and_events(tmp_path: Path) -> None:
    pool = _pool(tmp_path)
    try:
        from octop.infra.db.repos.ha_state import HaStateRepo

        repo = ReplicaCommandRepo(pool)
        ha = HaStateRepo(pool)
        ha.touch_presence("alive")
        repo.enqueue(
            command_id="cmd-dead",
            kind="cancel_turn",
            target_instance_id="dead",
            payload_json="{}",
            ttl_seconds=60,
        )
        repo.enqueue(
            command_id="cmd-alive",
            kind="cancel_turn",
            target_instance_id="alive",
            payload_json="{}",
            ttl_seconds=60,
        )
        assert repo.claim_next("dead") is not None
        assert repo.claim_next("alive") is not None
        repo.append_event("cmd-dead", event_type="chunk", payload_json='{"type":"token"}')

        assert repo.fail_orphaned(presence_ttl_seconds=60, max_claimed_seconds=3600) == 1
        dead = repo.get("cmd-dead")
        assert dead is not None and dead.status == "failed"
        assert dead.error == "owner replica lost"
        alive = repo.get("cmd-alive")
        assert alive is not None and alive.status == "claimed"

        # Claimed command whose owner is alive but exceeded max claim age is failed too.
        with pool.transaction() as conn:
            conn.execute(
                "UPDATE replica_commands SET claimed_at = 0 WHERE command_id = 'cmd-alive'"
            )
        assert repo.fail_orphaned(presence_ttl_seconds=60, max_claimed_seconds=1) == 1
        assert repo.get("cmd-alive").status == "failed"  # type: ignore[union-attr]

        assert repo.purge_expired(retention_seconds=0) == 2
        assert repo.get("cmd-dead") is None
        assert repo.list_events("cmd-dead") == []
    finally:
        pool.close()


@pytest.mark.asyncio
async def test_bus_owner_executes_and_remote_streams_events(tmp_path: Path) -> None:
    pool = _pool(tmp_path)
    try:
        repo = ReplicaCommandRepo(pool)
        HaStateRepo(pool).touch_presence("owner")
        owner = ReplicaCommandBus(
            repo=repo,
            db=pool,
            instance_id="owner",
            poll_seconds=0.01,
            event_poll_seconds=0.01,
            event_timeout_seconds=5,
        )
        caller = ReplicaCommandBus(
            repo=repo,
            db=pool,
            instance_id="caller",
            poll_seconds=0.02,
            event_poll_seconds=0.01,
            event_timeout_seconds=5,
        )
        seen: list[dict[str, Any]] = []

        async def handler(row: Any) -> None:
            payload = json.loads(row.payload_json)
            seen.append(payload)
            await owner.append_event(row.command_id, "chunk", {"type": "token", "content": "a"})
            await owner.append_event(row.command_id, "chunk", {"type": "done"})

        owner.register("hitl_resume", handler)
        task = asyncio.create_task(owner.run_forever())
        try:
            command_id = await caller.enqueue("hitl_resume", "owner", {"agent_id": "a1"})
            events = [event async for event in caller.iter_events(command_id, timeout_seconds=5)]
            assert seen == [{"agent_id": "a1"}]
            assert events == [
                {"type": "token", "content": "a"},
                {"type": "done"},
            ]
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    finally:
        pool.close()


@pytest.mark.asyncio
async def test_server_cancel_routes_to_remote_lease_owner() -> None:
    from octop.infra.server import OctopServer

    cancel_stream = MagicMock()
    session_cancel = MagicMock()
    steer = SimpleNamespace(mark_cancelling=MagicMock(), discard=MagicMock())
    manager = SimpleNamespace(live_owner_instance=MagicMock(return_value="owner-a"))
    gateway = SimpleNamespace(
        steer=steer,
        session_executions=SimpleNamespace(cancel=session_cancel),
        thread_turn_leases=manager,
    )
    server = object.__new__(OctopServer)
    server.instance_id = "inst-b"
    server.app_runtime = SimpleNamespace(
        gateway=gateway,
        agent_registry=SimpleNamespace(cancel_stream=cancel_stream),
    )
    bus = SimpleNamespace(enqueue=AsyncMock())
    server.command_bus = bus

    await OctopServer.cancel_thread_turn(server, "agent-1", "thread-1")

    cancel_stream.assert_called_once_with("agent-1", "thread-1")
    session_cancel.assert_called_once_with("thread-1")
    steer.mark_cancelling.assert_called_once_with("thread-1")
    bus.enqueue.assert_awaited_once()
    args = bus.enqueue.await_args.args
    assert args[0] == "cancel_turn"
    assert args[1] == "owner-a"
    assert args[2] == {"agent_id": "agent-1", "thread_id": "thread-1"}
