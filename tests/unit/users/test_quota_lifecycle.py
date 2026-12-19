"""WP1.7 quota renewal, cleanup, rollups, and auxiliary LLM metering."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import AIMessage

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.app_budget import AppBudgetRepo
from octop.infra.db.repos.token_quota import TokenQuotaRepo
from octop.infra.db.repos.usage import UsageRepo
from octop.infra.db.repos.user_policies import UserPolicyRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.users.llm_metering import (
    LlmMeteringContext,
    llm_metering_scope,
    metering_context_for_services,
)
from octop.infra.users.token_quota import (
    reservation_heartbeat,
    set_pending_turn_quota,
    take_pending_turn_quota,
)


@pytest.fixture
def world(
    tmp_path: Path,
) -> tuple[SqlitePool, int, UserPolicyRepo, UsageRepo, TokenQuotaRepo, AppBudgetRepo]:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    uid = UserRepo(pool).create(username="alice", password_hash="h", role="user")
    return (
        pool,
        uid,
        UserPolicyRepo(pool),
        UsageRepo(pool),
        TokenQuotaRepo(pool),
        AppBudgetRepo(pool),
    )


def test_usage_record_updates_user_and_app_rollups(world: Any) -> None:
    pool, uid, _policies, usage, _quota, _budget = world
    ts = 1_000_000
    day_start = (ts // 86_400) * 86_400
    usage.record(
        agent_id="a1",
        user_id=uid,
        app_id="app-1",
        input_tokens=30,
        output_tokens=10,
        source="app_task",
        ts=ts,
    )
    usage.record(
        agent_id="a1",
        user_id=uid,
        app_id="app-1",
        input_tokens=6,
        output_tokens=4,
        source="app_task",
        ts=ts + 1,
    )
    assert usage.total_tokens_for_user(uid) == 50
    with pool.connect() as conn:
        user_row = conn.execute(
            "SELECT total_tokens FROM usage_user_totals WHERE user_id = ?", (uid,)
        ).fetchone()
        app_row = conn.execute(
            "SELECT total_tokens FROM usage_app_daily_totals WHERE app_id = ? AND day_start = ?",
            ("app-1", day_start),
        ).fetchone()
    assert int(user_row["total_tokens"]) == 50
    assert int(app_row["total_tokens"]) == 50


def test_reservation_renew_cleanup_and_app_budget_rollup(world: Any) -> None:
    pool, uid, policies, usage, quota, budget = world
    policies.set(uid, "token_quota", "100")
    first = quota.reserve(user_id=uid, tokens=60, ttl_seconds=10, now=1000)
    assert first is not None
    assert quota.renew(first.reservation_id, ttl_seconds=10, now=1005) is True
    assert quota.reserved_tokens(uid, now=1014) == 60
    assert quota.cleanup_expired(now=1014) == 0
    assert quota.cleanup_expired(now=1015) == 1
    assert quota.reserved_tokens(uid, now=1015) == 0
    assert quota.renew(first.reservation_id, now=1016) is False

    usage.record(
        agent_id="a1",
        user_id=uid,
        app_id="app-1",
        input_tokens=20,
        output_tokens=5,
        source="app_task",
        ts=1_000_000,
    )
    app_reservation = budget.reserve(
        app_id="app-1",
        tokens=100,
        budget=1000,
        ttl_seconds=10,
        now=1_000_000,
    )
    assert app_reservation.used == 25
    assert budget.renew(app_reservation.reservation_id, ttl_seconds=10, now=1_000_005)
    assert budget.reserved_tokens("app-1", now=1_000_014) == 100
    assert budget.cleanup_expired(now=1_000_014) == 0
    assert budget.cleanup_expired(now=1_000_015) == 1
    assert budget.reserved_tokens("app-1", now=1_000_015) == 0
    pool.close()


@pytest.mark.asyncio
async def test_heartbeat_keeps_long_reservation_live(world: Any) -> None:
    pool, uid, policies, _usage, quota, _budget = world
    policies.set(uid, "token_quota", "100")
    reservation = quota.reserve(user_id=uid, tokens=60, ttl_seconds=2)
    assert reservation is not None
    try:
        async with reservation_heartbeat(
            quota,
            reservation.reservation_id,
            interval_seconds=0.15,
            ttl_seconds=2,
        ):
            await asyncio.sleep(2.3)
            # Without renewal this 1s reservation would have expired and a
            # second 60-token hold would fit into the 100-token quota.
            assert quota.reserved_tokens(uid) == 60
            with pytest.raises(OctopError) as exc:
                quota.reserve(user_id=uid, tokens=60)
            assert exc.value.code is ErrorCode.TOKEN_QUOTA_EXCEEDED
    finally:
        quota.release(reservation.reservation_id)
        pool.close()


@pytest.mark.asyncio
async def test_heartbeat_stops_after_cancel_and_misses() -> None:
    calls: list[tuple[str, int | None]] = []

    class FakeRepo:
        def __init__(self, ok: bool) -> None:
            self.ok = ok

        def renew(self, reservation_id: str, *, ttl_seconds: int | None = None) -> bool:
            calls.append((reservation_id, ttl_seconds))
            return self.ok

    async with reservation_heartbeat(FakeRepo(True), "rsv-1", interval_seconds=0.01, ttl_seconds=5):
        await asyncio.sleep(0.16)
    first_count = len(calls)
    assert first_count >= 2
    assert all(item == ("rsv-1", 5) for item in calls)
    await asyncio.sleep(0.03)
    assert len(calls) == first_count

    calls.clear()
    async with reservation_heartbeat(FakeRepo(False), "rsv-2", interval_seconds=0.01):
        await asyncio.sleep(0.12)
    assert len(calls) == 1


def test_pending_quota_is_scoped_to_thread() -> None:
    class Repo:
        pass

    repo = Repo()
    set_pending_turn_quota(repo, "rsv-thread", thread_id="thr-1")  # type: ignore[arg-type]
    assert take_pending_turn_quota(thread_id="thr-2") is None
    pending = take_pending_turn_quota(thread_id="thr-1")
    assert pending is not None and pending.reservation_id == "rsv-thread"
    assert take_pending_turn_quota() is None


@pytest.mark.asyncio
async def test_text_assist_records_usage_and_settles_quota(world: Any) -> None:
    from octop_harness.llm.access import ModelAccess

    from octop.infra.text_assist import run_text_assist

    pool, uid, policies, usage, quota, _budget = world
    policies.set(uid, "token_quota", "100")
    calls: list[list[Any]] = []

    class FakeChat:
        async def ainvoke(self, messages: list[Any]) -> AIMessage:
            calls.append(messages)
            return AIMessage(
                content="polished output",
                usage_metadata={"input_tokens": 12, "output_tokens": 8, "total_tokens": 20},
            )

    access = ModelAccess(
        model_ref="openai/gpt-test",
        chat_model=FakeChat(),  # type: ignore[arg-type]
        get_protocol=lambda _name: None,  # type: ignore[arg-type,return-value]
    )
    models = SimpleNamespace(get=lambda _model=None: access)
    metering = LlmMeteringContext(
        usage_repo=usage,
        token_quota_repo=quota,
        agent_id="agent-1",
        user_id=uid,
        source="text_assist",
    )
    out = await run_text_assist(
        models=models,
        kind="chat.prompt",
        text="draft",
        locale="en",
        metering=metering,
    )
    assert out == "polished output"
    assert calls
    assert quota.reserved_tokens(uid) == 0
    assert usage.total_tokens_for_user(uid) == 20
    with pool.connect() as conn:
        row = conn.execute(
            "SELECT source, agent_id, user_id, total_tokens, model FROM usage_log"
        ).fetchone()
    assert row is not None
    assert row["source"] == "text_assist"
    assert row["agent_id"] == "agent-1"
    assert row["user_id"] == uid
    assert row["total_tokens"] == 20
    assert row["model"] == "openai/gpt-test"
    pool.close()


def test_remote_ocr_records_usage_in_scope(world: Any, tmp_path: Path, monkeypatch: Any) -> None:
    from octop.infra.knowledge import ocr

    pool, uid, policies, usage, quota, _budget = world
    policies.set(uid, "token_quota", "100")
    image = tmp_path / "scan.png"
    image.write_bytes(b"image")

    class Model:
        def invoke(self, _messages: list[Any]) -> SimpleNamespace:
            return SimpleNamespace(
                content="recognized",
                usage_metadata={"input_tokens": 7, "output_tokens": 3, "total_tokens": 10},
            )

    monkeypatch.setattr(ocr, "build_probe_chat_model", lambda *_a, **_k: Model())
    metering = LlmMeteringContext(
        usage_repo=usage,
        token_quota_repo=quota,
        user_id=uid,
        source="knowledge_ocr",
    )
    with llm_metering_scope(metering):
        assert ocr._RemoteOcr(SimpleNamespace(), "vision")(image) == "recognized"
    assert quota.reserved_tokens(uid) == 0
    assert usage.total_tokens_for_user(uid) == 10
    with pool.connect() as conn:
        row = conn.execute("SELECT source, total_tokens FROM usage_log").fetchone()
    assert row is not None and row["source"] == "knowledge_ocr" and row["total_tokens"] == 10
    pool.close()


def test_graph_extractor_records_usage(world: Any, monkeypatch: Any) -> None:
    from octop.infra.knowledge import graph_extract
    from octop.infra.knowledge.plane import postgres_database

    del postgres_database  # imported only to keep module import side-effect coverage
    pool, uid, policies, usage, quota, _budget = world
    policies.set(uid, "token_quota", "100")
    settings = {
        "knowledge_graph_enabled": "true",
        "knowledge_graph_provider_id": "7",
        "knowledge_graph_model": "chat-1",
    }
    provider = SimpleNamespace(
        enabled=True,
        api_key="secret",
        base_url="https://example.test/v1",
        name="prov",
        get_models=lambda: [{"id": "chat-1"}],
    )
    services = SimpleNamespace(
        settings_repo=SimpleNamespace(get=settings.get),
        provider_repo=SimpleNamespace(
            get=lambda provider_id: provider if provider_id == 7 else None
        ),
        usage_repo=usage,
        token_quota_repo=quota,
    )

    class Model:
        def bind(self, **_options: object) -> Model:
            return self

        def invoke(self, _messages: list[Any]) -> SimpleNamespace:
            return SimpleNamespace(
                content='{"entities":[{"name":"Apollo","type":"product"}]}',
                usage_metadata={"input_tokens": 9, "output_tokens": 4, "total_tokens": 13},
            )

    monkeypatch.setattr(graph_extract, "build_probe_chat_model", lambda *_a, **_k: Model())
    metering = metering_context_for_services(services, source="knowledge_graph", user_id=uid)
    with llm_metering_scope(metering):
        graph = graph_extract.GraphExtractor(services)(filename="plan.md", ordinal=0, text="text")
    assert [item.name for item in graph.entities] == ["Apollo"]
    assert quota.reserved_tokens(uid) == 0
    with pool.connect() as conn:
        row = conn.execute("SELECT source, total_tokens FROM usage_log").fetchone()
    assert row is not None and row["source"] == "knowledge_graph" and row["total_tokens"] == 13
    pool.close()


def test_usage_record_failure_releases_pending_reservation(world: Any) -> None:
    from octop.infra.gateway.process.usage_record import record_turn_usage

    pool, uid, policies, _usage, quota, _budget = world
    policies.set(uid, "token_quota", "100")
    reservation = quota.reserve(user_id=uid, tokens=60)
    assert reservation is not None
    set_pending_turn_quota(quota, reservation.reservation_id, thread_id="thr-fail")

    class FailingUsageRepo:
        def record(self, **_kwargs: Any) -> int:
            raise RuntimeError("ledger down")

    record_turn_usage(
        FailingUsageRepo(),
        agent_id="a1",
        user_id=uid,
        thread_id="thr-fail",
        usage={"input_tokens": 10, "output_tokens": 5, "model": "m"},
        source="chat",
    )
    assert quota.reserved_tokens(uid) == 0
    pool.close()


def test_codex_review_extracts_usage_in_scope(world: Any) -> None:
    import json

    from octop.infra.agents.codex_memory_review import _extract_facts

    pool, uid, policies, usage, quota, _budget = world
    policies.set(uid, "token_quota", "100")

    class Model:
        def bind(self, **_options: Any) -> Model:
            return self

        def invoke(self, _messages: list[Any]) -> SimpleNamespace:
            return SimpleNamespace(
                text=json.dumps({"facts": []}),
                usage_metadata={"input_tokens": 11, "output_tokens": 2, "total_tokens": 13},
            )

    metering = LlmMeteringContext(
        usage_repo=usage,
        token_quota_repo=quota,
        user_id=uid,
        thread_id="codex:session",
        source="codex_memory_review",
    )
    facts = _extract_facts(
        Model(),
        [{"id": "evt_123456789abc", "text": "hello"}],
        {},
        metering=metering,
        model_ref="prov/light",
    )
    assert facts == []
    assert quota.reserved_tokens(uid) == 0
    with pool.connect() as conn:
        row = conn.execute("SELECT source, total_tokens, model FROM usage_log").fetchone()
    assert row is not None
    assert row["source"] == "codex_memory_review"
    assert row["total_tokens"] == 13
    assert row["model"] == "prov/light"
    pool.close()


def test_rollup_triggers_repaired_for_existing_v65_database(world: Any) -> None:
    """A DB already at v65 gets its rollup triggers restored on migration run."""
    from octop.infra.db.migrate import run_migrations

    pool, uid, _policies, usage, _quota, _budget = world
    with pool.transaction() as conn:
        conn.execute("DROP TRIGGER IF EXISTS usage_log_rollup_user_ai")
        conn.execute("DROP TRIGGER IF EXISTS usage_log_rollup_app_ai")
    run_migrations(pool)
    usage.record(
        agent_id="a1",
        user_id=uid,
        input_tokens=7,
        output_tokens=3,
        source="chat",
    )
    assert usage.total_tokens_for_user(uid) == 10
    pool.close()
