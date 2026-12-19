"""PostgreSQL two-replica coverage for WP1.0 runtime config and WP1.6 HITL state."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from octop.config import OctopConfig
from octop.infra.agents.manager import AgentCreateSpec, AgentManager
from octop.infra.agents.runtime_sync import RuntimeConfigReconciler
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import PostgresPool
from octop.infra.db.repos.ha_state import HaStateRepo
from octop.infra.db.repos.hitl_pending import HitlPendingRepo
from octop.infra.db.services import build_shared_services
from octop.infra.gateway.hitl.store import HitlPendingStore
from octop.infra.utils.paths import PathLayout
from tests.support.harness import build_harness_manager_mock
from tests.support.postgresql import postgres_test_schema, requires_postgresql

pytestmark = [requires_postgresql, pytest.mark.postgresql]


class _RuntimeReplica:
    def __init__(self, services: Any, instance_id: str) -> None:
        self.manager = AgentManager(
            repos=services.repos,
            paths=services.paths,
            instance_id=instance_id,
            config=services.config,
        )
        self.harness = build_harness_manager_mock()
        for provider in self.manager.providers.build_harness_configs():
            self.harness.add_provider(provider)
        self.manager._harness_manager = self.harness
        self.reconciler = RuntimeConfigReconciler(
            manager=self.manager,
            db=services.db,
            plugin_manager=None,
        )


@pytest.mark.asyncio
async def test_runtime_config_converges_across_pg_replicas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOP_HA", "1")
    with postgres_test_schema("ha_runtime") as url:
        db_a = PostgresPool(url)
        db_b = PostgresPool(url)
        try:
            run_migrations(db_a)
            paths = PathLayout(tmp_path)
            services_a = build_shared_services(db=db_a, paths=paths, config=OctopConfig())
            services_a.provider_repo.create(
                name="test-openai",
                kind="openai",
                base_url="https://api.example.com/v1",
                api_key="sk-test",
                models_json=json.dumps(
                    [{"id": "gpt-4o-mini", "name": "gpt-4o-mini", "enabled": True}]
                ),
            )
            services_b = build_shared_services(db=db_b, paths=paths, config=OctopConfig())
            replica_a = _RuntimeReplica(services_a, "replica-a")
            replica_b = _RuntimeReplica(services_b, "replica-b")
            await replica_b.reconciler.prime()

            created = await replica_a.manager.create(AgentCreateSpec(name="pg-converge-bot"))
            result = await replica_b.reconciler.reconcile_once()
            assert "agents" in result.changed
            assert replica_b.manager._octop_harness_or_none(created.agent_id) is not None

            await replica_a.manager.update(created.agent_id, description="updated on pg")
            await replica_b.reconciler.reconcile_once()
            assert replica_b.harness.arebuild_agent.await_count >= 1

            await replica_a.manager.stop(created.agent_id)
            result = await replica_b.reconciler.reconcile_once()
            assert "agents" in result.changed
            assert replica_b.manager._octop_harness_or_none(created.agent_id) is None
            row = replica_b.manager.get_row(created.agent_id)
            assert row is not None and row.last_state == "stopped"
        finally:
            db_a.close()
            db_b.close()


def _register(
    store: HitlPendingStore,
    *,
    thread: str = "thr-pg",
    session_key: str = "wecom:1",
) -> Any:
    return store.register(
        thread_id=thread,
        agent_id="host",
        user_id=1,
        session_key=session_key,
        channel_type="wecom",
        action_requests=[{"name": "edit", "args": {}}],
        review_configs=None,
    )


def test_hitl_pending_uses_pg_clock_and_first_writer_wins() -> None:
    with postgres_test_schema("ha_hitl_cas") as url:
        db_a = PostgresPool(url)
        db_b = PostgresPool(url)
        try:
            run_migrations(db_a)
            repo_a = HitlPendingRepo(db_a)
            repo_b = HitlPendingRepo(db_b)
            HaStateRepo(db_a).touch_presence("owner-a")
            store_a = HitlPendingStore(repo=repo_a, instance_id="owner-a")
            store_b = HitlPendingStore(repo=repo_b, instance_id="owner-b")

            record = _register(store_a)
            row = repo_b.get(record.pending_id)
            assert row is not None and row.owner_instance_id == "owner-a"
            assert abs((row.lease_until or 0) - (repo_b.now_unix() + 1800)) <= 2

            seen = store_b.get(record.pending_id)
            assert seen is not None
            assert store_b.owner_conflict(seen) == "remote"

            store_a.mark_resolved(record.pending_id, "approved")
            store_b.mark_resolved(record.pending_id, "rejected")
            final = repo_b.get(record.pending_id)
            assert final is not None and final.status == "approved"

            # A stale writer using the old pending status cannot overwrite it.
            assert (
                repo_b.update_fields(
                    record.pending_id,
                    values={"status": "rejected"},
                    expected={"status": "pending"},
                )
                is False
            )
            assert repo_b.get(record.pending_id).status == "approved"  # type: ignore[union-attr]
        finally:
            db_a.close()
            db_b.close()


class _BarrierRepo(HitlPendingRepo):
    def __init__(self, db: Any, barrier: threading.Barrier) -> None:
        super().__init__(db)
        self._barrier = barrier

    def list_all(self) -> Any:
        rows = super().list_all()
        self._barrier.wait(timeout=10)
        return rows


def test_hitl_concurrent_resolution_on_pg_does_not_last_write_win() -> None:
    with postgres_test_schema("ha_hitl_race") as url:
        db_a = PostgresPool(url)
        db_b = PostgresPool(url)
        try:
            run_migrations(db_a)
            seed = HitlPendingRepo(db_a)
            record = _register(HitlPendingStore(repo=seed, instance_id="owner-a"))
            barrier = threading.Barrier(2)
            store_a = HitlPendingStore(repo=_BarrierRepo(db_a, barrier), instance_id="owner-a")
            store_b = HitlPendingStore(repo=_BarrierRepo(db_b, barrier), instance_id="owner-b")

            with ThreadPoolExecutor(max_workers=2) as workers:
                first = workers.submit(store_a.mark_resolved, record.pending_id, "approved")
                second = workers.submit(store_b.mark_resolved, record.pending_id, "rejected")
                first.result(timeout=15)
                second.result(timeout=15)

            final = seed.get(record.pending_id)
            assert final is not None and final.status in {"approved", "rejected"}
            # The losing replica reloads the winning state instead of keeping
            # its stale local transition.
            assert store_a._records[record.pending_id].status == final.status
            assert store_b._records[record.pending_id].status == final.status
        finally:
            db_a.close()
            db_b.close()


def test_hitl_reap_orphaned_on_pg() -> None:
    with postgres_test_schema("ha_hitl_reap") as url:
        db_a = PostgresPool(url)
        db_b = PostgresPool(url)
        try:
            run_migrations(db_a)
            repo_a = HitlPendingRepo(db_a)
            repo_b = HitlPendingRepo(db_b)
            HaStateRepo(db_a).touch_presence("alive-replica")

            dead = _register(
                HitlPendingStore(repo=repo_b, instance_id="dead-replica"),
                thread="thr-dead",
                session_key="wecom:dead",
            )
            live = _register(
                HitlPendingStore(repo=repo_a, instance_id="alive-replica"),
                thread="thr-live",
                session_key="wecom:live",
            )

            rows = repo_a.reap_orphaned(presence_ttl_seconds=60)
            by_id = {row.pending_id: row.status for row in rows}
            assert by_id == {dead.pending_id: "interrupted"}
            assert repo_b.get(live.pending_id).status == "pending"  # type: ignore[union-attr]
        finally:
            db_a.close()
            db_b.close()
