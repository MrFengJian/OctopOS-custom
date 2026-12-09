# MiniApp 修复任务完成状态

> 快照：2026-12-09，分支 `feature/interior-design-miniapp`，schema **v56**。
>
> 范围：本轮 MiniApp 3D / 事件修复、2A / 2A.1 / 2A.2 加固与 Phase 2B（公开看板 / Bundle v2 / IM 认证链接）的完成状态。本文是状态索引，不替代 [MiniApp 功能与架构现状](./miniapp-overview.md)、[MiniApp 平台蓝图](./miniapp-blueprint.md)、[事件模型](./event-model.md)。
>
> 标记：**✅ 已修复并推送**；**◐ 部分/单进程范围**；**⛔ 未做**。

---

## 0. 结论摘要

- 本轮共 **7 个修复**，已随 4 个提交推送：
  - 3D 档位回退、context loss 回退
  - `app_event` dashboard 消费 + SDK `onEvent`
  - 事件 `replace` 水位、`expert.turn` receipt、事件 retention
  - per-app 事件串行（单进程）
- **Phase 2B 三项功能**（2026-12-09）：公开看板、Bundle v2 API、IM 完整应用认证链路已实现，当前在**工作区，尚未提交/推送**（见 §8）。
- **2A 基线项**（app-scoped 幂等、ImportResult delivery、调度加固、公开面安全）已在 v41/v49 等版本落地，本轮复测通过。
- 功能验证：Android 浏览器、微信 WebView、macOS Safari/Chrome 3D 通过；数据编辑/刷新、CAS、新增记录、context loss 通过。
- 当前未闭环的**最高风险**是跨进程事件顺序、payload/PII 治理、手工 `replace` 水位；分发层剩余 CLI/promote/公开页实时刷新。
- 全量 `make all` 未跑；本轮使用定向回归 + lint + typecheck 验证。

---

## 1. 已修复并推送

| # | 修复 | Commit | 状态 |
|---|---|---|---|
| 1 | WebGL2 不可用时跳过 `svg2.5d` 回退 | `432f2462` | ✅ |
| 2 | context loss 后 canvas 空白、不回退 | `432f2462` | ✅ |
| 3 | `app_event` 帧没有 dashboard 消费者 | `8a441d5d` | ✅ |
| 4 | `replace` 旧快照可覆盖新数据 | `41f2f37a` | ✅ |
| 5 | `expert.turn` 崩溃重试重复执行 | `41f2f37a` | ✅ |
| 6 | `team_events` / `light_app_events` 保留期缺失 | `41f2f37a` | ✅ |
| 7 | 同一 app 的事件投递并发/乱序 | `cd9be569` | ✅（单进程） |

### 1.1 3D 档位回退

- **问题**：设备不支持 WebGL2 时，`chooseRenderTier` 直接选 `html2d`，跳过了应用声明的 `svg2.5d` fallback。
- **修复**：`renderTier.ts` 与 `app_sdk.js` 的 `chooseTier` 优先使用声明的 fallback；只有 fallback 不可用时才落到 `html2d`。
- **回归**：`renderTier.test.ts` 8 tests；`sdk.test.ts` 24 tests；Chrome `--disable-webgl` 与真机回退验证。
- **文件**：`dashboard/src/components/MiniAppFrame/renderTier.ts`、`src/octop/infra/apps/app_sdk.js`。
- **Commit**：`432f2462`。

### 1.2 context loss 回退

- **问题**：WebGL context 丢失后 canvas 空白，页面仍显示「3D 视图」，没有提示或回退。
- **修复**：`engine_runtime.js` 监听 `webglcontextlost`，派发 `octop:engine-context-lost`；装修页监听后切回 2.5D 并提示。
- **回归**：`engineRuntime.test.ts`（事件 detail + `preventDefault`）；Playwright `WEBGL_lose_context` 真机/本地验证。
- **文件**：`src/octop/infra/apps/engine_runtime.js`、`src/octop/infra/apps/system_templates/interior-plan/app.html`。
- **Commit**：`432f2462`。

### 1.3 `app_event` dashboard 消费 + SDK `onEvent`

- **问题**：worker 已推送 `app_event`，但 dashboard 没有消费；页面只能轮询 `events()`。
- **修复**：
  - `useDashboardPushToast` 解析 `app_event` 并广播 DOM 事件；
  - `MiniAppFrame` 按 `app_id` 过滤后 postMessage 到 iframe；
  - SDK 新增 `octopApp.onEvent(cb)` 与 `octop:app-event` DOM 事件。
- **回归**：`appEventFrame.test.ts` 4、`MiniAppFrame/index.test.tsx` 11、`sdk.test.ts` 24。
- **文件**：`dashboard/src/utils/appEventFrame.ts`、`dashboard/src/hooks/useDashboardPushToast.tsx`、`dashboard/src/components/MiniAppFrame/index.tsx`、`src/octop/infra/apps/app_sdk.js`。
- **Commit**：`8a441d5d`。

### 1.4 事件 `replace` 水位

- **问题**：事件驱动的 `app.import(mode="replace")` 没有快照水位，旧事件或部分快照可能覆盖新数据。
- **修复**：
  - 迁移 055 新增 `light_app_import_watermarks`；
  - worker 按 `(app, table, source)` 比较 `snapshot_version` / `occurred_at`；
  - 旧快照 ignore + `light_app_import_stale_total`，不覆盖数据。
- **回归**：`test_app_import_replace_ignores_stale_snapshot`。
- **文件**：`src/octop/infra/db/migrations/055_event_import_watermarks.{sql,pg.sql}`、`src/octop/infra/db/repos/app_import_watermarks.py`、`src/octop/infra/events/worker.py`。
- **Commit**：`41f2f37a`。

### 1.5 `expert.turn` receipt

- **问题**：LLM turn 成功但 `finish(delivered)` 前崩溃时，租约过期会再次执行。
- **修复**：
  - `CronDeliveryService` 在 LLM 成功后、推送前调用 `on_turn_complete`；
  - worker 在 `external_deliveries.result_json` 写 `turn_key` / `turn_state=completed`；
  - 重试看到 marker 直接标记 delivered，不重跑；失败路径 `preserve_result` 保留 marker。
- **回归**：`test_expert_turn_skips_completed_receipt`、`test_expert_turn_failure_preserves_receipt`、CronDelivery callback 测试。
- **文件**：`src/octop/infra/cron/delivery.py`、`src/octop/infra/events/expert_target.py`、`src/octop/infra/events/worker.py`、`src/octop/infra/db/repos/external_deliveries.py`。
- **Commit**：`41f2f37a`。

### 1.6 事件 retention

- **问题**：`light_app_events` 只在写入时 prune；`team_events` 没有清理。
- **修复**：`ExternalEventWorker.cleanup` 同时清理 30 天前的 `external_events`、`light_app_events` 和**已消费**的 `team_events`。
- **回归**：`test_cleanup_removes_expired_events`。
- **文件**：`src/octop/infra/db/repos/app_events.py`、`src/octop/infra/db/repos/team_events.py`、`src/octop/infra/events/worker.py`。
- **Commit**：`41f2f37a`。

### 1.7 per-app 事件串行

- **问题**：`MAX_CONCURRENT_APP=4`，同一 app 的 `app.import` / `app.inbox` / `app.refresh` 可并发，`append`/`upsert` 可能乱序。
- **修复**：worker 内按 `app_id` 加 `asyncio.Lock`；同 app 串行、不同 app 并行；新增 `external_delivery_app_serialized_total`。
- **范围**：**单进程**；跨进程 `ordering_key` 未做。
- **回归**：同 app 投递不重叠且顺序 first→second；不同 app `max_active == 2`。
- **文件**：`src/octop/infra/events/worker.py`、`src/octop/infra/metrics.py`。
- **Commit**：`cd9be569`。

---

## 2. 2A 基线（已存在，本轮复测）

| 项 | 状态 | 说明 |
|---|---|---|
| 事件 app-scoped 幂等 | ✅ | v41，`UNIQUE(app_id, event_id)` |
| ImportResult 写入 delivery | ✅ | v41，`result_json` 不落行值 |
| 调度租约/心跳/快照唯一索引 | ✅ | v49，`snapshot_publication` 唯一索引 |
| 公开面 token 撤销 / PII / no-store / 限流 | ✅ | `public_apps.py` + 测试 |
| `app_event` dashboard 消费 | ✅ | 本轮 `8a441d5d` |
| `replace` 水位 / `expert.turn` receipt / retention | ✅ | 本轮 `41f2f37a` |
| per-app 单飞 | ✅（单进程） | 本轮 `cd9be569` |

---

## 3. 验证记录

### 3.1 自动化

```text
tests/unit/events + tests/unit/cron + tests/unit/db/test_db_pool.py：217 passed
tests/unit/apps + tests/integration/test_external_events_api.py：607 passed
tests/integration/test_external_events_api.py（2A.2 后）：7 passed
MiniApp Vitest：93 passed
make lint：通过
make typecheck：通过（740 files）
git diff --check：通过
```

### 3.2 真机

| 平台/入口 | 结果 |
|---|---|
| Android 浏览器 3D | PASS |
| 微信 WebView | PASS |
| macOS Safari | PASS（3D） |
| macOS Chrome | PASS（3D） |
| Dashboard 登录态 | PASS |
| 公开链接只读 / CSP / context loss | PASS |
| 数据编辑 + 5 秒刷新 | PASS |
| 并发 CAS 409 | PASS |
| 新增记录 + 3D 可见 | PASS |

### 3.3 未覆盖

- iPhone Safari 真机
- 真实低端机回退（本地禁用 WebGL 已覆盖）
- 真机 FPS / 首帧 / 内存
- 全量 `make all` / CI

> 本轮 pre-commit 使用 `SKIP_PRECOMMIT=1` 跳过（本机 bwrap/全量测试限制）；提交前已跑定向回归、lint、typecheck。

---

## 4. 未闭环

| 项 | 影响 | 建议 |
|---|---|---|
| **跨进程 `ordering_key`** | 多实例部署时同一 app 仍可能乱序；单进程已串行 | 需要多实例/HA 时加 `ordering_key` + DB lease |
| **payload / PII 治理** | 完整 payload 进入 external events / expert prompt，无字段级脱敏；保留 30 天，备份会带上 | 对外合规前必须做 |
| **手工/Agent `replace` 无水位** | 水位只在事件驱动路径生效；UI/Agent 直接 replace 仍可被旧快照覆盖 | 把水位下沉到 `import_rows` |
| **`app_event` 只推 owner** | 协作者只能轮询，收不到实时事件 | 推给有 view 权限的成员 |
| **`expert.turn` 极端窗口** | LLM 完成到 receipt 写入之间崩溃仍可能重跑一次 | 外部副作用保持幂等 |
| **`hitl_pending` / 未消费 team event** | 控制表可能增长 | 统一清理任务 |
| **全量 `make all` / CI** | Windows/PostgreSQL 与全量套件未验证 | 合并/发布前补跑 |
| **iPhone / 低端机 / FPS** | 设备矩阵与性能未签收 | Gate 1 补测 |
| **Phase 2B 剩余** | Bundle v2 CLI、外部服务 promote、公开看板实时刷新/board 作用域 bridge 未做 | 按分发与运维需求排期 |
| **AI S1/S2** | 预算预扣/结算、per-app 成本可观察未做 | 放量前补 |
| **Form B / 3D P2** | 宿主侧 3D surface 未评估；WebGPU/物理未启动 | P1 末尾评估 |
| **公开链接事件** | 公开页无实时推送，只能手动刷新 | 按需补 |

---

## 5. 提交记录

| Commit | 内容 |
|---|---|
| `cd9be569` | per-app 事件串行 + metric |
| `41f2f37a` | replace 水位、expert.turn receipt、retention |
| `8a441d5d` | `app_event` dashboard 消费 + SDK `onEvent` |
| `432f2462` | 3D 档位回退、context loss、真机测试方案 |
| `d1d1219c` | render profile、artifact、scene runtime、3D 视图（功能基座） |

> Phase 2B（§8）尚未提交，提交后在此补 commit。

---

## 6. 验证命令

```bash
uv run pytest tests/unit/events tests/unit/cron tests/unit/db/test_db_pool.py -q
uv run pytest tests/unit/apps tests/integration/test_external_events_api.py -q
cd dashboard && npx vitest run src/components/MiniAppFrame src/utils/appEventFrame.test.ts
cd dashboard && npx tsc -b
make lint
make typecheck
```

---

## 7. 相关文档

- [MiniApp 功能与架构现状](./miniapp-overview.md)
- [MiniApp 平台蓝图](./miniapp-blueprint.md)
- [事件模型](./event-model.md)
- [MiniApp 事件 API 设计](./miniapp-event-api-design.md)
- [MiniApp 真机测试方案](./miniapp-device-test-plan.md)
- [MiniApp 开源容器/跨端框架调研](./miniapp-oss-engine-survey.md)
- [平台问题与修复](./platform-issues-and-remediation.md)

---

## 8. Phase 2B 增量（2026-12-09，工作区，待提交）

| # | 交付 | 状态 | 入口 |
|---|---|---|---|
| 1 | 跨主机 Bundle v2 | ✅ API | `GET /api/apps/{app_id}/bundle`、`POST /api/apps/bundle/preflight`、`POST /api/apps/bundle/import` |
| 2 | 公开看板 | ✅ | `GET/POST/DELETE /api/boards/{id}/share`、`GET /api/public/boards/{token}`、`GET /p/board/{token}` |
| 3 | IM 完整应用 | ✅ 复用既有链路 | `/login/app-access` + `POST /api/auth/app-access/preview|exchange` + app-scoped JWT |

### 8.1 跨主机 Bundle v2

- 复用 backup/restore v3：HTML、schema、rows、assets、artifacts、capabilities、integrations、render；不携带 secret。
- 导入生成新 `app_id`；恢复后集成/调度保持 disabled，connector 需重新绑定。
- `/bundle` 系列是产品语义别名，底层仍走 `backup_app` / `preflight_restore_app` / `restore_app`。
- **未做**：`octop app export/import` CLI。

### 8.2 公开看板

- schema v56：`miniapp_boards.share_token_hash` / `share_created_at`；token 只存 SHA-256，创建/轮换时返回一次。
- 公开页 `/p/board/{token}` 只读，按格嵌入各应用**已发布**的 `/p/{app_token}`；未发布显示占位。
- `no-store`、`noindex`、按 token+IP 限流；撤销/轮换立即 404。
- 前端 Board 页提供分享/轮换/撤销并复制链接。
- **未做**：board 作用域 HTML/rows 端点、公开页实时推送、每格 board token 校验。

### 8.3 IM 内完整应用

- 审计确认既有实现：`app_share_link(mode="auto")` 在已绑定私聊返回 `/login/app-access?code=...`；确认页兑换 app-scoped JWT（2 小时、单次 code），进入独立全屏运行时。
- 复测：`tests/integration/test_app_access_api.py` 4 passed；`tests/unit/apps/test_tools.py -k share_link` 11 passed。

### 8.4 验证记录

```text
tests/unit/apps/test_boards.py + tests/integration/test_boards_api.py + tests/unit/db/test_db_pool.py：45 passed
test_bundle_export_import_aliases + test_app_access_api.py：4 passed
test_tools.py -k share_link：11 passed
tests/unit/i18n：82 passed
make lint：通过
make typecheck：通过
cd dashboard && npx tsc -b：通过
BoardView.test.tsx：2 passed
```
