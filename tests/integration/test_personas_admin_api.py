"""tests/integration/test_personas_admin_api.py — MBTI preview + admin routers.

Covers:
- ``GET /api/mbti/types`` returns 16 MBTI profiles.
- ``GET /api/mbti/preview/{code}`` renders preview with the current user.
- ``GET /api/admin/overview`` includes users + agents + totals.
- ``GET /api/admin/audit-log`` returns rows; filters honored.
- ``GET /api/admin/metrics`` returns counter snapshot.
- Non-admin gets 403 on every admin endpoint.
"""

from __future__ import annotations

from typing import Any

import pytest

from octop.api.routers.admin import AUDIT_LOG_MAX_LIMIT
from tests.support.auth import create_agent


@pytest.fixture
async def env(env_admin_alice):
    client, srv, admin_auth, alice_auth = env_admin_alice
    await create_agent(
        client,
        admin_auth,
        name="alices-bot",
        config={"providers": ["openai"], "default_model": "openai:gpt-4o"},
    )
    yield client, srv, admin_auth, alice_auth


# --- MBTI preview -------------------------------------------------------------


async def test_list_mbti_types_returns_16_entries(env: Any) -> None:
    c, _srv, _admin_auth, alice_auth = env
    r = await c.get("/api/mbti/types", headers=alice_auth)
    assert r.status_code == 200
    rows = r.json()
    codes = [row["code"] for row in rows]
    assert len(codes) == 16
    for c4 in ("INTJ", "ENFP", "ISTJ", "ESFP"):
        assert c4 in codes


async def test_get_persona_preview_substitutes_user(env: Any) -> None:
    c, _srv, _admin_auth, alice_auth = env
    r = await c.get("/api/mbti/preview/INTJ", headers=alice_auth)
    assert r.status_code == 200
    body = r.json()
    assert body["code"] == "INTJ"
    assert isinstance(body["preview"], str)
    assert body["preview"]
    assert "alice" in body["preview"].lower()


async def test_get_persona_default_returns_preview(env: Any) -> None:
    c, _srv, _admin_auth, alice_auth = env
    r = await c.get("/api/mbti/preview/_default", headers=alice_auth)
    assert r.status_code == 200
    assert r.json()["preview"]


# --- Admin overview -----------------------------------------------------------


async def test_admin_overview_lists_users_and_agents(env: Any) -> None:
    c, _srv, admin_auth, _alice_auth = env
    r = await c.get("/api/admin/overview", headers=admin_auth)
    assert r.status_code == 200
    body = r.json()

    usernames = {u["username"] for u in body["users"]}
    assert {"admin", "alice"}.issubset(usernames)

    # In the global agent architecture, agents are in body["agents"]
    # not nested under each user.
    assert "agents" in body
    assert any(a["name"] == "alices-bot" for a in body["agents"])

    totals = body["totals"]
    assert totals["users"] >= 2
    assert totals["agents"] >= 1


async def test_admin_overview_non_admin_403(env: Any) -> None:
    c, _srv, _admin_auth, alice_auth = env
    r = await c.get("/api/admin/overview", headers=alice_auth)
    assert r.status_code == 403


# --- Admin audit log ----------------------------------------------------------


async def test_admin_audit_log_returns_list(env: Any) -> None:
    """Audit log endpoint must respond 200 with a list (may be empty)."""
    c, _srv, admin_auth, _alice_auth = env
    r = await c.get("/api/admin/audit-log", headers=admin_auth)
    assert r.status_code == 200
    assert isinstance(r.json(), list)


async def test_admin_audit_log_honors_limit(env: Any) -> None:
    c, _srv, admin_auth, _alice_auth = env
    r = await c.get("/api/admin/audit-log?limit=5", headers=admin_auth)
    assert r.status_code == 200
    rows = r.json()
    assert isinstance(rows, list)
    assert len(rows) <= 5


async def test_admin_audit_log_rejects_limit_out_of_bounds(env: Any) -> None:
    """A non-positive ``limit`` must not reach SQL ``LIMIT``.

    SQLite reads a negative LIMIT as "no limit at all" (the whole audit log in one
    response) and ``LIMIT 0`` as "no rows"; the thread list got the same bound.
    """
    c, _srv, admin_auth, _alice_auth = env
    for bad in (0, -1, AUDIT_LOG_MAX_LIMIT + 1):
        r = await c.get(f"/api/admin/audit-log?limit={bad}", headers=admin_auth)
        assert r.status_code == 422, f"limit={bad} -> {r.status_code}: {r.text}"


async def test_admin_audit_log_accepts_the_largest_panel_page(env: Any) -> None:
    c, _srv, admin_auth, _alice_auth = env
    r = await c.get(f"/api/admin/audit-log?limit={AUDIT_LOG_MAX_LIMIT}", headers=admin_auth)
    assert r.status_code == 200, r.text


async def test_admin_audit_log_non_admin_403(env: Any) -> None:
    c, _srv, _admin_auth, alice_auth = env
    r = await c.get("/api/admin/audit-log", headers=alice_auth)
    assert r.status_code == 403


# --- Admin metrics ------------------------------------------------------------


async def test_admin_metrics_returns_dict(env: Any) -> None:
    c, _srv, admin_auth, _alice_auth = env
    r = await c.get("/api/admin/metrics", headers=admin_auth)
    assert r.status_code == 200
    body = r.json()
    assert isinstance(body, dict)
    # `agent_active` is set inside the handler from the snapshot — alice's
    # autostarted agent should make it >= 1, but we don't assert exact
    # values: the contract is "a counter snapshot dict comes back".
    assert "agent_active" in body


async def test_admin_metrics_non_admin_403(env: Any) -> None:
    c, _srv, _admin_auth, alice_auth = env
    r = await c.get("/api/admin/metrics", headers=alice_auth)
    assert r.status_code == 403


async def test_admin_metrics_prometheus_export(env: Any) -> None:
    from octop.infra.metrics_prometheus import reset_http_metrics

    c, srv, admin_auth, alice_auth = env
    reset_http_metrics()
    live = await c.get("/api/health/live")
    assert live.status_code == 200

    r = await c.get("/api/admin/metrics/prometheus", headers=admin_auth)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    body = r.text
    assert "# TYPE octop_build_info gauge" in body
    assert f'instance_id="{srv.instance_id}"' in body
    assert "octop_messages_total" in body
    assert (
        'octop_http_requests_total{instance_id="'
        + srv.instance_id
        + '",method="GET",role="single",route="/api/health/live",status="200"'
    ) in body
    assert "octop_instances_live" in body

    denied = await c.get("/api/admin/metrics/prometheus", headers=alice_auth)
    assert denied.status_code == 403


async def test_admin_metrics_prometheus_export_accepts_metrics_token(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    c, srv, _admin_auth, _alice_auth = env
    monkeypatch.setenv("OCTOP_METRICS_TOKEN", "metrics-scrape-token")

    r = await c.get(
        "/api/admin/metrics/prometheus",
        headers={"Authorization": "Bearer metrics-scrape-token"},
    )
    assert r.status_code == 200
    assert f'instance_id="{srv.instance_id}"' in r.text

    wrong = await c.get(
        "/api/admin/metrics/prometheus",
        headers={"Authorization": "Bearer wrong-token"},
    )
    assert wrong.status_code == 401

    # The scrape token is read-only and scoped to the Prometheus endpoint.
    other = await c.get(
        "/api/admin/metrics",
        headers={"Authorization": "Bearer metrics-scrape-token"},
    )
    assert other.status_code == 401


async def test_admin_metrics_instances_returns_local_snapshot(env: Any) -> None:
    c, srv, admin_auth, _alice_auth = env
    r = await c.get("/api/admin/metrics/instances", headers=admin_auth)
    assert r.status_code == 200
    body = r.json()
    assert body["local_instance_id"] == srv.instance_id
    assert body["ttl_seconds"] == 0
    assert len(body["instances"]) == 1
    instance = body["instances"][0]
    assert instance["instance_id"] == srv.instance_id
    assert instance["local"] is True
    assert instance["metrics"] == body["aggregated"]
    assert "agent_active" in body["aggregated"]


async def test_admin_metrics_instances_non_admin_403(env: Any) -> None:
    c, _srv, _admin_auth, alice_auth = env
    r = await c.get("/api/admin/metrics/instances", headers=alice_auth)
    assert r.status_code == 403
