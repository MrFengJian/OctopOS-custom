# Octop HA monitoring

Each replica exports Prometheus text metrics at `GET /api/admin/metrics/prometheus`
(admin JWT or the read-only `OCTOP_METRICS_TOKEN` bearer token). Metrics carry
`instance_id`, `role` and `version` labels; do **not** add `thread_id`, `user_id`
or `agent_id` labels. Scrape every replica separately with the Pod discovery
example in `prometheus.yml`; Prometheus performs cross-replica aggregation, while
`GET /api/admin/metrics` and `/api/admin/metrics/instances` remain available for
DB-backed cluster counters and live gauge snapshots.

Create the scrape token as a Kubernetes Secret (sample key `token`) and mount
the same value as Prometheus `credentials_file`; do not use a short-lived admin
JWT, which expires after `OCTOP_ACCESS_TOKEN_TTL` (default 24h) and makes the
target disappear. Set `metrics.tokenSecret` in Helm so the token is injected as
`OCTOP_METRICS_TOKEN` into every replica. Rotate it by updating the Secret and
the Prometheus credentials file, then restarting the Octop Pods (env is read at
boot).

Files:

- `prometheus.yml` — scrape configuration example
- `alerts.yml` — alert rules
- `grafana-dashboard.json` — starter dashboard

The exporter bridges process counters (HTTP, turns, LLM calls/retries, lease
renewal/takeover/loss, runtime reconcile, workspace probe failures, inbound
dedup, quota rejections/expiry/quota-DB fail-closed, backup/restore) and
DB-derived gauges (live replicas, claims, channel/cron/task/delivery queues,
schema current/expected versions, DB pool/raw connections). It intentionally
carries only `instance_id` / `role` / `version` and low-cardinality labels.
Restrict `/api/admin/metrics/*` to the monitoring network via ingress auth /
`NetworkPolicy`; do not expose it publicly. Trace configuration (Langfuse/CLS
OTLP) lives under `/api/admin/observability` and is documented in
`docs/enterprise-ha.md` §12 and `docs/cli.md` (`octop cls`).

## Alert runbooks

### Octop replica down
Check `kubectl get pods -l app.kubernetes.io/name=octop`, `/api/health/ready` on
the pod, and recent logs. A replica that is not ready after 2 minutes is likely
failing schema/workspace/HA configuration checks or cannot reach PostgreSQL.
Other replicas should keep serving; sticky sessions reconnect on refresh.

### High HTTP 5xx
Inspect the replica logs for `unhandled exception` / `OctopError` entries around
the spike. Check PostgreSQL connectivity, migration/readiness state and recent
deployments. Correlate with `octop_http_requests_total` by route.

### Turn errors
Inspect `stream_errors_total` logs and provider health. Confirm agents have a
valid model/provider configuration and that no replica lost its workspace backend.

### Cron errors
Inspect cron run history and logs for the affected replica. Check database
connectivity and the error details in `light_app_schedules` / `cron_runs` if the
problem persists.

### Schedule lease lost
Usually indicates a replica restart, long GC pause or DB contention. Check
whether another replica took over the schedule and confirm `octop_instances_live`
stays stable. Repeated lease losses indicate heartbeat/clock or DB latency issues.

### Task backlog
Inspect `/api/admin/metrics/instances` and the MiniApp task page. Check
`app_llm_slot` rejections (`light_app_llm_rejected_total`), provider rate limits
and whether the task runner process is healthy on each replica.

### Delivery backlog
Inspect external delivery status/errors and retry dead-letter rows. Check
connector credentials and webhook target availability; at-least-once delivery is
expected, so consumers must be idempotent.

### Quota rejections
Check `octop_token_quota_rejected_total` and `octop_app_budget_rejected_total`
per replica. Inspect user `token_quota` policies, MiniApp daily budgets and
recent `usage_log` growth. Rejections are expected near configured limits; a
sudden spike on one replica may indicate a retry loop or misconfigured worker.

### DB pool waiting
`octop_db_pool_waiting > 0` means requests are queued for a PostgreSQL
connection. Check replica count vs `PostgresPool.max_size`, slow queries and
transaction timeouts. Do not raise pool size beyond the database connection
budget; scale the database or reduce per-replica pool size instead.

### Not ready
Check `/api/health/ready` response `reason`/`detail` (database_unreachable,
schema_mismatch, workspace_backend_unreachable, ha_config_unavailable, ...).
Verify PostgreSQL connectivity, schema migration state, HA workspace backend
configuration and recent configuration changes. A replica returning 503 is
removed from the load balancer by the readiness probe.

### Runtime reconcile failures
`octop_runtime_reconcile_failures_total` increments when a replica cannot apply
shared agent/provider/security/plugin/connector config. Check its logs for
`runtime config reconcile failed` and DB/backend errors; the replica keeps its
previous snapshot and retries. Fix the underlying row/config or connectivity,
then confirm `octop_runtime_reconcile_total` changes resume and
`octop_runtime_reconcile_failures_total` stops increasing.

### Lease renewal failures
`octop_lease_renewal_failures_total` means a heartbeat failed to renew a DB
lease (transient DB error or contention). Check PostgreSQL latency/availability
and `octop_db_pool_waiting`. If the next heartbeat succeeds the lease stays on
this replica; repeated failures can expire the lease and hand ownership to
another replica. Alert `OctopLeaseLost` / `OctopLeaseTakeovers` will follow.

### Lease takeovers
A replica claimed a channel, cron, MiniApp task, external delivery or inbound
dedup lease after the previous owner's lease expired (normal during a pod
restart/deploy, abnormal in steady state). Correlate with restarts, GC pauses
and DB latency. Check `octop_instances_live` and previous replica readiness/logs;
if no restart occurred, verify DB clock and heartbeat timing.

### Lease lost
The current owner lost a live lease while working (another replica or operator
took over, generation changed, or renewal failed past expiry). Check which
subsystem incremented in `/api/admin/metrics` and correlate with
`OctopLeaseTakeovers`, DB outages and manual drains. The local work unit was
fenced/cancelled; verify the replacement replica finished the task and no
duplicate external side effect occurred (deliveries are at-least-once).

### Workspace probe failures
The HA readiness check could not reach a PostgreSQL/object-storage workspace
backend. Check the backend URL/credentials/network from each pod, cloud
service health and egress policy. `/api/health/ready` returns 503
`workspace_backend_unreachable` while the cached probe (30s) is failed.

### Quota DB fail closed
Quota policy/reservation DB reads failed, so the request was rejected rather
than allowed without enforcement (fail-closed). Check PostgreSQL connectivity,
transactions timeouts and `octop_db_pool_waiting`; `octop_quota_db_fail_open_total`
stays zero for the current fail-closed policy. After DB recovery user requests
should succeed again.

### App rate limit rejections
MiniApp LLM slots, public-link, external-service or event-emit limits rejected
requests (`APP_BUSY` / 429). Inspect the MiniApp pages and `light_app_tasks`
backlog, provider rate limits and per-app budgets; scale or throttle traffic.

### Backup restore errors
`octop_backup_errors_total` / `octop_restore_errors_total` increased. Inspect
admin audit entries and logs for `backup.auto_failed`, `BACKUP_REMOTE_FAILED`,
`BACKUP_CLIENT_MISSING` or restore errors. Check remote backup target
reachability/credentials, disk space, and whether HA live restore was attempted
(409 in HA; use the offline restore Runbook in `docs/enterprise-ha.md` §11.4).

### Schema mismatch
The replica schema watermark is behind what its binary expects. A migration may
still be running or failed, or the DB is pointed at the wrong database. Check
`/api/health/ready` (`schema_mismatch`), startup logs and
`octop_schema_version` vs `octop_schema_expected_version`. Roll forward the
migration; old replicas stay ready when the shared schema is newer.

### Cron backlog
Many cron runs are queued/running/waiting approval. Check `/api/admin/metrics/instances`
and cron run history, provider availability, HITL approvals waiting for action,
and whether the replica that owns a run lease died (see `OctopLeaseLost`).
