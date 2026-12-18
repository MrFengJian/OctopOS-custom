"""HA coordination state: system-job slots, proactive slots, presence and job claims.

All lease arithmetic uses the database clock (``unix_now_sql``) so replicas with
skewed clocks cannot steal each other's claims. Table shapes live in migration
053 (``octopos_migrations/053_ha_leases*.sql``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from octop.infra.db.lease import unix_now_sql
from octop.infra.db.pool import DatabasePool


@dataclass(frozen=True)
class InstancePresenceRow:
    instance_id: str
    last_seen_at: int
    version: str = ""
    timezone: str = ""


class HaStateRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def _now(self) -> str:
        return unix_now_sql(self._db.dialect)

    # ----- system job slot dedupe -------------------------------------------

    def claim_system_job(self, job_id: str, *, period_seconds: int) -> bool:
        """Claim one firing slot; the next slot opens after ``period_seconds``."""
        now = self._now()
        period = max(1, int(period_seconds))
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO system_job_runs(job_id, next_due_at) "
                f"VALUES (?, {now} + ?) "
                "ON CONFLICT(job_id) DO UPDATE SET next_due_at = excluded.next_due_at "
                f"WHERE system_job_runs.next_due_at <= {now}",
                (job_id, period),
            )
        return int(cursor.rowcount or 0) > 0

    # ----- proactive care slot ----------------------------------------------

    def claim_care_slot(self, agent_id: str, *, gap_seconds: int) -> bool:
        now = self._now()
        gap = max(1, int(gap_seconds))
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO proactive_care_state(agent_id, next_allowed_at) "
                f"VALUES (?, {now} + ?) "
                "ON CONFLICT(agent_id) DO UPDATE SET next_allowed_at = excluded.next_allowed_at "
                f"WHERE proactive_care_state.next_allowed_at <= {now}",
                (agent_id, gap),
            )
        return int(cursor.rowcount or 0) > 0

    def care_next_allowed_at(self, agent_id: str) -> int | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT next_allowed_at FROM proactive_care_state WHERE agent_id = ?",
                (agent_id,),
            ).fetchone()
        return int(row["next_allowed_at"]) if row is not None else None

    # ----- instance presence ------------------------------------------------

    def touch_presence(
        self,
        instance_id: str,
        *,
        version: str = "",
        timezone: str = "",
    ) -> None:
        now = self._now()
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO instance_presence(instance_id, last_seen_at, version, timezone) "
                f"VALUES (?, {now}, ?, ?) "
                "ON CONFLICT(instance_id) DO UPDATE SET "
                "last_seen_at = excluded.last_seen_at, "
                "version = excluded.version, "
                "timezone = excluded.timezone",
                (instance_id, str(version or ""), str(timezone or "")),
            )

    def remove_presence(self, instance_id: str) -> None:
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM instance_presence WHERE instance_id = ?", (instance_id,))

    def presence_alive(self, instance_id: str, *, ttl_seconds: int) -> bool:
        now = self._now()
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM instance_presence "
                f"WHERE instance_id = ? AND last_seen_at >= {now} - ?",
                (instance_id, max(1, int(ttl_seconds))),
            ).fetchone()
        return row is not None

    def list_presence(self, *, ttl_seconds: int = 60) -> list[InstancePresenceRow]:
        now = self._now()
        ttl = max(1, int(ttl_seconds))
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT instance_id, last_seen_at, version, timezone FROM instance_presence "
                f"WHERE last_seen_at >= {now} - ? ORDER BY instance_id",
                (ttl,),
            ).fetchall()
        return [
            InstancePresenceRow(
                instance_id=str(row["instance_id"]),
                last_seen_at=int(row["last_seen_at"] or 0),
                version=str(row["version"] or ""),
                timezone=str(row["timezone"] or ""),
            )
            for row in rows
        ]

    # ----- generic job claims -----------------------------------------------

    def claim_job(
        self,
        job_key: str,
        owner_instance_id: str,
        *,
        lease_seconds: int,
        allow_same_owner: bool = False,
    ) -> bool:
        now = self._now()
        lease = max(1, int(lease_seconds))
        predicate = f"job_claims.lease_until <= {now}"
        if allow_same_owner:
            predicate = f"({predicate} OR job_claims.owner_instance_id = ?)"
            params: tuple[object, ...] = (job_key, owner_instance_id, lease, owner_instance_id)
        else:
            params = (job_key, owner_instance_id, lease)
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO job_claims(job_key, owner_instance_id, lease_until) "
                f"VALUES (?, ?, {now} + ?) "
                "ON CONFLICT(job_key) DO UPDATE SET "
                "owner_instance_id = excluded.owner_instance_id, "
                "lease_until = excluded.lease_until "
                f"WHERE {predicate}",
                params,
            )
        return int(cursor.rowcount or 0) > 0

    def renew_job(self, job_key: str, owner_instance_id: str, *, lease_seconds: int) -> bool:
        now = self._now()
        lease = max(1, int(lease_seconds))
        with self._db.transaction() as conn:
            cursor = conn.execute(
                f"UPDATE job_claims SET lease_until = {now} + ? "
                f"WHERE job_key = ? AND owner_instance_id = ? AND lease_until > {now}",
                (lease, job_key, owner_instance_id),
            )
        return int(cursor.rowcount or 0) > 0

    def release_job(self, job_key: str, owner_instance_id: str) -> bool:
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM job_claims WHERE job_key = ? AND owner_instance_id = ?",
                (job_key, owner_instance_id),
            )
        return int(cursor.rowcount or 0) > 0

    def job_owner(self, job_key: str) -> str | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT owner_instance_id FROM job_claims WHERE job_key = ?", (job_key,)
            ).fetchone()
        return str(row["owner_instance_id"]) if row is not None else None

    def job_live(self, job_key: str) -> bool:
        now = self._now()
        with self._db.connect() as conn:
            row = conn.execute(
                f"SELECT 1 FROM job_claims WHERE job_key = ? AND lease_until > {now}",
                (job_key,),
            ).fetchone()
        return row is not None


def ha_state_for_services(services: Any) -> HaStateRepo | None:
    """Resolve a HaStateRepo from a SharedServices-like object (or test namespace)."""
    if services is None:
        return None
    db = getattr(services, "db", None)
    if db is None:
        repo = getattr(services, "knowledge_repo", None)
        db = getattr(repo, "db", None) if repo is not None else None
    if db is None:
        return None
    if getattr(db, "dialect", None) not in {"sqlite", "postgresql"}:
        return None
    return HaStateRepo(db)
