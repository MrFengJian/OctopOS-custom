# 移动端接口文档（Mobile v2 API）

> 适用范围：移动端花名册、智能助手、**两条专家市场路径**与招募闭环使用的 **`/api/v2` 增量接口**，共 17 个。
> 对话与任务能力仍沿用 v1 接口，不在本文范围内；官方云端市场 `/api/experts/hub*`（v1）保持原样。
> 两条市场路径并存且互不影响：**管理员运营的精选市场**（`market_experts`，§4）与**用户分享模板**（`published_experts`，§5）。
> 对应代码：`src/octop/api/routers/mobile_v2.py`、`src/octop/infra/agents/experts/market_templates.py`、`src/octop/infra/db/repos/market_experts.py`；迁移 `067_market_experts`。
> OpenAPI tag `mobile-v2`；管理端封装 `dashboard/src/api/modules/marketExperts.ts`、`mobileV2.ts`；种子脚本 `scripts/ci/seed_mobile_prototype.py`；集成测试 `tests/integration/test_market_experts.py`、`test_mobile_v2.py`、`test_mobile_v2_postgres.py`。

---

## 1. 设计与数据模型

- **增量兼容**：v2 响应 = v1 同名接口的完整响应 **+ 移动端档案字段**。v1 路由、请求模型、存储语义保持不变；v1 编辑会保留已设置的档案列。
- **基础路径**：`/api/v2`。例如 `GET /api/v2/agents` 对应 v1 的 `GET /api/agents`。
- **认证**：`Authorization: Bearer <access_token>`（与全站一致，token 来自 `POST /api/auth/login`；`current_user` 也接受 `?access_token=` 查询参数）。未初始化返回 `503 {"setup_required": true}`，未登录返回 `401`。
- **交互文档**：开启 `OCTOP_ENABLE_API_DOCS=1` 后可访问 `/api/docs`（Scalar）与 `/api/openapi.json`。
- **错误信封**：`{"error":{"code","message","details?"}}`。

### 1.1 移动端档案字段

| 字段 | 类型 | 约束 / 说明 |
|---|---|---|
| `role_type` | `"expert" \| "assistant"` | 花名册分类：专家 / 智能助手。读时缺失默认为 `"expert"` |
| `scene` | `string \| null` | 市场分类 slug，上限 64 字符。原型建议值：`finance`（战略财务）/ `pr`（品牌公关）/ `sales`（销售增长）/ `legal`（法律援助）/ `ai`（智能助手）；可留空或自定义 |
| `person` | `string \| null` | 卡片人物称谓，如「沈教授」，上限 128 字符 |
| `title` | `string \| null` | 人物头衔，上限 128 字符 |
| `tags` | `string[]` | 能力标签；读时恒为数组，写入时按纯文本去空白、去重、限长规范化 |
| `market_expert_id` | `string \| null` | **只读**。从**精选市场**（§4）安装的实例记录来源 market id，用于移动端「已安装」标记；v1 响应不含该字段 |
| `published_expert_id` | `string \| null` | **只读**（v1 已有）。从**分享模板**（§5）安装的实例记录来源模板 id，用于移动端「已招募」标记 |

- **agent 存储**：迁移 `066_agent_mobile_profile` 给 `agents` 增加 `role_type` / `scene` / `person` / `title` / `tags` 五列 `TEXT`（`tags` 存 JSON 字符串数组）；迁移 `067_market_experts` 给 `agents` 增加 `market_expert_id TEXT`。**v2 PATCH 只写这些列，绝不写入 `config_json`**；迁移幂等，支持 v66→v67 滚动升级。
- **专家市场存储**：使用独立新表 `market_experts`（**不复用** `published_experts`，与用户分享模板完全隔离）。迁移 067 创建：

| 列 | 说明 |
|---|---|
| `id` | 对外主键 `market_expert_id`，字符串 `mkt-<ULID>`（唯一）；内部另有自增整数列 `id` 仅用于稳定排序，不对外暴露 |
| `slug` | 唯一 slug（`idx_market_experts_slug`），未传时自动生成，冲突返回 `409 MARKET_EXPERT_SLUG_TAKEN` |
| `name` / `description` / `icon_name` / `color` | 展示信息 |
| `created_by` / `source_agent_id` | 创建管理员用户 id；从已有 agent 上架时记录源 agent id |
| `role_type` / `scene` / `person` / `title` / `tags` | 市场卡片的档案字段（安装时继承） |
| `install_count` / `last_installed_at` | **计数预留**：安装成功 `+1`（不修改 `updated_at`）；`install_count` 默认 `0` |
| `sort_weight` | 人工排序权重，默认 `0`；越大越靠前 |
| `created_at` / `updated_at` | 时间戳 |

- **市场快照存储**：市场专家的根提示词文件、`manifest.json`、头像存于 `control_files` 命名空间 `market_expert`（`owner_id = mkt-{ulid}`）。可编辑提示词文件白名单：`SOUL.md`、`IDENTITY.md`、`USER.md`、`AGENTS.md`、`TOOLS.md`、`HEARTBEAT.md`、`PROACTIVE.md`（最多 20 个文件，每文件上限 512KB）。安装时从快照物化到新 agent 工作区，并继承 manifest 中的欢迎语、快捷提示卡与档案字段。
- **从已有 agent 上架**：仅管理员可调用，且 `source_agent_id` 必须属于管理员本人（非本人返回 `403 FORBIDDEN`）。快照保留技能、头像等完整工作区内容；`role_type` / `scene` / `person` / `title` / `tags` / `description` / `icon_name` / `color` 若请求体未传则从源 agent 继承，`welcome_message` / `quick_prompts` 未传时读取源工作区 manifest。

### 1.2 公共响应结构

`LocalizedTextResponse`：`{"zh": "...", "en": "..."}`（缺省字段为空串）。

`QuickPromptResponse`：

```json
{
  "title": { "zh": "解读最新财报", "en": "Summarize the latest earnings" },
  "description": { "zh": "提炼关键指标", "en": "Highlight key metrics" },
  "prompt": { "zh": "请分析这份财报……", "en": "Analyze this report..." },
  "color": "#e8f4ff",
  "icon_name": "zap"
}
```

`MarketExpert`（列表项；详情额外带 `files` / `file_contents`）：

```json
{
  "id": "mkt-01MAMAYHYN694J1AA3A2J44H1S",
  "slug": "mob-market-finance",
  "name": "财务专家",
  "description": "……",
  "created_by": "1",
  "creator_username": "admin",
  "source_agent_id": null,
  "icon_name": null,
  "icon_url": "/api/v2/market/experts/mkt-01MAMAYHYN694J1AA3A2J44H1S/avatar",
  "color": "#785438",
  "skill_count": 0,
  "install_count": 3,
  "last_installed_at": "2026-12-20T10:00:00Z",
  "sort_weight": 0,
  "created_at": "2026-12-20T10:00:00Z",
  "updated_at": "2026-12-20T10:00:00Z",
  "role_type": "expert",
  "scene": "finance",
  "person": "沈教授",
  "title": "首席战略顾问",
  "tags": ["战略", "财务"],
  "welcome_message": { "zh": "……", "en": "..." },
  "quick_prompts": []
}
```

> 未上传头像时 `icon_url` 为 `/experts/avatars/default.svg`；上传后为 `/api/v2/market/experts/{id}/avatar`。

---

## 2. 接口总览

| # | Method | Path | 权限 | 说明 |
|---|---|---|---|---|
| 1 | GET | `/api/v2/agents` | user | 花名册列表（按 `role_type` / `scope` 过滤） |
| 2 | GET | `/api/v2/agents/{agent_id}` | user（owner/admin 同 v1） | 单个 agent 详情 |
| 3 | PATCH | `/api/v2/agents/{agent_id}` | owner / admin | 局部更新（含档案字段，不动 `config_json`） |
| 4 | POST | `/api/v2/agents/from-expert/{expert_id}` | user | 从内置专家模板创建独立实例（`name` 必填） |
| 5 | GET | `/api/v2/market/experts` | user | **精选市场**列表（`scene` / `q` / `sort`） |
| 6 | GET | `/api/v2/market/experts/{market_expert_id}` | user | 精选市场详情（含文件清单与提示词内容） |
| 7 | GET | `/api/v2/market/experts/{market_expert_id}/avatar` | user | 市场专家头像（支持 ETag/304） |
| 8 | POST | `/api/v2/market/experts` | **admin** | 创建市场专家（空白内容或从本人已有 agent 上架） |
| 9 | PATCH | `/api/v2/market/experts/{market_expert_id}` | **admin** | 更新市场专家 |
| 10 | POST | `/api/v2/market/experts/{market_expert_id}/avatar` | **admin** | 上传/替换头像（multipart `file`，≤5MB，png/jpg/webp/gif） |
| 11 | DELETE | `/api/v2/market/experts/{market_expert_id}` | **admin** | 下架（物理删除行与快照） |
| 12 | POST | `/api/v2/market/experts/{market_expert_id}/install` | user | 一键安装（创建私有实例并 `install_count + 1`） |
| 13 | GET | `/api/v2/experts/published` | user | **分享模板**列表（可按 `scene` 过滤） |
| 14 | GET | `/api/v2/experts/published/{expert_id}` | user | 分享模板详情（v1 详情 + 档案字段） |
| 15 | POST | `/api/v2/experts/published/{expert_id}/install` | user | 从分享模板招募私有实例 |
| 16 | POST | `/api/v2/agents/{agent_id}/publish-expert` | **admin** | 管理员把自己的 agent 分享到市场 |
| 17 | POST | `/api/v2/experts/published/{expert_id}/refresh` | **admin** | 重新快照源 agent 工作区并可改档案字段 |

> 权限图例：**user** = 任意已登录用户；**owner** = 资源所有者（或 admin）；**admin** = 需要管理员角色（非 admin 返回 `403 FORBIDDEN`）。

**两条市场路径的分工与隔离**

| | 精选市场（§4） | 分享模板（§5） |
|---|---|---|
| 存储 | 独立新表 `market_experts` + `control_files` 快照 | v1 `published_experts` + `control_files` 快照 |
| 谁来上架 | 管理员：空白创建或从本人 agent 上架 | 管理员把自己的 agent 发布为模板（v1 允许普通用户发布自己的 agent） |
| 谁能浏览/安装 | 所有登录用户 | 所有登录用户 |
| 排序 / 计数 | `sort_weight` / `install_count` / `sort` 排序口径 | 无计数，按创建时间倒序 |
| 实例来源标记 | `agents.market_expert_id` | `agents.published_expert_id`（v1 已有列） |
| 与 v1 的关系 | 完全隔离，不写入 `published_experts` | 即 v1 分享能力的 v2 增强版（响应叠加档案字段），**复用同一份存储** |

v1 用户分享接口 `GET/POST /api/experts/published*`、`POST /api/agents/{id}/publish-expert` 及云端市场 `/api/experts/hub*` **未改动**；v2 的分享模板接口与 v1 共用 `published_experts`，管理员用 v2 发布可写入档案字段，普通用户仍走 v1。

---

## 3. 花名册与内置模板

### 3.1 GET `/api/v2/agents`

返回当前用户可用的 agent 列表，每条为 v1 `AgentSummary` + 6 个档案字段（含 `market_expert_id`）。

| Query | 类型 | 默认 | 说明 |
|---|---|---|---|
| `role_type` | `expert` \| `assistant` | 不限 | 在 v2 层按档案字段过滤（如 `?role_type=assistant` 取助手列表） |
| `scope` | `mine` \| `all` | `mine` | `mine` = 自有 + 他人明确共享；`all` = 全部 agent，需 `users` 权限（管理员） |

```json
[
  {
    "agent_id": "mob-role-strategy",
    "name": "战略专家",
    "description": "……",
    "state": "idle",
    "is_shared": true,
    "icon_url": "/api/agents/mob-role-strategy/avatar",
    "color": "#785438",
    "role_type": "expert",
    "scene": "finance",
    "person": "沈教授",
    "title": "首席战略顾问",
    "tags": ["战略", "财务"],
    "market_expert_id": null
  }
]
```

### 3.2 GET `/api/v2/agents/{agent_id}`

返回 v1 `GET /api/agents/{agent_id}` 的完整详情 + 档案字段；权限判定与 v1 一致。

### 3.3 PATCH `/api/v2/agents/{agent_id}`

局部更新。请求体继承 v1 `AgentPatchBody` 并追加 `role_type` / `scene` / `person` / `title` / `tags`（同 §1.1，`tags: []` 或 `""` 可清空）。URL 传 `""` 的 `scene` 会被规范化为 `null`。

```bash
curl -X PATCH http://127.0.0.1:8088/api/v2/agents/mob-role-strategy \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"role_type":"assistant","scene":"pr","person":"林晓","tags":["公关","快讯"]}'
```

响应：`200`，v1 patch 响应 + 更新后的档案字段。错误：`403 FORBIDDEN`、`404 AGENT_NOT_FOUND`。

### 3.4 POST `/api/v2/agents/from-expert/{expert_id}`

从内置专家模板创建独立实例，成功 `201`。请求体继承 v1 `FromExpertBody` + 档案字段，但 **`name` 必填且不可为空白**（v1 允许省略并复用已有同名实例，v2 永不复用）。

```bash
curl -X POST http://127.0.0.1:8088/api/v2/agents/from-expert/default \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name":"舆情监测助手","role_type":"assistant","scene":"ai","person":"林晓","tags":["舆情","快讯"]}'
```

响应：v1 创建结果 + 档案字段。错误：`422`（`name` 缺失/空白）、`404`（模板不存在）、`409 AGENT_NAME_TAKEN`。

---

## 4. 精选专家市场（管理员运营）

> 面向移动端「专家市场」Tab 的**精选**数据源：管理员在管理端创建/上架，所有登录用户可浏览与一键安装。与 §5 的分享模板（v1 `published_experts`）及官方云端市场（hub）彼此隔离。

> **管理端 UI 结构**：专家页面只有「我的专家 / 我的团队 / 专家市场」三个顶层 Tab；「专家市场」Tab 内部沿用原页面的**子 Tab 切换**——「专家市场」（本节 §4，走 `/api/v2/market/experts`）与「用户分享」（§5，走 `/api/v2/experts/published`）。两个子 Tab 各有独立的搜索框、场景筛选与卡片网格；市场分类（`scene`）在两个子 Tab 中共用同一套取值。
>
> **市场分类取值**（管理端下拉与移动端筛选共用）：`finance` 战略财务、`pr` 品牌公关、`sales` 销售增长、`legal` 法律援助、`ai` 智能助手。`legal` 为新增分类，承载法律专家（常驻角色「法律专家」）与市场条目「董事会秘书」。

### 4.1 GET `/api/v2/market/experts`

返回市场列表（`MarketExpert[]`）。

| Query | 类型 | 默认 | 说明 |
|---|---|---|---|
| `scene` | string | 不限 | 精确匹配 `scene`（`?scene=finance`） |
| `q` | string | 不限 | 关键词，在 `name` / `description` / `person` / `title` / `slug` / `tags` 中做小写包含匹配 |
| `sort` | `default` \| `latest` \| `hot` | `default` | `default`: `sort_weight DESC, install_count DESC, created_at DESC, id DESC`；`latest`: `created_at DESC, id DESC`；`hot`: `install_count DESC, last_installed_at DESC, created_at DESC, id DESC` |

```bash
curl "http://127.0.0.1:8088/api/v2/market/experts?scene=finance&sort=hot&q=预算" \
  -H "Authorization: Bearer $TOKEN"
```

### 4.2 GET `/api/v2/market/experts/{market_expert_id}`

返回 `MarketExpert` + `files: string[]`（快照文件清单，含 `manifest.json` 与根提示词）+ `file_contents: Record<string, string>`（可编辑提示词文件内容）。不存在返回 `404 MARKET_EXPERT_NOT_FOUND`。

### 4.3 GET `/api/v2/market/experts/{market_expert_id}/avatar`

返回头像二进制，带 `ETag` 与 `Cache-Control: private, no-cache`。请求头 `If-None-Match` 命中（含 `*` 或 `W/` 前缀）返回 `304` 空响应；未上传头像或专家不存在返回 `404`。

### 4.4 POST `/api/v2/market/experts`（admin）

创建市场专家，成功 `201`。两种模式：

1. **空白创建**：不传 `source_agent_id`，用请求体提供的字段与 `files` 写入快照。
2. **从已有 agent 上架**：传 `source_agent_id`（必须是管理员自己的 agent，否则 `403 FORBIDDEN`），快照该 agent 工作区（保留技能、头像等）；未显式提供的档案/描述/欢迎语/快捷提示从源 agent/其 manifest 继承。安装时源工作区的技能也会随快照一并继承。

| Body 字段 | 类型 | 说明 |
|---|---|---|
| `name` | `string` | **必填**，非空白，≤128 字符 |
| `slug` | `string \| null` | 唯一 slug；冲突返回 `409 MARKET_EXPERT_SLUG_TAKEN`；省略自动生成 |
| `description` | `string` | 默认 `""` |
| `role_type` / `scene` / `person` / `title` / `tags` | 同 §1.1 | 市场卡片档案，安装时继承 |
| `icon_name` / `color` | `string \| null` | 图标名与主题色 |
| `welcome_message` | `LocalizedTextResponse \| null` | 双语欢迎语 |
| `quick_prompts` | `QuickPromptResponse[] \| null` | 快捷提示卡 |
| `task_examples` | `{zh: string[], en: string[]} \| null` | 任务示例（预留，可省略） |
| `files` | `[{path, content}] \| null` | 根提示词文件；`path` 必须在白名单内 |
| `source_agent_id` | `string \| null` | 从本人已有 agent 上架；空字符串视为省略 |
| `sort_weight` | `int` | 默认 `0`，越大越靠前 |

```bash
curl -X POST http://127.0.0.1:8088/api/v2/market/experts \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "预算专家",
    "description": "预算编制与滚动预测",
    "role_type": "expert",
    "scene": "finance",
    "person": "林远",
    "title": "预算顾问",
    "tags": ["预算", "分析"],
    "sort_weight": 10,
    "files": [{"path": "SOUL.md", "content": "# 预算专家\n……"}]
  }'
```

错误：`403 FORBIDDEN`（非 admin / 上架他人 agent）、`404 AGENT_NOT_FOUND`（源 agent 不存在）、`409 MARKET_EXPERT_SLUG_TAKEN`、`400 MARKET_EXPERT_BAD_REQUEST`（非法文件路径/超限等）、`422`（校验失败，如空白 `name`）。

### 4.5 PATCH `/api/v2/market/experts/{market_expert_id}`（admin）

局部更新，字段同 §4.4（除 `source_agent_id`），成功 `200` 返回 `MarketExpert`。语义：

- 字段省略 = 保持原值。
- `welcome_message: null` → 清空欢迎语；`quick_prompts: null` → 清空快捷提示；`task_examples: null` → 清空任务示例。
- `files`：省略 = 保留现有快照文件并重写 manifest；传数组 = 用该数组**替换**全部根提示词文件（`[]` 表示清空根提示词，仅保留 manifest）。
- `sort_weight` 可直接调整排序优先级；`slug` 支持改绑，冲突返回 `409 MARKET_EXPERT_SLUG_TAKEN`。
- 不存在返回 `404 MARKET_EXPERT_NOT_FOUND`；非 admin `403`。

### 4.6 POST `/api/v2/market/experts/{market_expert_id}/avatar`（admin）

`multipart/form-data`，字段名 `file`。校验 PNG/JPEG/WebP/GIF 且 ≤5MB，成功 `200` 返回更新后的 `MarketExpert`（`icon_url` 指向头像接口）。失败 `400 MARKET_EXPERT_BAD_REQUEST` / `404 MARKET_EXPERT_NOT_FOUND`。

```bash
curl -X POST http://127.0.0.1:8088/api/v2/market/experts/mkt-01MAMAYHYN694J1AA3A2J44H1S/avatar \
  -H "Authorization: Bearer $TOKEN" \
  -F "file=@avatar.jpg"
```

### 4.7 DELETE `/api/v2/market/experts/{market_expert_id}`（admin）

下架并**物理删除**市场专家记录及其快照文件，成功 `200`：

```json
{ "deleted": true, "id": "mkt-01MAMAYHYN694J1AA3A2J44H1S" }
```

已安装的 agent 实例不受影响（其 `market_expert_id` 仍保留，但后续详情/安装请求返回 `404 MARKET_EXPERT_NOT_FOUND`；旧数据不自动清理）。

### 4.8 POST `/api/v2/market/experts/{market_expert_id}/install` — 一键安装

从市场专家创建属于当前用户的私有 agent 实例，成功 `201`。请求体继承 v1 `InstallPublishedExpertBody`，追加档案字段并放宽 `name`：

| Body 字段 | 类型 | 说明 |
|---|---|---|
| `name` | `string \| null` | **可选**。省略时取市场专家名称；当前用户已有同名 agent 时自动追加 `" 2"`、`" 3"` … `" 99"` |
| `role_type` / `scene` / `person` / `title` / `tags` | 同 §1.1 | 显式传入时覆盖快照 manifest，未传则继承 manifest 原值 |
| 其余字段 | 同 v1 | `description`、`providers`、`default_model`、`backend`、`workspace_dir`、`skill_package_ids`、`knowledge_base_ids`、`mcp_servers`、`color`、`agent_id`、`welcome_message`、`conversation_mode`、`file_overrides`、`hub_skills`、`copy_skills`、`quick_prompts`、`visibility`、`group_ids` 等 |

```bash
curl -X POST http://127.0.0.1:8088/api/v2/market/experts/mkt-01MAMAYHYN694J1AA3A2J44H1S/install \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{}'
```

响应示例（节选）：

```json
{
  "id": "agent-row-id",
  "agent_id": "mob-inst-xxxx",
  "user_id": 2,
  "name": "预算专家",
  "description": "预算编制与滚动预测",
  "default_model": null,
  "state": "unknown",
  "market_expert_id": "mkt-01MAMAYHYN694J1AA3A2J44H1S",
  "bootstrap_pending": false,
  "hub_skill_errors": [],
  "copy_skill_errors": [],
  "role_type": "expert",
  "scene": "finance",
  "person": "林远",
  "title": "预算顾问",
  "tags": ["预算", "分析"]
}
```

- 每次调用都会创建新实例，不复用已有 agent；`market_expert_id` 用于移动端标记「已安装」。
- **即用型人格**：安装时工作区会预写 `.octop/.bootstrapped` 并预置空的 `BOOTSTRAP.md`，因此首轮对话即加载快照里的 `SOUL.md` / `AGENTS.md`（以及 `USER.md` / `MEMORY.md`），不会进入通用「刚被激活」新手引导；`bootstrap_pending` 恒为 `false`。
- **计数**：安装成功后 `install_count += 1`、`last_installed_at = 当前时间`，**不修改 `updated_at`**（仅影响 `hot`/`default` 排序）。
- 错误：`404 MARKET_EXPERT_NOT_FOUND`、`409 AGENT_NAME_TAKEN`（显式传入重名时）、`409 AGENT_BUSY`（HA 写租约冲突，可重试）、`422`。

---

## 5. 分享模板市场（管理员分享 / 玩家招募）

> 与 §4 并存的第二条路径。存储复用 v1 的 `published_experts` 表与快照（`control_files` 命名空间 `published_expert`），因此**历史分享数据依然可见可装**；v2 在 v1 响应之上叠加移动端档案字段，并提供管理员专用的发布 / 刷新入口。

### 5.1 GET `/api/v2/experts/published`

返回分享模板列表，每条为 v1 `PublishedExpert` + 5 个档案字段 + `welcome_message` / `quick_prompts`（从快照 manifest 读取）。

| Query | 类型 | 默认 | 说明 |
|---|---|---|---|
| `scene` | string | 不限 | 精确匹配档案里的 `scene`（`?scene=finance`） |

档案字段来自快照 manifest，由**管理员用 v2 发布时写入**；若模板是普通用户通过 v1 发布的，档案字段为空（`scene` / `person` / `title` 为 `null`，`tags` 为 `[]`，`role_type` 读时默认 `"expert"`）。

### 5.2 GET `/api/v2/experts/published/{expert_id}`

返回 v1 详情（`files` / `file_contents` / 欢迎语 / 快捷提示）+ 档案字段。不存在返回 `404`。

### 5.3 POST `/api/v2/agents/{agent_id}/publish-expert`（admin）

管理员把自己的 agent 发布为市场模板，成功 `201`。请求体继承 v1 `PublishExpertBody` 并追加 5 个档案字段：

| Body 字段 | 类型 | 说明 |
|---|---|---|
| `name` | `string` | **必填**，模板名 |
| `description` / `slug` | `string` | 描述与唯一 slug（冲突返回 `409`） |
| `welcome_message` | `LocalizedTextResponse \| null` | 双语欢迎语 |
| `quick_prompts` | `QuickPromptResponse[] \| null` | 快捷提示卡 |
| `role_type` / `scene` / `person` / `title` / `tags` | 同 §1.1 | 写入快照 manifest，移动端按 `scene` 分组时生效 |

- 仅 admin 可调用（普通用户调用返回 `403 FORBIDDEN`）；admin 绕过 owner 校验，因此可为任意 agent 发布模板。
- 同一 agent 重复发布返回 `409 PUBLISHED_EXPERT_ALREADY_EXISTS`。
- 快照携带源 agent 工作区的技能、提示词与头像。

### 5.4 POST `/api/v2/experts/published/{expert_id}/refresh`（admin）

从源 agent 工作区重新快照模板，成功 `200` 返回更新后的模板。

| Body 字段 | 类型 | 说明 |
|---|---|---|
| `name` / `description` | `string \| null` | 省略则保持原值 |
| `welcome_message` / `quick_prompts` | 同 §5.3 | 省略则保持原值 |
| `role_type` / `scene` / `person` / `title` / `tags` | 同 §1.1 | 省略则保持原值（v1 刷新也不会擦除已写入的档案） |

- 管理员可刷新任意模板；源 agent 已删除返回 `404 NOT_FOUND`。
- 非 admin 调用返回 `403 FORBIDDEN`。

### 5.5 POST `/api/v2/experts/published/{expert_id}/install` — 一键招募

从分享模板创建属于当前用户的私有 agent 实例，成功 `201`。请求体继承 v1 `FromExpertBody`，追加档案字段并放宽 `name`：

| Body 字段 | 类型 | 说明 |
|---|---|---|
| `name` | `string \| null` | **可选**。省略时取模板名；当前用户已有同名 agent 时自动追加 `" 2"`、`" 3"` … `" 99"` |
| `role_type` / `scene` / `person` / `title` / `tags` | 同 §1.1 | 显式传入时覆盖，未传则继承快照 manifest |
| 其余字段 | 同 v1 | `description`、`providers`、`default_model`、`backend`、`workspace_dir`、`skill_package_ids`、`knowledge_base_ids`、`mcp_servers`、`color`、`agent_id`、`welcome_message`、`conversation_mode`、`file_overrides`、`hub_skills`、`copy_skills`、`quick_prompts`、`visibility`、`group_ids` 等 |

```bash
curl -X POST http://127.0.0.1:8088/api/v2/experts/published/pub-01MAMAYHYN694J1AA3A2J44H1S/install \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{}'
```

- 每次调用都创建新实例，不复用已有 agent；实例记录 `published_expert_id`，移动端据此显示「已招募」。
- 档案字段随实例继承（`inherit_manifest_profile`），与 §4 精选市场安装行为一致。
- 错误：`404`（模板不存在）、`409 AGENT_NAME_TAKEN`（显式传入重名时）、`409 AGENT_BUSY`（HA 写租约冲突，可退避重试）、`422`。

---

## 6. 错误码与并发注意事项

| HTTP | `error.code` | 触发场景 |
|---|---|---|
| 400 | `MARKET_EXPERT_BAD_REQUEST` | 市场专家头像格式/大小非法、非法提示词文件路径、文件数/大小超限 |
| 401 | `AUTH_FAILED` | 未登录 / token 失效 |
| 403 | `FORBIDDEN` | 非 admin 调用市场创建/更新/头像/删除；上架非本人 agent；非 owner/admin 修改 agent |
| 404 | `AGENT_NOT_FOUND` | agent / 上架源 agent 不存在 |
| 404 | `MARKET_EXPERT_NOT_FOUND` | 市场专家不存在（含已下架） |
| 404 | `NOT_FOUND` | 头像未上传等通用资源缺失 |
| 409 | `MARKET_EXPERT_SLUG_TAKEN` | 市场专家 slug 重复 |
| 409 | `AGENT_NAME_TAKEN` | 创建/安装时名称冲突且无法自动消歧 |
| 409 | `AGENT_BUSY` | HA 模式（`OCTOP_HA=1`）下工作区写租约被占用；客户端应指数退避重试（0.5s 起，上限 2s，建议总超时 ≥ 90s） |
| 422 | 参数校验 | 请求体字段不合法，如 `name` 空白、头像文件字段缺失 |

- **两条市场路径并存**：§4 精选市场（`market_experts`）与 §5 分享模板（`published_experts`）互不影响；同一 agent 可以既是精选市场条目又是分享模板，安装实例通过 `market_expert_id` / `published_expert_id` 区分来源。
- **v1/v2 混用安全**：v2 档案字段存于独立列或快照 manifest，与 v1 `config_json` 解耦；v1 的 `PATCH /api/agents/{id}`、用户分享发布/安装不会擦除档案列，也不会进入 `market_experts`；v2 的分享刷新不会擦除管理员先前写入的档案字段。
- **端到端调用范式**：`scripts/ci/seed_mobile_prototype.py`（登录 → `GET/POST/PATCH /api/v2/market/experts` 幂等上架 **全部 14 个** 原型条目：9 个常驻角色 slug `mob-role-<id>`（4 专家 + 5 助手）+ 5 个市场条目 slug `mob-market-<id>`，并通过 `POST .../{id}/avatar` 上传头像 → 对 9 个常驻角色调用同一个 `POST .../{id}/install`（显式 `agent_id=mob-role-<id>`、`visibility=all`）生成共享花名册实例 → 可选 `--recruit-market` 招募 5 个市场条目 → 验证市场详情/场景过滤/文件内容/计数、已安装实例的档案/`market_expert_id`/头像字节；不再使用 `from-expert/default`、PATCH agent 或 v1 `POST /api/agents/{id}/avatar`；支持 `--reset` 先 DELETE 重建）。
