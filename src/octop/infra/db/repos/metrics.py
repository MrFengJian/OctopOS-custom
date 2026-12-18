"""Cross-replica metrics storage: atomic counter deltas and instance snapshots. SQL only."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from octop.infra.db.lease import unix_now_sql
from octop.infra.db.pool import DatabasePool


@dataclass(frozen=True)
class InstanceMetricsRow:
    instance_id: str
    role: str
    version: str
    started_at: int
    updated_at: int
    metrics: dict[str, int]

    @classmethod
    def from_row(cls, row: Any) -> InstanceMetricsRow:
        raw = row["snapshot_json"] or "{}"
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {}
        metrics: dict[str, int] = {}
        if isinstance(payload, dict):
            for key, value in payload.items():
                try:
                    metrics[str(key)] = int(value)
                except (TypeError, ValueError):
                    continue
        return cls(
            instance_id=str(row["instance_id"]),
            role=str(row["role"] or ""),
            version=str(row["version"] or ""),
            started_at=int(row["started_at"] or 0),
            updated_at=int(row["updated_at"] or 0),
            metrics=metrics,
        )


class MetricsRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def _time_expr(self, now: int | None) -> tuple[str, tuple[Any, ...]]:
        if now is None:
            return unix_now_sql(self._db.dialect), ()
        return "?", (int(now),)

    def add_counter_deltas(
        self,
        deltas: Mapping[str, int],
        *,
        now: int | None = None,
    ) -> None:
        items = [(str(name), int(value)) for name, value in deltas.items() if int(value) != 0]
        if not items:
            return
        now_expr, now_params = self._time_expr(now)
        with self._db.transaction() as conn:
            for name, delta in items:
                conn.execute(
                    "INSERT INTO metric_counters(metric_name, value, updated_at) "
                    f"VALUES (?, ?, {now_expr}) "
                    "ON CONFLICT(metric_name) DO UPDATE SET "
                    "value = metric_counters.value + excluded.value, "
                    f"updated_at = {now_expr}",
                    (name, delta, *now_params, *now_params),
                )

    def upsert_instance_snapshot(
        self,
        *,
        instance_id: str,
        role: str,
        version: str,
        started_at: int,
        metrics: Mapping[str, int],
        now: int | None = None,
    ) -> None:
        now_expr, now_params = self._time_expr(now)
        snapshot_json = json.dumps(
            {str(key): int(value) for key, value in metrics.items()},
            ensure_ascii=False,
            sort_keys=True,
        )
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO instance_metrics("
                "instance_id, role, version, started_at, snapshot_json, updated_at"
                f") VALUES (?, ?, ?, ?, ?, {now_expr}) "
                "ON CONFLICT(instance_id) DO UPDATE SET "
                "role = excluded.role, version = excluded.version, "
                "started_at = excluded.started_at, "
                "snapshot_json = excluded.snapshot_json, "
                "updated_at = excluded.updated_at",
                (instance_id, role, version, int(started_at), snapshot_json, *now_params),
            )

    def counter_totals(self) -> dict[str, int]:
        with self._db.connect() as conn:
            rows = conn.execute("SELECT metric_name, value FROM metric_counters").fetchall()
        return {str(row["metric_name"]): int(row["value"] or 0) for row in rows}

    def list_instances(
        self,
        *,
        ttl_seconds: int,
        now: int | None = None,
    ) -> list[InstanceMetricsRow]:
        now_expr, now_params = self._time_expr(now)
        ttl = max(1, int(ttl_seconds))
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM instance_metrics "
                f"WHERE updated_at >= {now_expr} - ? "
                "ORDER BY updated_at DESC, instance_id ASC",
                (*now_params, ttl),
            ).fetchall()
        return [InstanceMetricsRow.from_row(row) for row in rows]

    def purge_stale_instances(self, *, ttl_seconds: int, now: int | None = None) -> int:
        now_expr, now_params = self._time_expr(now)
        ttl = max(1, int(ttl_seconds))
        with self._db.transaction() as conn:
            cursor = conn.execute(
                f"DELETE FROM instance_metrics WHERE updated_at < {now_expr} - ?",
                (*now_params, ttl),
            )
        return int(cursor.rowcount or 0)

    def remove_instance(self, instance_id: str) -> bool:
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM instance_metrics WHERE instance_id = ?",
                (instance_id,),
            )
        return int(cursor.rowcount or 0) > 0


__all__ = ["InstanceMetricsRow", "MetricsRepo"]
