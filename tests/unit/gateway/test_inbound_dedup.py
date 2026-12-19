"""Cross-replica inbound message dedup (migration 062 / GlobalProcessor guard)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from octop_gateway.models import MessageEvent, MessageEventType

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.ha_state import HaStateRepo
from octop.infra.db.repos.inbound_dedup import InboundDedupRepo
from octop.infra.gateway.inbound_dedup import (
    InboundDedupGuard,
    extract_inbound_dedup_key,
    iter_with_inbound_dedup,
)
from octop.infra.gateway.process.processor import GlobalProcessor


def _db(tmp_path: Path) -> SqlitePool:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    return pool


def _msg(
    *,
    channel_type: str = "feishu",
    channel_id: str = "ch-1",
    metadata: dict[str, Any] | None = None,
    text: str = "hello",
) -> Any:
    return SimpleNamespace(
        channel_type=channel_type,
        channel_id=channel_id,
        channel_session_id="sess-1",
        channel_subject=SimpleNamespace(subject_id="chat-1"),
        metadata=metadata if metadata is not None else {"message_id": "m1", "chat_id": "chat-1"},
        text=text,
    )


def test_extract_key_for_platform_channels_and_skips_virtual_or_missing() -> None:
    assert extract_inbound_dedup_key(_msg()) == ("ch-1", "chat-1:m1")
    # Telegram edited messages get a content-scoped key so edits are not dropped
    # as duplicates of the original message.
    original = _msg(
        channel_type="telegram",
        metadata={"message_id": "10", "chat_id": "42"},
        text="old",
    )
    edited = _msg(
        channel_type="telegram",
        metadata={"message_id": "10", "chat_id": "42", "edited": True},
        text="new",
    )
    edited_again = _msg(
        channel_type="telegram",
        metadata={"message_id": "10", "chat_id": "42", "edited": True},
        text="new",
    )
    assert extract_inbound_dedup_key(original) == ("ch-1", "42:10")
    assert extract_inbound_dedup_key(edited) != extract_inbound_dedup_key(original)
    assert extract_inbound_dedup_key(edited) == extract_inbound_dedup_key(edited_again)
    # Dashboard/CLI virtual channels and messages without a platform id skip.
    assert extract_inbound_dedup_key(_msg(channel_type="dashboard")) is None
    assert extract_inbound_dedup_key(_msg(metadata={"chat_id": "c"})) is None


def test_repo_claim_processed_release_and_purge(tmp_path: Path) -> None:
    pool = _db(tmp_path)
    try:
        repo = InboundDedupRepo(pool)
        assert repo.claim(
            "ch-1",
            "k1",
            owner_instance_id="a",
            token="tok-a",
            lease_seconds=90,
            ttl_seconds=3600,
        )
        # Live processing row blocks another claim.
        assert not repo.claim(
            "ch-1",
            "k1",
            owner_instance_id="b",
            token="tok-b",
            lease_seconds=90,
            ttl_seconds=3600,
        )
        row = repo.get("ch-1", "k1")
        assert row is not None and row.status == "processing" and row.owner_token == "tok-a"
        assert repo.renew("ch-1", "k1", token="tok-a", lease_seconds=90)
        assert repo.renew("ch-1", "k1", token="wrong", lease_seconds=90) is False
        assert repo.mark_processed("ch-1", "k1", token="tok-b") is False
        assert repo.mark_processed("ch-1", "k1", token="tok-a")
        processed = repo.get("ch-1", "k1")
        assert processed is not None and processed.status == "processed"
        # Processed row suppresses duplicates.
        assert not repo.claim(
            "ch-1",
            "k1",
            owner_instance_id="b",
            token="tok-b",
            lease_seconds=90,
            ttl_seconds=3600,
        )
        # Released/failed claim can be retried.
        assert repo.claim(
            "ch-1",
            "k2",
            owner_instance_id="a",
            token="tok-a2",
            lease_seconds=90,
            ttl_seconds=3600,
        )
        assert repo.release("ch-1", "k2", token="tok-a2")
        assert repo.claim(
            "ch-1",
            "k2",
            owner_instance_id="b",
            token="tok-b2",
            lease_seconds=90,
            ttl_seconds=3600,
        )
        with pool.transaction() as conn:
            conn.execute("UPDATE channel_inbound_dedup SET expires_at = 1")
        assert repo.purge_expired() >= 1
        assert repo.get("ch-1", "k1") is None
    finally:
        pool.close()


def test_repo_takeover_requires_matching_owner_token(tmp_path: Path) -> None:
    pool = _db(tmp_path)
    try:
        repo = InboundDedupRepo(pool)
        assert repo.claim(
            "ch-1",
            "k1",
            owner_instance_id="a",
            token="tok-a",
            lease_seconds=90,
            ttl_seconds=3600,
        )
        assert (
            repo.takeover(
                "ch-1",
                "k1",
                owner_instance_id="b",
                token="tok-b",
                expected_token="wrong",
                lease_seconds=90,
                ttl_seconds=3600,
            )
            is False
        )
        assert repo.takeover(
            "ch-1",
            "k1",
            owner_instance_id="b",
            token="tok-b",
            expected_token="tok-a",
            lease_seconds=90,
            ttl_seconds=3600,
        )
        row = repo.get("ch-1", "k1")
        assert row is not None and row.owner_instance_id == "b" and row.owner_token == "tok-b"
    finally:
        pool.close()


@pytest.mark.asyncio
async def test_guard_duplicate_takeover_and_release(tmp_path: Path) -> None:
    pool = _db(tmp_path)
    try:
        repo = InboundDedupRepo(pool)
        ha = HaStateRepo(pool)
        ha.touch_presence("inst-a")
        guard_a = InboundDedupGuard(repo=repo, db=pool, instance_id="inst-a", renew_seconds=0.05)
        guard_b = InboundDedupGuard(repo=repo, db=pool, instance_id="inst-b", renew_seconds=0.05)

        lease = await guard_a.claim("ch-1", "k1")
        assert lease is not None
        assert await guard_a.claim("ch-1", "k1") is None
        assert await guard_b.claim("ch-1", "k1") is None
        await lease.mark_processed()
        assert await guard_b.claim("ch-1", "k1") is None

        # Owner disappears from presence: another replica may take over live lease.
        lease2 = await guard_a.claim("ch-1", "k2")
        assert lease2 is not None
        ha.remove_presence("inst-a")
        taken = await guard_b.claim("ch-1", "k2")
        assert taken is not None
        await taken.release()
        await lease2.release()

        # Lease expiry also allows takeover without presence checks.
        lease3 = await guard_a.claim("ch-1", "k3")
        assert lease3 is not None
        with pool.transaction() as conn:
            conn.execute("UPDATE channel_inbound_dedup SET lease_until = 0")
        taken2 = await guard_b.claim("ch-1", "k3")
        assert taken2 is not None
        await taken2.release()
        await lease3.release()
    finally:
        pool.close()


@pytest.mark.asyncio
async def test_iter_with_inbound_dedup_suppresses_duplicate_stream(
    tmp_path: Path,
) -> None:
    pool = _db(tmp_path)
    try:
        guard = InboundDedupGuard(
            repo=InboundDedupRepo(pool),
            db=pool,
            instance_id="inst-a",
            renew_seconds=0.05,
        )
        calls = 0

        async def stream() -> AsyncIterator[dict[str, Any]]:
            nonlocal calls
            calls += 1
            yield {"type": "token", "content": "hi"}
            yield {"type": "done"}

        async def collect() -> list[dict[str, Any]]:
            return [
                item
                async for item in iter_with_inbound_dedup(
                    guard,
                    _msg(),
                    stream(),
                    is_completed=lambda item: item.get("type") == "done",
                    is_error=lambda item: item.get("type") == "error",
                    duplicate_event=lambda: {"type": "done"},
                )
            ]

        first = await collect()
        second = await collect()
        assert [item["type"] for item in first] == ["token", "done"]
        assert second == [{"type": "done"}]
        assert calls == 1

        async def failing() -> AsyncIterator[dict[str, Any]]:
            raise RuntimeError("boom")
            yield {"type": "done"}  # pragma: no cover

        with pytest.raises(RuntimeError):
            async for _ in iter_with_inbound_dedup(
                guard,
                _msg(metadata={"message_id": "m-fail", "chat_id": "chat-1"}),
                failing(),
                is_completed=lambda item: item.get("type") == "done",
                is_error=lambda item: item.get("type") == "error",
                duplicate_event=lambda: {"type": "done"},
            ):
                pass
        # Failure released the claim so a retry can process the same message id.
        retry = [
            item
            async for item in iter_with_inbound_dedup(
                guard,
                _msg(metadata={"message_id": "m-fail", "chat_id": "chat-1"}),
                stream(),
                is_completed=lambda item: item.get("type") == "done",
                is_error=lambda item: item.get("type") == "error",
                duplicate_event=lambda: {"type": "done"},
            )
        ]
        assert [item["type"] for item in retry] == ["token", "done"]
    finally:
        pool.close()


@pytest.mark.asyncio
async def test_global_processor_call_guards_duplicate_message(tmp_path: Path) -> None:
    pool = _db(tmp_path)
    try:
        guard = InboundDedupGuard(
            repo=InboundDedupRepo(pool),
            db=pool,
            instance_id="inst-a",
            renew_seconds=0.05,
        )
        processor = GlobalProcessor.__new__(GlobalProcessor)
        processor._inbound_dedup = guard
        calls = 0

        async def fake_iter(_msg: Any) -> AsyncIterator[MessageEvent]:
            nonlocal calls
            calls += 1
            yield MessageEvent(type=MessageEventType.MESSAGE, content=[])
            yield MessageEvent(type=MessageEventType.COMPLETED)

        processor._iter_call_events = fake_iter  # type: ignore[method-assign]

        async def collect() -> list[MessageEvent]:
            return [event async for event in processor.__call__(_msg())]

        first = await collect()
        second = await collect()
        assert [e.type for e in first] == [
            MessageEventType.MESSAGE,
            MessageEventType.COMPLETED,
        ]
        assert [e.type for e in second] == [MessageEventType.COMPLETED]
        assert calls == 1
    finally:
        pool.close()


@pytest.mark.asyncio
async def test_two_replica_guards_suppress_same_feishu_message(tmp_path: Path) -> None:
    """Replica A and replica B share one ledger; the redelivered Feishu message runs once."""
    pool = _db(tmp_path)
    try:
        guard_a = InboundDedupGuard(
            repo=InboundDedupRepo(pool),
            db=pool,
            instance_id="inst-a",
            renew_seconds=0.05,
        )
        guard_b = InboundDedupGuard(
            repo=InboundDedupRepo(pool),
            db=pool,
            instance_id="inst-b",
            renew_seconds=0.05,
        )
        calls = 0

        async def stream() -> AsyncIterator[dict[str, Any]]:
            nonlocal calls
            calls += 1
            yield {"type": "token", "content": "hi"}
            yield {"type": "done"}

        msg = _msg(metadata={"message_id": "om_1", "chat_id": "oc_1"})

        async def drain(guard: InboundDedupGuard) -> list[dict[str, Any]]:
            return [
                item
                async for item in iter_with_inbound_dedup(
                    guard,
                    msg,
                    stream(),
                    is_completed=lambda item: item.get("type") == "done",
                    is_error=lambda item: item.get("type") == "error",
                    duplicate_event=lambda: {"type": "done"},
                )
            ]

        assert [item["type"] for item in await drain(guard_a)] == ["token", "done"]
        assert await drain(guard_b) == [{"type": "done"}]
        assert calls == 1
    finally:
        pool.close()
