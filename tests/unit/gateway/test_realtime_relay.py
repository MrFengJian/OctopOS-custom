"""Cross-replica WebSocket relay: hub hook and polling fallback."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.realtime import RealtimeFrameRepo
from octop.infra.gateway.ws.realtime_relay import RealtimeRelay
from octop.infra.gateway.ws.ws_hub import WebSocketHub


async def _wait_until(predicate: Any, *, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met before timeout")


async def test_ws_hub_relays_user_push_after_local_delivery() -> None:
    relayed: list[tuple[str, str, dict[str, Any]]] = []
    local: list[dict[str, Any]] = []

    async def relay(kind: str, key: str, frame: dict[str, Any]) -> None:
        relayed.append((kind, key, frame))

    async def send(frame: dict[str, Any]) -> None:
        local.append(frame)

    hub = WebSocketHub(relay=relay)
    hub.register("c1", send, user_id=7)
    frame = {"type": "dashboard_push", "text": "hi"}
    await hub.push_to_user(7, frame)
    assert local == [frame]
    assert relayed == [("user", "7", frame)]

    # Remote dispatch uses the local-only helper and never re-relays.
    remote = {"type": "notification", "notification": {"title": "x"}}
    await hub.push_to_user_local(7, remote)
    assert local == [frame, remote]
    assert len(relayed) == 1

    # Thread frames stay replica-local (in-flight turns are not replicated).
    await hub.push_to_thread("thr_1", {"type": "token", "content": "x"})
    assert len(relayed) == 1


async def test_ws_hub_relay_failure_does_not_break_local_push() -> None:
    local: list[dict[str, Any]] = []

    async def relay(_kind: str, _key: str, _frame: dict[str, Any]) -> None:
        raise RuntimeError("relay down")

    async def send(frame: dict[str, Any]) -> None:
        local.append(frame)

    hub = WebSocketHub(relay=relay)
    hub.register("c1", send, user_id=1)
    await hub.push_to_user(1, {"type": "dashboard_push", "text": "still local"})
    assert local == [{"type": "dashboard_push", "text": "still local"}]


async def test_realtime_relay_polls_frames_and_skips_own_origin(tmp_path: Path) -> None:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    repo = RealtimeFrameRepo(pool)
    frames_a: list[dict[str, Any]] = []
    frames_b: list[dict[str, Any]] = []

    async def send_a(frame: dict[str, Any]) -> None:
        frames_a.append(frame)

    async def send_b(frame: dict[str, Any]) -> None:
        frames_b.append(frame)

    hub_a = WebSocketHub()
    hub_b = WebSocketHub()
    hub_a.register("a1", send_a, user_id=7)
    hub_b.register("b1", send_b, user_id=7)
    relay_a = RealtimeRelay(
        repo=repo,
        hub=hub_a,
        instance_id="replica-a",
        conninfo=None,
        poll_seconds=0.05,
        retention_seconds=60,
    )
    relay_b = RealtimeRelay(
        repo=repo,
        hub=hub_b,
        instance_id="replica-b",
        conninfo=None,
        poll_seconds=0.05,
        retention_seconds=60,
    )
    hub_a.set_relay(relay_a.publish)
    hub_b.set_relay(relay_b.publish)
    await relay_a.start()
    await relay_b.start()
    try:
        frame = {"type": "notification", "notification": {"notification_id": "ntf_1"}}
        await hub_a.push_to_user(7, frame)
        await _wait_until(lambda: len(frames_b) == 1)
        assert frames_a == [frame]
        assert frames_b == [frame]
        await asyncio.sleep(0.15)
        # Neither replica re-delivers its own relay row or duplicates the frame.
        assert frames_a == [frame]
        assert frames_b == [frame]

        second = {"type": "team.task.updated", "task_id": "t1"}
        await hub_a.push_to_user(7, second)
        await _wait_until(lambda: len(frames_b) == 2)
        assert frames_b[-1] == second
    finally:
        await relay_a.stop()
        await relay_b.stop()
        pool.close()


def test_realtime_relay_purges_expired_rows(tmp_path: Path) -> None:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    try:
        repo = RealtimeFrameRepo(pool)
        frame_id = repo.publish(
            origin_instance_id="replica-a",
            target_kind="user",
            target_key="7",
            frame_json=json.dumps({"type": "x"}),
        )
        with pool.transaction() as conn:
            conn.execute("UPDATE realtime_frames SET created_at = 0 WHERE id = ?", (frame_id,))
        assert repo.purge_expired(retention_seconds=1) == 1
    finally:
        pool.close()


async def test_realtime_relay_resyncs_after_sequence_regression(tmp_path: Path) -> None:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    repo = RealtimeFrameRepo(pool)
    frames_a: list[dict[str, Any]] = []
    frames_b: list[dict[str, Any]] = []

    async def send_a(frame: dict[str, Any]) -> None:
        frames_a.append(frame)

    async def send_b(frame: dict[str, Any]) -> None:
        frames_b.append(frame)

    hub_a = WebSocketHub()
    hub_b = WebSocketHub()
    hub_a.register("a1", send_a, user_id=7)
    hub_b.register("b1", send_b, user_id=7)
    relay_a = RealtimeRelay(
        repo=repo,
        hub=hub_a,
        instance_id="replica-a",
        conninfo=None,
        poll_seconds=0.02,
        retention_seconds=60,
    )
    relay_b = RealtimeRelay(
        repo=repo,
        hub=hub_b,
        instance_id="replica-b",
        conninfo=None,
        poll_seconds=0.02,
        retention_seconds=60,
    )
    hub_a.set_relay(relay_a.publish)
    hub_b.set_relay(relay_b.publish)
    await relay_a.start()
    await relay_b.start()
    try:
        first = {"type": "dashboard_push", "text": "before"}
        await hub_a.push_to_user(7, first)
        await _wait_until(lambda: len(frames_b) == 1)
        assert frames_b == [first]

        # Simulate asynchronous failover losing rows and rewinding the sequence:
        # the next insert reuses id=1 while relay_b's cursor is already past 1.
        with pool.transaction() as conn:
            conn.execute("DELETE FROM realtime_frames")
            conn.execute("UPDATE sqlite_sequence SET seq = 0 WHERE name = 'realtime_frames'")
        await asyncio.sleep(0.15)
        second = {"type": "dashboard_push", "text": "after"}
        await hub_a.push_to_user(7, second)
        await _wait_until(lambda: len(frames_b) == 2)
        assert frames_b == [first, second]
        assert frames_a == [first, second]
    finally:
        await relay_a.stop()
        await relay_b.stop()
        pool.close()


async def test_realtime_relay_batches_concurrent_publishes(tmp_path: Path) -> None:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    repo = RealtimeFrameRepo(pool)
    hub = WebSocketHub()
    relay = RealtimeRelay(
        repo=repo,
        hub=hub,
        instance_id="replica-a",
        conninfo=None,
        poll_seconds=0.02,
        retention_seconds=60,
    )
    try:
        sends = [relay.publish("user", "9", {"n": index}) for index in range(6)]
        await asyncio.gather(*sends)
        rows = repo.list_after(0, exclude_origin="nobody", limit=50)
        assert len(rows) == 6
        assert [json.loads(row.frame_json)["n"] for row in rows] == list(range(6))
    finally:
        await relay.stop()
        pool.close()
