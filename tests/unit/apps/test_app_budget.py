"""Unit tests for per-app daily token-budget reservations (migration 058)."""

from __future__ import annotations

from pathlib import Path

import pytest

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.app_budget import AppBudgetRepo
from octop.infra.db.repos.usage import UsageRepo
from octop.infra.errors import ErrorCode, OctopError


def _world(tmp_path: Path) -> tuple[SqlitePool, AppBudgetRepo, UsageRepo]:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    return pool, AppBudgetRepo(pool), UsageRepo(pool)


def test_reserve_checks_used_and_reserved_tokens_atomically(tmp_path: Path) -> None:
    pool, budget, usage = _world(tmp_path)
    try:
        now = 1_000_000
        usage.record(
            agent_id="a1",
            user_id=1,
            app_id="app_1",
            input_tokens=300,
            output_tokens=0,
            source="app_task",
            ts=now,
        )
        first = budget.reserve(
            app_id="app_1",
            tokens=400,
            budget=1000,
            source="app_task",
            task_id="tsk_1",
            now=now,
        )
        assert first.tokens == 400
        assert first.used == 300
        assert first.reserved == 0
        assert first.day_start == (now // 86_400) * 86_400
        assert first.expires_at == now + 600
        assert budget.reserved_tokens("app_1", now=now) == 400

        with pytest.raises(OctopError) as exc:
            budget.reserve(app_id="app_1", tokens=400, budget=1000, now=now)
        assert exc.value.code is ErrorCode.APP_BUSY
        assert exc.value.details == {"used": 300, "budget": 1000, "reserved": 400}

        second = budget.reserve(app_id="app_1", tokens=300, budget=1000, now=now)
        assert second.tokens == 300
        assert budget.reserved_tokens("app_1", now=now) == 700
        with pytest.raises(OctopError) as exc:
            budget.reserve(app_id="app_1", tokens=1, budget=1000, now=now)
        assert exc.value.code is ErrorCode.APP_BUSY
        assert exc.value.details["reserved"] == 700

        assert budget.release(first.reservation_id) is True
        assert budget.release(first.reservation_id) is False
        assert budget.reserved_tokens("app_1", now=now) == 300
        assert budget.release(second.reservation_id) is True
    finally:
        pool.close()


def test_reserve_only_counts_usage_for_the_current_day_bucket(tmp_path: Path) -> None:
    pool, budget, usage = _world(tmp_path)
    try:
        now = 1_000_000
        day_start = (now // 86_400) * 86_400
        usage.record(
            agent_id="a1",
            user_id=1,
            app_id="app_1",
            input_tokens=500,
            output_tokens=0,
            source="app_task",
            ts=day_start - 1,
        )
        reservation = budget.reserve(app_id="app_1", tokens=1000, budget=1000, now=now)
        assert reservation.used == 0
        budget.release(reservation.reservation_id)
    finally:
        pool.close()


def test_expired_reservations_are_reclaimed(tmp_path: Path) -> None:
    pool, budget, _usage = _world(tmp_path)
    try:
        first = budget.reserve(
            app_id="app_1",
            tokens=800,
            budget=1000,
            ttl_seconds=10,
            now=950_400,
        )
        assert budget.reserved_tokens("app_1", now=950_405) == 800
        assert budget.reserved_tokens("app_1", now=950_410) == 0
        second = budget.reserve(app_id="app_1", tokens=800, budget=1000, now=950_410)
        assert second.reservation_id != first.reservation_id
        with pool.connect() as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM app_budget_reservations WHERE reservation_id = ?",
                    (first.reservation_id,),
                ).fetchone()[0]
                == 0
            )
        budget.release(second.reservation_id)
    finally:
        pool.close()


def test_usage_write_settles_app_budget_reservation_atomically(tmp_path: Path) -> None:
    pool, budget, usage = _world(tmp_path)
    try:
        now = 1_000_000
        reservation = budget.reserve(
            app_id="app_1",
            tokens=400,
            budget=1000,
            source="app_task",
            task_id="tsk_1",
            now=now,
        )
        usage.record(
            agent_id="a1",
            user_id=1,
            app_id="app_1",
            input_tokens=150,
            output_tokens=30,
            source="app_task",
            ts=now,
            app_reservation_id=reservation.reservation_id,
        )
        assert budget.reserved_tokens("app_1", now=now) == 0
        assert budget.release(reservation.reservation_id) is False
        remaining = budget.reserve(app_id="app_1", tokens=820, budget=1000, now=now)
        assert remaining.used == 180
        with pytest.raises(OctopError) as exc:
            budget.reserve(app_id="app_1", tokens=1, budget=1000, now=now)
        assert exc.value.code is ErrorCode.APP_BUSY
        budget.release(remaining.reservation_id)
    finally:
        pool.close()


def test_reservations_are_scoped_per_app(tmp_path: Path) -> None:
    pool, budget, _usage = _world(tmp_path)
    try:
        now = 1_000_000
        first = budget.reserve(app_id="app_1", tokens=900, budget=1000, now=now)
        second = budget.reserve(app_id="app_2", tokens=900, budget=1000, now=now)
        assert budget.reserved_tokens("app_1", now=now) == 900
        assert budget.reserved_tokens("app_2", now=now) == 900
        budget.release(first.reservation_id)
        budget.release(second.reservation_id)
    finally:
        pool.close()


def test_rejected_app_budget_increments_metric(tmp_path: Path) -> None:
    import asyncio
    import time

    from octop.infra.metrics import METRICS

    pool, budget, _usage = _world(tmp_path)
    try:
        budget.reserve(app_id="app_1", tokens=1000, budget=1000, now=int(time.time()))
        before = METRICS.snapshot()["app_budget_rejected_total"]
        from octop.infra.apps.budget import reserve_app_budget

        with pytest.raises(OctopError) as exc:
            asyncio.run(
                reserve_app_budget(
                    budget,
                    app_id="app_1",
                    tokens=1,
                    budget=1000,
                )
            )
        assert exc.value.code is ErrorCode.APP_BUSY
        assert METRICS.snapshot()["app_budget_rejected_total"] == before + 1
    finally:
        pool.close()
