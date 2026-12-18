"""Read-only digest of runtime configuration shared across replicas.

The reconciler compares one snapshot per poll against the last applied
snapshot. Rows are hashed field-by-field so timestamps and per-replica runtime
state do not cause false reloads.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from octop.infra.db.pool import DatabasePool

_SECURITY_SETTING = "security_policy"
_TOOL_GUARD_SETTING = "tool_guard.dangerous_shell_commands"
_MEMORY_DEFAULTS_SETTING = "memory_global_defaults"
_PLUGINS_ENABLED_SETTING = "plugins.enabled"
_PLUGINS_REVISION_SETTING = "plugins.revision"
_ACTIVE_MODEL_SETTING = "active_model"

_AGENT_COLUMNS = (
    "agent_id",
    "user_id",
    "name",
    "description",
    "persona_mbti",
    "default_model",
    "system_prompt",
    "enabled",
    "config_json",
    "icon",
    "template_name",
    "skill_package_ids",
    "published_expert_id",
    "welcome_message",
    "knowledge_base_ids",
    "mcp_servers",
    "kind",
    "autonomy_enabled",
    "external_sharing_policy",
    "desired_state",
)

_PROVIDER_COLUMNS = (
    "id",
    "name",
    "kind",
    "base_url",
    "api_key",
    "extra_json",
    "models_json",
    "note",
    "enabled",
)

_CONNECTOR_COLUMNS = (
    "instance_id",
    "user_id",
    "kind",
    "display_name",
    "status",
    "shared",
    "mcp_server_name",
    "config_json",
    "credential_rotated_at",
)


def _digest(payload: Any) -> str:
    raw = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":")
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _row_dict(row: Any, columns: tuple[str, ...]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for column in columns:
        try:
            value = row[column]
        except (KeyError, IndexError):
            value = None
        if isinstance(value, (bytes, bytearray, memoryview)):
            value = bytes(value).hex()
        out[column] = value
    return out


@dataclass(frozen=True)
class RuntimeConfigSnapshot:
    agents: dict[str, str]
    providers_hash: str
    security_hash: str
    tool_guard_hash: str
    plugins_hash: str
    memory_defaults_hash: str
    connectors: dict[str, tuple[int, str]]

    @property
    def empty(self) -> bool:
        return not self.agents and not self.connectors


class RuntimeConfigRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def snapshot(self) -> RuntimeConfigSnapshot:
        with self._db.connect() as conn:
            agents: dict[str, str] = {}
            for row in conn.execute(
                f"SELECT {', '.join(_AGENT_COLUMNS)} FROM agents ORDER BY agent_id"
            ).fetchall():
                data = _row_dict(row, _AGENT_COLUMNS)
                agents[str(data["agent_id"])] = _digest(data)

            providers: list[dict[str, Any]] = []
            for row in conn.execute(
                f"SELECT {', '.join(_PROVIDER_COLUMNS)} FROM providers ORDER BY name, id"
            ).fetchall():
                providers.append(_row_dict(row, _PROVIDER_COLUMNS))

            connectors: dict[str, tuple[int, str]] = {}
            for row in conn.execute(
                f"SELECT {', '.join(_CONNECTOR_COLUMNS)} FROM connectors ORDER BY instance_id"
            ).fetchall():
                data = _row_dict(row, _CONNECTOR_COLUMNS)
                instance_id = str(data["instance_id"])
                connectors[instance_id] = (int(data["user_id"]), _digest(data))

            settings = self._settings(conn)

        providers_hash = _digest(
            {"providers": providers, "active_model": settings.get(_ACTIVE_MODEL_SETTING)}
        )
        return RuntimeConfigSnapshot(
            agents=agents,
            providers_hash=providers_hash,
            security_hash=_digest(settings.get(_SECURITY_SETTING)),
            tool_guard_hash=_digest(settings.get(_TOOL_GUARD_SETTING)),
            plugins_hash=_digest(
                {
                    "enabled": settings.get(_PLUGINS_ENABLED_SETTING),
                    "revision": settings.get(_PLUGINS_REVISION_SETTING),
                }
            ),
            memory_defaults_hash=_digest(settings.get(_MEMORY_DEFAULTS_SETTING)),
            connectors=connectors,
        )

    def _settings(self, conn: Any) -> dict[str, str | None]:
        keys = (
            _SECURITY_SETTING,
            _TOOL_GUARD_SETTING,
            _MEMORY_DEFAULTS_SETTING,
            _PLUGINS_ENABLED_SETTING,
            _PLUGINS_REVISION_SETTING,
            _ACTIVE_MODEL_SETTING,
        )
        placeholders = ", ".join("?" * len(keys))
        rows = conn.execute(
            f"SELECT key, value FROM settings WHERE key IN ({placeholders})",
            keys,
        ).fetchall()
        values: dict[str, str | None] = dict.fromkeys(keys)
        for row in rows:
            values[str(row["key"])] = row["value"]
        return values


__all__ = ["RuntimeConfigRepo", "RuntimeConfigSnapshot"]
