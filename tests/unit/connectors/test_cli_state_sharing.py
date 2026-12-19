"""Shared encrypted connector-cli state: failover materialization and sync."""

from __future__ import annotations

import asyncio
import hashlib
import sys
from pathlib import Path
from typing import Any

import pytest
from tests.support.fakes import fake_bin_path
from tests.support.postgresql import postgres_test_schema, requires_postgresql

from octop.config import OctopConfig
from octop.infra.connectors.cli_state import (
    STATE_MARKER_NAME,
    CliStateError,
    CliStateStore,
    binding_for_creds,
)
from octop.infra.connectors.crypto import encrypt_credentials
from octop.infra.connectors.gateway import agently_auth
from octop.infra.connectors.gateway.adapters import agently_cli, dingtalk_cli, feishu_cli, wecom_cli
from octop.infra.connectors.service import ConnectorService
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import PostgresPool, SqlitePool
from octop.infra.db.repos.connector_cli_state import ConnectorCliStateRepo
from octop.infra.db.repos.connectors import ConnectorRepo
from octop.infra.db.repos.secrets import SecretRepo
from octop.infra.db.repos.settings import SettingsRepo
from octop.infra.db.repos.users import UserRepo


@pytest.fixture
def pool(tmp_path: Path) -> SqlitePool:
    db = SqlitePool(tmp_path / "octop.db")
    run_migrations(db)
    return db


def _store(pool: SqlitePool) -> tuple[CliStateStore, ConnectorCliStateRepo]:
    repo = ConnectorCliStateRepo(pool)
    return (
        CliStateStore(
            repo=repo,
            secret_repo=SecretRepo(pool),
        ),
        repo,
    )


def _service(pool: SqlitePool) -> tuple[ConnectorService, ConnectorRepo]:
    repo = ConnectorRepo(pool)
    return (
        ConnectorService(
            repo=repo,
            secret_repo=SecretRepo(pool),
            settings_repo=SettingsRepo(pool),
            config=OctopConfig(),
        ),
        repo,
    )


def test_store_roundtrip_sync_logout_and_ignore_transient(tmp_path: Path, pool: SqlitePool) -> None:
    store, repo = _store(pool)
    dir_a = tmp_path / "a" / "connector-cli" / "feishu-cli" / "k1"
    (dir_a / "keychain").mkdir(parents=True)
    (dir_a / "config.json").write_text('{"app":"a"}', encoding="utf-8")
    (dir_a / "keychain" / "token.json").write_text("secret-token-v1", encoding="utf-8")
    (dir_a / "attachments").mkdir()
    (dir_a / "attachments" / "upload.txt").write_text("private attachment", encoding="utf-8")
    (dir_a / "locks").mkdir()
    (dir_a / "locks" / "refresh.lock").write_text("", encoding="utf-8")
    (dir_a / "transient.tmp").write_text("temp", encoding="utf-8")

    assert store.materialize("feishu-cli", "k1", dir_a) is True
    row = repo.get("feishu-cli", "k1")
    assert row is not None and row.revision == 1
    assert b"secret-token-v1" not in row.blob
    assert (dir_a / STATE_MARKER_NAME).is_file()

    dir_b = tmp_path / "b" / "connector-cli" / "feishu-cli" / "k1"
    # Legacy node-local state without a marker loses to the control-plane copy.
    (dir_b / "keychain").mkdir(parents=True)
    (dir_b / "keychain" / "token.json").write_text("stale-legacy", encoding="utf-8")
    assert store.materialize("feishu-cli", "k1", dir_b) is True
    assert (dir_b / "config.json").read_text(encoding="utf-8") == '{"app":"a"}'
    assert (dir_b / "keychain" / "token.json").read_text(encoding="utf-8") == "secret-token-v1"
    assert not (dir_b / "attachments").exists()
    assert not (dir_b / "locks").exists()
    assert not (dir_b / "transient.tmp").exists()

    # Token refresh on replica B is uploaded; replica A materializes the new token.
    (dir_b / "keychain" / "token.json").write_text("secret-token-v2", encoding="utf-8")
    assert store.commit("feishu-cli", "k1", dir_b) is True
    row = repo.get("feishu-cli", "k1")
    assert row is not None and row.revision == 2
    assert store.materialize("feishu-cli", "k1", dir_a) is True
    assert (dir_a / "keychain" / "token.json").read_text(encoding="utf-8") == "secret-token-v2"

    # Logout removes the token on replica A; the tombstone clears replica B's cache.
    (dir_a / "keychain" / "token.json").unlink()
    assert store.commit("feishu-cli", "k1", dir_a) is True
    assert store.materialize("feishu-cli", "k1", dir_b) is True
    assert not (dir_b / "keychain" / "token.json").exists()
    assert (dir_b / "config.json").is_file()
    row = repo.get("feishu-cli", "k1")
    assert row is not None and row.revision == 3

    assert store.delete("feishu-cli", "k1") is True
    assert repo.get("feishu-cli", "k1") is None


def test_repo_compare_and_swap_revision(pool: SqlitePool) -> None:
    repo = ConnectorCliStateRepo(pool)
    kwargs: dict[str, Any] = {
        "kind": "wecom-cli",
        "state_key": "k-cas",
        "blob": b"one",
        "digest": "d1",
        "size_bytes": 3,
        "owner_user_id": 1,
        "updated_by_instance": "a",
    }
    assert repo.insert(**kwargs) is True
    assert repo.insert(**kwargs) is False
    assert (
        repo.update(**{**kwargs, "blob": b"two", "digest": "d2", "expected_revision": 2}) is False
    )
    assert repo.update(**{**kwargs, "blob": b"two", "digest": "d2", "expected_revision": 1}) is True
    row = repo.get("wecom-cli", "k-cas")
    assert row is not None and row.revision == 2 and row.blob == b"two"


def test_archive_rejects_path_escape(tmp_path: Path, pool: SqlitePool) -> None:
    store, repo = _store(pool)
    payload = {
        "version": 1,
        "files": [{"path": "../escape.txt", "data": "ZXNjYXBl"}],
    }
    blob = encrypt_credentials(SecretRepo(pool), payload)
    with pool.transaction() as conn:
        conn.execute(
            "INSERT INTO connector_cli_state("
            "kind, state_key, blob, digest, revision, size_bytes, owner_user_id, "
            "updated_by_instance, updated_at) VALUES (?, ?, ?, ?, 1, 6, NULL, 'a', 1)",
            ("dingtalk-cli", "k-bad", blob, "0" * 64),
        )
    with pytest.raises(CliStateError):
        store.materialize("dingtalk-cli", "k-bad", tmp_path / "bad-target")
    assert not (tmp_path / "escape.txt").exists()


def _insert_user(pool: SqlitePool, username: str = "owner") -> int:
    return int(UserRepo(pool).create(username=username, password_hash="h", role="user"))


def test_feishu_complete_auth_materializes_on_another_replica(
    tmp_path: Path, pool: SqlitePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, repo = _service(pool)
    user_id = _insert_user(pool)
    instance_id = "feishu-inst"
    repo.create(
        instance_id=instance_id,
        user_id=user_id,
        kind="feishu-cli",
        display_name="Feishu",
        mcp_server_name=f"feishu-cli__{instance_id}",
    )
    svc.encrypt_and_store(
        instance_id=instance_id,
        payload={
            "app_id": "cli_app",
            "app_secret": "app-sec",
            "cli_config_key": "feishu-key",
            "internal_token": "tok",
        },
    )

    def fake_complete(
        *,
        config_dir: Path,
        app_id: str,
        app_secret: str,
        device_code: str,
    ) -> dict[str, Any]:
        assert (app_id, app_secret, device_code) == ("cli_app", "app-sec", "dev")
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "config.json").write_text('{"app":"feishu"}', encoding="utf-8")
        keychain = config_dir / "keychain"
        keychain.mkdir(exist_ok=True)
        (keychain / "user-token.json").write_text("user-token-A", encoding="utf-8")
        return {"ok": True, "identity": "user"}

    monkeypatch.setattr("octop.infra.connectors.service.complete_user_device_login", fake_complete)
    home_a = tmp_path / "home-a"
    monkeypatch.setenv("OCTOP_HOME", str(home_a))
    result = asyncio.run(
        svc.complete_feishu_user_auth_for_instance(
            instance_id, user_id, device_code="dev", cli_config_key="feishu-key"
        )
    )
    assert result["default_as"] == "user"
    state_repo = ConnectorCliStateRepo(pool)
    row = state_repo.get("feishu-cli", "feishu-key")
    assert row is not None and row.revision == 1
    assert b"user-token-A" not in row.blob

    # Replica B has a fresh OCTOP_HOME and no local connector-cli tree.
    home_b = tmp_path / "home-b"
    monkeypatch.setenv("OCTOP_HOME", str(home_b))
    monkeypatch.delenv("LARKSUITE_CLI_CONFIG_DIR", raising=False)
    monkeypatch.setattr(
        "octop.infra.connectors.gateway.adapters.feishu_cli.resolve_binary",
        lambda _name: fake_bin_path("lark-cli"),
    )
    monkeypatch.setattr(
        "octop.infra.connectors.gateway.feishu_creds.resolve_binary",
        lambda _name: fake_bin_path("lark-cli"),
    )
    monkeypatch.setattr(
        "octop.infra.connectors.gateway.feishu_creds.ensure_feishu_cli_config",
        lambda *args, **kwargs: None,
    )
    seen: dict[str, Any] = {}

    def fake_run(argv: list[str], **kwargs: Any) -> str:
        env = kwargs["env"]
        config_dir = Path(env["LARKSUITE_CLI_CONFIG_DIR"])
        seen["token"] = (config_dir / "keychain" / "user-token.json").read_text(encoding="utf-8")
        seen["argv"] = argv
        return '{"ok":true}'

    monkeypatch.setattr("octop.infra.connectors.gateway.adapters.feishu_cli.run_cli", fake_run)
    creds = svc.decrypt(instance_id)
    assert binding_for_creds(creds) is not None
    feishu_cli.call_tool(creds, "calendar", {"method": "+agenda", "args": {"days": 1}})
    assert seen["token"] == "user-token-A"
    assert (home_b / "connector-cli" / "feishu-cli" / "feishu-key").is_dir()

    svc.cleanup_cli_state(
        "feishu-cli",
        creds,
        instance_id=instance_id,
    )
    assert state_repo.get("feishu-cli", "feishu-key") is None


@pytest.mark.asyncio
async def test_agently_auth_shares_login_state_across_replicas(
    tmp_path: Path, pool: SqlitePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, repo = _service(pool)
    user_id = _insert_user(pool, "mail-owner")
    instance_id = "mail-inst"
    repo.create(
        instance_id=instance_id,
        user_id=user_id,
        kind="agently-cli",
        display_name="Mail",
        mcp_server_name=f"agently-cli__{instance_id}",
    )
    svc.encrypt_and_store(
        instance_id=instance_id,
        payload={"cli_config_key": "mail-key", "internal_token": "tok"},
    )

    script_dir = tmp_path / "scripts"
    script_dir.mkdir()
    (script_dir / "auth").write_text(
        """import json, os, pathlib, sys
home = pathlib.Path(os.environ["HOME"])
ws = os.environ["AGENTLY_WORKSPACE"]
command = sys.argv[1] if len(sys.argv) > 1 else "status"
workspace = home / ".agently-cli" / "agents" / ws
keychain = home / ".local" / "share" / ".agently-cli" / "agents" / ws
workspace.mkdir(parents=True, exist_ok=True)
keychain.mkdir(parents=True, exist_ok=True)
token = keychain / "token.json"
if command == "login":
    token.write_text("mail-token", encoding="utf-8")
elif command == "logout":
    token.unlink(missing_ok=True)
print(json.dumps({"ok": True, "data": {
    "logged_in": token.exists(),
    "token_status": "valid" if token.exists() else "missing",
}}), flush=True)
""",
        encoding="utf-8",
    )
    monkeypatch.chdir(script_dir)

    def fake_prepare(spec: Any, creds: dict[str, Any]) -> tuple[str, dict[str, str]]:
        assert spec.binary == "agently-cli"
        return sys.executable, agently_cli.prepare_env(creds)

    monkeypatch.setattr(agently_auth, "_prepare", fake_prepare)
    monkeypatch.setattr(agently_auth, "resolve_binary", lambda _name: sys.executable)

    home_a = tmp_path / "home-a"
    monkeypatch.setenv("OCTOP_HOME", str(home_a))
    started = await svc.agently_auth_for_instance(instance_id, user_id, "start")
    assert started["status"] in {"pending", "authorized"}
    # Wait for the bounded background login task to finish and commit its state.
    key = agently_auth._key("agently-cli", svc.decrypt(instance_id))
    session = agently_auth._sessions.get(key)
    if session is not None and session.task is not None:
        await asyncio.wait_for(session.task, 5)
    status_a = await svc.agently_auth_for_instance(instance_id, user_id, "status")
    assert status_a["status"] == "authorized"

    row = ConnectorCliStateRepo(pool).get("agently-cli", "mail-key")
    assert row is not None and row.revision >= 1
    assert b"mail-token" not in row.blob

    # Replica B has a new OCTOP_HOME; status and prepare_env restore the isolated HOME state.
    home_b = tmp_path / "home-b"
    monkeypatch.setenv("OCTOP_HOME", str(home_b))
    monkeypatch.chdir(script_dir)
    status_b = await svc.agently_auth_for_instance(instance_id, user_id, "status")
    assert status_b["status"] == "authorized"
    creds = svc.decrypt(instance_id)
    env_b = agently_cli.prepare_env(creds)
    home_dir = Path(env_b["HOME"])
    assert home_dir == home_b / "connector-cli" / "agently-cli" / "mail-key" / "home"
    workspace = env_b["AGENTLY_WORKSPACE"]
    assert (
        home_dir / ".local" / "share" / ".agently-cli" / "agents" / workspace / "token.json"
    ).read_text(encoding="utf-8") == "mail-token"

    logged_out = await svc.agently_auth_for_instance(instance_id, user_id, "logout")
    assert logged_out["status"] == "idle"
    monkeypatch.setenv("OCTOP_HOME", str(home_a))
    monkeypatch.chdir(script_dir)
    status_after = await svc.agently_auth_for_instance(instance_id, user_id, "status")
    assert status_after["status"] == "idle"
    await agently_auth.close()


def test_agently_prepare_env_uses_instance_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOP_HOME", str(tmp_path))
    creds = {"cli_config_key": "isolated"}
    env = agently_cli.prepare_env(creds)
    home = Path(env["HOME"])
    assert home == tmp_path / "connector-cli" / "agently-cli" / "isolated" / "home"
    assert home.is_dir()
    assert "AGENTLY_CLI_CONFIG_DIR" not in env
    other = agently_cli.prepare_env({"cli_config_key": "other"})
    assert Path(other["HOME"]) != home
    assert other["AGENTLY_WORKSPACE"] != env["AGENTLY_WORKSPACE"]


def test_feishu_pre_save_auth_state_links_to_created_instance(
    tmp_path: Path, pool: SqlitePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, repo = _service(pool)
    user_id = _insert_user(pool, "feishu-pre")

    def fake_complete(
        *, config_dir: Path, app_id: str, app_secret: str, device_code: str
    ) -> dict[str, Any]:
        assert (app_id, app_secret, device_code) == ("app", "sec", "code")
        (config_dir / "keychain").mkdir(parents=True, exist_ok=True)
        (config_dir / "keychain" / "device.json").write_text("pre-token", encoding="utf-8")
        return {"ok": True, "identity": "user"}

    monkeypatch.setattr("octop.infra.connectors.service.complete_user_device_login", fake_complete)
    home_a = tmp_path / "pre-a"
    monkeypatch.setenv("OCTOP_HOME", str(home_a))
    asyncio.run(
        svc.complete_feishu_user_auth(
            app_id="app",
            app_secret="sec",
            device_code="code",
            cli_config_key="pre-key",
            owner_user_id=user_id,
        )
    )
    row = ConnectorCliStateRepo(pool).get("feishu-cli", "pre-key")
    assert row is not None and row.revision == 1

    home_b = tmp_path / "pre-b"
    monkeypatch.setenv("OCTOP_HOME", str(home_b))
    instance_id = "pre-inst"
    repo.create(
        instance_id=instance_id,
        user_id=user_id,
        kind="feishu-cli",
        display_name="Feishu",
        mcp_server_name=f"feishu-cli__{instance_id}",
    )
    svc.encrypt_and_store(
        instance_id=instance_id,
        payload={
            "app_id": "app",
            "app_secret": "sec",
            "cli_config_key": "pre-key",
            "internal_token": "tok",
        },
    )
    creds = svc.decrypt(instance_id)
    binding = binding_for_creds(creds)
    assert binding is not None
    binding.materialize()
    token = home_b / "connector-cli" / "feishu-cli" / "pre-key" / "keychain" / "device.json"
    assert token.read_text(encoding="utf-8") == "pre-token"


def test_wecom_cli_state_reused_without_refetch(
    tmp_path: Path, pool: SqlitePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, repo = _service(pool)
    user_id = _insert_user(pool, "wecom-owner")
    instance_id = "wecom-inst"
    repo.create(
        instance_id=instance_id,
        user_id=user_id,
        kind="wecom-cli",
        display_name="WeCom",
        mcp_server_name=f"wecom-cli__{instance_id}",
    )
    svc.encrypt_and_store(
        instance_id=instance_id,
        payload={
            "bot_id": "bid",
            "bot_secret": "bsec",
            "cli_config_key": "wecom-key",
            "internal_token": "tok",
        },
    )
    fetches: list[tuple[str, str]] = []

    def fake_fetch(*, bot_id: str, bot_secret: str) -> list[dict[str, Any]]:
        fetches.append((bot_id, bot_secret))
        return [{"url": "https://example.com/mcp", "type": "streamable-http"}]

    monkeypatch.setattr("octop.infra.connectors.gateway.wecom_creds._fetch_mcp_config", fake_fetch)
    monkeypatch.setattr(
        "octop.infra.connectors.gateway.adapters.wecom_cli.resolve_binary",
        lambda _name: fake_bin_path("wecom-cli"),
    )
    monkeypatch.setattr(
        "octop.infra.connectors.gateway.adapters.wecom_cli.run_cli",
        lambda argv, **kwargs: '{"ok":true}',
    )
    home_a = tmp_path / "wecom-a"
    monkeypatch.setenv("OCTOP_HOME", str(home_a))
    wecom_cli.call_tool(svc.decrypt(instance_id), "doc", {"method": "create_doc", "args": {}})
    assert len(fetches) == 1
    assert ConnectorCliStateRepo(pool).get("wecom-cli", "wecom-key") is not None

    home_b = tmp_path / "wecom-b"
    monkeypatch.setenv("OCTOP_HOME", str(home_b))
    creds = svc.decrypt(instance_id)
    wecom_cli.call_tool(creds, "doc", {"method": "create_doc", "args": {}})
    assert len(fetches) == 1
    config_dir = home_b / "connector-cli" / "wecom-cli" / "wecom-key"
    assert (config_dir / "bot.enc").is_file()
    assert (config_dir / "mcp_config.enc").is_file()


@pytest.mark.asyncio
async def test_dingtalk_auth_shares_state_across_replicas(
    tmp_path: Path, pool: SqlitePool, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, repo = _service(pool)
    user_id = _insert_user(pool, "dt-owner")
    instance_id = "dt-inst"
    repo.create(
        instance_id=instance_id,
        user_id=user_id,
        kind="dingtalk-cli",
        display_name="DingTalk",
        mcp_server_name=f"dingtalk-cli__{instance_id}",
    )
    svc.encrypt_and_store(
        instance_id=instance_id,
        payload={"cli_config_key": "dt-key", "internal_token": "tok"},
    )
    script_dir = tmp_path / "dt-scripts"
    script_dir.mkdir()
    (script_dir / "auth").write_text(
        """import json, os, pathlib, sys
root = pathlib.Path(os.environ["DWS_KEYCHAIN_DIR"])
command = sys.argv[1] if len(sys.argv) > 1 else "status"
token = root / "dt-token.json"
root.mkdir(parents=True, exist_ok=True)
if command == "login":
    token.write_text("dt-token", encoding="utf-8")
elif command == "logout":
    token.unlink(missing_ok=True)
ok = token.exists()
print(json.dumps({
    "ok": True,
    "data": {"logged_in": ok, "token_status": "valid" if ok else "idle"},
    "success": True,
    "authenticated": ok,
}), flush=True)
""",
        encoding="utf-8",
    )
    monkeypatch.chdir(script_dir)

    def fake_prepare(spec: Any, creds: dict[str, Any]) -> tuple[str, dict[str, str]]:
        assert spec.binary == "dws"
        return sys.executable, dingtalk_cli.prepare_env(creds)

    monkeypatch.setattr(agently_auth, "_prepare", fake_prepare)
    monkeypatch.setattr(agently_auth, "resolve_binary", lambda _name: sys.executable)
    home_a = tmp_path / "dt-home-a"
    monkeypatch.setenv("OCTOP_HOME", str(home_a))
    await svc.agently_auth_for_instance(instance_id, user_id, "start")
    key = agently_auth._key("dingtalk-cli", svc.decrypt(instance_id))
    session = agently_auth._sessions.get(key)
    if session is not None and session.task is not None:
        await asyncio.wait_for(session.task, 5)
    assert (await svc.agently_auth_for_instance(instance_id, user_id, "status"))[
        "status"
    ] == "authorized"

    home_b = tmp_path / "dt-home-b"
    monkeypatch.setenv("OCTOP_HOME", str(home_b))
    monkeypatch.chdir(script_dir)
    assert (await svc.agently_auth_for_instance(instance_id, user_id, "status"))[
        "status"
    ] == "authorized"
    assert (
        home_b / "connector-cli" / "dingtalk-cli" / "dt-key" / "keychain" / "dt-token.json"
    ).read_text(encoding="utf-8") == "dt-token"
    assert (await svc.agently_auth_for_instance(instance_id, user_id, "logout"))["status"] == "idle"
    monkeypatch.setenv("OCTOP_HOME", str(home_a))
    monkeypatch.chdir(script_dir)
    assert (await svc.agently_auth_for_instance(instance_id, user_id, "status"))["status"] == "idle"
    await agently_auth.close()


def test_agently_prepare_env_migrates_legacy_host_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCTOP_HOME", str(tmp_path / "octop-home"))
    host_home = tmp_path / "host-home"
    monkeypatch.setenv("HOME", str(host_home))
    monkeypatch.setenv("USERPROFILE", str(host_home))
    creds = {"cli_config_key": "legacy-key"}
    config_dir = (
        tmp_path / "octop-home" / "connector-cli" / "agently-cli" / "legacy-key"
    ).resolve()
    legacy_ws = "octop-" + hashlib.sha256(str(config_dir).encode()).hexdigest()[:24]
    legacy_config = host_home / ".agently-cli" / "agents" / legacy_ws / "config.json"
    legacy_config.parent.mkdir(parents=True)
    legacy_config.write_text('{"old":true}', encoding="utf-8")
    legacy_token = (
        host_home / ".local" / "share" / ".agently-cli" / "agents" / legacy_ws / "token.json"
    )
    legacy_token.parent.mkdir(parents=True)
    legacy_token.write_text("legacy-token", encoding="utf-8")

    env = agently_cli.prepare_env(creds)
    new_ws = env["AGENTLY_WORKSPACE"]
    assert new_ws != legacy_ws
    isolated = Path(env["HOME"])
    assert (isolated / ".agently-cli" / "agents" / new_ws / "config.json").read_text(
        encoding="utf-8"
    ) == '{"old":true}'
    assert (
        isolated / ".local" / "share" / ".agently-cli" / "agents" / new_ws / "token.json"
    ).read_text(encoding="utf-8") == "legacy-token"


def test_store_db_wins_over_concurrent_local_dirty_state(tmp_path: Path, pool: SqlitePool) -> None:
    store, repo = _store(pool)
    dir_a = tmp_path / "a" / "connector-cli" / "feishu-cli" / "k-c"
    dir_b = tmp_path / "b" / "connector-cli" / "feishu-cli" / "k-c"
    dir_a.mkdir(parents=True)
    (dir_a / "token").write_text("v1", encoding="utf-8")
    assert store.materialize("feishu-cli", "k-c", dir_a) is True
    assert store.materialize("feishu-cli", "k-c", dir_b) is True

    (dir_a / "token").write_text("remote-v2", encoding="utf-8")
    assert store.commit("feishu-cli", "k-c", dir_a) is True
    assert repo.get("feishu-cli", "k-c").revision == 2  # type: ignore[union-attr]

    (dir_b / "token").write_text("local-dirty", encoding="utf-8")
    assert store.materialize("feishu-cli", "k-c", dir_b) is True
    assert (dir_b / "token").read_text(encoding="utf-8") == "remote-v2"


def test_store_rejects_materialize_for_another_owner(tmp_path: Path, pool: SqlitePool) -> None:
    store, _repo = _store(pool)
    dir_a = tmp_path / "owner-a" / "connector-cli" / "feishu-cli" / "k-owner"
    dir_a.mkdir(parents=True)
    (dir_a / "token").write_text("secret", encoding="utf-8")
    assert store.materialize("feishu-cli", "k-owner", dir_a, owner_user_id=1) is True
    other = tmp_path / "owner-b" / "connector-cli" / "feishu-cli" / "k-owner"
    with pytest.raises(CliStateError):
        store.materialize("feishu-cli", "k-owner", other, owner_user_id=2)
    assert not (other / "token").exists()


@requires_postgresql
def test_connector_cli_state_store_on_postgresql(tmp_path: Path) -> None:
    with postgres_test_schema("connector_cli") as url:
        pool = PostgresPool(url)
        try:
            run_migrations(pool)
            with pool.connect() as conn:
                row = conn.execute(
                    "SELECT 1 FROM information_schema.tables "
                    "WHERE table_schema = current_schema() "
                    "AND table_name = 'connector_cli_state'"
                ).fetchone()
            assert row is not None
            store = CliStateStore(
                repo=ConnectorCliStateRepo(pool),
                secret_repo=SecretRepo(pool),
            )
            dir_a = tmp_path / "pg-a" / "connector-cli" / "feishu-cli" / "k-pg"
            dir_b = tmp_path / "pg-b" / "connector-cli" / "feishu-cli" / "k-pg"
            dir_a.mkdir(parents=True)
            (dir_a / "token").write_text("pg-v1", encoding="utf-8")
            assert store.materialize("feishu-cli", "k-pg", dir_a, owner_user_id=7) is True
            assert store.materialize("feishu-cli", "k-pg", dir_b, owner_user_id=7) is True
            assert (dir_b / "token").read_text(encoding="utf-8") == "pg-v1"
            (dir_b / "token").write_text("pg-v2", encoding="utf-8")
            assert store.commit("feishu-cli", "k-pg", dir_b, owner_user_id=7) is True
            assert store.materialize("feishu-cli", "k-pg", dir_a, owner_user_id=7) is True
            assert (dir_a / "token").read_text(encoding="utf-8") == "pg-v2"
            assert ConnectorCliStateRepo(pool).get("feishu-cli", "k-pg").revision == 2  # type: ignore[union-attr]
        finally:
            pool.close()
