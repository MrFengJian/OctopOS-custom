"""Mobile v2 roster / assistant / market / recruit API integration tests."""

from __future__ import annotations

from typing import Any

from octop.api.app import build_app
from tests.support.auth import bootstrap_admin, create_user

_PROFILE_KEYS = {"role_type", "scene", "person", "title", "tags", "market_expert_id"}
# Profile keys an agent row may carry on top of the v1 payload.
_AGENT_PROFILE_KEYS = _PROFILE_KEYS - {"market_expert_id"}
# Profile keys the publish / refresh bodies accept.
_PUBLISH_PROFILE_KEYS = {"role_type", "scene", "person", "title", "tags"}


def _assert_v1_superset(v1_item: dict[str, Any], v2_item: dict[str, Any]) -> None:
    assert set(v2_item) - set(v1_item) <= _PROFILE_KEYS | {"welcome_message", "quick_prompts"}
    for key, value in v1_item.items():
        assert v2_item[key] == value, f"v1 key {key!r} changed in v2"


async def test_mobile_v2_requires_jwt(app_client: tuple[Any, Any, Any]) -> None:
    client, _srv, home = app_client
    # Before setup completes, setup lockdown shields all non-setup APIs.
    assert (await client.get("/api/v2/agents")).status_code == 503
    await bootstrap_admin(client, home)
    # After setup, /api/v2 is protected by JWT like every other /api route.
    assert (await client.get("/api/v2/agents")).status_code == 401
    assert (await client.get("/api/v2/market/experts")).status_code == 401
    assert (await client.get("/api/v2/experts/published")).status_code == 401


async def test_mobile_v2_market_recruit_and_v1_regression(
    env: tuple[Any, Any, dict[str, str]],
) -> None:
    client, srv, admin_auth = env
    peer_auth = await create_user(client, admin_auth, username="m2_peer")

    agents_v1 = (await client.get("/api/agents", headers=admin_auth)).json()
    assert agents_v1, "bootstrap main agent missing"
    source_id = agents_v1[0]["agent_id"]

    # Only admins create market entries.
    denied = await client.post(
        "/api/v2/market/experts",
        headers=peer_auth,
        json={"name": "peer-attempt"},
    )
    assert denied.status_code == 403

    created = await client.post(
        "/api/v2/market/experts",
        headers=admin_auth,
        json={
            "name": "策略大师",
            "description": "宏观与资产配置",
            "role_type": "expert",
            "scene": "finance",
            "person": "林远",
            "title": "首席策略师",
            "tags": ["宏观", "配置"],
            "welcome_message": {"zh": "你好，我是策略大师", "en": "Hi, strategist here"},
        },
    )
    assert created.status_code == 201, created.text
    pub = created.json()
    expert_id = pub["id"]
    assert pub["role_type"] == "expert"
    assert pub["scene"] == "finance"
    assert pub["person"] == "林远"
    assert pub["tags"] == ["宏观", "配置"]

    # Market list + scene filter + detail.
    market = await client.get("/api/v2/market/experts", headers=peer_auth)
    assert market.status_code == 200
    cards = {c["id"]: c for c in market.json()}
    assert cards[expert_id]["person"] == "林远"
    assert cards[expert_id]["title"] == "首席策略师"
    assert "quick_prompts" in cards[expert_id] and "welcome_message" in cards[expert_id]

    fin_only = await client.get("/api/v2/market/experts?scene=finance", headers=peer_auth)
    assert expert_id in {c["id"] for c in fin_only.json()}
    pr_only = await client.get("/api/v2/market/experts?scene=pr", headers=peer_auth)
    assert expert_id not in {c["id"] for c in pr_only.json()}

    detail = await client.get(f"/api/v2/market/experts/{expert_id}", headers=peer_auth)
    assert detail.status_code == 200
    assert detail.json()["scene"] == "finance"
    assert detail.json()["tags"] == ["宏观", "配置"]

    # One-tap recruit without name; independent instance owned by peer.
    v1_list_before = (await client.get("/api/agents", headers=peer_auth)).json()
    recruited = await client.post(
        f"/api/v2/market/experts/{expert_id}/install",
        headers=peer_auth,
        json={},
    )
    assert recruited.status_code == 201, recruited.text
    rec = recruited.json()
    assert rec["name"] == "策略大师"
    assert rec["role_type"] == "expert"
    assert rec["scene"] == "finance"
    assert rec["person"] == "林远"
    assert rec["tags"] == ["宏观", "配置"]
    assert rec["market_expert_id"] == expert_id
    assert rec["agent_id"] != source_id

    v1_list_after = (await client.get("/api/agents", headers=peer_auth)).json()
    assert len(v1_list_after) == len(v1_list_before) + 1

    # v2 agents list enriches without changing any v1 key; v1 response has no new keys.
    v2_items = (await client.get("/api/v2/agents", headers=peer_auth)).json()
    v2_by_id = {r["agent_id"]: r for r in v2_items}
    recruited_v2 = v2_by_id[rec["agent_id"]]
    assert recruited_v2["market_expert_id"] == expert_id  # mobile "已安装" join key
    v1_by_id = {r["agent_id"]: r for r in v1_list_after}
    for aid, v2_row in v2_by_id.items():
        assert not (_PROFILE_KEYS - {"market_expert_id"} & set(v1_by_id[aid]))
        _assert_v1_superset(v1_by_id[aid], v2_row)

    # Filter by role_type query.
    assistants_only = await client.get("/api/v2/agents?role_type=assistant", headers=peer_auth)
    assert all(r["role_type"] == "assistant" for r in assistants_only.json())

    # OpenAPI paths carry typed bodies and summaries.
    app = build_app(srv)
    spec = app.openapi()
    assert "/api/v2/agents" in spec["paths"]
    list_op = spec["paths"]["/api/v2/market/experts"]["get"]
    assert list_op["tags"] == ["mobile-v2"]
    assert list_op["summary"]
    create_op = spec["paths"]["/api/v2/market/experts"]["post"]
    assert create_op["tags"] == ["mobile-v2"]
    ref = create_op["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    props = spec["components"]["schemas"][ref.rsplit("/", 1)[-1]]["properties"]
    assert {"name", "slug", "scene", "person", "title", "tags", "source_agent_id"} <= set(props)
    # Both mobile market paths coexist: shared templates and curated catalog.
    assert "/api/v2/experts/published" in spec["paths"]
    assert "/api/v2/agents/{agent_id}/publish-expert" in spec["paths"]
    shared_op = spec["paths"]["/api/v2/experts/published"]["get"]
    assert shared_op["tags"] == ["mobile-v2"]
    assert shared_op["summary"]


async def test_mobile_v2_published_share_recruit_and_market_isolation(
    env: tuple[Any, Any, dict[str, str]],
) -> None:
    """The shared-template path: admin publishes own agent, peers recruit from it."""
    client, srv, admin_auth = env
    peer_auth = await create_user(client, admin_auth, username="m2_shared")

    agents_v1 = (await client.get("/api/agents", headers=admin_auth)).json()
    assert agents_v1, "bootstrap main agent missing"
    source_id = agents_v1[0]["agent_id"]

    # Only admins may publish into the shared market through v2.
    denied = await client.post(
        f"/api/v2/agents/{source_id}/publish-expert",
        headers=peer_auth,
        json={"name": "peer-attempt"},
    )
    assert denied.status_code == 403

    published = await client.post(
        f"/api/v2/agents/{source_id}/publish-expert",
        headers=admin_auth,
        json={
            "name": "策略大师",
            "description": "宏观与资产配置",
            "role_type": "expert",
            "scene": "finance",
            "person": "林远",
            "title": "首席策略师",
            "tags": ["宏观", "配置"],
            "welcome_message": {"zh": "你好，我是策略大师", "en": "Hi, strategist here"},
        },
    )
    assert published.status_code == 201, published.text
    pub = published.json()
    expert_id = pub["id"]
    assert pub["role_type"] == "expert"
    assert pub["scene"] == "finance"
    assert pub["person"] == "林远"
    assert pub["tags"] == ["宏观", "配置"]

    # Shared listing + scene filter + detail.
    shared = await client.get("/api/v2/experts/published", headers=peer_auth)
    assert shared.status_code == 200
    cards = {c["id"]: c for c in shared.json()}
    assert cards[expert_id]["person"] == "林远"
    assert cards[expert_id]["title"] == "首席策略师"
    assert "quick_prompts" in cards[expert_id] and "welcome_message" in cards[expert_id]

    fin_only = await client.get("/api/v2/experts/published?scene=finance", headers=peer_auth)
    assert expert_id in {c["id"] for c in fin_only.json()}
    pr_only = await client.get("/api/v2/experts/published?scene=pr", headers=peer_auth)
    assert expert_id not in {c["id"] for c in pr_only.json()}

    detail = await client.get(f"/api/v2/experts/published/{expert_id}", headers=peer_auth)
    assert detail.status_code == 200
    assert detail.json()["scene"] == "finance"
    assert detail.json()["tags"] == ["宏观", "配置"]

    # One-tap recruit without name; independent instance owned by peer.
    v1_list_before = (await client.get("/api/agents", headers=peer_auth)).json()
    recruited = await client.post(
        f"/api/v2/experts/published/{expert_id}/install",
        headers=peer_auth,
        json={},
    )
    assert recruited.status_code == 201, recruited.text
    rec = recruited.json()
    assert rec["name"] == "策略大师"
    assert rec["role_type"] == "expert"
    assert rec["scene"] == "finance"
    assert rec["person"] == "林远"
    assert rec["tags"] == ["宏观", "配置"]
    assert rec["published_expert_id"] == expert_id
    assert rec["agent_id"] != source_id
    # A shared install is not a curated-market install.
    assert rec["market_expert_id"] is None

    v1_list_after = (await client.get("/api/agents", headers=peer_auth)).json()
    assert len(v1_list_after) == len(v1_list_before) + 1

    # v2 roster enriches without changing any v1 key.
    v2_items = (await client.get("/api/v2/agents", headers=peer_auth)).json()
    v2_by_id = {r["agent_id"]: r for r in v2_items}
    recruited_v2 = v2_by_id[rec["agent_id"]]
    assert recruited_v2["published_expert_id"] == expert_id  # mobile "已招募" join key
    v1_by_id = {r["agent_id"]: r for r in v1_list_after}
    for aid, v2_row in v2_by_id.items():
        assert not (_AGENT_PROFILE_KEYS & set(v1_by_id[aid]))
        _assert_v1_superset(v1_by_id[aid], v2_row)

    # The shared catalog stays isolated from the admin-curated market.
    market = (await client.get("/api/v2/market/experts", headers=peer_auth)).json()
    assert expert_id not in {c["id"] for c in market}

    # Admin can re-snapshot the shared template and edit its mobile profile.
    refreshed = await client.post(
        f"/api/v2/experts/published/{expert_id}/refresh",
        headers=admin_auth,
        json={"scene": "sales", "tags": ["拓客"]},
    )
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["scene"] == "sales"
    assert refreshed.json()["tags"] == ["拓客"]

    # OpenAPI paths carry typed bodies and summaries.
    app = build_app(srv)
    spec = app.openapi()
    v2_publish_op = spec["paths"]["/api/v2/agents/{agent_id}/publish-expert"]["post"]
    assert v2_publish_op["tags"] == ["mobile-v2"]
    assert v2_publish_op["summary"]
    ref = v2_publish_op["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    props = spec["components"]["schemas"][ref.rsplit("/", 1)[-1]]["properties"]
    assert set(props) >= _PUBLISH_PROFILE_KEYS
    install_op = spec["paths"]["/api/v2/experts/published/{expert_id}/install"]["post"]
    assert install_op["tags"] == ["mobile-v2"]
    assert install_op["summary"]


async def test_mobile_v2_patch_from_expert_and_v1_edit_preserves_columns(
    env: tuple[Any, Any, dict[str, str]],
) -> None:
    client, _srv, admin_auth = env
    peer_auth = await create_user(client, admin_auth, username="m2_patcher")

    # Mandatory non-blank name on v2 from-expert (never silently reuses).
    assert (
        await client.post("/api/v2/agents/from-expert/default", headers=admin_auth, json={})
    ).status_code == 422
    assert (
        await client.post(
            "/api/v2/agents/from-expert/default",
            headers=admin_auth,
            json={"name": "   "},
        )
    ).status_code == 422

    first = await client.post(
        "/api/v2/agents/from-expert/default",
        headers=admin_auth,
        json={
            "name": "舆情小助手",
            "role_type": "assistant",
            "scene": "pr",
            "person": "苏晴",
            "title": "公关助理",
            "tags": ["舆情"],
        },
    )
    assert first.status_code == 201, first.text
    agent_id = first.json()["agent_id"]
    assert first.json()["role_type"] == "assistant"
    assert "reused" not in first.json() or not first.json()["reused"]

    second = await client.post(
        "/api/v2/agents/from-expert/default",
        headers=admin_auth,
        json={"name": "舆情小助手二号"},
    )
    assert second.status_code == 201
    assert second.json()["agent_id"] != agent_id
    assert second.json()["role_type"] == "expert"

    # v2 PATCH updates mobile columns without touching config.
    v1_before = (await client.get(f"/api/agents/{agent_id}", headers=admin_auth)).json()
    patched = await client.patch(
        f"/api/v2/agents/{agent_id}",
        headers=admin_auth,
        json={"person": "林晓", "scene": "pr", "tags": ["公关", "快讯"]},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["person"] == "林晓"
    assert patched.json()["tags"] == ["公关", "快讯"]
    assert patched.json()["config"] == v1_before["config"]

    # Non-owner cannot patch.
    forbidden = await client.patch(
        f"/api/v2/agents/{agent_id}",
        headers=peer_auth,
        json={"person": "hijack"},
    )
    assert forbidden.status_code == 403

    # v1 edit (name + full config replacement) must not wipe the 5 new columns.
    v1_patch = await client.patch(
        f"/api/agents/{agent_id}",
        headers=admin_auth,
        json={"name": "舆情小助手改名", "config": v1_before["config"]},
    )
    assert v1_patch.status_code == 200
    assert not (_PROFILE_KEYS - {"market_expert_id"} & set(v1_patch.json()))

    after = (await client.get(f"/api/v2/agents/{agent_id}", headers=admin_auth)).json()
    assert after["name"] == "舆情小助手改名"
    assert after["role_type"] == "assistant"
    assert after["person"] == "林晓"
    assert after["tags"] == ["公关", "快讯"]

    # Clearing fields via v2 PATCH.
    cleared = await client.patch(
        f"/api/v2/agents/{agent_id}",
        headers=admin_auth,
        json={"scene": "", "tags": []},
    )
    assert cleared.status_code == 200
    assert cleared.json()["scene"] is None
    assert cleared.json()["tags"] == []


async def test_v1_share_publish_install_and_refresh_untouched(
    env: tuple[Any, Any, dict[str, str]],
) -> None:
    client, _srv, admin_auth = env
    peer_auth = await create_user(client, admin_auth, username="m2_v1_owner")

    # v1 publish by normal user still allowed and stays outside the v2 market table.
    created = await client.post(
        "/api/agents/from-expert/default",
        headers=peer_auth,
        json={"name": "v1-source"},
    )
    assert created.status_code == 201
    source_id = created.json()["agent_id"]

    pub_v1 = await client.post(
        f"/api/agents/{source_id}/publish-expert",
        headers=peer_auth,
        json={"name": "v1-market-card"},
    )
    assert pub_v1.status_code == 201, pub_v1.text
    assert pub_v1.json()["name"] == "v1-market-card"
    assert "role_type" not in pub_v1.json()
    pub_id = pub_v1.json()["id"]

    # Install via v1 (no inherit flag) leaves instance columns NULL.
    inst_v1 = await client.post(
        f"/api/experts/published/{pub_id}/install",
        headers=peer_auth,
        json={"name": "v1-fork"},
    )
    assert inst_v1.status_code == 201
    fork_id = inst_v1.json()["agent_id"]
    fork_v2 = (await client.get(f"/api/v2/agents/{fork_id}", headers=peer_auth)).json()
    assert fork_v2["role_type"] == "expert"
    assert fork_v2["scene"] is None
    assert fork_v2["market_expert_id"] is None

    # Owner refresh via v1 keeps working.
    refresh_v1 = await client.post(
        f"/api/experts/published/{pub_id}/refresh",
        headers=peer_auth,
        json={"description": "updated by v1"},
    )
    assert refresh_v1.status_code == 200, refresh_v1.text
    # Admin can still set the mobile profile on the shared template through v2.
    refresh_v2 = await client.post(
        f"/api/v2/experts/published/{pub_id}/refresh",
        headers=admin_auth,
        json={"role_type": "assistant", "scene": "sales", "tags": ["拓客"]},
    )
    assert refresh_v2.status_code == 200, refresh_v2.text
    assert refresh_v2.json()["role_type"] == "assistant"
    assert refresh_v2.json()["scene"] == "sales"
    # A later v1 refresh must not wipe the mobile profile.
    refresh_v1_again = await client.post(
        f"/api/experts/published/{pub_id}/refresh",
        headers=peer_auth,
        json={"description": "v1 refresh keeps profile"},
    )
    assert refresh_v1_again.status_code == 200, refresh_v1_again.text
    after_v1 = (await client.get(f"/api/v2/experts/published/{pub_id}", headers=admin_auth)).json()
    assert after_v1["role_type"] == "assistant"
    assert after_v1["scene"] == "sales"
    assert after_v1["tags"] == ["拓客"]

    # v1 share listing and v2 market listing stay isolated.
    v1_list = (await client.get("/api/experts/published", headers=admin_auth)).json()
    assert pub_id in {item["id"] for item in v1_list}
    market = (await client.get("/api/v2/market/experts", headers=peer_auth)).json()
    assert pub_id not in {item["id"] for item in market}
    shared_v2 = (await client.get("/api/v2/experts/published", headers=peer_auth)).json()
    assert pub_id in {item["id"] for item in shared_v2}
