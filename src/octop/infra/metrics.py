"""In-memory metrics counters.

``METRICS`` is the fast process-local hot path. Replicas periodically flush
counter deltas and gauge snapshots to the database in HA mode; see
``octop.infra.metrics_cluster`` for the cross-replica aggregation layer.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass, field

# Point-in-time values aggregated with max across live replicas instead of
# summed as deltas.
GAUGE_METRICS = frozenset({"agent_active", "light_app_schedule_backlog"})


@dataclass
class Metrics:
    messages_total: int = 0
    stream_errors_total: int = 0
    cron_runs_total: int = 0
    cron_errors_total: int = 0
    usage_record_failed: int = 0
    cron_hitl_total: int = 0
    team_wake_total: int = 0
    team_wake_noop_total: int = 0
    team_tasks_stale_reaped_total: int = 0
    team_event_total: int = 0
    team_event_routine_total: int = 0
    team_event_judgment_total: int = 0
    external_event_received_total: int = 0
    external_event_duplicate_total: int = 0
    external_event_rate_limited_total: int = 0
    external_delivery_delivered_total: int = 0
    external_delivery_failed_total: int = 0
    external_poll_total: int = 0
    external_poll_error_total: int = 0
    light_app_open_total: int = 0
    light_app_row_write_total: int = 0
    light_app_export_total: int = 0
    light_app_assistant_total: int = 0
    light_app_generate_total: int = 0
    light_app_public_view_total: int = 0
    light_app_llm_rejected_total: int = 0
    light_app_public_rate_limited_total: int = 0
    light_app_csp_violation_total: int = 0
    light_app_csp_violation_rejected_total: int = 0
    light_app_service_rate_limited_total: int = 0
    light_app_event_emit_rejected_total: int = 0
    light_app_sandbox_integrity_total: int = 0
    light_app_schedule_runs_total: int = 0
    light_app_schedule_errors_total: int = 0
    light_app_schedule_timeouts_total: int = 0
    light_app_schedule_lease_lost_total: int = 0
    light_app_schedule_backlog: int = 0
    agent_active: int = 0
    first_agent_created_total: int = 0
    turn_success_total: int = 0
    turn_failure_total: int = 0
    turn_duration_ms_total: int = 0
    llm_calls_total: int = 0
    llm_retries_total: int = 0
    token_quota_rejected_total: int = 0
    app_budget_rejected_total: int = 0
    usage_reservations_expired_total: int = 0
    app_budget_reservations_expired_total: int = 0
    backup_runs_total: int = 0
    backup_errors_total: int = 0
    restore_runs_total: int = 0
    restore_errors_total: int = 0
    runtime_reconcile_total: int = 0
    runtime_reconcile_runs_total: int = 0
    runtime_reconcile_failures_total: int = 0
    runtime_reconcile_duration_ms_total: int = 0
    inbound_dedup_duplicate_total: int = 0
    inbound_dedup_takeover_total: int = 0
    inbound_dedup_missing_key_total: int = 0
    inbound_dedup_lease_lost_total: int = 0
    lease_renewal_failures_total: int = 0
    channel_lease_takeover_total: int = 0
    channel_lease_lost_total: int = 0
    cron_lease_takeover_total: int = 0
    cron_lease_lost_total: int = 0
    app_task_lease_takeover_total: int = 0
    app_task_lease_lost_total: int = 0
    external_delivery_lease_takeover_total: int = 0
    external_delivery_lease_lost_total: int = 0
    thread_turn_lease_lost_total: int = 0
    quota_slot_lease_lost_total: int = 0
    workspace_probe_failures_total: int = 0
    quota_db_fail_open_total: int = 0
    quota_db_fail_closed_total: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _pending_counts: dict[str, int] = field(default_factory=dict, init=False, repr=False)

    def inc(self, name: str, n: int = 1) -> None:
        with self._lock:
            setattr(self, name, getattr(self, name) + n)
            if name not in GAUGE_METRICS and n:
                self._pending_counts[name] = self._pending_counts.get(name, 0) + int(n)

    def set(self, name: str, value: int) -> None:
        with self._lock:
            setattr(self, name, value)

    def drain_counter_deltas(self) -> dict[str, int]:
        """Atomically take pending counter deltas for a database flush."""
        with self._lock:
            deltas = self._pending_counts
            self._pending_counts = {}
            return deltas

    def restore_counter_deltas(self, deltas: Mapping[str, int]) -> None:
        """Put back deltas that failed to flush, keeping newer increments."""
        if not deltas:
            return
        with self._lock:
            for name, n in deltas.items():
                if n:
                    self._pending_counts[name] = self._pending_counts.get(name, 0) + int(n)

    def pending_counter_deltas(self) -> dict[str, int]:
        with self._lock:
            return dict(self._pending_counts)

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "messages_total": self.messages_total,
                "stream_errors_total": self.stream_errors_total,
                "cron_runs_total": self.cron_runs_total,
                "cron_errors_total": self.cron_errors_total,
                "usage_record_failed": self.usage_record_failed,
                "cron_hitl_total": self.cron_hitl_total,
                "team_wake_total": self.team_wake_total,
                "team_wake_noop_total": self.team_wake_noop_total,
                "team_tasks_stale_reaped_total": self.team_tasks_stale_reaped_total,
                "team_event_total": self.team_event_total,
                "team_event_routine_total": self.team_event_routine_total,
                "team_event_judgment_total": self.team_event_judgment_total,
                "external_event_received_total": self.external_event_received_total,
                "external_event_duplicate_total": self.external_event_duplicate_total,
                "external_event_rate_limited_total": self.external_event_rate_limited_total,
                "external_delivery_delivered_total": self.external_delivery_delivered_total,
                "external_delivery_failed_total": self.external_delivery_failed_total,
                "external_poll_total": self.external_poll_total,
                "external_poll_error_total": self.external_poll_error_total,
                "light_app_open_total": self.light_app_open_total,
                "light_app_row_write_total": self.light_app_row_write_total,
                "light_app_export_total": self.light_app_export_total,
                "light_app_assistant_total": self.light_app_assistant_total,
                "light_app_generate_total": self.light_app_generate_total,
                "light_app_public_view_total": self.light_app_public_view_total,
                "light_app_llm_rejected_total": self.light_app_llm_rejected_total,
                "light_app_public_rate_limited_total": self.light_app_public_rate_limited_total,
                "light_app_csp_violation_total": self.light_app_csp_violation_total,
                "light_app_service_rate_limited_total": (self.light_app_service_rate_limited_total),
                "light_app_event_emit_rejected_total": self.light_app_event_emit_rejected_total,
                "light_app_csp_violation_rejected_total": (
                    self.light_app_csp_violation_rejected_total
                ),
                "light_app_sandbox_integrity_total": self.light_app_sandbox_integrity_total,
                "light_app_schedule_runs_total": self.light_app_schedule_runs_total,
                "light_app_schedule_errors_total": self.light_app_schedule_errors_total,
                "light_app_schedule_timeouts_total": self.light_app_schedule_timeouts_total,
                "light_app_schedule_lease_lost_total": (self.light_app_schedule_lease_lost_total),
                "light_app_schedule_backlog": self.light_app_schedule_backlog,
                "agent_active": self.agent_active,
                "first_agent_created_total": self.first_agent_created_total,
                "turn_success_total": self.turn_success_total,
                "turn_failure_total": self.turn_failure_total,
                "turn_duration_ms_total": self.turn_duration_ms_total,
                "llm_calls_total": self.llm_calls_total,
                "llm_retries_total": self.llm_retries_total,
                "token_quota_rejected_total": self.token_quota_rejected_total,
                "app_budget_rejected_total": self.app_budget_rejected_total,
                "usage_reservations_expired_total": self.usage_reservations_expired_total,
                "app_budget_reservations_expired_total": (
                    self.app_budget_reservations_expired_total
                ),
                "backup_runs_total": self.backup_runs_total,
                "backup_errors_total": self.backup_errors_total,
                "restore_runs_total": self.restore_runs_total,
                "restore_errors_total": self.restore_errors_total,
                "runtime_reconcile_total": self.runtime_reconcile_total,
                "runtime_reconcile_runs_total": self.runtime_reconcile_runs_total,
                "runtime_reconcile_failures_total": self.runtime_reconcile_failures_total,
                "runtime_reconcile_duration_ms_total": self.runtime_reconcile_duration_ms_total,
                "inbound_dedup_duplicate_total": self.inbound_dedup_duplicate_total,
                "inbound_dedup_takeover_total": self.inbound_dedup_takeover_total,
                "inbound_dedup_missing_key_total": self.inbound_dedup_missing_key_total,
                "inbound_dedup_lease_lost_total": self.inbound_dedup_lease_lost_total,
                "lease_renewal_failures_total": self.lease_renewal_failures_total,
                "channel_lease_takeover_total": self.channel_lease_takeover_total,
                "channel_lease_lost_total": self.channel_lease_lost_total,
                "cron_lease_takeover_total": self.cron_lease_takeover_total,
                "cron_lease_lost_total": self.cron_lease_lost_total,
                "app_task_lease_takeover_total": self.app_task_lease_takeover_total,
                "app_task_lease_lost_total": self.app_task_lease_lost_total,
                "external_delivery_lease_takeover_total": (
                    self.external_delivery_lease_takeover_total
                ),
                "external_delivery_lease_lost_total": self.external_delivery_lease_lost_total,
                "thread_turn_lease_lost_total": self.thread_turn_lease_lost_total,
                "quota_slot_lease_lost_total": self.quota_slot_lease_lost_total,
                "workspace_probe_failures_total": self.workspace_probe_failures_total,
                "quota_db_fail_open_total": self.quota_db_fail_open_total,
                "quota_db_fail_closed_total": self.quota_db_fail_closed_total,
            }


METRICS = Metrics()
