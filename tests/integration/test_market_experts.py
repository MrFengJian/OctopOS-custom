"""Admin-curated market experts: CRUD, snapshot, counting, install and isolation."""

from __future__ import annotations

from typing import Any

from tests.support.auth import create_user

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def _file_body(path: str = "SOUL.md") -> dict[str, str]:
    return {"path": path, "content": f"# {path}\nYou are a market expert.\n"}


async def _create(
    client: Any,
    auth: dict[str, str],
    name: str = "预算专家",
    **overrides: Any,
) -> Any:
    body: dict[str, Any] = {
        "name": name,
        "description": "预算编制与滚动预测",
        "role_type": "expert",
        "scene": "finance",
        "person": "林远",
        "title": "预算顾问",
        "tags": ["预算", "分析"],
        "welcome_message": {"zh": "你好，我是预算专家", "en": "Hi, budget expert here"},
        "quick_prompts": [
            {
                "title": {"zh": "本月预算", "en": "Monthly budget"},
                "description": {"zh": "生成月度预算表", "en": "Build a monthly budget"},
                "prompt": {"zh": "帮我做本月预算", "en": "Help me build this month's budget"},
                "color": "#e8f4ff",
                "icon_name": "zap",
            }
        ],
        "task_examples": {"zh": ["每月预算复盘"], "en": ["Monthly budget review"]},
        "files": [_file_body("SOUL.md")],
        "sort_weight": 0,
    }
    body.update(overrides)
    return await client.post("/api/v2/market/experts", headers=auth, json=body)


async def test_market_experts_admin_crud_listing_and_sort(
    env: tuple[Any, Any, dict[str, str]],
) -> None:
    client, _srv, admin_auth = env
    peer_auth = await create_user(client, admin_auth, username="mkt_peer")

    first = await _create(client, admin_auth, "预算专家", sort_weight=1)
    assert first.status_code == 201, first.text
    e1 = first.json()
    assert e1["name"] == "预算专家"
    assert e1["scene"] == "finance"
    assert e1["person"] == "林远"
    assert e1["title"] == "预算顾问"
    assert e1["tags"] == ["预算", "分析"]
    assert e1["install_count"] == 0
    assert e1["last_installed_at"] is None
    assert e1["sort_weight"] == 1
    assert e1["quick_prompts"][0]["title"]["zh"] == "本月预算"
    assert e1["welcome_message"]["zh"] == "你好，我是预算专家"
    assert e1["icon_url"] == "/experts/avatars/default.svg"

    second = await _create(
        client,
        admin_auth,
        "智能办公助手",
        description="会议纪要与待办",
        role_type="assistant",
        scene="ai",
        person="小纪",
        title="办公助理",
        tags=["纪要", "待办"],
        sort_weight=9,
        files=[_file_body("AGENTS.md")],
    )
    assert second.status_code == 201, second.text
    e2 = second.json()

    third = await _create(
        client,
        admin_auth,
        "财务风控专家",
        description="风险识别",
        scene="finance",
        sort_weight=0,
        quick_prompts=None,
        files=None,
        task_examples=None,
    )
    assert third.status_code == 201, third.text
    e3 = third.json()

    # Default sort respects sort_weight, then install_count.
    listed = await client.get("/api/v2/market/experts", headers=peer_auth)
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()] == [e2["id"], e1["id"], e3["id"]]

    # Scene filter and keyword search.
    finance = await client.get("/api/v2/market/experts?scene=finance", headers=peer_auth)
    assert {item["id"] for item in finance.json()} == {e1["id"], e3["id"]}
    pr = await client.get("/api/v2/market/experts?scene=pr", headers=peer_auth)
    assert pr.json() == []
    searched = await client.get(
        "/api/v2/market/experts?q=%E4%BC%9A%E8%AE%AE%E7%BA%AA%E8%A6%81", headers=peer_auth
    )
    assert [item["id"] for item in searched.json()] == [e2["id"]]
    tag_search = await client.get("/api/v2/market/experts?q=%E5%BE%85%E5%8A%9E", headers=peer_auth)
    assert [item["id"] for item in tag_search.json()] == [e2["id"]]

    # Detail exposes snapshot file inventory and prompt text.
    detail = await client.get(f"/api/v2/market/experts/{e1['id']}", headers=peer_auth)
    assert detail.status_code == 200, detail.text
    detail_json = detail.json()
    assert "SOUL.md" in detail_json["file_contents"]
    assert detail_json["file_contents"]["SOUL.md"] == _file_body()["content"]
    assert "manifest.json" in detail_json["files"]
    assert "SOUL.md" in detail_json["files"]

    # Non-admin cannot create, update, upload avatar or delete.
    denied_create = await _create(client, peer_auth, "peer expert")
    assert denied_create.status_code == 403
    denied_patch = await client.patch(
        f"/api/v2/market/experts/{e1['id']}", headers=peer_auth, json={"name": "x"}
    )
    assert denied_patch.status_code == 403
    denied_delete = await client.delete(f"/api/v2/market/experts/{e1['id']}", headers=peer_auth)
    assert denied_delete.status_code == 403
    denied_avatar = await client.post(
        f"/api/v2/market/experts/{e1['id']}/avatar",
        headers=peer_auth,
        files={"file": ("a.png", PNG_BYTES, "image/png")},
    )
    assert denied_avatar.status_code == 403

    # Duplicate slug conflicts.
    dup1 = await _create(client, admin_auth, "唯一专家", slug="unique-slug")
    assert dup1.status_code == 201, dup1.text
    dup2 = await _create(client, admin_auth, "重复标识", slug="unique-slug")
    assert dup2.status_code == 409, dup2.text
    assert dup2.json()["error"]["code"] == "MARKET_EXPERT_SLUG_TAKEN"

    # PATCH: update profile, clear welcome/quick prompts/task examples, replace files.
    patched = await client.patch(
        f"/api/v2/market/experts/{e1['id']}",
        headers=admin_auth,
        json={
            "name": "预算专家 Pro",
            "description": "预算与预测",
            "scene": "sales",
            "tags": ["增长"],
            "sort_weight": 20,
            "welcome_message": None,
            "quick_prompts": None,
            "task_examples": None,
            "files": [_file_body("IDENTITY.md")],
        },
    )
    assert patched.status_code == 200, patched.text
    patched_json = patched.json()
    assert patched_json["name"] == "预算专家 Pro"
    assert patched_json["scene"] == "sales"
    assert patched_json["tags"] == ["增长"]
    assert patched_json["sort_weight"] == 20
    assert patched_json["welcome_message"]["zh"] == ""
    assert patched_json["quick_prompts"] == []
    patched_detail = (
        await client.get(f"/api/v2/market/experts/{e1['id']}", headers=admin_auth)
    ).json()
    assert patched_detail["file_contents"] == {"IDENTITY.md": _file_body("IDENTITY.md")["content"]}
    assert "task_examples" not in patched_detail

    # Default sort now puts weight 20 first.
    listed_again = await client.get("/api/v2/market/experts", headers=peer_auth)
    assert listed_again.json()[0]["id"] == e1["id"]

    # Slug conflict on PATCH returns 409.
    conflict = await client.patch(
        f"/api/v2/market/experts/{e1['id']}",
        headers=admin_auth,
        json={"slug": "unique-slug"},
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"]["code"] == "MARKET_EXPERT_SLUG_TAKEN"

    # Unsupported prompt file path -> 400 MARKET_EXPERT_BAD_REQUEST.
    bad_file = await client.patch(
        f"/api/v2/market/experts/{e1['id']}",
        headers=admin_auth,
        json={"files": [{"path": "skills/x/SKILL.md", "content": "x"}]},
    )
    assert bad_file.status_code == 400, bad_file.text
    assert bad_file.json()["error"]["code"] == "MARKET_EXPERT_BAD_REQUEST"

    # Blank name on PATCH -> 400.
    blank = await client.patch(
        f"/api/v2/market/experts/{e1['id']}",
        headers=admin_auth,
        json={"name": "   "},
    )
    assert blank.status_code == 400, blank.text


async def test_market_experts_avatar_upload_and_etag(
    env: tuple[Any, Any, dict[str, str]],
) -> None:
    client, _srv, admin_auth = env
    peer_auth = await create_user(client, admin_auth, username="mkt_avatar")

    created = await _create(client, admin_auth, "头像专家")
    assert created.status_code == 201, created.text
    expert_id = created.json()["id"]

    missing = await client.get(f"/api/v2/market/experts/{expert_id}/avatar", headers=peer_auth)
    assert missing.status_code == 404

    uploaded = await client.post(
        f"/api/v2/market/experts/{expert_id}/avatar",
        headers=admin_auth,
        files={"file": ("avatar.png", PNG_BYTES, "image/png")},
    )
    assert uploaded.status_code == 200, uploaded.text
    assert uploaded.json()["icon_url"] == f"/api/v2/market/experts/{expert_id}/avatar"

    fetched = await client.get(f"/api/v2/market/experts/{expert_id}/avatar", headers=peer_auth)
    assert fetched.status_code == 200
    assert fetched.content == PNG_BYTES
    etag = fetched.headers["etag"]
    assert etag

    cached = await client.get(
        f"/api/v2/market/experts/{expert_id}/avatar",
        headers={**peer_auth, "If-None-Match": etag},
    )
    assert cached.status_code == 304

    invalid = await client.post(
        f"/api/v2/market/experts/{expert_id}/avatar",
        headers=admin_auth,
        files={"file": ("bad.txt", b"not an image", "text/plain")},
    )
    assert invalid.status_code in (400, 422)


async def test_market_experts_list_from_owned_agent_snapshot(
    env: tuple[Any, Any, dict[str, str]],
) -> None:
    client, _srv, admin_auth = env
    agents = (await client.get("/api/agents", headers=admin_auth)).json()
    assert agents
    source_id = agents[0]["agent_id"]

    created = await client.post(
        "/api/v2/market/experts",
        headers=admin_auth,
        json={
            "name": "从本人专家上架",
            "description": "快照描述",
            "source_agent_id": source_id,
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["source_agent_id"] == source_id
    detail = (await client.get(f"/api/v2/market/experts/{body['id']}", headers=admin_auth)).json()
    assert "manifest.json" in detail["files"]
    assert "SOUL.md" in detail["files"] or "IDENTITY.md" in detail["files"]

    # Another admin cannot list an agent owned by a different admin.
    other_admin_auth = await create_user(client, admin_auth, username="mkt_admin2", role="admin")
    foreign = await client.post(
        "/api/v2/market/experts",
        headers=other_admin_auth,
        json={"name": "跨管理员上架", "source_agent_id": source_id},
    )
    assert foreign.status_code == 403, foreign.text


async def test_market_experts_install_counting_delete_and_isolation(
    env: tuple[Any, Any, dict[str, str]],
) -> None:
    client, _srv, admin_auth = env
    peer_auth = await create_user(client, admin_auth, username="mkt_recruiter")

    created = await _create(client, admin_auth, "策略大师", scene="finance")
    assert created.status_code == 201, created.text
    expert = created.json()
    expert_id = expert["id"]
    updated_at_before = expert["updated_at"]

    # First one-tap recruit inherits profile, files and quick prompts.
    first = await client.post(
        f"/api/v2/market/experts/{expert_id}/install", headers=peer_auth, json={}
    )
    assert first.status_code == 201, first.text
    rec = first.json()
    assert rec["name"] == "策略大师"
    assert rec["market_expert_id"] == expert_id
    assert rec["bootstrap_pending"] is False
    assert rec["role_type"] == "expert"
    assert rec["scene"] == "finance"
    assert rec["person"] == "林远"
    assert rec["title"] == "预算顾问"
    assert rec["tags"] == ["预算", "分析"]
    agent_id = rec["agent_id"]

    # Installed workspace is pre-bootstrapped so SOUL.md governs the first reply
    # instead of the generic BOOTSTRAP.md onboarding script.
    workspace = _srv.paths.agent_workspace(agent_id)
    assert (workspace / ".octop" / ".bootstrapped").is_file()
    assert (workspace / "BOOTSTRAP.md").read_text(encoding="utf-8") == ""
    assert "You are a market expert." in (workspace / "SOUL.md").read_text(encoding="utf-8")

    # Agent row stores market_expert_id; v1 payload stays untouched.
    v2_agent = (await client.get(f"/api/v2/agents/{agent_id}", headers=peer_auth)).json()
    assert v2_agent["market_expert_id"] == expert_id
    v1_agent = (await client.get(f"/api/agents/{agent_id}", headers=peer_auth)).json()
    assert "market_expert_id" not in v1_agent
    assert "role_type" not in v1_agent
    v2_list = (await client.get("/api/v2/agents", headers=peer_auth)).json()
    assert any(row["market_expert_id"] == expert_id for row in v2_list)

    # Install count increments without changing content updated_at.
    after_one = (await client.get(f"/api/v2/market/experts/{expert_id}", headers=peer_auth)).json()
    assert after_one["install_count"] == 1
    assert after_one["last_installed_at"] is not None
    assert after_one["updated_at"] == updated_at_before

    # Second recruit without name gets a numeric suffix.
    second = await client.post(
        f"/api/v2/market/experts/{expert_id}/install", headers=peer_auth, json={}
    )
    assert second.status_code == 201, second.text
    assert second.json()["name"] == "策略大师 2"
    assert second.json()["agent_id"] != agent_id

    # Hot sort ranks the most-installed expert first.
    hot = await client.get("/api/v2/market/experts?sort=hot", headers=peer_auth)
    assert hot.json()[0]["id"] == expert_id

    # Missing expert -> 404 MARKET_EXPERT_NOT_FOUND.
    missing = await client.post(
        "/api/v2/market/experts/mkt-missing/install", headers=peer_auth, json={}
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "MARKET_EXPERT_NOT_FOUND"

    # Delete physically removes the listing; installed agents remain.
    deleted = await client.delete(f"/api/v2/market/experts/{expert_id}", headers=admin_auth)
    assert deleted.status_code == 200, deleted.text
    assert deleted.json() == {"deleted": True, "id": expert_id}
    gone = await client.get(f"/api/v2/market/experts/{expert_id}", headers=peer_auth)
    assert gone.status_code == 404
    gone_install = await client.post(
        f"/api/v2/market/experts/{expert_id}/install", headers=peer_auth, json={}
    )
    assert gone_install.status_code == 404
    still_there = await client.get(f"/api/v2/agents/{agent_id}", headers=peer_auth)
    assert still_there.status_code == 200


async def test_v2_share_path_restored_and_isolated_from_curated_market(
    env: tuple[Any, Any, dict[str, str]],
) -> None:
    client, _srv, admin_auth = env
    peer_auth = await create_user(client, admin_auth, username="mkt_legacy")

    # The v2 shared-template path is live again.
    shared_list = await client.get("/api/v2/experts/published", headers=admin_auth)
    assert shared_list.status_code == 200

    # v1 share publish/install still works for normal users.
    created_agent = await client.post(
        "/api/agents/from-expert/default", headers=peer_auth, json={"name": "分享源"}
    )
    assert created_agent.status_code == 201, created_agent.text
    source_id = created_agent.json()["agent_id"]
    published = await client.post(
        f"/api/agents/{source_id}/publish-expert",
        headers=peer_auth,
        json={"name": "用户分享模板", "description": "v1 share"},
    )
    assert published.status_code == 201, published.text
    published_id = published.json()["id"]

    # The v1 template shows up in the v2 shared listing as well.
    v2_shared = await client.get("/api/v2/experts/published", headers=admin_auth)
    assert published_id in {item["id"] for item in v2_shared.json()}

    # An admin can attach the mobile profile to it through the v2 refresh route.
    refreshed = await client.post(
        f"/api/v2/experts/published/{published_id}/refresh",
        headers=admin_auth,
        json={"scene": "finance", "tags": ["预算"]},
    )
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["scene"] == "finance"
    assert refreshed.json()["tags"] == ["预算"]

    # v2 install creates a private instance for the caller.
    installed_v2 = await client.post(
        f"/api/v2/experts/published/{published_id}/install",
        headers=admin_auth,
        json={"name": "v2 fork"},
    )
    assert installed_v2.status_code == 201, installed_v2.text
    assert installed_v2.json()["published_expert_id"] == published_id

    # v1 install keeps working too.
    installed = await client.post(
        f"/api/experts/published/{published_id}/install",
        headers=admin_auth,
        json={"name": "v1 fork"},
    )
    assert installed.status_code == 201, installed.text

    # Admin-curated market remains isolated from the user-share listing.
    market = await client.get("/api/v2/market/experts", headers=peer_auth)
    assert market.status_code == 200
    assert published_id not in {item["id"] for item in market.json()}
