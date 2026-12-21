# MiniApp DataStore 能力增强实施落地计划

> 状态：已实施（2026-12-21，schema v63；PR-A/B/C/D 全部完成）  
> 日期：2026-12-21  
> 分支基线：`feature/shared-workspace-ontology`，schema **v63**（实现前基线 v62，新增 `063`）  
> 设计依据：[MiniApp DataStore 能力增强设计](./miniapp-datastore-enhancement-design.md)（下称“设计稿”）  
> 口径：本文只回答“按什么顺序做、每个 PR 改哪些文件、怎么验收”。设计取舍以设计稿为准；冲突时先改设计稿。

---

## 0. 结论与执行顺序

按 **A → B → C → D** 顺序落地，四个 PR 相互独立可回退，但共享 `models.py` / `service.py` / `apps.py`，不要并行乱序合并：

```text
PR-A  decimal 精确数值（无迁移）
      └─ 类型基础；PR-B 的数值比较/聚合、PR-D 的默认值都依赖它

PR-B  查询 DSL v1 + 聚合下推 + Agent 读工具（无迁移）
      └─ 依赖 PR-A 的精确数值语义；提供后续 AI/助手统一查询语义

PR-C  原子批量写入 + 批写幂等账本（迁移 M+1；含 conn-scoped 行写校验重构）
      └─ 依赖 PR-A/B 的校验/类型语义；引入唯一一张新表

PR-D  DDL 收口：alter_schema 原子性 + drop_table + 列默认值（无迁移）
      └─ 复用 PR-C 的 conn-scoped 事务/校验基础；建议在 C 之后做

P2    暂不排期：promote 导出/脚手架、物化投影列/索引、唯一键/upsert、游标分页
```

**开工前准备（评审结论已回写设计稿 §9/§10）**：

1. 设计稿 §10 的 10 项确认已定（`avg` 规则、`APP_QUERY_INVALID`、`drop_table` owner-only、整工具 HITL、TTL 7 天、`fields` v1、门户只读 POST 白名单、账本最小化、批内 `row_id` 引用、事务内校验模型）。
2. 实施前先把“语义契约测试”与“事务/校验模型”落到代码结构上：共享校验模块 + repo `*_conn` helper；详见设计稿 §5.2/§6.3/§7.1。
3. 迁移前把全仓 schema 版本断言收敛（当前约 17 个测试文件、34 处 `== 62`，见 §2.2）。

执行判断：

1. **PR-A 先做**：`decimal` 影响 schema 解析、行校验、聚合、排序、CSV 与前端展示；越晚做，后续 DSL/批量/DDL 都要返工。
2. **PR-B 第二做**：查询 DSL 是页面、Agent、助手、AI 任务的共同读路径；先统一语义，PR-C 批写的操作校验可复用同一套类型/预算代码。
3. **PR-C 需要迁移**：唯一需要 DB 迁移的 PR；迁移号以开工时实际最大号为准（当前分支基线 062，则预计为 `063`；如先合并上游需按 AGENTS.md §7 重新编号）。**先做 C0 行写校验/事务重构**，再叠加批写与账本。
4. **PR-D 最后做**：`alter_schema` 原子化与 `drop_table` 涉及不可逆操作与跨 worker 锁，放在读写新路径稳定后，减少并发测试面。
5. **每个 PR 独立可回退**：PR-A/B/D 无 DB 迁移；PR-C 迁移是新增表，旧代码可直接忽略，回滚代码不需删表。

---

## 1. 范围与完成定义

### 1.1 本计划覆盖

- **PR-A**：`decimal` 列类型（schema/校验/CSV/排序/聚合/图表/工具描述/类型触点/文档）。
- **PR-B**：查询 DSL v1、SQL 下推/精确回退、聚合下推/精确聚合、只读门户白名单、Detail 宿主 aggregate 补齐、页面 SDK/桥、Agent 读工具/助手/任务接入。
- **PR-C**：C0 行写校验/事务重构 + 原子批量写 API/服务/repo/迁移、批内引用、页面 SDK/双宿主桥、Agent `app_batch_rows`、最小化幂等账本与事件同事务、测试。
- **PR-D**：`alter_schema` 单事务 + 事务内校验 + 版本 CAS + 跨 worker 安全、`drop_table`（含 `entity_bindings` 清理）、列 `default`。

### 1.2 明确不在本次范围

- P2：`builtin→external` promote 自动化/导出脚手架、物化投影列/索引、唯一键/upsert、游标分页。
- 原始 SQL、交互式事务、跨应用/跨服务事务、跨服务补偿。
- 每 App SQLite、通用 BI/join/窗口函数、任意服务端 JS。
- 公开只读链接的新 DSL/批写能力。

### 1.3 每个 PR 的完成定义（Done）

1. **`make all` 绿**（format-all + lint + typecheck + test），并把 Windows CI 兼容作为门槛（跨平台测试规则见 AGENTS.md §7）。
2. 新行为有行为断言，不能只断言配置/常量；关键守卫做**回退验证**（临时还原实现，对应测试必须失败，且替换/断言锚点要明确，避免静默不匹配的假绿）。
3. 涉及 SQLite/PostgreSQL 语义的查询/聚合/事务，补双库测试或至少覆盖现有双库测试工具；SQL 迁移必须 `.sql` + `.pg.sql` 成对。
4. 新增/修改 HTTP 路由：typed body/response + `summary` + 有必要的 `description`，`/api/docs` 可读。
5. 新增错误码同步 `src/octop/i18n/{en,zh}.json` 与 `dashboard/src/locales/{en,zh}.json` 的 `apiErrors`，`uv run pytest tests/unit/i18n -q` 绿。
6. 涉及 `dashboard/`：`cd dashboard && npx tsc -b` 绿；相关 vitest 通过；需要打包时跑 `make build-frontend`。
7. 受影响文档回写：`docs/miniapp-overview.md`、`docs/miniapp-datastore-enhancement-design.md`（决策变更）、Agent 手册 `src/octop/infra/agents/experts/library/light-apps/AGENTS.md`。
8. 不引入未使用的符号/字段；提交前移除本次引入的孤儿代码。

---

## 2. 基线与约束

### 2.1 代码锚点（开工前核对）

| 主题 | 位置 | 现状 |
|---|---|---|
| 列类型/schema/校验 | `src/octop/infra/apps/models.py:49-62, 210-423, 426-531` | 无 decimal/scale/default；number 用 float；`Column.to_dict` 只输出已知字段 |
| 行查询 | `src/octop/infra/apps/service.py:3919-4065`；`src/octop/infra/db/repos/apps.py:705-756` | 等值 filter、单列 sort、≤500 行；数值排序用 `CAST AS REAL`（`repos/apps.py:735`） |
| 聚合/图表 | `src/octop/infra/apps/aggregate.py:32-101`；`charts.py:43-89` | Python 分组、float 计算；`groups.sort` 先转 float |
| 行写事务 | `src/octop/infra/db/repos/apps.py:519-614, 616-672, 854-923, 925-980, 982-1068` | 单行 / 平台批量各一事务；DB 池见下 |
| DB 池事务 | `src/octop/infra/db/pool.py:33-75, 151-177` | SQLite 单共享连接 + RLock（嵌套 `transaction()` 报错）；PG 每事务独立池连接 |
| 页面桥/SDK | `dashboard/src/components/MiniAppFrame/{bridge.ts,sdk.ts,capabilities.ts,index.tsx}`；`dashboard/src/pages/Apps/Detail.tsx:453-565` | 两个宿主各有一份 bridge handler；Detail 当前**缺少 `aggregate` 分支**；`updateMany` 逐行调用 |
| 门户白名单 | `src/octop/infra/auth/apps_portal_access.py:15-39`；`src/octop/api/deps.py` `_apps_scope_allows` | 只读门户（`scope=apps`）仅允许 GET，POST 全部拒绝 |
| 页面 API | `src/octop/api/routers/apps.py:4300-4560, 4668-4706, 5246-5305, 6003-6033` | rows/aggregate/generate/schema/tasks |
| schema 变更 | `src/octop/infra/apps/service.py:10659-10736, 10738-10887` | `add_columns` / `alter_schema`；后者两个 repo 事务；`alter_schema` 手工构造列 payload（`:10786-10815`）会丢弃未知字段 |
| 进程内锁 | `src/octop/infra/apps/service.py:261-271` | `asyncio.Lock`，跨 worker 不互斥 |
| 表规则/引用/PII/历史/entity hook | `service.py` `_check_transition` / `_validate_references`（`:3286`）/ `_inbound_references`（`:3317`）/ `_reject_unmarked_pii` / `_emit_row_event`；`ontology/bindings.py:107-190`；`repos/apps.py` `_insert_row_history_conn` | 新路径必须复用，不得旁路；entity hook 已接收 `conn` |
| 实体绑定 | `src/octop/infra/db/migrations/056_entity_center.sql:97-115` | `entity_bindings` 是独立表（按 app_id/table_key/row_id 存储），删表需显式清理 |
| Agent 工具 | `src/octop/infra/apps/tools.py:40-70, 1092-1200, 1410-1707`；`tool_policy.py:40-173` | 42 个工具；HITL 列表显式维护 |
| 扩展写服务账本 | `src/octop/infra/db/migrations/052_light_app_external_write.{sql,pg.sql}`；`src/octop/infra/db/repos/app_service_operations.py` | 批写账本按其形态设计；其 `result_json` 不应照搬存完整行 |
| 发布快照 | `service.py:7710-7810`；`light_app_publications.tables_snapshot_json` | 应用级快照，无每表快照；`public_snapshot()` 会过滤已删表 |
| 类型触点 | `viewgen.py:51, 291`；`service.py:750`（`_QUICK_COLUMN_TYPES`）；`dashboard/src/pages/Apps/CreateMiniAppModal.tsx:72-75, 137, 306`；`tools.py:90-103` | decimal 需一并更新，否则快速导入/生成视图/前端表单不识别 |
| 迁移断言 | 当前 `== 62` 共约 17 个测试文件、34 处（`tests/unit/db/test_db_pool.py` 内 9 处，另有 `test_repo_apps.py`、`test_workspace_migration.py`、`test_app_schedules_migration.py`、`tests/unit/backup/test_system_archive.py` 等） | 当前断言 `v == 62`；建议收敛为共享常量 |

### 2.2 迁移规则（PR-C 适用）

- 迁移号记作 `M+1`（当前分支 `M=62` → `063`）；开工前若合并了上游或他人已加迁移，按 AGENTS.md §7 规则重编号/折叠，**不要制造重复版本号**。
- 同时新增：
  - `src/octop/infra/db/migrations/{M+1}_light_app_batch_operations.sql`
  - `src/octop/infra/db/migrations/{M+1}_light_app_batch_operations.pg.sql`
  - `src/octop/infra/db/migrate.py` 对应幂等 ensure helper（覆盖“记录版本跳过了文件”的库）
  - 更新**全仓**所有 schema 版本断言（当前 `== 62` 约 17 个测试文件、34 处，不只在 `test_db_pool.py`；优先抽共享常量 `SCHEMA_VERSION` 后统一替换）
- 迁移基线检查：`uv run pytest tests/unit/db -q`（全新 SQLite、旧库升级；如 CI/环境支持 PostgreSQL 同步验证）。

### 2.3 验证命令（最小集）

```bash
# 迁移基线（开工前）
uv run pytest tests/unit/db/test_db_pool.py -q
uv run pytest tests/unit/apps tests/integration/test_apps_api.py -q

# 每个 PR 提交前
uv run pytest tests/unit/apps -q
uv run pytest tests/integration/test_apps_api.py -q
uv run pytest tests/unit/i18n -q                  # 改动错误码/文案时
uv run pytest tests/unit/db -q                    # 改动迁移/查询/事务时
make all                                          # ship bar
cd dashboard && npx tsc -b                        # 改动 dashboard/ 时

# 按需
uv run pytest tests/integration/test_miniapp_mcp.py -q
cd dashboard && npx vitest run src/components/MiniAppFrame
make build-frontend                               # 改动 dashboard 且需要产物时
```

---

## 3. PR-A —— `decimal` 精确数值

**目标**：新增 `decimal` 列类型与精确聚合/排序输出；不改 DB schema。  
**验证主命令**：`uv run pytest tests/unit/apps tests/integration/test_apps_api.py -q`。

### A1. Schema 与列模型

改动：
- `src/octop/infra/apps/models.py`
  - `COLUMN_TYPES` 加 `decimal`。
  - `Column` 加 `scale: int | None = None`；`to_dict()` 仅在有值时输出 `scale`（保持旧 schema JSON 不变）。
  - `_parse_column` 接受/校验 `scale`：
    - 仅 `decimal` 允许；整数且 `0 <= scale <= 18`；重复/错误类型报 `APP_SCHEMA_INVALID`。
  - 未知字段集合加入 `scale`；`extend_schema`、`alter_schema` 的 payload 传递并**保留未修改列的 `scale`/`default`**（`service.py:10786-10815` 手工构造 payload 需同步）。
  - 新增 `normalize_decimal(text, scale=None) -> str`（复用/导出给聚合/查询/导入）：
    - 解析前拒绝非有限值；**先用 `Decimal.as_tuple()` 校验调整指数/有效数字，再格式化**，拒绝如 `1e999999` 或展开后超过 `MAX_CELL_LEN` 的值（防止格式化前构造超长字符串）；
    - 规范化不依赖上下文精度；去掉尾零/`-0`；有 `scale` 时拒绝超位（不隐式舍入）。
  - `_normalize_value` 增加 `decimal` 分支；失败报 `APP_ROW_INVALID`；工具描述/API 文档建议精确值用字符串传入。
  - 校验新增字段时同步拒绝非 decimal 携带 `scale`。
- 校验/错误文案更新（如需要 i18n，按现有 `errors.*` 路径补）。

验收：
- `decimal` 合法/非法用例、`scale` 边界、科学计数法、负数、`-0`、超长整数、`1e999999` 等指数攻击输入。
- 回退验证：把 `decimal` 分支改回 float 解析，精确小数/大数测试必须失败。
- 旧 schema JSON 解析/输出不变（无 `scale` 时不产生多余字段）。

### A2. 聚合与图表精确输出

改动：
- `src/octop/infra/apps/aggregate.py`
  - `decimal`/`integer` 指标精确计算：`sum/min/max` 精确；`avg` 按设计稿 §4.3（`max(scale, 6)` 位、`ROUND_HALF_UP`）；`localcontext` 精度按输入最大有效位数 + `scale` + 行数量级动态计算，不能固定 50。
  - 分组结果除 `value` 外生成 `value_exact`（`decimal`/`integer` 指标有值；`number` 为 `None`）；空分组按设计稿 §4.3（`sum="0"`，`avg/min/max=null`）；异常存量值跳过不报错；分组排序按精确值（不先转 float）。
  - 精确值无法转为有限 float 时 `value` 返回 `None`（避免 Infinity/序列化失败）。
  - `count` 保持现有语义（`groups[*].count` 已是整数）。
- `src/octop/infra/apps/charts.py`
  - `NUMERIC_TYPES` 加 `decimal`；图表聚合兼容 decimal（精确计算后再转展示值，规范值仍可由表格读取）。
- `src/octop/api/routers/apps.py`
  - `AggregateGroup`：`value: float | None`；增加 `value_exact: str | None = Field(default=None, description="Exact decimal/integer result when metric is integer/decimal.")`；`GET /aggregate` 响应带出。
- `dashboard/src/pages/Apps/...` 与 `viewgen.py` 生成的默认视图：优先用 `value_exact` 展示（若有），图表仍用 `value` 且处理 `null`；类型声明更新。
- `infra/apps/tools.py` 的 `_COLUMNS_HELP` / `app_create` / `app_update_schema` / `app_alter_schema` 工具描述加 `decimal`、`scale` 与精确值用字符串的提示。

验收：
- 单测：`tests/unit/apps/test_aggregate.py`、`tests/unit/apps/test_charts.py`、`tests/unit/apps/test_models.py`。
- 断言：`0.1 + 0.2` 的 `value_exact == "0.3"`；`12345678901234567890` 的 sum/min/max 精确；20k 行大数 sum 不因 28 位精度舍入；超大值 `value is None` 且 JSON 合法；负数/零；`avg` 舍入规则；空分组与异常行；`number` 仍返回旧 float 行为且 `value_exact=None`。
- 回退验证：恢复 float 聚合，上述精确断言失败。

### A3. 行查询/排序/导入导出与类型触点

改动：
- `src/octop/infra/apps/service.py`
  - 旧 `GET /rows?sort=` 对 `decimal` 列走 `Decimal` 精确排序（与 `integer` 区分；`number` 保持 float 语义）；不能用 SQL `CAST AS REAL`（`repos/apps.py:735`），加 Python 精确排序回退。
  - `_row_sort_key` / `query_rows_detailed` 的数值排序分支按类型分派；如有必要在 service/repo 增加精确排序回退路径。
  - `import_rows` / `_normalize_rows` / CSV 导出：decimal 值保持规范字符串；导入校验走 `validate_row`。
  - `alter_schema` 改类型到/从 `decimal` 时正确传递/移除 `scale`、重新校验 `default` 并逐行校验；保留未修改列的 `scale`/`default`。
  - `_QUICK_COLUMN_TYPES`（`service.py:750`）按需加入 `decimal`；`viewgen.py:51,291` 的 numeric 列与生成页面数值判断/输入控件识别 `decimal`；确认 `quick_inspect` 推断逻辑不受影响。
- `src/octop/infra/apps/models.py` 的 `parse_csv` / `render_csv`：保持表头/字符串；无需特殊解析（校验在行规范化时完成）。
- `dashboard/src/pages/Apps/CreateMiniAppModal.tsx:72-75,137,306` 及 schema 编辑/表格组件：列类型选项、数值字段判断与输入控件支持 `decimal`（精确值用文本输入或字符串化，避免 number input 丢精度）；同步 i18n 类型标签。
- `src/octop/infra/apps/service.py` 备份/恢复相关路径确认 schema `scale` 与行值原样往返。

验收：
- CSV 往返、备份恢复测试（`tests/unit/apps/...` 或 `tests/integration/test_apps_api.py`）。
- `alter_schema` 转换用例（含 preservation / scale 移除 / default 重校验）；PII 列照常脱敏；快速导入、`viewgen`、前端类型选择用例。
- 旧 GET decimal 排序精确且记录性能基准；无数据库迁移。

### PR-A 回退

无 DB 迁移；回滚代码即可。已写入的 `decimal` 行在旧代码中会被识别为未知类型 `decimal`（若回滚前有生产数据，需产品确认是否允许带 decimal 应用回滚；默认这类 schema 属新能力，回滚前先导出/改类型）。

---

## 4. PR-B —— 查询 DSL v1 + 聚合下推

**目标**：有界声明式查询 DSL、SQL 下推/精确回退、页面/Agent/助手统一语义；旧 GET/SDK 完全兼容。  
**验证主命令**：`uv run pytest tests/unit/apps tests/integration/test_apps_api.py -q`，加 `tests/unit/db -q`。

### B1. DSL 模型与校验模块

新增 `src/octop/infra/apps/query.py`（或放入现有 models 邻域，避免 router 承载业务规则）：
- Pydantic/数据类定义：`FilterNode`（组/叶）、`SortSpec`、`QuerySpec`、`AggregateQuerySpec`（或紧贴 API 的 Pydantic 模型放 router，校验逻辑在 infra）。
- 校验（契约以设计稿 §5.1/§5.2 为准）：
  - 过滤树根节点为第 0 层、最大深度 2；每组 `conditions` 非空（1..8），全树叶条件 ≤ 8；未知字段拒绝；
  - `in` 值 1..50、排序 ≤ 3 列、`fields` 非空且 ≤ 50（无重复/未知/元数据列）、limit 1..500、offset ≥ 0；
  - op 类型白名单；`value` 类型/列存在性校验（含 `is_empty`/`not_empty` 不带 value）；
  - 文本比较语义：trim + Unicode casefold，只有可证明 ASCII 才下推 SQL；`contains` 的 SQL 路径转义 `%`/`_` 并显式 `ESCAPE`；`datetime` naive 按 UTC、带偏移归一 UTC；`number` 数值比较语义写入文档；
  - PII 列禁止出现在 filter/sort/group/metric（调用方 `pii_policy != visible` 时）；旧 `GET /aggregate` 保持严格拒绝，新 DSL 聚合入口传 `pii_policy`；
  - 预算常量集中在 infra（不要在桥/SDK 复制上限）。
- 错误：新增 `APP_QUERY_INVALID`（已确认，映射 400），补 `errors.py` / `ErrorCode`、后端 en/zh、前端 `apiErrors`。

验收：
- 单测覆盖所有非法形态（未知列/未知 op/类型不匹配/超深度/空 conditions/超条件/空 in/重复 fields/`is_empty` 带 value/字段非法）。
- 回退验证：放宽任一预算（如去掉深度限制），对应测试必须失败。

### B2. Repo / Service 查询实现

改动：
- `src/octop/infra/db/repos/apps.py`
  - 扩展 `query_data_rows` 支持结构化过滤/排序/投影的参数（传入已编译的参数化谓词，不接收原始 SQL）；
  - 增加分组/聚合查询方法（或扩展现有模式），SQLite/PG 方言分支集中在 repo；
  - 保持参数绑定、稳定 tie-breaker（`id`）、row_scope/owner 过滤；`contains` 的 LIKE 通配符转义。
- `src/octop/infra/apps/service.py`
  - `query_rows_detailed` 增加新 DSL 入口（或新增 `query_rows_dsl`），旧 `filters/sort` 走原逻辑；
  - 构建下推/精确回退策略：ASCII 文本/布尔/date 可下推；非 ASCII 文本、integer/decimal/datetime 精确求值；旧 GET decimal 排序走 Python 精确回退；调用 repo；
  - `aggregate_rows` 支持 DSL filter 与可选 `pii_policy`（传入新入口的授权决定）；按类型选择下推/Python Decimal；输出 `value_exact`、溢出时 `value=None`、按精确值排序分组；
  - 复用 `_apply_pii`、`_row_owner_filter`、`_validate_pii` 等现有守卫；`fields` 投影不泄露未投影列/PII 到 `rows`/`columns`/`refs`。
- 若需要，给 repo 查询加慢查询日志/metrics（不阻塞）。

验收：
- 单测：各类型 × 各 op × 大小写/Unicode/空值/负数/大数；and/or 组合；投影与 refs/PII；排序稳定；row_scope 只返回本人行；PII 拒绝/脱敏（新旧接口口径分别断言）。
- SQLite/PG 语义对照测试（复用现有双库测试约定；纯语义用例不依赖业务顺序）。
- 回退验证：删除 row_scope 过滤或 PII 拒绝分支，对应测试必须失败。

### B3. HTTP API 与门户白名单

改动 `src/octop/api/routers/apps.py`：
- `POST /api/apps/{app_id}/rows/query`：
  - Pydantic request/response 模型，typed descriptions；返回 `AppRowsResponse`（含 `columns`/`rows`/`row_meta`/`total`/`refs`，投影时 `columns` 与 `rows` 对应）；
  - 授权：`Action.VIEW_ROW` + 表级检查，同 GET /rows；PII policy/row_scope 决策直传 service；
  - 错误详情含非法字段/列/路径信息；`APP_QUERY_INVALID` 映射 400。
- `POST /api/apps/{app_id}/aggregate/query`：
  - 请求体 `{table, filter?, group_by?, metric?, agg, limit}`；授权 `Action.AGGREGATE`；返回 `AggregateResponse`（含 `value_exact`，`value` 可空）。
- 旧 `GET /rows`、`GET /aggregate` 不改行为；OpenAPI 文档写清楚新旧接口关系、预算限制、`value`/`value_exact` 语义与 PII 口径差异。
- **只读门户**：更新 `src/octop/infra/auth/apps_portal_access.py`（并核对 `api/deps.py` 的 `_apps_scope_allows`），显式放行只读 `POST /rows/query` 与 `POST /aggregate/query`，继续拒绝 `POST /rows/batch` 及其他写请求；补门户允许/拒绝测试。

验收：
- `tests/integration/test_apps_api.py` 新增接口用例：200/400/403/422/404、PII/row_scope、旧接口回归不变、OpenAPI schema 存在。
- 门户会话（`scope=apps`）测试：`POST /rows/query` / `POST /aggregate/query` 允许，`POST /rows/batch` 拒绝。
- `docs/api.md` / OpenAPI 描述检查（/api/docs 可读）。

### B4. 页面 SDK / 桥 / 前端

改动：
- `dashboard/src/components/MiniAppFrame/sdk.ts`：`listRows` / `aggregate` 参数扩展，保留 `filters`/`sort` 旧参数；`rows` bridge 请求参数增加 `filter`/`fields`/`sortList`（或明确命名，与 `bridge.ts` 对齐）；`aggregate` 参数增加 `filter`；
- `dashboard/src/components/MiniAppFrame/bridge.ts`：`BridgeParams` 类型扩展；`KNOWN_METHODS` 不变（复用 `rows`/`aggregate`）；
- `dashboard/src/components/MiniAppFrame/capabilities.ts`：无需新增能力（仍 `data.read`），补测试确认；
- 两个宿主 handler：`MiniAppFrame/index.tsx` 与 `pages/Apps/Detail.tsx` 都转发新参数；**Detail.tsx 当前没有 `aggregate` 分支（`:453-565`），需先补齐 aggregate handler**，并考虑抽公共转发函数或加双宿主一致性测试；
- `dashboard/src/api/modules/apps.ts`（及类型定义）：新增/扩展 `rowsQuery`、`aggregateQuery` 调用与类型；旧 `rows`/`aggregate` 保持兼容；聚合类型更新 `value: number | null` 与 `value_exact?: string | null`。

验收：
- vitest：`bridge.test.ts`、`capabilities.test.ts`、`index.test.tsx`、`Detail` 相关测试；
- 模拟 bridge 发送新 filter，宿主转到新端点；`data.read` 缺失被拒；门户只读模式可查询但拒绝写；
- 旧 `filters`/`sort` 字符串请求仍走旧行为（回归测试）。

### B5. Agent / 助手 / AI 任务接入

改动：
- `src/octop/infra/apps/tools.py`：
  - `app_read_data` 增加可选 `filter` / `sort` / `fields`（复用 DSL 校验/PII/行级权限）；`_COLUMNS_HELP` 保持兼容；
  - 新增 `app_aggregate`（只读，`risk=read`，`group=data`），调用 service DSL 聚合；工具描述注明 PII/`value_exact` 语义；
  - 更新 `APP_TOOL_NAMES`、注册表、工具描述。
- `src/octop/infra/apps/tool_policy.py`：登记 `app_aggregate` 的 risk/category。
- `src/octop/infra/apps/assistant.py` / `task_types.py`：确保内部 `query_rows`/`aggregate` 工具接受同一 DSL 结构（如需调整 schema，保持工具名与 `allowed_tools` 不变）；结合 PR-A 的精确聚合；`assistant.py` 的 `query_rows`/`table_digest` 走同一校验层。
- `src/octop/infra/agents/experts/library/light-apps/AGENTS.md`：补充 DSL 示例/预算/禁止原始 SQL 说明。

验收：
- 单测/集成：Agent 工具按 ACL/PII 拒绝；`app_aggregate` 通过注册表/策略测试；助手工具循环测试；`table_digest` 任务测试；如 MCP 暴露 app 工具，补相关用例。
- 回退验证：去掉 `app_aggregate` 的权限校验测试应失败。

### B6. 性能基准

- 在现有 benchmark 方式上增加可重复脚本/基准用例（2 万行，SQLite；如环境支持验证 PG 语义）；分开记录：
  - 下推型过滤/排序（目标 ≤ 50ms p50，沿用现有口径）；
  - decimal/integer/datetime 精确回退路径、旧 GET decimal 排序耗时（不套用 50ms 目标，给出可接受阈值与慢查询记录）；
  - 聚合（count/group、number、decimal）耗时。
- 结果写入本计划或设计稿 §5.5；若超过目标且不满足产品预期，不在 PR-B 内引入迁移，转 P2 物化方案立项。

---

## 5. PR-C —— 原子批量写入与幂等账本

**目标**：同一应用内多行/跨表一次性原子写；幂等重试；页面/Agent 双入口。  
**验证主命令**：`uv run pytest tests/unit/apps tests/integration/test_apps_api.py tests/unit/db -q`。

### C0. 事务与校验基础重构（先于批写）

改动：
- `src/octop/infra/db/repos/apps.py`：抽出接收 `conn` 的行操作与校验 helper（`_append_row_conn` / `_update_row_conn` / `_delete_row_conn`、事务内引用存在性/反向引用查询、`schema_version` 读取），保持现有单行方法外部行为/事务语义不变，避免复制 SQL。
- `src/octop/infra/apps/service.py`：把 `_check_transition`、reference 校验、`_inbound_references` 等整理成可在事务内调用的 `conn` 级核心（纯函数 + conn 查询）；**禁止在 `with self._db.transaction()` 内再开嵌套事务**（`SqlitePool` 单共享连接会报错）或在事务内 `await` 异步 workspace 操作；PG 事务内必须走同一连接读取，不能依赖 `PostgresPool` 另取连接。
- 明确单行写入也在事务内校验 `schema_version`/表存在性（与 D1 共用 helper；D1 完成 `FOR SHARE`/`FOR UPDATE` 锁升级；SQLite 与 PG 均覆盖）；`_emit_row_event` 补 conn 级写入 helper 供事务内使用。
- 单行写入路径不回归：失败注入/并发/历史/entity hook 既有测试保持绿。

验收：
- `uv run pytest tests/unit/apps tests/unit/db tests/integration/test_apps_api.py -q` 回归通过。
- 断言 SQLite 下事务内无嵌套 `BEGIN`（用测试捕获）；PG 路径可在同一事务内看到批内前序写入。

### C1. 迁移与账本 Repo

改动：
- 新增迁移对（编号 `M+1`）：
  - `light_app_batch_operations` DDL 按设计稿 §6.5；SQLite `AUTOINCREMENT` / PG `GENERATED BY DEFAULT AS IDENTITY`；
  - 唯一部分索引 `(app_id, actor_user_id, idempotency_key) WHERE idempotency_key <> ''`；
  - `migrate.py` 幂等 ensure helper；
  - 更新**全仓**所有 schema 版本断言至 `M+1`（当前 `== 62` 约 17 个测试文件、34 处；优先抽共享常量后统一替换，不限于 `test_db_pool.py`）。
- 新增 repo（如 `src/octop/infra/db/repos/app_batch_operations.py`）：
  - `get_by_idem(app_id, actor_user_id, key)`、`insert_success(conn, ...)`、`delete_expired(now)`；
  - `LightAppBatchOperationRow` 映射；
  - 账本记录与批量业务写**共用同一 conn/事务**（由 `LightAppRepo` 批写方法在事务末尾写入），`result_json` **只存最小结果元数据，不含行值/PII**；
  - 唯一冲突异常处理（SQLite `IntegrityError` / PG `UniqueViolation`；PG 需回滚已中止事务后再读取已有记录）。
- `tests/unit/db` 增加迁移与索引/约束测试；全新 SQLite/PG 与旧库升级路径验证。

验收：
- 迁移测试通过；全仓版本断言更新正确；migrate.py helper 对跳过版本的库可自愈（按现有测试模式）。

### C2. Repo 批写事务

改动 `src/octop/infra/db/repos/apps.py`：
- 复用 C0 的 conn 内 helper；新增 `apply_row_batch(app_id, operations, *, actor_user_id, history_actor, source, idempotency_key, args_hash, batch_id, schema_versions, ...)`：
  - 单个 `with self._db.transaction() as conn:` 内按固定顺序（PG 按 `table_key` 升序）锁定/校验表元数据与 `schema_version`，再按操作列表顺序执行 append/update/delete；
  - 事务内校验：CAS `expected_version`、状态机（基于当前旧值）、reference（目标可为同批前序 append 创建的行）、**delete 的 `_inbound_references` 反向引用检查**（按操作顺序判定，允许先删子行再删父行）、`row_scope` 所有权、行数/字节上限；任何失败抛错回滚，错误 `details` 带 `operation_index`；
  - 支持 `append` 可选客户端 `row_id`（校验格式/唯一性），拒绝批内重复 `row_id` / `client_request_id`，并处理应用级 `client_request_id` 唯一索引冲突；
  - 更新表/应用计数、`data_version`、行历史、entity hook（同一 `conn`）；
  - 事务内用 conn helper 写入触发的收件箱事件（仅实际生效的 append/update，按顺序）；回滚则无事件；
  - 事务末尾插入 `light_app_batch_operations` 最小结果记录；并发同 key 的唯一索引冲突在事务外按“已有结果/冲突”处理（service 层决定重放或 409）。
- 保证 `light_app_tables`/`light_app_rows` 的现有统计逻辑一致；SQLite busy timeout 失败映射为可重试冲突。

验收：
- 单测（repo 层，跨 SQLite/PG 若环境支持）：全成功、后半失败全回滚、CAS 冲突全回滚、同 key 重放、同 key 不同 args 冲突、批内 `row_id` 引用成功、批内重复冲突、反向引用拒绝与先删子后删父成功、事件随事务回滚消失、统计/历史/entity hook 正确。
- 回退验证：把批写改回逐条独立事务，回滚断言测试必须失败。

### C3. Service 批写与幂等

改动 `src/octop/infra/apps/service.py`：
- 新增 `mutate_rows_batch(row, operations, *, actor_user_id, viewer_user_id, include_all_rows, source="manual")`：
  - 参数格式校验（操作数、payload 大小、表存在、op 类型、必填字段、批内 `row_id`/`client_request_id` 重复；预算常量放 infra）；
  - 事务前预校验仅作快速失败（schema 含 PR-A decimal、PII、预算等）；**权威校验（状态机/引用/反向引用/所有权/CAS/schema_version）由 repo 在事务内执行**（见 C0/C2），避免并发穿透；
  - 按 actor 做每操作权限/`row_scope`/PII 决策；平台管理员跨 owner 操作按现有 `audit_admin_override` 记录；
  - 生成 `args_hash`（规范化 operations JSON，包含 table/row_id/expected_version/client_request_id/可选 row_id，不含 idempotency_key）；
  - 调 repo `apply_row_batch`；返回 `batch_id / results / replayed`；
  - 幂等：命中同 key 同 args → 返回结果且 `replayed=true`（**按当前权限重新读取/脱敏 `row`，不重新触发事件/history/entity hook/`_after_write`**）；同 key 不同 args → `APP_CONFLICT`；过期账本清理，过期后同 key 会重新执行；
  - 提交后：调用 `_after_write` 一次（失败只告警）；事件已在事务内写入。
- 说明：不新增独立事务会话；不调用 extension/HTTP；不修改 schema。

验收：
- 单测覆盖：混合 append/update/delete 跨两表；append 带 `row_id` 后同批引用；100 操作上限/1MB 上限；状态机非法转移回滚；引用/反向引用失败回滚；PII 未标记拒绝；`row_scope=user` 他人行不可见；历史 actor 正确；entity hook 在事务内；事件在事务内且回滚/重放不重复；账本不保存行值（含 PII 场景断言存储内容）；权限降级后重放被脱敏/拒绝。
- 回退验证：去掉全批回滚/幂等检查/事务内反向引用检查，对应测试失败。

### C4. HTTP API 与权限

改动 `src/octop/api/routers/apps.py`：
- `POST /api/apps/{app_id}/rows/batch`：
  - Pydantic `BatchMutationRequest` / `BatchOperation`（typed、description、操作数/大小限制、`row_id` 可选）；
  - 逐操作授权：append→`Action.CREATE_ROW`、update→`Action.UPDATE_ROW`、delete→`Action.DELETE_ROW`（先按表做静态授权，`row_scope`/`include_all_rows` 传入 service 在事务内校验；多次 `_authorize` 需避免重复查询导致 TOCTOU 判断）；
  - 响应 `BatchMutationResponse`；OpenAPI description 写明事务/幂等/批内引用/无跨应用/无外部调用、错误 `operation_index`；
  - 门户/公开只读：`apps_portal_access.py` 继续拒绝 `POST /rows/batch`；
  - 审计 `light_app.batch`（actor、app、batch_id、op count、replayed；不写敏感值）；管理员跨 owner 走 override 审计。
- 复用现有错误：`APP_CONFLICT`、`APP_ROW_NOT_FOUND`、`APP_ROW_INVALID`、`APP_FORBIDDEN`、`APP_LIMIT_EXCEEDED`；错误 `details` 带 `operation_index`；新增错误码仅在确有必要时加并同步 i18n。

验收：
- 集成测试：成功/回滚/CAS/幂等重放/同 key 不同参数 409/权限 403/row_scope 404/公开只读与门户拒绝 batch/批内 row_id 引用/错误 index；审计写入。
- `/api/docs` 模型可读。

### C5. 页面 SDK / 桥 / 前端

改动：
- `dashboard/src/components/MiniAppFrame/capabilities.ts`：`METHOD_CAPABILITY.batch = CAP.DATA_WRITE`；
- `bridge.ts`：`KNOWN_METHODS` 加 `batch`，`BridgeParams` 加 `operations`/`idempotencyKey`；
- `sdk.ts`：新增 `octopApp.batch(operations, options)`，默认生成 `idempotencyKey`（同 `service().invoke` 风格），调用 `call("batch", ...)`；超时可用 60s；更新 `_HTML_HELP` 的 SDK 文档；
- 两个宿主：`MiniAppFrame/index.tsx` 与 `pages/Apps/Detail.tsx` 增加 `method === "batch"` 分支，调用 `appsApi.batchRows(appId, ...)`；Detail 宿主原有 `updateMany` 与 `aggregate` 缺口一并核对/补齐（见 B4）；
- `dashboard/src/api/modules/apps.ts`（或对应模块）：`batchRows` 类型与请求封装；
- 页面测试：bridge capability、双宿主 handler 转发、SDK 参数/idempotency 生成、门户只读拒绝、旧方法回归。

验收：
- `cd dashboard && npx vitest run src/components/MiniAppFrame` 及相关测试通过；`npx tsc -b` 通过。
- 回退验证：移除 `batch` 映射，对应权限测试失败。

### C6. Agent 工具 `app_batch_rows`

改动：
- `src/octop/infra/apps/tools.py`：注册 `app_batch_rows`（`risk=sensitive`，`group=data`），参数含 `operations`（含可选 `row_id`）与 `idempotency_key`，复用 service 批写；
- `src/octop/infra/apps/tool_policy.py`：风险/分组 + 加入 `APP_HITL_TOOL_NAMES`（**整工具强制 HITL**，已确认）；
- 工具描述明确“全批原子/失败回滚/删除操作不可逆/最多 100 操作/批内可带 row_id/update 为完整行替换/错误含 operation_index”；更新 `APP_TOOL_NAMES`；
- 相关测试（工具注册表、HITL 集合、权限、行为）。

验收：
- 工具注册表/策略测试通过；HITL 强制断言；按 ACL/row_scope 拒绝；行为与错误定位测试；回退验证（移出 HITL 集合测试失败）。

---

## 6. PR-D —— DDL 收口：原子 schema 变更、删表、列默认值

**目标**：修复 `alter_schema` 原子性/跨 worker 风险；补 `drop_table` 与列 `default`。  
**验证主命令**：`uv run pytest tests/unit/apps tests/integration/test_apps_api.py -q`。

### D1. `alter_schema` 单事务 + CAS + 跨 worker 锁

改动：
- `src/octop/infra/db/repos/apps.py`
  - 新增 `apply_schema_change(app_id, table_key, *, expected_schema_version, schema_json, ...)`：
    - 单 `transaction()` 内完成：锁 `light_app_tables` 行（PG `SELECT ... FOR UPDATE`；SQLite 依赖 `BEGIN IMMEDIATE` 全局写锁）、校验 `schema_version == expected_schema_version`（否则 `APP_CONFLICT`）、**在事务内重新读取该表全部当前行**，按新 schema 校验/规范化（含事务内 reference 校验；引用目标 row_id 集合用同一 `conn` 读取），全部通过后一次性更新 schema/version、rewrite rows、更新 `data_bytes`/`data_version`/`updated_at`、refresh app totals；
    - **不得使用 service 事务前预校验得到的 `rows_rewrite` 直接写入**（行写入不增加 `schema_version`，预校验后的并发新行会绕过 CAS）；校验失败回滚并返回原有逐行错误信息；
    - 复用现有 `rewrite`/`_refresh_app_totals_conn` 逻辑，避免两套 SQL。
  - 行写入事务（单行/批量）在事务内校验表存在且 `schema_version` 未变；PG 对 `light_app_tables` 对应行取 `FOR SHARE`（与 schema 变更/删表的 `FOR UPDATE` 互斥），SQLite 依赖 `BEGIN IMMEDIATE` 并在事务内复核。多表操作按 `table_key` 升序加锁，避免死锁。
  - SQLite 重写 20k 行可能超过默认 busy timeout：调高 busy timeout 或把锁等待失败映射为可重试错误（与 C0/C2 共用）。
- `src/octop/infra/apps/service.py`
  - `alter_schema` / `add_columns` 改为调用新 repo 方法；workspace 镜像在提交后 best-effort 刷新；
  - 保留现有“任一行不满足则整体拒绝”的错误语义（校验在事务内执行）和 HITL/权限入口；
  - `alter_schema` 的 payload 保留未修改列的 `scale`/`default`，类型变更时校验/清理并在描述中提示精度风险。

验收：
- 失败注入测试（rewrite 中抛错）→ schema 与行保持旧状态（无部分写入）；
- 双服务实例/双线程并发：一边 alter schema，一边 append/update → 要么在旧 schema 前完成并成功，要么得到冲突重试，不得写入旧 schema 不允许的数据；特别覆盖“预校验后、事务前新写入行”场景；
- 并发“drop_table + 写行”无孤儿行；
- 回退验证：改回两个独立事务或复用事务前 `rows_rewrite`，对应测试必须失败。

### D2. `drop_table`

改动：
- 权限：新增仅 owner 的 Action（**不要复用会放行 `edit_structure` 的 `Action.MANAGE_STRUCTURE`**）；平台 admin 走现有 override + 审计。
- 服务层 `drop_table(row, table_key, *, actor_user_id)`：
  - 守卫：owner/admin、`table_key != "main"`、确认参数完全匹配、无入向 `reference`、无任何 `light_app_sources`（含 disabled）指向该表、无 ingress 订阅 mapping（`external_subscriptions.mapping_json` 中 `mode=app.import` 的 `mapping.table`）引用该表、无活跃公开发布快照包含该表（`light_app_publications.tables_snapshot_json`；旧版无快照则检查 `public_visible`）；
  - 单事务（校验 schema_version/表行锁）清理 `light_app_tables` 行、`light_app_rows`、`light_app_row_history`、**`entity_bindings`（独立表按 app_id/table_key 删除）**、表/app 统计与 `data_version`、manifest；返回 `{table_key, deleted_rows, deleted_history_rows, deleted_entity_bindings}`；
  - 提交后 best-effort 删除 workspace 镜像文件；审计 `light_app.table.drop`（含计数，命名与现有约定对齐）；
  - 不删除审计日志、历史 AI 任务记录（`light_app_tasks` 带 `table_key`，提示后续可能报 table not found）、Entity Center 既有实体（返回/工具结果需明确“实体保留、仅移除本表绑定”；其他表 `entity_ref` 不阻断）。
- HTTP：`DELETE /api/apps/{app_id}/tables/{table_key}`（query/body `confirm`）；OpenAPI typed；错误码复用 `APP_FORBIDDEN` / `APP_ROW_IN_USE` / `APP_SCHEMA_INVALID` / `APP_CONFLICT` 等；门户/公开只读仍拒绝非 GET。
- Agent 工具：`app_delete_table`（或 `app_drop_table`），`risk=sensitive`，加入 `APP_HITL_TOOL_NAMES`；描述强调不可逆、实体保留、历史任务说明。
- 前端/数据面板：如需入口，仅 owner/admin 可见并要求输入表名确认（若本 PR 不排 UI，至少在 API 文档标注；遵循“不扩范围”原则可拆出后续 UI PR）。

验收：
- 权限矩阵（owner/admin/edit_structure/view）、main 拒绝、确认不匹配拒绝、引用拒绝、source（含禁用）/ingress 订阅 mapping/发布快照守卫、entity_bindings 清理与实体保留、统计/审计、备份恢复回归。
- 回退验证：移除任一守卫或 `entity_bindings` 清理，对应测试失败。

### D3. 列默认值

改动：
- `src/octop/infra/apps/models.py`
  - `Column` 加 `default: str | None`；`to_dict` 按需输出；允许的列类型见设计稿 §7.3；PII/引用列拒绝；空字符串不允许作为默认值；
  - `_parse_column` 校验 `default`（走 `_normalize_value` 同规则，enum/decimal（含 scale）/日期等）；
  - `validate_row`：仅当列 key 缺失或为 `None` 时使用 default；显式 `""` 保持空；
  - `extend_schema` / `alter_schema` 保留并维护 `default`（以及 `scale`）；`alter_schema` 标 PII 或改类型时重新校验，非法则拒绝。
- `src/octop/infra/apps/service.py`
  - `add_columns` 对已有行：带 `default` 的列在 D1 事务协议内回填所有当前行，允许 `required + default` 的追加；
  - `_read_schema` / `_persist_schema` / 备份恢复兼容新字段；
  - CSV 导入：CSV 每列都有单元格，空单元格仍是显式空；**映射导入缺失列会触发默认值**，补测试与文档；`updateRow`/批写完整行替换缺失 key 取默认值，同步更新工具描述/SDK 文档中 “missing columns become empty”。
- `tools.py` 的 `_COLUMNS_HELP`/schema 工具描述补 `default` 约束。

验收：
- 单测：各类型 default 规范化/非法值拒绝（含空串、PII、reference/entity_ref）；缺失 vs `None` vs 显式空；add_columns 回填（含并发写入行）；required+default 允许；alter_schema 保留/重校验；备份/恢复、CSV 与映射导入行为回归。
- 回退验证：把 default 应用逻辑改回“空值也覆盖”，显式清空测试失败。

---

## 7. 跨 PR 验证矩阵

| 维度 | 覆盖要求 | 命令/位置 |
|---|---|---|
| 单元/行为 | decimal、DSL、batch、DDL 核心行为；回退验证锚点 | `uv run pytest tests/unit/apps -q` |
| API 集成 | 新端点、权限、PII/row_scope、门户只读白名单、旧接口回归、错误码 | `uv run pytest tests/integration/test_apps_api.py -q` |
| DB/迁移 | 双库 SQL、迁移对/幂等 helper、**全仓**版本断言、事务回滚/并发、孤儿行 | `uv run pytest tests/unit/db -q` |
| 页面桥/前端 | 双宿主 handler（含 Detail aggregate 补齐）、能力位、SDK 方法、旧参数兼容 | `cd dashboard && npx vitest run src/components/MiniAppFrame`；`npx tsc -b` |
| i18n | 新错误码/文案 key 对齐 | `uv run pytest tests/unit/i18n -q` |
| Agent 工具 | 注册表、风险/HITL、权限、助手/任务工具 | `uv run pytest tests/unit/apps tests/unit/agents -q`（按现有用例位置） |
| 性能 | 2 万行下推 vs 精确回退分开基准，结果写回设计稿/计划 | benchmark 脚本/记录 |
| 跨平台 | Windows CI；POSIX-only 用例按 `posix_only` 标记 | CI |

**合并前门槛**：对应 PR 的定向测试 + `make all` 全绿；涉及 dashboard 跑 `npx tsc -b` 与相关 vitest；涉及迁移跑 `tests/unit/db`；不跳过 pre-commit（除非明确紧急流程）。手工验收：创建含 decimal 的应用 → 页面用 DSL 筛选排序（含门户只读会话）→ 页面 batch 批内引用/失败回滚/成功提交/同 key 重放 → 改列/drop table 守卫与 entity_bindings 清理验证 → 检查 `/api/docs`。

---

## 8. 风险与回滚

| 风险 | 缓解 | 回滚 |
|---|---|---|
| `Decimal` 默认 28 位上下文造成隐式舍入 | 所有聚合显式 `localcontext`，精度按输入有效位数 + scale + 行数量级动态计算；空分组/异常行已定义；补大数/高精度测试 | 代码回滚；数据仍是十进制字符串 |
| `decimal` 超大指数输入造成展开 DoS / `value` 溢出 | 格式化前 `as_tuple()` 检查指数与长度；精确值超 float 范围时 `value=null`；`1e999999` 与溢出 JSON 测试 | 代码回滚；数据仍是十进制字符串 |
| SQLite/PG 查询语义分叉 | 共享语义测试矩阵；仅 ASCII/可证明等价才下推 SQL（LIKE 转义）；非 ASCII/复杂谓词 Python 精确求值 | 关闭下推走 Python 路径（如需要可加内部开关，非公开 API） |
| 旧 HTML/SDK 回归 / 门户 403 | 旧 GET/SDK 参数完全保留；门户白名单放行只读 query POST、拒绝 batch；集成回归与门户测试 | 新端点/字段均可退回旧路径 |
| 批写长事务/锁竞争 / 嵌套事务失败 | 100 操作/1MB 硬上限；只在同 app 内；conn-scoped helper 禁止嵌套事务；PG 固定表锁顺序；SQLite busy timeout 映射重试 | 回滚代码；新增账本表可保留（旧代码忽略） |
| 同幂等键并发批写 | 唯一索引 + 单事务；冲突映射 409/重放；方言异常回滚后读取；并发测试 | 同上 |
| 账本复制 PII / 重放权限漂移 | `result_json` 只存最小元数据；重放按当前权限重新读取/脱敏；7 天 TTL 清理 | 回滚代码；账本表可保留但无行值 |
| 批写事件在提交后丢失 / 提交后 500 | 收件箱事件与批写同事务写入；重放不重复；回滚无事件 | 代码回滚 |
| 批内跨表引用缺失 | `append` 支持可选客户端 `row_id`；事务内 reference 校验；批内重复/冲突拒绝 | 代码回滚 |
| schema 变更跨 worker 窗口 / 预校验后新行 | 事务内重读并校验/重写行；行写在事务内取 `FOR SHARE`/校验 schema_version/表存在；双实例并发与失败注入测试 | 代码回滚；失败时无中间态 |
| `drop_table` 误操作 / 残留绑定 | owner-only Action + 确认串 + HITL + 引用/source（含禁用）/ingress 订阅 mapping/发布快照守卫 + 清理 `entity_bindings` + 审计 + 备份建议 | 从审计/备份恢复（设计上不可逆，需谨慎） |
| 迁移编号与上游冲突 / 版本断言遗漏 | 开工前核对最大迁移号；按 AGENTS.md 折叠/重编号；收敛共享 `SCHEMA_VERSION` 常量并同步全仓 17 个测试文件 | 迁移为新增表，旧代码可运行 |
| 前端双宿主遗漏 | 清单列明 `MiniAppFrame/index.tsx` 与 `pages/Apps/Detail.tsx`；补 Detail 缺失的 `aggregate` 分支；双宿主一致性测试 | 代码回滚 |

**部署顺序建议**：PR-C 迁移是加法表，先部署迁移/代码（启动迁移），再前端发布页面 SDK/桥；其余 PR 无迁移，可独立发布。

---

## 9. 开工前确认项（已确认，对应设计稿 §10）

2026-12-21 已按评审建议确认并回写设计稿 §9/§10：

1. `decimal.avg`：`max(scale, 6)` 位、`ROUND_HALF_UP`；v1 不新增 `avg_scale`。
2. 新错误码：采用 `APP_QUERY_INVALID`（400），同步 i18n 与前端 `apiErrors`。
3. `drop_table`：仅 owner/admin（新增 owner-only Action），不开放 `edit_structure`。
4. `app_batch_rows`：整工具强制 HITL（加入 `APP_HITL_TOOL_NAMES`）。
5. 批写账本：TTL 7 天 + 写入时机会式清理；过期后同 key 会重新执行。
6. `fields` 投影：PR-B DSL v1 同步上线。
7. 门户只读会话：白名单放行只读 `POST /rows/query`、`POST /aggregate/query`，继续拒绝 batch。
8. 批写幂等响应：账本只存最小元数据；重放按当前权限/PII 策略重新读取/脱敏。
9. 批内跨表引用：`append` 支持可选客户端 `row_id`（格式/唯一性校验），拒绝批内重复/冲突。
10. 事务与校验模型：权威校验在同一 DB 事务内用 `conn` helper 执行；事件同事务写入；行写入事务内校验 schema_version/表存在。

后续若产品调整上述结论，需同步修改设计稿 §9/§10 与本计划。
