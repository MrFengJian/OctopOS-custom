"""Atomic token quota pre-deduction reservations."""

from __future__ import annotations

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
