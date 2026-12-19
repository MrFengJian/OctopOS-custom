"""OCTOP_HA guard: the HA profile requires the PostgreSQL control plane."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from octop.config import DatabaseConfig, OctopConfig, parse_database_config
from octop.infra.db.factory import open_database
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.ha import assert_ha_database_supported, ha_enabled
from octop.infra.server import OctopServer
from octop.infra.utils.paths import PathLayout


def test_ha_enabled_reads_truthy_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OCTOP_HA", raising=False)
    assert ha_enabled() is False
    monkeypatch.setenv("OCTOP_HA", "1")
    assert ha_enabled() is True
    monkeypatch.setenv("OCTOP_HA", "off")
    assert ha_enabled() is False


def test_ha_guard_allows_postgres_and_rejects_sqlite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OCTOP_HA", "1")
    assert_ha_database_supported(SimpleNamespace(is_postgresql=True, driver="postgresql"))
    with pytest.raises(OctopError) as exc:
        assert_ha_database_supported(DatabaseConfig())
    assert exc.value.code is ErrorCode.INTERNAL_ERROR
    assert "PostgreSQL" in exc.value.message


def test_open_database_rejects_sqlite_under_ha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOP_HA", "1")
    paths = PathLayout(tmp_path / ".octop")
    paths.ensure_root()
    with pytest.raises(OctopError):
        open_database(OctopConfig(database=DatabaseConfig()), paths)


async def test_server_start_rejects_sqlite_under_ha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOP_HA", "1")
    server = OctopServer(home=tmp_path / ".octop")
    with pytest.raises(OctopError) as exc:
        await server.start()
    assert exc.value.code is ErrorCode.INTERNAL_ERROR
    assert "PostgreSQL" in exc.value.message


async def test_ha_disables_setup_wizard_tls_and_auto_renewal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import Mock

    from octop.api.routers import setup, tls
    from octop.infra.setup.tls.manager import TlsManager
    from octop.infra.setup.tls.renewal import install_auto_renewal_job

    monkeypatch.setenv("OCTOP_HA", "1")
    with pytest.raises(OctopError) as exc:
        await setup.begin_setup(request=None, server=None)
    assert exc.value.status == 409

    with pytest.raises(OctopError) as exc:
        await tls.tls_issue(
            body=tls.IssueBody(domain="example.com"), request=None, _=None, server=None
        )
    assert exc.value.code is ErrorCode.TLS_NOT_ELIGIBLE

    with pytest.raises(OctopError) as exc:
        await TlsManager().start_issue(domain="example.com", config=None, paths=None)
    assert exc.value.code is ErrorCode.TLS_NOT_ELIGIBLE

    cron = Mock()
    install_auto_renewal_job(cron, paths=None)
    cron.schedule_system_job.assert_not_called()


# ---------------------------------------------------------------------------
# HA runtime configuration checks (WP1.1)
# ---------------------------------------------------------------------------


def _agent_row(agent_id: str = "a1", name: str = "bot", backend: Any = None) -> Any:
    import json

    return SimpleNamespace(
        agent_id=agent_id,
        name=name,
        config_json=json.dumps({"backend": backend} if backend is not None else {}),
    )


def _services(
    *,
    dialect: str = "postgresql",
    agents: list[Any] | None = None,
    db: Any = None,
) -> Any:
    return SimpleNamespace(
        db=db if db is not None else SimpleNamespace(dialect=dialect),
        agent_repo=SimpleNamespace(list_all=lambda include_disabled=False: list(agents or [])),
        storage_backend_repo=None,
    )


def _checker(services: Any, **kwargs: Any) -> Any:
    from octop.infra.ha import HAConfigChecker

    return HAConfigChecker(
        config=OctopConfig(),
        services=services,
        instance_id="replica-a",
        version="1.0.3b9",
        **kwargs,
    )


def test_ha_checker_disabled_returns_empty_report(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OCTOP_HA", raising=False)
    report = _checker(_services(dialect="sqlite")).validate(probe=True)
    assert report.ok
    assert report.warnings == ()
    assert report.detail == ""


def test_ha_checker_rejects_sqlite_dialect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OCTOP_HA", "1")
    report = _checker(_services(dialect="sqlite")).validate()
    assert not report.ok
    assert report.reason == "ha_requires_postgresql"
    assert "PostgreSQL" in report.detail


def test_ha_checker_validates_trusted_proxies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OCTOP_HA", "1")
    monkeypatch.delenv("OCTOP_TRUSTED_PROXIES", raising=False)
    report = _checker(_services()).validate()
    assert report.ok
    assert any("OCTOP_TRUSTED_PROXIES" in warning for warning in report.warnings)

    monkeypatch.setenv("OCTOP_TRUSTED_PROXIES", "10.0.0.0/8, not-an-ip")
    report = _checker(_services()).validate()
    assert not report.ok
    assert report.reason == "invalid_trusted_proxies"
    assert "not-an-ip" in report.detail

    monkeypatch.setenv("OCTOP_TRUSTED_PROXIES", "127.0.0.0/8, ::1")
    report = _checker(_services()).validate()
    assert report.ok
    assert any("loopback" in warning for warning in report.warnings)

    monkeypatch.setenv("OCTOP_TRUSTED_PROXIES", "10.0.0.0/8, 192.168.0.0/16")
    report = _checker(_services()).validate()
    assert report.ok
    assert not any("OCTOP_TRUSTED_PROXIES" in warning for warning in report.warnings)


def test_ha_checker_local_backend_warns_then_strict_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OCTOP_HA", "1")
    monkeypatch.setenv("OCTOP_TRUSTED_PROXIES", "10.0.0.0/8")
    monkeypatch.delenv("OCTOP_HA_STRICT_WORKSPACE", raising=False)
    local_agent = _agent_row(backend={"type": "local_shell", "root_dir": "/data"})
    report = _checker(_services(agents=[local_agent])).validate()
    assert report.ok
    assert any("local_shell" in warning for warning in report.warnings)

    monkeypatch.setenv("OCTOP_HA_STRICT_WORKSPACE", "1")
    report = _checker(_services(agents=[local_agent])).validate()
    assert not report.ok
    assert report.reason == "workspace_backend_not_migratable"
    assert "local_shell" in report.detail
    assert "a1" in report.detail


def test_ha_checker_accepts_migratable_backends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OCTOP_HA", "1")
    monkeypatch.setenv("OCTOP_TRUSTED_PROXIES", "10.0.0.0/8")
    monkeypatch.setenv("OCTOP_HA_STRICT_WORKSPACE", "1")
    agents = [
        _agent_row("a1", "s3-bot", {"type": "s3", "bucket": "b"}),
        _agent_row("a2", "pg-bot", {"type": "postgres", "host": "db"}),
        _agent_row("a3", "sandbox-bot", {"type": "opensandbox"}),
    ]
    report = _checker(_services(agents=agents)).validate()
    assert report.ok
    assert report.warnings == ()


def test_ha_checker_reports_invalid_and_composite_backends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from octop.infra.ha import inspect_workspace_backend

    monkeypatch.setenv("OCTOP_HA", "1")
    monkeypatch.setenv("OCTOP_TRUSTED_PROXIES", "10.0.0.0/8")
    monkeypatch.delenv("OCTOP_HA_STRICT_WORKSPACE", raising=False)
    composite = {
        "type": "composite",
        "default": {"type": "postgres", "host": "db"},
        "routes": {"/tmp": {"type": "filesystem", "root_dir": "/tmp"}},
    }
    report = _checker(_services(agents=[_agent_row(backend=composite)])).validate()
    assert report.ok  # warn mode
    assert any("filesystem" in warning for warning in report.warnings)

    named_agent = _agent_row(backend={"type": "named", "name": "missing"})
    report = _checker(_services(agents=[named_agent])).validate()
    assert not report.ok
    assert report.reason == "workspace_backend_invalid"
    assert inspect_workspace_backend({"type": "docker"}) is not None


def test_ha_checker_probes_and_caches_workspace_backends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OCTOP_HA", "1")
    monkeypatch.setenv("OCTOP_TRUSTED_PROXIES", "10.0.0.0/8")
    monkeypatch.setenv("OCTOP_HA_STRICT_WORKSPACE", "1")
    calls: list[dict[str, Any]] = []

    def ok_probe(spec: dict[str, Any]) -> dict[str, Any]:
        calls.append(spec)
        return {"ok": True}

    agent = _agent_row(backend={"type": "s3", "bucket": "b", "region": "r"})
    checker = _checker(_services(agents=[agent]), probe_fn=ok_probe, probe_cache_seconds=60)
    report = checker.validate(probe=True)
    assert report.ok
    assert len(calls) == 1
    checker.validate(probe=True)
    assert len(calls) == 1

    def fail_probe(_spec: dict[str, Any]) -> dict[str, Any]:
        return {"ok": False, "message": "connection refused"}

    bad_checker = _checker(_services(agents=[agent]), probe_fn=fail_probe)
    report = bad_checker.validate(probe=True)
    assert not report.ok
    assert report.reason == "workspace_backend_unreachable"
    assert "connection refused" in report.detail
    assert "a1" in report.detail


def test_ha_checker_probe_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    monkeypatch.setenv("OCTOP_HA", "1")
    monkeypatch.setenv("OCTOP_TRUSTED_PROXIES", "10.0.0.0/8")
    agent = _agent_row(backend={"type": "postgres", "host": "db"})

    def slow_probe(_spec: dict[str, Any]) -> dict[str, Any]:
        time.sleep(0.2)
        return {"ok": True}

    checker = _checker(
        _services(agents=[agent]),
        probe_fn=slow_probe,
        probe_timeout=0.05,
    )
    report = checker.validate(probe=True)
    assert not report.ok
    assert report.reason == "workspace_backend_unreachable"
    assert "timed out" in report.detail


def test_ha_checker_warns_on_peer_version_and_timezone_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from octop.infra.db.repos.ha_state import InstancePresenceRow

    monkeypatch.setenv("OCTOP_HA", "1")
    monkeypatch.setenv("OCTOP_TRUSTED_PROXIES", "10.0.0.0/8")
    monkeypatch.setattr(
        "octop.infra.db.repos.ha_state.HaStateRepo.list_presence",
        lambda self, ttl_seconds=60: [
            InstancePresenceRow(
                instance_id="replica-b",
                last_seen_at=1,
                version="9.9.9",
                timezone="UTC",
            )
        ],
    )
    checker = _checker(_services())
    report = checker.validate()
    assert report.ok
    assert any("9.9.9" in warning for warning in report.warnings)
    assert any("UTC" in warning for warning in report.warnings)


def test_ha_startup_check_warn_and_strict(monkeypatch: pytest.MonkeyPatch) -> None:
    from octop.infra.ha import validate_ha_startup

    monkeypatch.setenv("OCTOP_HA", "1")
    monkeypatch.setenv("OCTOP_TRUSTED_PROXIES", "10.0.0.0/8")
    monkeypatch.delenv("OCTOP_HA_STRICT_WORKSPACE", raising=False)
    agent = _agent_row(backend={"type": "local_shell"})
    checker = _checker(_services(agents=[agent]))
    report = validate_ha_startup(checker)
    assert report.ok
    assert report.warnings

    monkeypatch.setenv("OCTOP_HA_STRICT_WORKSPACE", "1")
    with pytest.raises(OctopError) as exc:
        validate_ha_startup(_checker(_services(agents=[agent])))
    assert exc.value.code is ErrorCode.INTERNAL_ERROR
    assert "workspace_backend_not_migratable" in str(exc.value.details)
    assert "local_shell" in exc.value.message


def test_agent_workspace_backend_guard_respects_strict_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from octop.infra.ha import assert_agent_workspace_backend_allowed

    monkeypatch.setenv("OCTOP_HA", "1")
    monkeypatch.delenv("OCTOP_HA_STRICT_WORKSPACE", raising=False)
    assert_agent_workspace_backend_allowed(None, label="agent test")
    assert_agent_workspace_backend_allowed({"type": "s3", "bucket": "b"})

    monkeypatch.setenv("OCTOP_HA_STRICT_WORKSPACE", "1")
    with pytest.raises(OctopError) as exc:
        assert_agent_workspace_backend_allowed(None, label="agent test")
    assert exc.value.code is ErrorCode.WORKSPACE_BACKEND_NOT_MIGRATABLE
    assert "local_shell" in exc.value.message


def test_ha_checker_warns_about_node_local_feishu_cache_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from octop.infra.ha import HAConfigChecker

    monkeypatch.setenv("OCTOP_HA", "1")

    services = SimpleNamespace(
        db=SimpleNamespace(dialect="postgresql"),
        agent_repo=SimpleNamespace(list_all=lambda include_disabled=False: []),
        storage_backend_repo=None,
        channel_repo=SimpleNamespace(
            list_all=lambda include_disabled=False: [
                SimpleNamespace(channel_id="ch-feishu", kind="feishu", enabled=1)
            ]
        ),
        connector_repo=SimpleNamespace(
            list_all=lambda: [
                SimpleNamespace(instance_id="conn-cli", kind="feishu-cli"),
                SimpleNamespace(instance_id="conn-obsidian", kind="obsidian-cli"),
            ]
        ),
    )
    checker = HAConfigChecker(
        config=OctopConfig(),
        services=services,
        instance_id="inst-a",
        version="1.0.0",
    )
    report = checker.validate(probe=False, strict=True)
    joined = " ".join(report.warnings)
    assert "feishu-dedup.sqlite" in joined
    # connector-cli login state is shared via connector_cli_state now.
    assert "connector-cli" not in joined
    assert "obsidian-cli" in joined and "conn-obsidian" in joined


def test_ha_local_capability_matrix_rejects_obsidian_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    from octop.infra.connectors.builder import validate_create_credentials
    from octop.infra.ha import assert_ha_local_capability_allowed

    monkeypatch.delenv("OCTOP_HA", raising=False)
    assert_ha_local_capability_allowed("obsidian-cli")
    creds = validate_create_credentials("obsidian-cli", {"vault": "Notes"})
    assert creds["vault"] == "Notes"

    monkeypatch.setenv("OCTOP_HA", "1")
    with pytest.raises(OctopError) as exc:
        assert_ha_local_capability_allowed("obsidian-cli")
    assert exc.value.code is ErrorCode.HA_CAPABILITY_UNSUPPORTED
    assert exc.value.details["capability"] == "obsidian-cli"
    with pytest.raises(OctopError) as exc2:
        validate_create_credentials("obsidian-cli", {"vault": "Notes"})
    assert exc2.value.code is ErrorCode.HA_CAPABILITY_UNSUPPORTED
    from octop.infra.connectors.gateway.adapters import obsidian_cli

    with pytest.raises(OctopError) as exc3:
        obsidian_cli.probe_credentials({"vault": "Notes"})
    assert exc3.value.code is ErrorCode.HA_CAPABILITY_UNSUPPORTED
    # connectors whose state is shared (Feishu CLI) are still allowed.
    assert validate_create_credentials("feishu-cli", {"app_id": "cli_x", "app_secret": "sec"})[
        "cli_config_key"
    ]


def test_ha_checker_pgbouncer_transaction_pooling_requires_direct_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from octop.infra.ha import HAConfigChecker

    monkeypatch.setenv("OCTOP_HA", "1")
    monkeypatch.setenv("OCTOP_TRUSTED_PROXIES", "10.0.0.0/8")
    pg = DatabaseConfig(
        driver="postgresql",
        host="pooler.example",
        database="octop",
        user="octop",
        pooling_mode="transaction",
    )
    checker = HAConfigChecker(
        config=OctopConfig(database=pg),
        services=_services(),
        instance_id="replica-a",
        version="1.0.0",
    )
    report = checker.validate()
    assert not report.ok
    assert report.reason == "ha_postgres_transaction_pooling_requires_direct_url"

    pooled = {
        "driver": "postgresql",
        "host": "pooler.example",
        "database": "octop",
        "user": "octop",
        "url": "postgresql://octop:x@pooler.example:6432/octop",
        "pooling_mode": "transaction",
        "direct_url": "postgresql://octop:x@pooler.example:6432/octop",
    }
    checker = HAConfigChecker(
        config=OctopConfig(database=parse_database_config(pooled)),
        services=_services(),
        instance_id="replica-a",
        version="1.0.0",
    )
    report = checker.validate()
    assert not report.ok
    assert report.reason == "ha_postgres_transaction_pooling_direct_url_is_pooled"


def test_ha_checker_warns_on_transaction_pooling_and_disabled_tls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from octop.infra.ha import HAConfigChecker

    monkeypatch.setenv("OCTOP_HA", "1")
    monkeypatch.setenv("OCTOP_TRUSTED_PROXIES", "10.0.0.0/8")
    pg = parse_database_config(
        {
            "driver": "postgresql",
            "host": "pooler.example",
            "database": "octop",
            "user": "octop",
            "url": "postgresql://octop:x@pooler.example:6432/octop",
            "pooling_mode": "transaction",
            "direct_url": "postgresql://octop:x@db.example:5432/octop",
            "sslmode": "disable",
        }
    )
    checker = HAConfigChecker(
        config=OctopConfig(database=pg),
        services=_services(),
        instance_id="replica-a",
        version="1.0.0",
    )
    report = checker.validate()
    assert report.ok
    joined = " ".join(report.warnings)
    assert "transaction pooling" in joined
    assert "sslmode=disable" in joined


def test_open_database_rejects_transaction_pooling_without_direct_url(
    tmp_path: Path,
) -> None:
    paths = PathLayout(tmp_path / ".octop")
    paths.ensure_root()
    cfg = OctopConfig(
        database=DatabaseConfig(
            driver="postgresql",
            host="pooler.example",
            database="octop",
            user="octop",
            pooling_mode="transaction",
        )
    )
    with pytest.raises(OctopError) as exc:
        open_database(cfg, paths)
    assert exc.value.code is ErrorCode.INTERNAL_ERROR
    assert "direct_url" in exc.value.message


def test_ha_checker_warns_about_node_local_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from octop.infra.ha import HAConfigChecker

    monkeypatch.setenv("OCTOP_HA", "1")
    paths = PathLayout(tmp_path / ".octop")
    paths.ensure_root()
    (paths.root / "env").write_text("FOO=bar\n", encoding="utf-8")
    checker = HAConfigChecker(
        config=OctopConfig(),
        services=_services(),
        paths=paths,
        instance_id="inst-a",
        version="1.0.0",
    )
    report = checker.validate(probe=False, strict=True)
    joined = " ".join(report.warnings)
    assert "node-local env file" in joined
    assert "deployment/Helm env" in joined
