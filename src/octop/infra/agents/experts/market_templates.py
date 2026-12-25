"""Admin-curated global market experts: snapshots, avatar, CRUD and install.

Independent from user-published experts (``published_experts``) and from the
octop.cloud hub market (``market_creation.py``): separate table, separate
``control_files`` namespace and separate API surface.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from sqlite3 import IntegrityError as SqliteIntegrityError
from typing import Any, cast

try:
    from psycopg import IntegrityError as PsycopgIntegrityError
except ImportError:  # pragma: no cover - optional PostgreSQL driver
    PsycopgIntegrityError = None  # type: ignore[assignment,misc]

from octop.infra.agents.experts.avatar import (
    AVATAR_RELPATHS,
    LEGACY_AVATAR_RELPATHS,
    avatar_relpath_for_media,
    bind_workspace_avatar_icon_url,
    public_portrait_icon_url,
    sniff_avatar_media_type,
)
from octop.infra.agents.experts.catalog import (
    MANIFEST_FILENAME,
    apply_workspace_quick_prompts,
    seed_expert_directory,
)
from octop.infra.agents.experts.publish import (
    PublishedExpertSnapshotMeta,
    clean_profile_tags,
    clean_profile_text,
    export_agent_workspace_to_dir,
    snapshot_profile_from_manifest,
)
from octop.infra.agents.manager import AgentCreateSpec
from octop.infra.agents.settings.profile import dump_id_list
from octop.infra.agents.subagents.catalog import slugify
from octop.infra.db.repos.control_files import ControlFileRepo, safe_relative_path
from octop.infra.db.repos.market_experts import MarketExpertRepo, MarketExpertRow
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.gateway.media.attachment_hints import sniff_image_media_type
from octop.infra.history.trajectory.settings import apply_enable_trajectory
from octop.infra.users.identity import User
from octop.infra.utils.ulid import new_ulid

_NAMESPACE = ControlFileRepo.MARKET_EXPERT
_AVATAR_PATHS = frozenset(AVATAR_RELPATHS + LEGACY_AVATAR_RELPATHS)
_MARKET_PROMPT_FILES = frozenset(
    {
        "SOUL.md",
        "IDENTITY.md",
        "USER.md",
        "AGENTS.md",
        "TOOLS.md",
        "HEARTBEAT.md",
        "PROACTIVE.md",
    }
)
_MAX_PROMPT_FILES = 20
_MAX_PROMPT_CHARS = 512 * 1024
_DB_INTEGRITY_ERRORS: tuple[type[BaseException], ...] = (SqliteIntegrityError,)
if PsycopgIntegrityError is not None:
    _DB_INTEGRITY_ERRORS = (SqliteIntegrityError, PsycopgIntegrityError)

_UNSET: Any = object()
_LOCKS: dict[tuple[int, str], asyncio.Lock] = {}


def _market_lock(market_expert_id: str) -> asyncio.Lock:
    key = (id(asyncio.get_running_loop()), market_expert_id)
    return _LOCKS.setdefault(key, asyncio.Lock())


@asynccontextmanager
async def _locked(market_expert_id: str) -> AsyncIterator[None]:
    async with _market_lock(market_expert_id):
        yield


@dataclass(frozen=True)
class MarketExpertInstallOptions:
    name: str
    description: str = ""
    providers: list[str] | None = None
    default_model: str | None = None
    backend: dict[str, Any] | None = None
    workspace_dir: str | None = None
    skill_package_ids: list[str] | None = None
    knowledge_base_ids: list[str] | None = None
    mcp_servers: list[str] | None = None
    color: str | None = None
    agent_id: str | None = None
    icon_url: str | None = None
    welcome_message: str | None = None
    runtime_config: dict[str, Any] | None = None
    enable_trajectory: bool = True
    conversation_mode: str | None = None
    workspace_patch: Any = None
    composer_copies: tuple[tuple[str, Any], ...] = ()
    composer_report: Any = None
    quick_prompts: list[dict[str, Any]] | None = None
    inherit_manifest_profile: bool = False
    role_type: str | None = None
    scene: str | None = None
    person: str | None = None
    title: str | None = None
    tags: list[str] | None = None


def _repo(services: Any) -> MarketExpertRepo:
    return cast(MarketExpertRepo, services.market_expert_repo)


def _files(services: Any) -> ControlFileRepo:
    repo = getattr(services, "control_file_repo", None)
    if repo is None:
        raise RuntimeError("control_files repository is required for market experts")
    return cast(ControlFileRepo, repo)


def require_market_expert(services: Any, market_expert_id: str) -> MarketExpertRow:
    row = _repo(services).get(market_expert_id)
    if row is None:
        raise OctopError(
            ErrorCode.MARKET_EXPERT_NOT_FOUND,
            f"market expert {market_expert_id!r} not found",
        )
    return row


def resolve_market_expert_slug(
    *,
    repo: MarketExpertRepo,
    name: str,
    slug: str | None = None,
    exclude_id: str | None = None,
) -> str:
    """Return a unique slug; an explicitly requested taken slug is rejected."""
    requested_slug = (slug or "").strip()
    base = requested_slug or slugify(name) or "expert"
    existing = repo.get_by_slug(base)
    if requested_slug:
        if existing is not None and existing.id != exclude_id:
            raise OctopError.localized(
                ErrorCode.MARKET_EXPERT_SLUG_TAKEN,
                slug=base,
                details={"slug": base},
            )
        return base
    candidate = base
    suffix = 2
    while existing is not None and existing.id != exclude_id:
        candidate = f"{base}-{suffix}"
        suffix += 1
        existing = repo.get_by_slug(candidate)
    return candidate


def _read_manifest(repo: ControlFileRepo, market_expert_id: str) -> dict[str, Any]:
    raw = repo.get(_NAMESPACE, market_expert_id, MANIFEST_FILENAME)
    if raw is None:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def market_snapshot_manifest(services: Any, market_expert_id: str) -> dict[str, Any]:
    return _read_manifest(_files(services), market_expert_id)


def market_snapshot_files(services: Any, market_expert_id: str) -> list[str]:
    repo = _files(services)
    files = repo.paths(_NAMESPACE, market_expert_id)
    if MANIFEST_FILENAME in files:
        files = [MANIFEST_FILENAME] + [path for path in files if path != MANIFEST_FILENAME]
    return files


def market_skill_count(services: Any, market_expert_id: str) -> int:
    repo = _files(services)
    count = 0
    for path in repo.paths(_NAMESPACE, market_expert_id):
        parts = path.split("/")
        if len(parts) == 3 and parts[0] == "skills" and parts[2] == "SKILL.md" and parts[1]:
            count += 1
    return count


def market_prompt_files(services: Any, market_expert_id: str) -> dict[str, str]:
    """Return editable root prompt files (``SOUL.md`` etc.) as UTF-8 text."""
    repo = _files(services)
    out: dict[str, str] = {}
    for path, content in repo.list_files(_NAMESPACE, market_expert_id):
        if path not in _MARKET_PROMPT_FILES:
            continue
        try:
            out[path] = content.decode("utf-8")
        except UnicodeDecodeError:
            continue
    return out


def read_market_expert_avatar(services: Any, market_expert_id: str) -> tuple[bytes, str] | None:
    repo = _files(services)
    for relative in AVATAR_RELPATHS + LEGACY_AVATAR_RELPATHS:
        data = repo.get(_NAMESPACE, market_expert_id, relative)
        if not data:
            continue
        media_type = sniff_image_media_type(data[:16]) or "application/octet-stream"
        return data, media_type
    return None


def _welcome_payload(manifest: dict[str, Any]) -> tuple[str, str, list[dict[str, Any]]]:
    wm = manifest.get("welcome_message")
    if isinstance(wm, dict):
        zh = str(wm.get("zh") or "")
        en = str(wm.get("en") or "")
    elif isinstance(wm, str):
        zh = en = wm
    else:
        zh = en = ""
    raw_prompts = manifest.get("quick_prompts")
    prompts = (
        [item for item in raw_prompts if isinstance(item, dict)]
        if isinstance(raw_prompts, list)
        else []
    )
    return zh, en, prompts


def _task_examples(manifest: dict[str, Any]) -> dict[str, list[str]] | None:
    raw = manifest.get("task_examples")
    return raw if isinstance(raw, dict) else None


def _manifest_tags(manifest: dict[str, Any]) -> list[str]:
    return clean_profile_tags(manifest.get("tags"))


def _compose_manifest(
    *,
    slug: str,
    name: str,
    description: str,
    icon_name: str = "",
    color: str = "",
    icon_url: str | None = None,
    welcome_zh: str = "",
    welcome_en: str = "",
    quick_prompts: list[dict[str, Any]] | None = None,
    task_examples: dict[str, list[str]] | None = None,
    role_type: str | None = None,
    scene: str | None = None,
    person: str | None = None,
    title: str | None = None,
    tags: list[str] | None = None,
    prompt_files: list[str] | None = None,
) -> bytes:
    data: dict[str, Any] = {
        "id": slug,
        "label": {"zh": name, "en": name},
        "description": {"zh": description, "en": description},
        "welcome_message": {"zh": welcome_zh or "", "en": welcome_en or ""},
    }
    if prompt_files:
        data["prompt_files"] = sorted(prompt_files)
    if icon_name:
        data["icon_name"] = icon_name
    if icon_url:
        data["icon_url"] = icon_url
    if color:
        data["color"] = color
    if quick_prompts:
        data["quick_prompts"] = quick_prompts
    if task_examples is not None:
        data["task_examples"] = task_examples
    if role_type in ("expert", "assistant"):
        data["role_type"] = role_type
    for key, value in (
        ("scene", scene),
        ("person", person),
        ("title", title),
    ):
        cleaned = clean_profile_text(value)
        if cleaned:
            data[key] = cleaned
    cleaned_tags = clean_profile_tags(tags)
    if cleaned_tags:
        data["tags"] = cleaned_tags
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


def _normalize_prompt_files(files: list[dict[str, str]] | None) -> dict[str, str]:
    if not files:
        return {}
    if len(files) > _MAX_PROMPT_FILES:
        raise OctopError(
            ErrorCode.MARKET_EXPERT_BAD_REQUEST,
            f"at most {_MAX_PROMPT_FILES} prompt files are allowed",
        )
    out: dict[str, str] = {}
    for item in files:
        raw_path = str(item.get("path") or "")
        path = safe_relative_path(raw_path)
        if path is None or path not in _MARKET_PROMPT_FILES:
            raise OctopError(
                ErrorCode.MARKET_EXPERT_BAD_REQUEST,
                f"unsupported prompt file path: {raw_path!r}",
            )
        content = str(item.get("content") or "")
        if len(content) > _MAX_PROMPT_CHARS:
            raise OctopError(
                ErrorCode.MARKET_EXPERT_BAD_REQUEST,
                f"prompt file {path!r} exceeds {_MAX_PROMPT_CHARS} characters",
            )
        out[path] = content
    return out


def _write_snapshot_tree(
    files_repo: ControlFileRepo, market_expert_id: str, directory: Path
) -> None:
    payloads: list[tuple[str, bytes]] = []
    for dirpath, _dirnames, filenames in os.walk(directory):
        current = Path(dirpath)
        for filename in filenames:
            path = current / filename
            if path.is_symlink() or not path.is_file():
                continue
            payloads.append((path.relative_to(directory).as_posix(), path.read_bytes()))
    if not payloads:
        raise OctopError(
            ErrorCode.MARKET_EXPERT_BAD_REQUEST,
            "market expert snapshot has no files",
        )
    files_repo.replace_tree(_NAMESPACE, market_expert_id, payloads)


async def create_market_expert(
    *,
    services: Any,
    user: User,
    name: str,
    description: str = "",
    slug: str | None = None,
    icon_name: str = "",
    color: str = "",
    icon_url: str | None = None,
    role_type: str | None = None,
    scene: str | None = None,
    person: str | None = None,
    title: str | None = None,
    tags: list[str] | None = None,
    welcome_message_zh: str = "",
    welcome_message_en: str = "",
    quick_prompts: list[dict[str, Any]] | None = None,
    task_examples: dict[str, list[str]] | None = None,
    files: list[dict[str, str]] | None = None,
    source_agent_id: str | None = None,
    source_workspace: Any | None = None,
    sort_weight: int = 0,
) -> MarketExpertRow:
    """Create a market expert from admin-supplied content or an owned agent workspace."""
    repo = _repo(services)
    files_repo = _files(services)
    clean_name = name.strip()
    if not clean_name:
        raise OctopError(
            ErrorCode.MARKET_EXPERT_BAD_REQUEST,
            "market expert name must not be blank",
        )
    resolved_slug = resolve_market_expert_slug(repo=repo, name=clean_name, slug=slug)
    market_expert_id = f"mkt-{new_ulid()}"
    normalized_role = "assistant" if role_type == "assistant" else "expert"
    cleaned_scene = clean_profile_text(scene)
    cleaned_person = clean_profile_text(person)
    cleaned_title = clean_profile_text(title)
    cleaned_tags = clean_profile_tags(tags)
    clean_icon = (icon_name or "").strip()
    clean_color = (color or "").strip()
    prompts = list(quick_prompts or [])
    staging = Path(tempfile.mkdtemp(prefix="octop-market-"))
    try:
        snapshot_dir = staging / "snapshot"
        if source_workspace is not None:
            metadata = PublishedExpertSnapshotMeta(
                name=clean_name,
                description=description,
                icon_name=clean_icon or None,
                color=clean_color or None,
                label_zh=clean_name,
                label_en=clean_name,
                welcome_message_zh=welcome_message_zh,
                welcome_message_en=welcome_message_en,
                quick_prompts=tuple(prompts),
                task_examples=task_examples,
                icon_url=public_portrait_icon_url(icon_url),
                role_type=normalized_role,
                scene=cleaned_scene,
                person=cleaned_person,
                title=cleaned_title,
                tags=cleaned_tags,
            )
            await export_agent_workspace_to_dir(
                workspace=source_workspace,
                dest=snapshot_dir,
                metadata=metadata,
                manifest_id=resolved_slug,
            )
        else:
            snapshot_dir.mkdir(parents=True, exist_ok=True)
            normalized_files = _normalize_prompt_files(files)
            for path, content in normalized_files.items():
                target = snapshot_dir.joinpath(*PurePosixPath(path).parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content.encode("utf-8"))
            manifest = _compose_manifest(
                slug=resolved_slug,
                name=clean_name,
                description=description,
                icon_name=clean_icon,
                color=clean_color,
                icon_url=public_portrait_icon_url(icon_url) or "",
                welcome_zh=welcome_message_zh,
                welcome_en=welcome_message_en,
                quick_prompts=prompts,
                task_examples=task_examples,
                role_type=normalized_role,
                scene=cleaned_scene,
                person=cleaned_person,
                title=cleaned_title,
                tags=cleaned_tags,
                prompt_files=sorted(normalized_files),
            )
            (snapshot_dir / MANIFEST_FILENAME).write_bytes(manifest)
        await asyncio.to_thread(_write_snapshot_tree, files_repo, market_expert_id, snapshot_dir)
    finally:
        await asyncio.to_thread(shutil.rmtree, staging, ignore_errors=True)

    try:
        return repo.create(
            id=market_expert_id,
            slug=resolved_slug,
            name=clean_name,
            description=description,
            created_by=str(user.id),
            icon_name=clean_icon,
            color=clean_color,
            role_type=normalized_role,
            scene=cleaned_scene,
            person=cleaned_person,
            title=cleaned_title,
            tags=dump_id_list(cleaned_tags) if tags is not None else None,
            source_agent_id=source_agent_id,
            sort_weight=sort_weight,
        )
    except _DB_INTEGRITY_ERRORS as exc:
        await asyncio.to_thread(files_repo.delete_owner, _NAMESPACE, market_expert_id)
        raise OctopError.localized(
            ErrorCode.MARKET_EXPERT_SLUG_TAKEN,
            slug=resolved_slug,
            details={"slug": resolved_slug},
        ) from exc
    except Exception:
        await asyncio.to_thread(files_repo.delete_owner, _NAMESPACE, market_expert_id)
        raise


async def update_market_expert(
    *,
    services: Any,
    market_expert_id: str,
    name: Any = _UNSET,
    description: Any = _UNSET,
    slug: Any = _UNSET,
    icon_name: Any = _UNSET,
    color: Any = _UNSET,
    role_type: Any = _UNSET,
    scene: Any = _UNSET,
    person: Any = _UNSET,
    title: Any = _UNSET,
    tags: Any = _UNSET,
    welcome_message: tuple[str, str] | None = None,
    quick_prompts: list[dict[str, Any]] | None = None,
    clear_quick_prompts: bool = False,
    task_examples: dict[str, list[str]] | None = None,
    clear_task_examples: bool = False,
    files: list[dict[str, str]] | None = None,
    sort_weight: int | None = None,
) -> MarketExpertRow:
    """Partially update metadata, manifest and prompt files.

    ``welcome_message`` replaces both locales when given; ``clear_*`` flags
    explicitly reset list/map fields (omission keeps the current manifest).
    """
    repo = _repo(services)
    files_repo = _files(services)
    row = require_market_expert(services, market_expert_id)
    new_name = row.name if name is _UNSET else str(name).strip()
    if not new_name:
        raise OctopError(
            ErrorCode.MARKET_EXPERT_BAD_REQUEST,
            "market expert name must not be blank",
        )
    new_description = row.description if description is _UNSET else str(description)
    requested_slug = None if slug is _UNSET else (str(slug).strip() or None)
    new_slug = resolve_market_expert_slug(
        repo=repo,
        name=new_name,
        slug=requested_slug if requested_slug is not None else row.slug,
        exclude_id=row.id,
    )
    new_icon_name = row.icon_name if icon_name is _UNSET else str(icon_name or "").strip()
    new_color = row.color if color is _UNSET else str(color or "").strip()
    new_role_type = (
        row.role_type
        if role_type is _UNSET
        else ("assistant" if str(role_type) == "assistant" else "expert")
    )
    new_scene = row.scene if scene is _UNSET else clean_profile_text(scene)
    new_person = row.person if person is _UNSET else clean_profile_text(person)
    new_title = row.title if title is _UNSET else clean_profile_text(title)
    if tags is _UNSET:
        new_tags_json = row.tags
    else:
        cleaned_tags = clean_profile_tags(tags) if tags is not None else []
        new_tags_json = dump_id_list(cleaned_tags) if tags is not None else None
    resolved_tags = clean_profile_tags(tags) if tags is not _UNSET else None

    async with _locked(row.id):
        manifest = _read_manifest(files_repo, row.id)
        existing_zh, existing_en, existing_prompts = _welcome_payload(manifest)
        if welcome_message is not None:
            manifest_welcome_zh, manifest_welcome_en = welcome_message
        else:
            manifest_welcome_zh, manifest_welcome_en = existing_zh, existing_en
        if clear_quick_prompts:
            manifest_prompts: list[dict[str, Any]] = []
        elif quick_prompts is not None:
            manifest_prompts = list(quick_prompts)
        else:
            manifest_prompts = existing_prompts
        if clear_task_examples:
            manifest_task_examples: dict[str, list[str]] | None = None
        elif task_examples is not None:
            manifest_task_examples = task_examples
        else:
            manifest_task_examples = _task_examples(manifest)
        manifest_tags = resolved_tags if resolved_tags is not None else _manifest_tags(manifest)

        current_files: dict[str, Any] = dict(files_repo.list_files(_NAMESPACE, row.id))
        if files is not None:
            normalized = _normalize_prompt_files(files)
            current_files = {
                path: content
                for path, content in current_files.items()
                if path not in _MARKET_PROMPT_FILES and path != MANIFEST_FILENAME
            }
            current_files.update(normalized)
            prompt_files = sorted(normalized)
        else:
            prompt_files = sorted(path for path in current_files if path in _MARKET_PROMPT_FILES)
            current_files.pop(MANIFEST_FILENAME, None)

        existing_manifest_url = manifest.get("icon_url")
        manifest_bytes = _compose_manifest(
            slug=new_slug,
            name=new_name,
            description=new_description,
            icon_name=new_icon_name,
            color=new_color,
            icon_url=(existing_manifest_url if isinstance(existing_manifest_url, str) else ""),
            welcome_zh=manifest_welcome_zh,
            welcome_en=manifest_welcome_en,
            quick_prompts=manifest_prompts,
            task_examples=manifest_task_examples,
            role_type=new_role_type,
            scene=new_scene,
            person=new_person,
            title=new_title,
            tags=manifest_tags,
            prompt_files=prompt_files,
        )
        current_files[MANIFEST_FILENAME] = manifest_bytes
        files_repo.replace_tree(_NAMESPACE, row.id, list(current_files.items()))

    try:
        return repo.update(
            row.id,
            slug=new_slug,
            name=new_name,
            description=new_description,
            icon_name=new_icon_name,
            color=new_color,
            role_type=new_role_type,
            scene=new_scene,
            person=new_person,
            title=new_title,
            tags=new_tags_json,
            sort_weight=row.sort_weight if sort_weight is None else sort_weight,
        )
    except _DB_INTEGRITY_ERRORS as exc:
        raise OctopError.localized(
            ErrorCode.MARKET_EXPERT_SLUG_TAKEN,
            slug=new_slug,
            details={"slug": new_slug},
        ) from exc


async def delete_market_expert(*, services: Any, market_expert_id: str) -> MarketExpertRow:
    """Physically remove the market listing and its snapshot; installed agents stay."""
    row = require_market_expert(services, market_expert_id)
    async with _locked(row.id):
        _repo(services).delete(row.id)
        _files(services).delete_owner(_NAMESPACE, row.id)
    return row


async def upload_market_expert_avatar(
    *,
    services: Any,
    market_expert_id: str,
    data: bytes,
) -> MarketExpertRow:
    row = require_market_expert(services, market_expert_id)
    files_repo = _files(services)
    media_type = sniff_avatar_media_type(data)
    relpath = avatar_relpath_for_media(media_type)
    async with _locked(row.id):
        existing = files_repo.list_files(_NAMESPACE, row.id)
        kept = [(path, content) for path, content in existing if path not in _AVATAR_PATHS]
        kept.append((relpath, data))
        files_repo.replace_tree(_NAMESPACE, row.id, kept)
    return _repo(services).update(row.id)


def _mark_workspace_bootstrapped(workspace: Any) -> None:
    """Close onboarding for a freshly seeded market-expert workspace."""
    workspace.write_text(".bootstrapped", "", force=True)
    workspace.write_text("BOOTSTRAP.md", "", force=True)


async def install_market_expert(
    *,
    services: Any,
    registry: Any,
    user: User,
    market_expert_id: str,
    options: MarketExpertInstallOptions,
) -> dict[str, Any]:
    """Create a private agent from the market snapshot and bump ``install_count``."""
    row = require_market_expert(services, market_expert_id)
    files_repo = _files(services)
    staging = Path(tempfile.mkdtemp(prefix="octop-market-install-"))
    snapshot_dir = staging / "snapshot"
    try:
        stored_files = files_repo.list_files(_NAMESPACE, row.id)
        if not stored_files:
            raise OctopError(
                ErrorCode.MARKET_EXPERT_NOT_FOUND,
                f"market expert {market_expert_id!r} snapshot not found",
            )
        snapshot_dir.mkdir(parents=True, exist_ok=True)
        for relative, content in stored_files:
            target = snapshot_dir.joinpath(*PurePosixPath(relative).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)

        package_ids = (
            registry.validate_skill_package_ids(options.skill_package_ids)
            if options.skill_package_ids is not None
            else None
        )
        if package_ids:
            registry.assert_backend_supports_skill_packages(options.backend)

        config_extra: dict[str, Any] = {}
        if options.providers:
            config_extra["providers"] = list(options.providers)
        if options.backend:
            config_extra["backend"] = options.backend
        from octop.infra.agents.workspace.dir import apply_explicit_workspace_dir  # noqa: PLC0415

        apply_explicit_workspace_dir(config_extra, options.workspace_dir)
        apply_enable_trajectory(config_extra, options.enable_trajectory)
        if options.conversation_mode:
            config_extra["conversation_mode"] = options.conversation_mode

        async def seed_snapshot(created_row: Any, workspace: Any) -> None:
            await seed_expert_directory(expert_dir=snapshot_dir, workspace=workspace)
            # Market experts are curated, ready-made personas: their SOUL.md /
            # AGENTS.md must drive the very first reply. Without the completion
            # marker the harness appends BOOTSTRAP.md ("freshly activated agent")
            # and suppresses workspace memory on the first turn. Pre-shadow the
            # generic BOOTSTRAP.md template too so init_workspace cannot drop the
            # onboarding script into a persona workspace.
            await asyncio.to_thread(_mark_workspace_bootstrapped, workspace)
            await bind_workspace_avatar_icon_url(registry, created_row.agent_id, workspace)
            patch = options.workspace_patch
            if patch is not None or options.composer_copies:
                from octop.infra.agents.experts.composer_files import (  # noqa: PLC0415
                    ComposerWorkspacePatch,
                    apply_composer_workspace_patch,
                )

                await apply_composer_workspace_patch(
                    workspace,
                    patch if patch is not None else ComposerWorkspacePatch(),
                    copies=options.composer_copies,
                    report=options.composer_report,
                )
            if options.quick_prompts is not None:
                await apply_workspace_quick_prompts(workspace, options.quick_prompts)

        manifest = _read_manifest(files_repo, row.id)
        manifest_profile = (
            snapshot_profile_from_manifest(manifest) if options.inherit_manifest_profile else None
        )
        created = await registry.create(
            AgentCreateSpec(
                name=options.name,
                agent_id=options.agent_id,
                user_id=user.id,
                description=options.description or row.description,
                default_model=options.default_model,
                runtime_config=options.runtime_config or {},
                config=config_extra,
                template_name=None,
                icon_name=row.icon_name or None,
                icon_url=options.icon_url,
                color=options.color or row.color or None,
                skill_package_ids=package_ids,
                knowledge_base_ids=options.knowledge_base_ids,
                mcp_servers=options.mcp_servers,
                published_expert_id=None,
                market_expert_id=row.id,
                welcome_message=options.welcome_message,
                role_type=(
                    options.role_type
                    if options.role_type is not None
                    else (manifest_profile["role_type"] if manifest_profile else None)
                ),
                scene=(
                    options.scene
                    if options.scene is not None
                    else (manifest_profile["scene"] if manifest_profile else None)
                ),
                person=(
                    options.person
                    if options.person is not None
                    else (manifest_profile["person"] if manifest_profile else None)
                ),
                title=(
                    options.title
                    if options.title is not None
                    else (manifest_profile["title"] if manifest_profile else None)
                ),
                tags=(
                    options.tags
                    if options.tags is not None
                    else (manifest_profile["tags"] if manifest_profile else None)
                ),
            ),
            defer_bootstrap=True,
            workspace_initializer=seed_snapshot,
        )
        _repo(services).increment_install(row.id)
        return {
            "id": created.id,
            "agent_id": created.agent_id,
            "user_id": created.user_id,
            "name": created.name,
            "description": created.description,
            "default_model": created.default_model,
            "state": created.last_state or "unknown",
            "market_expert_id": row.id,
            # Persona workspaces are seeded with the onboarding marker above.
            "bootstrap_pending": False,
        }
    finally:
        await asyncio.to_thread(shutil.rmtree, staging, ignore_errors=True)
