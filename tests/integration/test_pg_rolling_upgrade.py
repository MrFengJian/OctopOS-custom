"""PostgreSQL N-1 → N rolling-upgrade compatibility with two pools/replicas."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from tests.support.postgresql import postgres_test_schema, requires_postgresql

pytestmark = [requires_postgresql, pytest.mark.postgresql]


def test_old_replica_stays_ready_and_can_write_after_schema_66_migration(
    tmp_path: Path,
) -> None:
    from octop.infra.db import octopos_migrations
    from octop.infra.db.migrate import run_migrations
    from octop.infra.db.octopos_migrations import effective_current_version
    from octop.infra.db.pool import PostgresPool
    from octop.infra.db.repos.agents import AgentRepo
    from octop.infra.db.repos.threads import ThreadRepo
    from octop.infra.db.repos.usage import UsageRepo
    from octop.infra.db.repos.users import UserRepo
    from octop.infra.gateway.threads import ThreadRegistry
    from octop.infra.utils.ulid import new_ulid

    old_migrations = tmp_path / "octopos_migrations_v64"
    old_migrations.mkdir()
    for path in sorted(octopos_migrations.MIGRATIONS_DIR.iterdir()):
        if path.name.startswith(("065_", "066_")):
            continue
        shutil.copy2(path, old_migrations / path.name)

    with postgres_test_schema("rolling_upgrade") as url:
        old_pool = PostgresPool(url)
        new_pool = PostgresPool(url)
        original_dir = octopos_migrations.MIGRATIONS_DIR
        try:
            # Start the old replica at the previous release schema (v64).
            octopos_migrations.MIGRATIONS_DIR = old_migrations
            try:
                run_migrations(old_pool)
            finally:
                octopos_migrations.MIGRATIONS_DIR = original_dir
            assert effective_current_version(old_pool) == 64

            users = UserRepo(old_pool)
            uid = users.create(username="rolling-user", password_hash="x", role="admin")
            agent_id = new_ulid()
            AgentRepo(old_pool).create(agent_id=agent_id, user_id=uid, name="old-bot")
            sk = ThreadRegistry.dashboard_key(agent_id=agent_id, user_id=uid)
            tid = new_ulid()
            ThreadRepo(old_pool).insert(
                thread_id=tid,
                agent_id=agent_id,
                user_id=uid,
                channel_type="dashboard",
                session_key=sk,
            )

            # New replica starts, acquires the migration lock and upgrades to v66
            # while the old replica keeps serving traffic.
            run_migrations(new_pool)
            assert effective_current_version(new_pool) == 66
            assert effective_current_version(old_pool) == 66
            # Old build expects v64; readiness uses current >= expected.
            assert effective_current_version(old_pool) >= 64

            # Old replica reads existing rows and writes new ones.
            assert users.get(uid) is not None
            assert AgentRepo(old_pool).get(agent_id) is not None
            assert ThreadRepo(old_pool).get(tid) is not None
            old_thread = new_ulid()
            ThreadRepo(old_pool).insert(
                thread_id=old_thread,
                agent_id=agent_id,
                user_id=uid,
                channel_type="dashboard",
                session_key=sk,
                title="served by old replica",
            )
            assert ThreadRepo(new_pool).get(old_thread) is not None

            # An old-flow usage INSERT (no explicit rollup statement) still
            # updates the v65 rollup through the database trigger.
            usage = UsageRepo(old_pool)
            usage.record(
                agent_id=agent_id,
                user_id=uid,
                input_tokens=11,
                output_tokens=9,
                source="chat",
            )
            assert UsageRepo(new_pool).total_tokens_for_user(uid) == 20
            users_after = UserRepo(new_pool)
            assert users_after.get(uid) is not None
        finally:
            new_pool.close()
            old_pool.close()
