"""Mobile v2 endpoints backed by a live PostgreSQL control plane.

Isolated in a throwaway schema created/dropped by ``postgres_test_schema``; the
``public`` schema is never reset. Requires ``OCTOP_TEST_DATABASE_URL``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest

from octop.api.app import build_app
from octop.infra.server import OctopServer
from tests.support.app import (
    ensure_control_plane_bound,
    seed_cached_general_assistant,
    write_octop_config,
)
from tests.support.auth import bootstrap_admin, create_user
from tests.support.harness import patch_harness
from tests.support.postgresql import postgres_test_schema, requires_postgresql

pytestmark = [requires_postgresql, pytest.mark.postgresql]


def _database_section(schema_url: str) -> dict[str, Any]:
    parsed = urlsplit(schema_url)
    return {
        "driver": "postgresql",
        "host": parsed.hostname or "127.0.0.1",
        "port": parsed.port or 5432,
        "database": (parsed.path or "/octop").lstrip("/"),
        "user": parsed.username or "postgres",
        "password": parsed.password or "",
        "url": schema_url,
    }


async def test_mobile_v2_end_to_end_on_postgresql(
    tmp_octop_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OCTOP_PORTAL_ORIGIN", "")
    with postgres_test_schema("v2_mobile_api") as schema_url:
        tmp_octop_home.mkdir(parents=True, exist_ok=True)
        write_octop_config(tmp_octop_home, database=_database_section(schema_url))
        seed_cached_general_assistant(tmp_octop_home)

        with patch_harness(None):
            srv = OctopServer(home=tmp_octop_home)
            await srv.start()
            await ensure_control_plane_bound(srv)
            if srv.app_runtime is not None:
                await srv.app_runtime.proactive_scheduler.shutdown()
                srv.app_runtime.proactive_scheduler.suspend()
            app = build_app(srv)
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://pg-testserver",
                ) as client:
                    await bootstrap_admin(client, tmp_octop_home)
                    admin_login = await client.post(
                        "/api/auth/login",
                        json={"username": "admin", "password": "TestPass12"},
                    )
                    assert admin_login.status_code == 200, admin_login.text
                    admin_auth = {"Authorization": f"Bearer {admin_login.json()['access_token']}"}
                    peer_auth = await create_user(client, admin_auth, username="pg_recruiter")

                    assert srv.services is not None
                    assert srv.services.config.database.driver == "postgresql"

                    pub = await client.post(
                        "/api/v2/market/experts",
                        headers=admin_auth,
                        json={
                            "name": "纪要助手",
                            "description": "会议纪要整理",
                            "role_type": "assistant",
                            "scene": "ai",
                            "person": "小纪",
                            "title": "会议纪要助理",
                            "tags": ["转写", "待办"],
                        },
                    )
                    assert pub.status_code == 201, pub.text
                    expert_id = pub.json()["id"]

                    listed = await client.get("/api/v2/market/experts", headers=peer_auth)
                    assert listed.status_code == 200
                    assert [item["id"] for item in listed.json()] == [expert_id]

                    rec = await client.post(
                        f"/api/v2/market/experts/{expert_id}/install",
                        headers=peer_auth,
                        json={},
                    )
                    assert rec.status_code == 201, rec.text
                    assert rec.json()["role_type"] == "assistant"
                    assert rec.json()["scene"] == "ai"
                    assert rec.json()["tags"] == ["转写", "待办"]
                    assert rec.json()["market_expert_id"] == expert_id
                    new_agent_id = rec.json()["agent_id"]

                    detail = await client.get(
                        f"/api/v2/market/experts/{expert_id}", headers=peer_auth
                    )
                    assert detail.status_code == 200
                    assert detail.json()["install_count"] == 1
                    assert detail.json()["last_installed_at"] is not None

                    assistants = (
                        await client.get("/api/v2/agents?role_type=assistant", headers=peer_auth)
                    ).json()
                    assert [a["agent_id"] for a in assistants] == [new_agent_id]
                    assert assistants[0]["market_expert_id"] == expert_id

                    # v1 PATCH config replacement keeps the PG columns.
                    v1_agent = (
                        await client.get(f"/api/agents/{new_agent_id}", headers=peer_auth)
                    ).json()
                    assert "role_type" not in v1_agent
                    assert "market_expert_id" not in v1_agent
                    patched_v1 = await client.patch(
                        f"/api/agents/{new_agent_id}",
                        headers=peer_auth,
                        json={"description": "PG updated", "config": v1_agent["config"]},
                    )
                    assert patched_v1.status_code == 200
                    v2_after = (
                        await client.get(f"/api/v2/agents/{new_agent_id}", headers=peer_auth)
                    ).json()
                    assert v2_after["role_type"] == "assistant"
                    assert v2_after["tags"] == ["转写", "待办"]
                    assert v2_after["market_expert_id"] == expert_id
            finally:
                await srv.stop()
