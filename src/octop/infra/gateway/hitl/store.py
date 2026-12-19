"""Pending HITL approvals for IM channels.

Without a repo the records stay in this process. With ``HitlPendingRepo`` they
live in ``hitl_pending`` and are visible to every instance.
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field, fields
from typing import Any, Literal, cast

from octop.infra.db.repos.hitl_pending import HitlPendingRepo, HitlPendingRow

logger = logging.getLogger(__name__)

_MUTABLE_ROW_COLUMNS = (
    "status",
    "ask_question_index",
    "ask_answers",
    "resume_agent_id",
    "resume_thread_id",
    "owner_instance_id",
    "lease_until",
    "action_requests",
    "review_configs",
)


def _db_roundtrip[F: Callable[..., Any]](method: F) -> F:
    """Load pending rows before the call and write back what it changed."""

    def wrapped(self: HitlPendingStore, *args: Any, **kwargs: Any) -> Any:
        self._enter()
        try:
            return method(self, *args, **kwargs)
        finally:
            self._exit()

    return cast(F, wrapped)


HitlPendingStatus = Literal["pending", "approved", "rejected", "expired", "interrupted"]

_DEFAULT_TTL_SECONDS = 30 * 60
_OWNER_REMOTE = "remote_alive"
_OWNER_DEAD = "dead"


def _action_task_id(action_requests: list[dict[str, Any]]) -> str | None:
    """Board task id attached to an ask_creator action, when present."""
    for action in action_requests:
        if not isinstance(action, dict):
            continue
        args = action.get("args")
        if isinstance(args, dict):
            task_id = args.get("task_id")
            if task_id:
                return str(task_id)
    return None


def _same_pause_slot(
    existing: HitlPendingRecord,
    *,
    session_key: str,
    thread_id: str,
    resume_agent_id: str | None,
) -> bool:
    """True when *existing* occupies the slot a new pause would replace.

    Dashboard chats for one user and agent share a ``session_key``. The slot
    is that key plus the thread, so a pause in chat B does not expire chat A.
    Team members that share a room thread stay distinct via ``resume_agent_id``.
    """
    if existing.session_key != session_key or existing.status != "pending":
        return False
    if (existing.thread_id or "") != (thread_id or ""):
        return False
    if resume_agent_id:
        return existing.resume_agent_id == resume_agent_id
    return not existing.resume_agent_id


def _actions_equivalent(
    left: list[dict[str, Any]],
    right: list[dict[str, Any]],
) -> bool:
    return json.dumps(left, sort_keys=True, default=str) == json.dumps(
        right, sort_keys=True, default=str
    )


@dataclass
class HitlPendingRecord:
    pending_id: str
    thread_id: str
    agent_id: str
    user_id: int
    session_key: str
    channel_type: str
    action_requests: list[dict[str, Any]]
    review_configs: list[dict[str, Any]] | None
    created_at: float
    status: HitlPendingStatus = "pending"
    ask_question_index: int = 0
    ask_answers: list[str] = field(default_factory=list)
    # Team member pauses are stored on the room thread the user is viewing.
    # Resume still targets the member agent and ``room~member`` thread.
    resume_agent_id: str | None = None
    resume_thread_id: str | None = None
    # Fork-only in-memory link to a team board task (not persisted upstream).
    task_id: str | None = None
    owner_instance_id: str | None = None
    lease_until: int | None = None


@dataclass
class HitlPendingStore:
    """Session-scoped pending HITL records, with TTL garbage collection."""

    ttl_seconds: float = _DEFAULT_TTL_SECONDS
    _records: dict[str, HitlPendingRecord] = field(default_factory=dict)
    repo: HitlPendingRepo | None = None
    event_recorder: Any | None = None
    instance_id: str | None = None
    _depth: int = 0
    _before_rows: dict[str, HitlPendingRow] = field(default_factory=dict)
    _now_cache: float | None = None

    def _owner_instance(self) -> str:
        if self.instance_id:
            return self.instance_id
        from octop.infra.instance import get_instance_id  # noqa: PLC0415

        return get_instance_id()

    def _row(self, record: HitlPendingRecord) -> HitlPendingRow:
        return HitlPendingRow(
            pending_id=record.pending_id,
            thread_id=record.thread_id,
            agent_id=record.agent_id,
            user_id=record.user_id,
            session_key=record.session_key,
            channel_type=record.channel_type,
            action_requests=list(record.action_requests),
            review_configs=list(record.review_configs) if record.review_configs else None,
            status=record.status,
            ask_question_index=record.ask_question_index,
            ask_answers=list(record.ask_answers),
            resume_agent_id=record.resume_agent_id,
            resume_thread_id=record.resume_thread_id,
            created_at=record.created_at,
            owner_instance_id=record.owner_instance_id,
            lease_until=record.lease_until,
        )

    def _record(self, row: HitlPendingRow) -> HitlPendingRecord:
        return HitlPendingRecord(
            pending_id=row.pending_id,
            thread_id=row.thread_id,
            agent_id=row.agent_id,
            user_id=row.user_id,
            session_key=row.session_key,
            channel_type=row.channel_type,
            action_requests=list(row.action_requests),
            review_configs=list(row.review_configs) if row.review_configs else None,
            created_at=row.created_at,
            status=cast(HitlPendingStatus, row.status),
            ask_question_index=row.ask_question_index,
            ask_answers=list(row.ask_answers),
            resume_agent_id=row.resume_agent_id,
            resume_thread_id=row.resume_thread_id,
            task_id=_action_task_id(row.action_requests),
            owner_instance_id=row.owner_instance_id,
            lease_until=row.lease_until,
        )

    def _read_db_now(self) -> float:
        if self.repo is not None:
            try:
                return float(self.repo.now_unix())
            except Exception:
                logger.warning(
                    "failed to read database clock for HITL pending; using local clock",
                    exc_info=True,
                )
        return time.time()

    def _now(self) -> float:
        if self._now_cache is not None:
            return self._now_cache
        return self._read_db_now()

    def _adopt_row(self, pending_id: str, row: HitlPendingRow) -> None:
        fresh = self._record(row)
        existing = self._records.get(pending_id)
        if existing is None:
            self._records[pending_id] = fresh
            return
        for item in fields(HitlPendingRecord):
            setattr(existing, item.name, getattr(fresh, item.name))
        self._records[pending_id] = existing

    def _reload_after_conflict(self, pending_id: str) -> None:
        row = self.repo.get(pending_id) if self.repo is not None else None
        if row is None:
            self._records.pop(pending_id, None)
        else:
            self._adopt_row(pending_id, row)

    def _enter(self) -> None:
        if self._depth == 0 and self.repo is not None:
            rows = self.repo.list_all()
            self._now_cache = self._read_db_now()
            self._before_rows = {row.pending_id: row for row in rows}
            self._records = {row.pending_id: self._record(row) for row in rows}
        self._depth += 1

    def _exit(self) -> None:
        self._depth -= 1
        if self._depth > 0:
            return
        try:
            if self.repo is None:
                return
            inserts: list[HitlPendingRow] = []
            updates: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
            deletes: list[str] = []
            for pending_id, record in self._records.items():
                row = self._row(record)
                old = self._before_rows.get(pending_id)
                if old is None:
                    inserts.append(row)
                    continue
                changed = {
                    column: getattr(row, column)
                    for column in _MUTABLE_ROW_COLUMNS
                    if getattr(old, column) != getattr(row, column)
                }
                if not changed:
                    continue
                # Compare-and-swap against the status (and other mutable fields)
                # read at roundtrip start so a concurrent resolution/reap cannot
                # be overwritten by a stale replica.
                expected: dict[str, Any] = {"status": old.status}
                for column in changed:
                    if column != "status":
                        expected[column] = getattr(old, column)
                updates.append((pending_id, changed, expected))
            for pending_id in self._before_rows:
                if pending_id not in self._records:
                    deletes.append(pending_id)
            if not inserts and not updates and not deletes:
                return
            _inserted, updated, deleted = self.repo.apply_changes(
                inserts=inserts,
                updates=updates,
                deletes=deletes,
            )
            for pending_id, ok in _inserted.items():
                if not ok:
                    self._reload_after_conflict(pending_id)
            for pending_id, ok in updated.items():
                if not ok:
                    self._reload_after_conflict(pending_id)
            for pending_id, ok in deleted.items():
                if not ok:
                    self._reload_after_conflict(pending_id)
        finally:
            self._before_rows = {}
            self._now_cache = None

    def bind_resume(self, record: HitlPendingRecord) -> None:
        """Persist a resume target set on the record after ``register`` returns."""
        self._records[record.pending_id] = record
        if self.repo is None:
            return
        updated = self.repo.update_fields(
            record.pending_id,
            values={
                "resume_agent_id": record.resume_agent_id,
                "resume_thread_id": record.resume_thread_id,
            },
            expected={"status": "pending"},
        )
        if updated:
            return
        current = self.repo.get(record.pending_id)
        if current is None:
            self.repo.insert(self._row(record))
        else:
            self._adopt_row(record.pending_id, current)

    @_db_roundtrip
    def register(
        self,
        *,
        thread_id: str,
        agent_id: str,
        user_id: int,
        session_key: str,
        channel_type: str,
        action_requests: list[dict[str, Any]],
        review_configs: list[dict[str, Any]] | None,
        resume_agent_id: str | None = None,
        resume_thread_id: str | None = None,
    ) -> HitlPendingRecord:
        self._gc()
        # A new pause replaces only the same slot. Two team members share the
        # room session, so one member's card must not expire the other's.
        # Dashboard threads also share a session key; thread_id keeps them apart.
        # The same interrupt is often projected twice; reuse that pending id
        # so an automatic resume of the first frame is not already expired.
        for existing in list(self._records.values()):
            if not _same_pause_slot(
                existing,
                session_key=session_key,
                thread_id=thread_id,
                resume_agent_id=resume_agent_id,
            ):
                continue
            if _actions_equivalent(existing.action_requests, action_requests):
                if resume_agent_id:
                    existing.resume_agent_id = resume_agent_id
                if resume_thread_id:
                    existing.resume_thread_id = resume_thread_id
                existing.owner_instance_id = existing.owner_instance_id or self._owner_instance()
                existing.lease_until = int(self._now() + self.ttl_seconds)
                return existing
        for existing in list(self._records.values()):
            if not _same_pause_slot(
                existing,
                session_key=session_key,
                thread_id=thread_id,
                resume_agent_id=resume_agent_id,
            ):
                continue
            existing.status = "expired"
        pending_id = secrets.token_hex(2)
        while pending_id in self._records:
            pending_id = secrets.token_hex(2)
        created_at = self._now()
        record = HitlPendingRecord(
            pending_id=pending_id,
            thread_id=thread_id,
            agent_id=agent_id,
            user_id=user_id,
            session_key=session_key,
            channel_type=channel_type,
            action_requests=list(action_requests),
            review_configs=list(review_configs) if review_configs else None,
            created_at=created_at,
            resume_agent_id=resume_agent_id,
            resume_thread_id=resume_thread_id,
            task_id=_action_task_id(action_requests),
            owner_instance_id=self._owner_instance(),
            lease_until=int(created_at + self.ttl_seconds),
        )
        self._records[pending_id] = record
        return record

    @_db_roundtrip
    def get(self, pending_id: str) -> HitlPendingRecord | None:
        self._gc()
        record = self._records.get(pending_id)
        if record is None:
            return None
        if record.status != "pending":
            return record
        if self._record_expired(record):
            record.status = "expired"
            return record
        return record

    def _record_expired(self, record: HitlPendingRecord, *, now: float | None = None) -> bool:
        current = self._now() if now is None else now
        if record.lease_until is not None and current > record.lease_until:
            return True
        return current - record.created_at > self.ttl_seconds

    @_db_roundtrip
    def get_pending(
        self,
        pending_id: str,
        *,
        session_key: str,
        agent_id: str,
    ) -> HitlPendingRecord | None:
        record = self.get(pending_id)
        if record is None or record.status != "pending":
            return None
        if record.session_key != session_key or record.agent_id != agent_id:
            return None
        return record

    @_db_roundtrip
    def resolve_for_session(
        self,
        session_key: str,
        pending_id: str | None = None,
        *,
        agent_id: str | None = None,
    ) -> HitlPendingRecord | None:
        self._gc()
        if pending_id:
            record = self.get(pending_id)
            if record is None or record.session_key != session_key:
                return None
            if agent_id is not None and record.agent_id != agent_id:
                return None
            return record if record.status == "pending" else None
        latest: HitlPendingRecord | None = None
        for record in self._records.values():
            if record.session_key != session_key or record.status != "pending":
                continue
            if agent_id is not None and record.agent_id != agent_id:
                continue
            if self._record_expired(record):
                record.status = "expired"
                continue
            if latest is None or record.created_at > latest.created_at:
                latest = record
        return latest

    @_db_roundtrip
    def resolve_pending_for_thread(
        self,
        thread_id: str,
        *,
        agent_id: str,
        user_id: int | None = None,
        pending_id: str | None = None,
    ) -> HitlPendingRecord | None:
        """Return a pending approval for a dashboard thread, if any.

        ``pending_id`` selects that card. Without it, the newest pending card
        on the thread is returned.
        """
        self._gc()
        if pending_id:
            record = self._records.get(pending_id)
            if record is None or record.status != "pending":
                return None
            if not self._thread_pending_match(
                record,
                thread_id=thread_id,
                agent_id=agent_id,
                user_id=user_id,
            ):
                return None
            return record
        latest: HitlPendingRecord | None = None
        for record in self._records.values():
            if record.status != "pending":
                continue
            if not self._thread_pending_match(
                record,
                thread_id=thread_id,
                agent_id=agent_id,
                user_id=user_id,
            ):
                continue
            if latest is None or record.created_at > latest.created_at:
                latest = record
        return latest

    def _thread_pending_match(
        self,
        record: HitlPendingRecord,
        *,
        thread_id: str,
        agent_id: str,
        user_id: int | None,
    ) -> bool:
        if record.status != "pending":
            return False
        room_match = record.thread_id == thread_id and record.agent_id == agent_id
        member_match = bool(
            record.resume_thread_id
            and record.resume_thread_id == thread_id
            and record.resume_agent_id == agent_id
        )
        if not room_match and not member_match:
            return False
        if user_id is not None and record.user_id != user_id:
            return False
        if self._record_expired(record):
            record.status = "expired"
            return False
        return True

    @_db_roundtrip
    def bound_to_thread(self, thread_id: str) -> list[HitlPendingRecord]:
        """Records whose room thread or member resume thread is *thread_id*."""
        room = thread_id.strip()
        if not room:
            return []
        self._gc()
        return [
            record
            for record in self._records.values()
            if record.thread_id == room or (record.resume_thread_id or "") == room
        ]

    @_db_roundtrip
    def list_pending_for_session(
        self,
        session_key: str,
        *,
        agent_id: str | None = None,
    ) -> list[HitlPendingRecord]:
        self._gc()
        rows = [
            r
            for r in self._records.values()
            if r.session_key == session_key
            and r.status == "pending"
            and (agent_id is None or r.agent_id == agent_id)
        ]
        rows.sort(key=lambda r: r.created_at, reverse=True)
        return rows

    @_db_roundtrip
    def pending_thread_ids(
        self,
        *,
        agent_id: str,
        user_id: int,
        any_user: bool = False,
    ) -> frozenset[str]:
        """Thread ids with a still-pending HITL pause for this agent.

        ``any_user`` includes pauses opened by someone else. Callers use that
        only for conversations that were shared with the current user.
        """
        self._gc()
        now = self._now()
        out: set[str] = set()
        for record in self._records.values():
            if record.status != "pending":
                continue
            if not any_user and record.user_id != user_id:
                continue
            if self._record_expired(record, now=now):
                continue
            if record.agent_id == agent_id:
                tid = (record.thread_id or "").strip()
            elif record.resume_agent_id == agent_id:
                tid = (record.resume_thread_id or "").strip()
            else:
                continue
            if tid:
                out.add(tid)
        return frozenset(out)

    @_db_roundtrip
    def has_pending_for_agent(self, agent_id: str) -> bool:
        """Whether *agent_id* has any live pending HITL pause across all users."""
        self._gc()
        now = self._now()
        for record in self._records.values():
            if record.status != "pending":
                continue
            if self._record_expired(record, now=now):
                continue
            if record.agent_id == agent_id or record.resume_agent_id == agent_id:
                return True
        return False

    @_db_roundtrip
    def expire_pending_for_thread(
        self,
        thread_id: str,
        *,
        agent_id: str,
        user_id: int | None = None,
    ) -> None:
        """Drop leftover dashboard pauses so history reload cannot reinject them."""
        self._gc()
        for record in self._records.values():
            if record.thread_id != thread_id or record.status != "pending":
                continue
            if record.agent_id != agent_id:
                continue
            if user_id is not None and record.user_id != user_id:
                continue
            record.status = "expired"

    @_db_roundtrip
    def mark_resolved(
        self,
        pending_id: str,
        status: Literal["approved", "rejected", "expired", "interrupted"],
    ) -> None:
        record = self._records.get(pending_id)
        if record is None:
            return
        if record.status != "pending" and not (
            record.status in {"approved", "rejected"} and status == "expired"
        ):
            return
        record.status = status
        if self.event_recorder is not None and record.task_id is not None:
            self.event_recorder.record_hitl_resolved(
                task_id=record.task_id,
                pending_id=record.pending_id,
                status=status,
                agent_id=record.agent_id,
            )

    @_db_roundtrip
    def append_ask_answer(self, pending_id: str, answer: str) -> HitlPendingRecord | None:
        """Record one IM answer and advance to the next question."""
        record = self.get(pending_id)
        if record is None or record.status != "pending":
            return None
        record.ask_answers.append(answer)
        record.ask_question_index += 1
        return record

    def attach_task(self, pending_id: str, task_id: str) -> None:
        """Link a pause to a team board task discovered from the dispatch job id."""
        record = self._records.get(pending_id)
        if record is not None:
            record.task_id = task_id

    def expire_for_task(self, task_id: str) -> int:
        """Expire pending pauses linked to a board task (wait timeout)."""
        expired = 0
        for record in list(self._records.values()):
            if record.task_id == task_id and record.status == "pending":
                self.mark_resolved(record.pending_id, "expired")
                expired += 1
        return expired

    def load_persisted(self) -> None:
        """Compatibility hook: DB-backed roundtrips already load on each call."""
        if self.repo is None:
            return
        self._records = {row.pending_id: self._record(row) for row in self.repo.list_all()}

    def owner_status(self, record: HitlPendingRecord) -> str:
        """Classify the replica that created this pause: here/remote_alive/dead/unknown."""
        owner = record.owner_instance_id
        if not owner or owner == self._owner_instance():
            return "here"
        db = getattr(self.repo, "_db", None) if self.repo is not None else None
        if db is None:
            return "unknown"
        try:
            from octop.infra.db.repos.ha_state import HaStateRepo  # noqa: PLC0415
            from octop.infra.instance import PRESENCE_TTL_SECONDS  # noqa: PLC0415

            alive = HaStateRepo(db).presence_alive(owner, ttl_seconds=PRESENCE_TTL_SECONDS)
        except Exception:
            return "unknown"
        return _OWNER_REMOTE if alive else _OWNER_DEAD

    def owner_conflict(self, record: HitlPendingRecord) -> str | None:
        """Return ``remote``/``interrupted``/``expired`` when this pause is not actionable here."""
        if record.status != "pending":
            if record.status == "interrupted":
                return "interrupted"
            return "expired"
        if self._record_expired(record):
            return "expired"
        status = self.owner_status(record)
        if status == _OWNER_DEAD:
            return "interrupted"
        if status == _OWNER_REMOTE:
            return "remote"
        return None

    def reap_orphaned(
        self,
        *,
        presence_ttl_seconds: int | None = None,
    ) -> list[HitlPendingRow]:
        """Expire pending cards whose owning replica is gone or whose lease expired."""
        if self.repo is None:
            return []
        from octop.infra.instance import PRESENCE_TTL_SECONDS  # noqa: PLC0415

        ttl = PRESENCE_TTL_SECONDS if presence_ttl_seconds is None else int(presence_ttl_seconds)
        rows = self.repo.reap_orphaned(presence_ttl_seconds=ttl)
        if rows:
            self.load_persisted()
        return rows

    def _gc(self) -> None:
        now = self._now()
        stale_ids: list[str] = []
        for pending_id, record in self._records.items():
            age = now - record.created_at
            expired = self._record_expired(record, now=now)
            if record.status == "pending" and expired:
                record.status = "expired"
            elif record.status != "pending" and age > self.ttl_seconds:
                stale_ids.append(pending_id)
        for pending_id in stale_ids:
            del self._records[pending_id]
