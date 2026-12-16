"""HA failover primitives on a live PostgreSQL schema (two simulated replicas).

Full process-kill drills live in ``deploy/docker/ha-drill.sh``; these tests pin
the lease/slot helpers that make takeover deterministic across replicas.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.support.postgresql import postgres_test_schema, requires_postgresql

pytestmark = [requires_postgresql, pytest.mark.postgresql]


def test_system_job_slot_takeover_after_expiry() -> None:
    from octop.infra.db.repos.ha_state import HaStateRepo

    with postgres_test_schema("ha_slot") as url:
        from octop.infra.db.migrate import run_migrations
        from octop.infra.db.pool import PostgresPool

        first = PostgresPool(url)
        second = PostgresPool(url)
        try:
            run_migrations(first)
            ha_a = HaStateRepo(first)
            ha_b = HaStateRepo(second)
            barrier = threading.Barrier(2)

            def claim(ha: HaStateRepo, *, barrier: threading.Barrier = barrier) -> bool:
                barrier.wait(timeout=10)
                return ha.claim_system_job("team_sweeper", period_seconds=60)

            with ThreadPoolExecutor(max_workers=2) as workers:
                fut_a = workers.submit(claim, ha_a)
                fut_b = workers.submit(claim, ha_b)
                results = [fut_a.result(timeout=30), fut_b.result(timeout=30)]
            assert results.count(True) == 1
            winner = ha_a if results[0] else ha_b
            loser = ha_b if results[0] else ha_a
            assert winner.claim_system_job("team_sweeper", period_seconds=60) is False
            with first.transaction() as conn:
                conn.execute("UPDATE system_job_runs SET next_due_at = 0")
            assert loser.claim_system_job("team_sweeper", period_seconds=60) is True
        finally:
            first.close()
            second.close()


def test_job_claim_takeover_after_lease_expiry() -> None:
    from octop.infra.db.repos.ha_state import HaStateRepo

    with postgres_test_schema("ha_claim") as url:
        from octop.infra.db.migrate import run_migrations
        from octop.infra.db.pool import PostgresPool

        first = PostgresPool(url)
        second = PostgresPool(url)
        try:
            run_migrations(first)
            ha_a = HaStateRepo(first)
            ha_b = HaStateRepo(second)
            assert ha_a.claim_job("knowledge_index:doc-1", "a", lease_seconds=600) is True
            assert ha_b.claim_job("knowledge_index:doc-1", "b", lease_seconds=600) is False
            assert ha_b.renew_job("knowledge_index:doc-1", "b", lease_seconds=600) is False
            with first.transaction() as conn:
                conn.execute("UPDATE job_claims SET lease_until = 0")
            assert ha_b.claim_job("knowledge_index:doc-1", "b", lease_seconds=600) is True
            assert ha_a.job_owner("knowledge_index:doc-1") == "b"
        finally:
            first.close()
            second.close()


def test_presence_heartbeat_distinguishes_live_and_dead_owners() -> None:
    from octop.infra.db.repos.ha_state import HaStateRepo

    with postgres_test_schema("ha_presence") as url:
        from octop.infra.db.migrate import run_migrations
        from octop.infra.db.pool import PostgresPool

        pool = PostgresPool(url)
        try:
            run_migrations(pool)
            ha = HaStateRepo(pool)
            ha.touch_presence("live")
            assert ha.presence_alive("live", ttl_seconds=60) is True
            assert ha.presence_alive("dead", ttl_seconds=60) is False
            with pool.transaction() as conn:
                conn.execute("UPDATE instance_presence SET last_seen_at = last_seen_at - 120")
            assert ha.presence_alive("live", ttl_seconds=60) is False
        finally:
            pool.close()
