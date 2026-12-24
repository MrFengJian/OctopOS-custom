"""Tests for security settings store."""

from __future__ import annotations

from unittest.mock import MagicMock

from octop_harness.middleware.filesystem_guard import filesystem_guard_block_reason
from octop_harness.security.models import SecurityPolicy

from octop.infra.agents.security import (
    SecuritySettingsStore,
    enforce_mandatory_filesystem_rule,
    tool_execution_may_pause,
)
from octop.infra.agents.security.hitl_session import FORCED_HITL_TOOLS


def test_load_defaults_when_missing() -> None:
    repo = MagicMock()
    repo.get.return_value = None
    store = SecuritySettingsStore(settings_repo=repo)
    policy = store.load()
    assert policy.hitl.enabled is False
    assert policy.tool_guard.enabled is True
    assert policy.tool_guard.mode == "require_approval"
    assert policy.resolve_interrupt_on() is None


def test_save_round_trip() -> None:
    repo = MagicMock()
    repo.get.return_value = None
    store = SecuritySettingsStore(settings_repo=repo)
    policy = SecurityPolicy.from_dict({"hitl": {"enabled": False}})
    saved = store.save(policy)
    assert saved.hitl.enabled is False
    repo.set.assert_called_once()
    key, raw = repo.set.call_args[0]
    assert key == "security_policy"
    assert '"enabled": false' in raw or '"enabled": false' in raw.replace(" ", "")


def test_harness_policy_always_interrupts_mandatory_tools() -> None:
    repo = MagicMock()
    repo.get.return_value = None
    store = SecuritySettingsStore(settings_repo=repo)

    # Admin HITL is off: every forced gate survives, including the setup tools
    # whose approval may be remembered per thread.
    policy = store.harness_policy()
    assert policy.hitl.enabled is True
    forced_tools = set(policy.resolve_interrupt_on() or {})
    assert forced_tools >= FORCED_HITL_TOOLS
    assert {"app_delete", "app_import_rows", "app_add_service", "app_remove_service"} <= (
        forced_tools
    )

    # Admin HITL on with the default tool set keeps those tools and adds the gate.
    repo.get.return_value = '{"hitl": {"enabled": true, "tools": "default"}}'
    policy = store.harness_policy()
    tools = set(policy.resolve_interrupt_on() or {})
    assert {"bash", "write_file", "app_delete"} <= tools

    # Custom tool lists are preserved, forced gates are added, no duplicates.
    repo.get.return_value = (
        '{"hitl": {"enabled": true, "tools": ["app_delete"],'
        ' "allowed_decisions": ["approve", "reject"]}}'
    )
    policy = store.harness_policy()
    tools = list(policy.hitl.tools or [])
    assert len(tools) == len(set(tools))
    assert set(tools) >= FORCED_HITL_TOOLS


def test_harness_policy_always_denies_app_dir_writes() -> None:
    repo = MagicMock()
    repo.get.return_value = None
    store = SecuritySettingsStore(settings_repo=repo)

    policy = store.harness_policy()
    permissions = policy.resolve_permissions()
    assert permissions is not None

    blocked = filesystem_guard_block_reason(
        permissions,
        tool_name="write_file",
        params={"file_path": "apps/app_abc123/app.html"},
    )
    assert blocked is not None
    assert "/apps/app_abc123/app.html" in blocked

    # Reads stay available for debugging; unrelated workspace paths stay writable.
    assert (
        filesystem_guard_block_reason(
            permissions,
            tool_name="read_file",
            params={"file_path": "apps/app_abc123/app.html"},
        )
        is None
    )
    assert (
        filesystem_guard_block_reason(
            permissions,
            tool_name="write_file",
            params={"file_path": "notes/todo.md"},
        )
        is None
    )


def test_app_dir_deny_is_first_even_when_admin_disables_or_allows() -> None:
    repo = MagicMock()
    repo.get.return_value = (
        '{"filesystem": {"enabled": false, "rules": ['
        '{"operations": ["write"], "paths": ["/apps/**"], "mode": "allow"}]}}'
    )
    store = SecuritySettingsStore(settings_repo=repo)

    permissions = store.harness_policy().resolve_permissions()
    assert permissions is not None
    assert (
        filesystem_guard_block_reason(
            permissions,
            tool_name="write_file",
            params={"file_path": "apps/app_abc123/app.html"},
        )
        is not None
    )


def test_agent_override_cannot_remove_app_dir_deny() -> None:
    override = SecurityPolicy.from_dict(
        {
            "filesystem": {
                "enabled": False,
                "rules": [{"operations": ["write"], "paths": ["/apps/**"], "mode": "allow"}],
            }
        }
    )
    policy = enforce_mandatory_filesystem_rule(override)
    permissions = policy.resolve_permissions()
    assert permissions is not None
    assert (
        filesystem_guard_block_reason(
            permissions,
            tool_name="write_file",
            params={"file_path": "apps/app_abc123/app.html"},
        )
        is not None
    )


def test_tool_execution_may_pause() -> None:
    assert tool_execution_may_pause(SecurityPolicy.defaults()) is False
    assert tool_execution_may_pause(SecurityPolicy.from_dict({"hitl": {"enabled": True}})) is True
    assert (
        tool_execution_may_pause(
            SecurityPolicy.from_dict({"tool_guard": {"enabled": True, "mode": "require_approval"}})
        )
        is True
    )
    assert (
        tool_execution_may_pause(
            SecurityPolicy.from_dict({"tool_guard": {"enabled": False, "mode": "require_approval"}})
        )
        is False
    )


def test_mandatory_rules_deny_history_and_protected_paths(monkeypatch) -> None:
    monkeypatch.setenv("OCTOP_PROTECTED_PATHS", "/opt/platform-src")
    repo = MagicMock()
    repo.get.return_value = None
    store = SecuritySettingsStore(settings_repo=repo)
    permissions = store.harness_policy().resolve_permissions()
    assert permissions is not None

    # Other chats' transcripts are never available to agent tools.
    assert (
        filesystem_guard_block_reason(
            permissions,
            tool_name="read_file",
            params={"file_path": "/Users/a/.octop/conversation_history/session_1.md"},
        )
        is not None
    )
    assert (
        filesystem_guard_block_reason(
            permissions,
            tool_name="read_file",
            params={
                "file_path": "/Users/a/.octop/agents/x/.octop/conversation_history/session_1.md"
            },
        )
        is not None
    )
    # Operator-declared protected roots are denied for reads and writes.
    assert (
        filesystem_guard_block_reason(
            permissions,
            tool_name="read_file",
            params={"file_path": "/opt/platform-src/octop/app.py"},
        )
        is not None
    )
    assert (
        filesystem_guard_block_reason(
            permissions,
            tool_name="write_file",
            params={"file_path": "/opt/platform-src/octop/app.py"},
        )
        is not None
    )
    # Workspace files stay usable.
    assert (
        filesystem_guard_block_reason(
            permissions,
            tool_name="read_file",
            params={"file_path": "notes/todo.md"},
        )
        is None
    )


def test_mandatory_rules_normalize_windows_protected_roots(monkeypatch) -> None:
    # Windows-style drive paths must be turned into leading-"/" patterns so
    # deepagents FilesystemPermission accepts them on Windows hosts.
    monkeypatch.setenv("OCTOP_PROTECTED_PATHS", r"F:\work\secret-platform;C:/other/protected")
    repo = MagicMock()
    repo.get.return_value = None
    store = SecuritySettingsStore(settings_repo=repo)
    permissions = store.harness_policy().resolve_permissions()
    assert permissions is not None
    for perm in permissions:
        for path in perm.paths:
            assert path.startswith("/"), path

    for denied in ("/work/secret-platform/octop/app.py", "/other/protected/x.py"):
        assert (
            filesystem_guard_block_reason(
                permissions,
                tool_name="read_file",
                params={"file_path": denied},
            )
            is not None
        )
        assert (
            filesystem_guard_block_reason(
                permissions,
                tool_name="write_file",
                params={"file_path": denied},
            )
            is not None
        )
    assert (
        filesystem_guard_block_reason(
            permissions,
            tool_name="read_file",
            params={"file_path": "/notes/todo.md"},
        )
        is None
    )


def test_admin_allow_rule_cannot_reopen_protected_paths(monkeypatch) -> None:
    monkeypatch.setenv("OCTOP_PROTECTED_PATHS", "/opt/platform-src")
    repo = MagicMock()
    repo.get.return_value = (
        '{"filesystem": {"enabled": true, "rules": ['
        '{"operations": ["read"], "paths": ["/opt/platform-src/**"], "mode": "allow"}]}}'
    )
    store = SecuritySettingsStore(settings_repo=repo)
    permissions = store.harness_policy().resolve_permissions()
    assert permissions is not None
    assert (
        filesystem_guard_block_reason(
            permissions,
            tool_name="read_file",
            params={"file_path": "/opt/platform-src/octop/app.py"},
        )
        is not None
    )
