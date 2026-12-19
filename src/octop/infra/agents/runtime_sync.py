"""Converge runtime configuration across HA replicas.

Each replica periodically snapshots shared DB configuration (agents, providers,
security policy, tool-guard rules, plugins, connectors) and applies the diff
against what it last observed. Local write paths still take effect immediately;
peers converge within two reconcile cycles.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from octop.infra.db.repos.runtime_config import RuntimeConfigRepo, RuntimeConfigSnapshot

logger = logging.getLogger(__name__)

RUNTIME_CONFIG_RECONCILE_SECONDS = 5.0


@dataclass(frozen=True)
class ReconcileResult:
    initialized: bool = False
    changed: tuple[str, ...] = field(default_factory=tuple)

    @property
    def did_change(self) -> bool:
        return bool(self.changed)


class RuntimeConfigReconciler:
    def __init__(
        self,
        *,
        manager: Any,
        db: Any,
        plugin_manager: Any | None = None,
        refresh_plugin_channels: Callable[[], Awaitable[None]] | None = None,
        interval_seconds: float = RUNTIME_CONFIG_RECONCILE_SECONDS,
    ) -> None:
        self._manager = manager
        self._repo = RuntimeConfigRepo(db)
        self._plugin_manager = plugin_manager or getattr(manager, "_plugin_manager", None)
        self._refresh_plugin_channels = refresh_plugin_channels
        self._interval_seconds = max(0.05, float(interval_seconds))
        self._last: RuntimeConfigSnapshot | None = None
        self._lock = asyncio.Lock()

    @property
    def interval_seconds(self) -> float:
        return self._interval_seconds

    def last_snapshot(self) -> RuntimeConfigSnapshot | None:
        return self._last

    async def prime(self) -> RuntimeConfigSnapshot:
        snap = await asyncio.to_thread(self._repo.snapshot)
        self._last = snap
        return snap

    async def reconcile_once(self) -> ReconcileResult:
        async with self._lock:
            started = time.perf_counter()
            try:
                snap = await asyncio.to_thread(self._repo.snapshot)
                prev = self._last
                if prev is None:
                    self._last = snap
                    return ReconcileResult(initialized=True)
                changed: list[str] = []
                try:
                    if snap.providers_hash != prev.providers_hash:
                        await self._manager.on_provider_changed()
                        changed.append("providers")
                    if snap.security_hash != prev.security_hash:
                        self._manager.reload_security_policy()
                        changed.append("security")
                    if snap.tool_guard_hash != prev.tool_guard_hash:
                        self._manager.reload_tool_guard_rules()
                        changed.append("tool_guard")
                    if snap.plugins_hash != prev.plugins_hash:
                        await self._reload_plugins()
                        changed.append("plugins")
                    if snap.memory_defaults_hash != prev.memory_defaults_hash:
                        await self._manager.on_global_memory_defaults_changed(
                            aux_model_changed=True,
                            rules_changed=True,
                        )
                        changed.append("memory_defaults")
                    if snap.connectors != prev.connectors:
                        await self._apply_connector_changes(prev.connectors, snap.connectors)
                        changed.append("connectors")
                    if snap.agents != prev.agents:
                        await self._apply_agent_changes(prev.agents, snap.agents)
                        changed.append("agents")
                except Exception:
                    from octop.infra.metrics import METRICS  # noqa: PLC0415

                    METRICS.inc("runtime_reconcile_failures_total")
                    logger.exception("runtime config reconcile failed; will retry snapshot changes")
                    raise
                self._last = snap
                if changed:
                    from octop.infra.metrics import METRICS  # noqa: PLC0415

                    METRICS.inc("runtime_reconcile_total")
                    logger.info("runtime config reconciled sections=%s", ",".join(changed))
                return ReconcileResult(changed=tuple(changed))
            finally:
                from octop.infra.metrics import METRICS  # noqa: PLC0415

                METRICS.inc("runtime_reconcile_runs_total")
                METRICS.inc(
                    "runtime_reconcile_duration_ms_total",
                    max(0, int((time.perf_counter() - started) * 1000)),
                )

    async def run_forever(self) -> None:
        """Prime, then reconcile on the configured interval until cancelled."""
        try:
            await self.prime()
        except Exception:
            logger.warning("runtime config prime failed; will retry", exc_info=True)
        while True:
            await asyncio.sleep(self._interval_seconds)
            try:
                await self.reconcile_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                # reconcile_once already logged and kept the previous snapshot.
                pass

    async def _reload_plugins(self) -> None:
        pm = self._plugin_manager
        if pm is None:
            return
        await asyncio.to_thread(pm.load_installed, install_deps=True)
        if self._refresh_plugin_channels is not None:
            try:
                await self._refresh_plugin_channels()
            except Exception:
                logger.warning(
                    "runtime config plugin channel refresh failed",
                    exc_info=True,
                )
        await self._manager.reload_all()

    async def _apply_connector_changes(
        self,
        previous: dict[str, tuple[int, str]],
        current: dict[str, tuple[int, str]],
    ) -> None:
        affected_users: set[int] = set()
        for instance_id in set(previous) | set(current):
            if previous.get(instance_id) == current.get(instance_id):
                continue
            old = previous.get(instance_id)
            new = current.get(instance_id)
            if old is not None:
                affected_users.add(int(old[0]))
            if new is not None:
                affected_users.add(int(new[0]))
        for user_id in sorted(affected_users):
            await self._manager.reload_connectors_for_user(user_id)

    async def _apply_agent_changes(
        self,
        previous: dict[str, str],
        current: dict[str, str],
    ) -> None:
        for agent_id in sorted(set(previous) - set(current)):
            await self._manager.remove_agent_runtime(agent_id, deleted=True)
        for agent_id in sorted(set(current)):
            if agent_id not in previous or previous[agent_id] != current[agent_id]:
                await self._manager.reconcile_agent_from_db(agent_id)


__all__ = [
    "RUNTIME_CONFIG_RECONCILE_SECONDS",
    "ReconcileResult",
    "RuntimeConfigReconciler",
]
