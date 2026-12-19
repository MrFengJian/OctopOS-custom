"""HA backup/restore operational guardrails shared by API and CLI."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from octop.infra.db.repos.ha_state import HaStateRepo

PRESENCE_TTL_SECONDS = 60


def assert_ha_cli_backup_output(output: Path | None) -> None:
    """HA CLI backups must target an operator-chosen persistent path, not backups/."""
    from octop.infra.ha import assert_ha_capability_allowed  # noqa: PLC0415

    if output is not None:
        return
    assert_ha_capability_allowed(
        "backup.create",
        "HA mode requires `--output` pointing to a persistent path; the local "
        "backups directory is node-local",
    )


def assert_ha_cli_auto_backup_allowed() -> None:
    """HA disables the CLI one-shot auto backup because it only writes locally."""
    from octop.infra.ha import assert_ha_capability_allowed  # noqa: PLC0415

    assert_ha_capability_allowed(
        "backup.auto",
        "HA mode disables local automatic backup rotation; use a shared remote "
        "backup destination configured in deployment env and an external scheduler",
    )


def assert_no_live_ha_replicas(pool: Any, *, ttl_seconds: int = PRESENCE_TTL_SECONDS) -> None:
    """Refuse offline restore while any HA replica is still heartbeating."""
    from octop.infra.ha import assert_ha_capability_allowed, ha_enabled  # noqa: PLC0415

    if not ha_enabled():
        return
    live = HaStateRepo(pool).list_presence(ttl_seconds=ttl_seconds)
    if not live:
        return
    ids = ", ".join(row.instance_id for row in live)
    assert_ha_capability_allowed(
        "backup.restore",
        f"live HA replicas detected ({ids}); scale all replicas to zero, wait at least "
        f"{ttl_seconds}s for presence TTL, then run the offline restore",
    )


__all__ = [
    "PRESENCE_TTL_SECONDS",
    "assert_ha_cli_auto_backup_allowed",
    "assert_ha_cli_backup_output",
    "assert_no_live_ha_replicas",
]
