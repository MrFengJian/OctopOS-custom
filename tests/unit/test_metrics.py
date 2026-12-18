"""tests/unit/test_metrics.py"""

from __future__ import annotations

from octop.infra.metrics import METRICS, Metrics


def test_metrics_inc_and_snapshot() -> None:
    m = Metrics()
    m.inc("messages_total")
    m.inc("messages_total", 4)
    m.inc("stream_errors_total")
    snap = m.snapshot()
    assert snap["messages_total"] == 5
    assert snap["stream_errors_total"] == 1
    assert snap["cron_runs_total"] == 0


def test_metrics_set() -> None:
    m = Metrics()
    m.set("agent_active", 3)
    assert m.snapshot()["agent_active"] == 3


def test_singleton_exists() -> None:
    snap = METRICS.snapshot()
    assert "messages_total" in snap
    assert "agent_active" in snap


def test_counter_deltas_drain_and_restore() -> None:
    m = Metrics()
    m.inc("messages_total", 2)
    m.inc("messages_total", 3)
    m.inc("stream_errors_total")
    m.set("agent_active", 4)
    assert m.pending_counter_deltas() == {
        "messages_total": 5,
        "stream_errors_total": 1,
    }
    deltas = m.drain_counter_deltas()
    assert deltas == {"messages_total": 5, "stream_errors_total": 1}
    assert m.pending_counter_deltas() == {}
    m.inc("messages_total", 1)
    m.restore_counter_deltas(deltas)
    assert m.pending_counter_deltas() == {"messages_total": 6, "stream_errors_total": 1}
    assert m.snapshot()["messages_total"] == 6
    assert m.snapshot()["agent_active"] == 4
