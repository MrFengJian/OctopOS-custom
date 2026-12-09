# MiniApp 功能与架构（完整版）

> 快照：2026-12-09，分支 `feature/interior-design-miniapp`，schema **v56**。
>
> 本文是 MiniApp 的**完整功能与架构参考**：定位、功能全景、系统分层、运行时、数据、权限、动作/产物/事件、接口、关键流程、安全、运维与演进。
>
> 阅读顺序：
> - 产品取舍与路线图：[MiniApp 产品定位与路线图](./miniapp-product-plan.md)
> - 当前实现快照与模块索引：[MiniApp 功能与架构现状](./miniapp-overview.md)
> - 定位/功能/接口/引擎总纲：[MiniApp 平台蓝图](./miniapp-blueprint.md)
> - 跨端渲染与 3D 细节：[MiniApp 引擎升级方案与落地计划](./miniapp-engine-upgrade-plan.md)
>
> 标记约定：**✅ 已落地；◐ 部分落地；⛔ 未落地/规划**。
>
> 演示版：[MiniApp 最新全景 HTML PPT](./slides/miniapp-latest.html)。

---

## 1. 定位与边界

### 1.1 一句话

**MiniApp = 平台内置的「零后端轻应用运行时」：把一份结构化数据，变成一个能被人直接使用、能嵌进任何宿主、能被 Agent 生成和更新的小应用。**

### 1.2 五个支柱

| 支柱 | 含义 | 守住了什么 |
|---|---|---|
| **零后端** | 表、行、权限、审计、发布、备份由平台提供 | 集成成本 = 一份 HTML + 一张表 |
| **可嵌入** | 沙箱 iframe + `octopApp` SDK + 能力清单 | 看板 / 聊天 / 桌面 / 公开页共用一套渲染与权限 |
| **受控** | 页面无 JWT、无网络；外部 I/O 宿主代调 | 可对外分享而不泄露凭据 |
| **双表面** | 同一个 App Contract 同时服务人和 Agent | 页面和 Chat 不是两套逻辑 |
| **可演进** | 版本、观测、产物、动作让 Agent 能持续修改 | 从一次性交付变成可运营应用 |

### 1.3 与相邻形态的分工

| 形态 | 用它做什么 | 什么不做 |
|---|---|---|
| **MiniApp** | 单表/少表数据的界面；轻填报；轻看板；审核/审片；聊天内摘要卡 | 多步流程、逐帧剪辑、重 BI、多页 |
| **插件 UI**（`plugin.yaml` 的 `ui.entry`） | 嵌在 Dashboard 聊天流里的业务卡片 | 多页应用；沙箱外前端逻辑 |
| **React 页面** | 多页应用；时间轴/多轨剪辑；重 BI 钻取 | 免登录嵌入场景 |
| **原生表 + cron/events** | 权威业务数据；定时任务；跨系统编排 | 面向人的交互界面 |
| **聊天卡片（`octop_ui` renderer）** | 对话流里的即时结果 | 需要持续状态的应用 |

判据：**要「嵌到别处、免登录、单表或少表、读多写少」→ MiniApp；要「多页、重交互、逐帧剪辑」→ React；要「权威数据与编排」→ 原生表 + cron/events。**

### 1.4 非目标

| 非目标 | 理由 |
|---|---|
| 不是业务流程引擎 | 审批/编排属于 `infra/cron`、`infra/events`、Teams；MiniApp 只承载结果 |
| 不是 BI / 报表工具 | 无跨表 join、无钻取、无复杂筛选；表格是投影层 |
| 不是通用富媒体运行时 | 素材以图片/文档/平台托管媒体为主；不做逐帧剪辑 |
| 不是多页面前端 | 一个应用一份 HTML，无路由；多视图靠页内 JS |
| 不是低代码平台 | 不提供任意服务端 JS；声明式规则 + 最小 action 层 |
| 不是原生小程序运行时 | 无每应用进程、无服务端执行页面代码、无自定义域名 |
| 不是权威业务数据源 | 核心交易仍落原生表；MiniApp 是展示与装配层 |
| 不是支付/广告/直播平台 | 这些是微信生态能力，不是自托管内部平台的系统底座 |

### 1.5 适用判断

| 判断项 | 适合 | 不适合 |
|---|---|---|
| 数据形态 | 1–12 张表，单表 ≤2 万行 / 5MB | 高频交易、超大宽表、跨库事务 |
| 读写比例 | 读多写少；批量导入/人工维护/事件写入 | 高并发写入、强一致账务 |
| 交付形态 | 台账、看板、进度板、只读页面、审核台 | 复杂审批流、实时协同编辑 |
| 用户 | 平台成员 / 协作者 / 受邀 guest / IM 绑定用户 | 匿名公开填报（P3） |
| 迭代方式 | 业务方随改随用，Agent 重写 HTML/场景 | 需要传统前端排期的重交互应用 |

---

## 2. 功能全景

### 2.1 功能矩阵

| 域 | 能力 | 状态 | 说明 |
|---|---|---|---|
| **创建** | Agent 工具创建 | ✅ | `app_create` + `app_write_html` + `app_append_row` |
| 创建 | Excel/CSV 快速模式 | ✅ | 确定性渲染，不走 LLM |
| 创建 | 系统/专家模板 | ✅ | 8 个系统模板 + `app_templates/<id>/` |
| 创建 | 云端市场 | ⛔ | 前端占位 |
| **数据** | 多表、行、CAS、幂等 | ✅ | 12 表/应用、2 万行/表 |
| 数据 | 导入/导出/备份恢复 | ✅ | CSV/Excel/JSON、zip v3、预检 |
| 数据 | 引用列、聚合、查询下推 | ✅ | `reference`、`aggregate`、SQL JSON 过滤 |
| 数据 | 行级范围 / PII / 历史 | ✅ | `row_scope`、列级+值级 PII、行历史 |
| **界面** | 单文件 HTML + SDK | ✅ | 24 个顶层方法 + `service` 8 个子方法 |
| 界面 | 能力清单 | ✅ | 14 个能力位，13 执行 + 1 预留 |
| 界面 | 双层沙箱 + CSP + WebRTC 冻结 | ✅ | 写入校验 + wrapper + opaque origin |
| 界面 | 2D/2.5D 渲染 | ✅ | HTML/SVG/Canvas；装修页已有轴测 |
| 界面 | 3D / 跨端渲染档位 | ◐ | 响应式已有；档位/3D 见 §5.6 / 引擎升级计划 |
| **协作** | ACL / 协作者 / 交接 / 删除守卫 | ✅ | view / edit_data / edit_structure |
| 协作 | 身份 v3：成员/guest/邀请/加入码 | ✅ | `authorize()`、行级 PII、host policy |
| 协作 | IM 身份绑定 / `/link` | ✅ | `account_key` + `sender_id`、ToolScope |
| **发布** | 只读公开链接 + 快照 | ✅ | token hash、OG/分享图、PII 脱敏、限流 |
| 发布 | 公开看板 | ✅ | share token hash、`/api/public/boards/{token}`、`/p/board/{token}` |
| 发布 | 公开填报/匿名写入 | ⛔ | P3 |
| **AI** | 页面助手（只读工具 + 图表） | ✅ | SSE、历史、引用行 |
| AI | 一次性文本生成 | ✅ | `ai.generate`、owner 额度 |
| AI | AI 任务（3 类） | ✅ | `summarize_row` / `table_digest` / `pre_review` |
| AI | 按应用选择模型 | ⛔ | 固定 owning agent 默认模型 |
| AI | 任务流式进度/视觉/音频 | ◐ | 轮询 `getTask`；多模态待补 |
| **集成** | 工作区/连接器数据源 | ✅ | 手动/定时、游标、退避 |
| 集成 | 只读外部服务 | ✅ | 连接器工具、URL 前缀、TTL 缓存 |
| 集成 | 扩展写服务（`provider=extension`） | ✅ | 幂等账本、两阶段确认、分片上传、媒体代理 |
| 集成 | 入站入口 / 出站 Webhook | ✅ | app-owned ingress、HMAC、outbox 重试 |
| 集成 | 应用级调度 | ◐ | `sync_source` / `snapshot_publication`；`run_agent` 待做 |
| **事件** | 事件收件箱 / 触发器 | ✅ | `light_app_events`、`on_create/on_update` |
| 事件 | 事件 → Agent 任务 | ⛔ | 规划中 |
| **看板/桌面** | 个人多 Board | ✅ | 12 列、CAS、锁定、撤销、全屏 |
| 看板/桌面 | AgentOS 桌面 | ✅ | 窗口、Dock、Mission Control、通知中心 |
| **IM** | `app_share_link` / `app_open` 降级 | ✅ | 纯文本、封面、单轮预算 |
| IM | 一次性认证链接 / 绑定 | ✅ | app-scoped JWT、`/bind`、`/link` |
| **产物/媒体** | 图片 assets / 扩展上传 / 视频代理 | ◐ | 通用 Artifact/Media Service 未做 |
| 产物/媒体 | 文件/语音/视频/3D 统一管理 | ⛔ | 规划中，见 §9 |
| **安全/运维** | 沙箱、PII、审计、指标、限流 | ✅ | 每进程限流；同 renderer 风险已知 |
| 安全/运维 | 页面 JS 错误 / per-app analytics | ⛔ | 规划中 |
| **开发者** | 专家 AGENTS.md、模板、SDK | ◐ | 无 TS 类型、组件库、scene 校验器 |

### 2.2 关键数字

- 49 个 `app_*` Agent 工具；约 164 个 MiniApp 相关 HTTP 路由。
- 页面 SDK 24 个顶层方法；`service(name)` 8 个子方法；另有 `device` / `viewport` / `input` / `render` / `artifacts` / `assets` / `scene` / `engine` 命名空间。
- 14 个能力位：13 个执行 + 1 个预留（`schedules.manage`）。
- 8 个系统模板；3 个 AI 任务类型。
- 限额：50 应用/用户、12 表/应用、50 列/表、2 万行/表、5MB/表、2MB HTML、5MB 素材、50MB 扩展上传。

### 2.3 当前强项

- **数据底座**：行级 CAS、幂等、引用列、服务端聚合、查询下推、行历史、备份/恢复 v3。
- **权限与治理**：owner/admin/协作者、行级范围、PII、guest、邀请/加入码、host policy、审计。
- **AI 任务**：`summarize_row` / `table_digest` / `pre_review`，任务状态机 + 通知 + 用量归因。
- **外部集成**：只读服务、扩展写服务、入站/出站 Webhook、应用调度。
- **多宿主**：详情 iframe、聊天侧栏、Board、桌面窗口、公开链接、IM。
- **安全**：写入校验、双层沙箱、CSP、WebRTC 冻结、公开面限流。

### 2.4 明确缺口

| 缺口 | 影响 | 归属 |
|---|---|---|
| App-defined actions | Agent 只能 CRUD/固定任务，不能调用应用业务动作 | 应用模型 |
| Artifact/Media Service | 文件/语音/视频/3D 无法统一进出 | 产物层 |
| 页面 JS 错误 / per-app analytics | Agent 无法闭环修复 | 可观测性 |
| 版本历史 / diff / 灰度 | 只有上一版 HTML，生产治理不足 | 发布治理 |
| 实时 push / event→agent | 5 秒轮询；事件无法触发 Agent | 事件/运行时 |
| 渲染档位 / 3D | 单文件 2MB 放不下引擎；无跨端档位 | 引擎 |
| 公开填报 / Bundle v2 CLI / 外部服务 promote | 分发链路已通，运维与命令行人机接口仍缺 | 路线图 |
| 云端市场 / 插件生态 | 只有模板 + HTTP extension | 生态 |
| 按应用选模型 | AI 固定 owning agent 默认模型 | AI |
| 本地存储 / 离线 | 页面状态只能回写服务端 | UX/运行时 |

---

## 3. 系统上下文

```
┌─────────────┐   ┌─────────────┐   ┌─────────────┐   ┌─────────────┐
│   用户      │   │   Agent     │   │   IM 用户   │   │  公开访问者 │
└──────┬──────┘   └──────┬──────┘   └──────┬──────┘   └──────┬──────┘
       │                 │                 │                 │
       ▼                 ▼                 ▼                 ▼
 Dashboard/Chat     app_* tools       Gateway/IM        /p/{token}
 Board/Desktop      Agent runtime      app_share_link    public API
       │                 │                 │                 │
       └─────────────────┴────────┬────────┴─────────────────┘
                                  ▼
                       ┌─────────────────────┐
                       │   MiniApp Platform  │
                       │ AppService / DB /   │
                       │ Workspace / Events  │
                       └──────┬──────┬───────┘
                              │      │
              ┌───────────────┘      └──────────────┐
              ▼                                     ▼
    External services                     AI runtime / models
    (connectors, extensions,              (assistant, generate,
     webhooks, ingress)                    tasks, 3D jobs)
```

MiniApp 不是平级模块，而是一条**穿透三层**的纵向链路：

```
Dashboard / Chat / Board / Public
        │
        ▼
api/routers/apps.py + 成员/guest/公开面
        │
        ▼
infra/apps/（service / assistant / tasks / integration / scheduler）
        │
        ├──► infra/db/repos/apps.py + 其他 repo
        ├──► HarnessAgent.workspace（app.html / assets / schema）
        └──► infra/events / infra/connectors / AI runtime
```

---

## 4. 分层架构

### 4.1 总分层

| 层 | 位置 | 职责 |
|---|---|---|
| **Surface** | `dashboard/src/`、`cli/` | 工作台、聊天、Board、桌面、公开宿主页、CLI |
| **API** | `src/octop/api/routers/apps.py` 等 | HTTP、认证、SSE/WS、OpenAPI、错误映射 |
| **Domain** | `src/octop/infra/apps/` | 生命周期、数据、权限、发布、AI、集成、调度 |
| **Data** | `src/octop/infra/db/repos/` | 表/行/协作者/发布/服务/事件/任务 SQL |
| **Runtime** | `octop-harness` / `octop-gateway` | Agent 运行时、IM 通道、模型调用 |
| **Storage** | SQLite/PostgreSQL + workspace | 控制面 DB + 文件/对象存储 |

### 4.2 后端模块

| 文件 | 职责 |
|---|---|
| `infra/apps/service.py` | 应用生命周期、ACL、表/行、schema、导入导出、发布、数据源、备份、交接 |
| `infra/apps/models.py` | Schema/Column/行校验、CSV 序列化、HTML 写入校验、外链/导航扫描 |
| `infra/apps/capabilities.py` | 能力目录、解析、校验、默认集 |
| `infra/apps/sandbox.py` | 服务端 CSP、wrapper、WebRTC 冻结、静态 frame 检查 |
| `infra/apps/tools.py` | 49 个 `app_*` LangChain 工具 |
| `infra/apps/tool_policy.py` | 工具风险分级、分组、HITL 集合 |
| `infra/apps/hitl_preflight.py` | 条件审批预检 |
| `infra/apps/integration_ops.py` | 集成诊断/运维工具 |
| `infra/apps/webhooks.py` / `ingress.py` | 出站 Webhook / app-owned 入站入口 |
| `infra/apps/dataset.py` | 内置数据集服务、导出/导入 |
| `infra/apps/limits.py` | 应用 LLM/公开面限流 |
| `infra/apps/assistant.py` / `generation.py` | 只读助手 / 一次性生成 |
| `infra/apps/charts.py` / `aggregate.py` | 图表校验 / 服务端聚合 |
| `infra/apps/pii.py` | PII 检测/脱敏 |
| `infra/apps/inspect.py` / `importer.py` / `viewgen.py` | Excel/CSV 检查、导入、快速渲染 |
| `infra/apps/templates.py` | 系统模板注册表 |
| `infra/apps/preview.py` | 封面 SVG 校验 |
| `infra/apps/sources.py` | 连接器只读工具调用 |
| `infra/apps/upload_sessions.py` | 扩展服务分片上传 |
| `infra/apps/tasks.py` / `task_runner.py` / `task_types.py` | AI 任务状态机/执行器/类型 |
| `infra/apps/members.py` | 成员、邀请、加入码、guest 生命周期 |
| `infra/apps/access.py` | 授权内核 `authorize()` |
| `infra/apps/host_policy.py` | Agent 级外部参与策略 |
| `infra/apps/im_guard.py` | IM 侧工具闸门 |
| `infra/apps/scheduler.py` | 应用级调度循环 |
| `infra/apps/boards.py` / `game_sessions.py` | 看板 / 游戏 token |
| `infra/apps/prompt.py` / `session.py` | 系统提示注入 / 对话内应用提取 |

### 4.3 API 路由

| 文件 | 职责 |
|---|---|
| `api/routers/apps.py` | 应用主 HTTP 面（约 108 条） |
| `api/routers/public_apps.py` | 公开只读 API + `/p/{token}` + `share.png` |
| `api/routers/app_members.py` | 成员/邀请/加入码 |
| `api/routers/guest.py` | guest 门户 |
| `api/routers/app_access.py` / `app_access_link.py` | 访问申请 / IM 认证链接 |
| `api/routers/channel_bindings.py` | IM 身份绑定 |
| `api/routers/app_host_policy.py` | Agent 外部参与策略 |
| `api/routers/boards.py` / `game_sessions.py` | 看板 / 游戏 |
| `api/routers/app_route_actions.py` | 路由 → 授权 action 注册表 |

### 4.4 前端结构

| 路径 | 职责 |
|---|---|
| `dashboard/src/pages/Apps/index.tsx` | 工作台：Board 列表、创建、备份恢复 |
| `dashboard/src/pages/Apps/BoardGrid.tsx` | 12 列网格、拖拽/缩放/锁定/撤销 |
| `dashboard/src/pages/Apps/Detail.tsx` | 应用详情：界面/数据/助手/分享/发布/能力/数据源/备份 |
| `dashboard/src/pages/Apps/Desktop*.tsx` | AgentOS 桌面、窗口、Dock、通知中心 |
| `dashboard/src/components/MiniAppFrame/` | 通用宿主：wrapper、sdk、bridge、CSP、能力 |
| `dashboard/src/pages/Chat/components/ChatDockSessionApps.tsx` | 对话内 MiniApp 列表/打开 |
| `dashboard/src/plugins/toolRenderers/builtin/AppCard.tsx` | 对话 `app_card` |
| `dashboard/src/api/modules/apps.ts` / `boards.ts` | API 客户端 |

### 4.5 模块边界（硬约束）

- `infra/` 不得 import `api/`、`cli/`、`launch.py`。
- `api/` 不得 import `cli/` 或 `launch.py`；路由保持薄，业务规则在 `infra/`。
- `infra/db/repos/` 只做 SQL，不 import 非 DB 的 `infra` 包。
- 路由不得直接 import `infra/db/repos/*`，用 `server.services.*_repo`。
- 工作区内容读写走 `HarnessAgent.workspace`，不直接拼 `~/.octop/agents/<id>/`。

---

## 5. 运行时架构

### 5.1 宿主形态

| 宿主 | 入口 | 说明 |
|---|---|---|
| 应用详情 | `/apps/{id}` | iframe + 界面/数据双 Tab + 助手抽屉 |
| 聊天 | `app_card` / 侧栏 | `MiniAppFrame`，可 `composeMessage` |
| Board | `/apps/boards/{board_id}` | 单元格直接渲染 MiniApp |
| 桌面 | `/apps` 桌面模式 | 窗口、Dock、Mission Control |
| 公开链接 | `/p/{token}` | 服务端渲染宿主页，只读桥 |
| IM | `app_share_link` / `app_open` | 纯文本/链接/认证链接降级 |

### 5.2 iframe / wrapper / bridge

```
宿主页（Dashboard / 公开页）
  └─ wrapper 文档（Octop 固定，CSP frame-src 'none'）
       └─ app iframe（srcdoc，opaque origin，sandbox=allow-scripts）
            <script>WEBRTC_FREEZE</script>
            <script>window.octopApp = {...}</script>
            <style>APP_HOST_STYLE</style>
            ...应用 HTML...
```

- wrapper 负责双向消息转发；第二次 `load` 视为导航逃逸并熔断。
- app iframe 不持有 JWT，不能访问网络。
- 所有读写经 `octopApp.*` → `postMessage` → 宿主桥 → `/api/apps/...`。
- 公开页使用服务端 `build_app_doc` / `build_wrapper_doc`，与 Dashboard 侧 CSP/注入顺序保持一致。

### 5.3 宿主桥与能力执行

```
octopApp.listRows()
  → postMessage({source:"octop-app", type:"request", method:"rows"})
  → 宿主 bridge：来源校验 + 方法白名单 + 能力位检查
  → appsApi.listRows() → GET /api/apps/{id}/rows
  → 服务端 ACL/PII/行范围
  → 返回 {rows, row_meta}
```

强制点：

- **页面方法**：`bridge.ts` / `capabilities.ts` 的 `checkMethodAllowed`；未知方法默认拒绝。
- **昂贵/外部副作用端点**：服务端 `require_capability`（`generate`、`game-sessions`、`services/*/call`、`services/*/invoke`、`events/emit`）。
- **数据端点**：以用户 ACL 为准，能力位只约束页面代码。
- **Agent 工具**：风险分级 + HITL + 审计。

### 5.4 数据刷新

- `light_app_tables.data_version` 每次行写入递增。
- 宿主每 5 秒轮询 `GET /apps/{id}/data-version`；页面不可见时暂停。
- 变化时向 iframe 发 `data-changed`；页面用 `octopApp.onDataChange(cb)` 或 `octop:data-changed` 刷新。
- 公开链接当前不轮询。

### 5.5 沙箱与 CSP

- 写入时：`validate_html` 拒绝远程资源、网络 API、导航 API、frame/object/embed、WebRTC、`javascript:` URL。
- 渲染时：wrapper `frame-src 'none'`；app 文档 `default-src 'none'`；WebRTC 冻结；MutationObserver 兜底。
- 动态 `media_paths`：只放行声明的同源媒体前缀。
- 残余风险：srcdoc iframe 与 Dashboard 同 renderer process；死循环仍可卡宿主。

### 5.6 渲染档位（规划）

| 档位 | 适用 | 说明 |
|---|---|---|
| `html2d` | 所有 | 当前 HTML/CSS/SVG/Canvas2D |
| `css3d` | 所有 | 简单透视/层叠，不引入引擎 |
| `svg2.5d` | 所有 | 轴测/剖切/盒体 |
| `webgl2` | PC + 中高端移动 | Three.js/Babylon、GLB/PBR |
| `webgpu` | PC + 高端移动 | 高画质/compute/后处理 |
| `native3d` / `stream` | 重 3D | 原生引擎/云渲染逃生舱 |

`native3d` / `stream` 由宿主/原生壳实现，应用不可在 manifest 声明；详见 [引擎升级计划](./miniapp-engine-upgrade-plan.md)。

---

## 6. 应用模型与数据架构

### 6.1 应用模型

一个 MiniApp 由五部分组成：

| 部分 | 存储 | 说明 |
|---|---|---|
| **元数据** | `light_apps` | app_id、agent、owner、能力、存储版本、上一版 HTML |
| **数据** | `light_app_tables` + `light_app_rows` | schema + 行；JSON 值；CAS |
| **界面** | Agent 工作区 `apps/<app_id>/app.html` | 单文件 HTML，≤2MB |
| **素材** | `apps/<app_id>/assets/` | 当前仅图片，≤5MB |
| **集成** | `light_app_sources` / `services` / `webhooks` / `ingress` / `schedules` | 数据源、外部服务、事件、调度 |
| **权限** | `light_app_collaborators` + `app_sessions` / invites / join codes + host policy | ACL 与外部参与 |
| **发布** | `light_app_publications` | token hash + HTML/表结构快照 |

### 6.2 表与行

- 每个应用从 `main` 开始，最多 12 张表；每表独立 schema、行。
- `values_json` 存 `{column: string}`；行级 `version` 做 CAS。
- 列类型：`string` / `text` / `integer` / `number` / `boolean` / `date` / `datetime` / `enum` / `reference`。
- 引用列 `reference`：`ref_table` / `ref_label`；写入校验目标行存在；删除/替换守卫；`expand_refs` 返回 label。
- 行级范围：`row_scope=app|user`；`user` 表按 `COALESCE(row_owner_user_id, created_by)` 过滤。
- PII：列级 `pii` + 值级检测；viewer/公开/助手/导出统一脱敏。
- 聚合：服务端 `group_by` + `sum/avg/count/min/max`；PII 列不可分组/度量。
- 查询下推：SQLite `json_extract` / PG `jsonb->>`；只取当前页。

### 6.3 规则与触发器

- `light_app_tables.rules_json`：状态机 `state_field` + `transitions`；可选 `on_create` / `on_update` 触发器。
- 触发器写入 `light_app_events` 收件箱；默认事件类型 `row.created` / `row.updated`。
- 规划：语义事件 + 事件 → Agent 任务。

### 6.4 存储布局

```
{OCTOP_HOME}/agents/{agent_id}/
  apps/<app_id>/
    app.html                  # 唯一必写产物
    preview.svg               # 封面
    manifest.json             # 只读镜像：元数据 + 表清单
    schema.json               # 主表 schema 镜像
    tables/<key>.schema.json  # 附加表 schema
    assets/<name>             # PNG/JPEG/WebP/GIF，≤5MB
    .pending.json             # 写入暂存标记
```

- 行数据在 DB；工作区只放 HTML/assets/镜像。
- 远程后端（COS/S3/OSS/OBS/docker）通过 `BackendWorkspace` 读写。
- 备份归档形状与工作区不同：`tables/<key>/schema.json` + `row_ids.json` + `data.csv`。

### 6.5 迁移与版本

- 迁移编号成对：`infra/db/migrations/00N_*.sql` + `00N_*.pg.sql`。
- 当前 `_schema_version = 55`；`tests/unit/db/test_db_pool.py` 断言同步。
- 未发布 schema 工作折叠进当前未发布版本；`migrate.py` 提供幂等自愈 helper。
- 资源表使用整数 `id` + 公共字符串 `{entity}_id`；子表 FK 字符串 id。

### 6.6 数据模型（核心表）

| 表 | 用途 |
|---|---|
| `light_apps` | 应用元数据、能力、上一版 HTML、计数 |
| `light_app_tables` | 表注册、schema、data_version、可见性、row_scope、rules |
| `light_app_rows` | 行数据、version、source、幂等键、行归属 |
| `light_app_collaborators` | 协作者 ACL |
| `light_app_sources` / `light_app_schedules` | 数据源 / 应用调度 |
| `light_app_services` / `_service_cache` / `_service_operations` | 外部服务声明 / 缓存 / 扩展写幂等账本 |
| `light_app_publications` | 公开链接与发布快照 |
| `light_app_events` | 应用收件箱 |
| `light_app_webhooks` / `light_app_ingress` | 出站 Webhook / app-owned 入站 |
| `light_app_tasks` | AI 任务状态机 |
| `light_app_artifacts` | 产物元数据（v54）：模型/贴图/媒体/报告/文件 |
| `light_app_row_history` | 行级变更历史 |
| `light_app_assistant_messages` | 助手历史 |
| `app_setup_plans` | 从文件建应用计划 |
| `app_access_codes` / `channel_identities` / `channel_link_codes` / `channel_bind_codes` | IM 认证/绑定/握手 |
| `app_member_invites` / `app_join_codes` / `app_sessions` | 成员邀请/加入码/guest 会话 |
| `notifications` | 用户通知收件箱 |
| `usage_log` | 用量归因（app_id/task_id） |
| `miniapp_boards` | 个人看板布局 |
| `app_access_requests` | 访问申请 |
| `goal_deliverables` | 团队交付物（artifact_type=app） |

规划新增：`light_app_artifacts`（产物元数据）、`light_app_actions` / action 声明、`light_app_versions`（HTML/契约版本历史）、`light_apps.render_json`（render profile）。迁移编号按合入时未发布版本决定。

---

## 7. 权限、身份与能力

### 7.1 应用 ACL

| 角色 | 权限 | 说明 |
|---|---|---|
| owner | `edit_structure` | 创建者；始终全权 |
| admin | `edit_structure` | 系统管理员绕过 |
| collaborator | `view` / `participate` / `edit_data` / `edit_structure` | 按应用 ACL；最多 50 人 |
| guest | `participate` | 外部参与者；只看可见表和自己的行 |
| 公开链接访问者 | 只读 | token 即凭证；不能写/生成/游戏 |

`edit_structure` 仍不含删除、交接、分享、发布、能力设置、表可见性（仅 owner/admin）。

### 7.2 页面能力位

| 能力 | 默认新应用 | 执行 | 说明 |
|---|---|---|---|
| `data.read` | 开 | ✅ | schema/tables/rows/aggregate |
| `data.write` | 开 | ✅ | append/update/delete |
| `asset.read` | 开 | ✅ | asset/artifact 读 |
| `asset.write` | 关 | ✅ | 上传/artifact 写 |
| `external.open` | 开 | ✅ | 打开外链 |
| `chat.compose` | 开 | ✅ | 预填聊天 |
| `events.read` | 开 | ✅ | 收件箱游标/ack |
| `ai.generate` | 关 | ✅ | 一次性生成 |
| `ai.agent_task` | 关 | ✅ | AI 任务 |
| `game.launch` | 关 | ✅ | 外部游戏 |
| `external.fetch` | 关 | ✅ | 只读服务 |
| `external.write` | 关 | ✅ | 扩展写服务 |
| `events.emit` | 关 | ✅ | 出站 Webhook |
| `schedules.manage` | 关 | ⛔ | 预留，未开放页面 |

旧应用空能力 = R1 全开；新增能力不自动继承。高风险能力由 Owner 在详情页开启；Agent 工具只能设置低风险能力。

### 7.3 身份 v3

- `users.kind`：`member` / `guest`；`PrincipalDirectory` 解析。
- 行级 PII：`mask_unless_own`；`row_scope=user` 只看自己的行。
- 成员/邀请/加入码：`/join`、`/my`、host policy。
- app-scoped JWT：2 小时，只允许该 app 路由与只读启动接口。
- IM 身份绑定：`channel_identities(account_key, sender_id, user_id)`；`/bind` + `/link`；`ToolScope` 收口。
- 公开链接：bearer token 语义；只读；不接受 JWT。

### 7.4 Agent 工具风险与 HITL

- `tool_policy.py`：`read` / `write` / `sensitive` + `content` / `data` / `integration` / `security` / `lifecycle`。
- `MANDATORY_HITL_TOOLS`：删除、改结构、删行、公开/分享、集成写等。
- 条件审批：`app_share_link(rotate=true)`、`app_set_table_visibility(public=true)`、集成更新/测试等。
- 审计：每次 `app_*` 调用记录 actor、agent_id、user_id、app_id、risk、group、hitl、参数键、参数 SHA-256、状态、耗时。

### 7.5 强制点

| 层 | 强制什么 |
|---|---|
| 页面 bridge | 方法白名单 + 能力位 |
| API 服务端 | ACL + 能力位（昂贵/外部副作用端点） |
| 数据端点 | ACL + 行范围 + PII |
| Agent 工具 | 风险分级 + HITL + 审计 |
| 公开面 | token + 公开表 + PII + 限流 |
| IM | sender 身份 + ToolScope + 群聊限制 |

---

## 8. 动作、产物与事件

### 8.1 现状

- **数据动作**：`appendRow` / `updateRow` / `updateRows` / `deleteRow`（CAS）；Agent 对应 `app_append_row` / `app_update_row` / `app_delete_row`。
- **AI 动作**：`generate` / `runTask` / `getTask` / `cancelTask`；3 个代码注册任务类型。
- **外部动作**：只读服务 `service().call`；扩展写 `service().invoke`（页面侧，`external.write`；Agent 工具尚未开放）。
- **事件**：表触发器 → 收件箱；`emitEvent` → 出站 Webhook；入站 ingress → inbox/import/refresh；应用调度。
- **产物**：图片 `assets/`、扩展上传、媒体代理；无通用 artifact 服务。

### 8.2 规划：Action Executor

把领域动作从 HTML 抽到共享执行器：

```jsonc
{
  "actions": {
    "approve": {
      "input": { "row_id": "string", "note": "string?" },
      "permission": "edit_data",
      "idempotency": "required",
      "hitl": "never",
      "effects": [
        { "type": "transition", "table": "main", "field": "status", "to": "approved" },
        { "type": "emit_event", "event": "order.approved" },
        { "type": "notify", "to": "row_owner" }
      ]
    }
  }
}
```

- `effects` 只允许有限原语：`update_row` / `append_row` / `transition` / `call_service` / `run_task` / `emit_event` / `notify`。
- 执行链：校验 → 授权 → 幂等 → HITL → 执行 → 事件 → 审计。
- 页面 `octopApp.actions.run`；Agent `app_run_action`；Chat 预览/确认后调用同一执行器。
- 复杂逻辑走扩展服务或注册任务，不开放任意服务端 JS。

### 8.3 规划：Artifact / Media Service

- 统一文件、图片、语音、视频、3D 资产、报告。
- 元数据：artifact_id、app/table/row、kind、mime、bytes、sha256、source、visibility、version、metadata_json、retention。
- 管线：选择/录制 → 上传 → MIME/病毒/大小校验 → 存储 → 缩略图/OCR/STT/抽取 → 绑定行/动作 → 下载/预览/分享。
- 页面：`files.pick/upload`、`voice.record/transcribe/speak`、`artifacts.list/get/download/share/create`。
- Agent：`app_list_artifacts` / `app_create_artifact` / `app_attach_artifact` / `app_import_artifact` / `app_share_artifact`。
- 安全：签名 URL、ACL、PII、公开只给显式公开产物；不把 blob 塞进 DB/HTML。

### 8.4 规划：事件 → Agent

- 事件源：行创建/更新、状态流转、应用调度、外部事件、artifact 创建。
- 绑定：`when` 条件 + action/task + 幂等 + 预算 + HITL。
- 执行：`infra/events` 投递 → AppTaskService/Agent 任务 → 结果写回 + 通知。
- 不新建第二套事件总线；复用 `external_events` / `light_app_events` / `light_app_schedules`。

### 8.5 规划：Chat / Agent 双表面桥

- `app_get_context`：app_id/table/row/view/selection/data_version/权限/actions/artifacts。
- `app_preview_action` → 用户确认 → `app_run_action`。
- Chat 上传文件/语音 → artifact → `app_import_artifact`。
- App 产物 → `app_share_artifact` → Chat 卡片/下载。
- 审批/结果卡片在 Chat 与 App 两处可见；审计带 thread_id/turn_id/agent_id。

---

## 9. 接口总览

### 9.1 App Contract

| 部分 | 现状 | 目标 |
|---|---|---|
| `schema` | ✅ `schema_json` | 加语义/约束/展示提示 |
| `actions` | ⛔ | 声明式动作 + effects |
| `events` | ◐ 行触发器 + inbox/outbox | 语义事件 schema |
| `artifacts` | ◐ 图片 assets | 通用 artifact 契约 |
| `capabilities` | ✅ 14 项 | 按需扩展 |
| `scopes` | ⛔ | 用户级授权（相机/麦克风/通知等） |
| `render` | ⛔ | 渲染档位/引擎版本/scene/assets |
| `version` | ◐ | 版本号 + SDK/宿主兼容 |

### 9.2 Human Surface SDK（现有 24 个顶层方法）

| 分组 | 方法 |
|---|---|
| 上下文 | `me` / `schema` / `tables` |
| 数据 | `listRows` / `aggregate` / `appendRow` / `updateRow` / `updateRows` / `deleteRow` |
| AI | `generate` / `runTask` / `getTask` / `cancelTask` |
| 媒体 | `upload` / `asset` |
| 宿主 | `composeMessage` / `openExternal` / `launchGame` |
| 事件 | `events` / `ackEvents` / `emitEvent` / `onEvent` |
| 刷新 | `onDataChange` |
| 外部服务 | `service(name)`：`call` / `callDetailed` / `image` / `invoke` / `operation` / `resolveOperation` / `upload` / `mediaUrl` |

> 另有 `device` / `viewport` / `input` / `render` / `artifacts` / `assets` / `scene` / `engine` 命名空间（P1）。

### 9.3 Human Surface SDK（P1 已落地 / 后续规划）

> 已落地：`device` / `viewport` / `input` / `assets.load` / `engine.mount` / `engine.THREE` / `engine.dispose` / `render.requestTier` / `artifacts.list` / `artifacts.get` / `artifacts.load`。其余（actions、files、voice、askAgent、subscribe、storage、artifact download/share/create）仍为规划。

| 分组 | 方法 |
|---|---|
| 动作 | `actions.list` / `actions.run` / `actions.preview` |
| 产物 | `artifacts.list` / `get` / `download` / `share` / `create` / `preview`（list/get/load 已落地） |
| 文件 | `files.pick` / `upload` / `importFromChat` |
| 语音 | `voice.record` / `transcribe` / `speak` |
| 设备 | `device` / `viewport` / `input`（已落地） |
| 3D | `assets.load` / `engine.mount` / `engine.dispose` / `render.requestTier`（已落地） |
| Agent | `askAgent({question, context})` |
| 订阅 | `subscribe(type, cb)` |
| 本地 | `storage.get/set/remove` |

### 9.4 Agent Surface（现有 49 个工具）

| 分组 | 工具 |
|---|---|
| 检查/计划 | `app_inspect_file` / `app_propose_plan` / `app_get_plan` / `app_cancel_plan` |
| 生命周期 | `app_list` / `app_create` / `app_create_from_template` / `app_open` / `app_share_link` / `app_delete` / `app_list_bindings` |
| 结构/能力 | `app_add_table` / `app_update_schema` / `app_alter_schema` / `app_set_table_visibility` / `app_set_capabilities` |
| 界面/素材 | `app_write_html` / `app_save_asset` / `app_set_preview` / `app_set_render` |
| 产物/3D | `app_list_artifacts` / `app_create_artifact` / `app_attach_artifact` / `app_validate_scene` / `app_write_scene` / `app_preview_scene` |
| 数据 | `app_read_data` / `app_append_row` / `app_update_row` / `app_delete_row` / `app_import_rows` |
| 服务 | `app_add_service` / `app_list_services` / `app_remove_service` |
| 集成 | `app_integration_list` / `health` / `trace`；`create/update/delete/test_ingress`；`create/update/delete/test_webhook` |
| AI 任务 | `app_run_task` / `app_get_task` / `app_list_tasks` / `app_cancel_task` |

### 9.5 Agent Surface（规划）

`app_get_context`、`app_list_actions` / `app_run_action` / `app_preview_action`、`app_validate` / `app_preview` / `app_patch_html`、`app_get_health` / `app_get_errors` / `app_get_usage`、`app_get_artifact` / `app_import_artifact` / `app_share_artifact`、`app_render_3d`、`app_subscribe_event` / `app_create_trigger`。

> artifacts / scene / render 的已落地工具见 §9.4；`app_render_3d`（异步作业）仍为规划。

### 9.6 HTTP API（约 164 条）

| 分组 | 数量 | 代表路径 |
|---|---:|---|
| 应用 | ~115 | `/api/apps`、`/rows`、`/schema`、`/publication`、`/sources`、`/schedules`、`/tasks`、`/services`、`/ingress`、`/webhooks`、`/bundle` |
| 成员/邀请/加入码 | 16 | `/apps/{id}/members`、`/invites`、`/join-codes` |
| Guest 门户 | 7 | `/guest/apps`、`/guest/session/refresh` |
| 访问申请 | 4 | `/apps/access-requests` |
| 认证链接 | 2 | `/auth/app-access/preview|exchange` |
| IM 绑定 / `/link` | 4 | `/auth/channel-bindings`、`/apps/{id}/link-code` |
| 宿主策略 | 2 | `/agents/{id}/external-sharing` |
| 看板 | 9 | `/api/boards`、`/boards/{id}/layout`、`/boards/{id}/share` |
| 游戏 | 2 | `/apps/{id}/game-sessions`、`/game-sessions/{token}/results` |
| 公开面 | 6 | `/api/public/apps/{token}`、`/rows`、`/assets`、`/share.png`、`/p/{token}` |
| 公开看板 | 1 + 页面 | `/api/public/boards/{token}`、`/p/board/{token}` |

规划新增：actions、jobs、health/errors/usage、versions/rollback；artifacts/scene 已落地，见 §9.4。

> 完整路由表与字段说明见 [MiniApp 功能与架构现状](./miniapp-overview.md) §4.3。

### 9.7 Render / Engine API（✅ 已落地，P1）

```js
octopApp.device
octopApp.viewport.onResize(cb)
octopApp.viewport.onVisibility(cb)
octopApp.input
octopApp.assets.load(artifactId, { onProgress })
octopApp.engine.mount(canvas, scene, { tier, quality })
octopApp.engine.THREE
octopApp.engine.dispose()
octopApp.render.requestTier("webgl2")
octopApp.render.onTierChange(cb)
```

> 已落地：`device` / `viewport` / `input` / `assets` / `engine` / `render`；`engine` 仅在 `webgl2` / `webgpu` 档注入。声明式 scene 与 `scene.json` 校验见 [引擎计划](./miniapp-engine-upgrade-plan.md)。

### 9.8 错误、幂等与限额

- 错误码：`APP_*` 映射 `errors.<CODE>`；规划新增 `APP_ACTION_*`、`APP_ASSET_*`、`APP_RENDER_TIER_UNAVAILABLE`；`APP_3D_JOB_FAILED` 是 job 状态，不放进全局错误表。
- 幂等：`client_request_id`、`(source_id, source_key)`、`session_id:op:row`、`(service, tool, actor, idempotency_key)`、`expected_version`。
- 限额：50 应用/用户、12 表/应用、50 列/表、2 万行/表、5MB/表、2MB HTML、5MB 素材、50MB 扩展上传。
- 公开面：`sha256(token)+IP` 限流；`Cache-Control: no-store`。
- 多实例：限流/锁为每进程；需要全局时用 DB 租约/网关限流。

---

## 10. 关键流程

### 10.1 Agent 创建应用

```
LLM → app_inspect_file（可选）
    → app_create（light_apps + light_app_tables + 工作区 schema/manifest）
    → app_write_html（validate_html → app.html）
    → app_append_row / app_import_rows（校验 → light_app_rows）
    → app_set_preview（SVG 校验 → preview.svg）
    → app_open（返回 app_card）
```

### 10.2 Dashboard 打开应用

```
GET /api/apps/{id} + /html
  → buildSrcDoc(HTML) + buildWrapperDoc()
  → host iframe（sandbox=allow-scripts）
      → wrapper iframe（CSP frame-src 'none'）
          → app iframe（srcdoc, opaque origin）
  → octopApp.* → postMessage → bridge
      → 能力位检查 → appsApi.* → /api/apps/...
```

### 10.3 公开链接

```
app_share_link / POST publication
  → publish(): 冻结 HTML + 公开表结构，token hash 入库
  → /p/{token} 服务端渲染宿主页
      → wrapper → app iframe
      → 只读桥 → /api/public/apps/{token}[/rows]
      → live rows + 实时 PII/表可见性
```

### 10.4 AI 助手 / 生成 / 任务

```
POST /apps/{id}/assistant（SSE）
  → AppAssistant.prepare()（owner agent 模型、额度）
  → tool loop：app_tables / app_query_rows / app_chart
  → token / tool / chart / done / error

POST /apps/{id}/generate
  → require_capability(ai.generate) → owner 模型 → 一次性文本

app_run_task（Tier 1/2）
  → light_app_tasks 状态机 → task_runner（租约） → 结果写回 + 通知
```

### 10.5 数据源 / 调度

```
light_app_schedules(enabled=1, next_run_at <= now)
  → AppSourceScheduler.tick() 每 30s
  → claim(): lease_until 条件 UPDATE（多实例只执行一次）
  → sync_source / snapshot_publication
  → finish(): last_status / next_run_at / failure_count
  → 失败指数退避（上限 24h）
```

### 10.6 入站 / 出站

```
POST /api/hooks/{source_id}
  → X-Octop-Timestamp + X-Octop-Signature
  → app.inbox | app.import | app.refresh
  → 幂等 (source_id, source_key) / event_id
  → 写收件箱/行，dead-letter 可查

octopApp.emitEvent(type, payload)
  → POST /apps/{id}/events/emit
  → 匹配启用 Webhook → ExternalEventService.ingest
  → outbox/worker → HMAC 签名 POST
```

### 10.7 扩展写服务

```
octopApp.service(name).invoke(tool, args, {idempotencyKey})
  → POST /apps/{id}/services/{name}/invoke
  → require_capability(external.write) + ACL
  → light_app_service_operations 幂等账本
  → 高风险：confirmation_token 二次调用
  → HTTP 调 extension base_url
  → 成功写 result_json；未知写 submission_unknown
```

### 10.8 规划：Action 流程（人 + Agent）

```
页面按钮 / Chat 预览 / Agent 工具
        │
        ▼
Action Executor
  校验 input schema → 授权 → 幂等 → HITL → 执行 effects
        │
        ├── update_row / transition
        ├── call_service
        ├── run_task
        ├── emit_event
        └── notify
        │
        ▼
审计 + 事件 + UI 刷新
```

### 10.9 规划：Artifact 流程

```
上传/录制/生成
  → MIME/病毒/大小校验
  → Artifact Store + 元数据
  → 缩略图/OCR/STT/抽取（可选）
  → 绑定行/动作/任务
  → 页面预览/下载/分享 / Chat 卡片 / Agent 工具
```

### 10.10 规划：3D 流程

```
IR（表） → 几何内核 → GLB / 场景
  → Artifact Service（签名）
  → octopApp.assets.load → Three.js/WebGL2（或 2.5D 回退）
  → 交互：选中/高亮/测量/诊断
  → 高质量渲染：POST /jobs → 图片/视频 artifact
```

---

## 11. 安全与隔离

### 11.1 威胁模型

- Agent 生成的 HTML/JS 是不可信代码。
- 公开链接 token 是 bearer 凭证。
- 外部服务/扩展可能访问内网或返回恶意内容。
- Guest/IM 外部 sender 可能越权。
- 3D 资产/GLB 可能含超大/恶意内容（规划）。

### 11.2 控制

| 控制 | 位置 |
|---|---|
| 写入时 HTML 扫描 | `validate_html` / `find_external_refs` |
| 双层 wrapper + `frame-src 'none'` | 前端/服务端 sandbox |
| CSP `default-src 'none'` | `appCsp.ts` / `sandbox.py` |
| WebRTC/frame 冻结 | `WEBRTC_FREEZE` + MutationObserver |
| 桥来源/方法/能力校验 | `bridge.ts` / `capabilities.ts` |
| 服务端 ACL/能力校验 | `authorize()` / `require_capability` |
| PII 脱敏 | `pii.py` + ACL 路径 |
| 公开面限流 | `limits.py` |
| Webhook HMAC/SSRF | `webhooks.py` / `external_events` |
| 扩展写入内网限制 | `allow_private_network`（admin-only） |
| HITL/审计 | `tool_policy.py` / `audit_log` |

### 11.3 残余风险

| 风险 | 现状 | 缓解/后续 |
|---|---|---|
| 同 renderer process | 死循环可卡 Dashboard | watchdog、超时熔断；独立 origin 评估 |
| 浏览器差异 | 已用 Chromium 回归 | 补 Firefox/WebKit |
| 公开 token 明文副本 | `secrets` 表保留 | DB/secrets 访问控制；轮换 |
| 多实例限流 | 每进程 | DB 租约/网关限流 |
| 扩展内网 | `allow_private_network` | admin-only + 审计 |
| 3D 资产 | 规划 | glTF Validator/预算/解压上限 |
| 页面 JS 错误 | 未上报 | 规划 `window.onerror` + health |

---

## 12. 部署、存储与运维

### 12.1 部署形态

- 单 Python 进程：FastAPI + uvicorn + Agent runtime + Gateway + Cron。
- 无外部队列；无必需服务，除 LLM provider。
- DB：SQLite（WAL）或 PostgreSQL。
- 工作区：本地 FS 或远程对象存储（COS/S3/OSS/OBS/docker）。
- Dashboard 构建产物在 `src/octop/dashboard/`；源在 `dashboard/`。

### 12.2 运维指标

`light_app_open_total`、`light_app_row_write_total`、`light_app_export_total`、`light_app_assistant_total`、`light_app_generate_total`、`light_app_public_view_total`、`light_app_csp_violation_total`、`light_app_sandbox_integrity_total`、`light_app_llm_rejected_total`、`light_app_public_rate_limited_total`。

规划：`light_app_render_tier_total`、`light_app_webgl_context_lost_total`、`light_app_asset_load_*`、`light_app_3d_job_*`、`light_app_frame_time_ms`。

### 12.3 审计

- 创建、分享、发布、导出、备份/恢复、游戏、CSP/沙箱、生成。
- 行写入进 `light_app_row_history`。
- `app_*` 工具调用进 `miniapp.agent_tool`。
- 规划：action/artifact/3D lineage + thread/turn 归因。

### 12.4 备份/恢复

- zip v3：manifest + app.html + preview.svg + tables/*/schema.json + data.csv + row_ids.json + assets。
- 解压上限 256MB；导入前 `restore/preflight`。
- 集成声明重建为 disabled，Owner 重新绑定密钥；secret 不入归档。
- Bundle v2（2026-12-09）：`GET /api/apps/{app_id}/bundle`、`POST /api/apps/bundle/preflight`、`POST /api/apps/bundle/import`；复用 backup/restore v3，内容 + 声明、不带凭据，导入为新 `app_id`。CLI 与 promote 待做。

---

## 13. 演进路线

### 13.1 Now / Next / Later

| 阶段 | 主题 | 内容 |
|---|---|---|
| **Now（P0）** | 应用模型 + 产物 + 治理 | App Contract + Action Executor；Artifact/Media Service v1；版本历史 + JS 错误 + 基础指标；per-user scopes/能力申请；跨端基线 |
| **Next（P1）** | 双表面 + 3D-lite | Chat ↔ App action/artifact bridge；event→Agent；3D-lite（Three.js/WebGL2/GLB）；host KV/share/notification；TS SDK/组件/scene 校验；P1 末尾 Form B 评估 |
| **Later（P2）** | 平台化 | WebGPU/物理/LOD/异步 3D 作业；Form B 落地（视评估结论）；插件/市场/MCP 门面；公开填报；云函数/workflow（按需）；Bundle v2 CLI/promote |
| **不做** | 避免偏离 | 支付/广告/直播/社交关系；NFC/蓝牙/全量传感器；原生小程序运行时；多页/BI/逐帧剪辑；每应用引擎/原生二进制 |

### 13.2 依赖

```
App Contract + Action Executor
        │
        ├─► Artifact/Media Service ─► Chat/App 产物桥 ─► 3D 资产管线
        │
        ├─► 版本/观测/consent
        │
        └─► Host Runtime（render tiers）─► 3D-lite ─► 3D-full
```

### 13.3 验收

| 阶段 | 验收 |
|---|---|
| P0 | 页面按钮和 Agent `app_run_action` 走同一执行器，结果/审计一致；artifact 上传/下载/预览可用；JS 错误可查；HTML 版本可回滚 |
| P1 | 装修 3D PC 60fps / 移动 30fps；低端回退 2.5D；Chat 上传文件→App action→结果卡闭环；event→Agent 可触发 |
| P2 | WebGPU 不可用无感回退；异步 3D 作业产物进 Artifact；插件/市场/Bundle v2 可分发 |

---

## 14. 代码索引

| 关注点 | 位置 |
|---|---|
| 应用服务 | `src/octop/infra/apps/service.py` |
| Schema/行/HTML 校验 | `src/octop/infra/apps/models.py` |
| Agent 工具 | `src/octop/infra/apps/tools.py` |
| 能力清单 | `src/octop/infra/apps/capabilities.py` |
| 沙箱/CSP/wrapper | `src/octop/infra/apps/sandbox.py`、`dashboard/src/components/MiniAppFrame/` |
| 限流 | `src/octop/infra/apps/limits.py` |
| 助手/生成/图表 | `src/octop/infra/apps/assistant.py`、`generation.py`、`charts.py` |
| PII | `src/octop/infra/apps/pii.py` |
| 检查/导入/快速渲染 | `src/octop/infra/apps/inspect.py`、`importer.py`、`viewgen.py` |
| 模板 | `src/octop/infra/apps/templates.py`、`system_templates/` |
| 扩展上传 | `src/octop/infra/apps/upload_sessions.py` |
| AI 任务 | `src/octop/infra/apps/tasks.py`、`task_runner.py`、`task_types.py` |
| 成员/邀请/加入码 | `src/octop/infra/apps/members.py` |
| 授权内核 | `src/octop/infra/apps/access.py` |
| 调度 | `src/octop/infra/apps/scheduler.py` |
| 看板/游戏 | `src/octop/infra/apps/boards.py`、`game_sessions.py` |
| 数据库仓储 | `src/octop/infra/db/repos/apps.py`、`app_services.py`、`app_service_operations.py`、`app_tasks.py`、`boards.py` |
| 应用 HTTP | `src/octop/api/routers/apps.py` |
| 公开 HTTP/宿主页 | `src/octop/api/routers/public_apps.py` |
| 成员/guest/认证 | `api/routers/app_members.py`、`guest.py`、`app_access.py`、`app_access_link.py`、`channel_bindings.py` |
| 看板/游戏 HTTP | `api/routers/boards.py`、`game_sessions.py` |
| 前端宿主 | `dashboard/src/components/MiniAppFrame/` |
| 前端工作台 | `dashboard/src/pages/Apps/` |
| 前端 API | `dashboard/src/api/modules/apps.ts`、`boards.ts` |
| 测试 | `tests/unit/apps/`、`tests/integration/test_apps_api.py`、`test_boards_api.py`、`test_miniapp_sandbox.py` |

---

## 15. 术语与文档地图

### 15.1 术语

- **App Contract**：schema/actions/events/artifacts/capabilities/scopes/render/version 的集合。
- **Action Executor**：页面和 Agent 共用的领域动作执行器。
- **Artifact**：应用可引用的文件、模型、贴图、视频、报告等。
- **Human Surface**：HTML/2D/2.5D/3D 页面。
- **Agent Surface**：`app_*` 工具、MCP、Chat 编排。
- **Render profile**：应用声明的渲染档位与回退策略。
- **Host Runtime**：宿主注入的受信任 SDK/引擎/资产加载器。

### 15.2 文档地图

| 文档 | 作用 |
|---|---|
| [MiniApp 功能与架构现状](./miniapp-overview.md) | 当前实现事实、API/表/模块索引 |
| [MiniApp 产品定位与路线图](./miniapp-product-plan.md) | 定位、非目标、场景、取舍 |
| [MiniApp 平台蓝图](./miniapp-blueprint.md) | 总纲：定位/功能/接口/引擎/路线图 |
| [MiniApp 引擎升级方案与落地计划](./miniapp-engine-upgrade-plan.md) | 跨端渲染、3D、宿主 runtime、资产、PR 拆分 |
| [MiniApp AI-native 增强开发计划](./miniapp-ai-native-plan.md) | AI 任务、预算、用量归因 |
| [MiniApp 实施落地计划](./miniapp-implementation-plan.md) | 收敛项、数据所有权、执行顺序 |
| [MiniApp 用户管理与接入方案](./miniapp-identity-access-plan.md) | 身份 v3、guest、邀请、IM 绑定 |
| [MiniApp 事件 API 设计](./miniapp-event-api-design.md) | 收件箱/出站/事件契约 |
| [MiniApp 沙箱加固](./miniapp-sandbox-hardening.md) | 双层沙箱、CSP、WebRTC 冻结 |
| [对话式装修设计 MiniApp](./interior-design-miniapp-plan.md) | 装修场景、IR、几何内核、2.5D |
| [几何内核运行态](./geometry-kernel-runtime.md) | 内核服务/MCP/REST |
| [事件模型](./event-model.md) | 五个事件平面、投递保证 |
