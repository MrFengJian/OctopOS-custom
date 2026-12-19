"""Login records repo: latest per user, retention cutoff, and pruning."""

from __future__ import annotations

from pathlib import Path

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.login_records import LoginRecordRepo
from octop.infra.db.repos.users import UserRepo


def _setup(tmp_path: Path) -> tuple[SqlitePool, LoginRecordRepo, int]:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    uid = UserRepo(pool).create(username="alice", password_hash="h", role="user")
    return pool, LoginRecordRepo(pool), uid


def test_latest_by_user_returns_most_recent_within_window(tmp_path: Path) -> None:
    _pool, repo, uid = _setup(tmp_path)
    repo.record(user_id=uid, ip="203.0.113.1", ts=100)
    repo.record(user_id=uid, ip="203.0.113.2", ts=200)

    latest = repo.latest_by_user([uid])
    assert latest[uid].ip == "203.0.113.2"
    assert latest[uid].ts == 200

    recent = repo.latest_by_user([uid], since_ts=150)
    assert recent[uid].ip == "203.0.113.2"
    assert repo.latest_by_user([uid], since_ts=201) == {}
    assert repo.latest_by_user([]) == {}


def test_delete_before_prunes_only_older_rows(tmp_path: Path) -> None:
    pool, repo, uid = _setup(tmp_path)
    repo.record(user_id=uid, ip="203.0.113.1", ts=100)
    repo.record(user_id=uid, ip="203.0.113.2", ts=200)
    repo.record(user_id=uid, ip="203.0.113.3", ts=300)

    assert repo.delete_before(200) == 1
    with pool.connect() as conn:
        rows = conn.execute(
            "SELECT ip, ts FROM login_records WHERE user_id = ? ORDER BY ts", (uid,)
        ).fetchall()
    assert [(row["ip"], row["ts"]) for row in rows] == [
        ("203.0.113.2", 200),
        ("203.0.113.3", 300),
    ]
