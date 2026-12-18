"""HA HITL waiting-state convergence (WP1.6)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from octop.config import OctopConfig
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.ha_state import HaStateRepo
from octop.infra.db.repos.hitl_pending import HitlPendingRepo
from octop.infra.db.services import build_shared_services
from octop.infra.gateway.hitl.failover import reap_orphaned_hitl
from octop.infra.gateway.hitl.store import HitlPendingStore
from octop.infra.utils.paths import PathLayout


def _setup(tmp_path: Path) -> tuple[Any, HitlPendingRepo]:
    db = SqlitePool(tmp_path / "octop.db")
    run_migrations(db)
    services = build_shared_services(db=db, paths=PathLayout(tmp_path), config=OctopConfig())
    return services, HitlPendingRepo(db)


def _register(store: HitlPendingStore, *, session_key: str = "wecom:1", thread: str = "thr-1"):
    return store.register(
        thread_id=thread,
        agent_id="host",
        user_id=1,
        session_key=session_key,
        channel_type="wecom",
        action_requests=[{"name": "edit", "args": {}}],
        review_configs=None,
    )


def _fake_gateway(store: HitlPendingStore) -> SimpleNamespace:
    hub = SimpleNamespace(push_to_user=AsyncMock())
    processor = SimpleNamespace(
        hitl_coordinator=SimpleNamespace(store=store),
    )
    return SimpleNamespace(processor=processor, ws_hub=hub)


def test_register_records_owner_and_lease(tmp_path: Path) -> None:
    _services, repo = _setup(tmp_path)
    store = HitlPendingStore(repo=repo, instance_id="inst-a")
    record = _register(store)
    assert record.owner_instance_id == "inst-a"
    assert record.lease_until is not None and record.lease_until > 0

    row = next(r for r in repo.list_all() if r.pending_id == record.pending_id)
    assert row.owner_instance_id == "inst-a"
    assert row.lease_until == record.lease_until


@pytest.mark.asyncio
async def test_orphan_sweep_expires_dead_owner_and_lease_then_closes_cron_run(
    tmp_path: Path,
) -> None:
    services, repo = _setup(tmp_path)
    ha = HaStateRepo(services.db)
    ha.touch_presence("alive-inst")

    dead_store = HitlPendingStore(repo=repo, instance_id="dead-inst")
    dead = _register(dead_store, thread="thr-dead")

    expired_store = HitlPendingStore(repo=repo, instance_id="alive-inst")
    expired = _register(expired_store, thread="thr-expired")

    live_store = HitlPendingStore(repo=repo, instance_id="alive-inst")
    live = _register(live_store, thread="thr-live")

    row = next(r for r in repo.list_all() if r.pending_id == expired.pending_id)
    repo.upsert(
        type(row)(
            **{
                **{k: getattr(row, k) for k in row.__dataclass_fields__},
                "lease_until": 1,
            }
        )
    )

    # Cron run waiting on the dead owner's approval.
    services.cron_run_repo.open(
        run_id="run-1",
        cron_id="cron-1",
        agent_id="host",
        user_id=1,
        session_key="wecom:1",
    )
    services.cron_run_repo.attach(
        "run-1",
        thread_id="thr-dead",
        status="waiting_approval",
        pending_id=dead.pending_id,
    )

    gateway = _fake_gateway(dead_store)
    rows = await reap_orphaned_hitl(gateway, services.repos)
    by_id = {r.pending_id: r for r in rows}
    assert by_id[dead.pending_id].status == "interrupted"
    assert by_id[expired.pending_id].status == "expired"
    assert live.pending_id not in by_id

    all_rows = {r.pending_id: r for r in repo.list_all()}
    assert all_rows[dead.pending_id].status == "interrupted"
    assert all_rows[expired.pending_id].status == "expired"
    assert all_rows[live.pending_id].status == "pending"

    run = services.cron_run_repo.active_for_thread("thr-dead")
    assert run is None  # closing the waiting_approval row removed it from active
    runs = services.cron_run_repo.list_for_cron("cron-1")
    assert runs[0].status == "failed"
    assert runs[0].finished_at is not None

    gateway.ws_hub.push_to_user.assert_awaited()
    frames = [call.args[1] for call in gateway.ws_hub.push_to_user.await_args_list]
    assert {f["type"] for f in frames} == {"hitl_pending_expired"}
    assert {f["pending_id"] for f in frames} == {dead.pending_id, expired.pending_id}


def test_cross_replica_owner_conflict_and_expiry(tmp_path: Path) -> None:
    services, repo = _setup(tmp_path)
    ha = HaStateRepo(services.db)
    ha.touch_presence("owner-a")

    store_a = HitlPendingStore(repo=repo, instance_id="owner-a")
    record = _register(store_a)
    store_b = HitlPendingStore(repo=repo, instance_id="owner-b")

    seen = store_b.get(record.pending_id)
    assert seen is not None
    assert store_b.owner_conflict(seen) == "remote"

    with services.db.transaction() as conn:
        conn.execute(
            "UPDATE instance_presence SET last_seen_at = last_seen_at - 120 "
            "WHERE instance_id = 'owner-a'"
        )
    stale = store_b.get(record.pending_id)
    assert stale is not None
    assert store_b.owner_conflict(stale) == "interrupted"

    # A record whose lease has passed is expired even when the owner is alive.
    ha.touch_presence("owner-a")
    row = next(r for r in repo.list_all() if r.pending_id == record.pending_id)
    repo.upsert(
        type(row)(
            **{
                **{k: getattr(row, k) for k in row.__dataclass_fields__},
                "lease_until": 1,
            }
        )
    )
    expired = store_a.get(record.pending_id)
    assert expired is not None and expired.status == "expired"
    assert store_a.owner_conflict(expired) == "expired"
