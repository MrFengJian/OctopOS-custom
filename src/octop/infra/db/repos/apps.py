"""Light app metadata and sharing ACL — SQL only.

App content files live in the owning agent's workspace and are handled by
``octop.infra.apps``; this repo owns the control-plane index so lists, sharing
and permission checks do not need to touch every agent workspace.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from octop.infra.app_data_limits import MAX_CSV_BYTES, MAX_ROWS
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import (
    DbRow,
    lock_light_app,
    map_rows,
    now_ts,
    partial_updates,
)
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.utils.ulid import new_short_id

PERMISSION_VIEW = "view"
PERMISSION_EDIT_DATA = "edit_data"
PERMISSION_EDIT_STRUCTURE = "edit_structure"
PERMISSION_RANK = {
    PERMISSION_VIEW: 1,
    PERMISSION_EDIT_DATA: 2,
    PERMISSION_EDIT_STRUCTURE: 3,
}


@dataclass(frozen=True)
class LightAppRow:
    app_id: str
    pk: int
    agent_id: str
    owner_user_id: int
    name: str
    description: str
    row_count: int
    html_bytes: int
    data_bytes: int
    storage_version: int
    capabilities_json: str
    previous_html: str
    previous_html_at: int | None
    setup_plan_id: str | None
    created_at: int
    updated_at: int

    @classmethod
    def from_row(cls, r: DbRow) -> LightAppRow:
        return cls(
            app_id=str(r["app_id"]),
            pk=int(r["id"]),
            agent_id=str(r["agent_id"]),
            owner_user_id=int(r["owner_user_id"]),
            name=str(r["name"]),
            description=str(r["description"] or ""),
            row_count=int(r["row_count"]),
            html_bytes=int(r["html_bytes"] or 0),
            data_bytes=int(r["data_bytes"] or 0),
            storage_version=int(r["storage_version"] or 1),
            capabilities_json=str(r["capabilities_json"] or ""),
            previous_html=str(r["previous_html"] or ""),
            previous_html_at=(
                int(r["previous_html_at"]) if r["previous_html_at"] is not None else None
            ),
            setup_plan_id=(str(r["setup_plan_id"]) if r["setup_plan_id"] is not None else None),
            created_at=int(r["created_at"]),
            updated_at=int(r["updated_at"]),
        )


@dataclass(frozen=True)
class LightAppCollaboratorRow:
    app_id: str
    user_id: int
    permission: str
    created_at: int
    updated_at: int
    status: str = "active"
    joined_via: str = "share"
    invited_by: int | None = None

    @classmethod
    def from_row(cls, r: DbRow) -> LightAppCollaboratorRow:
        keys = set(r.keys())
        invited = r["invited_by"] if "invited_by" in keys else None
        return cls(
            app_id=str(r["app_id"]),
            user_id=int(r["user_id"]),
            permission=str(r["permission"]),
            created_at=int(r["created_at"]),
            updated_at=int(r["updated_at"]),
            status=str(r["status"]) if "status" in keys else "active",
            joined_via=str(r["joined_via"]) if "joined_via" in keys else "share",
            invited_by=int(invited) if invited is not None else None,
        )


@dataclass(frozen=True)
class LightAppTableRow:
    """One table of an app: the registry entry the dashboard lists."""

    app_id: str
    table_key: str
    label: str
    row_count: int
    data_bytes: int
    schema_json: str
    schema_version: int
    data_version: int
    public_visible: bool
    row_scope: str
    rules_json: str
    created_at: int
    updated_at: int
    member_visible: bool = False

    @classmethod
    def from_row(cls, r: DbRow) -> LightAppTableRow:
        keys = set(r.keys())
        return cls(
            app_id=str(r["app_id"]),
            table_key=str(r["table_key"]),
            label=str(r["label"] or ""),
            row_count=int(r["row_count"] or 0),
            data_bytes=int(r["data_bytes"] or 0),
            schema_json=str(r["schema_json"] or ""),
            schema_version=int(r["schema_version"] or 1),
            data_version=int(r["data_version"] or 0),
            public_visible=bool(int(r["public_visible"] or 0)),
            row_scope=str(r["row_scope"] or "app"),
            rules_json=str(r["rules_json"] or "{}"),
            created_at=int(r["created_at"]),
            updated_at=int(r["updated_at"]),
            member_visible=bool(int(r["member_visible"] or 0))
            if "member_visible" in keys
            else False,
        )


@dataclass(frozen=True)
class LightAppPublicationRow:
    """One read-only public link for an app; the token is only stored hashed."""

    app_id: str
    token_hash: str
    created_by: int
    created_at: int
    revoked_at: int | None
    expires_at: int | None
    html_snapshot: str
    tables_snapshot_json: str
    snapshot_digest: str
    snapshot_at: int | None

    @classmethod
    def from_row(cls, r: DbRow) -> LightAppPublicationRow:
        return cls(
            app_id=str(r["app_id"]),
            token_hash=str(r["token_hash"]),
            created_by=int(r["created_by"]),
            created_at=int(r["created_at"]),
            revoked_at=int(r["revoked_at"]) if r["revoked_at"] is not None else None,
            expires_at=int(r["expires_at"]) if r["expires_at"] is not None else None,
            html_snapshot=str(r["html_snapshot"] or ""),
            tables_snapshot_json=str(r["tables_snapshot_json"] or ""),
            snapshot_digest=str(r["snapshot_digest"] or ""),
            snapshot_at=int(r["snapshot_at"]) if r["snapshot_at"] is not None else None,
        )


@dataclass(frozen=True)
class LightAppDataRow:
    """One data row of an app table (v2 storage)."""

    row_id: str
    app_id: str
    table_key: str
    values: dict[str, str]
    version: int
    source: str
    created_by: int | None
    created_at: int
    updated_at: int
    row_owner_user_id: int | None = None

    @classmethod
    def from_row(cls, r: DbRow) -> LightAppDataRow:
        raw = r["values_json"]
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            parsed = {}
        values = {str(k): str(v) for k, v in parsed.items()} if isinstance(parsed, dict) else {}
        keys = set(r.keys())
        owner = r["row_owner_user_id"] if "row_owner_user_id" in keys else None
        return cls(
            row_id=str(r["row_id"]),
            app_id=str(r["app_id"]),
            table_key=str(r["table_key"]),
            values=values,
            version=int(r["version"] or 1),
            source=str(r["source"] or "manual"),
            created_by=int(r["created_by"]) if r["created_by"] is not None else None,
            created_at=int(r["created_at"]),
            updated_at=int(r["updated_at"]),
            row_owner_user_id=int(owner) if owner is not None else None,
        )


@dataclass(frozen=True)
class LightAppRowHistoryRow:
    """One append-only row change record."""

    history_id: int
    app_id: str
    table_key: str
    row_id: str
    version: int
    action: str
    actor: str
    source: str
    before: dict[str, str] | None
    after: dict[str, str] | None
    changed_at: int

    @classmethod
    def from_row(cls, r: DbRow) -> LightAppRowHistoryRow:
        return cls(
            history_id=int(r["id"]),
            app_id=str(r["app_id"]),
            table_key=str(r["table_key"]),
            row_id=str(r["row_id"]),
            version=int(r["version"] or 1),
            action=str(r["action"]),
            actor=str(r["actor"]),
            source=str(r["source"] or ""),
            before=_history_values(r["before_json"]),
            after=_history_values(r["after_json"]),
            changed_at=int(r["changed_at"]),
        )


def _history_values(raw: Any) -> dict[str, str] | None:
    if raw is None:
        return None
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    return {str(key): str(value) for key, value in parsed.items()}


ASSISTANT_HISTORY_KEEP = 200
"""Assistant messages kept per (app, user); older rows are trimmed on insert."""

ASSISTANT_ROLE_USER = "user"
ASSISTANT_ROLE_ASSISTANT = "assistant"


@dataclass(frozen=True)
class LightAppAssistantMessageRow:
    """One turn of an app assistant conversation."""

    role: str
    content: str
    created_at: int

    @classmethod
    def from_row(cls, r: DbRow) -> LightAppAssistantMessageRow:
        return cls(
            role=str(r["role"]),
            content=str(r["content"]),
            created_at=int(r["created_at"]),
        )


@dataclass(frozen=True)
class LightAppSourceRow:
    """One data-source binding of an app table."""

    source_id: str
    app_id: str
    table_key: str
    kind: str
    mode: str
    schedule_seconds: int
    params_json: str
    mapping_json: str
    next_run_at: int | None
    fail_count: int
    last_run_at: int | None
    last_status: str | None
    last_error: str | None
    last_row_count: int | None
    created_by: int
    created_at: int
    updated_at: int

    @classmethod
    def from_row(cls, r: DbRow) -> LightAppSourceRow:
        return cls(
            source_id=str(r["source_id"]),
            app_id=str(r["app_id"]),
            table_key=str(r["table_key"]),
            kind=str(r["kind"]),
            mode=str(r["mode"]),
            schedule_seconds=int(r["schedule_seconds"]),
            params_json=str(r["params_json"] or "{}"),
            mapping_json=str(r["mapping_json"] or "{}"),
            next_run_at=(int(r["next_run_at"]) if r["next_run_at"] is not None else None),
            fail_count=int(r["fail_count"] or 0),
            last_run_at=(int(r["last_run_at"]) if r["last_run_at"] is not None else None),
            last_status=(str(r["last_status"]) if r["last_status"] is not None else None),
            last_error=str(r["last_error"]) if r["last_error"] is not None else None,
            last_row_count=(int(r["last_row_count"]) if r["last_row_count"] is not None else None),
            created_by=int(r["created_by"]),
            created_at=int(r["created_at"]),
            updated_at=int(r["updated_at"]),
        )


class LightAppRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    @property
    def db(self) -> DatabasePool:
        return self._db

    def allocate_id(self) -> str:
        for _ in range(16):
            app_id = f"app_{new_short_id(10)}"
            if self.get(app_id) is None:
                return app_id
        raise RuntimeError("failed to allocate unique app id")

    def create(
        self,
        *,
        agent_id: str,
        owner_user_id: int,
        name: str,
        description: str = "",
        app_id: str | None = None,
        storage_version: int = 1,
        capabilities_json: str = "",
        setup_plan_id: str | None = None,
    ) -> LightAppRow:
        if setup_plan_id:
            existing = self.get_by_setup_plan_id(setup_plan_id)
            if existing is not None:
                return existing
        app_id = app_id or self.allocate_id()
        ts = now_ts()
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO light_apps("
                "app_id, agent_id, owner_user_id, name, description, row_count, "
                "storage_version, capabilities_json, setup_plan_id, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)",
                (
                    app_id,
                    agent_id,
                    owner_user_id,
                    name,
                    description,
                    storage_version,
                    capabilities_json,
                    setup_plan_id,
                    ts,
                    ts,
                ),
            )
        row = self.get(app_id)
        if row is None:
            raise RuntimeError(f"light app insert failed: {app_id}")
        return row

    def get(self, app_id: str) -> LightAppRow | None:
        with self._db.connect() as conn:
            r = conn.execute(
                "SELECT * FROM light_apps WHERE app_id = ?",
                (app_id,),
            ).fetchone()
        return LightAppRow.from_row(r) if r else None

    def get_by_setup_plan_id(self, setup_plan_id: str) -> LightAppRow | None:
        with self._db.connect() as conn:
            r = conn.execute(
                "SELECT * FROM light_apps WHERE setup_plan_id = ?",
                (setup_plan_id,),
            ).fetchone()
        return LightAppRow.from_row(r) if r else None

    def list_owned(self, owner_user_id: int) -> list[LightAppRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM light_apps WHERE owner_user_id = ? ORDER BY updated_at DESC",
                (owner_user_id,),
            ).fetchall()
        return map_rows(rows, LightAppRow)

    def list_shared(self, user_id: int) -> list[LightAppRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT a.* FROM light_apps a "
                "JOIN light_app_collaborators c ON c.app_id = a.app_id "
                "WHERE c.user_id = ? AND c.status = 'active' AND a.owner_user_id <> ? "
                "ORDER BY a.updated_at DESC",
                (user_id, user_id),
            ).fetchall()
        return map_rows(rows, LightAppRow)

    def list_all(self) -> list[LightAppRow]:
        with self._db.connect() as conn:
            rows = conn.execute("SELECT * FROM light_apps ORDER BY updated_at DESC").fetchall()
        return map_rows(rows, LightAppRow)

    def list_for_agent(self, agent_id: str, owner_user_id: int) -> list[LightAppRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM light_apps WHERE agent_id = ? AND owner_user_id = ? "
                "ORDER BY updated_at DESC",
                (agent_id, owner_user_id),
            ).fetchall()
        return map_rows(rows, LightAppRow)

    def list_by_agent(self, agent_id: str) -> list[LightAppRow]:
        """Every app hosted in an agent's workspace, whoever created it."""
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM light_apps WHERE agent_id = ? ORDER BY updated_at DESC",
                (agent_id,),
            ).fetchall()
        return map_rows(rows, LightAppRow)

    def set_agent_id(self, app_id: str, agent_id: str) -> None:
        """Move an app to another agent's workspace."""
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE light_apps SET agent_id = ?, updated_at = ? WHERE app_id = ?",
                (agent_id, now_ts(), app_id),
            )

    # ----- data rows (v2 storage) -----

    @staticmethod
    def _check_table_limits_conn(
        conn: Any,
        app_id: str,
        table_key: str,
        *,
        add_rows: int = 0,
        add_bytes: int = 0,
    ) -> None:
        """Reject a write that would push the table past MAX_ROWS / MAX_CSV_BYTES."""
        current = conn.execute(
            "SELECT row_count, data_bytes FROM light_app_tables WHERE app_id = ? AND table_key = ?",
            (app_id, table_key),
        ).fetchone()
        if current is None:
            return
        if int(current["row_count"] or 0) + add_rows > MAX_ROWS:
            raise OctopError(
                ErrorCode.APP_LIMIT_EXCEEDED,
                f"table has reached the {MAX_ROWS}-row limit",
                details={"limit": MAX_ROWS},
            )
        if int(current["data_bytes"] or 0) + add_bytes > MAX_CSV_BYTES:
            raise OctopError(
                ErrorCode.APP_LIMIT_EXCEEDED,
                f"table data would exceed {MAX_CSV_BYTES // (1024 * 1024)} MB",
                details={"limit": MAX_CSV_BYTES},
            )

    @staticmethod
    def _check_absolute_limits(row_count: int, data_bytes: int) -> None:
        if row_count > MAX_ROWS:
            raise OctopError(
                ErrorCode.APP_LIMIT_EXCEEDED,
                f"table has reached the {MAX_ROWS}-row limit",
                details={"limit": MAX_ROWS},
            )
        if data_bytes > MAX_CSV_BYTES:
            raise OctopError(
                ErrorCode.APP_LIMIT_EXCEEDED,
                f"table data would exceed {MAX_CSV_BYTES // (1024 * 1024)} MB",
                details={"limit": MAX_CSV_BYTES},
            )

    def append_data_row(
        self,
        app_id: str,
        table_key: str,
        values: dict[str, str],
        *,
        source: str = "manual",
        source_id: str | None = None,
        source_key: str | None = None,
        client_request_id: str | None = None,
        created_by: int | None = None,
        row_owner_user_id: int | None = None,
        row_id: str | None = None,
        on_write: Callable[[Any, str, dict[str, str]], None] | None = None,
    ) -> tuple[int, LightAppDataRow]:
        """Insert one row, or return the existing row for an idempotent retry."""
        ts = now_ts()
        payload = json.dumps(values, ensure_ascii=False)
        payload_bytes = len(payload.encode("utf-8"))
        rid = row_id or f"row_{new_short_id(12)}"
        owner = row_owner_user_id if row_owner_user_id is not None else created_by
        with self._db.transaction() as conn:
            lock_light_app(conn, self._db.dialect, app_id)

            def written(row: LightAppDataRow) -> LightAppDataRow:
                if on_write is not None:
                    on_write(conn, row.row_id, row.values)
                return row

            if client_request_id is not None:
                existing = conn.execute(
                    "SELECT * FROM light_app_rows WHERE app_id = ? AND client_request_id = ?",
                    (app_id, client_request_id),
                ).fetchone()
                if existing is not None:
                    row = written(LightAppDataRow.from_row(existing))
                    return self._row_index(conn, app_id, table_key, int(existing["id"])), row
            if source_id is not None and source_key is not None:
                existing = conn.execute(
                    "SELECT * FROM light_app_rows WHERE app_id = ? AND table_key = ? "
                    "AND source_id = ? AND source_key = ?",
                    (app_id, table_key, source_id, source_key),
                ).fetchone()
                if existing is not None:
                    idx, updated_row = self._update_source_key_row_conn(
                        conn, app_id, table_key, existing, payload, ts
                    )
                    return idx, written(updated_row)
            index = self._row_index(conn, app_id, table_key, None)
            self._check_table_limits_conn(
                conn, app_id, table_key, add_rows=1, add_bytes=payload_bytes
            )
            cursor = conn.execute(
                "INSERT INTO light_app_rows("
                "row_id, app_id, table_key, values_json, version, source, source_id, "
                "source_key, client_request_id, created_by, row_owner_user_id, "
                "created_at, updated_at"
                ") VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT DO NOTHING",
                (
                    rid,
                    app_id,
                    table_key,
                    payload,
                    source,
                    source_id,
                    source_key,
                    client_request_id,
                    created_by,
                    owner,
                    ts,
                    ts,
                ),
            )
            if not int(cursor.rowcount or 0):
                # Bare DO NOTHING also swallows the global UNIQUE(row_id): only an
                # idempotency-key match is a retry; anything else must fail loudly.
                if client_request_id is not None:
                    existing = conn.execute(
                        "SELECT * FROM light_app_rows WHERE app_id = ? AND client_request_id = ?",
                        (app_id, client_request_id),
                    ).fetchone()
                    if existing is not None:
                        row = written(LightAppDataRow.from_row(existing))
                        return self._row_index(conn, app_id, table_key, int(existing["id"])), row
                if source_id is not None and source_key is not None:
                    existing = conn.execute(
                        "SELECT * FROM light_app_rows WHERE app_id = ? AND table_key = ? "
                        "AND source_id = ? AND source_key = ?",
                        (app_id, table_key, source_id, source_key),
                    ).fetchone()
                    if existing is not None:
                        idx, updated_row = self._update_source_key_row_conn(
                            conn, app_id, table_key, existing, payload, ts
                        )
                        return idx, written(updated_row)
                raise RuntimeError(
                    f"light app row insert conflicted without an idempotency match: {rid}"
                )
            self._adjust_table_stats(
                conn,
                app_id,
                table_key,
                row_delta=1,
                bytes_delta=payload_bytes,
            )
            stored = conn.execute(
                "SELECT * FROM light_app_rows WHERE app_id = ? AND row_id = ?",
                (app_id, rid),
            ).fetchone()
            if stored is None:
                raise RuntimeError(f"light app row insert failed: {rid}")
            return index, written(LightAppDataRow.from_row(stored))

    def _update_source_key_row_conn(
        self,
        conn: Any,
        app_id: str,
        table_key: str,
        existing: DbRow,
        payload: str,
        ts: int,
    ) -> tuple[int, LightAppDataRow]:
        old_bytes = len(str(existing["values_json"]).encode("utf-8"))
        new_bytes = len(payload.encode("utf-8"))
        self._check_table_limits_conn(
            conn, app_id, table_key, add_rows=0, add_bytes=new_bytes - old_bytes
        )
        conn.execute(
            "UPDATE light_app_rows SET values_json = ?, version = version + 1, "
            "updated_at = ? WHERE id = ?",
            (payload, ts, int(existing["id"])),
        )
        self._adjust_table_stats(
            conn,
            app_id,
            table_key,
            row_delta=0,
            bytes_delta=new_bytes - old_bytes,
        )
        updated = conn.execute(
            "SELECT * FROM light_app_rows WHERE id = ?",
            (int(existing["id"]),),
        ).fetchone()
        index = self._row_index(conn, app_id, table_key, int(existing["id"]))
        return index, LightAppDataRow.from_row(updated)

    def append_data_rows(
        self,
        app_id: str,
        table_key: str,
        rows: list[dict[str, str]],
        *,
        source: str = "manual",
        created_by: int | None = None,
        row_owner_user_id: int | None = None,
        row_ids: Sequence[str] | None = None,
    ) -> int:
        """Bulk-insert rows and update the table stats once.

        ``row_ids`` preserves ids from a backup/restore; omit it for new rows.
        """
        if not rows:
            return 0
        if row_ids is not None and len(row_ids) != len(rows):
            raise ValueError("row_ids must be parallel to rows")
        ts = now_ts()
        owner = row_owner_user_id if row_owner_user_id is not None else created_by
        payloads = [json.dumps(values, ensure_ascii=False) for values in rows]
        total_bytes = sum(len(payload.encode("utf-8")) for payload in payloads)
        with self._db.transaction() as conn:
            lock_light_app(conn, self._db.dialect, app_id)
            self._check_table_limits_conn(
                conn, app_id, table_key, add_rows=len(rows), add_bytes=total_bytes
            )
            for index, payload in enumerate(payloads):
                conn.execute(
                    "INSERT INTO light_app_rows("
                    "row_id, app_id, table_key, values_json, version, source, "
                    "created_by, row_owner_user_id, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?)",
                    (
                        row_ids[index] if row_ids is not None else f"row_{new_short_id(12)}",
                        app_id,
                        table_key,
                        payload,
                        source,
                        created_by,
                        owner,
                        ts,
                        ts,
                    ),
                )
            self._adjust_table_stats(
                conn,
                app_id,
                table_key,
                row_delta=len(rows),
                bytes_delta=total_bytes,
            )
        return len(rows)

    def import_rows(
        self,
        app_id: str,
        table_key: str,
        rows: list[dict[str, str]],
        *,
        mode: str = "append",
        upsert_key: Sequence[str] | None = None,
        client_request_id_prefix: str | None = None,
        source: str = "import",
        created_by: int | None = None,
        row_owner_user_id: int | None = None,
        history_actor: str | None = None,
        history_source: str = "",
        on_before_update: Callable[[LightAppDataRow, dict[str, str]], None] | None = None,
    ) -> tuple[int, int, int]:
        """Write one validated import batch atomically under the per-app lock.

        Returns ``(imported, updated, duplicate)``. Limits are checked in the
        transaction, so exceeding a limit rolls the whole batch back.
        """
        ts = now_ts()
        owner = row_owner_user_id if row_owner_user_id is not None else created_by
        with self._db.transaction() as conn:
            lock_light_app(conn, self._db.dialect, app_id)
            if mode == "replace":
                self._replace_data_rows_conn(
                    conn,
                    app_id,
                    table_key,
                    rows,
                    source=source,
                    created_by=created_by,
                    row_owner_user_id=row_owner_user_id,
                    history_actor=history_actor,
                    ts=ts,
                )
                return len(rows), 0, 0

            imported = updated = duplicate = 0

            def insert_row(
                item: dict[str, str],
                *,
                row_source: str,
                source_key: str | None = None,
                client_request_id: str | None = None,
            ) -> None:
                nonlocal imported
                payload = json.dumps(item, ensure_ascii=False)
                payload_bytes = len(payload.encode("utf-8"))
                self._check_table_limits_conn(
                    conn, app_id, table_key, add_rows=1, add_bytes=payload_bytes
                )
                conn.execute(
                    "INSERT INTO light_app_rows("
                    "row_id, app_id, table_key, values_json, version, source, source_id, "
                    "source_key, client_request_id, created_by, row_owner_user_id, "
                    "created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        f"row_{new_short_id(12)}",
                        app_id,
                        table_key,
                        payload,
                        row_source,
                        row_source if source_key is not None else None,
                        source_key,
                        client_request_id,
                        created_by,
                        owner,
                        ts,
                        ts,
                    ),
                )
                self._adjust_table_stats(
                    conn, app_id, table_key, row_delta=1, bytes_delta=payload_bytes
                )
                imported += 1

            if upsert_key:
                for index, item in enumerate(rows):
                    key_values = [item.get(name, "") for name in upsert_key]
                    if any(value == "" for value in key_values):
                        client_request_id = (
                            f"{client_request_id_prefix}:{index}"
                            if client_request_id_prefix
                            else None
                        )
                        if client_request_id is not None:
                            seen = conn.execute(
                                "SELECT 1 FROM light_app_rows "
                                "WHERE app_id = ? AND client_request_id = ?",
                                (app_id, client_request_id),
                            ).fetchone()
                            if seen is not None:
                                duplicate += 1
                                continue
                        insert_row(item, row_source=source, client_request_id=client_request_id)
                        continue
                    source_key = "|".join(key_values)
                    existing = conn.execute(
                        "SELECT * FROM light_app_rows WHERE app_id = ? AND table_key = ? "
                        "AND source_id = ? AND source_key = ?",
                        (app_id, table_key, source, source_key),
                    ).fetchone()
                    if existing is None:
                        insert_row(item, row_source=source, source_key=source_key)
                        continue
                    existing_row = LightAppDataRow.from_row(existing)
                    if on_before_update is not None:
                        on_before_update(existing_row, item)
                    payload = json.dumps(item, ensure_ascii=False)
                    old_bytes = len(str(existing["values_json"]).encode("utf-8"))
                    new_bytes = len(payload.encode("utf-8"))
                    self._check_table_limits_conn(
                        conn, app_id, table_key, add_rows=0, add_bytes=new_bytes - old_bytes
                    )
                    cursor = conn.execute(
                        "UPDATE light_app_rows SET values_json = ?, version = version + 1, "
                        "updated_at = ? WHERE app_id = ? AND row_id = ? AND version = ?",
                        (
                            payload,
                            ts,
                            app_id,
                            str(existing["row_id"]),
                            int(existing["version"]),
                        ),
                    )
                    if cursor.rowcount == 0:
                        raise OctopError(
                            ErrorCode.APP_CONFLICT,
                            "row changed since it was read; refresh and retry",
                        )
                    if history_actor is not None:
                        self._insert_row_history_conn(
                            conn,
                            app_id=app_id,
                            table_key=table_key,
                            row_id=str(existing["row_id"]),
                            version=int(existing["version"]) + 1,
                            action="update",
                            actor=history_actor,
                            source=history_source,
                            before_json=str(existing["values_json"]),
                            after_json=payload,
                            changed_at=ts,
                        )
                    self._adjust_table_stats(
                        conn, app_id, table_key, row_delta=0, bytes_delta=new_bytes - old_bytes
                    )
                    updated += 1
                return imported, updated, duplicate

            if client_request_id_prefix:
                for index, item in enumerate(rows):
                    client_request_id = f"{client_request_id_prefix}:{index}"
                    seen = conn.execute(
                        "SELECT 1 FROM light_app_rows WHERE app_id = ? AND client_request_id = ?",
                        (app_id, client_request_id),
                    ).fetchone()
                    if seen is not None:
                        duplicate += 1
                        continue
                    insert_row(item, row_source=source, client_request_id=client_request_id)
                return imported, updated, duplicate

            # Plain append keeps the historical writer default ("manual").
            total_bytes = sum(
                len(json.dumps(item, ensure_ascii=False).encode("utf-8")) for item in rows
            )
            self._check_table_limits_conn(
                conn, app_id, table_key, add_rows=len(rows), add_bytes=total_bytes
            )
            for item in rows:
                conn.execute(
                    "INSERT INTO light_app_rows("
                    "row_id, app_id, table_key, values_json, version, source, "
                    "created_by, row_owner_user_id, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?)",
                    (
                        f"row_{new_short_id(12)}",
                        app_id,
                        table_key,
                        json.dumps(item, ensure_ascii=False),
                        "manual",
                        created_by,
                        owner,
                        ts,
                        ts,
                    ),
                )
            self._adjust_table_stats(
                conn, app_id, table_key, row_delta=len(rows), bytes_delta=total_bytes
            )
            return len(rows), 0, 0

    def list_data_rows(
        self,
        app_id: str,
        table_key: str,
        *,
        limit: int,
        offset: int,
        created_by: int | None = None,
    ) -> tuple[list[LightAppDataRow], int]:
        where = "app_id = ? AND table_key = ?"
        params: list[object] = [app_id, table_key]
        if created_by is not None:
            where += " AND COALESCE(row_owner_user_id, created_by) = ?"
            params.append(created_by)
        with self._db.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM light_app_rows WHERE {where} ORDER BY id LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
            total = conn.execute(
                f"SELECT COUNT(*) AS c FROM light_app_rows WHERE {where}",
                tuple(params),
            ).fetchone()
        return map_rows(rows, LightAppDataRow), int(total["c"]) if total else 0

    def _row_text_expr(self, column: str) -> str:
        """SQL expression for one stored cell (dialect-specific JSON access)."""
        if self._db.dialect == "postgresql":
            return f"(values_json::jsonb ->> '{column}')"
        return f"json_extract(values_json, '$.\"{column}\"')"

    def query_data_rows(
        self,
        app_id: str,
        table_key: str,
        *,
        filters: Mapping[str, str] | None = None,
        sort_column: str | None = None,
        sort_numeric: bool = False,
        descending: bool = False,
        limit: int,
        offset: int,
        created_by: int | None = None,
    ) -> tuple[list[LightAppDataRow], int]:
        """Filter/sort/page rows in SQL instead of loading the whole table."""
        where = "app_id = ? AND table_key = ?"
        params: list[object] = [app_id, table_key]
        if created_by is not None:
            where += " AND COALESCE(row_owner_user_id, created_by) = ?"
            params.append(created_by)
        for column, value in (filters or {}).items():
            expr = self._row_text_expr(column)
            where += f" AND LOWER(COALESCE({expr}, '')) = ?"
            params.append(str(value).strip().lower())

        direction = "DESC" if descending else "ASC"
        order = "id ASC"
        if sort_column:
            expr = self._row_text_expr(sort_column)
            if sort_numeric:
                blank = f"CASE WHEN COALESCE({expr}, '') = '' THEN 1 ELSE 0 END"
                number = f"CAST(REPLACE(COALESCE({expr}, ''), ',', '') AS REAL)"
                order = f"{blank} {direction}, {number} {direction}, id {direction}"
            else:
                order = f"LOWER(COALESCE({expr}, '')) {direction}, id {direction}"

        with self._db.connect() as conn:
            rows = conn.execute(
                f"SELECT *, COUNT(*) OVER() AS __row_total FROM light_app_rows "
                f"WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
                (*params, int(limit), int(offset)),
            ).fetchall()
            if rows:
                total = int(rows[0]["__row_total"])
            else:
                # An offset past the end returns no page; COUNT(*) is the only
                # way to tell the caller how many rows the filter matched.
                count = conn.execute(
                    f"SELECT COUNT(*) AS c FROM light_app_rows WHERE {where}",
                    tuple(params),
                ).fetchone()
                total = int(count["c"]) if count else 0
        return map_rows(rows, LightAppDataRow), total

    def list_all_data_rows(self, app_id: str, table_key: str) -> list[LightAppDataRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM light_app_rows WHERE app_id = ? AND table_key = ? ORDER BY id",
                (app_id, table_key),
            ).fetchall()
        return map_rows(rows, LightAppDataRow)

    def list_data_rows_by_ids(
        self, app_id: str, table_key: str, row_ids: Sequence[str]
    ) -> list[LightAppDataRow]:
        """Resolve reference targets without loading the whole table."""
        ids = [str(item) for item in dict.fromkeys(row_ids) if item]
        if not ids:
            return []
        rows: list[DbRow] = []
        with self._db.connect() as conn:
            for start in range(0, len(ids), 400):
                chunk = ids[start : start + 400]
                placeholders = ", ".join("?" for _ in chunk)
                rows.extend(
                    conn.execute(
                        "SELECT * FROM light_app_rows WHERE app_id = ? AND table_key = ? "
                        f"AND row_id IN ({placeholders}) ORDER BY id",
                        (app_id, table_key, *chunk),
                    ).fetchall()
                )
        return map_rows(rows, LightAppDataRow)

    def find_data_row_by_source(
        self,
        app_id: str,
        table_key: str,
        source_id: str,
        source_key: str,
    ) -> LightAppDataRow | None:
        with self._db.connect() as conn:
            r = conn.execute(
                "SELECT * FROM light_app_rows WHERE app_id = ? AND table_key = ? "
                "AND source_id = ? AND source_key = ?",
                (app_id, table_key, source_id, source_key),
            ).fetchone()
        return LightAppDataRow.from_row(r) if r else None

    def existing_client_request_ids(self, app_id: str, prefix: str) -> set[str]:
        """Ids already written for one idempotent prefix (used before limits)."""
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT client_request_id FROM light_app_rows "
                "WHERE app_id = ? AND client_request_id LIKE ? ESCAPE '\\'",
                (app_id, f"{escaped}:%"),
            ).fetchall()
        needle = f"{prefix}:"
        return {
            str(r["client_request_id"])
            for r in rows
            if r["client_request_id"] and str(r["client_request_id"]).startswith(needle)
        }

    def list_data_rows_by_client_request_prefix(
        self,
        app_id: str,
        prefix: str,
        *,
        limit: int = 50,
    ) -> list[LightAppDataRow]:
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM light_app_rows WHERE app_id = ? "
                "AND client_request_id LIKE ? ESCAPE '\\' ORDER BY id LIMIT ?",
                (app_id, f"{escaped}%", max(1, min(int(limit), 200))),
            ).fetchall()
        return map_rows(rows, LightAppDataRow)

    def find_data_row_by_client_request_id(
        self,
        app_id: str,
        client_request_id: str,
    ) -> LightAppDataRow | None:
        with self._db.connect() as conn:
            r = conn.execute(
                "SELECT * FROM light_app_rows WHERE app_id = ? AND client_request_id = ?",
                (app_id, client_request_id),
            ).fetchone()
        return LightAppDataRow.from_row(r) if r else None

    def get_data_row(self, app_id: str, row_id: str) -> LightAppDataRow | None:
        with self._db.connect() as conn:
            r = conn.execute(
                "SELECT * FROM light_app_rows WHERE app_id = ? AND row_id = ?",
                (app_id, row_id),
            ).fetchone()
        return LightAppDataRow.from_row(r) if r else None

    def update_data_row(
        self,
        app_id: str,
        row_id: str,
        values: dict[str, str],
        *,
        expected_version: int | None = None,
        history_actor: str | None = None,
        history_source: str = "",
        on_write: Callable[[Any, str, dict[str, str]], None] | None = None,
    ) -> LightAppDataRow | None:
        """Update one row with an optional CAS check; None means stale/missing.

        ``history_actor`` is the ``user:<id>``/``_system`` label recorded in
        ``light_app_row_history``; omit it to skip history (migrations and
        other non-user writes). ``on_write(conn, row_id, values)`` runs inside
        the same locked transaction (used for same-transaction inbox triggers).
        """
        ts = now_ts()
        payload = json.dumps(values, ensure_ascii=False)
        with self._db.transaction() as conn:
            lock_light_app(conn, self._db.dialect, app_id)
            existing = conn.execute(
                "SELECT * FROM light_app_rows WHERE app_id = ? AND row_id = ?",
                (app_id, row_id),
            ).fetchone()
            if existing is None:
                return None
            if expected_version is not None and int(existing["version"]) != expected_version:
                return None
            old_bytes = len(str(existing["values_json"]).encode("utf-8"))
            new_bytes = len(payload.encode("utf-8"))
            table_key = str(existing["table_key"])
            self._check_table_limits_conn(
                conn,
                app_id,
                table_key,
                add_rows=0,
                add_bytes=new_bytes - old_bytes,
            )
            cursor = conn.execute(
                "UPDATE light_app_rows SET values_json = ?, version = version + 1, updated_at = ? "
                "WHERE app_id = ? AND row_id = ? AND version = ?",
                (payload, ts, app_id, row_id, int(existing["version"])),
            )
            if cursor.rowcount == 0:
                return None
            self._adjust_table_stats(
                conn,
                app_id,
                table_key,
                row_delta=0,
                bytes_delta=new_bytes - old_bytes,
            )
            updated = conn.execute(
                "SELECT * FROM light_app_rows WHERE app_id = ? AND row_id = ?",
                (app_id, row_id),
            ).fetchone()
            if history_actor is not None:
                self._insert_row_history_conn(
                    conn,
                    app_id=app_id,
                    table_key=str(existing["table_key"]),
                    row_id=row_id,
                    version=int(updated["version"]),
                    action="update",
                    actor=history_actor,
                    source=history_source,
                    before_json=str(existing["values_json"]),
                    after_json=payload,
                    changed_at=ts,
                )
            result = LightAppDataRow.from_row(updated)
            if on_write is not None:
                on_write(conn, result.row_id, result.values)
            return result

    def delete_data_row(
        self,
        app_id: str,
        row_id: str,
        *,
        expected_version: int | None = None,
        history_actor: str | None = None,
        history_source: str = "",
        reference_columns: Sequence[tuple[str, str]] | None = None,
    ) -> bool:
        """Delete one row with an optional CAS check.

        ``reference_columns`` (table_key, column) pairs are checked inside the
        locked transaction so a concurrent writer cannot add a reference
        between the service's pre-check and the delete.
        """
        with self._db.transaction() as conn:
            lock_light_app(conn, self._db.dialect, app_id)
            existing = conn.execute(
                "SELECT * FROM light_app_rows WHERE app_id = ? AND row_id = ?",
                (app_id, row_id),
            ).fetchone()
            if existing is None:
                return False
            if expected_version is not None and int(existing["version"]) != expected_version:
                return False
            for ref_table, ref_column in reference_columns or ():
                expr = self._row_text_expr(ref_column)
                hit = conn.execute(
                    f"SELECT 1 FROM light_app_rows WHERE app_id = ? AND table_key = ? "
                    f"AND TRIM(COALESCE({expr}, '')) = ? AND row_id <> ? LIMIT 1",
                    (app_id, ref_table, row_id, row_id),
                ).fetchone()
                if hit is not None:
                    raise OctopError(
                        ErrorCode.APP_ROW_IN_USE,
                        f"row is referenced by {ref_table}.{ref_column}; "
                        "remove those references first",
                        details={"table": ref_table, "column": ref_column},
                    )
            cursor = conn.execute(
                "DELETE FROM light_app_rows WHERE app_id = ? AND row_id = ? AND version = ?",
                (app_id, row_id, int(existing["version"])),
            )
            if cursor.rowcount == 0:
                return False
            self._adjust_table_stats(
                conn,
                app_id,
                str(existing["table_key"]),
                row_delta=-1,
                bytes_delta=-len(str(existing["values_json"]).encode("utf-8")),
            )
            if history_actor is not None:
                self._insert_row_history_conn(
                    conn,
                    app_id=app_id,
                    table_key=str(existing["table_key"]),
                    row_id=row_id,
                    version=int(existing["version"]),
                    action="delete",
                    actor=history_actor,
                    source=history_source,
                    before_json=str(existing["values_json"]),
                    after_json=None,
                    changed_at=now_ts(),
                )
        return True

    def replace_data_rows(
        self,
        app_id: str,
        table_key: str,
        rows: list[dict[str, str]],
        *,
        source: str = "manual",
        created_by: int | None = None,
        row_owner_user_id: int | None = None,
        history_actor: str | None = None,
    ) -> int:
        """Replace every row of one table in a single transaction.

        When ``history_actor`` is set, every overwritten row gets a
        ``replace`` history entry with its old values. The new rows are not
        recorded individually: their ids/created_at/source are in the table.
        """
        ts = now_ts()
        with self._db.transaction() as conn:
            lock_light_app(conn, self._db.dialect, app_id)
            return self._replace_data_rows_conn(
                conn,
                app_id,
                table_key,
                rows,
                source=source,
                created_by=created_by,
                row_owner_user_id=row_owner_user_id,
                history_actor=history_actor,
                ts=ts,
            )

    def _replace_data_rows_conn(
        self,
        conn: Any,
        app_id: str,
        table_key: str,
        rows: list[dict[str, str]],
        *,
        source: str,
        created_by: int | None,
        row_owner_user_id: int | None,
        history_actor: str | None,
        ts: int,
    ) -> int:
        owner = row_owner_user_id if row_owner_user_id is not None else created_by
        payloads = [json.dumps(values, ensure_ascii=False) for values in rows]
        total_bytes = sum(len(payload.encode("utf-8")) for payload in payloads)
        self._check_absolute_limits(len(rows), total_bytes)
        previous: list[DbRow] = []
        if history_actor is not None:
            previous = conn.execute(
                "SELECT row_id, values_json, version FROM light_app_rows "
                "WHERE app_id = ? AND table_key = ?",
                (app_id, table_key),
            ).fetchall()
        conn.execute(
            "DELETE FROM light_app_rows WHERE app_id = ? AND table_key = ?",
            (app_id, table_key),
        )
        for payload in payloads:
            conn.execute(
                "INSERT INTO light_app_rows("
                "row_id, app_id, table_key, values_json, version, source, "
                "created_by, row_owner_user_id, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?)",
                (
                    f"row_{new_short_id(12)}",
                    app_id,
                    table_key,
                    payload,
                    source,
                    created_by,
                    owner,
                    ts,
                    ts,
                ),
            )
        if history_actor is not None:
            for old in previous:
                self._insert_row_history_conn(
                    conn,
                    app_id=app_id,
                    table_key=table_key,
                    row_id=str(old["row_id"]),
                    version=int(old["version"]),
                    action="replace",
                    actor=history_actor,
                    source=source,
                    before_json=str(old["values_json"]),
                    after_json=None,
                    changed_at=ts,
                )
        conn.execute(
            "UPDATE light_app_tables SET row_count = ?, data_bytes = ?, "
            "data_version = data_version + 1, updated_at = ? "
            "WHERE app_id = ? AND table_key = ?",
            (len(rows), total_bytes, ts, app_id, table_key),
        )
        self._refresh_app_totals_conn(conn, app_id)
        return len(rows)

    def rewrite_data_rows(
        self,
        app_id: str,
        table_key: str,
        rows: list[tuple[str, dict[str, str]]],
    ) -> None:
        """Rewrite the values of existing rows, keeping ids and versions."""
        if not rows:
            return
        ts = now_ts()
        payloads = [(json.dumps(values, ensure_ascii=False), row_id) for row_id, values in rows]
        total_bytes = sum(len(payload.encode("utf-8")) for payload, _ in payloads)
        with self._db.transaction() as conn:
            lock_light_app(conn, self._db.dialect, app_id)
            self._check_absolute_limits(0, total_bytes)
            for payload, row_id in payloads:
                conn.execute(
                    "UPDATE light_app_rows SET values_json = ?, version = version + 1, "
                    "updated_at = ? WHERE app_id = ? AND row_id = ?",
                    (payload, ts, app_id, row_id),
                )
            conn.execute(
                "UPDATE light_app_tables SET data_bytes = ?, data_version = data_version + 1, "
                "updated_at = ? WHERE app_id = ? AND table_key = ?",
                (total_bytes, ts, app_id, table_key),
            )
            self._refresh_app_totals_conn(conn, app_id)

    def count_data_rows(
        self,
        app_id: str,
        table_key: str,
        *,
        created_by: int | None = None,
    ) -> int:
        sql = "SELECT COUNT(*) AS c FROM light_app_rows WHERE app_id = ? AND table_key = ?"
        params: list[object] = [app_id, table_key]
        if created_by is not None:
            sql += " AND COALESCE(row_owner_user_id, created_by) = ?"
            params.append(created_by)
        with self._db.connect() as conn:
            row = conn.execute(sql, tuple(params)).fetchone()
        return int(row["c"]) if row else 0

    def list_row_history(
        self,
        app_id: str,
        row_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[LightAppRowHistoryRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM light_app_row_history "
                "WHERE app_id = ? AND row_id = ? ORDER BY id DESC LIMIT ? OFFSET ?",
                (app_id, row_id, limit, offset),
            ).fetchall()
        return map_rows(rows, LightAppRowHistoryRow)

    def delete_row_history_before(self, cutoff_ts: int) -> int:
        """Drop row-history entries older than *cutoff_ts*; returns the count."""
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM light_app_row_history WHERE changed_at < ?",
                (cutoff_ts,),
            )
        return int(cursor.rowcount or 0)

    @staticmethod
    def _insert_row_history_conn(
        conn: Any,
        *,
        app_id: str,
        table_key: str,
        row_id: str,
        version: int,
        action: str,
        actor: str,
        source: str,
        before_json: str | None,
        after_json: str | None,
        changed_at: int,
    ) -> None:
        conn.execute(
            "INSERT INTO light_app_row_history("
            "app_id, table_key, row_id, version, action, actor, source, "
            "before_json, after_json, changed_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                app_id,
                table_key,
                row_id,
                version,
                action,
                actor,
                source,
                before_json,
                after_json,
                changed_at,
            ),
        )

    def set_storage_version(self, app_id: str, version: int) -> None:
        with self._db.transaction() as conn:
            lock_light_app(conn, self._db.dialect, app_id)
            conn.execute(
                "UPDATE light_apps SET storage_version = ?, updated_at = ? WHERE app_id = ?",
                (version, now_ts(), app_id),
            )

    def set_table_schema(
        self,
        app_id: str,
        table_key: str,
        schema_json: str,
        schema_version: int,
        *,
        expected_version: int | None = None,
    ) -> bool:
        """Store one table's schema; with expected_version, CAS against schema_version."""
        with self._db.transaction() as conn:
            lock_light_app(conn, self._db.dialect, app_id)
            sql = (
                "UPDATE light_app_tables SET schema_json = ?, schema_version = ?, updated_at = ? "
                "WHERE app_id = ? AND table_key = ?"
            )
            params: list[object] = [
                schema_json,
                schema_version,
                now_ts(),
                app_id,
                table_key,
            ]
            if expected_version is not None:
                sql += " AND schema_version = ?"
                params.append(expected_version)
            cursor = conn.execute(sql, tuple(params))
        return int(cursor.rowcount or 0) > 0

    def apply_schema_change(
        self,
        app_id: str,
        table_key: str,
        *,
        expected_version: int,
        new_schema_json: str,
        new_version: int,
        transform: Callable[[list[LightAppDataRow]], list[tuple[str, dict[str, str]]]],
    ) -> None:
        """CAS the schema and rewrite every row in one locked transaction.

        ``transform`` runs inside the transaction with rows re-read under the
        lock and returns ``(row_id, normalized_values)`` pairs (or raises).
        """
        ts = now_ts()
        with self._db.transaction() as conn:
            lock_light_app(conn, self._db.dialect, app_id)
            current = conn.execute(
                "SELECT schema_version FROM light_app_tables WHERE app_id = ? AND table_key = ?",
                (app_id, table_key),
            ).fetchone()
            if current is None or int(current["schema_version"] or 1) != int(expected_version):
                raise OctopError(
                    ErrorCode.APP_CONFLICT,
                    "schema changed since it was read; refresh and retry",
                )
            rows = [
                LightAppDataRow.from_row(row)
                for row in conn.execute(
                    "SELECT * FROM light_app_rows WHERE app_id = ? AND table_key = ? ORDER BY id",
                    (app_id, table_key),
                ).fetchall()
            ]
            rewritten = transform(rows)
            payloads = [
                (row_id, json.dumps(values, ensure_ascii=False)) for row_id, values in rewritten
            ]
            total_bytes = sum(len(payload.encode("utf-8")) for _, payload in payloads)
            self._check_absolute_limits(len(payloads), total_bytes)
            cursor = conn.execute(
                "UPDATE light_app_tables SET schema_json = ?, schema_version = ?, updated_at = ? "
                "WHERE app_id = ? AND table_key = ? AND schema_version = ?",
                (new_schema_json, new_version, ts, app_id, table_key, int(expected_version)),
            )
            if int(cursor.rowcount or 0) == 0:
                raise OctopError(
                    ErrorCode.APP_CONFLICT,
                    "schema changed since it was read; refresh and retry",
                )
            for row_id, payload in payloads:
                conn.execute(
                    "UPDATE light_app_rows SET values_json = ?, version = version + 1, "
                    "updated_at = ? WHERE app_id = ? AND row_id = ?",
                    (payload, ts, app_id, row_id),
                )
            conn.execute(
                "UPDATE light_app_tables SET data_bytes = ?, data_version = data_version + 1, "
                "updated_at = ? WHERE app_id = ? AND table_key = ?",
                (total_bytes, ts, app_id, table_key),
            )
            self._refresh_app_totals_conn(conn, app_id)

    def get_table_schema(self, app_id: str, table_key: str) -> tuple[str, int] | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT schema_json, schema_version FROM light_app_tables "
                "WHERE app_id = ? AND table_key = ?",
                (app_id, table_key),
            ).fetchone()
        if row is None or not str(row["schema_json"] or "").strip():
            return None
        return str(row["schema_json"]), int(row["schema_version"] or 1)

    @staticmethod
    def _row_index(conn: Any, app_id: str, table_key: str, row_pk: int | None) -> int:
        if row_pk is None:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM light_app_rows WHERE app_id = ? AND table_key = ?",
                (app_id, table_key),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM light_app_rows WHERE app_id = ? AND table_key = ? "
                "AND id < ?",
                (app_id, table_key, row_pk),
            ).fetchone()
        return int(row["c"]) if row else 0

    @staticmethod
    def _adjust_table_stats(
        conn: Any,
        app_id: str,
        table_key: str,
        *,
        row_delta: int,
        bytes_delta: int,
    ) -> None:
        conn.execute(
            "UPDATE light_app_tables SET "
            "row_count = CASE WHEN row_count + ? < 0 THEN 0 ELSE row_count + ? END, "
            "data_bytes = CASE WHEN data_bytes + ? < 0 THEN 0 ELSE data_bytes + ? END, "
            "data_version = data_version + 1, updated_at = ? "
            "WHERE app_id = ? AND table_key = ?",
            (
                row_delta,
                row_delta,
                bytes_delta,
                bytes_delta,
                now_ts(),
                app_id,
                table_key,
            ),
        )
        LightAppRepo._refresh_app_totals_conn(conn, app_id)

    @staticmethod
    def _refresh_app_totals_conn(conn: Any, app_id: str) -> None:
        conn.execute(
            "UPDATE light_apps SET "
            "row_count = (SELECT COALESCE(SUM(row_count), 0) FROM light_app_tables "
            "WHERE app_id = ?), "
            "data_bytes = (SELECT COALESCE(SUM(data_bytes), 0) FROM light_app_tables "
            "WHERE app_id = ?), updated_at = ? WHERE app_id = ?",
            (app_id, app_id, now_ts(), app_id),
        )

    def count_for_owner(self, owner_user_id: int) -> int:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM light_apps WHERE owner_user_id = ?",
                (owner_user_id,),
            ).fetchone()
        return int(row["c"]) if row else 0

    def update_metadata(
        self,
        app_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> None:
        fields, params = partial_updates([("name", name), ("description", description)])
        if not fields:
            return
        fields.append("updated_at = ?")
        params.append(now_ts())
        params.append(app_id)
        with self._db.transaction() as conn:
            conn.execute(
                f"UPDATE light_apps SET {', '.join(fields)} WHERE app_id = ?",
                params,
            )

    def set_row_count(self, app_id: str, row_count: int, *, touch: bool = True) -> None:
        with self._db.transaction() as conn:
            if touch:
                conn.execute(
                    "UPDATE light_apps SET row_count = ?, updated_at = ? WHERE app_id = ?",
                    (row_count, now_ts(), app_id),
                )
            else:
                conn.execute(
                    "UPDATE light_apps SET row_count = ? WHERE app_id = ?",
                    (row_count, app_id),
                )

    def set_capabilities(self, app_id: str, capabilities_json: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE light_apps SET capabilities_json = ?, updated_at = ? WHERE app_id = ?",
                (capabilities_json, now_ts(), app_id),
            )

    def set_previous_html(self, app_id: str, html: str, saved_at: int) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE light_apps SET previous_html = ?, previous_html_at = ? WHERE app_id = ?",
                (html, saved_at, app_id),
            )

    def set_file_stats(
        self,
        app_id: str,
        *,
        html_bytes: int | None = None,
        data_bytes: int | None = None,
    ) -> None:
        """Cache the on-disk size of the app files the dashboard shows."""
        fields, params = partial_updates([("html_bytes", html_bytes), ("data_bytes", data_bytes)])
        if not fields:
            return
        params.append(app_id)
        with self._db.transaction() as conn:
            conn.execute(
                f"UPDATE light_apps SET {', '.join(fields)} WHERE app_id = ?",
                params,
            )

    def touch(self, app_id: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE light_apps SET updated_at = ? WHERE app_id = ?",
                (now_ts(), app_id),
            )

    def delete(self, app_id: str) -> None:
        with self._db.transaction() as conn:
            lock_light_app(conn, self._db.dialect, app_id)
            # An outbound webhook owns an internal event source. Deleting the
            # app cascades its webhook rows, but the source would outlive them
            # and linger in the external-events UI; deleting the source also
            # cascades its subscription and the webhook row.
            conn.execute(
                "DELETE FROM external_sources WHERE kind = 'app_outbound' "
                "AND source_id IN ("
                "SELECT source_id FROM light_app_webhooks WHERE app_id = ?)",
                (app_id,),
            )
            conn.execute(
                "DELETE FROM external_sources WHERE kind = 'app_ingress' "
                "AND source_id IN ("
                "SELECT source_id FROM light_app_ingress WHERE app_id = ?)",
                (app_id,),
            )
            conn.execute("DELETE FROM light_apps WHERE app_id = ?", (app_id,))

    def list_collaborators(self, app_id: str) -> list[LightAppCollaboratorRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM light_app_collaborators WHERE app_id = ? ORDER BY created_at",
                (app_id,),
            ).fetchall()
        return map_rows(rows, LightAppCollaboratorRow)

    def get_collaborator(self, app_id: str, user_id: int) -> LightAppCollaboratorRow | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM light_app_collaborators WHERE app_id = ? AND user_id = ?",
                (app_id, user_id),
            ).fetchone()
        return LightAppCollaboratorRow.from_row(row) if row else None

    def permission_for(self, app_id: str, user_id: int) -> str | None:
        with self._db.connect() as conn:
            r = conn.execute(
                "SELECT permission FROM light_app_collaborators "
                "WHERE app_id = ? AND user_id = ? AND status = 'active'",
                (app_id, user_id),
            ).fetchone()
        return str(r["permission"]) if r else None

    def upsert_collaborator(
        self,
        app_id: str,
        user_id: int,
        permission: str,
        *,
        status: str = "active",
        joined_via: str = "share",
        invited_by: int | None = None,
    ) -> LightAppCollaboratorRow:
        ts = now_ts()
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO light_app_collaborators("
                "app_id, user_id, permission, status, joined_via, invited_by, "
                "created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(app_id, user_id) DO UPDATE SET "
                "permission = excluded.permission, status = excluded.status, "
                "joined_via = excluded.joined_via, invited_by = excluded.invited_by, "
                "updated_at = excluded.updated_at",
                (
                    app_id,
                    user_id,
                    permission,
                    status,
                    joined_via,
                    invited_by,
                    ts,
                    ts,
                ),
            )
        row = self.get_collaborator(app_id, user_id)
        if row is None:
            raise RuntimeError(f"collaborator upsert failed: {app_id}/{user_id}")
        return row

    def update_collaborator(
        self,
        app_id: str,
        user_id: int,
        *,
        permission: str | None = None,
        status: str | None = None,
    ) -> LightAppCollaboratorRow | None:
        assignments: list[str] = []
        params: list[object] = []
        if permission is not None:
            assignments.append("permission = ?")
            params.append(permission)
        if status is not None:
            assignments.append("status = ?")
            params.append(status)
        if not assignments:
            return self.get_collaborator(app_id, user_id)
        assignments.append("updated_at = ?")
        params.append(now_ts())
        with self._db.transaction() as conn:
            conn.execute(
                f"UPDATE light_app_collaborators SET {', '.join(assignments)} "
                "WHERE app_id = ? AND user_id = ?",
                (*params, app_id, user_id),
            )
        return self.get_collaborator(app_id, user_id)

    def set_collaborators(
        self,
        app_id: str,
        entries: list[tuple[int, str]],
    ) -> None:
        """Replace collaborators, preserving lifecycle fields of kept users."""
        ts = now_ts()
        existing = {row.user_id: row for row in self.list_collaborators(app_id)}
        with self._db.transaction() as conn:
            conn.execute(
                "DELETE FROM light_app_collaborators WHERE app_id = ?",
                (app_id,),
            )
            for user_id, permission in entries:
                old = existing.get(user_id)
                conn.execute(
                    "INSERT INTO light_app_collaborators("
                    "app_id, user_id, permission, status, joined_via, invited_by, "
                    "created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        app_id,
                        user_id,
                        permission,
                        old.status if old is not None else "active",
                        old.joined_via if old is not None else "share",
                        old.invited_by if old is not None else None,
                        old.created_at if old is not None else ts,
                        ts,
                    ),
                )

    # ----- tables -----

    def list_tables(self, app_id: str) -> list[LightAppTableRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                # Registration order; ``created_at`` has second resolution and
                # can tie for tables created in the same request.
                "SELECT * FROM light_app_tables WHERE app_id = ? ORDER BY id",
                (app_id,),
            ).fetchall()
        return map_rows(rows, LightAppTableRow)

    def get_table(self, app_id: str, table_key: str) -> LightAppTableRow | None:
        with self._db.connect() as conn:
            r = conn.execute(
                "SELECT * FROM light_app_tables WHERE app_id = ? AND table_key = ?",
                (app_id, table_key),
            ).fetchone()
        return LightAppTableRow.from_row(r) if r else None

    def count_tables(self, app_id: str) -> int:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM light_app_tables WHERE app_id = ?",
                (app_id,),
            ).fetchone()
        return int(row["c"]) if row else 0

    def create_table(
        self,
        app_id: str,
        table_key: str,
        label: str = "",
        *,
        public_visible: bool = False,
        row_scope: str = "app",
    ) -> LightAppTableRow:
        ts = now_ts()
        with self._db.transaction() as conn:
            lock_light_app(conn, self._db.dialect, app_id)
            conn.execute(
                "INSERT INTO light_app_tables("
                "app_id, table_key, label, row_count, public_visible, row_scope, "
                "created_at, updated_at"
                ") VALUES (?, ?, ?, 0, ?, ?, ?, ?)",
                (app_id, table_key, label, int(public_visible), row_scope, ts, ts),
            )
        row = self.get_table(app_id, table_key)
        if row is None:
            raise RuntimeError(f"light app table insert failed: {app_id}/{table_key}")
        return row

    def set_table_visibility(
        self,
        app_id: str,
        table_key: str,
        *,
        public_visible: bool,
    ) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE light_app_tables SET public_visible = ?, updated_at = ? "
                "WHERE app_id = ? AND table_key = ?",
                (int(public_visible), now_ts(), app_id, table_key),
            )

    def set_table_member_visible(
        self,
        app_id: str,
        table_key: str,
        *,
        member_visible: bool,
    ) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE light_app_tables SET member_visible = ?, updated_at = ? "
                "WHERE app_id = ? AND table_key = ?",
                (int(member_visible), now_ts(), app_id, table_key),
            )

    def set_table_row_scope(self, app_id: str, table_key: str, *, row_scope: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE light_app_tables SET row_scope = ?, updated_at = ? "
                "WHERE app_id = ? AND table_key = ?",
                (row_scope, now_ts(), app_id, table_key),
            )

    def set_table_rules(self, app_id: str, table_key: str, *, rules_json: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE light_app_tables SET rules_json = ?, updated_at = ? "
                "WHERE app_id = ? AND table_key = ?",
                (rules_json, now_ts(), app_id, table_key),
            )

    def set_table_row_count(self, app_id: str, table_key: str, row_count: int) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE light_app_tables SET row_count = ?, updated_at = ? "
                "WHERE app_id = ? AND table_key = ?",
                (row_count, now_ts(), app_id, table_key),
            )

    def set_table_stats(
        self,
        app_id: str,
        table_key: str,
        *,
        row_count: int,
        data_bytes: int,
    ) -> None:
        with self._db.transaction() as conn:
            lock_light_app(conn, self._db.dialect, app_id)
            conn.execute(
                "UPDATE light_app_tables SET row_count = ?, data_bytes = ?, updated_at = ? "
                "WHERE app_id = ? AND table_key = ?",
                (row_count, data_bytes, now_ts(), app_id, table_key),
            )

    def refresh_app_totals(self, app_id: str) -> None:
        """Recompute the denormalized ``light_apps`` totals from the table registry."""
        with self._db.transaction() as conn:
            lock_light_app(conn, self._db.dialect, app_id)
            conn.execute(
                "UPDATE light_apps SET "
                "row_count = (SELECT COALESCE(SUM(row_count), 0) "
                "FROM light_app_tables WHERE app_id = ?), "
                "data_bytes = (SELECT COALESCE(SUM(data_bytes), 0) "
                "FROM light_app_tables WHERE app_id = ?) "
                "WHERE app_id = ?",
                (app_id, app_id, app_id),
            )

    # ----- public links -----

    def get_publication(self, app_id: str) -> LightAppPublicationRow | None:
        with self._db.connect() as conn:
            r = conn.execute(
                "SELECT * FROM light_app_publications WHERE app_id = ?",
                (app_id,),
            ).fetchone()
        return LightAppPublicationRow.from_row(r) if r else None

    def get_publication_by_hash(self, token_hash: str) -> LightAppPublicationRow | None:
        with self._db.connect() as conn:
            r = conn.execute(
                "SELECT * FROM light_app_publications WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
        return LightAppPublicationRow.from_row(r) if r else None

    def upsert_publication(
        self,
        app_id: str,
        *,
        token_hash: str,
        created_by: int,
        expires_at: int | None = None,
    ) -> LightAppPublicationRow:
        ts = now_ts()
        with self._db.transaction() as conn:
            existing = conn.execute(
                "SELECT id FROM light_app_publications WHERE app_id = ?",
                (app_id,),
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO light_app_publications("
                    "app_id, token_hash, created_by, created_at, revoked_at, expires_at"
                    ") VALUES (?, ?, ?, ?, NULL, ?)",
                    (app_id, token_hash, created_by, ts, expires_at),
                )
            else:
                conn.execute(
                    "UPDATE light_app_publications SET token_hash = ?, created_by = ?, "
                    "created_at = ?, revoked_at = NULL, expires_at = ? WHERE app_id = ?",
                    (token_hash, created_by, ts, expires_at, app_id),
                )
        row = self.get_publication(app_id)
        if row is None:
            raise RuntimeError(f"light app publication upsert failed: {app_id}")
        return row

    def set_publication_snapshot(
        self,
        app_id: str,
        *,
        html: str,
        tables_json: str,
        digest: str,
        snapshot_at: int,
    ) -> None:
        """Freeze the published HTML and public table structure of one app."""
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE light_app_publications SET html_snapshot = ?, "
                "tables_snapshot_json = ?, snapshot_digest = ?, snapshot_at = ? "
                "WHERE app_id = ?",
                (html, tables_json, digest, snapshot_at, app_id),
            )

    def revoke_publication(self, app_id: str) -> bool:
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE light_app_publications SET revoked_at = ? "
                "WHERE app_id = ? AND revoked_at IS NULL",
                (now_ts(), app_id),
            )
        return int(cursor.rowcount or 0) > 0

    # ----- assistant history -----

    def list_assistant_messages(
        self,
        app_id: str,
        user_id: int,
        *,
        limit: int = ASSISTANT_HISTORY_KEEP,
    ) -> list[LightAppAssistantMessageRow]:
        """The user's latest assistant messages for one app, oldest first."""
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT role, content, created_at FROM ("
                "SELECT id, role, content, created_at "
                "FROM light_app_assistant_messages "
                "WHERE app_id = ? AND user_id = ? ORDER BY id DESC LIMIT ?"
                ") ORDER BY id",
                (app_id, user_id, max(1, int(limit))),
            ).fetchall()
        return map_rows(rows, LightAppAssistantMessageRow)

    def add_assistant_message(
        self,
        app_id: str,
        user_id: int,
        *,
        role: str,
        content: str,
    ) -> None:
        ts = now_ts()
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO light_app_assistant_messages("
                "app_id, user_id, role, content, created_at"
                ") VALUES (?, ?, ?, ?, ?)",
                (app_id, user_id, role, content, ts),
            )
            # Keep only the most recent window per conversation.
            conn.execute(
                "DELETE FROM light_app_assistant_messages "
                "WHERE app_id = ? AND user_id = ? AND id NOT IN ("
                "SELECT id FROM light_app_assistant_messages "
                "WHERE app_id = ? AND user_id = ? ORDER BY id DESC LIMIT ?"
                ")",
                (app_id, user_id, app_id, user_id, ASSISTANT_HISTORY_KEEP),
            )

    def delete_assistant_messages(self, app_id: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "DELETE FROM light_app_assistant_messages WHERE app_id = ?",
                (app_id,),
            )

    # ----- data sources -----

    def list_sources(self, app_id: str) -> list[LightAppSourceRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM light_app_sources WHERE app_id = ? ORDER BY id",
                (app_id,),
            ).fetchall()
        return map_rows(rows, LightAppSourceRow)

    def list_due_sources(self, now: int) -> list[LightAppSourceRow]:
        """Legacy source rows that do not have a migrated schedule row.

        New scheduling runs through ``light_app_schedules``; this query keeps
        pre-v38 databases working only until the migration has run.
        """
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT s.* FROM light_app_sources s "
                "JOIN light_apps a ON a.app_id = s.app_id "
                "WHERE s.schedule_seconds > 0 AND COALESCE(s.next_run_at, 0) <= ? "
                "AND NOT EXISTS (SELECT 1 FROM light_app_schedules sch "
                "WHERE sch.schedule_id = 'sch_src_' || s.source_id)",
                (now,),
            ).fetchall()
        return map_rows(rows, LightAppSourceRow)

    def claim_source(self, source_id: str, *, now: int, schedule_seconds: int) -> bool:
        """Atomically claim a due source for one run.

        Pushes ``next_run_at`` forward one interval; the conditional UPDATE
        doubles as the lease — only one caller can claim a due source, and a
        crash mid-run just delays the next attempt to the next interval.
        """
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE light_app_sources SET next_run_at = ?, updated_at = ? "
                "WHERE source_id = ? AND schedule_seconds > 0 "
                "AND COALESCE(next_run_at, 0) <= ?",
                (now + schedule_seconds, now, source_id, now),
            )
        return int(cur.rowcount) > 0

    def get_source(self, app_id: str, source_id: str) -> LightAppSourceRow | None:
        with self._db.connect() as conn:
            r = conn.execute(
                "SELECT * FROM light_app_sources WHERE app_id = ? AND source_id = ?",
                (app_id, source_id),
            ).fetchone()
        return LightAppSourceRow.from_row(r) if r else None

    def insert_source(
        self,
        *,
        source_id: str,
        app_id: str,
        table_key: str,
        kind: str,
        mode: str,
        schedule_seconds: int,
        params_json: str,
        mapping_json: str,
        created_by: int,
    ) -> LightAppSourceRow:
        ts = now_ts()
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO light_app_sources("
                "source_id, app_id, table_key, kind, mode, schedule_seconds, "
                "params_json, mapping_json, created_by, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    source_id,
                    app_id,
                    table_key,
                    kind,
                    mode,
                    schedule_seconds,
                    params_json,
                    mapping_json,
                    created_by,
                    ts,
                    ts,
                ),
            )
        row = self.get_source(app_id, source_id)
        if row is None:
            raise RuntimeError(f"light app source insert failed: {app_id}/{source_id}")
        return row

    def update_source(
        self,
        app_id: str,
        source_id: str,
        *,
        table_key: str,
        kind: str,
        mode: str,
        schedule_seconds: int,
        params_json: str,
        mapping_json: str,
    ) -> LightAppSourceRow:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE light_app_sources SET table_key = ?, kind = ?, mode = ?, "
                "schedule_seconds = ?, params_json = ?, mapping_json = ?, "
                "next_run_at = NULL, fail_count = 0, "
                "last_run_at = NULL, last_status = NULL, last_error = NULL, "
                "last_row_count = NULL, updated_at = ? "
                "WHERE app_id = ? AND source_id = ?",
                (
                    table_key,
                    kind,
                    mode,
                    schedule_seconds,
                    params_json,
                    mapping_json,
                    now_ts(),
                    app_id,
                    source_id,
                ),
            )
        row = self.get_source(app_id, source_id)
        if row is None:
            raise RuntimeError(f"light app source update failed: {app_id}/{source_id}")
        return row

    def set_source_params(self, source_id: str, params_json: str) -> None:
        """Replace a binding's config (used for incremental sync cursors)."""
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE light_app_sources SET params_json = ?, updated_at = ? WHERE source_id = ?",
                (params_json, now_ts(), source_id),
            )

    def set_source_schedule(self, source_id: str, schedule_seconds: int) -> None:
        """Change only the interval; next run is re-armed by the service."""
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE light_app_sources SET schedule_seconds = ?, updated_at = ? "
                "WHERE source_id = ?",
                (int(schedule_seconds), now_ts(), source_id),
            )

    def delete_source(self, app_id: str, source_id: str) -> bool:
        with self._db.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM light_app_sources WHERE app_id = ? AND source_id = ?",
                (app_id, source_id),
            )
        return int(cur.rowcount) > 0

    def set_source_run_state(
        self,
        source_id: str,
        *,
        status: str,
        run_at: int,
        error: str = "",
        row_count: int | None = None,
        next_run_at: int,
        fail_count: int,
    ) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE light_app_sources SET last_run_at = ?, last_status = ?, "
                "last_error = ?, last_row_count = ?, next_run_at = ?, fail_count = ?, "
                "updated_at = ? WHERE source_id = ?",
                (run_at, status, error, row_count, next_run_at, fail_count, now_ts(), source_id),
            )
