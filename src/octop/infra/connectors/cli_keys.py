"""Connector CLI isolation keys shared by gateways and state snapshots."""

from __future__ import annotations

from typing import Any

CLI_KINDS = frozenset({"feishu-cli", "wecom-cli", "agently-cli", "dingtalk-cli"})


def resolve_cli_config_key(creds: dict[str, Any]) -> str:
    """Return the CONFIG_DIR key for a connector CLI instance.

    Prefer ``cli_config_key``, then ``instance_id``. Never fall back to
    ``app_id`` / ``bot_id`` — those collide across users sharing one app/bot.
    """
    for field in ("cli_config_key", "instance_id"):
        val = str(creds.get(field) or "").strip()
        if val:
            return val
    raise ValueError("cli_config_key or instance_id is required for connector CLI isolation")
