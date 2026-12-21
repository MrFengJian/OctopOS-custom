"""Integration tests for the light-app HTTP API and sharing ACL."""

from __future__ import annotations

import io
import json
import zipfile
from dataclasses import replace

import httpx
import openpyxl
import pytest
from langchain_core.messages import AIMessage

from octop.config import GameConfig
from octop.infra.apps import capabilities as app_capabilities
from octop.infra.apps.game_sessions import create_game_token
from octop.infra.apps.service import AppService, ServiceMediaStream
from octop.infra.apps.wiring import build_app_service
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.server import OctopServer

COLUMNS: list[dict[str, object]] = [
    {"name": "title", "type": "string", "required": True},
    {"name": "status", "type": "enum", "values": ["new", "done"]},
]


def _service(srv: OctopServer) -> AppService:
    assert srv.services is not None
    assert srv.app_runtime is not None
    return build_app_service(
        repos=srv.services.repos,
        workspaces=srv.app_runtime.agent_registry,
    )


async def _create_app(
    srv: OctopServer,
    agent_id: str,
    username: str,
    *,
    capabilities: list[str] | None = None,
    columns: list[dict[str, object]] | None = None,
) -> str:
    assert srv.services is not None
    owner = srv.services.user_repo.get_by_username(username)
    assert owner is not None
    row = await _service(srv).create(
        agent_id=agent_id,
        owner_user_id=owner.id,
        name="Tracker",
        description="things",
        columns=columns or COLUMNS,
        capabilities=capabilities,
    )
    return row.app_id


async def test_owner_app_flow(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    r = await client.get("/api/apps", headers=alice_auth)
    assert r.status_code == 200
    apps = r.json()["apps"]
    assert [item["app_id"] for item in apps] == [app_id]
    assert apps[0]["permission"] == "edit_structure"
    assert apps[0]["owner_username"] == "alice"
    assert apps[0]["has_html"] is False
    assert apps[0]["html_bytes"] == 0
    assert apps[0]["data_bytes"] == 0

    r = await client.get(f"/api/apps/{app_id}/files", headers=alice_auth)
    assert r.status_code == 200
    files = {item["name"]: item for item in r.json()["files"]}
    assert set(files) == {"app.html", "schema.json", "manifest.json", "widget.json"}
    assert "data.csv" not in files

    r = await client.get(f"/api/apps/{app_id}", headers=alice_auth)
    assert r.status_code == 200
    detail = r.json()
    assert detail["name"] == "Tracker"
    # The access kernel calls the creator "owner"; the API contract exposes
    # that as edit_structure so the dashboard enables management controls.
    assert detail["permission"] == "edit_structure"
    assert detail["has_html"] is False
    assert [col["name"] for col in detail["columns"]] == ["title", "status"]
    assert [item["table_key"] for item in detail["tables"]] == ["main"]
    assert detail["tables"][0]["is_main"] is True
    assert [col["name"] for col in detail["tables"][0]["columns"]] == ["title", "status"]

    r = await client.get(f"/api/apps/{app_id}/tables", headers=alice_auth)
    assert r.status_code == 200
    assert [item["table_key"] for item in r.json()["tables"]] == ["main"]

    r = await client.get(f"/api/apps/{app_id}/html", headers=alice_auth)
    assert r.status_code == 200
    assert r.text == ""

    await _service(srv).write_html(_service(srv).get(app_id), "<h1>Hi</h1>")
    r = await client.get("/api/apps", headers=alice_auth)
    assert r.json()["apps"][0]["has_html"] is True
    assert r.json()["apps"][0]["html_bytes"] == len("<h1>Hi</h1>")

    r = await client.get(f"/api/apps/{app_id}/html", headers=alice_auth)
    assert r.status_code == 200
    assert r.text == "<h1>Hi</h1>"
    assert r.headers["content-type"].startswith("text/html")
    assert r.headers["content-security-policy"] == "sandbox"
    assert r.headers["x-content-type-options"] == "nosniff"

    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=alice_auth,
        json={"row": {"title": "A", "status": "new"}},
    )
    assert r.status_code == 200
    appended = r.json()
    assert appended["row_index"] == 0
    assert appended["row"] == {"title": "A", "status": "new"}
    assert appended["table"] == "main"
    assert appended["row_id"].startswith("row_")
    assert appended["version"] == 1

    r = await client.get(f"/api/apps/{app_id}/rows?limit=10", headers=alice_auth)
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 1
    assert body["table"] == "main"
    assert body["rows"] == [{"title": "A", "status": "new"}]

    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=alice_auth,
        json={"row": {"title": "B", "nope": "1"}},
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "APP_ROW_INVALID"

    r = await client.patch(
        f"/api/apps/{app_id}",
        headers=alice_auth,
        json={"name": "Renamed", "description": ""},
    )
    assert r.status_code == 200
    assert r.json()["name"] == "Renamed"
    assert r.json()["description"] == ""
    assert r.json()["permission"] == "edit_structure"

    r = await client.delete(f"/api/apps/{app_id}", headers=alice_auth)
    assert r.status_code == 200
    assert r.json() == {"deleted": app_id}
    r = await client.get(f"/api/apps/{app_id}", headers=alice_auth)
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "APP_NOT_FOUND"


async def test_sharing_grants_view_then_edit_data(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    r = await client.get("/api/apps", headers=bob_auth)
    assert r.json()["apps"] == []
    for r in (
        await client.get(f"/api/apps/{app_id}", headers=bob_auth),
        await client.get(f"/api/apps/{app_id}/tables", headers=bob_auth),
        await client.get(f"/api/apps/{app_id}/rows", headers=bob_auth),
        await client.get(f"/api/apps/{app_id}/shares", headers=bob_auth),
        await client.post(
            f"/api/apps/{app_id}/rows",
            headers=bob_auth,
            json={"row": {"title": "B"}},
        ),
    ):
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "APP_FORBIDDEN"

    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "view"}]},
    )
    assert r.status_code == 200
    shares = r.json()["shares"]
    assert [(s["username"], s["permission"]) for s in shares] == [("bob", "view")]

    r = await client.get("/api/apps", headers=bob_auth)
    assert [(item["app_id"], item["permission"]) for item in r.json()["apps"]] == [(app_id, "view")]
    r = await client.get(f"/api/apps/{app_id}", headers=bob_auth)
    assert r.status_code == 200
    r = await client.get(f"/api/apps/{app_id}/rows", headers=bob_auth)
    assert r.status_code == 200
    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=bob_auth,
        json={"row": {"title": "B"}},
    )
    assert r.status_code == 403
    r = await client.patch(f"/api/apps/{app_id}", headers=bob_auth, json={"name": "B"})
    assert r.status_code == 403

    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "edit_data"}]},
    )
    assert r.status_code == 200
    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=bob_auth,
        json={"row": {"title": "B"}},
    )
    assert r.status_code == 200
    assert r.json()["row_index"] == 0
    r = await client.get(f"/api/apps/{app_id}/rows", headers=bob_auth)
    assert r.json()["total"] == 1

    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": []},
    )
    assert r.json()["shares"] == []
    r = await client.get(f"/api/apps/{app_id}", headers=bob_auth)
    assert r.status_code == 403


async def test_edit_structure_collaborator_cannot_manage_or_publish(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    """edit_structure is schema/data editing, not co-ownership."""
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "edit_structure"}]},
    )
    assert r.status_code == 200

    # The collaborator can still edit data.
    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=bob_auth,
        json={"row": {"title": "B"}},
    )
    assert r.status_code == 200

    attempts: list[tuple[str, str, dict[str, object] | None]] = [
        ("GET", f"/api/apps/{app_id}/shares", None),
        ("GET", f"/api/apps/{app_id}/backup", None),
        ("PUT", f"/api/apps/{app_id}/shares", {"shares": []}),
        ("PUT", f"/api/apps/{app_id}/capabilities", {"capabilities": []}),
        ("PATCH", f"/api/apps/{app_id}/tables/main", {"public_visible": False}),
        ("POST", f"/api/apps/{app_id}/publication", {"ttl_days": 0}),
        ("DELETE", f"/api/apps/{app_id}/publication", None),
        ("POST", f"/api/apps/{app_id}/transfer", {"agent_id": agent_id}),
        ("DELETE", f"/api/apps/{app_id}", None),
    ]
    for method, path, payload in attempts:
        r = await client.request(
            method,
            path,
            headers=bob_auth,
            json=payload,
        )
        assert r.status_code == 403, (method, path, r.text)
        assert r.json()["error"]["code"] == "APP_FORBIDDEN"

    # The app still exists and remains usable by the owner.
    r = await client.get(f"/api/apps/{app_id}", headers=alice_auth)
    assert r.status_code == 200


async def test_multi_table_rows_endpoints(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    service = _service(srv)
    await service.create_table(
        service.get(app_id),
        table_key="orders",
        label="Orders",
        columns=[{"name": "item", "type": "string", "required": True}],
    )

    r = await client.get(f"/api/apps/{app_id}/tables", headers=alice_auth)
    assert r.status_code == 200
    tables = r.json()["tables"]
    assert [item["table_key"] for item in tables] == ["main", "orders"]
    assert tables[1]["label"] == "Orders"
    assert tables[1]["is_main"] is False
    assert [col["name"] for col in tables[1]["columns"]] == ["item"]

    r = await client.get(f"/api/apps/{app_id}", headers=alice_auth)
    assert [item["table_key"] for item in r.json()["tables"]] == ["main", "orders"]

    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=alice_auth,
        json={"row": {"item": "cup"}, "table": "orders"},
    )
    assert r.status_code == 200
    assert r.json()["table"] == "orders"

    r = await client.get(f"/api/apps/{app_id}/rows?table=orders", headers=alice_auth)
    body = r.json()
    assert body["table"] == "orders"
    assert body["total"] == 1
    assert body["rows"] == [{"item": "cup"}]

    r = await client.get(f"/api/apps/{app_id}/rows", headers=alice_auth)
    assert r.json()["total"] == 0

    # The card counter aggregates every table.
    r = await client.get("/api/apps", headers=alice_auth)
    assert r.json()["apps"][0]["row_count"] == 1

    r = await client.get(f"/api/apps/{app_id}/rows?table=nope", headers=alice_auth)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "APP_SCHEMA_INVALID"


async def test_data_version_endpoint_tracks_writes(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    r = await client.get(f"/api/apps/{app_id}/data-version", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert r.json()["tables"] == [{"table_key": "main", "data_version": 0, "row_count": 0}]

    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=alice_auth,
        json={"row": {"title": "A", "status": "new"}},
    )
    assert r.status_code == 200, r.text
    r = await client.get(f"/api/apps/{app_id}/data-version", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert r.json()["tables"][0]["data_version"] >= 1
    assert r.json()["tables"][0]["row_count"] == 1

    service = _service(srv)
    await service.create_table(
        service.get(app_id),
        table_key="orders",
        columns=[{"name": "item", "type": "string"}],
    )
    r = await client.get(f"/api/apps/{app_id}/data-version", headers=alice_auth)
    assert r.status_code == 200, r.text
    versions = {item["table_key"]: item for item in r.json()["tables"]}
    assert set(versions) == {"main", "orders"}
    assert versions["orders"]["data_version"] == 0

    # View permission is enough; outsiders see nothing.
    r = await client.get(f"/api/apps/{app_id}/data-version", headers=bob_auth)
    assert r.status_code == 403
    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "view"}]},
    )
    assert r.status_code == 200, r.text
    r = await client.get(f"/api/apps/{app_id}/data-version", headers=bob_auth)
    assert r.status_code == 200, r.text


async def test_share_validation(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    for shares in (
        [{"username": "nobody", "permission": "view"}],
        [{"username": "bob", "permission": "view"}, {"username": "bob", "permission": "view"}],
        [{"username": "alice", "permission": "view"}],
    ):
        r = await client.put(
            f"/api/apps/{app_id}/shares",
            headers=alice_auth,
            json={"shares": shares},
        )
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "APP_SHARE_INVALID"


async def test_unknown_app_returns_404(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, _srv, alice_auth, _bob_auth, _agent_id = env_alice_bob_agent
    for app_id in ("app_nope", "not-an-app"):
        r = await client.get(f"/api/apps/{app_id}", headers=alice_auth)
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "APP_NOT_FOUND"


async def test_assistant_history_acl_and_guards(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    # History starts empty and is per-user, oldest first.
    r = await client.get(f"/api/apps/{app_id}/assistant/history", headers=alice_auth)
    assert r.status_code == 200
    assert r.json() == {"messages": []}

    # Non-viewers cannot reach the assistant endpoints.
    r = await client.get(f"/api/apps/{app_id}/assistant/history", headers=bob_auth)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "APP_FORBIDDEN"
    r = await client.post(
        f"/api/apps/{app_id}/assistant", headers=bob_auth, json={"question": "hi"}
    )
    assert r.status_code == 403

    # Empty (whitespace-only) questions are rejected with 400.
    r = await client.post(
        f"/api/apps/{app_id}/assistant", headers=alice_auth, json={"question": "   "}
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "APP_QUESTION_INVALID"

    # Asking streams the scripted answer as SSE frames and records history.
    assert srv.services is not None
    alice = srv.services.user_repo.get_by_username("alice")
    assert alice is not None
    agent = srv.app_runtime.agent_registry.get_agent(agent_id)
    agent._assistant_llm.script = [
        AIMessage(
            content="There are 3 rows.",
            usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        )
    ]
    r = await client.post(
        f"/api/apps/{app_id}/assistant", headers=alice_auth, json={"question": "how many rows?"}
    )
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    events = [
        json.loads(block.split("data: ", 1)[1]) for block in r.text.strip().split("\n\n") if block
    ]
    assert [event["type"] for event in events] == ["token", "done"]
    assert "".join(event.get("text", "") for event in events) == "There are 3 rows."
    assert events[-1]["input_tokens"] == 10

    r = await client.get(f"/api/apps/{app_id}/assistant/history", headers=alice_auth)
    assert r.status_code == 200
    messages = r.json()["messages"]
    assert [(m["role"], m["content"]) for m in messages] == [
        ("user", "how many rows?"),
        ("assistant", "There are 3 rows."),
    ]

    # Seeded history is returned oldest-first for its owner only.
    repo = srv.services.light_app_repo
    repo.add_assistant_message(app_id, alice.id, role="user", content="how many?")
    repo.add_assistant_message(app_id, alice.id, role="assistant", content="3 rows")
    r = await client.get(f"/api/apps/{app_id}/assistant/history", headers=alice_auth)
    assert r.status_code == 200
    messages = r.json()["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant"]
    assert [m["content"] for m in messages] == [
        "how many rows?",
        "There are 3 rows.",
        "how many?",
        "3 rows",
    ]
    assert all(m["created_at"] > 0 for m in messages)


async def test_capabilities_api_and_legacy_default(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    r = await client.get(f"/api/apps/{app_id}", headers=alice_auth)
    assert r.status_code == 200, r.text
    granted = set(r.json()["capabilities"])
    assert app_capabilities.CAP_DATA_READ in granted
    assert app_capabilities.CAP_AI_GENERATE not in granted

    r = await client.put(
        f"/api/apps/{app_id}/capabilities",
        headers=alice_auth,
        json={
            "capabilities": [
                app_capabilities.CAP_DATA_READ,
                app_capabilities.CAP_AI_GENERATE,
            ]
        },
    )
    assert r.status_code == 200, r.text
    assert set(r.json()["capabilities"]) == {
        app_capabilities.CAP_DATA_READ,
        app_capabilities.CAP_AI_GENERATE,
    }

    r = await client.put(
        f"/api/apps/{app_id}/capabilities",
        headers=bob_auth,
        json={"capabilities": []},
    )
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "APP_FORBIDDEN"

    r = await client.put(
        f"/api/apps/{app_id}/capabilities",
        headers=alice_auth,
        json={"capabilities": ["not.a.capability"]},
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "APP_CAPABILITY_INVALID"

    # A row from before the manifest existed keeps every R1 capability, but not
    # capabilities added later.
    assert srv.services is not None
    srv.services.light_app_repo.set_capabilities(app_id, "")
    r = await client.get(f"/api/apps/{app_id}", headers=alice_auth)
    assert set(r.json()["capabilities"]) == set(app_capabilities.LEGACY_CAPABILITIES)


async def test_generate_acl_and_output(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    # New apps do not grant the AI-generation capability by default.
    r = await client.post(f"/api/apps/{app_id}/generate", headers=alice_auth, json={"prompt": "hi"})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "APP_CAPABILITY_DENIED"

    service = _service(srv)
    service.set_capabilities(
        service.get(app_id),
        app_capabilities.ALL_CAPABILITIES,
    )

    # Generation follows the app's view permission.
    r = await client.post(f"/api/apps/{app_id}/generate", headers=bob_auth, json={"prompt": "hi"})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "APP_FORBIDDEN"

    # Whitespace-only prompts are rejected before the model is called.
    r = await client.post(
        f"/api/apps/{app_id}/generate", headers=alice_auth, json={"prompt": "   "}
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "APP_PROMPT_INVALID"

    # A valid prompt returns one non-streaming JSON body and bills usage.
    assert srv.app_runtime is not None
    agent = srv.app_runtime.agent_registry.get_agent(agent_id)
    agent._assistant_llm.script = [
        AIMessage(
            content="A concise answer.",
            usage_metadata={"input_tokens": 10, "output_tokens": 4, "total_tokens": 14},
        )
    ]
    r = await client.post(
        f"/api/apps/{app_id}/generate",
        headers=alice_auth,
        json={"prompt": "summarize", "system": "Be terse"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["text"] == "A concise answer."
    assert body["model"] == "fake-model"
    assert body["input_tokens"] == 10
    assert body["output_tokens"] == 4


async def _upload_import_file(
    client: httpx.AsyncClient,
    auth: dict[str, str],
    app_id: str,
    content: bytes = b"title,qty,status\ncup,3,new\npen,1,done\n",
    filename: str = "items.csv",
) -> str:
    r = await client.post(
        f"/api/apps/{app_id}/upload",
        headers=auth,
        files={"file": (filename, content, "text/csv")},
    )
    assert r.status_code == 200, r.text
    return r.json()["path"]


async def test_upload_and_import_flow(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    path = await _upload_import_file(client, alice_auth, app_id)
    assert path.startswith("inbound/imports/")

    r = await client.post(
        f"/api/apps/{app_id}/tables/main/import",
        headers=alice_auth,
        json={"kind": "upload", "path": path, "mode": "append"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["table"], body["imported"], body["skipped"]) == ("main", 2, 0)
    assert body["errors"] == []

    # Appending the same file again duplicates rows (no dedup for manual imports).
    r = await client.post(
        f"/api/apps/{app_id}/tables/main/import",
        headers=alice_auth,
        json={"kind": "upload", "path": path, "mode": "append"},
    )
    assert r.json()["imported"] == 2

    r = await client.get(f"/api/apps/{app_id}/rows", headers=alice_auth)
    assert r.json()["total"] == 4

    # Replace wipes the previous rows and honors validation skips.
    path2 = await _upload_import_file(
        client,
        alice_auth,
        app_id,
        content=b"title,status\nbox,done\nbad,pending\n",
    )
    r = await client.post(
        f"/api/apps/{app_id}/tables/main/import",
        headers=alice_auth,
        json={"kind": "upload", "path": path2, "mode": "replace"},
    )
    assert r.status_code == 200
    body = r.json()
    assert (body["imported"], body["skipped"]) == (1, 1)
    r = await client.get(f"/api/apps/{app_id}/rows", headers=alice_auth)
    assert r.json()["total"] == 1

    # Guards: unknown table, hidden path, unsupported mode payload.
    r = await client.post(
        f"/api/apps/{app_id}/tables/nope/import",
        headers=alice_auth,
        json={"kind": "upload", "path": path},
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "APP_SCHEMA_INVALID"
    r = await client.post(
        f"/api/apps/{app_id}/tables/main/import",
        headers=alice_auth,
        json={"kind": "workspace_file", "path": ".octop/auth/tokens.json"},
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "APP_ROW_INVALID"


async def test_import_permissions(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    path = await _upload_import_file(client, alice_auth, app_id)
    import_url = f"/api/apps/{app_id}/tables/main/import"

    # No share: everything 403.
    r = await client.post(import_url, headers=bob_auth, json={"kind": "upload", "path": path})
    assert r.status_code == 403

    # view: cannot upload or import.
    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "view"}]},
    )
    assert r.status_code == 200
    r = await client.post(
        f"/api/apps/{app_id}/upload",
        headers=bob_auth,
        files={"file": ("a.csv", b"title\nx\n", "text/csv")},
    )
    assert r.status_code == 403
    r = await client.post(import_url, headers=bob_auth, json={"kind": "upload", "path": path})
    assert r.status_code == 403

    # edit_data: can upload and append-import, but not replace or workspace_file.
    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "edit_data"}]},
    )
    assert r.status_code == 200
    bob_path = await _upload_import_file(client, bob_auth, app_id)
    r = await client.post(import_url, headers=bob_auth, json={"kind": "upload", "path": bob_path})
    assert r.status_code == 200
    r = await client.post(
        import_url,
        headers=bob_auth,
        json={"kind": "upload", "path": bob_path, "mode": "replace"},
    )
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "APP_FORBIDDEN"
    r = await client.post(
        import_url,
        headers=bob_auth,
        json={"kind": "workspace_file", "path": "inbound/imports/x.csv"},
    )
    assert r.status_code == 403


async def test_sources_lifecycle_and_permissions(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from octop.infra.connectors.service import ConnectorService
    from octop.infra.db.repos.secrets import SecretRepo
    from octop.infra.db.repos.settings import SettingsRepo

    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    assert srv.services is not None

    # A gateway connector instance owned by alice (run uses its stored creds).
    repo = srv.services.repos.connector_repo
    repo.create(
        instance_id="conn1",
        user_id=srv.services.user_repo.get_by_username("alice").id,  # type: ignore[union-attr]
        kind="baidu-map",
        display_name="Map",
        mcp_server_name="baidu_map__conn1",
    )
    ConnectorService(
        repo=repo,
        secret_repo=SecretRepo(srv.services.db),
        settings_repo=SettingsRepo(srv.services.db),
        config=srv.services.config,
    ).encrypt_and_store(instance_id="conn1", payload={"api_key": "map-key"})
    monkeypatch.setattr(
        "octop.infra.apps.sources.mcp_tools_for_kind",
        lambda kind: [
            {"name": "map_search", "description": "Search", "inputSchema": {"type": "object"}},
        ],
    )

    # Empty list initially.
    r = await client.get(f"/api/apps/{app_id}/sources", headers=alice_auth)
    assert r.status_code == 200
    assert r.json()["sources"] == []

    # Tool listing for the binding dialog.
    r = await client.get(
        f"/api/apps/{app_id}/source-tools", headers=alice_auth, params={"instance_id": "conn1"}
    )
    assert r.status_code == 200, r.text
    tools = r.json()["tools"]
    assert [t["name"] for t in tools] == ["map_search"]
    assert tools[0]["read_only"] is True
    assert tools[0]["input_schema"] == {"type": "object"}

    # Bind an external source to main.
    r = await client.put(
        f"/api/apps/{app_id}/sources/src_1",
        headers=alice_auth,
        json={
            "table_key": "main",
            "kind": "external",
            "mode": "append",
            "params": {
                "instance_id": "conn1",
                "tool": "map_search",
                "args": {"q": "lake"},
                "result_path": "",
            },
            "mapping": {"name": "title"},
        },
    )
    assert r.status_code == 200, r.text
    view = r.json()
    assert view["table_key"] == "main" and view["kind"] == "external"
    assert view["last_status"] is None

    # Second binding on the same table clashes.
    r = await client.put(
        f"/api/apps/{app_id}/sources/src_2",
        headers=alice_auth,
        json={
            "table_key": "main",
            "kind": "external",
            "params": {"instance_id": "conn1", "tool": "map_search"},
        },
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "APP_SOURCE_INVALID"

    # Unknown connector / unknown tool rejected at bind time.
    r = await client.put(
        f"/api/apps/{app_id}/sources/src_3",
        headers=alice_auth,
        json={
            "table_key": "main",
            "kind": "external",
            "params": {"instance_id": "missing", "tool": "map_search"},
        },
    )
    assert r.status_code == 400
    r = await client.put(
        f"/api/apps/{app_id}/sources/src_3",
        headers=alice_auth,
        json={
            "table_key": "main",
            "kind": "external",
            "params": {"instance_id": "conn1", "tool": "no_such"},
        },
    )
    assert r.status_code == 400

    # Run the external source: the fake gateway returns one matching row.
    def fake_call(kind: str, creds: dict, name: str, args: dict) -> str:
        return '[{"name": "West Lake"}]'

    monkeypatch.setattr("octop.infra.apps.sources.call_gateway_tool", fake_call)
    r = await client.post(f"/api/apps/{app_id}/sources/src_1/run", headers=alice_auth)
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["table"], body["imported"], body["skipped"]) == ("main", 1, 0)

    r = await client.get(f"/api/apps/{app_id}/sources", headers=alice_auth)
    view = r.json()["sources"][0]
    assert view["last_status"] == "ok" and view["last_row_count"] == 1

    # ACL: bob without a share cannot see or touch sources.
    r = await client.get(f"/api/apps/{app_id}/sources", headers=bob_auth)
    assert r.status_code == 403
    r = await client.put(
        f"/api/apps/{app_id}/sources/src_9",
        headers=bob_auth,
        json={
            "table_key": "main",
            "kind": "workspace_file",
            "params": {"path": "a.csv"},
        },
    )
    assert r.status_code == 403

    # view share: can list, cannot bind or run.
    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "view"}]},
    )
    assert r.status_code == 200
    r = await client.get(f"/api/apps/{app_id}/sources", headers=bob_auth)
    assert r.status_code == 200
    r = await client.post(f"/api/apps/{app_id}/sources/src_1/run", headers=bob_auth)
    assert r.status_code == 403

    # edit_data share: can run, still cannot bind (needs edit_structure).
    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "edit_data"}]},
    )
    assert r.status_code == 200
    r = await client.post(f"/api/apps/{app_id}/sources/src_1/run", headers=bob_auth)
    assert r.status_code == 200
    r = await client.put(
        f"/api/apps/{app_id}/sources/src_9",
        headers=bob_auth,
        json={
            "table_key": "main",
            "kind": "workspace_file",
            "params": {"path": "a.csv"},
        },
    )
    assert r.status_code == 403

    # Delete the binding; runs then 404.
    r = await client.delete(f"/api/apps/{app_id}/sources/src_1", headers=alice_auth)
    assert r.status_code == 204
    r = await client.post(f"/api/apps/{app_id}/sources/src_1/run", headers=alice_auth)
    assert r.status_code == 404


async def test_schedule_api_lifecycle(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    assert srv.app_runtime is not None
    workspace = srv.app_runtime.agent_registry.workspace_for_agent(agent_id)
    assert workspace is not None
    await workspace.awrite_text("inbound/imports/s.csv", "title,status\nmug,new\n")

    # A scheduled source immediately mirrors into a schedule row.
    r = await client.put(
        f"/api/apps/{app_id}/sources/src_1",
        headers=alice_auth,
        json={
            "table_key": "main",
            "kind": "workspace_file",
            "mode": "append",
            "schedule_seconds": 60,
            "params": {"path": "inbound/imports/s.csv"},
        },
    )
    assert r.status_code == 200, r.text
    r = await client.get(f"/api/apps/{app_id}/schedules", headers=alice_auth)
    assert r.status_code == 200, r.text
    schedules = r.json()["schedules"]
    assert [(item["schedule_id"], item["action"]) for item in schedules] == [
        ("sch_src_src_1", "sync_source")
    ]
    sync_id = schedules[0]["schedule_id"]

    # Disabling the schedule turns the binding back into manual-only.
    r = await client.patch(
        f"/api/apps/{app_id}/schedules/{sync_id}",
        headers=alice_auth,
        json={"interval_seconds": 120, "enabled": False},
    )
    assert r.status_code == 200, r.text
    assert r.json()["enabled"] is False
    r = await client.get(f"/api/apps/{app_id}/sources", headers=alice_auth)
    assert r.json()["sources"][0]["schedule_seconds"] == 0
    r = await client.patch(
        f"/api/apps/{app_id}/schedules/{sync_id}",
        headers=alice_auth,
        json={"interval_seconds": 120, "enabled": True},
    )
    assert r.status_code == 200, r.text
    assert r.json()["interval_seconds"] == 120

    # Snapshot refresh requires an existing public link.
    r = await client.post(
        f"/api/apps/{app_id}/schedules",
        headers=alice_auth,
        json={"action": "snapshot_publication", "interval_seconds": 300},
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "APP_SOURCE_INVALID"

    await _service(srv).write_html(_service(srv).get(app_id), "<h1>v1</h1>")
    r = await client.post(f"/api/apps/{app_id}/publication/publish", headers=alice_auth)
    assert r.status_code == 200, r.text
    r = await client.post(
        f"/api/apps/{app_id}/schedules",
        headers=alice_auth,
        json={"action": "snapshot_publication", "interval_seconds": 300},
    )
    assert r.status_code == 200, r.text
    snapshot = r.json()
    assert snapshot["action"] == "snapshot_publication"
    # POST is idempotent per action: repeating it updates the interval.
    r = await client.post(
        f"/api/apps/{app_id}/schedules",
        headers=alice_auth,
        json={"action": "snapshot_publication", "interval_seconds": 3600},
    )
    assert r.status_code == 200, r.text
    assert r.json()["schedule_id"] == snapshot["schedule_id"]
    assert r.json()["interval_seconds"] == 3600
    r = await client.get(f"/api/apps/{app_id}/schedules", headers=alice_auth)
    assert len(r.json()["schedules"]) == 2

    # Schedules follow app ACLs: bob needs a viewer share.
    r = await client.get(f"/api/apps/{app_id}/schedules", headers=bob_auth)
    assert r.status_code == 403
    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "view"}]},
    )
    assert r.status_code == 200
    r = await client.get(f"/api/apps/{app_id}/schedules", headers=bob_auth)
    assert r.status_code == 200
    r = await client.post(
        f"/api/apps/{app_id}/schedules",
        headers=bob_auth,
        json={"action": "snapshot_publication", "interval_seconds": 300},
    )
    assert r.status_code == 403

    r = await client.delete(
        f"/api/apps/{app_id}/schedules/{snapshot['schedule_id']}", headers=alice_auth
    )
    assert r.status_code == 204
    r = await client.delete(f"/api/apps/{app_id}/schedules/{sync_id}", headers=alice_auth)
    assert r.status_code == 204
    r = await client.get(f"/api/apps/{app_id}/schedules", headers=alice_auth)
    assert r.json()["schedules"] == []
    r = await client.get(f"/api/apps/{app_id}/sources", headers=alice_auth)
    assert r.json()["sources"][0]["schedule_seconds"] == 0


async def test_snapshot_schedule_requires_owner(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    service = _service(srv)
    await service.write_html(service.get(app_id), "<h1>v1</h1>")
    r = await client.post(f"/api/apps/{app_id}/publication/publish", headers=alice_auth)
    assert r.status_code == 200, r.text
    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "edit_structure"}]},
    )
    assert r.status_code == 200, r.text

    # edit_structure still covers data-source sync schedules.
    r = await client.put(
        f"/api/apps/{app_id}/sources/src_1",
        headers=alice_auth,
        json={
            "table_key": "main",
            "kind": "workspace_file",
            "mode": "append",
            "schedule_seconds": 60,
            "params": {"path": "inbound/imports/s.csv"},
        },
    )
    assert r.status_code == 200, r.text
    r = await client.patch(
        f"/api/apps/{app_id}/schedules/sch_src_src_1",
        headers=bob_auth,
        json={"interval_seconds": 120, "enabled": True},
    )
    assert r.status_code == 200, r.text

    # Snapshot refresh republishes the current HTML/schema, so it follows the
    # owner/admin gate of publication.publish.
    r = await client.post(
        f"/api/apps/{app_id}/schedules",
        headers=bob_auth,
        json={"action": "snapshot_publication", "interval_seconds": 3600},
    )
    assert r.status_code == 403, r.text

    r = await client.post(
        f"/api/apps/{app_id}/schedules",
        headers=alice_auth,
        json={"action": "snapshot_publication", "interval_seconds": 3600},
    )
    assert r.status_code == 200, r.text
    schedule_id = r.json()["schedule_id"]

    r = await client.patch(
        f"/api/apps/{app_id}/schedules/{schedule_id}",
        headers=bob_auth,
        json={"interval_seconds": 7200, "enabled": False},
    )
    assert r.status_code == 403, r.text
    r = await client.delete(f"/api/apps/{app_id}/schedules/{schedule_id}", headers=bob_auth)
    assert r.status_code == 403, r.text

    assert srv.services is not None
    saved = srv.services.audit_repo.query(action="light_app.schedule.save", limit=10)
    assert saved
    saved_payload = json.loads(saved[0].payload or "{}")
    assert saved_payload["schedule_id"] == schedule_id
    assert saved_payload["action"] == "snapshot_publication"

    updated = srv.services.audit_repo.query(action="light_app.schedule.update", limit=10)
    assert updated
    assert json.loads(updated[0].payload or "{}")["action"] == "sync_source"

    r = await client.delete(f"/api/apps/{app_id}/schedules/{schedule_id}", headers=alice_auth)
    assert r.status_code == 204, r.text
    deleted = srv.services.audit_repo.query(action="light_app.schedule.delete", limit=10)
    assert deleted
    assert json.loads(deleted[0].payload or "{}")["schedule_id"] == schedule_id


async def test_import_dry_run_and_header_row(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    path = await _upload_import_file(
        client,
        alice_auth,
        app_id,
        content="2026 年 9 月工资表\ntitle,qty,status\ncup,3,new\n".encode(),
    )

    # A dry run counts the rows without writing them. The header hint points
    # at the real header line; without it the title line is taken as the
    # header and every row is rejected.
    r = await client.post(
        f"/api/apps/{app_id}/tables/main/import",
        headers=alice_auth,
        json={
            "kind": "upload",
            "path": path,
            "mode": "append",
            "header_row": 1,
            "dry_run": True,
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["dry_run"] is True
    assert body["would_import"] == 1
    assert body["imported"] == 0

    r = await client.get(f"/api/apps/{app_id}/rows", headers=alice_auth)
    assert r.json()["total"] == 0

    r = await client.post(
        f"/api/apps/{app_id}/tables/main/import",
        headers=alice_auth,
        json={
            "kind": "upload",
            "path": path,
            "mode": "append",
            "header_row": 1,
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["imported"] == 1

    r = await client.get(f"/api/apps/{app_id}/rows", headers=alice_auth)
    assert r.json()["rows"][0]["title"] == "cup"


async def test_transfer_moves_the_app_between_agents(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    r = await client.post(
        "/api/agents",
        headers=alice_auth,
        json={"name": "second-bot", "config": {"providers": ["openai"]}},
    )
    assert r.status_code == 201, r.text
    other_agent_id = r.json()["agent_id"]

    r = await client.post(
        f"/api/apps/{app_id}/transfer",
        headers=alice_auth,
        json={"agent_id": other_agent_id},
    )
    assert r.status_code == 200, r.text
    assert r.json()["agent_id"] == other_agent_id

    r = await client.get(f"/api/apps/{app_id}", headers=alice_auth)
    assert r.status_code == 200
    assert r.json()["agent_id"] == other_agent_id


async def test_agent_delete_is_refused_while_it_owns_apps(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    await _create_app(srv, agent_id, "alice")

    r = await client.delete(f"/api/agents/{agent_id}", headers=alice_auth)
    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == "AGENT_HAS_APPS"

    # The agent is still there.
    r = await client.get(f"/api/agents/{agent_id}", headers=alice_auth)
    assert r.status_code == 200


async def test_asset_upload_and_fetch(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 16

    r = await client.post(
        f"/api/apps/{app_id}/assets",
        headers=alice_auth,
        files={"file": ("cover.png", png, "image/png")},
    )
    assert r.status_code == 201, r.text
    assert r.json()["name"] == "cover.png"

    r = await client.get(f"/api/apps/{app_id}/assets", headers=alice_auth)
    assert [item["name"] for item in r.json()["assets"]] == ["cover.png"]

    r = await client.get(f"/api/apps/{app_id}/assets/cover.png", headers=alice_auth)
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"
    assert r.content == png

    # A non-collaborator cannot fetch the asset.
    r = await client.get(f"/api/apps/{app_id}/assets/cover.png", headers=bob_auth)
    assert r.status_code == 403


async def test_page_asset_upload_requires_capability(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    png = b"\x89PNG\r\n\x1a\n" + b"1" * 16

    r = await client.post(
        f"/api/apps/{app_id}/assets?page=true",
        headers=alice_auth,
        files={"file": ("page.png", png, "image/png")},
    )
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "APP_CAPABILITY_DENIED"

    r = await client.put(
        f"/api/apps/{app_id}/capabilities",
        headers=alice_auth,
        json={"capabilities": ["data.read", "data.write", "asset.write"]},
    )
    assert r.status_code == 200, r.text
    r = await client.post(
        f"/api/apps/{app_id}/assets?page=true",
        headers=alice_auth,
        files={"file": ("page.png", png, "image/png")},
    )
    assert r.status_code == 201, r.text
    assert r.json()["name"] == "page.png"


async def test_asset_upload_rejects_non_images(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    r = await client.post(
        f"/api/apps/{app_id}/assets",
        headers=alice_auth,
        files={"file": ("cover.svg", b"<svg></svg>", "image/svg+xml")},
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "APP_SOURCE_INVALID"


def _png_image(size: tuple[int, int] = (512, 512), fmt: str = "PNG") -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", size, (32, 160, 96)).save(buffer, format=fmt)
    return buffer.getvalue()


async def test_widget_template_crud_and_detail(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    template = {
        "version": 1,
        "headline": "{{title}}",
        "meta": "{{status}} · {{app_name}}",
        "date": "",
        "future_field": {"nested": True},
        "presets": [
            {
                "name": "今日速览",
                "headline": "{{title}}",
                "meta": "{{status}}",
                "date": "",
                "future_preset": 1,
            }
        ],
    }
    r = await client.put(f"/api/apps/{app_id}/widget", headers=alice_auth, json=template)
    assert r.status_code == 200, r.text
    assert r.json() == template

    r = await client.get(f"/api/apps/{app_id}/widget", headers=alice_auth)
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    assert r.json() == template

    r = await client.get(f"/api/apps/{app_id}", headers=alice_auth)
    assert r.status_code == 200
    assert r.json()["widget"] == template

    r = await client.get(f"/api/apps/{app_id}/files", headers=alice_auth)
    assert "widget.json" in {item["name"] for item in r.json()["files"]}

    r = await client.get(f"/api/apps/{app_id}/backup", headers=alice_auth)
    assert r.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r.content)) as archive:
        assert json.loads(archive.read("widget.json")) == template

    # A view collaborator reads the default template but cannot change it.
    r = await client.get(f"/api/apps/{app_id}/widget", headers=bob_auth)
    assert r.status_code == 403
    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "view"}]},
    )
    assert r.status_code == 200
    r = await client.get(f"/api/apps/{app_id}/widget", headers=bob_auth)
    assert r.status_code == 200
    r = await client.put(f"/api/apps/{app_id}/widget", headers=bob_auth, json=template)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "APP_FORBIDDEN"

    # edit_structure can rename/alter the app but the widget default stays owner-only.
    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "edit_structure"}]},
    )
    assert r.status_code == 200
    r = await client.put(f"/api/apps/{app_id}/widget", headers=bob_auth, json=template)
    assert r.status_code == 403

    r = await client.delete(f"/api/apps/{app_id}/widget", headers=alice_auth)
    assert r.status_code == 200
    assert r.json() == {"ok": True}
    r = await client.get(f"/api/apps/{app_id}/widget", headers=alice_auth)
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "APP_WIDGET_NOT_FOUND"
    r = await client.get(f"/api/apps/{app_id}", headers=alice_auth)
    assert r.json()["widget"] is None
    # Deleting again is idempotent.
    r = await client.delete(f"/api/apps/{app_id}/widget", headers=alice_auth)
    assert r.status_code == 200


async def test_widget_template_validation_and_corrupt_file_fallback(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    columns = [
        {"name": "title", "type": "string"},
        {"name": "phone", "type": "string", "pii": "phone"},
        {"name": "owner_ref", "type": "reference", "ref_table": "people"},
    ]
    app_id = await _create_app(srv, agent_id, "alice", columns=columns)
    base = {"version": 1, "headline": "{{title}}", "meta": "", "date": ""}

    async def put(payload: dict[str, object]) -> httpx.Response:
        return await client.put(f"/api/apps/{app_id}/widget", headers=alice_auth, json=payload)

    for token in ("{{phone}}", "{{owner_ref}}", "{{nope}}", "{{ title }}"):
        r = await put({**base, "headline": token})
        assert r.status_code == 400, token
        assert r.json()["error"]["code"] == "APP_SOURCE_INVALID"

    r = await put({**base, "version": 2})
    assert r.status_code == 400
    r = await put({"version": 1, "headline": "x", "meta": ""})
    assert r.status_code == 400
    r = await put({**base, "meta": "a\nb"})
    assert r.status_code == 400
    r = await put({**base, "headline": "x" * 801})
    assert r.status_code == 400
    r = await put({**base, "presets": [{"name": "x" * 21, **base}]})
    assert r.status_code == 400
    r = await put({**base, "presets": [{"name": "p", **base} for _ in range(9)]})
    assert r.status_code == 400

    oversized = json.dumps({**base, "headline": "x" * 9000})
    r = await client.put(
        f"/api/apps/{app_id}/widget",
        headers={**alice_auth, "content-type": "application/json"},
        content=oversized,
    )
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "APP_SOURCE_INVALID"

    # A file hand-edited or corrupted in the workspace is treated as "no template".
    assert srv.app_runtime is not None
    workspace = srv.app_runtime.agent_registry.workspace_for_agent(agent_id)
    assert workspace is not None
    await workspace.awrite_text(f"apps/{app_id}/widget.json", "{not json")
    r = await client.get(f"/api/apps/{app_id}", headers=alice_auth)
    assert r.status_code == 200
    assert r.json()["widget"] is None
    r = await client.get(f"/api/apps/{app_id}/widget", headers=alice_auth)
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "APP_WIDGET_NOT_FOUND"

    await workspace.awrite_text(
        f"apps/{app_id}/widget.json",
        json.dumps({**base, "headline": "{{phone}}"}),
    )
    r = await client.get(f"/api/apps/{app_id}", headers=alice_auth)
    assert r.status_code == 200
    assert r.json()["widget"] is None


async def test_icon_upload_requires_png_and_structure_permission(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    png = _png_image()

    r = await client.get("/api/apps", headers=alice_auth)
    summary = next(app for app in r.json()["apps"] if app["app_id"] == app_id)
    assert summary["has_icon"] is False

    r = await client.post(
        f"/api/apps/{app_id}/assets",
        headers=alice_auth,
        files={"file": ("icon.png", png, "image/png")},
    )
    assert r.status_code == 201, r.text
    r = await client.get(f"/api/apps/{app_id}/assets/icon.png", headers=alice_auth)
    assert r.status_code == 200
    assert r.content == png

    # The desktop picks the dedicated icon from the summary flag.
    r = await client.get("/api/apps", headers=alice_auth)
    summary = next(app for app in r.json()["apps"] if app["app_id"] == app_id)
    assert summary["has_icon"] is True
    r = await client.get(f"/api/apps/{app_id}", headers=alice_auth)
    assert r.json()["has_icon"] is True

    # The MiniApp page can never replace the desktop icon, even with asset.write.
    r = await client.put(
        f"/api/apps/{app_id}/capabilities",
        headers=alice_auth,
        json={"capabilities": ["data.read", "asset.write"]},
    )
    assert r.status_code == 200
    r = await client.post(
        f"/api/apps/{app_id}/assets?page=true",
        headers=alice_auth,
        files={"file": ("icon.png", png, "image/png")},
    )
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "APP_FORBIDDEN"

    # edit_data may upload content assets, not the brand icon.
    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "edit_data"}]},
    )
    assert r.status_code == 200
    r = await client.post(
        f"/api/apps/{app_id}/assets",
        headers=bob_auth,
        files={"file": ("icon.png", png, "image/png")},
    )
    assert r.status_code == 403
    r = await client.post(
        f"/api/apps/{app_id}/assets",
        headers=bob_auth,
        files={"file": ("cover.png", png, "image/png")},
    )
    assert r.status_code == 201

    # Format and dimension rules only apply to icon.png.
    for size in ((512, 256), (128, 128), (2048, 2048)):
        r = await client.post(
            f"/api/apps/{app_id}/assets",
            headers=alice_auth,
            files={"file": ("icon.png", _png_image(size), "image/png")},
        )
        assert r.status_code == 400, size
    r = await client.post(
        f"/api/apps/{app_id}/assets",
        headers=alice_auth,
        files={"file": ("icon.png", _png_image((512, 512), fmt="GIF"), "image/png")},
    )
    assert r.status_code == 400
    oversize = b"\x89PNG\r\n\x1a\n" + b"0" * (1024 * 1024 + 1)
    r = await client.post(
        f"/api/apps/{app_id}/assets",
        headers=alice_auth,
        files={"file": ("icon.png", oversize, "image/png")},
    )
    assert r.status_code == 400
    # The same bytes under another name are still accepted as a loose asset.
    r = await client.post(
        f"/api/apps/{app_id}/assets",
        headers=alice_auth,
        files={"file": ("image.gif", _png_image((512, 512), fmt="GIF"), "image/gif")},
    )
    assert r.status_code == 201


async def test_row_edit_export_and_idempotent_append(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=alice_auth,
        json={"row": {"title": "A", "status": "new"}, "client_request_id": "req-1"},
    )
    assert r.status_code == 200, r.text
    created = r.json()
    assert created["row_id"]
    assert created["version"] == 1

    # Retrying the same id is a no-op.
    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=alice_auth,
        json={"row": {"title": "A", "status": "new"}, "client_request_id": "req-1"},
    )
    assert r.json()["row_id"] == created["row_id"]
    r = await client.get(f"/api/apps/{app_id}/rows", headers=alice_auth)
    assert r.json()["total"] == 1

    meta = r.json()["row_meta"][0]
    assert meta["row_id"] == created["row_id"]
    assert meta["version"] == 1

    r = await client.patch(
        f"/api/apps/{app_id}/rows/{created['row_id']}",
        headers=alice_auth,
        json={"row": {"title": "B", "status": "done"}, "expected_version": 1},
    )
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 2
    assert r.json()["row"]["title"] == "B"

    # A stale version is a conflict, not a silent overwrite.
    r = await client.patch(
        f"/api/apps/{app_id}/rows/{created['row_id']}",
        headers=alice_auth,
        json={"row": {"title": "C", "status": "new"}, "expected_version": 1},
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "APP_CONFLICT"

    r = await client.get(f"/api/apps/{app_id}/export", headers=alice_auth)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert r.text == "title,status\nB,done\n"

    r = await client.delete(
        f"/api/apps/{app_id}/rows/{created['row_id']}?expected_version=2",
        headers=alice_auth,
    )
    assert r.status_code == 200
    assert r.json()["deleted"] == created["row_id"]
    r = await client.get(f"/api/apps/{app_id}/rows", headers=alice_auth)
    assert r.json()["total"] == 0


async def test_alter_schema_endpoint(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    await client.post(
        f"/api/apps/{app_id}/rows",
        headers=alice_auth,
        json={"row": {"title": "A", "status": "new"}},
    )

    r = await client.patch(
        f"/api/apps/{app_id}/schema",
        headers=alice_auth,
        json={"renames": {"title": "name"}},
    )
    assert r.status_code == 200, r.text
    assert [column["name"] for column in r.json()["columns"]] == ["name", "status"]

    r = await client.get(f"/api/apps/{app_id}/rows", headers=alice_auth)
    assert r.json()["rows"] == [{"name": "A", "status": "new"}]

    # Dropping a column removes its data.
    r = await client.patch(
        f"/api/apps/{app_id}/schema",
        headers=alice_auth,
        json={"drops": ["status"]},
    )
    assert r.status_code == 200, r.text
    assert [column["name"] for column in r.json()["columns"]] == ["name"]


async def test_import_upsert_key_over_http(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    path = await _upload_import_file(client, alice_auth, app_id)

    r = await client.post(
        f"/api/apps/{app_id}/tables/main/import",
        headers=alice_auth,
        json={"kind": "upload", "path": path, "upsert_key": ["title"]},
    )
    assert r.status_code == 200, r.text
    assert (r.json()["imported"], r.json()["updated"]) == (2, 0)

    r = await client.post(
        f"/api/apps/{app_id}/tables/main/import",
        headers=alice_auth,
        json={"kind": "upload", "path": path, "upsert_key": ["title"]},
    )
    assert r.status_code == 200, r.text
    assert (r.json()["imported"], r.json()["updated"]) == (0, 2)

    r = await client.get(f"/api/apps/{app_id}/rows", headers=alice_auth)
    assert r.json()["total"] == 2


async def test_import_multiple_workspace_files(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    first = await _upload_import_file(
        client,
        alice_auth,
        app_id,
        content=b"title,status\nA,new\n",
        filename="sep.csv",
    )
    second = await _upload_import_file(
        client,
        alice_auth,
        app_id,
        content=b"title,status\nB,done\n",
        filename="oct.csv",
    )

    r = await client.post(
        f"/api/apps/{app_id}/tables/main/import",
        headers=alice_auth,
        json={"kind": "workspace_file", "paths": [first, second]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["imported"] == 2


async def test_create_app_from_expert_template(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    assert srv.app_runtime is not None
    workspace = srv.app_runtime.agent_registry.workspace_for_agent(agent_id)
    assert workspace is not None
    await workspace.awrite_text(
        "app_templates/reading/schema.json",
        json.dumps(
            {
                "version": 1,
                "columns": [{"name": "title", "label": "书名", "type": "text", "required": True}],
            }
        ),
    )
    await workspace.awrite_text(
        "app_templates/reading/app.html",
        "<!doctype html><html><body><h1>Books</h1></body></html>",
    )

    r = await client.get(f"/api/apps/templates?agent_id={agent_id}", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert r.json()["templates"][0]["template"] == "reading"

    r = await client.post(
        "/api/apps/from-template",
        headers=alice_auth,
        json={"agent_id": agent_id, "template": "reading", "name": "My reading"},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["name"] == "My reading"
    assert body["row_count"] == 0
    assert body["has_html"] is True
    assert [column["name"] for column in body["columns"]] == ["title"]


async def test_csp_violation_is_audited_without_its_payload(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    """A blocked URL may carry exfiltrated data; the audit keeps only its origin/path."""
    client, srv, alice_auth, bob_auth, _agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, _agent_id, "alice")
    body = {
        "kind": "csp_violation",
        "directive": "connect-src",
        "blocked_uri": "https://evil.example/collect?secret=ROW-1#frag",
        "disposition": "enforce",
    }

    r = await client.post(f"/api/apps/{app_id}/security-events", headers=alice_auth, json=body)
    assert r.status_code == 204, r.text

    assert srv.services is not None
    entries = srv.services.audit_repo.query(action="light_app.csp_violation", limit=5)
    assert entries, "no csp violation audit entry written"
    assert entries[0].target == app_id
    payload = json.loads(entries[0].payload or "{}")
    assert payload["directive"] == "connect-src"
    assert payload["blocked_uri"] == "https://evil.example/collect"
    assert "ROW-1" not in (entries[0].payload or "")

    # A failed freeze/integrity check is a separate event kind.
    r = await client.post(
        f"/api/apps/{app_id}/security-events",
        headers=alice_auth,
        json={
            "kind": "sandbox_integrity",
            "directive": "sandbox-integrity",
            "blocked_uri": "",
            "disposition": "enforce",
        },
    )
    assert r.status_code == 204, r.text
    integrity = srv.services.audit_repo.query(action="light_app.sandbox_integrity", limit=5)
    assert integrity, "no sandbox integrity audit entry written"
    assert integrity[0].target == app_id

    # Reporting is tied to the same view permission as the app.
    r = await client.post(f"/api/apps/{app_id}/security-events", headers=bob_auth, json=body)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "APP_FORBIDDEN"


async def test_public_link_is_read_only_and_revocable(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    service = _service(srv)
    row = service.get(app_id)
    await service.append_row(row, {"title": "A", "status": "new"})
    await service.write_html(row, "<!doctype html><html><body><h1>Public</h1></body></html>")

    r = await client.post(
        f"/api/apps/{app_id}/publication",
        headers=alice_auth,
        json={"ttl_days": 0},
    )
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    assert token
    assert r.json()["url"] == f"/p/{token}"

    # Reopening the link dialog returns the same link without rotating it.
    r = await client.get(f"/api/apps/{app_id}/publication", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert r.json()["active"] is True
    assert r.json()["url"] == f"/p/{token}"

    # No JWT on the public endpoints.
    r = await client.get(f"/api/public/apps/{token}")
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "Tracker"
    assert "Public" in r.json()["html"]

    r = await client.get(f"/api/public/apps/{token}/rows")
    assert r.status_code == 200, r.text
    assert r.json()["rows"] == [{"title": "A", "status": "new"}]

    r = await client.get(f"/p/{token}")
    assert r.status_code == 200
    assert "octopApp" in r.text
    assert 'property="og:title"' in r.text
    assert 'property="og:image"' in r.text
    assert 'name="description"' in r.text
    assert f"/api/public/apps/{token}/share.png" in r.text
    # WeChat's crawler reads the first visible <img>, not just og:image.
    assert 'class="app-cover"' in r.text
    assert '<img src="' in r.text
    assert f"/api/public/apps/{token}/share.png" in r.text
    assert 'width="300" height="300"' in r.text
    assert r.text.index("<img") < r.text.index('<iframe id="wrapper"')

    r = await client.get(f"/api/public/apps/{token}/share.png")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("image/png")
    assert r.headers["access-control-allow-origin"] == "*"
    assert r.headers["cross-origin-resource-policy"] == "cross-origin"
    assert r.content.startswith(b"\x89PNG")
    from PIL import Image

    with Image.open(io.BytesIO(r.content)) as image:
        assert image.size == (300, 300)

    # Revoking takes effect immediately.
    r = await client.delete(f"/api/apps/{app_id}/publication", headers=alice_auth)
    assert r.status_code == 200
    r = await client.get(f"/api/public/apps/{token}")
    assert r.status_code == 404
    r = await client.get(f"/api/apps/{app_id}/publication", headers=alice_auth)
    assert r.json()["active"] is False
    assert r.json()["url"] is None


async def test_publication_status_hides_link_from_collaborators(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    """The link is a management credential; view collaborators keep status only."""
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    service = _service(srv)
    await service.write_html(service.get(app_id), "<!doctype html><html><body>Public</body></html>")
    r = await client.post(
        f"/api/apps/{app_id}/publication",
        headers=alice_auth,
        json={"ttl_days": 0},
    )
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "view"}]},
    )
    assert r.status_code == 200, r.text

    r = await client.get(f"/api/apps/{app_id}/publication", headers=bob_auth)
    assert r.status_code == 200, r.text
    assert r.json()["active"] is True
    assert r.json()["url"] is None
    assert token not in r.text


async def test_public_page_uses_dedicated_icon_for_header(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    service = _service(srv)
    await service.write_html(service.get(app_id), "<!doctype html><html><body>Icon</body></html>")
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (512, 512), (20, 40, 220)).save(buffer, format="PNG")
    await service.save_asset(service.get(app_id), "icon.png", buffer.getvalue())
    r = await client.post(
        f"/api/apps/{app_id}/publication",
        headers=alice_auth,
        json={"ttl_days": 0},
    )
    assert r.status_code == 200, r.text
    token = r.json()["token"]

    r = await client.get(f"/p/{token}")
    assert r.status_code == 200, r.text
    assert f"/api/public/apps/{token}/assets/icon.png" in r.text
    assert 'width="300" height="300"' in r.text
    assert r.text.index("/assets/icon.png") < r.text.index('<iframe id="wrapper"')
    # No-JS crawlers get a 300x300 fallback image.
    assert "<noscript>" in r.text
    # The OG image stays the rendered share card.
    assert f"/api/public/apps/{token}/share.png" in r.text

    r = await client.get(f"/api/public/apps/{token}/assets/icon.png")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("image/png")


async def test_public_share_image_uses_owner_cover_asset(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    service = _service(srv)
    row = service.get(app_id)
    await service.write_html(row, "<!doctype html><html><body>Cover</body></html>")
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (10, 10), (220, 20, 30)).save(buffer, format="PNG")
    await service.save_asset(service.get(app_id), "share.png", buffer.getvalue())
    r = await client.post(
        f"/api/apps/{app_id}/publication",
        headers=alice_auth,
        json={"ttl_days": 0},
    )
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    r = await client.get(f"/api/public/apps/{token}/share.png")
    assert r.status_code == 200, r.text
    with Image.open(io.BytesIO(r.content)) as image:
        assert image.size == (300, 300)
        red, green, blue = image.getpixel((150, 150))
        assert red > 180 and green < 80 and blue < 80


async def test_public_share_image_keeps_wide_cover_edges(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    """A 1200x630 cover must be letterboxed, not center-cropped to a square."""
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    service = _service(srv)
    await service.write_html(
        service.get(app_id), "<!doctype html><html><body>Wide cover</body></html>"
    )
    from PIL import Image, ImageDraw

    cover = Image.new("RGB", (1200, 630), (255, 255, 255))
    draw = ImageDraw.Draw(cover)
    draw.rectangle((0, 0, 99, 629), fill=(220, 20, 30))
    draw.rectangle((100, 0, 1099, 629), fill=(20, 180, 80))
    draw.rectangle((1100, 0, 1199, 629), fill=(20, 20, 220))
    buffer = io.BytesIO()
    cover.save(buffer, format="PNG")
    await service.save_asset(service.get(app_id), "cover.png", buffer.getvalue())

    r = await client.post(
        f"/api/apps/{app_id}/publication",
        headers=alice_auth,
        json={"ttl_days": 0},
    )
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    r = await client.get(f"/api/public/apps/{token}/share.png")
    assert r.status_code == 200, r.text
    with Image.open(io.BytesIO(r.content)) as image:
        assert image.size == (300, 300)
        left = image.getpixel((6, 150))
        right = image.getpixel((294, 150))
        assert left[0] > 150 and left[1] < 100 and left[2] < 100
        assert right[2] > 150 and right[0] < 100 and right[1] < 100


async def test_public_rows_keep_snapshot_pii_after_live_flag_removed(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    """Clearing a PII flag must not declassify an existing public link."""
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(
        srv,
        agent_id,
        "alice",
        columns=[
            {"name": "title", "type": "string", "required": True},
            {"name": "home", "type": "string", "pii": "address"},
        ],
    )
    service = _service(srv)
    row = service.get(app_id)
    await service.append_row(row, {"title": "A", "home": "HQ"})
    await service.write_html(row, "<!doctype html><html><body>PII</body></html>")

    r = await client.post(
        f"/api/apps/{app_id}/publication",
        headers=alice_auth,
        json={"ttl_days": 0},
    )
    assert r.status_code == 200, r.text
    token = r.json()["token"]

    r = await client.get(f"/api/public/apps/{token}/rows")
    assert r.status_code == 200, r.text
    assert r.json()["rows"][0]["home"] == "••••"
    assert "home" in r.json()["pii_columns"]

    # Clear the live PII flag without republishing: the snapshot still wins.
    await service.alter_schema(service.get(app_id), pii={"home": None})
    r = await client.get(f"/api/public/apps/{token}/rows")
    assert r.status_code == 200, r.text
    assert r.json()["rows"][0]["home"] == "••••"
    assert "home" in r.json()["pii_columns"]

    # Republishing after declassification is the explicit opt-out.
    r = await client.post(
        f"/api/apps/{app_id}/publication/publish",
        headers=alice_auth,
    )
    assert r.status_code == 200, r.text
    r = await client.get(f"/api/public/apps/{token}/rows")
    assert r.status_code == 200, r.text
    assert r.json()["rows"][0]["home"] == "HQ"
    assert "home" not in r.json()["pii_columns"]


async def test_participate_rows_mask_other_users_pii(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    """A participant sees their own PII and only masked values from other rows."""
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(
        srv,
        agent_id,
        "alice",
        columns=[
            {"name": "title", "type": "string", "required": True},
            {"name": "phone", "type": "string", "pii": "phone"},
        ],
    )
    assert srv.services is not None
    service = _service(srv)
    app = service.get(app_id)
    alice = srv.services.user_repo.get_by_username("alice")
    bob = srv.services.user_repo.get_by_username("bob")
    assert alice is not None and bob is not None
    srv.services.light_app_repo.set_collaborators(app_id, [(bob.id, "participate")])
    r = await client.patch(
        f"/api/apps/{app_id}/tables/main",
        headers=alice_auth,
        json={"public_visible": True, "member_visible": True},
    )
    assert r.status_code == 200, r.text
    assert r.json()["member_visible"] is True
    _index, bob_row = await service.append_row_record(
        app,
        {"title": "bob", "phone": "13800000001"},
        created_by=bob.id,
    )
    _index, alice_row = await service.append_row_record(
        app,
        {"title": "alice", "phone": "13900000002"},
        created_by=alice.id,
    )

    r = await client.get(f"/api/apps/{app_id}/rows", headers=bob_auth)
    assert r.status_code == 200, r.text
    body = r.json()
    by_title = {row["title"]: row for row in body["rows"]}
    assert by_title["bob"]["phone"] == "13800000001"
    assert by_title["alice"]["phone"] == "••••"
    assert body["pii_columns"] == ["phone"]
    assert body["masked_pii_rows"] == [alice_row.row_id]
    flags = {meta["row_id"]: meta["pii_masked"] for meta in body["row_meta"]}
    assert flags[bob_row.row_id] is False
    assert flags[alice_row.row_id] is True

    # The owner and editors still see stored values.
    r = await client.get(f"/api/apps/{app_id}/rows", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert {row["title"]: row["phone"] for row in r.json()["rows"]} == {
        "bob": "13800000001",
        "alice": "13900000002",
    }
    assert r.json()["masked_pii_rows"] == []


async def test_public_page_runs_the_app_inside_the_navigation_sandbox(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    """The public host page uses the same wrapper as the dashboard.

    A direct ``srcdoc`` would let the app navigate its own frame away and take
    the bridge with it; the wrapper's ``frame-src 'none'`` is what prevents it.
    """
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    service = _service(srv)
    row = service.get(app_id)
    await service.write_html(
        row,
        "<!doctype html><html><body><script>window.x=1</script></body></html>",
    )

    r = await client.post(
        f"/api/apps/{app_id}/publication",
        headers=alice_auth,
        json={"ttl_days": 0},
    )
    assert r.status_code == 200, r.text
    token = r.json()["token"]

    r = await client.get(f"/p/{token}")
    assert r.status_code == 200
    assert 'id="wrapper"' in r.text
    # The wrapper denies every navigation of the app frame.
    assert "frame-src 'none'" in r.text
    # The app's script is embedded as a JSON string, so its closing tag is
    # escaped and cannot terminate the host page's own script. The payload is
    # JSON-encoded twice (app document → wrapper → host page), hence two
    # backslashes in the host source.
    assert "window.x=1</script>" not in r.text
    assert r"window.x=1<\\/script>" in r.text


async def test_publication_url_uses_configured_public_base_url(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    """The dashboard copies this URL verbatim — it must carry the server's public origin."""
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    assert srv.config is not None
    srv.config = replace(srv.config, public_base_url="https://octop.example.test:8088")

    r = await client.post(
        f"/api/apps/{app_id}/publication",
        headers=alice_auth,
        json={"ttl_days": 0},
    )
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    assert r.json()["url"] == f"https://octop.example.test:8088/p/{token}"
    r = await client.get(f"/api/apps/{app_id}/publication", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert r.json()["url"] == f"https://octop.example.test:8088/p/{token}"
    r = await client.get(f"/p/{token}")
    assert r.status_code == 200, r.text
    assert f'content="https://octop.example.test:8088/p/{token}?v=' in r.text
    assert f'content="https://octop.example.test:8088/api/public/apps/{token}/share.png' in r.text


async def test_backup_download_and_restore_api(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    service = _service(srv)
    row = service.get(app_id)
    await service.append_row(row, {"title": "A", "status": "new"})
    await service.write_html(row, "<!doctype html><html><body><h1>Backup</h1></body></html>")
    widget = {
        "version": 1,
        "headline": "{{title}}",
        "meta": "{{status}}",
        "date": "",
        "presets": [],
    }
    await service.write_widget(row, json.dumps(widget).encode("utf-8"))

    r = await client.get(f"/api/apps/{app_id}/backup", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/zip"
    assert r.content.startswith(b"PK")
    archive = r.content

    r = await client.post(
        "/api/apps/restore/preflight",
        params={"agent_id": agent_id},
        headers=alice_auth,
        files={"file": ("backup.zip", archive, "application/zip")},
    )
    assert r.status_code == 200, r.text
    preflight = r.json()
    assert preflight["can_restore"] is True
    assert preflight["error_count"] == 0
    assert preflight["summary"]["tables"] == 1

    r = await client.post(
        "/api/apps/restore",
        params={"agent_id": agent_id},
        headers=alice_auth,
        files={"file": ("backup.zip", archive, "application/zip")},
    )
    assert r.status_code == 201, r.text
    restored = r.json()
    assert restored["app_id"] != app_id
    assert restored["agent_id"] == agent_id
    assert restored["name"] == "Tracker"
    assert restored["row_count"] == 1
    assert restored["has_html"] is True
    assert restored["widget"] == widget

    r = await client.get(f"/api/apps/{restored['app_id']}/rows", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert r.json()["rows"] == [{"title": "A", "status": "new"}]

    r = await client.post(
        "/api/apps/restore/preflight",
        params={"agent_id": agent_id},
        headers=alice_auth,
        files={"file": ("backup.zip", b"not a zip", "application/zip")},
    )
    assert r.status_code == 200, r.text
    assert r.json()["can_restore"] is False
    assert r.json()["issues"][0]["code"] == "archive_invalid"

    r = await client.post(
        "/api/apps/restore",
        params={"agent_id": agent_id},
        headers=alice_auth,
        files={"file": ("backup.zip", b"not a zip", "application/zip")},
    )
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "APP_SOURCE_INVALID"


async def test_pii_is_masked_for_viewers_and_public_links(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    assert srv.services is not None
    owner = srv.services.user_repo.get_by_username("alice")
    assert owner is not None
    service = _service(srv)
    row = await service.create(
        agent_id=agent_id,
        owner_user_id=owner.id,
        name="Contacts",
        columns=[
            {"name": "title", "type": "string"},
            {"name": "phone", "type": "string", "pii": "phone"},
        ],
    )
    await service.append_row(row, {"title": "A", "phone": "13800138000"})
    app_id = row.app_id

    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "view"}]},
    )
    assert r.status_code == 200, r.text

    r = await client.get(f"/api/apps/{app_id}/rows", headers=bob_auth)
    assert r.status_code == 200, r.text
    assert r.json()["rows"] == [{"title": "A", "phone": "••••"}]
    assert r.json()["pii_columns"] == ["phone"]

    r = await client.get(f"/api/apps/{app_id}/export", headers=bob_auth)
    assert r.status_code == 200, r.text
    assert "13800138000" not in r.text
    assert "••••" in r.text

    # Editors still see the real value.
    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "edit_data"}]},
    )
    assert r.status_code == 200
    r = await client.get(f"/api/apps/{app_id}/rows", headers=bob_auth)
    assert r.json()["rows"] == [{"title": "A", "phone": "13800138000"}]
    assert r.json()["pii_columns"] == []

    # Only structure editors may download an unmasked backup.
    r = await client.get(f"/api/apps/{app_id}/backup", headers=bob_auth)
    assert r.status_code == 403
    r = await client.get(f"/api/apps/{app_id}/backup", headers=alice_auth)
    assert r.status_code == 200
    assert r.content.startswith(b"PK")

    # Public links are always read-only and masked.
    r = await client.post(
        f"/api/apps/{app_id}/publication",
        headers=alice_auth,
        json={"ttl_days": 0},
    )
    token = r.json()["token"]
    r = await client.get(f"/api/public/apps/{token}/rows")
    assert r.status_code == 200, r.text
    assert r.json()["rows"] == [{"title": "A", "phone": "••••"}]
    assert "13800138000" not in r.text


async def test_system_templates_are_listed_and_creatable(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, _srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent

    r = await client.get(f"/api/apps/templates?agent_id={agent_id}&source=all", headers=alice_auth)
    assert r.status_code == 200
    templates = {item["template_id"]: item for item in r.json()["templates"]}
    assert templates["customer-followup"]["source"] == "system"
    assert templates["customer-followup"]["scope"] == "global"
    assert templates["customer-followup"]["name"]

    r = await client.post(
        "/api/apps/from-template",
        headers=alice_auth,
        json={
            "agent_id": agent_id,
            "template": "customer-followup",
            "source": "system",
            "name": "我的客户",
        },
    )
    assert r.status_code == 201
    detail = r.json()
    assert detail["name"] == "我的客户"
    assert "customer" in [column["name"] for column in detail["columns"]]
    assert detail["has_html"] is True

    r = await client.post(
        "/api/apps/from-template",
        headers=alice_auth,
        json={
            "agent_id": agent_id,
            "template": "content-review",
            "source": "system",
            "name": "我的审核台",
        },
    )
    assert r.status_code == 201
    review = r.json()
    assert {"ai.agent_task", "asset.write"} <= set(review["capabilities"])
    assert "ai_verdict" in [column["name"] for column in review["columns"]]


async def test_quick_inspect_and_create_flow(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, _srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    csv = "日期,区域,金额\n2026-01-01,华东,120\n2026-01-02,华南,80\n2026-01-03,华东,50\n".encode()

    r = await client.post(
        "/api/apps/quick/inspect",
        headers=alice_auth,
        data={"agent_id": agent_id},
        files={"file": ("sales.csv", csv, "text/csv")},
    )
    assert r.status_code == 200, r.text
    inspected = r.json()
    assert inspected["sheet"]
    sheet = inspected["report"]["sheets"][0]
    assert len(sheet["columns"]) == 3

    columns = [
        {
            "name": column["name_suggestion"],
            "label": column["source"],
            "type": "string" if column["type"] == "enum" else column["type"],
            "required": False,
        }
        for column in sheet["columns"]
    ]
    mapping = {column["source"]: column["name_suggestion"] for column in sheet["columns"]}

    r = await client.post(
        "/api/apps/quick/create",
        headers=alice_auth,
        json={
            "agent_id": agent_id,
            "path": inspected["upload_path"],
            "columns": columns,
            "view": "dashboard",
            "name": "销售看板",
            "sheet": inspected["sheet"],
            "mapping": mapping,
        },
    )
    assert r.status_code == 201, r.text
    created = r.json()
    assert created["imported"] == 3
    assert created["app"]["has_html"] is True
    app_id = created["app"]["app_id"]

    r = await client.get(f"/api/apps/{app_id}/rows?limit=10&offset=0", headers=alice_auth)
    assert r.status_code == 200
    rows = r.json()["rows"]
    region_key = next(column["name"] for column in columns if column["label"] == "区域")
    assert {row[region_key] for row in rows} == {"华东", "华南"}

    r = await client.get(f"/api/apps/{app_id}/html", headers=alice_auth)
    assert r.status_code == 200
    assert "octopApp.listRows" in r.text
    assert "销售看板" in r.text


async def test_quick_create_detects_header_and_skips_totals(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, _srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    csv = "9月工资表\n工号,工资\nE001,8000\nE002,7000\n合计,15000\n".encode()

    r = await client.post(
        "/api/apps/quick/inspect",
        headers=alice_auth,
        data={"agent_id": agent_id},
        files={"file": ("salary.csv", csv, "text/csv")},
    )
    assert r.status_code == 200, r.text
    inspected = r.json()
    sheet = inspected["report"]["sheets"][0]
    assert sheet["header_row"] == 1
    assert "totals_row_detected" in sheet["warnings"]

    r = await client.post(
        "/api/apps/quick/create",
        headers=alice_auth,
        json={
            "agent_id": agent_id,
            "path": inspected["upload_path"],
            "sheets": [
                {
                    "sheet": inspected["sheet"],
                    "columns": [
                        {"name": "employee", "label": "工号", "type": "string"},
                        {"name": "salary", "label": "工资", "type": "number"},
                    ],
                    "mapping": {"工号": "employee", "工资": "salary"},
                    "view": "ledger",
                }
            ],
            "name": "工资台账",
        },
    )
    assert r.status_code == 201, r.text
    created = r.json()
    assert created["imported"] == 2

    r = await client.get(
        f"/api/apps/{created['app']['app_id']}/rows?limit=10&offset=0",
        headers=alice_auth,
    )
    assert r.status_code == 200, r.text
    assert [row["employee"] for row in r.json()["rows"]] == ["E001", "E002"]


async def test_preview_image_is_served_and_acl_protected(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 630"><rect/></svg>'

    r = await client.get(f"/api/apps/{app_id}/preview", headers=alice_auth)
    assert r.status_code == 404

    row = _service(srv).get(app_id)
    await _service(srv).write_preview(row, svg)

    r = await client.get(f"/api/apps/{app_id}/preview", headers=alice_auth)
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/svg+xml"
    assert r.text == svg
    assert "sandbox" in r.headers["content-security-policy"]

    r = await client.get("/api/apps", headers=alice_auth)
    assert r.json()["apps"][0]["has_preview"] is True

    # A non-collaborator cannot read the preview.
    r = await client.get(f"/api/apps/{app_id}/preview", headers=bob_auth)
    assert r.status_code == 403


async def test_template_preview_is_served(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, _srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent

    r = await client.get(
        f"/api/apps/templates?agent_id={agent_id}&source=system", headers=alice_auth
    )
    assert r.status_code == 200
    templates = {item["template_id"]: item for item in r.json()["templates"]}
    assert templates["expense-tracker"]["has_preview"] is True

    r = await client.get(
        f"/api/apps/templates/expense-tracker/preview?source=system&agent_id={agent_id}",
        headers=alice_auth,
    )
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/svg+xml"
    assert r.text.startswith("<svg")

    r = await client.get(
        f"/api/apps/templates/does-not-exist/preview?source=system&agent_id={agent_id}",
        headers=alice_auth,
    )
    assert r.status_code == 404


async def test_preview_written_into_the_workspace_is_not_served_when_unsafe(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    """The markup is checked when it is served, not only when it is written."""
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    assert srv.app_runtime is not None
    workspace = srv.app_runtime.agent_registry.workspace_for_agent(agent_id)
    assert workspace is not None
    await workspace.awrite_text(
        f"apps/{app_id}/preview.svg",
        '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
    )

    r = await client.get(f"/api/apps/{app_id}/preview", headers=alice_auth)
    assert r.status_code == 404


async def test_quick_multi_sheet_create_flow(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    import io

    from openpyxl import Workbook

    client, _srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    workbook = Workbook()
    workbook.remove(workbook.active)
    for name, rows in {
        "orders": [
            ["订单号", "区域", "金额"],
            ["A-1", "华东", 120],
            ["A-2", "华南", 80],
        ],
        "details": [
            ["订单号", "商品", "数量"],
            ["A-1", "纸杯", 10],
            ["A-1", "吸管", 20],
            ["A-2", "纸杯", 5],
        ],
    }.items():
        sheet = workbook.create_sheet(title=name)
        for row in rows:
            sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)

    r = await client.post(
        "/api/apps/quick/inspect",
        headers=alice_auth,
        data={"agent_id": agent_id},
        files={
            "file": (
                "orders.xlsx",
                buffer.getvalue(),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    assert r.status_code == 200, r.text
    inspected = r.json()
    sheets = []
    for sheet in inspected["report"]["sheets"]:
        columns = [
            {
                "name": column["name_suggestion"],
                "label": column["source"],
                "type": "string" if column["type"] == "enum" else column["type"],
                "required": False,
            }
            for column in sheet["columns"]
        ]
        sheets.append(
            {
                "sheet": sheet["name"],
                "columns": columns,
                "mapping": {
                    column["source"]: column["name_suggestion"] for column in sheet["columns"]
                },
                "view": "ledger",
            }
        )

    r = await client.post(
        "/api/apps/quick/create",
        headers=alice_auth,
        json={
            "agent_id": agent_id,
            "path": inspected["upload_path"],
            "sheets": sheets,
            "name": "多表订单",
        },
    )
    assert r.status_code == 201, r.text
    created = r.json()
    assert created["imported"] == 5
    app_id = created["app"]["app_id"]
    table_keys = [item["table_key"] for item in created["app"]["tables"]]
    assert table_keys == ["main", "table_2"]

    r = await client.get(f"/api/apps/{app_id}/tables", headers=alice_auth)
    assert r.status_code == 200
    assert [item["table_key"] for item in r.json()["tables"]] == ["main", "table_2"]

    r = await client.get(
        f"/api/apps/{app_id}/rows?table=table_2&limit=10&offset=0",
        headers=alice_auth,
    )
    assert r.status_code == 200
    assert r.json()["total"] == 3


async def test_game_session_requires_the_page_capability(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    """`game.launch` is enforced on the server, not only in the page bridge."""
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    r = await client.post(
        f"/api/apps/{app_id}/game-sessions",
        headers=alice_auth,
        json={"game_id": "duck"},
    )
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "APP_CAPABILITY_DENIED"

    # With the capability granted, the next check is the configured game itself.
    service = _service(srv)
    service.set_capabilities(service.get(app_id), app_capabilities.ALL_CAPABILITIES)
    r = await client.post(
        f"/api/apps/{app_id}/game-sessions",
        headers=alice_auth,
        json={"game_id": "missing"},
    )
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "APP_NOT_FOUND"


async def test_external_game_session_and_result_flow(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(
        srv,
        agent_id,
        "alice",
        capabilities=list(app_capabilities.ALL_CAPABILITIES),
    )
    assert srv.services is not None

    # Games live in config.json; the endpoint reads them from services.
    object.__setattr__(
        srv.services,
        "config",
        replace(
            srv.services.config,
            games=[
                GameConfig(
                    id="duck",
                    name="小鸭养成",
                    url="https://games.example.com/duck/index.html",
                    origin="https://games.example.com",
                )
            ],
        ),
    )

    r = await client.post(
        f"/api/apps/{app_id}/game-sessions",
        headers=alice_auth,
        json={"game_id": "duck"},
    )
    assert r.status_code == 201, r.text
    session = r.json()
    assert session["game_id"] == "duck"
    assert session["name"] == "小鸭养成"
    assert session["url"] == "https://games.example.com/duck/index.html"
    assert session["sandbox"].startswith("allow-scripts")
    assert session["session_id"].startswith("game_")
    assert session["expires_at"] > 0

    # The game token is the only credential on the result endpoint.
    body = {
        "session_id": session["session_id"],
        "operations": [
            {
                "table": "main",
                "mode": "append",
                "rows": [{"title": "duck", "status": "new"}],
            }
        ],
    }
    r = await client.post(f"/api/game-sessions/{session['token']}/results", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["imported"] == 1

    # A retry with the same session/row must not duplicate the row.
    r = await client.post(f"/api/game-sessions/{session['token']}/results", json=body)
    assert r.status_code == 200, r.text
    r = await client.get(f"/api/apps/{app_id}/rows?limit=10", headers=alice_auth)
    assert r.json()["total"] == 1

    # Upsert updates the existing row by key.
    r = await client.post(
        f"/api/game-sessions/{session['token']}/results",
        json={
            "session_id": session["session_id"],
            "operations": [
                {
                    "table": "main",
                    "mode": "upsert",
                    "upsert_key": ["title"],
                    "rows": [{"title": "duck", "status": "done"}],
                }
            ],
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["updated"] == 1
    r = await client.get(f"/api/apps/{app_id}/rows?limit=10", headers=alice_auth)
    assert r.json()["rows"] == [{"title": "duck", "status": "done"}]

    # A different session id inside the body cannot reuse the token.
    r = await client.post(
        f"/api/game-sessions/{session['token']}/results",
        json={"session_id": "game_other", "operations": []},
    )
    assert r.status_code == 401

    # No write access -> no game session.
    r = await client.post(
        f"/api/apps/{app_id}/game-sessions",
        headers=bob_auth,
        json={"game_id": "duck"},
    )
    assert r.status_code == 403

    # Even a well-formed token cannot bypass the app ACL at write time.
    secret = srv.services.secret_repo.get("jwt")
    assert secret is not None
    bob = srv.services.user_repo.get_by_username("bob")
    assert bob is not None
    bob_token, _ = create_game_token(
        secret,
        app_id=app_id,
        user_id=bob.id,
        game_id="duck",
        session_id="game_bob",
    )
    r = await client.post(
        f"/api/game-sessions/{bob_token}/results",
        json={"session_id": "game_bob", "operations": []},
    )
    assert r.status_code == 403

    # Unknown games are rejected before a token is issued.
    r = await client.post(
        f"/api/apps/{app_id}/game-sessions",
        headers=alice_auth,
        json={"game_id": "nope"},
    )
    assert r.status_code == 404


async def test_public_link_only_exposes_public_tables(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    service = _service(srv)
    row = service.get(app_id)
    await service.create_table(
        row,
        table_key="members",
        columns=[{"name": "name", "type": "string"}],
    )

    r = await client.post(
        f"/api/apps/{app_id}/publication",
        headers=alice_auth,
        json={"ttl_days": 0},
    )
    assert r.status_code == 200, r.text
    token = r.json()["token"]

    r = await client.get(f"/api/public/apps/{token}")
    assert r.status_code == 200, r.text
    assert [item["table_key"] for item in r.json()["tables"]] == ["main"]

    r = await client.get(f"/api/public/apps/{token}/rows?table=members")
    assert r.status_code == 404, r.text

    r = await client.patch(
        f"/api/apps/{app_id}/tables/members",
        headers=alice_auth,
        json={"public_visible": True},
    )
    assert r.status_code == 200, r.text
    assert r.json()["public_visible"] is True

    # The published surface is frozen: a newly public table appears only
    # after the owner republishes.
    r = await client.get(f"/api/public/apps/{token}")
    assert r.status_code == 200, r.text
    assert [item["table_key"] for item in r.json()["tables"]] == ["main"]

    r = await client.get(f"/api/public/apps/{token}/rows?table=members")
    assert r.status_code == 404, r.text

    r = await client.post(
        f"/api/apps/{app_id}/publication/publish",
        headers=alice_auth,
    )
    assert r.status_code == 200, r.text

    r = await client.get(f"/api/public/apps/{token}")
    assert r.status_code == 200, r.text
    assert [item["table_key"] for item in r.json()["tables"]] == ["main", "members"]

    r = await client.get(f"/api/public/apps/{token}/rows?table=members")
    assert r.status_code == 200, r.text
    assert r.json()["rows"] == []

    # Hiding it is a kill switch: it takes effect without republishing.
    r = await client.patch(
        f"/api/apps/{app_id}/tables/members",
        headers=alice_auth,
        json={"public_visible": False},
    )
    assert r.status_code == 200, r.text
    r = await client.get(f"/api/public/apps/{token}")
    assert [item["table_key"] for item in r.json()["tables"]] == ["main"]
    r = await client.get(f"/api/public/apps/{token}/rows?table=members")
    assert r.status_code == 404, r.text


async def test_public_link_freezes_html_until_republished(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    service = _service(srv)
    row = service.get(app_id)
    await service.write_html(row, "<html><body><h1>v1</h1></body></html>")

    r = await client.post(
        f"/api/apps/{app_id}/publication",
        headers=alice_auth,
        json={"ttl_days": 0},
    )
    assert r.status_code == 200, r.text
    token = r.json()["token"]

    r = await client.get(f"/api/public/apps/{token}")
    assert r.status_code == 200, r.text
    assert "<h1>v1</h1>" in r.json()["html"]

    await service.write_html(row, "<html><body><h1>v2</h1></body></html>")
    r = await client.get(f"/api/public/apps/{token}")
    assert r.status_code == 200, r.text
    assert "<h1>v1</h1>" in r.json()["html"]
    assert "<h1>v2</h1>" not in r.json()["html"]

    r = await client.get(f"/api/apps/{app_id}/publication", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert r.json()["snapshot_stale"] is True
    assert "html" in r.json()["stale_reasons"]

    r = await client.post(
        f"/api/apps/{app_id}/publication/publish",
        headers=alice_auth,
    )
    assert r.status_code == 200, r.text
    assert r.json()["snapshot_stale"] is False

    r = await client.get(f"/api/public/apps/{token}")
    assert r.status_code == 200, r.text
    assert "<h1>v2</h1>" in r.json()["html"]


async def test_restore_previous_html_swaps_versions(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    service = _service(srv)
    row = service.get(app_id)

    r = await client.post(f"/api/apps/{app_id}/restore-html", headers=alice_auth)
    assert r.status_code == 404

    await service.write_html(row, "<html><body><h1>v1</h1></body></html>")
    await service.write_html(row, "<html><body><h1>v2</h1></body></html>")

    r = await client.get(f"/api/apps/{app_id}", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert r.json()["previous_html_at"] is not None

    r = await client.post(f"/api/apps/{app_id}/restore-html", headers=bob_auth)
    assert r.status_code == 403

    r = await client.post(f"/api/apps/{app_id}/restore-html", headers=alice_auth)
    assert r.status_code == 200, r.text
    r = await client.get(f"/api/apps/{app_id}/html", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert "<h1>v1</h1>" in r.text

    # A second restore swaps back to the version that was just replaced.
    r = await client.post(f"/api/apps/{app_id}/restore-html", headers=alice_auth)
    assert r.status_code == 200, r.text
    r = await client.get(f"/api/apps/{app_id}/html", headers=alice_auth)
    assert "<h1>v2</h1>" in r.text


async def test_alter_schema_can_mark_existing_columns_as_pii(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    r = await client.patch(
        f"/api/apps/{app_id}/schema",
        headers=alice_auth,
        json={"pii": {"title": "phone"}},
    )
    assert r.status_code == 200, r.text
    columns = {item["name"]: item for item in r.json()["columns"]}
    assert columns["title"]["pii"] == "phone"


async def test_in_thread_apps_scan_the_whole_history(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    """The dock list must find apps opened before the latest history page."""
    from octop.infra.db.repos.thread_messages import ThreadMessageInput

    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    assert srv.services is not None
    first = await _create_app(srv, agent_id, "alice")
    owner = srv.services.user_repo.get_by_username("alice")
    assert owner is not None
    second = await _service(srv).create(
        agent_id=agent_id,
        owner_user_id=owner.id,
        name="Second",
        description="",
        columns=COLUMNS,
    )

    created = await client.post(f"/api/agents/{agent_id}/threads", headers=alice_auth)
    assert created.status_code == 201, created.text
    thread_id = created.json()["thread_id"]

    def card(app_id: str) -> str:
        return json.dumps(
            {
                "type": "tool",
                "data": {
                    "content": json.dumps(
                        {
                            "octop_ui": {"renderer": "app_card", "version": 1},
                            "data": {"app_id": app_id, "name": app_id},
                        }
                    ),
                    "tool_call_id": f"call_{app_id}",
                    "name": "app_open",
                },
            }
        )

    repo = srv.services.thread_message_repo
    repo.append_legacy_interval(
        thread_id,
        [
            ThreadMessageInput(
                message_id="m-old", role="tool", message_json=card(first), created_at=1
            ),
            ThreadMessageInput(
                message_id="m-new",
                role="tool",
                message_json=card(second.app_id),
                created_at=2,
            ),
        ],
    )
    repo.mark_projection(thread_id, "ready")

    r = await client.get(
        "/api/apps/in-thread",
        headers=alice_auth,
        params={"agent_id": agent_id, "thread_id": thread_id},
    )
    assert r.status_code == 200, r.text
    assert [item["app_id"] for item in r.json()["apps"]] == [second.app_id, first]
    assert r.json()["apps"][1]["name"] == "Tracker"

    r = await client.get(
        "/api/apps/in-thread",
        headers=bob_auth,
        params={"agent_id": agent_id, "thread_id": thread_id},
    )
    assert r.status_code == 403, r.text


async def test_access_request_owner_approval(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    r = await client.post(
        "/api/apps/access-requests",
        headers=bob_auth,
        json={
            "agent_id": agent_id,
            "app_id": app_id,
            "needed": "edit_structure",
            "note": "need to redesign it",
        },
    )
    assert r.status_code == 200, r.text
    request = r.json()
    assert request["status"] == "pending"
    assert request["requester_username"] == "bob"
    assert request["app_owner_username"] == "alice"
    assert request["agent_owner_username"] == "alice"
    request_id = request["request_id"]

    r = await client.get(
        "/api/apps/access-requests",
        headers=alice_auth,
        params={"scope": "owner", "app_id": app_id},
    )
    assert r.status_code == 200, r.text
    assert [row["request_id"] for row in r.json()["requests"]] == [request_id]

    # Only the owner (or an admin) may resolve it.
    r = await client.post(f"/api/apps/access-requests/{request_id}/approve", headers=bob_auth)
    assert r.status_code == 403

    r = await client.post(f"/api/apps/access-requests/{request_id}/approve", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "approved"

    r = await client.get(f"/api/apps/{app_id}", headers=bob_auth)
    assert r.status_code == 200, r.text
    assert r.json()["permission"] == "edit_structure"

    r = await client.get(
        "/api/apps/access-requests",
        headers=alice_auth,
        params={"scope": "owner", "app_id": app_id},
    )
    assert r.status_code == 200
    assert r.json()["requests"] == []


async def test_access_request_app_owner_grants_without_sharing_agent(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    from tests.support.auth import auth_header, create_user

    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    admin_auth = await auth_header(client)
    carol_auth = await create_user(client, admin_auth, username="carol")

    # Legacy split ownership: alice created the app under her agent, then
    # transferred app ownership to bob. New apps cannot be created across
    # personal workspaces, but this row shape still exercises the ACL path.
    bob = srv.services.user_repo.get_by_username("bob")
    assert bob is not None
    app_id = await _create_app(srv, agent_id, "alice")
    srv.services.light_app_repo.set_owner(app_id, bob.id)

    r = await client.post(
        "/api/apps/access-requests",
        headers=carol_auth,
        json={"agent_id": agent_id, "app_id": app_id, "needed": "edit_data"},
    )
    assert r.status_code == 200, r.text
    request = r.json()
    assert request["app_owner_username"] == "bob"
    assert request["agent_owner_username"] == "alice"
    request_id = request["request_id"]

    # Both owners see the pending request.
    for auth in (bob_auth, alice_auth):
        r = await client.get(
            "/api/apps/access-requests",
            headers=auth,
            params={"scope": "owner", "app_id": app_id},
        )
        assert r.status_code == 200, r.text
        assert [row["request_id"] for row in r.json()["requests"]] == [request_id]

    # The app owner grants the app ACL; the expert is not platform-shared.
    r = await client.post(f"/api/apps/access-requests/{request_id}/approve", headers=bob_auth)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "approved"
    r = await client.get(f"/api/apps/{app_id}", headers=carol_auth)
    assert r.status_code == 200, r.text
    assert r.json()["permission"] == "edit_data"
    assert srv.services is not None
    agent = srv.services.agent_repo.get(agent_id)
    assert agent is not None and agent.is_shared == 0
    carol = srv.services.user_repo.get_by_username("carol")
    assert carol is not None
    assert not _service(srv).is_agent_accessible(agent_id, carol.id)


async def test_admin_http_writes_are_audited(
    env_admin_alice: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str]],
) -> None:
    client, srv, admin_auth, alice_auth = env_admin_alice
    r = await client.post(
        "/api/agents",
        headers=alice_auth,
        json={
            "name": "alice-audit-bot",
            "config": {
                "providers": ["openai"],
                "default_model": "openai:gpt-4o-mini",
            },
        },
    )
    r.raise_for_status()
    agent_id = r.json()["agent_id"]
    app_id = await _create_app(srv, agent_id, "alice")

    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=admin_auth,
        json={"row": {"title": "admin wrote this"}},
    )
    assert r.status_code == 200, r.text

    assert srv.services is not None
    entries = srv.services.audit_repo.query(action="miniapp.admin_override", limit=10)
    assert entries
    assert entries[0].target == app_id
    payload = json.loads(entries[0].payload or "{}")
    assert payload["via"] == "http"
    assert payload["needed"] == "edit_data"


async def test_builtin_dataset_descriptor(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    service = _service(srv)
    await service.append_row(service.get(app_id), {"title": "A", "status": "new"})

    r = await client.get(f"/api/apps/{app_id}/dataset", headers=alice_auth)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["service_id"] == "builtin.dataset"
    assert body["operations"] == ["describe", "query"]
    assert body["row_scope"] == "app"
    main = body["tables"][0]
    assert main["table_key"] == "main"
    assert main["row_count"] == 1
    assert main["row_scope"] == "app"
    columns = {column["name"]: column for column in main["columns"]}
    assert columns["title"]["required"] is True

    r = await client.post(
        f"/api/apps/{app_id}/dataset/query",
        headers=alice_auth,
        json={"table": "main"},
    )
    assert r.status_code == 200, r.text
    queried = r.json()
    assert queried["total"] == 1
    assert queried["rows"] == [{"title": "A", "status": "new"}]

    r = await client.get(f"/api/apps/{app_id}/dataset", headers=bob_auth)
    assert r.status_code == 403
    r = await client.post(
        f"/api/apps/{app_id}/dataset/query",
        headers=bob_auth,
        json={"table": "main"},
    )
    assert r.status_code == 403


async def test_binding_crud_and_implicit_builtin(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    r = await client.get(f"/api/apps/{app_id}/bindings", headers=alice_auth)
    assert r.status_code == 200, r.text
    bindings = r.json()["bindings"]
    assert bindings == [
        {
            "binding_id": "dataset",
            "provider": "builtin",
            "service_id": "builtin.dataset",
            "config": {},
            "enabled": True,
            "version": 1,
            "builtin": True,
        }
    ]

    r = await client.put(
        f"/api/apps/{app_id}/bindings/crm",
        headers=alice_auth,
        json={
            "provider": "external",
            "service_id": "crm-service",
            "config": {"base_url": "https://crm.example.com"},
            "enabled": True,
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["binding_id"] == "crm"
    assert r.json()["version"] == 1

    r = await client.put(
        f"/api/apps/{app_id}/bindings/crm",
        headers=alice_auth,
        json={
            "provider": "external",
            "service_id": "crm-service",
            "config": {"base_url": "https://crm.example.com"},
            "enabled": False,
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 2
    assert r.json()["enabled"] is False

    r = await client.get(f"/api/apps/{app_id}/bindings", headers=alice_auth)
    assert [item["binding_id"] for item in r.json()["bindings"]] == ["dataset", "crm"]

    # edit_structure collaborators cannot change bindings.
    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "edit_structure"}]},
    )
    assert r.status_code == 200
    r = await client.put(
        f"/api/apps/{app_id}/bindings/other",
        headers=bob_auth,
        json={"provider": "connector", "service_id": "x"},
    )
    assert r.status_code == 403

    r = await client.delete(f"/api/apps/{app_id}/bindings/dataset", headers=alice_auth)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "APP_SHARE_INVALID"

    r = await client.delete(f"/api/apps/{app_id}/bindings/crm", headers=alice_auth)
    assert r.status_code == 200
    assert r.json() == {"deleted": "crm"}
    r = await client.get(f"/api/apps/{app_id}/bindings", headers=alice_auth)
    assert [item["binding_id"] for item in r.json()["bindings"]] == ["dataset"]


async def test_user_row_scope_isolates_rows_and_hides_public(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "edit_data"}]},
    )
    assert r.status_code == 200

    r = await client.patch(
        f"/api/apps/{app_id}/tables/main",
        headers=alice_auth,
        json={"public_visible": True, "row_scope": "user"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["row_scope"] == "user"

    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=alice_auth,
        json={"row": {"title": "alice"}},
    )
    assert r.status_code == 200, r.text
    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=bob_auth,
        json={"row": {"title": "bob"}},
    )
    assert r.status_code == 200, r.text

    r = await client.get(f"/api/apps/{app_id}/rows", headers=bob_auth)
    assert r.status_code == 200, r.text
    assert [row["title"] for row in r.json()["rows"]] == ["bob"]
    assert r.json()["total"] == 1
    bob_row_id = r.json()["row_meta"][0]["row_id"]
    bob_version = r.json()["row_meta"][0]["version"]

    r = await client.get(f"/api/apps/{app_id}/rows", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert [row["title"] for row in r.json()["rows"]] == ["alice", "bob"]
    assert r.json()["total"] == 2
    alice_row_id = next(
        meta["row_id"]
        for row, meta in zip(r.json()["rows"], r.json()["row_meta"], strict=True)
        if row["title"] == "alice"
    )

    # A collaborator cannot touch another user's row.
    r = await client.delete(f"/api/apps/{app_id}/rows/{alice_row_id}", headers=bob_auth)
    assert r.status_code == 404
    r = await client.patch(
        f"/api/apps/{app_id}/rows/{alice_row_id}",
        headers=bob_auth,
        json={"row": {"title": "hijack"}},
    )
    assert r.status_code == 404
    r = await client.patch(
        f"/api/apps/{app_id}/rows/{bob_row_id}",
        headers=bob_auth,
        json={"row": {"title": "bob2"}, "expected_version": bob_version},
    )
    assert r.status_code == 200, r.text

    # User-scoped tables are never exposed on the public link.
    r = await client.post(
        f"/api/apps/{app_id}/publication",
        headers=alice_auth,
        json={"ttl_days": 0},
    )
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    r = await client.get(f"/api/public/apps/{token}")
    assert r.status_code == 200, r.text
    assert r.json()["tables"] == []
    r = await client.get(f"/api/public/apps/{token}/rows")
    assert r.status_code == 404


async def test_row_scope_rejects_published(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    # Public exposure is public_visible's job; there is no published row scope.
    r = await client.patch(
        f"/api/apps/{app_id}/tables/main",
        headers=alice_auth,
        json={"row_scope": "published"},
    )
    assert r.status_code == 422, r.text


async def test_declarative_state_machine_rules(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    r = await client.put(
        f"/api/apps/{app_id}/tables/main/rules",
        headers=alice_auth,
        json={
            "rules": {
                "state_field": "status",
                "transitions": {"new": ["done"], "done": []},
            }
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["rules"]["transitions"]["new"] == ["done"]

    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=alice_auth,
        json={"row": {"title": "A", "status": "new"}},
    )
    assert r.status_code == 200, r.text
    row_id = r.json()["row_id"]
    version = r.json()["version"]

    r = await client.patch(
        f"/api/apps/{app_id}/rows/{row_id}",
        headers=alice_auth,
        json={
            "row": {"title": "A", "status": "done"},
            "expected_version": version,
        },
    )
    assert r.status_code == 200, r.text
    version = r.json()["version"]

    # done -> new is not declared, so the update is rejected.
    r = await client.patch(
        f"/api/apps/{app_id}/rows/{row_id}",
        headers=alice_auth,
        json={
            "row": {"title": "A", "status": "new"},
            "expected_version": version,
        },
    )
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "APP_ROW_INVALID"

    # edit_data collaborators cannot change the rules.
    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "edit_data"}]},
    )
    assert r.status_code == 200
    r = await client.put(
        f"/api/apps/{app_id}/tables/main/rules",
        headers=bob_auth,
        json={"rules": {}},
    )
    assert r.status_code == 403


async def test_dataset_export_contains_schema_rows_rules_and_bindings(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    service = _service(srv)
    await service.append_row(service.get(app_id), {"title": "A", "status": "new"})

    r = await client.put(
        f"/api/apps/{app_id}/tables/main/rules",
        headers=alice_auth,
        json={"rules": {"state_field": "status", "transitions": {"new": ["done"]}}},
    )
    assert r.status_code == 200, r.text
    r = await client.put(
        f"/api/apps/{app_id}/bindings/crm",
        headers=alice_auth,
        json={"provider": "external", "service_id": "crm-service"},
    )
    assert r.status_code == 200, r.text

    r = await client.get(f"/api/apps/{app_id}/dataset/export", headers=alice_auth)
    assert r.status_code == 200, r.text
    payload = json.loads(r.content)
    assert payload["format"] == "octop.miniapp.dataset"
    assert payload["version"] == 1
    main = payload["tables"][0]
    assert main["table_key"] == "main"
    assert main["row_scope"] == "app"
    assert main["rules"]["state_field"] == "status"
    assert main["rows"][0]["values"]["title"] == "A"
    assert [item["binding_id"] for item in payload["bindings"]] == ["dataset", "crm"]

    # Exports contain unmasked data; only owner/admin may call them.
    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "edit_structure"}]},
    )
    assert r.status_code == 200
    r = await client.get(f"/api/apps/{app_id}/dataset/export", headers=bob_auth)
    assert r.status_code == 403


async def test_dataset_export_import_round_trip(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    service = _service(srv)
    await service.append_row(service.get(app_id), {"title": "A", "status": "new"})
    r = await client.patch(
        f"/api/apps/{app_id}/tables/main",
        headers=alice_auth,
        json={"public_visible": True, "row_scope": "user"},
    )
    assert r.status_code == 200
    r = await client.put(
        f"/api/apps/{app_id}/tables/main/rules",
        headers=alice_auth,
        json={"rules": {"state_field": "status", "transitions": {"new": ["done"]}}},
    )
    assert r.status_code == 200
    r = await client.put(
        f"/api/apps/{app_id}/bindings/crm",
        headers=alice_auth,
        json={"provider": "external", "service_id": "crm-service", "config": {"x": 1}},
    )
    assert r.status_code == 200

    r = await client.get(f"/api/apps/{app_id}/dataset/export", headers=alice_auth)
    assert r.status_code == 200
    dataset = json.loads(r.content)

    r = await client.post(
        "/api/apps/dataset/import",
        headers=alice_auth,
        json={"agent_id": agent_id, "dataset": dataset},
    )
    assert r.status_code == 200, r.text
    imported = r.json()
    assert imported["app_id"] != app_id
    assert imported["name"].endswith("(imported)")
    assert imported["tables"][0]["row_scope"] == "user"
    assert imported["tables"][0]["rules"]["state_field"] == "status"

    r = await client.get(f"/api/apps/{imported['app_id']}/rows", headers=alice_auth)
    assert r.status_code == 200
    assert [row["title"] for row in r.json()["rows"]] == ["A"]

    r = await client.get(f"/api/apps/{imported['app_id']}/bindings", headers=alice_auth)
    assert r.status_code == 200
    crm = next(item for item in r.json()["bindings"] if item["binding_id"] == "crm")
    assert crm["enabled"] is False

    r = await client.post(
        "/api/apps/dataset/import",
        headers=alice_auth,
        json={"agent_id": agent_id, "dataset": {"format": "wrong"}},
    )
    assert r.status_code == 400


async def test_r2_zero_backend_small_app_acceptance(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    """R2.0 acceptance: a small app closes the loop without any extra backend.

    Creation, multi-table assembly, per-user rows, declarative rules, the
    built-in dataset service, service bindings, export/import and the public
    link all go through the HTTP surface a dashboard or agent would use.
    """
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    service = _service(srv)
    app_id = await _create_app(srv, agent_id, "alice")
    await service.create_table(
        service.get(app_id),
        table_key="catalog",
        label="Catalog",
        columns=[{"name": "item", "type": "string", "required": True}],
    )

    # Main table is per-user and carries a declarative state machine.
    r = await client.patch(
        f"/api/apps/{app_id}/tables/main",
        headers=alice_auth,
        json={"public_visible": True, "row_scope": "user"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["row_scope"] == "user"
    r = await client.put(
        f"/api/apps/{app_id}/tables/main/rules",
        headers=alice_auth,
        json={
            "rules": {
                "state_field": "status",
                "transitions": {"new": ["done"], "done": []},
            }
        },
    )
    assert r.status_code == 200, r.text

    # The catalog is app-wide and public.
    r = await client.patch(
        f"/api/apps/{app_id}/tables/catalog",
        headers=alice_auth,
        json={"public_visible": True},
    )
    assert r.status_code == 200, r.text

    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "edit_data"}]},
    )
    assert r.status_code == 200, r.text

    for headers, title in ((alice_auth, "alice-a"), (bob_auth, "bob-a")):
        r = await client.post(
            f"/api/apps/{app_id}/rows",
            headers=headers,
            json={"row": {"title": title, "status": "new"}},
        )
        assert r.status_code == 200, r.text
    for headers, item in ((alice_auth, "cup"), (bob_auth, "pen")):
        r = await client.post(
            f"/api/apps/{app_id}/rows",
            headers=headers,
            json={"row": {"item": item}, "table": "catalog"},
        )
        assert r.status_code == 200, r.text

    # Per-user isolation works for both list and the dataset service.
    r = await client.get(f"/api/apps/{app_id}/rows", headers=bob_auth)
    assert r.status_code == 200, r.text
    assert [row["title"] for row in r.json()["rows"]] == ["bob-a"]
    r = await client.post(
        f"/api/apps/{app_id}/dataset/query",
        headers=bob_auth,
        json={"table": "main"},
    )
    assert r.status_code == 200, r.text
    assert [row["title"] for row in r.json()["rows"]] == ["bob-a"]
    assert r.json()["total"] == 1
    r = await client.post(
        f"/api/apps/{app_id}/dataset/query",
        headers=bob_auth,
        json={"table": "catalog"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["total"] == 2

    # Rules allow the declared transition and reject the reverse one.
    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=alice_auth,
        json={"row": {"title": "alice-b", "status": "new"}},
    )
    assert r.status_code == 200, r.text
    row_id = r.json()["row_id"]
    version = r.json()["version"]
    r = await client.patch(
        f"/api/apps/{app_id}/rows/{row_id}",
        headers=alice_auth,
        json={
            "row": {"title": "alice-b", "status": "done"},
            "expected_version": version,
        },
    )
    assert r.status_code == 200, r.text
    version = r.json()["version"]
    r = await client.patch(
        f"/api/apps/{app_id}/rows/{row_id}",
        headers=alice_auth,
        json={
            "row": {"title": "alice-b", "status": "new"},
            "expected_version": version,
        },
    )
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "APP_ROW_INVALID"

    # The built-in dataset service exposes every assembled table and its scope.
    r = await client.get(f"/api/apps/{app_id}/dataset", headers=alice_auth)
    assert r.status_code == 200, r.text
    descriptor = r.json()
    assert descriptor["service_id"] == "builtin.dataset"
    assert descriptor["operations"] == ["describe", "query"]
    tables = {table["table_key"]: table for table in descriptor["tables"]}
    assert set(tables) == {"main", "catalog"}
    assert tables["main"]["row_scope"] == "user"
    assert tables["main"]["public_visible"] is True
    assert tables["catalog"]["row_scope"] == "app"
    assert tables["catalog"]["public_visible"] is True

    # Service assembly: builtin plus one external binding, no backend process.
    r = await client.put(
        f"/api/apps/{app_id}/bindings/crm",
        headers=alice_auth,
        json={
            "provider": "external",
            "service_id": "crm-service",
            "config": {"base_url": "https://crm.example.com"},
        },
    )
    assert r.status_code == 200, r.text
    r = await client.get(f"/api/apps/{app_id}/bindings", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert [item["binding_id"] for item in r.json()["bindings"]] == [
        "dataset",
        "crm",
    ]
    assert r.json()["bindings"][0]["builtin"] is True

    # Export and re-import: schema, row scope, rules and bindings survive.
    r = await client.get(f"/api/apps/{app_id}/dataset/export", headers=alice_auth)
    assert r.status_code == 200, r.text
    dataset = json.loads(r.content)
    r = await client.post(
        "/api/apps/dataset/import",
        headers=alice_auth,
        json={"agent_id": agent_id, "dataset": dataset},
    )
    assert r.status_code == 200, r.text
    imported = r.json()
    imported_tables = {table["table_key"]: table for table in imported["tables"]}
    assert imported_tables["main"]["row_scope"] == "user"
    assert imported_tables["main"]["rules"]["state_field"] == "status"
    r = await client.get(f"/api/apps/{imported['app_id']}/rows", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert r.json()["total"] == 3
    r = await client.get(f"/api/apps/{imported['app_id']}/bindings", headers=alice_auth)
    assert r.status_code == 200, r.text
    crm = next(item for item in r.json()["bindings"] if item["binding_id"] == "crm")
    assert crm["enabled"] is False

    # The public link serves only the app-wide public table.
    r = await client.post(
        f"/api/apps/{app_id}/publication",
        headers=alice_auth,
        json={"ttl_days": 0},
    )
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    r = await client.get(f"/api/public/apps/{token}")
    assert r.status_code == 200, r.text
    assert [table["table_key"] for table in r.json()["tables"]] == ["catalog"]
    r = await client.get(f"/api/public/apps/{token}/rows?table=catalog")
    assert r.status_code == 200, r.text
    assert r.json()["total"] == 2
    r = await client.get(f"/api/public/apps/{token}/rows?table=main")
    assert r.status_code == 404, r.text


async def test_read_rows_supports_filters_and_sort(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(
        srv,
        agent_id,
        "alice",
        columns=[
            {"name": "title", "type": "string", "required": True},
            {"name": "qty", "type": "integer"},
            {"name": "status", "type": "enum", "values": ["new", "done"]},
        ],
    )
    for title, qty, status in (("B", "10", "new"), ("A", "9", "done"), ("C", "100", "new")):
        r = await client.post(
            f"/api/apps/{app_id}/rows",
            headers=alice_auth,
            json={"row": {"title": title, "qty": qty, "status": status}},
        )
        assert r.status_code == 200, r.text

    r = await client.get(
        f"/api/apps/{app_id}/rows?limit=10&filter=status=new",
        headers=alice_auth,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 2
    assert [item["title"] for item in body["rows"]] == ["B", "C"]

    r = await client.get(f"/api/apps/{app_id}/rows?limit=10&sort=qty", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert [item["title"] for item in r.json()["rows"]] == ["A", "B", "C"]

    r = await client.get(f"/api/apps/{app_id}/rows?limit=10&sort=-qty", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert [item["title"] for item in r.json()["rows"]] == ["C", "B", "A"]

    # A malformed filter is rejected instead of being ignored.
    r = await client.get(f"/api/apps/{app_id}/rows?filter=oops", headers=alice_auth)
    assert r.status_code == 400, r.text

    # An unknown column is rejected too.
    r = await client.get(f"/api/apps/{app_id}/rows?filter=nope=1", headers=alice_auth)
    assert r.status_code == 400, r.text

    r = await client.get(f"/api/apps/{app_id}/rows?limit=10&sort=nope", headers=alice_auth)
    assert r.status_code == 400, r.text


async def test_update_row_works_across_tables(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    service = _service(srv)
    app = service.get(app_id)
    await service.create_table(
        app,
        table_key="orders",
        label="Orders",
        columns=[{"name": "item", "type": "string", "required": True}],
    )
    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=alice_auth,
        json={"row": {"item": "纸杯"}, "table": "orders"},
    )
    assert r.status_code == 200, r.text
    row_id = r.json()["row_id"]

    # The row id identifies the row; the table does not have to be named.
    r = await client.patch(
        f"/api/apps/{app_id}/rows/{row_id}",
        headers=alice_auth,
        json={"row": {"item": "奶茶"}},
    )
    assert r.status_code == 200, r.text
    assert r.json()["row"] == {"item": "奶茶"}

    r = await client.get(f"/api/apps/{app_id}/rows?limit=10&table=orders", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert r.json()["rows"] == [{"item": "奶茶"}]

    # A stale version is rejected, so a page cannot silently overwrite.
    r = await client.patch(
        f"/api/apps/{app_id}/rows/{row_id}",
        headers=alice_auth,
        json={"row": {"item": "红茶"}, "expected_version": 99},
    )
    assert r.status_code == 409, r.text


async def test_service_declaration_crud(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    from octop.infra.utils.ulid import new_ulid

    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    assert srv.services is not None
    alice = srv.services.user_repo.get_by_username("alice")
    assert alice is not None
    instance_id = new_ulid()
    srv.services.repos.connector_repo.create(
        instance_id=instance_id,
        user_id=alice.id,
        kind="http-extract",
        display_name="HTTP",
        mcp_server_name=f"http_{instance_id}",
    )

    body = {
        "provider": "external",
        "connector_instance_id": instance_id,
        "allowed_tools": ["fetch_json"],
        "allowed_url_prefixes": ["https://api.example.com"],
        "cache_ttl_seconds": 300,
        "max_calls_per_minute": 5,
        "enabled": True,
    }
    r = await client.put(
        f"/api/apps/{app_id}/services/douban",
        headers=alice_auth,
        json=body,
    )
    assert r.status_code == 200, r.text
    service = r.json()
    assert service["name"] == "douban"
    assert service["allowed_tools"] == ["fetch_json"]

    r = await client.get(f"/api/apps/{app_id}/services", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert [item["name"] for item in r.json()["services"]] == ["douban"]

    r = await client.get(f"/api/apps/{app_id}/bindings", headers=alice_auth)
    assert r.status_code == 200, r.text
    binding = next(item for item in r.json()["bindings"] if item["binding_id"] == "douban")
    assert binding["provider"] == "external"
    assert binding["service_id"] == service["service_id"]

    # Viewers can list declarations but not manage them.
    r = await client.get(f"/api/apps/{app_id}/services", headers=bob_auth)
    assert r.status_code == 403
    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "view"}]},
    )
    assert r.status_code == 200
    r = await client.get(f"/api/apps/{app_id}/services", headers=bob_auth)
    assert r.status_code == 200, r.text
    r = await client.put(
        f"/api/apps/{app_id}/services/other",
        headers=bob_auth,
        json={**body, "provider": "connector"},
    )
    assert r.status_code == 403

    r = await client.delete(f"/api/apps/{app_id}/services/douban", headers=alice_auth)
    assert r.status_code == 200, r.text
    r = await client.get(f"/api/apps/{app_id}/services", headers=alice_auth)
    assert r.json()["services"] == []
    r = await client.get(f"/api/apps/{app_id}/bindings", headers=alice_auth)
    assert [item["binding_id"] for item in r.json()["bindings"]] == ["dataset"]


async def test_extension_service_invoke_api(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(
        srv,
        agent_id,
        "alice",
        capabilities=[
            "data.read",
            "data.write",
            "external.fetch",
            "external.write",
        ],
    )
    body = {
        "provider": "extension",
        "mode": "write",
        "base_url": "https://video.example.com",
        "extension_id": "octop.video",
        "service_token": "svc-token",
        "read_tools": [
            {
                "name": "runs.get",
                "method": "GET",
                "path": "/v1/runs/{run_id}",
                "input_schema": {"required": ["run_id"]},
            }
        ],
        "write_tools": [
            {
                "name": "runs.create",
                "method": "POST",
                "path": "/v1/runs",
                "input_schema": {"required": ["run_id", "title"]},
            },
            {
                "name": "video.submit",
                "method": "POST",
                "path": "/v1/runs/{run_id}/video",
                "input_schema": {"required": ["run_id"]},
            },
        ],
        "confirmation": {"video.submit": "run_owner"},
        "cache_ttl_seconds": 0,
        "max_calls_per_minute": 60,
        "enabled": True,
    }
    r = await client.put(
        f"/api/apps/{app_id}/services/video",
        headers=alice_auth,
        json=body,
    )
    assert r.status_code == 200, r.text
    declared = r.json()
    assert declared["provider"] == "extension"
    assert declared["mode"] == "write"
    assert declared["token_configured"] is True
    assert "secret_ref" not in declared
    assert declared["allowed_tools"] == ["runs.get"]

    async def fake_validate(self: AppService, _url: str) -> None:
        return None

    async def fake_execute(
        self: AppService,
        _declaration: object,
        tool_def: dict[str, object],
        args: dict[str, object],
        *,
        app_id: str,
        actor_user_id: int,
        idempotency_key: str,
    ) -> dict[str, object]:
        return {
            "tool": tool_def["name"],
            "run_id": args.get("run_id"),
            "actor": actor_user_id,
            "app_id": app_id,
            "key": idempotency_key,
        }

    monkeypatch.setattr(AppService, "_validate_extension_url", fake_validate)
    monkeypatch.setattr(AppService, "_execute_extension_call", fake_execute)

    r = await client.post(
        f"/api/apps/{app_id}/services/video/invoke",
        headers=alice_auth,
        json={
            "tool": "runs.create",
            "args": {"run_id": "run_1", "title": "夏季新品"},
            "idempotency_key": "k1",
        },
    )
    assert r.status_code == 200, r.text
    first = r.json()
    assert first["ok"] is True
    assert first["status"] == "succeeded"
    assert first["result"]["run_id"] == "run_1"
    assert first["op_id"].startswith("op_")

    r = await client.post(
        f"/api/apps/{app_id}/services/video/invoke",
        headers=alice_auth,
        json={
            "tool": "runs.create",
            "args": {"run_id": "run_1", "title": "夏季新品"},
            "idempotency_key": "k1",
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["op_id"] == first["op_id"]

    r = await client.post(
        f"/api/apps/{app_id}/services/video/invoke",
        headers=alice_auth,
        json={
            "tool": "runs.create",
            "args": {"run_id": "run_1", "title": "改过的标题"},
            "idempotency_key": "k1",
        },
    )
    assert r.status_code == 409, r.text

    r = await client.get(
        f"/api/apps/{app_id}/services/video/operations/{first['op_id']}",
        headers=alice_auth,
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "succeeded"
    assert r.json()["result"]["run_id"] == "run_1"

    r = await client.post(
        f"/api/apps/{app_id}/services/video/invoke",
        headers=alice_auth,
        json={
            "tool": "video.submit",
            "args": {"run_id": "run_1"},
            "idempotency_key": "submit-1",
        },
    )
    assert r.status_code == 200, r.text
    challenge = r.json()
    assert challenge["confirmation_required"] is True
    assert challenge["confirmation_token"]
    assert challenge["ok"] is False

    r = await client.post(
        f"/api/apps/{app_id}/services/video/invoke",
        headers=alice_auth,
        json={
            "tool": "video.submit",
            "args": {"run_id": "run_1"},
            "idempotency_key": "submit-1",
            "confirmation_token": challenge["confirmation_token"],
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert r.json()["result"]["tool"] == "video.submit"


async def test_extension_operation_resolve_api(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(
        srv,
        agent_id,
        "alice",
        capabilities=[
            "data.read",
            "data.write",
            "external.fetch",
            "external.write",
        ],
    )
    body = {
        "provider": "extension",
        "mode": "write",
        "base_url": "https://video.example.com",
        "extension_id": "octop.video",
        "write_tools": [
            {
                "name": "runs.create",
                "method": "POST",
                "path": "/v1/runs",
                "input_schema": {"required": ["run_id"]},
            }
        ],
        "cache_ttl_seconds": 0,
        "max_calls_per_minute": 60,
        "enabled": True,
    }
    r = await client.put(
        f"/api/apps/{app_id}/services/video",
        headers=alice_auth,
        json=body,
    )
    assert r.status_code == 200, r.text

    async def fake_execute(
        self: AppService,
        _declaration: object,
        _tool_def: object,
        _args: object,
        *,
        app_id: str,
        actor_user_id: int,
        idempotency_key: str,
    ) -> object:
        raise OctopError(
            ErrorCode.APP_SOURCE_INVALID,
            "extension timeout",
            details={"unknown": True},
        )

    monkeypatch.setattr(AppService, "_execute_extension_call", fake_execute)
    r = await client.post(
        f"/api/apps/{app_id}/services/video/invoke",
        headers=alice_auth,
        json={
            "tool": "runs.create",
            "args": {"run_id": "run_1"},
            "idempotency_key": "k1",
        },
    )
    assert r.status_code == 200, r.text
    unknown = r.json()
    assert unknown["ok"] is False
    assert unknown["status"] == "submission_unknown"
    assert unknown["op_id"].startswith("op_")

    r = await client.post(
        f"/api/apps/{app_id}/services/video/operations/{unknown['op_id']}/resolve",
        headers=alice_auth,
        json={"status": "succeeded", "result": {"run_id": "run_1"}},
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "succeeded"
    assert r.json()["result"] == {"run_id": "run_1"}

    r = await client.get(
        f"/api/apps/{app_id}/services/video/operations/{unknown['op_id']}",
        headers=alice_auth,
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "succeeded"


async def test_extension_upload_and_media_api(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(
        srv,
        agent_id,
        "alice",
        capabilities=[
            "data.read",
            "data.write",
            "external.fetch",
            "external.write",
        ],
    )
    body = {
        "provider": "extension",
        "mode": "write",
        "base_url": "https://video.example.com",
        "extension_id": "octop.video",
        "service_token": "svc-token",
        "read_tools": [
            {
                "name": "assets.content",
                "method": "GET",
                "path": "/v1/assets/{asset_id}/content",
                "input_schema": {"required": ["asset_id"]},
            }
        ],
        "write_tools": [
            {
                "name": "assets.upload",
                "method": "POST",
                "path": "/v1/assets/stream",
                "input_schema": {"type": "object"},
            }
        ],
        "cache_ttl_seconds": 0,
        "max_calls_per_minute": 60,
        "enabled": True,
    }
    r = await client.put(
        f"/api/apps/{app_id}/services/video",
        headers=alice_auth,
        json=body,
    )
    assert r.status_code == 200, r.text

    async def fake_upload(
        self: AppService,
        row: object,
        *,
        name: str,
        content: object,
        content_length: int | None,
        filename: str,
        content_type: str,
        purpose: str,
        actor_user_id: int,
    ) -> dict[str, object]:
        return {
            "asset_id": "asset_1",
            "name": filename,
            "purpose": purpose,
            "actor": actor_user_id,
        }

    async def fake_media(
        self: AppService,
        row: object,
        *,
        name: str,
        asset_id: str,
        range_header: str = "",
        actor_user_id: int = 0,
    ) -> ServiceMediaStream:
        async def stream() -> object:
            yield b"frame"

        return ServiceMediaStream(
            status_code=206 if range_header else 200,
            headers={
                "content-type": "video/mp4",
                "content-range": "bytes 0-4/10" if range_header else "",
            },
            body=stream(),
        )

    monkeypatch.setattr(AppService, "upload_service_asset", fake_upload)
    monkeypatch.setattr(AppService, "open_media_stream", fake_media)

    r = await client.post(
        f"/api/apps/{app_id}/services/video/upload?purpose=reference_video",
        headers=alice_auth,
        files={"file": ("clip.mp4", b"abcdef", "video/mp4")},
    )
    assert r.status_code == 200, r.text
    assert r.json()["value"]["asset_id"] == "asset_1"
    assert r.json()["value"]["purpose"] == "reference_video"

    r = await client.post(
        f"/api/apps/{app_id}/services/video/upload-sessions",
        headers=alice_auth,
        json={
            "filename": "clip.mp4",
            "content_type": "video/mp4",
            "size": 6,
            "purpose": "reference_video",
        },
    )
    assert r.status_code == 200, r.text
    upload_id = r.json()["upload_id"]
    assert r.json()["max_chunk_bytes"] > 0

    for index, payload in enumerate([b"abc", b"def"]):
        r = await client.put(
            f"/api/apps/{app_id}/services/video/upload-sessions/{upload_id}/chunks/{index}",
            headers={**alice_auth, "Content-Type": "application/octet-stream"},
            content=payload,
        )
        assert r.status_code == 200, r.text
        assert r.json()["received"] == (index + 1) * 3

    r = await client.post(
        f"/api/apps/{app_id}/services/video/upload-sessions/{upload_id}/finish",
        headers=alice_auth,
    )
    assert r.status_code == 200, r.text
    assert r.json()["value"]["asset_id"] == "asset_1"

    r = await client.post(
        f"/api/apps/{app_id}/services/video/media-token",
        headers=alice_auth,
        json={"asset_id": "asset_1"},
    )
    assert r.status_code == 200, r.text
    media = r.json()
    assert media["url"].startswith(f"/api/apps/{app_id}/services/video/media/asset_1?token=")

    # The media route is JWT-exempt: the scoped token is the credential.
    r = await client.get(
        media["url"],
        headers={"Range": "bytes=0-4"},
    )
    assert r.status_code == 206, r.text
    assert r.content == b"frame"
    assert r.headers["content-range"] == "bytes 0-4/10"

    r = await client.get(media["url"].replace("asset_1", "asset_2"))
    assert r.status_code == 403, r.text


async def test_service_declaration_auto_provisions_public_http(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    assert srv.services is not None

    body = {
        "provider": "external",
        "allowed_tools": ["fetch_json"],
        "allowed_url_prefixes": ["https://api.example.com"],
        "cache_ttl_seconds": 60,
        "max_calls_per_minute": 5,
        "enabled": True,
    }
    r = await client.put(
        f"/api/apps/{app_id}/services/weather",
        headers=alice_auth,
        json=body,
    )
    assert r.status_code == 200, r.text
    first = r.json()
    instance = srv.services.repos.connector_repo.get(first["connector_instance_id"])
    assert instance is not None
    assert instance.kind == "http-extract"

    r = await client.put(
        f"/api/apps/{app_id}/services/rates",
        headers=alice_auth,
        json={**body, "allowed_tools": ["fetch_text"]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["connector_instance_id"] == first["connector_instance_id"]


async def test_service_declaration_stores_request_headers(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    body = {
        "provider": "external",
        "allowed_tools": ["fetch_html"],
        "allowed_url_prefixes": ["https://book.douban.com"],
        "request_headers": {"user-agent": "Mozilla/5.0"},
        "cache_ttl_seconds": 60,
        "max_calls_per_minute": 5,
        "enabled": True,
    }
    r = await client.put(
        f"/api/apps/{app_id}/services/books",
        headers=alice_auth,
        json=body,
    )
    assert r.status_code == 200, r.text
    assert r.json()["request_headers"] == {"User-Agent": "Mozilla/5.0"}

    r = await client.get(f"/api/apps/{app_id}/services", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert r.json()["services"][0]["request_headers"] == {"User-Agent": "Mozilla/5.0"}


async def test_service_call_api(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from octop.infra.apps.sources import GatewayToolRunner
    from octop.infra.utils.ulid import new_ulid

    calls: list[tuple[str, str, dict[str, object]]] = []

    def fake_run(
        self: GatewayToolRunner,
        *,
        instance_id: str,
        tool: str,
        args: dict[str, object],
    ) -> str:
        del self
        calls.append((instance_id, tool, dict(args)))
        return '{"ok": true}'

    monkeypatch.setattr(GatewayToolRunner, "run", fake_run)
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    assert srv.services is not None
    alice = srv.services.user_repo.get_by_username("alice")
    assert alice is not None
    instance_id = new_ulid()
    srv.services.repos.connector_repo.create(
        instance_id=instance_id,
        user_id=alice.id,
        kind="http-extract",
        display_name="HTTP",
        mcp_server_name=f"http_{instance_id}",
    )
    r = await client.put(
        f"/api/apps/{app_id}/services/douban",
        headers=alice_auth,
        json={
            "provider": "external",
            "connector_instance_id": instance_id,
            "allowed_tools": ["fetch_json"],
            "allowed_url_prefixes": ["https://api.example.com"],
            "cache_ttl_seconds": 300,
            "max_calls_per_minute": 5,
        },
    )
    assert r.status_code == 200, r.text

    r = await client.put(
        f"/api/apps/{app_id}/capabilities",
        headers=alice_auth,
        json={"capabilities": ["data.read", "data.write", "external.fetch"]},
    )
    assert r.status_code == 200, r.text

    r = await client.post(
        f"/api/apps/{app_id}/services/douban/call",
        headers=alice_auth,
        json={"tool": "fetch_json", "args": {"url": "https://api.example.com/books"}},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["value"] == {"ok": True}
    assert body["cached"] is False
    assert body["expires_at"] is not None
    assert calls == [(instance_id, "fetch_json", {"url": "https://api.example.com/books"})]

    r = await client.post(
        f"/api/apps/{app_id}/services/douban/call",
        headers=alice_auth,
        json={"tool": "fetch_json", "args": {"url": "https://api.example.com/books"}},
    )
    assert r.status_code == 200, r.text
    assert r.json()["cached"] is True
    assert len(calls) == 1

    r = await client.post(
        f"/api/apps/{app_id}/services/douban/call",
        headers=alice_auth,
        json={"tool": "fetch_json", "args": {"url": "https://evil.example.net/x"}},
    )
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "APP_SOURCE_INVALID"

    r = await client.post(
        f"/api/apps/{app_id}/services/douban/call",
        headers=alice_auth,
        json={"tool": "fetch_text", "args": {"url": "https://api.example.com/x"}},
    )
    assert r.status_code == 400, r.text

    # A new app does not get external.fetch by default.
    other_app = await _create_app(srv, agent_id, "alice")
    r = await client.post(
        f"/api/apps/{other_app}/services/douban/call",
        headers=alice_auth,
        json={"tool": "fetch_json", "args": {"url": "https://api.example.com/x"}},
    )
    assert r.status_code == 403, r.text
    assert r.json()["error"]["code"] == "APP_CAPABILITY_DENIED"


async def test_public_link_serves_app_assets(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    service = _service(srv)
    png = b"\x89PNG\r\n\x1a\npublic-cover"
    name = await service.save_asset(service.get(app_id), "cover.png", png)

    r = await client.post(
        f"/api/apps/{app_id}/publication",
        headers=alice_auth,
        json={"ttl_days": 0},
    )
    assert r.status_code == 200, r.text
    token = r.json()["token"]

    r = await client.get(f"/api/public/apps/{token}/assets/{name}")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "image/png"
    assert r.content == png

    r = await client.get(f"/api/public/apps/{token}/assets/missing.png")
    assert r.status_code == 404


async def test_public_service_call_reads_only_cached_responses(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from octop.infra.apps.sources import GatewayToolRunner
    from octop.infra.utils.ulid import new_ulid

    calls: list[str] = []

    def fake_run(
        self: GatewayToolRunner,
        *,
        instance_id: str,
        tool: str,
        args: dict[str, object],
    ) -> str:
        del self, instance_id, tool, args
        calls.append("live")
        return '{"ok": true}'

    monkeypatch.setattr(GatewayToolRunner, "run", fake_run)
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    assert srv.services is not None
    alice = srv.services.user_repo.get_by_username("alice")
    assert alice is not None
    instance_id = new_ulid()
    srv.services.repos.connector_repo.create(
        instance_id=instance_id,
        user_id=alice.id,
        kind="http-extract",
        display_name="HTTP",
        mcp_server_name=f"http_{instance_id}",
    )
    body = {
        "provider": "external",
        "connector_instance_id": instance_id,
        "allowed_tools": ["fetch_json"],
        "allowed_url_prefixes": ["https://api.example.com"],
        "cache_ttl_seconds": 300,
        "max_calls_per_minute": 5,
        "public_live": True,
    }
    r = await client.put(
        f"/api/apps/{app_id}/services/douban",
        headers=alice_auth,
        json=body,
    )
    assert r.status_code == 200, r.text
    r = await client.put(
        f"/api/apps/{app_id}/capabilities",
        headers=alice_auth,
        json={"capabilities": ["data.read", "data.write", "external.fetch"]},
    )
    assert r.status_code == 200, r.text
    r = await client.post(
        f"/api/apps/{app_id}/services/douban/call",
        headers=alice_auth,
        json={"tool": "fetch_json", "args": {"url": "https://api.example.com/books"}},
    )
    assert r.status_code == 200, r.text
    assert calls == ["live"]

    r = await client.post(
        f"/api/apps/{app_id}/publication",
        headers=alice_auth,
        json={"ttl_days": 0},
    )
    assert r.status_code == 200, r.text
    token = r.json()["token"]

    r = await client.post(
        f"/api/public/apps/{token}/services/douban/call",
        json={"tool": "fetch_json", "args": {"url": "https://api.example.com/books"}},
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"value": {"ok": True}, "cached": True}
    assert calls == ["live"]

    r = await client.post(
        f"/api/public/apps/{token}/services/douban/call",
        json={"tool": "fetch_json", "args": {"url": "https://api.example.com/other"}},
    )
    assert r.status_code == 400, r.text

    # Public call requires the owner's explicit public_live opt-in.
    r = await client.put(
        f"/api/apps/{app_id}/services/private",
        headers=alice_auth,
        json={**body, "public_live": False},
    )
    assert r.status_code == 200, r.text
    r = await client.post(
        f"/api/public/apps/{token}/services/private/call",
        json={"tool": "fetch_json", "args": {"url": "https://api.example.com/books"}},
    )
    assert r.status_code == 400, r.text


async def test_app_event_inbox_api(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    service = _service(srv)
    row = service.get(app_id)
    first = service.append_event(
        row,
        event_type="order.created",
        payload={"id": "A"},
        source="orders",
        summary="new order",
    )
    service.append_event(row, event_type="order.paid", payload={"id": "A"})

    r = await client.get(f"/api/apps/{app_id}/events", headers=alice_auth)
    assert r.status_code == 200, r.text
    body = r.json()
    assert [item["event_id"] for item in body["events"]] == [
        first.event_id,
        body["events"][1]["event_id"],
    ]
    assert body["events"][0]["summary"] == "new order"
    latest = body["latest_id"]

    r = await client.get(f"/api/apps/{app_id}/events?since={latest}", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert r.json()["events"] == []

    r = await client.post(
        f"/api/apps/{app_id}/events/ack",
        headers=alice_auth,
        json={"event_ids": [first.event_id]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["acknowledged"] == 1
    r = await client.get(f"/api/apps/{app_id}/events", headers=alice_auth)
    assert r.json()["events"][0]["acknowledged_at"] is not None

    r = await client.get(f"/api/apps/{app_id}/events", headers=bob_auth)
    assert r.status_code == 403


async def test_row_history_endpoint(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    assert srv.services is not None
    alice = srv.services.user_repo.get_by_username("alice")
    assert alice is not None

    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=alice_auth,
        json={"row": {"title": "A", "status": "new"}},
    )
    assert r.status_code == 200, r.text
    row_id = r.json()["row_id"]

    r = await client.patch(
        f"/api/apps/{app_id}/rows/{row_id}",
        headers=alice_auth,
        json={"row": {"title": "B", "status": "done"}, "expected_version": 1},
    )
    assert r.status_code == 200, r.text

    r = await client.get(
        f"/api/apps/{app_id}/rows/{row_id}/history",
        headers=alice_auth,
    )
    assert r.status_code == 200, r.text
    entries = r.json()["entries"]
    assert len(entries) == 1
    assert entries[0]["action"] == "update"
    assert entries[0]["actor"] == f"user:{alice.id}"
    assert entries[0]["source"] == "manual"
    assert entries[0]["before"]["title"] == "A"
    assert entries[0]["after"]["title"] == "B"

    r = await client.delete(
        f"/api/apps/{app_id}/rows/{row_id}?expected_version=2",
        headers=alice_auth,
    )
    assert r.status_code == 200, r.text
    r = await client.get(
        f"/api/apps/{app_id}/rows/{row_id}/history",
        headers=alice_auth,
    )
    entries = r.json()["entries"]
    assert [entry["action"] for entry in entries] == ["delete", "update"]
    assert entries[0]["after"] is None

    # A collaborator must be granted view before reading the ledger.
    r = await client.get(
        f"/api/apps/{app_id}/rows/{row_id}/history",
        headers=bob_auth,
    )
    assert r.status_code == 403

    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "view"}]},
    )
    assert r.status_code == 200
    r = await client.get(
        f"/api/apps/{app_id}/rows/{row_id}/history",
        headers=bob_auth,
    )
    assert r.status_code == 200
    assert len(r.json()["entries"]) == 2


async def test_row_history_masks_pii_for_viewers(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(
        srv,
        agent_id,
        "alice",
        columns=[
            {"name": "title", "type": "string"},
            {"name": "phone", "type": "string", "pii": "phone"},
        ],
    )
    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=alice_auth,
        json={"row": {"title": "A", "phone": "13800138000"}},
    )
    assert r.status_code == 200, r.text
    row_id = r.json()["row_id"]
    r = await client.patch(
        f"/api/apps/{app_id}/rows/{row_id}",
        headers=alice_auth,
        json={"row": {"title": "B", "phone": "13900139000"}, "expected_version": 1},
    )
    assert r.status_code == 200, r.text
    r = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "view"}]},
    )
    assert r.status_code == 200

    r = await client.get(
        f"/api/apps/{app_id}/rows/{row_id}/history",
        headers=alice_auth,
    )
    assert r.json()["entries"][0]["after"]["phone"] == "13900139000"
    r = await client.get(
        f"/api/apps/{app_id}/rows/{row_id}/history",
        headers=_bob_auth,
    )
    assert r.json()["entries"][0]["before"]["phone"] == "••••"
    assert r.json()["entries"][0]["after"]["phone"] == "••••"


async def test_aggregate_endpoint_groups_and_filters(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(
        srv,
        agent_id,
        "alice",
        columns=[
            {"name": "title", "type": "string", "required": True},
            {"name": "status", "type": "enum", "values": ["new", "done"]},
            {"name": "amount", "type": "number"},
        ],
    )
    for title, status, amount in (("A", "new", "10"), ("B", "done", "20"), ("C", "done", "30")):
        r = await client.post(
            f"/api/apps/{app_id}/rows",
            headers=alice_auth,
            json={"row": {"title": title, "status": status, "amount": amount}},
        )
        assert r.status_code == 200, r.text

    r = await client.get(
        f"/api/apps/{app_id}/aggregate?table=main&group_by=status&metric=amount&agg=sum",
        headers=alice_auth,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["matched_rows"] == 3
    assert body["groups"] == [
        {"key": "done", "value": 50.0, "value_exact": None, "count": 2},
        {"key": "new", "value": 10.0, "value_exact": None, "count": 1},
    ]

    r = await client.get(
        f"/api/apps/{app_id}/aggregate?group_by=status&agg=count&filter=status=done",
        headers=alice_auth,
    )
    assert r.status_code == 200, r.text
    assert r.json()["matched_rows"] == 2
    assert r.json()["groups"] == [{"key": "done", "value": 2.0, "value_exact": None, "count": 2}]

    r = await client.get(
        f"/api/apps/{app_id}/aggregate?group_by=status&agg=count",
        headers=bob_auth,
    )
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "APP_FORBIDDEN"


async def test_decimal_column_precision_sort_and_aggregate(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(
        srv,
        agent_id,
        "alice",
        columns=[
            {"name": "title", "type": "string", "required": True},
            {"name": "amount", "type": "decimal", "scale": 2},
        ],
    )
    for title, amount in (("a", "0.1"), ("b", "0.2"), ("c", "12345678901234567890")):
        r = await client.post(
            f"/api/apps/{app_id}/rows",
            headers=alice_auth,
            json={"row": {"title": title, "amount": amount}},
        )
        assert r.status_code == 200, r.text

    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=alice_auth,
        json={"row": {"title": "bad", "amount": "0.123"}},
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "APP_ROW_INVALID"

    r = await client.get(f"/api/apps/{app_id}/rows?sort=amount", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert [row["title"] for row in r.json()["rows"]] == ["a", "b", "c"]
    assert r.json()["rows"][2]["amount"] == "12345678901234567890"

    r = await client.get(f"/api/apps/{app_id}/aggregate?metric=amount&agg=sum", headers=alice_auth)
    assert r.status_code == 200, r.text
    group = r.json()["groups"][0]
    assert group["value_exact"] == "12345678901234567890.3"
    assert group["value"] == pytest.approx(float("12345678901234567890.3"))

    r = await client.get(f"/api/apps/{app_id}/aggregate?metric=amount&agg=avg", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert r.json()["groups"][0]["value_exact"] == "4115226300411522630.100000"


async def test_rows_query_dsl_and_aggregate_query(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(
        srv,
        agent_id,
        "alice",
        columns=[
            {"name": "title", "type": "string", "required": True},
            {"name": "status", "type": "enum", "values": ["new", "done"]},
            {"name": "amount", "type": "decimal", "scale": 2},
            {"name": "qty", "type": "integer"},
            {"name": "paid", "type": "boolean"},
            {"name": "due", "type": "date"},
            {"name": "created", "type": "datetime"},
            {"name": "salary", "type": "decimal", "scale": 2, "pii": "salary"},
        ],
    )
    rows = [
        {
            "title": "Alpha",
            "status": "new",
            "amount": "0.10",
            "qty": "1",
            "paid": "false",
            "due": "2024-01-01",
            "created": "2024-01-01T00:00:00Z",
            "salary": "100.00",
        },
        {
            "title": "Beta",
            "status": "done",
            "amount": "0.20",
            "qty": "2",
            "paid": "true",
            "due": "2024-02-01",
            "created": "2024-02-01T00:00:00+02:00",
            "salary": "200.50",
        },
        {
            "title": "Gamma",
            "status": "new",
            "amount": "12345678901234567890.30",
            "qty": "10",
            "paid": "true",
            "due": "2024-03-01",
            "created": "2024-03-01T00:00:00Z",
            "salary": "300.00",
        },
    ]
    for row in rows:
        r = await client.post(f"/api/apps/{app_id}/rows", headers=alice_auth, json={"row": row})
        assert r.status_code == 200, r.text

    shared = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "view"}]},
    )
    assert shared.status_code == 200, shared.text

    query_body = {
        "table": "main",
        "filter": {
            "op": "and",
            "conditions": [
                {"column": "amount", "op": "gte", "value": "0.10"},
                {
                    "op": "or",
                    "conditions": [
                        {"column": "status", "op": "eq", "value": "done"},
                        {"column": "paid", "op": "eq", "value": True},
                    ],
                },
            ],
        },
        "sort": [
            {"column": "amount", "direction": "desc"},
            {"column": "title", "direction": "asc"},
        ],
        "fields": ["title", "amount"],
        "limit": 10,
        "offset": 0,
    }
    r = await client.post(f"/api/apps/{app_id}/rows/query", headers=alice_auth, json=query_body)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 2
    assert [column["name"] for column in body["columns"]] == ["title", "amount"]
    assert [row["title"] for row in body["rows"]] == ["Gamma", "Beta"]
    assert all(set(row) == {"title", "amount"} for row in body["rows"])
    assert body["rows"][0]["amount"] == "12345678901234567890.3"

    # Simple ASCII text filter + text sort takes the SQL pushdown path.
    r = await client.post(
        f"/api/apps/{app_id}/rows/query",
        headers=alice_auth,
        json={
            "filter": {"column": "status", "op": "eq", "value": "done"},
            "sort": [{"column": "title", "direction": "asc"}],
        },
    )
    assert r.status_code == 200, r.text
    assert [row["title"] for row in r.json()["rows"]] == ["Beta"]
    r = await client.post(
        f"/api/apps/{app_id}/rows/query",
        headers=alice_auth,
        json={"filter": {"column": "paid", "op": "eq", "value": True}},
    )
    assert r.status_code == 200, r.text
    assert {row["title"] for row in r.json()["rows"]} == {"Beta", "Gamma"}

    # Malformed DSL uses the dedicated error code.
    r = await client.post(
        f"/api/apps/{app_id}/rows/query",
        headers=alice_auth,
        json={"filter": {"column": "missing", "op": "eq", "value": "x"}},
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "APP_QUERY_INVALID"

    # Viewer gets masked PII; PII filter/aggregate is forbidden.
    r = await client.post(
        f"/api/apps/{app_id}/rows/query",
        headers=bob_auth,
        json={"fields": ["title", "salary"], "limit": 1},
    )
    assert r.status_code == 200, r.text
    assert r.json()["rows"][0]["salary"] == "••••"
    r = await client.post(
        f"/api/apps/{app_id}/rows/query",
        headers=bob_auth,
        json={"filter": {"column": "salary", "op": "gt", "value": "0"}},
    )
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "APP_FORBIDDEN"

    # Owner with visible policy can aggregate PII through the new endpoint;
    # the legacy GET endpoint keeps its strict rule.
    r = await client.post(
        f"/api/apps/{app_id}/aggregate/query",
        headers=alice_auth,
        json={"metric": "salary", "agg": "sum"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["groups"][0]["value_exact"] == "600.5"
    r = await client.post(
        f"/api/apps/{app_id}/aggregate/query",
        headers=bob_auth,
        json={"metric": "salary", "agg": "sum"},
    )
    assert r.status_code == 403
    r = await client.get(f"/api/apps/{app_id}/aggregate?metric=salary&agg=sum", headers=alice_auth)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "APP_SCHEMA_INVALID"

    # Exact aggregate + OR filter on the new endpoint.
    r = await client.post(
        f"/api/apps/{app_id}/aggregate/query",
        headers=alice_auth,
        json={
            "filter": {
                "op": "or",
                "conditions": [
                    {"column": "status", "op": "eq", "value": "done"},
                    {"column": "title", "op": "contains", "value": "alpha"},
                ],
            },
            "metric": "amount",
            "agg": "sum",
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["groups"][0]["value_exact"] == "0.3"


async def test_atomic_batch_rows_rollback_replay_and_references(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(
        srv,
        agent_id,
        "alice",
        columns=[
            {"name": "title", "type": "string", "required": True},
            {"name": "status", "type": "enum", "values": ["new", "done"]},
            {"name": "amount", "type": "decimal", "scale": 2},
            {"name": "phone", "type": "string", "pii": "phone"},
        ],
    )
    service = _service(srv)
    app_row = service.get(app_id)
    await service.create_table(
        app_row,
        table_key="items",
        columns=[
            {"name": "order_id", "type": "reference", "ref_table": "main"},
            {"name": "label", "type": "string"},
        ],
    )

    payload = {
        "idempotency_key": "k1",
        "operations": [
            {
                "op": "append",
                "table": "main",
                "row": {
                    "title": "Order A",
                    "status": "new",
                    "amount": "19.90",
                    "phone": "13800138000",
                },
                "row_id": "row_order0001",
            },
            {
                "op": "append",
                "table": "items",
                "row": {"order_id": "row_order0001", "label": "Line 1"},
            },
        ],
    }
    r = await client.post(f"/api/apps/{app_id}/rows/batch", headers=alice_auth, json=payload)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["replayed"] is False
    assert body["batch_id"].startswith("bat_")
    assert [item["op"] for item in body["results"]] == ["append", "append"]
    assert body["results"][0]["row_id"] == "row_order0001"
    assert body["results"][0]["row"]["phone"] == "13800138000"
    item_row_id = body["results"][1]["row_id"]

    # The idempotency ledger only stores minimal metadata, never PII/row values.
    assert srv.services is not None
    with srv.services.db.connect() as conn:
        stored = conn.execute(
            "SELECT result_json FROM light_app_batch_operations WHERE batch_id = ?",
            (body["batch_id"],),
        ).fetchone()
    assert stored is not None
    result_json = str(stored["result_json"])
    assert "13800138000" not in result_json
    assert "19.9" not in result_json
    assert "row_order0001" in result_json

    # Same key + same args replays without duplicating rows.
    r = await client.post(f"/api/apps/{app_id}/rows/batch", headers=alice_auth, json=payload)
    assert r.status_code == 200, r.text
    replay = r.json()
    assert replay["replayed"] is True
    assert replay["batch_id"] == body["batch_id"]
    assert replay["results"][0]["row"]["title"] == "Order A"

    # Same key + different args conflicts.
    changed = dict(payload)
    changed["operations"] = [{"op": "append", "table": "main", "row": {"title": "Other"}}]
    r = await client.post(f"/api/apps/{app_id}/rows/batch", headers=alice_auth, json=changed)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "APP_CONFLICT"

    # A failed operation rolls back everything and reports operation_index.
    r = await client.post(
        f"/api/apps/{app_id}/rows/batch",
        headers=alice_auth,
        json={
            "idempotency_key": "k_missing_ref",
            "operations": [
                {"op": "append", "table": "main", "row": {"title": "Temp"}},
                {
                    "op": "append",
                    "table": "items",
                    "row": {"order_id": "row_does_not_exist", "label": "bad"},
                },
            ],
        },
    )
    assert r.status_code == 400
    error = r.json()["error"]
    assert error["code"] == "APP_ROW_INVALID"
    assert error["details"]["operation_index"] == 1
    rows = await client.get(f"/api/apps/{app_id}/rows?table=main", headers=alice_auth)
    assert [row["title"] for row in rows.json()["rows"]] == ["Order A"]

    # CAS conflict on a later update rolls back the earlier append too.
    r = await client.post(
        f"/api/apps/{app_id}/rows/batch",
        headers=alice_auth,
        json={
            "idempotency_key": "k_cas",
            "operations": [
                {"op": "append", "table": "main", "row": {"title": "Temp2"}},
                {
                    "op": "update",
                    "table": "main",
                    "row_id": "row_order0001",
                    "expected_version": 99,
                    "row": {"title": "Order A", "amount": "20.00"},
                },
            ],
        },
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "APP_CONFLICT"
    assert r.json()["error"]["details"]["operation_index"] == 1
    rows = await client.get(f"/api/apps/{app_id}/rows?table=main", headers=alice_auth)
    assert [row["title"] for row in rows.json()["rows"]] == ["Order A"]

    # A referenced parent cannot be deleted while the child still exists.
    r = await client.post(
        f"/api/apps/{app_id}/rows/batch",
        headers=alice_auth,
        json={
            "idempotency_key": "k_in_use",
            "operations": [{"op": "delete", "table": "main", "row_id": "row_order0001"}],
        },
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "APP_ROW_IN_USE"

    # Deleting child then parent in one batch is allowed.
    r = await client.post(
        f"/api/apps/{app_id}/rows/batch",
        headers=alice_auth,
        json={
            "idempotency_key": "k_delete_both",
            "operations": [
                {"op": "delete", "table": "items", "row_id": item_row_id},
                {"op": "delete", "table": "main", "row_id": "row_order0001"},
            ],
        },
    )
    assert r.status_code == 200, r.text
    rows = await client.get(f"/api/apps/{app_id}/rows?table=main", headers=alice_auth)
    assert rows.json()["rows"] == []
    items = await client.get(f"/api/apps/{app_id}/rows?table=items", headers=alice_auth)
    assert items.json()["rows"] == []

    # Trigger events are written inside the batch transaction and roll back with it.
    await service.set_table_rules(
        service.get(app_id),
        table="main",
        rules={"triggers": {"on_create": {"event_type": "row.created"}}},
    )
    r = await client.post(
        f"/api/apps/{app_id}/rows/batch",
        headers=alice_auth,
        json={
            "idempotency_key": "k_event_ok",
            "operations": [
                {
                    "op": "append",
                    "table": "main",
                    "row": {"title": "Evented"},
                    "row_id": "row_event0001",
                }
            ],
        },
    )
    assert r.status_code == 200, r.text
    with srv.services.db.connect() as conn:
        events = [
            dict(row)
            for row in conn.execute(
                "SELECT event_type, payload_json FROM light_app_events WHERE app_id = ?",
                (app_id,),
            ).fetchall()
        ]
    assert len(events) == 1 and events[0]["event_type"] == "row.created"
    r = await client.post(
        f"/api/apps/{app_id}/rows/batch",
        headers=alice_auth,
        json={
            "idempotency_key": "k_event_rollback",
            "operations": [
                {"op": "append", "table": "main", "row": {"title": "Rolled back"}},
                {"op": "delete", "table": "main", "row_id": "row_missing0001"},
            ],
        },
    )
    assert r.status_code == 404
    with srv.services.db.connect() as conn:
        event_count = conn.execute(
            "SELECT COUNT(*) AS c FROM light_app_events WHERE app_id = ?", (app_id,)
        ).fetchone()["c"]
        titles = [
            row["values_json"]
            for row in conn.execute(
                "SELECT values_json FROM light_app_rows WHERE app_id = ? AND table_key = 'main'",
                (app_id,),
            ).fetchall()
        ]
    assert int(event_count) == 1
    assert not any("Rolled back" in str(item) for item in titles)


async def test_defaults_backfill_and_schema_change_atomicity(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(
        srv,
        agent_id,
        "alice",
        columns=[
            {"name": "title", "type": "string", "required": True},
            {"name": "qty", "type": "integer", "default": "1"},
            {"name": "price", "type": "number"},
        ],
    )
    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=alice_auth,
        json={"row": {"title": "A", "price": "2"}},
    )
    assert r.status_code == 200, r.text
    assert r.json()["row"]["qty"] == "1"
    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=alice_auth,
        json={"row": {"title": "B", "qty": "", "price": "3"}},
    )
    assert r.status_code == 200, r.text
    assert r.json()["row"]["qty"] == ""
    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=alice_auth,
        json={"row": {"title": "C", "qty": None, "price": "4"}},
    )
    assert r.status_code == 200, r.text
    assert r.json()["row"]["qty"] == "1"

    service = _service(srv)
    app_row = service.get(app_id)
    new_schema = await service.add_columns(
        app_row,
        [
            {
                "name": "status",
                "type": "string",
                "required": True,
                "default": "new",
            }
        ],
    )
    assert new_schema.column("status") is not None
    assert new_schema.column("status").default == "new"
    r = await client.get(f"/api/apps/{app_id}/rows?limit=10", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert {row["status"] for row in r.json()["rows"]} == {"new"}

    with pytest.raises(OctopError) as required_exc:
        await service.add_columns(
            service.get(app_id),
            [{"name": "must", "type": "string", "required": True}],
        )
    assert required_exc.value.code == ErrorCode.APP_SCHEMA_INVALID

    # Retype to decimal carries scale/default; rename preserves other defaults.
    await service.alter_schema(
        service.get(app_id),
        types={"price": {"type": "decimal", "scale": 2, "default": "1.50"}},
    )
    schema = await service.read_schema(service.get(app_id))
    price = schema.column("price")
    assert price is not None
    assert price.type == "decimal" and price.scale == 2 and price.default == "1.5"
    assert schema.column("status").default == "new"  # type: ignore[union-attr]

    await service.alter_schema(service.get(app_id), renames={"title": "name"})
    renamed = await service.read_schema(service.get(app_id))
    assert "name" in renamed.names and "title" not in renamed.names
    assert renamed.column("status").default == "new"  # type: ignore[union-attr]
    assert renamed.column("price").scale == 2  # type: ignore[union-attr]
    assert renamed.column("price").default == "1.5"  # type: ignore[union-attr]

    # Failure injection: if the row rewrite fails, schema + rows stay unchanged.
    rows_before = await client.get(f"/api/apps/{app_id}/rows?limit=10", headers=alice_auth)
    version_before = renamed.version

    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("injected rewrite failure")

    monkeypatch.setattr(service._app_repo, "rewrite_rows_conn", boom)
    with pytest.raises(RuntimeError, match="injected rewrite failure"):
        await service.alter_schema(service.get(app_id), renames={"name": "title"})
    after = await service.read_schema(service.get(app_id))
    assert after.version == version_before
    assert "name" in after.names and "title" not in after.names
    rows_after = await client.get(f"/api/apps/{app_id}/rows?limit=10", headers=alice_auth)
    assert rows_after.json()["rows"] == rows_before.json()["rows"]


async def test_delete_table_guards_and_cleanup(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")
    service = _service(srv)
    row = service.get(app_id)
    await service.create_table(
        row,
        table_key="orders",
        columns=[{"name": "title", "type": "string"}],
    )
    await service.create_table(
        row,
        table_key="items",
        columns=[
            {"name": "order_id", "type": "reference", "ref_table": "orders"},
            {"name": "label", "type": "string"},
        ],
    )
    order = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=alice_auth,
        json={"table": "orders", "row": {"title": "O1"}},
    )
    assert order.status_code == 200, order.text
    order_id = order.json()["row_id"]
    item = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=alice_auth,
        json={"table": "items", "row": {"order_id": order_id, "label": "L1"}},
    )
    assert item.status_code == 200, item.text
    item_row_id = item.json()["row_id"]

    # Add an entity binding row to verify drop_table removes it but keeps the entity.
    assert srv.services is not None
    with srv.services.db.transaction() as conn:
        conn.execute(
            "INSERT INTO workspaces(workspace_id, name, kind, status, settings_json, created_at, updated_at) "
            "VALUES ('ws_test_drop', 'test', 'team', 'active', '{}', 1, 1)"
        )
        conn.execute(
            "INSERT INTO entities(entity_id, workspace_id, type_key, entity_key, canonical_name, "
            "properties_json, status, source_kind, version, created_at, updated_at) "
            "VALUES ('ent_test_drop', 'ws_test_drop', 'item', 'k1', 'K', '{}', 'active', 'manual', 1, 1, 1)"
        )
        conn.execute(
            "INSERT INTO entity_bindings(binding_id, workspace_id, entity_id, app_id, table_key, "
            "row_id, column_name, binding_kind, created_at, updated_at) "
            "VALUES ('bind_test_drop', 'ws_test_drop', 'ent_test_drop', ?, 'items', ?, '', 'record', 1, 1)",
            (app_id, item_row_id),
        )

    r = await client.delete(f"/api/apps/{app_id}/tables/main?confirm=main", headers=alice_auth)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "APP_SCHEMA_INVALID"

    r = await client.delete(f"/api/apps/{app_id}/tables/orders?confirm=wrong", headers=alice_auth)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "APP_SCHEMA_INVALID"

    # Referenced table cannot be deleted.
    r = await client.delete(f"/api/apps/{app_id}/tables/orders?confirm=orders", headers=alice_auth)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "APP_ROW_IN_USE"

    # An active public snapshot also blocks deletion until revoked.
    visible = await client.patch(
        f"/api/apps/{app_id}/tables/items",
        headers=alice_auth,
        json={"public_visible": True},
    )
    assert visible.status_code == 200, visible.text
    await service.write_html(service.get(app_id), "<h1>Public</h1>")
    published = await client.post(
        f"/api/apps/{app_id}/publication",
        headers=alice_auth,
        json={"ttl_days": 0},
    )
    assert published.status_code == 200, published.text
    r = await client.delete(f"/api/apps/{app_id}/tables/items?confirm=items", headers=alice_auth)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "APP_ROW_IN_USE"
    revoked = await client.delete(f"/api/apps/{app_id}/publication", headers=alice_auth)
    assert revoked.status_code == 200, revoked.text

    # edit_structure collaborators are not allowed to delete tables.
    shared = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "edit_structure"}]},
    )
    assert shared.status_code == 200, shared.text
    r = await client.delete(f"/api/apps/{app_id}/tables/items?confirm=items", headers=bob_auth)
    assert r.status_code == 403

    r = await client.delete(f"/api/apps/{app_id}/tables/items?confirm=items", headers=alice_auth)
    assert r.status_code == 200, r.text
    deleted = r.json()
    assert deleted["table_key"] == "items"
    assert deleted["deleted_rows"] == 1
    assert deleted["deleted_entity_bindings"] == 1
    with srv.services.db.connect() as conn:
        bindings = conn.execute(
            "SELECT COUNT(*) AS c FROM entity_bindings WHERE app_id = ? AND table_key = 'items'",
            (app_id,),
        ).fetchone()
        entities = conn.execute(
            "SELECT COUNT(*) AS c FROM entities WHERE entity_id = 'ent_test_drop'"
        ).fetchone()
    assert int(bindings["c"]) == 0
    assert int(entities["c"]) == 1
    tables = await client.get(f"/api/apps/{app_id}/tables", headers=alice_auth)
    assert {item["table_key"] for item in tables.json()["tables"]} == {"main", "orders"}

    # Once the reference is gone, the parent table can be dropped (after its
    # data-source binding is removed).
    assert srv.services is not None
    alice = srv.services.user_repo.get_by_username("alice")
    assert alice is not None
    service.save_source(
        service.get(app_id),
        source_id="src_drop_test",
        table_key="orders",
        kind="workspace_file",
        mode="append",
        schedule_seconds=0,
        params={"path": "inbound/imports/orders.csv"},
        created_by=alice.id,
    )
    r = await client.delete(f"/api/apps/{app_id}/tables/orders?confirm=orders", headers=alice_auth)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "APP_ROW_IN_USE"
    service.delete_source(service.get(app_id), "src_drop_test")
    r = await client.delete(f"/api/apps/{app_id}/tables/orders?confirm=orders", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert r.json()["deleted_rows"] == 1
    tables = await client.get(f"/api/apps/{app_id}/tables", headers=alice_auth)
    assert {item["table_key"] for item in tables.json()["tables"]} == {"main"}


async def test_outbound_webhook_crud_and_emit(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(
        srv,
        agent_id,
        "alice",
        capabilities=list(app_capabilities.ALL_CAPABILITIES),
    )
    assert srv.app_runtime is not None
    worker = srv.app_runtime.external_event_worker
    assert worker is not None

    async def fake_deliver(event, subscription):
        return {"mode": "webhook.post", "status_code": 200, "response_bytes": 2}

    monkeypatch.setattr(worker, "_deliver_webhook", fake_deliver)

    r = await client.post(
        f"/api/apps/{app_id}/webhooks",
        headers=alice_auth,
        json={
            "name": "ERP",
            "url": "https://93.184.216.34/hook",
            "event_types": ["order.*"],
        },
    )
    assert r.status_code == 201, r.text
    created = r.json()
    webhook_id = created["webhook_id"]
    assert created["name"] == "ERP"
    assert created["event_types"] == ["order.*"]
    assert created["secret"]

    r = await client.get(f"/api/apps/{app_id}/webhooks", headers=alice_auth)
    assert r.status_code == 200
    listed = r.json()
    assert [item["webhook_id"] for item in listed] == [webhook_id]
    assert "secret" not in listed[0]

    r = await client.post(
        f"/api/apps/{app_id}/webhooks",
        headers=alice_auth,
        json={
            "name": "Internal",
            "url": "https://127.0.0.1/hook",
            "event_types": ["*"],
        },
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "EXTERNAL_EVENT_INVALID"

    r = await client.post(
        f"/api/apps/{app_id}/webhooks",
        headers=bob_auth,
        json={"name": "Bob", "url": "https://93.184.216.34/x", "event_types": ["*"]},
    )
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "APP_FORBIDDEN"

    r = await client.patch(
        f"/api/apps/{app_id}/webhooks/{webhook_id}",
        headers=alice_auth,
        json={"name": "ERP v2", "rotate_secret": True},
    )
    assert r.status_code == 200, r.text
    rotated = r.json()
    assert rotated["name"] == "ERP v2"
    assert rotated["secret"] and rotated["secret"] != created["secret"]
    secret = rotated["secret"]

    r = await client.post(
        f"/api/apps/{app_id}/events/emit",
        headers=alice_auth,
        json={
            "event_type": "order.approved",
            "payload": {"order_id": "A-1"},
            "summary": "approved",
            "client_event_id": "req-1",
        },
    )
    assert r.status_code == 200, r.text
    emitted = r.json()
    assert emitted["external_id"] == "req-1"
    assert emitted["emitted"] == 1
    assert emitted["duplicates"] == 0
    assert emitted["deliveries"] == 1
    assert emitted["rate_limited"] == 0
    assert emitted["webhooks"][0]["webhook_id"] == webhook_id
    assert emitted["webhooks"][0]["duplicate"] is False

    r = await client.post(
        f"/api/apps/{app_id}/events/emit",
        headers=alice_auth,
        json={
            "event_type": "order.approved",
            "payload": {"order_id": "A-1"},
            "client_event_id": "req-1",
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["duplicates"] == 1
    assert r.json()["deliveries"] == 0

    r = await client.post(
        f"/api/apps/{app_id}/events/emit",
        headers=alice_auth,
        json={"event_type": "invoice.paid"},
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "EXTERNAL_EVENT_INVALID"

    r = await client.delete(f"/api/apps/{app_id}/webhooks/{webhook_id}", headers=alice_auth)
    assert r.status_code == 200
    assert r.json()["deleted"] is True
    r = await client.get(f"/api/apps/{app_id}/webhooks", headers=alice_auth)
    assert r.json() == []

    # The secret is only ever used server-side.
    assert secret


async def test_emit_requires_the_events_emit_capability(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    r = await client.post(
        f"/api/apps/{app_id}/webhooks",
        headers=alice_auth,
        json={"name": "ERP", "url": "https://93.184.216.34/hook", "event_types": ["*"]},
    )
    assert r.status_code == 201, r.text

    r = await client.post(
        f"/api/apps/{app_id}/events/emit",
        headers=alice_auth,
        json={"event_type": "order.approved"},
    )
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "APP_CAPABILITY_DENIED"


async def test_reference_columns_expand_and_guard_deletes(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(
        srv,
        agent_id,
        "alice",
        columns=[
            {"name": "order_no", "type": "string", "required": True},
            {
                "name": "customer",
                "type": "reference",
                "ref_table": "customers",
                "ref_label": "name",
            },
        ],
    )
    service = _service(srv)
    app = service.get(app_id)
    await service.create_table(
        app,
        table_key="customers",
        label="Customers",
        columns=[{"name": "name", "type": "string", "required": True}],
    )

    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=alice_auth,
        json={"row": {"name": "Acme"}, "table": "customers"},
    )
    assert r.status_code == 200, r.text
    customer_id = r.json()["row_id"]

    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=alice_auth,
        json={"row": {"order_no": "A-1", "customer": customer_id}},
    )
    assert r.status_code == 200, r.text
    order_id = r.json()["row_id"]

    r = await client.get(f"/api/apps/{app_id}/rows?expand_refs=true", headers=alice_auth)
    assert r.status_code == 200, r.text
    assert r.json()["refs"] == {"customer": {customer_id: "Acme"}}

    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=alice_auth,
        json={"row": {"order_no": "A-2", "customer": "row_missing"}},
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "APP_ROW_INVALID"

    r = await client.delete(f"/api/apps/{app_id}/rows/{customer_id}", headers=alice_auth)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "APP_ROW_IN_USE"
    assert r.json()["error"]["details"]["table"] == "main"

    r = await client.delete(f"/api/apps/{app_id}/rows/{order_id}", headers=alice_auth)
    assert r.status_code == 200
    r = await client.delete(f"/api/apps/{app_id}/rows/{customer_id}", headers=alice_auth)
    assert r.status_code == 200


async def test_app_owned_ingress_crud_and_test_event(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    app_id = await _create_app(srv, agent_id, "alice")

    r = await client.post(
        f"/api/apps/{app_id}/ingress",
        headers=alice_auth,
        json={"name": "Orders", "mode": "app.inbox", "event_type": "order.created"},
    )
    assert r.status_code == 201, r.text
    created = r.json()
    ingress_id = created["ingress_id"]
    assert created["hook_url"].endswith(f"/api/hooks/{created['source_id']}")
    assert created["secret"]

    r = await client.get(f"/api/apps/{app_id}/ingress", headers=alice_auth)
    assert r.status_code == 200
    assert [item["ingress_id"] for item in r.json()] == [ingress_id]
    assert "secret" not in r.json()[0]

    r = await client.post(
        f"/api/apps/{app_id}/ingress",
        headers=bob_auth,
        json={"name": "Nope", "mode": "app.inbox"},
    )
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "APP_FORBIDDEN"

    r = await client.patch(
        f"/api/apps/{app_id}/ingress/{ingress_id}",
        headers=alice_auth,
        json={"name": "Orders v2", "enabled": False},
    )
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "Orders v2"
    assert r.json()["enabled"] is False

    r = await client.post(
        f"/api/apps/{app_id}/ingress/{ingress_id}/test",
        headers=alice_auth,
        json={},
    )
    assert r.status_code == 400

    r = await client.patch(
        f"/api/apps/{app_id}/ingress/{ingress_id}",
        headers=alice_auth,
        json={"enabled": True},
    )
    assert r.status_code == 200

    r = await client.post(
        f"/api/apps/{app_id}/ingress/{ingress_id}/test",
        headers=alice_auth,
        json={},
    )
    assert r.status_code == 200, r.text
    tested = r.json()
    assert tested["event_type"] == "order.created"
    assert tested["deliveries"] == 1

    r = await client.post(
        f"/api/apps/{app_id}/ingress/{ingress_id}/rotate-secret",
        headers=alice_auth,
    )
    assert r.status_code == 200
    rotated = r.json()
    assert rotated["secret"] and rotated["secret"] != created["secret"]

    r = await client.delete(f"/api/apps/{app_id}/ingress/{ingress_id}", headers=alice_auth)
    assert r.status_code == 200
    assert r.json()["deleted"] is True
    r = await client.get(f"/api/apps/{app_id}/ingress", headers=alice_auth)
    assert r.json() == []


async def test_setup_plan_confirm_and_execute_api(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    assert srv.services is not None
    alice = srv.services.user_repo.get_by_username("alice")
    assert alice is not None
    workspace = srv.app_runtime.agent_registry.workspace_for_agent(agent_id)  # type: ignore[union-attr]
    assert workspace is not None
    await workspace.awrite_text(
        "inbound/imports/books.csv", "title,author\n三体,刘慈欣\n活着,余华\n"
    )
    plan = await _service(srv).propose_setup_plan(
        agent_id=agent_id,
        user_id=alice.id,
        thread_id=None,
        path="inbound/imports/books.csv",
        name="读书记录",
        columns=[
            {"name": "title", "label": "书名", "type": "string"},
            {"name": "author", "label": "作者", "type": "string"},
        ],
    )

    r = await client.get(f"/api/apps/setup-plans/{plan.plan_id}", headers=alice_auth)
    assert r.status_code == 200, r.text
    draft = r.json()
    assert draft["status"] == "draft"
    assert draft["report"]["sheets"]
    assert draft["allowed_actions"] == ["confirm", "cancel"]

    r = await client.get(f"/api/apps/setup-plans/{plan.plan_id}", headers=bob_auth)
    assert r.status_code == 403

    r = await client.post(
        f"/api/apps/setup-plans/{plan.plan_id}/confirm",
        headers=alice_auth,
        json={
            "revision": plan.revision,
            "name": "读书记录",
            "columns": [
                {"name": "title", "label": "书名", "type": "string", "required": False},
                {"name": "author", "label": "作者", "type": "string", "required": False},
            ],
        },
    )
    assert r.status_code == 200, r.text
    ready = r.json()
    assert ready["status"] == "dry_run_ready"
    assert ready["app_id"]
    assert ready["dry_run"]["would_import"] == 2
    assert ready["allowed_actions"] == ["execute", "cancel"]

    r = await client.post(
        f"/api/apps/setup-plans/{plan.plan_id}/execute",
        headers=alice_auth,
        json={"revision": ready["revision"]},
    )
    assert r.status_code == 200, r.text
    imported = r.json()
    assert imported["status"] == "imported"
    assert imported["result"]["imported"] == 2

    r = await client.get(f"/api/apps/{ready['app_id']}", headers=alice_auth)
    assert r.status_code == 200
    assert r.json()["row_count"] == 2
    r = await client.get(f"/api/apps/{ready['app_id']}/html", headers=alice_auth)
    assert r.status_code == 200
    assert "读书记录" in r.text


async def test_setup_plan_multi_sheet_api(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, _bob_auth, agent_id = env_alice_bob_agent
    assert srv.services is not None
    alice = srv.services.user_repo.get_by_username("alice")
    assert alice is not None
    workspace = srv.app_runtime.agent_registry.workspace_for_agent(agent_id)  # type: ignore[union-attr]
    assert workspace is not None
    workbook = openpyxl.Workbook()
    customers = workbook.active
    customers.title = "客户"
    customers.append(["name", "phone"])
    customers.append(["张三", "13800000000"])
    orders = workbook.create_sheet("订单")
    orders.append(["item", "amount"])
    orders.append(["纸杯", "12.5"])
    buffer = io.BytesIO()
    workbook.save(buffer)
    await workspace.aupload_bytes("inbound/imports/crm.xlsx", buffer.getvalue())
    tables = [
        {
            "key": "main",
            "label": "客户",
            "sheet": "客户",
            "columns": [
                {"name": "name", "label": "姓名", "type": "string"},
                {"name": "phone", "label": "电话", "type": "string"},
            ],
            "include_pii": True,
        },
        {
            "key": "orders",
            "label": "订单",
            "sheet": "订单",
            "columns": [
                {"name": "item", "label": "商品", "type": "string"},
                {"name": "amount", "label": "金额", "type": "number"},
            ],
        },
    ]
    plan = await _service(srv).propose_setup_plan(
        agent_id=agent_id,
        user_id=alice.id,
        thread_id=None,
        path="inbound/imports/crm.xlsx",
        name="客户订单",
        tables=tables,
    )
    r = await client.get(f"/api/apps/setup-plans/{plan.plan_id}", headers=alice_auth)
    assert r.status_code == 200, r.text
    draft = r.json()
    assert [item["key"] for item in draft["tables"]] == ["main", "orders"]
    assert draft["columns"][0]["name"] == "name"
    assert draft["tables"][1]["sheet"] == "订单"
    assert "data.read" in draft["allowed_capabilities"]

    r = await client.post(
        f"/api/apps/setup-plans/{plan.plan_id}/confirm",
        headers=alice_auth,
        json={
            "revision": plan.revision,
            "name": "客户订单",
            "tables": tables,
            "services": [],
            "capabilities": ["data.read"],
        },
    )
    assert r.status_code == 200, r.text
    ready = r.json()
    assert ready["status"] == "dry_run_ready"
    assert ready["dry_run"]["would_import"] == 2
    assert set(ready["dry_run"]["tables"]) == {"main", "orders"}

    r = await client.post(
        f"/api/apps/setup-plans/{plan.plan_id}/execute",
        headers=alice_auth,
        json={"revision": ready["revision"]},
    )
    assert r.status_code == 200, r.text
    imported = r.json()
    assert imported["status"] == "imported"
    assert imported["result"]["imported"] == 2
    r = await client.get(f"/api/apps/{ready['app_id']}", headers=alice_auth)
    assert r.status_code == 200
    detail = r.json()
    assert {table["table_key"] for table in detail["tables"]} == {"main", "orders"}
    assert "data.read" in detail["capabilities"]


async def test_setup_plan_admin_list_and_audit(
    env_with_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], str],
) -> None:
    client, srv, admin_auth, agent_id = env_with_agent
    assert srv.services is not None
    admin = srv.services.user_repo.get_by_username("admin")
    assert admin is not None
    workspace = srv.app_runtime.agent_registry.workspace_for_agent(agent_id)  # type: ignore[union-attr]
    assert workspace is not None
    await workspace.awrite_text("inbound/imports/books.csv", "title,author\n三体,刘慈欣\n")
    plan = await _service(srv).propose_setup_plan(
        agent_id=agent_id,
        user_id=admin.id,
        thread_id=None,
        path="inbound/imports/books.csv",
        name="读书记录",
        columns=[
            {"name": "title", "label": "书名", "type": "string"},
            {"name": "author", "label": "作者", "type": "string"},
        ],
    )

    r = await client.get(
        "/api/apps/setup-plans",
        params={"status": "draft", "agent_id": agent_id},
        headers=admin_auth,
    )
    assert r.status_code == 200, r.text
    listed = r.json()
    assert listed["total"] == 1
    assert listed["plans"][0]["plan_id"] == plan.plan_id
    assert listed["plans"][0]["table_count"] == 1

    r = await client.get(f"/api/apps/setup-plans/{plan.plan_id}", headers=admin_auth)
    assert r.status_code == 200, r.text
    detail = r.json()
    assert detail["audit"]
    assert "miniapp.setup_plan.propose" in {event["action"] for event in detail["audit"]}

    r = await client.post(
        f"/api/apps/setup-plans/{plan.plan_id}/confirm",
        headers=admin_auth,
        json={
            "revision": plan.revision,
            "name": "读书记录",
            "columns": [
                {"name": "title", "label": "书名", "type": "string"},
                {"name": "author", "label": "作者", "type": "string"},
            ],
        },
    )
    assert r.status_code == 200, r.text
    r = await client.get(f"/api/apps/setup-plans/{plan.plan_id}", headers=admin_auth)
    assert r.status_code == 200
    actions = {event["action"] for event in r.json()["audit"]}
    assert "miniapp.setup_plan.confirm" in actions


async def test_setup_plan_list_requires_admin(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, _srv, alice_auth, _bob_auth, _agent_id = env_alice_bob_agent
    r = await client.get("/api/apps/setup-plans", headers=alice_auth)
    assert r.status_code == 403


async def test_ai_task_api_lifecycle(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    assert srv.app_runtime is not None
    # Keep the queued task queued: this test asserts the HTTP contract, not
    # model execution (covered by the unit task runner tests).
    if srv.app_runtime.task_runner is not None:
        await srv.app_runtime.task_runner.shutdown()
        srv.app_runtime.task_runner = None

    app_id = await _create_app(
        srv,
        agent_id,
        "alice",
        capabilities=["data.read", "data.write", "ai.agent_task"],
        columns=[
            {"name": "title", "type": "string"},
            {"name": "ai_summary", "type": "string"},
        ],
    )
    r = await client.post(
        f"/api/apps/{app_id}/rows",
        headers=alice_auth,
        json={"row": {"title": "Mug", "ai_summary": ""}},
    )
    assert r.status_code == 200, r.text
    r = await client.get(f"/api/apps/{app_id}/rows", headers=alice_auth)
    row_id = r.json()["row_meta"][0]["row_id"]

    r = await client.get(f"/api/apps/{app_id}/task-types", headers=alice_auth)
    assert r.status_code == 200
    types = {item["name"]: item for item in r.json()}
    assert types["summarize_row"]["tier"] == 1
    assert types["summarize_row"]["write_mode"] == "column"
    assert types["table_digest"]["tier"] == 2
    assert types["pre_review"]["write_mode"] == "fixed"
    r = await client.get(f"/api/apps/{app_id}/task-types", headers=bob_auth)
    assert r.status_code == 403

    body = {
        "task_type": "summarize_row",
        "table": "main",
        "row_id": row_id,
        "input": {"write_column": "ai_summary"},
        "idempotency_key": "same-task",
    }
    r = await client.post(f"/api/apps/{app_id}/tasks", headers=alice_auth, json=body)
    assert r.status_code == 200, r.text
    task = r.json()
    assert task["status"] == "queued" and task["task_type"] == "summarize_row"

    # The idempotency key returns the original task instead of creating another.
    r = await client.post(f"/api/apps/{app_id}/tasks", headers=alice_auth, json=body)
    assert r.status_code == 200
    assert r.json()["task_id"] == task["task_id"]

    r = await client.get(f"/api/apps/{app_id}/tasks/{task['task_id']}", headers=alice_auth)
    assert r.status_code == 200 and r.json()["status"] == "queued"
    r = await client.get(f"/api/apps/{app_id}/tasks", headers=alice_auth)
    assert [item["task_id"] for item in r.json()] == [task["task_id"]]

    # A non-collaborator cannot read or cancel the task.
    r = await client.get(f"/api/apps/{app_id}/tasks/{task['task_id']}", headers=bob_auth)
    assert r.status_code == 403
    r = await client.post(f"/api/apps/{app_id}/tasks/{task['task_id']}/cancel", headers=bob_auth)
    assert r.status_code == 403

    r = await client.post(f"/api/apps/{app_id}/tasks/{task['task_id']}/cancel", headers=alice_auth)
    assert r.status_code == 200 and r.json()["status"] == "cancelled"

    # Removing the capability blocks new tasks without deleting old ones.
    r = await client.put(
        f"/api/apps/{app_id}/capabilities",
        headers=alice_auth,
        json={"capabilities": ["data.read", "data.write"]},
    )
    assert r.status_code == 200
    r = await client.post(
        f"/api/apps/{app_id}/tasks",
        headers=alice_auth,
        json={**body, "idempotency_key": "blocked-task"},
    )
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "APP_CAPABILITY_DENIED"


async def test_app_page_reads_shared_workspace_files_only_as_member(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    assert srv.services is not None
    created = await client.post("/api/workspaces", headers=alice_auth, json={"name": "Team"})
    assert created.status_code == 201, created.text
    ws_id = created.json()["workspace_id"]
    added = await client.post(
        f"/api/workspaces/{ws_id}/members",
        headers=alice_auth,
        json={"username": "bob", "role": "member"},
    )
    assert added.status_code == 201, added.text
    with srv.services.db.transaction() as conn:
        conn.execute(
            "UPDATE agents SET workspace_id = ? WHERE agent_id = ?",
            (ws_id, agent_id),
        )
    app_id = await _create_app(srv, agent_id, "alice")
    written = await client.put(
        f"/api/workspaces/{ws_id}/files/docs/readme.md",
        headers=alice_auth,
        content=b"# shared",
    )
    assert written.status_code == 200, written.text

    files_url = f"/api/apps/{app_id}/workspace/files"
    denied = await client.get(files_url, headers=alice_auth)
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "APP_CAPABILITY_DENIED"

    enabled = await client.put(
        f"/api/apps/{app_id}/capabilities",
        headers=alice_auth,
        json={"capabilities": list(app_capabilities.ALL_CAPABILITIES)},
    )
    assert enabled.status_code == 200, enabled.text

    listing = await client.get(files_url, headers=bob_auth)
    assert listing.status_code == 200, listing.text
    assert [row["path"] for row in listing.json()["files"]] == ["docs"]
    read = await client.get(f"{files_url}/docs/readme.md", headers=bob_auth)
    assert read.status_code == 200, read.text
    assert read.json()["content"] == "# shared"

    bob = srv.services.user_repo.get_by_username("bob")
    assert bob is not None
    removed = await client.delete(f"/api/workspaces/{ws_id}/members/{bob.id}", headers=alice_auth)
    assert removed.status_code == 204, removed.text
    shared = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "view"}]},
    )
    assert shared.status_code == 200, shared.text
    # An app collaborator who is not a workspace member must not reach files.
    outsider = await client.get(files_url, headers=bob_auth)
    assert outsider.status_code == 403
    assert outsider.json()["error"]["code"] == "WORKSPACE_FORBIDDEN"


async def test_app_entity_labels_require_capability_and_workspace_membership(
    env_alice_bob_agent: tuple[httpx.AsyncClient, OctopServer, dict[str, str], dict[str, str], str],
) -> None:
    client, srv, alice_auth, bob_auth, agent_id = env_alice_bob_agent
    assert srv.services is not None
    created = await client.post("/api/workspaces", headers=alice_auth, json={"name": "Data"})
    ws_id = created.json()["workspace_id"]
    added = await client.post(
        f"/api/workspaces/{ws_id}/members",
        headers=alice_auth,
        json={"username": "bob", "role": "member"},
    )
    assert added.status_code == 201
    with srv.services.db.transaction() as conn:
        conn.execute(
            "UPDATE agents SET workspace_id = ? WHERE agent_id = ?",
            (ws_id, agent_id),
        )
    app_id = await _create_app(srv, agent_id, "alice")
    enabled = await client.put(
        f"/api/apps/{app_id}/capabilities",
        headers=alice_auth,
        json={"capabilities": list(app_capabilities.ALL_CAPABILITIES)},
    )
    assert enabled.status_code == 200, enabled.text
    ontology = {
        "version": 1,
        "types": {
            "customer": {
                "key_property": "customer_no",
                "display_property": "name",
                "properties": {
                    "customer_no": {"type": "string", "required": True},
                    "name": {"type": "string", "required": True},
                },
            }
        },
        "relations": {},
    }
    saved = await client.post(
        f"/api/workspaces/{ws_id}/ontology",
        headers=alice_auth,
        json={"definition": ontology, "activate": True},
    )
    assert saved.status_code == 201, saved.text
    entity = await client.post(
        f"/api/workspaces/{ws_id}/entities",
        headers=alice_auth,
        json={
            "type_key": "customer",
            "properties": {"customer_no": "C-1", "name": "Acme"},
        },
    )
    assert entity.status_code == 201, entity.text
    entity_id = entity.json()["entity_id"]

    labels = await client.post(
        f"/api/apps/{app_id}/entity-labels",
        headers=bob_auth,
        json={"entity_ids": [entity_id, "ent_missing"]},
    )
    assert labels.status_code == 200, labels.text
    assert labels.json()["labels"] == [
        {
            "entity_id": entity_id,
            "type_key": "customer",
            "label": "Acme",
            "pii_masked": False,
        }
    ]

    bob = srv.services.user_repo.get_by_username("bob")
    assert bob is not None
    removed = await client.delete(f"/api/workspaces/{ws_id}/members/{bob.id}", headers=alice_auth)
    assert removed.status_code == 204
    shared = await client.put(
        f"/api/apps/{app_id}/shares",
        headers=alice_auth,
        json={"shares": [{"username": "bob", "permission": "view"}]},
    )
    assert shared.status_code == 200
    denied = await client.post(
        f"/api/apps/{app_id}/entity-labels",
        headers=bob_auth,
        json={"entity_ids": [entity_id]},
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "WORKSPACE_FORBIDDEN"
