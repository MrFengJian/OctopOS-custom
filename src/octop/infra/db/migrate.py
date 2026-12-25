"""Apply numbered SQL migrations.

Each file is ``NNN_description.sql`` (SQLite) or ``NNN_description.pg.sql``
(PostgreSQL). Core versions live in ``_schema_version``; OctopOS fork
migrations live in ``octopos_migrations/`` with their own watermark in
``_extension_schema`` (namespace ``octopos``).
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from octop.infra.db.octopos_migrations import (
    adopt_legacy_layout,
    apply_octopos_migrations,
)
from octop.infra.db.pg_runtime import (
    apply_migration_lock_timeout,
    apply_migration_transaction_timeouts,
)
from octop.infra.db.pool import DatabasePool
from octop.infra.utils.ulid import new_ulid

# pg_advisory_lock key shared by every process running core migrations.
_PG_MIGRATION_LOCK_KEY = 0x6F63746F705F6D69  # "octop_mi"

_MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_SQL_STMT_RE = re.compile(r";\s*\n")


def _split_pg_sql(sql: str) -> list[str]:
    parts = [p.strip() for p in _SQL_STMT_RE.split(sql)]
    out: list[str] = []
    for part in parts:
        if not part:
            continue
        # Drop leading full-line comments so header+DDL blocks are kept.
        lines = part.splitlines()
        while lines and (not lines[0].strip() or lines[0].lstrip().startswith("--")):
            lines.pop(0)
        cleaned = "\n".join(lines).strip()
        if cleaned:
            out.append(cleaned)
    return out


def _discover(dialect: str = "sqlite") -> list[tuple[int, Path]]:
    out: list[tuple[int, Path]] = []
    if not _MIGRATIONS_DIR.exists():
        return out
    for entry in sorted(_MIGRATIONS_DIR.iterdir()):
        name = entry.name
        if dialect == "postgresql":
            m = re.match(r"^(\d{3})_.*\.pg\.sql$", name)
        else:
            if name.endswith(".pg.sql"):
                continue
            m = re.match(r"^(\d{3})_.*\.sql$", name)
        if m:
            out.append((int(m.group(1)), entry))
    seen: dict[int, Path] = {}
    for version, path in out:
        prior = seen.get(version)
        if prior is not None:
            raise RuntimeError(
                f"Duplicate migration version {version:03d}: {prior.name} and {path.name}. "
                "Fold unreleased schema into a single NNN_*.sql / NNN_*.pg.sql pair."
            )
        seen[version] = path
    return out


def _current_version(db: DatabasePool) -> int:
    with db.connect() as conn:
        try:
            row = conn.execute("SELECT version FROM _schema_version").fetchone()
            if row is None:
                return 0
            version = row["version"] if isinstance(row, Mapping) else row[0]
            return int(version)
        except Exception:
            return 0


def _table_columns(db: DatabasePool, table: str) -> set[str]:
    with db.connect() as conn:
        if db.dialect == "postgresql":
            rows = conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = ?",
                (table,),
            ).fetchall()
            names: set[str] = set()
            for row in rows:
                if isinstance(row, Mapping):
                    names.add(str(row["column_name"]))
                else:
                    names.add(str(row[0]))
            return names
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(row["name"]) for row in rows}


def _table_exists(db: DatabasePool, table: str) -> bool:
    with db.connect() as conn:
        if db.dialect == "postgresql":
            row = conn.execute(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = current_schema() AND table_name = ?",
                (table,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()
    return row is not None


def _ensure_column(db: DatabasePool, table: str, column: str, definition: str) -> None:
    """Add a missing column on databases created by older Octop builds."""
    if column in _table_columns(db, table):
        return
    with db.connect() as conn:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


_AGENT_PROFILE_COLUMNS = (
    "color",
    "icon_name",
    "icon_url",
    "skill_package_ids",
    "published_expert_id",
    "welcome_message",
    "knowledge_base_ids",
    "mcp_servers",
)


def _drop_column(db: DatabasePool, table: str, column: str) -> None:
    if column not in _table_columns(db, table):
        return
    with db.connect() as conn:
        if db.dialect == "postgresql":
            conn.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {column}")
        else:
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")


def _ensure_agent_profile_columns(db: DatabasePool) -> None:
    if not _table_exists(db, "agents"):
        return
    for column in _AGENT_PROFILE_COLUMNS:
        _ensure_column(db, "agents", column, "TEXT")
    _collapse_legacy_agent_welcome_columns(db)


_AGENT_MOBILE_PROFILE_COLUMNS = ("role_type", "scene", "person", "title", "tags")


def _ensure_agent_mobile_profile_schema(db: DatabasePool) -> None:
    """Add v66 mobile roster/market profile columns to ``agents`` (TEXT, nullable)."""
    if not _table_exists(db, "agents"):
        return
    for column in _AGENT_MOBILE_PROFILE_COLUMNS:
        _ensure_column(db, "agents", column, "TEXT")


_AGENT_MARKET_EXPERT_COLUMN = "market_expert_id"


def _ensure_market_experts_schema(db: DatabasePool) -> None:
    """Create v67 global market-expert table and ``agents.market_expert_id``."""
    if _table_exists(db, "agents"):
        _ensure_column(db, "agents", _AGENT_MARKET_EXPERT_COLUMN, "TEXT")
    identity = (
        "INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY"
        if db.dialect == "postgresql"
        else "INTEGER PRIMARY KEY AUTOINCREMENT"
    )
    with db.transaction() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS market_experts (
              id                {identity},
              market_expert_id  TEXT NOT NULL UNIQUE,
              slug              TEXT NOT NULL UNIQUE,
              name              TEXT NOT NULL,
              description       TEXT NOT NULL DEFAULT '',
              created_by        TEXT NOT NULL,
              icon_name         TEXT NOT NULL DEFAULT '',
              color             TEXT NOT NULL DEFAULT '',
              role_type         TEXT NOT NULL DEFAULT 'expert',
              scene             TEXT,
              person            TEXT,
              title             TEXT,
              tags              TEXT,
              source_agent_id   TEXT,
              install_count     INTEGER NOT NULL DEFAULT 0,
              last_installed_at BIGINT,
              sort_weight       INTEGER NOT NULL DEFAULT 0,
              created_at        BIGINT NOT NULL,
              updated_at        BIGINT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_market_experts_slug "
            "ON market_experts(slug)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_market_experts_scene "
            "ON market_experts(scene)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_market_experts_rank "
            "ON market_experts(sort_weight, install_count)"
        )


def _rename_legacy_cron_schedule_column(db: DatabasePool) -> None:
    """Rename pre-squash ``cron_jobs.trigger`` to ``schedule_spec``.

    Current inserts and reads use ``schedule_spec``. Databases created before
    that rename kept the old column, so cron creation failed with
    "no column named schedule_spec" even after later columns were added.
    """
    cols = _table_columns(db, "cron_jobs")
    if "trigger" not in cols:
        return
    if "schedule_spec" not in cols:
        with db.connect() as conn:
            conn.execute('ALTER TABLE cron_jobs RENAME COLUMN "trigger" TO schedule_spec')
        return
    with db.connect() as conn:
        conn.execute(
            'UPDATE cron_jobs SET schedule_spec = "trigger" '
            "WHERE schedule_spec IS NULL OR schedule_spec = ''"
        )
    _drop_column(db, "cron_jobs", "trigger")


def _ensure_cron_jobs_schema(db: DatabasePool) -> None:
    if not _table_exists(db, "cron_jobs"):
        return
    _rename_legacy_cron_schedule_column(db)
    _ensure_column(db, "cron_jobs", "name", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(
        db,
        "cron_jobs",
        "task_type",
        "TEXT NOT NULL DEFAULT 'agent' CHECK (task_type IN ('text', 'agent', 'script'))",
    )
    _ensure_column(
        db,
        "cron_jobs",
        "mcp_servers",
        "TEXT NOT NULL DEFAULT '[]'",
    )
    _ensure_column(
        db,
        "cron_jobs",
        "knowledge_base_ids",
        "TEXT NOT NULL DEFAULT '[]'",
    )
    # v25 (unreleased): drive-loop marker dict on every cron row.
    _ensure_column(db, "cron_jobs", "meta", "TEXT NOT NULL DEFAULT '{}'")
    _ensure_column(db, "cron_jobs", "allow_all", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(db, "cron_jobs", "script_lang", "TEXT")
    _ensure_column(db, "cron_jobs", "script_source", "TEXT")
    _ensure_column(db, "cron_jobs", "script_path", "TEXT")
    _widen_cron_task_type_check(db)


def _cell(row: Any, key: str) -> str:
    if isinstance(row, Mapping):
        if key in row:
            return str(row[key])
        return str(next(iter(row.values())))
    return str(row[0])


def _cron_task_check_sql(db: DatabasePool) -> str:
    with db.connect() as conn:
        if db.dialect == "postgresql":
            rows = conn.execute(
                "SELECT pg_get_constraintdef(oid) AS def FROM pg_constraint "
                "WHERE conrelid = 'cron_jobs'::regclass AND contype = 'c'"
            ).fetchall()
            return "\n".join(_cell(row, "def") for row in rows)
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'cron_jobs'"
        ).fetchone()
    if row is None:
        return ""
    return _cell(row, "sql")


def _widen_cron_task_type_check(db: DatabasePool) -> None:
    """Allow ``task_type='script'`` on tables created with the text/agent check."""
    if not _table_exists(db, "cron_jobs"):
        return
    if db.dialect == "postgresql":
        _widen_postgres_cron_task_check(db)
        return
    # Column names such as script_lang also contain the letters "script".
    if "'script'" in _cron_task_check_sql(db):
        return
    _rebuild_sqlite_cron_jobs(db)


def _widen_postgres_cron_task_check(db: DatabasePool) -> None:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT conname, pg_get_constraintdef(oid) AS def FROM pg_constraint "
            "WHERE conrelid = 'cron_jobs'::regclass AND contype = 'c'"
        ).fetchall()
        has_script = False
        for row in rows:
            definition = _cell(row, "def")
            if "task_type" not in definition:
                continue
            if "'script'" in definition:
                has_script = True
                continue
            name = row["conname"] if isinstance(row, Mapping) else row[0]
            conn.execute(f'ALTER TABLE cron_jobs DROP CONSTRAINT "{name}"')
        if has_script:
            return
        conn.execute(
            "ALTER TABLE cron_jobs ADD CONSTRAINT cron_jobs_task_type_check "
            "CHECK (task_type IN ('text', 'agent', 'script'))"
        )


def _rebuild_sqlite_cron_jobs(db: DatabasePool) -> None:
    columns = _table_columns(db, "cron_jobs")
    select = ", ".join(name for name in _CRON_JOBS_COLUMNS if name in columns)
    with db.transaction() as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("ALTER TABLE cron_jobs RENAME TO cron_jobs_legacy")
        conn.execute(
            """
            CREATE TABLE cron_jobs (
              id              INTEGER PRIMARY KEY AUTOINCREMENT,
              cron_id         TEXT NOT NULL UNIQUE,
              name            TEXT NOT NULL DEFAULT '',
              agent_id        TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
              user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              schedule_spec   TEXT NOT NULL,
              prompt          TEXT NOT NULL,
              session_key     TEXT NOT NULL,
              model           TEXT,
              fresh_thread    INTEGER NOT NULL DEFAULT 0,
              task_type       TEXT NOT NULL DEFAULT 'agent'
                              CHECK (task_type IN ('text', 'agent', 'script')),
              mcp_servers     TEXT NOT NULL DEFAULT '[]',
              knowledge_base_ids TEXT NOT NULL DEFAULT '[]',
              allow_all       INTEGER NOT NULL DEFAULT 0,
              script_lang     TEXT,
              script_source   TEXT,
              script_path     TEXT,
              meta            TEXT NOT NULL DEFAULT '{}',
              enabled         INTEGER NOT NULL DEFAULT 1,
              last_run_at     INTEGER,
              last_status     TEXT,
              last_error      TEXT,
              run_lease_owner TEXT,
              run_lease_token TEXT,
              run_lease_until INTEGER,
              created_at      INTEGER NOT NULL,
              updated_at      INTEGER NOT NULL
            )
            """
        )
        conn.execute(f"INSERT INTO cron_jobs ({select}) SELECT {select} FROM cron_jobs_legacy")
        conn.execute("DROP TABLE cron_jobs_legacy")
        conn.execute("PRAGMA foreign_keys = ON")


_CRON_JOBS_COLUMNS = (
    "id",
    "cron_id",
    "name",
    "agent_id",
    "user_id",
    "schedule_spec",
    "prompt",
    "session_key",
    "model",
    "fresh_thread",
    "task_type",
    "mcp_servers",
    "knowledge_base_ids",
    "allow_all",
    "script_lang",
    "script_source",
    "script_path",
    "meta",
    "enabled",
    "last_run_at",
    "last_status",
    "last_error",
    "run_lease_owner",
    "run_lease_token",
    "run_lease_until",
    "created_at",
    "updated_at",
)


def _collapse_legacy_agent_welcome_columns(db: DatabasePool) -> None:
    """Fold welcome_message_zh/en into a single instance-owned welcome_message."""
    if not _table_exists(db, "agents"):
        return
    if db.dialect == "postgresql":
        with db.connect() as conn:
            conn.execute("ALTER TABLE agents ADD COLUMN IF NOT EXISTS welcome_message TEXT")
    else:
        _ensure_column(db, "agents", "welcome_message", "TEXT")
    cols = _table_columns(db, "agents")
    has_zh = "welcome_message_zh" in cols
    has_en = "welcome_message_en" in cols
    if not has_zh and not has_en:
        return
    select_cols = ["agent_id", "welcome_message"]
    if has_zh:
        select_cols.append("welcome_message_zh")
    if has_en:
        select_cols.append("welcome_message_en")
    with db.transaction() as conn:
        rows = conn.execute(f"SELECT {', '.join(select_cols)} FROM agents").fetchall()
        for row in rows:
            current = str(row["welcome_message"] or "").strip()
            if current:
                continue
            zh = str(row["welcome_message_zh"] or "").strip() if has_zh else ""
            en = str(row["welcome_message_en"] or "").strip() if has_en else ""
            picked = zh or en
            if not picked:
                continue
            conn.execute(
                "UPDATE agents SET welcome_message = ? WHERE agent_id = ?",
                (picked, row["agent_id"]),
            )
    _drop_column(db, "agents", "welcome_message_zh")
    _drop_column(db, "agents", "welcome_message_en")


def _backfill_agent_profile_from_config(db: DatabasePool) -> None:
    """Copy display metadata out of ``config_json`` into first-class columns."""
    if not _table_exists(db, "agents"):
        return
    cols = _table_columns(db, "agents")
    if "icon_name" not in cols:
        return
    from octop.infra.agents.settings.profile import (  # noqa: PLC0415
        PROFILE_CONFIG_KEYS,
        extract_profile_from_config,
        parse_config_json,
        strip_profile_config,
    )

    profile_columns = (
        "color",
        "icon_name",
        "icon_url",
        "skill_package_ids",
        "published_expert_id",
        "welcome_message",
        "knowledge_base_ids",
        "mcp_servers",
    )
    present = [column for column in profile_columns if column in cols]
    select_cols = ["agent_id", "template_name", *present, "config_json"]

    with db.transaction() as conn:
        rows = conn.execute(f"SELECT {', '.join(select_cols)} FROM agents").fetchall()
        for row in rows:
            cfg = parse_config_json(row["config_json"])
            if not cfg:
                continue
            profile = extract_profile_from_config(cfg)
            needs_strip = any(key in cfg for key in PROFILE_CONFIG_KEYS)
            updates: dict[str, object] = {}
            for column in present:
                if column not in profile:
                    continue
                current = row[column]
                if current is None or not str(current).strip():
                    updates[column] = profile[column]
            template = row["template_name"]
            if (template is None or not str(template).strip()) and profile.get("template_name"):
                updates["template_name"] = profile["template_name"]
            if needs_strip:
                updates["config_json"] = json.dumps(
                    strip_profile_config(cfg),
                    ensure_ascii=False,
                )
            if not updates:
                continue
            assignments = ", ".join(f"{column} = ?" for column in updates)
            params: list[object] = [*updates.values(), row["agent_id"]]
            conn.execute(
                f"UPDATE agents SET {assignments} WHERE agent_id = ?",
                params,
            )


def _integer_pk_sql(db: DatabasePool) -> str:
    if db.dialect == "postgresql":
        return "INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY"
    return "INTEGER PRIMARY KEY AUTOINCREMENT"


def _skill_packages_identity_ready(db: DatabasePool) -> bool:
    return _table_exists(db, "skill_packages") and "skill_package_id" in _table_columns(
        db, "skill_packages"
    )


def _create_skill_packages_identity_table(db: DatabasePool) -> None:
    pk = _integer_pk_sql(db)
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS skill_packages (
              id {pk},
              skill_package_id TEXT NOT NULL UNIQUE,
              name TEXT NOT NULL,
              description TEXT NOT NULL DEFAULT '',
              created_by TEXT NOT NULL,
              skill_count INTEGER NOT NULL DEFAULT 0,
              icon_name TEXT NOT NULL DEFAULT '',
              icon_url TEXT NOT NULL DEFAULT '',
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_skill_packages_name ON skill_packages(name)"
        )


def _rebuild_skill_packages_identity_schema(db: DatabasePool) -> None:
    """Give skill_packages an integer PK plus public ``skill_package_id``."""
    if _skill_packages_identity_ready(db):
        return
    if not _table_exists(db, "skill_packages"):
        _create_skill_packages_identity_table(db)
        return
    if "icon_name" not in _table_columns(db, "skill_packages"):
        _ensure_column(db, "skill_packages", "icon_name", "TEXT NOT NULL DEFAULT ''")
    if "icon_url" not in _table_columns(db, "skill_packages"):
        _ensure_column(db, "skill_packages", "icon_url", "TEXT NOT NULL DEFAULT ''")
    pk = _integer_pk_sql(db)
    with db.transaction() as conn:
        if db.dialect == "sqlite":
            conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("ALTER TABLE skill_packages RENAME TO skill_packages_legacy")
        conn.execute(
            f"""
            CREATE TABLE skill_packages (
              id {pk},
              skill_package_id TEXT NOT NULL UNIQUE,
              name TEXT NOT NULL,
              description TEXT NOT NULL DEFAULT '',
              created_by TEXT NOT NULL,
              skill_count INTEGER NOT NULL DEFAULT 0,
              icon_name TEXT NOT NULL DEFAULT '',
              icon_url TEXT NOT NULL DEFAULT '',
              created_at TEXT NOT NULL,
              updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO skill_packages(
              skill_package_id, name, description, created_by, skill_count,
              icon_name, icon_url, created_at, updated_at
            )
            SELECT id, name, description, created_by, skill_count,
              COALESCE(icon_name, ''), COALESCE(icon_url, ''), created_at, updated_at
            FROM skill_packages_legacy
            """
        )
        conn.execute("DROP TABLE skill_packages_legacy")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_skill_packages_name ON skill_packages(name)"
        )
        if db.dialect == "sqlite":
            conn.execute("PRAGMA foreign_keys = ON")


def _ensure_skill_packages_schema(db: DatabasePool) -> None:
    """Create or rebuild skill_packages to the integer-PK identity schema."""
    _rebuild_skill_packages_identity_schema(db)


def _published_experts_identity_ready(db: DatabasePool) -> bool:
    return _table_exists(db, "published_experts") and "published_expert_id" in _table_columns(
        db, "published_experts"
    )


def _create_published_experts_identity_table(db: DatabasePool) -> None:
    pk = _integer_pk_sql(db)
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS published_experts (
              id {pk},
              published_expert_id TEXT NOT NULL UNIQUE,
              slug TEXT NOT NULL,
              name TEXT NOT NULL,
              description TEXT NOT NULL DEFAULT '',
              created_by TEXT NOT NULL,
              source_agent_id TEXT,
              icon_name TEXT NOT NULL DEFAULT '',
              color TEXT NOT NULL DEFAULT '',
              created_at INTEGER NOT NULL,
              updated_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_published_experts_slug "
            "ON published_experts(slug)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_published_experts_created_by "
            "ON published_experts(created_by)"
        )


def _rebuild_published_experts_identity_schema(db: DatabasePool) -> None:
    """Give published_experts an integer PK plus public ``published_expert_id``."""
    if _published_experts_identity_ready(db):
        return
    if not _table_exists(db, "published_experts"):
        _create_published_experts_identity_table(db)
        return
    pk = _integer_pk_sql(db)
    with db.transaction() as conn:
        if db.dialect == "sqlite":
            conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("ALTER TABLE published_experts RENAME TO published_experts_legacy")
        conn.execute(
            f"""
            CREATE TABLE published_experts (
              id {pk},
              published_expert_id TEXT NOT NULL UNIQUE,
              slug TEXT NOT NULL,
              name TEXT NOT NULL,
              description TEXT NOT NULL DEFAULT '',
              created_by TEXT NOT NULL,
              source_agent_id TEXT,
              icon_name TEXT NOT NULL DEFAULT '',
              color TEXT NOT NULL DEFAULT '',
              created_at INTEGER NOT NULL,
              updated_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO published_experts(
              published_expert_id, slug, name, description, created_by,
              source_agent_id, icon_name, color, created_at, updated_at
            )
            SELECT id, slug, name, description, created_by,
              source_agent_id, COALESCE(icon_name, ''), COALESCE(color, ''),
              created_at, updated_at
            FROM published_experts_legacy
            """
        )
        conn.execute("DROP TABLE published_experts_legacy")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_published_experts_slug "
            "ON published_experts(slug)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_published_experts_created_by "
            "ON published_experts(created_by)"
        )
        if db.dialect == "sqlite":
            conn.execute("PRAGMA foreign_keys = ON")


def _ensure_published_experts_schema(db: DatabasePool) -> None:
    """Create or rebuild published_experts to the integer-PK identity schema."""
    _rebuild_published_experts_identity_schema(db)


def _relation_exists(db: DatabasePool, table: str, conn: Any | None = None) -> bool:
    def _run(cursor: Any) -> bool:
        if db.dialect == "postgresql":
            row = cursor.execute(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = current_schema() AND table_name = ?",
                (table,),
            ).fetchone()
        else:
            row = cursor.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()
        return row is not None

    if conn is not None:
        return _run(conn)
    with db.connect() as cursor:
        return _run(cursor)


def _relation_columns(db: DatabasePool, table: str) -> set[str]:
    with db.connect() as conn:
        if db.dialect == "postgresql":
            rows = conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = ?",
                (table,),
            ).fetchall()
            return {str(row["column_name"] if isinstance(row, Mapping) else row[0]) for row in rows}
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(row["name"]) for row in rows}


def _knowledge_identity_ready(db: DatabasePool) -> bool:
    if not _relation_exists(db, "knowledge_bases"):
        return False
    cols = _relation_columns(db, "knowledge_bases")
    doc_cols = (
        _relation_columns(db, "knowledge_documents")
        if _relation_exists(db, "knowledge_documents")
        else set()
    )
    return "knowledge_base_id" in cols and "document_id" in doc_cols and "path" in doc_cols


def _create_knowledge_identity_tables(db: DatabasePool) -> None:
    pk = _integer_pk_sql(db)
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS knowledge_bases (
              id {pk},
              knowledge_base_id TEXT NOT NULL UNIQUE,
              owner_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              name TEXT NOT NULL,
              description TEXT NOT NULL DEFAULT '',
              default_open INTEGER NOT NULL DEFAULT 0,
              shared INTEGER NOT NULL DEFAULT 0,
              icon_name TEXT NOT NULL DEFAULT '',
              embedding_model TEXT NOT NULL DEFAULT '',
              embedding_dim INTEGER NOT NULL DEFAULT 0,
              doc_count INTEGER NOT NULL DEFAULT 0,
              created_at INTEGER NOT NULL,
              updated_at INTEGER NOT NULL,
              UNIQUE(owner_user_id, name)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_knowledge_bases_owner ON knowledge_bases(owner_user_id)"
        )
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS knowledge_documents (
              id {pk},
              document_id TEXT NOT NULL UNIQUE,
              kb_id TEXT NOT NULL REFERENCES knowledge_bases(knowledge_base_id) ON DELETE CASCADE,
              path TEXT NOT NULL,
              filename TEXT NOT NULL,
              is_dir INTEGER NOT NULL DEFAULT 0,
              content_type TEXT NOT NULL,
              byte_size INTEGER NOT NULL,
              content_hash TEXT NOT NULL DEFAULT '',
              status TEXT NOT NULL DEFAULT 'pending',
              error_message TEXT NOT NULL DEFAULT '',
              chunk_count INTEGER NOT NULL DEFAULT 0,
              created_at INTEGER NOT NULL,
              updated_at INTEGER NOT NULL,
              UNIQUE(kb_id, path)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_knowledge_documents_kb ON knowledge_documents(kb_id)"
        )


def _rebuild_knowledge_identity_schema(db: DatabasePool) -> None:
    """Give knowledge tables integer PKs + public string ids; add document folders."""
    if _knowledge_identity_ready(db):
        return
    if not _relation_exists(db, "knowledge_bases"):
        _create_knowledge_identity_tables(db)
        return
    pk = _integer_pk_sql(db)
    with db.transaction() as conn:
        if db.dialect == "sqlite":
            conn.execute("PRAGMA foreign_keys = OFF")
        if _relation_exists(db, "knowledge_base_members", conn):
            conn.execute("DROP TABLE knowledge_base_members")
        conn.execute("ALTER TABLE knowledge_bases RENAME TO knowledge_bases_legacy")
        if _relation_exists(db, "knowledge_documents", conn):
            conn.execute("ALTER TABLE knowledge_documents RENAME TO knowledge_documents_legacy")
        else:
            conn.execute(
                """
                CREATE TABLE knowledge_documents_legacy (
                  id TEXT PRIMARY KEY,
                  kb_id TEXT NOT NULL,
                  filename TEXT NOT NULL,
                  content_type TEXT NOT NULL,
                  byte_size INTEGER NOT NULL,
                  content_hash TEXT NOT NULL DEFAULT '',
                  status TEXT NOT NULL DEFAULT 'pending',
                  error_message TEXT NOT NULL DEFAULT '',
                  chunk_count INTEGER NOT NULL DEFAULT 0,
                  created_at INTEGER NOT NULL,
                  updated_at INTEGER NOT NULL
                )
                """
            )
        conn.execute(
            f"""
            CREATE TABLE knowledge_bases (
              id {pk},
              knowledge_base_id TEXT NOT NULL UNIQUE,
              owner_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              name TEXT NOT NULL,
              description TEXT NOT NULL DEFAULT '',
              default_open INTEGER NOT NULL DEFAULT 0,
              shared INTEGER NOT NULL DEFAULT 0,
              icon_name TEXT NOT NULL DEFAULT '',
              embedding_model TEXT NOT NULL DEFAULT '',
              embedding_dim INTEGER NOT NULL DEFAULT 0,
              doc_count INTEGER NOT NULL DEFAULT 0,
              created_at INTEGER NOT NULL,
              updated_at INTEGER NOT NULL,
              UNIQUE(owner_user_id, name)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO knowledge_bases(
              knowledge_base_id, owner_user_id, name, description, default_open,
              shared, icon_name, embedding_model, embedding_dim, doc_count,
              created_at, updated_at
            )
            SELECT id, owner_user_id, name, description, default_open,
              COALESCE(shared, 0), COALESCE(icon_name, ''), embedding_model,
              embedding_dim, doc_count, created_at, updated_at
            FROM knowledge_bases_legacy
            """
        )
        conn.execute(
            f"""
            CREATE TABLE knowledge_documents (
              id {pk},
              document_id TEXT NOT NULL UNIQUE,
              kb_id TEXT NOT NULL REFERENCES knowledge_bases(knowledge_base_id) ON DELETE CASCADE,
              path TEXT NOT NULL,
              filename TEXT NOT NULL,
              is_dir INTEGER NOT NULL DEFAULT 0,
              content_type TEXT NOT NULL,
              byte_size INTEGER NOT NULL,
              content_hash TEXT NOT NULL DEFAULT '',
              status TEXT NOT NULL DEFAULT 'pending',
              error_message TEXT NOT NULL DEFAULT '',
              chunk_count INTEGER NOT NULL DEFAULT 0,
              created_at INTEGER NOT NULL,
              updated_at INTEGER NOT NULL,
              UNIQUE(kb_id, path)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO knowledge_documents(
              document_id, kb_id, path, filename, is_dir, content_type, byte_size,
              content_hash, status, error_message, chunk_count, created_at, updated_at
            )
            SELECT id, kb_id, filename, filename, 0, content_type, byte_size,
              content_hash, status, error_message, chunk_count, created_at, updated_at
            FROM knowledge_documents_legacy
            """
        )
        conn.execute("DROP TABLE knowledge_documents_legacy")
        conn.execute("DROP TABLE knowledge_bases_legacy")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_knowledge_bases_owner ON knowledge_bases(owner_user_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_knowledge_documents_kb ON knowledge_documents(kb_id)"
        )
        if db.dialect == "sqlite":
            conn.execute("PRAGMA foreign_keys = ON")


def _drop_knowledge_base_members(db: DatabasePool) -> None:
    if not _relation_exists(db, "knowledge_base_members"):
        return
    with db.connect() as conn:
        conn.execute("DROP TABLE knowledge_base_members")


def _ensure_knowledge_bases_schema(db: DatabasePool) -> None:
    """Create or rebuild knowledge tables to the integer-PK identity schema."""
    _rebuild_knowledge_identity_schema(db)
    _drop_knowledge_base_members(db)
    # Schema v10: per-knowledge-base configurable document limit.
    _ensure_column(db, "knowledge_bases", "max_documents", "INTEGER NOT NULL DEFAULT 100")


def _ensure_sso_oidc_schema(db: DatabasePool) -> None:
    """Apply OIDC SSO tables and nullable password_hash (SQLite users rebuild)."""
    if _table_exists(db, "sso_providers"):
        return
    with db.connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sso_providers (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              enabled INTEGER NOT NULL DEFAULT 0,
              display_name TEXT NOT NULL DEFAULT '',
              issuer TEXT NOT NULL DEFAULT '',
              client_id TEXT NOT NULL DEFAULT '',
              client_secret_enc BLOB,
              scopes TEXT NOT NULL DEFAULT 'openid profile email',
              dashboard_origin TEXT,
              kind TEXT NOT NULL DEFAULT 'oidc',
              extra TEXT NOT NULL DEFAULT '{}',
              created_at INTEGER NOT NULL,
              updated_at INTEGER NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_sso_providers_kind ON sso_providers(kind);

            CREATE TABLE IF NOT EXISTS sso_login_states (
              state TEXT PRIMARY KEY,
              provider_id INTEGER NOT NULL REFERENCES sso_providers(id) ON DELETE CASCADE,
              nonce TEXT NOT NULL,
              code_verifier TEXT NOT NULL,
              redirect_after TEXT NOT NULL DEFAULT '/chat',
              login_code TEXT,
              user_id INTEGER,
              expires_at INTEGER NOT NULL,
              consumed_at INTEGER,
              created_at INTEGER NOT NULL
            );

            CREATE UNIQUE INDEX IF NOT EXISTS idx_sso_login_states_login_code
              ON sso_login_states(login_code) WHERE login_code IS NOT NULL;

            PRAGMA foreign_keys = OFF;

            CREATE TABLE users_new (
              id                  INTEGER PRIMARY KEY AUTOINCREMENT,
              username            TEXT NOT NULL,
              password_hash       TEXT,
              role                TEXT NOT NULL,
              display_name        TEXT,
              disabled            INTEGER NOT NULL DEFAULT 0,
              locale              TEXT NOT NULL DEFAULT 'zh',
              created_at          INTEGER NOT NULL,
              login_failed_count  INTEGER NOT NULL DEFAULT 0,
              login_locked_until  INTEGER NOT NULL DEFAULT 0,
              preferences_json    TEXT NOT NULL DEFAULT '{}',
              email               TEXT,
              sso_provider_id     INTEGER REFERENCES sso_providers(id),
              sso_subject         TEXT,
              permissions         TEXT NOT NULL DEFAULT '[]'
            );

            INSERT INTO users_new (
              id,
              username,
              password_hash,
              role,
              display_name,
              disabled,
              locale,
              created_at,
              login_failed_count,
              login_locked_until,
              preferences_json,
              permissions
            )
            SELECT
              id,
              username,
              password_hash,
              role,
              display_name,
              disabled,
              locale,
              created_at,
              login_failed_count,
              login_locked_until,
              preferences_json,
              '[]'
            FROM users;

            DROP TABLE users;
            ALTER TABLE users_new RENAME TO users;

            CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username ON users(username);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email
              ON users(email) WHERE email IS NOT NULL AND email != '';
            CREATE UNIQUE INDEX IF NOT EXISTS idx_users_sso
              ON users(sso_provider_id, sso_subject)
              WHERE sso_provider_id IS NOT NULL AND sso_subject IS NOT NULL;

            PRAGMA foreign_keys = ON;
            """
        )


def _ensure_sso_provider_kind_schema(db: DatabasePool) -> None:
    """Add kind/extra columns and unique-kind index on existing SSO provider tables."""
    if not _table_exists(db, "sso_providers"):
        return
    _ensure_column(db, "sso_providers", "kind", "TEXT NOT NULL DEFAULT 'oidc'")
    _ensure_column(db, "sso_providers", "extra", "TEXT NOT NULL DEFAULT '{}'")
    with db.connect() as conn:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_sso_providers_kind ON sso_providers(kind)"
        )
    _ensure_user_sso_identities_schema(db)


def _ensure_user_sso_identities_schema(db: DatabasePool) -> None:
    """Create ``user_sso_identities`` and backfill from legacy ``users.sso_*`` slots."""
    if not _table_exists(db, "users") or not _table_exists(db, "sso_providers"):
        return
    if db.dialect == "postgresql":
        with db.connect() as conn, conn.transaction():
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_sso_identities (
                  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                  user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                  provider_id BIGINT NOT NULL REFERENCES sso_providers(id) ON DELETE CASCADE,
                  subject TEXT NOT NULL,
                  created_at BIGINT NOT NULL,
                  UNIQUE(user_id, provider_id),
                  UNIQUE(provider_id, subject)
                )
                """
            )
            conn.execute(
                """
                INSERT INTO user_sso_identities (user_id, provider_id, subject, created_at)
                SELECT id, sso_provider_id, sso_subject, created_at
                FROM users
                WHERE sso_provider_id IS NOT NULL AND sso_subject IS NOT NULL
                ON CONFLICT DO NOTHING
                """
            )
        return
    with db.connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS user_sso_identities (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              provider_id INTEGER NOT NULL REFERENCES sso_providers(id) ON DELETE CASCADE,
              subject TEXT NOT NULL,
              created_at INTEGER NOT NULL,
              UNIQUE(user_id, provider_id),
              UNIQUE(provider_id, subject)
            );
            INSERT OR IGNORE INTO user_sso_identities
              (user_id, provider_id, subject, created_at)
            SELECT id, sso_provider_id, sso_subject, created_at
            FROM users
            WHERE sso_provider_id IS NOT NULL AND sso_subject IS NOT NULL;
            """
        )


def _ensure_usage_attribution_schema(db: DatabasePool) -> None:
    """Add app/task attribution columns to usage_log for upgraded databases."""
    if not _table_exists(db, "usage_log"):
        return
    _ensure_column(db, "usage_log", "app_id", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(db, "usage_log", "task_id", "TEXT NOT NULL DEFAULT ''")
    with db.connect() as conn:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_usage_log_app ON usage_log(app_id, ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_usage_log_task ON usage_log(task_id)")


def _ensure_usage_cache_schema(db: DatabasePool) -> None:
    """Backfill cache-aware usage columns for upgraded and repaired databases."""
    if not _table_exists(db, "usage_log"):
        return
    token_type = "BIGINT" if db.dialect == "postgresql" else "INTEGER"
    for column in (
        "uncached_input_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
    ):
        _ensure_column(
            db,
            "usage_log",
            column,
            f"{token_type} NOT NULL DEFAULT 0",
        )
    _ensure_column(db, "usage_log", "model_calls", "INTEGER NOT NULL DEFAULT 1")
    with db.connect() as conn:
        conn.execute(
            "UPDATE usage_log SET uncached_input_tokens = input_tokens "
            "WHERE uncached_input_tokens = 0 AND input_tokens > 0 "
            "AND cache_read_tokens = 0 AND cache_write_tokens = 0"
        )


def _usage_log_has_foreign_keys(db: DatabasePool) -> bool:
    with db.connect() as conn:
        if db.dialect == "postgresql":
            rows = conn.execute(
                "SELECT conname FROM pg_constraint "
                "WHERE conrelid = 'usage_log'::regclass AND contype = 'f'"
            ).fetchall()
            return bool(rows)
        rows = conn.execute("PRAGMA foreign_key_list(usage_log)").fetchall()
        return bool(rows)


def _ensure_usage_log_preserve_history_schema(db: DatabasePool) -> None:
    """Drop CASCADE FKs on ``usage_log`` and ensure snapshot name columns exist."""
    if not _table_exists(db, "usage_log"):
        return
    if db.dialect == "postgresql":
        with db.connect() as conn, conn.transaction():
            rows = conn.execute(
                "SELECT conname FROM pg_constraint "
                "WHERE conrelid = 'usage_log'::regclass AND contype = 'f'"
            ).fetchall()
            for row in rows:
                name = row["conname"] if isinstance(row, Mapping) else row[0]
                conn.execute(f'ALTER TABLE usage_log DROP CONSTRAINT IF EXISTS "{name}"')
        _ensure_column(db, "usage_log", "agent_name", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(db, "usage_log", "username", "TEXT NOT NULL DEFAULT ''")
        with db.connect() as conn, conn.transaction():
            if _table_exists(db, "agents"):
                conn.execute(
                    "UPDATE usage_log AS u SET agent_name = COALESCE(a.name, '') "
                    "FROM agents AS a WHERE a.agent_id = u.agent_id AND u.agent_name = ''"
                )
            if _table_exists(db, "users"):
                conn.execute(
                    "UPDATE usage_log AS u SET username = COALESCE(usr.username, '') "
                    "FROM users AS usr WHERE usr.id = u.user_id AND u.username = ''"
                )
        return

    cols = _table_columns(db, "usage_log")
    needs_rebuild = _usage_log_has_foreign_keys(db)
    if needs_rebuild:
        has_agent_name = "agent_name" in cols
        has_username = "username" in cols
        agent_name_expr = (
            "CASE WHEN u.agent_name <> '' THEN u.agent_name ELSE COALESCE(a.name, '') END"
            if has_agent_name
            else "COALESCE(a.name, '')"
        )
        username_expr = (
            "CASE WHEN u.username <> '' THEN u.username ELSE COALESCE(usr.username, '') END"
            if has_username
            else "COALESCE(usr.username, '')"
        )
        with db.transaction() as conn:
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("ALTER TABLE usage_log RENAME TO usage_log_legacy")
            conn.execute(
                """
                CREATE TABLE usage_log (
                  id                    INTEGER PRIMARY KEY AUTOINCREMENT,
                  ts                    INTEGER NOT NULL,
                  agent_id              TEXT NOT NULL,
                  user_id               INTEGER NOT NULL,
                  thread_id             TEXT NOT NULL DEFAULT '',
                  model                 TEXT NOT NULL DEFAULT '',
                  input_tokens          INTEGER NOT NULL DEFAULT 0,
                  uncached_input_tokens INTEGER NOT NULL DEFAULT 0,
                  cache_read_tokens     INTEGER NOT NULL DEFAULT 0,
                  cache_write_tokens    INTEGER NOT NULL DEFAULT 0,
                  output_tokens         INTEGER NOT NULL DEFAULT 0,
                  reasoning_tokens      INTEGER NOT NULL DEFAULT 0,
                  total_tokens          INTEGER NOT NULL DEFAULT 0,
                  model_calls           INTEGER NOT NULL DEFAULT 1,
                  source                TEXT NOT NULL DEFAULT 'chat',
                  agent_name            TEXT NOT NULL DEFAULT '',
                  username              TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                f"""
                INSERT INTO usage_log (
                  id, ts, agent_id, user_id, thread_id, model,
                  input_tokens, uncached_input_tokens,
                  cache_read_tokens, cache_write_tokens,
                  output_tokens, reasoning_tokens, total_tokens,
                  model_calls, source, agent_name, username
                )
                SELECT
                  u.id, u.ts, u.agent_id, u.user_id, u.thread_id, u.model,
                  u.input_tokens, u.uncached_input_tokens,
                  u.cache_read_tokens, u.cache_write_tokens,
                  u.output_tokens, u.reasoning_tokens, u.total_tokens,
                  u.model_calls, u.source,
                  {agent_name_expr},
                  {username_expr}
                FROM usage_log_legacy AS u
                LEFT JOIN agents AS a ON a.agent_id = u.agent_id
                LEFT JOIN users AS usr ON usr.id = u.user_id
                """
            )
            conn.execute("DROP TABLE usage_log_legacy")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_usage_log_ts ON usage_log(ts)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_usage_log_user ON usage_log(user_id, ts)")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_usage_log_agent ON usage_log(agent_id, ts)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_usage_log_thread ON usage_log(thread_id, ts)"
            )
            conn.execute("PRAGMA foreign_keys = ON")
        return

    _ensure_column(db, "usage_log", "agent_name", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(db, "usage_log", "username", "TEXT NOT NULL DEFAULT ''")
    with db.connect() as conn:
        if _table_exists(db, "agents"):
            conn.execute(
                "UPDATE usage_log SET agent_name = COALESCE("
                "(SELECT name FROM agents WHERE agents.agent_id = usage_log.agent_id), ''"
                ") WHERE agent_name = ''"
            )
        if _table_exists(db, "users"):
            conn.execute(
                "UPDATE usage_log SET username = COALESCE("
                "(SELECT username FROM users WHERE users.id = usage_log.user_id), ''"
                ") WHERE username = ''"
            )


def _ensure_user_invites_schema(db: DatabasePool) -> None:
    """Create ``user_invites`` when missing (clamp / repair paths)."""
    if _table_exists(db, "user_invites") or not _table_exists(db, "users"):
        return
    if db.dialect == "postgresql":
        with db.connect() as conn, conn.transaction():
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_invites (
                  id                BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                  code              TEXT NOT NULL UNIQUE,
                  created_by        BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                  note              TEXT,
                  created_at        BIGINT NOT NULL,
                  expires_at        BIGINT NOT NULL,
                  used_at           BIGINT,
                  used_by_user_id   BIGINT REFERENCES users(id) ON DELETE SET NULL,
                  revoked_at        BIGINT
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_user_invites_created_at "
                "ON user_invites(created_at DESC)"
            )
        return
    with db.connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS user_invites (
              id                INTEGER PRIMARY KEY AUTOINCREMENT,
              code              TEXT NOT NULL UNIQUE,
              created_by        INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              note              TEXT,
              created_at        INTEGER NOT NULL,
              expires_at        INTEGER NOT NULL,
              used_at           INTEGER,
              used_by_user_id   INTEGER REFERENCES users(id) ON DELETE SET NULL,
              revoked_at        INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_user_invites_created_at
              ON user_invites(created_at DESC);
            """
        )


def _ensure_user_role_schema(db: DatabasePool) -> None:
    """Role templates; users.role / user_invites.role store the template id (v18)."""
    if not _table_exists(db, "users"):
        return
    _ensure_column(db, "users", "role_name", "TEXT")
    _ensure_column(db, "users", "avatar_icon", "TEXT")
    _fold_users_user_role_id_into_role(db)
    if _table_exists(db, "user_invites"):
        _ensure_column(db, "user_invites", "role_name", "TEXT")
        _ensure_column(db, "user_invites", "role", "TEXT")
        _fold_invites_user_role_id_into_role(db)
        for column in (
            "system_role",
            "permissions",
            "workspace_root_dir",
            "token_quota",
            "max_agents",
            "user_role_id",
        ):
            _drop_column(db, "user_invites", column)
    if _table_exists(db, "access_roles"):
        with db.connect() as conn:
            conn.execute("DROP TABLE access_roles")
    if not _table_exists(db, "user_role"):
        _create_user_role_table(db)
    _ensure_column(db, "user_role", "description", "TEXT")
    _ensure_column(db, "user_role", "avatar_icon", "TEXT")
    _seed_user_roles(db)


def _fold_users_user_role_id_into_role(db: DatabasePool) -> None:
    """Promote legacy users.user_role_id into users.role, then drop the column.

    Custom template ids overwrite role; admin/user ids already match the privilege
    strings used before this fold.
    """
    if "user_role_id" not in _table_columns(db, "users"):
        return
    with db.transaction() as conn:
        conn.execute(
            "UPDATE users SET role = user_role_id "
            "WHERE user_role_id IS NOT NULL AND TRIM(user_role_id) != ''"
        )
    _drop_column(db, "users", "user_role_id")


def _fold_invites_user_role_id_into_role(db: DatabasePool) -> None:
    """Copy legacy user_invites.user_role_id into user_invites.role when empty."""
    cols = _table_columns(db, "user_invites")
    if "user_role_id" not in cols or "role" not in cols:
        return
    with db.transaction() as conn:
        conn.execute(
            "UPDATE user_invites SET role = user_role_id "
            "WHERE (role IS NULL OR TRIM(role) = '') "
            "AND user_role_id IS NOT NULL AND TRIM(user_role_id) != ''"
        )


def _create_user_role_table(db: DatabasePool) -> None:
    if db.dialect == "postgresql":
        with db.connect() as conn, conn.transaction():
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_role (
                  id              BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                  user_role_id    TEXT NOT NULL UNIQUE,
                  user_role_name  TEXT NOT NULL UNIQUE,
                  description     TEXT,
                  permissions     TEXT NOT NULL DEFAULT '[]',
                  policies        TEXT NOT NULL DEFAULT '[]',
                  avatar_icon     TEXT,
                  created_at      BIGINT NOT NULL,
                  updated_at      BIGINT NOT NULL
                )
                """
            )
        return
    with db.connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS user_role (
              id              INTEGER PRIMARY KEY AUTOINCREMENT,
              user_role_id    TEXT NOT NULL UNIQUE,
              user_role_name  TEXT NOT NULL UNIQUE,
              description     TEXT,
              permissions     TEXT NOT NULL DEFAULT '[]',
              policies        TEXT NOT NULL DEFAULT '[]',
              avatar_icon     TEXT,
              created_at      INTEGER NOT NULL,
              updated_at      INTEGER NOT NULL
            );
            """
        )


def _seed_user_roles(db: DatabasePool) -> None:
    """Ensure locked built-in admin and user role templates exist.

    Both ids are immutable product constants matching ``users.role`` values.
    Existing users are never rewritten.
    """
    if not _table_exists(db, "user_role"):
        return
    from octop.infra.users.permissions import BASELINE_PERMISSIONS

    ts = int(time.time())
    with db.connect() as conn:
        admin = conn.execute(
            "SELECT id FROM user_role WHERE user_role_id = ?",
            ("admin",),
        ).fetchone()
    if admin is None:
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO user_role("
                "user_role_id, user_role_name, permissions, policies, created_at, updated_at"
                ") VALUES ('admin', ?, '[]', '[]', ?, ?)",
                ("管理员", ts, ts),
            )
    with db.connect() as conn:
        user = conn.execute(
            "SELECT id FROM user_role WHERE user_role_id = ?",
            ("user",),
        ).fetchone()
    if user is None:
        payload = json.dumps(sorted(BASELINE_PERMISSIONS), ensure_ascii=False)
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO user_role("
                "user_role_id, user_role_name, permissions, policies, created_at, updated_at"
                ") VALUES ('user', ?, ?, '[]', ?, ?)",
                ("用户", payload, ts, ts),
            )


def _ensure_thread_message_projection_schema(db: DatabasePool) -> None:
    """Create dashboard history projection tables if missing (schema v10).

    Idempotent repair for installs that bumped ``_schema_version`` to 10 via a
    colliding parallel ``010_*.sql`` without applying the projection DDL.
    """
    if not _table_exists(db, "threads"):
        return
    if _table_exists(db, "thread_messages") and _table_exists(db, "thread_history_projection"):
        return
    if db.dialect == "postgresql":
        with db.connect() as conn, conn.transaction():
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS thread_messages (
                  id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                  thread_id TEXT NOT NULL REFERENCES threads(thread_id) ON DELETE CASCADE,
                  seq BIGINT NOT NULL,
                  message_id TEXT,
                  role TEXT NOT NULL,
                  message_json TEXT NOT NULL,
                  created_at BIGINT NOT NULL,
                  UNIQUE(thread_id, seq),
                  UNIQUE(thread_id, message_id)
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_thread_messages_thread_seq
                  ON thread_messages(thread_id, seq DESC)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS thread_history_projection (
                  thread_id TEXT PRIMARY KEY REFERENCES threads(thread_id) ON DELETE CASCADE,
                  status TEXT NOT NULL,
                  updated_at BIGINT NOT NULL,
                  error TEXT
                )
                """
            )
            conn.execute(
                """
                INSERT INTO thread_history_projection(thread_id, status, updated_at, error)
                SELECT thread_id,
                       CASE WHEN last_active > 0 OR title IS NOT NULL
                            THEN 'pending' ELSE 'ready' END,
                       EXTRACT(EPOCH FROM NOW())::BIGINT,
                       NULL
                FROM threads
                ON CONFLICT(thread_id) DO NOTHING
                """
            )
        return
    with db.connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS thread_messages (
              id            INTEGER PRIMARY KEY AUTOINCREMENT,
              thread_id     TEXT NOT NULL REFERENCES threads(thread_id) ON DELETE CASCADE,
              seq           INTEGER NOT NULL,
              message_id    TEXT,
              role          TEXT NOT NULL,
              message_json  TEXT NOT NULL,
              created_at    INTEGER NOT NULL,
              UNIQUE(thread_id, seq),
              UNIQUE(thread_id, message_id)
            );

            CREATE INDEX IF NOT EXISTS idx_thread_messages_thread_seq
              ON thread_messages(thread_id, seq DESC);

            CREATE TABLE IF NOT EXISTS thread_history_projection (
              thread_id    TEXT PRIMARY KEY REFERENCES threads(thread_id) ON DELETE CASCADE,
              status       TEXT NOT NULL,
              updated_at   INTEGER NOT NULL,
              error        TEXT
            );

            INSERT OR IGNORE INTO thread_history_projection(thread_id, status, updated_at, error)
            SELECT thread_id,
                   CASE WHEN last_active > 0 OR title IS NOT NULL THEN 'pending' ELSE 'ready' END,
                   CAST(strftime('%s', 'now') AS INTEGER),
                   NULL
            FROM threads;
            """
        )


def _ensure_trajectory_events_schema(db: DatabasePool) -> None:
    """Create trajectory_events (schema v12) and ensure thread_id ON DELETE CASCADE."""
    if not _table_exists(db, "threads"):
        return
    if db.dialect == "postgresql":
        _ensure_trajectory_events_postgresql(db)
        return
    if not _table_exists(db, "trajectory_events"):
        with db.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS trajectory_events (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  event_id TEXT NOT NULL UNIQUE,
                  agent_id TEXT NOT NULL,
                  thread_id TEXT NOT NULL REFERENCES threads(thread_id) ON DELETE CASCADE,
                  seq INTEGER NOT NULL,
                  ts REAL NOT NULL,
                  kind TEXT NOT NULL,
                  turn_id TEXT,
                  request_seq INTEGER,
                  is_error INTEGER NOT NULL DEFAULT 0,
                  summary TEXT NOT NULL DEFAULT '',
                  payload_json TEXT NOT NULL DEFAULT '{}',
                  UNIQUE (thread_id, seq)
                );
                CREATE INDEX IF NOT EXISTS idx_trajectory_events_thread_seq
                  ON trajectory_events (thread_id, seq);
                """
            )
        return
    if _sqlite_references_threads(db, "trajectory_events"):
        return
    with db.transaction() as conn:
        conn.execute("ALTER TABLE trajectory_events RENAME TO trajectory_events_legacy")
        conn.execute(
            """
            CREATE TABLE trajectory_events (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              event_id TEXT NOT NULL UNIQUE,
              agent_id TEXT NOT NULL,
              thread_id TEXT NOT NULL REFERENCES threads(thread_id) ON DELETE CASCADE,
              seq INTEGER NOT NULL,
              ts REAL NOT NULL,
              kind TEXT NOT NULL,
              turn_id TEXT,
              request_seq INTEGER,
              is_error INTEGER NOT NULL DEFAULT 0,
              summary TEXT NOT NULL DEFAULT '',
              payload_json TEXT NOT NULL DEFAULT '{}',
              UNIQUE (thread_id, seq)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO trajectory_events(
              event_id, agent_id, thread_id, seq, ts, kind, turn_id,
              request_seq, is_error, summary, payload_json
            )
            SELECT
              event_id, agent_id, thread_id, seq, ts, kind, turn_id,
              request_seq, is_error, summary, payload_json
            FROM trajectory_events_legacy
            WHERE thread_id IN (SELECT thread_id FROM threads)
            """
        )
        conn.execute("DROP TABLE trajectory_events_legacy")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_trajectory_events_thread_seq "
            "ON trajectory_events (thread_id, seq)"
        )


def _ensure_trajectory_events_postgresql(db: DatabasePool) -> None:
    with db.connect() as conn, conn.transaction():
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trajectory_events (
              id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
              event_id TEXT NOT NULL UNIQUE,
              agent_id TEXT NOT NULL,
              thread_id TEXT NOT NULL REFERENCES threads(thread_id) ON DELETE CASCADE,
              seq BIGINT NOT NULL,
              ts DOUBLE PRECISION NOT NULL,
              kind TEXT NOT NULL,
              turn_id TEXT,
              request_seq BIGINT,
              is_error INTEGER NOT NULL DEFAULT 0,
              summary TEXT NOT NULL DEFAULT '',
              payload_json TEXT NOT NULL DEFAULT '{}',
              UNIQUE (thread_id, seq)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_trajectory_events_thread_seq "
            "ON trajectory_events(thread_id, seq)"
        )
        conn.execute(
            """
            DO $$
            BEGIN
              IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'trajectory_events_thread_id_fkey'
              ) THEN
                ALTER TABLE trajectory_events
                  ADD CONSTRAINT trajectory_events_thread_id_fkey
                  FOREIGN KEY (thread_id)
                  REFERENCES threads(thread_id) ON DELETE CASCADE;
              END IF;
            END $$
            """
        )


def _ensure_connectors_v13_schema(db: DatabasePool) -> None:
    """Ensure connectors supports multiple named instances and sharing."""
    if not _table_exists(db, "connectors"):
        return
    if db.dialect == "postgresql":
        with db.connect() as conn, conn.transaction():
            conn.execute(
                "ALTER TABLE connectors DROP CONSTRAINT IF EXISTS connectors_user_id_kind_key"
            )
            conn.execute(
                "ALTER TABLE connectors ADD COLUMN IF NOT EXISTS shared INTEGER NOT NULL DEFAULT 0"
            )
            conn.execute(
                """
                WITH ranked AS (
                  SELECT id, display_name, instance_id,
                         ROW_NUMBER() OVER (
                           PARTITION BY user_id, display_name ORDER BY id
                         ) AS duplicate_number
                  FROM connectors
                  WHERE kind <> 'custom-mcp'
                )
                UPDATE connectors AS c
                SET display_name = ranked.display_name || ' (' ||
                    right(ranked.instance_id, 6) || ')'
                FROM ranked
                WHERE c.id = ranked.id AND ranked.duplicate_number > 1
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_connectors_shared "
                "ON connectors(shared) WHERE shared = 1"
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_connectors_user_display_name "
                "ON connectors(user_id, display_name) WHERE kind <> 'custom-mcp'"
            )
        return

    if "shared" in _table_columns(db, "connectors"):
        with db.connect() as conn:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_connectors_shared "
                "ON connectors(shared) WHERE shared = 1"
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_connectors_user_display_name "
                "ON connectors(user_id, display_name) WHERE kind <> 'custom-mcp'"
            )
        return

    with db.connect() as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            conn.execute("BEGIN")
            conn.execute("ALTER TABLE connectors RENAME TO connectors_legacy")
            conn.execute(
                """
                CREATE TABLE connectors (
                  id                    INTEGER PRIMARY KEY AUTOINCREMENT,
                  instance_id           TEXT NOT NULL UNIQUE,
                  user_id               INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                  kind                  TEXT NOT NULL,
                  display_name          TEXT NOT NULL,
                  status                TEXT NOT NULL DEFAULT 'active',
                  shared                INTEGER NOT NULL DEFAULT 0,
                  mcp_server_name       TEXT NOT NULL UNIQUE,
                  credential_blob       BLOB,
                  credential_expires_at INTEGER,
                  credential_rotated_at INTEGER,
                  config_json           TEXT,
                  created_at            INTEGER NOT NULL,
                  updated_at            INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                INSERT INTO connectors(
                  id, instance_id, user_id, kind, display_name, status, shared,
                  mcp_server_name, credential_blob, credential_expires_at,
                  credential_rotated_at, config_json, created_at, updated_at
                )
                SELECT
                  id, instance_id, user_id, kind,
                  CASE
                    WHEN kind = 'custom-mcp' THEN display_name
                    WHEN ROW_NUMBER() OVER (
                      PARTITION BY user_id, display_name ORDER BY id
                    ) = 1 THEN display_name
                    ELSE display_name || ' (' || substr(instance_id, -6) || ')'
                  END,
                  status, 0, mcp_server_name, credential_blob, credential_expires_at,
                  credential_rotated_at, config_json, created_at, updated_at
                FROM connectors_legacy
                """
            )
            conn.execute("DROP TABLE connectors_legacy")
            conn.execute("CREATE INDEX idx_connectors_user ON connectors(user_id)")
            conn.execute(
                "CREATE INDEX idx_connectors_shared ON connectors(shared) WHERE shared = 1"
            )
            conn.execute(
                "CREATE UNIQUE INDEX idx_connectors_user_display_name "
                "ON connectors(user_id, display_name) WHERE kind <> 'custom-mcp'"
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.execute("PRAGMA foreign_keys = ON")


_USER_POLICY_IDENTITY_COLUMNS = {
    "id",
    "policy_id",
    "user_id",
    "name",
    "enabled",
    "value",
    "created_at",
    "updated_at",
}


def _user_policies_identity_ready(db: DatabasePool) -> bool:
    return _table_exists(db, "user_policies") and _USER_POLICY_IDENTITY_COLUMNS.issubset(
        _table_columns(db, "user_policies")
    )


def _create_user_policies_table(db: DatabasePool) -> None:
    pk = _integer_pk_sql(db)
    id_type = "BIGINT" if db.dialect == "postgresql" else "INTEGER"
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS user_policies (
              id {pk},
              policy_id TEXT NOT NULL UNIQUE,
              user_id {id_type} NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              name TEXT NOT NULL,
              enabled INTEGER NOT NULL DEFAULT 1,
              value TEXT NOT NULL DEFAULT '',
              created_at INTEGER NOT NULL,
              updated_at INTEGER NOT NULL,
              UNIQUE(user_id, name)
            )
            """
        )


def _insert_user_policy_row(conn: Any, *, user_id: int, name: str, value: str, ts: int) -> None:
    conn.execute(
        """
        INSERT INTO user_policies(
          policy_id, user_id, name, enabled, value, created_at, updated_at
        )
        VALUES (?, ?, ?, 1, ?, ?, ?)
        ON CONFLICT(user_id, name) DO UPDATE SET
          enabled = 1,
          value = excluded.value,
          updated_at = excluded.updated_at
        """,
        (new_ulid(), user_id, name, value, ts, ts),
    )


def _ensure_agent_teams_schema(db: DatabasePool) -> None:
    if not _table_exists(db, "agents"):
        return
    _ensure_column(db, "agents", "kind", "TEXT NOT NULL DEFAULT 'expert'")


def _ensure_user_policy_schema(db: DatabasePool) -> None:
    if not _table_exists(db, "users"):
        return
    if _table_exists(db, "user_policies") and not _user_policies_identity_ready(db):
        _rebuild_user_policies_from_legacy_kv(db)
    if not _table_exists(db, "user_policies"):
        _create_user_policies_table(db)
    _copy_legacy_user_resource_policies(db)
    _copy_legacy_user_policy_columns(db)


def _rebuild_user_policies_from_legacy_kv(db: DatabasePool) -> None:
    cols = _table_columns(db, "user_policies")
    if "key" not in cols:
        with db.connect() as conn:
            conn.execute("DROP TABLE IF EXISTS user_policies")
        _create_user_policies_table(db)
        return
    ts = int(time.time())
    with db.connect() as conn:
        rows = conn.execute("SELECT user_id, key, value FROM user_policies").fetchall()
    legacy = [
        (int(row["user_id"]), str(row["key"]), str(row["value"]))
        for row in rows
        if row["key"] and row["value"] is not None
    ]
    with db.transaction() as conn:
        if db.dialect == "sqlite":
            conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("ALTER TABLE user_policies RENAME TO user_policies_kv_legacy")
    _create_user_policies_table(db)
    with db.transaction() as conn:
        for user_id, name, value in legacy:
            if not str(value).strip():
                continue
            _insert_user_policy_row(conn, user_id=user_id, name=name, value=value, ts=ts)
        conn.execute("DROP TABLE IF EXISTS user_policies_kv_legacy")
        if db.dialect == "sqlite":
            conn.execute("PRAGMA foreign_keys = ON")


def _copy_legacy_user_policy_columns(db: DatabasePool) -> None:
    user_columns = _table_columns(db, "users")
    ts = int(time.time())
    if "workspace_root_dir" in user_columns:
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT id, workspace_root_dir FROM users "
                "WHERE workspace_root_dir IS NOT NULL AND workspace_root_dir <> ''"
            ).fetchall()
        with db.transaction() as conn:
            for row in rows:
                _insert_user_policy_row(
                    conn,
                    user_id=int(row["id"]),
                    name="workspace_root_dir",
                    value=str(row["workspace_root_dir"]),
                    ts=ts,
                )
        _drop_column(db, "users", "workspace_root_dir")
    if "token_quota" in user_columns:
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT id, token_quota FROM users WHERE token_quota IS NOT NULL"
            ).fetchall()
        with db.transaction() as conn:
            for row in rows:
                _insert_user_policy_row(
                    conn,
                    user_id=int(row["id"]),
                    name="token_quota",
                    value=str(row["token_quota"]),
                    ts=ts,
                )
        _drop_column(db, "users", "token_quota")


def _copy_legacy_user_resource_policies(db: DatabasePool) -> None:
    if not _table_exists(db, "user_resource_policies"):
        return
    cols = _table_columns(db, "user_resource_policies")
    ts = int(time.time())
    if {"user_id", "workspace_root_dir", "token_quota"}.issubset(cols):
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT user_id, workspace_root_dir, token_quota FROM user_resource_policies"
            ).fetchall()
        with db.transaction() as conn:
            for row in rows:
                uid = int(row["user_id"])
                root = row["workspace_root_dir"]
                quota = row["token_quota"]
                if root:
                    _insert_user_policy_row(
                        conn,
                        user_id=uid,
                        name="workspace_root_dir",
                        value=str(root),
                        ts=ts,
                    )
                if quota is not None:
                    _insert_user_policy_row(
                        conn,
                        user_id=uid,
                        name="token_quota",
                        value=str(quota),
                        ts=ts,
                    )
    with db.connect() as conn:
        conn.execute("DROP TABLE IF EXISTS user_resource_policies")


def _sqlite_references_threads(db: DatabasePool, table: str) -> bool:
    with db.connect() as conn:
        rows = conn.execute(f"PRAGMA foreign_key_list({table})").fetchall()
    return any(str(row["table"]) == "threads" for row in rows)


def _ensure_thread_conversation_mode_schema(db: DatabasePool) -> None:
    if not _table_exists(db, "threads"):
        return
    _ensure_column(db, "threads", "conversation_mode", "TEXT")
    _ensure_column(db, "threads", "pending_plan_path", "TEXT")
    _ensure_column(db, "threads", "hitl_policy", "TEXT")


def _ensure_skill_copy_policy_schema(db: DatabasePool) -> None:
    if not _table_exists(db, "skill_packages"):
        return
    _ensure_column(db, "skill_packages", "copy_policy", "TEXT NOT NULL DEFAULT 'snapshot'")


def _ensure_skill_package_download_schema(db: DatabasePool) -> None:
    if not _table_exists(db, "skill_packages"):
        return
    _ensure_column(db, "skill_packages", "allow_download", "INTEGER NOT NULL DEFAULT 1")


def _ensure_skill_package_shared_schema(db: DatabasePool) -> None:
    if not _table_exists(db, "skill_packages"):
        return
    _ensure_column(db, "skill_packages", "shared", "INTEGER NOT NULL DEFAULT 0")


def _ensure_user_group_profile_schema(db: DatabasePool) -> None:
    """Enable flag and preset avatar on user groups. Idempotent."""
    if not _table_exists(db, "user_group"):
        return
    _ensure_column(db, "user_group", "enabled", "INTEGER NOT NULL DEFAULT 1")
    _ensure_column(db, "user_group", "avatar_icon", "TEXT")


def _ensure_cron_runs_schema(db: DatabasePool) -> None:
    """Scheduled-run history (v28), including fork-created legacy tables."""
    if _table_exists(db, "threads"):
        # ``source='cron'`` hides cron-opened conversations from chat history.
        _ensure_column(db, "threads", "source", "TEXT")
    if db.dialect == "postgresql":
        pk = "BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY"
        user_id = "BIGINT NOT NULL"
        stamp = "BIGINT"
    else:
        pk = "INTEGER PRIMARY KEY AUTOINCREMENT"
        user_id = "INTEGER NOT NULL"
        stamp = "INTEGER"
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS cron_runs (
              id {pk},
              run_id TEXT NOT NULL UNIQUE,
              cron_id TEXT NOT NULL,
              agent_id TEXT NOT NULL,
              user_id {user_id},
              thread_id TEXT NOT NULL DEFAULT '',
              session_key TEXT NOT NULL DEFAULT '',
              status TEXT NOT NULL,
              started_at {stamp},
              finished_at {stamp},
              summary TEXT NOT NULL DEFAULT '',
              error TEXT,
              pending_id TEXT,
              created_at {stamp} NOT NULL,
              updated_at {stamp} NOT NULL
            )
            """
        )
    # Older fork builds created ``cron_runs`` with a smaller column set
    # (name/error/no timestamps). Upgrade it in place to the shared schema.
    columns = _table_columns(db, "cron_runs")
    if "session_key" not in columns:
        _ensure_column(db, "cron_runs", "session_key", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(db, "cron_runs", "summary", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(db, "cron_runs", "pending_id", "TEXT")
        _ensure_column(db, "cron_runs", "created_at", f"{stamp} NOT NULL DEFAULT 0")
        _ensure_column(db, "cron_runs", "updated_at", f"{stamp} NOT NULL DEFAULT 0")
        with db.connect() as conn:
            conn.execute(
                "UPDATE cron_runs SET created_at = COALESCE(started_at, 0) WHERE created_at = 0"
            )
            conn.execute(
                "UPDATE cron_runs SET updated_at = COALESCE(finished_at, started_at, 0) "
                "WHERE updated_at = 0"
            )
            conn.execute("UPDATE cron_runs SET thread_id = '' WHERE thread_id IS NULL")
            conn.execute(
                "UPDATE cron_runs SET status = CASE status "
                "WHEN 'ok' THEN 'succeeded' WHEN 'error' THEN 'failed' ELSE status END"
            )
            conn.execute("UPDATE cron_runs SET summary = COALESCE(name, '') WHERE summary = ''")
    with db.connect() as conn:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cron_runs_cron ON cron_runs(cron_id, created_at DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cron_runs_thread ON cron_runs(thread_id, status)"
        )


def _ensure_hitl_pending_schema(db: DatabasePool) -> None:
    """Pending approval cards (v28). Idempotent when a database skipped the file."""
    if _table_exists(db, "hitl_pending"):
        return
    if db.dialect == "postgresql":
        pk = "BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY"
        user_id = "BIGINT NOT NULL"
        created = "DOUBLE PRECISION NOT NULL"
    else:
        pk = "INTEGER PRIMARY KEY AUTOINCREMENT"
        user_id = "INTEGER NOT NULL"
        created = "REAL NOT NULL"
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS hitl_pending (
              id {pk},
              pending_id TEXT NOT NULL UNIQUE,
              thread_id TEXT NOT NULL,
              agent_id TEXT NOT NULL,
              user_id {user_id},
              session_key TEXT NOT NULL,
              channel_type TEXT NOT NULL,
              action_requests TEXT NOT NULL,
              review_configs TEXT,
              status TEXT NOT NULL,
              ask_question_index INTEGER NOT NULL DEFAULT 0,
              ask_answers TEXT NOT NULL DEFAULT '[]',
              resume_agent_id TEXT,
              resume_thread_id TEXT,
              created_at {created}
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_hitl_pending_session "
            "ON hitl_pending(session_key, status)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_hitl_pending_thread ON hitl_pending(thread_id, status)"
        )


def _ensure_instance_lease_schema(db: DatabasePool) -> None:
    """Cron run leases and channel connection leases (v25). Idempotent."""
    until = "BIGINT" if db.dialect == "postgresql" else "INTEGER"
    if _table_exists(db, "cron_jobs"):
        _ensure_column(db, "cron_jobs", "run_lease_owner", "TEXT")
        _ensure_column(db, "cron_jobs", "run_lease_token", "TEXT")
        _ensure_column(db, "cron_jobs", "run_lease_until", until)
    if _table_exists(db, "channels"):
        _ensure_column(db, "channels", "runtime_lease_owner", "TEXT")
        _ensure_column(db, "channels", "runtime_lease_token", "TEXT")
        _ensure_column(db, "channels", "runtime_lease_until", until)
        _ensure_column(
            db,
            "channels",
            "runtime_generation",
            "INTEGER NOT NULL DEFAULT 0",
        )


def _ensure_care_generation_schema(db: DatabasePool) -> None:
    """Per-agent model, reasoning effort and deadline for proactive care (v28)."""
    if not _table_exists(db, "proactive_care_config"):
        return
    _ensure_column(db, "proactive_care_config", "model_ref", "TEXT")
    _ensure_column(db, "proactive_care_config", "reasoning_effort", "TEXT NOT NULL DEFAULT 'auto'")
    _ensure_column(
        db, "proactive_care_config", "generation_timeout_seconds", "INTEGER NOT NULL DEFAULT 30"
    )


def _ensure_connector_credential_lease_schema(db: DatabasePool) -> None:
    """Credential-rotation lease on connectors (v28). Idempotent."""
    if not _table_exists(db, "connectors"):
        return
    until = "BIGINT" if db.dialect == "postgresql" else "INTEGER"
    _ensure_column(db, "connectors", "cred_lease_owner", "TEXT")
    _ensure_column(db, "connectors", "cred_lease_token", "TEXT")
    _ensure_column(db, "connectors", "cred_lease_until", until)


def _ensure_control_blobs_schema(db: DatabasePool) -> None:
    """Profile avatars and shared file trees (plugins, published experts)."""
    if db.dialect == "postgresql":
        with db.connect() as conn, conn.transaction():
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS profile_avatars (
                  owner_kind TEXT NOT NULL,
                  owner_id TEXT NOT NULL,
                  media_type TEXT NOT NULL,
                  content BYTEA NOT NULL,
                  updated_at BIGINT NOT NULL,
                  PRIMARY KEY (owner_kind, owner_id)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS control_files (
                  namespace TEXT NOT NULL,
                  owner_id TEXT NOT NULL,
                  path TEXT NOT NULL,
                  content BYTEA NOT NULL,
                  PRIMARY KEY (namespace, owner_id, path)
                )
                """
            )
        return
    with db.connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS profile_avatars (
              owner_kind TEXT NOT NULL,
              owner_id TEXT NOT NULL,
              media_type TEXT NOT NULL,
              content BLOB NOT NULL,
              updated_at INTEGER NOT NULL,
              PRIMARY KEY (owner_kind, owner_id)
            );
            CREATE TABLE IF NOT EXISTS control_files (
              namespace TEXT NOT NULL,
              owner_id TEXT NOT NULL,
              path TEXT NOT NULL,
              content BLOB NOT NULL,
              PRIMARY KEY (namespace, owner_id, path)
            );
            """
        )


def _ensure_thread_contributed_schema(db: DatabasePool) -> None:
    """``threads.contributed`` (v25). Idempotent for SQLite, which skips the SQL file."""
    if not _table_exists(db, "threads"):
        return
    _ensure_column(db, "threads", "contributed", "INTEGER NOT NULL DEFAULT 0")


def _ensure_care_push_reply_schema(db: DatabasePool) -> None:
    """Proactive care thread/message/reply tracking on ``care_push_records``. Idempotent."""
    if not _table_exists(db, "care_push_records"):
        return
    ts_type = "BIGINT" if db.dialect == "postgresql" else "INTEGER"
    _ensure_column(db, "care_push_records", "thread_id", "TEXT")
    _ensure_column(db, "care_push_records", "message_id", "TEXT")
    _ensure_column(db, "care_push_records", "care_text", "TEXT")
    _ensure_column(db, "care_push_records", "status", "TEXT NOT NULL DEFAULT 'sent'")
    _ensure_column(db, "care_push_records", "replied_at", ts_type)
    _ensure_column(db, "care_push_records", "reply_message_id", "TEXT")
    if db.dialect == "postgresql":
        with db.connect() as conn, conn.transaction():
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_care_push_thread_status "
                "ON care_push_records(thread_id, status, pushed_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_care_push_agent_status "
                "ON care_push_records(agent_id, status, pushed_at)"
            )
        return
    with db.transaction() as conn:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_care_push_thread_status "
            "ON care_push_records(thread_id, status, pushed_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_care_push_agent_status "
            "ON care_push_records(agent_id, status, pushed_at)"
        )


_LOGIN_AUDIT_ACTIONS_SQL = (
    "'auth.login', 'auth.ldap_login', 'auth.oidc_login', 'auth.passkey_login'"
)


def _ensure_user_last_login_schema(db: DatabasePool) -> None:
    """``users.last_login_at`` (v25). Idempotent; fills blanks from login audit rows."""
    if not _table_exists(db, "users"):
        return
    _ensure_column(db, "users", "last_login_at", "INTEGER")
    if not _table_exists(db, "audit_log"):
        return
    actions = _LOGIN_AUDIT_ACTIONS_SQL
    with db.connect() as conn:
        conn.execute(
            "UPDATE users SET last_login_at = ("
            "SELECT MAX(ts) FROM audit_log "
            "WHERE actor = users.username "
            f"AND action IN ({actions})"
            ") WHERE last_login_at IS NULL AND EXISTS ("
            "SELECT 1 FROM audit_log "
            "WHERE actor = users.username "
            f"AND action IN ({actions})"
            ")"
        )


def _ensure_thread_shares_schema(db: DatabasePool) -> None:
    """Read-only conversation share links (v25). Idempotent."""
    if not _table_exists(db, "threads") or not _table_exists(db, "users"):
        return
    if not _table_exists(db, "agents"):
        return
    if db.dialect == "postgresql":
        with db.connect() as conn, conn.transaction():
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS thread_shares (
                  id          BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                  share_id    TEXT NOT NULL UNIQUE,
                  thread_id   TEXT NOT NULL REFERENCES threads(thread_id) ON DELETE CASCADE,
                  agent_id    TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
                  created_by  BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                  created_at  BIGINT NOT NULL,
                  revoked_at  BIGINT
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_thread_shares_thread ON thread_shares(thread_id)"
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_thread_shares_active_thread "
                "ON thread_shares(thread_id) WHERE revoked_at IS NULL"
            )
        return
    with db.connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS thread_shares (
              id          INTEGER PRIMARY KEY AUTOINCREMENT,
              share_id    TEXT NOT NULL UNIQUE,
              thread_id   TEXT NOT NULL REFERENCES threads(thread_id) ON DELETE CASCADE,
              agent_id    TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
              created_by  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              created_at  INTEGER NOT NULL,
              revoked_at  INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_thread_shares_thread ON thread_shares(thread_id);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_thread_shares_active_thread
              ON thread_shares(thread_id) WHERE revoked_at IS NULL;
            """
        )


def _ensure_invite_redemptions_schema(db: DatabasePool) -> None:
    """Repair v26, backfill the cumulative count, and remove legacy fields."""
    columns = _table_columns(db, "user_invites")
    if not columns:
        return
    legacy_columns = ("used_at", "used_by_user_id", "revoked_at")
    if (
        {"enabled", "max_uses", "use_count"} <= columns
        and columns.isdisjoint(legacy_columns)
        and _table_exists(db, "user_invite_redemptions")
    ):
        return
    identity = (
        "BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY"
        if db.dialect == "postgresql"
        else "INTEGER PRIMARY KEY AUTOINCREMENT"
    )
    number = "BIGINT" if db.dialect == "postgresql" else "INTEGER"
    with db.transaction() as conn:
        if db.dialect == "postgresql":
            conn.execute("LOCK TABLE user_invites IN ACCESS EXCLUSIVE MODE")
        # Check again under the write lock so concurrent upgrades backfill only once.
        columns = {
            column[0] for column in conn.execute("SELECT * FROM user_invites LIMIT 0").description
        }
        legacy_states = [
            f"{column} IS NOT NULL" for column in ("used_at", "revoked_at") if column in columns
        ]
        missing_enabled = "enabled" not in columns
        legacy_single_use = missing_enabled and bool(legacy_states)
        if missing_enabled:
            conn.execute("ALTER TABLE user_invites ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1")
        if legacy_single_use:
            conn.execute("UPDATE user_invites SET enabled = 0 WHERE " + " OR ".join(legacy_states))
        if "max_uses" not in columns:
            conn.execute(
                "ALTER TABLE user_invites ADD COLUMN max_uses INTEGER CHECK (max_uses > 0)"
            )
            if legacy_single_use:
                conn.execute("UPDATE user_invites SET max_uses = 1")
        missing_count = "use_count" not in columns
        if missing_count:
            conn.execute(
                f"ALTER TABLE user_invites ADD COLUMN use_count {number} NOT NULL DEFAULT 0 "
                "CHECK (use_count >= 0)"
            )
        conn.execute(
            f"CREATE TABLE IF NOT EXISTS user_invite_redemptions (id {identity}, "
            f"invite_id {number} NOT NULL REFERENCES user_invites(id) ON DELETE CASCADE, "
            f"user_id {number} NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE, "
            f"redeemed_at {number} NOT NULL)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_invite_redemptions_invite "
            "ON user_invite_redemptions(invite_id, redeemed_at, id)"
        )
        if {"used_at", "used_by_user_id"} <= columns:
            conn.execute(
                "INSERT INTO user_invite_redemptions(invite_id, user_id, redeemed_at) "
                "SELECT id, used_by_user_id, used_at FROM user_invites "
                "WHERE used_by_user_id IS NOT NULL AND used_at IS NOT NULL "
                "ON CONFLICT(user_id) DO NOTHING"
            )
        if missing_count:
            if legacy_single_use and "used_at" in columns:
                conn.execute("UPDATE user_invites SET use_count = 1 WHERE used_at IS NOT NULL")
            else:
                count_sql = (
                    "UPDATE user_invites SET use_count = ("
                    "SELECT COUNT(*) FROM user_invite_redemptions r WHERE r.invite_id = user_invites.id"
                    ")"
                )
                if "used_at" in columns:
                    deleted_user = "used_at IS NOT NULL"
                    if "used_by_user_id" in columns:
                        deleted_user += " AND used_by_user_id IS NULL"
                    count_sql += f" + CASE WHEN {deleted_user} THEN 1 ELSE 0 END"
                conn.execute(count_sql)
            conn.execute("UPDATE user_invites SET enabled = 0 WHERE use_count >= max_uses")
        for column in legacy_columns:
            if column in columns:
                conn.execute(f"ALTER TABLE user_invites DROP COLUMN {column}")


def _ensure_user_mfa_schema(db: DatabasePool) -> None:
    """MFA tables + users.mfa_* / password_version columns (v25). Idempotent."""
    if not _table_exists(db, "users"):
        return
    _ensure_column(db, "users", "mfa_version", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(db, "users", "mfa_failed_count", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(db, "users", "mfa_locked_until", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(db, "users", "password_version", "INTEGER NOT NULL DEFAULT 0")
    if db.dialect == "postgresql":
        with db.connect() as conn, conn.transaction():
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_totp (
                  id                  BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                  user_id             BIGINT NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
                  secret_enc          BYTEA NOT NULL,
                  verified_at         BIGINT,
                  pending_expires_at  BIGINT,
                  last_used_step      BIGINT,
                  created_at          BIGINT NOT NULL,
                  updated_at          BIGINT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_webauthn_credentials (
                  id                  BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                  credential_id       TEXT NOT NULL UNIQUE,
                  user_id             BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                  public_key          BYTEA NOT NULL,
                  user_handle         TEXT NOT NULL,
                  rp_id               TEXT NOT NULL,
                  aaguid              TEXT,
                  sign_count          BIGINT NOT NULL DEFAULT 0,
                  backup_eligible     INTEGER NOT NULL DEFAULT 0,
                  backup_state        INTEGER NOT NULL DEFAULT 0,
                  name                TEXT,
                  transports_json     TEXT NOT NULL DEFAULT '[]',
                  created_at          BIGINT NOT NULL,
                  last_used_at        BIGINT
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_user_webauthn_user_id "
                "ON user_webauthn_credentials(user_id)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_recovery_codes (
                  id                  BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                  user_id             BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                  code_hash           TEXT NOT NULL,
                  used_at             BIGINT,
                  created_at          BIGINT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_user_recovery_codes_user_id "
                "ON user_recovery_codes(user_id)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS auth_challenges (
                  id                  BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                  challenge           TEXT UNIQUE,
                  jti                 TEXT UNIQUE,
                  kind                TEXT NOT NULL,
                  user_id             BIGINT REFERENCES users(id) ON DELETE CASCADE,
                  attempts            INTEGER NOT NULL DEFAULT 0,
                  expires_at          BIGINT NOT NULL,
                  consumed_at         BIGINT,
                  created_at          BIGINT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_auth_challenges_expires_at "
                "ON auth_challenges(expires_at)"
            )
        return
    with db.connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS user_totp (
              id                  INTEGER PRIMARY KEY AUTOINCREMENT,
              user_id             INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
              secret_enc          BLOB NOT NULL,
              verified_at         INTEGER,
              pending_expires_at  INTEGER,
              last_used_step      INTEGER,
              created_at          INTEGER NOT NULL,
              updated_at          INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS user_webauthn_credentials (
              id                  INTEGER PRIMARY KEY AUTOINCREMENT,
              credential_id       TEXT NOT NULL UNIQUE,
              user_id             INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              public_key          BLOB NOT NULL,
              user_handle         TEXT NOT NULL,
              rp_id               TEXT NOT NULL,
              aaguid              TEXT,
              sign_count          INTEGER NOT NULL DEFAULT 0,
              backup_eligible     INTEGER NOT NULL DEFAULT 0,
              backup_state        INTEGER NOT NULL DEFAULT 0,
              name                TEXT,
              transports_json     TEXT NOT NULL DEFAULT '[]',
              created_at          INTEGER NOT NULL,
              last_used_at        INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_user_webauthn_user_id
              ON user_webauthn_credentials(user_id);
            CREATE TABLE IF NOT EXISTS user_recovery_codes (
              id                  INTEGER PRIMARY KEY AUTOINCREMENT,
              user_id             INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              code_hash           TEXT NOT NULL,
              used_at             INTEGER,
              created_at          INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_user_recovery_codes_user_id
              ON user_recovery_codes(user_id);
            CREATE TABLE IF NOT EXISTS auth_challenges (
              id                  INTEGER PRIMARY KEY AUTOINCREMENT,
              challenge           TEXT UNIQUE,
              jti                 TEXT UNIQUE,
              kind                TEXT NOT NULL,
              user_id             INTEGER REFERENCES users(id) ON DELETE CASCADE,
              attempts            INTEGER NOT NULL DEFAULT 0,
              expires_at          INTEGER NOT NULL,
              consumed_at         INTEGER,
              created_at          INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_auth_challenges_expires_at
              ON auth_challenges(expires_at);
            """
        )


def _ensure_knowledge_base_icon_url_schema(db: DatabasePool) -> None:
    """Optional portrait URL on knowledge bases. Idempotent."""
    if not _table_exists(db, "knowledge_bases"):
        return
    _ensure_column(db, "knowledge_bases", "icon_url", "TEXT NOT NULL DEFAULT ''")


def _ensure_bridge_icon_url_schema(db: DatabasePool) -> None:
    """Optional portrait URL on bridge connections. Idempotent."""
    if not _table_exists(db, "bridge_connections"):
        return
    _ensure_column(db, "bridge_connections", "icon_url", "TEXT NOT NULL DEFAULT ''")


def _ensure_bridge_shared_schema(db: DatabasePool) -> None:
    """Owner can share a bridge link with everyone or selected groups. Idempotent."""
    if not _table_exists(db, "bridge_connections"):
        return
    _ensure_column(db, "bridge_connections", "shared", "INTEGER NOT NULL DEFAULT 0")


def _ensure_bridge_connections_schema(db: DatabasePool) -> None:
    """Fold notes + unique display_name + auto_reconnect into unreleased v19."""
    if not _table_exists(db, "bridge_connections"):
        return
    _ensure_column(db, "bridge_connections", "notes", "TEXT")
    _ensure_column(db, "bridge_connections", "icon_name", "TEXT")
    _ensure_column(db, "bridge_connections", "auto_reconnect", "INTEGER NOT NULL DEFAULT 1")
    _ensure_column(db, "bridge_connections", "peer_client_host", "TEXT")
    # Make every (owner, display_name) unique before creating the index.
    # Empty names are filled from peer username / URL; colliding names get a suffix.
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id, owner_user_id, peer_base_url, peer_username, display_name "
            "FROM bridge_connections ORDER BY id ASC"
        ).fetchall()
    used: dict[int, set[str]] = {}
    updates: list[tuple[str, int]] = []
    for row in rows:
        owner = int(row["owner_user_id"])
        used.setdefault(owner, set())
        current = str(row["display_name"] or "").strip()
        base = (
            current
            or str(row["peer_username"] or "").strip()
            or str(row["peer_base_url"] or "").strip()
            or f"bridge-{row['id']}"
        )
        candidate = base
        n = 2
        while candidate in used[owner]:
            candidate = f"{base} ({n})"
            n += 1
        used[owner].add(candidate)
        if candidate != str(row["display_name"] or ""):
            updates.append((candidate, int(row["id"])))
    if updates:
        with db.transaction() as conn:
            for name, row_id in updates:
                conn.execute(
                    "UPDATE bridge_connections SET display_name = ? WHERE id = ?",
                    (name, row_id),
                )
    with db.connect() as conn:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_bridge_connections_owner_display "
            "ON bridge_connections(owner_user_id, display_name)"
        )


def _ensure_light_apps_schema(db: DatabasePool) -> None:
    """Create the v25 light-app tables when a DB recorded the version without them."""
    _ensure_light_app_table_visibility(db)
    has_visibility = _table_exists(db, "light_app_tables") and (
        "public_visible" in _table_columns(db, "light_app_tables")
    )
    pk = _integer_pk_sql(db)
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS light_apps (
              id {pk},
              app_id TEXT NOT NULL UNIQUE,
              agent_id TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
              owner_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              name TEXT NOT NULL,
              description TEXT NOT NULL DEFAULT '',
              row_count INTEGER NOT NULL DEFAULT 0,
              html_bytes INTEGER NOT NULL DEFAULT 0,
              data_bytes INTEGER NOT NULL DEFAULT 0,
              created_at INTEGER NOT NULL,
              updated_at INTEGER NOT NULL
            )
            """
        )
        # v25 is still unreleased: the file-size columns fold into it, and
        # the ALTERs cover databases that already recorded version 25.
        _ensure_column(db, "light_apps", "html_bytes", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(db, "light_apps", "data_bytes", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(db, "light_apps", "capabilities_json", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(db, "light_apps", "previous_html", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(db, "light_apps", "previous_html_at", "INTEGER")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_light_apps_owner ON light_apps(owner_user_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_light_apps_agent ON light_apps(agent_id)")
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS light_app_collaborators (
              id {pk},
              app_id TEXT NOT NULL REFERENCES light_apps(app_id) ON DELETE CASCADE,
              user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              permission TEXT NOT NULL DEFAULT 'view',
              created_at INTEGER NOT NULL,
              updated_at INTEGER NOT NULL,
              UNIQUE(app_id, user_id)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_collab_user "
            "ON light_app_collaborators(user_id)"
        )
        # v25 is still unreleased: the table registry folds into it, and the
        # CREATE covers databases that already recorded version 25.
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS light_app_tables (
              id {pk},
              app_id TEXT NOT NULL REFERENCES light_apps(app_id) ON DELETE CASCADE,
              table_key TEXT NOT NULL,
              label TEXT NOT NULL DEFAULT '',
              row_count INTEGER NOT NULL DEFAULT 0,
              data_bytes INTEGER NOT NULL DEFAULT 0,
              created_at INTEGER NOT NULL,
              updated_at INTEGER NOT NULL,
              UNIQUE(app_id, table_key)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_tables_app ON light_app_tables(app_id)"
        )
        # Apps created before the registry existed only have the implicit main
        # table; register it so per-table counts and totals keep working.
        if has_visibility:
            conn.execute(
                """
                INSERT INTO light_app_tables(
                  app_id, table_key, label, row_count, data_bytes, public_visible,
                  created_at, updated_at
                )
                SELECT a.app_id, 'main', '', a.row_count, a.data_bytes, 1,
                       a.created_at, a.updated_at
                FROM light_apps a
                WHERE NOT EXISTS (
                  SELECT 1 FROM light_app_tables t
                  WHERE t.app_id = a.app_id AND t.table_key = 'main'
                )
                """
            )
        else:
            conn.execute(
                """
                INSERT INTO light_app_tables(
                  app_id, table_key, label, row_count, data_bytes,
                  created_at, updated_at
                )
                SELECT a.app_id, 'main', '', a.row_count, a.data_bytes,
                       a.created_at, a.updated_at
                FROM light_apps a
                WHERE NOT EXISTS (
                  SELECT 1 FROM light_app_tables t
                  WHERE t.app_id = a.app_id AND t.table_key = 'main'
                )
                """
            )
        # v25 is still unreleased: the assistant history folds into it too.
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS light_app_assistant_messages (
              id {pk},
              app_id TEXT NOT NULL REFERENCES light_apps(app_id) ON DELETE CASCADE,
              user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              role TEXT NOT NULL,
              content TEXT NOT NULL,
              created_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_assistant "
            "ON light_app_assistant_messages(app_id, user_id, id)"
        )
        # v25 is still unreleased: data-source bindings fold into it too.
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS light_app_sources (
              id {pk},
              source_id TEXT NOT NULL UNIQUE,
              app_id TEXT NOT NULL REFERENCES light_apps(app_id) ON DELETE CASCADE,
              table_key TEXT NOT NULL,
              kind TEXT NOT NULL,
              mode TEXT NOT NULL DEFAULT 'append',
              schedule_seconds INTEGER NOT NULL DEFAULT 0,
              params_json TEXT NOT NULL DEFAULT '{{}}',
              mapping_json TEXT NOT NULL DEFAULT '{{}}',
              next_run_at INTEGER,
              fail_count INTEGER NOT NULL DEFAULT 0,
              last_run_at INTEGER,
              last_status TEXT,
              last_error TEXT,
              last_row_count INTEGER,
              created_by INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              created_at INTEGER NOT NULL,
              updated_at INTEGER NOT NULL,
              UNIQUE(app_id, table_key)
            )
            """
        )
        # ...and the auto-sync columns cover databases that already recorded 22.
        _ensure_column(db, "light_app_sources", "next_run_at", "INTEGER")
        _ensure_column(db, "light_app_sources", "fail_count", "INTEGER NOT NULL DEFAULT 0")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_sources_app ON light_app_sources(app_id)"
        )


def _ensure_upstream_column_bridge(db: DatabasePool) -> None:
    """Apply upstream 022/024 columns that a feature-branch watermark skipped.

    Upstream's own helpers run in its ``run_migrations`` tail after the merge;
    keeping them here as well makes an old feature-branch database complete
    before the merge, and is a no-op once upstream's calls are present.
    """
    if _table_exists(db, "skill_packages"):
        _ensure_column(db, "skill_packages", "shared", "INTEGER NOT NULL DEFAULT 0")
    if _table_exists(db, "knowledge_bases"):
        _ensure_column(db, "knowledge_bases", "icon_url", "TEXT NOT NULL DEFAULT ''")
    if _table_exists(db, "bridge_connections"):
        _ensure_column(db, "bridge_connections", "icon_url", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(db, "bridge_connections", "shared", "INTEGER NOT NULL DEFAULT 0")


def _ensure_user_groups_schema(db: DatabasePool) -> None:
    """Create the upstream v23 user-group tables on databases that skipped v23.

    A feature-branch database can record a version above the upstream numbering
    (its own v25–v29) while upstream's 023 was never applied. The migration loop
    skips it, so the merged build must create these tables unconditionally.
    """
    # Match upstream 023/024 exactly: BIGINT on PostgreSQL, INTEGER on SQLite.
    if db.dialect == "postgresql":
        pk = "BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY"
        int_type = "BIGINT"
    else:
        pk = "INTEGER PRIMARY KEY AUTOINCREMENT"
        int_type = "INTEGER"
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS user_group (
              id             {pk},
              user_group_id  TEXT NOT NULL UNIQUE,
              name           TEXT NOT NULL UNIQUE,
              description    TEXT,
              created_at     {int_type} NOT NULL,
              updated_at     {int_type} NOT NULL,
              enabled        INTEGER NOT NULL DEFAULT 1,
              avatar_icon    TEXT
            )
            """
        )
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS user_group_member (
              user_group_id  TEXT NOT NULL REFERENCES user_group(user_group_id) ON DELETE CASCADE,
              user_id        {int_type} NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              created_at     {int_type} NOT NULL,
              PRIMARY KEY (user_group_id, user_id)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_user_group_member_user ON user_group_member(user_id)"
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS resource_group_grant (
              resource_type  TEXT NOT NULL,
              resource_key   TEXT NOT NULL,
              user_group_id  TEXT NOT NULL REFERENCES user_group(user_group_id) ON DELETE CASCADE,
              PRIMARY KEY (resource_type, resource_key, user_group_id)
            )"""
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_resource_group_grant_group "
            "ON resource_group_grant(user_group_id)"
        )
    _ensure_column(db, "user_group", "enabled", "INTEGER NOT NULL DEFAULT 1")
    _ensure_column(db, "user_group", "avatar_icon", "TEXT")


def _ensure_light_app_row_scope(db: DatabasePool) -> None:
    """Add ``row_scope`` and its lookup index idempotently."""
    if not _table_exists(db, "light_app_tables"):
        return
    _ensure_column(db, "light_app_tables", "row_scope", "TEXT NOT NULL DEFAULT 'app'")
    if _table_exists(db, "light_app_rows"):
        with db.connect() as conn:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_light_app_rows_owner "
                "ON light_app_rows(app_id, table_key, created_by)"
            )


def _ensure_light_app_table_rules(db: DatabasePool) -> None:
    """Add the v34 ``rules_json`` column idempotently."""
    if not _table_exists(db, "light_app_tables"):
        return
    _ensure_column(db, "light_app_tables", "rules_json", "TEXT NOT NULL DEFAULT '{}'")


def _ensure_miniapp_identity_schema(db: DatabasePool, *, backfill: bool = False) -> None:
    """Add v46 ``users.kind`` and MiniApp visibility/row-owner columns.

    ADD COLUMN is not replay-safe on SQLite, so this helper is the idempotent
    path for version rewinds and for databases whose recorded version skipped
    the migration. ``backfill`` is only enabled when applying v46; the
    end-of-run repair must not keep re-attributing intentionally ownerless
    rows (for example future submission rows).
    """
    if _table_exists(db, "users"):
        _ensure_column(db, "users", "kind", "TEXT NOT NULL DEFAULT 'member'")
        with db.connect() as conn:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_users_kind ON users(kind)")
    if _table_exists(db, "light_app_tables"):
        _ensure_column(
            db,
            "light_app_tables",
            "member_visible",
            "INTEGER NOT NULL DEFAULT 0",
        )
    if not _table_exists(db, "light_app_rows"):
        return
    _ensure_column(db, "light_app_rows", "row_owner_user_id", "INTEGER")
    if backfill:
        with db.connect() as conn:
            conn.execute(
                "UPDATE light_app_rows SET row_owner_user_id = created_by "
                "WHERE row_owner_user_id IS NULL AND created_by IS NOT NULL"
            )
    with db.connect() as conn:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_rows_row_owner "
            "ON light_app_rows(app_id, table_key, row_owner_user_id)"
        )


def _ensure_app_member_schema(db: DatabasePool) -> None:
    """Add v47 collaborator lifecycle columns and member invite/join tables."""
    if _table_exists(db, "agents"):
        _ensure_column(
            db,
            "agents",
            "external_sharing_policy",
            "TEXT NOT NULL DEFAULT '{}'",
        )
    if _table_exists(db, "light_app_collaborators"):
        _ensure_column(
            db,
            "light_app_collaborators",
            "status",
            "TEXT NOT NULL DEFAULT 'active'",
        )
        _ensure_column(
            db,
            "light_app_collaborators",
            "joined_via",
            "TEXT NOT NULL DEFAULT 'share'",
        )
        _ensure_column(db, "light_app_collaborators", "invited_by", "INTEGER")
        with db.connect() as conn:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_light_app_collaborators_status "
                "ON light_app_collaborators(app_id, status)"
            )
    pk = _integer_pk_sql(db)
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS app_member_invites (
              id            {pk},
              invite_id     TEXT NOT NULL UNIQUE,
              app_id        TEXT NOT NULL REFERENCES light_apps(app_id) ON DELETE CASCADE,
              token_hash    TEXT NOT NULL UNIQUE,
              audience      TEXT NOT NULL,
              permission    TEXT NOT NULL,
              invitee_hint  TEXT NOT NULL DEFAULT '',
              expires_at    INTEGER NOT NULL,
              max_uses      INTEGER NOT NULL DEFAULT 1,
              used_count    INTEGER NOT NULL DEFAULT 0,
              host_status   TEXT NOT NULL DEFAULT 'not_required',
              created_by    INTEGER NOT NULL,
              revoked_at    INTEGER,
              created_at    INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_app_member_invites_app "
            "ON app_member_invites(app_id, created_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_app_member_invites_host "
            "ON app_member_invites(host_status)"
        )
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS app_join_codes (
              id                 {pk},
              join_code_id       TEXT NOT NULL UNIQUE,
              code_hash          TEXT NOT NULL UNIQUE,
              app_id             TEXT NOT NULL REFERENCES light_apps(app_id) ON DELETE CASCADE,
              audience           TEXT NOT NULL,
              permission         TEXT NOT NULL,
              expires_at         INTEGER NOT NULL,
              max_uses           INTEGER NOT NULL DEFAULT 1,
              used_count         INTEGER NOT NULL DEFAULT 0,
              requires_approval  INTEGER NOT NULL DEFAULT 0,
              revoked_at         INTEGER,
              created_by         INTEGER NOT NULL,
              created_at         INTEGER NOT NULL,
              bound_channel_type TEXT NOT NULL DEFAULT '',
              bound_account_key  TEXT NOT NULL DEFAULT '',
              bound_sender_id    TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_app_join_codes_app "
            "ON app_join_codes(app_id, created_at)"
        )
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS app_sessions (
              id                 {pk},
              session_id         TEXT NOT NULL UNIQUE,
              user_id            INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              scope              TEXT NOT NULL DEFAULT 'guest',
              refresh_token_hash TEXT NOT NULL UNIQUE,
              created_at         INTEGER NOT NULL,
              expires_at         INTEGER NOT NULL,
              revoked_at         INTEGER,
              last_seen_at       INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_app_sessions_user ON app_sessions(user_id, created_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_app_sessions_expires ON app_sessions(expires_at)"
        )


def _ensure_app_access_request_owners(db: DatabasePool) -> None:
    """Split the v31 request owner and add the v35 pending unique indexes."""
    if not _table_exists(db, "app_access_requests"):
        # A database can record v31 without the table (version was bumped by a
        # different build). Recreate the final shape so v35 is self-contained.
        pk = _integer_pk_sql(db)
        with db.connect() as conn:
            conn.execute(
                f"""
                CREATE TABLE app_access_requests (
                  id                  {pk},
                  request_id          TEXT NOT NULL UNIQUE,
                  app_id              TEXT REFERENCES light_apps(app_id) ON DELETE CASCADE,
                  agent_id            TEXT NOT NULL,
                  requester_user_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                  app_owner_user_id   INTEGER REFERENCES users(id) ON DELETE CASCADE,
                  agent_owner_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                  needed              TEXT NOT NULL,
                  note                TEXT NOT NULL DEFAULT '',
                  status              TEXT NOT NULL DEFAULT 'pending',
                  created_at          INTEGER NOT NULL,
                  resolved_at         INTEGER,
                  resolved_by         INTEGER REFERENCES users(id)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_app_access_requests_requester "
                "ON app_access_requests(requester_user_id, created_at)"
            )
    _ensure_column(
        db,
        "app_access_requests",
        "app_owner_user_id",
        "INTEGER REFERENCES users(id) ON DELETE CASCADE",
    )
    _ensure_column(
        db,
        "app_access_requests",
        "agent_owner_user_id",
        "INTEGER REFERENCES users(id) ON DELETE CASCADE",
    )
    columns = _table_columns(db, "app_access_requests")
    if "owner_user_id" in columns:
        with db.connect() as conn:
            if _table_exists(db, "agents"):
                conn.execute(
                    "UPDATE app_access_requests SET agent_owner_user_id = COALESCE("
                    "(SELECT user_id FROM agents "
                    "WHERE agents.agent_id = app_access_requests.agent_id), owner_user_id) "
                    "WHERE agent_owner_user_id IS NULL"
                )
            else:
                conn.execute(
                    "UPDATE app_access_requests SET agent_owner_user_id = owner_user_id "
                    "WHERE agent_owner_user_id IS NULL"
                )
            if _table_exists(db, "light_apps"):
                conn.execute(
                    "UPDATE app_access_requests SET app_owner_user_id = COALESCE("
                    "(SELECT owner_user_id FROM light_apps "
                    "WHERE light_apps.app_id = app_access_requests.app_id), owner_user_id) "
                    "WHERE app_id IS NOT NULL AND app_owner_user_id IS NULL"
                )
            else:
                conn.execute(
                    "UPDATE app_access_requests SET app_owner_user_id = owner_user_id "
                    "WHERE app_id IS NOT NULL AND app_owner_user_id IS NULL"
                )
    now = int(time.time())
    with db.connect() as conn:
        # Keep the newest pending row per target so the unique indexes can be
        # created on databases that already raced.
        conn.execute(
            "UPDATE app_access_requests SET status = 'rejected', resolved_at = ? "
            "WHERE status = 'pending' AND app_id IS NOT NULL AND id NOT IN ("
            "SELECT MAX(id) FROM app_access_requests "
            "WHERE status = 'pending' AND app_id IS NOT NULL "
            "GROUP BY requester_user_id, app_id)",
            (now,),
        )
        conn.execute(
            "UPDATE app_access_requests SET status = 'rejected', resolved_at = ? "
            "WHERE status = 'pending' AND app_id IS NULL AND id NOT IN ("
            "SELECT MAX(id) FROM app_access_requests "
            "WHERE status = 'pending' AND app_id IS NULL "
            "GROUP BY requester_user_id, agent_id)",
            (now,),
        )
        conn.execute("DROP INDEX IF EXISTS idx_app_access_requests_owner")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_app_access_requests_app_owner "
            "ON app_access_requests(app_owner_user_id, status, created_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_app_access_requests_agent_owner "
            "ON app_access_requests(agent_owner_user_id, status, created_at)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_app_access_requests_pending_app "
            "ON app_access_requests(requester_user_id, app_id) "
            "WHERE status = 'pending' AND app_id IS NOT NULL"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_app_access_requests_pending_agent "
            "ON app_access_requests(requester_user_id, agent_id) "
            "WHERE status = 'pending' AND app_id IS NULL"
        )
    _drop_column(db, "app_access_requests", "owner_user_id")


def _ensure_light_app_services_schema(db: DatabasePool) -> None:
    """Create the v36 service declaration/cache tables idempotently."""
    if not _table_exists(db, "light_apps"):
        return
    pk = _integer_pk_sql(db)
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS light_app_services (
              id                        {pk},
              service_id                TEXT NOT NULL UNIQUE,
              app_id                    TEXT NOT NULL REFERENCES light_apps(app_id) ON DELETE CASCADE,
              name                      TEXT NOT NULL,
              provider                  TEXT NOT NULL DEFAULT 'connector',
              connector_instance_id     TEXT NOT NULL,
              allowed_tools_json        TEXT NOT NULL DEFAULT '[]',
              allowed_url_prefixes_json TEXT NOT NULL DEFAULT '[]',
              request_headers_json      TEXT NOT NULL DEFAULT '{{}}',
              cache_ttl_seconds         INTEGER NOT NULL DEFAULT 300,
              max_calls_per_minute      INTEGER NOT NULL DEFAULT 30,
              public_live               INTEGER NOT NULL DEFAULT 0,
              enabled                   INTEGER NOT NULL DEFAULT 1,
              created_by                INTEGER NOT NULL REFERENCES users(id),
              created_at                INTEGER NOT NULL,
              updated_at                INTEGER NOT NULL,
              UNIQUE(app_id, name)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_services_app "
            "ON light_app_services(app_id, name)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS light_app_service_cache (
              service_id    TEXT NOT NULL REFERENCES light_app_services(service_id) ON DELETE CASCADE,
              tool          TEXT NOT NULL,
              args_hash     TEXT NOT NULL,
              response_json TEXT NOT NULL,
              expires_at    INTEGER NOT NULL,
              created_at    INTEGER NOT NULL,
              PRIMARY KEY(service_id, tool, args_hash)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_service_cache_expiry "
            "ON light_app_service_cache(expires_at)"
        )
    _ensure_column(
        db,
        "light_app_services",
        "request_headers_json",
        "TEXT NOT NULL DEFAULT '{}'",
    )


def _ensure_light_app_external_write_schema(db: DatabasePool) -> None:
    """Add v52 extension columns and the operation ledger idempotently."""
    if not _table_exists(db, "light_app_services"):
        return
    columns = (
        ("mode", "TEXT NOT NULL DEFAULT 'read'"),
        ("base_url", "TEXT NOT NULL DEFAULT ''"),
        ("extension_id", "TEXT NOT NULL DEFAULT ''"),
        ("secret_ref", "TEXT NOT NULL DEFAULT ''"),
        ("read_tools_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("write_tools_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("timeout_seconds", "INTEGER NOT NULL DEFAULT 30"),
        ("max_request_bytes", "INTEGER NOT NULL DEFAULT 65536"),
        ("max_response_bytes", "INTEGER NOT NULL DEFAULT 5242880"),
        ("idempotency_required", "INTEGER NOT NULL DEFAULT 1"),
        ("confirmation_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("allow_private_network", "INTEGER NOT NULL DEFAULT 0"),
    )
    for column, definition in columns:
        _ensure_column(db, "light_app_services", column, definition)
    pk = _integer_pk_sql(db)
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS light_app_service_operations (
              id                        {pk},
              op_id                     TEXT NOT NULL UNIQUE,
              service_id                TEXT NOT NULL
                REFERENCES light_app_services(service_id) ON DELETE CASCADE,
              app_id                    TEXT NOT NULL
                REFERENCES light_apps(app_id) ON DELETE CASCADE,
              tool                      TEXT NOT NULL,
              args_hash                 TEXT NOT NULL,
              idempotency_key           TEXT NOT NULL,
              status                    TEXT NOT NULL,
              confirmation_token_hash   TEXT NOT NULL DEFAULT '',
              confirmation_expires_at   INTEGER,
              result_json               TEXT NOT NULL DEFAULT '',
              error_code                TEXT NOT NULL DEFAULT '',
              error_message             TEXT NOT NULL DEFAULT '',
              actor_user_id             INTEGER NOT NULL
                REFERENCES users(id) ON DELETE CASCADE,
              created_at                INTEGER NOT NULL,
              updated_at                INTEGER NOT NULL,
              expires_at                INTEGER
            )
            """
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_light_app_service_operations_idem "
            "ON light_app_service_operations(service_id, tool, actor_user_id, idempotency_key) "
            "WHERE idempotency_key <> ''"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_service_operations_app "
            "ON light_app_service_operations(app_id, created_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_service_operations_status "
            "ON light_app_service_operations(status, created_at)"
        )


def _ensure_ha_leases_schema(db: DatabasePool) -> None:
    """Create v53 HA lease/state tables, team wait owner and delivery single-flight index."""
    with db.connect() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS system_job_runs ("
            "job_id TEXT PRIMARY KEY, next_due_at INTEGER NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS proactive_care_state ("
            "agent_id TEXT PRIMARY KEY, next_allowed_at INTEGER NOT NULL DEFAULT 0)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS instance_presence ("
            "instance_id TEXT PRIMARY KEY, last_seen_at INTEGER NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS job_claims ("
            "job_key TEXT PRIMARY KEY, owner_instance_id TEXT NOT NULL, "
            "lease_until INTEGER NOT NULL)"
        )
        if _table_exists(db, "external_deliveries"):
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_external_deliveries_target_delivering "
                "ON external_deliveries(target_type, target_id) WHERE status = 'delivering'"
            )
    if _table_exists(db, "team_waits"):
        _ensure_column(db, "team_waits", "owner_instance_id", "TEXT")


def _ensure_light_app_upload_sessions_schema(db: DatabasePool) -> None:
    """Create v57 DB-backed chunked upload session tables."""
    blob = "BYTEA" if db.dialect == "postgresql" else "BLOB"
    with db.connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS light_app_upload_sessions (
              upload_id      TEXT PRIMARY KEY,
              app_id         TEXT NOT NULL,
              service_id     TEXT NOT NULL,
              name           TEXT NOT NULL,
              filename       TEXT NOT NULL,
              content_type   TEXT NOT NULL,
              purpose        TEXT NOT NULL,
              size           INTEGER NOT NULL,
              actor_user_id  INTEGER NOT NULL,
              next_index     INTEGER NOT NULL DEFAULT 0,
              received       INTEGER NOT NULL DEFAULT 0,
              created_at     INTEGER NOT NULL,
              expires_at     INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_upload_sessions_created "
            "ON light_app_upload_sessions(created_at)"
        )
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS light_app_upload_chunks (
              upload_id    TEXT NOT NULL
                REFERENCES light_app_upload_sessions(upload_id) ON DELETE CASCADE,
              chunk_index  INTEGER NOT NULL,
              data         {blob} NOT NULL,
              PRIMARY KEY (upload_id, chunk_index)
            )
            """
        )


def _ensure_ha_instance_config_schema(db: DatabasePool) -> None:
    """Add v60 version/timezone metadata to instance presence rows."""
    _ensure_column(db, "instance_presence", "version", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(db, "instance_presence", "timezone", "TEXT NOT NULL DEFAULT ''")


def _ensure_agent_runtime_state_schema(db: DatabasePool) -> None:
    """Create v61 per-replica agent state and HITL wait ownership fields."""
    if not _table_exists(db, "agents"):
        return
    if "desired_state" not in _table_columns(db, "agents"):
        _ensure_column(db, "agents", "desired_state", "TEXT NOT NULL DEFAULT 'running'")
        with db.transaction() as conn:
            conn.execute("UPDATE agents SET desired_state = 'stopped' WHERE last_state = 'stopped'")
    with db.transaction() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS agent_instance_state (
              agent_id    TEXT NOT NULL,
              instance_id TEXT NOT NULL,
              state       TEXT NOT NULL,
              last_error  TEXT,
              updated_at  INTEGER NOT NULL,
              PRIMARY KEY (agent_id, instance_id)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_agent_instance_state_instance "
            "ON agent_instance_state(instance_id)"
        )
    if _table_exists(db, "hitl_pending"):
        _ensure_column(db, "hitl_pending", "owner_instance_id", "TEXT")
        _ensure_column(db, "hitl_pending", "lease_until", "INTEGER")
        with db.transaction() as conn:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_hitl_pending_owner_lease "
                "ON hitl_pending(status, lease_until)"
            )


def _ensure_channel_inbound_dedup_schema(db: DatabasePool) -> None:
    """Create v62 cross-replica inbound message idempotency ledger."""
    with db.transaction() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS channel_inbound_dedup (
              channel_id        TEXT NOT NULL,
              message_key       TEXT NOT NULL,
              status            TEXT NOT NULL,
              owner_instance_id TEXT,
              owner_token       TEXT,
              lease_until       INTEGER,
              first_seen_at     INTEGER NOT NULL,
              processed_at      INTEGER,
              expires_at        INTEGER NOT NULL,
              PRIMARY KEY (channel_id, message_key)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_channel_inbound_dedup_expires "
            "ON channel_inbound_dedup(expires_at)"
        )


def _ensure_replica_commands_schema(db: DatabasePool) -> None:
    """Create v63 cross-replica owner command queue and event relay."""
    with db.transaction() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS replica_commands (
              command_id         TEXT PRIMARY KEY,
              kind               TEXT NOT NULL,
              target_instance_id TEXT NOT NULL,
              payload_json       TEXT NOT NULL,
              status             TEXT NOT NULL,
              created_at         INTEGER NOT NULL,
              claimed_at         INTEGER,
              finished_at        INTEGER,
              expires_at         INTEGER NOT NULL,
              error              TEXT
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_replica_commands_target "
            "ON replica_commands(target_instance_id, status, created_at)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS replica_command_events (
              command_id   TEXT NOT NULL,
              seq          INTEGER NOT NULL,
              event_type   TEXT NOT NULL,
              payload_json TEXT NOT NULL,
              created_at   INTEGER NOT NULL,
              PRIMARY KEY (command_id, seq)
            )
            """
        )


def _ensure_connector_cli_state_schema(db: DatabasePool) -> None:
    """Create v64 encrypted connector CLI login-state snapshots."""
    blob = "BYTEA" if db.dialect == "postgresql" else "BLOB"
    with db.transaction() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS connector_cli_state (
              kind                TEXT NOT NULL,
              state_key           TEXT NOT NULL,
              blob                {blob} NOT NULL,
              digest              TEXT NOT NULL,
              revision            INTEGER NOT NULL DEFAULT 1,
              size_bytes          INTEGER NOT NULL DEFAULT 0,
              owner_user_id       INTEGER,
              updated_by_instance TEXT,
              updated_at          INTEGER NOT NULL,
              PRIMARY KEY (kind, state_key)
            )
            """
        )


def _ensure_cluster_metrics_schema(db: DatabasePool) -> None:
    """Create v59 cross-replica metric counters and instance snapshots."""
    value_type = "BIGINT" if db.dialect == "postgresql" else "INTEGER"
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS metric_counters (
              metric_name TEXT PRIMARY KEY,
              value       {value_type} NOT NULL DEFAULT 0,
              updated_at  INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS instance_metrics (
              instance_id   TEXT PRIMARY KEY,
              role          TEXT NOT NULL DEFAULT '',
              version       TEXT NOT NULL DEFAULT '',
              started_at    INTEGER NOT NULL DEFAULT 0,
              snapshot_json TEXT NOT NULL DEFAULT '{}',
              updated_at    INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_instance_metrics_updated "
            "ON instance_metrics(updated_at)"
        )


def _ensure_app_budget_reservations_schema(db: DatabasePool) -> None:
    """Create v58 per-app daily token-budget reservation table."""
    with db.connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS app_budget_reservations (
              reservation_id TEXT PRIMARY KEY,
              app_id         TEXT NOT NULL,
              day_start      INTEGER NOT NULL,
              tokens         INTEGER NOT NULL,
              source         TEXT NOT NULL DEFAULT '',
              task_id        TEXT NOT NULL DEFAULT '',
              created_at     INTEGER NOT NULL,
              expires_at     INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_app_budget_reservations_app_day "
            "ON app_budget_reservations(app_id, day_start, expires_at)"
        )


def _ensure_usage_rollups_schema(db: DatabasePool) -> None:
    """Create v65 maintained per-user and per-app daily usage rollups."""
    with db.transaction() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS usage_user_totals (
              user_id      INTEGER PRIMARY KEY,
              total_tokens BIGINT NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS usage_app_daily_totals (
              app_id       TEXT NOT NULL,
              day_start    INTEGER NOT NULL,
              total_tokens BIGINT NOT NULL DEFAULT 0,
              PRIMARY KEY (app_id, day_start)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO usage_user_totals(user_id, total_tokens)
            SELECT user_id, COALESCE(SUM(total_tokens), 0)
            FROM usage_log
            WHERE user_id > 0
              AND 1 = 1
            GROUP BY user_id
            ON CONFLICT(user_id) DO NOTHING
            """
        )
        conn.execute(
            """
            INSERT INTO usage_app_daily_totals(app_id, day_start, total_tokens)
            SELECT app_id,
                   (CAST(ts AS BIGINT) / 86400) * 86400,
                   COALESCE(SUM(total_tokens), 0)
            FROM usage_log
            WHERE app_id <> ''
              AND 1 = 1
            GROUP BY app_id, (CAST(ts AS BIGINT) / 86400) * 86400
            ON CONFLICT(app_id, day_start) DO NOTHING
            """
        )
        _ensure_usage_rollup_triggers_conn(conn, db.dialect)


def _ensure_usage_rollup_triggers_conn(conn: Any, dialect: str) -> None:
    """Create the usage_log -> rollup INSERT triggers (idempotent)."""
    if dialect == "postgresql":
        if _table_exists_on_conn(conn, dialect, "usage_log"):
            existing = conn.execute(
                "SELECT 1 FROM pg_trigger WHERE tgname = ? AND tgrelid = to_regclass('usage_log')",
                ("usage_log_rollup_ai",),
            ).fetchone()
            if existing is not None:
                return
        conn.execute(
            "CREATE OR REPLACE FUNCTION octop_usage_rollup_ai() RETURNS trigger "
            "LANGUAGE plpgsql AS $$BEGIN "
            "IF NEW.user_id > 0 THEN "
            "INSERT INTO usage_user_totals(user_id, total_tokens) "
            "VALUES (NEW.user_id, NEW.total_tokens) "
            "ON CONFLICT (user_id) DO UPDATE SET total_tokens = "
            "usage_user_totals.total_tokens + EXCLUDED.total_tokens; END IF; "
            "IF NEW.app_id IS NOT NULL AND NEW.app_id <> '' THEN "
            "INSERT INTO usage_app_daily_totals(app_id, day_start, total_tokens) "
            "VALUES (NEW.app_id, (CAST(NEW.ts AS BIGINT) / 86400) * 86400, "
            "NEW.total_tokens) "
            "ON CONFLICT (app_id, day_start) DO UPDATE SET total_tokens = "
            "usage_app_daily_totals.total_tokens + EXCLUDED.total_tokens; END IF; "
            "RETURN NEW; END$$"
        )
        conn.execute("DROP TRIGGER IF EXISTS usage_log_rollup_ai ON usage_log")
        conn.execute(
            "CREATE TRIGGER usage_log_rollup_ai AFTER INSERT ON usage_log "
            "FOR EACH ROW EXECUTE FUNCTION octop_usage_rollup_ai()"
        )
    else:
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS usage_log_rollup_user_ai
            AFTER INSERT ON usage_log
            WHEN NEW.user_id > 0
            BEGIN
              INSERT INTO usage_user_totals(user_id, total_tokens)
              VALUES (NEW.user_id, NEW.total_tokens)
              ON CONFLICT(user_id) DO UPDATE SET
                total_tokens = usage_user_totals.total_tokens + excluded.total_tokens;
            END
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS usage_log_rollup_app_ai
            AFTER INSERT ON usage_log
            WHEN NEW.app_id IS NOT NULL AND NEW.app_id <> ''
            BEGIN
              INSERT INTO usage_app_daily_totals(app_id, day_start, total_tokens)
              VALUES (NEW.app_id, (CAST(NEW.ts AS INTEGER) / 86400) * 86400, NEW.total_tokens)
              ON CONFLICT(app_id, day_start) DO UPDATE SET
                total_tokens = usage_app_daily_totals.total_tokens + excluded.total_tokens;
            END
            """
        )


def _table_exists_on_conn(conn: Any, dialect: str, table: str) -> bool:
    if dialect == "postgresql":
        row = conn.execute(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_name = ?",
            (table,),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
    return row is not None


def _ensure_usage_rollup_triggers(db: DatabasePool) -> None:
    """Repair triggers for databases that recorded v65 before trigger support."""
    if not _table_exists(db, "usage_log") or not _table_exists(db, "usage_user_totals"):
        return
    with db.transaction() as conn:
        _ensure_usage_rollup_triggers_conn(conn, db.dialect)


def _ensure_usage_reservations_schema(db: DatabasePool) -> None:
    """Create v56 short-lived token quota reservation table."""
    with db.connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS usage_reservations (
              reservation_id TEXT PRIMARY KEY,
              user_id        INTEGER NOT NULL,
              tokens         INTEGER NOT NULL,
              source         TEXT NOT NULL DEFAULT '',
              created_at     INTEGER NOT NULL,
              expires_at     INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_usage_reservations_user "
            "ON usage_reservations(user_id, expires_at)"
        )


def _ensure_ha_realtime_schema(db: DatabasePool) -> None:
    """Create v55 short-lived cross-replica WebSocket frame relay table."""
    pk = _integer_pk_sql(db)
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS realtime_frames (
              id                 {pk},
              origin_instance_id TEXT NOT NULL,
              target_kind        TEXT NOT NULL,
              target_key         TEXT NOT NULL,
              frame_json         TEXT NOT NULL,
              created_at         INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_realtime_frames_created ON realtime_frames(created_at)"
        )


def _ensure_global_quotas_schema(db: DatabasePool) -> None:
    """Create v54 cross-replica rate-limit hits and leased concurrency slots."""
    with db.connect() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS quota_hits ("
            "scope TEXT NOT NULL, hit_key TEXT NOT NULL, hit_at INTEGER NOT NULL)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_quota_hits_at ON quota_hits(hit_at)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_quota_hits_key_at ON quota_hits(scope, hit_key, hit_at)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS quota_slots ("
            "token TEXT PRIMARY KEY, scope TEXT NOT NULL, "
            "slot_key TEXT NOT NULL, expires_at INTEGER NOT NULL)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_quota_slots_key_expires "
            "ON quota_slots(scope, slot_key, expires_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_quota_slots_expires ON quota_slots(expires_at)"
        )


def _ensure_app_setup_plans_schema(db: DatabasePool) -> None:
    """Create the v45 setup-plan table and app link idempotently."""
    pk = _integer_pk_sql(db)
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS app_setup_plans (
              id            {pk},
              plan_id       TEXT NOT NULL UNIQUE,
              thread_id     TEXT REFERENCES threads(thread_id) ON DELETE CASCADE,
              agent_id      TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
              user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              source_path   TEXT NOT NULL,
              source_hash   TEXT NOT NULL DEFAULT '',
              report_json   TEXT NOT NULL DEFAULT '{{}}',
              table_json    TEXT NOT NULL DEFAULT '{{}}',
              name          TEXT NOT NULL DEFAULT '',
              status        TEXT NOT NULL DEFAULT 'draft',
              revision      INTEGER NOT NULL DEFAULT 1,
              app_id        TEXT REFERENCES light_apps(app_id) ON DELETE SET NULL,
              dry_run_json  TEXT NOT NULL DEFAULT '{{}}',
              result_json   TEXT NOT NULL DEFAULT '{{}}',
              error         TEXT NOT NULL DEFAULT '',
              expires_at    INTEGER,
              created_at    INTEGER NOT NULL,
              updated_at    INTEGER NOT NULL,
              confirmed_at  INTEGER,
              executed_at   INTEGER
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_app_setup_plans_thread "
            "ON app_setup_plans(thread_id, status)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_app_setup_plans_user "
            "ON app_setup_plans(user_id, created_at)"
        )
    if not _table_exists(db, "light_apps"):
        return
    _ensure_column(db, "light_apps", "setup_plan_id", "TEXT")
    with db.connect() as conn:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_light_apps_setup_plan "
            "ON light_apps(setup_plan_id) WHERE setup_plan_id IS NOT NULL"
        )


def _ensure_miniapp_im_identity_schema(db: DatabasePool) -> None:
    """Create channel binding and MiniApp access-code tables idempotently."""
    pk = _integer_pk_sql(db)
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS channel_identities (
              id                   {pk},
              channel_type         TEXT NOT NULL,
              external_subject_id  TEXT NOT NULL,
              user_id              INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              verified_at          INTEGER NOT NULL,
              created_at           INTEGER NOT NULL,
              UNIQUE(channel_type, external_subject_id)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_channel_identities_user "
            "ON channel_identities(user_id, channel_type)"
        )
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS channel_bind_codes (
              id          {pk},
              code_hash   TEXT NOT NULL UNIQUE,
              user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              expires_at  INTEGER NOT NULL,
              consumed_at INTEGER,
              created_at  INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_channel_bind_codes_expires "
            "ON channel_bind_codes(expires_at)"
        )
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS app_access_codes (
              id                 {pk},
              code_hash          TEXT NOT NULL UNIQUE,
              app_id             TEXT NOT NULL REFERENCES light_apps(app_id) ON DELETE CASCADE,
              user_id            INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              permission         TEXT NOT NULL,
              channel_type       TEXT NOT NULL DEFAULT '',
              channel_subject_id TEXT NOT NULL DEFAULT '',
              expires_at         INTEGER NOT NULL,
              consumed_at        INTEGER,
              created_at         INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_app_access_codes_user "
            "ON app_access_codes(user_id, app_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_app_access_codes_expires "
            "ON app_access_codes(expires_at)"
        )


def _ensure_miniapp_im_identity_v2_schema(db: DatabasePool) -> None:
    """Upgrade channel identities to ``(channel_type, account_key, sender_id)``.

    SQLite needs a table rebuild; PostgreSQL can rename the old column. Both
    paths are idempotent because the runner calls this for v48 and also on
    every startup to heal databases whose recorded version skipped the file.
    """
    if not _table_exists(db, "channel_identities"):
        pk = _integer_pk_sql(db)
        with db.connect() as conn:
            conn.execute(
                f"""
                CREATE TABLE channel_identities (
                  id           {pk},
                  channel_type TEXT NOT NULL,
                  account_key  TEXT NOT NULL DEFAULT '',
                  sender_id    TEXT NOT NULL,
                  user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                  verified_at  INTEGER NOT NULL,
                  created_at   INTEGER NOT NULL,
                  UNIQUE(channel_type, account_key, sender_id)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_channel_identities_user "
                "ON channel_identities(user_id, channel_type)"
            )
    else:
        columns = _table_columns(db, "channel_identities")
        if "sender_id" not in columns:
            if db.dialect == "postgresql":
                with db.transaction() as conn:
                    conn.execute(
                        "ALTER TABLE channel_identities "
                        "RENAME COLUMN external_subject_id TO sender_id"
                    )
                    conn.execute(
                        "ALTER TABLE channel_identities "
                        "ADD COLUMN account_key TEXT NOT NULL DEFAULT ''"
                    )
                    rows = conn.execute(
                        "SELECT conname FROM pg_constraint "
                        "WHERE conrelid = 'channel_identities'::regclass "
                        "AND contype = 'u'"
                    ).fetchall()
                    for row in rows:
                        name = str(row["conname"])
                        if name != "channel_identities_channel_type_account_key_sender_id_key":
                            conn.execute(f'ALTER TABLE channel_identities DROP CONSTRAINT "{name}"')
                    conn.execute(
                        "ALTER TABLE channel_identities "
                        "ADD CONSTRAINT channel_identities_channel_type_account_key_sender_id_key "
                        "UNIQUE (channel_type, account_key, sender_id)"
                    )
            else:
                pk = _integer_pk_sql(db)
                with db.transaction() as conn:
                    conn.execute("DROP TABLE IF EXISTS channel_identities_new")
                    conn.execute(
                        f"""
                        CREATE TABLE channel_identities_new (
                          id           {pk},
                          channel_type TEXT NOT NULL,
                          account_key  TEXT NOT NULL DEFAULT '',
                          sender_id    TEXT NOT NULL,
                          user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                          verified_at  INTEGER NOT NULL,
                          created_at   INTEGER NOT NULL,
                          UNIQUE(channel_type, account_key, sender_id)
                        )
                        """
                    )
                    conn.execute(
                        "INSERT INTO channel_identities_new("
                        "id, channel_type, account_key, sender_id, user_id, "
                        "verified_at, created_at"
                        ") SELECT id, channel_type, '', external_subject_id, user_id, "
                        "verified_at, created_at FROM channel_identities"
                    )
                    conn.execute("DROP TABLE channel_identities")
                    conn.execute("ALTER TABLE channel_identities_new RENAME TO channel_identities")
                with db.connect() as conn:
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_channel_identities_user "
                        "ON channel_identities(user_id, channel_type)"
                    )
        else:
            _ensure_column(
                db,
                "channel_identities",
                "account_key",
                "TEXT NOT NULL DEFAULT ''",
            )
    if _table_exists(db, "app_access_codes"):
        _ensure_column(db, "app_access_codes", "account_key", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(db, "app_access_codes", "sender_id", "TEXT NOT NULL DEFAULT ''")
    pk = _integer_pk_sql(db)
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS channel_link_codes (
              id          {pk},
              code_hash   TEXT NOT NULL UNIQUE,
              user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              app_id      TEXT NOT NULL REFERENCES light_apps(app_id) ON DELETE CASCADE,
              expires_at  INTEGER NOT NULL,
              consumed_at INTEGER,
              created_at  INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_channel_link_codes_expires "
            "ON channel_link_codes(expires_at)"
        )


def _light_app_events_has_global_unique(db: DatabasePool) -> bool:
    """Whether SQLite still enforces UNIQUE(event_id) alone (v37–v40)."""
    if not _table_exists(db, "light_app_events"):
        return False
    with db.connect() as conn:
        for index in conn.execute("PRAGMA index_list(light_app_events)").fetchall():
            if int(index["unique"] or 0) != 1:
                continue
            columns = [
                str(item["name"])
                for item in conn.execute(f"PRAGMA index_info({index['name']})").fetchall()
            ]
            if columns == ["event_id"]:
                return True
    return False


def _rebuild_light_app_events_sqlite(db: DatabasePool) -> None:
    """Rebuild v37–v40 events with the app-scoped uniqueness key."""
    pk = _integer_pk_sql(db)
    with db.transaction() as conn:
        conn.execute(
            f"""
            CREATE TABLE light_app_events_new (
              id              {pk},
              event_id        TEXT NOT NULL,
              app_id          TEXT NOT NULL REFERENCES light_apps(app_id) ON DELETE CASCADE,
              event_type      TEXT NOT NULL,
              source          TEXT NOT NULL DEFAULT '',
              summary         TEXT NOT NULL DEFAULT '',
              payload_json    TEXT NOT NULL DEFAULT '{{}}',
              created_at      INTEGER NOT NULL,
              acknowledged_at INTEGER,
              UNIQUE(app_id, event_id)
            )
            """
        )
        conn.execute(
            "INSERT OR IGNORE INTO light_app_events_new("
            "id, event_id, app_id, event_type, source, summary, payload_json, "
            "created_at, acknowledged_at"
            ") SELECT id, event_id, app_id, event_type, source, summary, payload_json, "
            "created_at, acknowledged_at FROM light_app_events"
        )
        conn.execute("DROP TABLE light_app_events")
        conn.execute("ALTER TABLE light_app_events_new RENAME TO light_app_events")


def _ensure_light_app_events_schema(db: DatabasePool) -> None:
    """Create or repair the event inbox with app-scoped idempotency (v41)."""
    if not _table_exists(db, "light_apps"):
        return
    if not _table_exists(db, "light_app_events"):
        pk = _integer_pk_sql(db)
        with db.connect() as conn:
            conn.execute(
                f"""
                CREATE TABLE light_app_events (
                  id              {pk},
                  event_id        TEXT NOT NULL,
                  app_id          TEXT NOT NULL REFERENCES light_apps(app_id) ON DELETE CASCADE,
                  event_type      TEXT NOT NULL,
                  source          TEXT NOT NULL DEFAULT '',
                  summary         TEXT NOT NULL DEFAULT '',
                  payload_json    TEXT NOT NULL DEFAULT '{{}}',
                  created_at      INTEGER NOT NULL,
                  acknowledged_at INTEGER,
                  UNIQUE(app_id, event_id)
                )
                """
            )
    elif db.dialect == "postgresql":
        with db.connect() as conn:
            conn.execute(
                "ALTER TABLE light_app_events "
                "DROP CONSTRAINT IF EXISTS light_app_events_event_id_key"
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_light_app_events_app_event "
                "ON light_app_events(app_id, event_id)"
            )
    elif _light_app_events_has_global_unique(db):
        _rebuild_light_app_events_sqlite(db)
    with db.connect() as conn:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_events_app ON light_app_events(app_id, id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_events_created "
            "ON light_app_events(created_at)"
        )


def _ensure_external_deliveries_result_schema(db: DatabasePool) -> None:
    """Add delivery result_json for databases that predate v41."""
    if _table_exists(db, "external_deliveries"):
        _ensure_column(
            db,
            "external_deliveries",
            "result_json",
            "TEXT NOT NULL DEFAULT '{}'",
        )


def _ensure_light_app_webhooks_schema(db: DatabasePool) -> None:
    """Create the v42 outbound webhook table idempotently."""
    if not (
        _table_exists(db, "light_apps")
        and _table_exists(db, "external_sources")
        and _table_exists(db, "external_subscriptions")
    ):
        return
    pk = _integer_pk_sql(db)
    blob = "BYTEA" if db.dialect == "postgresql" else "BLOB"
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS light_app_webhooks (
              id              {pk},
              webhook_id      TEXT NOT NULL UNIQUE,
              app_id          TEXT NOT NULL REFERENCES light_apps(app_id) ON DELETE CASCADE,
              name            TEXT NOT NULL,
              url             TEXT NOT NULL,
              event_types_json TEXT NOT NULL DEFAULT '[]',
              source_id       TEXT NOT NULL REFERENCES external_sources(source_id)
                              ON DELETE CASCADE,
              subscription_id TEXT NOT NULL REFERENCES external_subscriptions(subscription_id)
                              ON DELETE CASCADE,
              secret_blob     {blob},
              enabled         INTEGER NOT NULL DEFAULT 1,
              created_by      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              created_at      INTEGER NOT NULL,
              updated_at      INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_webhooks_app ON light_app_webhooks(app_id)"
        )


def _ensure_light_app_ingress_schema(db: DatabasePool) -> None:
    """Create the v43 app-owned inbound ingress table idempotently."""
    if not (
        _table_exists(db, "light_apps")
        and _table_exists(db, "external_sources")
        and _table_exists(db, "external_subscriptions")
    ):
        return
    pk = _integer_pk_sql(db)
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS light_app_ingress (
              id              {pk},
              ingress_id      TEXT NOT NULL UNIQUE,
              app_id          TEXT NOT NULL REFERENCES light_apps(app_id) ON DELETE CASCADE,
              name            TEXT NOT NULL,
              mode            TEXT NOT NULL,
              source_id       TEXT NOT NULL REFERENCES external_sources(source_id)
                              ON DELETE CASCADE,
              subscription_id TEXT NOT NULL REFERENCES external_subscriptions(subscription_id)
                              ON DELETE CASCADE,
              enabled         INTEGER NOT NULL DEFAULT 1,
              created_by      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              created_at      INTEGER NOT NULL,
              updated_at      INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_ingress_app ON light_app_ingress(app_id)"
        )


def _ensure_light_app_row_history_schema(db: DatabasePool) -> None:
    """Create the v40 row-history table idempotently."""
    if not _table_exists(db, "light_apps"):
        return
    pk = _integer_pk_sql(db)
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS light_app_row_history (
              id           {pk},
              app_id       TEXT NOT NULL REFERENCES light_apps(app_id) ON DELETE CASCADE,
              table_key    TEXT NOT NULL,
              row_id       TEXT NOT NULL,
              version      INTEGER NOT NULL,
              action       TEXT NOT NULL,
              actor        TEXT NOT NULL,
              source       TEXT NOT NULL DEFAULT '',
              before_json  TEXT,
              after_json   TEXT,
              changed_at   INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_row_history_row "
            "ON light_app_row_history(app_id, row_id, id DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_row_history_app "
            "ON light_app_row_history(app_id, changed_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_row_history_changed "
            "ON light_app_row_history(changed_at)"
        )


def _ensure_light_app_schedules_schema(db: DatabasePool) -> None:
    """Create the v38 schedule table and migrate old source intervals once."""
    if not _table_exists(db, "light_apps"):
        return
    pk = _integer_pk_sql(db)
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS light_app_schedules (
              id               {pk},
              schedule_id      TEXT NOT NULL UNIQUE,
              app_id           TEXT NOT NULL REFERENCES light_apps(app_id) ON DELETE CASCADE,
              action           TEXT NOT NULL,
              target_json      TEXT NOT NULL DEFAULT '{{}}',
              interval_seconds INTEGER NOT NULL,
              next_run_at      INTEGER NOT NULL,
              lease_until      INTEGER,
              last_run_at      INTEGER,
              last_status      TEXT NOT NULL DEFAULT '',
              last_error       TEXT NOT NULL DEFAULT '',
              failure_count    INTEGER NOT NULL DEFAULT 0,
              enabled          INTEGER NOT NULL DEFAULT 1,
              created_by       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              created_at       INTEGER NOT NULL,
              updated_at       INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_schedules_due "
            "ON light_app_schedules(enabled, next_run_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_schedules_app ON light_app_schedules(app_id)"
        )
        conn.execute(
            "DELETE FROM light_app_schedules "
            "WHERE action = 'snapshot_publication' AND id NOT IN ("
            "  SELECT MIN(id) FROM light_app_schedules "
            "  WHERE action = 'snapshot_publication' GROUP BY app_id"
            ")"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_light_app_schedules_snapshot "
            "ON light_app_schedules(app_id) WHERE action = 'snapshot_publication'"
        )
        if _table_exists(db, "light_app_sources"):
            target_expr = (
                "json_build_object('source_id', source_id)::text"
                if db.dialect == "postgresql"
                else "json_object('source_id', source_id)"
            )
            conn.execute(
                "INSERT INTO light_app_schedules("
                "schedule_id, app_id, action, target_json, interval_seconds, "
                "next_run_at, lease_until, last_run_at, last_status, last_error, "
                "failure_count, enabled, created_by, created_at, updated_at"
                ") SELECT "
                "'sch_src_' || source_id, app_id, 'sync_source', "
                f"{target_expr}, schedule_seconds, "
                "COALESCE(next_run_at, created_at), NULL, last_run_at, "
                "COALESCE(last_status, ''), COALESCE(last_error, ''), "
                "COALESCE(fail_count, 0), 1, created_by, created_at, updated_at "
                "FROM light_app_sources WHERE schedule_seconds > 0 "
                "AND NOT EXISTS (SELECT 1 FROM light_app_schedules "
                "WHERE schedule_id = 'sch_src_' || light_app_sources.source_id)"
            )


def _ensure_light_app_tasks_schema(db: DatabasePool) -> None:
    """Create the v50 MiniApp AI task table when a DB skipped the file."""
    if not _table_exists(db, "light_apps"):
        return
    pk = _integer_pk_sql(db)
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS light_app_tasks (
              id                {pk},
              task_id           TEXT NOT NULL UNIQUE,
              app_id            TEXT NOT NULL REFERENCES light_apps(app_id) ON DELETE CASCADE,
              table_key         TEXT NOT NULL DEFAULT 'main',
              row_id            TEXT NOT NULL,
              task_type         TEXT NOT NULL,
              status            TEXT NOT NULL DEFAULT 'queued',
              input_json        TEXT NOT NULL DEFAULT '{{}}',
              result_json       TEXT,
              error             TEXT NOT NULL DEFAULT '',
              actor_user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              agent_id          TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
              model_ref         TEXT NOT NULL DEFAULT '',
              thread_id         TEXT NOT NULL DEFAULT '',
              idempotency_key   TEXT NOT NULL DEFAULT '',
              attempts          INTEGER NOT NULL DEFAULT 0,
              cancel_requested  INTEGER NOT NULL DEFAULT 0,
              lease_until       INTEGER,
              created_at        INTEGER NOT NULL,
              started_at        INTEGER,
              finished_at       INTEGER
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_tasks_app_status "
            "ON light_app_tasks(app_id, status, created_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_tasks_row "
            "ON light_app_tasks(app_id, table_key, row_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_tasks_queued "
            "ON light_app_tasks(status, created_at)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_light_app_tasks_idempotency "
            "ON light_app_tasks(app_id, idempotency_key) "
            "WHERE idempotency_key <> ''"
        )


def _ensure_notifications_schema(db: DatabasePool) -> None:
    """Create the v39 dashboard notification inbox when a DB skipped the file."""
    if not _table_exists(db, "users"):
        return
    pk = _integer_pk_sql(db)
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS notifications (
              id              {pk},
              notification_id TEXT NOT NULL UNIQUE,
              user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              kind            TEXT NOT NULL,
              title           TEXT NOT NULL,
              body            TEXT NOT NULL DEFAULT '',
              path            TEXT,
              dedupe_key      TEXT,
              read_at         INTEGER,
              created_at      INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_notifications_user_created "
            "ON notifications(user_id, created_at DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_notifications_user_unread "
            "ON notifications(user_id, read_at)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_notifications_user_dedupe "
            "ON notifications(user_id, dedupe_key)"
        )


def _ensure_light_app_rows_schema(db: DatabasePool) -> None:
    """Create the v28 row store when a DB recorded the version without it."""
    if not _table_exists(db, "light_apps") or not _table_exists(db, "light_app_tables"):
        return
    pk = _integer_pk_sql(db)
    _ensure_column(db, "light_apps", "storage_version", "INTEGER NOT NULL DEFAULT 1")
    _ensure_column(db, "light_app_tables", "schema_json", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(db, "light_app_tables", "schema_version", "INTEGER NOT NULL DEFAULT 1")
    _ensure_column(db, "light_app_tables", "data_version", "INTEGER NOT NULL DEFAULT 0")
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS light_app_rows (
              id                {pk},
              row_id            TEXT NOT NULL UNIQUE,
              app_id            TEXT NOT NULL REFERENCES light_apps(app_id) ON DELETE CASCADE,
              table_key         TEXT NOT NULL,
              values_json       TEXT NOT NULL,
              version           INTEGER NOT NULL DEFAULT 1,
              source            TEXT NOT NULL DEFAULT 'manual',
              source_id         TEXT,
              source_key        TEXT,
              client_request_id TEXT,
              created_by        INTEGER,
              created_at        INTEGER NOT NULL,
              updated_at        INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_rows_page "
            "ON light_app_rows(app_id, table_key, id)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_light_app_rows_idem "
            "ON light_app_rows(app_id, client_request_id) "
            "WHERE client_request_id IS NOT NULL"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_light_app_rows_source "
            "ON light_app_rows(app_id, table_key, source_id, source_key) "
            "WHERE source_id IS NOT NULL AND source_key IS NOT NULL"
        )


def _ensure_light_app_table_visibility(db: DatabasePool) -> None:
    """Add v30 table visibility when a DB recorded the version without the migration."""
    if not _table_exists(db, "light_app_tables"):
        return
    if "public_visible" in _table_columns(db, "light_app_tables"):
        return
    _ensure_column(
        db,
        "light_app_tables",
        "public_visible",
        "INTEGER NOT NULL DEFAULT 0",
    )
    with db.connect() as conn:
        conn.execute(
            "UPDATE light_app_tables SET public_visible = "
            "CASE WHEN table_key = 'main' THEN 1 ELSE 0 END"
        )


def _ensure_light_app_publications_schema(db: DatabasePool) -> None:
    """Create the v29 public-link table when a DB recorded the version without it."""
    if not _table_exists(db, "light_apps"):
        return
    pk = _integer_pk_sql(db)
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS light_app_publications (
              id          {pk},
              app_id      TEXT NOT NULL UNIQUE REFERENCES light_apps(app_id) ON DELETE CASCADE,
              token_hash  TEXT NOT NULL UNIQUE,
              created_by  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              created_at  INTEGER NOT NULL,
              revoked_at  INTEGER,
              expires_at  INTEGER
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_light_app_publications_hash "
            "ON light_app_publications(token_hash)"
        )
    _ensure_column(db, "light_app_publications", "html_snapshot", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(db, "light_app_publications", "tables_snapshot_json", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(db, "light_app_publications", "snapshot_digest", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(db, "light_app_publications", "snapshot_at", "INTEGER")


def _ensure_miniapp_boards_schema(db: DatabasePool) -> None:
    """Create the personal workbench board table when a DB predates it."""
    if not _table_exists(db, "users"):
        return
    pk = _integer_pk_sql(db)
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS miniapp_boards (
              id            {pk},
              board_id      TEXT NOT NULL UNIQUE,
              owner_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              name          TEXT NOT NULL,
              description   TEXT NOT NULL DEFAULT '',
              layout_json   TEXT NOT NULL DEFAULT '{{"version":1,"items":[]}}',
              version       INTEGER NOT NULL DEFAULT 1,
              created_at    INTEGER NOT NULL,
              updated_at    INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_miniapp_boards_owner ON miniapp_boards(owner_user_id)"
        )


def _ensure_team_board_schema(db: DatabasePool) -> None:
    """Create the v25 team board tables when a DB recorded the version without them."""
    pk = _integer_pk_sql(db)
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS team_goals (
              id               {pk},
              goal_id          TEXT NOT NULL UNIQUE,
              team_id          TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
              title            TEXT NOT NULL,
              description      TEXT NOT NULL DEFAULT '',
              status           TEXT NOT NULL DEFAULT 'active',
              success_criteria TEXT NOT NULL DEFAULT '',
              created_by       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              created_at       INTEGER NOT NULL,
              updated_at       INTEGER NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_team_goals_team ON team_goals(team_id)")
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS team_tasks (
              id             {pk},
              task_id        TEXT NOT NULL UNIQUE,
              team_id        TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
              goal_id        TEXT REFERENCES team_goals(goal_id) ON DELETE SET NULL,
              title          TEXT NOT NULL,
              spec           TEXT NOT NULL DEFAULT '',
              assignee       TEXT REFERENCES agents(agent_id) ON DELETE SET NULL,
              status         TEXT NOT NULL DEFAULT 'proposed',
              priority       INTEGER NOT NULL DEFAULT 0,
              result_summary TEXT NOT NULL DEFAULT '',
              blocked_reason TEXT NOT NULL DEFAULT '',
              version        INTEGER NOT NULL DEFAULT 1,
              created_at     INTEGER NOT NULL,
              updated_at     INTEGER NOT NULL,
              due_at         INTEGER,
              window_start           INTEGER,
              window_end             INTEGER,
              budget_tokens          INTEGER,
              concurrency_key        TEXT,
              escalation_policy_json TEXT NOT NULL DEFAULT '{{}}',
              idempotency_key        TEXT,
              active_wait_id         TEXT
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_team_tasks_team ON team_tasks(team_id)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_team_tasks_team_status ON team_tasks(team_id, status)"
        )
        # Databases that recorded v25 with the pre-coordination team_tasks shape
        # need the new columns before the partial unique index can be created.
        for column, definition in (
            ("window_start", "INTEGER"),
            ("window_end", "INTEGER"),
            ("budget_tokens", "INTEGER"),
            ("concurrency_key", "TEXT"),
            ("escalation_policy_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("idempotency_key", "TEXT"),
            ("active_wait_id", "TEXT"),
        ):
            _ensure_column(db, "team_tasks", column, definition)
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_team_tasks_idem "
            "ON team_tasks(idempotency_key) WHERE idempotency_key IS NOT NULL"
        )
        # Durable team HITL approvals/questions. Core v28 owns the name
        # ``hitl_pending`` for IM approvals; keep the team ledger separate.
        if _table_exists(db, "hitl_pending"):
            legacy_cols = _table_columns(db, "hitl_pending")
            if "payload_json" in legacy_cols and "pending_id" not in legacy_cols:
                with suppress(Exception):
                    conn.execute("DROP INDEX IF EXISTS idx_hitl_pending_session")
                    conn.execute("DROP INDEX IF EXISTS idx_hitl_pending_task")
                    conn.execute("ALTER TABLE hitl_pending RENAME TO team_hitl_pending")
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS team_hitl_pending (
              id               {pk},
              session_key      TEXT NOT NULL,
              thread_id        TEXT,
              kind             TEXT NOT NULL,
              payload_json     TEXT NOT NULL DEFAULT '{{}}',
              created_by_agent TEXT,
              task_id          TEXT,
              status           TEXT NOT NULL DEFAULT 'pending',
              expires_at       INTEGER,
              resolved_by      TEXT,
              resolved_at      INTEGER,
              resume_token     TEXT,
              created_at       INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_team_hitl_pending_session "
            "ON team_hitl_pending(session_key, status)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_team_hitl_pending_task ON team_hitl_pending(task_id)"
        )
    _ensure_team_coordination_schema(db)
    _ensure_usage_team_scope(db)


def _ensure_team_coordination_schema(db: DatabasePool) -> None:
    """Create the team coordinator tables (docs/team-drive-v2.md §4).

    Mirrors the v25 SQL pair additions; safe to run against databases that
    recorded version 25 before these tables were folded in.
    """
    pk = _integer_pk_sql(db)
    with db.connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS team_runtime (
              team_id                TEXT NOT NULL PRIMARY KEY REFERENCES agents(agent_id) ON DELETE CASCADE,
              status                 TEXT NOT NULL DEFAULT 'idle',
              mode                   TEXT NOT NULL DEFAULT 'manual',
              goal_id                TEXT,
              active_decision_id     TEXT,
              last_event_seq         INTEGER NOT NULL DEFAULT 0,
              last_decision_at       INTEGER,
              next_heartbeat_at      INTEGER,
              heartbeat_interval_sec INTEGER NOT NULL DEFAULT 1800,
              budget_day             TEXT NOT NULL DEFAULT '',
              budget_used            INTEGER NOT NULL DEFAULT 0,
              budget_reserved        INTEGER NOT NULL DEFAULT 0,
              paused_reason          TEXT,
              version                INTEGER NOT NULL DEFAULT 1,
              created_at             INTEGER NOT NULL,
              updated_at             INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS team_events (
              id           {pk},
              event_id     TEXT NOT NULL UNIQUE,
              team_id      TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
              seq          INTEGER NOT NULL,
              type         TEXT NOT NULL,
              actor        TEXT NOT NULL DEFAULT '',
              payload_json TEXT NOT NULL DEFAULT '{{}}',
              dedupe_key   TEXT NOT NULL UNIQUE,
              decision_id  TEXT,
              created_at   INTEGER NOT NULL,
              consumed_at  INTEGER,
              UNIQUE(team_id, seq)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_team_events_team_seq ON team_events(team_id, seq)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_team_events_type "
            "ON team_events(team_id, type, created_at)"
        )
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS team_decisions (
              id                     {pk},
              decision_id            TEXT NOT NULL UNIQUE,
              team_id                TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
              trigger_event_ids_json TEXT NOT NULL DEFAULT '[]',
              mode                   TEXT NOT NULL DEFAULT 'autonomous',
              status                 TEXT NOT NULL DEFAULT 'pending',
              reason                 TEXT NOT NULL DEFAULT '',
              snapshot_hash          TEXT NOT NULL DEFAULT '',
              plan_json              TEXT,
              budget_reserved        INTEGER NOT NULL DEFAULT 0,
              cost_tokens            INTEGER NOT NULL DEFAULT 0,
              thread_id              TEXT,
              error                  TEXT,
              started_at             INTEGER,
              finished_at            INTEGER,
              created_at             INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_team_decisions_team ON team_decisions(team_id, status)"
        )
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS team_waits (
              id                     {pk},
              wait_id                TEXT NOT NULL UNIQUE,
              team_id                TEXT NOT NULL REFERENCES agents(agent_id) ON DELETE CASCADE,
              task_id                TEXT,
              kind                   TEXT NOT NULL,
              status                 TEXT NOT NULL DEFAULT 'waiting',
              due_at                 INTEGER,
              timeout_at             INTEGER,
              deadline_at            INTEGER,
              escalation_policy_json TEXT NOT NULL DEFAULT '{{}}',
              idempotency_key        TEXT NOT NULL UNIQUE,
              external_ref           TEXT,
              payload_json           TEXT NOT NULL DEFAULT '{{}}',
              attempts               INTEGER NOT NULL DEFAULT 0,
              last_attempt_at        INTEGER,
              created_at             INTEGER NOT NULL,
              settled_at             INTEGER
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_team_waits_due ON team_waits(status, due_at)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_team_waits_timeout ON team_waits(status, timeout_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_team_waits_task ON team_waits(task_id, status)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS team_task_deps (
              task_id            TEXT NOT NULL REFERENCES team_tasks(task_id) ON DELETE CASCADE,
              depends_on_task_id TEXT NOT NULL REFERENCES team_tasks(task_id) ON DELETE CASCADE,
              created_at         INTEGER NOT NULL,
              PRIMARY KEY (task_id, depends_on_task_id)
            )
            """
        )


def _ensure_usage_team_scope(db: DatabasePool) -> None:
    """Add ``usage_log.team_id`` and backfill team host rows (v2 §4.7)."""
    if not _table_exists(db, "usage_log"):
        return
    _ensure_column(db, "usage_log", "team_id", "TEXT")
    with db.connect() as conn:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_usage_log_team ON usage_log(team_id, ts)")
        if _table_exists(db, "agents"):
            conn.execute(
                "UPDATE usage_log SET team_id = agent_id "
                "WHERE team_id IS NULL AND agent_id IN "
                "(SELECT agent_id FROM agents WHERE kind = 'team')"
            )


def _ensure_goal_deliverables_schema(db: DatabasePool) -> None:
    """Create the v26 tables when a DB recorded the version without them."""
    pk = _integer_pk_sql(db)
    if not _table_exists(db, "team_goals") or not _table_exists(db, "team_tasks"):
        return
    with db.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS goal_deliverables (
              id                {pk},
              deliverable_id    TEXT NOT NULL UNIQUE,
              goal_id           TEXT NOT NULL REFERENCES team_goals(goal_id) ON DELETE CASCADE,
              title             TEXT NOT NULL,
              description       TEXT NOT NULL DEFAULT '',
              format            TEXT NOT NULL DEFAULT '',
              required          INTEGER NOT NULL DEFAULT 1,
              status            TEXT NOT NULL DEFAULT 'pending',
              task_id           TEXT REFERENCES team_tasks(task_id) ON DELETE SET NULL,
              artifact_type     TEXT NOT NULL DEFAULT 'none',
              artifact_ref      TEXT NOT NULL DEFAULT '',
              artifact_name     TEXT NOT NULL DEFAULT '',
              artifact_agent_id TEXT REFERENCES agents(agent_id) ON DELETE SET NULL,
              created_by        INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              created_at        INTEGER NOT NULL,
              updated_at        INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_goal_deliverables_goal ON goal_deliverables(goal_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_goal_deliverables_task ON goal_deliverables(task_id)"
        )
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS team_task_reviews (
              id         {pk},
              review_id  TEXT NOT NULL UNIQUE,
              task_id    TEXT NOT NULL REFERENCES team_tasks(task_id) ON DELETE CASCADE,
              decision   TEXT NOT NULL,
              comment    TEXT NOT NULL DEFAULT '',
              reviewer   TEXT NOT NULL DEFAULT '',
              created_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_team_task_reviews_task "
            "ON team_task_reviews(task_id, created_at)"
        )


def _ensure_autonomy_schema(db: DatabasePool) -> None:
    """Add the digital-employee autonomy columns (idempotent, both dialects).

    SQLite cannot re-run the fork 025 file's bare ALTERs after a version
    rewind, so the extension handler applies these columns idempotently;
    PostgreSQL's raw ``.pg.sql`` file is the primary path and this helper the
    safety net (docs/digital-employee-plan.md S1.1).
    """
    if _table_exists(db, "agents"):
        _ensure_column(db, "agents", "autonomy_enabled", "INTEGER NOT NULL DEFAULT 0")
    if _table_exists(db, "proactive_care_config"):
        for column, definition in (
            ("budget_limit_tokens", "INTEGER NOT NULL DEFAULT 0"),
            ("budget_window", "TEXT NOT NULL DEFAULT 'day'"),
            ("sla_tasks_per_day", "INTEGER NOT NULL DEFAULT 0"),
            ("escalate_to", "TEXT NOT NULL DEFAULT ''"),
            ("responsible_scope", "TEXT NOT NULL DEFAULT ''"),
            ("tool_scope_allow", "TEXT NOT NULL DEFAULT ''"),
            ("tool_scope_deny", "TEXT NOT NULL DEFAULT ''"),
        ):
            _ensure_column(db, "proactive_care_config", column, definition)


def _repair_connector_text_credentials(db: DatabasePool) -> None:
    """Cast TEXT ``connectors.credential_blob`` values back to BLOB.

    Idempotent. PostgreSQL ``BYTEA`` cannot store the historical TEXT row, and
    databases already at the current schema version must still be repaired, so
    this stays out of the numbered migrations.
    """
    if db.dialect != "sqlite" or not _table_exists(db, "connectors"):
        return
    with db.transaction() as conn:
        conn.execute(
            "UPDATE connectors "
            "SET credential_blob = CAST(credential_blob AS BLOB) "
            "WHERE typeof(credential_blob) = 'text'"
        )


def _repair_legacy_schema(db: DatabasePool) -> None:
    """Idempotent compatibility repairs for local databases from old builds."""
    if _table_exists(db, "users"):
        _ensure_column(db, "users", "locale", "TEXT NOT NULL DEFAULT 'zh'")
        _ensure_column(db, "users", "login_failed_count", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(db, "users", "login_locked_until", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(db, "users", "preferences_json", "TEXT NOT NULL DEFAULT '{}'")
        _ensure_column(db, "users", "email", "TEXT")
        _ensure_column(db, "users", "sso_provider_id", "INTEGER")
        _ensure_column(db, "users", "sso_subject", "TEXT")
        # Pre-squash DBs may already report version ≥6; reconcile can clamp to 6
        # without applying 006_user_permissions.sql — ensure the column here.
        _ensure_column(db, "users", "permissions", "TEXT NOT NULL DEFAULT '[]'")
    _ensure_cron_jobs_schema(db)
    if _table_exists(db, "threads"):
        _ensure_column(db, "threads", "model_ref", "TEXT")
        _ensure_column(db, "threads", "reasoning_mode", "TEXT")
        _ensure_column(db, "threads", "reasoning_effort", "TEXT")
        _ensure_column(db, "threads", "artifacts", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(db, "threads", "contributed", "INTEGER NOT NULL DEFAULT 0")
        _ensure_thread_conversation_mode_schema(db)
    if _table_exists(db, "agents"):
        _ensure_column(db, "agents", "is_shared", "INTEGER NOT NULL DEFAULT 0")
        _ensure_agent_profile_columns(db)
        _ensure_agent_mobile_profile_schema(db)
        _backfill_agent_profile_from_config(db)
    _ensure_skill_packages_schema(db)
    _ensure_published_experts_schema(db)
    _ensure_market_experts_schema(db)
    _ensure_usage_cache_schema(db)
    # Cover pre-squash develop DBs that already recorded version ≥5 but only
    # applied a subset of the former 005–009 files (or the old thin 005).
    # Require ``users`` first — SSO rebuild and knowledge FKs need it, and a
    # brand-new DB has not applied 001 yet when repair runs.
    if _table_exists(db, "users"):
        _ensure_sso_oidc_schema(db)
        _ensure_knowledge_bases_schema(db)
        # SSO rebuild recreates ``users``; ensure permissions after that path.
        _ensure_column(db, "users", "permissions", "TEXT NOT NULL DEFAULT '[]'")


def _max_discovered_version(dialect: str) -> int:
    versions = [version for version, _ in _discover(dialect)]
    return max(versions) if versions else 0


def current_core_schema_version(db: DatabasePool) -> int:
    """Public alias for the applied core schema version (0 when table is missing)."""
    return _current_version(db)


def max_core_schema_version(dialect: str) -> int:
    """Public alias for the highest core migration known to this build."""
    return _max_discovered_version(dialect)


def _reconcile_pre_squash_schema_version(db: DatabasePool) -> None:
    """Clamp develop DBs that applied split 005–009 down to the consolidated max.

    Before squash, local/develop installs could sit at schema versions 6–9.
    After those files are merged into a single 005, leaving version > max would
    permanently skip future migrations (e.g. a new 006).
    """
    current = _current_version(db)
    max_version = _max_discovered_version(db.dialect)
    if max_version <= 0 or current <= max_version:
        return
    if db.dialect == "postgresql":
        # v7 SQL rebuilds tables with RENAME; re-applying it would copy integer
        # ``id`` into public ``*_id`` columns. Use idempotent helpers instead.
        if max_version >= 7:
            _ensure_agent_profile_columns(db)
            _backfill_agent_profile_from_config(db)
            if _table_exists(db, "threads"):
                _ensure_column(db, "threads", "artifacts", "TEXT NOT NULL DEFAULT '[]'")
            _ensure_knowledge_bases_schema(db)
            _ensure_skill_packages_schema(db)
            _ensure_published_experts_schema(db)
            if max_version >= 8:
                _ensure_usage_cache_schema(db)
            if max_version >= 9:
                _ensure_user_invites_schema(db)
            if max_version >= 10:
                _ensure_thread_message_projection_schema(db)
            if max_version >= 11:
                _ensure_cron_jobs_schema(db)
            if max_version >= 12:
                _ensure_trajectory_events_schema(db)
            if max_version >= 13:
                _ensure_connectors_v13_schema(db)
            if max_version >= 14:
                _ensure_user_policy_schema(db)
            if max_version >= 15:
                _ensure_sso_provider_kind_schema(db)
            if max_version >= 16:
                _ensure_agent_teams_schema(db)
            if max_version >= 17:
                _ensure_thread_conversation_mode_schema(db)
            if max_version >= 18:
                _ensure_user_role_schema(db)
            if max_version >= 25:
                _ensure_user_mfa_schema(db)
                _ensure_instance_lease_schema(db)
            if max_version >= 26:
                _ensure_invite_redemptions_schema(db)
            with db.connect() as conn:
                conn.execute("UPDATE _schema_version SET version = %s", (max_version,))
            return
        path = next(path for version, path in _discover("postgresql") if version == max_version)
        sql = path.read_text(encoding="utf-8")
        with db.connect() as conn, conn.transaction():
            apply_migration_transaction_timeouts(conn)
            _apply_postgresql_migration(conn, sql)
            conn.execute("UPDATE _schema_version SET version = %s", (max_version,))
        return
    # SQLite: ensure helpers already ran via _repair_legacy_schema; also apply
    # the max migration's ensure path so clamping to a new max (e.g. 6) does not
    # skip ADD COLUMN for DBs that previously sat at version 7–9.
    if max_version >= 6 and _table_exists(db, "users"):
        _ensure_column(db, "users", "permissions", "TEXT NOT NULL DEFAULT '[]'")
    if max_version >= 7:
        _ensure_agent_profile_columns(db)
        _backfill_agent_profile_from_config(db)
        if _table_exists(db, "threads"):
            _ensure_column(db, "threads", "artifacts", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_knowledge_bases_schema(db)
        _ensure_skill_packages_schema(db)
        _ensure_published_experts_schema(db)
    if max_version >= 8:
        _ensure_usage_cache_schema(db)
    if max_version >= 9:
        _ensure_user_invites_schema(db)
    if max_version >= 10:
        _ensure_thread_message_projection_schema(db)
    if max_version >= 11:
        _ensure_cron_jobs_schema(db)
    if max_version >= 12:
        _ensure_trajectory_events_schema(db)
    if max_version >= 13:
        _ensure_connectors_v13_schema(db)
    if max_version >= 14:
        _ensure_user_policy_schema(db)
    if max_version >= 15:
        _ensure_sso_provider_kind_schema(db)
    if max_version >= 16:
        _ensure_agent_teams_schema(db)
    if max_version >= 17:
        _ensure_thread_conversation_mode_schema(db)
    if max_version >= 18:
        _ensure_user_role_schema(db)
    if max_version >= 21:
        _ensure_skill_package_download_schema(db)
    if max_version >= 22:
        _ensure_skill_package_shared_schema(db)
    if max_version >= 25:
        _ensure_user_mfa_schema(db)
        _ensure_instance_lease_schema(db)
    if max_version >= 26:
        _ensure_invite_redemptions_schema(db)
    with db.connect() as conn:
        conn.execute("UPDATE _schema_version SET version = ?", (max_version,))


def _apply_postgresql_migration(conn: Any, sql: str) -> None:
    for stmt in _split_pg_sql(sql):
        conn.execute(stmt)


def _apply_sqlite_migration(db: DatabasePool, version: int, path: Path) -> None:
    """Apply one SQLite migration.

    Version 2 uses ``_ensure_column`` / table helpers so re-running after a
    partial upgrade does not fail.

    Version 3 bumps schema then rewrites legacy hard-cut thread titles in Python.
    Version 4 adds composer columns idempotently after legacy schema repair.
    Version 5 adds shared experts, published templates, OIDC SSO, and knowledge
    bases idempotently after legacy schema repair.
    Version 6 adds ``users.permissions`` idempotently (also covered by
    ``_repair_legacy_schema`` for DBs whose version was clamped past 006).
    Version 7 matches ``007_resource_identity_and_profile.sql``: profile
    columns, thread artifacts, integer PK + public string ids, document
    folders, drop ``knowledge_base_members``. SQLite uses these helpers
    (idempotent); PostgreSQL runs the ``.pg.sql`` file then the same helpers
    as a no-op safety net. ``config_json`` profile keys are backfilled in
    Python either way.
    Version 8 adds cache-aware usage buckets and model call counts.
    Version 9 adds one-time ``user_invites`` codes.
    Version 10 adds the dashboard thread-message projection when the legacy
    database actually contains conversation tables.
    Version 11 adds cron job display names.
    Version 12 adds the append-only chat trajectory event ledger.
    Version 13 adds multi-instance and shared connectors.
    Version 14 adds per-user named policy rows.
    Version 15 adds pluggable SSO provider ``kind`` / ``extra`` and
    multi-identity ``user_sso_identities``.
    Version 16 adds ``agents.kind`` so team hosts can be listed.
    Version 17 adds sticky ``conversation_mode`` and ``pending_plan_path`` on threads.
    Version 18 adds ``user_role`` templates and non-FK role id/name snapshots.
    Version 25 adds upstream's MFA tables, auth challenges, instance leases,
    thread shares, and the cron script columns via idempotent helpers (SQLite
    cannot re-run the raw file's plain ALTERs after a version rewind).
    """
    if version == 2:
        if _table_exists(db, "cron_jobs"):
            _ensure_column(
                db,
                "cron_jobs",
                "mcp_servers",
                "TEXT NOT NULL DEFAULT '[]'",
            )
        _ensure_skill_packages_schema(db)
        with db.connect() as conn:
            conn.execute("UPDATE _schema_version SET version = ?", (version,))
        return
    if version == 3:
        with db.connect() as conn:
            conn.execute("UPDATE _schema_version SET version = ?", (version,))
        if _table_exists(db, "threads"):
            from octop.infra.db.repos.threads import repair_all_legacy_thread_titles

            repair_all_legacy_thread_titles(db)
        return
    if version == 4:
        if _table_exists(db, "threads"):
            _ensure_column(db, "threads", "model_ref", "TEXT")
            _ensure_column(db, "threads", "reasoning_mode", "TEXT")
            _ensure_column(db, "threads", "reasoning_effort", "TEXT")
        with db.connect() as conn:
            conn.execute("UPDATE _schema_version SET version = ?", (version,))
        return
    if version == 5:
        if _table_exists(db, "agents"):
            _ensure_column(db, "agents", "is_shared", "INTEGER NOT NULL DEFAULT 0")
            with db.connect() as conn:
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_agents_shared "
                    "ON agents(is_shared) WHERE is_shared = 1"
                )
        _ensure_published_experts_schema(db)
        _ensure_sso_oidc_schema(db)
        _ensure_knowledge_bases_schema(db)
        with db.connect() as conn:
            conn.execute("UPDATE _schema_version SET version = ?", (version,))
        return
    if version == 6:
        if _table_exists(db, "users"):
            _ensure_column(db, "users", "permissions", "TEXT NOT NULL DEFAULT '[]'")
        with db.connect() as conn:
            conn.execute("UPDATE _schema_version SET version = ?", (version,))
        return
    if version == 7:
        _ensure_agent_profile_columns(db)
        _backfill_agent_profile_from_config(db)
        if _table_exists(db, "threads"):
            _ensure_column(db, "threads", "artifacts", "TEXT NOT NULL DEFAULT '[]'")
        _rebuild_knowledge_identity_schema(db)
        _drop_knowledge_base_members(db)
        _ensure_skill_packages_schema(db)
        _ensure_published_experts_schema(db)
        with db.connect() as conn:
            conn.execute("UPDATE _schema_version SET version = ?", (version,))
        return
    if version == 8:
        _ensure_usage_cache_schema(db)
        with db.connect() as conn:
            conn.execute("UPDATE _schema_version SET version = ?", (version,))
        return
    if version == 9:
        _ensure_user_invites_schema(db)
        with db.connect() as conn:
            conn.execute("UPDATE _schema_version SET version = ?", (version,))
        return
    if version == 10 and not _table_exists(db, "threads"):
        # Some very old/partial installs only contain ``users``. They still
        # need the version watermark to advance, but there is no history to
        # project and the migration's INSERT ... SELECT threads cannot run.
        with db.connect() as conn:
            conn.execute("UPDATE _schema_version SET version = ?", (version,))
        return
    if version == 11:
        _ensure_cron_jobs_schema(db)
        with db.connect() as conn:
            conn.execute("UPDATE _schema_version SET version = ?", (version,))
        return
    if version == 12:
        _ensure_trajectory_events_schema(db)
        with db.connect() as conn:
            conn.execute("UPDATE _schema_version SET version = ?", (version,))
        return
    if version == 13 and not _table_exists(db, "connectors"):
        # Very old/partial installs may contain only ``users``. There are no
        # connector rows to rebuild, so only advance the migration watermark.
        with db.connect() as conn:
            conn.execute("UPDATE _schema_version SET version = ?", (version,))
        return
    if version == 14:
        _ensure_agent_profile_columns(db)
        _ensure_user_policy_schema(db)
        with db.connect() as conn:
            conn.execute("UPDATE _schema_version SET version = ?", (version,))
        return
    if version == 15:
        _ensure_sso_provider_kind_schema(db)
        with db.connect() as conn:
            conn.execute("UPDATE _schema_version SET version = ?", (version,))
        return
    if version == 16:
        _ensure_agent_teams_schema(db)
        with db.connect() as conn:
            conn.execute("UPDATE _schema_version SET version = ?", (version,))
        return
    if version == 17:
        _ensure_thread_conversation_mode_schema(db)
        with db.connect() as conn:
            conn.execute("UPDATE _schema_version SET version = ?", (version,))
        return
    if version == 20:
        _ensure_skill_copy_policy_schema(db)
        with db.connect() as conn:
            conn.execute("UPDATE _schema_version SET version = ?", (version,))
        return
    if version == 21:
        _ensure_skill_package_download_schema(db)
        with db.connect() as conn:
            conn.execute("UPDATE _schema_version SET version = ?", (version,))
        return
    if version == 22:
        _ensure_skill_package_shared_schema(db)
        with db.connect() as conn:
            conn.execute("UPDATE _schema_version SET version = ?", (version,))
        return
    if version == 24:
        _ensure_user_group_profile_schema(db)
        _ensure_knowledge_base_icon_url_schema(db)
        _ensure_bridge_icon_url_schema(db)
        _ensure_bridge_shared_schema(db)
        with db.connect() as conn:
            conn.execute("UPDATE _schema_version SET version = ?", (version,))
        return
    if version == 25:
        # SQLite cannot re-run the raw file's plain ALTERs after a version
        # rewind, so apply the upstream 025 schema through idempotent helpers.
        # Fork light-app / team-board helpers live in the ``octopos``
        # extension namespace and must not run as core 025.
        _ensure_cron_jobs_schema(db)
        _ensure_user_mfa_schema(db)
        _ensure_instance_lease_schema(db)
        _ensure_thread_contributed_schema(db)
        _ensure_thread_shares_schema(db)
        with db.connect() as conn:
            conn.execute("UPDATE _schema_version SET version = ?", (version,))
        return
    sql = path.read_text(encoding="utf-8")
    with db.connect() as conn:
        conn.executescript(sql)


_NAV_PAGE_PERMISSIONS = ("experts", "tasks", "token_usage")
_NAV_PAGE_PERMISSIONS_FLAG = "granted_nav_page_permissions"
_PERSONALIZATION_TAB_PERMISSIONS = (
    "skills",
    "subagents",
    "tools",
    "agent_plugins",
    "mbti",
    "memory",
)
_PERSONALIZATION_TAB_PERMISSIONS_FLAG = "granted_personalization_tab_permissions"
_BRIDGE_PERMISSIONS = ("bridge",)
_BRIDGE_PERMISSIONS_FLAG = "granted_bridge_permission"


def _parse_perm_list(raw: Any) -> list[str] | None:
    if isinstance(raw, list):
        return [str(item) for item in raw]
    if raw is None:
        return []
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return None
        if isinstance(parsed, list):
            return [str(item) for item in parsed]
    return None


def _grant_permission_keys_once(
    db: DatabasePool,
    keys: tuple[str, ...],
    flag: str,
) -> None:
    """Grant ``keys`` once to accounts that already had those pages open.

    Later removals stick: the settings flag stops this from running again.
    Admins are skipped; an empty permission list means "all" for that role.
    """
    if not _table_exists(db, "settings"):
        return
    with db.connect() as conn:
        existing = conn.execute(
            "SELECT value FROM settings WHERE key = ?",
            (flag,),
        ).fetchone()
    if existing is not None:
        return

    def grant(table: str, id_col: str, skip_where: str) -> None:
        if not _table_exists(db, table):
            return
        with db.connect() as conn:
            rows = conn.execute(
                f"SELECT {id_col}, permissions FROM {table} WHERE {skip_where}"
            ).fetchall()
        updates: list[tuple[str, object]] = []
        for row in rows:
            current = _parse_perm_list(row[1])
            if current is None:
                continue
            merged = list(current)
            changed = False
            for key in keys:
                if key not in merged:
                    merged.append(key)
                    changed = True
            if changed:
                updates.append((json.dumps(merged, ensure_ascii=False), row[0]))
        if not updates:
            return
        with db.transaction() as conn:
            for payload, pk in updates:
                conn.execute(
                    f"UPDATE {table} SET permissions = ? WHERE {id_col} = ?",
                    (payload, pk),
                )

    grant("users", "id", "role <> 'admin'")
    grant("user_role", "id", "user_role_id <> 'admin'")
    with db.transaction() as conn:
        if db.dialect == "postgresql":
            conn.execute(
                "INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT (key) DO NOTHING",
                (flag, "1"),
            )
        else:
            conn.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)",
                (flag, "1"),
            )


def _grant_default_nav_permissions(db: DatabasePool) -> None:
    """Grant experts/tasks/token usage once to accounts that already had them open."""
    _grant_permission_keys_once(db, _NAV_PAGE_PERMISSIONS, _NAV_PAGE_PERMISSIONS_FLAG)


def _grant_personalization_tab_permissions(db: DatabasePool) -> None:
    """Grant personalization tab keys once; those pages used to be open to everyone."""
    _grant_permission_keys_once(
        db,
        _PERSONALIZATION_TAB_PERMISSIONS,
        _PERSONALIZATION_TAB_PERMISSIONS_FLAG,
    )


def _run_ensures(*fns: Any) -> Any:
    def apply(db: DatabasePool) -> None:
        for fn in fns:
            fn(db)

    return apply


# Fork migrations whose raw DDL is not replay-safe. Mirrors the idempotent
# branches the old in-core 025-052 runner used; the extension runner calls
# these instead of re-executing the SQL file.
_OCTOPOS_MIGRATION_HANDLERS: dict[int, Any] = {
    25: _run_ensures(
        _ensure_light_apps_schema,
        _ensure_team_board_schema,
        _ensure_cron_jobs_schema,
        _ensure_autonomy_schema,
    ),
    28: _run_ensures(_ensure_light_apps_schema, _ensure_light_app_rows_schema),
    29: _run_ensures(_ensure_light_apps_schema, _ensure_light_app_publications_schema),
    30: _run_ensures(_ensure_light_apps_schema, _ensure_light_app_table_visibility),
    33: _ensure_light_app_row_scope,
    34: _ensure_light_app_table_rules,
    35: _ensure_app_access_request_owners,
    36: _ensure_light_app_services_schema,
    37: _ensure_light_app_events_schema,
    38: _ensure_light_app_schedules_schema,
    39: _ensure_notifications_schema,
    40: _ensure_light_app_row_history_schema,
    41: _run_ensures(_ensure_light_app_events_schema, _ensure_external_deliveries_result_schema),
    42: _ensure_light_app_webhooks_schema,
    43: _ensure_light_app_ingress_schema,
    44: _ensure_light_app_services_schema,
    45: _run_ensures(_ensure_app_setup_plans_schema, _ensure_miniapp_im_identity_schema),
    46: lambda db: _ensure_miniapp_identity_schema(db, backfill=True),
    47: _ensure_app_member_schema,
    48: _ensure_miniapp_im_identity_v2_schema,
    49: _ensure_light_app_schedules_schema,
    50: _ensure_light_app_tasks_schema,
    51: _ensure_usage_attribution_schema,
    52: _ensure_light_app_external_write_schema,
    53: _ensure_ha_leases_schema,
    54: _ensure_global_quotas_schema,
    55: _ensure_ha_realtime_schema,
    56: _ensure_usage_reservations_schema,
    57: _ensure_light_app_upload_sessions_schema,
    58: _ensure_app_budget_reservations_schema,
    59: _ensure_cluster_metrics_schema,
    60: _ensure_ha_instance_config_schema,
    61: _ensure_agent_runtime_state_schema,
    62: _ensure_channel_inbound_dedup_schema,
    63: _ensure_replica_commands_schema,
    64: _ensure_connector_cli_state_schema,
    65: _ensure_usage_rollups_schema,
    66: _ensure_agent_mobile_profile_schema,
    67: _ensure_market_experts_schema,
}


def _grant_bridge_permission(db: DatabasePool) -> None:
    """Grant cloud-collab once; /bridge used to be ungated for every signed-in user."""
    _grant_permission_keys_once(db, _BRIDGE_PERMISSIONS, _BRIDGE_PERMISSIONS_FLAG)


_PAGE_TAB_EXPANSIONS_FLAG = "expanded_page_tab_permissions_v1"


def _expand_page_tab_permissions(db: DatabasePool) -> None:
    """Copy collapsed page tabs onto grants that already had the parent key.

    Runs once. Removing a tab afterwards stays removed.
    """
    if not _table_exists(db, "settings"):
        return
    with db.connect() as conn:
        existing = conn.execute(
            "SELECT value FROM settings WHERE key = ?",
            (_PAGE_TAB_EXPANSIONS_FLAG,),
        ).fetchone()
    if existing is not None:
        return

    from octop.infra.users.permissions import PAGE_TAB_EXPANSIONS

    def expand(table: str, id_col: str, skip_where: str) -> None:
        if not _table_exists(db, table):
            return
        with db.connect() as conn:
            rows = conn.execute(
                f"SELECT {id_col}, permissions FROM {table} WHERE {skip_where}"
            ).fetchall()
        updates: list[tuple[str, object]] = []
        for row in rows:
            current = _parse_perm_list(row[1])
            if current is None:
                continue
            merged = list(current)
            changed = False
            for parent, children, retire in PAGE_TAB_EXPANSIONS:
                if parent not in merged:
                    continue
                for child in children:
                    if child not in merged:
                        merged.append(child)
                        changed = True
                if retire:
                    merged = [key for key in merged if key != parent]
                    changed = True
            if changed:
                updates.append((json.dumps(merged, ensure_ascii=False), row[0]))
        if not updates:
            return
        with db.transaction() as conn:
            for payload, pk in updates:
                conn.execute(
                    f"UPDATE {table} SET permissions = ? WHERE {id_col} = ?",
                    (payload, pk),
                )

    expand("users", "id", "role <> 'admin'")
    expand("user_role", "id", "user_role_id <> 'admin'")
    with db.transaction() as conn:
        if db.dialect == "postgresql":
            conn.execute(
                "INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT (key) DO NOTHING",
                (_PAGE_TAB_EXPANSIONS_FLAG, "1"),
            )
        else:
            conn.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)",
                (_PAGE_TAB_EXPANSIONS_FLAG, "1"),
            )


def _run_migrations_locked(db: DatabasePool) -> None:
    # A brand-new database is built entirely by migrations; the legacy repair
    # would pre-add columns that fork migration 025 also adds (e.g. cron meta).
    fresh = not _table_exists(db, "users")
    if db.dialect == "sqlite" and not fresh:
        _repair_legacy_schema(db)
    # Fork DBs recorded our 025-052 in _schema_version; move that watermark to
    # the octopos namespace before the core loop so upstream 022-026 still run.
    adopt_legacy_layout(db)
    for version, path in _discover(db.dialect):
        if version <= _current_version(db):
            continue
        # v18 touches optional ``user_invites``; use the idempotent helper for both
        # dialects so restores from pre-invite physical schemas do not fail.
        if version == 18:
            _ensure_user_role_schema(db)
            with db.connect() as conn:
                if db.dialect == "postgresql":
                    conn.execute("UPDATE _schema_version SET version = %s", (version,))
                else:
                    conn.execute("UPDATE _schema_version SET version = ?", (version,))
            continue
        # Older restored databases may lack the optional invite table even when
        # their schema watermark is current. Repair it before applying v26.
        if version == 26:
            _ensure_user_invites_schema(db)
            _ensure_invite_redemptions_schema(db)
            with db.connect() as conn:
                conn.execute("UPDATE _schema_version SET version = ?", (version,))
            continue
        if version == 27:
            _ensure_usage_cache_schema(db)
            _ensure_usage_log_preserve_history_schema(db)
            with db.connect() as conn:
                conn.execute("UPDATE _schema_version SET version = ?", (version,))
            continue
        # Replaying from an older watermark re-runs this file. SQLite ALTER
        # COLUMN is not idempotent, so use the same helper as the final repair.
        if version == 28:
            _ensure_connector_credential_lease_schema(db)
            _ensure_cron_runs_schema(db)
            _ensure_hitl_pending_schema(db)
            _ensure_care_generation_schema(db)
            with db.connect() as conn:
                conn.execute("UPDATE _schema_version SET version = ?", (version,))
            continue
        if db.dialect == "postgresql":
            sql = path.read_text(encoding="utf-8")
            with db.connect() as conn, conn.transaction():
                apply_migration_transaction_timeouts(conn)
                _apply_postgresql_migration(conn, sql)
            if version == 3:
                from octop.infra.db.repos.threads import repair_all_legacy_thread_titles

                repair_all_legacy_thread_titles(db)
            if version == 7:
                _backfill_agent_profile_from_config(db)
                _rebuild_knowledge_identity_schema(db)
                _drop_knowledge_base_members(db)
                _collapse_legacy_agent_welcome_columns(db)
                _ensure_skill_packages_schema(db)
                _ensure_published_experts_schema(db)
            if version == 10:
                _ensure_knowledge_bases_schema(db)
        else:
            _apply_sqlite_migration(db, version, path)
    _reconcile_pre_squash_schema_version(db)
    # Fork-owned 025-052 migrate last, against the finished core schema, in
    # their own namespace (``_extension_schema``).
    apply_octopos_migrations(db)
    _ensure_usage_rollup_triggers(db)
    if fresh and db.dialect == "sqlite":
        _repair_legacy_schema(db)
    _ensure_knowledge_bases_schema(db)
    _ensure_light_app_row_history_schema(db)
    _ensure_skill_packages_schema(db)
    _ensure_published_experts_schema(db)
    _ensure_market_experts_schema(db)
    _ensure_usage_cache_schema(db)
    _ensure_usage_attribution_schema(db)
    _ensure_user_invites_schema(db)
    _ensure_thread_message_projection_schema(db)
    _ensure_cron_jobs_schema(db)
    _ensure_cron_runs_schema(db)
    _ensure_trajectory_events_schema(db)
    _ensure_connectors_v13_schema(db)
    _ensure_user_policy_schema(db)
    _ensure_agent_teams_schema(db)
    _ensure_thread_conversation_mode_schema(db)
    _ensure_agent_profile_columns(db)
    _ensure_sso_provider_kind_schema(db)
    _ensure_user_role_schema(db)
    _ensure_bridge_connections_schema(db)
    _ensure_upstream_column_bridge(db)
    _ensure_user_groups_schema(db)
    _ensure_light_apps_schema(db)
    _ensure_light_app_rows_schema(db)
    _ensure_light_app_services_schema(db)
    _ensure_light_app_external_write_schema(db)
    _ensure_light_app_events_schema(db)
    _ensure_external_deliveries_result_schema(db)
    _ensure_light_app_webhooks_schema(db)
    _ensure_light_app_ingress_schema(db)
    _ensure_light_app_schedules_schema(db)
    _ensure_light_app_tasks_schema(db)
    _ensure_light_app_table_visibility(db)
    _ensure_light_app_publications_schema(db)
    _ensure_miniapp_im_identity_schema(db)
    _ensure_miniapp_im_identity_v2_schema(db)
    _ensure_miniapp_identity_schema(db)
    _ensure_app_member_schema(db)
    _ensure_notifications_schema(db)
    _ensure_miniapp_boards_schema(db)
    _ensure_team_board_schema(db)
    _ensure_goal_deliverables_schema(db)
    _ensure_autonomy_schema(db)
    _ensure_skill_copy_policy_schema(db)
    _ensure_skill_package_download_schema(db)
    _ensure_skill_package_shared_schema(db)
    _ensure_user_group_profile_schema(db)
    _ensure_knowledge_base_icon_url_schema(db)
    _ensure_bridge_icon_url_schema(db)
    _ensure_bridge_shared_schema(db)
    # Always repair: version may already be 25 while MFA tables, lease
    # columns, share links, or last_login_at were never created.
    _ensure_user_mfa_schema(db)
    _ensure_thread_shares_schema(db)
    _ensure_user_last_login_schema(db)
    _ensure_instance_lease_schema(db)
    _ensure_connector_credential_lease_schema(db)
    _ensure_cron_runs_schema(db)
    _ensure_hitl_pending_schema(db)
    _ensure_care_generation_schema(db)
    _ensure_control_blobs_schema(db)
    _ensure_thread_contributed_schema(db)
    _ensure_care_push_reply_schema(db)
    _ensure_invite_redemptions_schema(db)
    _ensure_usage_log_preserve_history_schema(db)
    _grant_default_nav_permissions(db)
    _grant_personalization_tab_permissions(db)
    _grant_bridge_permission(db)
    _expand_page_tab_permissions(db)
    _repair_connector_text_credentials(db)


@contextmanager
def _postgres_migration_lock(db: DatabasePool) -> Iterator[None]:
    """Serialize core migrations across processes on PostgreSQL.

    The lock lives on a dedicated autocommit connection so it spans the pool
    connections used by migration helpers. SQLite needs no extra lock: writes
    already run under BEGIN IMMEDIATE.
    """
    conninfo = getattr(db, "conninfo", None)
    if db.dialect != "postgresql" or not conninfo:
        yield
        return
    from octop.infra.db.pg_runtime import connect_postgres  # noqa: PLC0415

    with connect_postgres(db, autocommit=True, apply_timeouts=False) as lock_conn:
        lock_ms = apply_migration_lock_timeout(lock_conn)
        try:
            lock_conn.execute("SELECT pg_advisory_lock(%s)", (_PG_MIGRATION_LOCK_KEY,))
        except Exception as exc:
            sqlstate = str(getattr(exc, "sqlstate", "") or "")
            if sqlstate == "55P03" or "lock timeout" in str(exc).lower():
                detail = (
                    f"timed out after {lock_ms}ms waiting for the PostgreSQL migration lock; "
                    "another replica is migrating"
                    if lock_ms > 0
                    else "failed to acquire the PostgreSQL migration lock"
                )
                raise RuntimeError(detail) from exc
            raise
        try:
            yield
        finally:
            lock_conn.execute("SELECT pg_advisory_unlock(%s)", (_PG_MIGRATION_LOCK_KEY,))


def run_migrations(db: DatabasePool) -> None:
    with _postgres_migration_lock(db):
        _run_migrations_locked(db)
