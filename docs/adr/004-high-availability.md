# ADR 004 — High Availability: Multi-Replica Shared Control Plane

**Status:** Accepted
**Date:** 2026-12-14

**Related:** [ADR 001](./001-single-process-model.md)（单进程）、[ADR 002](./002-database-backends.md)（双数据库后端）、[docs/cluster_CN.md](../cluster_CN.md)（多副本部署指南）、[deploy/helm/octop/README.md](../../deploy/helm/octop/README.md)、[design/enterprise-ha-and-solution-plan.md](../../design/enterprise-ha-and-solution-plan.md)

---

## Context

- 单机 SQLite 仍是默认形态（ADR 001 / ADR 002）。HA 是**可选 profile**，不是新的默认部署。
- 当前分支（OctopOS fork，1.0.3b9）已合入上游多副本能力：Helm chart 默认 2 副本、共享 PostgreSQL 控制面、cron 与 IM channel 的行级租约（90s 租期）、入口 cookie 亲和；`docs/cluster_CN.md` 已对外说明用法与限制。
- 三份既有文档口径不一致：ADR 001 已允许 K8s 多 Pod + DB lease（`docs/adr/001-single-process-model.md:36`）；ADR 002 仍写 "Single active Octop writer; no multi-instance write promise"（`:44`）；`docs/agent-os-roadmap.md:6-7,33` 把多节点列为非目标。企业客户提出 HA 要求时，需要先固定边界，否则实现会在"主备"和"双活"之间各自发挥。
- fork 功能（MiniApp / teams v2）给多副本引入了额外的正确性缺口，清单见 `design/enterprise-ha-and-solution-plan.md` 的 Phase 1。
- 约束：每个 POD 仍是单进程；无外部队列（ADR 001）；fork 迁移在 `src/octop/infra/db/octopos_migrations/` 独立命名空间；需要控制在核心文件上的改动以降低上游合并成本（`design/upstream-upgrade-architecture.md`）。

## Decision

### HA-1 采用多副本共享控制面（active-active + 资源级 DB 租约），不做全局主备 / leader 门控

- 每个副本都提供 HTTP / MiniApp / 公开页服务；浏览器由入口按 cookie 固定（`OCTOP_AFFINITY`），不按来源 IP 固定。
- 只有需要"全局单次"执行的资源才拿租约，沿用现有**资源级行租约**模式（`src/octop/infra/db/lease.py` + 条件 UPDATE：90s 租期、30s 续约、25s 对账）：cron run、IM channel、app schedule、AI task、external delivery，以及 Phase 1 新增的 app/table 结构变更锁。
- 不引入 active-passive（standby 只起 HTTP 并返回 503）形态，也不新造一套全局 leader 选举来替代资源租约。
- `--workers > 1` 不是 HA 路径。HA profile 要求 PostgreSQL 控制面；`OCTOP_HA=1` 时拒绝 SQLite。

### HA-2 故障切换语义：会话中断、刷新续聊；后台任务 ≤90s 租约接管

| 故障对象 | 语义 | 目标 |
|---|---|---|
| HTTP / 浏览器 | 连接断开后由 LB 路由到存活副本，刷新继续；in-flight turn 中断，由用户重发/刷新 | 依赖 LB 健康检查，10–30s 量级 |
| Cron / IM 通道 | 行级租约到期后其他副本接管；cron 为至少一次语义，IM 通道重连一次 | ≤90 秒（现有 `LEASE_SECONDS=90`） |
| 专家 workspace | HA profile 必须使用可迁移 backend（PG / S3 / COS / OpenSandbox），不得依赖本机盘 | 部署前置 + readiness 检查 |
| PostgreSQL | Octop 不负责任何数据库故障转移；由托管 PG 或流复制提供；同步复制 RPO=0，异步复制为秒级 | 交付文档明示，由客户/DBA 定义 |

- PG 控制面下会话状态默认可跨副本恢复：线程历史在 DB；harness memory 默认走控制面 DSN（`src/octop/infra/agents/memory/backend.py:29-34`），checkpoint 复用 memory 实例。
- 飞书 `feishu-dedup.sqlite` 仅保留为节点本地快速预过滤缓存；跨副本消息幂等由控制面 `channel_inbound_dedup` 账本（migration 062）统一兜底。HA 下本地 `sessions/*.jsonl` 写入与本地读取回退已禁用，历史以 PostgreSQL checkpoint/投影或共享 workspace 为准；`connector-cli/` 登录态由控制面 `connector_cli_state` 加密共享。
- RTO/RPO 写入部署文档；不承诺 in-flight turn 不丢。
- 本期不做跨节点 turn 恢复 / 流重放（需要修改 `octop-harness` 库，如客户合同强制要求则另立项）。

### HA-3 依赖底线：只用 PostgreSQL，不引入 Redis

- 跨副本通知 / WS 广播：PG `LISTEN/NOTIFY` 仅作**唤醒信号**（payload 只带 kind/id，数据仍从表读取），本地 `WebSocketHub` 转发；监听断线或不可用时以 2–5s 轮询兜底。
- 全局限流 / 配额：用 DB 行租约 / 计数行（事务内条件 UPDATE）实现并发槽位与分钟窗口计数，复用现有租约模式。
- 不抽象多后端接口；直接基于 PG 实现，集中在 `infra/` 内的小模块（一个实现不需要 interface）。
- 重新评估 Redis 的触发条件：副本长期 >5 且扇出达到数百次/秒、需要跨产品分布式缓存/锁、或客户环境已自带 Redis 集群。出现前不引入。

### HA-4 迁移与代码边界

- 所有新表/列走 `src/octop/infra/db/octopos_migrations/053_*.sql` + `.pg.sql`（当前已到 060；`_extension_schema('octopos')` 水位；PG 下已由 `extension_migrations.py` 的 advisory lock 串行化）。不修改核心迁移编号。
- 新能力（Ops / Solution / Integration 等）优先走 `octop.extensions` 扩展点与扩展迁移；避免继续改动 `server.py` / `launch.py` / `migrate.py` 等上游合并热点。
- 复用 `infra/db/lease.py` 与 `is_unique_violation` 等既有工具，不新建第二套并发原语。
- 实施顺序：先收尾工作区未提交改动 → 合并上游 v1.0.3b12 安全项 → 再做正确性硬化；核心迁移锁（`run_migrations`）在合并 b12 核心迁移前补上。

## Consequences

**Positive**

- 与已发布/已文档化的 Helm、Compose、`docs/cluster_CN.md` 行为一致，不破坏现有部署与用户预期。
- 不新增有状态依赖；企业交付只需 PostgreSQL + 可迁移 workspace backend。
- 复用现有租约模式与工具，改动面小，上游合并冲突可控。

**Negative / accepted**

- 副本故障时 in-flight turn 丢失、流式输出中断一次，需刷新续聊。
- 飞书去重数据库在持有通道的副本本地，通道迁移后短窗口内可能重复处理（已声明）。
- 每个副本仍加载全部 enabled 专家；Agent 级归属/分片列为 Phase 3 按需项。
- 需要一次文档口径同步：ADR 002 与 `docs/agent-os-roadmap.md` 的表述要标注与 HA-1/HA-2 的适用边界。

## Out of scope

- 严格 active-passive / 全局 leader；全双活 Agent 运行时（会话级状态迁移）；in-flight turn 跨节点恢复（另立项）；多租户；跨地域双活；CRDT / 实时协同；自动扩缩 / 通用容器编排；Redis 依赖。

## Follow-ups

- `docs/cluster_CN.md` 补充 RTO/RPO 口径与 HA profile 前置条件（可迁移 workspace backend、PG HA 外部责任）。
- ADR 002 与 `docs/agent-os-roadmap.md` 标注适用边界，消除与 ADR 001 的口径冲突。
- 按 `design/enterprise-ha-and-solution-plan.md` v2 执行 Phase 0–3。
