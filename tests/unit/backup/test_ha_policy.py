"""HA backup/restore operational guardrails."""

from __future__ import annotations

from pathlib import Path

import pytest

from octop.infra.backup.ha_policy import (
    assert_ha_cli_auto_backup_allowed,
    assert_ha_cli_backup_output,
    assert_no_live_ha_replicas,
)
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.ha_state import HaStateRepo
from octop.infra.errors import ErrorCode, OctopError


def test_ha_cli_backup_requires_output(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert_ha_cli_backup_output(None)
    monkeypatch.setenv("OCTOP_HA", "1")
    with pytest.raises(OctopError) as exc:
        assert_ha_cli_backup_output(None)
    assert exc.value.code is ErrorCode.HA_CAPABILITY_UNSUPPORTED
    assert exc.value.status == 409
    assert_ha_cli_backup_output(tmp_path / "dump.tar.gz")


def test_ha_cli_auto_backup_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    assert_ha_cli_auto_backup_allowed()
    monkeypatch.setenv("OCTOP_HA", "1")
    with pytest.raises(OctopError) as exc:
        assert_ha_cli_auto_backup_allowed()
    assert exc.value.code is ErrorCode.HA_CAPABILITY_UNSUPPORTED


def test_offline_restore_refuses_live_replicas(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = SqlitePool(tmp_path / "octop.db")
    run_migrations(db)
    ha = HaStateRepo(db)
    ha.touch_presence("replica-a")
    assert_no_live_ha_replicas(db)
    monkeypatch.setenv("OCTOP_HA", "1")
    with pytest.raises(OctopError) as exc:
        assert_no_live_ha_replicas(db)
    assert exc.value.code is ErrorCode.HA_CAPABILITY_UNSUPPORTED
    assert "replica-a" in exc.value.message
    ha.remove_presence("replica-a")
    assert_no_live_ha_replicas(db)
    db.close()
