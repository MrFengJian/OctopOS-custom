"""User login record table access (successful login timestamp + client IP)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import DbRow, now_ts, sql_in_placeholders


@dataclass(frozen=True)
class LoginRecordRow:
    id: int
    user_id: int
    ip: str
    ts: int

    @classmethod
    def from_row(cls, r: DbRow) -> LoginRecordRow:
        return cls(
            id=int(r["id"]),
            user_id=int(r["user_id"]),
            ip=str(r["ip"]),
            ts=int(r["ts"]),
        )


class LoginRecordRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def record(self, *, user_id: int, ip: str, ts: int | None = None) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO login_records(user_id, ip, ts) VALUES (?, ?, ?)",
                (user_id, ip, now_ts() if ts is None else ts),
            )

    def latest_by_user(
        self,
        user_ids: Sequence[int],
        *,
        since_ts: int | None = None,
    ) -> dict[int, LoginRecordRow]:
        if not user_ids:
            return {}
        placeholders = sql_in_placeholders(len(user_ids))
        params: list[object] = list(user_ids)
        sql = (
            "SELECT id, user_id, ip, ts FROM ("
            "SELECT id, user_id, ip, ts, "
            "ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY ts DESC, id DESC) AS rn "
            f"FROM login_records WHERE user_id IN ({placeholders})"
        )
        if since_ts is not None:
            sql += " AND ts >= ?"
            params.append(since_ts)
        sql += ") ranked WHERE rn = 1"
        with self._db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: dict[int, LoginRecordRow] = {}
        for row in rows:
            item = LoginRecordRow.from_row(row)
            out[item.user_id] = item
        return out

    def delete_before(self, cutoff_ts: int) -> int:
        """Delete login records older than ``cutoff_ts``. Returns deleted count."""
        with self._db.transaction() as conn:
            cursor = conn.execute("DELETE FROM login_records WHERE ts < ?", (cutoff_ts,))
        return int(cursor.rowcount or 0)
