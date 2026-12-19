"""Atomic lifetime token-quota reservations (pre-deduction).

A reservation holds a slice of a user's remaining token quota while a model
call/turn is in flight. ``usage_log`` rows settle reservations with actual
tokens; abandoned reservations expire after ``RESERVATION_TTL_SECONDS``.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from octop.infra.db.lease import unix_now_sql
from octop.infra.db.pool import DatabasePool
from octop.infra.errors import ErrorCode, OctopError

DEFAULT_RESERVATION_TOKENS = 8192
RESERVATION_TTL_SECONDS = 600
_TOKEN_QUOTA_POLICY = "token_quota"


@dataclass(frozen=True)
class TokenQuotaReservation:
    reservation_id: str
    user_id: int
    tokens: int
    quota: int
    used: int
    reserved: int
    expires_at: int


class TokenQuotaRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def _time_expr(self, now: int | None) -> tuple[str, tuple[Any, ...]]:
        if now is None:
            return unix_now_sql(self._db.dialect), ()
        return "?", (int(now),)

    def _lock_user(self, conn: Any, user_id: int) -> None:
        if self._db.dialect == "postgresql":
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(?::text))",
                (f"token_quota:{user_id}",),
            )

    def reserve(
        self,
        *,
        user_id: int,
        tokens: int | None = None,
        ttl_seconds: int = RESERVATION_TTL_SECONDS,
        source: str = "",
        now: int | None = None,
    ) -> TokenQuotaReservation | None:
        """Atomically reserve quota for one user; None means unlimited.

        ``tokens`` is the requested hold when given; default holds are capped at
        the remaining quota so small remaining budgets can still start a turn.
        """
        if user_id <= 0:
            return None
        now_expr, now_params = self._time_expr(now)
        ttl = max(1, int(ttl_seconds))
        with self._db.transaction() as conn:
            self._lock_user(conn, user_id)
            expired = conn.execute(
                f"DELETE FROM usage_reservations WHERE user_id = ? AND expires_at <= {now_expr}",
                (user_id, *now_params),
            )
            expired_count = int(expired.rowcount or 0)
            if expired_count:
                from octop.infra.metrics import METRICS  # noqa: PLC0415

                METRICS.inc("usage_reservations_expired_total", expired_count)
            policy = conn.execute(
                "SELECT enabled, value FROM user_policies WHERE user_id = ? AND name = ?",
                (user_id, _TOKEN_QUOTA_POLICY),
            ).fetchone()
            if policy is None:
                return None
            enabled = bool(policy["enabled"]) if hasattr(policy, "keys") else bool(policy[0])
            raw_value = policy["value"] if hasattr(policy, "keys") else policy[1]
            if not enabled or not isinstance(raw_value, str) or not raw_value.strip():
                return None
            try:
                quota = int(raw_value.strip())
            except ValueError:
                return None
            used_row = conn.execute(
                "SELECT total_tokens FROM usage_user_totals WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            used = int(used_row[0]) if used_row is not None else 0
            reserved_row = conn.execute(
                "SELECT COALESCE(SUM(tokens), 0) AS total FROM usage_reservations "
                f"WHERE user_id = ? AND expires_at > {now_expr}",
                (user_id, *now_params),
            ).fetchone()
            reserved = int(reserved_row[0]) if reserved_row is not None else 0
            available = quota - used - reserved
            if available <= 0:
                raise OctopError(
                    ErrorCode.TOKEN_QUOTA_EXCEEDED,
                    "token quota exceeded",
                    details={"used": used, "quota": quota, "reserved": reserved},
                )
            if tokens is not None:
                requested = int(tokens)
                if requested > 0 and available < requested:
                    raise OctopError(
                        ErrorCode.TOKEN_QUOTA_EXCEEDED,
                        "token quota exceeded",
                        details={"used": used, "quota": quota, "reserved": reserved},
                    )
                hold = min(available, requested) if requested > 0 else 0
            else:
                hold = min(available, DEFAULT_RESERVATION_TOKENS)
            if hold <= 0:
                raise OctopError(
                    ErrorCode.TOKEN_QUOTA_EXCEEDED,
                    "token quota exceeded",
                    details={"used": used, "quota": quota, "reserved": reserved},
                )
            reservation_id = f"rsv_{uuid.uuid4().hex}"
            conn.execute(
                "INSERT INTO usage_reservations("
                "reservation_id, user_id, tokens, source, created_at, expires_at"
                f") VALUES (?, ?, ?, ?, {now_expr}, {now_expr} + ?)",
                (reservation_id, user_id, hold, source, *now_params, *now_params, ttl),
            )
            expires_row = conn.execute(
                "SELECT expires_at FROM usage_reservations WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            expires_at = int(expires_row[0]) if expires_row is not None else 0
        return TokenQuotaReservation(
            reservation_id=reservation_id,
            user_id=user_id,
            tokens=hold,
            quota=quota,
            used=used,
            reserved=reserved,
            expires_at=expires_at,
        )

    def renew(
        self,
        reservation_id: str,
        *,
        ttl_seconds: int = RESERVATION_TTL_SECONDS,
        now: int | None = None,
    ) -> bool:
        """Extend a live reservation's expiry; False when it already expired/released."""
        now_expr, now_params = self._time_expr(now)
        ttl = max(1, int(ttl_seconds))
        params: tuple[Any, ...] = (*now_params, ttl, reservation_id, *now_params)
        with self._db.transaction() as conn:
            cursor = conn.execute(
                f"UPDATE usage_reservations SET expires_at = {now_expr} + ? "
                f"WHERE reservation_id = ? AND expires_at > {now_expr}",
                params,
            )
        return int(cursor.rowcount or 0) > 0

    def cleanup_expired(self, *, now: int | None = None) -> int:
        """Delete every expired reservation across users (periodic maintenance)."""
        now_expr, now_params = self._time_expr(now)
        with self._db.transaction() as conn:
            cursor = conn.execute(
                f"DELETE FROM usage_reservations WHERE expires_at <= {now_expr}",
                now_params,
            )
        count = int(cursor.rowcount or 0)
        if count:
            from octop.infra.metrics import METRICS  # noqa: PLC0415

            METRICS.inc("usage_reservations_expired_total", count)
        return count

    def release(self, reservation_id: str) -> bool:
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM usage_reservations WHERE reservation_id = ?",
                (reservation_id,),
            )
        return int(cursor.rowcount or 0) > 0

    def reserved_tokens(self, user_id: int, *, now: int | None = None) -> int:
        now_expr, now_params = self._time_expr(now)
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(tokens), 0) AS total FROM usage_reservations "
                f"WHERE user_id = ? AND expires_at > {now_expr}",
                (user_id, *now_params),
            ).fetchone()
        return int(row[0]) if row is not None else 0


__all__ = [
    "DEFAULT_RESERVATION_TOKENS",
    "RESERVATION_TTL_SECONDS",
    "TokenQuotaRepo",
    "TokenQuotaReservation",
]
