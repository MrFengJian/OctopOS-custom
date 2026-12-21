-- Schema v63: MiniApp atomic row batch idempotency ledger.
-- One committed batch records minimal operation metadata (no row values/PII).

CREATE TABLE IF NOT EXISTS light_app_batch_operations (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id          TEXT NOT NULL UNIQUE,
  app_id            TEXT NOT NULL REFERENCES light_apps(app_id) ON DELETE CASCADE,
  actor_user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  idempotency_key   TEXT NOT NULL,
  args_hash         TEXT NOT NULL,
  result_json       TEXT NOT NULL DEFAULT '',
  created_at        INTEGER NOT NULL,
  expires_at        INTEGER
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_light_app_batch_operations_idem
  ON light_app_batch_operations(app_id, actor_user_id, idempotency_key)
  WHERE idempotency_key <> '';
CREATE INDEX IF NOT EXISTS idx_light_app_batch_operations_app
  ON light_app_batch_operations(app_id, created_at);

UPDATE _schema_version SET version = 63;
