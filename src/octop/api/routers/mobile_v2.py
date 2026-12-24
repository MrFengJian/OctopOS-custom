"""Mobile v2 API — roster, assistant, published market and recruit loop.

Additive surface mounted at ``/api/v2``. Every response reuses the v1 payload
dict and adds ``role_type`` / ``scene`` / ``person`` / ``title`` / ``tags`` on
top, so v1 routes, schemas and storage semantics stay unchanged. Chat and task
surfaces intentionally remain on v1.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import Field, field_validator

from octop.api.common.agent import apply_agent_audience, require_agent_owner_row
from octop.api.common.agent_runtime import persisted_agent_settings
from octop.api.common.validators import assert_user_backend_root_dirs
from octop.api.common.workspace import workspace_write_guard
from octop.api.deps import current_user, get_server, require_admin
from octop.api.routers import agents as v1_agents
from octop.api.routers import experts as v1_experts
from octop.infra.agents.experts.catalog import welcome_payload_from_manifest_data
from octop.infra.agents.experts.publish import (
    clean_profile_tags,
    clean_profile_text,
    snapshot_profile_from_manifest,
)
from octop.infra.agents.experts.published_creation import (
    PublishedExpertInstallOptions,
)
from octop.infra.agents.experts.published_creation import (
    install_published_expert as install_published_expert_agent,
)
from octop.infra.agents.experts.published_creation import (
    publish_agent_expert as publish_owned_agent_expert,
)
from octop.infra.agents.experts.published_creation import (
    refresh_published_expert as refresh_owned_published_expert,
)
from octop.infra.agents.experts.snapshot_store import read_snapshot_manifest
from octop.infra.agents.settings.profile import dump_id_list, parse_id_list_json
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.users.groups import GroupAccess
from octop.infra.users.identity import User

router = APIRouter()

MobileRoleType = Literal["expert", "assistant"]
_SCENE_DESCRIPTION = "Market category slug, e.g. finance / pr / sales / ai"
_ROLE_TYPE_DESC = "expert or assistant; defaults to expert on read"
_TAGS_DESC = "Free-form tag labels shown on mobile cards"


class MobilePublishExpertBody(v1_experts.PublishExpertBody):
    role_type: MobileRoleType | None = Field(default=None, description=_ROLE_TYPE_DESC)
    scene: str | None = Field(default=None, max_length=64, description=_SCENE_DESCRIPTION)
    person: str | None = Field(default=None, max_length=128, description="Persona display name")
    title: str | None = Field(
        default=None, max_length=128, description="Persona title / role label"
    )
    tags: list[str] | None = Field(default=None, description=_TAGS_DESC)


class MobileRefreshPublishedExpertBody(v1_experts.RefreshPublishedExpertBody):
    role_type: MobileRoleType | None = Field(default=None, description=_ROLE_TYPE_DESC)
    scene: str | None = Field(default=None, max_length=64, description=_SCENE_DESCRIPTION)
    person: str | None = Field(default=None, max_length=128, description="Persona display name")
    title: str | None = Field(
        default=None, max_length=128, description="Persona title / role label"
    )
    tags: list[str] | None = Field(default=None, description=_TAGS_DESC)


class MobileInstallPublishedExpertBody(v1_experts.FromExpertBody):
    name: str | None = Field(
        default=None,
        min_length=1,
        description="Instance name; defaults to the published template name when omitted",
    )
    role_type: MobileRoleType | None = Field(default=None, description=_ROLE_TYPE_DESC)
    scene: str | None = Field(default=None, max_length=64, description=_SCENE_DESCRIPTION)
    person: str | None = Field(default=None, max_length=128, description="Persona display name")
    title: str | None = Field(
        default=None, max_length=128, description="Persona title / role label"
    )
    tags: list[str] | None = Field(default=None, description=_TAGS_DESC)


class MobileFromExpertBody(v1_experts.FromExpertBody):
    name: str = Field(min_length=1, description="Required non-blank instance name (never reuses)")
    role_type: MobileRoleType | None = Field(default=None, description=_ROLE_TYPE_DESC)
    scene: str | None = Field(default=None, max_length=64, description=_SCENE_DESCRIPTION)
    person: str | None = Field(default=None, max_length=128, description="Persona display name")
    title: str | None = Field(
        default=None, max_length=128, description="Persona title / role label"
    )
    tags: list[str] | None = Field(default=None, description=_TAGS_DESC)

    @field_validator("name")
    @classmethod
    def name_must_not_be_blank(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("name must not be blank")
        return text


class MobileAgentPatchBody(v1_agents.AgentPatchBody):
    role_type: MobileRoleType | None = Field(default=None, description=_ROLE_TYPE_DESC)
    scene: str | None = Field(default=None, max_length=64, description=_SCENE_DESCRIPTION)
    person: str | None = Field(default=None, max_length=128, description="Persona display name")
    title: str | None = Field(
        default=None, max_length=128, description="Persona title / role label"
    )
    tags: list[str] | None = Field(default=None, description=_TAGS_DESC)


_MOBILE_PATCH_KEYS = ("role_type", "scene", "person", "title", "tags")

# Make inherited v1 forward refs resolvable from this module's namespace.
LocalizedTextResponse = v1_experts.LocalizedTextResponse
QuickPromptResponse = v1_experts.QuickPromptResponse
_INHERITED_TYPES_NS = {
    "LocalizedTextResponse": LocalizedTextResponse,
    "QuickPromptResponse": QuickPromptResponse,
}
for _model in (
    MobilePublishExpertBody,
    MobileRefreshPublishedExpertBody,
    MobileInstallPublishedExpertBody,
    MobileFromExpertBody,
):
    _model.model_rebuild(force=True, _types_namespace=_INHERITED_TYPES_NS)
del _model


def _agent_profile_dict(row: Any) -> dict[str, Any]:
    role_type = clean_profile_text(getattr(row, "role_type", None))
    return {
        "role_type": role_type if role_type in ("expert", "assistant") else "expert",
        "scene": clean_profile_text(getattr(row, "scene", None)),
        "person": clean_profile_text(getattr(row, "person", None)),
        "title": clean_profile_text(getattr(row, "title", None)),
        "tags": parse_id_list_json(getattr(row, "tags", None)) or [],
    }


def _mobile_updates_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
    updates: dict[str, Any] = {}
    if "role_type" in payload:
        updates["role_type"] = clean_profile_text(payload["role_type"])
    for key in ("scene", "person", "title"):
        if key in payload:
            updates[key] = clean_profile_text(payload[key])
    if "tags" in payload:
        raw_tags = payload["tags"]
        updates["tags"] = (
            dump_id_list(clean_profile_tags(raw_tags)) if raw_tags is not None else None
        )
    return updates


def _published_summary_v2(row: Any, server: Any) -> dict[str, Any]:
    manifest = read_snapshot_manifest(server.services.control_file_repo, row.id)
    base = v1_experts._published_summary_dict(row, server)
    base.update(snapshot_profile_from_manifest(manifest))
    welcome = welcome_payload_from_manifest_data(manifest)
    base["welcome_message"] = welcome["welcome_message"]
    base["quick_prompts"] = welcome["quick_prompts"]
    return base


@router.get(
    "/agents",
    summary="List mobile agents (roster with role_type and profile fields)",
)
async def list_mobile_agents(
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    role_type: MobileRoleType | None = Query(
        None, description="Optional filter by mobile role_type (expert or assistant)"
    ),
    scope: Literal["mine", "all"] = Query(
        "mine", description="mine: owned plus shared agents; all: every agent (admin)"
    ),
) -> list[dict[str, Any]]:
    """Return the v1 agent list payload plus mobile profile fields for each row."""
    items = await v1_agents.list_agents(user=user, server=server, scope=scope, autonomy=None)
    assert server.services is not None
    row_by_id = {r.agent_id: r for r in server.services.agent_repo.list_all(include_disabled=True)}
    out: list[dict[str, Any]] = []
    for item in items:
        row = row_by_id.get(str(item.get("agent_id") or ""))
        profile = (
            _agent_profile_dict(row)
            if row is not None
            else {
                "role_type": "expert",
                "scene": None,
                "person": None,
                "title": None,
                "tags": [],
            }
        )
        if role_type is not None and profile["role_type"] != role_type:
            continue
        out.append({**item, **profile})
    return out


@router.get(
    "/agents/{agent_id}",
    summary="Get one mobile agent with profile fields",
)
async def get_mobile_agent(
    agent_id: str,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    """Return v1 agent detail plus mobile profile fields; ownership check matches v1."""
    base = await v1_agents.get_agent(agent_id, user=user, server=server)
    assert server.app_runtime is not None
    row = server.app_runtime.agent_registry.get_row(agent_id)
    return {**base, **_agent_profile_dict(row)} if row is not None else base


@router.patch(
    "/agents/{agent_id}",
    summary="Update mobile agent fields without touching harness config",
)
async def patch_mobile_agent(
    agent_id: str,
    body: MobileAgentPatchBody,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    """Partial update; mobile profile keys are never stored inside config_json."""
    raw = body.model_dump(exclude_unset=True)
    mobile_raw = {key: raw.pop(key) for key in _MOBILE_PATCH_KEYS if key in raw}
    v1_body = v1_agents.AgentPatchBody.model_validate(raw)
    base = await v1_agents.patch_agent(agent_id, v1_body, user=user, server=server)
    assert server.app_runtime is not None
    registry = server.app_runtime.agent_registry
    row = registry.get_row(agent_id)
    if mobile_raw:
        updates = _mobile_updates_from_payload(mobile_raw)
        if updates:
            row = await registry.update(agent_id, **updates)
    if row is None:
        raise OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {agent_id!r} not found")
    return {**base, **_agent_profile_dict(row)}


@router.get(
    "/experts/published",
    summary="List published market templates with mobile profile fields",
)
async def list_mobile_published_experts(
    scene: str | None = Query(None, description=_SCENE_DESCRIPTION),
    _: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> list[dict[str, Any]]:
    """Published templates (global market source) enriched from snapshot manifest."""
    assert server.services is not None
    items = [
        _published_summary_v2(row, server)
        for row in server.services.published_expert_repo.list_all()
    ]
    if scene:
        items = [item for item in items if item.get("scene") == scene]
    return items


@router.get(
    "/experts/published/{expert_id}",
    summary="Get published market template detail with mobile fields",
)
async def get_mobile_published_expert(
    expert_id: str,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    """Return v1 published detail (welcome, quick_prompts, files) plus manifest profile."""
    base = await v1_experts.get_published_expert(expert_id, _=user, server=server)
    assert server.services is not None
    manifest = read_snapshot_manifest(server.services.control_file_repo, expert_id)
    return {**base, **snapshot_profile_from_manifest(manifest)}


@router.post(
    "/experts/published/{expert_id}/install",
    status_code=201,
    summary="Recruit a private agent from a published template",
)
async def install_mobile_published_expert(
    expert_id: str,
    body: MobileInstallPublishedExpertBody,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    """Create a user-owned agent instance and inherit profile fields from the manifest.

    ``name`` is optional for one-tap mobile recruit; when omitted it defaults to
    the template name (suffixed if the user already owns an agent with that name).
    """
    assert server.app_runtime is not None
    assert server.services is not None
    registry = server.app_runtime.agent_registry
    pub_row = v1_experts._require_published_expert(server, expert_id)
    explicit_name = (body.name or "").strip()
    if explicit_name:
        resolved_name = explicit_name
    else:
        base_name = pub_row.name
        taken = {r.name for r in registry.list_agents(user.id)}
        resolved_name = base_name
        suffix = 2
        while resolved_name in taken and suffix <= 99:
            resolved_name = f"{base_name} {suffix}"
            suffix += 1

    assert_user_backend_root_dirs(
        user,
        body.backend,
        policy_repo=server.services.user_policy_repo,
    )
    kb_ids, servers = v1_experts._validated_session_defaults(
        registry,
        user.id,
        knowledge_base_ids=body.knowledge_base_ids,
        mcp_servers=body.mcp_servers,
    )
    patch, copies, report = v1_experts._composer_apply(body, user=user, server=server)
    if body.visibility is not None:
        GroupAccess(server.services.repos).validate_visibility(body.visibility, body.group_ids)

    result = await install_published_expert_agent(
        services=server.services,
        registry=registry,
        user=user,
        expert_id=expert_id,
        options=PublishedExpertInstallOptions(
            name=resolved_name,
            description=body.description or "",
            providers=body.providers,
            default_model=body.default_model,
            backend=body.backend,
            workspace_dir=body.workspace_dir,
            skill_package_ids=body.skill_package_ids,
            knowledge_base_ids=kb_ids,
            mcp_servers=servers,
            color=body.color,
            agent_id=body.agent_id,
            welcome_message=body.welcome_message,
            runtime_config=persisted_agent_settings(body, exclude_unset=True),
            enable_trajectory=body.enable_trajectory,
            conversation_mode=body.conversation_mode,
            workspace_patch=patch,
            composer_copies=copies,
            composer_report=report,
            quick_prompts=v1_experts._quick_prompts_from_body(body),
            inherit_manifest_profile=True,
            role_type=body.role_type,
            scene=clean_profile_text(body.scene),
            person=clean_profile_text(body.person),
            title=clean_profile_text(body.title),
            tags=clean_profile_tags(body.tags) if body.tags is not None else None,
        ),
    )
    if body.visibility is not None:
        await apply_agent_audience(
            server,
            str(result["agent_id"]),
            visibility=body.visibility,
            group_ids=body.group_ids,
            shared=None,
        )
    result.update(report.as_api_fields())
    created_row = registry.get_row(str(result["agent_id"]))
    if created_row is not None:
        result.update(_agent_profile_dict(created_row))
    return result


@router.post(
    "/agents/from-expert/{expert_id}",
    status_code=201,
    summary="Create an independent mobile agent from a bundled expert template",
)
async def create_mobile_agent_from_expert(
    expert_id: str,
    body: MobileFromExpertBody,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    """Unlike v1, name is mandatory so an existing agent is never silently reused."""
    raw = body.model_dump(exclude=set(_MOBILE_PATCH_KEYS), exclude_unset=True)
    raw["name"] = body.name
    v1_body = v1_experts.FromExpertBody.model_validate(raw)
    result = await v1_experts.create_agent_from_expert(expert_id, v1_body, user=user, server=server)
    assert server.app_runtime is not None
    registry = server.app_runtime.agent_registry
    agent_id = str(result["agent_id"])
    row = registry.get_row(agent_id)
    mobile_raw = {
        key: getattr(body, key) for key in _MOBILE_PATCH_KEYS if key in body.model_fields_set
    }
    if row is not None and mobile_raw:
        updates = _mobile_updates_from_payload(mobile_raw)
        if updates:
            row = await registry.update(agent_id, **updates)
    if row is not None:
        result.update(_agent_profile_dict(row))
    return result


@router.post(
    "/agents/{agent_id}/publish-expert",
    status_code=201,
    summary="Publish an agent as a market template with mobile profile (admin only)",
)
async def publish_mobile_agent_expert(
    agent_id: str,
    body: MobilePublishExpertBody,
    user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    """Snapshot into the global published market; writes profile keys into manifest."""
    source = require_agent_owner_row(agent_id, user=user, as_user=None, server=server)
    assert server.app_runtime is not None
    assert server.services is not None
    workspace = server.app_runtime.agent_registry.workspace_for_agent(agent_id)
    if workspace is None:
        raise OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {agent_id!r} not found")
    welcome_zh, welcome_en = v1_experts._publish_welcome_fields(body.welcome_message)
    async with workspace_write_guard(server, agent_id):
        row = await publish_owned_agent_expert(
            services=server.services,
            registry=server.app_runtime.agent_registry,
            user=user,
            source=source,
            workspace=workspace,
            name=body.name,
            description=body.description,
            slug=body.slug,
            welcome_message_zh=welcome_zh,
            welcome_message_en=welcome_en,
            quick_prompts=tuple(
                v1_experts._quick_prompt_body_dict(p) for p in (body.quick_prompts or [])
            ),
            role_type=body.role_type,
            scene=clean_profile_text(body.scene),
            person=clean_profile_text(body.person),
            title=clean_profile_text(body.title),
            tags=clean_profile_tags(body.tags) if body.tags is not None else None,
        )
    return _published_summary_v2(row, server)


@router.post(
    "/experts/published/{expert_id}/refresh",
    summary="Refresh a market template and its mobile profile (admin only)",
)
async def refresh_mobile_published_expert(
    expert_id: str,
    body: MobileRefreshPublishedExpertBody | None = None,
    user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    """Refresh from source agent workspace; omitted profile fields are preserved."""
    row = v1_experts._require_published_expert(server, expert_id)
    if row.source_agent_id is None:
        raise OctopError(ErrorCode.NOT_FOUND, "published expert source agent not found")
    source = require_agent_owner_row(row.source_agent_id, user=user, as_user=None, server=server)
    assert server.app_runtime is not None
    assert server.services is not None
    workspace = server.app_runtime.agent_registry.workspace_for_agent(row.source_agent_id)
    if workspace is None:
        raise OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {row.source_agent_id!r} not found")
    welcome_zh: str | None = None
    welcome_en: str | None = None
    quick_prompts: tuple[dict[str, Any], ...] | None = None
    if body is not None:
        if body.welcome_message is not None:
            welcome_zh, welcome_en = v1_experts._publish_welcome_fields(body.welcome_message)
        if body.quick_prompts is not None:
            quick_prompts = tuple(v1_experts._quick_prompt_body_dict(p) for p in body.quick_prompts)
    async with workspace_write_guard(server, row.source_agent_id):
        updated = await refresh_owned_published_expert(
            services=server.services,
            registry=server.app_runtime.agent_registry,
            user=user,
            expert_id=expert_id,
            source=source,
            workspace=workspace,
            name=body.name if body is not None else None,
            description=body.description if body is not None else None,
            welcome_message_zh=welcome_zh,
            welcome_message_en=welcome_en,
            quick_prompts=quick_prompts,
            role_type=body.role_type if body is not None else None,
            scene=body.scene if body is not None else None,
            person=body.person if body is not None else None,
            title=body.title if body is not None else None,
            tags=body.tags if body is not None else None,
        )
    return _published_summary_v2(updated, server)
