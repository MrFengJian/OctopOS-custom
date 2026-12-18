"""Cross-replica inbound message idempotency ledger (migration 062).

One row per ``(channel_id, message_key)``. ``processing`` rows carry an owner
token and a DB-clock lease; ``processed`` rows suppress redeliveries for the
TTL window. Duplicate delivery while processing is rejected; an expired lease
or a dead owner allows atomic takeover.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from octop.infra.db.lease import unix_now_sql
from octop.infra.db.pool import DatabasePool

_COLUMNS = (
    "channel_id, message_key, status, owner_instance_id, owner_token, "
    "lease_until, first_seen_at, processed_at, expires_at"
)


@dataclass(frozen=True)
class InboundDedupRow:
    channel_id: str
    message_key: str
    status: str
    owner_instance_id: str | None
    owner_token: str | None
    lease_until: int | None
    first_seen_at: int
    processed_at: int | None
    expires_at: int

    @classmethod
    def from_row(cls, row: Any) -> InboundDedupRow:
        def _opt_int(key: str) -> int | None:
            value = row[key]
            return int(value) if value not in (None, "") else None

        return cls(
            channel_id=str(row["channel_id"]),
            message_key=str(row["message_key"]),
            status=str(row["status"]),
            owner_instance_id=row["owner_instance_id"] or None,
            owner_token=row["owner_token"] or None,
            lease_until=_opt_int("lease_until"),
            first_seen_at=int(row["first_seen_at"]),
            processed_at=_opt_int("processed_at"),
            expires_at=int(row["expires_at"]),
        )


class InboundDedupRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def claim(
        self,
        channel_id: str,
        message_key: str,
        *,
        owner_instance_id: str,
        token: str,
        lease_seconds: int,
        ttl_seconds: int,
    ) -> bool:
        """Atomically claim a new, expired, or lease-expired message row."""
        now = unix_now_sql(self._db.dialect)
        sql = (
            "INSERT INTO channel_inbound_dedup("
            "channel_id, message_key, status, owner_instance_id, owner_token, "
            "lease_until, first_seen_at, processed_at, expires_at) "
            f"VALUES (?, ?, 'processing', ?, ?, {now} + ?, {now}, NULL, {now} + ?) "
            "ON CONFLICT(channel_id, message_key) DO UPDATE SET "
            "status = 'processing', "
            "owner_instance_id = excluded.owner_instance_id, "
            "owner_token = excluded.owner_token, "
            "lease_until = excluded.lease_until, "
            "first_seen_at = excluded.first_seen_at, "
            "processed_at = NULL, "
            "expires_at = excluded.expires_at "
            f"WHERE channel_inbound_dedup.expires_at < {now} "
            "OR ("
            "channel_inbound_dedup.status = 'processing' "
            "AND (channel_inbound_dedup.lease_until IS NULL "
            f"OR channel_inbound_dedup.lease_until < {now})"
            ") "
            "RETURNING owner_token"
        )
        params = (
            channel_id,
            message_key,
            owner_instance_id,
            token,
            max(1, int(lease_seconds)),
            max(1, int(ttl_seconds)),
        )
        with self._db.transaction() as conn:
            row = conn.execute(sql, params).fetchone()
        return row is not None

    def takeover(
        self,
        channel_id: str,
        message_key: str,
        *,
        owner_instance_id: str,
        token: str,
        expected_token: str,
        lease_seconds: int,
        ttl_seconds: int,
    ) -> bool:
        """Take over a live-looking processing row whose owner is known dead."""
        now = unix_now_sql(self._db.dialect)
        sql = (
            "UPDATE channel_inbound_dedup SET "
            "status = 'processing', owner_instance_id = ?, owner_token = ?, "
            f"lease_until = {now} + ?, first_seen_at = {now}, processed_at = NULL, "
            f"expires_at = {now} + ? "
            "WHERE channel_id = ? AND message_key = ? AND status = 'processing' "
            "AND owner_token = ?"
        )
        params = (
            owner_instance_id,
            token,
            max(1, int(lease_seconds)),
            max(1, int(ttl_seconds)),
            channel_id,
            message_key,
            expected_token,
        )
        with self._db.transaction() as conn:
            cur = conn.execute(sql, params)
        return int(cur.rowcount or 0) > 0

    def renew(
        self,
        channel_id: str,
        message_key: str,
        *,
        token: str,
        lease_seconds: int,
    ) -> bool:
        now = unix_now_sql(self._db.dialect)
        sql = (
            f"UPDATE channel_inbound_dedup SET lease_until = {now} + ? "
            "WHERE channel_id = ? AND message_key = ? AND status = 'processing' "
            f"AND owner_token = ? AND lease_until >= {now}"
        )
        with self._db.transaction() as conn:
            cur = conn.execute(
                sql,
                (
                    max(1, int(lease_seconds)),
                    channel_id,
                    message_key,
                    token,
                ),
            )
        return int(cur.rowcount or 0) > 0

    def mark_processed(
        self,
        channel_id: str,
        message_key: str,
        *,
        token: str,
    ) -> bool:
        now = unix_now_sql(self._db.dialect)
        sql = (
            "UPDATE channel_inbound_dedup SET status = 'processed', "
            f"processed_at = {now}, lease_until = NULL, owner_token = NULL "
            "WHERE channel_id = ? AND message_key = ? AND status = 'processing' "
            "AND owner_token = ?"
        )
        with self._db.transaction() as conn:
            cur = conn.execute(sql, (channel_id, message_key, token))
        return int(cur.rowcount or 0) > 0

    def release(self, channel_id: str, message_key: str, *, token: str) -> bool:
        sql = (
            "DELETE FROM channel_inbound_dedup "
            "WHERE channel_id = ? AND message_key = ? AND status = 'processing' "
            "AND owner_token = ?"
        )
        with self._db.transaction() as conn:
            cur = conn.execute(sql, (channel_id, message_key, token))
        return int(cur.rowcount or 0) > 0

    def get(self, channel_id: str, message_key: str) -> InboundDedupRow | None:
        with self._db.connect() as conn:
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM channel_inbound_dedup "
                "WHERE channel_id = ? AND message_key = ?",
                (channel_id, message_key),
            ).fetchone()
        return InboundDedupRow.from_row(row) if row is not None else None

    def purge_expired(self) -> int:
        now = unix_now_sql(self._db.dialect)
        sql = (
            "DELETE FROM channel_inbound_dedup "
            f"WHERE expires_at < {now} "
            "AND (status != 'processing' OR lease_until IS NULL "
            f"OR lease_until < {now})"
        )
        with self._db.transaction() as conn:
            cur = conn.execute(sql)
        return int(cur.rowcount or 0)


__all__ = ["InboundDedupRepo", "InboundDedupRow"]
