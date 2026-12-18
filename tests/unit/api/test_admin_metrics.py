"""Unit tests for admin cluster metrics aggregation."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from octop.api.routers import admin
from octop.infra.db.repos.metrics import InstanceMetricsRow
from octop.infra.metrics import Metrics


class _Registry:
    def list_rows(self) -> list[object]:
        return [object(), object()]


def _server(reporter: Any, *, dialect: str = "postgresql") -> SimpleNamespace:
    return SimpleNamespace(
        app_runtime=SimpleNamespace(agent_registry=_Registry()),
        services=SimpleNamespace(db=SimpleNamespace(dialect=dialect)),
        metrics_reporter=reporter,
        instance_id="replica-a",
        _started_at=1_000,
    )


class _ClusterReporter:
    ttl_seconds = 60

    def __init__(self) -> None:
        self.calls = 0

    def cluster_view(self) -> tuple[dict[str, int], list[InstanceMetricsRow]]:
        self.calls += 1
        return (
            {"messages_total": 7, "agent_active": 2},
            [
                InstanceMetricsRow(
                    instance_id="replica-a",
                    role="ha",
                    version="1.0.3b9",
                    started_at=1000,
                    updated_at=2000,
                    metrics={"messages_total": 4, "agent_active": 2},
                ),
                InstanceMetricsRow(
                    instance_id="replica-b",
                    role="ha",
                    version="1.0.3b9",
                    started_at=1100,
                    updated_at=2100,
                    metrics={"messages_total": 3, "agent_active": 2},
                ),
            ],
        )


@pytest.mark.asyncio
async def test_admin_metrics_uses_cluster_aggregation_on_postgresql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("octop.infra.metrics.METRICS", Metrics())
    reporter = _ClusterReporter()
    server = _server(reporter)

    snapshot = await admin.metrics(_=None, server=server)
    assert snapshot == {"messages_total": 7, "agent_active": 2}
    assert reporter.calls == 1

    body = await admin.metrics_instances(_=None, server=server)
    assert body.aggregated == {"messages_total": 7, "agent_active": 2}
    assert body.local_instance_id == "replica-a"
    assert body.ttl_seconds == 60
    assert [item.instance_id for item in body.instances] == ["replica-a", "replica-b"]
    assert body.instances[0].local is True
    assert body.instances[1].local is False
    assert body.instances[0].metrics["messages_total"] == 4


@pytest.mark.asyncio
async def test_admin_metrics_falls_back_to_local_snapshot_on_reporter_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local = Metrics()
    monkeypatch.setattr("octop.infra.metrics.METRICS", local)

    class _BrokenReporter:
        ttl_seconds = 60

        def cluster_view(self) -> Any:
            raise RuntimeError("db unavailable")

    server = _server(_BrokenReporter())
    snapshot = await admin.metrics(_=None, server=server)
    assert snapshot["agent_active"] == 2
    assert snapshot["messages_total"] == 0

    body = await admin.metrics_instances(_=None, server=server)
    assert body.ttl_seconds == 0
    assert len(body.instances) == 1
    assert body.instances[0].instance_id == "replica-a"
    assert body.instances[0].local is True
    assert body.instances[0].metrics == body.aggregated


@pytest.mark.asyncio
async def test_admin_metrics_uses_local_snapshot_for_sqlite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local = Metrics()
    monkeypatch.setattr("octop.infra.metrics.METRICS", local)
    local.inc("messages_total", 3)
    server = _server(None, dialect="sqlite")

    snapshot = await admin.metrics(_=None, server=server)
    assert snapshot["messages_total"] == 3
    assert snapshot["agent_active"] == 2
