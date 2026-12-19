# 企业高可用部署（多副本共享 PostgreSQL）

> 决策依据：[ADR 004](./adr/004-high-availability.md)；分解与验收：[design/ha-final-execution-plan.md](../design/ha-final-execution-plan.md)；一致性契约：[consistency-contract.md](./consistency-contract.md)。
> 中文快速上手仍见 [cluster_CN.md](./cluster_CN.md)。

## 1. 拓扑

```text
             入口 LB / Ingress（TLS 终止、cookie 亲和 OCTOP_AFFINITY、长 WS 超时）
                    │                         │
              Octop 副本 A               Octop 副本 B
              HTTP / MiniApp / WS        HTTP / MiniApp / WS
              cron / channel / task 租约  cron / channel / task 租约
                    └────────────┬────────────┘
                         PostgreSQL（控制面 + memory/checkpoint + KB/向量 + 租约/状态）
                         workspace：可迁移 backend（PG / OpenSandbox / TOS 等）
                         PG 备份/高可用由客户或托管服务提供
```

## 2. 前置条件

- **PostgreSQL 控制面**：`OCTOP_HA=1` 时拒绝 SQLite（`open_database` 与启动/绑定路径均校验，明确报错）。`pyproject`/镜像需带 `psycopg`。
- **同版本副本**：滚动升级期间新副本启动会执行迁移；旧副本 readiness 变 503 后退出流量（见 §5）。
- **可迁移 workspace backend**：专家工作区不得依赖本机盘或 Pod `emptyDir`；使用 PostgreSQL、S3/COS/OSS/OBS/TOS、OpenSandbox/CubeSandbox 或持久化 e2b_compat 等可迁移存储。`local_shell`、`filesystem`、`docker` 等节点本地 workspace 在 HA 下不可迁移。
  - 首个 HA 版本默认 `warn`：启动/readiness 成功但输出明确告警（`/api/health/ready` 响应附 `warnings`）；
  - 完成 workspace 迁移后设置 `OCTOP_HA_STRICT_WORKSPACE=1`：启动直接失败，`/ready` 返回 503 `workspace_backend_not_migratable`；
  - 创建、更新、启动专家时也按同一模式校验 backend。
- **启动 / readiness 配置校验**：HA 启动和 `/ready` 会校验 PostgreSQL、`OCTOP_TRUSTED_PROXIES` 格式与 workspace 存储 backend；`/ready` 缓存探测远程 workspace 存储（2s 超时 / 30s 缓存，覆盖 PostgreSQL 与对象存储），不可达返回 503 `workspace_backend_unreachable`。副本 `version` / `default_timezone` 不一致通过 `instance_presence` 元数据告警。
- **入口**：按 cookie 固定同一浏览器到同一副本；WS 长连接超时足够大；健康检查使用 `/api/health/ready`（HAProxy 用 `option httpchk GET /api/health/ready` + `http-check expect status 200`，不要只做 TCP check）。移动端原生 HTTP/WebSocket 需实测是否携带入口下发的粘滞 cookie；Octop 客户端不注入实例标记。
- **可信代理**：Helm 通过 `config.trustedProxies`（默认常用集群私网 CIDR + loopback）注入 `OCTOP_TRUSTED_PROXIES`；生产环境应收窄到实际 Ingress/代理网段。仅信任 loopback 会给出配置告警，非法 IP/CIDR 在 HA 启动/ready 直接报错。
- **时钟**：主机与 PostgreSQL 需要 NTP 同步；租约/抢占/续约在 SQL 内使用 DB 时钟，但业务时间戳（cron/展示）仍依赖节点时钟。
- **初始化与 TLS**：`OCTOP_HA=1` 禁用内置 ACME 与 setup wizard 写入。使用 Ingress/负载均衡终止 TLS；首次管理员通过 `octop init`（容器 entrypoint 读 `OCTOP_DEFAULT_PASSWORD`）完成，扩副本前先完成引导。
- **PostgreSQL HA/备份**：Octop 不负责数据库故障转移；同步复制 RPO=0，异步复制为秒级；定期 `pg_dump`/`pg_restore` 演练。
- **存量单机 → HA 迁移边界**：HA 从新的 PostgreSQL 控制面与新的可迁移 workspace 开始。本仓库不提供 SQLite→PostgreSQL 自动迁移，也不提供本地 workspace→远程 backend 的自动复制工具；存量专家需在上线前把工作区文件手动复制到目标可迁移 backend（或重新创建/安装），否则只能继续使用节点本地盘（`warn`）或无法满足 HA 前提。可先以 `warn` 过渡并完成迁移，再用 `OCTOP_HA_STRICT_WORKSPACE=1` 强制拒绝本机 backend。

## 3. 故障切换语义与 RTO/RPO

| 故障对象 | 行为 | 目标 |
|---|---|---|
| HTTP / 浏览器 | 断开 → LB 路由到存活副本 → 刷新续聊（历史/checkpoint/memory 在 PG）；in-flight turn 中断 | LB 健康检查周期 10–30s 级 |
| Cron / IM 通道 / 连接器租约 | 行级租约到期后其他副本接管；cron 至少一次；IM 重连一次 | ≤90s |
| 专家 workspace | 必须置于可迁移 backend | 部署前置 |
| PostgreSQL | 由托管服务或流复制提供；RPO 由复制模式决定 | 客户/DBA 定义 |
| 后台单例（system job / proactive / team sweeper / knowledge 索引 / bridge） | DB 槽位/租约 + 心跳；崩溃后由其他副本在租期到期后接管 | 与租期一致（≤90s 级，coalesce/expert 900s 除外） |

## 4. 多副本关键机制

- **行级租约**：cron、channel、app schedule、app task、external delivery、system job（`system_job_runs`）、proactive（`proactive_care_state`）、knowledge index/graph 与 bridge（`job_claims`）均在 DB 内抢占，使用 DB 时钟 + 条件 UPDATE。
- **副本存活**：每副本每 15s 写 `instance_presence`，TTL 60s；优雅退出删除。team `member_reply` wait 记录 `owner_instance_id`，只回收失联 owner 的 wait。
- **运行时配置收敛**：HA 下每副本每 5s 对 `agents` / `providers` / `settings` / `connectors` 的共享配置摘要对账，按差异 reload/start/stop 专家、同步 provider、应用安全策略/命令护栏/插件/连接器、重载记忆默认值；其他副本修改后无需重启即可生效。`agents.desired_state` 存共享期望启停，`agent_instance_state(agent_id, instance_id, state, last_error, updated_at)` 存每副本运行态，多副本不再互写 `agents.last_state`。
- **跨副本入站幂等**：在 Octop `GlobalProcessor` 入口增加 `channel_inbound_dedup(channel_id, message_key)` 控制面账本（migration 062），不需要修改 `octop-gateway`。IM 消息进入 turn/slash/HITL 前先按平台消息 ID 原子认领；`processed` 24h 内重投递静默丢弃；`processing` 遇 owner 失联或 90s 租约过期可原子接管；失败/取消释放。飞书 `feishu-dedup.sqlite` 仍作为本节点快速预过滤，其他渠道的进程内去重也由该账本统一兜底（无稳定消息 ID 的消息跳过并计数）。
- **跨副本控制命令**：`replica_commands` / `replica_command_events`（migration 063）把 dashboard 取消/停止与 HITL resume 从非 owner 副本转发到持有 thread turn 租约或 HITL pending 的 owner；owner 失联时命令过期/返回错误，HITL 审批按既有中断/过期语义收敛。
- **Connector CLI 登录态共享**：`connector_cli_state`（migration 064）按 `(kind, cli_config_key)` 保存连接器 CLI 登录态的 Fernet 加密快照（revision + SHA-256 摘要）；本地 `connector-cli/<kind>/<key>/` 仅作缓存。每次 CLI 操作/登录前按数据库 revision 恢复（数据库较新则覆盖本机缓存），操作/刷新/登出后以 CAS 回写；登出写空快照 tombstone，删除实例清理状态；Agent Mail 子进程将 `HOME` 指向实例目录并迁移旧版本机状态。
- **MiniApp 并发**：同 app 短写事务用事务级 advisory lock 串行；长操作（source run）用会话级锁 `light_app_ops:{app_id}`（PG）；同 target delivery 单飞使用 `(target_type,target_id)` + 事务锁。
- **全局配额与限流**：MiniApp LLM 并发槽、公开链接、外部服务调用、事件发送、CSP 上报及 webhook/订阅分钟限流使用 `quota_slots`（DB 时钟租约，90s TTL / 30s 续约）与 `quota_hits`（60s 滑动窗口），事务内按 key 串行；多副本合计不超过同一配额。
- **跨副本 WS 广播**：用户级帧经 `realtime_frames` 短时中转；PG `LISTEN/NOTIFY` 只携带行 id 唤醒，发布事务按全局 advisory lock 串行以保证 id 提交顺序，各副本读表后转发本地 `WebSocketHub`，监听不可用时 3s 轮询兜底，行 120s 过期清理。线程级流式帧仍为副本本地。
- **Thread turn 单飞**：同一 thread 的聊天、Scheduled、Proactive 与外部事件 turn 通过 `job_claims` 行租约 `thread_turn:{thread_id}` 互斥（DB 时钟，90s TTL / 30s 续约，owner 为唯一 `instance:token`）；并发请求返回 busy，失租时取消本地流。HA 下同一 agent 还持有 `agent_turn:{agent_id}` 租约，串行化该专家跨 thread 的 workspace 写入。
- **非 turn workspace 写租约**：HA 下启动 seeding、专家模板/团队模板初始化、技能包与内置技能/插件同步、dashboard 文件/头像/技能编辑、团队 manifest、checkpoint rewind/删除与发布快照导出，均与 turn 共用 `agent_turn:{agent_id}`（同一任务可重入）。冲突时用户写操作返回 409 `AGENT_BUSY`；后台启动 seeding/同步则跳过并记录日志，由持租约的活跃副本/下次启动完成；单机非 HA 模式为 no-op。
- **HITL 等待态回收**：`hitl_pending` 带 `owner_instance_id` / `lease_until`；HA 每 15s 扫描 owner 失联或租约过期的卡片，标记 `interrupted` / `expired`、关闭对应 `cron_runs.waiting_approval` 并向用户推送 `hitl_pending_expired`；非 owner 副本处理审批返回冲突/过期提示。
- **技能包远端兼容**：非宿主 workspace 启动/变更技能包时将选中包复制到 `skills/<slug>/...`；宿主 backend 仍用 `skills_dir` 挂载。
- **维护/排空模式**：`POST /api/admin/maintenance` 或 `{OCTOP_HOME}/.maintenance` 标记文件（Helm preStop 写入）让本副本 `/api/health/ready` 返回 503 `draining` 并拒绝新聊天 turn/审批恢复，便于滚动升级与维护前摘流量。
- **Token 配额原子预扣**：用户 lifetime `token_quota` 在模型调用前通过 `usage_reservations` 原子预留（PG 按用户 advisory lock），turn 流产生 usage 时把预留交给 `record_turn_usage` 与 `usage_log` 写入同事务结算；无 usage、失败或取消直接释放，崩溃预留 600s 过期回收，跨副本不超卖。
- **MiniApp 每日预算原子预扣**：AI 任务执行前通过 `app_budget_reservations` 按 app 每日桶预留 `TaskType.max_tokens`（PG 按 app advisory lock），完成后随 `usage_log` 同事务结算，失败/超时释放；跨副本并发不超卖，600s 过期回收。
- **分片上传会话**：扩展上传会话与分片落 `light_app_upload_sessions` / `light_app_upload_chunks`，PG 按 `upload_id` advisory lock 串行追加，任一副本可续传或完成；完成/丢弃即删，过期会话按 TTL 清理。
- **跨副本指标聚合**：每个 PostgreSQL 副本每 10s 将 `METRICS` 计数器增量累加到 `metric_counters`、将 gauge 快照写入 `instance_metrics`（60s TTL）；`/api/admin/metrics` 返回计数器总量与 live 副本 gauge 最大值，`/api/admin/metrics/instances` 返回各副本明细（`instance_id` / `role` / `version` / `started_at` / `updated_at`）。
- **Prometheus 观测导出**：`GET /api/admin/metrics/prometheus`（admin JWT）输出本副本 Prometheus 文本指标，带 `instance_id` / `role` / `version` 标签；桥接现有 `METRICS`，并导出 HTTP 请求计数/延迟直方图、turn 结果/耗时直方图、LLM 调用/重试、配额拒绝与预留回收计数、备份/恢复结果计数，以及 DB 派生 gauge（live 副本、job claims、MiniApp 任务/调度队列、外部事件投递、频道/cron 数、schema 版本、DB 连接池使用/等待）。外部 Prometheus 分别抓取各副本后聚合；抓取配置、告警规则、Grafana 看板与 runbook 见 `deploy/monitoring/`。
- **结构化日志**：请求中间件生成/透传 `X-Octop-Trace-Id`，日志行附带 `trace / instance / agent / thread` 上下文（`infra/log_context.py`）；Bearer token、query/header 中的 token/password/api_key 与常见密钥前缀在写入日志前脱敏。Agent turn 在 `AgentManager.stream/call/resume_hitl` 绑定 agent/thread 上下文并记录 turn 成功/失败/耗时。
- **健康探针**：`/api/health/live` 恒 200（不查 DB）；`/api/health/ready` 检查维护/排空状态（`draining` 返回 503）、`_started`、`database_bound`、DB ping、core/fork schema 均不低于本二进制期望版本（`current >= expected`，允许滚动升级期间共享库领先旧副本）。Helm 的 startup/readiness 用 `/api/health/ready`，liveness 用 `/api/health/live`。
- **可信代理**：`launch.py` 关闭 uvicorn `proxy_headers`，由 `client_ip.py` 单一路径按 `OCTOP_TRUSTED_PROXIES`（逗号分隔 CIDR，默认 loopback）从右往左解析 XFF；`setup.py`、bridge WS 使用同一解析。
- **部署清单**：Helm 与 `docker-compose.cluster.yml` 已设 `OCTOP_HA=1` 与探针；compose 自带本地 volume 仅用于控制面演练降级，真实 HA 需共享/可迁移 workspace backend。

## 5. 滚动升级

- 新副本启动在 advisory lock 下运行迁移（只跑一次），迁移完成前 `current < expected` 时 `/ready` 返回 503，不接流量；完成后 LB 放量。
- readiness 语义为 `current >= expected`：迁移只加列/加表（向后兼容）时，旧副本在共享库已升级后仍保持 ready，可与新副本短暂共存。
- 不兼容迁移（删列/改语义）必须拆成 expand/contract 多阶段发布或在发布说明中安排停机；不要依赖 readiness 阻止旧代码读取新 schema。
- 升级前先备份；回滚需使用兼容旧版本的 schema（向后兼容迁移）。
- HA 下 `PUT /api/admin/app-config`（含 `/raw`）与 `PUT /api/admin/backup/auto` 返回 409，避免把共享配置只写到单个副本的本地 `config.json`；共享配置走 Helm/部署配置，备份走共享远端目标。

## 6. 演练

`deploy/docker/ha-drill.sh`：

```bash
# 启两副本 + PG（需要本机 docker 与 curl）
bash deploy/docker/ha-drill.sh up
# 等两副本 /api/health/ready 均 200 后强杀 A，观察 B 保持 ready 并接管后台任务
bash deploy/docker/ha-drill.sh kill-a
# 查看状态 / 日志
bash deploy/docker/ha-drill.sh check
bash deploy/docker/ha-drill.sh down
```

脚本仅验证控制面与单例租约接管；workspace 使用共享 backend 时再验证文件可见性。

## 7. 已知限制

见 [consistency-contract.md](./consistency-contract.md) §2（不承诺严格 FIFO、coalesced expert 跨副本可能拆分、每副本全量专家、配额槽位崩溃释放时延、飞书去重本地缓存、本地 sessions JSONL、bridge 失租短时并存等）。

## 8. HA 本地状态盘点

| 本地路径 / 状态 | HA 行为 | 归属 / 说明 |
|---|---|---|
| `config.json`（管理台 app-config） | HA 下 `PUT /api/admin/app-config` 返回 409 | 共享配置由 Helm/部署配置管理，不写单副本本地文件 |
| `backups/` 与自动备份设置 | HA 下 `PUT /api/admin/backup/auto` 返回 409 | 备份使用共享远端目标 + 外部调度；数据库 PITR/备份由部署方负责 |
| `feishu-dedup.sqlite` | 节点本地快速缓存；readiness 告警提示 | `octop-gateway` 飞书 adapter 的本地预过滤；跨副本重复由控制面 `channel_inbound_dedup` 统一兜底 |
| 其他 IM 渠道进程内去重 | 由控制面 `channel_inbound_dedup` 跨副本兜底 | 要求平台消息 ID 可从 `InboundMessage.metadata` 提取；无稳定 ID 的消息跳过并计数 |
| `connector-cli/` 登录态 | 控制面 `connector_cli_state` 加密保存，本机目录仅作缓存 | 飞书 / 企微 / 钉钉 / Agently 每实例快照按 revision 跨副本恢复与回写；登出写空快照，删除实例清理；Agently 使用实例隔离 `HOME`（升级时尽力迁移旧本机状态） |
| `sessions/*.jsonl` 兜底 | HA 下禁用本地目录兜底 | 历史以共享 PostgreSQL checkpoint/投影或可迁移 workspace 为准 |
| `plugins/`、`skill-packages/`、`knowledge/`、头像目录 | PG 模式下 DB/Blob 为源，本地目录为缓存/镜像 | 技能包在非宿主 workspace 会复制到 `skills/<slug>/...` |
| `security/tool_guard/` 本地缓存 | 每次配置收敛从 DB 重写 | 规则文本以 `settings` 为源 |
| 专家 workspace | 必须使用可迁移 backend；`OCTOP_HA_STRICT_WORKSPACE=1` 强制拒绝本地 | `local_shell`/`filesystem`/`docker` 默认仅告警 |
| 日志、browser profile、终端/远程浏览器会话 | 节点本地 / 进程本地（降级） | 长连接不跨副本迁移，故障后重连；见能力矩阵 |
| `obsidian-cli` 连接器 | HA 下禁用 | 依赖本机 Obsidian 桌面应用与 vault；创建/凭证测试/调用返回 `HA_CAPABILITY_UNSUPPORTED` |

## 9. HA 本地能力矩阵

| 能力 | HA 行为 | 说明 / 错误 |
|---|---|---|
| 专家 workspace 使用可迁移 backend（PG / S3 / COS / OSS / OBS / TOS / OpenSandbox / CubeSandbox / persistent `e2b_compat`） | 支持 | 前提是存储与执行 backend 可用；readiness 探测 PG/对象存储 |
| 专家 workspace 使用 `local_shell` / `filesystem` / `docker` | 降级（warn），可强制禁用 | 默认启动/ready 告警；`OCTOP_HA_STRICT_WORKSPACE=1` 时启动/ready 503 `workspace_backend_not_migratable`，创建/更新/启动专家返回 `WORKSPACE_BACKEND_NOT_MIGRATABLE` |
| 非 turn workspace 写（dashboard 编辑、技能/头像、团队 manifest、checkpoint rewind、发布快照） | 支持（与 turn 串行） | 共用 `agent_turn:{agent_id}`；冲突返回 409 `AGENT_BUSY`；启动 seeding 冲突时跳过并记录日志 |
| Connector CLI：飞书 / 企微 / 钉钉 / Agently | 支持（登录态跨副本共享） | 状态存 `connector_cli_state`，本机 `connector-cli/` 仅缓存；进行中的设备码登录进程仍在发起副本 |
| `obsidian-cli` 连接器 | 禁用 | 需要本机 Obsidian 桌面应用与 vault；创建/测试/调用返回 `HA_CAPABILITY_UNSUPPORTED` |
| Browser / 远程浏览器 / 录制回放 | 降级（节点/进程本地） | browser profile、录制会话和浏览器连接不跨副本；故障后在新副本重连/重录 |
| Desktop shell / 终端 / 本机浏览器会话 | 降级（节点/进程本地） | 长连接与本地 shell 绑定副本；不要期望故障切换后保持会话 |
| 管理台 `config.json` / 本地自动备份配置 | 禁用共享写入 | HA 下 `PUT /api/admin/app-config`、`PUT /api/admin/backup/auto` 返回 409；共享配置走 Helm/部署配置，备份走共享远端目标 |
| 存量单机 SQLite / 本地 workspace | 不自动迁移 | HA 从新 PostgreSQL + 新可迁移 workspace 部署；存量 workspace 需手工复制或重建，见 §2 |
