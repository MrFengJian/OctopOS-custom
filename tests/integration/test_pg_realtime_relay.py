"""PostgreSQL LISTEN/NOTIFY + polling cross-replica WebSocket relay tests."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any

import pytest

from tests.support.postgresql import postgres_test_schema, requires_postgresql

pytestmark = [requires_postgresql, pytest.mark.postgresql]


async def _wait_until(predicate: Any, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met before timeout")


async def test_listen_notify_wakes_other_replica_for_user_frame() -> None:
    from octop.infra.db.migrate import run_migrations
    from octop.infra.db.pool import PostgresPool
    from octop.infra.db.repos.realtime import RealtimeFrameRepo
    from octop.infra.gateway.ws.realtime_relay import RealtimeRelay
    from octop.infra.gateway.ws.ws_hub import WebSocketHub

    with postgres_test_schema("realtime_notify") as url:
        first = PostgresPool(url)
        second = PostgresPool(url)
        try:
            run_migrations(first)
            repo_a = RealtimeFrameRepo(first)
            repo_b = RealtimeFrameRepo(second)
            frames_a: list[dict[str, Any]] = []
            frames_b: list[dict[str, Any]] = []

            async def send_a(frame: dict[str, Any]) -> None:
                frames_a.append(frame)

            async def send_b(frame: dict[str, Any]) -> None:
                frames_b.append(frame)

            hub_a = WebSocketHub()
            hub_b = WebSocketHub()
            hub_a.register("a1", send_a, user_id=1)
            hub_b.register("b1", send_b, user_id=1)
            relay_a = RealtimeRelay(
                repo=repo_a,
                hub=hub_a,
                instance_id="replica-a",
                conninfo=url,
                poll_seconds=60.0,
            )
            relay_b = RealtimeRelay(
                repo=repo_b,
                hub=hub_b,
                instance_id="replica-b",
                conninfo=url,
                poll_seconds=60.0,
            )
            hub_a.set_relay(relay_a.publish)
            hub_b.set_relay(relay_b.publish)
            await relay_a.start()
            await relay_b.start()
            try:
                assert await relay_b.wait_listening(timeout=5.0)
                frame = {"type": "dashboard_push", "agent_id": "a1", "text": "hello"}
                started = time.monotonic()
                await hub_a.push_to_user(1, frame)
                await _wait_until(lambda: len(frames_b) == 1, timeout=3.0)
                assert time.monotonic() - started < 30.0
                assert frames_a == [frame]
                assert frames_b == [frame]
                assert repo_b.list_after(0, exclude_origin="nobody")
                await asyncio.sleep(0.15)
                assert frames_b == [frame]
            finally:
                await relay_a.stop()
                await relay_b.stop()
        finally:
            second.close()
            first.close()


def test_publish_serializes_so_id_order_matches_commit_order() -> None:
    import psycopg

    from octop.infra.db.migrate import run_migrations
    from octop.infra.db.pool import PostgresPool
    from octop.infra.db.repos.realtime import (
        REALTIME_PUBLISH_LOCK_KEY,
        RealtimeFrameRepo,
    )

    with postgres_test_schema("realtime_publish_lock") as url:
        pool = PostgresPool(url)
        holder = psycopg.connect(url, autocommit=False)
        thread: threading.Thread | None = None
        try:
            run_migrations(pool)
            repo = RealtimeFrameRepo(pool)
            holder.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                (REALTIME_PUBLISH_LOCK_KEY,),
            )
            started = threading.Event()
            finished = threading.Event()
            results: list[int] = []

            def publish() -> None:
                started.set()
                results.append(
                    repo.publish(
                        origin_instance_id="replica-a",
                        target_kind="user",
                        target_key="1",
                        frame_json='{"type":"x"}',
                    )
                )
                finished.set()

            thread = threading.Thread(target=publish)
            thread.start()
            assert started.wait(timeout=5)
            assert not finished.wait(timeout=0.3)
            holder.commit()
            assert finished.wait(timeout=10)
            assert len(results) == 1
        finally:
            holder.close()
            if thread is not None:
                thread.join(timeout=10)
            pool.close()


async def test_polling_fallback_delivers_without_notify_connection() -> None:
    from octop.infra.db.migrate import run_migrations
    from octop.infra.db.pool import PostgresPool
    from octop.infra.db.repos.realtime import RealtimeFrameRepo
    from octop.infra.gateway.ws.realtime_relay import RealtimeRelay
    from octop.infra.gateway.ws.ws_hub import WebSocketHub

    with postgres_test_schema("realtime_poll") as url:
        first = PostgresPool(url)
        second = PostgresPool(url)
        try:
            run_migrations(first)
            repo_a = RealtimeFrameRepo(first)
            repo_b = RealtimeFrameRepo(second)
            frames_b: list[dict[str, Any]] = []

            async def send_b(frame: dict[str, Any]) -> None:
                frames_b.append(frame)

            hub_b = WebSocketHub()
            hub_b.register("b1", send_b, user_id=2)
            relay_b = RealtimeRelay(
                repo=repo_b,
                hub=hub_b,
                instance_id="replica-b",
                conninfo=None,
                poll_seconds=0.05,
            )
            await relay_b.start()
            try:
                frame = {"type": "team.task.updated", "task_id": "t1"}
                await asyncio.to_thread(
                    repo_a.publish,
                    origin_instance_id="replica-a",
                    target_kind="user",
                    target_key="2",
                    frame_json=json.dumps(frame),
                )
                await _wait_until(lambda: len(frames_b) == 1, timeout=3.0)
                assert frames_b == [frame]
            finally:
                await relay_b.stop()
        finally:
            second.close()
            first.close()


async def test_listen_connection_resubscribes_after_failover_drop() -> None:
    import uuid

    import psycopg

    from octop.infra.db.migrate import run_migrations
    from octop.infra.db.pool import PostgresPool
    from octop.infra.db.repos.realtime import RealtimeFrameRepo
    from octop.infra.gateway.ws.realtime_relay import RealtimeRelay
    from octop.infra.gateway.ws.ws_hub import WebSocketHub

    with postgres_test_schema("realtime_listen_resub") as url:
        first = PostgresPool(url)
        second = PostgresPool(url)
        try:
            run_migrations(first)
            repo_a = RealtimeFrameRepo(first)
            repo_b = RealtimeFrameRepo(second)
            frames_b: list[dict[str, Any]] = []

            async def send_b(frame: dict[str, Any]) -> None:
                frames_b.append(frame)

            hub_a = WebSocketHub()
            hub_b = WebSocketHub()
            hub_b.register("b1", send_b, user_id=11)
            app_a = f"relay-test-a-{uuid.uuid4().hex[:8]}"
            app_b = f"relay-test-b-{uuid.uuid4().hex[:8]}"
            relay_a = RealtimeRelay(
                repo=repo_a,
                hub=hub_a,
                instance_id="replica-a",
                conninfo=url,
                poll_seconds=60.0,
                listen_retry_seconds=0.05,
                application_name=app_a,
            )
            relay_b = RealtimeRelay(
                repo=repo_b,
                hub=hub_b,
                instance_id="replica-b",
                conninfo=url,
                poll_seconds=60.0,
                listen_retry_seconds=0.05,
                application_name=app_b,
            )
            hub_a.set_relay(relay_a.publish)
            hub_b.set_relay(relay_b.publish)
            await relay_a.start()
            await relay_b.start()
            try:
                assert await relay_a.wait_listening(timeout=5.0)
                assert await relay_b.wait_listening(timeout=5.0)
                with psycopg.connect(url, autocommit=True) as admin:
                    admin.execute(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE application_name = ANY(%s)",
                        ([app_a, app_b],),
                    )
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    with psycopg.connect(url, autocommit=True) as admin:
                        row = admin.execute(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE application_name = ANY(%s) "
                            "AND query = 'LISTEN octop_realtime_frames'",
                            ([app_a, app_b],),
                        ).fetchone()
                    if row is not None and int(row[0]) >= 2:
                        break
                    await asyncio.sleep(0.05)
                else:
                    raise AssertionError("LISTEN connections did not resubscribe")

                frame = {"type": "dashboard_push", "text": "after-listener-drop"}
                await hub_a.push_to_user(11, frame)
                await _wait_until(lambda: len(frames_b) == 1, timeout=5.0)
                assert frames_b == [frame]
            finally:
                await relay_a.stop()
                await relay_b.stop()
        finally:
            second.close()
            first.close()


async def test_relay_resyncs_cursor_after_pg_sequence_rewind() -> None:
    from octop.infra.db.migrate import run_migrations
    from octop.infra.db.pool import PostgresPool
    from octop.infra.db.repos.realtime import RealtimeFrameRepo
    from octop.infra.gateway.ws.realtime_relay import RealtimeRelay
    from octop.infra.gateway.ws.ws_hub import WebSocketHub

    with postgres_test_schema("realtime_cursor_rewind") as url:
        pool = PostgresPool(url)
        try:
            run_migrations(pool)
            repo = RealtimeFrameRepo(pool)
            frames_b: list[dict[str, Any]] = []

            async def send_b(frame: dict[str, Any]) -> None:
                frames_b.append(frame)

            hub_b = WebSocketHub()
            hub_b.register("b1", send_b, user_id=12)
            relay_b = RealtimeRelay(
                repo=repo,
                hub=hub_b,
                instance_id="replica-b",
                conninfo=None,
                poll_seconds=0.05,
            )
            await relay_b.start()
            try:
                first = {"type": "dashboard_push", "text": "before-rewind"}
                await asyncio.to_thread(
                    repo.publish,
                    origin_instance_id="replica-a",
                    target_kind="user",
                    target_key="12",
                    frame_json=json.dumps(first),
                )
                await _wait_until(lambda: len(frames_b) == 1, timeout=3.0)

                with pool.transaction() as conn:
                    conn.execute("DELETE FROM realtime_frames")
                    conn.execute("SELECT setval('realtime_frames_id_seq', 1, false)")
                await _wait_until(lambda: relay_b._last_id == 0, timeout=3.0)

                second = {"type": "dashboard_push", "text": "after-rewind"}
                await asyncio.to_thread(
                    repo.publish,
                    origin_instance_id="replica-a",
                    target_kind="user",
                    target_key="12",
                    frame_json=json.dumps(second),
                )
                await _wait_until(lambda: len(frames_b) == 2, timeout=3.0)
                assert frames_b == [first, second]
            finally:
                await relay_b.stop()
        finally:
            pool.close()
