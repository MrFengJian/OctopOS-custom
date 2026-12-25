-- Schema v67: global admin-curated market experts (isolated from user share).
-- Idempotent DDL mirrors _ensure_market_experts_schema.

CREATE TABLE IF NOT EXISTS market_experts (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  market_expert_id  TEXT NOT NULL UNIQUE,
  slug              TEXT NOT NULL UNIQUE,
  name              TEXT NOT NULL,
  description       TEXT NOT NULL DEFAULT '',
  created_by        TEXT NOT NULL,
  icon_name         TEXT NOT NULL DEFAULT '',
  color             TEXT NOT NULL DEFAULT '',
  role_type         TEXT NOT NULL DEFAULT 'expert',
  scene             TEXT,
  person            TEXT,
  title             TEXT,
  tags              TEXT,
  source_agent_id   TEXT,
  install_count     INTEGER NOT NULL DEFAULT 0,
  last_installed_at BIGINT,
  sort_weight       INTEGER NOT NULL DEFAULT 0,
  created_at        BIGINT NOT NULL,
  updated_at        BIGINT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_market_experts_slug ON market_experts(slug);
CREATE INDEX IF NOT EXISTS idx_market_experts_scene ON market_experts(scene);
CREATE INDEX IF NOT EXISTS idx_market_experts_rank ON market_experts(sort_weight, install_count);

ALTER TABLE agents ADD COLUMN market_expert_id TEXT;

UPDATE _schema_version SET version = 67;
