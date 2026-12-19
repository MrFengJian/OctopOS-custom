# 企业级交付实施计划

> 日期：2026-12-18
> 适用基线：`feature/ha`（多副本共享 PostgreSQL 控制面 HA profile）
> 相关文档：[ADR 004](./adr/004-high-availability.md)、[企业高可用部署](./enterprise-ha.md)、[MiniApp 一致性契约](./consistency-contract.md)

## 目标与验收原则

假设目标形态为：**多副本共享 PostgreSQL 控制面的 HA profile（单租户、多用户）**；单机 SQLite 默认形态行为不变；企业客户以 Kubernetes / 容器化部署为主。

- **企业可交付门槛**：多副本不丢数据、故障可自动接管、升级可回滚、运维可观测、身份可对接、合规材料齐全。
- **每个工作包必须给出**：实现范围、涉及模块、自动化测试 / 验收命令、文档更新。
- **不引入新有状态依赖**：继续遵守 ADR 004（不引入 Redis；只用 PostgreSQL 原生能力），除非触发 HA-3 重评条件。
- **兼容性**：默认单机 SQLite 行为不变；HA 专属行为由 `OCTOP_HA=1` 或部署配置显式开启。

当前基线收口状态（M0，2026-12-19 更新）：

- 第 1、3、4 项修复已提交（HA 架构文档状态同步、Token 配额 `usage_log` 同事务结算、跨副本 WS 帧发布顺序）。
- 第 2 项 `design/` 文档死链已清理，改为指向仓库内 `docs/` 文档。
- 基线红项已修复：`uv run ruff format --check src tests` 与 `uv run pytest tests/unit/i18n -q` 通过。

已核对的现有能力基线（2026-12-18，避免重复立项）：

- **身份/认证**：OIDC 授权码 + PKCE + nonce + state + ID token 校验 + JIT 建号已实现（`src/octop/infra/auth/sso/service.py`）；TOTP、WebAuthn/Passkeys、恢复码、MFA 锁定及 JWT `mfa_version`/`password_version` 已实现（`src/octop/infra/auth/mfa/service.py`）。
- **权限**：已有角色模板（含自定义角色）与细粒度权限目录（`src/octop/infra/db/repos/user_roles.py`、`src/octop/infra/users/permissions.py`）。
- **审计**：已有 `audit_log` 基础写入与查询（登录、用户策略变更等）。
- **Helm**：PDB、podAntiAffinity、startup/readiness/liveness 探针、`OCTOP_HA=1` 已在 chart 中（`deploy/helm/octop/templates/pdb.yaml`、`deployment.yaml`）。
- 因此 Phase 2 的工作包按「在现有能力上补齐缺口」重写；Phase 1 增补 WP1.0、WP1.5–WP1.8，并扩展 WP1.1–WP1.4。

---

## Phase 0：分支收口与基线恢复（1–2 人日）

| WP | 内容 | 涉及文件 | 验收 |
|---|---|---|---|
| P0-0a | 提交并推送本次 1/3/4 修复，按文档与代码拆成 2 个 commit | 当前未提交的 10 个文件 | 工作区干净，`origin/feature/ha` 同步 |
| P0-0b | 修复第 2 项 `design/` 死链 | `docs/enterprise-ha.md:3`、`docs/ha-architecture.html:700,762`、`docs/adr/004-high-availability.md:6,15,16,78` | 仓库内链接可解析；无需加入 gitignore 的 design 文件 |
| P0-0c | 修复基线红项：ruff format 两个文件；对齐 dashboard/backend `skills` 英文标签 | `src/octop/infra/users/manager.py`、`tests/unit/agents/test_agent_manager.py`、`dashboard/src/locales/en.json` 或 `src/octop/i18n/en.json` | `uv run ruff format --check src tests`、`uv run pytest tests/unit/i18n -q` 通过 |
| P0-0d | 跑完整门禁并记录结果 | — | `make all` 绿；本机 bwrap 限制下以 CI 全绿为准 |

---

## Phase 1：HA 生产可靠性（P0，约 4–6 周）

### WP1.0 跨副本运行时配置与 Agent 生命周期收敛（P0，L，8–12 人日）

**目标**：在任一副本修改 agent / provider / plugin / connector / security policy 后，其他副本在秒级内收敛；故障切换后存活副本可以使用任意已创建专家，不依赖重启。

- 运行时配置版本化：为 `agents`、`providers`、`plugins`、`security policy`、`tool guard rules` 等增加配置版本/内容哈希（或统一 `runtime_config_version` 表）；`server._start_ha_loops()` 增加周期 reconcile 循环（可结合 PG 唤醒），`AgentManager` / `PluginManager` / `SecurityPolicyStore` / provider 工厂按差异 reload/start/stop。
- 本地写操作仍立即生效；其他副本在不超过 2 个 reconcile 周期内收敛；reconcile 需幂等、有单副本并发保护、失败只影响本副本并记录原因/指标。
- 拆分期望状态与副本运行态：`agents` 的 `enabled`/期望状态与 `last_state` 分开；新增 `agent_instance_state(agent_id, instance_id, state, last_error, updated_at)`（或等价表），多副本不再互写同一 `last_state`。
- `AgentManager.get_agent()` 缺失时可按需启动（仅 desired enabled 且配置合法时）；处理并发启动、已注册幂等、启动失败只写本副本状态。
- 安全相关配置（SecurityPolicy、命令护栏规则、插件启用/依赖、connector/MCP 配置）必须纳入同一收敛路径，不允许某副本长期使用旧安全策略。
- 涉及文件：`src/octop/infra/agents/manager.py`、`src/octop/infra/server.py`、`src/octop/infra/agents/security/`、`src/octop/infra/agents/plugins/`、`src/octop/infra/db/repos/agents.py`、新迁移 `octopos_migrations/059_*.sql/.pg.sql`（或按实际最新编号顺延）。
- 测试：`tests/integration/test_ha_runtime_config.py`（A 修改 agent/provider/plugin/tool guard → B 收敛；A 停/删专家 → B 停止；A 新建专家 → B 可正常对话；A 崩溃后 B 继续服务），`tests/unit/agents/test_agent_runtime_state.py`。
- 文档：`docs/consistency-contract.md` 增加「运行时配置收敛」承诺与收敛时延。

**验收**：双实例配置变更在约定时限内收敛；强杀 A 后 B 无需重启即可使用 A 上创建的专家；不存在多副本互写同一 runtime `last_state`；`uv run pytest tests/integration/test_ha_runtime_config.py -q` 通过。

### WP1.1 HA 启动 / readiness 配置防呆（M，4–6 人日）

**目标**：多副本配置错误在启动或接入流量前失败，不再依赖部署文档人工保证；存量部署有平滑过渡路径。

- 在 `src/octop/infra/ha.py` 增加统一校验入口，并在 `server.py` 启动路径和 `api/routers/health.py` `/ready` 调用：
  - `OCTOP_HA=1` 时校验控制面为 PostgreSQL（已有，补充测试覆盖所有入口）；
  - 校验专家 workspace **存储** backend 为可迁移后端（PG/S3/COS/OpenSandbox 等），拒绝本地盘 / `emptyDir` / `local_shell` 存储根；区分「存储 backend」与「无状态执行环境」（shell/docker/OpenSandbox），不要把执行环境与存储一概而论；
  - 对已有本地 backend 配置采用分阶段发布：`warn`（启动/ready 200 + 明确告警）→ 迁移工具/提示（WP1.2、WP1.5）→ 严格拒绝；支持配置开关（如 `OCTOP_HA_STRICT_WORKSPACE=1`）并在首个 HA 版本默认 `warn`，避免升级即不可启动；
  - 创建/更新/启动专家时同样校验，覆盖存量之外的新增路径；
  - 校验 `OCTOP_TRUSTED_PROXIES` 配置合法并与部署形态匹配；Helm 在 `deployment.yaml` 暴露 `OCTOP_TRUSTED_PROXIES`（默认需覆盖 Ingress Pod/节点 CIDR，而不是 loopback），避免后端只看到 Ingress IP；
  - 校验副本关键配置一致性（版本、`default_timezone` 仅告警）；HA 下对本地 `config.json` 的共享配置写操作给出明确语义（见 WP1.4）。
- readiness 增加缓存的 workspace backend 可达性探测（超时短、失败返回明确 reason）；配置不合法时返回 503 + 明确 reason；补充单元测试（`tests/unit/infra/test_ha_guard.py`）与集成测试（`tests/integration/test_health_probes.py`）。
- 文档：`docs/enterprise-ha.md` 前置条件补充「启动 / readiness 会拒绝不合法配置」及 `warn → strict` 升级步骤、`OCTOP_TRUSTED_PROXIES` 在 Helm/K8s 下的配置方式。

**验收**：HA + SQLite 启动失败；HA + local backend 在 warn 模式可启动并告警、strict 模式启动 / ready 失败并返回可读错误；workspace backend 不可达时 ready 503；正常配置 ready 200。

### WP1.2 HA 下单机文件能力清障（L，8–12 人日）

**目标**：消除故障切换后数据丢失 / 重复处理的单机文件依赖，并明确存量部署的迁移边界。

- 先按 `src/octop/infra/utils/paths.py` 的 `PathLayout` 做完整本地状态盘点，而不是只处理已知三项：至少核对 `config.json`、`backups/`、`sessions/*.jsonl`、`feishu-dedup.sqlite`、`connector-cli/`、日志 / 缓存；并确认 PG 模式下已以 DB 为源的技能包、知识库、插件、发布专家、头像（本地目录仅缓存）不再被误列为迁移对象。
- 飞书去重库 `feishu-dedup.sqlite`：迁入控制面 DB（按通道 / 消息键幂等表 + fork 迁移），多副本共享；保留单机回退路径。**去重逻辑归 `octop-gateway` 库**，需先确认跨仓库改动方案、版本 pin 与发布顺序。
- `connector-cli` 登录态（`OCTOP_HOME/connector-cli/<kind>/<key>/`）：改为加密写入 `credential_blob` 或 DB 表（node-local 文件仅作缓存），HA 下禁用仅本机存储的 CLI 能力并明确报错。
- `sessions/*.jsonl` 兜底：HA 下关闭本地 JSONL 兜底（checkpoint / history 以 PG 为准），或迁移到共享对象存储；确认 harness 库侧是否有对应兜底写入。
- 迁移边界：明确是否支持存量单机 → HA（SQLite→PG、本地 workspace→可迁移 backend）。若支持，提供数据导入 / workspace 复制工具与校验脚本；若不支持，在 `docs/cluster_CN.md`、`docs/enterprise-ha.md` 与销售交付边界中明确「HA 从新库 / 新 workspace 部署」，不要只留在已知限制里。
- 为每类能力增加 HA 模式开关及测试（双 PG 实例切换后仍可读写 / 去重）。
- 文档：更新 `docs/consistency-contract.md` §2 已知限制，移除 / 缩小「本机文件」条目；同步 `docs/cluster_CN.md`。

**验收**：HA 下双实例分别执行同一飞书消息 / 同一 connector 操作不重复；切换 owner 后无需本机文件仍可继续；本地状态盘点清单每项有归属与测试；迁移工具（如提供）在一次性环境验证通过。

### WP1.3 可观测性基线（M–L，6–10 人日）

**目标**：企业运维可通过标准监控 / 日志 / 告警发现故障与容量问题。

- 新增 Prometheus 指标导出端点（独立端口或有认证的内网路径 + `NetworkPolicy` 限制，明确不暴露到公网）；指标带 `instance_id`、`role`、`version` 标签；避免把 `thread_id` / `user_id` / `agent_id` 等高基数字段放进指标标签（放日志 / trace）。覆盖：
  - HTTP 请求、错误、延迟；turn 成功 / 失败 / 耗时；LLM 调用与重试；
  - cron / channel / app task / delivery 队列与租约过期 / 接管次数；配置收敛失败/延迟（WP1.0）、workspace backend 探测结果；
  - `quota_slots` / `quota_hits` 拒绝计数、token 配额拒绝、reservation 过期回收、quota DB 失败时的 fail-open/closed 计数；
  - DB 连接池使用/等待、裸连接数、迁移版本、readiness reason、backup/restore 结果；
  - 现有进程内 `METRICS`：先用桥接方式导出核心指标，再按需迁移到统一注册表，避免全量重写阻塞 M1。
- 结构化日志带 `trace_id` / `instance_id` / `agent_id` / `thread_id`，明确 trace 上下文在异步任务、线程池、IM/bridge/webhook 与跨副本转发中的传播；敏感字段脱敏需有自动化回归测试。
- 跨副本指标聚合采用外部 Prometheus 拉取（计数器按实例重启语义解释）与必要的 DB 聚合 gauge，不依赖跨副本内存合并。
- 提供可直接使用的 Prometheus 抓取配置、告警规则（含租约续约失败、接管异常、队列积压、配额拒绝突增、schema mismatch、workspace backend 不可达）与 Grafana 看板 JSON（放 `deploy/monitoring/` 或 docs），并给每条告警写 Runbook。
- 扩展 `api/routers/observability.py` 的 OTLP / CLS trace 配置文档，补充 metrics 导出说明。

**验收**：两副本同时导出指标且可区分；强杀一个副本后，告警能观测到 lease 接管与队列恢复；`deploy/monitoring/` 配置可直接抓取；日志脱敏回归测试通过。

### WP1.4 升级、备份恢复、Helm 生产化与灾备演练（L，8–12 人日）

**目标**：企业可证明升级可回滚、数据可恢复；HA 下配置/备份/恢复具备多副本语义。

- 备份与恢复（HA 语义）：
  - 文档与 Helm 明确：**生产 HA 必须使用外部高可用 PG**（托管 PG 或带复制/PITR 的自管 PG）；chart 自带单副本 PG 仅用于试用，生产 profile 默认关闭或显式标注非 HA；
  - 备份目标必须持久化：`paths.backups_dir` 在 Helm 中为 `emptyDir`，HA 下禁用仅写本地的自动备份，要求对象存储/持久卷；自动备份配置不能只存在单个副本的本地 `config.json`（见下），清理/保留策略需 DB 租约或统一调度；
  - 备份范围拆分：PG（控制面 + memory/checkpoint + KB/向量 + 文件内容表）与可迁移 workspace（S3/COS/PG/OpenSandbox）分别定义备份/快照与一致性边界；当前 `system_archive` 只遍历本机 `ws.is_dir()` 路径，远端 workspace 需补快照方案；明确 RTO/RPO 与 `pg_dump`/WAL(PITR) 选择、加密与保留；
  - 密钥处理：`secrets` 表被排除在业务 dump 外（`pg_dump.py` / `snapshot.py`），需明确 JWT secret、connector Fernet key、SSO/存储凭据的独立托管（KMS/Secret/加密导出）与恢复步骤；恢复演练必须验证加密凭据可解密，而非只验证表行数；
  - HA 恢复流程：恢复前需停止/排空全部副本并阻止写入（不能只靠单副本进程内锁），恢复后运行迁移、恢复密钥、统一重启；提供可执行的 Runbook 与一次性环境演练。
- 升级与迁移：
  - 统一文档口径：禁止「所有副本必须同版本」与「N-1 + additive schema 共存」同时出现；明确滚动升级仅允许 expand/contract（只加列/加表，不删列/改语义/重命名），破坏性变更走停机或分阶段发布；
  - CI 增加迁移兼容性检查（拒绝破坏性 DDL / 要求 expand-contract 标记）与真实 N-1 双实例升级测试（旧副本持续接流量，新副本迁移后旧副本仍 ready 且关键读写通过）；
  - 迁移执行设 `lock_timeout` / `statement_timeout`，评估大表在线 DDL、启动期重复 `_ensure_*` 修复耗时与 startupProbe 5 分钟预算（`deployment.yaml` 当前 60×5s），避免升级期间长时间锁表；
  - 本地 `octop backup` / `restore` 与 HA 运维区分，文档明确 HA 下不支持的本地恢复入口。
- 共享配置与备份设置：
  - 管理台 `/api/admin/app-config`、backup 自动配置目前读写本副本 `config.json`；HA 下要么迁入 DB/ConfigMap 统一管理，要么明确拒绝共享配置的本地写操作，禁止出现「只在副本 A 生效」的配置。
- Helm 生产化：
  - 已将 PDB、podAntiAffinity、探针、`OCTOP_HA=1` 计入基线，不重复实现；补齐 `securityContext`（非 root、只读根文件系统、seccomp）、`topologySpreadConstraints`、`NetworkPolicy`、`existingSecret`（应用/数据库/备份/TLS）、`terminationGracePeriodSeconds` 与 `preStop`、PDB 在 `replicaCount=1` 时的行为；
  - external PG（host/port/secret/sslmode/CA）与 `OCTOP_TRUSTED_PROXIES` 纳入 values 与默认校验；生产 profile 默认启用 HA 配置与外部 PG，bundled PG 仅作试用。
- 最小维护/排空能力（从 WP4.2 提前）：
  - 提供 `drain`/maintenance 开关（CLI/API + preStop 联动）：`/ready` 返回 503、停止接收新 turn、在有界时间内等待在途/审批等待状态、释放租约后退出；滚动升级与恢复都依赖它。
- 自动化故障演练：扩展 `deploy/docker/ha-drill.sh` 为断言型脚本（kill 副本、租约接管、WS 广播、ready 不中断、备份恢复），并在 CI 夜间任务 + 发版门禁运行（不再只是“可选”）。

**验收**：备份恢复演练在 PG + 远端 workspace + 密钥托管下成功；旧副本 + 新 schema 在持续流量下 ready/读写符合预期；Helm `helm template` / lint 通过且生产 profile 默认外部 PG；维护模式可将指定副本流量平滑归零；`bash deploy/docker/ha-drill.sh` 断言通过。

### WP1.5 共享 workspace 并发与可迁移 backend 兼容（P0，L，8–12 人日）

**目标**：多副本下同一专家的 workspace 写入正确，可迁移 backend 真正可用，技能包/默认专家不再与 HA 约束冲突。

- 单写者/并发控制：将 P3-1 中与正确性相关的部分提前到 Phase 1——按 `agent_id` 做副本归属/亲和，或增加 `agent_turn:{agent_id}` / workspace 写租约，串行化同一专家的 turn 与 workspace 写操作；启动 seeding、内置技能同步、发布快照导出、文件 checkpoint 等写操作也需纳入租约或保证单副本初始化/幂等。
- 明确存储 backend 与执行 backend 的边界：HA 允许远程存储 backend（PG/S3/COS/OpenSandbox workspace 等）搭配无状态执行环境；拒绝节点本地存储，不要把所有 `local_shell` 一刀切，除非明确禁用依赖本地宿主路径的能力。
- 技能包兼容：当前技能包只支持 `local_shell/filesystem` 宿主路径挂载（`agents/manager.py`）；为远程 backend 增加通过 `BackendWorkspace` 同步/挂载技能包内容的方式，或明确返回可读错误并在 UI 提示 HA 不支持；默认专家模板在 HA 下选择可迁移 backend。
- 本地专属能力矩阵：browser/desktop/connector-cli 等依赖本机状态的能力列出 HA 支持/降级/禁用矩阵，并在 API/UI 返回明确错误。
- 与 WP1.2 的迁移工具衔接：本地 workspace → 可迁移 backend 的复制工具或明确 greenfield-only 边界。
- 测试：双实例不同 thread 同 agent 并发写同一 workspace 文件无 lost update/半写；远端 backend 技能包加载；双副本同时启动 seeding 幂等；迁移工具验证。
- 文档：更新 `docs/cluster_CN.md` §3/§4、`docs/enterprise-ha.md` 与 `docs/consistency-contract.md` 的 workspace 限制条目。

**验收**：双实例并发操作同一专家不损坏 workspace；远端 backend 下技能包可用或给出明确错误；强制 backend 校验（WP1.1）前存量配置有迁移/告警路径。

### WP1.6 可交互等待状态的 HA 语义（P0，M，5–8 人日）

**目标**：副本崩溃时 HITL 审批、定时任务等待、团队等待与取消操作有明确降级和清理，不留下永久卡死状态。

- `hitl_pending` 增加 `owner_instance_id` / 租约 / 过期状态字段；结合 `instance_presence` 做孤儿回收（标记 `expired`/`interrupted`，通知前端），明确可跨副本 resume（基于 PG checkpoint）与只能中断的 pause 类型及用户提示。
- `SessionExecutionRegistry`、cron `waiting_approval`、团队 `member_reply` wait 等进程内等待状态：明确 owner 失联后的回收与 `cron_runs` 终态收敛（配合既有 `finish_orphaned`）；跨副本取消（stop/cancel）与 HITL 决策要么路由到 owner（DB 队列/通知），要么干净地返回冲突/过期并在 UI 提示重试。
- 明确 `ThreadTurnBusy` 在多副本下的策略：cron/外部事件遇到用户对话时是等待重试、排队还是标 `timed_out`（当前 `live_run` 会标 `timed_out`），避免多副本下定时任务被更高频地丢弃。
- 测试：强杀持有 HITL/定时任务审批的副本，验证卡片收敛、run 终态、另一副本不卡死且用户可重发；跨副本 stop/cancel 行为测试。
- 文档：`docs/consistency-contract.md` §2、`docs/enterprise-ha.md` 补充等待状态语义。

**验收**：owner 副本被杀后，HITL pending 与 cron run 在 presence/租约时限内收敛到明确终态；无永久 pending/卡死；`uv run pytest tests/integration/test_ha_hitl_failover.py -q` 通过。

### WP1.7 配额/预算预扣准确性与 LLM 计量统一（P0，M–L，6–10 人日）

**目标**：对外承诺的配额语义与实际一致，所有模型调用可计量、可控。

- 语义收紧：决定 `usage_reservations` / `app_budget_reservations` 是「软预估闸门」还是「硬上限」并在 `docs/consistency-contract.md` 明确；当前 600s TTL 无续约，长 turn（多轮工具调用、900s 级外部 turn）会过期并产生超卖窗口，需增加续约/心跳（与 turn lease 对齐）或按 turn 租约回收；增加过期预留定期清理，而不是只在同一用户/应用下次 reserve 时顺带清理。
- 计量覆盖：盘点并统一所有 LLM egress 点（至少团队决策 `teams/decision.py`、文案/润色 `text_assist.py`、知识库 OCR/图谱 `knowledge/ocr.py` / `graph_extract.py`、专家清单生成、codex memory review 等），补上 usage 记录与配额预扣；`usage_log` 增加来源归因，确保成本报表口径完整。
- 结算健壮性：`ContextVar` 交接须有明确合同（流被包装/任务切换/IM/团队/HITL/cron 分支），优先改为显式返回或就地结算；补缺失 usage、异常、取消、跨 task 边界测试。
- 性能与口径：避免 `TokenQuotaRepo.reserve()` 在 per-user advisory lock 内对 `usage_log` 做全历史 SUM（考虑维护已用计数/按月聚合/分区）；统一 MiniApp 日预算的 UTC 日切与配置 `default_timezone`/报表口径（或显式文档声明 UTC 日）；检查索引与清理策略。
- 与 WP4.1 对齐：团队/数字员工预算硬门控使用同一套预扣/续约/计量实现，不另起机制。
- 测试：双实例并发预扣不超卖（按最终承诺语义）；>600s 长 turn 并发测试；辅助模型调用进入 `usage_log`/配额；取消/失败释放；`uv run pytest tests/unit/users/test_token_quota_reservations.py tests/integration/test_ha_quota_reservations.py -q`。
- 文档：同步 `docs/consistency-contract.md` §1/§2、`docs/enterprise-ha.md` 的配额表述。

**验收**：长 turn 与并发场景按文档承诺无超额（或明确标注软上限）；所有列出的 LLM 入口可在 `usage_log` 检索并受配额约束；过期预留可被定期回收。

### WP1.8 PostgreSQL 运行契约、连接预算与故障转移（P0，M–L，6–10 人日）

**目标**：常见企业 PG 运行形态（PgBouncer/托管 PG/主备切换）下行为明确、连接可控、故障可恢复。

- 连接与超时：`PostgresPool` 的 `max_size`/`min_size`、connect/statement/lock/idle-in-transaction 超时可经环境变量/Helm 配置；提供多副本连接预算公式（含 pool、LISTEN、迁移、session lock、后台任务）并写入部署文档。
- 裸连接治理：盘点并收拢绕过连接池的连接（`db/locks.py` session advisory lock、`realtime_relay.py` LISTEN、`knowledge/pg_index.py` 每次构造新连接并执行 DDL、文件存储 `PostgresBackend` 等）；避免热路径 DDL/高频建连。
- PgBouncer / RDS Proxy 兼容：文档与配置明确 transaction pooling 与 session 级 `pg_advisory_lock` / `LISTEN` 不兼容；要求 session pooling 或为 LISTEN/迁移/session lock 提供直连 DSN，必要时在启动检查中告警/拒绝；统一 `sslmode`（当前 `db/file_store.py` 硬编码 `prefer`）与 CA/TLS 配置。
- 故障转移：新增真实 PG 主备切换/提升演练（可用容器双实例或临时复制），验证连接池恢复、LISTEN 重订阅、session lock 释放/重取、DB 时钟切换后的租约接管；处理 `realtime_frames` 等基于自增 id 游标的消费者在异步切换序列回退时可能跳过帧的问题（重同步/检测或明确对称复制要求）；在文档明确同步/异步复制 RPO、split-brain fencing 的 DBA 责任。
- 广播吞吐：`realtime_frames.publish` 的全局 advisory lock 序列化所有副本的用户级帧，纳入最小压测并优化（按目标分片/批量/安全游标消费等）。
- 测试：连接预算配置测试；PgBouncer 模式检查/文档测试；容器化 PG failover 集成测试；最小双副本负载冒烟（并发 turn、WS 扇出、事件投递、锁竞争）。
- 文档：`docs/enterprise-ha.md`、`docs/cluster_CN.md` 补充 PG 版本/TLS/PgBouncer/故障转移与连接数配置。

**验收**：可配置连接池并在连接预算内稳定运行；PG 主备切换演练后 ready 恢复、租约/广播/连接池行为符合预期；PgBouncer transaction pooling 的不支持项在启动或文档中明确可见。

---

## Phase 2：企业身份、权限与安全（P0/P1，约 2–3 周）

### WP2.1 企业单点登录补齐（OIDC 增强 + SAML 2.0 + SCIM）（L，8–12 人日）

> 基线：OIDC 授权码 + PKCE + nonce + state + ID token 校验 + JIT 建号已存在（`src/octop/infra/auth/sso/service.py`），本 WP 不重建已有流程。

- OIDC 增强：属性→角色/组映射（subject / email / name / groups claim）、默认角色、`auto_provision` 开关、`email_verified` 与域名白名单、已有本地用户绑定冲突规则（防账号接管）；SSO 登录 state/login code 保持 DB 存储，确保回调落到另一副本仍可完成。
- 新增 SAML 2.0：SP metadata、assertion 验签/有效期/受众/重放防护、IdP 证书轮换、属性映射、IdP 发起/SP 发起登录。
- 会话与登出：IdP 证书轮换、单点登出 / back-channel logout（或明确不支持并给出强制下线替代）；与 WP2.2 的 token 撤销机制配合实现登出/禁用即时失效（含已有 WebSocket 踢断）。
- 供给与分组：SCIM 2.0 users/groups（或与客户明确约定由 IdP 组属性映射替代并在合同/文档声明），离职禁用/删除同步；与 LDAP 共存策略：同一用户名/邮箱/身份冲突规则明确。
- 安全兜底：IdP 不可用时保留本地 break-glass 管理员登录与恢复流程。
- 配置页面与 API：Provider 配置（secrets 只写不读）、测试连接、属性映射预览、默认角色。
- 测试：mock OIDC / SAML IdP 完成登录、JIT 建号、组→角色映射、回调跨副本、登出/禁用即时失效、SAML 重放与过期拒绝、SCIM 供给/回收（如实现）。
- 文档：`docs/ldap.md` 旁新增企业 SSO 指南、冲突与兜底说明。

**验收**：mock OIDC / SAML 完成登录、组映射、跨副本回调与登出/禁用即时失效；SCIM/协议缺口在文档与合同边界中明确；`uv run pytest tests/unit/auth tests/integration -k "sso or oidc or saml or scim" -q` 通过。

### WP2.2 认证增强、API Token 与会话撤销（M，5–8 人日）

> 基线：TOTP、WebAuthn/Passkeys、恢复码、MFA 锁定及 JWT `mfa_version`/`password_version` 已存在（`src/octop/infra/auth/mfa/service.py`）；登录失败锁定已落 DB。

- 管理员强制 MFA 策略（按角色/用户/组强制、宽限期、恢复码/重置审计）；密码策略加固（长度/复杂度/历史/轮换提醒，与现有 DB 锁定配合）；评估并保留 WebAuthn/无密码登录作为推荐因子。
- API Token：显式 scope（复用现有权限 key 与 agent/app/guest scope 边界，覆盖 agent/thread/admin/audit 等）、过期时间、`last_used`、可吊销；服务账号与个人 token 分离；创建/吊销审计。
- 会话撤销：当前 `POST /api/auth/logout` 为无状态、不服务端撤销；设计 token 版本/jti denylist 与强制下线（含跨副本踢断已有 WebSocket），复用现有 `password_version`/`mfa_version` 校验并扩展到禁用/登出/SSO SLO。
- 审计：登录成功/失败、SSO/MFA 变更、token 创建/吊销/使用异常、密码/角色变更写入 `audit_log`，支持导出；高风险操作补齐结构化 payload。
- 测试：强制 MFA 策略流程、受限 scope token 越权 403、token 吊销后旧 token/WS 立即失效、跨副本禁用即时生效。

**验收**：管理员可强制 MFA 并在宽限期后阻止未启用用户登录；受限 scope token 越权返回 403；关键审计动作可检索/导出；旧 token 与既有 WS 连接在吊销/禁用后被拒绝。

### WP2.3 RBAC 与管理员权限拆分（M，5–8 人日）

> 基线：已有角色模板（含自定义角色）+ 细粒度权限目录 + 用户组；本 WP 基于现有模型扩展，不新建并行 RBAC。

- 以角色模板形式预置 `operator`（运维/发布：实例/维护模式/备份恢复/日志诊断，不含用户与密钥管理）、`auditor`（只读审计/用量/合规导出）、普通成员等最小权限默认值；保持 `admin` 与现有自定义角色兼容。
- 高风险接口（模型/供应商/连接器密钥、用户角色、备份、TLS/设置、维护模式、数据导出/删除）逐一补权限检查和审计；权限校验统一走 `require_permission`/现有权限目录。
- 权限矩阵文档 + 回归测试；与现有 `allowed_backend_types`、token 配额策略、专家归属规则对齐；明确 custom role -> built-in permission 的映射。

**验收**：每个高风险路由有权限测试与审计断言；`operator`/`auditor` 默认权限与矩阵文档一致；既有 `admin`/自定义角色行为不回归。

---

## Phase 3：合规、供应链与交付材料（P1，约 2 周）

### WP3.1 数据治理与合规接口（M，5–8 人日）

- 数据保留策略：`audit_log`、`usage_log`、任务/事件/通知/历史消息/轨迹/上传分块/预留表的可配置保留期与清理任务（默认值保守，支持企业覆盖）；清理任务需 DB 租约单飞、分批执行、幂等并记录审计，避免大表长事务/VACUUM 问题。
- 用户数据导出（JSON / zip）与删除 / 匿名化流程：覆盖控制面各表、MiniApp PII 脱敏、memory 各 `agent_<id>` schema、可迁移 workspace（含远端对象存储）、上传文件、通知/事件/轨迹；删除需有异步任务状态与幂等重试。
- 备份与法律保留：明确导出/删除对历史备份/PITR 副本的处理策略（恢复后重放删除队列或保留期覆盖）、legal hold 开关与说明；审计保留要求与删除请求的冲突规则文档化。
- 审计日志归档/导出（JSONL/CSV + 按时间范围/actor/action 过滤）；防篡改采用最小权限（运行时 DB 角色对 `audit_log` 无 UPDATE/DELETE）+ 定期签名摘要/外部 SIEM/WORM 转发，避免在单表上做需要全局串行的哈希链。
- 文档：数据流/数据分类清单、隐私说明模板、AI 数据出网/供应商 DPA 说明与可配置模型供应商 allowlist/代理出口边界。

**验收**：导出/删除接口有自动化测试（覆盖远端 workspace 与 memory）；保留清理任务双实例下只执行一次且幂等；审计导出格式与文档一致；恢复后删除策略演练通过。

### WP3.2 密钥与机密管理（M，4–6 人日）

- 密钥环与轮换工具：JWT secret、connector Fernet key、storage 凭据、SSO client secret 支持多版本（`key_id` 信封）、旧值解密/新值写入的宽限期、重加密任务（带租约/幂等/可回滚）、轮换审计；明确旧密钥保留与销毁策略。
- 备份与密钥：业务备份刻意排除 `secrets` 表；需提供密钥（JWT/connector Fernet 等）的独立托管/加密导出与恢复 Runbook，并在一次性环境验证「恢复到新集群后连接器凭据可解密」。
- 可选外部秘密源（K8s Secret / Vault / KMS）接口约定，至少支持通过环境变量/Secret 挂载而不落镜像；生产 profile 默认使用外部 Secret。
- 数据库最小权限：运行时账号与迁移账号分离；`audit_log` 仅追加；限制跨 schema 权限；备份账号只读必要对象。
- 日志/错误响应/诊断包秘密脱敏回归测试（含 LLM 请求头、连接器凭据、SSO secret、数据库 URL）。

**验收**：轮换工具可在不停机情况下完成关键密钥切换与回滚；新集群恢复后加密凭据可正常解密；日志脱敏与 DB 最小权限测试通过。

### WP3.3 供应链与离线交付（M，4–6 人日）

- 生成 SBOM（Python / Node 依赖）并随 release 发布；容器镜像签名与 CVE 扫描接入 CI。
- 离线/内网安装包与镜像同步说明（镜像仓库 mirror、无外网时依赖准备）。
- 安全加固指南：TLS 终止与后端 TLS（PG/对象存储）、可信代理、最小权限运行、网络端口清单、审计开启、备份加密。
- 明确支持矩阵（K8s 版本、支持的 PG 版本与 pgvector、浏览器、OS/架构），并说明 PG 主备/PgBouncer 兼容形态（见 WP1.8）。

**验收**：release 附带 SBOM 与扫描结果；离线安装文档经一次性环境验证。

---

## Phase 4：一致性与企业运营补强（P1/P2，按客户需求排期）

### WP4.1 事件 / 任务一致性收尾（M–L）

- **coalesced expert 跨副本合并**：将 `expert.turn` coalesce 从进程内改为 DB 队列 / claim，保证多副本下按订阅合并；补充双实例测试与文档。
- **团队 / 数字员工预算硬门控**：基于 WP1.7 的统一预扣/续约/计量实现为团队运行预算增加原子预扣/结算与硬上限，不另起机制（当前团队决策直接调用模型，需先接入统一计量入口）。
- **用量与成本报表**：基于完整 `usage_log`（含 WP1.7 补齐的辅助 LLM 调用）提供按用户/专家/团队/应用/时间的聚合导出与对账接口；按 WP1.7 确定的口径说明预扣估算值与实际入账差异。

**验收**：双实例并发触发同一订阅只产生一次合并回合；预算并发符合 WP1.7 硬上限语义；报表口径与 `usage_log` 一致且覆盖所有模型调用。

### WP4.2 运维操作面（M）

- （最小排空/维护能力已在 WP1.4 提前）补全运维操作面：按实例查询/排空/恢复、维护模式 CLI/API、与 k8s preStop 联动细节、`OCTOP_TRUSTED_PROXIES`/运行参数诊断。
- 管理面展示实例 `instance_presence`、租约 owner、配置收敛状态（WP1.0）、任务积压与过期租约；故障时快速定位。
- 诊断支持包脚本：配置快照（脱敏）、schema 版本、健康状态、连接池/PgBouncer 模式、日志片段并自动脱敏。

**验收**：维护模式可将指定副本流量平滑归零并释放租约；支持包不包含明文密钥；管理面可看到实例/租约/收敛状态。

### WP4.3 容量与架构按需项（L，按触发条件）

- 多副本完整压测报告：并发 turn、WS 扇出、事件投递吞吐、DB 连接池/锁竞争、租约续约延迟、配额/广播热点（含 WP1.8 最小冒烟的扩展场景）。
- 按 ADR 004 HA-3 触发条件评估是否引入 Redis（副本长期 >5、扇出数百/秒、或客户已有 Redis）。
- Agent 归属/分片（P3-1）的容量与架构部分、多租户/组织隔离：仅在明确客户合同要求时立项；注意单写者/workspace 正确性部分已提前到 WP1.5。

**验收**：压测结果形成基线并给出容量建议；架构决策记录于 ADR。

---

## 里程碑与建议顺序

| 里程碑 | 包含 | 企业可用状态 |
|---|---|---|
| M0 可合并 | Phase 0 | 分支可合入 `develop`，CI 绿 |
| M1 HA 可交付 | Phase 1（WP1.0 → WP1.1/1.2 → WP1.5 → WP1.6/1.7/1.8 → WP1.3/1.4） | 多副本配置一致、workspace 并发安全、PG 运行与恢复可验证、等待态可收敛、配额口径准确、可观测（试点客户） |
| M2 企业集成 | Phase 2 | 单点登录/SCIM、最小权限、会话撤销与审计满足企业 IT 准入 |
| M3 合规交付 | Phase 3 | 采购/安全审查材料齐全，可离线/合规部署，密钥与备份恢复可证明 |
| M4 深度能力 | Phase 4 按需 | 复杂事件一致性、成本对账、运维自动化 |

**建议先做的三个工作包**：WP1.0（跨副本配置/生命周期不收敛会让 HA 在真实使用中“时好时坏”）、WP1.1 + WP1.2 + WP1.5（防呆、本地状态清障与 workspace 并发/backend 兼容是真实数据风险，需一起设计 warn→迁移→strict）、WP1.8（PG 连接/故障转移契约不确定会阻塞企业环境部署）。WP1.6/1.7 紧随其后；WP1.3/1.4 可与上述并行；Phase 2 的 WP2.1/2.2/2.3 在现有 OIDC/MFA/RBAC 基线上补缺口，合规材料与 Phase 4 根据客户合同排期。
