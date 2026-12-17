-- Schema v55: short-lived WebSocket frame relay for multi-replica fan-out.
-- NOTIFY carries only the row id; listeners read the frame row from the table.

CREATE TABLE IF NOT EXISTS realtime_frames (
  id                 INTEGER PRIMARY KEY AUTOINCREMENT,
  origin_instance_id TEXT NOT NULL,
  target_kind        TEXT NOT NULL,
  target_key         TEXT NOT NULL,
  frame_json         TEXT NOT NULL,
  created_at         INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_realtime_frames_created
  ON realtime_frames(created_at);

UPDATE _schema_version SET version = 55;
