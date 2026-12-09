# MiniApp 平台蓝图：定位、功能、接口与引擎升级

> 快照：2026-12-09，分支 `feature/interior-design-miniapp`，schema **v56**。
>
> 角色：本文是 MiniApp 的**总纲**，合并「定位 / 功能 / 人机双表面接口 / 引擎升级 / 路线图」。
> 现状细节以 [MiniApp 功能与架构现状](./miniapp-overview.md) 为准；产品取舍以 [MiniApp 产品定位与路线图](./miniapp-product-plan.md) 为准；引擎细节以 [MiniApp 引擎升级方案与落地计划](./miniapp-engine-upgrade-plan.md) 为准。
>
> 标记约定：**✅ 已落地；◐ 部分落地；⛔ 未落地/规划**。

---

## 0. 一页结论

| 维度 | 现在 | 目标 |
|---|---|---|
| **应用模型** | 一份 `app.html` + 表 + 能力位 | **App Contract**：schema / actions / events / artifacts / render / version |
| **交互** | 页面为主，Agent 通过 `app_*` 工具旁路 | **人机双表面**：页面与 Chat/Agent 共用 Action Executor、Artifact Service |
| **产物** | 图片 `assets/` + extension 上传 | **Artifact/Media Service**：文件、图片、语音、视频、3D 资产统一管理 |
| **渲染** | 2D HTML + 响应式 CSS | **分层运行时**：2D / 2.5D / WebGL2 / WebGPU，按设备降级 |
| **治理** | 覆盖式写 HTML + 一版回滚 | 版本 / diff / 错误 / 用量 / 预算 / 审计 / 灰度 |

**一句话：从「Agent 生成的沙箱页面」，升级为「人和 Agent 共用、跨端可渲染、可运营的应用运行时」。**

三条主线：

1. **应用模型**：把业务动作从 HTML 里抽出来，形成可被页面和 Agent 共同调用的 Action 层。
2. **产物层**：文件、语音、图片、视频、3D 资产成为一等公民，而不是附件。
3. **渲染层**：引擎由宿主提供，按设备选择 2D/2.5D/3D 档位，不把 Three.js 塞进每个 2MB HTML。

---

## 1. 定位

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

## 2. 功能地图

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
| 界面 | 3D / 跨端渲染档位 | ◐ | render profile + 档位回退已落地；设备矩阵/性能签收待做 |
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
| 产物/媒体 | 文件/语音/视频/3D 统一管理 | ◐ | Artifact v1 已落地（GLB/图片/视频元数据与签名下载）；压缩资产/KTX2 待补 |
| **安全/运维** | 沙箱、PII、审计、指标、限流 | ✅ | 每进程限流；同 renderer 风险已知 |
| 安全/运维 | 页面 JS 错误 / per-app analytics | ⛔ | 规划中 |
| **开发者** | 专家 AGENTS.md、模板、SDK | ◐ | 无 TS 类型、组件库；scene 校验器已落地 |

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
- **多宿主**：详情的 iframe、聊天侧栏、Board、桌面窗口、公开链接、IM。
- **跨端与 3D-lite**：render profile、device/viewport/input、宿主 Three.js、scene/GLB、artifact 管线。
- **安全**：写入校验、双层沙箱、CSP、WebRTC 冻结、公开面限流。

### 2.4 明确缺口

| 缺口 | 影响 | 归属 |
|---|---|---|
| App-defined actions | Agent 只能 CRUD/固定任务，不能调用应用业务动作 | 应用模型 |
| Artifact/Media Service | ◐ v1 已落地（GLB/图片/视频元数据与签名下载）；P2 补 KTX2/Draco 等压缩资产 | 产物层 |
| 页面 JS 错误 / per-app analytics | Agent 无法闭环修复 | 可观测性 |
| 版本历史 / diff / 灰度 | 只有上一版 HTML，生产治理不足 | 发布治理 |
| 实时 push / event→agent | 5 秒轮询；事件无法触发 Agent | 事件/运行时 |
| 渲染档位 / 3D | ◐ 档位与 3D-lite 已落地；WebGPU/物理/异步作业待做 | 引擎 |
| 公开填报 / Bundle v2 CLI / 外部服务 promote | 分发链路已通，运维与命令行人机接口仍缺 | 路线图 |
| 云端市场 / 插件生态 | 只有模板 + HTTP extension | 生态 |
| 按应用选模型 | AI 固定 owning agent 默认模型 | AI |
| 本地存储 / 离线 | 页面状态只能回写服务端 | UX/运行时 |

### 2.5 功能原则

1. **数据优先，视图自由**：表/行是权威，HTML 是投影。
2. **业务动作进 Action 层**：领域逻辑不封死在 HTML。
3. **一个 Contract，两个表面**：页面和 Agent 不各写一套。
4. **产物是一等公民**：文件/图片/语音/视频/3D 和行、动作并列。
5. **2D/2.5D 保底，3D 分档**：低端设备永远有可用视图。
6. **能力先声明后使用**：能力位 + HITL + 审计。
7. **Agent 生成，平台治理**：校验、版本、观测、回滚。
8. **不把引擎塞进每个应用**：宿主提供，按需加载。

---

## 3. 人机双表面

### 3.1 一个 Contract，两个表面

```
                    ┌──────────────────────────────┐
                    │        App Contract           │
                    │ schema / actions / events /   │
                    │ artifacts / capabilities /    │
                    │ scopes / render / version     │
                    └──────────────┬───────────────┘
                                   │
          ┌────────────────────────┴────────────────────────┐
          │                                                 │
   Human Surface                                     Agent Surface
   HTML / 2D / 2.5D / 3D                            app_* tools / MCP（规划）
   - listRows / aggregate                            - app_get_context
   - actions.run                                     - app_list_actions / run
   - askAgent                                       - app_validate / preview
   - files / voice / artifacts                      - app_get_health / usage
   - device / viewport / input                      - artifacts / scene
          │                                                 │
          └────────────────────────┬────────────────────────┘
                                   │
                    Shared Runtime
       action executor / artifact service / event bus
       auth + consent / versioning / observability / audit
```

### 3.2 四个共享原语

| 原语 | 人怎么用 | Agent 怎么用 | 共享底座 |
|---|---|---|---|
| **数据** | 看、填、改 | 读、写、聚合 | `light_app_rows` + schema + PII/ACL |
| **动作** | 点按钮、提交 | `app_run_action` | Action Executor：校验/授权/幂等/HITL/审计 |
| **事件** | 通知、刷新 | 订阅、触发任务 | `infra/events` + `light_app_events` |
| **产物** | 上传/预览/下载/分享 | 读取/生成/挂载 | Artifact Service：存储/元数据/处理/签名 |

### 3.3 分工

| 任务 | Chat / Agent | MiniApp UI |
|---|---|---|
| 上传文件/语音、自然语言描述 | ✅ 强 | ✅ 直接 |
| 模糊意图、多步编排、跨 App | ✅ 强 | ❌ |
| 批量审批、表格编辑、拖拽 | ❌ | ✅ 强 |
| 单条审批/确认 | ✅ | ✅ |
| 生成报告/图片/视频 | ✅ 对话请求 | ✅ 按钮 |
| 预览/下载成果 | ✅ 卡片 | ✅ 内嵌 |
| 公共链接/guest 访问 | ❌ 通常无对话 | ✅ |
| 低延迟重复操作 | ❌ | ✅ |
| 复杂可视化/大屏 | ❌ | ✅ |

**Chat 负责「说清楚要什么」，MiniApp 负责「精确地做」。**

### 3.4 人机协作模式

1. **Agent 作为构建者**：生成 HTML/scene/contract → 校验/预览/diff → 人确认。
2. **Agent 作为副驾驶**：应用内 `askAgent({context})`，带当前行/视图/产物。
3. **Agent 作为操作者**：事件触发任务 → 调 action → 人看审批/审计/通知。
4. **人作为审核者**：批准/拒绝/纠正；反馈进入 Agent 的评测与记忆。
5. **接力与锁**：`expected_version`、编辑锁、Agent 状态、撤销。
6. **可解释**：每个 Agent 动作有输入、依据、影响、版本、回滚。

### 3.5 对话作为能力代理

OctopOS 代理的是**能力与编排**，不是应用本身：

- **I/O 代理**：聊天上传文件/语音 → artifact → `app_import_artifact`。
- **控制平面**：`app_get_context` → `app_preview_action` → `app_run_action`。
- **呈现平面**：App 卡片、Action 预览、审批卡、Artifact 卡、结果卡。
- **编排平面**：多 App / 多 Action 流程，artifact 在步骤间流转。

不做的：聊天专用 App API、Agent 直接操作 DOM、绕过 ACL/能力位。

---

## 4. 接口总览

> 标记：✅ 现有 / ◐ 部分 / ⛔ 规划。当前能力以 [miniapp-overview](./miniapp-overview.md) 为准。

### 4.1 App Contract

| 部分 | 现状 | 目标 |
|---|---|---|
| `schema` | ✅ `light_app_tables.schema_json` | 保持；加语义/约束/展示提示 |
| `actions` | ⛔ 无 | 声明式动作：输入/输出 schema、权限、幂等、HITL、effects |
| `events` | ◐ 行触发器 + inbox/outbox | 语义事件 schema + 订阅/触发 |
| `artifacts` | ◐ 图片 assets + extension | 通用 artifact 契约 + 元数据/ACL/版本 |
| `capabilities` | ✅ 14 项 | 扩展 artifact/render 相关能力（按需） |
| `scopes` | ⛔ 无 | 用户级授权：相机/麦克风/通知/位置等 |
| `render` | ⛔ 无 | 渲染档位、引擎版本、scene/assets 声明 |
| `version` | ◐ 应用元数据 + previous_html | 版本号、SDK 版本、最低宿主版本 |

**Action 示例：**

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

`effects` 只允许有限原语：`update_row` / `append_row` / `transition` / `call_service` / `run_task` / `emit_event` / `notify`。复杂逻辑走扩展服务或注册任务，不开放任意服务端 JS。

### 4.2 Human Surface SDK（现有 24 个顶层方法）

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

### 4.3 Human Surface SDK（P1 已落地 / 后续规划）

> 已落地：`device` / `viewport` / `input` / `assets.load` / `engine.mount` / `engine.THREE` / `engine.dispose` / `render.requestTier` / `artifacts.list` / `artifacts.get` / `artifacts.load`。其余（actions、files、voice、askAgent、subscribe、storage、artifact download/share/create）仍为规划。

| 分组 | 方法 | 用途 |
|---|---|---|
| 动作 | `actions.list` / `actions.run` / `actions.preview` | 与 Agent 共用 Action Executor |
| 产物 | `artifacts.list` / `get` / `download` / `share` / `create` / `preview` | 文件/图片/视频/报告 |
| 文件 | `files.pick` / `upload` / `importFromChat` | 任意 MIME、相机/相册/拖拽/粘贴 |
| 语音 | `voice.record` / `transcribe` / `speak` | 复用平台 STT/TTS |
| 设备 | `device` / `viewport` / `input` | 平台/布局/DPR/safe-area/GPU/输入 |
| 3D | `assets.load` / `engine.mount` / `engine.dispose` / `render.requestTier` | 宿主引擎与资产 |
| Agent | `askAgent({question, context})` | 把 App/行/产物上下文交给 Agent |
| 订阅 | `subscribe(type, cb)` | 数据/事件/任务进度 |
| 本地 | `storage.get/set/remove` | 宿主代理 KV（规划） |

### 4.4 Agent Surface（现有 49 个工具）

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

### 4.5 Agent Surface（P1 已落地 / 后续规划）

> 已落地：`app_list_artifacts` / `app_create_artifact` / `app_attach_artifact` / `app_validate_scene` / `app_write_scene` / `app_preview_scene` / `app_set_render`；其余工具仍为规划。

| 工具 | 用途 |
|---|---|
| `app_get_context` | 返回 schema/actions/artifacts/健康/当前行/权限 |
| `app_list_actions` / `app_run_action` / `app_preview_action` | 领域动作调用/预览 |
| `app_validate` / `app_preview` / `app_patch_html` | 语法/绑定/能力校验、截图、局部修改 |
| `app_get_health` / `app_get_errors` / `app_get_usage` | 运行时反馈 |
| `app_get_artifact` | 产物元数据读取（list/create/attach 已落地） |
| `app_import_artifact` / `app_share_artifact` | Chat ↔ App 产物搬运 |
| `app_render_3d` | 异步 3D 渲染作业（validate/preview/write_scene 已落地） |
| `app_subscribe_event` / `app_create_trigger` | 事件 → Agent 任务 |

### 4.6 HTTP API（约 164 条）

| 分组 | 数量 | 代表路径 |
|---|---:|---|
| 应用 | ~115 | `/api/apps`、`/apps/{id}/rows`、`/schema`、`/publication`、`/sources`、`/schedules`、`/tasks`、`/services`、`/ingress`、`/webhooks`、`/bundle` |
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

规划新增：

- `/api/apps/{id}/actions` / `.../actions/{name}/run` / `.../preview`
- `/api/apps/{id}/artifacts` / `.../artifacts/{artifact_id}` / `.../download` / `.../share`
- `/api/apps/{id}/scene` / `.../scene/validate` / `.../scene/preview`
- `/api/apps/{id}/jobs` / `.../jobs/{job_id}`
- `/api/apps/{id}/health` / `.../errors` / `.../usage`
- `/api/apps/{id}/versions` / `.../versions/{v}` / `.../rollback`

### 4.7 能力位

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

扩展原则：高风险能力仍由 Owner 在应用详情页开启；Agent 工具只能设置低风险能力；新增能力不自动继承给旧应用。

### 4.8 事件与自动化

| 平面 | 现状 | 规划 |
|---|---|---|
| 外部事件 `external_events` / `external_deliveries` | ✅ 入站/出站、重试、死信 | — |
| 应用收件箱 `light_app_events` | ✅ 游标/ack、触发器 | 页面 push、`onEvent` |
| 入站入口 `light_app_ingress` | ✅ app-owned、签名、限流 | 模板自带声明 |
| 出站 Webhook | ✅ HMAC、outbox | 事件 schema |
| 应用调度 `light_app_schedules` | ◐ `sync_source` / `snapshot_publication` | `run_agent` / action / 3D job |
| 通知 `notifications` | ✅ 访问申请、HITL、AI 任务 | 产物/3D/运行失败 |
| 事件 → Agent | ⛔ | 行/动作/调度/外部事件触发任务 |
| Action/Artifact 事件 | ⛔ | `app.action.executed`、`artifact.created` |

### 4.9 Render / Engine API（✅ 已落地，P1）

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

> 已落地：`device` / `viewport` / `input` / `assets` / `engine` / `render` 均在 Dashboard 与公开链接 SDK 中；`engine` 仅在 `webgl2` / `webgpu` 档注入。声明式 scene 与 `scene.json` 校验见引擎计划。

### 4.10 错误 / 幂等 / 限额

- 错误码：`APP_*` 统一映射到 `errors.<CODE>`；新增 `APP_RENDER_TIER_UNAVAILABLE`、`APP_ASSET_*`、`APP_ACTION_*`、`APP_CONFLICT`；`APP_3D_JOB_FAILED` 是 job 状态，不放进全局错误表。
- 幂等：`client_request_id`（行）、`(source_id, source_key)`（数据源）、`session_id:op:row`（游戏）、`(service, tool, actor, idempotency_key)`（扩展写）、`expected_version`（CAS）。
- 限额：见 §2.2；公开面 `token+IP` 限流；多实例限流仍为每进程。
- 审计：行历史、工具调用、公开访问、能力变更、集成变更；规划补 action/artifact/3D lineage。

---

## 5. 引擎升级方案

> 详细版见 [MiniApp 引擎升级方案与落地计划](./miniapp-engine-upgrade-plan.md)。本节是总纲中的压缩版。

### 5.1 为什么升级

- **2MB HTML 放不下引擎**：Three.js 压缩后约 600KB，占掉大半预算（装修文档已验证）。
- **跨端**：同一应用已出现在 PC Dashboard、桌面窗口、移动公开链接、IM WebView；P0 已补运行时档位（render profile + 设备/视口/输入）。
- **3D**：装修/产品配置/数字孪生需要 3D；当前已有 2D/2.5D + 3D-lite，异步 3D 作业仍未落地。
- **产物**：3D 模型、贴图、视频需要 Artifact Service；Artifact Service v1 已落地（GLB/图片/视频元数据与签名下载），P2 再补压缩资产。

### 5.2 目标架构

```
App Contract (render profile)
        │
        ▼
Host Runtime (trusted, versioned)
  SDK / input / viewport / device / asset loader
  render tiers: html2d → css3d → svg2.5d → webgl2 → webgpu
        │
        ▼
Artifact / Asset Service
  GLB / video / report, signed + validated（KTX2 在 P2）
        │
        ▼
Human Surface (canvas/HTML)  +  Agent Surface (preview/validate/render)
```

### 5.3 渲染档位

| 档位 | 适用 | 说明 | 回退 |
|---|---|---|---|
| `html2d` | 所有设备 | 当前 HTML/CSS/SVG/Canvas2D | — |
| `css3d` | 所有设备 | 卡片翻转/层叠，不引入引擎 | `html2d` |
| `svg2.5d` | 所有设备 | 轴测/剖切/盒体 | `html2d` |
| `webgl2` | PC + 中高端移动 | Three.js/Babylon、GLB/PBR/动画 | `svg2.5d`（应用提供时）/ `html2d` |
| `webgpu` | PC + 高端移动 | 高画质/compute/后处理 | `webgl2` |
| `native3d` | 桌面/移动原生壳 | 原生引擎/GPU | `webgl2` |
| `stream` | 低端/超大场景 | 宿主侧视频流（同源 `video`/云渲染串流） | `html2d`（应用若有 2.5D 则优先） |

> `native3d` / `stream` 由宿主或原生壳实现，应用不可在 manifest 声明；应用 iframe 冻结了 `RTCPeerConnection` 且 CSP 为 `connect-src 'none'`，页面内不能自己跑 WebRTC。

### 5.4 3D 技术选型

| 方案 | 角色 |
|---|---|
| **Three.js + WebGL2** | 默认 3D 档；生态大、Agent 示例多 |
| **WebGPU** | 高端档；可用时升级，不可用回退 WebGL2 |
| **Rapier（宿主 Worker/WASM）** | 物理/碰撞 |
| **Babylon.js** | 可选高级 runtime（PBR/物理/GUI/XR） |
| **Unity/Godot/云渲染** | 重 3D/CAD/AR 逃生舱，不进核心 |

### 5.5 跨端适配

| 宿主 | 输入 | 建议档位 |
|---|---|---|
| PC 浏览器 | 鼠标/键盘 | `webgl2` / `webgpu` |
| 桌面壳（后续） | 鼠标/键盘/手柄 | `webgpu` / `native3d` |
| 移动浏览器/WKWebView | 触摸/手势/陀螺仪 | `webgl2` / `svg2.5d` |
| Android WebView | 触摸 | `webgl2` / `svg2.5d` |
| IM WebView | 触摸 | `html2d` / `svg2.5d` |
| 公开链接 | 触摸/鼠标 | `svg2.5d` 优先，`webgl2` 可选 |

页面拿 `octopApp.device`（平台/布局/DPR/safe-area/GPU/输入/档位/质量），宿主按能力选档；2D 永远可回退，2.5D 只对提供该视图的应用有效。

### 5.6 资产与场景

- 格式：P1 未压缩 GLB + PNG/JPEG；P2 再引入 Draco/Meshopt/KTX2/Basis + LOD/instancing。
- 加载：`octopApp.assets.load(artifactId) -> ArrayBuffer`，页面 `GLTFLoader.parse()`；P1 不依赖页面 WASM，P2 由宿主 Worker 解码并定义产物契约，页面不直接开 WASM。
- 校验：服务端校验；glTF Validator 官方是 JS/WASM，Python 后端需 Node/JS sidecar 或结构校验；外部 URI 拒绝、解压炸弹上限。
- 场景：声明式 `scene.json`（节点/材质/灯光/相机/交互/数据绑定）+ 命令式 `octopApp.engine` 逃生舱；scene 存储/校验见引擎计划 §5.4。
- 异步：重 3D 走几何内核/扩展服务的 `POST /jobs`（不是 Octop 平台路由），产物进 Artifact，页面/Agent 订阅进度。
- 装修：IR → 内核 → GLB / 渲染图；2D 平面图为权威，3D 只是视图。

### 5.7 安全

- 不加 `allow-same-origin`；页面无 JWT/网络。
- iframe 默认不开 Worker/WASM；WASM/物理/解码在宿主 Worker。
- 宿主 runtime 与 `APP_SDK` 一样**内联注入**；不用宿主 origin 的 `blob:`（opaque-origin iframe 读不到），也不加 nonce/hash（会使 `'unsafe-inline'` 失效）；资产走 bridge/同源代理，`connect-src 'none'` 保持。
- iframe 权限：`fullscreen; gamepad; xr-spatial-tracking; autoplay`；sandbox 可加 `allow-pointer-lock`。
- 公开链接 `sandbox.py` 与 Dashboard 侧 CSP/注入顺序/SDK 方法表必须 parity，使用同一份 SDK 构建产物。
- GPU 预算、帧时间 watchdog、context loss 恢复、隐藏暂停；同步死循环无法被 watchdog 抢占，同 renderer 风险仍需独立 origin/内容域评估。

### 5.8 阶段

| 阶段 | 目标 | 关键交付 | 状态 |
|---|---|---|---|
| **P0 跨端基线** | 同一 HTML 在 PC/移动可用 | device/viewport/input、render profile、2D/2.5D | ✅ |
| **P1 3D-lite** | 宿主 Three.js + WebGL2 + GLB | runtime 注入、3D 资产扩展（基于 P0 Artifact/Media Service v1）、scene、装修 3D、预览、P1 末尾 Form B 评估 | ◐（Form B/性能签收待做） |
| **P2 3D-full** | WebGPU、物理、LOD、异步作业 | quality tiers、Rapier、KTX2/Draco、jobs、Form B 落地（视评估结论） | ⛔ |
| **P3 XR/重 3D** | 逃生舱 | WebXR、原生壳、原生引擎/云渲染 | ⛔（可选） |

---

## 6. 统一路线图

> 2026-12-05 重排。执行顺序以 §6.1 的四阶段为准；「Now / Next / Later」保留为长期分层，不再作为排期表。
>
> 现状速览：引擎 P0 ✅；引擎 P1 ◐（Form B 评估、设备矩阵/性能签收待做）；AI 任务 ✅；AI 预算/成本 ◐；公开看板 ✅；Bundle v2 API ✅（CLI 待做）。细节以 [MiniApp 功能与架构现状](./miniapp-overview.md) 的 2026-12-09 增量为准。

### 6.1 当前四阶段

| 阶段 | 周期* | 主题 | 核心交付 | Gate |
|---|---:|---|---|---|
| **0 收口** | 1–2 周 | 当前分支可验收 | 3D 端到端、性能/回退、CSP/公开链接 parity、AI 预算缺口清单、旧 P0 回归 | 定向测试绿 + 无 CSP 放宽 |
| **1 标杆** | 4–6 周 | 装修 + AI 闭环 | Form B 评估、Agent 生成/校验/截图、AI S1/S2、任务 UI/通知 | PC 60fps / 移动 30fps + 低端回退 |
| **2 分发** | 6–8 周 | 从工具到产品 | Bundle v2、公开看板、IM 认证链接、外部服务 promote、事件/调度收口（Bundle v2 API/公开看板/IM 链接已于 2026-12-09 落地；CLI 与 promote 待做） | 跨主机导入导出 + 公开面安全评审 |
| **3 生态** | 触发式 | 互操作 | Dimina PoC、Taro/uni-app 适配、MCP 门面、市场 | 外部需求 + 法务/安全评审 |

\* 按 2 后端 + 1 前端估算；以 Gate 为准，不以日历为准。阶段 3 不进入主线排期。

### 6.2 Now / Next / Later（长期分层）

| 层次 | 主题 | 内容 | 状态 |
|---|---|---|---|
| **Now** | 应用模型 + 产物 + 治理 | App Contract + Action Executor；Artifact/Media Service v1；版本历史 + JS 错误 + 基础指标；per-user scopes/能力申请；跨端基线 | ✅/◐ |
| **Next** | 双表面 + 3D-lite | Chat ↔ App action/artifact bridge；event→Agent；3D-lite；host KV/share/notification；TS SDK/组件/scene 校验 | ◐ |
| **Later** | 平台化 | WebGPU/物理/LOD/异步 3D 作业；插件/市场/MCP 门面；公开填报；云函数/workflow（按需）；Bundle v2 CLI/promote | ⛔/◐ |
| **不做** | 避免偏离 | 支付/广告/直播/社交关系；NFC/蓝牙/全量传感器；原生小程序运行时；多页/BI/逐帧剪辑；每应用引擎/原生二进制 | — |

### 6.3 依赖

```
阶段 0 收口
  ├─► 引擎 P0 ─► 阶段 1 3D-lite ─► Form B 评估 ─► P2 WebGPU（可选）
  ├─► AI S1/S2 ─► 阶段 1 AI 任务闭环
  └─► 数据/权限/能力清单 ─► 阶段 2 Bundle v2 / 公开看板 / IM 链接
阶段 3（小程序包/生态）依赖阶段 1 的 Artifact + 阶段 2 的身份/分发，不阻塞主线
```

### 6.4 验收口径

| 阶段 | 验收 |
|---|---|
| 阶段 0 | 定向测试绿；无 CSP 放宽；3D 端到端与公开链接 parity |
| 阶段 1 | 装修 PC 60fps / 移动 30fps；低端回退 2.5D；AI 任务有预算/审计；Form B 结论 |
| 阶段 2 | Bundle v2 round-trip（API 已通过）；公开看板快照/撤销/限流（已通过）；事件重复投递幂等；CLI/promote 待补 |
| 阶段 3 | 外部需求 + 法务/安全评审；不改变 HTML 契约 |

---

## 7. 架构不变量与决策

1. **页面无 JWT、无网络**：所有 I/O 走宿主桥。
2. **一个 App Contract，两个表面**：页面和 Agent 不各写一套业务逻辑。
3. **领域逻辑进 Action Executor**：HTML 只保留视图逻辑。
4. **Artifact 是一等公民**：文件/图片/语音/视频/3D 与行、动作、事件并列。
5. **一个事件面、一个调度器、一个 Artifact Service**：不新建第二套总线/队列。
6. **能力先声明后使用**：高风险操作 HITL；新增能力不自动继承旧应用。
7. **2D/2.5D 保底，3D 分档**：3D 是视图，不是权威几何。
8. **引擎由宿主提供**：不把 Three.js/Babylon 内联进每个应用。
9. **不加 `allow-same-origin`、不开放远程任意资产、页面不直接开 Worker/WASM**。
10. **Agent 生成，平台治理**：版本、观测、审计、回滚是 Agent-native 的前提。

---

## 8. 风险与未决项

| 风险/未决 | 说明 | 缓解 |
|---|---|---|
| 范围膨胀 | 定位/功能/接口/引擎一起做，容易失焦 | P0 只做共用底座；3D/生态后置 |
| CSP 放宽 | 宿主 runtime/资产加载扩大攻击面 | runtime 内联注入、不新增 blob/nonce；宿主 Worker、资产校验、SDK 单源/parity 测试 |
| 同 renderer | 3D/死循环可卡宿主 | 帧时间 watchdog、超时熔断；评估独立 origin |
| WebView 碎片化 | iOS/Android/IM 差异 | 能力检测 + 档位降级 + 设备矩阵 |
| Agent 3D 可靠性 | 生成 scene 可能超预算/引用错 | 声明式 scene + 校验 + 截图预览 |
| 资产成本 | 3D/视频存储与生成费用 | 配额、LOD、缓存、异步作业、owner 计费 |
| 文档漂移 | 多份 miniapp-* 文档 | 本文为总纲；现状以 overview、引擎细节以引擎升级计划为准；定期对齐 |
| 多实例限流 | 每进程预算 | 需要时 DB 租约/网关限流 |
| 公开链接资产 | 签名 URL/IDOR | artifact ACL + 显式公开 + 短 TTL |
| 3D 性能 | 移动发热/内存 | 30fps、LOD、动态分辨率、隐藏暂停 |

未决项：

1. iframe 内宿主 runtime vs 宿主侧 3D surface。
2. WebGPU 默认档的设备基线。
3. 3D 是否单独设能力位（当前倾向 manifest 声明）。
4. Artifact 配额与计费。
5. 原生壳（Electron/Tauri/Capacitor）进入近期路线的时机。
6. 公开链接 3D 默认策略。
7. Action effects 的原语边界（是否支持多表事务）。
8. 事件 → Agent 的触发/幂等/预算模型。

---

## 9. 文档地图

| 文档 | 作用 |
|---|---|
| [MiniApp 功能与架构现状](./miniapp-overview.md) | 当前实现事实、API/表/模块索引 |
| [MiniApp 产品定位与路线图](./miniapp-product-plan.md) | 定位、非目标、场景、取舍 |
| [MiniApp 平台蓝图](./miniapp-blueprint.md)（本文） | 总纲：定位/功能/接口/引擎/路线图 |
| [MiniApp 引擎升级方案与落地计划](./miniapp-engine-upgrade-plan.md) | 跨端渲染、3D、宿主 runtime、资产、PR 拆分 |
| [MiniApp 真机测试方案](./miniapp-device-test-plan.md) | 设备矩阵、真机用例、调试度量与 Gate 1 记录表 |
| [MiniApp 修复任务完成状态](./miniapp-fix-status.md) | 本轮修复、2A/2A.1/2A.2 完成项与未闭环索引 |
| [MiniApp 开源容器/跨端框架调研](./miniapp-oss-engine-survey.md) | 外部方案对比与选型建议；结论是不替换 HTML 运行时 |
| [MiniApp AI-native 增强开发计划](./miniapp-ai-native-plan.md) | AI 任务、预算、用量归因 |
| [MiniApp 实施落地计划](./miniapp-implementation-plan.md) | 收敛项、数据所有权、执行顺序 |
| [MiniApp 用户管理与接入方案](./miniapp-identity-access-plan.md) | 身份 v3、guest、邀请、IM 绑定 |
| [MiniApp 事件 API 设计](./miniapp-event-api-design.md) | 收件箱/出站/事件契约 |
| [MiniApp 沙箱加固](./miniapp-sandbox-hardening.md) | 双层沙箱、CSP、WebRTC 冻结 |
| [对话式装修设计 MiniApp](./interior-design-miniapp-plan.md) | 装修场景、IR、几何内核、2.5D |
| [几何内核运行态](./geometry-kernel-runtime.md) | 内核服务/MCP/REST |
| [事件模型](./event-model.md) | 五个事件平面、投递保证 |

---

## 10. 附录

### 10.1 术语

- **App Contract**：schema/actions/events/artifacts/capabilities/scopes/render/version 的集合。
- **Action Executor**：页面和 Agent 共用的领域动作执行器。
- **Artifact**：应用可引用的文件、模型、贴图、视频、报告等。
- **Human Surface**：HTML/2D/2.5D/3D 页面。
- **Agent Surface**：`app_*` 工具、MCP、Chat 编排。
- **Render profile**：应用声明的渲染档位与回退策略。
- **Host Runtime**：宿主注入的受信任 SDK/引擎/资产加载器。

### 10.2 关键限额

| 项 | 上限 |
|---|---|
| 应用/用户 | 50 |
| 表/应用 | 12 |
| 列/表 | 50 |
| 行/表 | 20,000 |
| 单表数据 | 5MB |
| 单元格 | 10,000 字符 |
| HTML | 2MB |
| 素材（当前） | 5MB/文件 |
| 扩展上传 | 50MB |
| 公开面 | token+IP 限流 |
