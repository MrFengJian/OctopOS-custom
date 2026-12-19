"""HA profile guards on admin backup endpoints."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from octop.api.routers import backup as backup_router
from octop.infra.backup.store import BackupFileInfo
from octop.infra.errors import ErrorCode, OctopError


def _entry() -> BackupFileInfo:
    return BackupFileInfo(
        name="octop-backup-20260101T000000Z.tar.gz",
        size=12,
        modified_at="2026-01-01T00:00:00+00:00",
        created_at="2026-01-01T00:00:00+00:00",
    )


def _server() -> MagicMock:
    server = MagicMock()
    server.services = MagicMock()
    server.services.db = MagicMock()
    server.services.config.database = MagicMock()
    server.paths = MagicMock()
    return server


@pytest.mark.asyncio
async def test_create_backup_requires_remote_in_ha(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OCTOP_HA", "1")
    monkeypatch.setattr(backup_router, "_remote_engine_or_none", lambda _s: None)
    called = MagicMock()
    monkeypatch.setattr(backup_router, "_create_and_store_manual_backup", called)
    with pytest.raises(OctopError) as exc:
        await backup_router.create_backup(body=None, _=None, server=_server())
    assert exc.value.code is ErrorCode.HA_CAPABILITY_UNSUPPORTED
    assert exc.value.status == 409
    called.assert_not_called()


@pytest.mark.asyncio
async def test_create_backup_allowed_with_remote_in_ha(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OCTOP_HA", "1")
    entry = _entry()
    monkeypatch.setattr(backup_router, "_remote_engine_or_none", lambda _s: object())
    monkeypatch.setattr(backup_router, "_create_and_store_manual_backup", lambda **_k: entry)
    monkeypatch.setattr(backup_router, "_agent_rows", lambda _s: [])
    mirror = AsyncMock(return_value={"remote_status": "remote_ok", "remote_reason": "ok"})
    monkeypatch.setattr(backup_router, "_mirror_if_enabled", mirror)
    result = await backup_router.create_backup(body=None, _=None, server=_server())
    assert result["ok"] is True
    assert result["item"]["remote_status"] == "remote_ok"
    mirror.assert_awaited_once()


@pytest.mark.asyncio
async def test_live_restore_rejected_in_ha(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OCTOP_HA", "1")
    monkeypatch.setattr(backup_router, "normalize_backup_filename", lambda name: name)
    restore = MagicMock()
    monkeypatch.setattr(backup_router, "_restore_stored_backup", restore)
    with pytest.raises(OctopError) as exc:
        await backup_router.restore_backup_file(
            filename="octop-backup.tar.gz",
            restore_config=True,
            user=MagicMock(id=1, username="admin"),
            server=_server(),
        )
    assert exc.value.code is ErrorCode.HA_CAPABILITY_UNSUPPORTED
    assert exc.value.status == 409
    assert "offline" in exc.value.message
    restore.assert_not_called()


@pytest.mark.asyncio
async def test_auto_run_requires_remote_in_ha(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OCTOP_HA", "1")
    monkeypatch.setattr(backup_router, "_remote_engine_or_none", lambda _s: None)
    run = AsyncMock()
    monkeypatch.setattr(backup_router, "run_auto_backup", run)
    with pytest.raises(OctopError) as exc:
        await backup_router.run_auto_backup_now(_=None, server=_server())
    assert exc.value.code is ErrorCode.HA_CAPABILITY_UNSUPPORTED
    run.assert_not_awaited()


@pytest.mark.asyncio
async def test_import_requires_remote_in_ha(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OCTOP_HA", "1")
    monkeypatch.setattr(backup_router, "_remote_engine_or_none", lambda _s: None)
    upload = MagicMock()
    upload.read = AsyncMock(return_value=b"archive")
    upload.filename = "octop-backup.tar.gz"
    with pytest.raises(OctopError) as exc:
        await backup_router.import_backup(file=upload, _=None, server=_server())
    assert exc.value.code is ErrorCode.HA_CAPABILITY_UNSUPPORTED


@pytest.mark.asyncio
async def test_import_mirrors_in_ha(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OCTOP_HA", "1")
    monkeypatch.setattr(backup_router, "_remote_engine_or_none", lambda _s: object())
    entry = _entry()
    monkeypatch.setattr(backup_router, "normalize_backup_filename", lambda name: name)
    monkeypatch.setattr(backup_router, "write_backup_file", lambda *_a, **_k: entry)
    mirror = AsyncMock(return_value={"remote_status": "remote_ok", "remote_reason": "ok"})
    monkeypatch.setattr(backup_router, "_mirror_if_enabled", mirror)
    upload = MagicMock()
    upload.read = AsyncMock(return_value=b"archive")
    upload.filename = "octop-backup.tar.gz"
    result = await backup_router.import_backup(file=upload, _=None, server=_server())
    assert result["item"]["remote_status"] == "remote_ok"
    mirror.assert_awaited_once()


@pytest.mark.asyncio
async def test_put_remote_target_rejected_in_ha(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OCTOP_HA", "1")
    body = backup_router.RemoteWebDavBody(url="https://dav.example.com")
    with pytest.raises(OctopError) as exc:
        await backup_router.put_remote_backup_target(body=body, _=None, server=_server())
    assert exc.value.code is ErrorCode.HA_CAPABILITY_UNSUPPORTED
    assert exc.value.status == 409
