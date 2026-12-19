"""HA guards for node-local configuration files and local state inventory."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import HTTPException

from octop.api.routers import app_config, envs


def test_ha_rejects_app_config_local_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OCTOP_HA", raising=False)
    app_config._reject_ha_local_config_write()
    monkeypatch.setenv("OCTOP_HA", "1")
    with pytest.raises(HTTPException) as exc:
        app_config._reject_ha_local_config_write()
    assert exc.value.status_code == 409
    assert "config.json" in str(exc.value.detail)


def test_ha_rejects_env_file_local_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OCTOP_HA", raising=False)
    envs._reject_ha_local_env_write()
    monkeypatch.setenv("OCTOP_HA", "1")
    with pytest.raises(HTTPException) as exc:
        envs._reject_ha_local_env_write()
    assert exc.value.status_code == 409
    assert "env file" in str(exc.value.detail)


def test_local_state_inventory_documents_every_path_layout_area() -> None:
    repo = Path(__file__).resolve().parents[3]
    text = (repo / "docs/enterprise-ha.md").read_text(encoding="utf-8")
    start = text.index("## 8. HA 本地状态盘点")
    end = text.index("## 9. HA 本地能力矩阵")
    inventory = text[start:end]
    required = [
        "config.json",
        "env",
        "backups/",
        "octop.db",
        "octop-login.txt",
        "logs/",
        ".maintenance",
        "sessions/*.jsonl",
        "feishu-dedup.sqlite",
        "connector-cli/",
        "users/",
        "agents/",
        "expert_market/",
        "published_experts/",
        "skill-packages/",
        "plugins/",
        "knowledge/",
        "avatars/",
        "security/tool_guard/",
        "ssl/",
        "browser",
        "workspace",
    ]
    missing = [item for item in required if item not in inventory]
    assert not missing, f"HA local state inventory missing: {missing}"
