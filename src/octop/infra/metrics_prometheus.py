"""Prometheus text exposition for per-replica runtime metrics.

Existing in-process ``METRICS`` counters are bridged first; HTTP request metrics
and a few DB-derived HA gauges are exported alongside them. Replicas carry
``instance_id`` / ``role`` / ``version`` labels so an external Prometheus can
aggregate across pods without cross-replica memory merging.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Mapping
from typing import Any

from octop.infra.metrics import GAUGE_METRICS, METRICS

logger = logging.getLogger(__name__)

HTTP_DURATION_BUCKETS: tuple[float, ...] = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

_HTTP_LOCK = threading.Lock()
_HTTP_REQUESTS: dict[tuple[str, str, int], int] = {}
_HTTP_DURATION: dict[tuple[str, str], dict[str, Any]] = {}
_TURN_LOCK = threading.Lock()
_TURN_DURATION: dict[str, dict[str, Any]] = {}
_READY_LOCK = threading.Lock()
_READY_OK = True
_READY_REASON = ""


def record_http_request(
    *,
    method: str,
    route: str,
    status: int,
    duration_seconds: float,
) -> None:
    method = (method or "UNKNOWN").upper()
    route = route or "unmatched"
    status = int(status or 0)
    duration = max(0.0, float(duration_seconds))
    with _HTTP_LOCK:
        key = (method, route, status)
        _HTTP_REQUESTS[key] = _HTTP_REQUESTS.get(key, 0) + 1
        bucket_key = (method, route)
        entry = _HTTP_DURATION.get(bucket_key)
        if entry is None:
            entry = {
                "buckets": [0 for _ in range(len(HTTP_DURATION_BUCKETS) + 1)],
                "sum": 0.0,
                "count": 0,
            }
            _HTTP_DURATION[bucket_key] = entry
        buckets: list[int] = entry["buckets"]
        for index, bound in enumerate(HTTP_DURATION_BUCKETS):
            if duration <= bound:
                buckets[index] += 1
        buckets[-1] += 1  # +Inf
        entry["sum"] = float(entry["sum"]) + duration
        entry["count"] = int(entry["count"]) + 1


def reset_http_metrics() -> None:
    with _HTTP_LOCK:
        _HTTP_REQUESTS.clear()
        _HTTP_DURATION.clear()


def record_turn_outcome(*, success: bool, duration_seconds: float) -> None:
    duration = max(0.0, float(duration_seconds))
    outcome = "ok" if success else "error"
    METRICS.inc("turn_success_total" if success else "turn_failure_total")
    METRICS.inc("turn_duration_ms_total", int(duration * 1000))
    with _TURN_LOCK:
        entry = _TURN_DURATION.get(outcome)
        if entry is None:
            entry = {
                "buckets": [0 for _ in range(len(HTTP_DURATION_BUCKETS) + 1)],
                "sum": 0.0,
                "count": 0,
            }
            _TURN_DURATION[outcome] = entry
        buckets: list[int] = entry["buckets"]
        for index, bound in enumerate(HTTP_DURATION_BUCKETS):
            if duration <= bound:
                buckets[index] += 1
        buckets[-1] += 1
        entry["sum"] = float(entry["sum"]) + duration
        entry["count"] = int(entry["count"]) + 1


def reset_turn_metrics() -> None:
    with _TURN_LOCK:
        _TURN_DURATION.clear()


def set_readiness_state(ok: bool, reason: str = "") -> None:
    global _READY_OK, _READY_REASON
    with _READY_LOCK:
        _READY_OK = bool(ok)
        _READY_REASON = "" if ok else str(reason or "")


def reset_readiness_state() -> None:
    set_readiness_state(True)


def _escape_label(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_labels(labels: Mapping[str, Any]) -> str:
    if not labels:
        return ""
    parts = [f'{key}="{_escape_label(value)}"' for key, value in sorted(labels.items())]
    return "{" + ",".join(parts) + "}"


def _format_number(value: Any) -> str:
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return f"{number:.6f}".rstrip("0").rstrip(".")


class _Writer:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self._typed: set[tuple[str, str]] = set()

    def metric(self, name: str, kind: str, help_text: str) -> None:
        key = (name, kind)
        if key in self._typed:
            return
        self._typed.add(key)
        self.lines.append(f"# HELP {name} {help_text}")
        self.lines.append(f"# TYPE {name} {kind}")

    def sample(self, name: str, labels: Mapping[str, Any], value: Any) -> None:
        self.lines.append(f"{name}{_format_labels(labels)} {_format_number(value)}")


def _db_gauges(db: Any) -> list[tuple[str, dict[str, str], float, str]]:
    """Collect a few DB-derived HA/queue gauges; failures are non-fatal."""
    if db is None:
        return []
    from octop.infra.db.lease import unix_now_sql  # noqa: PLC0415

    dialect = str(getattr(db, "dialect", "sqlite") or "sqlite")
    now = unix_now_sql(dialect)
    queries: list[tuple[str, str, str]] = [
        (
            "octop_instances_live",
            "Live Octop replicas in instance_presence.",
            f"SELECT COUNT(*) FROM instance_presence WHERE last_seen_at >= {now} - 60",
        ),
        (
            "octop_job_claims_live",
            "Live DB job claims.",
            f"SELECT COUNT(*) FROM job_claims WHERE lease_until > {now}",
        ),
        (
            "octop_light_app_tasks_queued",
            "Queued MiniApp AI tasks.",
            "SELECT COUNT(*) FROM light_app_tasks WHERE status = 'queued'",
        ),
        (
            "octop_external_deliveries_active",
            "External deliveries waiting, running or pending retry.",
            "SELECT COUNT(*) FROM external_deliveries "
            "WHERE status IN ('pending', 'delivering', 'failed')",
        ),
        (
            "octop_channels_enabled",
            "Enabled IM channels.",
            "SELECT COUNT(*) FROM channels WHERE enabled = 1",
        ),
        (
            "octop_channels_leased",
            "Channels currently holding a runtime lease.",
            "SELECT COUNT(*) FROM channels "
            f"WHERE runtime_lease_until IS NOT NULL AND runtime_lease_until > {now}",
        ),
        (
            "octop_cron_jobs_enabled",
            "Enabled cron jobs.",
            "SELECT COUNT(*) FROM cron_jobs WHERE enabled = 1",
        ),
        (
            "octop_cron_jobs_leased",
            "Cron jobs currently holding a run lease.",
            "SELECT COUNT(*) FROM cron_jobs "
            f"WHERE run_lease_until IS NOT NULL AND run_lease_until > {now}",
        ),
        (
            "octop_cron_runs_active",
            "Cron runs queued, running, or waiting for approval.",
            "SELECT COUNT(*) FROM cron_runs "
            "WHERE status IN ('queued', 'running', 'waiting_approval')",
        ),
        (
            "octop_light_app_schedules_enabled",
            "Enabled MiniApp schedules.",
            "SELECT COUNT(*) FROM light_app_schedules WHERE enabled = 1",
        ),
        (
            "octop_light_app_tasks_running",
            "MiniApp AI tasks currently running.",
            "SELECT COUNT(*) FROM light_app_tasks WHERE status = 'running'",
        ),
    ]
    out: list[tuple[str, dict[str, str], float, str]] = []
    for name, help_text, sql in queries:
        try:
            with db.connect() as conn:
                row = conn.execute(sql).fetchone()
            value = int(row[0] if row is not None else 0)
            out.append((name, {}, float(value), help_text))
        except Exception:  # noqa: BLE001 - scrape should survive optional tables
            logger.debug("prometheus DB gauge %s failed", name, exc_info=True)
    try:
        from octop.infra.db.migrate import current_core_schema_version  # noqa: PLC0415
        from octop.infra.db.octopos_migrations import current_version  # noqa: PLC0415

        out.append(
            (
                "octop_schema_version",
                {"component": "core"},
                float(current_core_schema_version(db)),
                "Applied schema version.",
            )
        )
        out.append(
            (
                "octop_schema_version",
                {"component": "fork"},
                float(current_version(db)),
                "Applied fork schema version.",
            )
        )
        from octop.infra.db.migrate import max_core_schema_version  # noqa: PLC0415
        from octop.infra.db.octopos_migrations import max_discovered_version  # noqa: PLC0415

        out.append(
            (
                "octop_schema_expected_version",
                {"component": "core"},
                float(max_core_schema_version(dialect)),
                "Schema version expected by this build.",
            )
        )
        out.append(
            (
                "octop_schema_expected_version",
                {"component": "fork"},
                float(max_discovered_version(dialect)),
                "Fork schema version expected by this build.",
            )
        )
    except Exception:  # noqa: BLE001 - optional diagnostic
        logger.debug("prometheus schema version gauges failed", exc_info=True)
    try:
        from octop.infra.db.pg_runtime import raw_connection_count  # noqa: PLC0415

        out.append(
            (
                "octop_db_raw_connections",
                {},
                float(raw_connection_count()),
                "Open raw PostgreSQL connections in this process.",
            )
        )
    except Exception:  # noqa: BLE001 - optional diagnostic
        logger.debug("prometheus raw connection gauge failed", exc_info=True)
    stats_fn = getattr(db, "stats", None)
    if callable(stats_fn):
        try:
            stats = stats_fn()
            for key, metric_name, help_text in (
                ("pool_size", "octop_db_pool_size", "Open DB pool connections."),
                (
                    "pool_available",
                    "octop_db_pool_available",
                    "Available DB pool connections.",
                ),
                (
                    "requests_waiting",
                    "octop_db_pool_waiting",
                    "Requests waiting for a DB connection.",
                ),
            ):
                if key in stats:
                    out.append((metric_name, {}, float(stats[key]), help_text))
        except Exception:  # noqa: BLE001 - optional diagnostic
            logger.debug("prometheus DB pool stats failed", exc_info=True)
    return out


def build_prometheus_text(
    *,
    instance_id: str,
    role: str,
    version: str,
    db: Any | None = None,
) -> str:
    base_labels = {
        "instance_id": str(instance_id),
        "role": str(role),
        "version": str(version),
    }
    writer = _Writer()
    writer.metric("octop_build_info", "gauge", "Octop build/replica information.")
    writer.sample("octop_build_info", base_labels, 1)

    snapshot = METRICS.snapshot()
    for name, value in snapshot.items():
        kind = "gauge" if name in GAUGE_METRICS else "counter"
        metric_name = f"octop_{name}"
        writer.metric(metric_name, kind, f"Process METRICS.{name}.")
        writer.sample(metric_name, base_labels, value)

    with _HTTP_LOCK:
        request_items = sorted(_HTTP_REQUESTS.items())
        duration_items = sorted((key, dict(value)) for key, value in _HTTP_DURATION.items())

    if request_items:
        writer.metric(
            "octop_http_requests_total",
            "counter",
            "HTTP requests processed by this replica.",
        )
        for (method, route, status), count in request_items:
            writer.sample(
                "octop_http_requests_total",
                {**base_labels, "method": method, "route": route, "status": str(status)},
                count,
            )

    if duration_items:
        writer.metric(
            "octop_http_request_duration_seconds",
            "histogram",
            "HTTP request duration on this replica.",
        )
        for (method, route), entry in duration_items:
            labels = {**base_labels, "method": method, "route": route}
            buckets = entry["buckets"]
            for index, bound in enumerate(HTTP_DURATION_BUCKETS):
                writer.sample(
                    "octop_http_request_duration_seconds_bucket",
                    {**labels, "le": _format_number(bound)},
                    buckets[index],
                )
            writer.sample(
                "octop_http_request_duration_seconds_bucket",
                {**labels, "le": "+Inf"},
                buckets[-1],
            )
            writer.sample(
                "octop_http_request_duration_seconds_sum",
                labels,
                entry["sum"],
            )
            writer.sample(
                "octop_http_request_duration_seconds_count",
                labels,
                entry["count"],
            )

    with _TURN_LOCK:
        turn_items = sorted((key, dict(value)) for key, value in _TURN_DURATION.items())
    if turn_items:
        writer.metric(
            "octop_turn_duration_seconds",
            "histogram",
            "Agent turn duration by outcome on this replica.",
        )
        for outcome, entry in turn_items:
            labels = {**base_labels, "outcome": outcome}
            buckets = entry["buckets"]
            for index, bound in enumerate(HTTP_DURATION_BUCKETS):
                writer.sample(
                    "octop_turn_duration_seconds_bucket",
                    {**labels, "le": _format_number(bound)},
                    buckets[index],
                )
            writer.sample(
                "octop_turn_duration_seconds_bucket",
                {**labels, "le": "+Inf"},
                buckets[-1],
            )
            writer.sample("octop_turn_duration_seconds_sum", labels, entry["sum"])
            writer.sample("octop_turn_duration_seconds_count", labels, entry["count"])

    with _READY_LOCK:
        ready_ok, ready_reason = _READY_OK, _READY_REASON
    writer.metric("octop_ready", "gauge", "Whether readiness last reported ready.")
    writer.sample("octop_ready", base_labels, 1 if ready_ok else 0)
    if not ready_ok and ready_reason:
        writer.metric("octop_readiness_reason", "gauge", "Last readiness failure reason.")
        writer.sample(
            "octop_readiness_reason",
            {**base_labels, "reason": ready_reason},
            1,
        )

    for name, labels, gauge_value, help_text in _db_gauges(db):
        writer.metric(name, "gauge", help_text)
        writer.sample(name, {**base_labels, **labels}, gauge_value)

    return "\n".join(writer.lines) + "\n"


__all__ = [
    "HTTP_DURATION_BUCKETS",
    "build_prometheus_text",
    "record_http_request",
    "record_turn_outcome",
    "reset_http_metrics",
    "reset_readiness_state",
    "reset_turn_metrics",
    "set_readiness_state",
]
