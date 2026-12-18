"""Cross-replica metrics flush and aggregation.

Counters are flushed as deltas into ``metric_counters`` (monotonic across
replica restarts and crashes). Gauges are published as per-instance snapshots
in ``instance_metrics`` and aggregated with ``max`` over live replicas.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from collections.abc import Mapping, Sequence

from octop.infra.db.repos.metrics import InstanceMetricsRow, MetricsRepo
from octop.infra.metrics import GAUGE_METRICS, METRICS, Metrics

logger = logging.getLogger(__name__)

METRICS_FLUSH_SECONDS = 10
METRICS_INSTANCE_TTL_SECONDS = 60


def aggregate_cluster_metrics(
    *,
    local_snapshot: Mapping[str, int],
    counter_totals: Mapping[str, int],
    instances: Sequence[InstanceMetricsRow],
) -> dict[str, int]:
    """Merge durable counter totals with live per-instance gauges."""
    result: dict[str, int] = {}
    for name in local_snapshot:
        if name in GAUGE_METRICS:
            values = [int(local_snapshot.get(name, 0))]
            values.extend(int(instance.metrics.get(name, 0)) for instance in instances)
            result[name] = max(values)
        else:
            result[name] = int(counter_totals.get(name, 0))
    return result


class MetricsReporter:
    """Periodically flushes local METRICS to the shared database."""

    def __init__(
        self,
        *,
        repo: MetricsRepo,
        instance_id: str,
        role: str = "",
        version: str = "",
        started_at: int = 0,
        metrics: Metrics | None = None,
        flush_seconds: int = METRICS_FLUSH_SECONDS,
        ttl_seconds: int = METRICS_INSTANCE_TTL_SECONDS,
    ) -> None:
        self._repo = repo
        self._instance_id = instance_id
        self._role = role
        self._version = version
        self._started_at = int(started_at)
        self._metrics = metrics if metrics is not None else METRICS
        self._flush_seconds = max(1, int(flush_seconds))
        self._ttl_seconds = max(1, int(ttl_seconds))
        self._flush_lock = threading.Lock()
        self._task: asyncio.Task[None] | None = None

    @property
    def instance_id(self) -> str:
        return self._instance_id

    @property
    def ttl_seconds(self) -> int:
        return self._ttl_seconds

    def _flush_locked(self, *, include_snapshot: bool = True) -> None:
        deltas = self._metrics.drain_counter_deltas()
        if deltas:
            try:
                self._repo.add_counter_deltas(deltas)
            except Exception:
                self._metrics.restore_counter_deltas(deltas)
                raise
        if include_snapshot:
            self._repo.upsert_instance_snapshot(
                instance_id=self._instance_id,
                role=self._role,
                version=self._version,
                started_at=self._started_at,
                metrics=self._metrics.snapshot(),
            )
        try:
            self._repo.purge_stale_instances(ttl_seconds=self._ttl_seconds)
        except Exception:  # noqa: BLE001 - cleanup must not break reporting
            logger.warning("failed purging stale metric snapshots", exc_info=True)

    def flush(self, *, include_snapshot: bool = True) -> None:
        """Persist pending counter deltas and (optionally) the local snapshot."""
        with self._flush_lock:
            self._flush_locked(include_snapshot=include_snapshot)

    def cluster_view(self) -> tuple[dict[str, int], list[InstanceMetricsRow]]:
        """Flush this replica, then return cluster metrics and live instances."""
        with self._flush_lock:
            self._flush_locked()
            local_snapshot = self._metrics.snapshot()
            counters = self._repo.counter_totals()
            instances = self._repo.list_instances(ttl_seconds=self._ttl_seconds)
        aggregated = aggregate_cluster_metrics(
            local_snapshot=local_snapshot,
            counter_totals=counters,
            instances=instances,
        )
        return aggregated, instances

    def cluster_snapshot(self) -> dict[str, int]:
        return self.cluster_view()[0]

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="metrics-reporter")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        try:
            await asyncio.to_thread(self.flush, include_snapshot=False)
        except Exception:  # noqa: BLE001 - shutdown must still proceed
            logger.warning("final metrics flush failed", exc_info=True)
        try:
            await asyncio.to_thread(self._repo.remove_instance, self._instance_id)
        except Exception:  # noqa: BLE001 - stale TTL will reclaim the row
            logger.warning("failed removing instance metrics snapshot", exc_info=True)

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.flush)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("metrics flush failed", exc_info=True)
            await asyncio.sleep(self._flush_seconds)


__all__ = [
    "METRICS_FLUSH_SECONDS",
    "METRICS_INSTANCE_TTL_SECONDS",
    "MetricsReporter",
    "aggregate_cluster_metrics",
]
