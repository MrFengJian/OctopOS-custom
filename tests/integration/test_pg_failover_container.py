"""Containerized PostgreSQL primary/standby promotion drill.

Skipped unless ``OCTOP_TEST_DOCKER_PG=1`` and Docker can run the pgvector image.
Verifies: streaming replication, write rejection on standby, promotion,
connection reuse after promotion, DB-clock lease takeover, session advisory
lock release after the old primary dies, migration lock reacquisition, and
realtime frame publishing on the promoted primary.
"""

from __future__ import annotations

import contextlib
import shutil
import socket
import subprocess
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

_IMAGE = "pgvector/pgvector:pg16"
pytestmark = pytest.mark.postgresql


def _docker_enabled() -> bool:
    import os

    return os.environ.get("OCTOP_TEST_DOCKER_PG") == "1" and bool(shutil.which("docker"))


requires_docker_pg = pytest.mark.skipif(
    not _docker_enabled(),
    reason="set OCTOP_TEST_DOCKER_PG=1 with Docker to run containerized PG failover drill",
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _docker(
    *args: str, check: bool = True, timeout: float = 120.0
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["docker", *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if check and result.returncode != 0:
        raise AssertionError(
            f"docker {' '.join(args[:3])} failed ({result.returncode}): "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    return result


def _wait_until(predicate, *, timeout: float = 30.0, interval: float = 0.2) -> None:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            if predicate():
                return
        except Exception as exc:  # connection not ready yet
            last_error = exc
        time.sleep(interval)
    raise AssertionError(f"condition not met within {timeout}s: {last_error!r}")


@contextmanager
def _pg_primary_standby() -> Iterator[tuple[str, str, str, str]]:
    primary_port = _free_port()
    standby_port = _free_port()
    suffix = uuid.uuid4().hex[:8]
    network = f"octop-pg-drill-{suffix}"
    primary_name = f"octop-pg-drill-primary-{suffix}"
    standby_name = f"octop-pg-drill-standby-{suffix}"
    _docker("network", "create", network)
    try:
        _docker(
            "run",
            "-d",
            "--name",
            primary_name,
            "--network",
            network,
            "-p",
            f"127.0.0.1:{primary_port}:5432",
            "-e",
            "POSTGRES_USER=octop",
            "-e",
            "POSTGRES_PASSWORD=octop",
            "-e",
            "POSTGRES_DB=octop",
            _IMAGE,
            "postgres",
            "-c",
            "wal_level=replica",
            "-c",
            "max_wal_senders=10",
            "-c",
            "hot_standby=on",
        )

        def primary_ready() -> bool:
            out = _docker(
                "exec",
                primary_name,
                "sh",
                "-c",
                "PGPASSWORD=octop psql -h 127.0.0.1 -U octop -d octop -Atc 'select 1'",
                check=False,
            )
            return out.returncode == 0 and out.stdout.strip() == "1"

        _wait_until(primary_ready, timeout=60.0)
        _docker(
            "exec",
            primary_name,
            "sh",
            "-c",
            "echo 'host replication all all scram-sha-256' >> /var/lib/postgresql/data/pg_hba.conf "
            "&& PGPASSWORD=octop psql -h 127.0.0.1 -U octop -d octop -c 'select pg_reload_conf()'",
        )
        _docker(
            "run",
            "-d",
            "--name",
            standby_name,
            "--network",
            network,
            "-p",
            f"127.0.0.1:{standby_port}:5432",
            "-e",
            "PGPASSWORD=octop",
            "--entrypoint",
            "/bin/bash",
            _IMAGE,
            "-c",
            "set -e; "
            f"until pg_isready -h {primary_name} -U octop -d octop; do sleep 1; done; "
            "rm -rf /var/lib/postgresql/data/*; "
            "chown postgres:postgres /var/lib/postgresql/data; "
            "chmod 700 /var/lib/postgresql/data; "
            f"gosu postgres pg_basebackup -h {primary_name} -D /var/lib/postgresql/data "
            "-U octop -Fp -Xs -R -P; "
            "chmod 700 /var/lib/postgresql/data; "
            "exec gosu postgres postgres -c hot_standby=on",
        )

        def standby_ready() -> bool:
            if (
                _docker(
                    "exec", standby_name, "pg_isready", "-U", "octop", "-d", "octop", check=False
                ).returncode
                != 0
            ):
                return False
            out = _docker(
                "exec",
                standby_name,
                "psql",
                "-At",
                "-U",
                "octop",
                "-d",
                "octop",
                "-c",
                "select pg_is_in_recovery() || '|' || coalesce("
                "(select status from pg_stat_wal_receiver), '')",
                check=False,
            )
            return out.returncode == 0 and out.stdout.strip() == "true|streaming"

        _wait_until(standby_ready, timeout=60.0)
        yield (
            f"postgresql://octop:octop@127.0.0.1:{primary_port}/octop",
            f"postgresql://octop:octop@127.0.0.1:{standby_port}/octop",
            primary_name,
            standby_name,
        )
    finally:
        for name in (standby_name, primary_name):
            _docker("rm", "-f", name, check=False)
        _docker("network", "rm", network, check=False)


@requires_docker_pg
def test_primary_standby_promotion_recovers_leases_locks_and_realtime() -> None:
    import psycopg

    from octop.infra.db.migrate import run_migrations
    from octop.infra.db.pool import PostgresPool
    from octop.infra.db.repos.ha_state import HaStateRepo
    from octop.infra.db.repos.realtime import RealtimeFrameRepo

    with _pg_primary_standby() as (primary_url, standby_url, primary_name, standby_name):
        primary = PostgresPool(primary_url)
        standby = PostgresPool(standby_url)
        lock_conn = psycopg.connect(primary_url, autocommit=True, connect_timeout=5)
        try:
            run_migrations(primary)

            # Wait until standby has replayed the migrated schema.
            def schema_replicated() -> bool:
                with standby.connect() as conn:
                    row = conn.execute("SELECT to_regclass('public.users')").fetchone()
                return row is not None and row[0] is not None

            _wait_until(schema_replicated, timeout=15.0)

            with (
                pytest.raises(psycopg.errors.ReadOnlySqlTransaction),
                standby.transaction() as conn,
            ):
                conn.execute("CREATE TABLE should_fail_on_standby(x INTEGER)")

            ha_primary = HaStateRepo(primary)
            assert ha_primary.claim_job("failover:lease", "replica-a", lease_seconds=2) is True
            repo_primary = RealtimeFrameRepo(primary)
            first_ids = repo_primary.publish_many(
                [("replica-a", "user", "21", '{"n":1}'), ("replica-a", "user", "21", '{"n":2}')]
            )
            assert len(set(first_ids)) == 2

            key = "octop:failover:session-lock"
            assert bool(
                lock_conn.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (key,)).fetchone()[0]
            )

            # Wait until rows and leases replicate to standby (read-only queries).
            def replicated() -> bool:
                with standby.connect() as conn:
                    row = conn.execute("SELECT COUNT(*) FROM realtime_frames").fetchone()
                    lease = conn.execute(
                        "SELECT owner_instance_id FROM job_claims WHERE job_key = ?",
                        ("failover:lease",),
                    ).fetchone()
                return (
                    row is not None
                    and int(row[0]) >= 2
                    and lease is not None
                    and str(lease[0]) == "replica-a"
                )

            _wait_until(replicated, timeout=15.0)

            # Crash the primary and promote the standby to the new writable primary.
            _docker("kill", primary_name)
            _docker(
                "exec",
                standby_name,
                "gosu",
                "postgres",
                "pg_ctl",
                "promote",
                "-D",
                "/var/lib/postgresql/data",
            )

            def promoted() -> bool:
                with standby.connect() as conn:
                    row = conn.execute("SELECT pg_is_in_recovery()").fetchone()
                return row is not None and bool(row[0]) is False

            _wait_until(promoted, timeout=30.0)

            # Existing pool connections work on the promoted primary.
            ha_standby = HaStateRepo(standby)
            # Wait for the 2s lease claimed on the old primary to expire (DB clock).
            _wait_until(
                lambda: ha_standby.claim_job("failover:lease", "replica-b", lease_seconds=30),
                timeout=10.0,
            )

            # Session advisory lock held by the dead primary connection was released.
            with psycopg.connect(standby_url, autocommit=True, connect_timeout=5) as new_conn:
                assert bool(
                    new_conn.execute(
                        "SELECT pg_try_advisory_lock(hashtext(%s))", (key,)
                    ).fetchone()[0]
                )

            # Migrations lock can be acquired on the new primary.
            run_migrations(standby)
            repo_standby = RealtimeFrameRepo(standby)
            next_id = repo_standby.publish(
                origin_instance_id="replica-b",
                target_kind="user",
                target_key="22",
                frame_json='{"n":3}',
            )
            assert next_id > 0
        finally:
            with contextlib.suppress(Exception):
                lock_conn.close()
            with contextlib.suppress(Exception):
                standby.close()
            with contextlib.suppress(Exception):
                primary.close()
