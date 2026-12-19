"""Live PostgreSQL runtime contract: pool settings, recovery, and session locks."""

from __future__ import annotations

import contextlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.support.postgresql import postgres_test_schema, requires_postgresql

pytestmark = [requires_postgresql, pytest.mark.postgresql]


def test_postgres_pool_applies_size_and_timeout_settings_and_recovers_after_kill() -> None:
    import psycopg

    from octop.infra.db.pool import PostgresPool

    with postgres_test_schema("runtime_pool") as url:
        pool = PostgresPool(
            url,
            min_size=1,
            max_size=3,
            connect_timeout_seconds=5,
            statement_timeout_ms=500,
            lock_timeout_ms=200,
            idle_in_transaction_timeout_ms=900,
        )
        try:
            with pool.connect() as conn:
                row = conn.execute(
                    "SELECT current_setting('statement_timeout'), "
                    "current_setting('lock_timeout'), "
                    "current_setting('idle_in_transaction_session_timeout'), "
                    "pg_backend_pid()"
                ).fetchone()
                assert (row[0], row[1], row[2]) == ("500ms", "200ms", "900ms")
                backend_pid = int(row[3])
            assert pool.stats()["pool_max_size"] == 3

            with pytest.raises(psycopg.errors.QueryCanceled), pool.connect() as conn:
                conn.execute("SELECT pg_sleep(2)")

            with psycopg.connect(url, autocommit=True, connect_timeout=5) as admin:
                admin.execute("SELECT pg_terminate_backend(%s)", (backend_pid,))

            deadline = time.monotonic() + 5.0
            last_error: Exception | None = None
            while time.monotonic() < deadline:
                try:
                    with pool.connect() as conn:
                        assert conn.execute("SELECT 1").fetchone()[0] == 1
                    break
                except Exception as exc:  # stale server connection is discarded
                    last_error = exc
                    time.sleep(0.05)
            else:
                raise AssertionError(f"pool did not recover: {last_error!r}")
        finally:
            pool.close()


def test_postgres_pool_transaction_pooling_uses_local_timeouts() -> None:
    from octop.infra.db.pool import PostgresPool

    with postgres_test_schema("runtime_txpool") as url:
        pool = PostgresPool(
            url,
            pooling_mode="transaction",
            session_conninfo=url,
            statement_timeout_ms=400,
            lock_timeout_ms=150,
            idle_in_transaction_timeout_ms=700,
        )
        try:
            with pool.connect() as conn:
                row = conn.execute(
                    "SELECT current_setting('statement_timeout'), "
                    "current_setting('lock_timeout'), "
                    "current_setting('idle_in_transaction_session_timeout')"
                ).fetchone()
                assert (row[0], row[1], row[2]) == ("400ms", "150ms", "700ms")
            with pool.transaction() as conn:
                row = conn.execute(
                    "SELECT current_setting('statement_timeout'), current_setting('lock_timeout')"
                ).fetchone()
                assert (row[0], row[1]) == ("400ms", "150ms")
        finally:
            pool.close()


async def test_session_advisory_lock_and_job_claim_takeover() -> None:
    import psycopg

    from octop.infra.db.locks import app_ops_lock
    from octop.infra.db.migrate import run_migrations
    from octop.infra.db.pool import PostgresPool
    from octop.infra.db.repos.ha_state import HaStateRepo
    from octop.infra.errors import ErrorCode, OctopError

    with postgres_test_schema("runtime_locks") as url:
        holder = psycopg.connect(url, autocommit=True, connect_timeout=5)
        other = psycopg.connect(url, autocommit=True, connect_timeout=5)
        pool_a = PostgresPool(url)
        pool_b = PostgresPool(url)
        try:
            run_migrations(pool_a)
            key = "octop:runtime:session-lock-test"
            pid = int(holder.execute("SELECT pg_backend_pid()").fetchone()[0])
            assert bool(
                holder.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (key,)).fetchone()[0]
            )
            assert not bool(
                other.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (key,)).fetchone()[0]
            )
            with psycopg.connect(url, autocommit=True, connect_timeout=5) as admin:
                admin.execute("SELECT pg_terminate_backend(%s)", (pid,))

            deadline = time.monotonic() + 5.0
            acquired = False
            while time.monotonic() < deadline:
                acquired = bool(
                    other.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (key,)).fetchone()[0]
                )
                if acquired:
                    break
                time.sleep(0.05)
            assert acquired is True
            other.execute("SELECT pg_advisory_unlock(hashtext(%s))", (key,))

            async with app_ops_lock(pool_a, "app-1", timeout_seconds=0.2):
                with pytest.raises(OctopError) as exc:
                    async with app_ops_lock(pool_b, "app-1", timeout_seconds=0.2):
                        pass
                assert exc.value.code is ErrorCode.APP_BUSY

            async with app_ops_lock(pool_b, "app-1", timeout_seconds=1.0):
                pass

            ha_a = HaStateRepo(pool_a)
            ha_b = HaStateRepo(pool_b)
            assert ha_a.claim_job("pg_runtime:lease", "replica-a", lease_seconds=90) is True
            assert ha_b.claim_job("pg_runtime:lease", "replica-b", lease_seconds=90) is False
            with pool_a.transaction() as conn:
                conn.execute(
                    "UPDATE job_claims SET lease_until = "
                    "CAST(EXTRACT(EPOCH FROM clock_timestamp()) AS BIGINT) - 1 "
                    "WHERE job_key = ?",
                    ("pg_runtime:lease",),
                )
            assert ha_b.claim_job("pg_runtime:lease", "replica-b", lease_seconds=90) is True
        finally:
            pool_b.close()
            pool_a.close()
            other.close()
            with contextlib.suppress(Exception):
                holder.close()


def test_concurrent_realtime_publish_and_batch_allocation() -> None:
    import json

    from octop.infra.db.migrate import run_migrations
    from octop.infra.db.pool import PostgresPool
    from octop.infra.db.repos.realtime import RealtimeFrameRepo

    with postgres_test_schema("runtime_publish") as url:
        first = PostgresPool(url)
        second = PostgresPool(url)
        try:
            run_migrations(first)
            repo_a = RealtimeFrameRepo(first)
            repo_b = RealtimeFrameRepo(second)
            results: list[int] = []
            barrier = threading.Barrier(2)

            def publish_batch(repo: RealtimeFrameRepo, origin: str, start: int) -> None:
                barrier.wait(timeout=10)
                for index in range(10):
                    results.append(
                        repo.publish(
                            origin_instance_id=origin,
                            target_kind="user",
                            target_key=str(start + index),
                            frame_json=json.dumps({"index": start + index}),
                        )
                    )

            with ThreadPoolExecutor(max_workers=2) as workers:
                fut_a = workers.submit(publish_batch, repo_a, "replica-a", 0)
                fut_b = workers.submit(publish_batch, repo_b, "replica-b", 100)
                fut_a.result(timeout=30)
                fut_b.result(timeout=30)
            assert len(results) == 20
            assert len(set(results)) == 20

            batch_ids = repo_a.publish_many(
                [("replica-a", "user", str(200 + index), '{"batch":true}') for index in range(5)]
            )
            assert len(batch_ids) == 5
            assert batch_ids == sorted(batch_ids)
            rows = repo_b.list_after(0, exclude_origin="nobody", limit=100)
            assert len(rows) == 25
            assert len({row.frame_id for row in rows}) == 25
        finally:
            second.close()
            first.close()
