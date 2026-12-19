# MiniApp 一致性契约（多副本）

> 适用形态：多副本共享 PostgreSQL 控制面（`OCTOP_HA=1`）；单机 SQLite 默认形态语义不变。
> 相关：[ADR 004](./adr/004-high-availability.md)、[企业 HA 部署](./enterprise-ha.md)

## 1. 可承诺

| 场景 | 承诺 | 机制 |
|---|---|---|
| 同一行并发更新/删除 | 仅一个成功，其余 `409 APP_CONFLICT`；不丢更新（客户端仍可显式传 `expectedVersion`） | 行版本 CAS + 事务内 `UPDATE ... WHERE version=?` |
| 追加幂等 | 同一 `client_request_id` / `source_key` 重试不产生第二行 | 唯一索引 + 事务内回查 + `ON CONFLICT DO NOTHING` |
| 收件箱事件 | 同一 `(app_id, event_id)` 幂等；至少一次投递；消费方按事件 id 幂等 | `ON CONFLICT (app_id,event_id)` + 同事务回读；delivery 租约 fencing |
| 收件箱游标 | 同 app 的 `list_after(since)`（`id > since`）不漏事件 | 同 app 写事务持有 `light_app:{app_id}` 事务级 advisory lock，id 分配/提交按锁顺序 |
| 行写入与触发器事件 | 行写入与 inbox 触发事件同事务提交/回滚 | 事务内 `on_write(conn)` 回调写事件 |
| 状态机 | 基于过期状态的非法转移不会落库（更新与导入/upsert 路径均拒绝） | 服务层已读版本透传给 repo 版本 CAS |
| 计数与限额 | 并发追加/更新/导入不超 `MAX_ROWS`/`MAX_CSV_BYTES`；`row_count`/`data_bytes` 与行数据一致；字节按 UTF-8 计算 | 校验与写入在同一事务；统计条件增量 UPDATE |
| 结构变更/整表替换 | 并发 `alter_schema`/`add_columns`/导入 PII/`replace` 下无 schema/行错位、无两份行集、无半写 | `light_app` 事务锁 + schema 版本 CAS + 单事务重写 |
| 外部 source 运行 | 同 app 同时仅一个 source 运行（手动 / 调度 / app.refresh） | 会话级锁 `light_app_ops:{app_id}`；忙返回 `APP_BUSY` 且不记失败 |
| 事件投递 | 同 `(target_type,target_id)` 同时最多一条 delivery 执行（webhook 与 coalesced expert 例外）；失租结果被 fencing 丢弃 | 事务内 per-target advisory lock + `lease_until` token 校验 + 心跳续约 |
| 后台任务 | task/schedule/delivery/system job/cron/channel 租约到期后由其他副本接管（约 ≤90s，视租期）；同一槽位只执行一次 | DB 时钟租约 + 条件 UPDATE + 槽位去重 |
| 并发槽位与分钟配额 | app LLM 并发槽/分钟预算、公开链接、外部服务调用、事件发送、CSP 上报按 key 全局合计不超限；被拒请求不占槽也不消耗分钟配额 | `quota_slots`（DB 时钟租约 90s，租期内 30s 续约，过期自动回收）+ `quota_hits`（60s 滑动窗口），同事务校验并在 PG 下按 key `pg_advisory_xact_lock` 串行 |
| 外部事件限流 | webhook 入口与订阅 `max_per_minute` 多副本合计不超限 | `SlidingWindowLimiter` 落 `quota_hits`（按 scope/key 隔离） |
| 跨副本用户级 WS 广播 | 连在任一副本的浏览器可收到其他副本通过 `ws_hub.push_to_user` 发出的用户级帧（通知、toast、任务/团队更新、HITL 提示、跨标签已读同步）；正常故障切换与序列回退不跳过新帧 | PG 下写入短时 `realtime_frames` 表并 `NOTIFY` 仅携带行 id 唤醒；同一事件循环 tick 内并发发布合并为一次 `publish_many` 事务，保持全局 advisory lock 使自增 id 顺序与提交顺序一致；各副本读表后转发本地 `WebSocketHub`；监听不可用时每 3s 轮询兜底；发布方检测 identity 序列回退（异步切换后序列落后游标）时重置游标并从 0 重放，用最近 4096 条 `(id, created_at, origin, target, frame hash)` 去重；行保留 120s 后清理 |
| Thread turn 单飞 | 同一 thread 同时只允许一个活跃 turn（聊天 / Scheduled / Proactive / 外部事件）；其他副本返回 busy，不并发执行 | `job_claims` 行租约 `thread_turn:{thread_id}`，owner 含 `instance:turn-token`，DB 时钟 90s TTL / 30s 续约；失租取消本地流（best-effort fencing）；SQLite/PG 通用 |
| 运行时配置收敛 | 任一副本创建/更新/停止/启动/删除 enabled 专家，或修改 provider/active model、安全策略、命令护栏、插件、连接器配置后，其他副本在 ≤2 个 reconcile 周期（默认 5s/周期）内收敛；本地写立即生效；不要求重启副本 | 每副本 `RuntimeConfigReconciler` 周期读取 DB 配置摘要（`agents`、`providers`、`settings`、`connectors`，排除每副本运行态与时间戳）并按差异 reload/start/stop；期望状态存 `agents.desired_state`，副本运行态存 `agent_instance_state(agent_id, instance_id, state, last_error, updated_at)`；HA 下聊天入口对 desired enabled 但本副本未加载的专家按需启动 |
| 跨副本入站消息幂等 | 同一 IM 平台消息在多个副本/重投递下最多处理一次；处理已完成且 TTL 内重投递直接静默忽略；处理中副本失联或租约过期后可由存活副本接管；缺失稳定平台消息 ID 的消息跳过并计数 | Octop `GlobalProcessor` 入口的 `channel_inbound_dedup(channel_id, message_key)` 账本（migration 062）：`processing`/`processed` 状态 + owner token + DB 时钟 90s 租约/30s 续约；`processed` 24h TTL；支持 `instance_presence` 判定失联 owner 后原子接管；失败/取消释放以允许重试；飞书本地 `feishu-dedup.sqlite` 仅作预过滤缓存（`OCTOP_INBOUND_DEDUP` 可覆盖，HA 默认启用账本） |
| 跨副本控制命令路由 | 非 owner 副本收到的 dashboard 取消/停止请求与 HITL 审批恢复请求会转发到持有 thread turn 租约 / HITL pending 的 owner 副本；owner 失联时命令过期/返回错误并按既有中断/过期语义收敛 | `replica_commands` + `replica_command_events`（migration 063）：owner 轮询领取命令；取消命令调用本地 cancel；HITL resume 命令在 owner 执行并把协议 chunk 写入事件表供请求副本 SSE 轮询；`/api/admin/maintenance` 与 preStop 标记继续负责排空 |
| 辅助 LLM 统一计量 | 所有非主对话模型调用进入 `usage_log` 并可关联用户/来源；有 token_quota 的用户调用前受同一预扣闸门约束；团队决策同时计入 `team_runtime.budget_used` | 统一走 `record_turn_usage`（`source` 归因）：`text_assist`、`git_commit_message`、`knowledge_ocr`、`knowledge_graph`、`team_decision`、`expert_manifest`、`codex_memory_review`、`app_generate`、`app_assistant`、`app_task`、`proactive_care`、`memory_extract` 等；新增辅助源纳入 `BACKGROUND_SOURCES` 过滤；`usage_user_totals` / `usage_app_daily_totals` 由 `usage_log` 的 INSERT 触发器在同事务维护（migration 065），旧副本在滚动升级期间写入 `usage_log` 也能正确累计 |
| Token 配额原子预扣 | 用户 lifetime `token_quota` 在模型调用前原子预留，多副本并发在预扣额度内不超卖；调用结束按实际 usage 结算/释放；实际 usage 可高于预留并按实际入账（硬预扣、软实际） | `usage_reservations` 表 + 单事务校验 `used + reserved`（PG 按用户 advisory lock；`used` 读 `usage_user_totals` 累计表，不扫全历史 `usage_log`）；AgentManager stream/call/resume、MiniApp generate/assistant/task、Proactive、辅助 LLM（见下）均预扣；活跃 turn/异步辅助调用每 30s 续期预热，turn 流完成且有 usage 时把预留交给后续 `usage_log` 写入同事务删除；无 usage、失败或取消直接释放；崩溃/失联预留 600s 过期，后台每 60s 清理过期行 |
| MiniApp 每日任务预算原子预扣 | 同一 app 的 AI 任务在执行前按 `TaskType.max_tokens` 原子预留当日预算，多副本并发在预扣额度内不超卖；完成后按实际 usage 结算，失败/超时/取消释放 | `app_budget_reservations` 表 + 单事务校验 `used + reserved`（`used` 读 `usage_app_daily_totals` 按 UTC 日桶；PG 按 app advisory lock）；活跃任务/异步调用每 30s 续期，`usage_log` 写入同事务删除预留，崩溃预留 600s 过期、每 60s 清理；创建任务仍保留当日用量预检，执行时预扣为最终闸门。日预算按 UTC 日（`ts // 86400`）切分，与展示时区解耦 |
| 分片上传会话 | 同一 `upload_id` 的元数据与分片跨副本共享，任一副本可追加下一分片或完成上传；并发追加同一 index 仅一个成功 | `light_app_upload_sessions` / `light_app_upload_chunks`；追加与完成在单事务内校验 `next_index` / `received` / `size`，PG 按 `upload:{upload_id}` advisory lock 串行，SQLite 由 `BEGIN IMMEDIATE` 串行；完成/丢弃删除会话与分片，过期 1h 由 `cleanup_stale` 回收 |
| 跨副本指标聚合 | `/api/admin/metrics` 返回集群计数器总量与 live gauge 最大值；`/api/admin/metrics/instances` 返回各 live 副本快照（instance_id / role / version / started_at / updated_at / metrics）；`/api/admin/metrics/prometheus` 导出本副本 Prometheus 文本指标（含 HTTP 请求计数/延迟与 DB HA gauge） | `METRICS.inc` 在内存累积 delta（热路径无 DB I/O）；PG 副本每 10s 将 delta 原子累加进 `metric_counters`、将 gauge 快照写 `instance_metrics`（60s TTL）；`agent_active` / `light_app_schedule_backlog` 取 live 副本最大值；计数器跨副本重启保持累计，SQLite 单实例保持本地快照；Prometheus 抓取按 `instance_id` 外部聚合，不使用高基数用户/线程标签；结构化日志带 trace/instance/agent/thread 上下文并对凭据脱敏 |
| HA 配置校验 | HA 启动拒绝 SQLite 与非法 `OCTOP_TRUSTED_PROXIES`；workspace 存储 backend 非可迁移时默认 `warn`（告警、ready 200），`OCTOP_HA_STRICT_WORKSPACE=1` 时启动失败/ready 503；远程 workspace 存储不可达时 ready 503；副本版本/时区不一致告警 | `HAConfigChecker` 校验 PostgreSQL、代理 CIDR、enabled 专家 backend（解析 named/composite）与 live presence 元数据；readiness 缓存探测 2s 超时 / 30s 缓存；创建/更新/启动专家复用同一 backend 校验 |
| readiness | `/api/health/live` 恒 200；`/api/health/ready` 仅在已 boot、DB 可达、core/fork schema 版本均 `>=` 本二进制期望版本、HA 配置校验通过时 200（低于期望 503；滚动升级期间旧副本可继续 serving 领先 schema，依赖迁移只加列/加表） | `health.py`、`infra/ha.py` |
| connector CLI 登录态 | 任意副本可按 `(kind, cli_config_key)` 从控制面恢复并执行飞书/企微/钉钉/Agently CLI；登录、令牌刷新或登出后在其他副本可见；本机 `connector-cli/` 仅作缓存 | `connector_cli_state`（migration 064）：Fernet 加密快照 + SHA-256 摘要 + revision CAS；CLI 操作/登录前 materialize（DB 较新则覆盖本机），操作后 commit（本机脏数据按同 revision CAS 上传；DB 更新时以 DB 为准）；登出写空快照 tombstone；实例删除清理；Agently 子进程 `HOME` 指向实例目录；WeCom 仍可由机器人密钥重建 |
| 非 turn workspace 写租约 | HA 下非 turn workspace 写与同一 agent 的 turn 互斥；用户写冲突返回 409 `AGENT_BUSY`；后台启动 seeding/同步冲突跳过并记录日志 | `infra/agents/workspace/write_lease.py` 复用 `job_claims` 的 `agent_turn:{agent_id}` 行租约（DB 时钟 90s / 30s 续约，同任务/同副本可重入）；覆盖启动初始化、模板/技能包/内置技能/插件同步、dashboard 文件/头像/技能/团队 manifest、checkpoint rewind/删除、发布快照导出；单机非 HA 为 no-op |
| 可观测性基线 | 每个副本导出带 `instance_id`/`role`/`version` 的 Prometheus 指标（admin JWT）；DB 聚合计数器与 live gauge；告警/Runbook/Grafana 可直接使用；结构化日志带 trace/instance/agent/thread 并脱敏凭据 | `GET /api/admin/metrics/prometheus` 桥接 `METRICS` + HTTP/turn 直方图 + DB 派生 gauge；`MetricsReporter` 每 10s flush；`deploy/monitoring/{prometheus.yml,alerts.yml,grafana-dashboard.json,README.md}`；`tests/unit/test_observability_closeout.py` 校验指标与 Runbook；配额 DB 失败按 fail-closed 计数 |
| HA 备份与恢复 | HA 下仅允许共享远端目标的备份（本地 `backups/` 不持久且自动调度禁用）；配置写入、在线恢复返回 409；离线恢复要求无存活副本 | `PUT /api/admin/backup/auto`、`PUT /api/admin/backup/remote` 返回 409；`/backup/create`、`/backup/auto/run`、`/backup/import` 无 remote 返回 409 `HA_CAPABILITY_UNSUPPORTED`；`/backup/files/*/restore` 在线返回 409；`apply_auto_backup_schedule` 在 HA 不注册；CLI `restore` 检查 `instance_presence`（60s TTL）；`secrets` 表用 `octop backup secrets export/import/verify` 加密 escrow 单独托管 |
| 滚动升级 schema 兼容 | 滚动升级仅允许 expand（加表/加列/回填）；破坏性 DDL 必须显式 contract/stop-the-world 标记；旧副本在 schema 领先时保持 ready | `ready` 判断 `current >= expected`；`test_migration_compat.py` 静态拒绝未标记破坏性 DDL 并要求双 dialect；迁移锁 `OCTOP_MIGRATION_LOCK_TIMEOUT_MS`（默认 30s）与事务 `lock/statement_timeout`（默认 30s/240s）；`test_pg_rolling_upgrade.py` 验证 v64→v65 双实例读写与 usage 触发器 |

## 2. 不承诺 / 已知限制

- **不承诺严格 FIFO**：同 target 事件按“同时最多一条执行”串行，但失败重试可能让后续 delivery 先成功。崩溃循环的 delivery 在 `attempt >= MAX_ATTEMPTS` 后进入 `dead`，不会永久阻塞后续 delivery。
- **coalesced expert 跨副本**：`expert.turn` + `coalesce_seconds > 0` 的批量合并是进程内行为；多副本下同一订阅的事件可能被拆成多回合（不保证合并，也不受同 target 单飞约束）。单机行为不变。
- **跨表/跨应用**：最终一致，不做分布式事务。
- **CRDT / 实时协同编辑**：不支持；多人同编是冲突-重试。
- **in-flight turn**：副本故障时会话中断，刷新后继续；不保证跨副本接续生成中的回答。
- **HITL 与等待态**：`hitl_pending` 记录 `owner_instance_id` 与 `lease_until`；HA 下每 15s 扫描，owner 副本失联（`instance_presence` 过期）标记 `interrupted`、租约到期标记 `expired`，并通知用户、把对应 `cron_runs.waiting_approval` 收敛为 `failed`。审批请求若落到非 owner 副本：owner 仍存活则返回「另一实例处理中」提示，owner 已失联则按过期处理；单机重启恢复语义保持不变。团队 `member_reply` wait 由 team sweeper 周期回收失联 owner；cron 遇到 `ThreadTurnBusy` 仍标记 run `timed_out`（明确策略，不重排队）。
- **Agent workspace 单写者**：HA 下同一 agent 的 turn 额外持有 `agent_turn:{agent_id}` 租约（与 `thread_turn:{thread_id}` 同 token、90s TTL / 30s 续约）；同一 agent 的不同 thread 并发时后到者返回 busy，避免多副本并发写同一 workspace；单机（非 HA）不启用额外 agent 级串行。
- **技能包与远端 backend**：宿主 `local_shell/filesystem` 根目录仍通过 `skills_dir` 挂载；非宿主/远端 workspace 在 agent 启动或变更技能包时把所选技能包文件复制到 `skills/<slug>/...`（已存在不覆盖）。managed（ACP runner）仍需宿主根本地 backend。
- **HA 配置写入与本地状态**：HA 下拒绝 `/api/admin/app-config`、`/api/admin/backup/auto`、`/api/admin/backup/remote` 与 `/api/envs` PUT/DELETE 对节点本地 `config.json` / `env` 的写操作（409）；readiness 告警会提示启用的飞书通道（本地 `feishu-dedup.sqlite` 缓存；跨副本重复已由 `channel_inbound_dedup` 兜底）。`connector-cli/` 登录态已改为控制面加密快照 + 本机缓存，不再作为单机限制告警。HA 下 harness 配置关闭 `session_log_enabled` / `memory_jsonl_enabled`，不写本地 `sessions/*.jsonl`，读取兜底也会跳过。维护/排空模式（`POST /api/admin/maintenance` / `.maintenance` 标记）使 `/api/health/ready` 返回 503 `draining` 并拒绝新聊天 turn。
- **HA 备份/恢复与密钥边界**：system archive 只含 PG dump 与节点本地目录，**不包含** `secrets` 表与远端 workspace 内容；同实例恢复保留 live secrets，跨实例灾备必须独立托管并导入 `octop backup secrets export` 加密 escrow（`secrets verify` 验证可解密），远端 workspace（PG/对象存储/沙箱）需按 backend 快照单独恢复。HA 下在线 restore 被拒绝；离线 CLI restore 要求所有副本停止且 presence 过期，不能仅依赖单副本进程内锁。破坏性 schema 变更不得随滚动升级发布。
- **触发器事件语义**：触发事件与行写入同一事务——事件写入失败会回滚行写入（旧版本是行先提交、事件后写）。`import_rows`/`replace_data_rows` 不触发 `on_create`/`on_update` 触发器（保持既有行为）。
- **app 并发单飞范围**：`external_deliveries` 同 target 单飞仅针对 app/expert（非 coalesce）/team；`webhook` 可并发。target 序列化使用现有 `(target_type,target_id)`，不新增 `app_id` 列。
- **计数尝试口径**：delivery 在 `claim` 时 `attempt+1`；租约过期回收不额外递增；达到 `MAX_ATTEMPTS` 置 `dead`。
- **每副本全量专家**：每个副本仍加载全部已启用专家（Agent/thread 归属属 Phase 3）。
- **Thread turn 失租后的清理**：失租时取消本地流属于 best-effort fencing；已写入 harness checkpoint、外部副作用与部分消息不回滚；其他副本在租约到期后可接管同一 thread。
- **Token 预扣为估算值（硬预扣、软实际）**：默认预留 `min(剩余额度, 8192)`，MiniApp task 使用类型 `max_tokens`；实际 usage 可超过预留（结算后按实际入账），一个 turn 内后续并发仍可能受剩余额度限制；活跃调用每 30s 续期，崩溃/失联预留最多 600s 后过期并由后台每 60s 清理；自动结算只删除匹配的预留行，跨线程交接按 `thread_id` 限定。
- **MiniApp 每日预算预扣为估算值**：每个 AI 任务预扣 `TaskType.max_tokens`（默认 800），实际 `usage_log` 可略超预留；剩余可用预算小于该值时不启动执行（`APP_BUSY` 延期重试），失败/超时/取消释放预留，活跃任务/异步调用每 30s 续期，崩溃预留最多 600s 后过期并由后台每 60s 清理。日预算按 UTC 日切分（`ts // 86400`，与 `default_timezone` 的展示口径解耦）；创建任务时的当日用量检查仍为快速预检，最终额度以执行时预扣为准。
- **辅助 LLM 计量边界**：`text_assist`、`git_commit_message`、知识库远程 OCR/图谱抽取、团队决策、专家清单生成、Codex memory review 均记录 `usage_log` 并（有 quota 时）走预扣/结算；没有配额策略或测试 fake 不产生用量时仅记录/不写行。团队/数字员工预算的 `team_runtime.budget_used` 已通过同一 `record_turn_usage` 累加；团队每日预算的硬性预扣闸门仍归 WP4.1，不在本表承诺范围内。
- **线程级流式帧**：`push_to_thread` 的对话 token/轨迹流式帧仍为副本本地；turn 中断后刷新续聊。跨副本广播仅覆盖用户级帧（`push_to_user` / `notify_ws`）。`realtime_frames` 仅保留 120s，离线超过窗口的副本会漏掉广播帧，持久化通知/历史接口负责恢复。
- **配额 DB 故障策略**：token quota、MiniApp 每日预算与 `quota_slots`/`quota_hits` 的 DB 读写失败时请求 fail-closed（拒绝并递增 `quota_db_fail_closed_total`），不会在无配额状态下放行；`quota_db_fail_open_total` 保留给未来显式 fail-open 路径，当前为 0。指标上表现为 `OctopQuotaDbFailClosed` 告警。
- **配额槽位释放时延**：并发槽位采用 90s 租约、30s 续约；持有进程崩溃后槽位最多约 90s 自动释放。单机/测试未注入 DB 配额仓时仍使用进程内窗口。
- **指标上报时延与丢失窗口**：跨副本计数器每 10s flush 一次，副本崩溃最多丢失一个 flush 周期内尚未落库的内存增量；gauge 只统计 60s 内成功上报的 live 副本（`agent_active` / 调度 backlog 取最大值），优雅退出立即删除本副本快照。SQLite 单实例的 `/api/admin/metrics` 仍返回进程内 `METRICS` 快照。
- **Connector CLI 登录态边界**：进行中的设备码登录进程与轮询会话仍是副本本地；系统级 keychain（非实例隔离目录/文件 keychain）不随快照迁移。已完成的登录态、令牌刷新与登出由 `connector_cli_state` 跨副本同步；Linux/容器下的文件 keychain 落在实例目录并随快照恢复。
- **存量单机 → HA 迁移边界**：HA 从新的 PostgreSQL 控制面与新的可迁移 workspace 开始；不提供 SQLite→PostgreSQL 或本地 workspace→远程 backend 的自动迁移/复制工具。存量专家需手工复制 workspace 文件到目标 backend 或重新创建；迁移后可开启 `OCTOP_HA_STRICT_WORKSPACE=1` 强制拒绝本机 backend。
- **HA 本地能力矩阵**：`obsidian-cli` 连接器在 HA 下禁用并返回 `HA_CAPABILITY_UNSUPPORTED`；browser/desktop/终端为节点或进程本地能力，故障切换后需重连/重录；完整矩阵见 `docs/enterprise-ha.md` §9。
- **workspace 文件**：HA 必须使用可迁移 workspace backend（PostgreSQL/S3/COS/OSS/OBS/TOS/OpenSandbox/CubeSandbox 等）；`local_shell`/`filesystem`/`docker` 等节点本地 workspace 默认仅告警，`OCTOP_HA_STRICT_WORKSPACE=1` 拒绝启动与使用；readiness 仅对 PostgreSQL/对象存储执行可达性探测（沙箱与执行环境不创建临时沙箱探测）；本机 `connector-cli/` 仅为缓存（持久状态在 `connector_cli_state`）；飞书去重文件仅作节点本地缓存（跨副本由 `channel_inbound_dedup` 账本兜底）；HA 下禁用本地 sessions JSONL 写入与读取回退，历史以 PostgreSQL checkpoint/投影或共享 workspace 为准。
- **bridge 出站连接**：同连接在集群中由 DB 租约单 owner 持有并续约；其他副本周期尝试接管，失租后的旧连接可能短时间并存（依赖对端容忍重连）。
- **HA 下内置 ACME 与 setup wizard**：`OCTOP_HA=1` 明确禁用（报错）；使用外部 Ingress/终止 TLS，首次初始化用 `octop init` 或 `OCTOP_DEFAULT_PASSWORD`。
- **PostgreSQL 运行契约与 PgBouncer**：HA/control-plane 连接池默认 `pool_min=1` / `pool_max=8`，可用 `OCTOP_DATABASE_POOL_*`、超时与 TLS 变量调整（Helm 同名 values）；连接预算公式见 `enterprise-ha.md` §10。transaction pooling（PgBouncer/RDS Proxy）与 session 级 advisory lock、LISTEN、prepared statements 不兼容：必须用 session pooling，或配置 `OCTOP_DATABASE_POOLING_MODE=transaction` + 绕过代理的 `OCTOP_DATABASE_DIRECT_URL`；缺少/等同于池化 DSN 时启动或 readiness 失败。控制面池支持可配置 connect/statement/lock/idle-in-transaction 超时，transaction pooling 下用 `SET LOCAL` 应用超时并禁用 prepared statements。知识库/图谱查询复用控制面池并缓存一次 schema 初始化；知识/技能包内容 `PostgresBackend` 由 `octop-harness` 每次操作建连（不在控制面池内），内容表访问/迁移使用 session/直连 DSN。
- **数据库故障转移 RPO/游标**：主备提升、同步/异步复制 RPO、单写者与 split-brain fencing 由数据库部署/DBA 负责。异步切换可能丢失已提交行且 identity 序列可能回退；Octop 的 `realtime_frames` 中继会检测序列回退并重放/去重重叠窗口（at-least-once，去重窗口 4096），但复制本身丢失的帧/业务行不在应用层恢复；需要零丢失时使用同步复制。LISTEN 断线自动重订阅，session advisory lock 在连接断开后由 PostgreSQL 释放。
