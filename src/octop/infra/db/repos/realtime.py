"""Short-lived cross-replica WebSocket frame relay rows. SQL only.

``realtime_frames`` is a transport row, not a durable event plane: rows carry
one already-built WS frame for one local hub target, expire after a few
minutes, and are consumed by polling replicas. On PostgreSQL ``publish`` also
emits ``pg_notify`` with only the row id so other replicas can wake up and
read the row from the table.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from octop.infra.db.lease import unix_now_sql
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import DbRow, map_rows

REALTIME_CHANNEL = "octop_realtime_frames"
REALTIME_PUBLISH_LOCK_KEY = "realtime_frames:publish"


@dataclass(frozen=True)
class RealtimeFrameRow:
    frame_id: int
    origin_instance_id: str
    target_kind: str
    target_key: str
    frame_json: str
    created_at: int

    @classmethod
    def from_row(cls, row: DbRow) -> RealtimeFrameRow:
        return cls(
            frame_id=int(row["id"]),
            origin_instance_id=str(row["origin_instance_id"]),
            target_kind=str(row["target_kind"]),
            target_key=str(row["target_key"]),
            frame_json=str(row["frame_json"]),
            created_at=int(row["created_at"]),
        )


class RealtimeFrameRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def publish(
        self,
        *,
        origin_instance_id: str,
        target_kind: str,
        target_key: str,
        frame_json: str,
    ) -> int:
        return self.publish_many([(origin_instance_id, target_kind, target_key, frame_json)])[0]

    def publish_many(
        self,
        frames: Sequence[tuple[str, str, str, str]],
    ) -> list[int]:
        """Insert a batch of frames in one transaction, preserving id order.

        Batching amortizes the publish advisory lock for concurrent WS pushes:
        the lock is held for one transaction instead of one commit per frame.
        """
        if not frames:
            return []
        now = unix_now_sql(self._db.dialect)
        ids: list[int] = []
        with self._db.transaction() as conn:
            if self._db.dialect == "postgresql":
                # Serialize publishes so identity id order matches commit order;
                # pollers advance a max-id cursor and would otherwise skip a
                # lower id that commits after a higher one.
                conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(?::text))",
                    (REALTIME_PUBLISH_LOCK_KEY,),
                )
            insert_sql = (
                "INSERT INTO realtime_frames("
                "origin_instance_id, target_kind, target_key, frame_json, created_at"
                f") VALUES (?, ?, ?, ?, {now}) RETURNING id"
            )
            for origin_instance_id, target_kind, target_key, frame_json in frames:
                row = conn.execute(
                    insert_sql,
                    (origin_instance_id, target_kind, target_key, frame_json),
                ).fetchone()
                if row is None:
                    raise RuntimeError("realtime_frames insert returned no id")
                ids.append(int(row[0]))
            if self._db.dialect == "postgresql":
                # LISTEN wakes polling; one notification per batch is enough to
                # drain all rows (the payload is not used for ordering).
                conn.execute("SELECT pg_notify(?, ?)", (REALTIME_CHANNEL, str(ids[-1])))
        return ids

    def max_id(self) -> int:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(id), 0) AS max_id FROM realtime_frames"
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def sequence_value(self) -> int:
        """Last id allocated by the identity/autoincrement sequence.

        Used by consumers to detect a failover that rewound the sequence even
        after old rows were purged (``MAX(id)`` alone cannot see that).
        """
        with self._db.connect() as conn:
            if self._db.dialect == "postgresql":
                try:
                    row = conn.execute(
                        "SELECT last_value, is_called FROM realtime_frames_id_seq"
                    ).fetchone()
                except Exception:
                    return self.max_id()
                if row is None or not bool(row[1]):
                    return 0
                return int(row[0])
            try:
                row = conn.execute(
                    "SELECT seq FROM sqlite_sequence WHERE name = 'realtime_frames'"
                ).fetchone()
            except Exception:
                return self.max_id()
            return int(row[0]) if row is not None else 0

    def list_after(
        self,
        after_id: int,
        *,
        exclude_origin: str,
        limit: int = 200,
    ) -> list[RealtimeFrameRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT id, origin_instance_id, target_kind, target_key, frame_json, created_at "
                "FROM realtime_frames "
                "WHERE id > ? AND origin_instance_id <> ? "
                "ORDER BY id ASC LIMIT ?",
                (
                    max(0, int(after_id)),
                    exclude_origin,
                    max(1, min(int(limit), 500)),
                ),
            ).fetchall()
        return map_rows(rows, RealtimeFrameRow)

    def purge_expired(self, *, retention_seconds: int) -> int:
        now = unix_now_sql(self._db.dialect)
        with self._db.transaction() as conn:
            cursor = conn.execute(
                f"DELETE FROM realtime_frames WHERE created_at <= {now} - ?",
                (max(1, int(retention_seconds)),),
            )
        return int(cursor.rowcount or 0)


__all__ = [
    "REALTIME_CHANNEL",
    "REALTIME_PUBLISH_LOCK_KEY",
    "RealtimeFrameRepo",
    "RealtimeFrameRow",
]
