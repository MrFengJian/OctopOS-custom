"""Database-backed chunked upload sessions for extension assets.

The page uploads 4 MB chunks through the bridge; the host stores them in the
control-plane database and streams the completed file to the extension. This
avoids a single 50 MB ``postMessage`` and keeps the Octop → extension leg
streaming.

Sessions and chunks live in ``light_app_upload_sessions`` /
``light_app_upload_chunks``, so any replica can append or finish a session.
PostgreSQL serializes appends per upload with an advisory transaction lock;
SQLite relies on ``BEGIN IMMEDIATE``.
"""

from __future__ import annotations

from dataclasses import dataclass

from octop.infra.db.repos.upload_sessions import (
    UPLOAD_SESSION_TTL_SECONDS,
    UploadSessionRepo,
    UploadSessionRow,
)
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.utils.ulid import new_short_id

UPLOAD_CHUNK_BYTES = 4 * 1024 * 1024


def _validate_upload_id(upload_id: str) -> str:
    if not upload_id.startswith("upl_") or "/" in upload_id or "\\" in upload_id:
        raise OctopError(ErrorCode.APP_SOURCE_INVALID, "invalid upload session id")
    return upload_id


@dataclass(frozen=True)
class UploadSession:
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
    def from_row(cls, row: UploadSessionRow) -> UploadSession:
        return cls(
            upload_id=row.upload_id,
            app_id=row.app_id,
            service_id=row.service_id,
            name=row.name,
            filename=row.filename,
            content_type=row.content_type,
            purpose=row.purpose,
            size=row.size,
            actor_user_id=row.actor_user_id,
            next_index=row.next_index,
            received=row.received,
            created_at=row.created_at,
            expires_at=row.expires_at,
        )


def start_session(
    repo: UploadSessionRepo,
    *,
    app_id: str,
    service_id: str,
    name: str,
    filename: str,
    content_type: str,
    purpose: str,
    size: int,
    actor_user_id: int,
    max_bytes: int,
) -> UploadSession:
    if size <= 0 or size > max_bytes:
        raise OctopError(ErrorCode.APP_SOURCE_INVALID, "invalid upload size")
    cleanup_stale(repo)
    upload_id = f"upl_{new_short_id(20)}"
    row = repo.create(
        upload_id=upload_id,
        app_id=app_id,
        service_id=service_id,
        name=name,
        filename=filename,
        content_type=content_type,
        purpose=purpose,
        size=size,
        actor_user_id=actor_user_id,
        ttl_seconds=UPLOAD_SESSION_TTL_SECONDS,
    )
    return UploadSession.from_row(row)


def get_session(repo: UploadSessionRepo, upload_id: str) -> UploadSession:
    _validate_upload_id(upload_id)
    row = repo.get(upload_id)
    if row is None:
        raise OctopError(ErrorCode.APP_NOT_FOUND, "upload session not found")
    return UploadSession.from_row(row)


def append_chunk(
    repo: UploadSessionRepo,
    upload_id: str,
    *,
    index: int,
    data: bytes,
    max_bytes: int,
) -> UploadSession:
    _validate_upload_id(upload_id)
    if len(data) > UPLOAD_CHUNK_BYTES:
        raise OctopError(ErrorCode.APP_SOURCE_INVALID, "upload chunk is too large")
    row = repo.append_chunk(upload_id, index=index, data=data, max_bytes=max_bytes)
    return UploadSession.from_row(row)


def finish_session(repo: UploadSessionRepo, upload_id: str) -> UploadSession:
    _validate_upload_id(upload_id)
    row = repo.finish(upload_id)
    return UploadSession.from_row(row)


def read_chunk(repo: UploadSessionRepo, upload_id: str, index: int) -> bytes | None:
    _validate_upload_id(upload_id)
    return repo.chunk(upload_id, index)


def discard_session(repo: UploadSessionRepo, upload_id: str) -> None:
    _validate_upload_id(upload_id)
    repo.delete(upload_id)


def cleanup_stale(repo: UploadSessionRepo, *, now: int | None = None) -> None:
    repo.cleanup_stale(now=now)


__all__ = [
    "UPLOAD_CHUNK_BYTES",
    "UPLOAD_SESSION_TTL_SECONDS",
    "UploadSession",
    "append_chunk",
    "cleanup_stale",
    "discard_session",
    "finish_session",
    "get_session",
    "read_chunk",
    "start_session",
]
