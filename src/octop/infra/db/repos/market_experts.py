"""Global admin-curated market expert templates (isolated from user share)."""

from __future__ import annotations

from dataclasses import dataclass

from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import UNSET, DbRow, map_rows, now_ts

_MAX_SORT_ORDER_SQL = {
    "default": "sort_weight DESC, install_count DESC, created_at DESC, id DESC",
    "latest": "created_at DESC, id DESC",
    "hot": "install_count DESC, last_installed_at DESC, created_at DESC, id DESC",
}


@dataclass(frozen=True)
class MarketExpertRow:
    id: str
    pk: int
    slug: str
    name: str
    description: str
    created_by: str
    icon_name: str
    color: str
    role_type: str
    scene: str | None
    person: str | None
    title: str | None
    tags: str | None
    source_agent_id: str | None
    install_count: int
    last_installed_at: int | None
    sort_weight: int
    created_at: int
    updated_at: int

    @classmethod
    def from_row(cls, r: DbRow) -> MarketExpertRow:
        last_installed = r["last_installed_at"]
        return cls(
            id=str(r["market_expert_id"]),
            pk=int(r["id"]),
            slug=r["slug"],
            name=r["name"],
            description=r["description"],
            created_by=r["created_by"],
            icon_name=r["icon_name"],
            color=r["color"],
            role_type=r["role_type"],
            scene=r["scene"],
            person=r["person"],
            title=r["title"],
            tags=r["tags"],
            source_agent_id=r["source_agent_id"],
            install_count=int(r["install_count"]),
            last_installed_at=int(last_installed) if last_installed is not None else None,
            sort_weight=int(r["sort_weight"]),
            created_at=int(r["created_at"]),
            updated_at=int(r["updated_at"]),
        )


class MarketExpertRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def list_all(
        self,
        *,
        scene: str | None = None,
        sort: str = "default",
    ) -> list[MarketExpertRow]:
        order = _MAX_SORT_ORDER_SQL.get(sort, _MAX_SORT_ORDER_SQL["default"])
        sql = "SELECT * FROM market_experts"
        params: list[object] = []
        if scene:
            sql += " WHERE scene = ?"
            params.append(scene)
        sql += f" ORDER BY {order}"
        with self._db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return map_rows(rows, MarketExpertRow)

    def get(self, market_expert_id: str) -> MarketExpertRow | None:
        with self._db.connect() as conn:
            r = conn.execute(
                "SELECT * FROM market_experts WHERE market_expert_id = ?",
                (market_expert_id,),
            ).fetchone()
        return MarketExpertRow.from_row(r) if r else None

    def get_by_slug(self, slug: str) -> MarketExpertRow | None:
        with self._db.connect() as conn:
            r = conn.execute(
                "SELECT * FROM market_experts WHERE slug = ?",
                (slug,),
            ).fetchone()
        return MarketExpertRow.from_row(r) if r else None

    def create(
        self,
        *,
        id: str,
        slug: str,
        name: str,
        description: str = "",
        created_by: str,
        icon_name: str = "",
        color: str = "",
        role_type: str = "expert",
        scene: str | None = None,
        person: str | None = None,
        title: str | None = None,
        tags: str | None = None,
        source_agent_id: str | None = None,
        sort_weight: int = 0,
    ) -> MarketExpertRow:
        ts = now_ts()
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO market_experts("
                "market_expert_id, slug, name, description, created_by, icon_name, color, "
                "role_type, scene, person, title, tags, source_agent_id, "
                "install_count, last_installed_at, sort_weight, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?, ?, ?)",
                (
                    id,
                    slug,
                    name,
                    description,
                    created_by,
                    icon_name,
                    color,
                    role_type,
                    scene,
                    person,
                    title,
                    tags,
                    source_agent_id,
                    sort_weight,
                    ts,
                    ts,
                ),
            )
        row = self.get(id)
        if row is None:
            raise RuntimeError(f"market expert insert failed: {id}")
        return row

    def update(
        self,
        market_expert_id: str,
        *,
        slug: str | None | object = UNSET,
        name: str | None | object = UNSET,
        description: str | None | object = UNSET,
        icon_name: str | None | object = UNSET,
        color: str | None | object = UNSET,
        role_type: str | None | object = UNSET,
        scene: str | None | object = UNSET,
        person: str | None | object = UNSET,
        title: str | None | object = UNSET,
        tags: str | None | object = UNSET,
        source_agent_id: str | None | object = UNSET,
        sort_weight: int | None | object = UNSET,
    ) -> MarketExpertRow:
        fields: list[str] = []
        params: list[object] = []

        def put(column: str, value: object) -> None:
            if value is UNSET:
                return
            fields.append(f"{column} = ?")
            params.append(value)

        put("slug", slug)
        put("name", name)
        put("description", description)
        put("icon_name", icon_name)
        put("color", color)
        put("role_type", role_type)
        put("scene", scene)
        put("person", person)
        put("title", title)
        put("tags", tags)
        put("source_agent_id", source_agent_id)
        put("sort_weight", sort_weight)
        fields.append("updated_at = ?")
        params.append(now_ts())
        params.append(market_expert_id)
        with self._db.transaction() as conn:
            conn.execute(
                f"UPDATE market_experts SET {', '.join(fields)} WHERE market_expert_id = ?",
                tuple(params),
            )
        row = self.get(market_expert_id)
        if row is None:
            raise RuntimeError(f"market expert update failed: {market_expert_id}")
        return row

    def increment_install(self, market_expert_id: str) -> MarketExpertRow | None:
        """Record one successful install without bumping content ``updated_at``."""
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE market_experts "
                "SET install_count = install_count + 1, last_installed_at = ? "
                "WHERE market_expert_id = ?",
                (now_ts(), market_expert_id),
            )
        return self.get(market_expert_id)

    def delete(self, market_expert_id: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "DELETE FROM market_experts WHERE market_expert_id = ?",
                (market_expert_id,),
            )
