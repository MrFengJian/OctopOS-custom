"""external_deliveries — outbox rows for event fan-out.

A delivery is claimed with a conditional UPDATE (the lease); a crashed worker
leaves ``status='delivering'`` until :meth:`requeue_expired` puts it back.
Claims are single-flight per ``(target_type, target_id)`` (except webhooks and
coalesced expert turns, which batch in-process) and ``attempt`` is counted at
claim time so a run that crashes before finishing is still accounted for.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from octop.infra.db.lease import unix_now_sql
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import DbRow


@dataclass(frozen=True)
class ExternalDeliveryRow:
    pk: int
    delivery_id: str
    event_id: str
    subscription_id: str
    target_type: str
    target_id: str
    status: str
    attempt: int
    next_retry_at: int | None
    lease_until: int | None
    last_error: str
    delivered_at: int | None
    result: dict[str, Any]
    created_at: int

    @classmethod
    def from_row(cls, r: DbRow) -> ExternalDeliveryRow:
        try:
            raw_result = r["result_json"]
        except (KeyError, IndexError):
            raw_result = "{}"
        try:
            result = json.loads(str(raw_result or "{}"))
        except ValueError:
            result = {}
        return cls(
            pk=int(r["id"]),
            delivery_id=str(r["delivery_id"]),
            event_id=str(r["event_id"]),
            subscription_id=str(r["subscription_id"]),
            target_type=str(r["target_type"]),
            target_id=str(r["target_id"]),
            status=str(r["status"] or "pending"),
            attempt=int(r["attempt"] or 0),
            next_retry_at=int(r["next_retry_at"]) if r["next_retry_at"] is not None else None,
            lease_until=int(r["lease_until"]) if r["lease_until"] is not None else None,
            last_error=str(r["last_error"] or ""),
            delivered_at=int(r["delivered_at"]) if r["delivered_at"] is not None else None,
            result=result if isinstance(result, dict) else {},
            created_at=int(r["created_at"]),
        )


class ExternalDeliveryRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def _lease_now(self, now: int | None) -> tuple[str, tuple[int, ...]]:
        """SQL clock expression for lease arithmetic.

        PostgreSQL always evaluates the database clock so replicas with skewed
        clocks cannot steal each other's leases. SQLite is single-writer; an
        explicit ``now`` is kept for deterministic tests.
        """
        if self._db.dialect == "postgresql" or now is None:
            return unix_now_sql(self._db.dialect), ()
        return "?", (int(now),)

    def get(self, delivery_id: str) -> ExternalDeliveryRow | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM external_deliveries WHERE delivery_id = ?", (delivery_id,)
            ).fetchone()
        return ExternalDeliveryRow.from_row(row) if row is not None else None

    def list_by_event(self, event_id: str) -> list[ExternalDeliveryRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM external_deliveries WHERE event_id = ? ORDER BY id",
                (event_id,),
            ).fetchall()
        return [ExternalDeliveryRow.from_row(row) for row in rows]

    def list_for_target(
        self,
        target_type: str,
        target_id: str,
        *,
        limit: int = 200,
    ) -> list[ExternalDeliveryRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM external_deliveries "
                "WHERE target_type = ? AND target_id = ? "
                "ORDER BY id DESC LIMIT ?",
                (target_type, target_id, max(1, min(int(limit), 1000))),
            ).fetchall()
        return [ExternalDeliveryRow.from_row(row) for row in rows]

    def list_for_owner(
        self,
        owner_user_id: int | None,
        *,
        source_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[ExternalDeliveryRow]:
        sql = (
            "SELECT d.* FROM external_deliveries d "
            "JOIN external_events e ON e.event_id = d.event_id "
            "JOIN external_sources s ON s.source_id = e.source_id WHERE 1 = 1"
        )
        params: list[object] = []
        if owner_user_id is not None:
            sql += " AND s.owner_user_id = ?"
            params.append(owner_user_id)
        if source_id is not None:
            sql += " AND e.source_id = ?"
            params.append(source_id)
        if status is not None:
            sql += " AND d.status = ?"
            params.append(status)
        sql += " ORDER BY d.id DESC LIMIT ?"
        params.append(limit)
        with self._db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [ExternalDeliveryRow.from_row(row) for row in rows]

    def list_due(self, now: int | None = None, *, limit: int = 20) -> list[ExternalDeliveryRow]:
        now_expr, now_params = self._lease_now(now)
        sql = (
            "SELECT d.* FROM external_deliveries d "
            "WHERE d.status IN ('pending', 'failed') "
            f"AND COALESCE(d.next_retry_at, 0) <= {now_expr} "
            f"AND (d.lease_until IS NULL OR d.lease_until < {now_expr}) "
            "AND ("
            "  d.target_type = 'webhook' "
            "  OR EXISTS (SELECT 1 FROM external_subscriptions s "
            "    WHERE s.subscription_id = d.subscription_id "
            "      AND s.mode = 'expert.turn' AND s.coalesce_seconds > 0) "
            "  OR NOT EXISTS ("
            "    SELECT 1 FROM external_deliveries o "
            "    WHERE o.target_type = d.target_type AND o.target_id = d.target_id "
            "      AND o.status = 'delivering' AND o.lease_until IS NOT NULL "
            f"      AND o.lease_until >= {now_expr}"
            "  )"
            ") ORDER BY d.id LIMIT ?"
        )
        params: list[object] = [*now_params, *now_params, *now_params, max(1, int(limit))]
        with self._db.connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [ExternalDeliveryRow.from_row(row) for row in rows]

    def claim(
        self, delivery_id: str, *, now: int | None = None, lease_seconds: int
    ) -> ExternalDeliveryRow | None:
        """Claim one delivery atomically; increments attempt.

        Non-webhook targets are single-flight: the claim takes a per-target
        PostgreSQL advisory xact lock and rechecks inside the transaction so
        concurrent replicas cannot both claim two deliveries for one target.
        Coalesced expert turns are exempt so one worker can batch them.
        """
        now_expr, now_params = self._lease_now(now)
        seconds = max(1, int(lease_seconds))
        with self._db.transaction() as conn:
            target = conn.execute(
                "SELECT d.target_type, d.target_id, "
                "COALESCE(s.mode, '') AS mode, COALESCE(s.coalesce_seconds, 0) AS coalesce_seconds "
                "FROM external_deliveries d "
                "LEFT JOIN external_subscriptions s ON s.subscription_id = d.subscription_id "
                "WHERE d.delivery_id = ?",
                (delivery_id,),
            ).fetchone()
            if target is None:
                return None
            target_type = str(target["target_type"])
            target_id = str(target["target_id"])
            coalesced_expert = (
                str(target["mode"]) == "expert.turn" and int(target["coalesce_seconds"] or 0) > 0
            )
            if target_type != "webhook" and not coalesced_expert:
                if self._db.dialect == "postgresql":
                    conn.execute(
                        "SELECT pg_advisory_xact_lock(hashtext(?::text))",
                        (f"delivery_target:{target_type}:{target_id}",),
                    )
                active = conn.execute(
                    "SELECT 1 FROM external_deliveries "
                    "WHERE target_type = ? AND target_id = ? AND delivery_id <> ? "
                    "AND status = 'delivering' AND lease_until IS NOT NULL "
                    f"AND lease_until >= {now_expr} LIMIT 1",
                    (target_type, target_id, delivery_id, *now_params),
                ).fetchone()
                if active is not None:
                    return None
            cursor = conn.execute(
                "UPDATE external_deliveries SET status = 'delivering', "
                f"lease_until = {now_expr} + ?, attempt = attempt + 1 "
                "WHERE delivery_id = ? AND status IN ('pending', 'failed') "
                f"AND COALESCE(next_retry_at, 0) <= {now_expr} "
                f"AND (lease_until IS NULL OR lease_until < {now_expr})",
                (*now_params, seconds, delivery_id, *now_params, *now_params),
            )
            if int(cursor.rowcount or 0) == 0:
                return None
            row = conn.execute(
                "SELECT * FROM external_deliveries WHERE delivery_id = ?", (delivery_id,)
            ).fetchone()
        return ExternalDeliveryRow.from_row(row) if row is not None else None

    def renew(self, delivery_id: str, *, lease_until: int, lease_seconds: int) -> int | None:
        """Extend a held delivery lease; returns the new token or None if lost."""
        now_expr = unix_now_sql(self._db.dialect)
        seconds = max(1, int(lease_seconds))
        with self._db.transaction() as conn:
            cursor = conn.execute(
                f"UPDATE external_deliveries SET lease_until = {now_expr} + ? "
                "WHERE delivery_id = ? AND status = 'delivering' AND lease_until = ?",
                (seconds, delivery_id, lease_until),
            )
            if int(cursor.rowcount or 0) == 0:
                return None
            row = conn.execute(
                "SELECT lease_until FROM external_deliveries WHERE delivery_id = ?",
                (delivery_id,),
            ).fetchone()
        return int(row["lease_until"]) if row is not None else None

    def finish(
        self,
        delivery_id: str,
        *,
        lease_until: int,
        status: str,
        last_error: str = "",
        next_retry_at: int | None = None,
        retry_delay_seconds: int | None = None,
        result: Mapping[str, Any] | None = None,
    ) -> bool:
        """Finish a delivery only if the caller still holds its lease token."""
        now_expr = unix_now_sql(self._db.dialect)
        result_json = json.dumps(dict(result or {}), ensure_ascii=False, sort_keys=True)
        if retry_delay_seconds is not None:
            next_sql = f"{now_expr} + ?"
            next_params: list[object] = [max(0, int(retry_delay_seconds))]
        elif next_retry_at is not None:
            next_sql = "?"
            next_params = [int(next_retry_at)]
        else:
            next_sql = "NULL"
            next_params = []
        delivered_sql = now_expr if status == "delivered" else "NULL"
        sql = (
            f"UPDATE external_deliveries SET status = ?, next_retry_at = {next_sql}, "
            f"lease_until = NULL, last_error = ?, delivered_at = {delivered_sql}, "
            "result_json = ? "
            "WHERE delivery_id = ? AND status = 'delivering' AND lease_until = ?"
        )
        params: list[object] = [
            status,
            *next_params,
            last_error[:2000],
            result_json,
            delivery_id,
            lease_until,
        ]
        with self._db.transaction() as conn:
            cursor = conn.execute(sql, tuple(params))
        return int(cursor.rowcount or 0) > 0

    def requeue_expired(self, now: int | None = None, *, max_attempts: int = 6) -> int:
        """Requeue expired delivering rows; dead-letter those already at max attempts."""
        now_expr, now_params = self._lease_now(now)
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE external_deliveries SET "
                "status = CASE WHEN attempt >= ? THEN 'dead' ELSE 'failed' END, "
                "lease_until = NULL, "
                f"next_retry_at = {now_expr} "
                "WHERE status = 'delivering' AND lease_until IS NOT NULL "
                f"AND lease_until < {now_expr}",
                (int(max_attempts), *now_params, *now_params),
            )
        return int(cursor.rowcount or 0)

    def retry(self, delivery_id: str) -> bool:
        now_expr = unix_now_sql(self._db.dialect)
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE external_deliveries SET status = 'pending', attempt = 0, "
                f"next_retry_at = {now_expr}, lease_until = NULL, last_error = '', "
                "delivered_at = NULL, result_json = '{}' "
                "WHERE delivery_id = ? AND status IN ('failed', 'dead')",
                (delivery_id,),
            )
        return bool(cursor.rowcount)
