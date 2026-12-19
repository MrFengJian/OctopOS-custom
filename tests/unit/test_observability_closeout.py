"""WP1.3 observability closeout: metrics hooks, exporter, and monitoring assets."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from octop.config import OctopConfig
from octop.infra import metrics_prometheus
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.metrics import METRICS, Metrics
from octop.infra.metrics_prometheus import build_prometheus_text


def test_prometheus_exports_closeout_metrics_and_db_gauges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    metrics = Metrics()
    for name in (
        "lease_renewal_failures_total",
        "channel_lease_takeover_total",
        "cron_lease_lost_total",
        "workspace_probe_failures_total",
        "quota_db_fail_closed_total",
        "runtime_reconcile_duration_ms_total",
    ):
        metrics.inc(name, 1)
    monkeypatch.setattr(metrics_prometheus, "METRICS", metrics)
    pool = SqlitePool(tmp_path / "octop.db")
    try:
        run_migrations(pool)
        text = build_prometheus_text(
            instance_id="inst-1",
            role="ha",
            version="v",
            db=pool,
        )
        assert "octop_lease_renewal_failures_total{" in text
        assert "octop_channel_lease_takeover_total{" in text
        assert "octop_cron_lease_lost_total{" in text
        assert "octop_workspace_probe_failures_total{" in text
        assert "octop_quota_db_fail_closed_total{" in text
        assert "octop_runtime_reconcile_duration_ms_total{" in text
        assert "# TYPE octop_quota_db_fail_open_total counter" in text
        for gauge in (
            "octop_channels_leased",
            "octop_cron_jobs_leased",
            "octop_cron_runs_active",
            "octop_light_app_tasks_running",
            "octop_schema_expected_version",
            "octop_db_raw_connections",
        ):
            assert f"# TYPE {gauge} gauge" in text, gauge
    finally:
        pool.close()


def test_runtime_reconcile_records_runs_and_duration(tmp_path: Path) -> None:
    from octop.infra.agents.runtime_sync import RuntimeConfigReconciler

    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    try:
        reconciler = RuntimeConfigReconciler(manager=SimpleNamespace(), db=pool)
        before_runs = METRICS.snapshot()["runtime_reconcile_runs_total"]
        before_ms = METRICS.snapshot()["runtime_reconcile_duration_ms_total"]
        asyncio.run(reconciler.prime())
        asyncio.run(reconciler.reconcile_once())
        snap = METRICS.snapshot()
        assert snap["runtime_reconcile_runs_total"] == before_runs + 1
        assert snap["runtime_reconcile_duration_ms_total"] >= before_ms
    finally:
        pool.close()


def test_workspace_probe_failure_records_metric(monkeypatch: pytest.MonkeyPatch) -> None:
    from octop.infra.ha import HAConfigChecker

    monkeypatch.setenv("OCTOP_HA", "1")
    monkeypatch.setenv("OCTOP_TRUSTED_PROXIES", "10.0.0.0/8")
    agent = SimpleNamespace(
        agent_id="a1",
        name="bot",
        config_json=json.dumps({"backend": {"type": "s3", "bucket": "b", "region": "r"}}),
    )
    services = SimpleNamespace(
        db=SimpleNamespace(dialect="postgresql"),
        agent_repo=SimpleNamespace(list_all=lambda include_disabled=False: [agent]),
        storage_backend_repo=None,
    )
    checker = HAConfigChecker(
        config=OctopConfig(),
        services=services,
        probe_fn=lambda _spec: {"ok": False, "message": "down"},
        instance_id="inst-a",
        version="1.0.0",
    )
    before = METRICS.snapshot()["workspace_probe_failures_total"]
    report = checker.validate(probe=True, strict=True)
    assert report.reason == "workspace_backend_unreachable"
    assert METRICS.snapshot()["workspace_probe_failures_total"] == before + 1


def test_quota_db_errors_are_counted_as_fail_closed() -> None:
    from octop.infra.users.resource_policy import assert_token_quota_available
    from octop.infra.users.token_quota import reserve_token_quota

    class _BrokenRepo:
        def reserve(self, **_kwargs: Any) -> Any:
            raise RuntimeError("db down")

        def get(self, *_args: Any) -> Any:
            raise RuntimeError("db down")

        def total_tokens_for_user(self, _user_id: int) -> int:
            raise RuntimeError("db down")

    before = METRICS.snapshot()["quota_db_fail_closed_total"]
    with pytest.raises(RuntimeError):
        asyncio.run(reserve_token_quota(_BrokenRepo(), user_id=1))  # type: ignore[arg-type]
    with pytest.raises(RuntimeError):
        assert_token_quota_available(_BrokenRepo(), _BrokenRepo(), 1)
    assert METRICS.snapshot()["quota_db_fail_closed_total"] == before + 2


def test_thread_turn_lease_lost_records_metric() -> None:
    from octop.infra.gateway.thread_turn_lease import ThreadTurnLease

    class _FakeManager:
        renew_seconds = 0.05

        def renew(self, _key: str, _token: str) -> bool:
            return False

        def release(self, _key: str, _token: str) -> bool:
            return True

    async def _run() -> ThreadTurnLease:
        lease = ThreadTurnLease(
            _FakeManager(),  # type: ignore[arg-type]
            thread_id="thr-1",
            key="thread_turn:thr-1",
            token="inst:tok",
        )
        lease.start_heartbeat()
        await asyncio.sleep(0.15)
        await lease.release()
        return lease

    before = METRICS.snapshot()["thread_turn_lease_lost_total"]
    lease = asyncio.run(_run())
    assert lease.lost is True
    assert METRICS.snapshot()["thread_turn_lease_lost_total"] == before + 1


def _slug(heading: str) -> str:
    text = heading.strip().lower()
    text = re.sub(r"[^a-z0-9 -]", "", text)
    return re.sub(r"\s+", "-", text)


def test_monitoring_alert_metrics_and_runbooks_exist() -> None:
    repo = Path(__file__).resolve().parents[2]
    alerts = yaml.safe_load((repo / "deploy/monitoring/alerts.yml").read_text(encoding="utf-8"))
    rules = alerts["groups"][0]["rules"]
    assert len(rules) >= 15
    snapshot_names = {f"octop_{name}" for name in Metrics().snapshot()}
    dynamic_names = {
        "octop_build_info",
        "octop_http_requests_total",
        "octop_http_request_duration_seconds",
        "octop_http_request_duration_seconds_bucket",
        "octop_http_request_duration_seconds_sum",
        "octop_http_request_duration_seconds_count",
        "octop_turn_duration_seconds",
        "octop_ready",
        "octop_readiness_reason",
        "octop_instances_live",
        "octop_job_claims_live",
        "octop_light_app_tasks_queued",
        "octop_light_app_tasks_running",
        "octop_external_deliveries_active",
        "octop_channels_enabled",
        "octop_channels_leased",
        "octop_cron_jobs_enabled",
        "octop_cron_jobs_leased",
        "octop_cron_runs_active",
        "octop_light_app_schedules_enabled",
        "octop_schema_version",
        "octop_schema_expected_version",
        "octop_db_pool_size",
        "octop_db_pool_available",
        "octop_db_pool_waiting",
        "octop_db_raw_connections",
    }
    known = snapshot_names | dynamic_names | {"up"}
    readme = (repo / "deploy/monitoring/README.md").read_text(encoding="utf-8")
    anchors = {
        _slug(line.lstrip("#").strip()) for line in readme.splitlines() if line.startswith("### ")
    }
    for rule in rules:
        expr = str(rule["expr"])
        referenced = set(re.findall(r"\boctop_[a-zA-Z0-9_]+", expr))
        unknown = referenced - known
        assert not unknown, f"{rule['alert']} references unknown metrics: {unknown}"
        runbook = str(rule["annotations"]["runbook"])
        anchor = runbook.rsplit("#", 1)[-1]
        assert anchor in anchors, f"{rule['alert']} runbook anchor missing: {anchor}"

    dashboard = json.loads((repo / "deploy/monitoring/grafana-dashboard.json").read_text("utf-8"))
    ids = [panel["id"] for panel in dashboard["panels"]]
    assert len(ids) == len(set(ids))
    for panel in dashboard["panels"]:
        for target in panel.get("targets", []):
            referenced = set(re.findall(r"\boctop_[a-zA-Z0-9_]+", str(target["expr"])))
            unknown = referenced - known
            assert not unknown, f"dashboard {panel['title']} references unknown: {unknown}"
