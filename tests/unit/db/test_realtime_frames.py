"""Unit tests for the cross-replica WebSocket frame relay table (migration 055)."""

from __future__ import annotations

import json
from pathlib import Path

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.realtime import RealtimeFrameRepo


def _repo(tmp_path: Path) -> tuple[SqlitePool, RealtimeFrameRepo]:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    return pool, RealtimeFrameRepo(pool)


def test_publish_list_after_excludes_origin_and_orders(tmp_path: Path) -> None:
    pool, repo = _repo(tmp_path)
    try:
        first = repo.publish(
            origin_instance_id="replica-a",
            target_kind="user",
            target_key="7",
            frame_json=json.dumps({"type": "notification", "n": 1}),
        )
        second = repo.publish(
            origin_instance_id="replica-b",
            target_kind="user",
            target_key="8",
            frame_json=json.dumps({"type": "notification", "n": 2}),
        )
        assert second > first
        assert repo.max_id() == second

        rows = repo.list_after(0, exclude_origin="replica-a", limit=10)
        assert [row.frame_id for row in rows] == [second]
        assert rows[0].origin_instance_id == "replica-b"
        assert rows[0].target_kind == "user"
        assert rows[0].target_key == "8"
        assert json.loads(rows[0].frame_json) == {"type": "notification", "n": 2}

        assert repo.list_after(second, exclude_origin="replica-a", limit=10) == []
        assert repo.list_after(first, exclude_origin="nobody", limit=10)[0].frame_id == second
    finally:
        pool.close()


def test_purge_expired_removes_old_rows(tmp_path: Path) -> None:
    pool, repo = _repo(tmp_path)
    try:
        frame_id = repo.publish(
            origin_instance_id="replica-a",
            target_kind="user",
            target_key="7",
            frame_json='{"type":"x"}',
        )
        with pool.transaction() as conn:
            conn.execute("UPDATE realtime_frames SET created_at = 0 WHERE id = ?", (frame_id,))
        assert repo.purge_expired(retention_seconds=60) == 1
        assert repo.list_after(0, exclude_origin="nobody") == []
        assert repo.max_id() == 0
    finally:
        pool.close()
