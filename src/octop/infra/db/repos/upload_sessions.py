"""Database-backed chunked upload sessions for extension assets. SQL only."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from octop.infra.db.lease import unix_now_sql
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import DbRow
from octop.infra.errors import ErrorCode, OctopError

UPLOAD_SESSION_TTL_SECONDS = 3600


@dataclass(frozen=True)
class UploadSessionRow:
    upload_id: str
    app_id: str
    service_id: str
    name: str
    filename: str
    content_type: str
    purpose: str
    size: int
    actor_user_id: int
    next_index: int
    received: int
    created_at: int
    expires_at: int

    @classmethod
    def from_row(cls, row: DbRow) -> UploadSessionRow:
        return cls(
            upload_id=str(row["upload_id"]),
            app_id=str(row["app_id"]),
            service_id=str(row["service_id"]),
            name=str(row["name"]),
            filename=str(row["filename"]),
            content_type=str(row["content_type"]),
            purpose=str(row["purpose"]),
            size=int(row["size"] or 0),
            actor_user_id=int(row["actor_user_id"] or 0),
            next_index=int(row["next_index"] or 0),
            received=int(row["received"] or 0),
            created_at=int(row["created_at"] or 0),
            expires_at=int(row["expires_at"] or 0),
        )


class UploadSessionRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def _time_expr(self, now: int | None) -> tuple[str, tuple[Any, ...]]:
        if now is None:
            return unix_now_sql(self._db.dialect), ()
        return "?", (int(now),)

    def _lock_upload(self, conn: Any, upload_id: str) -> None:
        if self._db.dialect == "postgresql":
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(?::text))",
                (f"upload:{upload_id}",),
            )

    def create(
        self,
        *,
        upload_id: str,
        app_id: str,
        service_id: str,
        name: str,
        filename: str,
        content_type: str,
        purpose: str,
        size: int,
        actor_user_id: int,
        ttl_seconds: int = UPLOAD_SESSION_TTL_SECONDS,
    ) -> UploadSessionRow:
        now_expr = unix_now_sql(self._db.dialect)
        ttl = max(1, int(ttl_seconds))
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO light_app_upload_sessions("
                "upload_id, app_id, service_id, name, filename, content_type, purpose, "
                "size, actor_user_id, next_index, received, created_at, expires_at"
                f") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, {now_expr}, {now_expr} + ?)",
                (
                    upload_id,
                    app_id,
                    service_id,
                    name,
                    filename,
                    content_type,
                    purpose,
                    int(size),
                    int(actor_user_id),
                    ttl,
                ),
            )
            row = conn.execute(
                "SELECT * FROM light_app_upload_sessions WHERE upload_id = ?",
                (upload_id,),
            ).fetchone()
        if row is None:
            raise RuntimeError("upload session insert failed")
        return UploadSessionRow.from_row(row)

    def get(self, upload_id: str) -> UploadSessionRow | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM light_app_upload_sessions WHERE upload_id = ?",
                (upload_id,),
            ).fetchone()
        return UploadSessionRow.from_row(row) if row is not None else None

    def append_chunk(
        self,
        upload_id: str,
        *,
        index: int,
        data: bytes,
        max_bytes: int,
    ) -> UploadSessionRow:
        payload = bytes(data)
        with self._db.transaction() as conn:
            self._lock_upload(conn, upload_id)
            row = conn.execute(
                "SELECT * FROM light_app_upload_sessions WHERE upload_id = ?",
                (upload_id,),
            ).fetchone()
            if row is None:
                raise OctopError(ErrorCode.APP_NOT_FOUND, "upload session not found")
            session = UploadSessionRow.from_row(row)
            if index != session.next_index:
                raise OctopError(
                    ErrorCode.APP_CONFLICT,
                    f"expected chunk {session.next_index}, got {index}",
                )
            if session.received + len(payload) > min(session.size, max_bytes):
                raise OctopError(
                    ErrorCode.APP_SOURCE_INVALID,
                    "upload exceeds the declared size",
                )
            conn.execute(
                "INSERT INTO light_app_upload_chunks(upload_id, chunk_index, data) "
                "VALUES (?, ?, ?)",
                (upload_id, int(index), payload),
            )
            cursor = conn.execute(
                "UPDATE light_app_upload_sessions SET next_index = ?, received = ? "
                "WHERE upload_id = ? AND next_index = ?",
                (session.next_index + 1, session.received + len(payload), upload_id, index),
            )
            if int(cursor.rowcount or 0) == 0:
                raise OctopError(ErrorCode.APP_CONFLICT, "upload session changed concurrently")
            updated = conn.execute(
                "SELECT * FROM light_app_upload_sessions WHERE upload_id = ?",
                (upload_id,),
            ).fetchone()
        if updated is None:
            raise OctopError(ErrorCode.APP_NOT_FOUND, "upload session not found")
        return UploadSessionRow.from_row(updated)

    def finish(self, upload_id: str) -> UploadSessionRow:
        with self._db.transaction() as conn:
            self._lock_upload(conn, upload_id)
            row = conn.execute(
                "SELECT * FROM light_app_upload_sessions WHERE upload_id = ?",
                (upload_id,),
            ).fetchone()
            if row is None:
                raise OctopError(ErrorCode.APP_NOT_FOUND, "upload session not found")
            session = UploadSessionRow.from_row(row)
            if session.received != session.size:
                raise OctopError(
                    ErrorCode.APP_SOURCE_INVALID,
                    f"upload incomplete: {session.received}/{session.size} bytes",
                )
            return session

    def chunk(self, upload_id: str, index: int) -> bytes | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT data FROM light_app_upload_chunks WHERE upload_id = ? AND chunk_index = ?",
                (upload_id, int(index)),
            ).fetchone()
        if row is None:
            return None
        raw = row["data"] if hasattr(row, "keys") else row[0]
        if raw is None:
            return b""
        return bytes(raw)

    def delete(self, upload_id: str) -> bool:
        with self._db.transaction() as conn:
            conn.execute(
                "DELETE FROM light_app_upload_chunks WHERE upload_id = ?",
                (upload_id,),
            )
            cursor = conn.execute(
                "DELETE FROM light_app_upload_sessions WHERE upload_id = ?",
                (upload_id,),
            )
        return int(cursor.rowcount or 0) > 0

    def cleanup_stale(self, *, now: int | None = None) -> int:
        now_expr, now_params = self._time_expr(now)
        with self._db.transaction() as conn:
            conn.execute(
                "DELETE FROM light_app_upload_chunks WHERE upload_id IN ("
                f"SELECT upload_id FROM light_app_upload_sessions WHERE expires_at <= {now_expr}"
                ")",
                now_params,
            )
            cursor = conn.execute(
                f"DELETE FROM light_app_upload_sessions WHERE expires_at <= {now_expr}",
                now_params,
            )
        return int(cursor.rowcount or 0)


__all__ = ["UPLOAD_SESSION_TTL_SECONDS", "UploadSessionRepo", "UploadSessionRow"]
