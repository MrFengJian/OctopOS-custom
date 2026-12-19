"""Atomic per-app daily token-budget reservations (pre-deduction).

A reservation holds a slice of an app's remaining daily task budget while a
model call is in flight. ``usage_log`` rows settle reservations with actual
tokens; abandoned reservations expire after ``APP_BUDGET_RESERVATION_TTL_SECONDS``.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from octop.infra.db.lease import unix_now_sql
from octop.infra.db.pool import DatabasePool
from octop.infra.errors import ErrorCode, OctopError

APP_BUDGET_RESERVATION_TTL_SECONDS = 600
DAY_SECONDS = 86_400


@dataclass(frozen=True)
class AppBudgetReservation:
    reservation_id: str
    app_id: str
    day_start: int
    tokens: int
    budget: int
    used: int
    reserved: int
    expires_at: int


class AppBudgetRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def _time_expr(self, now: int | None) -> tuple[str, tuple[Any, ...]]:
        if now is None:
            return unix_now_sql(self._db.dialect), ()
        return "?", (int(now),)

    @staticmethod
    def _day_expr(now_expr: str) -> str:
        return f"((CAST({now_expr} AS BIGINT) / {DAY_SECONDS}) * {DAY_SECONDS})"

    def _lock_app(self, conn: Any, app_id: str) -> None:
        if self._db.dialect == "postgresql":
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(?::text))",
                (f"app_budget:{app_id}",),
            )

    def reserve(
        self,
        *,
        app_id: str,
        tokens: int,
        budget: int,
        ttl_seconds: int = APP_BUDGET_RESERVATION_TTL_SECONDS,
        source: str = "",
        task_id: str = "",
        now: int | None = None,
    ) -> AppBudgetReservation:
        if not app_id:
            raise ValueError("app_id is required")
        requested = int(tokens)
        if requested <= 0:
            raise ValueError("reservation tokens must be positive")
        limit = int(budget)
        now_expr, now_params = self._time_expr(now)
        day_expr = self._day_expr(now_expr)
        ttl = max(1, int(ttl_seconds))
        with self._db.transaction() as conn:
            self._lock_app(conn, app_id)
            expired = conn.execute(
                f"DELETE FROM app_budget_reservations "
                f"WHERE app_id = ? AND expires_at <= {now_expr}",
                (app_id, *now_params),
            )
            expired_count = int(expired.rowcount or 0)
            if expired_count:
                from octop.infra.metrics import METRICS  # noqa: PLC0415

                METRICS.inc("app_budget_reservations_expired_total", expired_count)
            used_row = conn.execute(
                "SELECT total_tokens FROM usage_app_daily_totals "
                f"WHERE app_id = ? AND day_start = {day_expr}",
                (app_id, *now_params),
            ).fetchone()
            used = int(used_row[0]) if used_row is not None else 0
            reserved_row = conn.execute(
                "SELECT COALESCE(SUM(tokens), 0) AS total FROM app_budget_reservations "
                f"WHERE app_id = ? AND day_start = {day_expr} AND expires_at > {now_expr}",
                (app_id, *now_params, *now_params),
            ).fetchone()
            reserved = int(reserved_row[0]) if reserved_row is not None else 0
            available = limit - used - reserved
            if available < requested:
                raise OctopError(
                    ErrorCode.APP_BUSY,
                    "daily AI token budget exhausted for this app",
                    details={"used": used, "budget": limit, "reserved": reserved},
                )
            reservation_id = f"abr_{uuid.uuid4().hex}"
            conn.execute(
                "INSERT INTO app_budget_reservations("
                "reservation_id, app_id, day_start, tokens, source, task_id, "
                "created_at, expires_at"
                f") VALUES (?, ?, {day_expr}, ?, ?, ?, {now_expr}, {now_expr} + ?)",
                (
                    reservation_id,
                    app_id,
                    *now_params,
                    requested,
                    source,
                    task_id,
                    *now_params,
                    *now_params,
                    ttl,
                ),
            )
            row = conn.execute(
                "SELECT day_start, expires_at FROM app_budget_reservations "
                "WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            day_start = int(row[0]) if row is not None else 0
            expires_at = int(row[1]) if row is not None else 0
        return AppBudgetReservation(
            reservation_id=reservation_id,
            app_id=app_id,
            day_start=day_start,
            tokens=requested,
            budget=limit,
            used=used,
            reserved=reserved,
            expires_at=expires_at,
        )

    def renew(
        self,
        reservation_id: str,
        *,
        ttl_seconds: int = APP_BUDGET_RESERVATION_TTL_SECONDS,
        now: int | None = None,
    ) -> bool:
        """Extend a live reservation's expiry; False when it already expired/released."""
        now_expr, now_params = self._time_expr(now)
        ttl = max(1, int(ttl_seconds))
        params: tuple[Any, ...] = (*now_params, ttl, reservation_id, *now_params)
        with self._db.transaction() as conn:
            cursor = conn.execute(
                f"UPDATE app_budget_reservations SET expires_at = {now_expr} + ? "
                f"WHERE reservation_id = ? AND expires_at > {now_expr}",
                params,
            )
        return int(cursor.rowcount or 0) > 0

    def cleanup_expired(self, *, now: int | None = None) -> int:
        """Delete every expired reservation across apps (periodic maintenance)."""
        now_expr, now_params = self._time_expr(now)
        with self._db.transaction() as conn:
            cursor = conn.execute(
                f"DELETE FROM app_budget_reservations WHERE expires_at <= {now_expr}",
                now_params,
            )
        count = int(cursor.rowcount or 0)
        if count:
            from octop.infra.metrics import METRICS  # noqa: PLC0415

            METRICS.inc("app_budget_reservations_expired_total", count)
        return count

    def release(self, reservation_id: str) -> bool:
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM app_budget_reservations WHERE reservation_id = ?",
                (reservation_id,),
            )
        return int(cursor.rowcount or 0) > 0

    def reserved_tokens(self, app_id: str, *, now: int | None = None) -> int:
        now_expr, now_params = self._time_expr(now)
        day_expr = self._day_expr(now_expr)
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(tokens), 0) AS total FROM app_budget_reservations "
                f"WHERE app_id = ? AND day_start = {day_expr} AND expires_at > {now_expr}",
                (app_id, *now_params, *now_params),
            ).fetchone()
        return int(row[0]) if row is not None else 0


__all__ = [
    "APP_BUDGET_RESERVATION_TTL_SECONDS",
    "AppBudgetRepo",
    "AppBudgetReservation",
    "DAY_SECONDS",
]
