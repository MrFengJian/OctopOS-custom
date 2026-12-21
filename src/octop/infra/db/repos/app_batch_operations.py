"""light_app_batch_operations — atomic row-batch idempotency ledger. SQL only."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import DbRow, now_ts


@dataclass(frozen=True)
class LightAppBatchOperationRow:
    pk: int
    batch_id: str
    app_id: str
    actor_user_id: int
    idempotency_key: str
    args_hash: str
    result_json: str
    created_at: int
    expires_at: int | None

    @classmethod
    def from_row(cls, row: DbRow) -> LightAppBatchOperationRow:
        expires = row["expires_at"]
        return cls(
            pk=int(row["id"]),
            batch_id=str(row["batch_id"]),
            app_id=str(row["app_id"]),
            actor_user_id=int(row["actor_user_id"]),
            idempotency_key=str(row["idempotency_key"]),
            args_hash=str(row["args_hash"]),
            result_json=str(row["result_json"] or ""),
            created_at=int(row["created_at"]),
            expires_at=int(expires) if expires is not None else None,
        )


class LightAppBatchOperationRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def get_by_idem(
        self,
        app_id: str,
        actor_user_id: int,
        idempotency_key: str,
        *,
        conn: Any | None = None,
    ) -> LightAppBatchOperationRow | None:
        sql = (
            "SELECT * FROM light_app_batch_operations "
            "WHERE app_id = ? AND actor_user_id = ? AND idempotency_key = ?"
        )
        params = (app_id, actor_user_id, idempotency_key)
        if conn is not None:
            row = conn.execute(sql, params).fetchone()
        else:
            with self._db.connect() as read_conn:
                row = read_conn.execute(sql, params).fetchone()
        return LightAppBatchOperationRow.from_row(row) if row else None

    def insert_success_conn(
        self,
        conn: Any,
        *,
        batch_id: str,
        app_id: str,
        actor_user_id: int,
        idempotency_key: str,
        args_hash: str,
        result_json: str,
        expires_at: int | None,
    ) -> None:
        conn.execute(
            "INSERT INTO light_app_batch_operations("
            "batch_id, app_id, actor_user_id, idempotency_key, args_hash, "
            "result_json, created_at, expires_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                batch_id,
                app_id,
                actor_user_id,
                idempotency_key,
                args_hash,
                result_json,
                now_ts(),
                expires_at,
            ),
        )

    def delete_expired(self, now: int, *, conn: Any | None = None) -> int:
        sql = "DELETE FROM light_app_batch_operations WHERE expires_at IS NOT NULL AND expires_at <= ?"
        if conn is not None:
            cursor = conn.execute(sql, (now,))
            return int(cursor.rowcount or 0)
        with self._db.transaction() as write_conn:
            cursor = write_conn.execute(sql, (now,))
            return int(cursor.rowcount or 0)


__all__ = ["LightAppBatchOperationRepo", "LightAppBatchOperationRow"]
