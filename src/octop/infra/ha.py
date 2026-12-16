"""Multi-replica HA profile flag and configuration guard."""

from __future__ import annotations

import os
from typing import Any

from octop.infra.errors import ErrorCode, OctopError

HA_ENV = "OCTOP_HA"
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def ha_enabled() -> bool:
    """True when ``OCTOP_HA`` selects the multi-replica HA profile."""
    return os.environ.get(HA_ENV, "").strip().lower() in _TRUTHY


def assert_ha_database_supported(database: Any) -> None:
    """Reject SQLite under HA: the HA profile requires the PostgreSQL control plane."""
    if ha_enabled() and not database.is_postgresql:
        raise OctopError(
            ErrorCode.INTERNAL_ERROR,
            "OCTOP_HA=1 requires the PostgreSQL control plane; SQLite is single-instance",
            details={"ha": True, "driver": getattr(database, "driver", "")},
        )
