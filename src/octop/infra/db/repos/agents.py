"""Agent table access."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import UNSET, DbRow, bool_int, map_rows, now_ts, optional_updates
from octop.infra.users.groups import RESOURCE_EXPERT, group_visibility_sql


def _unix_ts(value: object) -> int:
    """Coerce a DB timestamp to unix seconds.

    ``agents.created_at`` / ``updated_at`` are INTEGER, but SQLite will store
    a text datetime if one was written. Listing must not crash on that.
    """
    if value is None:
        return 0
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    text = str(value).strip()
    if not text:
        return 0
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0


def _opt_str(r: DbRow, key: str) -> str | None:
    try:
        value = r[key]
    except (KeyError, IndexError):
        return None
    if value is None:
        return None
    text = str(value)
    return text if text else None


@dataclass(frozen=True)
class AgentRow:
    id: int
    agent_id: str
    user_id: int | None
    name: str
    description: str | None
    persona_mbti: str | None
    default_model: str | None
    system_prompt: str | None
    enabled: int
    config_json: str | None
    last_state: str | None
    last_error: str | None
    created_at: int
    updated_at: int
    icon: str | None = None
    template_name: str | None = None
    is_shared: int = 0
    color: str | None = None
    icon_name: str | None = None
    icon_url: str | None = None
    skill_package_ids: str | None = None
    published_expert_id: str | None = None
    welcome_message: str | None = None
    knowledge_base_ids: str | None = None
    mcp_servers: str | None = None
    kind: str = "expert"
    autonomy_enabled: int = 0
    external_sharing_policy: str = "{}"
    desired_state: str | None = None
    role_type: str | None = None
    scene: str | None = None
    person: str | None = None
    title: str | None = None
    tags: str | None = None
    market_expert_id: str | None = None

    @classmethod
    def from_row(cls, r: DbRow) -> AgentRow:
        try:
            is_shared = int(r["is_shared"])
        except KeyError:
            is_shared = 0
        try:
            kind_raw = r["kind"]
        except (KeyError, IndexError):
            kind_raw = None
        kind = str(kind_raw).strip() if kind_raw else "expert"
        if kind not in {"expert", "team", "managed"}:
            kind = "expert"
        try:
            autonomy_enabled = int(r["autonomy_enabled"])
        except (KeyError, IndexError, TypeError, ValueError):
            # Databases that predate the autonomy column must still load.
            autonomy_enabled = 0
        try:
            desired_raw = r["desired_state"]
        except (KeyError, IndexError):
            desired_raw = None
        desired_state = str(desired_raw) if desired_raw else None
        return cls(
            id=r["id"],
            agent_id=r["agent_id"],
            user_id=r["user_id"],
            name=r["name"],
            description=r["description"],
            persona_mbti=r["persona_mbti"],
            default_model=r["default_model"],
            system_prompt=r["system_prompt"],
            enabled=r["enabled"],
            config_json=r["config_json"],
            last_state=r["last_state"],
            last_error=r["last_error"],
            created_at=_unix_ts(r["created_at"]),
            updated_at=_unix_ts(r["updated_at"]),
            icon=r["icon"],
            template_name=r["template_name"],
            is_shared=is_shared,
            color=_opt_str(r, "color"),
            icon_name=_opt_str(r, "icon_name"),
            icon_url=_opt_str(r, "icon_url"),
            skill_package_ids=_opt_str(r, "skill_package_ids"),
            published_expert_id=_opt_str(r, "published_expert_id"),
            welcome_message=_opt_str(r, "welcome_message"),
            knowledge_base_ids=_opt_str(r, "knowledge_base_ids"),
            mcp_servers=_opt_str(r, "mcp_servers"),
            kind=kind,
            autonomy_enabled=autonomy_enabled,
            external_sharing_policy=_opt_str(r, "external_sharing_policy") or "{}",
            desired_state=desired_state,
            role_type=_opt_str(r, "role_type"),
            scene=_opt_str(r, "scene"),
            person=_opt_str(r, "person"),
            title=_opt_str(r, "title"),
            tags=_opt_str(r, "tags"),
            market_expert_id=_opt_str(r, "market_expert_id"),
        )


@dataclass(frozen=True)
class AgentInstanceStateRow:
    agent_id: str
    instance_id: str
    state: str
    last_error: str | None
    updated_at: int

    @classmethod
    def from_row(cls, r: DbRow) -> AgentInstanceStateRow:
        return cls(
            agent_id=str(r["agent_id"]),
            instance_id=str(r["instance_id"]),
            state=str(r["state"]),
            last_error=_opt_str(r, "last_error"),
            updated_at=_unix_ts(r["updated_at"]),
        )


_MOBILE_PROFILE_COLUMN_NAMES = ("role_type", "scene", "person", "title", "tags")


class AgentRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db
        self._has_mobile_profile_columns: bool = False
        self._has_market_expert_column: bool = False

    def _market_expert_column_ready(self) -> bool:
        """True once migration 067 has added ``agents.market_expert_id``."""
        if self._has_market_expert_column:
            return True
        with self._db.connect() as conn:
            if self._db.dialect == "postgresql":
                rows = conn.execute(
                    "SELECT column_name AS name FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name = ?",
                    ("agents",),
                ).fetchall()
            else:
                rows = conn.execute("PRAGMA table_info(agents)").fetchall()
        self._has_market_expert_column = any(
            str(r["name"]) == "market_expert_id" for r in rows
        )
        return self._has_market_expert_column

    def _mobile_columns_ready(self) -> bool:
        """True once migration 066 has added the mobile profile columns.

        Only positive results are cached so an old replica that keeps running
        across a rolling migration picks up the columns on its next write.
        """
        if self._has_mobile_profile_columns:
            return True
        with self._db.connect() as conn:
            if self._db.dialect == "postgresql":
                rows = conn.execute(
                    "SELECT column_name AS name FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name = ?",
                    ("agents",),
                ).fetchall()
            else:
                rows = conn.execute("PRAGMA table_info(agents)").fetchall()
        names = {str(r["name"]) for r in rows}
        self._has_mobile_profile_columns = all(c in names for c in _MOBILE_PROFILE_COLUMN_NAMES)
        return self._has_mobile_profile_columns

    def create(
        self,
        *,
        agent_id: str,
        user_id: int | None,
        name: str,
        description: str | None = None,
        persona_mbti: str | None = None,
        default_model: str | None = None,
        system_prompt: str | None = None,
        config_json: str | None = None,
        icon: str | None = None,
        template_name: str | None = None,
        color: str | None = None,
        icon_name: str | None = None,
        icon_url: str | None = None,
        skill_package_ids: str | None = None,
        published_expert_id: str | None = None,
        welcome_message: str | None = None,
        knowledge_base_ids: str | None = None,
        mcp_servers: str | None = None,
        kind: str = "expert",
        role_type: str | None = None,
        scene: str | None = None,
        person: str | None = None,
        title: str | None = None,
        tags: str | None = None,
        market_expert_id: str | None = None,
    ) -> str:
        ts = now_ts()
        agent_kind = kind if kind in {"expert", "team", "managed"} else "expert"
        columns = [
            "agent_id",
            "user_id",
            "name",
            "description",
            "persona_mbti",
            "default_model",
            "system_prompt",
            "enabled",
            "config_json",
            "icon",
            "template_name",
            "color",
            "icon_name",
            "icon_url",
            "skill_package_ids",
            "published_expert_id",
            "welcome_message",
            "knowledge_base_ids",
            "mcp_servers",
            "kind",
        ]
        values: list[object] = [
            agent_id,
            user_id,
            name,
            description,
            persona_mbti,
            default_model,
            system_prompt,
            1,
            config_json,
            icon,
            template_name,
            color,
            icon_name,
            icon_url,
            skill_package_ids,
            published_expert_id,
            welcome_message,
            knowledge_base_ids,
            mcp_servers,
            agent_kind,
        ]
        if self._mobile_columns_ready():
            columns.extend(["role_type", "scene", "person", "title", "tags"])
            values.extend([role_type, scene, person, title, tags])
        if self._market_expert_column_ready():
            columns.append("market_expert_id")
            values.append(market_expert_id)
        columns.extend(["created_at", "updated_at"])
        values.extend([ts, ts])
        placeholders = ", ".join("?" for _ in values)
        sql = f"INSERT INTO agents({', '.join(columns)}) VALUES ({placeholders})"
        with self._db.transaction() as conn:
            conn.execute(sql, tuple(values))
        return agent_id

    def get(self, agent_id: str) -> AgentRow | None:
        with self._db.connect() as conn:
            r = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
        return AgentRow.from_row(r) if r else None

    def list_by_user(self, user_id: int, *, include_disabled: bool = True) -> list[AgentRow]:
        sql = "SELECT * FROM agents WHERE user_id = ?"
        if not include_disabled:
            sql += " AND enabled = 1"
        sql += " ORDER BY created_at ASC, id ASC"
        with self._db.connect() as conn:
            rows = conn.execute(sql, (user_id,)).fetchall()
        return map_rows(rows, AgentRow)

    def count_by_user(
        self,
        user_id: int,
        *,
        kind: str | None = None,
        include_disabled: bool = True,
    ) -> int:
        sql = "SELECT COUNT(*) AS c FROM agents WHERE user_id = ?"
        params: list[object] = [user_id]
        if kind is not None:
            sql += " AND kind = ?"
            params.append(kind)
        if not include_disabled:
            sql += " AND enabled = 1"
        with self._db.connect() as conn:
            row = conn.execute(sql, params).fetchone()
        return int(row["c"]) if row is not None else 0

    def list_all(self, *, include_disabled: bool = True) -> list[AgentRow]:
        sql = "SELECT * FROM agents"
        if not include_disabled:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY created_at ASC, id ASC"
        with self._db.connect() as conn:
            rows = conn.execute(sql).fetchall()
        return map_rows(rows, AgentRow)

    def set_enabled(self, agent_id: str, enabled: bool) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE agents SET enabled = ?, updated_at = ? WHERE agent_id = ?",
                (bool_int(enabled), now_ts(), agent_id),
            )

    def set_autonomy_enabled(self, agent_id: str, enabled: bool) -> None:
        """Toggle the digital-employee runtime switch (docs digital-employee-plan D5)."""
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE agents SET autonomy_enabled = ?, updated_at = ? WHERE agent_id = ?",
                (bool_int(enabled), now_ts(), agent_id),
            )

    def set_shared(self, agent_id: str, shared: bool) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE agents SET is_shared = ?, updated_at = ? WHERE agent_id = ?",
                (bool_int(shared), now_ts(), agent_id),
            )

    def set_external_sharing_policy(self, agent_id: str, policy_json: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE agents SET external_sharing_policy = ?, updated_at = ? WHERE agent_id = ?",
                (policy_json, now_ts(), agent_id),
            )

    def list_shared(
        self,
        *,
        exclude_user_id: int | None = None,
        viewer_user_id: int | None = None,
    ) -> list[AgentRow]:
        """Enabled shared agents. ``viewer_user_id`` applies the group layer."""
        sql = "SELECT a.* FROM agents a WHERE a.is_shared = 1 AND a.enabled = 1"
        params: list[object] = []
        if exclude_user_id is not None:
            sql += " AND a.user_id != ?"
            params.append(exclude_user_id)
        if viewer_user_id is not None:
            sql += f" AND {group_visibility_sql(RESOURCE_EXPERT, 'a.agent_id')}"
            params.append(viewer_user_id)
        sql += " ORDER BY a.created_at ASC, a.id ASC"
        with self._db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return map_rows(rows, AgentRow)

    def set_state(self, agent_id: str, state: str, *, error: str | None = None) -> None:
        desired = state if state in ("running", "stopped") else None
        with self._db.transaction() as conn:
            if desired is not None:
                conn.execute(
                    "UPDATE agents SET last_state = ?, last_error = ?, desired_state = ?, "
                    "updated_at = ? WHERE agent_id = ?",
                    (state, error, desired, now_ts(), agent_id),
                )
            else:
                conn.execute(
                    "UPDATE agents SET last_state = ?, last_error = ?, updated_at = ? "
                    "WHERE agent_id = ?",
                    (state, error, now_ts(), agent_id),
                )

    def set_desired_state(self, agent_id: str, state: str) -> None:
        """Persist the shared desired runtime state (``running`` or ``stopped``)."""
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE agents SET desired_state = ?, updated_at = ? WHERE agent_id = ?",
                (state, now_ts(), agent_id),
            )

    def set_instance_state(
        self,
        agent_id: str,
        instance_id: str,
        state: str,
        *,
        error: str | None = None,
    ) -> None:
        """Record one replica's runtime state for an agent."""
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO agent_instance_state"
                "(agent_id, instance_id, state, last_error, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(agent_id, instance_id) DO UPDATE SET "
                "state = excluded.state, last_error = excluded.last_error, "
                "updated_at = excluded.updated_at",
                (agent_id, instance_id, state, error, now_ts()),
            )

    def get_instance_state(self, agent_id: str, instance_id: str) -> AgentInstanceStateRow | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM agent_instance_state WHERE agent_id = ? AND instance_id = ?",
                (agent_id, instance_id),
            ).fetchone()
        return AgentInstanceStateRow.from_row(row) if row else None

    def list_instance_states(self, instance_id: str) -> dict[str, AgentInstanceStateRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM agent_instance_state WHERE instance_id = ? ORDER BY agent_id",
                (instance_id,),
            ).fetchall()
        return {str(row["agent_id"]): AgentInstanceStateRow.from_row(row) for row in rows}

    def clear_instance_state(self, agent_id: str, instance_id: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "DELETE FROM agent_instance_state WHERE agent_id = ? AND instance_id = ?",
                (agent_id, instance_id),
            )

    def clear_instance_states_for_agent(self, agent_id: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "DELETE FROM agent_instance_state WHERE agent_id = ?",
                (agent_id,),
            )

    def update_config(
        self,
        agent_id: str,
        *,
        name: str | None | object = UNSET,
        description: str | None | object = UNSET,
        persona_mbti: str | None | object = UNSET,
        default_model: str | None | object = UNSET,
        system_prompt: str | None | object = UNSET,
        config_json: str | None | object = UNSET,
        icon: str | None | object = UNSET,
        template_name: str | None | object = UNSET,
        color: str | None | object = UNSET,
        icon_name: str | None | object = UNSET,
        icon_url: str | None | object = UNSET,
        skill_package_ids: str | None | object = UNSET,
        published_expert_id: str | None | object = UNSET,
        welcome_message: str | None | object = UNSET,
        knowledge_base_ids: str | None | object = UNSET,
        mcp_servers: str | None | object = UNSET,
        role_type: str | None | object = UNSET,
        scene: str | None | object = UNSET,
        person: str | None | object = UNSET,
        title: str | None | object = UNSET,
        tags: str | None | object = UNSET,
        market_expert_id: str | None | object = UNSET,
    ) -> None:
        fields, params = optional_updates(
            [
                ("name", name),
                ("description", description),
                ("persona_mbti", persona_mbti),
                ("default_model", default_model),
                ("system_prompt", system_prompt),
                ("config_json", config_json),
                ("icon", icon),
                ("template_name", template_name),
                ("color", color),
                ("icon_name", icon_name),
                ("icon_url", icon_url),
                ("skill_package_ids", skill_package_ids),
                ("published_expert_id", published_expert_id),
                ("welcome_message", welcome_message),
                ("knowledge_base_ids", knowledge_base_ids),
                ("mcp_servers", mcp_servers),
                ("role_type", role_type),
                ("scene", scene),
                ("person", person),
                ("title", title),
                ("tags", tags),
                ("market_expert_id", market_expert_id),
            ]
        )
        if not fields:
            return
        fields.append("updated_at = ?")
        params.append(now_ts())
        params.append(agent_id)
        with self._db.transaction() as conn:
            conn.execute(f"UPDATE agents SET {', '.join(fields)} WHERE agent_id = ?", params)

    def delete(self, agent_id: str) -> None:
        with self._db.transaction() as conn:
            # No foreign key. Thread and usage rows cascade from ``agents``.
            conn.execute("DELETE FROM care_push_records WHERE agent_id = ?", (agent_id,))
            conn.execute("DELETE FROM agent_instance_state WHERE agent_id = ?", (agent_id,))
            conn.execute("DELETE FROM agents WHERE agent_id = ?", (agent_id,))
