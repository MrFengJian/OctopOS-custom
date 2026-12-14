# Octop 企业交付与多机演进实施方案

> Status: Proposed（方案文档，尚未实施）
> Date: 2026-12-14
> Scope: 外部集成、行业方案交付、依赖服务、Ops Plane、主备 HA、分层双活、MiniApp 并发一致性
> Audience: 架构、后端、交付/运维

---

## 0. 摘要

1. Octop 当前是**单进程、单活跃写者**：ADR 001 选择单进程无外部队列，ADR 002 明确 `Single active Octop writer; no multi-instance write promise`，路线图把范围定为“单节点、自托管”，多节点集群不在路线内。企业多机要求必须先做架构决策，不能当作部署配置。
2. 建议分两级交付：**L1 主备 HA（active-passive）** 先满足高可用与故障切换；**L2 分层双活（split-plane）** 在确有“双节点同时服务”需求时再做。全双活、多租户、自动扩缩不在本期。
3. **切换 PostgreSQL 不是换连接串**：SQLite 的 `BEGIN IMMEDIATE` 掩盖了追加幂等、结构变更、统计计数等并发问题；PG 下这些问题会暴露。因此工作流 A（正确性）必须先于/同步于 PG 化与 HA。
4. 多机双活的工程量大头在 **Agent 运行时与 IM Channel 的归属、本地 harness 状态外置**，不在 MiniApp 数据层。
5. 外部集成与行业交付走 **Integration Manifest + Solution Pack + Dependency Bundle + Ops Plane**；该工作流可与 A/B 并行。
6. MiniApp 一致性可以承诺**行级乐观并发 + 幂等 + 至少一次事件**；当前不能承诺多实例整体安全：追加幂等在 PG 上会 500、结构变更/整表 replace 跨实例不互斥、统计/限额会漂、同 app 事件会乱序、限流为每进程。

---

## 1. 目标与非目标

### 1.1 目标

1. 企业私有化可交付：主备 HA、LB 健康检查、自动故障切换、可配置 RTO/RPO。
2. MiniApp 多用户并发有明确一致性契约：行级 CAS 不丢更新、追加幂等、事件至少一次。
3. 第三方服务/数据接入统一声明：一份 `IntegrationManifest` 投影到连接器、MCP、MiniApp 服务/数据源、事件订阅。
4. 行业方案可复制：`Solution Pack` 声明式安装/升级/回滚；依赖服务用 `Dependency Bundle` 声明，不由 Octop 服务端编排。
5. Ops Plane：统一资产清单、健康、生命周期、指标与告警；只做业务运维面，不做通用容器编排/自动扩缩。

### 1.2 非目标

- 多租户 SaaS、跨地域全双活、分布式事务、会话级状态迁移。
- 通用容器编排器、自动扩缩执行、自动修复闭环。
- CRDT/实时协同编辑、exactly-once 事件、跨表/跨应用 ACID。
- 让核心默认依赖外部服务：核心仍默认 SQLite + 本地存储；HA profile 才要求 PostgreSQL/对象存储。
- 在 Octop 服务端挂 `docker.sock` 或调用 Kubernetes API。

### 1.3 两条交付 profile

| Profile | 形态 | 适用 | 关键要求 |
|---|---|---|---|
| **L1 主备 HA** | 2+ 节点，LB 健康检查，单主运行全量运行时 | 企业私有化、单客户/单组织 | 共享 PG、对象存储、leader 选举、readiness、迁移锁 |
| **L2 分层双活** | API/MiniApp 池多副本；Agent/Gateway 单主或分片；Worker DB 租约 | 需要双节点同时服务、MiniApp/公开页水平扩展 | 角色拆分、Agent/Channel 归属、WS 广播、全局配额 |

---

## 2. 现状与关键约束

### 2.1 单进程与单写者

| 事实 | 来源 |
|---|---|
| ADR 001 选择单进程、无外部队列、无独立 worker；代价是“只能纵向扩展、不能水平扩 worker” | `docs/adr/001-single-process-model.md:12-29` |
| ADR 002 明确 `Single active Octop writer; no multi-instance write promise`，并强调 PG 只是可选存储，不是第二个 Octop 实例 | `docs/adr/002-database-backends.md:44`、`:70` |
| 路线图范围是“单节点、自托管”；多节点集群/分布式内核与 ADR 001/002 冲突；跨节点方案是“每节点一个 Octop + Bridge 协调” | `docs/agent-os-roadmap.md:6-7`、`:33` |
| 路线图明确不做分布式事务、会话级状态迁移、共享上下文 | `docs/agent-os-roadmap.md:170` |
| 整个栈在一个进程；启动树包含一个全局 `AgentManager`、每 agent 的 `ChannelManager`、`WebSocketHub`、进程级 `CronManager` | `docs/architecture.md:32-34`、`:43-63` |
| `launch.py` 保留了 `workers` 参数，但先 `OctopServer.start()` 再 `uvicorn.Server.serve()`；TLS 双端口强制 `workers=1`；没有 >1 worker 的测试 | `src/octop/launch.py:76-77`、`:95-100`、`:138-149` |

**结论**：`--workers > 1` 不能作为 HA 方案；每个 worker 会各建一套 Scheduler/Channel/Agent 状态，导致重复执行与状态分裂（`docs/platform-issues-and-remediation.md:504-512`）。

### 2.2 运行时状态：进程内与节点本地

| 组件 | 现状 | 多机后果 |
|---|---|---|
| Agent 运行时 | 每个实例启动所有 enabled agent；注册表、生命周期锁、thread 锁在进程内（`src/octop/infra/server.py:588-594`、`:696-706`、`src/octop/infra/agents/manager.py:544-547`、`:3370-3380`） | 同一 agent 在两个节点各跑一份，重复写 `last_state`；没有节点归属/路由 |
| Harness 状态 | sessions JSONL、`checkpoints.sqlite`、`memory.sqlite` 直接写本地工作区，远程 backend 只覆盖内容文件（`docs/architecture.md:130-131`；已安装 `octop_harness/agent.py:118-128`、`:1172-1174`、`:1859`） | 故障切换丢会话；共享 FS 会出现两个 SQLite writer |
| 版本化历史 | 当前要求 SQLite 控制面：非 SQLite 时直接抛错（`src/octop/infra/server.py:602-623`） | PG HA 与该功能存在冲突，需先确认/改造 |
| IM 渠道 | 网关启动时注册所有 enabled DB channel（`src/octop/infra/gateway/gateway.py:371-398`）；`ChannelRow` 无 owner/lease（`src/octop/infra/db/repos/channels.py:12-22`）；渠道连接以长轮询/持久 WS 为主 | 两个节点抢同一账号：轮询分裂/被踢、重复 WS、会话交错 |
| 定时/巡检/清扫 | `CronManager` 每进程 APScheduler（`src/octop/infra/cron/manager.py:66-98`）；proactive 每 agent 循环（`src/octop/infra/proactive/scheduler.py:177-186`）；team sweeper 仅本地 flag（`src/octop/infra/agents/teams/sweeper.py:70-78`） | 多实例重复执行、重复扣费 |
| WebSocket | `WebSocketHub` 连接/订阅/回放都在内存（`src/octop/infra/gateway/ws/ws_hub.py:108-124`）；通知 socket 同样本地（`src/octop/api/routers/chat/notify_ws.py:43-57`） | 连在 A 的客户端收不到 B 产生的推送 |
| 迁移 | 启动时 `run_migrations` 无 advisory lock；版本检查在事务外（`src/octop/infra/db/migrate.py:3830-3843`、`:65-75`） | 同时启动重复 DDL/失败 |
| 健康 | `/api/health` 固定返回 `ok:true`，无 readiness/leader 信号（`src/octop/api/routers/health.py:12-32`） | LB 无法区分 active/standby |
| 客户端 IP | `X-Forwarded-For` 只信任 loopback（`src/octop/api/common/client_ip.py:44-56`） | LB 后限流/审计看到的是 LB IP |
| TLS/Setup | ACME challenge 在内存（`src/octop/infra/setup/tls/challenge.py:1-26`）；TLS manager 模块单例（`src/octop/infra/setup/tls/manager.py:59-61`、`:256-258`）；wizard 持久化到本地 `config.json` 并只 rebind 当前进程（`src/octop/api/routers/setup.py:292-312`） | 只有签发实例能应答 challenge；其他实例不知道新 DB |
| 限流/指标 | MiniApp 限额每进程（`src/octop/infra/apps/limits.py:1-45`）；ingress/webhook 滑动窗口每进程（`src/octop/infra/events/rate_limit.py:1-36`）；`METRICS` 是模块单例（`src/octop/infra/metrics.py:111`）；`/admin/metrics` 只返回当前进程（`src/octop/api/routers/admin.py:79-90`） | N 个实例 = N 倍配额；指标不可直接聚合 |

### 2.3 MiniApp 数据路径审计结论

**已经可靠的**：

- 行更新/删除是 `row_id + version` CAS；同事务 `SELECT` → 校验 `expectedVersion` → `UPDATE ... WHERE version=<事务内读到的版本>`，冲突映射 409 `APP_CONFLICT`。即使不传 `expectedVersion` 也不会静默覆盖（`src/octop/infra/db/repos/apps.py:766-826`、`src/octop/infra/apps/service.py:6395-6407`；删除 `src/octop/infra/db/repos/apps.py:828-874`）。
- `data_version = data_version + 1` 与行写入同事务，跨实例安全（`src/octop/infra/db/repos/apps.py:1100-1121`）。
- scheduler 与 task claim 是条件 UPDATE + lease fencing（`src/octop/infra/db/repos/app_schedules.py:306-386`、`src/octop/infra/db/repos/app_tasks.py:196-250`）。
- 外部事件去重、team_events 序列在 PG 上有并发修复（`src/octop/infra/db/repos/external_events.py:86-96`、`src/octop/infra/db/repos/team_events.py:77-93`）。

**仍有缺口**：

| 缺口 | 证据 | 影响 |
|---|---|---|
| 追加幂等 SELECT-then-INSERT | `src/octop/infra/db/repos/apps.py:466-522`、`src/octop/infra/db/repos/app_events.py:67-86`；唯一索引在 `src/octop/infra/db/migrations/028_light_app_rows.pg.sql:29-31` | PG 并发同 key 触发未捕获 `UniqueViolation`，返回 500 而非已有行 |
| 结构变更/整表 replace 仅进程内锁 | `src/octop/infra/apps/service.py:244-264`、`src/octop/infra/db/repos/apps.py:897-975`、`:1059-1071` | 跨实例不互斥；schema 先提交、行后重写，单实例也非原子；并发 replace 可能留下两份行集 |
| 统计/限额读-改-写 | `src/octop/infra/db/repos/apps.py:1108-1132`、`src/octop/infra/apps/service.py:4476-4493` | PG 并发丢更新，`MAX_ROWS`/`MAX_CSV_BYTES` 可能超限；字节口径 char/UTF-8 不一致 |
| 状态机先读后写 | `src/octop/infra/apps/service.py:3051-3075`、`:6384-6395` | 不传 `expectedVersion` 时，并发提交可能让非法转移基于新状态写入 |
| 事件顺序/receipt | `src/octop/infra/events/worker.py:166-171`、`:475-502`、`src/octop/infra/db/repos/external_deliveries.py:139-199` | 同 app 单飞是进程内；finish 无 lease fencing；60s 租约可能重领长 import；收件箱游标 `id > since` 在 PG 上可能漏事件 |
| 触发器事件 | `src/octop/infra/apps/service.py:4505`、`:6408` | 事件在行提交后才写，崩溃会丢 |
| Task runner 无心跳 | `src/octop/infra/apps/task_runner.py:118-165` | 300s 租约到期另一实例重领，第一个仍在跑 |
| 手动 source run 无租约 | `src/octop/infra/apps/service.py:10830-10893` | 定时/手动/app.refresh 可能重叠 |
| AI 任务绕过 LLM 限额 | `src/octop/infra/apps/limits.py:1-45` 与 `src/octop/infra/apps/tasks.py`/`src/octop/infra/apps/task_runner.py` 无 `app_llm_slot` 引用 | 连每进程的 LLM 并发/频率上限都未走 |
| 测试覆盖 | `tests/integration/test_postgresql_control_plane.py:347`、`:383` 用线程；MiniApp 测试基本 SQLite-only | 上述 PG 并发问题没有回归防线 |

### 2.4 外部集成与交付现状

已有的积木：

- 连接器目录与 MCP 三种模式：`src/octop/infra/connectors/catalog.json`、`docs/connectors.md`。
- MiniApp 外部服务/数据源/入站/出站事件：`docs/miniapp-overview.md` §2.7、§2.13、§2.10。
- 外部事件平面与投递契约：`docs/event-model.md:14-21`、`:179-183`、`:191-198`。
- 专家模板 = `manifest.json` + `SOUL.md` + `skills/`：`src/octop/infra/agents/experts/catalog.py:1-10`；published expert 快照：`experts/publish.py:1`。
- MiniApp Bundle v2（内容 + 声明，不含 secret）：`docs/miniapp-platform-roadmap.md:432-460`。
- Extension Bundle 雏形（compose + migrations + scripts + 验签）：`docs/video-workbench-implementation-plan.md:601-675`。
- 装配包思想（内核原语 + 应用层装配）：`docs/agent-os-overall-plan.md:91-116`。

缺口：

- 同一第三方系统要在 connector catalog、`light_app_services`、`light_app_sources`、`external_sources/subscriptions`、Agent MCP 配置里描述多次。
- 没有跨实例的 Solution Pack 安装/升级/回滚台账；published expert 与 Bundle v2 只覆盖单类资产。
- 没有依赖服务生命周期管理（声明、健康、升级、备份 hook）。
- 没有统一的 Ops 资产/健康/指标入口。

---

## 3. 目标架构

### 3.1 L1 主备 HA

```text
                 LB（健康检查 / 故障切换）
                  │
        ┌─────────┴─────────┐
        ▼                   ▼
  Octop active        Octop standby
  全量运行时           只起 HTTP + readiness
        │                   │
        └─────────┬─────────┘
                  ▼
        PostgreSQL 主 + 备
        对象存储（工作区/素材/备份）
        harness 状态：PG 或共享单写卷
```

规则：

1. 只有 leader 启动 AgentManager、ChannelManager、Cron、Proactive、事件 worker、TLS 续期、备份调度。
2. leader 通过 PG 会话级 advisory lock 或 lease 表选举；失租即自我 fence，停止接活。
3. `/api/health/ready` 检查 DB、schema 版本、存储、leader、harness；standby 返回 503。
4. 迁移在 `pg_advisory_lock` 下执行；schema 版本不匹配拒绝启动。
5. `OCTOP_HA=1` 强制 PostgreSQL；拒绝 SQLite。
6. LB 终止 TLS 优先；或 leader 独占 ACME。

### 3.2 L2 分层双活

```text
                    LB（路径路由 / 粘性）
      ┌──────────────┼──────────────────┐
      ▼              ▼                  ▼
  API pool       Agent/Gateway pool   Admin/API
  MiniApp/公开页   单主或按 agent 分片   任意 API
  N 副本            sticky by agent
      │              │
      └──────┬───────┘
             ▼
   PostgreSQL + 对象存储 + 全局配额/WS 广播
```

| 平面 | 多副本 | 做法 |
|---|---|---|
| MiniApp 数据/公开页/认证 | 可以 | 无状态 API；PG + 对象存储；JWT 无状态 |
| Agent 对话/工具 | 单主或分片 | DB 注册表 + 租约；按 `agent_id` 粘性/一致性哈希；thread 级 DB 锁 |
| IM Channel | 每账号单主 | 每 channel 行 DB advisory lock/lease；长轮询/WS 只能一个 owner |
| Cron/事件 worker | 可以 | DB 租约 + 条件 UPDATE；每 job 只执行一次 |
| WebSocket 通知 | 需外置 | PG `LISTEN/NOTIFY` 或 Redis pub/sub；轮询兜底 |
| 限流/配额 | 需外置 | DB token bucket 或 Redis；否则每实例一份预算 |

### 3.3 外部集成契约：Integration Manifest

目标：声明一次，投影到现有表与执行器，不新增第二套投递引擎。

```json
{
  "schema_version": 1,
  "id": "qcc",
  "version": "1.2.0",
  "compat": {"octop": ">=1.4 <2.0"},
  "transport": {"kind": "mcp", "mode": "gateway"},
  "auth": {"kind": "oauth2", "fields": ["client_id", "client_secret"]},
  "tools": {
    "read":  [{"name": "search_company", "input_schema": {}, "returns": "records"}],
    "write": [{"name": "create_lead", "risk": "sensitive",
               "idempotency": "required", "confirmation": "app_owner"}]
  },
  "data": {"entities": [{"name": "orders", "key": "order_id", "cursor": "updated_at"}]},
  "events": {"inbound": ["order.created"], "outbound": ["lead.created"]},
  "limits": {"rpm": 60, "timeout_s": 20, "max_bytes": 5242880}
}
```

投影：

```text
Integration Manifest
  ├─ connector catalog entry + credential fields  → 连接器实例
  ├─ MCP server 配置                              → Agent 工具挂载
  ├─ light_app_services                           → 页面只读/写服务
  ├─ light_app_sources                            → 表同步 mapping
  └─ external_sources / external_subscriptions    → 入站/出站事件
```

两档实现：

- **Tier 1（无代码）**：MCP server 或 HTTP JSON + mapping；行业交付/伙伴维护。
- **Tier 2（代码）**：Python gateway adapter；平台发版，不进客户包。

规则：manifest 不含 secret；投影行带 `managed_by` / `manifest_digest`；事件目标仍由 owner 预配置，payload 不能选 target。

### 3.4 Solution Pack 与 Dependency Bundle

```text
solution.json
agents/
  front-desk/{manifest.json,SOUL.md,skills/...}
teams/
  store-ops.json
apps/
  customer-followup/{template.json, schema.json, seed.csv}
integrations/
  wecom.json
  qcc.json
automation/
  schedules.json
  event-subscriptions.json
policies/
  capabilities.json
  host-policy.json
  quotas.json
locales/
  zh.json / en.json
deps/
  video/
    dependency.json
    compose.yml
    .env.example
    migrations/
    scripts/healthcheck.sh
    scripts/backup.sh
    SHA256SUMS
    bundle.sig
```

`dependency.json` 关键字段：`kind`、`protocols`、`deploy.modes`（`external` / `compose` / `helm`）、镜像 digest、endpoint/health/version、`secret_ref`、volumes/backup hooks、resources、`compat`、`required`。

部署模式：

| 模式 | 做法 | 权限边界 |
|---|---|---|
| `external` | 只声明 endpoint + 健康检查 | Octop 只读健康、绑定 secret |
| `compose` | 渲染 Compose 片段/override | Octop 只渲染；`octop-deploy`/运维执行 |
| `helm` | 渲染 values/chart | Octop 只输出；不调用 K8s API |

### 3.5 Ops Plane

范围：Inventory（方案/依赖/MiniApp/Agent/连接器）、Health（探针/版本/漂移/失败任务）、Lifecycle（安装/升级/备份/发布/回滚/禁用）、Observability（metrics/audit/usage/deliveries）、Adapters（compose/k8s/external 只渲染/读状态）。

规则：

1. 只读优先；写操作显式、幂等、可 dry-run、可审计；破坏性操作要审批。
2. 期望状态存 Octop，实际状态来自探针；v1 不做后台自动收敛。
3. Octop 服务端不持有宿主编排凭据。
4. 告警复用 `notifications` + 出站 Webhook；指标 Prometheus/OTel 导出，不自建 TSDB/APM。

---

## 4. MiniApp 一致性契约

### 4.1 已有保证

| 场景 | 机制 | 多实例 |
|---|---|---|
| 同一行并发更新 | `row_id + version` CAS，冲突 409 `APP_CONFLICT` | 成立 |
| 行删除 | 同上 CAS | 成立 |
| `data_version` | 与行写入同事务 `+1` | 成立 |
| 行变更历史/审计 | `light_app_row_history`、`audit_log` | 成立 |
| 行级权限/PII | `row_scope`、`member_visible`、读时脱敏 | 成立（授权） |
| scheduler/task claim | 条件 UPDATE + lease fencing | 成立 |

### 4.2 多实例缺口与修法

| 缺口 | 修法 |
|---|---|
| 追加幂等 PG 唯一冲突 → 500 | `INSERT ... ON CONFLICT DO NOTHING` + 回查；覆盖 source-key、收件箱、扩展写操作 |
| 结构变更/整表 replace 跨实例不互斥 | app/table 级 `pg_advisory_xact_lock`；`schema_version` CAS + `migrating/ready` 状态 |
| 并发 replace 留两份行集 | 同上表级锁 + 单事务或可恢复两阶段 |
| 统计/限额读-改-写 | 条件 UPDATE 增量（`WHERE row_count < max`）；统一 UTF-8 字节口径 |
| 状态机先读后写 | 服务层强制 CAS 或表级锁 |
| 同 app 事件顺序 | `ordering_key` + per-app DB 租约；`finish` lease-fenced；长 import 心跳 |
| 收件箱游标漏事件 | 按提交顺序游标或重叠读取 + ack；`event_id` 冲突回查 |
| 触发器事件丢失 | 行写入同事务写事件/outbox |
| Task runner 重跑 | 心跳 + 失租取消；手动 source run 走 lease |
| AI 任务绕过限额 | 接入 `app_llm_slot`；全局 token bucket/Redis |
| 限流每进程 | DB token bucket 或 Redis；N 实例共享预算 |
| 测试覆盖 | 两实例共享 PG 的并发测试夹具 |

### 4.3 对客户可承诺

| 承诺 | 内容 |
|---|---|
| 行级一致性 | 同一行并发更新只有一个成功，其余 409；不丢更新（更新路径已按事务内版本 CAS；建议页面仍传 `expectedVersion`） |
| 追加幂等 | 同一 `client_request_id` 重试不产生第二行（修完 PG `ON CONFLICT` 后） |
| 事件 | 至少一次；消费方按 event id 幂等；同 app 有序在补 `ordering_key` 后成立 |
| 跨表/跨应用 | 最终一致；不做分布式事务 |
| 实时协同 | 不支持 CRDT/Google Sheets 式实时合并；多人同编是冲突-重试 |
| 租户 | 单实例多用户；多租户 SaaS 不在当前能力内 |

**不要承诺**：多实例整体强一致、exactly-once、跨表 ACID、全双活 Agent、实时协同编辑。

---

## 5. 实施工作流

### 5.1 工作流 A：正确性与数据一致性（P0，PG 前置）

| ID | 任务 | 触达 | 验收 |
|---|---|---|---|
| A1 | 追加/幂等改 `INSERT ... ON CONFLICT` + 回查：`append_data_row`、source-key upsert、收件箱、扩展写操作 | `src/octop/infra/db/repos/apps.py:466-522`、`src/octop/infra/db/repos/app_events.py:67-86`、`src/octop/infra/db/repos/app_service_operations.py` | PG 两连接并发同 key：不 500，返回同一行/同一 op |
| A2 | app/table 级 DB 互斥：结构变更、整表 replace、状态机批量写入、手动 `run_source`、CSV 迁移、备份恢复 | `src/octop/infra/apps/service.py:244-264`、`src/octop/infra/db/repos/apps.py:897-975`、`:1059-1071`、`src/octop/infra/apps/service.py:10830-10893` | 两实例并发 alter/replace：一方成功/等待；无 schema/行错位 |
| A3 | 结构变更原子化：`schema_version` CAS + `migrating/ready`；schema + 行重写单事务或可恢复两阶段 | `src/octop/infra/db/repos/apps.py:951-975`、`:1059-1071` | 崩溃后恢复一致；并发 v1→v2 不丢更新 |
| A4 | 原子计数/限额：`row_count`/`data_bytes` 条件 UPDATE + 增量；app 总计原子；统一字节口径 | `src/octop/infra/db/repos/apps.py:1108-1132`、`src/octop/infra/apps/service.py:4476-4493` | 并发追加接近 `MAX_ROWS` 不超限；统计准确 |
| A5 | 事件平面：`ordering_key` + per-app 租约；`finish` lease-fenced；长 import 心跳；收件箱游标/冲突；watermark 入事务；触发器事件同事务/outbox | `src/octop/infra/events/worker.py:166-171`、`:475-502`、`src/octop/infra/db/repos/external_deliveries.py:139-199`、`src/octop/infra/db/repos/app_events.py:67-124`、`src/octop/infra/apps/service.py:4505`、`:6408` | 同 app 跨实例有序；重领不重复执行；收件箱不漏；崩溃不丢触发事件 |
| A6 | 任务/调度：task runner 心跳 + 失租取消；手动 source run 走 lease；AI task 接入 `app_llm_slot` | `src/octop/infra/apps/task_runner.py:118-165`、`src/octop/infra/apps/limits.py:1-45`、`src/octop/infra/apps/tasks.py` | 租约到期不重跑；AI 任务受限额 |
| A7 | PG 兼容修复：并发 replace、numeric sort CAST、序列游标、唯一冲突错误映射 | `src/octop/infra/db/repos/apps.py:644-650`、`:897-948`、`src/octop/api/app.py:108-113` | 错误码 409/400 而非 500 |
| A8 | 多实例 PG 测试夹具：两实例/进程共享 PG，覆盖行 CAS、追加、结构、replace、统计、事件、任务 | `tests/integration/test_postgresql_control_plane.py` 扩展；新增 `tests/integration/test_pg_multi_instance.py` | A1–A7 场景自动化回归 |

### 5.2 工作流 B：主备 HA 基础设施（P1）

| ID | 任务 | 触达 | 验收 |
|---|---|---|---|
| B1 | Leader 选举：PG 会话 advisory lock 或 `instance_leases`；leader 才启动 Agent/Gateway/Cron/Worker/TLS renewal；失租自我 fence | 新增 `src/octop/infra/ha/`；`src/octop/infra/server.py:588-594`、`:696-706`、`src/octop/infra/gateway/gateway.py:371-398` | 两实例只有一个 active；失租旧 leader 停止接活 |
| B2 | 共享状态：强制 PG；对象存储；harness checkpoint/session/memory 落 PG 或共享单写卷；确认版本化历史 PG 路径 | `docs/architecture.md:130-131`、`src/octop/infra/server.py:602-623`、`octop_harness/agent.py:118-128` | 杀主后备节点加载会话/工作区；无两个 SQLite writer |
| B3 | 迁移互斥：`pg_advisory_lock` 包住 `run_migrations`；版本检查入锁；helper 更新入锁；expand/contract | `src/octop/infra/db/migrate.py:3830-3843`、`:65-75` | 同时启动只有一个迁移；滚动升级旧代码可用 |
| B4 | 就绪/健康：`/api/health/live` 与 `/api/health/ready`（DB、schema、存储、leader、harness）；可信代理配置 | `src/octop/api/routers/health.py:12-32`、`src/octop/api/common/client_ip.py:44-56` | LB 只路由 ready leader；审计/限流拿到真实 IP |
| B5 | TLS/Setup/配置：LB 终止 TLS 或 leader 独占 ACME；wizard 不在多实例本地 rebind；共享 JWT/加密 key/secret | `src/octop/infra/setup/tls/challenge.py:1-26`、`src/octop/api/routers/setup.py:292-312` | 两实例同一证书/密钥；新实例启动连同一 DB |
| B6 | 部署模板与演练：`docker/docker-compose.ha.yml`（active/standby + PG + 对象存储）、K8s 清单；故障切换脚本 | `docker/`、`deploy/` | 杀 leader ≤ 90 秒切换；无重复 cron/channel；数据不丢 |
| B7 | HA 安全开关：`OCTOP_HA=1` 拒绝 SQLite；多 worker 启动显式拒绝或修正 | `src/octop/launch.py:76-77`、`:95-149` | 不出现“看似支持、实际状态分裂” |

**明确不做**：`--workers > 1` 当 HA；Scheduler/Channel 在每个 worker 各跑一份。

### 5.3 工作流 C：分层双活（P3，按需）

| ID | 任务 | 触达 | 验收 |
|---|---|---|---|
| C1 | 角色拆分：`OCTOP_ROLE=all|api|agent|worker|gateway`；API 实例不启动 Agent/Gateway/Cron | `src/octop/infra/server.py`、`src/octop/launch.py` | API 池独立扩缩；Agent 池独立部署 |
| C2 | Agent 归属：DB 注册表 + 租约；按 `agent_id` 粘性/一致性哈希；thread 级 DB 锁 | `src/octop/infra/agents/manager.py:544-547`、`:3370-3380`、`src/octop/api/routers/chat/ws.py` | 同一 agent 只有一个 owner；同 thread 不并跑 |
| C3 | Channel 归属：每 channel 行 DB advisory lock/lease；只有 owner 连接；失租断开 | `src/octop/infra/gateway/gateway.py:371-398`、`src/octop/infra/db/repos/channels.py:12-22` | 同账号只连一个节点；切换后重连一次 |
| C4 | WS/通知广播：PG `LISTEN/NOTIFY` 或 Redis pub/sub；本地 hub 订阅转发；轮询兜底 | `src/octop/infra/gateway/ws/ws_hub.py:108-124`、`src/octop/api/routers/chat/notify_ws.py:43-57` | 连 A 的客户端收到 B 产生的通知/事件 |
| C5 | 全局限流/配额：DB token bucket 或 Redis；LLM 并发、公开链接、事件 emit、扩展服务、预算预扣 | `src/octop/infra/apps/limits.py:1-45`、`src/octop/infra/events/rate_limit.py:1-36` | 多实例合计不超配额 |
| C6 | 调度统一：cron/proactive/team sweeper 全部 DB 租约或 leader-only | `src/octop/infra/cron/manager.py:66-98`、`src/octop/infra/proactive/scheduler.py:177-186`、`src/octop/infra/agents/teams/sweeper.py:70-78` | 多实例每任务只执行一次 |
| C7 | 多实例测试：2–3 实例 + PG + LB 的测试环境；并发/切换/升级 | `tests/integration/` | Gate 3 场景自动化 |

**前置**：A 完成；B1/B3/B4 完成。

### 5.4 工作流 D：外部集成契约（可与 P1 并行）

| ID | 任务 | 触达 | 验收 |
|---|---|---|---|
| D1 | `IntegrationManifest` JSON Schema：id/version/compat/transport/auth/tools/data/events/limits；不含 secret | 新增 `src/octop/infra/integrations/` | schema 校验；坏 manifest 阻断 |
| D2 | 投影编译：manifest → 现有 connector/MCP、`light_app_services`、`light_app_sources`、`external_sources/subscriptions`；带 `managed_by`/`manifest_digest` | `src/octop/infra/connectors/`、`src/octop/infra/apps/service.py`、`src/octop/infra/events/` | 幂等投影；升级只改托管字段 |
| D3 | 两档实现：Tier 1 无代码（MCP/HTTP + mapping）；Tier 2 Python gateway adapter；统一 `/healthz`、版本、tool schema、幂等/确认 | `src/octop/infra/connectors/gateway/`、`src/octop/infra/apps/webhooks.py`、`src/octop/infra/apps/ingress.py` | Tier 1 接公开 HTTP/MCP 无需改 Python |
| D4 | Secret 绑定：`secret_ref` → `secrets` 表/环境；安装时绑定，运行时解密 | `src/octop/infra/connectors/crypto.py`、`secrets` 表 | 包/日志/API 不回显 secret |
| D5 | 测试：manifest 校验、投影幂等、升级对账、SSRF/限流/健康 | `tests/unit/integrations/` | D 验收 |

### 5.5 工作流 E：方案交付、依赖服务与 Ops Plane

**E1 Solution Pack**：目录见 §3.4；`solution.json` 字段：`id`、`version`、`platform.octop`、`platform.schema`、`variables`、`secrets` refs、`components`、`activation.default_enabled=false`。复用 Bundle v2（`docs/miniapp-platform-roadmap.md:432-460`）、专家模板（`src/octop/infra/agents/experts/catalog.py:1-10`）、system templates、published expert（`src/octop/infra/agents/experts/publish.py:1`）。

| ID | 任务 | 验收 |
|---|---|---|
| E2-1 | `octop solution preflight/install/export/status/upgrade`（embedded server） | 幂等安装；命名冲突/缺 secret/版本不兼容阻断 |
| E2-2 | 安装台账 `solution_installations` / `solution_components`（摘要、版本、绑定、状态） | 升级可对账；漂移可见 |
| E2-3 | Secret 绑定：交互/环境/secret manager；包内无 secret | 预检只检查存在性，不打印值 |
| E2-4 | 升级三方 diff：旧包/客户修改/新包；只动托管字段；冲突报告；回滚上一版 | 本地修改不被静默覆盖 |
| E2-5 | `octop-deploy` 宿主机 CLI：验签、compose up、迁移、备份、健康检查；服务端不挂 docker.sock | 单机一键交付；服务端无宿主编排权限 |
| E3-1 | `dependency.json`：kind、protocols、deploy modes、image digest、endpoint/health/version、secret_ref、volumes/backup hooks、resources、lifecycle | 无 secret；digest pin；不兼容阻断 |
| E3-2 | 三模式：`external`（只绑定端点）、`compose`（渲染片段）、`helm`（渲染 values）；Octop 只渲染 | 单机 Compose 依赖 internal network，仅 Octop 暴露端口 |
| E3-3 | 健康/版本/备份：`octop deps status`；`/healthz` + version；`backup.sh`/`restore.sh` hook | 依赖停掉可见；版本不一致报错；备份恢复演练 |
| E3-4 | 签名/校验：MANIFEST + SHA256SUMS + bundle.sig（复用视频工作台 §8.1 形态） | 验签失败拒绝安装 |
| E4-1 | `src/octop/infra/ops/` + `src/octop/api/routers/ops.py`：`GET /api/ops/overview`、dependencies、apps/{id}/health、metrics | 一个入口看 Octop/依赖/MiniApp 状态 |
| E4-2 | 健康项：依赖不可用、版本不兼容、dead delivery、连续失败调度、停滞数据源、失败任务、备份过期、配额接近上限、secret 到期 | 故障注入能逐项报出 |
| E4-3 | 指标导出：Prometheus 文本/OTel；per-instance 标签；`METRICS` 聚合规则 | 多实例可聚合；不把进程内 counter 当全局 |
| E4-4 | Dashboard「运维中心」+ 告警走 `notifications`/出站 Webhook | 严重级别和跳转可用；不做 TSDB/APM |
| E4-5 | `octop ops check` | 现场交付一条命令出报告 |

**不做**：通用容器编排、自动修复闭环、自动扩缩执行、自建日志/APM。

### 5.6 工作流 F：文档、ADR 与治理（贯穿）

| ID | 交付 |
|---|---|
| F1 | 新增 `docs/adr/003-high-availability.md`：HA-1 单主、HA-2 分层双活、明确不做全双活/多租户；修订 ADR 001/002 适用边界 |
| F2 | `docs/consistency-contract.md`：行级 CAS、追加幂等、事件至少一次、跨表最终一致、不支持 CRDT |
| F3 | `docs/enterprise-ha.md`：拓扑、LB、PG 复制、对象存储、TLS、备份、RTO/RPO、故障演练 |
| F4 | `docs/solution-pack.md`、`docs/integration-manifest.md`、`docs/ops-center.md` |
| F5 | 更新 `docs/architecture-overview.md`、`docs/event-model.md`、`docs/miniapp-overview.md`、`docs/agent-os-roadmap.md`、`AGENTS.md`（新模块边界） |
| F6 | i18n keys（en/zh）；API 文档 summary/response_model；跨平台测试约定 |

---

## 6. 里程碑与排期

| 阶段 | 目标 | 工作流 | 粗估 | 出口 Gate |
|---|---|---|---|---|
| P0 决策与契约 | 拍板 HA 形态、一致性契约、模块边界 | F | 1–2 人周 | ADR 003 批准；一致性契约成文 |
| P1 正确性 + 主备 HA | PG 正确；主备可切换；MiniApp 并发安全 | A + B | 8–12 人周 | Gate 1：故障切换演练 + PG 并发测试通过 |
| P2 集成与方案交付 | 第三方声明式接入；行业包/依赖/Ops | D + E | 8–12 人周 | Gate 2：一个行业包可安装/升级/回滚；依赖健康可见 |
| P3 分层双活 | API/MiniApp 多副本；Agent/Channel 归属；全局配额 | C | 12–20 人周 | Gate 3：双节点服务 MiniApp；切换无重复 cron/channel |
| P4 全双活/多租户 | 仅按需 | — | 20+ 人周 | 不建议；需重新立项并修订 ADR 001/002 |

**关键路径：A → B → C；D/E 可并行。** 企业单先交付 P0+P1；行业复制能力 P2；负载均衡/双活 P3。

### 6.1 建议的第一批任务（2 周切片）

1. 写 `docs/adr/003-high-availability.md` + `docs/consistency-contract.md`；拍板 HA-1 / HA-2。
2. 建两实例共享 PG 测试夹具（`tests/integration/test_pg_multi_instance.py`），先把 A1/A2/A4 的失败用例跑红。
3. 修 A1（`ON CONFLICT`）、A2（app/table advisory lock）、A4（原子计数）。
4. 加 `/api/health/ready` 骨架与 leader advisory lock 原型（B1/B4）。
5. 定义 `IntegrationManifest` 与 `solution.json` / `dependency.json` schema（D1/E1/E3），做一次空跑校验。
6. 输出一页企业部署拓扑图与验收口径，供销售/交付确认。

**完成标准**：PG 并发回归用例通过；主备切换原型可演示；方案包/依赖 manifest schema 可校验；ADR 003 批准。

---

## 7. 测试与验收矩阵

| 场景 | 方法 | 通过标准 |
|---|---|---|
| 行 CAS | 2 实例共享 PG，20 客户端写同一行 | 1 成功，19 个 409；无丢更新 |
| 追加幂等 | 2 实例并发同一 `client_request_id` | 不 500；返回同一行 |
| 结构变更/整表 replace | 2 实例并发 alter/replace | 一方成功/等待；无 schema/行错位；无两份行集 |
| 计数/限额 | 并发追加接近 `MAX_ROWS` | 不超限；统计准确 |
| 事件顺序/收件箱 | 同 app 多 delivery 跨实例 | 同 app 有序；重试幂等；游标不漏 |
| 任务/调度 | 2 实例抢同一 task/job | 只执行一次；失租取消 |
| 主备切换 | 杀 leader | ≤ 90 秒切换；无重复 cron/channel；数据不丢 |
| 滚动升级 | 新旧实例共存 + 迁移 | 旧实例可用；迁移只跑一次 |
| Solution 包 | 安装/升级/回滚/漂移 | 幂等；无 secret 泄露；本地修改不覆盖 |
| 依赖服务 | 停依赖、版本不匹配、备份恢复 | 运维中心可见；按 manifest 处理 |
| 安全 | secret、SSRF、验签、审计 | 无明文 secret；未签名包拒绝 |

命令基线：

```bash
uv run pytest -m "not live"
uv run pytest tests/integration/test_pg_multi_instance.py -q
uv run pytest tests/unit/apps tests/unit/events tests/unit/ha tests/unit/solutions tests/unit/ops -q
make all
```

---

## 8. 工程约束

- 遵循 `AGENTS.md`：领域逻辑在 `infra/`，`api/routers/` 薄适配，`cli/` 不写领域规则。
- 新表按 `00N_*.sql` + `00N_*.pg.sql` 成对；同步 `tests/unit/db/test_db_pool.py` 版本断言；未发布迁移按仓库规则合并。
- 用户可见文案进 i18n（en/zh）；API 路由补 `summary`/`response_model`；更新 `/api/docs` 可读性。
- 测试兼容 Linux/Windows；POSIX-only 用 `posix_only` 标记。
- 不新增第二套事件/投递引擎；不引入平台级 EventBus；不把行业逻辑写进核心。
- 核心默认仍零依赖（SQLite + 本地存储）；HA profile 才要求 PG/对象存储。
- 不在包中放 secret；不在日志/响应中回显 secret；不在 Octop 服务端挂宿主编排凭据。

---

## 9. 风险与决策点

| 风险 | 缓解 |
|---|---|
| PG 暴露 SQLite 掩盖的并发 bug | A 工作流前置；两实例 PG 测试先建 |
| Harness 本地状态（sessions/checkpoint/memory） | 切 PG 或共享单写卷；确认 versioned history 的 PG 路径 |
| Agent/Channel 重复运行 | Leader-only（HA-1）或归属租约（HA-2） |
| IM 渠道重复连接/被踢 | 每 channel 一个 leader；切换只重连一次 |
| 迁移冲突 | `pg_advisory_lock` + expand/contract |
| 版本化历史依赖 SQLite | B2 先确认；必要时改 PG |
| 现有 SQLite 实例迁 PG 无官方迁移器（ADR 002 greenfield） | 企业 HA 新装；或补导出/导入工具 |
| 范围膨胀到多租户/全双活 | ADR 003 明确边界；P4 不排期 |
| 多 worker 误用 | `OCTOP_HA` 显式拒绝；启动日志声明 |

**需要拍板**：

1. 企业验收是主备切换，还是双节点同时服务？（决定 P1 还是 P1+P3）
2. RTO/RPO 目标？PG 同步复制还是异步？
3. 客户环境：共享 PG、对象存储、NFS/EFS、K8s 是否具备？
4. 版本化历史是否必须支持 PG？如果是，B2 必须先打通。
5. WS/全局限流用 PG `LISTEN/NOTIFY` + DB token bucket，还是引入 Redis？（决定是否打破零外部依赖）

---

## 10. 交付物清单

### 代码模块

- `src/octop/infra/ha/`：leader 选举、lease、fencing、实例角色。
- `src/octop/infra/integrations/`：manifest schema、校验、投影。
- `src/octop/infra/solutions/`：Solution Pack 安装/升级/台账。
- `src/octop/infra/ops/`：资产、健康、指标聚合。
- 修改：`infra/apps/`、`infra/events/`、`infra/db/repos/`、`infra/agents/manager.py`、`infra/gateway/`、`infra/server.py`、`launch.py`。

### API / CLI / Dashboard

- API：`src/octop/api/routers/ops.py`、`src/octop/api/routers/solutions.py`、`src/octop/api/routers/integrations.py`；`src/octop/api/routers/health.py` 增加 live/ready；`src/octop/api/routers/apps.py` 批量事务接口（可选）。
- CLI：`src/octop/cli/solution_cmd.py`、`src/octop/cli/ops_cmd.py`、`src/octop/cli/deps_cmd.py`；宿主机 `octop-deploy`。
- Dashboard：运维中心、方案中心、依赖健康、MiniApp 健康详情。

### 迁移与部署

- 迁移：`external_deliveries` 增加 `ordering_key`/lease 字段；`solution_installations`/`solution_components`；可选 `rate_limits`；结构变更状态。成对 `.sql`/`.pg.sql`。
- 部署：`docker/docker-compose.ha.yml`、`deploy/k8s/`、`octop-deploy` 脚本。

### 文档

- 新增：`docs/adr/003-high-availability.md`、`docs/consistency-contract.md`、`docs/enterprise-ha.md`、`docs/solution-pack.md`、`docs/integration-manifest.md`、`docs/ops-center.md`。
- 更新：`docs/architecture-overview.md`、`docs/event-model.md`、`docs/miniapp-overview.md`、`docs/agent-os-roadmap.md`、`docs/adr/001-single-process-model.md`、`docs/adr/002-database-backends.md`、`AGENTS.md`。

### 测试

- `tests/integration/test_pg_multi_instance.py`
- `tests/integration/test_ha_failover.py`
- `tests/unit/ha/`、`tests/unit/integrations/`、`tests/unit/solutions/`、`tests/unit/ops/`
- 扩展 `tests/unit/apps/`、`tests/unit/events/`

---

## 11. 引用索引

> 行号基于 2026-12-14 工作区快照；依赖包路径来自当前 `.venv`，升级依赖后可能漂移。

### 11.1 架构与决策文档

| 位置 | 支撑内容 |
|---|---|
| `docs/adr/001-single-process-model.md:12-29` | 单进程、无外部队列；只能纵向扩展 |
| `docs/adr/002-database-backends.md:25-27` | Harness checkpoint 默认本地 SQLite；memory=postgres 时可复用 PostgresSaver |
| `docs/adr/002-database-backends.md:44`、`:70` | 单活跃写者；PG 不是第二个 Octop 实例 |
| `docs/agent-os-roadmap.md:6-7`、`:33` | 单节点范围；多节点集群不在路线；跨节点用每节点 Octop + Bridge |
| `docs/agent-os-roadmap.md:139`、`:170` | cron/proactive/team 租约待统一；不做分布式事务/会话迁移 |
| `docs/architecture.md:32-34`、`:43-63`、`:130-131` | 单进程启动树；AgentManager/Gateway/WS/Cron；本地 checkpoint/session |
| `docs/event-model.md:14-21` | 五类事件平面与投递保证 |
| `docs/event-model.md:179-183`、`:200-202` | 跨进程 app 顺序缺口；限流/WS/coalesce 进程内 |
| `docs/event-model.md:191-198` | 不新增第二套投递引擎、不做平台 EventBus |
| `docs/miniapp-overview.md:84-89` | MiniApp 非原生运行时、无每应用进程、非多租户载体 |
| `docs/miniapp-overview.md:929-934` | 行 CAS、幂等、多实例限额/锁缺口 |
| `docs/miniapp-overview.md:1488-1493` | 多实例限流不全局、行数上限 check-then-insert |
| `docs/miniapp-overview.md` §2.7 / §2.13 | 外部数据源/连接器服务；extension 写服务/幂等/确认/媒体 |
| `docs/miniapp-platform-roadmap.md:432-460` | Bundle v2 导出/预检/导入，不带 secret |
| `docs/video-workbench-implementation-plan.md:601-675` | Extension Bundle 结构与手动安装步骤 |
| `docs/agent-os-overall-plan.md:91-116` | 内核五原语 + 应用层装配包 |
| `docs/connectors.md` | 连接器目录、MCP 模式 |
| `docs/miniapp-fix-status.md:163` | 跨进程 `ordering_key` 待做 |
| `docs/platform-issues-and-remediation.md:315-340` | 事件平面缺口与修复建议 |
| `docs/platform-issues-and-remediation.md:504-512` | 拆分 worker、外置状态；多 worker 不能“看似支持” |
| `docs/architecture-overview.md:22`、`:453-454` | 分布式不是演进方向；每节点实例 + 外部协调 |

### 11.2 现有实现：MiniApp / 事件 / 任务

| 位置 | 支撑内容 |
|---|---|
| `src/octop/infra/db/repos/apps.py:460-530` | 追加行 SELECT-then-INSERT；source-key upsert；幂等检查 |
| `src/octop/infra/db/repos/apps.py:766-826` | 行更新事务内 CAS |
| `src/octop/infra/db/repos/apps.py:828-874` | 行删除 CAS |
| `src/octop/infra/db/repos/apps.py:890-980` | replace/rewrite_data_rows 与并发风险 |
| `src/octop/infra/db/repos/apps.py:1050-1135` | schema 写入、`data_version`、行数/字节统计 |
| `src/octop/infra/apps/service.py:244-264` | 进程内 `_APP_LOCKS` |
| `src/octop/infra/apps/service.py:3051-3075`、`:6384-6407` | 状态机预读；行冲突映射 |
| `src/octop/infra/apps/service.py:4476-4493` | 行数/字节上限检查 |
| `src/octop/infra/apps/service.py:10219-10237` | 收件箱追加路径 |
| `src/octop/infra/apps/service.py:10830-10893` | 手动 source run 无租约 |
| `src/octop/infra/apps/service.py:4505`、`:6408` | 触发器事件在行提交后写入 |
| `src/octop/infra/db/repos/app_events.py:67-124` | 收件箱追加与游标读取 |
| `src/octop/infra/events/worker.py:50-53`、`:166-171`、`:475-502` | app target 租约；进程内 per-app 锁 |
| `src/octop/infra/db/repos/external_deliveries.py:139-199` | delivery claim/finish；无 lease fencing |
| `src/octop/infra/db/repos/app_schedules.py:306-386` | 调度条件 UPDATE/租约 |
| `src/octop/infra/db/repos/app_tasks.py:196-250` | 任务 claim/finish lease fencing |
| `src/octop/infra/apps/task_runner.py:118-165` | task runner 执行；无心跳/watcher |
| `src/octop/infra/apps/limits.py:1-45` | 进程内 LLM/公开/事件限额 |
| `src/octop/infra/events/rate_limit.py:1-36` | 进程内滑动窗口限流 |
| `src/octop/infra/db/repos/app_service_operations.py:165` | 扩展写幂等（ON CONFLICT 对照） |
| `src/octop/infra/db/repos/external_events.py:86-96` | external_events PG 并发 dedupe 修复 |
| `src/octop/infra/db/repos/team_events.py:77-93` | team_events PG advisory lock |
| `src/octop/infra/apps/upload_sessions.py:7-10`、`:31-34` | 分片上传单实例假设 |
| `src/octop/infra/db/migrations/028_light_app_rows.pg.sql:29-31` | client_request_id 唯一索引 |

### 11.3 现有实现：运行时 / 网关 / 基础设施

| 位置 | 支撑内容 |
|---|---|
| `src/octop/launch.py:76-77`、`:95-100`、`:138-149` | 先启动 OctopServer 再 uvicorn；workers 参数；TLS 双端口强制 1 |
| `src/octop/infra/server.py:588-594`、`:696-706` | AgentManager 初始化与 boot |
| `src/octop/infra/server.py:602-623` | 版本化历史要求 SQLite 控制面 |
| `src/octop/infra/server.py:678`、`:798` | 推送绑定本地 hub |
| `src/octop/infra/server.py:1001-1003` | JWT secret 在 DB secrets |
| `src/octop/infra/agents/manager.py:544-547`、`:3370-3380` | 生命周期锁 / 本地 harness 注册表 |
| `src/octop/infra/agents/manager.py:599-600` | MCP tool cache 进程内 |
| `src/octop/infra/gateway/gateway.py:371-398` | 启动时注册所有 enabled channel |
| `src/octop/infra/gateway/ws/ws_hub.py:108-124` | WebSocketHub 内存连接/订阅/回放 |
| `src/octop/api/routers/chat/notify_ws.py:43-57` | 通知 WS 本地绑定 |
| `src/octop/infra/db/repos/channels.py:12-22` | ChannelRow 无 owner/lease |
| `src/octop/infra/cron/manager.py:66-98` | 每进程 APScheduler |
| `src/octop/infra/proactive/scheduler.py:177-186` | 每 agent proactive 循环 |
| `src/octop/infra/agents/teams/sweeper.py:70-78` | team sweeper 本地 flag |
| `src/octop/infra/db/migrate.py:65-75`、`:3830-3843` | schema 版本读取；迁移无 advisory lock |
| `src/octop/api/routers/health.py:12-32` | `/api/health` 固定 ok |
| `src/octop/api/common/client_ip.py:44-56` | X-Forwarded-For 只信任 loopback |
| `src/octop/infra/setup/tls/challenge.py:1-26` | ACME challenge 内存存储 |
| `src/octop/infra/setup/tls/manager.py:59-61`、`:256-258` | TLS manager 模块单例 |
| `src/octop/api/routers/setup.py:292-312` | wizard 持久化 config + 本地 rebind |
| `src/octop/infra/metrics.py:111` | METRICS 模块单例 |
| `src/octop/api/routers/admin.py:79-90` | `/admin/metrics` 只返回当前进程 |
| `src/octop/infra/backend/compat.py:31` | 支持的远程 workspace backend |
| `src/octop/infra/backend/resolver.py:79-126` | backend 解析 |
| `src/octop/infra/utils/paths.py:15-21`、`:23-35`、`:58-95`、`:118-140` | `OCTOP_HOME` 本地布局 |
| `src/octop/infra/setup/wizard_tokens.py:10-16` | wizard token 仅内存 |
| `src/octop/infra/users/invites.py:35-50` | 邀请限流每进程 |
| `src/octop/infra/agents/providers/health.py:87-93` | 模型健康熔断每进程 |
| `src/octop/infra/history/trajectory/live.py:9-25` | trajectory live bus 进程内 |

### 11.4 外部集成 / 方案 / 依赖相关

| 位置 | 支撑内容 |
|---|---|
| `src/octop/infra/connectors/catalog.json` | 内置连接器目录（31 项） |
| `src/octop/infra/connectors/gateway/` | 进程内 gateway adapter（Tier 2） |
| `src/octop/infra/apps/webhooks.py` | 出站 Webhook 声明与 outbox 复用 |
| `src/octop/infra/apps/ingress.py` | app-owned 入站入口 |
| `src/octop/infra/apps/scheduler.py` | 应用级调度 |
| `src/octop/infra/apps/templates.py` | 系统模板注册表 |
| `src/octop/infra/agents/experts/catalog.py:1-10` | 专家模板形态 |
| `src/octop/infra/agents/experts/publish.py:1` | published expert 快照导出 |
| `src/octop/infra/skills/` | 技能包与 SkillHub |
| `src/octop/api/routers/apps.py:4786-4830` | Bundle v2 导出/预检/导入入口 |
| `src/octop/infra/events/connector_poll.py` | 连接器轮询入站事件 |
| `src/octop/infra/events/expert_target.py` | 外部事件 fan-out 到专家 |

### 11.5 测试现状

| 位置 | 支撑内容 |
|---|---|
| `tests/integration/test_postgresql_control_plane.py:74-140`、`:347`、`:383` | PG 集成覆盖有限；并发测试用线程 |
| `tests/unit/db/test_repo_apps.py` | MiniApp 仓储测试（SQLite 为主） |
| `tests/unit/apps/test_scheduler.py:127` | 调度租约测试 |
| `tests/unit/events/test_worker.py:267-295`、`:774` | 进程内 app 顺序测试；worker 租约测试 |
| `tests/unit/cli/test_run_cmd.py:24`、`:43-47` | 仅断言 `--workers` 参数透传 |

### 11.6 外部依赖源码（当前 `.venv`）

| 位置 | 支撑内容 |
|---|---|
| `.venv/lib/python3.12/site-packages/octop_harness/agent.py:118-128`、`:1172-1174`、`:1859` | harness sessions/checkpoints/memory 本地写入 |
| `.venv/lib/python3.12/site-packages/octop_gateway/channels/` | Telegram/Weixin 长轮询；WeCom/Feishu/Discord/DingTalk/QQ/MQTT 持久连接 |
| `.venv/lib/python3.12/site-packages/octop_gateway/manager.py:116-118`、`:762-765` | `ChannelManager._session_locks` 进程内会话锁 |

---

## 12. 附：当前不做 / 后续再看

- 多租户 SaaS、按 tenant 分区：当前无 tenant 维度（`docs/miniapp-overview.md:89`）。
- 全双活 Agent 运行时：需要会话状态迁移，路线图明确不做（`docs/agent-os-roadmap.md:170`）。
- Octop 服务端做容器编排/自动扩缩：与单进程、安全边界冲突；交给 Compose/K8s 与宿主机 CLI。
- 自动修复闭环：v1 只报告和建议，执行需人确认。
- 自建日志/APM/TSDB：导出 Prometheus/OTel，复用客户现有系统。
