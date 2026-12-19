"""CLI coverage for secrets escrow and HA backup guardrails."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from octop.cli.main import cli
from octop.infra.utils.paths import PathLayout


def _output(result) -> str:
    return result.output + (getattr(result, "stderr", "") or "")


def _bootstrap(home: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["init", "--admin-username", "alice", "--admin-password", "TestPass12", "--yes"],
        env={"HOME": str(home), "OCTOP_HOME": str(home / ".octop")},
    )
    assert result.exit_code == 0, _output(result)


def test_backup_secrets_export_import_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bootstrap(tmp_path)
    paths = PathLayout(tmp_path / ".octop")
    bundle = tmp_path / "secrets.escrow.json"
    monkeypatch.setenv("OCTOP_SECRETS_PASSPHRASE", "cli-test-passphrase")
    runner = CliRunner()
    exported = runner.invoke(
        cli,
        ["backup", "secrets", "export", "--home", str(paths.root), "--output", str(bundle)],
    )
    assert exported.exit_code == 0, _output(exported)
    assert bundle.is_file()
    imported = runner.invoke(
        cli,
        ["backup", "secrets", "import", "--home", str(paths.root), str(bundle)],
    )
    assert imported.exit_code == 0, _output(imported)
    verified = runner.invoke(
        cli,
        ["backup", "secrets", "verify", "--home", str(paths.root)],
    )
    assert verified.exit_code == 0, _output(verified)
    assert "failed: 0" in verified.output


def test_backup_ha_cli_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bootstrap(tmp_path)
    monkeypatch.setenv("OCTOP_HA", "1")
    runner = CliRunner()
    created = runner.invoke(cli, ["backup", "create", "--home", str(tmp_path / ".octop")])
    assert created.exit_code != 0
    assert "HA mode" in _output(created)
    auto = runner.invoke(cli, ["backup", "auto", "run", "--home", str(tmp_path / ".octop")])
    assert auto.exit_code != 0
    assert "HA mode" in _output(auto)
