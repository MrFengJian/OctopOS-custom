-- Schema v59: cross-replica metrics counters and live per-instance snapshots.

CREATE TABLE IF NOT EXISTS metric_counters (
  metric_name TEXT PRIMARY KEY,
  value       INTEGER NOT NULL DEFAULT 0,
  updated_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS instance_metrics (
  instance_id   TEXT PRIMARY KEY,
  role          TEXT NOT NULL DEFAULT '',
  version       TEXT NOT NULL DEFAULT '',
  started_at    INTEGER NOT NULL DEFAULT 0,
  snapshot_json TEXT NOT NULL DEFAULT '{}',
  updated_at    INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_instance_metrics_updated
  ON instance_metrics(updated_at);

UPDATE _schema_version SET version = 59;
