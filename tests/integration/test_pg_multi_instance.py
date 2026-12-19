"""Two-instance PostgreSQL concurrency tests for the MiniApp control plane.

Each test gets a throwaway schema shared by two independent :class:`PostgresPool`
instances (simulated replicas), so it can run in parallel with other PostgreSQL
tests without touching ``public``.

Gateway: ``OCTOP_TEST_DATABASE_URL`` must point at a database where the test
role can create schemas.
"""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any

import pytest

from tests.support.postgresql import postgres_test_schema, requires_postgresql

pytestmark = [requires_postgresql, pytest.mark.postgresql]


@contextmanager
def _two_replicas(prefix: str) -> Iterator[tuple[Any, Any, str]]:
    from octop.infra.db.migrate import run_migrations
    from octop.infra.db.pool import PostgresPool

    with postgres_test_schema(prefix) as url:
        first = PostgresPool(url)
        second = PostgresPool(url)
        try:
            run_migrations(first)
            yield first, second, url
        finally:
            first.close()
            second.close()


def _seed_app(pool: Any, *, table_key: str = "main") -> tuple[Any, str]:
    from octop.infra.db.repos.agents import AgentRepo
    from octop.infra.db.repos.apps import LightAppRepo
    from octop.infra.db.repos.users import UserRepo

    user_id = UserRepo(pool).create(
        username=f"u_{uuid.uuid4().hex[:8]}", password_hash="h", role="admin"
    )
    agent_id = f"agent_{uuid.uuid4().hex[:8]}"
    AgentRepo(pool).create(agent_id=agent_id, user_id=user_id, name="bot")
    repo = LightAppRepo(pool)
    app_id = f"app_{uuid.uuid4().hex[:8]}"
    repo.create(
        agent_id=agent_id,
        owner_user_id=user_id,
        name="Test",
        app_id=app_id,
        storage_version=2,
    )
    repo.create_table(app_id, table_key)
    return repo, app_id


def test_secret_get_or_create_concurrent_first_write() -> None:
    """First-boot key derivation: both replicas must end with the same secret."""
    from octop.infra.db.repos.secrets import SecretRepo

    with _two_replicas("secret_race") as (first, second, _url):
        repo_a = SecretRepo(first)
        repo_b = SecretRepo(second)
        for index in range(10):
            key = f"race_{index}"
            barrier = threading.Barrier(2)

            def make(value: bytes, barrier: threading.Barrier = barrier) -> bytes:
                barrier.wait(timeout=10)
                return value

            def worker(repo: SecretRepo, value: bytes, key: str = key) -> bytes:
                return repo.get_or_create(key, lambda: make(value))

            with ThreadPoolExecutor(max_workers=2) as workers:
                fut_a = workers.submit(worker, repo_a, b"A")
                fut_b = workers.submit(worker, repo_b, b"B")
                value_a = fut_a.result(timeout=30)
                value_b = fut_b.result(timeout=30)
            assert value_a == value_b
            assert repo_a.get(key) == value_a


def test_append_data_row_client_request_id_is_idempotent_across_replicas() -> None:
    from octop.infra.db.repos.apps import LightAppRepo

    with _two_replicas("append_idem") as (first, second, _url):
        seed_repo, app_id = _seed_app(first)
        repo_a = LightAppRepo(first)
        repo_b = LightAppRepo(second)
        for index in range(5):
            client_request_id = f"req_{index}"
            barrier = threading.Barrier(2)

            def worker(
                repo: LightAppRepo,
                value: str,
                *,
                barrier: threading.Barrier = barrier,
                client_request_id: str = client_request_id,
            ) -> Any:
                barrier.wait(timeout=10)
                return repo.append_data_row(
                    app_id,
                    "main",
                    {"name": value},
                    client_request_id=client_request_id,
                )

            with ThreadPoolExecutor(max_workers=2) as workers:
                fut_a = workers.submit(worker, repo_a, "A")
                fut_b = workers.submit(worker, repo_b, "B")
                _idx_a, row_a = fut_a.result(timeout=30)
                _idx_b, row_b = fut_b.result(timeout=30)
            assert row_a.row_id == row_b.row_id
            assert seed_repo.count_data_rows(app_id, "main") == index + 1


def test_append_data_row_source_key_concurrent_update_keeps_stats() -> None:
    from octop.infra.db.repos.apps import LightAppRepo

    with _two_replicas("source_key") as (first, second, _url):
        seed_repo, app_id = _seed_app(first)
        seed_repo.append_data_row(
            app_id,
            "main",
            {"name": "initial"},
            source="sync",
            source_id="src1",
            source_key="key1",
        )
        repo_a = LightAppRepo(first)
        repo_b = LightAppRepo(second)
        for _attempt in range(3):
            barrier = threading.Barrier(2)
            payloads = {"name": "A" * 20}, {"name": "B" * 30}

            def worker(
                repo: LightAppRepo,
                values: dict[str, str],
                *,
                barrier: threading.Barrier = barrier,
            ) -> Any:
                barrier.wait(timeout=10)
                return repo.append_data_row(
                    app_id,
                    "main",
                    values,
                    source="sync",
                    source_id="src1",
                    source_key="key1",
                )

            with ThreadPoolExecutor(max_workers=2) as workers:
                fut_a = workers.submit(worker, repo_a, payloads[0])
                fut_b = workers.submit(worker, repo_b, payloads[1])
                fut_a.result(timeout=30)
                fut_b.result(timeout=30)
            table = seed_repo.get_table(app_id, "main")
            row = seed_repo.find_data_row_by_source(app_id, "main", "src1", "key1")
            assert table is not None and row is not None
            expected = len(json.dumps(row.values, ensure_ascii=False).encode("utf-8"))
            assert table.data_bytes == expected
            assert table.row_count == 1


def test_app_event_create_duplicate_event_id_returns_same_row() -> None:
    from octop.infra.db.repos.app_events import AppEventRepo

    with _two_replicas("event_idem") as (first, second, _url):
        _seed_repo, app_id = _seed_app(first)
        repo_a = AppEventRepo(first)
        repo_b = AppEventRepo(second)
        event_id = f"ext_{uuid.uuid4().hex[:10]}"
        barrier = threading.Barrier(2)

        def worker(repo: AppEventRepo) -> Any:
            barrier.wait(timeout=10)
            return repo.create(
                app_id=app_id,
                event_type="test.event",
                source="src",
                summary="dup",
                event_id=event_id,
            )

        with ThreadPoolExecutor(max_workers=2) as workers:
            fut_a = workers.submit(worker, repo_a)
            fut_b = workers.submit(worker, repo_b)
            row_a = fut_a.result(timeout=30)
            row_b = fut_b.result(timeout=30)
        assert row_a.event_id == event_id
        assert row_b.event_id == event_id
        assert row_a.pk == row_b.pk
        rows, _latest = repo_a.list_after(app_id)
        assert len(rows) == 1


def test_concurrent_appends_keep_row_count_and_bytes() -> None:
    from octop.infra.db.repos.apps import LightAppRepo

    with _two_replicas("append_stats") as (first, second, _url):
        seed_repo, app_id = _seed_app(first)
        n_threads = 16
        barrier = threading.Barrier(n_threads)

        def worker(index: int) -> None:
            repo = LightAppRepo(first if index % 2 == 0 else second)
            barrier.wait(timeout=10)
            repo.append_data_row(
                app_id,
                "main",
                {"name": f"row-{index:02d}"},
                client_request_id=f"req-{index}",
            )

        with ThreadPoolExecutor(max_workers=n_threads) as workers:
            futs = [workers.submit(worker, i) for i in range(n_threads)]
            for fut in futs:
                fut.result(timeout=60)
        table = seed_repo.get_table(app_id, "main")
        app = seed_repo.get(app_id)
        assert table is not None and app is not None
        assert table.row_count == n_threads
        assert seed_repo.count_data_rows(app_id, "main") == n_threads
        assert app.row_count == n_threads
        rows = seed_repo.list_all_data_rows(app_id, "main")
        expected_bytes = sum(
            len(json.dumps(row.values, ensure_ascii=False).encode("utf-8")) for row in rows
        )
        assert table.data_bytes == expected_bytes
        assert app.data_bytes == expected_bytes


def test_concurrent_schema_change_has_one_winner() -> None:
    from octop.infra.db.repos.apps import LightAppRepo
    from octop.infra.errors import ErrorCode, OctopError

    with _two_replicas("schema_cas") as (first, second, _url):
        seed_repo, app_id = _seed_app(first)
        seed_repo.set_table_schema(app_id, "main", '{"columns": []}', 1)
        repo_a = LightAppRepo(first)
        repo_b = LightAppRepo(second)
        barrier = threading.Barrier(2)

        def worker(repo: Any, version: int, *, barrier: threading.Barrier = barrier) -> Any:
            barrier.wait(timeout=10)
            try:
                repo.apply_schema_change(
                    app_id,
                    "main",
                    expected_version=1,
                    new_schema_json='{"columns": []}',
                    new_version=version,
                    transform=lambda rows: [(row.row_id, row.values) for row in rows],
                )
                return "ok"
            except OctopError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=2) as workers:
            fut_a = workers.submit(worker, repo_a, 2)
            fut_b = workers.submit(worker, repo_b, 2)
            results = [fut_a.result(timeout=30), fut_b.result(timeout=30)]
        assert results.count("ok") == 1
        assert results.count(ErrorCode.APP_CONFLICT) == 1


def test_update_data_row_version_cas_has_one_winner() -> None:
    from octop.infra.db.repos.apps import LightAppRepo

    with _two_replicas("row_cas") as (first, second, _url):
        seed_repo, app_id = _seed_app(first)
        _idx, row = seed_repo.append_data_row(
            app_id, "main", {"name": "initial"}, client_request_id="seed"
        )
        repo_a = LightAppRepo(first)
        repo_b = LightAppRepo(second)
        barrier = threading.Barrier(2)

        def worker(
            repo: LightAppRepo,
            value: str,
            *,
            barrier: threading.Barrier = barrier,
        ) -> Any:
            barrier.wait(timeout=10)
            return repo.update_data_row(
                app_id,
                row.row_id,
                {"name": value},
                expected_version=row.version,
            )

        with ThreadPoolExecutor(max_workers=2) as workers:
            fut_a = workers.submit(worker, repo_a, "A")
            fut_b = workers.submit(worker, repo_b, "B")
            results = [fut_a.result(timeout=30), fut_b.result(timeout=30)]
        assert sum(1 for item in results if item is not None) == 1
        final = seed_repo.get_data_row(app_id, row.row_id)
        assert final is not None
        assert final.version == row.version + 1


def test_delivery_claim_same_target_is_single_flight_across_replicas() -> None:
    from octop.infra.db.repos.users import UserRepo
    from octop.infra.db.services import RepoBundle
    from octop.infra.events.service import ExternalEventService

    with _two_replicas("delivery_single") as (first, second, _url):
        repos_a = RepoBundle.from_pool(first)
        repos_b = RepoBundle.from_pool(second)
        user_id = UserRepo(first).create(
            username=f"u_{uuid.uuid4().hex[:8]}", password_hash="h", role="admin"
        )
        service = ExternalEventService(repos=repos_a, secret_repo=repos_a.secret_repo)
        source, _secret = service.create_source(owner_user_id=user_id, name="Orders")
        repos_a.external_subscription_repo.create(
            source_id=source.source_id,
            target_type="app",
            target_id="app-serial",
            mode="app.import",
            created_by=user_id,
        )
        for external_id in ("e1", "e2"):
            service.ingest(
                source=source,
                event_type="order.created",
                external_id=external_id,
                occurred_at=None,
                payload={"summary": external_id},
            )
        deliveries = repos_a.external_delivery_repo.list_for_target("app", "app-serial")
        assert len(deliveries) == 2
        barrier = threading.Barrier(2)

        def worker(
            repo: Any,
            delivery_id: str,
            *,
            barrier: threading.Barrier = barrier,
        ) -> Any:
            barrier.wait(timeout=10)
            return repo.claim(delivery_id, lease_seconds=60)

        with ThreadPoolExecutor(max_workers=2) as workers:
            fut_a = workers.submit(
                worker, repos_a.external_delivery_repo, deliveries[0].delivery_id
            )
            fut_b = workers.submit(
                worker, repos_b.external_delivery_repo, deliveries[1].delivery_id
            )
            results = [fut_a.result(timeout=30), fut_b.result(timeout=30)]
        assert sum(1 for item in results if item is not None) == 1


def test_global_quota_slots_are_exclusive_across_replicas() -> None:
    from octop.infra.db.repos.quotas import QuotaRepo

    with _two_replicas("quota_slots") as (first, second, _url):
        repo_a = QuotaRepo(first)
        repo_b = QuotaRepo(second)
        n_threads = 8
        barrier = threading.Barrier(n_threads)

        def worker(index: int) -> str | None:
            repo = repo_a if index % 2 == 0 else repo_b
            token = f"t{index}"
            barrier.wait(timeout=10)
            if repo.acquire(
                scope="test",
                key="app",
                concurrency=2,
                per_minute=100,
                window_seconds=60,
                ttl_seconds=60,
                token=token,
                now=1_000_000,
            ):
                return token
            return None

        with ThreadPoolExecutor(max_workers=n_threads) as workers:
            futures = [workers.submit(worker, index) for index in range(n_threads)]
            winners = [token for fut in futures if (token := fut.result(timeout=30))]
        assert len(winners) == 2
        assert repo_b.renew_slot(winners[0], ttl_seconds=60, now=1_000_030)
        assert not repo_a.renew_slot(winners[0], ttl_seconds=60, now=1_000_100)
        assert repo_a.release_slot(winners[0])
        assert repo_a.acquire(
            scope="test",
            key="app",
            concurrency=2,
            per_minute=100,
            window_seconds=60,
            ttl_seconds=60,
            token="replacement",
            now=1_000_001,
        )


def test_global_quota_hits_respect_limit_across_replicas() -> None:
    from octop.infra.db.repos.quotas import QuotaRepo

    with _two_replicas("quota_hits") as (first, second, _url):
        repo_a = QuotaRepo(first)
        repo_b = QuotaRepo(second)
        n_threads = 8
        barrier = threading.Barrier(n_threads)

        def worker(index: int) -> bool:
            repo = repo_a if index % 2 == 0 else repo_b
            barrier.wait(timeout=10)
            return repo.take_hit(
                scope="webhook",
                key="src",
                limit=3,
                window_seconds=60,
                now=1_000_000,
            )

        with ThreadPoolExecutor(max_workers=n_threads) as workers:
            futures = [workers.submit(worker, index) for index in range(n_threads)]
            results = [fut.result(timeout=30) for fut in futures]
        assert sum(1 for allowed in results if allowed) == 3


def test_thread_turn_lease_is_exclusive_across_replicas() -> None:
    import asyncio

    from octop.infra.gateway.thread_turn_lease import ThreadTurnBusy, ThreadTurnLeaseManager

    with _two_replicas("thread_turn_lease") as (first, second, _url):
        manager_a = ThreadTurnLeaseManager(db=first, instance_id="replica-a")
        manager_b = ThreadTurnLeaseManager(db=second, instance_id="replica-b")

        async def scenario() -> None:
            lease = await manager_a.acquire("thr_pg")
            try:
                assert await manager_b.is_busy("thr_pg")
                try:
                    await manager_b.acquire("thr_pg")
                except ThreadTurnBusy:
                    pass
                else:
                    raise AssertionError("second replica acquired a live thread lease")
            finally:
                await lease.release()
            assert not await manager_b.is_busy("thr_pg")
            lease_b = await manager_b.acquire("thr_pg")
            try:
                assert await manager_a.is_busy("thr_pg")
            finally:
                await lease_b.release()

        asyncio.run(scenario())


def test_token_quota_reservation_is_atomic_across_replicas() -> None:
    from octop.infra.db.repos.token_quota import TokenQuotaRepo
    from octop.infra.db.repos.user_policies import UserPolicyRepo
    from octop.infra.db.repos.users import UserRepo
    from octop.infra.errors import ErrorCode, OctopError

    with _two_replicas("token_quota") as (first, second, _url):
        uid = UserRepo(first).create(
            username=f"u_{uuid.uuid4().hex[:8]}", password_hash="h", role="admin"
        )
        UserPolicyRepo(first).set(uid, "token_quota", "100")
        repo_a = TokenQuotaRepo(first)
        repo_b = TokenQuotaRepo(second)
        barrier = threading.Barrier(2)

        def worker(repo: TokenQuotaRepo, *, barrier: threading.Barrier = barrier) -> str:
            barrier.wait(timeout=10)
            try:
                reservation = repo.reserve(user_id=uid, tokens=60, source="test")
                return "unlimited" if reservation is None else reservation.reservation_id
            except OctopError as exc:
                assert exc.code is ErrorCode.TOKEN_QUOTA_EXCEEDED
                return "rejected"

        with ThreadPoolExecutor(max_workers=2) as workers:
            fut_a = workers.submit(worker, repo_a)
            fut_b = workers.submit(worker, repo_b)
            results = [fut_a.result(timeout=30), fut_b.result(timeout=30)]
        assert results.count("rejected") == 1
        winner = next(item for item in results if item not in {"rejected", "unlimited"})
        assert repo_a.reserved_tokens(uid) == 60
        assert repo_b.release(winner) is True
        assert repo_a.reserved_tokens(uid) == 0


def test_upload_session_chunks_are_serialized_across_replicas() -> None:
    from octop.infra.apps import upload_sessions
    from octop.infra.db.repos.upload_sessions import UploadSessionRepo
    from octop.infra.errors import ErrorCode, OctopError

    with _two_replicas("upload_session") as (first, second, _url):
        repo_a = UploadSessionRepo(first)
        repo_b = UploadSessionRepo(second)
        session = upload_sessions.start_session(
            repo_a,
            app_id="app_pg",
            service_id="video",
            name="video",
            filename="clip.mp4",
            content_type="video/mp4",
            purpose="reference_video",
            size=6,
            actor_user_id=1,
            max_bytes=1024,
        )
        barrier = threading.Barrier(2)

        def worker(repo: UploadSessionRepo, data: bytes) -> str:
            barrier.wait(timeout=10)
            try:
                upload_sessions.append_chunk(
                    repo,
                    session.upload_id,
                    index=0,
                    data=data,
                    max_bytes=1024,
                )
                return "ok"
            except OctopError as exc:
                assert exc.code is ErrorCode.APP_CONFLICT
                return "conflict"

        with ThreadPoolExecutor(max_workers=2) as workers:
            fut_a = workers.submit(worker, repo_a, b"aaa")
            fut_b = workers.submit(worker, repo_b, b"bbb")
            results = [fut_a.result(timeout=30), fut_b.result(timeout=30)]
        assert sorted(results) == ["conflict", "ok"]

        upload_sessions.append_chunk(
            repo_b,
            session.upload_id,
            index=1,
            data=b"ccc",
            max_bytes=1024,
        )
        finished = upload_sessions.finish_session(repo_a, session.upload_id)
        assert finished.received == 6
        assert upload_sessions.read_chunk(repo_a, session.upload_id, 0) in {b"aaa", b"bbb"}
        assert upload_sessions.read_chunk(repo_b, session.upload_id, 1) == b"ccc"
        upload_sessions.discard_session(repo_b, session.upload_id)
        assert repo_a.get(session.upload_id) is None


def test_app_budget_reservation_is_atomic_across_replicas() -> None:
    from octop.infra.db.repos.app_budget import AppBudgetRepo
    from octop.infra.db.repos.usage import UsageRepo
    from octop.infra.errors import ErrorCode, OctopError

    with _two_replicas("app_budget") as (first, second, _url):
        app_id = f"app_{uuid.uuid4().hex[:8]}"
        repo_a = AppBudgetRepo(first)
        repo_b = AppBudgetRepo(second)
        barrier = threading.Barrier(2)

        def worker(repo: AppBudgetRepo, *, barrier: threading.Barrier = barrier) -> str:
            barrier.wait(timeout=10)
            try:
                reservation = repo.reserve(
                    app_id=app_id,
                    tokens=600,
                    budget=1000,
                    source="test",
                )
                return reservation.reservation_id
            except OctopError as exc:
                assert exc.code is ErrorCode.APP_BUSY
                return "rejected"

        with ThreadPoolExecutor(max_workers=2) as workers:
            fut_a = workers.submit(worker, repo_a)
            fut_b = workers.submit(worker, repo_b)
            results = [fut_a.result(timeout=30), fut_b.result(timeout=30)]
        assert results.count("rejected") == 1
        winner = next(item for item in results if item != "rejected")
        assert repo_a.reserved_tokens(app_id) == 600
        assert repo_b.reserved_tokens(app_id) == 600

        UsageRepo(first).record(
            agent_id="agent_pg",
            user_id=1,
            app_id=app_id,
            input_tokens=50,
            output_tokens=0,
            source="app_task",
            app_reservation_id=winner,
        )
        assert repo_a.reserved_tokens(app_id) == 0
        assert UsageRepo(second).tokens_for_app_since(app_id, 0) == 50
        assert repo_b.release(winner) is False

        remaining = repo_b.reserve(app_id=app_id, tokens=950, budget=1000, source="test")
        assert repo_a.reserved_tokens(app_id) == 950
        assert repo_a.release(remaining.reservation_id) is True
        assert repo_b.reserved_tokens(app_id) == 0


def test_cluster_metrics_aggregate_across_replicas() -> None:
    from octop.infra.db.repos.metrics import MetricsRepo
    from octop.infra.metrics import Metrics
    from octop.infra.metrics_cluster import MetricsReporter

    with _two_replicas("metrics_cluster") as (first, second, _url):
        metrics_a = Metrics()
        metrics_b = Metrics()
        reporter_a = MetricsReporter(
            repo=MetricsRepo(first),
            instance_id="replica-a",
            role="ha",
            version="1.0.3b9",
            started_at=100,
            metrics=metrics_a,
        )
        reporter_b = MetricsReporter(
            repo=MetricsRepo(second),
            instance_id="replica-b",
            role="ha",
            version="1.0.3b9",
            started_at=200,
            metrics=metrics_b,
        )
        metrics_a.inc("messages_total", 4)
        metrics_a.inc("cron_errors_total", 1)
        metrics_b.inc("messages_total", 6)
        metrics_a.set("agent_active", 3)
        metrics_b.set("agent_active", 3)
        metrics_a.set("light_app_schedule_backlog", 2)
        metrics_b.set("light_app_schedule_backlog", 5)
        reporter_a.flush()
        reporter_b.flush()

        snapshot = reporter_b.cluster_snapshot()
        assert snapshot["messages_total"] == 10
        assert snapshot["cron_errors_total"] == 1
        assert snapshot["agent_active"] == 3
        assert snapshot["light_app_schedule_backlog"] == 5
        instances = reporter_a.cluster_view()[1]
        assert {row.instance_id for row in instances} == {"replica-a", "replica-b"}


def test_usage_rollups_and_reservation_renewal_on_pg() -> None:
    from octop.infra.db.repos.app_budget import AppBudgetRepo
    from octop.infra.db.repos.token_quota import TokenQuotaRepo
    from octop.infra.db.repos.usage import UsageRepo
    from octop.infra.db.repos.user_policies import UserPolicyRepo
    from octop.infra.db.repos.users import UserRepo

    with _two_replicas("quota_rollups") as (first, second, _url):
        uid = UserRepo(first).create(
            username=f"u_{uuid.uuid4().hex[:8]}", password_hash="h", role="admin"
        )
        UserPolicyRepo(first).set(uid, "token_quota", "100")
        now = 1_000_000
        usage_a = UsageRepo(first)
        usage_b = UsageRepo(second)
        usage_a.record(
            agent_id="a1",
            user_id=uid,
            app_id="app-pg",
            input_tokens=30,
            output_tokens=10,
            source="app_task",
            ts=now,
        )
        assert usage_b.total_tokens_for_user(uid) == 40

        budget_b = AppBudgetRepo(second)
        app_reservation = budget_b.reserve(app_id="app-pg", tokens=100, budget=1000, now=now)
        assert app_reservation.used == 40
        assert budget_b.release(app_reservation.reservation_id) is True

        quota_a = TokenQuotaRepo(first)
        quota_b = TokenQuotaRepo(second)
        reservation = quota_a.reserve(user_id=uid, tokens=60, ttl_seconds=10, now=now)
        assert reservation is not None
        assert quota_b.renew(reservation.reservation_id, ttl_seconds=10, now=now + 5) is True
        assert quota_b.reserved_tokens(uid, now=now + 14) == 60
        assert quota_b.cleanup_expired(now=now + 14) == 0
        assert quota_b.cleanup_expired(now=now + 15) == 1
        assert quota_b.reserved_tokens(uid, now=now + 15) == 0
