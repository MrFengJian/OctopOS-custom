"""Atomic token quota pre-deduction reservations."""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from octop.infra.agents.manager import AgentManager
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.token_quota import TokenQuotaRepo
from octop.infra.db.repos.usage import UsageRepo
from octop.infra.db.repos.user_policies import UserPolicyRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.errors import ErrorCode, OctopError


@pytest.fixture
def world(tmp_path: Path) -> tuple[SqlitePool, int, UserPolicyRepo, UsageRepo, TokenQuotaRepo]:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    uid = UserRepo(pool).create(username="alice", password_hash="h", role="user")
    return (
        pool,
        uid,
        UserPolicyRepo(pool),
        UsageRepo(pool),
        TokenQuotaRepo(pool),
    )


def test_unlimited_user_has_no_reservation(world: Any) -> None:
    _pool, uid, _policies, _usage, quota = world
    assert quota.reserve(user_id=uid) is None
    assert quota.reserved_tokens(uid) == 0


def test_explicit_reservation_is_exclusive_and_releasable(world: Any) -> None:
    _pool, uid, policies, _usage, quota = world
    policies.set(uid, "token_quota", "100")
    first = quota.reserve(user_id=uid, tokens=60, source="test")
    assert first is not None
    assert first.tokens == 60
    assert first.quota == 100
    assert quota.reserved_tokens(uid) == 60
    with pytest.raises(OctopError) as exc:
        quota.reserve(user_id=uid, tokens=60, source="test")
    assert exc.value.code is ErrorCode.TOKEN_QUOTA_EXCEEDED
    assert exc.value.details["quota"] == 100
    assert exc.value.details["reserved"] == 60

    assert quota.release(first.reservation_id) is True
    assert quota.release(first.reservation_id) is False
    second = quota.reserve(user_id=uid, tokens=60, source="test")
    assert second is not None
    quota.release(second.reservation_id)


def test_default_reservation_caps_to_remaining_quota(world: Any) -> None:
    _pool, uid, policies, _usage, quota = world
    policies.set(uid, "token_quota", "10")
    first = quota.reserve(user_id=uid)
    assert first is not None and first.tokens == 10
    with pytest.raises(OctopError):
        quota.reserve(user_id=uid)
    quota.release(first.reservation_id)

    policies.set(uid, "token_quota", "20000")
    r1 = quota.reserve(user_id=uid)
    r2 = quota.reserve(user_id=uid)
    r3 = quota.reserve(user_id=uid)
    assert r1 is not None and r2 is not None and r3 is not None
    assert (r1.tokens, r2.tokens, r3.tokens) == (8192, 8192, 3616)
    with pytest.raises(OctopError):
        quota.reserve(user_id=uid)
    for item in (r1, r2, r3):
        quota.release(item.reservation_id)


def test_reservations_expire_and_are_cleaned(world: Any) -> None:
    _pool, uid, policies, _usage, quota = world
    policies.set(uid, "token_quota", "100")
    first = quota.reserve(user_id=uid, tokens=80, ttl_seconds=10, now=1000)
    assert first is not None
    assert quota.reserved_tokens(uid, now=1005) == 80
    assert quota.reserved_tokens(uid, now=1011) == 0
    second = quota.reserve(user_id=uid, tokens=80, ttl_seconds=10, now=1011)
    assert second is not None
    quota.release(second.reservation_id)


def test_usage_record_settles_reservation_atomically(world: Any) -> None:
    _pool, uid, policies, usage, quota = world
    policies.set(uid, "token_quota", "100")
    reservation = quota.reserve(user_id=uid, tokens=60, source="test")
    assert reservation is not None
    usage.record(
        agent_id="a1",
        user_id=uid,
        input_tokens=25,
        output_tokens=15,
        model="m",
        source="test",
        reservation_id=reservation.reservation_id,
    )
    assert quota.reserved_tokens(uid) == 0
    assert usage.total_tokens_for_user(uid) == 40

    # Remaining quota is 60: a 60-token reservation fits, a second does not.
    remaining = quota.reserve(user_id=uid, tokens=60, source="test")
    assert remaining is not None
    with pytest.raises(OctopError):
        quota.reserve(user_id=uid, tokens=1, source="test")
    quota.release(remaining.reservation_id)


@pytest.mark.asyncio
async def test_agent_manager_helpers_reserve_and_release(world: Any) -> None:
    pool, uid, policies, _usage, quota = world
    policies.set(uid, "token_quota", "100")
    manager = AgentManager.__new__(AgentManager)
    manager._repos = SimpleNamespace(token_quota_repo=quota, thread_repo=None)

    assert manager._quota_user_from_request({"user": str(uid)}) == uid
    assert manager._quota_user_from_request({"configurable": {"user": uid}}) == uid
    assert manager._quota_user_from_request({"user": "0"}) is None

    reservation = await manager._reserve_turn_quota(uid, "test")
    assert reservation is not None
    assert quota.reserved_tokens(uid) == reservation.tokens
    await manager._release_turn_quota(reservation)
    assert quota.reserved_tokens(uid) == 0
    pool.close()


def _stream_manager(
    quota: TokenQuotaRepo, chunks: list[dict[str, Any]], monkeypatch: Any
) -> AgentManager:
    async def fake_stream(agent_id: str, request: dict[str, Any]) -> Any:
        for chunk in chunks:
            yield chunk

    async def noop_attach(*args: Any, **kwargs: Any) -> None:
        return None

    async def noop_begin(agent_id: str) -> None:
        return None

    monkeypatch.setattr("octop.infra.agents.manager.attach_managed_turn", noop_attach)
    manager = AgentManager.__new__(AgentManager)
    manager._repos = SimpleNamespace(token_quota_repo=quota, thread_repo=None)
    manager._harness_manager = SimpleNamespace(stream=fake_stream)
    manager._thread_execution_locks = {}
    manager._bootstrap_graph_refresh_pending = set()
    manager._apply_pending_bootstrap_graph_refresh = lambda agent_id: None
    manager._prepare_stream_request = lambda agent_id, request: dict(request)
    manager._begin_invocation = noop_begin
    manager._end_invocation = lambda agent_id: None
    manager._stream_model_label = lambda agent_id, request, thread_id: "m"
    manager._turn_model_access_from_request = lambda request: nullcontext()
    return manager


@pytest.mark.asyncio
async def test_stream_usage_settles_token_quota_reservation(world: Any, monkeypatch: Any) -> None:
    pool, uid, policies, usage, quota = world
    policies.set(uid, "token_quota", "100")
    manager = _stream_manager(
        quota,
        [
            {"type": "token", "content": "hello"},
            {"type": "usage", "usage": {"input_tokens": 30, "output_tokens": 10, "model": "m"}},
        ],
        monkeypatch,
    )
    chunks = [
        chunk async for chunk in manager.stream("agt", {"thread_id": "thr_1", "user": str(uid)})
    ]
    assert len(chunks) == 2
    # Reservation is held pending usage so callers cannot release before the row lands.
    assert quota.reserved_tokens(uid) == 100

    from octop.infra.gateway.process.usage_record import record_turn_usage

    record_turn_usage(
        usage,
        agent_id="agt",
        user_id=uid,
        thread_id="thr_1",
        usage={"input_tokens": 30, "output_tokens": 10},
        source="chat",
    )
    assert quota.reserved_tokens(uid) == 0
    assert usage.total_tokens_for_user(uid) == 40
    pool.close()


@pytest.mark.asyncio
async def test_stream_without_usage_releases_reservation(world: Any, monkeypatch: Any) -> None:
    pool, uid, policies, _usage, quota = world
    policies.set(uid, "token_quota", "100")
    manager = _stream_manager(quota, [{"type": "token", "content": "hello"}], monkeypatch)
    chunks = [
        chunk async for chunk in manager.stream("agt", {"thread_id": "thr_1", "user": str(uid)})
    ]
    assert len(chunks) == 1
    assert quota.reserved_tokens(uid) == 0
    pool.close()


@pytest.mark.asyncio
async def test_stream_error_releases_reservation(world: Any, monkeypatch: Any) -> None:
    pool, uid, policies, _usage, quota = world
    policies.set(uid, "token_quota", "100")
    manager = _stream_manager(quota, [], monkeypatch)

    async def failing_stream(agent_id: str, request: dict[str, Any]) -> Any:
        yield {"type": "token", "content": "partial"}
        raise RuntimeError("stream failed")

    manager._harness_manager = SimpleNamespace(stream=failing_stream)
    with pytest.raises(RuntimeError):
        async for _chunk in manager.stream("agt", {"thread_id": "thr_1", "user": str(uid)}):
            pass
    assert quota.reserved_tokens(uid) == 0
    pool.close()


@pytest.mark.asyncio
async def test_next_stream_releases_unsettled_previous_reservation(
    world: Any, monkeypatch: Any
) -> None:
    pool, uid, policies, _usage, quota = world
    policies.set(uid, "token_quota", "100")
    manager = _stream_manager(
        quota,
        [{"type": "usage", "usage": {"input_tokens": 10, "output_tokens": 5, "model": "m"}}],
        monkeypatch,
    )
    _chunks = [
        chunk async for chunk in manager.stream("agt", {"thread_id": "thr_1", "user": str(uid)})
    ]
    assert quota.reserved_tokens(uid) == 100

    # The usage row never landed; the next turn must not be blocked by the stale hold.
    manager._harness_manager = SimpleNamespace(stream=lambda agent_id, request: _no_usage_stream())
    _second = [
        chunk async for chunk in manager.stream("agt", {"thread_id": "thr_1", "user": str(uid)})
    ]
    assert quota.reserved_tokens(uid) == 0
    pool.close()


async def _no_usage_stream() -> Any:
    yield {"type": "token", "content": "ok"}


@pytest.mark.asyncio
async def test_resume_hitl_hands_off_reservation_to_usage(world: Any, monkeypatch: Any) -> None:
    pool, uid, policies, usage, quota = world
    policies.set(uid, "token_quota", "100")
    manager = _stream_manager(quota, [], monkeypatch)

    async def fake_resume(agent_id: str, thread_id: str, decisions: list[dict[str, Any]]) -> Any:
        yield {"type": "usage", "usage": {"input_tokens": 20, "output_tokens": 5, "model": "m"}}

    manager._harness_manager = SimpleNamespace(resume_hitl=fake_resume)
    chunks = [
        chunk
        async for chunk in manager.resume_hitl("agt", "thr_1", [{"type": "approve"}], user_id=uid)
    ]
    assert len(chunks) == 1
    assert quota.reserved_tokens(uid) == 100

    from octop.infra.gateway.process.usage_record import record_turn_usage

    record_turn_usage(
        usage,
        agent_id="agt",
        user_id=uid,
        thread_id="thr_1",
        usage={"input_tokens": 20, "output_tokens": 5},
        source="chat",
    )
    assert quota.reserved_tokens(uid) == 0
    assert usage.total_tokens_for_user(uid) == 25
    pool.close()


def test_rejected_reservation_increments_metric(world: Any) -> None:
    from octop.infra.metrics import METRICS

    _pool, uid, policies, _usage, quota = world
    import asyncio

    from octop.infra.users.token_quota import reserve_token_quota

    policies.set(uid, "token_quota", "10")
    assert quota.reserve(user_id=uid, tokens=10, source="test") is not None
    before = METRICS.snapshot()["token_quota_rejected_total"]
    with pytest.raises(OctopError) as exc:
        asyncio.run(reserve_token_quota(quota, user_id=uid, tokens=1, source="test"))
    assert exc.value.code is ErrorCode.TOKEN_QUOTA_EXCEEDED
    assert METRICS.snapshot()["token_quota_rejected_total"] == before + 1
