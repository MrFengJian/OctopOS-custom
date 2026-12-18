-- Schema v58: per-app daily token-budget reservations (pre-deduction) for
-- MiniApp AI tasks. Rows settle with usage writes or expire after their TTL.

CREATE TABLE IF NOT EXISTS app_budget_reservations (
  reservation_id TEXT PRIMARY KEY,
  app_id         TEXT NOT NULL,
  day_start      INTEGER NOT NULL,
  tokens         INTEGER NOT NULL,
  source         TEXT NOT NULL DEFAULT '',
  task_id        TEXT NOT NULL DEFAULT '',
  created_at     INTEGER NOT NULL,
  expires_at     INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_app_budget_reservations_app_day
  ON app_budget_reservations(app_id, day_start, expires_at);

UPDATE _schema_version SET version = 58;
