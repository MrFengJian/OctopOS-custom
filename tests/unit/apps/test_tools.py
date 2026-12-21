"""Unit tests for the built-in light-app agent tools."""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from deepagents.backends import FilesystemBackend
from langgraph.config import var_child_runnable_config
from octop_harness.backends import BackendWorkspace

from octop.infra.agents.tool_scope import tool_scope
from octop.infra.apps.service import AppService
from octop.infra.apps.tasks import AppTaskService
from octop.infra.apps.tools import APP_DELETE_TOOL_NAME, APP_TOOL_NAMES, build_app_tools
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.agents import AgentRepo
from octop.infra.db.repos.app_access_codes import AppAccessCodeRepo
from octop.infra.db.repos.apps import LightAppRepo
from octop.infra.db.repos.audit import AuditRepo
from octop.infra.db.repos.secrets import SecretRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.db.services import RepoBundle
from octop.infra.utils.ulid import new_ulid

COLUMNS: list[dict[str, object]] = [
    {"name": "title", "type": "string", "required": True},
    {"name": "status", "type": "enum", "values": ["new", "done"]},
]


@contextmanager
def _configurable(**kwargs: object):
    token = var_child_runnable_config.set({"configurable": kwargs})
    try:
        yield
    finally:
        var_child_runnable_config.reset(token)


@dataclass
class World:
    service: AppService
    agent_repo: AgentRepo
    agent_id: str
    alice_id: int
    bob_id: int
    admin_id: int
    audit_repo: AuditRepo
    repos: RepoBundle


class _Workspaces:
    def __init__(self, agent_id: str, workspace: BackendWorkspace) -> None:
        self._agent_id = agent_id
        self._workspace = workspace

    def workspace_for_agent(self, agent_id: str) -> BackendWorkspace | None:
        return self._workspace if agent_id == self._agent_id else None


@pytest.fixture
def world(tmp_path: Path) -> World:
    db = SqlitePool(tmp_path / "octop.db")
    run_migrations(db)
    user_repo = UserRepo(db)
    alice_id = user_repo.create(username="alice", password_hash="h", role="user")
    bob_id = user_repo.create(username="bob", password_hash="h", role="user")
    admin_id = user_repo.create(username="root", password_hash="h", role="admin")
    agent_repo = AgentRepo(db)
    agent_id = new_ulid()
    agent_repo.create(agent_id=agent_id, user_id=alice_id, name="bot")
    root = tmp_path / "ws"
    root.mkdir()
    workspace = BackendWorkspace(FilesystemBackend(root_dir=str(root), virtual_mode=True), root)
    audit_repo = AuditRepo(db)
    return World(
        service=AppService(
            app_repo=LightAppRepo(db),
            agent_repo=agent_repo,
            user_repo=user_repo,
            workspaces=_Workspaces(agent_id, workspace),
            secret_repo=SecretRepo(db),
            audit_repo=audit_repo,
            access_code_repo=AppAccessCodeRepo(db),
        ),
        agent_repo=agent_repo,
        agent_id=agent_id,
        alice_id=alice_id,
        bob_id=bob_id,
        admin_id=admin_id,
        audit_repo=audit_repo,
        repos=RepoBundle.from_pool(db),
    )


def _tool_by_name(tools: list, name: str):
    for tool in tools:
        if tool.name == name:
            return tool
    raise KeyError(name)


def test_build_app_tools_names(world: World) -> None:
    names = {tool.name for tool in build_app_tools(world.service)}
    assert names == {
        "app_inspect_file",
        "app_propose_plan",
        "app_get_plan",
        "app_cancel_plan",
        "app_list",
        "app_list_bindings",
        "app_add_service",
        "app_list_services",
        "app_remove_service",
        "app_open",
        "app_share_link",
        "app_create",
        "app_create_from_template",
        "app_add_table",
        "app_update_schema",
        "app_alter_schema",
        "app_set_table_visibility",
        "app_set_capabilities",
        "app_write_html",
        "app_read_data",
        "app_aggregate",
        "app_append_row",
        "app_batch_rows",
        "app_update_row",
        "app_delete_row",
        "app_delete_table",
        "app_import_rows",
        "app_save_asset",
        "app_set_preview",
        "app_integration_list",
        "app_integration_health",
        "app_integration_trace",
        "app_integration_create_ingress",
        "app_integration_update_ingress",
        "app_integration_delete_ingress",
        "app_integration_test_ingress",
        "app_integration_create_webhook",
        "app_integration_update_webhook",
        "app_integration_delete_webhook",
        "app_integration_test_webhook",
        APP_DELETE_TOOL_NAME,
    }
    # The manager decides whether to inject the light-app prompt from this
    # list, so it must stay in sync with the registered tools.
    task_service = AppTaskService(
        app_service=world.service,
        app_repo=world.repos.light_app_repo,
        task_repo=world.repos.app_task_repo,
        agents=None,
        usage_repo=world.repos.usage_repo,
        policy_repo=world.repos.user_policy_repo,
        audit_repo=world.repos.audit_repo,
    )
    tools = build_app_tools(world.service, task_service=task_service)
    assert tuple(tool.name for tool in tools) == APP_TOOL_NAMES


async def test_tool_lifecycle(world: World) -> None:
    tools = build_app_tools(world.service)
    list_tool = _tool_by_name(tools, "app_list")
    create = _tool_by_name(tools, "app_create")
    update_schema = _tool_by_name(tools, "app_update_schema")
    write_html = _tool_by_name(tools, "app_write_html")
    read_data = _tool_by_name(tools, "app_read_data")
    append = _tool_by_name(tools, "app_append_row")
    delete = _tool_by_name(tools, APP_DELETE_TOOL_NAME)

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        created = json.loads(
            await create.ainvoke({"name": "Tracker", "description": "things", "columns": COLUMNS})
        )
        app_id = created["app_id"]
        assert created["name"] == "Tracker"
        assert created["row_count"] == 0

        listed = json.loads(await list_tool.ainvoke({}))
        assert [item["app_id"] for item in listed["apps"]] == [app_id]

        extended = json.loads(
            await update_schema.ainvoke(
                {"app_id": app_id, "columns": [{"name": "notes", "type": "text"}]}
            )
        )
        assert extended["version"] == 2
        assert [col["name"] for col in extended["columns"]] == ["title", "status", "notes"]

        written = json.loads(await write_html.ainvoke({"app_id": app_id, "html": "<h1>x</h1>"}))
        assert written["bytes"] == len("<h1>x</h1>")

        appended = json.loads(
            await append.ainvoke({"app_id": app_id, "row": {"title": "A", "status": "new"}})
        )
        assert appended["row_index"] == 0
        assert appended["row_id"].startswith("row_")
        assert "row" not in appended

        read = json.loads(await read_data.ainvoke({"app_id": app_id, "limit": 10}))
        assert read["total"] == 1
        assert read["rows"] == [{"title": "A", "status": "new", "notes": ""}]
        assert [col["name"] for col in read["columns"]] == ["title", "status", "notes"]

        rejected = json.loads(await append.ainvoke({"app_id": app_id, "row": {"nope": "1"}}))
        assert "error" in rejected

        deleted = json.loads(await delete.ainvoke({"app_id": app_id}))
        assert deleted == {"deleted": app_id}
        assert json.loads(await list_tool.ainvoke({})) == {"apps": []}


async def test_tool_capabilities(world: World) -> None:
    tools = build_app_tools(world.service)
    create = _tool_by_name(tools, "app_create")
    set_capabilities = _tool_by_name(tools, "app_set_capabilities")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        created = json.loads(
            await create.ainvoke(
                {
                    "name": "Tracker",
                    "columns": COLUMNS,
                    "capabilities": ["data.read", "chat.compose"],
                }
            )
        )
        app_id = created["app_id"]
        assert created["capabilities"] == ["chat.compose", "data.read"]

        updated = json.loads(
            await set_capabilities.ainvoke({"app_id": app_id, "capabilities": ["data.read"]})
        )
        assert updated["capabilities"] == ["data.read"]

        # High-risk capabilities are an owner decision, not an agent decision.
        denied = json.loads(
            await create.ainvoke(
                {
                    "name": "AI app",
                    "columns": COLUMNS,
                    "capabilities": ["data.read", "ai.generate"],
                }
            )
        )
        assert "error" in denied
        assert "owner approval" in denied["error"]

        denied = json.loads(
            await set_capabilities.ainvoke(
                {"app_id": app_id, "capabilities": ["data.read", "external.fetch"]}
            )
        )
        assert "error" in denied
        assert "owner approval" in denied["error"]

        rejected = json.loads(
            await set_capabilities.ainvoke({"app_id": app_id, "capabilities": ["not.a.capability"]})
        )
        assert "error" in rejected


async def test_app_list_bindings_is_read_only(world: World) -> None:
    tools = build_app_tools(world.service)
    create = _tool_by_name(tools, "app_create")
    list_bindings = _tool_by_name(tools, "app_list_bindings")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        created = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))
        result = json.loads(await list_bindings.ainvoke({"app_id": created["app_id"]}))

    assert result["bindings"][0]["binding_id"] == "dataset"
    assert result["bindings"][0]["builtin"] is True
    assert result["bindings"][0]["service_id"] == "builtin.dataset"


async def test_agent_tools_keep_admin_actions_to_owner(world: World) -> None:
    tools = build_app_tools(world.service)
    create = _tool_by_name(tools, "app_create")
    write_html = _tool_by_name(tools, "app_write_html")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        created = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))
        app_id = created["app_id"]
        world.service.set_collaborators(
            world.service.get(app_id), [(world.bob_id, "edit_structure")]
        )

    world.agent_repo.set_shared(world.agent_id, True)

    blocked = {
        "app_share_link": {"app_id": app_id},
        "app_set_table_visibility": {"app_id": app_id, "public": False},
        "app_set_capabilities": {
            "app_id": app_id,
            "capabilities": ["data.read"],
        },
        "app_delete": {"app_id": app_id},
    }
    with _configurable(agent_id=world.agent_id, user=str(world.bob_id)):
        for name, args in blocked.items():
            result = json.loads(await _tool_by_name(tools, name).ainvoke(args))
            assert "error" in result, name
            assert "owner or an admin" in result["error"], name

        # edit_structure still covers schema/UI editing, not app management.
        result = json.loads(
            await write_html.ainvoke(
                {
                    "app_id": app_id,
                    "html": "<!doctype html><html><body>ok</body></html>",
                }
            )
        )
        assert "error" not in result

    with _configurable(agent_id=world.agent_id, user=str(world.admin_id)):
        allowed = json.loads(
            await _tool_by_name(tools, "app_set_capabilities").ainvoke(
                {"app_id": app_id, "capabilities": ["data.read"]}
            )
        )
        assert "error" not in allowed


async def test_tool_write_html_rejects_external_resources(world: World) -> None:
    tools = build_app_tools(world.service)
    create = _tool_by_name(tools, "app_create")
    write_html = _tool_by_name(tools, "app_write_html")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        app_id = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))["app_id"]

        rejected = json.loads(
            await write_html.ainvoke(
                {"app_id": app_id, "html": '<script src="https://cdn.example.com/x.js"></script>'}
            )
        )
        assert "error" in rejected
        # The agent has to be able to fix the page from this message alone.
        assert "external script" in rejected["error"]
        assert "inline all CSS and JS" in rejected["error"]
        assert "octopApp.openExternal" in rejected["error"]

        written = json.loads(
            await write_html.ainvoke(
                {"app_id": app_id, "html": '<h1>ok</h1><img src="data:image/png;base64,AA">'}
            )
        )
        assert written["bytes"] > 0


async def test_multi_table_tools(world: World) -> None:
    tools = build_app_tools(world.service)
    create = _tool_by_name(tools, "app_create")
    add_table = _tool_by_name(tools, "app_add_table")
    append = _tool_by_name(tools, "app_append_row")
    read_data = _tool_by_name(tools, "app_read_data")
    list_tool = _tool_by_name(tools, "app_list")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        created = json.loads(await create.ainvoke({"name": "Shop", "columns": COLUMNS}))
        app_id = created["app_id"]

        added = json.loads(
            await add_table.ainvoke(
                {
                    "app_id": app_id,
                    "key": "orders",
                    "label": "Orders",
                    "columns": [{"name": "item", "type": "string", "required": True}],
                }
            )
        )
        assert added["table"] == "orders"
        assert added["label"] == "Orders"

        duplicate = json.loads(
            await add_table.ainvoke({"app_id": app_id, "key": "orders", "columns": [{"name": "x"}]})
        )
        assert "already exists" in duplicate["error"]

        rejected = json.loads(
            await add_table.ainvoke({"app_id": app_id, "key": "main", "columns": [{"name": "x"}]})
        )
        assert "already exists" in rejected["error"]

        appended = json.loads(
            await append.ainvoke({"app_id": app_id, "row": {"item": "cup"}, "table": "orders"})
        )
        assert appended["table"] == "orders"
        assert appended["row_id"].startswith("row_")
        assert "row" not in appended

        read = json.loads(await read_data.ainvoke({"app_id": app_id, "table": "orders"}))
        assert read["total"] == 1
        assert read["rows"] == [{"item": "cup"}]

        main = json.loads(await read_data.ainvoke({"app_id": app_id}))
        assert main["table"] == "main"
        assert main["total"] == 0

        listed = json.loads(await list_tool.ainvoke({}))
        tables = listed["apps"][0]["tables"]
        assert [item["table_key"] for item in tables] == ["main", "orders"]
        assert tables[1]["row_count"] == 1

        missing = json.loads(await read_data.ainvoke({"app_id": app_id, "table": "nope"}))
        assert "unknown table" in missing["error"]


async def test_tools_reject_non_owner(world: World) -> None:
    tools = build_app_tools(world.service)
    create = _tool_by_name(tools, "app_create")
    list_tool = _tool_by_name(tools, "app_list")
    read_data = _tool_by_name(tools, "app_read_data")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        created = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))
        app_id = created["app_id"]

    with _configurable(agent_id=world.agent_id, user=str(world.bob_id)):
        denied = json.loads(await create.ainvoke({"name": "Theirs", "columns": COLUMNS}))
        assert "cannot use this agent" in denied["error"]
        assert denied["octop_ui"]["renderer"] == "app_permission_card"
        assert denied["data"]["acting_user"] == "bob"
        assert denied["data"]["agent_owner"] == "alice"
        assert json.loads(await list_tool.ainvoke({})) == {"apps": []}
        hidden = json.loads(await read_data.ainvoke({"app_id": app_id}))
        assert "not accessible" in hidden["error"]
        assert hidden["octop_ui"]["renderer"] == "app_permission_card"


async def test_admin_can_use_another_users_agent_and_writes_are_audited(
    world: World,
) -> None:
    """Admins match the HTTP routes: any agent/app, with cross-owner writes audited."""
    tools = build_app_tools(world.service)
    create = _tool_by_name(tools, "app_create")
    list_tool = _tool_by_name(tools, "app_list")
    append = _tool_by_name(tools, "app_append_row")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        created = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))
        app_id = created["app_id"]

    with _configurable(agent_id=world.agent_id, user=str(world.admin_id)):
        listed = json.loads(await list_tool.ainvoke({}))
        assert [item["app_id"] for item in listed["apps"]] == [app_id]
        appended = json.loads(await append.ainvoke({"app_id": app_id, "row": {"title": "x"}}))
        assert appended["row_id"]

    events = world.audit_repo.query(action="miniapp.admin_override", limit=10)
    assert len(events) == 1
    payload = json.loads(events[0].payload or "{}")
    assert payload["agent_id"] == world.agent_id
    assert payload["needed"] == "edit_data"
    assert payload["via"] == "agent_tool"


async def test_tools_follow_the_app_acl_not_the_owning_agent(world: World) -> None:
    """The app ACL decides what the user may do; the agent is only the executor."""
    tools = build_app_tools(world.service)
    create = _tool_by_name(tools, "app_create")
    read_data = _tool_by_name(tools, "app_read_data")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        created = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))
        app_id = created["app_id"]

    other_agent = new_ulid()
    world.agent_repo.create(agent_id=other_agent, user_id=world.alice_id, name="other")
    with _configurable(agent_id=other_agent, user=str(world.alice_id)):
        out = json.loads(await read_data.ainvoke({"app_id": app_id}))
    assert out["total"] == 0


async def test_tools_require_agent_and_user_context(world: World) -> None:
    tools = build_app_tools(world.service)
    list_tool = _tool_by_name(tools, "app_list")
    with _configurable():
        out = json.loads(await list_tool.ainvoke({}))
    assert "configurable.agent_id" in out["error"]


async def test_tools_use_resume_scope_without_configurable(world: World) -> None:
    """HITL resume invocations carry no configurable; the acting user comes from scope."""
    tools = build_app_tools(world.service)
    create = _tool_by_name(tools, "app_create")
    delete = _tool_by_name(tools, APP_DELETE_TOOL_NAME)

    with tool_scope(world.agent_id, world.alice_id):
        created = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))
        assert created["app_id"]
        deleted = json.loads(await delete.ainvoke({"app_id": created["app_id"]}))
        assert deleted == {"deleted": created["app_id"]}

    # The scope must not leak past the resume invocation.
    with _configurable():
        out = json.loads(await create.ainvoke({"name": "Again", "columns": COLUMNS}))
    assert "configurable.agent_id" in out["error"]


async def test_tool_inspect_file_reports_sheets(world: World) -> None:
    tools = build_app_tools(world.service)
    inspect = _tool_by_name(tools, "app_inspect_file")

    workspace = world.service._workspaces.workspace_for_agent(world.agent_id)
    assert workspace is not None
    await workspace.aupload_bytes(
        "inbound/items.csv",
        b"name,qty\ncup,3\npen,4\n",
    )

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        envelope = json.loads(await inspect.ainvoke({"path": "inbound/items.csv"}))
        assert envelope["octop_ui"]["renderer"] == "app_inspect_card"
        report = envelope["data"]

    assert report["file"] == "inbound/items.csv"
    sheet = report["sheets"][0]
    assert sheet["header"] == ["name", "qty"]
    assert sheet["rows"] == 2
    assert [column["type"] for column in sheet["columns"]] == ["string", "integer"]


async def test_tool_inspect_file_rejects_missing_and_hidden_paths(world: World) -> None:
    tools = build_app_tools(world.service)
    inspect = _tool_by_name(tools, "app_inspect_file")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        missing = json.loads(await inspect.ainvoke({"path": "inbound/nope.csv"}))
        assert "not found" in missing["error"]

        hidden = json.loads(await inspect.ainvoke({"path": ".octop/secret.csv"}))
        assert "error" in hidden


async def test_tool_inspect_file_denies_other_users(world: World) -> None:
    tools = build_app_tools(world.service)
    inspect = _tool_by_name(tools, "app_inspect_file")

    workspace = world.service._workspaces.workspace_for_agent(world.agent_id)
    assert workspace is not None
    await workspace.aupload_bytes("inbound/items.csv", b"name\ncup\n")

    with _configurable(agent_id=world.agent_id, user=str(world.bob_id)):
        denied = json.loads(await inspect.ainvoke({"path": "inbound/items.csv"}))
    assert "error" in denied


async def test_tool_import_rows_dry_run_writes_nothing(world: World) -> None:
    tools = build_app_tools(world.service)
    create = _tool_by_name(tools, "app_create")
    import_rows = _tool_by_name(tools, "app_import_rows")

    workspace = world.service._workspaces.workspace_for_agent(world.agent_id)
    assert workspace is not None
    await workspace.awrite_text("inbound/items.csv", "title,qty\ncup,3\npen,4\n")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        app_id = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))["app_id"]

        preview = json.loads(
            await import_rows.ainvoke(
                {"app_id": app_id, "path": "inbound/items.csv", "dry_run": True}
            )
        )
        assert preview["dry_run"] is True
        assert preview["would_import"] == 2
        assert preview["imported"] == 0

        read = json.loads(await _tool_by_name(tools, "app_read_data").ainvoke({"app_id": app_id}))
        assert read["total"] == 0

        real = json.loads(
            await import_rows.ainvoke({"app_id": app_id, "path": "inbound/items.csv"})
        )
        assert real["imported"] == 2
        assert real["dry_run"] is False


async def test_shared_agent_members_can_create_and_use_their_own_apps(world: World) -> None:
    """A shared agent's members get the app tools; the app belongs to its creator."""
    world.agent_repo.set_shared(world.agent_id, True)
    tools = build_app_tools(world.service)
    create = _tool_by_name(tools, "app_create")
    list_tool = _tool_by_name(tools, "app_list")
    append = _tool_by_name(tools, "app_append_row")
    read_data = _tool_by_name(tools, "app_read_data")

    with _configurable(agent_id=world.agent_id, user=str(world.bob_id)):
        created = json.loads(await create.ainvoke({"name": "Bob's", "columns": COLUMNS}))
        app_id = created["app_id"]
        assert created["name"] == "Bob's"
        # The app is listed for its creator, not for the agent owner.
        assert [item["app_id"] for item in json.loads(await list_tool.ainvoke({}))["apps"]] == [
            app_id
        ]
        appended = json.loads(
            await append.ainvoke({"app_id": app_id, "row": {"title": "A", "status": "new"}})
        )
        assert appended["row_id"].startswith("row_")

    # The agent owner can see and read (view) an app another member created,
    # but cannot edit its data without an explicit collaborator grant.
    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        listed = json.loads(await list_tool.ainvoke({}))["apps"]
        assert [item["app_id"] for item in listed] == [app_id]
        read = json.loads(await read_data.ainvoke({"app_id": app_id}))
        assert read["total"] == 1
        denied = json.loads(
            await append.ainvoke(
                {"app_id": app_id, "row": {"title": "Owner edit", "status": "new"}}
            )
        )
    assert "edit_data" in denied["error"]


async def test_collaborator_can_append_but_not_change_structure(world: World) -> None:
    world.agent_repo.set_shared(world.agent_id, True)
    tools = build_app_tools(world.service)
    create = _tool_by_name(tools, "app_create")
    append = _tool_by_name(tools, "app_append_row")
    write_html = _tool_by_name(tools, "app_write_html")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        app_id = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))["app_id"]

    world.service.set_shares(world.service.get(app_id), [("bob", "edit_data")])

    with _configurable(agent_id=world.agent_id, user=str(world.bob_id)):
        appended = json.loads(
            await append.ainvoke({"app_id": app_id, "row": {"title": "B", "status": "new"}})
        )
        assert appended["row_id"].startswith("row_")

        denied = json.loads(await write_html.ainvoke({"app_id": app_id, "html": "<h1>x</h1>"}))
    assert "no 'edit_structure' permission" in denied["error"]


async def test_tool_save_asset_from_workspace_file(world: World) -> None:
    tools = build_app_tools(world.service)
    create = _tool_by_name(tools, "app_create")
    save_asset = _tool_by_name(tools, "app_save_asset")

    workspace = world.service._workspaces.workspace_for_agent(world.agent_id)
    assert workspace is not None
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 16
    await workspace.aupload_bytes("inbound/cover.png", png)

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        app_id = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))["app_id"]
        out = json.loads(
            await save_asset.ainvoke(
                {"app_id": app_id, "source": "inbound/cover.png", "name": "cover.png"}
            )
        )
    assert out["name"] == "cover.png"
    assert out["size"] == len(png)
    assert out["usage"] == 'octopApp.asset("cover.png")'


async def test_tool_save_asset_rejects_hidden_paths(world: World) -> None:
    tools = build_app_tools(world.service)
    create = _tool_by_name(tools, "app_create")
    save_asset = _tool_by_name(tools, "app_save_asset")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        app_id = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))["app_id"]
        out = json.loads(
            await save_asset.ainvoke(
                {"app_id": app_id, "source": ".octop/auth/x.png", "name": "x.png"}
            )
        )
    assert "error" in out


async def test_tool_set_preview_stores_the_cover(world: World) -> None:
    tools = build_app_tools(world.service)
    create = _tool_by_name(tools, "app_create")
    set_preview = _tool_by_name(tools, "app_set_preview")

    svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 630"></svg>'
    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        app_id = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))["app_id"]
        out = json.loads(await set_preview.ainvoke({"app_id": app_id, "svg": svg}))
    assert out["app_id"] == app_id
    assert out["preview"] == "preview.svg"
    assert out["size"] == len(svg.encode("utf-8"))


async def test_tool_set_preview_rejects_active_content(world: World) -> None:
    tools = build_app_tools(world.service)
    create = _tool_by_name(tools, "app_create")
    set_preview = _tool_by_name(tools, "app_set_preview")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        app_id = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))["app_id"]
        out = json.loads(
            await set_preview.ainvoke(
                {"app_id": app_id, "svg": '<svg xmlns="x"><script>alert(1)</script></svg>'}
            )
        )
    assert "error" in out


async def test_tool_create_app_from_template(world: World) -> None:
    tools = build_app_tools(world.service)
    create_from_template = _tool_by_name(tools, "app_create_from_template")

    workspace = world.service._workspaces.workspace_for_agent(world.agent_id)
    assert workspace is not None
    await workspace.awrite_text(
        "app_templates/reading/schema.json",
        json.dumps({"columns": [{"name": "title", "type": "text"}]}),
    )
    await workspace.awrite_text(
        "app_templates/reading/app.html",
        "<!doctype html><html><body><h1>Books</h1></body></html>",
    )

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        out = json.loads(await create_from_template.ainvoke({"template": "reading"}))

    assert out["name"] == "reading"
    assert out["row_count"] == 0
    assert await world.service.has_html(world.service.get(out["app_id"])) is True


async def test_app_open_returns_a_chat_card(world: World) -> None:
    tools = build_app_tools(world.service)
    create = _tool_by_name(tools, "app_create")
    write_html = _tool_by_name(tools, "app_write_html")
    open_app = _tool_by_name(tools, "app_open")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        app_id = json.loads(await create.ainvoke({"name": "Card app", "columns": COLUMNS}))[
            "app_id"
        ]
        written = json.loads(
            await write_html.ainvoke(
                {"app_id": app_id, "html": "<!doctype html><html><body>ok</body></html>"}
            )
        )
        opened = json.loads(await open_app.ainvoke({"app_id": app_id}))

    assert "octop_ui" not in written
    assert written["app_id"] == app_id
    assert written["has_html"] is True
    assert opened["octop_ui"]["renderer"] == "app_card"
    assert opened["data"]["app_id"] == app_id
    assert opened["data"]["name"] == "Card app"
    assert opened["data"]["has_html"] is True


async def test_app_share_link_reuses_link_and_returns_channel_payload(world: World) -> None:
    tools = build_app_tools(world.service, public_base_url="http://example.test")
    create = _tool_by_name(tools, "app_create")
    share = _tool_by_name(tools, "app_share_link")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        created = json.loads(
            await create.ainvoke({"name": "Tracker", "description": "things", "columns": COLUMNS})
        )
        app_id = created["app_id"]
        row = world.service.get(app_id)
        await world.service.write_preview(
            row,
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 630"></svg>',
        )

        first = json.loads(await share.ainvoke({"app_id": app_id}))
        second = json.loads(await share.ainvoke({"name": "Tracker"}))
        rotated = json.loads(await share.ainvoke({"app_id": app_id, "rotate": True}))

    assert isinstance(first, list)
    assert first[0]["type"] == "text"
    assert "http://example.test/p/" in first[0]["text"]
    assert second[0]["text"] == first[0]["text"]
    assert rotated[0]["text"] != first[0]["text"]
    assert first[1]["type"] == "image"
    assert first[1]["im_safe"] is False


async def test_app_open_uses_channel_safe_payload_on_im(world: World) -> None:
    tools = build_app_tools(world.service, public_base_url="http://example.test")
    create = _tool_by_name(tools, "app_create")
    open_tool = _tool_by_name(tools, "app_open")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        created = json.loads(
            await create.ainvoke({"name": "Tracker", "description": "things", "columns": COLUMNS})
        )
        app_id = created["app_id"]

    with _configurable(
        agent_id=world.agent_id,
        user=str(world.alice_id),
        octop_source="weixin/01M5F",
    ):
        im_payload = json.loads(await open_tool.ainvoke({"app_id": app_id}))

    with _configurable(
        agent_id=world.agent_id,
        user=str(world.alice_id),
        octop_source="dashboard/octop-dashboard",
    ):
        dashboard_payload = json.loads(await open_tool.ainvoke({"app_id": app_id}))

    assert isinstance(im_payload, list)
    assert "/p/" in im_payload[0]["text"]
    assert isinstance(dashboard_payload, dict)
    assert dashboard_payload["octop_ui"]["renderer"] == "app_card"


async def test_app_set_table_visibility_and_share_warning(world: World) -> None:
    tools = build_app_tools(world.service, public_base_url="http://example.test")
    create = _tool_by_name(tools, "app_create")
    add_table = _tool_by_name(tools, "app_add_table")
    set_visibility = _tool_by_name(tools, "app_set_table_visibility")
    share = _tool_by_name(tools, "app_share_link")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        app_id = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))["app_id"]
        added = json.loads(
            await add_table.ainvoke(
                {
                    "app_id": app_id,
                    "key": "orders",
                    "columns": [{"name": "item", "type": "string"}],
                }
            )
        )
        assert added["public_visible"] is False

        before = json.loads(await share.ainvoke({"app_id": app_id}))
        warning = next(
            block["text"] for block in before if "Private tables" in block.get("text", "")
        )
        assert "orders" in warning

        visible = json.loads(
            await set_visibility.ainvoke({"app_id": app_id, "table": "orders", "public": True})
        )
        assert visible["public_visible"] is True

        after = json.loads(await share.ainvoke({"app_id": app_id}))

    assert all("Private tables" not in block.get("text", "") for block in after)


def _session_key(world: World, chat_type: str = "dm", subject: str = "wx-1") -> str:
    return f"{world.agent_id}:weixin:{subject}:{chat_type}"


async def test_app_share_link_returns_personal_link_for_bound_dm(world: World) -> None:
    tools = build_app_tools(world.service, public_base_url="https://octop.test")
    create = _tool_by_name(tools, "app_create")
    share = _tool_by_name(tools, "app_share_link")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        app_id = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))["app_id"]

    with _configurable(
        agent_id=world.agent_id,
        user=str(world.alice_id),
        octop_source="weixin/ch1",
        session_key=_session_key(world),
        octop_identity_verified=True,
    ):
        out = json.loads(await share.ainvoke({"app_id": app_id}))

    text = out[0]["text"]
    assert "https://octop.test/login/app-access?code=" in text
    assert out[1]["text"] == "single_use=true\nvalid_for_seconds=600"
    code = text.split("?code=", 1)[1].strip()
    preview = world.service.preview_access_link(code)
    assert preview is not None
    assert preview.app_id == app_id
    audit_rows = world.audit_repo.query(action="light_app.access_link.create", target=app_id)
    assert audit_rows
    assert json.loads(audit_rows[0].payload or "{}")["origin"] == "app_share_link"


async def test_app_share_link_group_gets_public_link(world: World) -> None:
    tools = build_app_tools(world.service, public_base_url="https://octop.test")
    create = _tool_by_name(tools, "app_create")
    share = _tool_by_name(tools, "app_share_link")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        app_id = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))["app_id"]

    with _configurable(
        agent_id=world.agent_id,
        user=str(world.alice_id),
        octop_source="weixin/ch1",
        session_key=_session_key(world, "group"),
        octop_identity_verified=True,
    ):
        out = json.loads(await share.ainvoke({"app_id": app_id}))

    text = out[0]["text"]
    assert "https://octop.test/p/" in text
    assert "/login/app-access" not in text


async def test_app_share_link_unverified_sender_gets_public_link(world: World) -> None:
    tools = build_app_tools(world.service, public_base_url="https://octop.test")
    create = _tool_by_name(tools, "app_create")
    share = _tool_by_name(tools, "app_share_link")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        app_id = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))["app_id"]

    with _configurable(
        agent_id=world.agent_id,
        user=str(world.alice_id),
        octop_source="weixin/ch1",
        session_key=_session_key(world),
    ):
        out = json.loads(await share.ainvoke({"app_id": app_id}))

    assert "https://octop.test/p/" in out[0]["text"]


async def test_app_share_link_auth_mode_requires_bound_dm(world: World) -> None:
    tools = build_app_tools(world.service, public_base_url="https://octop.test")
    create = _tool_by_name(tools, "app_create")
    share = _tool_by_name(tools, "app_share_link")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        app_id = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))["app_id"]

    with _configurable(
        agent_id=world.agent_id,
        user=str(world.alice_id),
        octop_source="weixin/ch1",
        session_key=_session_key(world, "group"),
        octop_identity_verified=True,
    ):
        out = json.loads(await share.ainvoke({"app_id": app_id, "mode": "auth"}))

    assert "error" in out
    assert "auth links require" in out["error"]


async def test_app_share_link_auth_mode_from_dashboard_guides_im(world: World) -> None:
    tools = build_app_tools(world.service, public_base_url="https://octop.test")
    create = _tool_by_name(tools, "app_create")
    share = _tool_by_name(tools, "app_share_link")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        app_id = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))["app_id"]

    with _configurable(
        agent_id=world.agent_id,
        user=str(world.alice_id),
        octop_source="dashboard/2",
        session_key=_session_key(world),
        octop_identity_verified=True,
    ):
        out = json.loads(await share.ainvoke({"app_id": app_id, "mode": "auth"}))

    assert "error" in out
    assert "dashboard" in out["error"]
    assert "Do not create the link" in out["error"]


async def test_app_share_link_bound_viewer_gets_personal_link(world: World) -> None:
    tools = build_app_tools(world.service, public_base_url="https://octop.test")
    create = _tool_by_name(tools, "app_create")
    share = _tool_by_name(tools, "app_share_link")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        app_id = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))["app_id"]
    world.service.set_shares(world.service.get(app_id), [("bob", "view")])
    world.agent_repo.set_shared(world.agent_id, True)

    with _configurable(
        agent_id=world.agent_id,
        user=str(world.bob_id),
        octop_source="weixin/ch1",
        session_key=_session_key(world),
        octop_identity_verified=True,
    ):
        out = json.loads(await share.ainvoke({"app_id": app_id}))

    assert "https://octop.test/login/app-access?code=" in out[0]["text"]


async def test_app_share_link_bound_member_gets_own_personal_link(world: World) -> None:
    tools = build_app_tools(world.service, public_base_url="https://octop.test", repos=world.repos)
    create = _tool_by_name(tools, "app_create")
    share = _tool_by_name(tools, "app_share_link")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        app_id = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))["app_id"]
    world.service.set_shares(world.service.get(app_id), [("bob", "view")])

    with _configurable(
        agent_id=world.agent_id,
        user=str(world.alice_id),
        octop_source="weixin/ch1",
        session_key=_session_key(world),
        octop_sender_user_id=str(world.bob_id),
        octop_sender_id="wx-bob",
        octop_account_key="bot-1",
        octop_chat_type="dm",
    ):
        out = json.loads(await share.ainvoke({"app_id": app_id}))

    text = out[0]["text"]
    assert "https://octop.test/login/app-access?code=" in text
    code = text.split("?code=", 1)[1].strip()
    preview = world.service.preview_access_link(code)
    assert preview is not None
    assert preview.user_id == world.bob_id
    assert preview.sender_id == "wx-bob"
    assert preview.account_key == "bot-1"


async def test_app_share_link_unbound_dm_gets_join_code(world: World) -> None:
    tools = build_app_tools(world.service, public_base_url="https://octop.test", repos=world.repos)
    create = _tool_by_name(tools, "app_create")
    share = _tool_by_name(tools, "app_share_link")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        app_id = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))["app_id"]
    world.agent_repo.set_external_sharing_policy(
        world.agent_id,
        json.dumps(
            {
                "allow_external_participants": True,
                "require_host_approval": False,
                "max_guests_per_app": 50,
            }
        ),
    )

    with _configurable(
        agent_id=world.agent_id,
        user=str(world.alice_id),
        octop_source="weixin/ch1",
        session_key=_session_key(world),
        octop_chat_type="dm",
    ):
        out = json.loads(await share.ainvoke({"app_id": app_id}))

    text = out[0]["text"]
    assert "https://octop.test/join?code=" in text
    assert world.repos.app_join_code_repo.list_for_app(app_id)


async def test_app_share_link_rotate_keeps_public_link(world: World) -> None:
    tools = build_app_tools(world.service, public_base_url="https://octop.test")
    create = _tool_by_name(tools, "app_create")
    share = _tool_by_name(tools, "app_share_link")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        app_id = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))["app_id"]

    with _configurable(
        agent_id=world.agent_id,
        user=str(world.alice_id),
        octop_source="weixin/ch1",
        session_key=_session_key(world),
        octop_identity_verified=True,
    ):
        out = json.loads(await share.ainvoke({"app_id": app_id, "rotate": True}))

    assert "https://octop.test/p/" in out[0]["text"]
    assert "/login/app-access" not in out[0]["text"]


async def test_app_open_bound_dm_returns_personal_link(world: World) -> None:
    tools = build_app_tools(world.service, public_base_url="https://octop.test")
    create = _tool_by_name(tools, "app_create")
    open_app = _tool_by_name(tools, "app_open")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        app_id = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))["app_id"]

    with _configurable(
        agent_id=world.agent_id,
        user=str(world.alice_id),
        octop_source="weixin/ch1",
        session_key=_session_key(world),
        octop_identity_verified=True,
    ):
        out = json.loads(await open_app.ainvoke({"app_id": app_id}))

    assert "https://octop.test/login/app-access?code=" in out[0]["text"]
    audit_rows = world.audit_repo.query(action="light_app.access_link.create", target=app_id)
    assert audit_rows
    assert json.loads(audit_rows[0].payload or "{}")["origin"] == "app_open"


async def test_app_share_link_uses_resume_scope_when_configurable_lacks_channel(
    world: World,
) -> None:
    tools = build_app_tools(world.service, public_base_url="https://octop.test")
    create = _tool_by_name(tools, "app_create")
    share = _tool_by_name(tools, "app_share_link")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        app_id = json.loads(await create.ainvoke({"name": "Tracker", "columns": COLUMNS}))["app_id"]

    # HITL resume: configurable only carries agent/user; the manager restores
    # the IM channel through tool_scope.
    with (
        _configurable(agent_id=world.agent_id, user=str(world.alice_id)),
        tool_scope(
            world.agent_id,
            world.alice_id,
            source="weixin/ch1",
            session_key=_session_key(world),
            chat_type="dm",
            identity_verified=True,
        ),
    ):
        out = json.loads(await share.ainvoke({"app_id": app_id, "mode": "auth"}))

    assert "https://octop.test/login/app-access?code=" in out[0]["text"]


async def test_app_access_authorized_scope_allows_shared_app_without_agent_access(
    world: World,
) -> None:
    tools = build_app_tools(world.service)
    create = _tool_by_name(tools, "app_create")
    read_data = _tool_by_name(tools, "app_read_data")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        app_id = json.loads(await create.ainvoke({"name": "Shared", "columns": COLUMNS}))["app_id"]
    world.service.set_shares(world.service.get(app_id), [("bob", "view")])

    # The agent is not shared with Bob, so the normal agent check still denies.
    with _configurable(agent_id=world.agent_id, user=str(world.bob_id)):
        denied = json.loads(await read_data.ainvoke({"app_id": app_id}))
    assert "not accessible" in denied["error"]

    # The MCP gateway has already established the external caller's app
    # identity; explicit app access is authoritative without host-agent access.
    with tool_scope(world.agent_id, world.bob_id, app_access_authorized=True):
        allowed = json.loads(await read_data.ainvoke({"app_id": app_id}))
    assert allowed["app_id"] == app_id
    assert allowed["total"] == 0


async def test_dsl_query_aggregate_and_batch_tools(world: World) -> None:
    tools = build_app_tools(world.service)
    create = _tool_by_name(tools, "app_create")
    read_data = _tool_by_name(tools, "app_read_data")
    aggregate = _tool_by_name(tools, "app_aggregate")
    batch = _tool_by_name(tools, "app_batch_rows")

    with _configurable(agent_id=world.agent_id, user=str(world.alice_id)):
        created = json.loads(
            await create.ainvoke(
                {
                    "name": "Orders",
                    "columns": [
                        {"name": "title", "type": "string", "required": True},
                        {"name": "qty", "type": "integer"},
                        {"name": "amount", "type": "decimal", "scale": 2},
                    ],
                }
            )
        )
        app_id = created["app_id"]
        result = json.loads(
            await batch.ainvoke(
                {
                    "app_id": app_id,
                    "idempotency_key": "k_tool_batch",
                    "operations": [
                        {
                            "op": "append",
                            "row": {"title": "B", "qty": "2", "amount": "0.20"},
                            "row_id": "row_tool0001",
                        },
                        {
                            "op": "append",
                            "row": {"title": "A", "qty": "1", "amount": "0.10"},
                        },
                    ],
                }
            )
        )
        assert "error" not in result
        assert result["replayed"] is False
        assert len(result["results"]) == 2

        replay = json.loads(
            await batch.ainvoke(
                {
                    "app_id": app_id,
                    "idempotency_key": "k_tool_batch",
                    "operations": [
                        {
                            "op": "append",
                            "row": {"title": "B", "qty": "2", "amount": "0.20"},
                            "row_id": "row_tool0001",
                        },
                        {
                            "op": "append",
                            "row": {"title": "A", "qty": "1", "amount": "0.10"},
                        },
                    ],
                }
            )
        )
        assert "error" not in replay and replay["replayed"] is True

        read = json.loads(
            await read_data.ainvoke(
                {
                    "app_id": app_id,
                    "filter": {"column": "qty", "op": "gte", "value": 1},
                    "sort": [{"column": "amount", "direction": "asc"}],
                    "fields": ["title", "amount"],
                }
            )
        )
        assert "error" not in read
        assert [column["name"] for column in read["columns"]] == ["title", "amount"]
        assert [row["title"] for row in read["rows"]] == ["A", "B"]

        agg = json.loads(
            await aggregate.ainvoke({"app_id": app_id, "metric": "amount", "agg": "sum"})
        )
        assert "error" not in agg
        assert agg["groups"][0]["value_exact"] == "0.3"
