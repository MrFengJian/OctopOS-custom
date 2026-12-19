# 企业高可用部署（多副本共享 PostgreSQL）

> 决策依据：[ADR 004](./adr/004-high-availability.md)；实施与验收：[企业级交付实施计划](./enterprise-readiness-plan.md)；一致性契约：[consistency-contract.md](./consistency-contract.md)。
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

- **PostgreSQL 控制面**：`OCTOP_HA=1` 时拒绝 SQLite（`open_database` 与启动/绑定路径均校验，明确报错）。`pyproject`/镜像需带 `psycopg`。默认与验证版本为 PostgreSQL 16（Helm 自带 `pgvector/pgvector:pg16`）；数据库需支持 `LISTEN/NOTIFY`、session/transaction advisory lock 与 `GENERATED ... AS IDENTITY`。**PgBouncer/RDS Proxy** 只能使用 session pooling，或按 §10 配置 `OCTOP_DATABASE_POOLING_MODE=transaction` + 直连 `OCTOP_DATABASE_DIRECT_URL`；缺少直连 URL 时启动/readiness 直接失败。
- **生产 HA 数据库**：生产环境必须使用外部高可用 PostgreSQL（托管 PG 或自建流复制/PITR）；Helm 自带的单副本 `pgvector` StatefulSet 仅用于试用。`values.production.yaml` 设置 `production: true` 与 `postgresql.enabled: false`，chart 会拒绝生产 profile 继续使用自带数据库；同时 `production: true` 强制要求 `config.strictWorkspace=true`（拒绝节点本地 workspace）与 `backup.remoteEnabled=true`（共享远端备份目标），缺任一项 helm template 直接失败。
- **滚动升级与版本**：不支持 N/N-1 任意破坏性共存；滚动升级期间允许旧副本在共享库已升级到新 schema 时继续服务，前提是该迁移只做 expand（加表/加列/回填，保持旧代码可读写）。删除列/改语义/重命名必须作为独立 contract 阶段并显式标记（见 §5、§11.6），或安排停机发布。
- **可迁移 workspace backend**：专家工作区不得依赖本机盘或 Pod `emptyDir`；使用 PostgreSQL、S3/COS/OSS/OBS/TOS、OpenSandbox/CubeSandbox 或持久化 e2b_compat 等可迁移存储。`local_shell`、`filesystem`、`docker` 等节点本地 workspace 在 HA 下不可迁移。
  - 首个 HA 版本默认 `warn`：启动/readiness 成功但输出明确告警（`/api/health/ready` 响应附 `warnings`）；
  - 完成 workspace 迁移后设置 `OCTOP_HA_STRICT_WORKSPACE=1`：启动直接失败，`/ready` 返回 503 `workspace_backend_not_migratable`；
  - 创建、更新、启动专家时也按同一模式校验 backend。
- **启动 / readiness 配置校验**：HA 启动和 `/ready` 会校验 PostgreSQL、`OCTOP_TRUSTED_PROXIES` 格式与 workspace 存储 backend；`/ready` 缓存探测远程 workspace 存储（2s 超时 / 30s 缓存，覆盖 PostgreSQL 与对象存储），不可达返回 503 `workspace_backend_unreachable`。副本 `version` / `default_timezone` 不一致通过 `instance_presence` 元数据告警。
- **入口**：按 cookie 固定同一浏览器到同一副本；WS 长连接超时足够大；健康检查使用 `/api/health/ready`（HAProxy 用 `option httpchk GET /api/health/ready` + `http-check expect status 200`，不要只做 TCP check）。移动端原生 HTTP/WebSocket 需实测是否携带入口下发的粘滞 cookie；Octop 客户端不注入实例标记。
- **可信代理**：Helm 通过 `config.trustedProxies`（默认常用集群私网 CIDR + loopback）注入 `OCTOP_TRUSTED_PROXIES`；生产环境应收窄到实际 Ingress/代理网段。仅信任 loopback 会给出配置告警，非法 IP/CIDR 在 HA 启动/ready 直接报错。
- **时钟**：主机与 PostgreSQL 需要 NTP 同步；租约/抢占/续约在 SQL 内使用 DB 时钟，但业务时间戳（cron/展示）仍依赖节点时钟。
- **初始化与 TLS**：`OCTOP_HA=1` 禁用内置 ACME 与 setup wizard 写入。使用 Ingress/负载均衡终止 TLS；首次管理员通过 `octop init`（容器 entrypoint 读 `OCTOP_DEFAULT_PASSWORD`）完成，扩副本前先完成引导。
- **PostgreSQL HA/备份**：Octop 不负责数据库故障转移；同步复制 RPO=0，异步复制为秒级；生产推荐基于 WAL 归档/PITR（RPO 由归档间隔决定）配合定期 `pg_dump`/`pg_restore` 演练。主备切换、提升与 split-brain fencing（避免旧主继续写入）由 DBA/托管服务负责；应用侧连接池恢复、LISTEN 重订阅、advisory lock 释放与游标重同步见 §10。Octop 自己在 HA 下只允许共享远端目标的备份与外部调度，恢复必须停掉全部副本后离线执行（见 §11）。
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
- **HITL 等待态回收**：`hitl_pending` 带 `owner_instance_id` / `lease_until`；HA 每 15s 扫描 owner 失联或租约过期的卡片，标记 `interrupted` / `expired`、关闭对应 `cron_runs.waiting_approval` 并向用户推送 `hitl_pending_expired`；非 owner 副本处理审批返回冲突/过期提示。卡片写入按数据库时钟计算租期，状态/答案更新使用针对可变字段的 CAS 条件写（不整行 upsert），并发审批或回收只有一个写者生效，失败副本重新读取权威状态；已批准的卡片不会被后续不同的审批结果覆盖（resume 流失败仍可清理为 `expired`）。
- **技能包远端兼容**：非宿主 workspace 启动/变更技能包时将选中包复制到 `skills/<slug>/...`；宿主 backend 仍用 `skills_dir` 挂载。
- **维护/排空模式**：`POST /api/admin/maintenance` 或 `{OCTOP_HOME}/.maintenance` 标记文件（Helm preStop 写入）让本副本 `/api/health/ready` 返回 503 `draining` 并拒绝新聊天 turn/审批恢复，便于滚动升级与维护前摘流量。
- **Token 配额原子预扣**：用户 lifetime `token_quota` 在模型调用前通过 `usage_reservations` 原子预留（PG 按用户 advisory lock；`used` 读 `usage_user_totals` 累计表），活跃 turn/异步辅助调用每 30s 续期；流结束产生 usage 时把预留交给 `record_turn_usage` 与 `usage_log` 写入同事务结算；无 usage、失败或取消直接释放；崩溃/失联预留 600s 过期，另有每 60s 后台清理。实际 usage 可高于预留并按实际入账（硬预扣、软实际）。
- **MiniApp 每日预算原子预扣**：AI 任务执行前通过 `app_budget_reservations` 按 app 每日桶（UTC 日）预留 `TaskType.max_tokens`（PG 按 app advisory lock；`used` 读 `usage_app_daily_totals`），活跃任务每 30s 续期，完成后随 `usage_log` 同事务结算，失败/超时释放；跨副本并发在预扣额度内不超卖，600s 过期且每 60s 清理。
- **辅助 LLM 计量**：`text_assist`、`git_commit_message`、知识库远程 OCR/图谱、团队决策、专家清单生成、Codex memory review 等统一走辅助计量上下文（`infra/users/llm_metering.py`）写入 `usage_log` 并按用户配额预扣；团队决策同时累加 `team_runtime.budget_used`。
- **分片上传会话**：扩展上传会话与分片落 `light_app_upload_sessions` / `light_app_upload_chunks`，PG 按 `upload_id` advisory lock 串行追加，任一副本可续传或完成；完成/丢弃即删，过期会话按 TTL 清理。
- **跨副本指标聚合**：每个 PostgreSQL 副本每 10s 将 `METRICS` 计数器增量累加到 `metric_counters`、将 gauge 快照写入 `instance_metrics`（60s TTL）；`/api/admin/metrics` 返回计数器总量与 live 副本 gauge 最大值，`/api/admin/metrics/instances` 返回各副本明细（`instance_id` / `role` / `version` / `started_at` / `updated_at`）。
- **Prometheus 观测导出**：`GET /api/admin/metrics/prometheus`（admin JWT）输出本副本 Prometheus 文本指标，带 `instance_id` / `role` / `version` 标签；桥接现有 `METRICS`，覆盖 HTTP 请求/错误/延迟直方图、turn 成功/失败/耗时直方图、LLM 调用/重试、channel/cron/app task/external delivery/thread turn 租约的续约失败/丢失/接管计数、配置 reconcile 运行次数/失败/耗时、workspace backend 探测失败、inbound dedup、配额拒绝/槽位丢失/预留回收/quota DB fail-closed、备份/恢复结果，以及 DB 派生 gauge（live 副本、job claims、频道/cron 数量与租约、cron runs active、MiniApp 任务队列/运行中/调度 backlog、外部事件投递、schema 当前/期望版本、DB 连接池使用/等待与裸连接数）。外部 Prometheus 分别抓取各副本后聚合；抓取配置、告警规则、Grafana 看板与 runbook 见 `deploy/monitoring/`。
- **结构化日志**：请求中间件生成/透传 `X-Octop-Trace-Id`，日志行附带 `trace / instance / agent / thread` 上下文（`infra/log_context.py`）；Bearer token、query/header 中的 token/password/api_key 与常见密钥前缀在写入日志前脱敏。Agent turn 在 `AgentManager.stream/call/resume_hitl` 绑定 agent/thread 上下文并记录 turn 成功/失败/耗时。
- **健康探针**：`/api/health/live` 恒 200（不查 DB）；`/api/health/ready` 检查维护/排空状态（`draining` 返回 503）、`_started`、`database_bound`、DB ping、core/fork schema 均不低于本二进制期望版本（`current >= expected`，允许滚动升级期间共享库领先旧副本）。Helm 的 startup/readiness 用 `/api/health/ready`，liveness 用 `/api/health/live`。
- **可信代理**：`launch.py` 关闭 uvicorn `proxy_headers`，由 `client_ip.py` 单一路径按 `OCTOP_TRUSTED_PROXIES`（逗号分隔 CIDR，默认 loopback）从右往左解析 XFF；`setup.py`、bridge WS 使用同一解析。
- **部署清单**：Helm 与 `docker-compose.cluster.yml` 已设 `OCTOP_HA=1` 与探针；compose 自带本地 volume 仅用于控制面演练降级，真实 HA 需共享/可迁移 workspace backend。

## 5. 滚动升级

- 新副本启动在 advisory lock 下运行迁移（只跑一次），迁移完成前 `current < expected` 时 `/ready` 返回 503，不接流量；完成后 LB 放量。
- readiness 语义为 `current >= expected`：迁移只做 expand（加表/加列/回填，旧代码忽略新列）时，旧副本在共享库已升级后仍保持 ready，可与新副本短暂共存并持续收发流量。
- **统一口径（expand/contract）**：滚动升级禁止破坏性 DDL。删除列/表、重命名、`ALTER COLUMN ... TYPE`、改变语义或 `TRUNCATE` 只能拆成 expand → 双写/回填 → contract 多阶段发布，或在发布说明中安排停机窗口。确需破坏性 DDL 的迁移文件必须显式写 `-- migration-compat: contract` 或 `-- migration-compat: stop-the-world`，否则 `tests/unit/db/test_migration_compat.py` 在 CI 中拒绝（core v28+、octopos v49+ 起强制）。
- **迁移超时**：PostgreSQL 迁移使用独立 advisory lock（`OCTOP_MIGRATION_LOCK_TIMEOUT_MS`，默认 30s）并在每个迁移事务中设置 `SET LOCAL lock_timeout/statement_timeout`（`OCTOP_MIGRATION_LOCK_TIMEOUT_MS` / `OCTOP_MIGRATION_STATEMENT_TIMEOUT_MS`，默认 30s / 240s；0 表示不覆盖）。超时会明确报错而不是无限等待；大表回填/索引创建应拆批或安排在维护窗口并调高阈值。Helm `startupProbe` 为 5s × 60 = 300s，默认 240s 语句超时与之对齐；如迁移预计超过 5 分钟，应调整探针预算或拆成可重复的小迁移。
- **旧副本写入兼容**：schema 变更应考虑旧副本仍可能写入共享库。例如 usage rollup（migration 065）由 `usage_log` 的 INSERT 触发器维护，因此 N-1 旧副本写入 `usage_log` 时新副本读取的 `usage_user_totals` / `usage_app_daily_totals` 仍保持正确；`tests/integration/test_pg_rolling_upgrade.py` 用双连接模拟 v64 旧副本 + v65 新副本的读写兼容。
- 升级前先备份；回滚需使用兼容旧版本的 schema（向后兼容迁移），contract 阶段的回滚必须依赖备份/PITR。
- HA 下 `PUT /api/admin/app-config`（含 `/raw`）、`PUT /api/admin/backup/auto` 与 `PUT /api/admin/backup/remote` 返回 409，避免把共享配置只写到单个副本的本地 `config.json`；共享配置走 Helm/部署配置，备份走共享远端目标。备份远端配置通过 `OCTOP_BACKUP_REMOTE_ENABLED=1` + `OCTOP_BACKUP_REMOTE_BACKEND_ID=<storage_backends.id>`（Helm `backup.remoteEnabled` / `backup.remoteBackendId`）注入。

## 6. 演练

`deploy/docker/ha-drill.sh` 是断言型演练脚本（默认无参数执行 `drill`；需要本机 docker compose v2、curl、python3 与强密码 `OCTOP_DEFAULT_PASSWORD`）：

```bash
bash deploy/docker/ha-drill.sh drill   # 全量：up + ws + drain + kill-a + kill-b + backup
bash deploy/docker/ha-drill.sh up      # 启两副本 + PG
bash deploy/docker/ha-drill.sh ws      # A 触发用户级通知 -> 连在 B 上的 WS 收到帧
bash deploy/docker/ha-drill.sh drain   # A 进入维护模式 /ready 503，再恢复 200
bash deploy/docker/ha-drill.sh kill-a  # 硬杀 A：B ready 不中断、DB 时钟租约接管、A 重启
bash deploy/docker/ha-drill.sh backup  # HA 备份/在线恢复 409 守卫 + 离线 PG 备份/恢复
bash deploy/docker/ha-drill.sh check   # 查看状态
bash deploy/docker/ha-drill.sh down    # 停止并清理
```

断言内容：

- **ready 不中断**：杀掉目标副本期间持续探测存活副本 `/api/health/ready`，出现任何非 200 或存活副本重启即失败；同时验证数据库 `job_claims` 租约在 owner 进程被杀后 2s 过期、存活副本成功接管。
- **跨副本 WS 广播**：WS 连接建立在 `octop-b`，`POST /api/notifications/read-all` 发到 `octop-a`，验收 `notification.read_all` 帧经 `realtime_frames` + `LISTEN/NOTIFY` 送达。
- **备份/恢复**：HA 下无远端目标的 `POST /api/admin/backup/create` 与在线 `restore` 返回 409；`octop backup create -o /data/.octop/...` 生成 PG dump 归档，停止全部副本并清理 presence 后离线 `octop backup restore`，重启后双副本 ready 且管理员可重新登录。轮转/远端 workspace 与加密密钥恢复由 §11.3 的 escrow 流程与 PG 集成测试覆盖。
- **CI**：`.github/workflows/ha-drill.yml` 在每日定时任务运行，并作为 `release.yml` 的 `ha-drill` gate 在发布 PyPI 前执行；工作流从当前源码构建 lite 镜像并用 `OCTOP_IMAGE=octop:ha-drill` 覆盖 compose 镜像。

脚本验证控制面、租约、WS 与 PG 备份恢复；workspace 使用共享 backend 时再单独验证文件可见性。

## 7. 已知限制

见 [consistency-contract.md](./consistency-contract.md) §2（不承诺严格 FIFO、coalesced expert 跨副本可能拆分、每副本全量专家、配额槽位崩溃释放时延、飞书去重本地缓存、bridge 失租短时并存等）。HA 下本地 sessions JSONL 写入/回退已禁用。

## 8. HA 本地状态盘点

下表按 `PathLayout` 覆盖 `~/.octop` 与进程本地状态；每项都写明 HA 行为、归属与验证点。

| 本地路径 / 状态 | HA 行为 | 归属 / 测试 |
|---|---|---|
| `config.json`、`env` | HA 下 `PUT /api/admin/app-config`、`/raw` 与 `PUT/DELETE /api/envs` 返回 409；配置来自 Helm/部署 env（`OCTOP_*`） | 共享配置不落单副本文件；`tests/unit/api/test_ha_local_state_guards.py`、`tests/integration/test_envs_api.py`、WP1.4 |
| `backups/` 与自动备份设置 | 进程内自动调度禁用；配置写入、在线恢复、无远端目标的 create/import 返回 409；仅共享远端目标 + 外部调度 | `infra/backup/ha_policy.py`、`api/routers/backup.py`；WP1.4 测试与 `deploy/docker/ha-drill.sh backup` |
| `octop.db`（SQLite 控制面） | `OCTOP_HA=1` 启动/绑定拒绝 SQLite | 控制面必须为 PostgreSQL；`tests/unit/infra/test_ha_guard.py` |
| `octop-login.txt` / `credential.txt` | 仅首次引导文件；HA 禁用 setup wizard，用 `OCTOP_DEFAULT_PASSWORD` / `octop init` 初始化 | 不承载运行时状态；`test_ha_disables_setup_wizard_tls_and_auto_renewal` |
| `logs/` | 节点本地运行日志（逐 Pod 抓取、轮转）；结构化日志带 `instance_id`/trace | 日志不作为跨副本状态；保留期/轮转按节点独立 |
| `.maintenance` | 节点本地排空标记（Helm preStop、`octop admin drain`、管理台 `POST /api/admin/maintenance` 也设置进程内标记） | 只让本副本 `/ready` 返回 503 `draining` 并拒绝新 turn/WS，不跨副本传播；`tests/unit/api/test_maintenance.py` |
| `sessions/*.jsonl` 兜底 | HA 下关闭本地写入（harness 配置 `session_log_enabled=false`、`memory_jsonl_enabled=false`）并跳过本地读取兜底 | 历史/checkpoint 以共享 PostgreSQL 投影/checkpoint 或可迁移 workspace 为准；`tests/unit/agents/test_agent_manager.py::test_ha_disables_local_session_jsonl_*` |
| `feishu-dedup.sqlite` | 节点本地快速预过滤缓存；readiness 告警提示；跨副本幂等由控制面 `channel_inbound_dedup` 账本统一兜底 | `octop-gateway` 本地缓存 + Octop ingress 账本（migration 062）；`tests/unit/gateway/test_inbound_dedup.py`（含双副本同消息去重/接管） |
| `connector-cli/` 登录态 | 控制面 `connector_cli_state` 加密保存（`connector_fernet`），本机目录仅作缓存；调用前 materialize、登录/刷新/登出后 CAS 写回 | 飞书 / 企微 / 钉钉 / Agently 共用；`tests/unit/connectors/test_cli_state_sharing.py`（含 PostgreSQL） |
| `users/`（旧版用户目录） | 不再写入运行时状态；仅删除用户时清理遗留目录 | `infra/users/manager.py`；无跨副本状态 |
| `agents/` 与专家 workspace | 必须使用可迁移 backend；`local_shell`/`filesystem`/`docker` 默认 `warn`，`OCTOP_HA_STRICT_WORKSPACE=1` 拒绝启动与使用 | 本地目录不得当作共享 workspace；远端 workspace 用 `GET/POST /api/agents/{agent_id}/workspace/archive` 或后端快照；WP1.1/WP1.5 测试 |
| `expert_market/` | 节点本地 SkillHub 模板缓存；可重新从市场刷新 | 非权威数据；各副本可独立缓存 |
| `published_experts/`、`skill-packages/`、`plugins/`、`knowledge/`、`avatars/` | PG 模式下以控制面 DB/Blob 为源，本地目录仅为缓存/迁移镜像（`adopt_local_*` 仅首次导入） | `skill_packages` / `knowledge_bases` / `control_blobs` / `profile_avatars` 为权威；本地目录损坏可从 DB 重建 |
| `security/tool_guard/` 本地缓存 | 每次配置收敛从 DB `settings` 重写规则文件 | 规则文本以 DB 为源；各副本通过 WP1.0 reconcile 收敛 |
| `ssl/` | HA 禁用内置 ACME/TLS 管理（409 `TLS_NOT_ELIGIBLE`）；TLS 由外部 Ingress/LB 终止 | 本机证书/ACME 文件不参与 HA 运行；`tests/unit/infra/test_ha_guard.py` |
| `browser` profile、桌面/终端会话、录屏/缓存 | 节点/进程本地（降级）；故障后在新副本重连/重录 | 见 §9 能力矩阵；不要在 HA 依赖本机会话延续 |
| 专家 workspace（远端 backend 内容） | 不在节点本地状态表内：PG/S3/COS/OpenSandbox 等由 backend 持久化，备份/恢复按 backend 快照或 workspace archive 单独处理 | 见 §11.1；`system_archive` 只打包本机 `workspace_dir` 目录 |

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
| 管理台 `config.json` / 本地自动备份配置 | 禁用共享写入 | HA 下 `PUT /api/admin/app-config`、`PUT /api/admin/backup/*` 配置写入返回 409；进程内自动备份不调度；共享配置走 Helm/部署配置，备份走共享远端目标与外部调度 |
| 在线备份 / 在线恢复 | 仅远端备份；禁止在线恢复 | HA 下有共享远端目标时可创建/上传/下载/列出并 fail-closed 镜像；`POST /backup/files/{name}/restore` 返回 409；离线 `octop backup restore` 要求所有副本停止且 `instance_presence` 过期（60s TTL） |
| 存量单机 SQLite / 本地 workspace | 不自动迁移 | HA 从新 PostgreSQL + 新可迁移 workspace 部署；存量 workspace 需手工复制或重建，见 §2 |


## 10. PostgreSQL 运行契约、连接预算与故障转移

### 10.1 连接池与超时

每副本控制面连接池由 `PostgresPool` 管理，默认 `min_size=1` / `max_size=8`，并通过 libpq `connect_timeout` 限制建连时间。可通过环境变量或 `config.json`（`database.*`）调整，Helm 在 `database.pool` / `database.*Timeout*` 暴露同名参数：

| 环境变量 | Helm values | 默认 | 说明 |
|---|---|---|---|
| `OCTOP_DATABASE_POOL_MIN_SIZE` | `database.pool.minSize` | `1` | 每副本最小连接数 |
| `OCTOP_DATABASE_POOL_MAX_SIZE` | `database.pool.maxSize` | `8` | 每副本最大连接数（必须 >= min） |
| `OCTOP_DATABASE_CONNECT_TIMEOUT` | `database.connectTimeoutSeconds` | `5` | 建连超时秒数（1–300） |
| `OCTOP_DATABASE_STATEMENT_TIMEOUT_MS` | `database.statementTimeoutMs` | `0` | `statement_timeout`；0 表示不覆盖服务端默认值 |
| `OCTOP_DATABASE_LOCK_TIMEOUT_MS` | `database.lockTimeoutMs` | `0` | `lock_timeout`；0 表示不覆盖 |
| `OCTOP_DATABASE_IDLE_IN_TRANSACTION_TIMEOUT_MS` | `database.idleInTransactionTimeoutMs` | `0` | `idle_in_transaction_session_timeout`；0 表示不覆盖 |

- `statement_timeout` / `lock_timeout` / `idle_in_transaction_session_timeout` 通过连接池 `configure` 在 session pooling/直连下设置到每个池连接；在 transaction pooling 下改为每次事务 `SET LOCAL`，避免会话状态泄漏到其他客户端。
- 事务池（transaction pooling）会禁用 libpq 自动 prepared statements（`prepare_threshold=None`），避免 PgBouncer/RDS Proxy 下的预处理语句状态错乱。
- 控制面相关裸连接（会话 advisory lock、迁移锁、LISTEN、内容表/知识库辅助连接）统一走 `infra/db/pg_runtime.py` 的 `connect_postgres`，继承 `connect_timeout` 与直连 DSN；外部 memory DSN 的清洁/统计连接走 `connect_postgres_dsn`（固定 5s connect_timeout）。这些裸连接不参与 `statement_timeout`（锁等待由自身超时/锁释放控制）。知识库向量/图谱查询优先复用控制面连接池，schema 初始化按连接池/配置对象缓存一次，避免热路径重复 DDL；知识/技能包内容 `PostgresBackend` 仍由 `octop-harness` 按操作创建连接（不维护长连接池），其 `sslmode` 与 `connection_timeout` 来自 `database` 配置。
- 连接池统计继续通过 `/api/admin/metrics/prometheus` 导出 `octop_db_pool_size` / `octop_db_pool_available` / `octop_db_pool_waiting`；`PostgresPool.stats()` 额外返回 `pool_max_size` 便于核对预算。

### 10.2 连接预算

保守公式（所有副本共享同一 PostgreSQL）：

```text
单副本峰值 = pool_max_size
           + 1  (realtime LISTEN 专用连接，仅启用 PG WS 中继的副本)
           + C_session (会话级 advisory lock 并发，默认按 4 计；app_ops_lock 每个进行中的长操作 1 条)
           + C_raw (内容/记忆/知识库等瞬时裸连接并发，默认按 2 计)
           + 1  (启动迁移 advisory lock；迁移期间还存在 pool 内连接)

集群峰值 = replicas * 单副本峰值
建议 max_connections >= 集群峰值 + 管理/监控预留（默认 20）
```

`infra/db/pg_runtime.py` 的 `estimate_connection_budget()` 实现该公式（默认 `C_session=4`、`C_raw=2`、`admin_reserve=20`），单元测试见 `tests/unit/db/test_postgres_pool_unit.py`。示例：3 副本、`pool_max_size=8` 时单副本按 `8+1+4+2+1=16` 计，集群 48，加预留 20 建议 `max_connections >= 68`；托管 PostgreSQL 默认常见为 100，副本数或 `pool_max_size` 调大时必须重新计算并同步调整数据库 `max_connections`。Helm 默认 2 副本、pool max 8 时建议至少 52。若同时启用多个高并发 Postgres workspace/内容操作，请按实际并发原始连接上调 `C_raw` 后重新核算。

### 10.3 PgBouncer / RDS Proxy

- **session pooling**：兼容。LISTEN、session 级 `pg_advisory_lock`、prepared statements 与 session 设置均保持在同一服务端连接上；按 §10.1 配置 `pooling_mode=session`（默认）。
- **transaction pooling**：与 session 级 `pg_advisory_lock`、`LISTEN/NOTIFY`、跨事务 session 设置和 prepared statements 不兼容。必须配置直连 DSN：

```text
OCTOP_DATABASE_URL=postgresql://app:pw@pgbouncer:6432/octop
OCTOP_DATABASE_POOLING_MODE=transaction
OCTOP_DATABASE_DIRECT_URL=postgresql://app:pw@postgres:5432/octop
```

Helm 用 `database.poolingMode=transaction` 与 `database.directUrlSecret=<Secret 名>`（key 默认 `url`，不把口令写进 values）。启动检查与 `/api/health/ready` 会：
- 拒绝 `pooling_mode=transaction` 但缺少 `direct_url`（`open_database` 启动即失败，HA readiness 返回明确错误）；
- 拒绝 `direct_url` 与池化 DSN 完全相同（要求绕过 PgBouncer/RDS Proxy 直连 PostgreSQL）；
- 对已启用 transaction pooling 的副本给出 readiness 警告，提示确认直连 DSN 不经过事务池。

直连 DSN 用于：迁移 advisory lock、启动迁移、`app_ops_lock` 会话锁、realtime LISTEN、内容表 legacy adoption，以及知识库/技能包 PostgreSQL 内容 backend（避免经事务池执行 DDL/多次语句）。普通控制面事务仍走池化 DSN；transaction pooling 下控制面连接池禁用服务端 prepared statements，并把超时改为 `SET LOCAL`。若 workspace 使用 PostgreSQL backend（`octop-harness`），该 backend 每次操作新建连接且不走控制面池；在 transaction pooling 环境中建议为它使用 session pooling 或直连后端。

### 10.4 TLS / CA

- `OCTOP_DATABASE_SSLMODE`（或 `database.sslmode`）统一控制控制面连接池、裸连接、知识库/技能包 Postgres 内容 backend 的 `sslmode`；URL 查询参数中的 `sslmode` 在未显式设置时保留，显式设置时覆盖 URL query 且不丢失其他 query 参数（如 `application_name`）。`db/file_store.py` 不再硬编码 `prefer`。
- `OCTOP_DATABASE_SSLROOTCERT`（或 `database.sslrootcert`）追加到控制面 DSN（libpq `sslrootcert`），供 `verify-ca`/`verify-full` 使用；容器内必须可读该路径，并同时用于 `pg_dump`/`pg_restore`。若 Postgres workspace/内容 backend 也需要自定义 CA，请把 CA 安装到系统信任路径或在部署中设置 libpq 的 `PGSSLROOTCERT` 环境变量（`octop-harness` 的 PostgresConfig 不转发 `sslrootcert` 字段）。
- HA 下 `sslmode=disable` 会产生 readiness 警告；生产共享网络建议 `require`/`verify-ca`/`verify-full`。

### 10.5 主备故障切换语义

Octop 不执行 PostgreSQL 提升或 fencing；DBA 必须保证只有一个可写主库（split-brain 时旧主继续接受写入会破坏租约/行锁语义）。应用侧在切换后：

1. **连接池恢复**：失联连接被 `psycopg_pool` 丢弃并重建；readiness 的 DB ping 可能在首个探测周期返回 503，随后恢复 200。`PostgresPool` 的 `connect_timeout` 限制建连不可达时间，超时配置防止悬挂语句拖住恢复。
2. **LISTEN 重订阅**：`RealtimeRelay` 的 LISTEN 守护线程断线后按 `LISTEN_RETRY_SECONDS`（默认 5s，可调）重连并重新执行 `LISTEN octop_realtime_frames`；即使 LISTEN 尚未恢复，3s 轮询仍会兜底投递。
3. **session advisory lock**：持有锁的服务端连接断开后 PostgreSQL 自动释放锁；其他副本的 `app_ops_lock` / 迁移锁在锁释放后重新获取。迁移锁仍保证同一时刻只跑一份迁移。
4. **DB 时钟租约**：`job_claims` / `cron_jobs` / channels 等全部使用数据库 `clock_timestamp()` 判定过期，主备时钟以新主库为准；失联副本的租约到期后由存活副本接管（≤90s）。
5. **realtime 游标回退**：`realtime_frames.id` 使用 identity 序列；异步复制切换后序列可能回退，副本已读游标高于新序列。中继检测 `sequence_value < 已见序列水位` 时将游标重置为 0，并用最近 4096 条已投递帧的 `(id, created_at, origin, target, frame hash)` 去重后重放重叠窗口，避免跳过新帧，也不会把旧帧重复推给本地 hub。该机制是 at-least-once + 去重窗口；若异步复制本身丢失已提交行/帧，则 RPO 内数据不可恢复（与数据库复制策略一致）。同步复制 RPO=0 由数据库部署实现。
6. **广播吞吐**：`RealtimeRelay.publish` 将同一事件循环 tick 内并发产生的用户帧合并为一个事务调用 `RealtimeFrameRepo.publish_many`，在保持全局 advisory lock（保证 id 提交顺序与轮询游标安全）的同时摊薄锁与提交开销；单帧路径仍等待写入完成后返回。`tests/integration/test_pg_runtime_contract.py` 覆盖并发发布与批量分配。

### 10.6 故障转移演练

最小演练（真实 PostgreSQL 主备/提升由托管服务或 DBA 操作；可在测试环境用流复制双实例）：

1. 启动两副本 Octop + PostgreSQL 主库（`bash deploy/docker/ha-drill.sh up`）；确认两副本 `/api/health/ready` 200。
2. 打开 Dashboard/WS，制造跨副本用户通知并验证可达；记录 `GET /api/admin/metrics/instances`。
3. 由 DBA 停止主库/提升备库并切换连接地址（或执行托管服务 failover）；观察两副本 readiness 在连接恢复后回到 200，`instance_presence`、job 租约在租期到期后由存活副本接管，LISTEN 重连后跨副本通知恢复。
4. 强杀持有通道/任务/会话锁的副本，确认租约接管与会话锁释放；重跑 `realtime_frames` 游标回退/重放在测试中由 `tests/integration/test_pg_realtime_relay.py::test_relay_resyncs_cursor_after_pg_sequence_rewind` 与 `test_listen_connection_resubscribes_after_failover_drop` 覆盖。
5. 恢复原拓扑前确认旧主不能继续写入（fencing），避免 split-brain。

自动化本地覆盖（设置 `OCTOP_TEST_DATABASE_URL` 指向一次性测试库，测试按 schema 隔离）：

```bash
OCTOP_TEST_DATABASE_URL='postgresql://postgres:postgres@127.0.0.1:15432/octop_test' \
  uv run pytest tests/integration/test_pg_runtime_contract.py \
  tests/integration/test_pg_realtime_relay.py tests/integration/test_ha_failover.py -q
```

测试覆盖：连接池尺寸/超时与建连恢复、transaction pooling 的 `SET LOCAL` 超时、session advisory lock 在连接被杀后释放与重取、DB 时钟租约接管、LISTEN 断线重订阅、`realtime_frames` 序列回退重同步、并发发布与批量写入。另有容器化 PostgreSQL 流复制主备演练（需要本机 Docker + `pgvector/pgvector:pg16`，默认跳过）：

```bash
OCTOP_TEST_DOCKER_PG=1 uv run pytest tests/integration/test_pg_failover_container.py -q
```

该测试实际启动 primary/standby 容器，验证流复制、standby 只读拒绝、promote 后已有连接可写、DB 时钟租约接管、旧主连接死亡后的 session advisory lock 释放、迁移锁重取与 `realtime_frames` 再发布。`tests/integration/test_ha_failover.py` 的双副本租约测试与 `deploy/docker/ha-drill.sh` 的进程级故障演练继续保留；完整主备复制 RPO/split-brain 验证属于 DBA/托管数据库侧演练。


## 11. 备份、恢复、密钥与升级演练（WP1.4）

### 11.1 备份范围、RPO/RTO 边界

| 数据面 | 备份/恢复方式 | 一致性 / RPO / RTO |
|---|---|---|
| 控制面 + memory/checkpoint + KB/向量 + 内容表（PG 中所有 Octop 表） | 生产推荐 PostgreSQL WAL 归档/PITR（RPO = 归档间隔，通常秒~分钟；RTO 由托管服务或恢复流程决定）；`pg_dump --format=custom`（`octop backup create` / 管理台远端备份）作为逻辑兜底（RPO = 最近一次备份，RTO = 恢复时长 + 迁移） | 逻辑备份是一个快照；PITR 需 DBA 保证恢复到一致时间点；Octop 不负责主备/fencing |
| 专家 workspace（可迁移 backend：PG/S3/COS/OpenSandbox 等） | **不在** `system_archive` 的 PG dump 内；`system_archive` 只打包本机 `workspace_dir` 目录。可迁移 workspace 使用各自存储的快照/版本控制/PITR：PG workspace 与内容表随 PG 备份；对象存储启用 bucket versioning/跨区复制/快照；沙箱/远端 workspace 通过每专家 workspace zip 归档（`GET /api/agents/{agent_id}/workspace/archive` 导出、`POST` 同路径 `mode=replace|merge` 导入；需专家可运行并由 `agent_turn` 写租约串行）或存储后端原生快照 | 与控制面备份**不是同一事务点**；恢复时先恢复控制面，再按 backend 快照/zip 恢复 workspace，并接受两者时间差内的不一致（RPO 取较旧者） |
| `config.json` / `env` | 远端/离线归档中可选包含；Helm 部署以 values/ConfigMap/Secret 为准，HA 不接受本地配置写入 | 恢复后按部署配置核对，进程重启生效 |
| `secrets` 表（JWT 签名键、各 `*_fernet` 用途键、OAuth/签名/云凭据密钥） | **刻意不进入业务 dump**；同实例恢复保留当前库中的 `secrets` 行；跨实例/灾备使用 `octop backup secrets export` 加密 escrow（PBKDF2-HMAC-SHA256 200k + Fernet，0600），由 KMS/Secret 管理器托管，恢复后 `import` 并 `verify` | 密钥丢失则加密凭据不可解密；escrow 必须与备份分开存放并限制访问 |

本地/远端 workspace 快照边界：system archive 的 `manifest.json` 记录 `includes_workspaces` 但不会遍历远端 workspace 协议；HA 生产请约定“PG PITR/逻辑备份 + workspace backend 快照”两套策略，并用下方恢复演练验证加密凭据可解密。

### 11.2 HA 备份目标与调度语义

- **进程内自动备份调度在 HA 下禁用**（`apply_auto_backup_schedule` 直接不注册系统任务）；`PUT /api/admin/backup/auto` 与 `PUT /api/admin/backup/remote` 返回 409，因为 `config.json` 是 Pod 本地文件。
- **远端目标为必需项**：HA 下 `POST /api/admin/backup/auto/run`、`POST /api/admin/backup/create`、`POST /api/admin/backup/import` 在未配置共享远端目标时返回 409 `HA_CAPABILITY_UNSUPPORTED`。配置通过部署 env：
  - `backup.remoteEnabled` → `OCTOP_BACKUP_REMOTE_ENABLED=1`
  - `backup.remoteBackendId` → `OCTOP_BACKUP_REMOTE_BACKEND_ID=<storage_backends.id>`（S3/COS/WebDAV 目标行；可用管理台存储后端接口创建，凭据由 `storage_fernet` 加密）。
- 外部调度器（Kubernetes CronJob 等）使用管理员 token 调 `POST /api/admin/backup/auto/run` 或 `/backup/create`；归档写入本地 cache 后必须 `remote_ok` 才成功，远端 prune 只删除 `octop-auto-backup-*` 且仅在新镜像校验成功后执行；手动归档不自动清理。HA 下 `POST /backup/import` 同样要求远端目标并 fail-closed 镜像。
- **在线恢复在 HA 禁用**：`POST /api/admin/backup/files/{filename}/restore` 返回 409，避免一个副本在其它副本仍读写共享 PG 时替换 schema。
- **CLI 边界**：`octop backup auto run` 在 HA 下拒绝（CLI 不做远端镜像）；`octop backup create` 必须显式 `-o/--output` 指向持久路径（临时 `.tar.gz` 才允许受控删除）；`octop backup restore` 在 `OCTOP_HA=1` 下检查 `instance_presence`，仍有存活副本（60s TTL 内）时拒绝并列出实例 ID，需先缩容全部副本并等待 presence 过期（或确认停机后清理）。
- **维护/排空**：`POST /api/admin/maintenance`（或 Helm preStop 写入 `{OCTOP_HOME}/.maintenance`）使 `/api/health/ready` 返回 503 `draining` 并拒绝新聊天 turn/WS；`octop admin drain --status|--resume --reason ... --server-url ...` 可操作指定副本。排空不会阻止已运行 turn 完成或取消；恢复/升级需等其完成或强杀后依赖租约接管。

### 11.3 密钥托管与恢复（secrets escrow）

`secrets` 表保存：`jwt`（会话签名）、`connector_fernet`、`provider_fernet`、`storage_fernet`、`sso_fernet`、`bridge_fernet`、`voice_fernet`、`settings_secret_fernet`、`mfa_fernet`，以及 OAuth/发布签名等少量密钥。虽然业务 dump 排除了该表，但 `connectors.credential_blob`、`providers.api_key`、存储后端 `secret_key` 等仍以密文在业务表内——**没有对应 Fernet key 就无法解密**。

1. **导出 escrow**（建议在首次上线及每次密钥轮换后执行；与业务备份分开保存到 KMS/Secret 管理器）：

```bash
OCTOP_SECRETS_PASSPHRASE='...' \
  octop backup secrets export --home /data/.octop --output /secure/secrets.escrow.json
```

   文件为 JSON envelope（format/version/PBKDF2 iterations/salt/Fernet ciphertext，权限 0600；未设置 `OCTOP_SECRETS_PASSPHRASE` 时交互式隐藏输入并二次确认）。不要把 passphrase 与 escrow 文件放在一起。
2. **灾备恢复后导入**：

```bash
octop backup restore --home /data/.octop --yes /restore/backup.tar.gz
OCTOP_SECRETS_PASSPHRASE='...' \
  octop backup secrets import --home /data/.octop /secure/secrets.escrow.json
octop backup secrets verify --home /data/.octop
```

   `verify` 会用当前 `connector_fernet` 实际解密 `connectors.credential_blob` 与 `connector_cli_state.blob` 并报告 checked/failed；任何解密失败返回非零退出码。集成测试 `test_pg_backup_roundtrip` 验证“PG dump 不含 secrets → 新实例无法解密 → 导入 escrow 后可解密”。
3. **同实例恢复**：`restore_system_backup` 在恢复前后捕获并写回 live `secrets` 行（并在缺失时生成新 JWT），因此已登录会话/加密凭据仍可用；不会从归档恢复任何密钥。若需强制所有会话失效，可在恢复后执行 `octop admin rotate-jwt-secret` 并重新导出 escrow。

### 11.4 HA 恢复 Runbook（一次性/灾备）

1. **确认故障与备份点**：选择最近一致备份（或 PITR 时间点），记录业务/workspace 恢复点；通知用户停机。
2. **停止并阻止写入**：将所有 Octop 副本缩容到 0（或 `kubectl scale deploy/octop --replicas=0`），由 DBA 阻断应用写入/切到恢复库（旧主 fencing，避免 split-brain）。不要只停一个副本。
3. **等待 presence 过期**：至少等待 60s（`instance_presence` TTL）或确认无存活副本后用 SQL 清理 `instance_presence` 行；离线 CLI 仍会做存在性检查。
4. **离线恢复控制面**：在干净的一次性容器/主机（同一 `OCTOP_HOME` 与数据库 env）执行：
   ```bash
   octop backup restore --home /data/.octop --yes /restore/backup.tar.gz
   ```
   恢复会自动跑当前版本迁移；跨引擎备份会被拒绝，高于当前 schema 的归档会被拒绝。
5. **恢复密钥**：导入 escrow（§11.3），执行 `octop backup secrets verify`。
6. **恢复 workspace**：按 §11.1 恢复可迁移 workspace 快照/对象存储版本；本地 workspace 文件若在归档内已随 restore 写回。
7. **启动一个副本并验证**：`replicas=1` 启动，确认 `/api/health/ready` 200、管理员可登录、专家/会话/知识库加载、`GET /api/admin/backup/list` 指向远端目标；再扩到目标副本数。
8. **演练**：每次演练用 `bash deploy/docker/ha-drill.sh backup` + 集成测试验证；恢复演练不仅要查表行数，还要跑 `secrets verify` / 实际访问需要解密的凭据。

### 11.5 迁移兼容与 N-1 测试

- 静态检查：`tests/unit/db/test_migration_compat.py` 拒绝未标记的破坏性 DDL，并要求新迁移同时提供 `.sql` 与 `.pg.sql`；CI `quality` 作业显式执行。
- 动态 N-1：`tests/integration/test_pg_rolling_upgrade.py` 在 PostgreSQL 上模拟 v64 旧副本 + v65 新副本：新副本升级后旧副本读取/新建 thread 正常，旧流程写入 `usage_log` 经触发器仍反映到新副本 rollup。
- 升级前先做一次逻辑备份 + escrow 导出；破坏性变更按 expand/contract 分版本发布并单独演练回滚。


## 12. 可观测性基线（WP1.3 收尾）

### 12.1 指标与跨副本聚合

- **导出端点**：`GET /api/admin/metrics/prometheus`（admin JWT 或只读 `OCTOP_METRICS_TOKEN` Bearer；Helm `metrics.tokenSecret` 从 Secret 注入）导出本副本 Prometheus 文本；`GET /api/admin/metrics` / `/metrics/instances` 返回 DB 聚合总量与各 live 副本快照（`instance_presence`/`instance_metrics`，`metric_counters` 每 10s 增量 flush）。指标标签仅 `instance_id`/`role`/`version`（HTTP 指标另有 method/route/status，租约/队列指标不暴露高基数用户/线程/专家标签；未匹配路由统一记为 `unmatched`）。
- **核心指标族**：
  - HTTP：`octop_http_requests_total`、`octop_http_request_duration_seconds_{bucket,sum,count}`；
  - turn/LLM：`octop_turn_{success,failure}_total`、`octop_turn_duration_seconds`、`octop_llm_calls_total`、`octop_llm_retries_total`、`octop_stream_errors_total`；
  - 租约：`octop_lease_renewal_failures_total`、`octop_{channel,cron,app_task,external_delivery}_lease_{takeover,lost}_total`、`octop_thread_turn_lease_lost_total`、`octop_light_app_schedule_lease_lost_total`、`octop_inbound_dedup_{takeover,lease_lost,duplicate}_total`、`octop_quota_slot_lease_lost_total`；
  - 收敛/探测：`octop_runtime_reconcile_{runs,failures}_total`、`octop_runtime_reconcile_duration_ms_total`、`octop_runtime_reconcile_total`（变更次数）、`octop_workspace_probe_failures_total`；
  - 配额：`octop_token_quota_rejected_total`、`octop_app_budget_rejected_total`、`octop_light_app_llm_rejected_total`、`octop_light_app_{public,service}_rate_limited_total`、`octop_usage_reservations_expired_total`、`octop_app_budget_reservations_expired_total`、`octop_quota_db_fail_closed_total`、`octop_quota_db_fail_open_total`（当前策略为 fail-closed，fail-open 恒为 0）；
  - DB/readiness/备份：`octop_db_pool_{size,available,waiting}`、`octop_db_raw_connections`、`octop_schema_version{component}`、`octop_schema_expected_version{component}`、`octop_ready`、`octop_readiness_reason`、`octop_backup_{runs,errors}_total`、`octop_restore_{runs,errors}_total`；
  - 队列 gauge（DB 派生）：`octop_instances_live`、`octop_job_claims_live`、`octop_channels_{enabled,leased}`、`octop_cron_jobs_{enabled,leased}`、`octop_cron_runs_active`、`octop_light_app_tasks_{queued,running}`、`octop_light_app_schedules_enabled`、`octop_external_deliveries_active`。
- **告警与 Runbook**：`deploy/monitoring/alerts.yml` 覆盖副本不可达、HTTP 5xx、turn/cron 错误、队列积压、schedule lease 丢失、租约续约失败/接管/丢失、runtime reconcile 失败、workspace probe 失败、quota 拒绝与 quota DB fail-closed、MiniApp 限流拒绝、backup/restore 错误、schema mismatch、readiness；每条规则对应 `deploy/monitoring/README.md` 的 Runbook 锚点，并有 `tests/unit/test_observability_closeout.py` 校验指标名与 Runbook 锚点存在。`deploy/monitoring/grafana-dashboard.json` 提供租约、reconcile、quota DB、连接池/队列面板。
- **日志与 Trace**：`infra/log_context.py` 通过 ContextVar 传播 `trace_id`/`instance_id`/`agent_id`/`thread_id`，`_OctopLogFormatter` 输出上下文后缀并对 Bearer/query/header 凭据与常见 key 前缀脱敏；回归测试见 `tests/unit/test_log_context.py`。Langfuse 由 `GET/PUT /api/admin/observability` 配置，CLS/OTLP AgentObs 由 `GET/PUT /api/admin/observability/cls`（或 `OCTOP_AGENTOBS_*`/`CLS_*` 环境）配置，凭据只写不读、响应脱敏；详见 `docs/cli.md` 的 `octop cls` 与 `api/routers/observability.py`。
- **演练验证**：双副本抓取各自 `/api/admin/metrics/prometheus` 确认 `instance_id` 可区分；强杀持有通道/cron 的副本后观察 `octop_*_lease_takeover_total`/`octop_*_lease_lost_total`、`octop_cron_runs_active`/`octop_light_app_tasks_queued` 与 `OctopLeaseTakeovers`/`OctopNotReady` 告警；`deploy/docker/ha-drill.sh` 覆盖 ready 不中断与租约接管。Prometheus 抓取配置示例见 `deploy/monitoring/prometheus.yml`（Kubernetes Pod 发现逐副本抓取 + `OCTOP_METRICS_TOKEN` 只读凭证文件，不要使用 24h 过期的 admin JWT；非 Kubernetes 环境请逐副本列 static targets；生产用 ingress 认证 + NetworkPolicy 限制 `/api/admin/metrics/*` 仅监控网段访问）。
