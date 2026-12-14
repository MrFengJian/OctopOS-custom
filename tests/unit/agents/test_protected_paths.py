"""Protected-path detection for the agent security boundary."""

from __future__ import annotations

from pathlib import Path

import octop
from octop.infra.agents.security.protected_paths import (
    ENV_VAR,
    protected_fragments,
    protected_roots,
)


def _repo_root() -> str:
    pkg = Path(octop.__file__).resolve().parent
    return str(pkg.parent.parent if pkg.parent.name == "src" else pkg)


def test_auto_detects_platform_root(monkeypatch) -> None:
    monkeypatch.delenv(ENV_VAR, raising=False)
    monkeypatch.delenv("OCTOP_PROTECT_PLATFORM", raising=False)
    roots = protected_roots()
    assert _repo_root() in roots
    assert "conversation_history" in protected_fragments()


def test_env_adds_roots(monkeypatch) -> None:
    monkeypatch.setenv(ENV_VAR, "/opt/secret-platform")
    assert "/opt/secret-platform" in protected_roots()
    assert "/opt/secret-platform" in protected_fragments()


def test_platform_detection_can_be_disabled(monkeypatch) -> None:
    monkeypatch.delenv(ENV_VAR, raising=False)
    monkeypatch.setenv("OCTOP_PROTECT_PLATFORM", "0")
    roots = protected_roots()
    assert _repo_root() not in roots
    # The generic fragments still protect chat history and package paths.
    assert "conversation_history" in protected_fragments()
