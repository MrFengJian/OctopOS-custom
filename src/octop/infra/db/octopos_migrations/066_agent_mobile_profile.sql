-- Schema v66: mobile roster/market profile columns on agents.
-- Columns are created by the idempotent migration handler; this file mirrors the schema.

ALTER TABLE agents ADD COLUMN role_type TEXT;
ALTER TABLE agents ADD COLUMN scene TEXT;
ALTER TABLE agents ADD COLUMN person TEXT;
ALTER TABLE agents ADD COLUMN title TEXT;
ALTER TABLE agents ADD COLUMN tags TEXT;

UPDATE _schema_version SET version = 66;
