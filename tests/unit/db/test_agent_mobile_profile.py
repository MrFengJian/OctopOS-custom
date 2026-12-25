"""Mobile profile columns on agents (extension migration 066)."""

from __future__ import annotations

import json
from pathlib import Path

from octop.infra.db.migrate import run_migrations
from octop.infra.db.octopos_migrations import NAMESPACE, effective_current_version
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.agents import AgentRepo, AgentRow
from octop.infra.db.repos.users import UserRepo

_MOBILE_COLS = {"role_type", "scene", "person", "title", "tags"}


def _columns(db: SqlitePool) -> set[str]:
    with db.connect() as conn:
        return {str(r["name"]) for r in conn.execute("PRAGMA table_info(agents)").fetchall()}


def test_fresh_schema_has_mobile_columns_and_replay_is_idempotent(tmp_path: Path) -> None:
    db = SqlitePool(tmp_path / "octop.db")
    run_migrations(db)
    assert _columns(db) >= _MOBILE_COLS
    assert effective_current_version(db) == 67

    # Re-running 066 against columns that already exist must not fail.
    with db.connect() as conn:
        conn.execute(
            "UPDATE _extension_schema SET version = 65 WHERE namespace = ?",
            (NAMESPACE,),
        )
    run_migrations(db)
    assert effective_current_version(db) == 67
    assert _columns(db) >= _MOBILE_COLS


def test_agent_repo_mobile_fields_create_update_and_legacy_row(tmp_path: Path) -> None:
    db = SqlitePool(tmp_path / "octop.db")
    run_migrations(db)
    uid = UserRepo(db).create(username="mobile-owner", password_hash="x", role="user")
    repo = AgentRepo(db)
    repo.create(
        agent_id="a1",
        user_id=uid,
        name="策略专家",
        role_type="expert",
        scene="finance",
        person="林远",
        title="首席策略师",
        tags=json.dumps(["宏观", "配置"], ensure_ascii=False),
    )
    row = repo.get("a1")
    assert row is not None
    assert row.role_type == "expert"
    assert row.scene == "finance"
    assert row.person == "林远"
    assert row.title == "首席策略师"
    assert json.loads(row.tags or "[]") == ["宏观", "配置"]

    # Omitting mobile fields leaves other rows at NULL defaults (v1 create path).
    repo.create(agent_id="a2", user_id=uid, name="普通专家")
    plain = repo.get("a2")
    assert plain is not None
    assert plain.role_type is None and plain.scene is None and plain.tags is None

    repo.update_config("a1", role_type="assistant", scene=None, tags=json.dumps([]))
    updated = repo.get("a1")
    assert updated is not None
    assert updated.role_type == "assistant"
    assert updated.scene is None
    assert json.loads(updated.tags or "null") == []
    # Unset kwargs do not overwrite existing values.
    assert updated.title == "首席策略师"

    # Legacy rows (or SELECT projections without the new columns) still map cleanly.
    legacy = AgentRow.from_row(
        {
            "id": 9,
            "agent_id": "old",
            "user_id": 1,
            "name": "legacy",
            "description": None,
            "persona_mbti": None,
            "default_model": None,
            "system_prompt": None,
            "enabled": 1,
            "config_json": None,
            "last_state": "running",
            "last_error": None,
            "created_at": 1,
            "updated_at": 1,
            "icon": None,
            "template_name": None,
        }
    )
    assert legacy.role_type is None and legacy.tags is None
