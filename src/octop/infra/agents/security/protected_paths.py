"""Host paths that agent tools must never read: platform source and chat history.

The platform checkout is detected from the running package (source checkout →
repository root; installed wheel → the package directory). Operators can add
more roots with ``OCTOP_PROTECTED_PATHS`` (``os.pathsep``-separated). The same
fragments feed the shell hard-deny middleware, so a command that references
these paths is blocked even though filesystem rules cannot cover shell tools.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

ENV_VAR = "OCTOP_PROTECTED_PATHS"
# Set to 0 when an agent legitimately works on the OctopOS checkout itself
# (development hosts); explicit OCTOP_PROTECTED_PATHS still apply.
AUTO_ENV_VAR = "OCTOP_PROTECT_PLATFORM"

# Substrings that identify platform internals regardless of the install layout.
_PLATFORM_FRAGMENTS: tuple[str, ...] = (
    "conversation_history",
    "src/octop",
    "site-packages/octop",
)


def protected_roots() -> list[str]:
    """Absolute roots that must stay off-limits to agent tools."""
    roots: list[str] = []
    for part in os.environ.get(ENV_VAR, "").split(os.pathsep):
        part = part.strip()
        if part:
            roots.append(part)
    auto = os.environ.get(AUTO_ENV_VAR, "1").strip().lower()
    if auto not in ("0", "false", "no", "off"):
        try:
            import octop as octop_pkg  # noqa: PLC0415 - late to avoid import cycles

            pkg = Path(octop_pkg.__file__).resolve().parent
            if pkg.parent.name == "src":
                # Source checkout: <repo>/src/octop → protect the whole repository.
                roots.append(str(pkg.parent.parent))
            else:
                # Installed wheel: protect the package code itself.
                roots.append(str(pkg))
        except Exception:  # noqa: BLE001 - detection is best effort
            logger.debug("could not detect the platform source root", exc_info=True)

    out: list[str] = []
    for root in roots:
        normalized = root.rstrip("/") or "/"
        if normalized == "/" or normalized in out:
            continue
        out.append(normalized)
    return out


def protected_fragments() -> tuple[str, ...]:
    """Substrings whose presence in a shell command signals protected access."""
    values = [*_PLATFORM_FRAGMENTS, *protected_roots()]
    return tuple(dict.fromkeys(value for value in values if value and value != "/"))


__all__ = ["ENV_VAR", "protected_fragments", "protected_roots"]
