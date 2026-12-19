"""Encrypted connector CLI login-state snapshots (migration 064).

One row per ``(kind, cli_config_key)``. ``blob`` holds a Fernet-encrypted
archive of the per-instance CLI state files; ``revision`` provides optimistic
compare-and-swap so replicas converge without holding long-lived locks.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts


@dataclass(frozen=True)
class ConnectorCliStateRow:
    kind: str
    state_key: str
    blob: bytes
    digest: str
    revision: int
    size_bytes: int
    owner_user_id: int | None
    updated_by_instance: str | None
    updated_at: int

    @classmethod
    def from_row(cls, row: Any) -> ConnectorCliStateRow:
        owner = row["owner_user_id"]
        return cls(
            kind=str(row["kind"]),
            state_key=str(row["state_key"]),
            blob=bytes(row["blob"]),
            digest=str(row["digest"]),
            revision=int(row["revision"]),
            size_bytes=int(row["size_bytes"]),
            owner_user_id=int(owner) if owner not in (None, "") else None,
            updated_by_instance=row["updated_by_instance"] or None,
            updated_at=int(row["updated_at"]),
        )


class ConnectorCliStateRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def get(self, kind: str, state_key: str) -> ConnectorCliStateRow | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM connector_cli_state WHERE kind = ? AND state_key = ?",
                (kind, state_key),
            ).fetchone()
        return ConnectorCliStateRow.from_row(row) if row is not None else None

    def insert(
        self,
        *,
        kind: str,
        state_key: str,
        blob: bytes,
        digest: str,
        size_bytes: int,
        owner_user_id: int | None,
        updated_by_instance: str | None,
    ) -> bool:
        ts = now_ts()
        with self._db.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO connector_cli_state("
                "kind, state_key, blob, digest, revision, size_bytes, "
                "owner_user_id, updated_by_instance, updated_at"
                ") VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?) "
                "ON CONFLICT(kind, state_key) DO NOTHING",
                (
                    kind,
                    state_key,
                    blob,
                    digest,
                    int(size_bytes),
                    owner_user_id,
                    updated_by_instance,
                    ts,
                ),
            )
        return int(cur.rowcount or 0) > 0

    def update(
        self,
        *,
        kind: str,
        state_key: str,
        blob: bytes,
        digest: str,
        size_bytes: int,
        expected_revision: int,
        owner_user_id: int | None,
        updated_by_instance: str | None,
    ) -> bool:
        ts = now_ts()
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE connector_cli_state SET "
                "blob = ?, digest = ?, revision = revision + 1, size_bytes = ?, "
                "owner_user_id = COALESCE(?, owner_user_id), "
                "updated_by_instance = ?, updated_at = ? "
                "WHERE kind = ? AND state_key = ? AND revision = ?",
                (
                    blob,
                    digest,
                    int(size_bytes),
                    owner_user_id,
                    updated_by_instance,
                    ts,
                    kind,
                    state_key,
                    int(expected_revision),
                ),
            )
        return int(cur.rowcount or 0) > 0

    def delete(self, kind: str, state_key: str) -> bool:
        with self._db.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM connector_cli_state WHERE kind = ? AND state_key = ?",
                (kind, state_key),
            )
        return int(cur.rowcount or 0) > 0
