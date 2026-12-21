# MiniApp DataStore 能力增强设计

> 状态：已实现（2026-12-21，schema v63；PR-A/B/C/D 全部落地）  
> 日期：2026-12-21  
> 基线：分支 `feature/shared-workspace-ontology`，schema **v63**（实现前基线 v62，新增 `063`）  
> 相关：[MiniApp 功能与架构现状](./miniapp-overview.md) · [MiniApp 产品定位与路线图](./miniapp-product-plan.md) · [MiniApp 实施落地计划](./miniapp-implementation-plan.md)  
> 落地计划：[MiniApp DataStore 能力增强实施落地计划](./miniapp-datastore-enhancement-implementation-plan.md)  
> 术语：统一使用 **MiniApp**；代码标识（`light_app_*`、`app_*`）保持原样。

---

## 0. 结论摘要

MiniApp 的定位不变：**零后端轻应用运行时 + 受控轻数据层**，不是权威业务数据库，不是 BI，不提供任意服务端 JS/SQL（`docs/miniapp-product-plan.md:32-44`、`docs/miniapp-use-cases-and-security.md:66-70`）。本轮 DataStore 增强只补“轻应用真实会踩到”的能力，不把 MiniApp 改造成通用数据库：

| 优先级 | 能力 | 目标 | 是否引入迁移 |
|---|---|---|---|
| **P0** | `decimal` 列类型 | 金额/小数/超过 `2^53` 的数值不再经 float 丢精度 | 否（复用 `schema_json` / `values_json`） |
| **P0** | 受控查询 DSL v1 + 聚合下推 | 从“等值过滤 + 单列排序 + Python 聚合”升级为有界类型感知查询 | 否 |
| **P1** | 原子批量写入 `batch` | 同一应用内多行/多表写要么全成功、要么全失败 | 是（批写幂等账本一张表） |
| **P1** | DDL 收口 | `alter_schema` 原子性与跨 worker 安全、`drop_table`、列默认值 | 否 |
| **P2** | promote 导出、物化索引列、唯一键/upsert | 规模增长后的退出路径与性能优化 | 视需要 |

四条明确不做：

1. **不暴露原始 SQL**，页面/Agent 都只能使用声明式 DSL。
2. **不提供交互式 `BEGIN/COMMIT` 事务**，只提供一次性原子 `batch`。
3. **不做跨应用/跨服务事务**；跨系统一致性仍由外部 extension 服务或原生表 + 后端承担（`docs/miniapp-overview.md:466`）。
4. **不把每 App SQLite 变成默认存储**；共享控制面 DB（SQLite/PostgreSQL）继续作为唯一默认实现（`docs/miniapp-implementation-plan.md:29-39, 436`）。

---

## 1. 背景与现状核实

上一轮对比调研（WorkBuddy 资料库轻应用数据层）得到四个短板：SQL、事务、精确数值、DDL。当前 Octop MiniApp 数据层的核实结果如下：

| 能力 | 当前实现（代码锚点） | 结论 |
|---|---|---|
| **查询** | 页面桥只有 `rows` / `aggregate` 等受控方法（`dashboard/src/components/MiniAppFrame/bridge.ts:119-156`）；`query_rows_detailed` 的 filter 是**小写文本等值**，sort 单列，单页 ≤ 500 行（`src/octop/infra/apps/service.py:3919-4065`）；SQL 下推只到等值过滤/单列排序（`src/octop/infra/db/repos/apps.py:705-756`）；聚合单分组 + 单指标、Python 全表计算（`src/octop/infra/apps/service.py:6167-6236`、`aggregate.py:32-101`） | 无 SQL；查询表达力和性能都不足 |
| **精确数值** | 列类型只有 `string/text/integer/number/boolean/date/datetime/enum/reference/entity_ref`（`models.py:49-62`）；`number` 用 `float(text)` 解析并 `repr(float)` 存储（`models.py:457-470`）；聚合/数值排序用 float / `CAST AS REAL`（`charts.py:43-89`、`repos/apps.py:731-736`） | 无 decimal/currency；实测 `12345678901234567890` 写成 `1.2345678901234567e+19`，`0.1+0.2` 聚合为 `0.30000000000000004` |
| **事务** | 单行 append/update/delete 各在一个 DB 事务内（`repos/apps.py:519-614, 854-923, 925-980`）；平台内部批量 `append_data_rows` / `replace_data_rows` 单事务（`:616-672, 982-1068`）；但页面 `updateMany` 是逐行独立请求，注释明确 “batch never turns into one big transaction”（`dashboard/src/components/MiniAppFrame/index.tsx:241-265`） | 无页面级多行/跨表原子写 |
| **DDL** | 页面桥无 schema 修改；Dashboard `PATCH /apps/{id}/schema` 支持 rename/drop/retype（`api/routers/apps.py:4668-4706`）；Agent 工具 `app_add_table` / `app_update_schema` / `app_alter_schema`，后者强制 HITL（`tools.py:1410-1493, 1658-1707`、`tool_policy.py:138-153`）；无删表 API、无列默认值；`alter_schema` 先 `set_table_schema` 再 `rewrite_data_rows`，是**两个 repo 事务**（`service.py:10844-10850`），且 `_lock_for` 只是进程内 `asyncio.Lock`（`service.py:261-271`） | 有受限列级演进，但缺删表/默认值，且有并发原子性缺口 |
| **AI/扩展** | 页面 `generate` 是无状态单次生成（`generation.py:1-7, 70-120`）；页面 `runTask` 只接受固定类型任务（`task_types.py:48-113`）；Dashboard 只读助手不在页面桥；`provider=extension` 可调用外部 HTTP 服务，但需管理员声明、无跨服务事务（`miniapp-overview.md:438-466`） | AI/扩展不能补运行时 SQL/事务/精确计算/通用 DDL |

相关产品边界（不变）：

- MiniApp 不做 BI、跨表 join、钻取、任意服务端 JS（`docs/miniapp-product-plan.md:32-44`）。
- 高并发、强事务、任意后端 API 由独立后端/外部服务承担（`docs/miniapp-use-cases-and-security.md:66-70`）。
- 需要跨表/跨服务强事务时推广到 external 服务（`docs/miniapp-implementation-plan.md:159-186`）；但自动 `builtin→external` promote 仍未做（`docs/miniapp-overview.md:281`）。

---

## 2. 目标与非目标

### 2.1 目标

1. **精确数值**：新增 `decimal` 列类型，写入、读取、CSV 往返、过滤/排序/聚合都保持十进制精确；不破坏现有 `number`/`integer` 行为。
2. **受控查询**：提供有界、类型感知的查询 DSL（比较/包含/空值/IN/有界 AND·OR、多列排序、可选字段投影）；页面 SDK、HTTP API、Agent 读工具共用同一语义；旧接口/旧 HTML 完全兼容。
3. **原子批写**：提供同一应用内 ≤ 100 操作 / ≤ 1 MB 的声明式原子批写，支持跨表、CAS、幂等键、全回滚；不支持交互式事务。
4. **DDL 收口**：让 schema 变更跨 worker 原子化；补删表（带保护）与列默认值；仍不做原始 SQL DDL/索引/约束/视图。
5. **一致性**：SQLite 与 PostgreSQL 行为一致；权限、PII 脱敏、`row_scope`、表规则状态机、reference 校验、行历史、entity hook、审计、备份恢复全部沿用现有实现。

### 2.2 非目标（明确不做）

| 非目标 | 原因 |
|---|---|
| 页面/Agent 原始 SQL 入口 | 破坏沙箱、能力位、PII/行级权限、SQLite/PG 双栈语义；确有需要走外部 extension/原生表 |
| 交互式事务会话（长事务 `BEGIN/COMMIT`） | 异步多 worker 下长锁代价高，SQLite 写串行；只做一次性 `batch` |
| 跨应用或跨 extension 服务事务/补偿 | 与 `docs/miniapp-overview.md:466` 一致；一致性放外部业务层 |
| 每 App SQLite 默认架构 | 与共享 DB 定位、多实例、PostgreSQL、备份体系冲突 |
| BI 能力（join、窗口函数、钻取、透视） | 保持“投影层”定位；重分析走原生表 + 后端 |
| 通用 DDL（索引/约束/视图/触发器/任意迁移） | 轻应用不需要；规模化走物化投影列或 external |
| `currency` 独立列类型 | 货币只是展示格式；由 `decimal` + 前端/导出格式解决 |
| AI 生成 SQL 或执行精确算术 | AI 只能生成 DSL 参数/调用工具；LLM 算术不可靠 |
| 公开只读链接的 DSL/batch | 公开链接保持只读 GET 契约，不新增写与复杂查询面 |

---

## 3. 总体设计

### 3.1 数据流与分层

```text
页面 SDK / 页面桥          Agent app_* 工具 / 助手 / AI 任务          Dashboard 数据面板
        │                                  │                                  │
        └──────────────────┬───────────────┴──────────────────────────────────┘
                           ▼
                     api/routers/apps.py
        （ACL / 权限、HTTP 校验、能力位由页面桥承载、OpenAPI 契约）
                           ▼
                     infra/apps/service.py
        （schema 校验、PII、row_scope、表规则、reference、历史、entity hook）
                           ▼
                  infra/db/repos/apps.py
        （单表/多表查询与事务、批量账本、SQLite/PG 方言差异）
                           ▼
            SQLite / PostgreSQL（共享控制面 DB）
        light_app_tables.schema_json · light_app_rows.values_json · 批写账本
```

### 3.2 设计原则

1. **声明式、有界**：所有新入口只接受结构化 DSL/操作列表，不接受原始 SQL/表达式/服务端 JS；条件数、深度、操作数、字节数都有硬上限。
2. **单一服务入口**：页面、Agent、助手、AI 任务走同一套 `AppService` / repo 语义，不在 router 或工具里复制业务规则（AGENTS.md §5）。
3. **向后兼容**：旧查询参数、旧 SDK 方法、旧 HTML、旧公开链接、`LEGACY_CAPABILITIES` 行为不变；新字段/新端点/新列类型全部是加法。
4. **语义正确性优先于下推**：只有能保证 SQLite/PG 一致语义的谓词才下推 SQL；精确数值/带时区时间等先走 Python 精确求值，2 万行上限内够用，基准不达标再用 P2 物化列优化。
5. **沿用现有治理**：ACL、PII 脱敏、`row_scope`、state machine、reference 校验、`light_app_row_history`、entity hook、审计、备份恢复不能绕开。

---

## 4. `decimal` 精确数值类型

### 4.1 列定义

在 schema 中新增类型 `decimal`，可选 `scale`（小数位数，整数，`0 ≤ scale ≤ 18`）：

```json
{
  "name": "amount",
  "label": "金额",
  "type": "decimal",
  "scale": 2,
  "required": true
}
```

约束：

- `scale` 只允许出现在 `decimal` 列；非 `decimal` 列携带 `scale` 报 `APP_SCHEMA_INVALID`。
- `scale` 省略表示不限制小数位（仅受单元格长度/规范化限制）。
- `default`（见 §7.3）对 `decimal` 执行同样的规范化与 scale 校验。

### 4.2 规范化与存储

- 用 Python `decimal.Decimal` 解析；拒绝 `NaN` / `sNaN` / `Infinity` / `-Infinity` 与非法字符串。
- JSON 请求中的 `decimal` 值推荐使用字符串；数值型输入按 `str(raw)` 解析。`float` 无法表达超过 `2^53` 的整数或长小数，调用方必须用字符串传精确值（工具描述与 API 文档写明）。
- 规范化函数（例如 `normalize_decimal(text, scale=None) -> str`）：
  - 接受普通十进制与科学计数法，统一展开为普通十进制字符串（如 `1e-3` → `0.001`）；
  - 去掉无意义的前导零与小数末尾零（`1.50` → `1.5`），`-0` → `0`；
  - 声明 `scale` 时，若有效小数位超过 `scale` 直接拒绝（**不做静默四舍五入**）；
  - **格式化前必须先用 `Decimal.as_tuple()` 检查调整指数与有效数字位数**，拒绝调整指数过大或展开后超过 `MAX_CELL_LEN`（10,000）的值（例如 `1e999999` 输入很短，必须在格式化前拒绝，避免先构造超长字符串造成内存/耗时 DoS）；
  - 规范化与解析逻辑不得依赖当前 `Decimal` 上下文精度（只做字符串/as_tuple 处理或显式 `localcontext`），避免默认 28 位精度造成舍入。
- 存储：仍写入 `values_json` 的字符串值，**不新增 DB 列/迁移**；CSV 导入导出保持规范字符串。
- 已有 `number` / `integer` 行为不变（`number` 仍是 float 语义）。

### 4.3 聚合与图表输出

`AggregateGroup` 目前 `value` 是 `float`（`api/routers/apps.py:949-952`）。新增字段保持向后兼容：

```json
{
  "key": "2026-12",
  "value": 1234.56,
  "value_exact": "1234.56",
  "count": 3
}
```

- `decimal` / `integer` 指标：`value_exact` 为权威精确字符串；`value` 保留浮点近似供现有图表渲染。
- **`value` 溢出处理**：若精确值无法转为有限 `float`（例如超大 `decimal`/`integer`），`value` 返回 `null`（字段类型改为 `float | None`），避免 JSON 出现 `Infinity` 或序列化失败；`value_exact` 仍为权威值。旧图表/消费者需要判空。
- `decimal` 指标：
  - `sum` / `min` / `max`：精确计算，`value_exact` 为规范十进制字符串；
  - `avg`：用足够精度计算后，输出小数位 = `max(scale, 6)`（未声明 `scale` 时为 6），`ROUND_HALF_UP`；规则写入 API 描述与 i18n/文档；
  - 使用 `decimal.localcontext()`，精度按**当前分组输入的最大有效位数 + 最大 `scale` + 行数量级 + 缓冲**动态计算（例如 `max_digits + scale + len(str(count)) + 4`，且至少 50），**不得依赖默认 28 位精度或固定 50 位**，否则大数相加会被静默舍入。
- `integer` 指标：`sum` / `min` / `max` 精确整数，`value_exact` 为十进制字符串；`avg` 按 decimal 规则。
- `number` 指标：保持现有 `value` float 行为，`value_exact` 为 `null`。
- **空分组/异常存量值**：无有效数值的分组保持现有 `value = 0.0` 兼容行为，`value_exact` 定义为：`sum` 为 `"0"`，`avg`/`min`/`max` 为 `null`；无法解析为 `Decimal` 的存量异常值按现有 `number` 聚合的处理方式跳过（不抛 500），并记录测试。
- 分组排序：有 `value_exact` 时按精确值排序（仍以 `key` 作为稳定次序），不能先转 float 再排序（超大值会并列/溢出）。
- `charts.py`：`NUMERIC_TYPES` 加入 `decimal`；图表聚合使用精确值计算后再转为展示数值；前端表格/汇总优先显示 `value_exact`（`value` 为 `null` 时不得崩溃）。

### 4.4 查询、排序与转换

- 新 DSL 对 `decimal` 做类型感知比较（`Decimal` 精确比较），不接受 `contains`。
- 排序：`decimal` 按 `Decimal` 精确排序；旧 GET `/rows?sort=` 对 `decimal` 列也走精确排序。SQLite 现有 `CAST REPLACE ... AS REAL`（`repos/apps.py:735`）不能用于 `decimal`，旧接口排序需要 Python 精确回退（受单表 ≤ 2 万行约束），不计入“SQL 下推 ≤ 50ms”基准目标。
- `alter_schema` 改类型到 `decimal` 时逐行按数值语义校验并支持 `scale`；从 `decimal` 改到其他类型时移除/拒绝 `scale` 并重新校验 `default`（不能静默丢弃）。`alter_schema` 构造列 payload 时须保留未修改列的 `scale` / `default`；从 `decimal` 改回 `number` 会丢精度，按 `alter_schema` 现有“任一行不满足则整体拒绝”的规则处理，并在描述中提示精度风险。
- 类型触点需同步：`charts.NUMERIC_TYPES`、`viewgen.py` 的 numeric 列选择与生成页面 JS 的数值判断/输入控件、`_QUICK_COLUMN_TYPES`（快速导入白名单）、Dashboard 创建/编辑 schema 的列类型选项与表单控件（`CreateMiniAppModal.tsx` 等）、`_COLUMNS_HELP` / `app_alter_schema` 工具描述、默认生成视图对 `value_exact` 的展示。
- CSV 导入导出、备份/恢复：保留 `scale` 元数据与规范字符串值（备份归档按原 schema JSON 往返）。

### 4.5 错误语义

非法值/超 `scale` 使用现有 `APP_ROW_INVALID`（带列名与原因）；非 `decimal` 列携带 `scale` 用 `APP_SCHEMA_INVALID`。错误文本遵循现有 `errors.*` i18n 机制。

---

## 5. 受控查询 DSL v1 与聚合下推

### 5.1 DSL 形态

旧 GET 查询继续保留（`filter=column=value` 等值、`sort=column` 单列）。新增结构化查询体：

```json
{
  "table": "orders",
  "filter": {
    "op": "and",
    "conditions": [
      { "column": "status", "op": "eq", "value": "open" },
      {
        "op": "or",
        "conditions": [
          { "column": "amount", "op": "gte", "value": "100.00" },
          { "column": "paid", "op": "eq", "value": true }
        ]
      },
      { "column": "deleted_at", "op": "is_empty" }
    ]
  },
  "sort": [
    { "column": "created_at", "direction": "desc" },
    { "column": "row_id", "direction": "asc" }
  ],
  "fields": ["status", "amount", "created_at"],
  "limit": 200,
  "offset": 0,
  "expand_refs": false
}
```

约束：

- 过滤树：叶节点 `{column, op, value?}`；组节点 `{op: "and"|"or", conditions: [...]}`。根节点为第 0 层，每嵌套一个组节点层数 +1，最大深度 2；每个组 `conditions` 必须非空（1..8 项），全树叶条件总数 ≤ 8；未知字段一律拒绝。
- 操作符：`eq`, `ne`, `gt`, `gte`, `lt`, `lte`, `in`, `contains`, `is_empty`, `not_empty`。
- `in` 值数组 1..50 项；`contains` 仅限文本类列；`is_empty` / `not_empty` 不带 `value`（携带 `value` 报错）。
- 排序最多 3 列，`direction` 为 `asc|desc`；不允许表达式，`row_id` 仅作为内部稳定 tie-breaker，不作为可查询列。
- `fields` 可选，非空且最多 50 个 schema 列名，不允许重复/未知/元数据列；只影响返回行字段，仍返回 `row_meta`（row_id/version/source/pii_masked）。`columns` 按 schema 定义顺序只包含投影列；`refs` 只解析投影列中的 reference；未投影列不得出现在 `rows`/`columns`/`refs` 中，投影中的 PII 列照常按策略脱敏。省略表示全部可见列。
- `limit` 仍为 1..500；`offset ≥ 0`。
- 不支持正则、函数、跨表 join、子查询、原始 SQL 片段。

### 5.2 类型语义

| 类型 | 允许操作符 | 比较语义 |
|---|---|---|
| `string` / `text` / `enum` / `reference` / `entity_ref` | `eq/ne/in/contains/is_empty/not_empty` | 文本比较先 trim 首尾空白，默认**大小写不敏感**（Unicode `casefold` 语义，与旧 filter 的 strip+小写行为对齐）；`contains` 为子串匹配。仅当参与比较的值/模式可证明为 ASCII 时才允许 SQL 下推（`LOWER` + 转义 `%`/`_` 的 `LIKE ... ESCAPE`）；非 ASCII 走 Python 精确求值，保证 SQLite/PG 一致 |
| `integer` / `number` / `decimal` | `eq/ne/gt/gte/lt/lte/in/is_empty/not_empty` | 数值比较；`integer`/`decimal` 用精确整数/`Decimal`；`number` 按浮点语义。新 DSL 中 `number` 的 `"1"` 与 `"1.0"` 数值相等（不同于旧 GET 的文本等值），文档写明 |
| `boolean` | `eq/ne/is_empty/not_empty` | `true/false` 归一化后比较 |
| `date` | `eq/ne/gt/gte/lt/lte/in/is_empty/not_empty` | ISO `YYYY-MM-DD` 日历比较 |
| `datetime` | `eq/ne/gt/gte/lt/lte/in/is_empty/not_empty` | 解析 ISO-8601（含 `Z`/时区偏移）为 UTC 时刻比较；带偏移值归一化为 UTC，**naive 值按 UTC 处理**（与现有无时区存储兼容，文档写明）；无法解析的存量异常值按原有校验规则本不应存在，异常值排序置后/不匹配 |

空值仍以空字符串 `""` 表示（与现有存储一致）；`is_empty` 匹配 `NULL` 或 `""`。非法过滤形态（未知列、类型不匹配、非法操作符、空 `conditions`、重复 `fields`、`is_empty` 带 `value`、超预算）统一返回 `APP_QUERY_INVALID`（400）。

### 5.3 权限、PII 与范围

- `view` 权限 + `data.read` 页面能力位（页面桥侧）；`row_scope=user` 的归属过滤必须进入查询条件，`include_all_rows` 只对有权查看全部行的角色生效。
- PII 列在调用方 `pii_policy != "visible"` 时禁止出现在 `filter` / `sort` / `group_by` / `metric` 中（返回 `APP_FORBIDDEN`）。**新的 DSL 查询/聚合入口从授权决定传入 `pii_policy`；旧 `GET /aggregate` 保持现有“无论角色都禁止 PII 聚合”的严格行为不变**，新旧口径差异写入文档与测试。投影 `fields` 可省略 PII 列，若包含则照常按策略脱敏，非投影列不得出现在 `rows`/`columns`/`refs` 中。
- 未知列、类型不匹配、超预算、非法操作符、空 `conditions` 等返回新增错误码 `APP_QUERY_INVALID`（400，已确认）；同步后端 en/zh 与 dashboard `apiErrors`。

### 5.4 API 与 SDK / 工具

新增（旧接口保持不变）：

| 入口 | 变更 |
|---|---|
| HTTP | `POST /api/apps/{app_id}/rows/query`（返回与 `GET /rows` 相同的 `AppRowsResponse`）；`POST /api/apps/{app_id}/aggregate/query`（`filter` + `group_by`/`metric`/`agg`/`limit`，返回 `AggregateResponse` + `value_exact`） |
| 页面 SDK | `octopApp.listRows({table, filter, sort, fields, limit, offset, expandRefs})` 支持新 DSL；旧 `filters`/`sort` 字符串参数继续可用（内部转旧 GET 路径）；`octopApp.aggregate({filter, ...})` 支持 `filter` |
| 页面桥 | 复用现有 `rows` / `aggregate` 方法名与 `data.read` 能力位，只扩展 `params` 类型（`dashboard/src/components/MiniAppFrame/bridge.ts`、`sdk.ts`、`index.tsx` 与 `pages/Apps/Detail.tsx` 两个宿主） |
| Agent | `app_read_data` 增加可选 `filter` / `sort` / `fields`；新增只读工具 `app_aggregate`（`risk=read`，`group=data`），复用同一校验/权限/PII 路径 |
| 助手 / AI 任务 | `assistant.py` 的 `query_rows` 与 `table_digest` 内部工具改为调用同一 DSL 校验层；工具名与 `allowed_tools` 不变（`query_rows` / `aggregate`） |
| 公开链接 | **不变**：公开面仍只走现有 `GET /api/public/apps/{token}/rows`，不开放新 DSL |

补充约束：

- **只读门户兼容**：`scope=apps` 的只读门户会话目前在 `src/octop/infra/auth/apps_portal_access.py` 仅允许 GET；新增只读 `POST /rows/query`、`POST /aggregate/query` 必须显式加入门户白名单（`apps_portal_access.py` / `api/deps.py`），`POST /rows/batch` 保持禁止。
- 两个页面宿主都要接入：`dashboard/src/components/MiniAppFrame/index.tsx` 与 `dashboard/src/pages/Apps/Detail.tsx`；注意 Detail 宿主当前**没有** `aggregate` 分支，PR-B 需先补齐再扩展新参数。

### 5.5 SQL 下推与跨库一致性

分两步，语义优先：

1. **可证明等价的谓词直接下推 SQL**：ASCII 文本的 `eq/ne/in/contains/is_empty/not_empty`（`contains` 必须转义通配符并显式 `ESCAPE`）、布尔、`date` 比较、简单 `and` 组合；参数全部绑定，标识符仅来自已校验 schema 列名，不接受原始 SQL 片段。非 ASCII 文本一律走 Python 精确求值，避免 SQLite/PG 大小写排序规则差异。
2. **精确数值/复杂谓词在 Python 精确求值**：
   - `integer` / `decimal`（尤其超过 `2^53`）与带时区/naive 的 `datetime` 先下推可下推的部分，剩余在 `AppService`/查询层用 `int` / `Decimal` / `datetime` 精确计算；
   - 旧 `GET /rows?sort=decimal列` 也走 Python 精确排序回退；
   - 单表 ≤ 2 万行，先以实测为准；若基准显示瓶颈，P2 再评估物化排序键/投影列（见 [MiniApp 产品定位与路线图](./miniapp-product-plan.md) §5.4 方案 B），不在本轮引入迁移。
3. **聚合下推**：
   - `group_by` + `count` 下推 SQL；
   - `number` 指标按现有 float 语义下推（SQLite/PG 显式对齐为双精度语义）；
   - `integer` / `decimal` 指标与 `avg` 走精确 `Decimal` 路径（必要时在过滤后的投影值上计算），返回 `value_exact`；
   - 无聚合差异的跨库测试作为合并门槛。

性能目标沿用现有标准：2 万行可下推的等值/范围过滤/排序目标 ≤ 50ms（现有等值过滤实测约 47ms，见 `docs/miniapp-ai-native-plan.md:481`）；**SQL 下推路径与 Python 精确回退路径分开记录基准**（decimal/integer/datetime、旧 GET decimal 排序不套用 50ms 目标），结果记录在实现 PR；不达标时进入 P2 物化方案，而不是在 PR-B 引入新存储结构。

---

## 6. 原子批量写入（Batch Mutations）

### 6.1 定位

- 解决“页面 `updateMany` 逐行提交、中途失败留半成品”的问题；典型场景：订单 + 明细同时写、库存扣减 + 记录写入、状态流转 + 审计行。
- 这是**声明式一次性事务**，不是事务会话：一次 HTTP 请求内完成全部操作，响应返回后才能发起下一次。
- 范围：同一应用内的 1–12 张表；不跨应用、不调用 extension 服务、不做 DDL。

### 6.2 API 契约

```http
POST /api/apps/{app_id}/rows/batch
```

请求体：

```json
{
  "idempotency_key": "k_01J...",
  "operations": [
    {
      "op": "append",
      "table": "orders",
      "row": { "code": "A-001", "amount": "19.90" },
      "client_request_id": "client-optional"
    },
    {
      "op": "update",
      "table": "orders",
      "row_id": "row_abc123",
      "expected_version": 3,
      "row": { "code": "A-001", "amount": "21.50" }
    },
    {
      "op": "delete",
      "table": "order_items",
      "row_id": "row_def456",
      "expected_version": 2
    }
  ]
}
```

约束：

- 操作数 1..100；整个请求体 ≤ 1 MB；`table` 省略时为 `main`；表必须存在。
- `update` 的 `row` 是**完整行替换**（与现有 `updateRow` 一致，不是局部 patch）；`append` 可带 `client_request_id`。
- **批内引用**：`append` 可选 `row_id`（`^row_[0-9A-Za-z]{6,32}$`，应用内唯一），供同批后续操作作为 `row_id` 或 `reference` 值引用刚创建的行；省略时服务端生成。批内重复 `row_id`、与已有行冲突、重复 `client_request_id` 均整批拒绝。`client_request_id` 唯一性沿用应用级 `(app_id, client_request_id)`（现有唯一索引不是表级），跨表复用同值会被拒绝。
- `update` / `delete` 的 `expected_version` 缺失时不做 CAS（与单行接口一致），显式传入时必须在事务内匹配当前版本。
- 所有校验/执行错误返回 `details.operation_index`（以及 `table`/`row_id`/`column` 等定位信息），整批回滚。
- `idempotency_key` 必填（1..128 字符）；页面 SDK 未提供时自动生成（与 `service().invoke` 一致）；Agent 工具显式要求或自动生成。
- 响应：

```json
{
  "batch_id": "bat_01J...",
  "replayed": false,
  "results": [
    { "index": 0, "op": "append", "table": "orders", "row_id": "row_...", "version": 1, "row": { "...": "..." } },
    { "index": 1, "op": "update", "table": "orders", "row_id": "row_...", "version": 4, "row": { "...": "..." } },
    { "index": 2, "op": "delete", "table": "order_items", "row_id": "row_...", "version": 2 }
  ]
}
```

### 6.3 事务与并发语义

**事务模型与校验位置（关键实现约束）**：

- 现有 `SqlitePool` 是单共享连接 + RLock（`infra/db/pool.py:33-75`），事务内再次进入 `with self._db.transaction()` 会报 “cannot start a transaction within a transaction”；`PostgresPool.transaction()` 是独立池连接（`pool.py:151-177`），事务内通过其他连接读取看不到未提交写入。因此批写事务内**不得再开嵌套事务**，事务内校验/写入都必须接收当前 `conn`（新增 `*_conn` 核心 helper）。
- service 的事务前预校验只用于快速失败和生成友好错误；**权威校验必须在同一个 DB 事务内、基于当前最新数据执行**：
  1. 锁定/读取涉及表的元数据与 `schema_version`（PG 按 `table_key` 排序后取 `FOR SHARE`，SQLite 依赖 `BEGIN IMMEDIATE` 串行化写事务；schema 变更/删表取 `FOR UPDATE`/同样写锁），校验表仍存在且 schema 版本未变（不符 `APP_CONFLICT`）；
  2. 按列表顺序执行每个操作；每操作对应 ACL 与 `row_scope`/ownership（append 需 CREATE_ROW、update/delete 需 UPDATE_ROW/DELETE_ROW；`row_scope=user` 时行归属需在事务内核对，他人行按 `APP_ROW_NOT_FOUND`）；平台管理员跨 owner 操作沿用现有 `audit_admin_override`；
  3. schema 校验（含 `decimal`）、`_reject_unmarked_pii`、表规则状态机 `_check_transition`（基于事务内读到的当前旧值）、reference 校验（目标存在性考虑本批前序 append 创建的行）、**delete 的反向引用检查**（`_inbound_references`：若仍被其他表行引用则拒绝；允许同批先删子行再删父行，按操作顺序判定）；
  4. `expected_version` CAS（冲突即 `APP_CONFLICT`，全批回滚）、行数/字节上限、行历史（actor/source）、entity hook（使用同一 `conn`）、表/应用计数、`data_version`。
- 事务内不得 `await` 异步 workspace 读写或调用其他 repo 事务；schema、表规则等异步读取在事务前完成并随事务做版本校验，跨行状态检查改走 `conn` helper。任一步失败 → 整个事务回滚，不返回部分成功。
- 批写涉及的多个表在 PG 上按固定顺序（`table_key` 升序）加锁，避免并发 batch 死锁；SQLite 长事务遇到 busy timeout 时返回可重试冲突而不是半提交。

**幂等账本**：

- 在**同一事务**内写入 `light_app_batch_operations`（成功才可见）；失败事务回滚后同 key 可安全重试。
- 唯一键 `(app_id, actor_user_id, idempotency_key)`：同 key 同 `args_hash` 返回已存结果且 `replayed=true`；同 key 不同 `args_hash` 返回 `APP_CONFLICT`（409）。`args_hash` 对规范化 operations JSON（键排序、紧凑分隔）做 SHA-256，包含 `table`/`row_id`/`expected_version`/`client_request_id`/option `row_id` 等影响语义的字段，不包含 `idempotency_key`。
- 并发同 key：唯一索引决出唯一赢家；捕获唯一约束冲突（SQLite `IntegrityError` / PG `UniqueViolation`，PG 需先回滚已中止事务）后重新读取已有记录，按 `args_hash` 判断重放或 409。
- **账本只存最小结果元数据**（`batch_id` 与每个 operation 的 `op/table/row_id/version/outcome`），**不持久化行值/PII**。重放时按当前授权与当前 PII/row_scope 策略重新读取并脱敏返回的 `row`；若当前已无权限返回 `APP_FORBIDDEN`，行已删除则省略 `row` 但保留元数据。
- 重放（`replayed=true`）不得重新触发事件、行历史、entity hook 或 `_after_write`。
- TTL 7 天（`expires_at`），写入时机会式清理；过期后同 key 不再命中而会重新执行（文档写明）。

**副作用与提交后处理**：

- 触发的收件箱事件（`_emit_row_event` 对应规则）在**同一事务内**用当前 `conn` 写入（复用 `append_event` 的 `conn` 级 helper），按操作顺序只对实际生效的 append/update 触发；事务回滚则没有事件，重放不重复。避免“提交后补发”在崩溃/失败时丢事件或提交后返回 500 的问题。
- `_after_write`（manifest/workspace 镜像刷新）在提交后执行一次，失败只告警（DB 为权威，沿用现有镜像策略）。
- 不做：交互式事务、跨 app、跨 extension、批内调用外部服务、批内修改 schema。

### 6.4 页面桥、SDK 与 Agent

- 页面桥新增方法名 `batch`，能力位映射 `data.write`（`dashboard/src/components/MiniAppFrame/capabilities.ts` 的 `METHOD_CAPABILITY` 与 `bridge.ts` 的 `KNOWN_METHODS` / `BridgeParams`）；SDK 新增 `octopApp.batch(operations, {idempotencyKey})`，默认超时可沿用/提高到 60s；`_HTML_HELP` 的 SDK 文档同步更新。
- 两个页面宿主都要实现：`dashboard/src/components/MiniAppFrame/index.tsx` 与 `dashboard/src/pages/Apps/Detail.tsx`（详情页内嵌预览有自己的 bridge handler；其当前缺失的 `aggregate` 分支也应补齐或抽公共转发函数，并加双宿主一致性测试）。
- 公开只读链接与 `scope=apps` 只读门户不支持 `batch`（`apps_portal_access.py` 仍拒绝所有非 GET）；认证后的 `app` scope 会话按现有 ACL/能力位处理。
- Agent 新工具 `app_batch_rows`：`risk=sensitive`、`group=data`，**整工具加入 `APP_HITL_TOOL_NAMES`（强制 HITL）**，参数支持 `operations` 与 `idempotency_key`，由 `service` 同一批写实现；工具描述写明“全批原子/失败回滚/最多 100 操作/删除不可逆/行值需完整替换”。

### 6.5 迁移：批写幂等账本

新增一张表（镜像 `light_app_service_operations` 的形态，`052_light_app_external_write`）：

```sql
CREATE TABLE IF NOT EXISTS light_app_batch_operations (
  id                INTEGER PRIMARY KEY AUTOINCREMENT, -- PG: GENERATED BY DEFAULT AS IDENTITY
  batch_id          TEXT NOT NULL UNIQUE,
  app_id            TEXT NOT NULL REFERENCES light_apps(app_id) ON DELETE CASCADE,
  actor_user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  idempotency_key   TEXT NOT NULL,
  args_hash         TEXT NOT NULL,
  result_json       TEXT NOT NULL DEFAULT '', -- 仅最小结果元数据，不含行值/PII
  created_at        INTEGER NOT NULL,
  expires_at        INTEGER
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_light_app_batch_operations_idem
  ON light_app_batch_operations(app_id, actor_user_id, idempotency_key)
  WHERE idempotency_key <> '';
CREATE INDEX IF NOT EXISTS idx_light_app_batch_operations_app
  ON light_app_batch_operations(app_id, created_at);
```

按 AGENTS.md §7 规则提供 `.sql` / `.pg.sql` 成对文件、`migrate.py` 幂等 helper，并更新**全仓** schema 版本断言（当前 `== 62` 分布在约 17 个测试文件、34 处，包括 `tests/unit/db/test_db_pool.py`、`test_repo_apps.py`、`test_workspace_migration.py`、`test_app_schedules_migration.py` 等；建议收敛到共享常量，避免每次迁移漏改）。

---

## 7. DDL 收口与一致性

### 7.1 `alter_schema` 原子化与跨 worker 安全

现状风险：

- `set_table_schema` 与 `rewrite_data_rows` 是两个独立 repo 事务（`service.py:10844-10850`），中途失败可能出现“schema 已更新、行未重写”。
- `_lock_for(app_id)` 只是进程内 `asyncio.Lock`（`service.py:261-271`）；多 worker 下，其他进程的行写入可能在 schema 切换窗口按旧 schema 校验并落库。

设计：

- 新增 repo 方法（如 `apply_schema_change(...)`）：在**一个 DB 事务**内完成：
  1. 锁定 `light_app_tables` 对应表行（PostgreSQL `SELECT ... FOR UPDATE`；SQLite 依赖 `BEGIN IMMEDIATE` 全局写锁）；
  2. 校验 `schema_version` 等于调用方读到的预期版本（CAS）；不符返回 `APP_CONFLICT`，要求重读重试；
  3. **在事务内重新读取该表全部当前行**，按新 schema 校验/规范化（含 reference 校验；引用目标 row_id 集合也在事务内基于 `conn` 读取），全部通过后一次性更新 `schema_json` / `schema_version`、重写所有行、更新 `data_bytes` / `data_version` / `updated_at`、refresh app totals；任何行失败则整事务回滚并返回原有逐行错误语义。**不得使用事务前预校验得到的 `rows_rewrite` 直接写入**——行写入不增加 `schema_version`，预校验之后、事务开始之前提交的新行会绕过 CAS 并以旧格式残留。
- 行写入事务（单行 append/update/delete 与 batch）必须在**自己的事务内**校验表仍存在且 `schema_version` 未变；PostgreSQL 对 `light_app_tables` 对应行取 `FOR SHARE`（与 schema 变更/删表的 `FOR UPDATE` 互斥），SQLite 依赖 `BEGIN IMMEDIATE` 串行化并在事务内复核版本/表行。schema 变更/删表期间旧 schema 写入要么等待提交，要么得到 `APP_CONFLICT` 重试，不能穿透；这也防止 `drop_table` 提交后产生孤儿行（`light_app_rows` 未 FK 到 `light_app_tables`）。
- 涉及多表锁时按 `table_key` 排序获取，避免并发事务死锁。SQLite 重写 20k 行可能超过默认 busy timeout，需要调高 busy timeout 或把锁等待失败映射为可重试错误。
- Workspace `schema.json` 镜像在 DB 提交后 best-effort 刷新；DB 仍为权威（沿用现有容错）。
- `add_columns`（追加列/回填默认值）同样并入该事务协议：在表行锁内校验版本并回填所有当前行，`required + default` 的追加也在此完成。

验收：失败注入（e.g. rewrite 中途抛错）后 schema 与行完全保持旧状态；双服务实例并发“改 schema + 写行”无脏写/无旧 schema 穿透；并发“drop_table + 写行”无孤儿行。

### 7.2 删除表（`drop_table`）

接口与工具：

- HTTP：`DELETE /api/apps/{app_id}/tables/{table_key}?confirm=<table_key>`（或等价 typed body）；OpenAPI 给出 summary/description。
- Agent 工具：`app_delete_table`（或 `app_drop_table`，命名在实施时与现有 `app_*` 对齐），`risk=sensitive`、`group=content/security`，加入 `APP_HITL_TOOL_NAMES`。

保护规则：

- 仅 owner/admin（对齐不可逆操作；**新增仅 owner 的 Action**，不要复用会放行 `edit_structure` 的 `MANAGE_STRUCTURE`，平台 admin 走现有 override 审计）；强制确认参数必须与 `table_key` 完全一致。
- 禁止删除 `main` 表。
- 存在其他表 `reference` 列指向该表 → `APP_ROW_IN_USE`，拒绝。
- 存在任何 `light_app_sources` 行指向该表（**包括 disabled**，避免悬空引用）→ 拒绝并提示先解绑/删除 source。
- 存在 ingress 订阅的 mapping 引用该表（mapping 存在 `external_subscriptions.mapping_json`，`mode=app.import` 且 `mapping.table == table_key`）→ 拒绝并提示先解绑（webhook 不映射表，无需检查）。
- 存在活跃公开发布（未撤销/未过期）且快照 `tables_snapshot_json` 包含该表（或旧版无快照且该表 `public_visible`）→ 拒绝并提示先隐藏表并重新发布/撤销发布。
- 写入 `audit_log`（action 命名与现有 `light_app.*` / `miniapp.*` 约定对齐）；建议前端/工具提示先备份。
- 若该表绑定了 Entity Center（`entity_mode`/`entity_type` 或存在 `entity_bindings`），允许删除但需在返回/工具结果与审计中明确“实体保留、仅移除本表绑定”；其他表的 `entity_ref` 仍可指向这些实体，不阻断。

清理范围（同一 DB 事务，并校验 schema 版本/表行锁）：

- `light_app_tables` 注册行（含其 schema/entity 配置列）、该表 `light_app_rows`、`light_app_row_history`、**`entity_bindings`（独立表，按 `app_id + table_key` 删除，`056_entity_center.sql:97-115`）**、表/app 计数与 `data_version`、manifest；
- workspace 镜像文件 best-effort 删除；
- 不删除审计日志、历史 AI 任务记录（`light_app_tasks` 带 `table_key`，历史/进行中任务可能后续报 table not found，需在提示中说明）、Entity Center 既有实体；
- 清理结果返回 `{table_key, deleted_rows, deleted_history_rows, deleted_entity_bindings}`。

### 7.3 列默认值

- Schema 列定义新增可选 `default`（字符串，存 `schema_json`；仅标量类型）。空字符串不允许作为 `default`（与“显式清空”区分，报 `APP_SCHEMA_INVALID`）。
- 允许类型：`string/text/enum/integer/number/decimal/boolean/date/datetime`；`reference`/`entity_ref` 及带 PII 标记的列不允许 `default`（避免陈旧引用/敏感值复制）。`alter_schema` 给带 `default` 的列标 PII 或改类型时需重新校验（不合法则拒绝，不能静默保留）。
- 默认值通过 `_normalize_value` 同规则校验（enum 必须在 values 内，decimal 按 §4 规范化并校验 `scale`）。
- 应用时机：
  - 写入 row 时该列 key **缺失或值为 `None`** 才应用默认值；显式 `""` 仍表示清空（CSV/表格清空语义不变）。这意味着 `updateRow` / 批写 `update` 的完整行替换中，缺失 key 会取默认值而非清空——工具描述与 SDK 文档中的 “missing columns become empty” 需同步改为“缺失则用列默认值（无默认为空）”；CSV 导入每列都有单元格（空单元格仍是显式空），但映射导入缺失的列会触发默认值，需补测试与文档。
  - 读取旧行不补默认值；`add_columns` 给已有行的表新增列：在 D1 事务协议内用默认值回填所有当前行（含并发写入的行）；允许 `required=true` 且存在 `default` 的追加；否则沿用“有行时不能加 required 列”。
  - 旧数据上的 schema 镜像/备份恢复按新 schema 校验（备份 schema JSON 保存 `default`/`scale` 原样往返）。
- `alter_schema` 构造列 payload 时保留未修改列的 `default` / `scale`；类型变更后重新校验默认值。
- 非目标：数据库级默认值/表达式默认值（如 `now()`、`nextval`）不做；需要动态值的场景用页面/服务写入。

---

## 8. 兼容性、安全与可观测性

- **API 兼容**：旧 `GET /rows`、`GET /aggregate`、旧 SDK `filters`/`sort` 参数、旧 HTML、旧公开链接全部不变；新能力走新端点/新可选参数/新列类型。旧 `GET /aggregate` 继续拒绝 PII 列聚合；新 DSL 聚合入口按授权 `pii_policy` 判定。
- **能力位**：页面 `rows`/`aggregate` 继续要求 `data.read`；`batch` 要求 `data.write`；`LEGACY_CAPABILITIES` 不新增能力名；公开桥不开放写/DSL。
- **只读门户**：`scope=apps` 门户会话白名单需放行只读 `POST /rows/query`、`POST /aggregate/query`，继续拒绝所有写请求（含 batch）；补门户回归测试。
- **权限与治理**：新读写路径必须复用 `_authorize`、`_row_owner_filter`、`_apply_pii`、`_reject_unmarked_pii`、`_validate_references`、`_check_transition`、`_emit_row_event`、行历史、entity hook；事务敏感路径（batch / DDL / 行写入）的这些检查必须以 `conn` 级 helper 在事务内重跑，事务前预校验不得作为唯一保证；CI 加断言防止旁路。
- **安全**：DSL 与批写全部走参数化 SQL，标识符仅来自 schema 校验；预算上限防止页面用查询/批写放大消耗；幂等账本不持久化行值/PII，重放按当前权限重新脱敏；`decimal` 格式化前检查指数/位数上限。
- **可观测性**：新增 metrics（如 `light_app_query_total`、`light_app_batch_total`、`light_app_query_query_invalid_total` 等，命名在实现时对齐现有 `light_app_*` 指标）与审计（`light_app.batch`、`light_app.table.drop`、`light_app.schema.alter` 若尚无；命名与现有 `light_app.*` / `miniapp.*` 约定对齐）。
- **i18n**：新增错误码 `APP_QUERY_INVALID` 同步 `src/octop/i18n/{en,zh}.json` 与 `dashboard/src/locales/{en,zh}.json` 的 `apiErrors`；OpenAPI 描述补充新字段。
- **迁移测试**：新增迁移 `M+1` 时更新全仓所有 schema 版本断言（当前约 17 个测试文件、34 处 `== 62`），建议抽成共享常量。

---

## 9. 关键决策记录

| # | 决策 | 结论 | 理由 |
|---|---|---|---|
| 1 | 是否加原始 SQL | **不加** | 沙箱、能力位、PII、双库一致性；复杂需求走 external/原生表 |
| 2 | 精确数值形态 | 新增 `decimal` 列类型，规范十进制字符串 + `Decimal` 运算 | 无需迁移、兼容 `values_json`；coverage 货币/大数 |
| 3 | `decimal` 超 scale 行为 | 拒绝而非静默舍入；格式化前用 `as_tuple` 拦截超大指数 | 避免财务数据静默失真与展开 DoS |
| 4 | 聚合返回值 | 保留 `value` float（溢出时为 `null`），新增 `value_exact` 字符串；`avg` 用 `max(scale, 6)` 位、`ROUND_HALF_UP`，动态 precision | 兼容现有图表/前端，同时提供权威精确值；避免默认 28 位舍入 |
| 5 | 查询形态 | 有界声明式 DSL，而非 SQL；错误码 `APP_QUERY_INVALID` | 可控、可跨库、可 PII/权限下推 |
| 6 | 旧查询参数 | 继续可用，不改语义；新 DSL 数值语义/大小写语义写入文档 | 旧 HTML/SDK 不破坏 |
| 7 | 精确数值下推 | 仅 ASCII/可证明等价的谓词下推 SQL；其余 Python 精确求值，基准不达标再物化列；旧 GET decimal 排序走 Python | 避免 SQLite REAL/CAST 精度坑与跨库大小写差异 |
| 8 | 事务形态 | 一次性原子 `batch`，非交互式事务；**权威校验在同一 DB 事务内通过 `conn` helper 执行** | 控制锁时长、并发正确性与 SQLite/PG 事务模型 |
| 9 | 批写幂等 | 新增轻量账本表，键 `(app, actor, key)`；同 key 不同参数 409；账本只存最小元数据，重放按当前权限重新读取/脱敏 | 与现有 extension invoke 语义一致，避免 PII 复制与权限漂移 |
| 10 | schema 变更 | 单事务 + schema_version CAS + 表行锁；**事务内重读并校验/重写行**；行写入事务内校验 schema_version/表存在；镜像提交后 best-effort | 修复当前原子性/跨 worker 漏洞与 drop 后孤儿行 |
| 11 | 删表 | 仅 owner/admin（新增 owner-only Action）+ 确认 + HITL + 引用/source/ingress 订阅 mapping/发布快照守卫；清理 `entity_bindings` | 不可逆操作；与 `app_delete` 安全等级对齐 |
| 12 | 列默认值 | 仅标量、非 PII、非引用；缺省/None 时应用，显式空串不覆盖；导出/CLI 文案更新 | 支持 schema 演进且不破坏清空语义 |
| 13 | 自动 promote / 物化索引 | 留 P2，按真实规模与基准触发 | 避免过度设计；对齐现有产品门 |
| 14 | Agent 批写 | 提供 `app_batch_rows`，整工具强制 HITL | 与 `app_delete_row` / `app_import_rows` 风险等级一致 |
| 15 | 批内跨表引用 | `append` 可选客户端 `row_id`，同批后续操作可引用；拒绝批内重复/冲突 | 支持“订单 + 明细同时写”的核心场景 |
| 16 | 批写事件 | 收件箱事件在同一事务内用 `conn` 写入；重放不重复 | 避免提交后补发丢事件或提交后返回 500 |
| 17 | 查询端点门户访问 | 只读门户白名单放行 `POST /rows/query` 与 `/aggregate/query`，拒绝 batch | 避免新 DSL 在门户中 403；保持只读边界 |
| 18 | PII 聚合口径 | 新 DSL 聚合按授权 `pii_policy` 判定（owner 可见可聚合）；旧 `GET /aggregate` 保持严格拒绝 | 新旧兼容且语义明确 |
| 19 | `fields` 投影 | DSL v1 同步上线；明确 `columns`/`refs`/`row_meta`/PII 契约 | 用户已确认需要投影 |

---

## 10. 评审结论（2026-12-21 确认）

以下事项已按评审建议确认，并已回写正文与实施计划：

| # | 事项 | 结论 |
|---|---|---|
| 1 | `decimal` 的 `avg` 规则 | `max(scale, 6)` 位、`ROUND_HALF_UP`；v1 不新增 `avg_scale` 参数（后续可加可选参数保持向后兼容） |
| 2 | 新错误码 | 采用 `APP_QUERY_INVALID`（映射 400），同步后端 en/zh 与 dashboard `apiErrors` |
| 3 | `drop_table` 权限 | 仅 owner/admin；新增 owner-only Action，不开放 `edit_structure` 协作者 |
| 4 | Agent `app_batch_rows` HITL | 整工具强制 HITL（加入 `APP_HITL_TOOL_NAMES`） |
| 5 | 批写账本 TTL / 清理 | 7 天 + 写入时机会式清理；明确过期后同 key 会重新执行 |
| 6 | `fields` 投影 | DSL v1 同步上线，并遵守 §5.1 的投影/PII/refs 契约 |
| 7 | 只读门户访问新查询端点 | 门户白名单显式放行只读 `POST /rows/query`、`POST /aggregate/query`；`batch` 继续禁止 |
| 8 | 批写幂等响应与 PII | 账本只存最小元数据；重放按当前权限与 PII 策略重新读取/脱敏 |
| 9 | 批内跨表引用 | `append` 支持可选客户端 `row_id`（校验格式与唯一性），拒绝批内重复/冲突 |
| 10 | 事务与校验模型 | 行写入/批写/schema 变更的权威校验必须在同一 DB 事务内通过 `conn` helper 执行；事件同事务写入；行写入事务内校验 schema_version/表存在 |

设计稿与实施计划如有冲突，以本表与正文中的最新约束为准；后续变更需同步更新两处文档。
