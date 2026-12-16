"""Process-wide instance identity and HA heartbeat intervals.

Owner-bearing rows (team waits, job claims) record the instance id so another
replica can tell a dead owner's work from a live one.
"""

from __future__ import annotations

import uuid

PRESENCE_HEARTBEAT_SECONDS = 15
PRESENCE_TTL_SECONDS = 60
PROACTIVE_RECONCILE_SECONDS = 60
BRIDGE_RESUME_INTERVAL_SECONDS = 30

_instance_id = uuid.uuid4().hex


def set_instance_id(value: str) -> None:
    global _instance_id
    _instance_id = value


def get_instance_id() -> str:
    return _instance_id
