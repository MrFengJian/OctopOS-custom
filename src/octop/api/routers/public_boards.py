"""Public read-only workbench boards.

A board token is the only credential. Each cell delegates to the app's own
published snapshot/link; apps without an active publication render as a
placeholder instead of leaking a draft.
"""

from __future__ import annotations

import hashlib
import html
import time
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from octop.api.common.client_ip import resolve_client_ip
from octop.api.deps import get_server
from octop.infra.apps.boards import BoardService, parse_layout
from octop.infra.apps.limits import public_slot
from octop.infra.apps.service import AppService
from octop.infra.apps.wiring import build_app_service
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.server import OctopServer

router = APIRouter(prefix="/public/boards")
page_router = APIRouter()

_NO_STORE = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex",
}


class PublicBoardAppOut(BaseModel):
    app_id: str
    name: str
    description: str = ""
    published: bool = False
    public_url: str | None = None
    published_at: int | None = None


class PublicBoardLayoutOut(BaseModel):
    version: int
    items: list[dict[str, Any]] = Field(description="Grid rectangles with app ids.")


class PublicBoardOut(BaseModel):
    board_id: str
    name: str
    description: str = ""
    layout: PublicBoardLayoutOut
    apps: list[PublicBoardAppOut]


def _board_service(server: OctopServer) -> BoardService:
    if server.services is None:
        raise OctopError(ErrorCode.INTERNAL_ERROR, "server is not started")
    return BoardService(
        board_repo=server.services.light_app_board_repo,
        app_repo=server.services.light_app_repo,
    )


def _app_service(server: OctopServer) -> AppService:
    if server.services is None or server.app_runtime is None:
        raise OctopError(ErrorCode.INTERNAL_ERROR, "server is not started")
    return build_app_service(
        repos=server.services.repos,
        workspaces=server.app_runtime.agent_registry,
    )


def _origin(server: OctopServer, request: Request) -> str:
    base = (getattr(server.config, "public_base_url", "") or "").strip().rstrip("/")
    return base or str(request.base_url).rstrip("/")


def _app_rows(server: OctopServer, request: Request, board_row: Any) -> list[PublicBoardAppOut]:
    service = _app_service(server)
    origin = _origin(server, request)
    apps: list[PublicBoardAppOut] = []
    for item in parse_layout(board_row.layout_json)["items"]:
        app_id = str(item["app_id"])
        try:
            app = service.get(app_id)
        except OctopError:
            apps.append(PublicBoardAppOut(app_id=app_id, name=app_id, published=False))
            continue
        publication = service.get_publication(app)
        active = bool(
            publication is not None
            and publication.revoked_at is None
            and (publication.expires_at is None or publication.expires_at > int(time.time()))
        )
        token = service.get_publication_token(app) if active else None
        if token is None:
            apps.append(
                PublicBoardAppOut(
                    app_id=app.app_id,
                    name=app.name,
                    description=app.description,
                    published=False,
                )
            )
            continue
        apps.append(
            PublicBoardAppOut(
                app_id=app.app_id,
                name=app.name,
                description=app.description,
                published=True,
                public_url=f"{origin}/p/{quote(token, safe='')}",
                published_at=publication.snapshot_at if publication is not None else None,
            )
        )
    return apps


def _public_board(
    server: OctopServer, request: Request, token: str
) -> tuple[Any, list[PublicBoardAppOut]]:
    row = _board_service(server).resolve_public(token)
    if row is None:
        raise OctopError(ErrorCode.BOARD_NOT_FOUND, "board not found")
    return row, _app_rows(server, request, row)


async def _limit(token: str, request: Request) -> AsyncIterator[None]:
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    async with public_slot(f"public-board:{digest}:{resolve_client_ip(request)}"):
        yield


@router.get(
    "/{token}",
    response_model=PublicBoardOut,
    summary="Get a public workbench board",
    description="Read-only board layout and app summaries; the token is the only credential.",
)
async def get_public_board(
    token: str,
    request: Request,
    _limit: None = Depends(_limit),
    server: OctopServer = Depends(get_server),
) -> JSONResponse:
    row, apps = _public_board(server, request, token)
    payload = PublicBoardOut(
        board_id=row.board_id,
        name=row.name,
        description=row.description,
        layout=PublicBoardLayoutOut.model_validate(parse_layout(row.layout_json)),
        apps=apps,
    )
    return JSONResponse(payload.model_dump(), headers=_NO_STORE)


def _escape(value: object) -> str:
    return html.escape(str(value or ""), quote=True)


def _render_page(row: Any, apps: list[PublicBoardAppOut]) -> str:
    by_id = {app.app_id: app for app in apps}
    lanes: list[str] = []
    for item in parse_layout(row.layout_json)["items"]:
        app = by_id.get(str(item["app_id"]))
        if app is None:
            continue
        style = (
            f"grid-column:{int(item['x']) + 1} / span {int(item['w'])};"
            f"grid-row:{int(item['y']) + 1} / span {int(item['h'])};"
        )
        if app.published and app.public_url:
            body = (
                f'<iframe src="{_escape(app.public_url)}" title="{_escape(app.name)}" '
                'loading="lazy" referrerpolicy="no-referrer"></iframe>'
            )
        else:
            body = (
                '<div class="empty"><strong>'
                f"{_escape(app.name)}</strong><span>Not published</span></div>"
            )
        lanes.append(f'<section class="cell" style="{style}">{body}</section>')
    body = "".join(lanes) or '<p class="empty-board">This board is empty.</p>'
    return f"""<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_escape(row.name)}</title>
<meta name="description" content="{_escape(row.description)}">
<style>
  :root {{ color-scheme: light dark; }}
  * {{ box-sizing: border-box; }}
  html, body {{ margin: 0; min-height: 100%; background: #f6f8fb; color: #111827; }}
  body {{ font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif; }}
  header {{ padding: 18px 22px 10px; }}
  h1 {{ margin: 0; font-size: 20px; }}
  header p {{ margin: 6px 0 0; color: #6b7280; font-size: 13px; }}
  .board {{ display: grid; grid-template-columns: repeat(12, minmax(0, 1fr));
            grid-auto-rows: 80px; gap: 12px; padding: 12px 22px 22px; }}
  .cell {{ min-height: 160px; border: 1px solid #e5e7eb; border-radius: 12px;
           overflow: hidden; background: #fff; }}
  .cell iframe {{ width: 100%; height: 100%; border: 0; display: block; background: #fff; }}
  .empty {{ height: 100%; display: flex; flex-direction: column; align-items: center;
            justify-content: center; gap: 6px; color: #9ca3af; font-size: 13px; }}
  .empty strong {{ color: #4b5563; font-size: 14px; }}
  .empty-board {{ padding: 40px 22px; color: #6b7280; }}
  @media (max-width: 900px) {{
    .board {{ grid-template-columns: 1fr; grid-auto-rows: auto; }}
    .cell {{ grid-column: 1 / -1 !important; grid-row: auto !important; height: 420px; }}
  }}
</style></head>
<body>
<header><h1>{_escape(row.name)}</h1>{
        f"<p>{_escape(row.description)}</p>" if row.description else ""
    }</header>
<main class="board">{body}</main>
</body></html>"""


@page_router.get("/p/board/{token}", response_class=HTMLResponse, include_in_schema=False)
async def public_board_page(
    token: str,
    request: Request,
    _limit: None = Depends(_limit),
    server: OctopServer = Depends(get_server),
) -> HTMLResponse:
    row, apps = _public_board(server, request, token)
    return HTMLResponse(_render_page(row, apps), headers=_NO_STORE)


__all__ = ["page_router", "router"]
