"""CronJob — APScheduler callable with status and audit bookkeeping."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from octop.infra.cron.delivery import CronDeliveryCommand
from octop.infra.cron.task_type import normalize_cron_task_type
from octop.infra.db.repos.audit import ACTOR_SYSTEM
from octop.infra.errors import ErrorCode, OctopError

if TYPE_CHECKING:
    from octop.infra.cron.delivery import CronDeliveryService
    from octop.infra.db.repos.audit import AuditRepo
    from octop.infra.db.repos.cron import CronJobRepo, CronJobRow

logger = logging.getLogger(__name__)


class CronJob:
    def __init__(
        self,
        *,
        cron_id: str,
        name: str,
        agent_id: str,
        prompt: str,
        fresh_thread: bool,
        session_key: str,
        model: str | None,
        task_type: str,
        mcp_servers: list[str] | None,
        user_id: int,
        allow_all: bool = False,
        script_lang: str | None = None,
        script_source: str | None = None,
        script_path: str | None = None,
        delivery_service: CronDeliveryService,
        cron_repo: CronJobRepo,
        audit_repo: AuditRepo,
        meta: dict[str, Any] | None = None,
        timezone: str = "UTC",
    ) -> None:
        self._cron_id = cron_id
        self._name = name
        self._agent_id = agent_id
        self._prompt = prompt
        self._fresh_thread = fresh_thread
        self._session_key = session_key
        self._model = model
        self._task_type = normalize_cron_task_type(task_type)
        self._mcp_servers = list(mcp_servers or [])
        self._user_id = user_id
        self._meta = dict(meta or {})
        self._allow_all = bool(allow_all)
        self._script_lang = script_lang
        self._script_source = script_source
        self._script_path = script_path
        self._timezone = timezone or "UTC"
        self._delivery_service = delivery_service
        self._cron_repo = cron_repo
        self._audit_repo = audit_repo

    @classmethod
    def from_row(
        cls,
        row: CronJobRow,
        *,
        delivery_service: CronDeliveryService,
        cron_repo: CronJobRepo,
        audit_repo: AuditRepo,
        timezone: str = "UTC",
    ) -> CronJob:
        return cls(
            cron_id=row.cron_id,
            name=row.name,
            agent_id=row.agent_id,
            prompt=row.prompt,
            fresh_thread=bool(row.fresh_thread),
            session_key=row.session_key,
            model=row.model,
            task_type=row.task_type,
            mcp_servers=list(row.mcp_servers),
            user_id=row.user_id,
            meta=dict(getattr(row, "meta", None) or {}),
            allow_all=bool(row.allow_all),
            script_lang=row.script_lang,
            script_source=row.script_source,
            script_path=row.script_path,
            delivery_service=delivery_service,
            cron_repo=cron_repo,
            audit_repo=audit_repo,
            timezone=timezone,
        )

    async def run(
        self,
        *,
        raise_on_error: bool = False,
        lease_token: str | None = None,
        disable_after: bool = False,
    ) -> bool:
        """Run the delivery. Return False when ``lease_token`` was lost before recording."""
        from octop.infra.metrics import METRICS  # noqa: PLC0415

        METRICS.inc("cron_runs_total")
        ts = int(time.time())
        run_id = self._start_run_record(ts)

        try:
            await self._delivery_service.deliver(
                CronDeliveryCommand(
                    cron_id=self._cron_id,
                    cron_name=self._name,
                    agent_id=self._agent_id,
                    user_id=self._user_id,
                    session_key=self._session_key,
                    prompt=self._prompt,
                    fresh_thread=self._fresh_thread,
                    task_type=self._task_type,
                    model=self._model,
                    mcp_servers=tuple(self._mcp_servers),
                    meta=dict(self._meta),
                    allow_all=self._allow_all,
                    script_lang=self._script_lang,
                    script_source=self._script_source,
                    script_path=self._script_path,
                    run_id=run_id,
                    thread_title=self._thread_title(ts),
                )
            )
        except asyncio.CancelledError:
            self._finish_run_record(run_id, status="error", error="cancelled")
            raise
        except Exception as exc:
            METRICS.inc("cron_errors_total")
            logger.exception("cron job %s failed", self._cron_id)
            err = str(exc)
            self._finish_run_record(run_id, status="error", error=err)
            recorded = self._record(
                ts,
                "error",
                err,
                lease_token=lease_token,
                disable_after=disable_after,
            )
            if not recorded:
                self._lost(raise_on_error=raise_on_error)
                return False
            self._audit_repo.write(
                actor=ACTOR_SYSTEM,
                action="cron.run_failed",
                target=self._cron_id,
                payload=err,
            )
            if raise_on_error:
                raise
            return True
        self._finish_run_record(run_id, status="ok")
        recorded_ok = self._record(
            ts,
            "ok",
            None,
            lease_token=lease_token,
            disable_after=disable_after,
        )
        if not recorded_ok:
            self._lost(raise_on_error=raise_on_error)
            return False
        self._audit_repo.write(
            actor=ACTOR_SYSTEM,
            action="cron.run_ok",
            target=self._cron_id,
        )
        return True

    def _start_run_record(self, ts: int) -> str | None:
        """Open a per-run history row; internal team-drive wakes stay unlisted."""
        from octop.infra.agents.teams.drive import TEAM_DRIVE_KIND  # noqa: PLC0415

        if self._meta.get("kind") == TEAM_DRIVE_KIND:
            return None
        try:
            return self._cron_repo.start_run(
                cron_id=self._cron_id,
                agent_id=self._agent_id,
                user_id=self._user_id,
                name=self._name,
                started_at=ts,
            )
        except Exception:
            logger.warning("cron run history unavailable for %s", self._cron_id, exc_info=True)
            return None

    def _finish_run_record(
        self, run_id: str | None, *, status: str, error: str | None = None
    ) -> None:
        if run_id is None:
            return
        try:
            self._cron_repo.finish_run_record(run_id, status=status, error=error)
        except Exception:
            logger.warning("failed to finish cron run record %s", run_id, exc_info=True)

    def _thread_title(self, ts: int) -> str:
        """``YYYY-MM-DD HH:mm:ss · name`` — run time first survives the 40-char clip."""
        stamp = dt.datetime.fromtimestamp(ts, ZoneInfo(self._timezone)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        return f"{stamp} · {self._name}" if self._name else stamp

    def _record(
        self,
        ts: int,
        status: str,
        error: str | None,
        *,
        lease_token: str | None,
        disable_after: bool,
    ) -> bool:
        if lease_token is None:
            self._cron_repo.set_run_status(self._cron_id, ts=ts, status=status, error=error)
            if disable_after:
                self._cron_repo.update(self._cron_id, enabled=False)
            return True
        return self._cron_repo.finish_run(
            self._cron_id,
            token=lease_token,
            ts=ts,
            status=status,
            error=error,
            disable=disable_after,
        )

    def _lost(self, *, raise_on_error: bool) -> None:
        logger.warning("cron job %s lost its run lease before recording the result", self._cron_id)
        if raise_on_error:
            raise OctopError(
                ErrorCode.CRON_ALREADY_RUNNING,
                f"cron job {self._cron_id!r} lost its run lease",
            )
