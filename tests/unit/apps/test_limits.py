"""Unit tests for MiniApp traffic limits (process-local fallback and DB-backed)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from octop.infra.apps import limits
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.quotas import QuotaRepo
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.events.rate_limit import SlidingWindowLimiter


@pytest.fixture(autouse=True)
def _reset_limits() -> None:
    limits.reset_for_tests()
    yield
    limits.reset_for_tests()


@pytest.fixture
def replicas(tmp_path: Path) -> Iterator[tuple[QuotaRepo, QuotaRepo]]:
    """Two pools over one SQLite file, standing in for two replicas."""
    path = tmp_path / "octop.db"
    first = SqlitePool(path)
    run_migrations(first)
    second = SqlitePool(path)
    try:
        yield QuotaRepo(first), QuotaRepo(second)
    finally:
        second.close()
        first.close()


async def test_app_llm_rejects_a_third_concurrent_call() -> None:
    async with limits.app_llm_slot("app_a"), limits.app_llm_slot("app_a"):
        with pytest.raises(OctopError) as exc:
            async with limits.app_llm_slot("app_a"):
                pass
        assert exc.value.code is ErrorCode.APP_BUSY
        assert exc.value.status == 429
        assert exc.value.details["retry_after"] == 60


async def test_app_llm_rejects_over_the_minute_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(limits, "MAX_LLM_PER_MINUTE", 1)
    async with limits.app_llm_slot("app_a"):
        pass
    with pytest.raises(OctopError) as exc:
        async with limits.app_llm_slot("app_a"):
            pass
    assert exc.value.code is ErrorCode.APP_BUSY


async def test_public_slots_are_isolated_per_key() -> None:
    async with limits.public_slot("token_a:1.2.3.4"), limits.public_slot("token_b:1.2.3.4"):
        pass
    async with limits.public_slot("token_a:1.2.3.4"):
        pass


async def test_public_slot_rejects_over_the_minute_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(limits, "PUBLIC_PER_MINUTE", 1)
    async with limits.public_slot("token:ip"):
        pass
    with pytest.raises(OctopError) as exc:
        async with limits.public_slot("token:ip"):
            pass
    assert exc.value.code is ErrorCode.APP_BUSY


async def test_csp_violation_slot_rejects_over_the_minute_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page that floods reports must not fill the audit log."""
    monkeypatch.setattr(limits, "MAX_CSP_VIOLATIONS_PER_MINUTE", 1)
    async with limits.csp_violation_slot("app:user"):
        pass
    with pytest.raises(OctopError) as exc:
        async with limits.csp_violation_slot("app:user"):
            pass
    assert exc.value.code is ErrorCode.APP_BUSY


async def test_csp_violation_slots_are_isolated_per_app_and_user() -> None:
    async with limits.csp_violation_slot("app_a:user"), limits.csp_violation_slot("app_b:user"):
        pass


async def test_app_llm_slots_are_shared_across_replicas(
    replicas: tuple[QuotaRepo, QuotaRepo],
) -> None:
    repo_a, repo_b = replicas
    async with (
        limits.app_llm_slot("app_a", quota_repo=repo_a),
        limits.app_llm_slot("app_a", quota_repo=repo_b),
    ):
        with pytest.raises(OctopError) as exc:
            async with limits.app_llm_slot("app_a", quota_repo=repo_a):
                pass
        assert exc.value.code is ErrorCode.APP_BUSY
    # Releasing either replica frees the slot for the other one.
    async with limits.app_llm_slot("app_a", quota_repo=repo_b):
        pass


async def test_per_minute_budget_is_shared_across_replicas(
    replicas: tuple[QuotaRepo, QuotaRepo],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_a, repo_b = replicas
    monkeypatch.setattr(limits, "MAX_LLM_PER_MINUTE", 1)
    async with limits.app_llm_slot("app_a", quota_repo=repo_a):
        pass
    with pytest.raises(OctopError) as exc:
        async with limits.app_llm_slot("app_a", quota_repo=repo_b):
            pass
    assert exc.value.code is ErrorCode.APP_BUSY


async def test_public_service_event_and_csp_slots_use_shared_quota(
    replicas: tuple[QuotaRepo, QuotaRepo],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_a, repo_b = replicas
    monkeypatch.setattr(limits, "PUBLIC_PER_MINUTE", 1)
    async with limits.public_slot("token:ip", quota_repo=repo_a):
        pass
    with pytest.raises(OctopError):
        async with limits.public_slot("token:ip", quota_repo=repo_b):
            pass

    async with limits.service_slot("svc", per_minute=1, quota_repo=repo_a):
        pass
    with pytest.raises(OctopError):
        async with limits.service_slot("svc", per_minute=1, quota_repo=repo_b):
            pass

    monkeypatch.setattr(limits, "EVENT_EMIT_PER_MINUTE", 1)
    async with limits.event_emit_slot("app_a", quota_repo=repo_a):
        pass
    with pytest.raises(OctopError):
        async with limits.event_emit_slot("app_a", quota_repo=repo_b):
            pass

    monkeypatch.setattr(limits, "MAX_CSP_VIOLATIONS_PER_MINUTE", 1)
    async with limits.csp_violation_slot("app:user", quota_repo=repo_a):
        pass
    with pytest.raises(OctopError):
        async with limits.csp_violation_slot("app:user", quota_repo=repo_b):
            pass


def test_quota_slot_lease_expires_and_can_only_be_renewed_while_live(
    replicas: tuple[QuotaRepo, QuotaRepo],
) -> None:
    repo_a, repo_b = replicas
    assert repo_a.acquire(
        scope="test",
        key="slot",
        concurrency=1,
        per_minute=100,
        window_seconds=60,
        ttl_seconds=10,
        token="t1",
        now=100,
    )
    assert not repo_b.acquire(
        scope="test",
        key="slot",
        concurrency=1,
        per_minute=100,
        window_seconds=60,
        ttl_seconds=10,
        token="t2",
        now=105,
    )
    assert not repo_b.renew_slot("t2", ttl_seconds=10, now=105)
    assert repo_a.renew_slot("t1", ttl_seconds=10, now=105)
    # expires_at = 115; at 115 the lease is expired and revoked.
    assert repo_b.acquire(
        scope="test",
        key="slot",
        concurrency=1,
        per_minute=100,
        window_seconds=60,
        ttl_seconds=10,
        token="t2",
        now=115,
    )
    assert not repo_b.renew_slot("t1", ttl_seconds=10, now=116)
    assert repo_b.release_slot("t2")
    assert not repo_b.release_slot("t2")


def test_db_sliding_window_limiter_is_shared_across_replicas(
    replicas: tuple[QuotaRepo, QuotaRepo],
) -> None:
    repo_a, repo_b = replicas
    limiter_a = SlidingWindowLimiter(limit_per_minute=5, quota_repo=repo_a)
    limiter_b = SlidingWindowLimiter(limit_per_minute=5, quota_repo=repo_b)
    assert limiter_a.allow("src", now=1000, limit=2, scope="webhook")
    assert limiter_b.allow("src", now=1001, limit=2, scope="webhook")
    assert not limiter_a.allow("src", now=1002, limit=2, scope="webhook")
    assert limiter_a.allow("src", now=1061, limit=2, scope="webhook")
    # Different scope shares the table but not the budget.
    assert limiter_b.allow("src", now=1002, limit=1, scope="subscription")
