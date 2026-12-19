-- Schema v65: maintained token rollups for quota checks without full-history SUM.

CREATE TABLE IF NOT EXISTS usage_user_totals (
  user_id      INTEGER PRIMARY KEY,
  total_tokens BIGINT NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS usage_app_daily_totals (
  app_id       TEXT NOT NULL,
  day_start    INTEGER NOT NULL,
  total_tokens BIGINT NOT NULL DEFAULT 0,
  PRIMARY KEY (app_id, day_start)
);

INSERT INTO usage_user_totals(user_id, total_tokens)
SELECT user_id, COALESCE(SUM(total_tokens), 0)
FROM usage_log
WHERE user_id > 0
  AND 1 = 1
GROUP BY user_id
ON CONFLICT(user_id) DO NOTHING;

INSERT INTO usage_app_daily_totals(app_id, day_start, total_tokens)
SELECT app_id, (CAST(ts AS BIGINT) / 86400) * 86400, COALESCE(SUM(total_tokens), 0)
FROM usage_log
WHERE app_id <> ''
  AND 1 = 1
GROUP BY app_id, (CAST(ts AS BIGINT) / 86400) * 86400
ON CONFLICT(app_id, day_start) DO NOTHING;

UPDATE _schema_version SET version = 65;
