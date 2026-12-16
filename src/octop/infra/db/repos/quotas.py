"""Cross-replica quota primitives: sliding-window hits and leased concurrency slots.

Tables live in migration 054 (``octopos_migrations/054_global_quotas*.sql``).
All time comparisons use the database clock (``unix_now_sql``) so replicas with
skewed clocks share the same budget; ``now`` is accepted for deterministic tests.
"""

from __future__ import annotations

from typing import Any

from octop.infra.db.lease import unix_now_sql
from octop.infra.db.pool import DatabasePool


class QuotaRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def _time_expr(self, now: int | None) -> tuple[str, tuple[Any, ...]]:
        if now is None:
            return unix_now_sql(self._db.dialect), ()
        return "?", (int(now),)

    def _lock_key(self, conn: Any, scope: str, key: str) -> None:
        if self._db.dialect == "postgresql":
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(?::text))",
                (f"quota:{scope}:{key}",),
            )

    def acquire(
        self,
        *,
        scope: str,
        key: str,
        concurrency: int,
        per_minute: int,
        window_seconds: int,
        ttl_seconds: int,
        token: str,
        now: int | None = None,
    ) -> bool:
        """Take one concurrency slot and record one window hit, or reject atomically.

        A rejected call neither takes a slot nor consumes a per-minute hit.
        Expired slots/hits are cleaned in the same transaction so a crashed
        replica can never hold a slot past its lease.
        """
        now_expr, now_params = self._time_expr(now)
        window = max(1, int(window_seconds))
        ttl = max(1, int(ttl_seconds))
        concurrency = max(1, int(concurrency))
        per_minute = max(1, int(per_minute))
        with self._db.transaction() as conn:
            self._lock_key(conn, scope, key)
            conn.execute(
                f"DELETE FROM quota_slots WHERE expires_at <= {now_expr}",
                now_params,
            )
            conn.execute(
                f"DELETE FROM quota_hits WHERE hit_at <= {now_expr} - ?",
                (*now_params, window),
            )
            active = conn.execute(
                f"SELECT COUNT(*) AS n FROM quota_slots "
                f"WHERE scope = ? AND slot_key = ? AND expires_at > {now_expr}",
                (scope, key, *now_params),
            ).fetchone()
            if active is not None and int(active[0]) >= concurrency:
                return False
            hits = conn.execute(
                f"SELECT COUNT(*) AS n FROM quota_hits "
                f"WHERE scope = ? AND hit_key = ? AND hit_at > {now_expr} - ?",
                (scope, key, *now_params, window),
            ).fetchone()
            if hits is not None and int(hits[0]) >= per_minute:
                return False
            conn.execute(
                f"INSERT INTO quota_hits(scope, hit_key, hit_at) VALUES (?, ?, {now_expr})",
                (scope, key, *now_params),
            )
            conn.execute(
                "INSERT INTO quota_slots(token, scope, slot_key, expires_at) "
                f"VALUES (?, ?, ?, {now_expr} + ?)",
                (token, scope, key, *now_params, ttl),
            )
        return True

    def take_hit(
        self,
        *,
        scope: str,
        key: str,
        limit: int,
        window_seconds: int = 60,
        now: int | None = None,
    ) -> bool:
        """Record one sliding-window hit if the key is below ``limit``."""
        now_expr, now_params = self._time_expr(now)
        window = max(1, int(window_seconds))
        cap = max(1, int(limit))
        with self._db.transaction() as conn:
            self._lock_key(conn, scope, key)
            conn.execute(
                f"DELETE FROM quota_hits WHERE hit_at <= {now_expr} - ?",
                (*now_params, window),
            )
            row = conn.execute(
                f"SELECT COUNT(*) AS n FROM quota_hits "
                f"WHERE scope = ? AND hit_key = ? AND hit_at > {now_expr} - ?",
                (scope, key, *now_params, window),
            ).fetchone()
            if row is not None and int(row[0]) >= cap:
                return False
            conn.execute(
                f"INSERT INTO quota_hits(scope, hit_key, hit_at) VALUES (?, ?, {now_expr})",
                (scope, key, *now_params),
            )
        return True

    def renew_slot(
        self,
        token: str,
        *,
        ttl_seconds: int,
        now: int | None = None,
    ) -> bool:
        """Extend a still-live slot lease; an expired/lost lease cannot be revived."""
        now_expr, now_params = self._time_expr(now)
        ttl = max(1, int(ttl_seconds))
        with self._db.transaction() as conn:
            row = conn.execute(
                f"UPDATE quota_slots SET expires_at = {now_expr} + ? "
                f"WHERE token = ? AND expires_at > {now_expr} RETURNING token",
                (*now_params, ttl, token, *now_params),
            ).fetchone()
        return row is not None

    def release_slot(self, token: str) -> bool:
        with self._db.transaction() as conn:
            cursor = conn.execute("DELETE FROM quota_slots WHERE token = ?", (token,))
        return int(cursor.rowcount or 0) > 0


__all__ = ["QuotaRepo"]
