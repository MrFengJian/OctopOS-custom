"""Mobile v2 API — roster, assistant, published market and admin-curated market.

Additive surface mounted at ``/api/v2``. Agent responses reuse the v1 payload
dict and add ``role_type`` / ``scene`` / ``person`` / ``title`` / ``tags`` on
top, so v1 routes, schemas and storage semantics stay unchanged. Two market
paths coexist and both work end to end:

* ``/experts/published*`` — templates shared by users on this instance
  (``published_experts``); admins publish their own agent, everyone installs.
* ``/market/experts*`` — the admin-curated catalog (``market_experts``), isolated
  from user-published share templates and from the octop.cloud hub market.

Chat and task surfaces intentionally remain on v1.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, File, Query, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator

from octop.api.common.agent import apply_agent_audience, require_agent_owner_row
from octop.api.common.agent_runtime import persisted_agent_settings
from octop.api.common.validators import assert_user_backend_root_dirs
from octop.api.common.workspace import workspace_write_guard
from octop.api.deps import current_user, get_server, require_admin
from octop.api.routers import agents as v1_agents
from octop.api.routers import experts as v1_experts
from octop.infra.agents.experts.avatar import DEFAULT_EXPERT_AVATAR_URL, avatar_etag
from octop.infra.agents.experts.catalog import (
    read_workspace_manifest_welcome,
    welcome_payload_from_manifest_data,
)
from octop.infra.agents.experts.market_templates import (
    MarketExpertInstallOptions,
    create_market_expert,
    delete_market_expert,
    install_market_expert,
    market_prompt_files,
    market_skill_count,
    market_snapshot_files,
    market_snapshot_manifest,
    read_market_expert_avatar,
    require_market_expert,
    update_market_expert,
    upload_market_expert_avatar,
)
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
_MARKET_SORT = Literal["default", "latest", "hot"]

LocalizedTextResponse = v1_experts.LocalizedTextResponse
QuickPromptResponse = v1_experts.QuickPromptResponse


class MarketExpertFileBody(BaseModel):
    path: str = Field(min_length=1, max_length=64, description="Root prompt file, e.g. SOUL.md")
    content: str = ""


class MarketExpertCreateBody(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    slug: str | None = Field(default=None, max_length=128)
    description: str = ""
    icon_name: str | None = Field(default=None, max_length=128)
    color: str | None = Field(default=None, max_length=32)
    role_type: MobileRoleType | None = Field(default=None, description=_ROLE_TYPE_DESC)
    scene: str | None = Field(default=None, max_length=64, description=_SCENE_DESCRIPTION)
    person: str | None = Field(default=None, max_length=128, description="Persona display name")
    title: str | None = Field(
        default=None, max_length=128, description="Persona title / role label"
    )
    tags: list[str] | None = Field(default=None, description=_TAGS_DESC)
    welcome_message: LocalizedTextResponse | None = None
    quick_prompts: list[QuickPromptResponse] | None = None
    task_examples: dict[str, list[str]] | None = None
    files: list[MarketExpertFileBody] | None = Field(
        default=None, description="Prompt files seeded into every recruited agent"
    )
    source_agent_id: str | None = Field(
        default=None,
        max_length=64,
        description="Admin-owned agent to snapshot; omit to create from supplied content",
    )
    sort_weight: int = 0

    @field_validator("name")
    @classmethod
    def name_must_not_be_blank(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("name must not be blank")
        return text


class MarketExpertUpdateBody(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    slug: str | None = Field(default=None, max_length=128)
    description: str | None = None
    icon_name: str | None = Field(default=None, max_length=128)
    color: str | None = Field(default=None, max_length=32)
    role_type: MobileRoleType | None = Field(default=None, description=_ROLE_TYPE_DESC)
    scene: str | None = Field(default=None, max_length=64, description=_SCENE_DESCRIPTION)
    person: str | None = Field(default=None, max_length=128, description="Persona display name")
    title: str | None = Field(
        default=None, max_length=128, description="Persona title / role label"
    )
    tags: list[str] | None = Field(default=None, description=_TAGS_DESC)
    welcome_message: LocalizedTextResponse | None = None
    quick_prompts: list[QuickPromptResponse] | None = None
    task_examples: dict[str, list[str]] | None = None
    files: list[MarketExpertFileBody] | None = None
    sort_weight: int | None = None


class MarketExpertInstallBody(v1_experts.FromExpertBody):
    name: str | None = Field(
        default=None,
        min_length=1,
        description="Instance name; defaults to the market expert name when omitted",
    )
    role_type: MobileRoleType | None = Field(default=None, description=_ROLE_TYPE_DESC)
    scene: str | None = Field(default=None, max_length=64, description=_SCENE_DESCRIPTION)
    person: str | None = Field(default=None, max_length=128, description="Persona display name")
    title: str | None = Field(
        default=None, max_length=128, description="Persona title / role label"
    )
    tags: list[str] | None = Field(default=None, description=_TAGS_DESC)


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
_INHERITED_TYPES_NS = {
    "LocalizedTextResponse": LocalizedTextResponse,
    "QuickPromptResponse": QuickPromptResponse,
}
for _model in (
    MarketExpertCreateBody,
    MarketExpertUpdateBody,
    MarketExpertInstallBody,
    MobilePublishExpertBody,
    MobileRefreshPublishedExpertBody,
    MobileInstallPublishedExpertBody,
    MobileFromExpertBody,
    MobileAgentPatchBody,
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
        "market_expert_id": getattr(row, "market_expert_id", None),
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


def _creator_username(server: Any, created_by: str) -> str | None:
    try:
        user_id = int(created_by)
    except (TypeError, ValueError):
        return None
    user = server.services.user_repo.get(user_id)
    return user.username if user is not None else None


def _market_expert_dict(row: Any, server: Any) -> dict[str, Any]:
    services = server.services
    manifest = market_snapshot_manifest(services, row.id)
    has_avatar = read_market_expert_avatar(services, row.id) is not None
    welcome = welcome_payload_from_manifest_data(manifest)
    profile = snapshot_profile_from_manifest(manifest)
    return {
        "id": row.id,
        "slug": row.slug,
        "name": row.name,
        "description": row.description,
        "created_by": row.created_by,
        "creator_username": _creator_username(server, row.created_by),
        "source_agent_id": row.source_agent_id,
        "icon_name": row.icon_name or None,
        "icon_url": (
            f"/api/v2/market/experts/{row.id}/avatar" if has_avatar else DEFAULT_EXPERT_AVATAR_URL
        ),
        "color": row.color or None,
        "skill_count": market_skill_count(services, row.id),
        "install_count": row.install_count,
        "last_installed_at": row.last_installed_at,
        "sort_weight": row.sort_weight,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        **profile,
        "welcome_message": welcome["welcome_message"],
        "quick_prompts": welcome["quick_prompts"],
    }


def _welcome_fields(welcome: LocalizedTextResponse | None) -> tuple[str, str]:
    if welcome is None:
        return "", ""
    return welcome.zh, welcome.en


def _quick_prompt_dicts(prompts: list[QuickPromptResponse] | None) -> list[dict[str, Any]]:
    return [v1_experts._quick_prompt_body_dict(p) for p in (prompts or [])]


def _published_summary_v2(row: Any, server: Any) -> dict[str, Any]:
    """v1 published summary enriched with the mobile profile stored in the manifest."""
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
                "market_expert_id": None,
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
    """Published templates (shared by users on this instance) enriched from manifest."""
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
    """Snapshot into the shared published market; writes profile keys into manifest."""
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


@router.get(
    "/market/experts",
    summary="List admin-curated market experts",
)
async def list_market_experts(
    scene: str | None = Query(None, description=_SCENE_DESCRIPTION),
    q: str | None = Query(None, max_length=128, description="Keyword filter"),
    sort: _MARKET_SORT = Query(
        "default",
        description="default: weight/installs/newest; latest: newest; hot: most installed",
    ),
    _: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> list[dict[str, Any]]:
    """Global market catalog; readable by every signed-in user."""
    assert server.services is not None
    rows = server.services.market_expert_repo.list_all(scene=scene, sort=sort)
    items = [_market_expert_dict(row, server) for row in rows]
    query = (q or "").strip().lower()
    if query:
        items = [
            item
            for item in items
            if query
            in " ".join(
                [
                    str(item.get("name") or ""),
                    str(item.get("description") or ""),
                    str(item.get("person") or ""),
                    str(item.get("title") or ""),
                    str(item.get("slug") or ""),
                    " ".join(str(tag) for tag in item.get("tags") or []),
                ]
            ).lower()
        ]
    return items


@router.get(
    "/market/experts/{market_expert_id}",
    summary="Get one admin-curated market expert",
)
async def get_market_expert(
    market_expert_id: str,
    _: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    assert server.services is not None
    row = require_market_expert(server.services, market_expert_id)
    data = _market_expert_dict(row, server)
    data["files"] = market_snapshot_files(server.services, row.id)
    data["file_contents"] = market_prompt_files(server.services, row.id)
    return data


@router.get(
    "/market/experts/{market_expert_id}/avatar",
    summary="Fetch a market expert avatar",
)
async def get_market_expert_avatar(
    market_expert_id: str,
    request: Request,
    _: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> Response:
    assert server.services is not None
    row = require_market_expert(server.services, market_expert_id)
    found = read_market_expert_avatar(server.services, row.id)
    if found is None:
        raise OctopError(ErrorCode.NOT_FOUND, "avatar not uploaded")
    data, media_type = found
    etag = avatar_etag(data)
    headers = {
        "Cache-Control": "private, no-cache",
        "ETag": etag,
    }
    if_none_match = request.headers.get("if-none-match", "")
    if if_none_match == "*" or any(
        tag.strip().removeprefix("W/") == etag for tag in if_none_match.split(",")
    ):
        return Response(status_code=304, headers=headers)
    return Response(content=data, media_type=media_type, headers=headers)


@router.post(
    "/market/experts",
    status_code=201,
    summary="Create an admin-curated market expert (admin only)",
)
async def create_market_expert_endpoint(
    body: MarketExpertCreateBody,
    user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    """Create from supplied content or snapshot the admin's own agent workspace."""
    assert server.app_runtime is not None
    assert server.services is not None
    registry = server.app_runtime.agent_registry
    raw = body.model_dump(exclude_unset=True)
    source_agent_id = (body.source_agent_id or "").strip() or None
    source_workspace: Any | None = None
    icon_url: str | None = None
    role_type = body.role_type
    scene = body.scene
    person = body.person
    title = body.title
    tags = body.tags
    description = body.description
    icon_name = body.icon_name
    color = body.color
    welcome_zh, welcome_en = _welcome_fields(body.welcome_message)
    quick_prompts = (
        _quick_prompt_dicts(body.quick_prompts) if body.quick_prompts is not None else []
    )
    have_welcome = "welcome_message" in raw
    have_prompts = "quick_prompts" in raw
    if source_agent_id is not None:
        source = registry.get_row(source_agent_id)
        if source is None:
            raise OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {source_agent_id!r} not found")
        if source.user_id != user.id:
            raise OctopError(
                ErrorCode.FORBIDDEN,
                "only the admin's own agents can be published to the market",
            )
        source_workspace = registry.workspace_for_agent(source_agent_id)
        if source_workspace is None:
            raise OctopError(ErrorCode.AGENT_NOT_FOUND, f"agent {source_agent_id!r} not found")
        icon_url = getattr(source, "icon_url", None)
        if "role_type" not in raw:
            role_type = getattr(source, "role_type", None)
        if "scene" not in raw:
            scene = getattr(source, "scene", None)
        if "person" not in raw:
            person = getattr(source, "person", None)
        if "title" not in raw:
            title = getattr(source, "title", None)
        if "tags" not in raw:
            tags = parse_id_list_json(getattr(source, "tags", None)) or None
        if "description" not in raw:
            description = getattr(source, "description", None) or ""
        if "icon_name" not in raw:
            icon_name = getattr(source, "icon_name", None)
        if "color" not in raw:
            color = getattr(source, "color", None)
        if not have_welcome or not have_prompts:
            manifest_welcome = await read_workspace_manifest_welcome(source_workspace)
            if manifest_welcome is not None:
                wm = manifest_welcome.get("welcome_message")
                if isinstance(wm, dict) and not have_welcome:
                    welcome_zh = str(wm.get("zh") or "")
                    welcome_en = str(wm.get("en") or "")
                if not have_prompts:
                    raw_prompts = manifest_welcome.get("quick_prompts")
                    if isinstance(raw_prompts, list):
                        quick_prompts = [item for item in raw_prompts if isinstance(item, dict)]
    row = await create_market_expert(
        services=server.services,
        user=user,
        name=body.name,
        description=description or "",
        slug=body.slug,
        icon_name=icon_name or "",
        color=color or "",
        icon_url=icon_url,
        role_type=role_type,
        scene=scene,
        person=person,
        title=title,
        tags=tags,
        welcome_message_zh=welcome_zh,
        welcome_message_en=welcome_en,
        quick_prompts=quick_prompts,
        task_examples=body.task_examples,
        files=[item.model_dump() for item in body.files] if body.files is not None else None,
        source_agent_id=source_agent_id,
        source_workspace=source_workspace,
        sort_weight=body.sort_weight,
    )
    return _market_expert_dict(row, server)


@router.patch(
    "/market/experts/{market_expert_id}",
    summary="Update an admin-curated market expert (admin only)",
)
async def patch_market_expert(
    market_expert_id: str,
    body: MarketExpertUpdateBody,
    user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    _ = user
    assert server.services is not None
    raw = body.model_dump(exclude_unset=True)
    kwargs: dict[str, Any] = {}
    for key in (
        "name",
        "description",
        "slug",
        "icon_name",
        "color",
        "role_type",
        "scene",
        "person",
        "title",
        "tags",
        "sort_weight",
    ):
        if key in raw:
            kwargs[key] = raw[key]
    if "welcome_message" in raw:
        wm = body.welcome_message
        kwargs["welcome_message"] = (wm.zh, wm.en) if wm is not None else ("", "")
    if "quick_prompts" in raw:
        if raw["quick_prompts"] is None:
            kwargs["clear_quick_prompts"] = True
        else:
            kwargs["quick_prompts"] = _quick_prompt_dicts(body.quick_prompts)
    if "task_examples" in raw:
        if raw["task_examples"] is None:
            kwargs["clear_task_examples"] = True
        else:
            kwargs["task_examples"] = raw["task_examples"]
    if "files" in raw:
        kwargs["files"] = [item.model_dump() for item in (body.files or [])]
    row = await update_market_expert(
        services=server.services,
        market_expert_id=market_expert_id,
        **kwargs,
    )
    return _market_expert_dict(row, server)


@router.post(
    "/market/experts/{market_expert_id}/avatar",
    summary="Upload or replace a market expert avatar (admin only)",
)
async def upload_market_expert_avatar_endpoint(
    market_expert_id: str,
    file: UploadFile = File(...),  # noqa: B008
    user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    _ = user
    assert server.services is not None
    data = await file.read()
    row = await upload_market_expert_avatar(
        services=server.services,
        market_expert_id=market_expert_id,
        data=data,
    )
    return _market_expert_dict(row, server)


@router.delete(
    "/market/experts/{market_expert_id}",
    summary="Delete an admin-curated market expert (admin only)",
)
async def delete_market_expert_endpoint(
    market_expert_id: str,
    user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    _ = user
    assert server.services is not None
    row = await delete_market_expert(
        services=server.services,
        market_expert_id=market_expert_id,
    )
    return {"deleted": True, "id": row.id}


@router.post(
    "/market/experts/{market_expert_id}/install",
    status_code=201,
    summary="Recruit a private agent from a market expert",
)
async def install_market_expert_endpoint(
    market_expert_id: str,
    body: MarketExpertInstallBody,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    """Create a user-owned agent instance inheriting the manifest profile.

    ``name`` is optional for one-tap mobile recruit; when omitted it defaults to
    the market expert name (suffixed if the user already owns that name).
    """
    assert server.app_runtime is not None
    assert server.services is not None
    registry = server.app_runtime.agent_registry
    market_row = require_market_expert(server.services, market_expert_id)
    explicit_name = (body.name or "").strip()
    if explicit_name:
        resolved_name = explicit_name
    else:
        base_name = market_row.name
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

    result = await install_market_expert(
        services=server.services,
        registry=registry,
        user=user,
        market_expert_id=market_row.id,
        options=MarketExpertInstallOptions(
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
