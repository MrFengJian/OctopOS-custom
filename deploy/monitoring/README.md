# Octop HA monitoring

Each replica exports Prometheus text metrics at `GET /api/admin/metrics/prometheus`
(admin JWT required). Metrics carry `instance_id`, `role` and `version` labels;
do **not** add `thread_id`, `user_id` or `agent_id` labels. Scrape every replica
separately with the example in `prometheus.yml`; Prometheus performs cross-replica
aggregation, while `GET /api/admin/metrics` and `/api/admin/metrics/instances`
remain available for DB-backed cluster counters and live gauge snapshots.

Files:

- `prometheus.yml` — scrape configuration example
- `alerts.yml` — alert rules
- `grafana-dashboard.json` — starter dashboard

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
