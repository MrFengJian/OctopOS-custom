"""Sliding-window rate limit for webhook ingress and subscription fan-out.

With a :class:`~octop.infra.db.repos.quotas.QuotaRepo` the buckets live in the
shared database so replicas enforce one combined limit. Without one (unit
tests / standalone helpers) the original in-process buckets are used.
"""

from __future__ import annotations

import time
from collections import deque

from octop.infra.db.repos.quotas import QuotaRepo

WINDOW_SECONDS = 60
DEFAULT_LIMIT_PER_MINUTE = 60


class SlidingWindowLimiter:
    def __init__(
        self,
        *,
        limit_per_minute: int = DEFAULT_LIMIT_PER_MINUTE,
        quota_repo: QuotaRepo | None = None,
    ) -> None:
        self._limit = limit_per_minute
        self._quota_repo = quota_repo
        self._hits: dict[tuple[str, str], deque[int]] = {}

    def allow(
        self,
        key: str,
        *,
        now: int | None = None,
        limit: int | None = None,
        scope: str = "external_event",
    ) -> bool:
        cap = self._limit if limit is None else limit
        if self._quota_repo is not None:
            return self._quota_repo.take_hit(
                scope=scope,
                key=key,
                limit=cap,
                window_seconds=WINDOW_SECONDS,
                now=None if now is None else int(now),
            )
        current = int(time.time()) if now is None else int(now)
        hits = self._hits.setdefault((scope, key), deque())
        cutoff = current - WINDOW_SECONDS
        while hits and hits[0] <= cutoff:
            hits.popleft()
        if len(hits) >= cap:
            return False
        hits.append(current)
        return True

    def reset(self, key: str | None = None) -> None:
        if key is None:
            self._hits.clear()
            return
        for bucket in [item for item in self._hits if item[1] == key]:
            self._hits.pop(bucket, None)
