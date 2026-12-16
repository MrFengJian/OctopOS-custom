"""OCTOP_HA guard: the HA profile requires the PostgreSQL control plane."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from octop.config import DatabaseConfig, OctopConfig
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
