"""Unit tests for cross-replica metrics aggregation (migration 059)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.metrics import MetricsRepo
from octop.infra.metrics import Metrics
from octop.infra.metrics_cluster import MetricsReporter, aggregate_cluster_metrics


def _pool(tmp_path: Path) -> SqlitePool:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    return pool


def test_metrics_reporter_sums_counters_and_maxes_gauges(
    tmp_path: Path,
) -> None:
    pool = _pool(tmp_path)
    try:
        repo = MetricsRepo(pool)
        metrics_a = Metrics()
        metrics_b = Metrics()
        reporter_a = MetricsReporter(
            repo=repo,
            instance_id="replica-a",
            role="ha",
            version="1.0.0",
            started_at=100,
            metrics=metrics_a,
        )
        reporter_b = MetricsReporter(
            repo=repo,
            instance_id="replica-b",
            role="ha",
            version="1.0.0",
            started_at=200,
            metrics=metrics_b,
        )
        metrics_a.inc("messages_total", 3)
        metrics_a.inc("stream_errors_total", 1)
        metrics_a.set("agent_active", 2)
        metrics_a.set("light_app_schedule_backlog", 4)
        metrics_b.inc("messages_total", 2)
        metrics_b.set("agent_active", 2)
        metrics_b.set("light_app_schedule_backlog", 7)
        reporter_a.flush()
        reporter_b.flush()

        snapshot = reporter_a.cluster_snapshot()
        assert snapshot["messages_total"] == 5
        assert snapshot["stream_errors_total"] == 1
        assert snapshot["cron_errors_total"] == 0
        assert snapshot["agent_active"] == 2
        assert snapshot["light_app_schedule_backlog"] == 7

        restarted = Metrics()
        reporter_c = MetricsReporter(
            repo=repo,
            instance_id="replica-c",
            role="ha",
            version="1.0.0",
            started_at=300,
            metrics=restarted,
        )
        restarted.inc("messages_total", 1)
        reporter_c.flush()
        assert reporter_c.cluster_snapshot()["messages_total"] == 6
    finally:
        pool.close()


def test_reporter_keeps_deltas_when_counter_flush_fails(tmp_path: Path) -> None:
    pool = _pool(tmp_path)
    try:
        metrics = Metrics()
        metrics.inc("messages_total", 5)

        class _FailingRepo(MetricsRepo):
            def add_counter_deltas(self, deltas: Any, *, now: int | None = None) -> None:
                raise RuntimeError("db unavailable")

        reporter = MetricsReporter(
            repo=_FailingRepo(pool),
            instance_id="replica-a",
            metrics=metrics,
        )
        with pytest.raises(RuntimeError):
            reporter.flush()
        assert metrics.pending_counter_deltas() == {"messages_total": 5}
        metrics.inc("messages_total", 1)
        assert metrics.pending_counter_deltas() == {"messages_total": 6}
    finally:
        pool.close()


def test_repo_filters_and_purges_stale_instance_snapshots(tmp_path: Path) -> None:
    pool = _pool(tmp_path)
    try:
        repo = MetricsRepo(pool)
        repo.add_counter_deltas({"messages_total": 3}, now=100)
        assert repo.counter_totals() == {"messages_total": 3}
        repo.add_counter_deltas({"messages_total": 4}, now=110)
        assert repo.counter_totals() == {"messages_total": 7}

        repo.upsert_instance_snapshot(
            instance_id="old",
            role="ha",
            version="1",
            started_at=1,
            metrics={"agent_active": 1},
            now=100,
        )
        repo.upsert_instance_snapshot(
            instance_id="new",
            role="ha",
            version="1",
            started_at=2,
            metrics={"agent_active": 2},
            now=160,
        )
        live = repo.list_instances(ttl_seconds=60, now=170)
        assert [row.instance_id for row in live] == ["new"]
        assert live[0].metrics == {"agent_active": 2}
        assert repo.purge_stale_instances(ttl_seconds=60, now=170) == 1
        assert repo.list_instances(ttl_seconds=60, now=1000) == []
        assert repo.remove_instance("new") is True
        assert repo.remove_instance("new") is False
    finally:
        pool.close()


def test_aggregate_cluster_metrics_uses_local_snapshot_as_key_set(tmp_path: Path) -> None:
    pool = _pool(tmp_path)
    try:
        repo = MetricsRepo(pool)
        repo.add_counter_deltas({"messages_total": 9})
        repo.upsert_instance_snapshot(
            instance_id="a",
            role="single",
            version="1",
            started_at=1,
            metrics={"agent_active": 4, "light_app_schedule_backlog": 2},
        )
        instances = repo.list_instances(ttl_seconds=60)
        result = aggregate_cluster_metrics(
            local_snapshot={
                "messages_total": 0,
                "agent_active": 3,
                "light_app_schedule_backlog": 6,
            },
            counter_totals=repo.counter_totals(),
            instances=instances,
        )
        assert result == {
            "messages_total": 9,
            "agent_active": 4,
            "light_app_schedule_backlog": 6,
        }
    finally:
        pool.close()
