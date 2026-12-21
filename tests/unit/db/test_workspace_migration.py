"""Schema v53-v55: workspaces, shared files/invites, workspace memory, repair."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.agents import AgentRepo
from octop.infra.db.repos.apps import LightAppRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.db.repos.workspace_memory import WorkspaceMemoryRepo
from octop.infra.db.repos.workspaces import WORKSPACE_ROLE_OWNER, WorkspaceRepo


@pytest.fixture
def db(tmp_path: Path) -> SqlitePool:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    return pool


def _columns(db: SqlitePool, table: str) -> set[str]:
    with db.connect() as conn:
        return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _version(db: SqlitePool) -> int:
    with db.connect() as conn:
        return int(conn.execute("SELECT version FROM _schema_version").fetchone()[0])


def test_workspace_tables_and_columns_exist(db: SqlitePool) -> None:
    assert _version(db) == 63
    with db.connect() as conn:
        tables = {
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
    assert {
        "workspaces",
        "workspace_members",
        "workspace_files",
        "workspace_file_versions",
        "workspace_path_acl",
        "workspace_invites",
    }.issubset(tables)
    assert {"version", "sha256", "deleted_at"}.issubset(_columns(db, "workspace_files"))
    assert {"version", "sha256", "storage_key"}.issubset(_columns(db, "workspace_file_versions"))
    assert {"path", "read_role", "write_role"}.issubset(_columns(db, "workspace_path_acl"))
    assert "workspace_id" in _columns(db, "connectors")
    assert {"token_hash", "max_uses", "used_count"}.issubset(_columns(db, "workspace_invites"))
    assert {"workspace_id", "workspace_shared"}.issubset(_columns(db, "agents"))
    assert {"workspace_id", "visibility", "shared_by", "shared_at"}.issubset(
        _columns(db, "threads")
    )
    assert {"workspace_id", "workspace_default_role"}.issubset(_columns(db, "light_apps"))
    assert {"workspace_id", "billing_subject"}.issubset(_columns(db, "usage_log"))
    assert "workspace_id" in _columns(db, "audit_log")


def test_personal_workspaces_created_for_members_only(db: SqlitePool) -> None:
    users = UserRepo(db)
    member = users.create(username="member", password_hash="h", role="user")
    disabled = users.create(username="disabled", password_hash="h", role="user")
    users.set_disabled(disabled, True)
    guest = users.create(username="guest", password_hash="h", role="user", kind="guest")

    # Startup repair is the catch-all for users created outside the create hooks.
    run_migrations(db)

    repo = WorkspaceRepo(db)
    for uid in (member, disabled):
        workspace = repo.get(f"ws_u{uid}")
        assert workspace is not None
        assert workspace.kind == "personal"
        assert workspace.name == ""
        member_row = repo.get_member(workspace.workspace_id, uid)
        assert member_row is not None
        assert member_row.role == WORKSPACE_ROLE_OWNER
        assert member_row.status == "active"
    assert repo.get(f"ws_u{guest}") is None

    # Idempotent: repeated boots do not duplicate spaces or owner rows.
    run_migrations(db)
    with db.connect() as conn:
        assert (
            conn.execute("SELECT COUNT(*) FROM workspaces WHERE kind = 'personal'").fetchone()[0]
            == 2
        )
        assert (
            conn.execute("SELECT COUNT(*) FROM workspace_members WHERE role = 'owner'").fetchone()[
                0
            ]
            == 2
        )


def test_legacy_agents_and_apps_backfill_into_personal_space(db: SqlitePool) -> None:
    users = UserRepo(db)
    uid = users.create(username="owner", password_hash="h", role="user")
    AgentRepo(db).create(agent_id="agent-a", user_id=uid, name="Agent A")
    LightAppRepo(db).create(
        app_id="app-a",
        agent_id="agent-a",
        owner_user_id=uid,
        name="App A",
        storage_version=2,
    )

    run_migrations(db)

    agent = AgentRepo(db).get("agent-a")
    app = LightAppRepo(db).get("app-a")
    assert agent is not None and agent.workspace_id == f"ws_u{uid}"
    assert app is not None and app.workspace_id == f"ws_u{uid}"
    assert app.workspace_default_role == "view"


def test_team_agent_platform_share_is_repaired(db: SqlitePool) -> None:
    users = UserRepo(db)
    uid = users.create(username="owner", password_hash="h", role="user")
    agents = AgentRepo(db)
    agents.create(agent_id="team-host", user_id=uid, name="Team", kind="team")
    agents.set_shared("team-host", True)

    run_migrations(db)

    row = agents.get("team-host")
    assert row is not None and row.is_shared == 0
    with db.connect() as conn:
        audit = conn.execute(
            "SELECT action, target FROM audit_log WHERE action = 'agent.team_unshare'"
        ).fetchall()
    assert [(r["target"], r["action"]) for r in audit] == [("team-host", "agent.team_unshare")]


def test_v52_watermark_recreates_workspace_schema(tmp_path: Path) -> None:
    """A DB that recorded v52 without v53 must repair tables and backfill."""
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    uid = UserRepo(pool).create(username="legacy", password_hash="h", role="user")
    with pool.connect() as conn:
        conn.execute("DROP TABLE workspace_files")
        conn.execute("DROP TABLE workspace_invites")
        conn.execute("DROP TABLE workspace_members")
        conn.execute("DROP TABLE workspaces")
        conn.execute("UPDATE _schema_version SET version = 52")

    run_migrations(pool)

    assert _version(pool) == 63
    repo = WorkspaceRepo(pool)
    assert repo.get(f"ws_u{uid}") is not None
    assert repo.get_member(f"ws_u{uid}", uid) is not None
    with pool.connect() as conn:
        tables = {
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
    assert {"workspace_files", "workspace_invites"}.issubset(tables)


def test_v59_watermark_recreates_file_version_and_acl_schema(tmp_path: Path) -> None:
    """A DB at v59 that lost the new tables must repair them on the next boot."""
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    with pool.connect() as conn:
        conn.execute("DROP TABLE workspace_file_versions")
        conn.execute("DROP TABLE workspace_path_acl")
    run_migrations(pool)
    with pool.connect() as conn:
        tables = {
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
    assert {"workspace_file_versions", "workspace_path_acl"}.issubset(tables)


def test_workspace_file_active_path_is_unique_and_reusable(db: SqlitePool) -> None:
    uid = UserRepo(db).create(username="files", password_hash="h", role="user")
    workspace = WorkspaceRepo(db).ensure_personal_workspace(uid)
    assert workspace is not None
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO workspace_files("
            "file_id, workspace_id, path, kind, size, sha256, version, "
            "created_at, updated_at) VALUES ('wf_1', ?, 'a.txt', 'file', 0, '', 1, 1, 1)",
            (workspace.workspace_id,),
        )
    with (
        pytest.raises(sqlite3.IntegrityError),
        db.connect() as conn,
    ):
        conn.execute(
            "INSERT INTO workspace_files("
            "file_id, workspace_id, path, kind, size, sha256, version, "
            "created_at, updated_at) VALUES ('wf_2', ?, 'a.txt', 'file', 0, '', 1, 1, 1)",
            (workspace.workspace_id,),
        )
    with db.connect() as conn:
        conn.execute("UPDATE workspace_files SET deleted_at = 2 WHERE file_id = 'wf_1'")
        conn.execute(
            "INSERT INTO workspace_files("
            "file_id, workspace_id, path, kind, size, sha256, version, "
            "created_at, updated_at) VALUES ('wf_3', ?, 'a.txt', 'file', 0, '', 1, 1, 1)",
            (workspace.workspace_id,),
        )
    with db.connect() as conn:
        active = conn.execute(
            "SELECT COUNT(*) FROM workspace_files WHERE path = 'a.txt' AND deleted_at IS NULL"
        ).fetchone()[0]
    assert active == 1


def test_workspace_memory_fts_tracks_insert_update_delete(db: SqlitePool) -> None:
    uid = UserRepo(db).create(username="memory", password_hash="h", role="user")
    workspace = WorkspaceRepo(db).ensure_personal_workspace(uid)
    assert workspace is not None
    # Team spaces are the product rule; the repo only needs a workspace row here.
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO workspaces(workspace_id, name, kind, created_by_user_id, "
            "status, settings_json, created_at, updated_at) "
            "VALUES ('ws_memory', 'Memory', 'team', ?, 'active', '{}', 1, 1)",
            (uid,),
        )
    team = WorkspaceRepo(db).get("ws_memory")
    assert team is not None
    repo = WorkspaceMemoryRepo(db)
    row = repo.insert(
        workspace_id=team.workspace_id,
        content="客户等级规则 alpha beta",
        summary="pricing",
        source_kind="manual",
        source_ref=None,
        author_user_id=uid,
        status="active",
        pii=False,
        dedupe_key="k1",
    )
    assert [item.entry_id for item in repo.search(team.workspace_id, "客户等级")] == [row.entry_id]
    assert [item.entry_id for item in repo.search(team.workspace_id, "alpha")] == [row.entry_id]

    with db.connect() as conn:
        conn.execute(
            "UPDATE workspace_memory_entries SET content = ? WHERE entry_id = ?",
            ("new pricing rule", row.entry_id),
        )
    assert repo.search(team.workspace_id, "alpha") == []
    assert [item.entry_id for item in repo.search(team.workspace_id, "pricing")] == [row.entry_id]

    repo.set_status(row.entry_id, "deleted")
    assert repo.search(team.workspace_id, "pricing") == []


def test_entity_center_schema_and_active_key(db: SqlitePool) -> None:
    uid = UserRepo(db).create(username="entities", password_hash="h", role="user")
    workspace = WorkspaceRepo(db).ensure_personal_workspace(uid)
    assert workspace is not None
    with db.connect() as conn:
        tables = {
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(light_app_tables)")}
    assert {
        "ontologies",
        "entity_type_sources",
        "entities",
        "entity_aliases",
        "entity_links",
        "entity_bindings",
    }.issubset(tables)
    assert {
        "entity_type",
        "entity_mode",
        "entity_key_json",
        "entity_map_json",
        "entity_ontology_version",
    }.issubset(columns)

    with db.connect() as conn:
        conn.execute(
            "INSERT INTO entities(entity_id, workspace_id, type_key, entity_key, "
            "properties_json, status, source_kind, version, created_at, updated_at) "
            "VALUES ('ent_1', ?, 'customer', 'a', '{}', 'active', 'manual', 1, 1, 1)",
            (workspace.workspace_id,),
        )
    with pytest.raises(sqlite3.IntegrityError), db.connect() as conn:
        conn.execute(
            "INSERT INTO entities(entity_id, workspace_id, type_key, entity_key, "
            "properties_json, status, source_kind, version, created_at, updated_at) "
            "VALUES ('ent_2', ?, 'customer', 'a', '{}', 'active', 'manual', 1, 1, 1)",
            (workspace.workspace_id,),
        )
    with db.connect() as conn:
        conn.execute(
            "UPDATE entities SET status = 'merged', merged_into = 'ent_1' WHERE entity_id = 'ent_1'"
        )
        conn.execute(
            "INSERT INTO entities(entity_id, workspace_id, type_key, entity_key, "
            "properties_json, status, source_kind, version, created_at, updated_at) "
            "VALUES ('ent_3', ?, 'customer', 'a', '{}', 'active', 'manual', 1, 1, 1)",
            (workspace.workspace_id,),
        )
