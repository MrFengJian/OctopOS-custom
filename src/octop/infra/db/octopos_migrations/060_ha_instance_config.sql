-- Schema v60: instance presence records version and timezone for HA config checks.

ALTER TABLE instance_presence ADD COLUMN version TEXT NOT NULL DEFAULT '';
ALTER TABLE instance_presence ADD COLUMN timezone TEXT NOT NULL DEFAULT '';

UPDATE _schema_version SET version = 60;
