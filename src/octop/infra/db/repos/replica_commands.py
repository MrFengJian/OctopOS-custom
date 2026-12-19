"""Cross-replica owner command queue and streamed command events (v63).

A replica that does not own an in-process resource (a running turn lease, a
paused HITL graph, a cron wait) enqueues a command for the owning instance.
The owner polls commands targeting its ``instance_id`` and optionally appends
stream chunks that the caller polls back.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from octop.infra.db.lease import unix_now_sql
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts


@dataclass(frozen=True)
class ReplicaCommandRow:
    command_id: str
    kind: str
    target_instance_id: str
    payload_json: str
    status: str
    created_at: int
    claimed_at: int | None
    finished_at: int | None
    expires_at: int
    error: str | None

    @classmethod
    def from_row(cls, row: Any) -> ReplicaCommandRow:
        return cls(
            command_id=str(row["command_id"]),
            kind=str(row["kind"]),
            target_instance_id=str(row["target_instance_id"]),
            payload_json=str(row["payload_json"]),
            status=str(row["status"]),
            created_at=int(row["created_at"]),
            claimed_at=int(row["claimed_at"]) if row["claimed_at"] is not None else None,
            finished_at=int(row["finished_at"]) if row["finished_at"] is not None else None,
            expires_at=int(row["expires_at"]),
            error=row["error"] or None,
        )


@dataclass(frozen=True)
class ReplicaCommandEventRow:
    command_id: str
    seq: int
    event_type: str
    payload_json: str
    created_at: int


class ReplicaCommandRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def enqueue(
        self,
        *,
        command_id: str,
        kind: str,
        target_instance_id: str,
        payload_json: str,
        ttl_seconds: int,
    ) -> None:
        now = unix_now_sql(self._db.dialect)
        sql = (
            "INSERT INTO replica_commands("
            "command_id, kind, target_instance_id, payload_json, status, "
            "created_at, expires_at) "
            f"VALUES (?, ?, ?, ?, 'pending', {now}, {now} + ?)"
        )
        with self._db.transaction() as conn:
            conn.execute(
                sql,
                (
                    command_id,
                    kind,
                    target_instance_id,
                    payload_json,
                    max(1, int(ttl_seconds)),
                ),
            )

    def claim_next(self, target_instance_id: str) -> ReplicaCommandRow | None:
        now = unix_now_sql(self._db.dialect)
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM replica_commands "
                "WHERE target_instance_id = ? AND status = 'pending' "
                f"AND expires_at > {now} "
                "ORDER BY created_at ASC, command_id ASC LIMIT 1",
                (target_instance_id,),
            ).fetchone()
            if row is None:
                return None
            cur = conn.execute(
                "UPDATE replica_commands SET status = 'claimed', "
                f"claimed_at = {now}, error = NULL "
                "WHERE command_id = ? AND status = 'pending'",
                (row["command_id"],),
            )
            if int(cur.rowcount or 0) == 0:
                return None
            updated = conn.execute(
                "SELECT * FROM replica_commands WHERE command_id = ?",
                (row["command_id"],),
            ).fetchone()
        return ReplicaCommandRow.from_row(updated) if updated is not None else None

    def mark_done(self, command_id: str) -> bool:
        ts = now_ts()
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE replica_commands SET status = 'done', finished_at = ?, error = NULL "
                "WHERE command_id = ? AND status = 'claimed'",
                (ts, command_id),
            )
        return int(cur.rowcount or 0) > 0

    def mark_failed(self, command_id: str, error: str) -> bool:
        ts = now_ts()
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE replica_commands SET status = 'failed', finished_at = ?, error = ? "
                "WHERE command_id = ? AND status IN ('pending', 'claimed')",
                (ts, str(error)[:2000], command_id),
            )
        return int(cur.rowcount or 0) > 0

    def fail_orphaned(
        self,
        *,
        presence_ttl_seconds: int = 60,
        max_claimed_seconds: int = 3600,
    ) -> int:
        """Fail pending/claimed commands whose owner is gone or whose claim exceeded its lease."""
        now = unix_now_sql(self._db.dialect)
        ttl = max(1, int(presence_ttl_seconds))
        max_age = max(1, int(max_claimed_seconds))
        sql = (
            "UPDATE replica_commands SET status = 'failed', "
            f"finished_at = {now}, "
            "error = CASE "
            f"WHEN status = 'pending' AND expires_at < {now} "
            "THEN COALESCE(error, 'command expired before claim') "
            "ELSE COALESCE(error, 'owner replica lost') END "
            "WHERE status IN ('pending', 'claimed') AND ("
            f"(status = 'claimed' AND claimed_at IS NOT NULL AND claimed_at < {now} - ?) "
            f"OR (status = 'pending' AND expires_at < {now}) "
            "OR NOT EXISTS ("
            "SELECT 1 FROM instance_presence p "
            "WHERE p.instance_id = replica_commands.target_instance_id "
            f"AND p.last_seen_at >= {now} - ?"
            "))"
        )
        with self._db.transaction() as conn:
            cur = conn.execute(sql, (max_age, ttl))
        return int(cur.rowcount or 0)

    def get(self, command_id: str) -> ReplicaCommandRow | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM replica_commands WHERE command_id = ?",
                (command_id,),
            ).fetchone()
        return ReplicaCommandRow.from_row(row) if row is not None else None

    def append_event(
        self,
        command_id: str,
        *,
        event_type: str,
        payload_json: str,
    ) -> int:
        ts = now_ts()
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS m FROM replica_command_events "
                "WHERE command_id = ?",
                (command_id,),
            ).fetchone()
            seq = int(row["m"]) + 1 if row is not None else 1
            conn.execute(
                "INSERT INTO replica_command_events("
                "command_id, seq, event_type, payload_json, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (command_id, seq, event_type, payload_json, ts),
            )
        return seq

    def list_events(
        self,
        command_id: str,
        *,
        after_seq: int = 0,
        limit: int = 200,
    ) -> list[ReplicaCommandEventRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM replica_command_events "
                "WHERE command_id = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
                (command_id, max(0, int(after_seq)), max(1, min(int(limit), 500))),
            ).fetchall()
        return [
            ReplicaCommandEventRow(
                command_id=str(row["command_id"]),
                seq=int(row["seq"]),
                event_type=str(row["event_type"]),
                payload_json=str(row["payload_json"]),
                created_at=int(row["created_at"]),
            )
            for row in rows
        ]

    def purge_expired(self, *, retention_seconds: int = 600) -> int:
        now = unix_now_sql(self._db.dialect)
        retention = max(0, int(retention_seconds))
        sql = (
            "DELETE FROM replica_commands WHERE "
            "(status IN ('done', 'failed') AND finished_at IS NOT NULL "
            f"AND finished_at <= {now} - ?) "
            "OR (status IN ('done', 'failed') AND finished_at IS NULL "
            f"AND expires_at <= {now} - ?) "
            f"OR (status = 'pending' AND expires_at <= {now} - ?)"
        )
        with self._db.transaction() as conn:
            cur = conn.execute(sql, (retention, retention, retention))
            conn.execute(
                "DELETE FROM replica_command_events "
                "WHERE command_id NOT IN (SELECT command_id FROM replica_commands)"
            )
        return int(cur.rowcount or 0)


__all__ = [
    "ReplicaCommandEventRow",
    "ReplicaCommandRepo",
    "ReplicaCommandRow",
]
