"""Pending approval cards are shared through the database."""

from __future__ import annotations

from pathlib import Path

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.hitl_pending import HitlPendingRepo
from octop.infra.gateway.hitl.store import HitlPendingStore


def _register(store: HitlPendingStore, *, actions: list[dict[str, object]] | None = None):
    return store.register(
        thread_id="thr-room",
        agent_id="host",
        user_id=1,
        session_key="wecom:1",
        channel_type="wecom",
        action_requests=actions or [{"name": "edit", "args": {"path": "a"}}],
        review_configs=None,
    )


def test_register_stores_the_member_resume_target() -> None:
    store = HitlPendingStore()
    record = store.register(
        thread_id="thr-room",
        agent_id="host",
        user_id=1,
        session_key="wecom:1",
        channel_type="wecom",
        action_requests=[{"name": "edit", "args": {}}],
        review_configs=None,
        resume_agent_id="member",
        resume_thread_id="thr-room~member",
    )
    assert record.resume_thread_id == "thr-room~member"
    assert [row.pending_id for row in store.bound_to_thread("thr-room")] == [record.pending_id]
    assert [row.pending_id for row in store.bound_to_thread("thr-room~member")] == [
        record.pending_id
    ]


def test_pending_card_is_visible_to_another_store(tmp_path: Path) -> None:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    repo = HitlPendingRepo(pool)
    first = HitlPendingStore(repo=repo)
    second = HitlPendingStore(repo=repo)

    record = _register(first)
    record.resume_agent_id = "member"
    record.resume_thread_id = "thr-room~member"
    first.bind_resume(record)

    seen = second.get(record.pending_id)
    assert seen is not None
    assert seen.status == "pending"
    assert seen.resume_thread_id == "thr-room~member"
    assert seen.action_requests == [{"name": "edit", "args": {"path": "a"}}]

    first.mark_resolved(record.pending_id, "approved")
    resolved = second.get(record.pending_id)
    assert resolved is not None
    assert resolved.status == "approved"
    pool.close()


def test_same_slot_replaces_the_previous_card(tmp_path: Path) -> None:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    repo = HitlPendingRepo(pool)
    first = HitlPendingStore(repo=repo)
    second = HitlPendingStore(repo=repo)

    original = _register(first)
    replacement = _register(first, actions=[{"name": "write", "args": {}}])
    assert replacement.pending_id != original.pending_id

    expired = second.get(original.pending_id)
    assert expired is not None
    assert expired.status == "expired"
    pending = second.list_pending_for_session("wecom:1", agent_id="host")
    assert [row.pending_id for row in pending] == [replacement.pending_id]
    pool.close()


def test_resolution_is_first_writer_wins_and_uses_db_clock(tmp_path: Path) -> None:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    repo = HitlPendingRepo(pool)
    first = HitlPendingStore(repo=repo, instance_id="replica-a")
    second = HitlPendingStore(repo=repo, instance_id="replica-b")

    record = _register(first)
    row = repo.get(record.pending_id)
    assert row is not None
    now = repo.now_unix()
    assert abs((row.lease_until or 0) - (now + int(first.ttl_seconds))) <= 2

    first.mark_resolved(record.pending_id, "approved")
    second.mark_resolved(record.pending_id, "rejected")
    final = repo.get(record.pending_id)
    assert final is not None and final.status == "approved"
    assert first.get(record.pending_id).status == "approved"  # type: ignore[union-attr]

    # Stale compare-and-swap cannot overwrite the winning terminal status.
    assert (
        repo.update_fields(
            record.pending_id,
            values={"status": "rejected"},
            expected={"status": "pending"},
        )
        is False
    )
    pool.close()


def test_ask_answer_update_uses_compare_and_swap(tmp_path: Path) -> None:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    repo = HitlPendingRepo(pool)
    store = HitlPendingStore(repo=repo, instance_id="replica-a")

    record = _register(store)
    updated = store.append_ask_answer(record.pending_id, "A")
    assert updated is not None
    assert updated.ask_question_index == 1
    assert repo.get(record.pending_id).ask_answers == ["A"]  # type: ignore[union-attr]

    assert (
        repo.update_fields(
            record.pending_id,
            values={"ask_answers": ["B"], "ask_question_index": 1},
            expected={"status": "pending", "ask_question_index": 0, "ask_answers": []},
        )
        is False
    )
    assert repo.get(record.pending_id).ask_answers == ["A"]  # type: ignore[union-attr]
    pool.close()
