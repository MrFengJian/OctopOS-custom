"""Pending HITL cards. One row per pause, shared across instances."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from octop.infra.db.lease import unix_now_sql
from octop.infra.db.pool import DatabasePool

_COLUMNS = (
    "pending_id, thread_id, agent_id, user_id, session_key, channel_type, "
    "action_requests, review_configs, status, ask_question_index, ask_answers, "
    "resume_agent_id, resume_thread_id, created_at, owner_instance_id, lease_until"
)


def _loads(raw: Any, fallback: Any) -> Any:
    if not isinstance(raw, str) or not raw:
        return fallback
    try:
        loaded = json.loads(raw)
    except json.JSONDecodeError:
        return fallback
    return loaded


@dataclass(frozen=True)
class HitlPendingRow:
    pending_id: str
    thread_id: str
    agent_id: str
    user_id: int
    session_key: str
    channel_type: str
    action_requests: list[dict[str, Any]]
    review_configs: list[dict[str, Any]] | None
    status: str
    ask_question_index: int
    ask_answers: list[str]
    resume_agent_id: str | None
    resume_thread_id: str | None
    created_at: float
    owner_instance_id: str | None = None
    lease_until: int | None = None

    @classmethod
    def from_db(cls, row: Any) -> HitlPendingRow:
        actions = _loads(row["action_requests"], [])
        reviews = _loads(row["review_configs"], None)
        answers = _loads(row["ask_answers"], [])
        try:
            owner_instance_id = row["owner_instance_id"] or None
        except (KeyError, IndexError):
            owner_instance_id = None
        try:
            raw_lease = row["lease_until"]
            lease_until = int(raw_lease) if raw_lease is not None else None
        except (KeyError, IndexError):
            lease_until = None
        return cls(
            pending_id=str(row["pending_id"]),
            thread_id=str(row["thread_id"] or ""),
            agent_id=str(row["agent_id"] or ""),
            user_id=int(row["user_id"]),
            session_key=str(row["session_key"] or ""),
            channel_type=str(row["channel_type"] or ""),
            action_requests=actions if isinstance(actions, list) else [],
            review_configs=reviews if isinstance(reviews, list) else None,
            status=str(row["status"] or "pending"),
            ask_question_index=int(row["ask_question_index"] or 0),
            ask_answers=[str(item) for item in answers] if isinstance(answers, list) else [],
            resume_agent_id=row["resume_agent_id"] or None,
            resume_thread_id=row["resume_thread_id"] or None,
            created_at=float(row["created_at"]),
            owner_instance_id=owner_instance_id,
            lease_until=lease_until,
        )


class HitlPendingRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def list_all(self) -> list[HitlPendingRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM hitl_pending ORDER BY created_at ASC"
            ).fetchall()
        return [HitlPendingRow.from_db(row) for row in rows]

    def upsert(self, row: HitlPendingRow) -> None:
        reviews = json.dumps(row.review_configs, ensure_ascii=False) if row.review_configs else None
        params = (
            row.pending_id,
            row.thread_id,
            row.agent_id,
            row.user_id,
            row.session_key,
            row.channel_type,
            json.dumps(row.action_requests, ensure_ascii=False, default=str),
            reviews,
            row.status,
            row.ask_question_index,
            json.dumps(row.ask_answers, ensure_ascii=False),
            row.resume_agent_id,
            row.resume_thread_id,
            row.created_at,
            row.owner_instance_id,
            row.lease_until,
        )
        sql = (
            f"INSERT INTO hitl_pending({_COLUMNS}) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(pending_id) DO UPDATE SET "
            "thread_id = excluded.thread_id, agent_id = excluded.agent_id, "
            "user_id = excluded.user_id, session_key = excluded.session_key, "
            "channel_type = excluded.channel_type, action_requests = excluded.action_requests, "
            "review_configs = excluded.review_configs, status = excluded.status, "
            "ask_question_index = excluded.ask_question_index, ask_answers = excluded.ask_answers, "
            "resume_agent_id = excluded.resume_agent_id, "
            "resume_thread_id = excluded.resume_thread_id, created_at = excluded.created_at, "
            "owner_instance_id = excluded.owner_instance_id, "
            "lease_until = excluded.lease_until"
        )
        with self._db.transaction() as conn:
            conn.execute(sql, params)

    def reap_orphaned(self, *, presence_ttl_seconds: int = 60) -> list[HitlPendingRow]:
        """Expire pending cards whose owner is gone or whose lease timed out."""
        now = unix_now_sql(self._db.dialect)
        ttl = max(1, int(presence_ttl_seconds))
        sql = (
            "UPDATE hitl_pending SET status = CASE "
            f"WHEN lease_until IS NOT NULL AND lease_until < {now} THEN 'expired' "
            "ELSE 'interrupted' END "
            "WHERE status = 'pending' AND ("
            f"(lease_until IS NOT NULL AND lease_until < {now}) "
            "OR (owner_instance_id IS NOT NULL AND NOT EXISTS ("
            "SELECT 1 FROM instance_presence p "
            "WHERE p.instance_id = hitl_pending.owner_instance_id "
            f"AND p.last_seen_at >= {now} - ?"
            "))"
            f") RETURNING {_COLUMNS}"
        )
        with self._db.transaction() as conn:
            rows = conn.execute(sql, (ttl,)).fetchall()
        return [HitlPendingRow.from_db(row) for row in rows]

    def delete(self, pending_id: str) -> None:
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM hitl_pending WHERE pending_id = ?", (pending_id,))
