"""Unit tests for database-backed chunked upload sessions (migration 057)."""

from __future__ import annotations

from pathlib import Path

import pytest

from octop.infra.apps import upload_sessions
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.upload_sessions import UploadSessionRepo
from octop.infra.errors import ErrorCode, OctopError


def _repos(tmp_path: Path) -> tuple[SqlitePool, SqlitePool, UploadSessionRepo, UploadSessionRepo]:
    path = tmp_path / "octop.db"
    first = SqlitePool(path)
    run_migrations(first)
    second = SqlitePool(path)
    return first, second, UploadSessionRepo(first), UploadSessionRepo(second)


def test_upload_session_chunks_are_visible_across_pools(tmp_path: Path) -> None:
    first, second, repo_a, repo_b = _repos(tmp_path)
    try:
        session = upload_sessions.start_session(
            repo_a,
            app_id="app_1",
            service_id="video",
            name="video",
            filename="clip.mp4",
            content_type="video/mp4",
            purpose="reference_video",
            size=6,
            actor_user_id=7,
            max_bytes=1024,
        )
        assert session.upload_id.startswith("upl_")
        assert session.next_index == 0
        assert session.expires_at > session.created_at

        updated = upload_sessions.append_chunk(
            repo_b,
            session.upload_id,
            index=0,
            data=b"abc",
            max_bytes=1024,
        )
        assert updated.next_index == 1
        assert updated.received == 3

        updated = upload_sessions.append_chunk(
            repo_a,
            session.upload_id,
            index=1,
            data=b"def",
            max_bytes=1024,
        )
        assert updated.next_index == 2
        assert updated.received == 6

        finished = upload_sessions.finish_session(repo_b, session.upload_id)
        assert finished.size == 6
        assert finished.received == 6
        assert finished.actor_user_id == 7

        assert upload_sessions.read_chunk(repo_a, session.upload_id, 0) == b"abc"
        assert upload_sessions.read_chunk(repo_b, session.upload_id, 1) == b"def"
        assert upload_sessions.read_chunk(repo_a, session.upload_id, 2) is None

        upload_sessions.discard_session(repo_a, session.upload_id)
        with first.connect() as conn:
            assert conn.execute("SELECT COUNT(*) FROM light_app_upload_sessions").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM light_app_upload_chunks").fetchone()[0] == 0
        with pytest.raises(OctopError) as exc:
            upload_sessions.get_session(repo_b, session.upload_id)
        assert exc.value.code is ErrorCode.APP_NOT_FOUND
    finally:
        first.close()
        second.close()


def test_upload_session_rejects_bad_order_and_size(tmp_path: Path) -> None:
    first, second, repo_a, repo_b = _repos(tmp_path)
    try:
        session = upload_sessions.start_session(
            repo_a,
            app_id="app_1",
            service_id="video",
            name="video",
            filename="clip.mp4",
            content_type="video/mp4",
            purpose="reference_video",
            size=5,
            actor_user_id=7,
            max_bytes=1024,
        )
        with pytest.raises(OctopError) as exc:
            upload_sessions.append_chunk(
                repo_b,
                session.upload_id,
                index=1,
                data=b"abc",
                max_bytes=1024,
            )
        assert exc.value.code is ErrorCode.APP_CONFLICT

        upload_sessions.append_chunk(
            repo_b,
            session.upload_id,
            index=0,
            data=b"abc",
            max_bytes=1024,
        )
        with pytest.raises(OctopError) as exc:
            upload_sessions.append_chunk(
                repo_a,
                session.upload_id,
                index=1,
                data=b"def",
                max_bytes=1024,
            )
        assert exc.value.code is ErrorCode.APP_SOURCE_INVALID

        with pytest.raises(OctopError) as exc:
            upload_sessions.finish_session(repo_a, session.upload_id)
        assert exc.value.code is ErrorCode.APP_SOURCE_INVALID
    finally:
        first.close()
        second.close()


def test_upload_session_cleanup_removes_expired_sessions_and_chunks(tmp_path: Path) -> None:
    first, second, repo_a, repo_b = _repos(tmp_path)
    try:
        expired = upload_sessions.start_session(
            repo_a,
            app_id="app_1",
            service_id="video",
            name="video",
            filename="old.mp4",
            content_type="video/mp4",
            purpose="reference_video",
            size=3,
            actor_user_id=7,
            max_bytes=1024,
        )
        live = upload_sessions.start_session(
            repo_a,
            app_id="app_1",
            service_id="video",
            name="video",
            filename="new.mp4",
            content_type="video/mp4",
            purpose="reference_video",
            size=3,
            actor_user_id=7,
            max_bytes=1024,
        )
        upload_sessions.append_chunk(
            repo_a,
            expired.upload_id,
            index=0,
            data=b"abc",
            max_bytes=1024,
        )
        with first.transaction() as conn:
            conn.execute(
                "UPDATE light_app_upload_sessions SET expires_at = 100 WHERE upload_id = ?",
                (expired.upload_id,),
            )
        upload_sessions.cleanup_stale(repo_b, now=100)
        assert repo_a.get(expired.upload_id) is None
        with first.connect() as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM light_app_upload_chunks WHERE upload_id = ?",
                    (expired.upload_id,),
                ).fetchone()[0]
                == 0
            )
        assert repo_b.get(live.upload_id) is not None
        upload_sessions.discard_session(repo_b, live.upload_id)
    finally:
        first.close()
        second.close()
