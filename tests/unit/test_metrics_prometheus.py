"""Unit tests for Prometheus text export of per-replica metrics."""

from __future__ import annotations

from pathlib import Path

import pytest

from octop.infra import metrics_prometheus
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.ha_state import HaStateRepo
from octop.infra.metrics import Metrics
from octop.infra.metrics_prometheus import (
    build_prometheus_text,
    record_http_request,
    record_turn_outcome,
    reset_http_metrics,
    reset_readiness_state,
    reset_turn_metrics,
    set_readiness_state,
)


@pytest.fixture(autouse=True)
def _clean_http_metrics() -> None:
    reset_http_metrics()
    reset_turn_metrics()
    reset_readiness_state()
    yield
    reset_http_metrics()
    reset_turn_metrics()
    reset_readiness_state()


def test_prometheus_text_bridges_metrics_and_http(monkeypatch: pytest.MonkeyPatch) -> None:
    metrics = Metrics()
    metrics.inc("messages_total", 3)
    metrics.set("agent_active", 2)
    monkeypatch.setattr(metrics_prometheus, "METRICS", metrics)
    record_http_request(method="GET", route="/api/health/live", status=200, duration_seconds=0.03)
    record_http_request(method="GET", route="/api/health/live", status=500, duration_seconds=0.8)

    text = build_prometheus_text(instance_id="inst-1", role="ha", version="1.0.3b9")
    assert "# TYPE octop_build_info gauge" in text
    assert 'octop_build_info{instance_id="inst-1",role="ha",version="1.0.3b9"} 1' in text
    assert "# TYPE octop_messages_total counter" in text
    assert 'octop_messages_total{instance_id="inst-1",role="ha",version="1.0.3b9"} 3' in text
    assert "# TYPE octop_agent_active gauge" in text
    assert 'octop_agent_active{instance_id="inst-1",role="ha",version="1.0.3b9"} 2' in text
    assert "# TYPE octop_http_requests_total counter" in text
    assert (
        'octop_http_requests_total{instance_id="inst-1",method="GET",role="ha",'
        'route="/api/health/live",status="200",version="1.0.3b9"} 1'
    ) in text
    assert (
        'octop_http_requests_total{instance_id="inst-1",method="GET",role="ha",'
        'route="/api/health/live",status="500",version="1.0.3b9"} 1'
    ) in text
    assert "# TYPE octop_http_request_duration_seconds histogram" in text
    assert (
        'octop_http_request_duration_seconds_bucket{instance_id="inst-1",le="0.05",'
        'method="GET",role="ha",route="/api/health/live",version="1.0.3b9"} 1'
    ) in text
    assert (
        'octop_http_request_duration_seconds_bucket{instance_id="inst-1",le="+Inf",'
        'method="GET",role="ha",route="/api/health/live",version="1.0.3b9"} 2'
    ) in text
    assert (
        'octop_http_request_duration_seconds_count{instance_id="inst-1",method="GET",'
        'role="ha",route="/api/health/live",version="1.0.3b9"} 2'
    ) in text


def test_prometheus_text_escapes_label_values() -> None:
    record_http_request(
        method="GET",
        route='/api/q"x\\y\n',
        status=200,
        duration_seconds=0.01,
    )
    text = build_prometheus_text(instance_id="i", role="single", version="v")
    assert 'route="/api/q\\"x\\\\y\\n"' in text


def test_prometheus_text_includes_db_gauges(tmp_path: Path) -> None:
    pool = SqlitePool(tmp_path / "octop.db")
    try:
        run_migrations(pool)
        HaStateRepo(pool).touch_presence("live-1")
        text = build_prometheus_text(
            instance_id="inst-1",
            role="ha",
            version="1.0.3b9",
            db=pool,
        )
        assert "# TYPE octop_instances_live gauge" in text
        assert 'octop_instances_live{instance_id="inst-1",role="ha",version="1.0.3b9"} 1' in text
        assert 'octop_instances_live{instance_id="inst-1",role="ha",version="1.0.3b9"} 1' in text
        assert 'octop_job_claims_live{instance_id="inst-1",role="ha",version="1.0.3b9"} 0' in text
        assert (
            'octop_schema_version{component="core",instance_id="inst-1",role="ha",'
            'version="1.0.3b9"}'
        ) in text
        assert 'component="fork"' in text
    finally:
        pool.close()


def test_prometheus_text_includes_turn_histogram_and_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metrics = Metrics()
    monkeypatch.setattr(metrics_prometheus, "METRICS", metrics)
    record_turn_outcome(success=True, duration_seconds=0.2)
    record_turn_outcome(success=False, duration_seconds=1.5)
    set_readiness_state(False, "schema_mismatch")
    text = build_prometheus_text(instance_id="i", role="ha", version="v")
    assert 'octop_turn_success_total{instance_id="i",role="ha",version="v"} 1' in text
    assert 'octop_turn_failure_total{instance_id="i",role="ha",version="v"} 1' in text
    assert 'octop_turn_duration_ms_total{instance_id="i",role="ha",version="v"} 1700' in text
    assert "# TYPE octop_turn_duration_seconds histogram" in text
    assert (
        'octop_turn_duration_seconds_count{instance_id="i",outcome="ok",role="ha",version="v"} 1'
        in text
    )
    assert (
        'octop_turn_duration_seconds_count{instance_id="i",outcome="error",role="ha",version="v"} 1'
        in text
    )
    assert 'octop_ready{instance_id="i",role="ha",version="v"} 0' in text
    assert (
        'octop_readiness_reason{instance_id="i",reason="schema_mismatch",role="ha",version="v"} 1'
        in text
    )


def test_prometheus_text_includes_db_queue_and_pool_gauges(tmp_path: Path) -> None:
    pool = SqlitePool(tmp_path / "octop.db")
    try:
        run_migrations(pool)
        text = build_prometheus_text(
            instance_id="inst-1",
            role="single",
            version="v",
            db=pool,
        )
        assert "octop_channels_enabled{" in text
        assert "octop_cron_jobs_enabled{" in text
        assert "octop_light_app_schedules_enabled{" in text
        assert 'octop_db_pool_size{instance_id="inst-1",role="single",version="v"} 1' in text
        assert 'octop_db_pool_available{instance_id="inst-1",role="single",version="v"} 1' in text
    finally:
        pool.close()
