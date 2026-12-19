"""Static expand/contract compatibility checks for numbered migrations.

Rolling upgrades require additive DDL: old replicas keep running while a new
replica applies the next migration. Destructive statements (DROP TABLE/COLUMN,
RENAME, ALTER COLUMN TYPE, TRUNCATE) need an explicit compatibility marker so
they are only shipped as a deliberate contract phase or stop-the-world release.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_CORE_DIR = Path(__file__).resolve().parents[3] / "src/octop/infra/db/migrations"
_EXT_DIR = Path(__file__).resolve().parents[3] / "src/octop/infra/db/octopos_migrations"

# Legacy streams predate the rolling-upgrade policy. New migrations from these
# floors onward must stay additive unless explicitly marked.
_CORE_FLOOR = 28
_EXT_FLOOR = 49

_DESTRUCTIVE = (
    ("drop_table", re.compile(r"\bDROP\s+TABLE\b", re.IGNORECASE)),
    ("drop_column", re.compile(r"\bDROP\s+COLUMN\b", re.IGNORECASE)),
    ("truncate", re.compile(r"\bTRUNCATE\b", re.IGNORECASE)),
    ("rename", re.compile(r"\bRENAME\s+(?:TO|COLUMN)\b", re.IGNORECASE)),
    (
        "alter_type",
        re.compile(
            r"\bALTER\s+COLUMN\b[^;]*\b(?:TYPE|SET\s+DATA\s+TYPE)\b",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
)
_MARKER = re.compile(
    r"--\s*migration-compat:\s*(contract|stop-the-world)\b",
    re.IGNORECASE,
)
_NAME = re.compile(r"^(\d{3})_.*?(\.pg)?\.sql$")


def _strip_sql_comments(sql: str) -> str:
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    return "\n".join(line.split("--", 1)[0] for line in sql.splitlines())


def destructive_kinds(sql: str) -> list[str]:
    body = _strip_sql_comments(sql)
    return [name for name, pattern in _DESTRUCTIVE if pattern.search(body)]


def has_compat_marker(sql: str) -> bool:
    return bool(_MARKER.search(sql))


def _migration_files(directory: Path, *, floor: int) -> list[tuple[int, Path]]:
    out: list[tuple[int, Path]] = []
    for path in sorted(directory.iterdir()):
        match = _NAME.match(path.name)
        if match and int(match.group(1)) >= floor:
            out.append((int(match.group(1)), path))
    return out


@pytest.mark.parametrize(
    ("directory", "floor"),
    [(_CORE_DIR, _CORE_FLOOR), (_EXT_DIR, _EXT_FLOOR)],
)
def test_migrations_are_additive_or_marked(directory: Path, floor: int) -> None:
    violations: list[str] = []
    for version, path in _migration_files(directory, floor=floor):
        sql = path.read_text(encoding="utf-8")
        kinds = destructive_kinds(sql)
        if kinds and not has_compat_marker(sql):
            violations.append(f"{path.name} (v{version}): {', '.join(kinds)}")
    assert not violations, (
        "Destructive migration DDL must be an explicit expand/contract or "
        "stop-the-world phase (add `-- migration-compat: contract` or "
        "`-- migration-compat: stop-the-world`): " + "; ".join(violations)
    )


@pytest.mark.parametrize(
    ("directory", "floor"),
    [(_CORE_DIR, _CORE_FLOOR), (_EXT_DIR, _EXT_FLOOR)],
)
def test_every_new_migration_has_both_dialects(directory: Path, floor: int) -> None:
    pairs: dict[int, set[str]] = {}
    for version, path in _migration_files(directory, floor=floor):
        pairs.setdefault(version, set()).add("pg" if path.name.endswith(".pg.sql") else "sqlite")
    missing = {v: sorted(d) for v, d in pairs.items() if d != {"sqlite", "pg"}}
    assert not missing, f"migration versions need both .sql and .pg.sql: {missing}"


def test_scanner_detects_destructive_ddl_and_markers() -> None:
    assert destructive_kinds("DROP TABLE old_rows;\n") == ["drop_table"]
    assert destructive_kinds("ALTER TABLE t DROP COLUMN old_col;\n") == ["drop_column"]
    assert destructive_kinds("ALTER TABLE t RENAME TO t2;\n") == ["rename"]
    assert destructive_kinds("ALTER TABLE t ALTER COLUMN c TYPE BIGINT;\n") == ["alter_type"]
    assert destructive_kinds("-- DROP TABLE in a comment\nCREATE TABLE t (id INT);\n") == []
    assert has_compat_marker("-- migration-compat: contract\nALTER TABLE t DROP COLUMN c;\n")
    assert has_compat_marker("-- migration-compat: stop-the-world\nDROP TABLE t;\n")
    assert not has_compat_marker("-- migration-compat: maybe\nDROP TABLE t;\n")
