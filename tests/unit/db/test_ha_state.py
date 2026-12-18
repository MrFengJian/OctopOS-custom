"""Unit tests for HA coordination state (migration 053 tables)."""

from __future__ import annotations

from pathlib import Path

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.ha_state import HaStateRepo


def _repo(tmp_path: Path) -> tuple[SqlitePool, HaStateRepo]:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    return pool, HaStateRepo(pool)


def test_job_claim_is_exclusive_and_expires(tmp_path: Path) -> None:
    pool, ha = _repo(tmp_path)
    try:
        assert ha.claim_job("k1", "a", lease_seconds=60) is True
        assert ha.claim_job("k1", "b", lease_seconds=60) is False
        assert ha.job_owner("k1") == "a"
        assert ha.renew_job("k1", "b", lease_seconds=60) is False
        assert ha.renew_job("k1", "a", lease_seconds=60) is True
        with pool.transaction() as conn:
            conn.execute("UPDATE job_claims SET lease_until = 0 WHERE job_key = 'k1'")
        assert ha.claim_job("k1", "b", lease_seconds=60) is True
        assert ha.job_owner("k1") == "b"
        assert ha.job_live("k1") is True
        assert ha.release_job("k1", "a") is False
        assert ha.release_job("k1", "b") is True
        assert ha.job_owner("k1") is None
        assert ha.job_live("k1") is False
    finally:
        pool.close()


def test_same_owner_reclaim_refreshes_without_letting_others_in(tmp_path: Path) -> None:
    _pool, ha = _repo(tmp_path)
    assert ha.claim_job("k", "a", lease_seconds=60) is True
    assert ha.claim_job("k", "b", lease_seconds=60, allow_same_owner=True) is False
    assert ha.claim_job("k", "a", lease_seconds=60, allow_same_owner=True) is True


def test_system_job_slot_has_one_winner_per_period(tmp_path: Path) -> None:
    pool, ha = _repo(tmp_path)
    try:
        assert ha.claim_system_job("sweeper", period_seconds=60) is True
        assert ha.claim_system_job("sweeper", period_seconds=60) is False
        with pool.transaction() as conn:
            conn.execute("UPDATE system_job_runs SET next_due_at = 0 WHERE job_id = 'sweeper'")
        assert ha.claim_system_job("sweeper", period_seconds=60) is True
    finally:
        pool.close()


def test_proactive_care_slot_respects_gap(tmp_path: Path) -> None:
    pool, ha = _repo(tmp_path)
    try:
        assert ha.claim_care_slot("agent-1", gap_seconds=3600) is True
        assert ha.claim_care_slot("agent-1", gap_seconds=3600) is False
        assert ha.claim_care_slot("agent-2", gap_seconds=3600) is True
        next_at = ha.care_next_allowed_at("agent-1")
        assert next_at is not None and next_at > 0
        with pool.transaction() as conn:
            conn.execute(
                "UPDATE proactive_care_state SET next_allowed_at = 0 WHERE agent_id = 'agent-1'"
            )
        assert ha.claim_care_slot("agent-1", gap_seconds=3600) is True
    finally:
        pool.close()


def test_presence_alive_respects_ttl(tmp_path: Path) -> None:
    pool, ha = _repo(tmp_path)
    try:
        assert ha.presence_alive("a", ttl_seconds=60) is False
        ha.touch_presence("a")
        assert ha.presence_alive("a", ttl_seconds=60) is True
        with pool.transaction() as conn:
            conn.execute("UPDATE instance_presence SET last_seen_at = last_seen_at - 120")
        assert ha.presence_alive("a", ttl_seconds=60) is False
        ha.remove_presence("a")
        assert ha.presence_alive("a", ttl_seconds=60) is False
    finally:
        pool.close()


def test_presence_records_version_and_timezone(tmp_path: Path) -> None:
    pool, ha = _repo(tmp_path)
    try:
        ha.touch_presence("a", version="1.0.3b9", timezone="Asia/Shanghai")
        rows = ha.list_presence(ttl_seconds=60)
        assert len(rows) == 1
        assert rows[0].instance_id == "a"
        assert rows[0].version == "1.0.3b9"
        assert rows[0].timezone == "Asia/Shanghai"

        ha.touch_presence("a", version="1.0.4", timezone="UTC")
        updated = ha.list_presence(ttl_seconds=60)
        assert [(r.version, r.timezone) for r in updated] == [("1.0.4", "UTC")]

        with pool.transaction() as conn:
            conn.execute("UPDATE instance_presence SET last_seen_at = last_seen_at - 120")
        assert ha.list_presence(ttl_seconds=60) == []
    finally:
        pool.close()
