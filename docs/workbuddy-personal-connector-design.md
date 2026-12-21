# WorkBuddy 个人连接器与 MiniApp 外部集成设计

> 状态：已实现并完成定向验证；本文以当前分支代码与测试为准。
>
> 日期：2026-12-20
> 分支：`feature/shared-workspace-ontology`
> Schema：v60 → **v62**（新增 `061_oauth_server`、`062_apps_portal_links`）
> 代码来源：移植自 `feature/workbuddy-personal-connector` 的 `3d46c6ae`（WorkBuddy MCP 网关 + OAuth 2.1）与 `e9b316bb`（apps-portal 免密集成），并按当前分支的认证/迁移体系适配。
>
> 关联文档：
> - [MiniApp 功能与架构现状](./miniapp-overview.md)
> - [MiniApp 身份与访问方案](./miniapp-identity-access-plan.md)
> - [External Events 设计](./external-events-design.md)
> - [共享工作区与数据基座设计](./shared-workspace-data-foundation-design.md)

---

## 0. 摘要

本次集成让外部 AI 客户端 **WorkBuddy 的个人连接器**可以通过标准 MCP 协议创建和管理 OctopOS MiniApp：

1. **OAuth 2.1 授权服务器**：WorkBuddy 通过动态客户端注册（DCR）、PKCE S256 授权码流程拿到 OAuth access token；refresh token 支持轮换、重用检测与按 family 撤销。
2. **MiniApp MCP 网关**：暴露 `/api/mcp/miniapps`（Streamable HTTP MCP），提供 18 个 `miniapp_*` 工具，大部分复用既有 `app_*` Agent 工具，权限、ACL、审计沿用 MiniApp 内核。
3. **免密访问链接**：
   - `miniapp_access_link`：打开单个 MiniApp，返回 app-scoped 会话；
   - `miniapp_apps_link`：打开 MiniApp 列表 `/apps/all`，返回 apps-scoped 会话，dashboard 进入无侧栏壳。
4. **安全边界**：OAuth token 只允许访问 `/api/mcp/*`；apps token 只允许 MiniApp 路由和只读引导接口；一次性链接使用哈希落库、原子消费、短 TTL。

核心设计选择：

| 决策 | 选择 | 原因 |
|---|---|---|
| 对外协议 | MCP Streamable HTTP | WorkBuddy 个人连接器的标准接入方式 |
| 授权协议 | OAuth 2.1 Authorization Code + PKCE S256 | 外部公共客户端安全授权；支持 DCR 自动接入 |
| OAuth 客户端类型 | 以 `token_endpoint_auth_method=none` 公共客户端为主 | WorkBuddy 桌面/连接器场景；同时支持 `client_secret_post/basic` |
| MCP 工具实现 | 复用 `app_*` 工具（`tool_scope` 注入身份）+ 少量自定义读写工具 | 复用已有校验、ACL、审计与业务规则，不另起一套 |
| OAuth token 边界 | 独立 `scope="oauth"` JWT，仅 `/api/mcp/*` | 与 dashboard token、MiniApp token 隔离 |
| portal 链接存储 | 独立 `apps_portal_links` 表（当前分支） | 当前分支没有上游的 `auth_challenges` 表，保持单流迁移 v62 |
| apps-portal 会话 | `scope="apps"` JWT，2 小时，无 refresh | 一次性链接换短会话；不暴露完整 dashboard |

---

## 1. 背景、目标与非目标

### 1.1 背景

WorkBuddy（腾讯 AI 办公助手）支持“个人连接器”接入外部 MCP 服务。OctopOS 作为自托管 AI 助手平台，已有完整的 MiniApp 运行时（`app_*` 工具、AppService、ACL、schema、HTML 沙箱），但缺少：

- 面向外部 MCP 客户端的 OAuth 2.1 授权服务器；
- 面向外部 AI 客户端的 MiniApp MCP 工具网关；
- 让 WorkBuddy 用户把 MiniApp 直接在浏览器打开的免密链接；
- 打开 MiniApp 列表、但不暴露完整 dashboard 侧栏与接口的 portal 会话。

### 1.2 目标

- WorkBuddy 只需填写 MCP 地址 `https://<octop>/api/mcp/miniapps`，即可自动完成 OAuth 发现、注册、授权、刷新与调用。
- 外部客户端只能通过受 scope 约束的 MCP 工具操作 MiniApp，不能当作 dashboard 会话使用。
- 外部连接的权限不超过授权时登录的 OctopOS 用户权限；所有操作继续走 `AppService` 的 ACL 与审计。
- 用户能在 WorkBuddy 对话中获得可以直接打开 MiniApp / MiniApp 列表的一次性免密链接。
- 保持 SQLite / PostgreSQL 双数据库一致，迁移可重复执行。

### 1.3 非目标

- 不把 OctopOS 变成通用第三方 OAuth IdP；当前授权服务器面向 WorkBuddy/CodeBuddy 连接器，DCR 有客户端名称和回调域名白名单。
- 不提供任意第三方 MCP 资源目录：目前只有一个 MCP 资源 `/api/mcp/miniapps`。
- 本次不新增用户令牌管理 UI / API（无 PAT、无“已授权连接”页面、无管理员批量撤销）。
- 不移植上游分支的 MFA / `password_version` / `mfa_version` / `auth_challenges` 机制；当前分支没有这些基础设施（详见 §12 与 §13）。
- 不改变 MiniApp 本身的表结构、HTML 沙箱、发布/分享/成员体系。

### 1.4 当前分支适配说明

上游 `feature/workbuddy-personal-connector` 基于较新的主线，本次移植到当前分支时做了以下等价适配：

| 上游实现 | 当前分支实现 | 原因 |
|---|---|---|
| token `purpose="oauth"` | token `scope="oauth"` | 当前分支认证体系使用 `scope`（platform/app/guest），没有 `purpose` 体系 |
| `auth_challenges` 表 + repo | `apps_portal_links` 表 + `AppsPortalLinkRepo` | 当前分支没有 `auth_challenges` 表；portal 链接只需单表即可 |
| `octopos_migrations/054_oauth_server` 等拆分迁移 | 单流 `061_oauth_server`、`062_apps_portal_links` | 当前分支迁移为 `migrations/00N_*` 单流，目标库从 v60 升级到 v62 |
| 上游测试中的改密后 OAuth token 失效断言 | 移除该断言，保留 token claims / 边界断言 | 当前分支没有 `password_version` / `mfa_version`（见 §12 P0-2） |

---

## 2. 术语与角色

| 术语 | 含义 |
|---|---|
| WorkBuddy 连接器 | 外部 MCP 客户端；在本设计中作为 OAuth 2.1 公共客户端（public client） |
| 授权服务器（AS） | OctopOS 内置 OAuth 2.1 服务：`/oauth/*`、`/.well-known/oauth-*` |
| 资源服务器（RS） | OctopOS MCP 端点 `/api/mcp/miniapps` |
| 授权码（code） | `oac_code_*`，5 分钟有效，一次性使用 |
| Access token | HS256 JWT，`scope="oauth"`，默认 3600 秒，仅用于 `/api/mcp/*` |
| Refresh token | 不透明随机串 `ort_*`，哈希存库，默认 60 天，支持轮换 |
| `miniapp.read` | OAuth 只读权限：列表、详情、HTML、行读取 |
| `miniapp.write` | OAuth 写权限：创建、改 schema、写 HTML、行增删改、分享/链接/删除 |
| app access link | 单 MiniApp 一次性免密登录链接（换取 `scope="app"` 会话） |
| apps portal link | MiniApp 列表一次性免密登录链接（换取 `scope="apps"` 会话） |
| OctopOS 成员（member） | 可登录 dashboard 的普通用户；OAuth 与 portal 链接只面向 member |
| Agent | MiniApp 的宿主工作区；`miniapp_create` 需要选一个当前用户可访问的 Agent |

---

## 3. 总体架构

### 3.1 组件图

```text
┌──────────────────────────────┐
│ WorkBuddy 个人连接器 (MCP)    │
│  - OAuth client              │
│  - DCR + PKCE S256           │
│  - Bearer access token       │
└──────────────┬───────────────┘
               │ 1) 401/WWW-Authenticate / well-known  ──────────────┐
               │ 2) /oauth/register (RFC 7591)                        │
               │ 3) 浏览器 /oauth/authorize?...                       │
               │ 4) /oauth/token (code+PKCE -> access/refresh)        │
               │ 5) POST/GET/DELETE /api/mcp/miniapps (Bearer)        │
               ▼                                                      ▼
┌──────────────────────────────────────────────────────────────────────────┐
│ OctopOS 进程 (FastAPI)                                                    │
│                                                                          │
│  api/routers/oauth_server.py                                             │
│    ├─ /.well-known/oauth-protected-resource                              │
│    ├─ /.well-known/oauth-authorization-server                            │
│    ├─ /oauth/register      ──► infra/oauth/service.py (OAuthService)     │
│    ├─ /oauth/authorize     ──► authorize HTML page                       │
│    ├─ /api/oauth/authorize ──► 登录用户 consent decision                 │
│    ├─ /oauth/token         ──► auth code / refresh grant                 │
│    └─ /oauth/revoke        ──► refresh family 撤销                       │
│                                                                          │
│  api/routers/miniapp_mcp.py                                              │
│    └─ /api/mcp/miniapps    ──► infra/miniapp_mcp/service.py              │
│                                  └─ protocol.py (JSON-RPC / tools)       │
│                                  └─ AppService + build_app_tools()       │
│                                  └─ app_* 工具 (tool_scope 注入身份)      │
│                                                                          │
│  api/routers/app_access_link.py                                          │
│    ├─ /api/auth/app-access/preview|exchange       (现有 app link)        │
│    └─ /api/auth/app-access/portal/preview|exchange (新增 portal link)    │
│                                  └─ infra/auth/portal_links.py           │
│                                                                          │
│  api/deps.py  认证/scope 边界（platform/app/guest/apps/oauth）            │
│                                                                          │
│  DB (SQLite/PostgreSQL)                                                  │
│    oauth_clients / oauth_authorization_codes / oauth_refresh_tokens      │
│    apps_portal_links / app_access_codes / app_sessions / users / ...     │
└──────────────────────────────────────────────────────────────────────────┘
               │
               ▼
┌──────────────────────────────┐
│ 用户浏览器 / Dashboard SPA    │
│  - /oauth/authorize 登录授权页 │
│  - /login/app-access?...     │
│  - /apps/all 或 /apps/{id}   │
└──────────────────────────────┘
```

### 3.2 模块落点

| 模块 | 职责 |
|---|---|
| `src/octop/api/routers/oauth_server.py` | OAuth 发现、动态注册、授权页、授权决定、token、revoke HTTP 接口 |
| `src/octop/api/routers/miniapp_mcp.py` | MiniApp MCP 资源端点、Bearer 解析、401/403 challenge |
| `src/octop/infra/oauth/service.py` | OAuth 协议核心：注册校验、授权码、PKCE、token 签发、刷新轮换、撤销 |
| `src/octop/infra/auth/oauth_access.py` | OAuth token 可访问路径边界（当前仅 `/api/mcp/`） |
| `src/octop/infra/miniapp_mcp/protocol.py` | MCP JSON-RPC、工具清单（18 个）与工具级 scope 校验 |
| `src/octop/infra/miniapp_mcp/service.py` | MiniApp MCP 工具执行：AppService 查询、复用 `app_*` 工具、链接生成 |
| `src/octop/infra/auth/portal_links.py` | portal 链接创建、预览、消费、apps-scope token 签发 |
| `src/octop/infra/db/repos/oauth.py` | OAuth 客户端/授权码/刷新令牌 SQL 访问 |
| `src/octop/infra/db/repos/apps_portal_links.py` | portal 链接 SQL 访问 |
| `src/octop/api/routers/app_access_link.py` | app / portal 免密链接 preview/exchange HTTP 接口 |
| `src/octop/api/deps.py` | token scope 校验、JWT 豁免路径、滑动续期边界 |
| `src/octop/infra/db/migrate.py` | v61/v62 幂等 schema 修复与迁移注册 |
| `dashboard/src/...` | OAuth 授权页之外的免密链接前端流程、apps portal 无侧栏壳、详情页 iframe 修复 |

---

## 4. 数据模型

### 4.1 迁移策略

- 当前分支迁移为单流编号：`src/octop/infra/db/migrations/NNN_*.sql`（SQLite）与 `NNN_*.pg.sql`（PostgreSQL），共享 `_schema_version` 水位。
- 本次新增：
  - `061_oauth_server.{sql,pg.sql}`：`oauth_clients`、`oauth_authorization_codes`、`oauth_refresh_tokens`；
  - `062_apps_portal_links.{sql,pg.sql}`：`apps_portal_links`。
- `migrate.py` 同时提供幂等 helper（`_ensure_oauth_server_schema`、`_ensure_apps_portal_links_schema`），在 `run_migrations()` 的 v61/v62 分支以及每次启动尾部修复列表中调用，保证“跳过版本/回退水位/重放”场景都能补齐表。
- 测试中的 schema 版本断言由 60 更新为 **62**。

### 4.2 `oauth_clients`

| 列 | 类型/约束 | 说明 |
|---|---|---|
| `client_id` | TEXT PRIMARY KEY | `oac_` + 随机串 |
| `client_name` | TEXT NOT NULL | 展示名，注册时校验白名单 |
| `client_secret_hash` | TEXT NULL | `=none` 客户端为空；`client_secret_*` 存 SHA-256 |
| `redirect_uris_json` | TEXT | JSON 数组，授权时精确匹配 |
| `grant_types_json` | TEXT | 默认 `["authorization_code","refresh_token"]` |
| `response_types_json` | TEXT | 默认 `["code"]` |
| `token_endpoint_auth_method` | TEXT | `none` / `client_secret_post` / `client_secret_basic` |
| `scope` | TEXT | 客户端注册允许的 scope 集合 |
| `created_at` / `created_ip` | INTEGER / TEXT | 注册审计信息 |
| `disabled_at` | INTEGER NULL | 预留禁用时间；当前无管理入口 |

### 4.3 `oauth_authorization_codes`

| 列 | 说明 |
|---|---|
| `code_hash` | PK，授权码 SHA-256；明文 `oac_code_*` 只在重定向 URL 中出现一次 |
| `client_id` / `user_id` | 所属客户端与授权用户 |
| `redirect_uri` | 绑定注册时的回调地址，换取 token 时精确校验 |
| `scope` | 授权范围（`miniapp.read` / `miniapp.write` 组合） |
| `code_challenge` / `code_challenge_method` | 只接受 `S256` |
| `resource` | 固定为 issuer + `/api/mcp/miniapps` |
| `expires_at` / `consumed_at` / `created_at` | 300 秒有效、一次性消费 |

索引：`idx_oauth_codes_expires(expires_at)`。

### 4.4 `oauth_refresh_tokens`

| 列 | 说明 |
|---|---|
| `token_hash` | PK，`ort_*` 刷新令牌 SHA-256 |
| `family_id` | 同一次授权衍生的 token family（ULID）；重用检测/撤销按 family |
| `client_id` / `user_id` | 归属 |
| `scope` / `resource` | 继承授权上下文 |
| `expires_at` / `created_at` | 默认 60 天 |
| `rotated_at` | 轮换时间；再次使用已轮换 token 触发 family 撤销 |
| `revoked_at` / `revoked_reason` | 撤销时间与原因（`refresh_reuse` / `revoked_by_client` / …） |

索引：`idx_oauth_refresh_family(family_id)`、`idx_oauth_refresh_client(client_id)`。

### 4.5 `apps_portal_links`

| 列 | 说明 |
|---|---|
| `id` | integer surrogate PK（SQLite `AUTOINCREMENT` / PG `GENERATED BY DEFAULT AS IDENTITY`） |
| `code_hash` | TEXT NOT NULL UNIQUE，portal code 的 SHA-256 |
| `user_id` | INTEGER NOT NULL REFERENCES `users(id) ON DELETE CASCADE` |
| `expires_at` | INTEGER NOT NULL（60–3600 秒，默认 600） |
| `consumed_at` | INTEGER NULL（原子消费时间） |
| `created_at` | INTEGER NOT NULL |

索引：`idx_apps_portal_links_expires(expires_at)`。

### 4.6 复用的既有表/能力

- `app_access_codes`：原有单个 MiniApp 免密访问链接（`miniapp_access_link` 通过 `AppService.create_access_link` 写入）。
- `app_sessions`：访客会话与 refresh token（`app_scope` / `guest_scope` 使用）。
- `users` / `user_repo`：OAuth 与 portal 均只允许 active member；guest 不可用。
- `secret_repo`：JWT HS256 签名密钥 `jwt`。
- `audit_repo` / `audit_log`：OAuth 与链接/工具操作审计。

---

## 5. OAuth 2.1 授权服务器

### 5.1 HTTP 端点

| 方法 | 路径 | 认证 | 作用 |
|---|---|---|---|
| GET | `/.well-known/oauth-protected-resource` | 无 | 受保护资源元数据（根路径） |
| GET | `/.well-known/oauth-protected-resource/api/mcp/miniapps` | 无 | 按资源路径的元数据 |
| GET | `/.well-known/oauth-authorization-server` | 无 | 授权服务器元数据 |
| POST | `/oauth/register` | 无（DCR） | 动态客户端注册 |
| GET | `/oauth/authorize` | 无（HTML 页） | 用户登录 + 授权确认页面 |
| POST | `/api/oauth/authorize` | Dashboard JWT | 提交 allow/deny 决定，签发授权码 |
| POST | `/oauth/token` | 客户端认证 | `authorization_code` / `refresh_token` grant |
| POST | `/oauth/revoke` | 客户端认证 | 撤销 refresh token family |

其中 401 语义由 MCP 资源端点负责：

- `POST /api/mcp/miniapps` 无/无效 Bearer → `401`，`WWW-Authenticate: Bearer resource_metadata="<issuer>/.well-known/oauth-protected-resource"`；
- `/.well-known/oauth-protected-resource` 返回：

```json
{
  "resource": "https://<octop>/api/mcp/miniapps",
  "authorization_servers": ["https://<octop>"],
  "scopes_supported": ["miniapp.read", "miniapp.write"],
  "bearer_methods_supported": ["header"]
}
```

- `/.well-known/oauth-authorization-server` 返回：

```json
{
  "issuer": "https://<octop>",
  "authorization_endpoint": "https://<octop>/oauth/authorize",
  "token_endpoint": "https://<octop>/oauth/token",
  "registration_endpoint": "https://<octop>/oauth/register",
  "revocation_endpoint": "https://<octop>/oauth/revoke",
  "response_types_supported": ["code"],
  "grant_types_supported": ["authorization_code", "refresh_token"],
  "code_challenge_methods_supported": ["S256"],
  "token_endpoint_auth_methods_supported": [
    "none",
    "client_secret_post",
    "client_secret_basic"
  ],
  "scopes_supported": ["miniapp.read", "miniapp.write"],
  "authorization_response_iss_parameter_supported": true
}
```

> issuer 优先使用 `config.public_base_url`，未配置时回退到当前请求的 `request.base_url`（见 `src/octop/infra/oauth/service.py:133-135` 与 `src/octop/api/routers/oauth_server.py:_issuer`）。生产部署应配置 `public_base_url`。

### 5.2 动态客户端注册（RFC 7591）

请求：

```json
POST /oauth/register
Content-Type: application/json

{
  "client_name": "WorkBuddy Connector",
  "redirect_uris": ["https://connector.workbuddy.cn/oauth/callback"],
  "grant_types": ["authorization_code", "refresh_token"],
  "response_types": ["code"],
  "token_endpoint_auth_method": "none",
  "scope": "miniapp.read miniapp.write"
}
```

校验规则（`src/octop/infra/oauth/service.py:165-228`）：

- `client_name`：必须在 `{"WorkBuddy Connector", "CodeBuddy"}` 中，或包含 `workbuddy` / `codebuddy` 子串（兼容完整产品名）；
- `redirect_uris`：非空 URL 列表；必须为绝对 URL、无 fragment；仅允许 https，或 loopback（`127.0.0.1` / `localhost` / `::1`）上的 http/https（RFC 8252 §7.3：授权时可使用与注册时不同的端口）；
- 回调 host 必须匹配 `workbuddy.cn`、`codebuddy.cn`、`workbuddy.ai`、`copilot.tencent.com`、`staging-codebuddy.tencent.com` 或其任意子域（loopback 除外）；
- `grant_types` 必须包含 `authorization_code`，只能是 `authorization_code` / `refresh_token`；
- `response_types` 只支持 `["code"]`；
- `token_endpoint_auth_method` 只能是 `none` / `client_secret_post` / `client_secret_basic`；
- 未提供 `scope` 时默认 `miniapp.read miniapp.write`；
- `token_endpoint_auth_method != "none"` 时生成 `ocs_*` `client_secret`，只返回一次，库中只存 hash。

成功响应 `201`：

```json
{
  "client_id": "oac_...",
  "client_id_issued_at": 1790000000,
  "client_name": "WorkBuddy Connector",
  "redirect_uris": ["https://connector.workbuddy.cn/oauth/callback"],
  "grant_types": ["authorization_code", "refresh_token"],
  "response_types": ["code"],
  "token_endpoint_auth_method": "none",
  "scope": "miniapp.read miniapp.write"
}
```

错误为 `{"error": "...", "error_description": "..."}`（400/401，`Cache-Control: no-store`）。

### 5.3 授权流程

1. 客户端生成 PKCE：
   - `code_verifier`：43–128 字符随机串；
   - `code_challenge = base64url_nopad(sha256(code_verifier))`；
   - `code_challenge_method = "S256"`。
2. 浏览器打开：

```text
GET /oauth/authorize
  ?response_type=code
  &client_id=oac_...
  &redirect_uri=https://connector.workbuddy.cn/oauth/callback
  &scope=miniapp.read%20miniapp.write
  &state=<state>
  &code_challenge=<challenge>
  &code_challenge_method=S256
  &resource=https://<octop>/api/mcp/miniapps   # 可选；若传，path 必须为 /api/mcp/miniapps
```

3. `/oauth/authorize` 校验 `client_id`、`redirect_uri` 是否注册、`response_type=code`、PKCE S256 及 `challenge >= 43`、scope 不超过客户端注册范围、resource path；校验失败渲染错误页（400）。
4. 页面内用户登录 OctopOS 账号后看到 scope 列表并选择 allow/deny；页面调用：

```http
POST /api/oauth/authorize
Authorization: Bearer <dashboard JWT>
Content-Type: application/json

{
  "client_id": "oac_...",
  "redirect_uri": "https://connector.workbuddy.cn/oauth/callback",
  "response_type": "code",
  "scope": "miniapp.read miniapp.write",
  "state": "...",
  "code_challenge": "...",
  "code_challenge_method": "S256",
  "resource": "https://<octop>/api/mcp/miniapps",
  "decision": "allow"
}
```

5. allow 响应：

```json
{
  "redirect_to": "https://connector.workbuddy.cn/oauth/callback?code=oac_code_...&state=...&iss=https://<octop>"
}
```

   deny 响应：`redirect_to` 带 `error=access_denied&error_description=...&state=...&iss=...`。

6. 授权码规则：
   - 明文 `oac_code_*` 不落库，只存 SHA-256；
   - 有效期 `AUTH_CODE_TTL_SECONDS = 300`；
   - `consume_code` 使用条件更新（`consumed_at IS NULL AND expires_at > now`）保证一次性；
   - PKCE verifier 错误在消费前校验，不消耗授权码。

### 5.4 Token 接口

```http
POST /oauth/token
Content-Type: application/x-www-form-urlencoded

grant_type=authorization_code
&code=oac_code_...
&redirect_uri=https://connector.workbuddy.cn/oauth/callback
&client_id=oac_...
&code_verifier=<43-128 字符>
```

- 客户端认证：
  - `none`：只校验 `client_id` 存在且未 disabled；
  - `client_secret_post`：`client_id` + `client_secret` 表单字段；
  - `client_secret_basic`：`Authorization: Basic base64(client_id:client_secret)`；
  - 失败返回 401 `invalid_client`（带 `WWW-Authenticate: Basic realm="octop-oauth"`）。
- 支持 grant：
  - `authorization_code`：校验 code hash / client_id / redirect_uri / PKCE / 未消费 / 未过期 / 用户 active member；
  - `refresh_token`：校验 hash / client_id / 未 revoked / 未过期 / 用户 active member；
  - 其他返回 `unsupported_grant_type`。
- 成功响应（`Cache-Control: no-store`）：

```json
{
  "access_token": "<HS256 JWT>",
  "token_type": "Bearer",
  "expires_in": 3600,
  "refresh_token": "ort_...",
  "scope": "miniapp.read miniapp.write"
}
```

Access token JWT claims（当前分支使用 `scope`，没有 `purpose`）：

```json
{
  "sub": "1",
  "uname": "admin",
  "role": "admin",
  "scope": "oauth",
  "client_id": "oac_...",
  "oauth_scope": "miniapp.read miniapp.write",
  "resource": "https://<octop>/api/mcp/miniapps",
  "iat": 1790000000,
  "exp": 1790003600
}
```

TTL 常量（`src/octop/infra/oauth/service.py:27-29`）：

| 凭证 | TTL |
|---|---|
| 授权码 | 300 秒 |
| access token | 3600 秒 |
| refresh token | 60 天 |

### 5.5 刷新、轮换与撤销

- Refresh 请求：

```http
POST /oauth/token
Content-Type: application/x-www-form-urlencoded

grant_type=refresh_token
&refresh_token=ort_...
&client_id=oac_...
```

- 轮换规则：
  - 正常刷新：旧 refresh token 标记 `rotated_at`，签发新 access token + 新 refresh token（同一 `family_id`）；
  - 复用检测：再使用已 `rotated_at` 的旧 token，调用 `revoke_family(..., "refresh_reuse")` 撤销整个 family，返回 `invalid_grant`；
  - 并发场景下 `mark_rotated` 失败也会触发 family 撤销（见 §12 P2-11）。
- 撤销：

```http
POST /oauth/revoke
Content-Type: application/x-www-form-urlencoded

token=ort_...&client_id=oac_...
```

  `token_hash` 匹配且 `client_id` 一致时按 `family_id` 撤销（`revoked_reason="revoked_by_client"`）。当前实现只对 refresh token 生效；access token 是无状态 JWT，无法立即失效（见 §12 P0-2）。

---

## 6. MiniApp MCP 网关

### 6.1 端点与传输

路径：`/api/mcp/miniapps`，挂载在 `/api` 下，属于 `miniapp-mcp` OpenAPI tag。

| 方法 | 行为 |
|---|---|
| POST | JSON-RPC 2.0 请求；`initialize` 生成并返回 `mcp-session-id` 响应头；`notifications/initialized` 返回 202；其他请求返回 JSON |
| GET | Streamable HTTP SSE 长连接；必须带 `mcp-session-id`，否则 405；当前只发送 keepalive 事件 |
| DELETE | 返回 204（当前无持久 session 状态） |

- 协议头：`mcp-protocol-version` 请求头会回显；`initialize` 若请求的 `protocolVersion` 在 MCP SDK 支持列表内则返回该版本，否则返回支持列表最后一个版本。
- `initialize` 能力：`{"tools": {"listChanged": false}}`；`serverInfo.name="octopos-miniapps"`。
- 该路径对 JWT 中间件豁免（`src/octop/api/deps.py` `_JWT_EXEMPT_EXACT`），由路由自身返回标准 401/403 challenge。

### 6.2 身份解析与错误响应

`src/octop/api/routers/miniapp_mcp.py:80` `_resolve_identity()`：

1. 从 `Authorization: Bearer` 或 `access_token` query 提取原始 token；缺失 → 401 `{"error":"invalid_token"}`；
2. 检查服务器 `jwt` secret 存在，否则 401；
3. `decode_token` 校验签名/过期；失败 → 401；
4. 调用 `resolve_user_from_token(server, raw, method, path)`：
   - `scope="oauth"`：校验 `oauth_request_allowed(path)`，只允许 `/api/mcp/*`（`src/octop/infra/auth/oauth_access.py`）；
   - `scope="app"/"guest"/"apps"`：走各自 scope 边界（apps 会话不能访问 `/api/mcp/*`，会被 403 后路由转为 401）；
   - 普通 platform token：允许访问 MCP 端点（见 §12 P1-6 的设计讨论）；
5. 若 `payload["scope"] == "oauth"`，从 `oauth_scope` claim 解析 scope 集合（空格分隔）；非 OAuth token 得到 `scopes=None`（视为不受工具 scope 限制）。

401 响应：

```http
HTTP/1.1 401 Unauthorized
WWW-Authenticate: Bearer resource_metadata="https://<octop>/.well-known/oauth-protected-resource", error="invalid_token"
Content-Type: application/json

{"error": "invalid_token"}
```

工具级 scope 不足（`InsufficientScopeError`）：

```http
HTTP/1.1 403 Forbidden
WWW-Authenticate: Bearer resource_metadata="https://<octop>/.well-known/oauth-protected-resource", error="insufficient_scope"

{"error": "insufficient_scope", "scope": "miniapp.write"}
```

### 6.3 MCP 协议处理

`src/octop/infra/miniapp_mcp/protocol.py`：

- `initialize` → 协议版本、capabilities、serverInfo、instructions；
- `ping` → `{}`；
- `tools/list` → `{"tools": [...]}`（每个工具含 `name`、`description`、`inputSchema`、`annotations`）；
- `tools/call`：
  - 校验 params 是对象、arguments 是对象；支持唯一键 `kwargs` 兼容包装；
  - 未知工具 / 无 scope 工具返回 `isError: true`；
  - `required_scope = TOOL_SCOPES[name]`；若 `scopes is not None` 且不包含所需 scope → `InsufficientScopeError`；
  - 调用 `service.call_tool(name, arguments, user=user)`；异常统一记录日志并返回 `{"error": "internal error"}`；
  - 响应格式：

```json
{
  "jsonrpc": "2.0",
  "id": 5,
  "result": {
    "content": [{"type": "text", "text": "{\"app_id\":\"app_...\"}"}],
    "structuredContent": {"app_id": "app_..."},
    "isError": false
  }
}
```

### 6.4 工具清单（18 个）

| 工具名 | scope | 实现来源 | 只读 | 破坏性 | 说明 |
|---|---|---|---|---|---|
| `miniapp_list` | `miniapp.read` | 自定义 | 是 | 否 | 列出当前用户可访问的 MiniApp（含统计/链接） |
| `miniapp_list_agents` | `miniapp.read` | 自定义 | 是 | 否 | 列出可作为宿主 Agent 的 Agent |
| `miniapp_get` | `miniapp.read` | 自定义 | 是 | 否 | 查看 MiniApp 元数据、表、列 schema |
| `miniapp_get_html` | `miniapp.read` | 自定义 | 是 | 否 | 读取当前页面 HTML（支持 `max_bytes` 截断） |
| `miniapp_create` | `miniapp.write` | 复用 `app_create` | 否 | 否 | 创建 MiniApp；额外支持 `agent_id` |
| `miniapp_add_table` | `miniapp.write` | 复用 `app_add_table` | 否 | 否 | 增加数据表 |
| `miniapp_add_columns` | `miniapp.write` | 复用 `app_update_schema` | 否 | 否 | 追加列 |
| `miniapp_alter_schema` | `miniapp.write` | 复用 `app_alter_schema` | 否 | 是 | 改名/删列/改类型（迁移现有行） |
| `miniapp_write_html` | `miniapp.write` | 复用 `app_write_html` | 否 | 否 | 写入单文件 HTML（≤512KB） |
| `miniapp_read_rows` | `miniapp.read` | 复用 `app_read_data` | 是 | 否 | 读取一页行数据 |
| `miniapp_append_row` | `miniapp.write` | 复用 `app_append_row` | 否 | 否 | 追加一行（支持 `client_request_id`） |
| `miniapp_update_row` | `miniapp.write` | 复用 `app_update_row` | 否 | 否 | 按 row_id 更新（可带 `expected_version`） |
| `miniapp_delete_row` | `miniapp.write` | 复用 `app_delete_row` | 否 | 是 | 删除一行 |
| `miniapp_set_capabilities` | `miniapp.write` | 复用 `app_set_capabilities` | 否 | 否 | 设置页面低风险能力位 |
| `miniapp_share_link` | `miniapp.write` | 复用 `app_share_link` | 否 | 否 | 获取/轮换只读公开链接或入口链接 |
| `miniapp_access_link` | `miniapp.write` | 自定义 | 否 | 否 | 生成打开该 MiniApp 的一次性免密链接 |
| `miniapp_apps_link` | `miniapp.write` | 自定义 | 否 | 否 | 生成打开 MiniApp 列表 `/apps/all` 的一次性免密链接 |
| `miniapp_delete` | `miniapp.write` | 复用 `app_delete` | 否 | 是 | 永久删除 MiniApp |

工具执行细节：

- **复用路径**：`MiniappMcpService._invoke()` 用 `with tool_scope(agent_id, user_id, source="mcp/workbuddy")` 包裹 `StructuredTool.ainvoke(arguments)`；`app_*` 工具从 contextvar 取得身份，因此权限/ACL/审计与内置 MiniApp 专家一致。
- **结果解码**：`app_*` 工具返回 JSON 字符串；`_invoke` 解析为 dict/list，非 dict 结果包装成 `{"result": ...}`（例如 `miniapp_share_link` 返回内容块数组）。
- **默认 Agent**：`miniapp_create` 未传 `agent_id` 时选择当前用户自己的 Agent（或第一个可访问 Agent）；传了但无权访问返回错误。
- **直接服务路径**：`_list` / `_get` / `_get_html` / `_access_link` 直接调用 `AppService`（`list_views_with_stats`、`authorize_actor`、`list_tables`、`read_schema`、`read_html` 等），但同样经过 ACL 检查。
- **URL 注入**：读取/创建工具的返回结果会补充 `url = <public_base_url>/apps/<app_id>`（若配置或请求 origin 可用）。
- **链接来源标记**：`miniapp_access_link` 调用 `AppService.create_access_link(..., origin="miniapp_mcp")`，`AppService` 已将 `"miniapp_mcp"` 加入允许的来源集合（`src/octop/infra/apps/service.py`）。

### 6.5 MCP 工具生成的链接

| 工具 | 链接格式 | 有效期 | 说明 |
|---|---|---|---|
| `miniapp_access_link` | `<public_base_url>/login/app-access?code=<token>` | 60–3600 秒（默认 600） | 换取 app-scoped 会话，打开 `/apps/{app_id}` |
| `miniapp_apps_link` | `<public_base_url>/login/app-access?code=<token>&target=apps` | 60–3600 秒（默认 600） | 换取 apps-scoped 会话，打开 `/apps/all` |
| `miniapp_share_link` | 公开只读 `/p/<token>` 或私聊个人准入链接 | 按工具调用参数 | 沿用既有 `app_share_link` 规则 |

`public_base_url` 未配置时会回退为 MCP 请求的 `origin`（`request.base_url`），但生产环境应显式配置（见 §8）。

---

## 7. 免密访问链接与 apps-portal 会话

### 7.1 现有单 MiniApp 访问链接（app link）

流程（`src/octop/api/routers/app_access_link.py`）：

1. `AppService.create_access_link()` 生成高熵 token，存 `app_access_codes`（SHA-256、权限、TTL、消费标记）；
2. 浏览器打开 `/login/app-access?code=<token>`；
3. 前端 `POST /api/auth/app-access/preview`（只读预览，不消费）；
4. 用户确认后 `POST /api/auth/app-access/exchange`（原子消费 code）：
   - member：签发 `scope="app"` JWT，绑定 `app_id` 与 `permission`，TTL 7200 秒；
   - guest：同时创建/恢复 guest 会话（7 天 guest token + 30 天 refresh token），并签发带 `sid` 的 app-scoped token；
5. 返回 `redirect=/apps/{app_id}`；app-scoped token 仅可访问 `/api/apps/{app_id}/*` 及少量只读引导接口。

### 7.2 新增 apps-portal 链接（portal link）

`miniapp_apps_link` 与 portal 接口实现：

- **创建**（`src/octop/infra/auth/portal_links.py`）：
  - 校验用户存在、未禁用、kind=`member`；
  - TTL clamp 到 `[60, 3600]`，默认 600；
  - 生成 `secrets.token_urlsafe(32)`，只存 `sha256` 到 `apps_portal_links`；
  - 创建时顺手清理超过 1 天前的过期记录；
  - 写入审计 `auth.portal_link.create`。
- **预览**：`POST /api/auth/app-access/portal/preview`（`dependencies=[_limit]` 公共限流）：
  - 查哈希、要求未消费且未过期；
  - 返回 `app_id="apps"`、`app_name="所有小程序"`、`username`、`display_name`、`expires_at`，设置 `Cache-Control: no-store`、`Referrer-Policy: no-referrer`。
- **兑换**：`POST /api/auth/app-access/portal/exchange`：
  - `AppsPortalLinkRepo.consume()` 原子消费（`consumed_at = now WHERE ... AND consumed_at IS NULL AND expires_at > now RETURNING *`）；
  - 只允许 active member；
  - `mint_apps_scope_token()` 用当前 JWT secret 签发 `scope="apps"` token，TTL 7200 秒，claims 含 `sub`、`uname`、`role`、`scope="apps"`、`kind="member"`；
  - 写入审计 `auth.portal_link.exchange`；
  - 返回 `redirect="/apps/all"`、`app_id="apps"`、`scope="apps"`。
- 链接格式：`<public_base_url>/login/app-access?code=<code>&target=apps`。

### 7.3 统一认证 scope 模型

当前分支所有 HTTP JWT 通过 `scope` claim 区分边界（`src/octop/api/deps.py`）：

| scope | 签发来源 | 典型 TTL | 允许路径 | 滑动续期 | 说明 |
|---|---|---|---|---|---|
| 缺省 / `platform` | `/api/auth/login`、SSO | 配置的 `access_token_ttl_seconds` | 全平台（按用户权限） | 允许 | 普通 dashboard JWT |
| `app` | `/api/auth/app-access/exchange` | 7200 秒 | `/api/apps/{app_id}/*` + 只读引导 | 禁止 | 单个 MiniApp 会话；可带 guest sid |
| `guest` | `/api/guest/*` | 7 天（refresh 30 天） | `/api/guest/*` + 只读引导 | 禁止 | 访客门户 |
| `apps` | `/api/auth/app-access/portal/exchange` | 7200 秒 | `/api/apps` 全部 + 只读引导白名单 | 禁止 | MiniApp 列表 portal 会话 |
| `oauth` | `/oauth/token` | 3600 秒 | `/api/mcp/*` | 禁止 | WorkBuddy MCP access token |

`apps` scope 只读引导白名单（`src/octop/api/deps.py:172`）：

- 精确路径：`/api/auth/me`、`/api/setup/status`、`/api/update/status`、`/api/settings/timezone`、`/api/settings/capabilities`、`/api/preferences`、`/api/agents`、`/api/workspaces`、`/api/boards`、`/api/bridge/connections`、`/api/notifications`；
- 前缀：`/api/i18n/`、`/api/notifications/`；
- 正则：`^/api/agents/[^/]+/threads$`；
- 当前用户头像：`/api/users/{user_id}/avatar`；
- 所有 `/api/apps` 及其子路径不限方法（应用自身 ACL 继续生效）。

非 GET 请求除 `/api/apps*` 外一律 403。

### 7.4 Dashboard 前端流程

| 文件 | 变更 |
|---|---|
| `dashboard/src/api/request.ts` | 新增 `setAppsScope/getAppsScope` 与 `octop_apps_scope` sessionStorage marker；`setAuthToken`/`clearAuthToken` 清理；`AppsScopeInfo { expires_at }` 过期自动丢弃 |
| `dashboard/src/api/index.ts` | 导出 `setAppsScope/getAppsScope` |
| `dashboard/src/api/modules/auth.ts` | 新增 `previewPortalAccess(code)`、`exchangePortalAccess(code)` |
| `dashboard/src/pages/Login/AppAccessComplete.tsx` | 解析 `target=apps`；portal 模式调用 portal preview/exchange；兑换后 `setAuthToken(token,false)` + `setAppsScope(expires_at)`；普通 app link 保持原逻辑 |
| `dashboard/src/pages/Login/AppAccessComplete.test.tsx` | 新增 `readAppAccessTarget` 的 query/hash 解析测试 |
| `dashboard/src/App.tsx` | `appsOnly = !scopedAppId && Boolean(getAppsScope())`；向 `MainLayout` 传 `hideSidebar={appsOnly}` |
| `dashboard/src/layouts/MainLayout/index.tsx` | `hideSidebar` 时隐藏侧栏和移动端 Header；非 `/apps` / `/apps/*` 路由 `<Navigate to="/apps/all">` |
| `dashboard/src/pages/Apps/Detail.tsx` | 移动端/narrow 预览不再强制 `fill` 高度；iframe 外层提供 `max(360px, calc(100dvh - 300px))` 高度，避免详情页 iframe 塌陷 |

前端会话标记语义：

- portal 会话：`auth_token`（sessionStorage，非 remember）+ `octop_apps_scope`；
- app 会话：`auth_token`（或 guest token）+ `octop_app_scope` + `app_token:<appId>`（guest）；
- 正常登录：`setAuthToken` 会清掉 app/apps 两种 scope marker。

---

## 8. 部署与配置

### 8.1 OctopOS 侧

1. 部署包含本次改动的版本并重启服务；启动时 `run_migrations()` 自动执行 v61/v62（SQLite / PostgreSQL 均支持）。
2. 配置外部 HTTPS 地址：

```json
// ~/.octop/config.json
{
  "public_base_url": "https://octop.example.com"
}
```

或环境变量：

```bash
OCTOP_PUBLIC_BASE_URL=https://octop.example.com
```

3. 对外暴露的地址必须允许 WorkBuddy 访问 `/api/mcp/miniapps`、`/.well-known/oauth-*`、`/oauth/*`、`/api/auth/app-access/*`、`/login/app-access*`。
4. 反向代理需正确传递外部 HTTPS/Host；如果未配置 `public_base_url` 且代理丢失头信息，issuer/resource 元数据会回退到 `request.base_url` 导致不一致。
5. 准备一个 active `member` 账号用于授权，并至少存在一个该用户可访问的 Agent（否则 `miniapp_create` 会提示先创建 Agent 或显式传 `agent_id`）。
6. 登录验证码注意：当前授权页只提交用户名/密码，没有验证码字段；若开启登录验证码，授权页登录会失败（见 §12 P0-4）。
7. 推荐 WorkBuddy 只在可信网络中通过 HTTPS 接入；当前 OAuth/MCP 端点没有额外应用级限流（见 §12 P1/P2）。

### 8.2 WorkBuddy 侧接入步骤

1. 在 WorkBuddy 的“个人连接器 / MCP 连接器”中新增自定义 MCP 连接器。
2. 填写 MCP URL：`https://<octop-domain>/api/mcp/miniapps`。
3. 认证方式选择 OAuth 2.1 / 自动授权。
4. WorkBuddy 自动完成：
   - 请求 `/api/mcp/miniapps` 得 401 + `resource_metadata`；
   - 读取 `/.well-known/oauth-protected-resource` 与 `/.well-known/oauth-authorization-server`；
   - POST `/oauth/register`（`client_name` 为 WorkBuddy/CodeBuddy 且 redirect host 在白名单内）；
   - 打开 `/oauth/authorize?...`，用户在浏览器登录 OctopOS 账号并点击“允许”；
   - 回调拿到 code 后 POST `/oauth/token` 换取 access/refresh token；
   - 之后以 `Authorization: Bearer <access_token>` 调用 `/api/mcp/miniapps`。
5. 在 WorkBuddy 对话中直接说需求，例如：
   - “先列出我可以使用的 Agent，然后用第一个帮我创建一个《客户跟进》MiniApp……最后给我打开链接。”
   - `miniapp_list_agents` → `miniapp_create` → `miniapp_write_html` → `miniapp_append_row` → `miniapp_access_link` / `miniapp_apps_link`。

### 8.3 数据库升级注意

- `oauth_clients`、`oauth_authorization_codes`、`oauth_refresh_tokens`、`apps_portal_links` 都是新增表，升级不修改已有业务表，低风险。
- `migrate.py` 在每次启动尾部调用幂等 helper，即便某数据库记录版本跳过 v61/v62 也会补齐表。
- 更新了 `tests/unit/db` 与备份相关测试中的 schema 版本断言（60 → 62）。

---

## 9. 可观测性与审计

### 9.1 审计事件

| action | 触发 | target | payload 摘要 |
|---|---|---|---|
| `oauth.client.register` | `/oauth/register` 成功 | `client_id` | client_name / redirect_uris / scope / auth method |
| `oauth.authorize.allow` | 用户同意授权 | `client_id` | scope |
| `oauth.authorize.deny` | 用户拒绝授权 | `client_id` | scope |
| `oauth.token.issue` | 授权码换 token | `client_id` | grant_type |
| `oauth.token.refresh` | 刷新 token | `client_id` | grant_type |
| `oauth.token.revoke` | `/oauth/revoke` | `client_id` | — |
| `auth.portal_link.create` | 创建 portal 链接 | `apps` | expires_at / redirect |
| `auth.portal_link.exchange` | 兑换 portal 链接 | `apps` | scope / redirect |
| `light_app.access_link.create` | 创建单个 app 链接 | `app_id` | permission / origin（`miniapp_mcp`）/ ttl |
| `light_app.access_link.exchange` | 兑换单个 app 链接 | `app_id` | permission / scope / kind / ttl |

OAuth token 与 portal 链接相关的操作都写入 `audit_log`（actor 为 `user:<id>` 或 `client:<client_id>`）；MCP 工具内部继续使用既有 `app_*` 审计逻辑。

### 9.2 日志与 HTTP 头

- OAuth token/error 响应：`Cache-Control: no-store`、`Pragma: no-cache`；
- 免密链接 preview/exchange 响应：`Cache-Control: no-store`、`Referrer-Policy: no-referrer`；
- MCP 错误异常在路由层记录 `logger.exception` 并返回 `internal error`；
- 访问日志中 `code=` / `access_token=` 属于敏感查询参数，生产代理日志应脱敏（当前仅依赖代理配置，尚未在应用层处理）。

### 9.3 当前观测缺口

- 无 OAuth / MCP 专用 metrics（注册数、授权数、token 刷新/撤销数、insufficient_scope 计数、MCP 工具耗时）；
- 无客户端 last_used / IP / 用户设备列表展示；
- 无管理端“已授权连接”查询界面。

---

## 10. 安全模型

### 10.1 信任边界

1. **WorkBuddy（外部 MCP 客户端）**：不可信公共客户端；通过 PKCE 公共客户端流程获取 scope 受限的 token；不能使用 dashboard API。
2. **用户浏览器**：授权页由 OctopOS 自身同源提供；用户在授权页输入 OctopOS 凭据并确认 scope；回调 code 只发送到注册时登记的 redirect_uri。
3. **MCP 资源端点**：独立 Bearer 校验；`scope="oauth"` 的 token 仅可访问 `/api/mcp/*`；每个工具再校验 `oauth_scope` 是否包含所需 `miniapp.read` / `miniapp.write`。
4. **MiniApp 服务层**：即使通过 MCP，也继续走 `AppService.authorize_actor`/`permission_for` 的 ACL，权限不超过授权用户在该 App/工作区中的角色。
5. **免密链接**：链接 code 是高熵随机串、仅存 SHA-256、一次性原子消费、短 TTL、限流；换取的 app/apps 会话不能操作全局 dashboard API（除允许的白名单）。

### 10.2 已实现的缓解措施

- 授权码/refresh token/portal link 全部哈希落库，不存明文；
- PKCE S256 强制、授权码 300 秒一次性消费；
- refresh token 轮换 + 重用检测 + family 撤销；
- OAuth 客户端注册白名单（client_name + redirect host）；
- OAuth token 与 apps token 不参与 dashboard 滑动续期；
- 免密链接公共端点有限流（`public_slot`）和 `no-store`/`no-referrer` 响应头；
- OAuth/portal exchange 写入审计；
- MCP 工具结果以结构化 JSON 返回，`_authorized_row` 对不存在 App 与无权限做统一错误。

### 10.3 残留风险与设计缺口

见 §12（P0/P1/P2）。核心残留风险：

- access token 无状态 1 小时，无法在撤销/禁用客户端后立即失效；
- 密码修改不使旧 JWT / OAuth refresh token 失效（当前分支无版本号机制）；
- DCR 名称子串匹配 + loopback 回调 + 授权页不展示 redirect host，存在仿冒 WorkBuddy 钓鱼风险；
- 授权页不支持登录验证码/SSO/MFA，且页面内持有完整 dashboard JWT；
- portal `scope="apps"` 权限偏宽、白名单与前端路由耦合；
- 缺少令牌/授权管理 UI/API；
- 过期的授权码/refresh token 没有清理任务。

---

## 11. 测试与验证

### 11.1 新增/修改测试

| 测试文件 | 覆盖内容 |
|---|---|
| `tests/integration/test_oauth_server.py` | 元数据与客户端注册白名单、授权码 + PKCE 流程、access token 不能访问 dashboard、refresh 轮换与重用检测、deny 与 revoke、OAuth token claims 与路径边界 |
| `tests/integration/test_miniapp_mcp.py` | 无 Bearer 401 + resource_metadata、OAuth 全流程（initialize/tools/list/创建/写 HTML/写行/读行/get/list/share/access_link/delete）、只读 scope 拒绝写工具、`miniapp_apps_link` 生成与 portal preview/exchange、apps-scope 边界、单次消费重放 |
| `tests/unit/api/test_token_scopes.py` | apps scope 白名单、oauth scope 路径边界、新增 JWT 豁免路径、`resolve_user_from_token` 对 apps/oauth token 的解析 |
| `tests/unit/db/*`、`tests/unit/backup/test_system_archive.py` | schema 版本 62 断言更新、迁移/备份恢复回归 |
| `tests/integration/test_app_access_api.py` | 现有单 MiniApp 访问链接流程回归 |
| Dashboard `AppAccessComplete.test.tsx` | `target=apps` query/hash 解析 |

### 11.2 本次验证命令与结果

| 命令 | 结果 |
|---|---|
| `uv run ruff check src tests` | 通过 |
| `uv run ruff format --check src tests` | 通过（1564 files already formatted） |
| `uv run mypy --strict src/octop` | 通过（778 source files） |
| `uv run pytest tests/unit/db tests/unit/backup/test_system_archive.py -n 2 -q` | 281 passed |
| `uv run pytest -q tests/unit/api/test_token_scopes.py tests/unit/api/test_jwt_auth_middleware.py tests/unit/api/test_openapi_meta.py` | 19 passed |
| `uv run pytest -q tests/integration/test_oauth_server.py tests/integration/test_miniapp_mcp.py tests/integration/test_app_access_api.py` | 11 passed |
| Dashboard `tsc -b` / ESLint / Prettier / `vitest AppAccessComplete.test.tsx` | 通过；4 tests passed |

> 全量 `make all` 的 format / lint / typecheck 阶段通过；完整 pytest（6479 项）在本机 2 核 2GB 环境下运行过慢未跑完（不属于本次功能的定向验证失败）。合并前应在 CI 或充足资源环境补跑完整 `make all`。

---

## 12. 已知设计问题与优化方案

按优先级排列；P0 建议在公网暴露 MCP 端点给 WorkBuddy 前修复。

### P0

| 编号 | 问题 | 影响 | 优化方案 |
|---|---|---|---|
| P0-1 | 发 token 时未检查客户端 `grant_types`；`_issue_tokens` 总是签发 refresh token（`infra/oauth/service.py:296-355,359-400`） | 只注册授权码的客户端也能刷新令牌，违反最小权限 | token endpoint 校验 `grant_type in client.grant_types`；未授权 refresh_token 时不签发/不落库；补协议单测 |
| P0-2 | access token 为 1 小时无状态 JWT；`/oauth/revoke` 只撤销 refresh token；revoke/禁用 client 后 access token 仍有效；改密码不失效 JWT/OAuth refresh token（`routers/oauth_server.py:338`、`service.py:351`、`users/manager.py:574,594`） | 被盗 token 或撤销后的连接仍可继续操作最长 1 小时；改密无法踢旧会话 | access token 加 `jti`/`family_id` 并缩短 TTL；MCP 入口校验 family/client 状态（缓存）；`/oauth/revoke` 支持 access token；统一引入 `password_version`（可选 `mfa_version`）并在改密/重置密码时递增 |
| P0-3 | DCR 仅做 `client_name` 子串匹配 + loopback 回调；授权页不展示 redirect_uri/host；注册与 token 端点无限流（`service.py:75-104`、`oauth_server.py:361`） | 恶意本地客户端可伪装成 WorkBuddy Connector 诱导授权；DCR 可被刷爆 | 固定 WorkBuddy/CodeBuddy 产品回调 URI 白名单或管理员审批；DCR 按 IP 配额；授权页展示 redirect host/URI；loopback 显示警告；增加 client 禁用/清理机制；授权页加 CSP/X-Frame-Options |
| P0-4 | 授权页只支持账号密码登录（无验证码/SSO/MFA），文案硬编码中文，页面内持有完整 dashboard JWT（`oauth_server.py:361`；`routers/auth.py:196`） | 开启登录验证码的实例无法授权；体验割裂；完整 JWT 暴露在授权页 JS 中 | 复用主站登录组件或补验证码/SSO/MFA；使用短期 consent token 替代完整 dashboard JWT；文案迁移后端 i18n；响应加 no-store/CSP/Referrer-Policy |

### P1

| 编号 | 问题 | 影响 | 优化方案 |
|---|---|---|---|
| P1-1 | OAuth 路径边界仅 `/api/mcp/` 前缀；access token 中 `resource` 未校验；`scope` 与 `oauth_scope` 命名混用（`auth/oauth_access.py:15-27`、`deps.py:326`） | 未来新增 MCP 资源会共享同一 token；白名单易与路由漂移 | token 增加 `aud`/`resource` 并在路由层校验；建立类似 `app_route_actions` 的 OAuth 路由能力注册表（resource + required scope）；拆分 `token_kind` 与权限 `scope` |
| P1-2 | MCP 入口接受普通 dashboard JWT（`scopes=None`）；MCP 工具来源固定 `"mcp/workbuddy"`，审计缺少 client_id（`miniapp_mcp.py:80`、`miniapp_mcp/service.py:30,159`） | 无法强制外部连接走 OAuth 最小权限；无法按具体客户端追溯审计 | 生产模式只接受 OAuth/PAT；将 `client_id`/`client_name` 传入 MiniappMcpService、tool_scope 与审计；按 client 限流 |
| P1-3 | portal `scope="apps"` 允许 `/api/apps` 全部方法，并放行 `/api/agents`、`/api/notifications`、`/api/workspaces`、线程列表等引导接口；前端靠隐藏侧栏（`deps.py:172-210`、`MainLayout`） | 链接转发后 2 小时内拥有用户全部 MiniApp 写权限；白名单随前端 API 调用漂移 | 拆分只读 `apps_portal` scope（仅 `/api/apps` 读 + `/api/auth/me` + i18n/timezone）或增加写能力位；提供专用 portal bootstrap 接口；路由注册表单测；前端 portal 会话与普通 `auth_token` 标记分离 |
| P1-4 | 缺少用户/管理员令牌与授权管理（无已授权连接列表、按用户/客户端撤销、PAT、客户端禁用入口；`oauth_clients.disabled_at` 无设置 API） | 用户无法自查/撤销可疑授权；管理员难应急切断 | 用户端“已授权连接”页（按 user+client 聚合 family，展示 scope/时间/状态，按 family 撤销）；管理员全局面板；按需增加 PAT（哈希存储、可过期/撤销）；logout/改密/禁用用户联动 |
| P1-5 | 过期/撤销凭证无清理任务；refresh token 表缺少 `expires_at`/`user_id` 索引；portal 清理只在创建时触发（`db/repos/oauth.py`、`apps_portal_links.py:65`） | 表长期膨胀，管理查询变慢 | 启动/定时清理任务 + retention 策略；新增 `(user_id, revoked_at)`、`(expires_at)` 索引；增加清理 metrics |
| P1-6 | 每个 MCP HTTP 请求都新建 `MiniappMcpService` 并重建 AppService + 全部 30+ 工具（`routers/miniapp_mcp.py:135`、`miniapp_mcp/service.py:58-81`） | 高并发下延迟与 CPU/内存开销明显 | 在 server/runtime 层缓存 AppService 与工具字典（按 public_base_url 配置版本失效）；缓存 tool definitions；加 MCP 并发/频率限制 |

### P2

| 编号 | 问题 | 优化方案 |
|---|---|---|
| P2-1 | 并发 refresh 竞态：两个并发刷新一个成功、一个触发 `revoke_family` 吊销新 token family（`oauth/service.py:324-348`） | 事务内原子轮换；明确重用检测与并发重试语义；补并发测试 |
| P2-2 | MCP GET SSE 仅 keepalive、session 不持久、DELETE 空操作；`miniapp_create` 等无幂等键；错误码不统一 | 文档化支持子集；写操作增加 `client_request_id`/幂等键；统一结构化错误码；按需补通知/会话状态 |
| P2-3 | 工具面缺少导入行、素材、预览、模板、更新元数据等能力 | 按使用频率补 `miniapp_import_rows` / `miniapp_save_asset` / `miniapp_set_preview` / `miniapp_update` 等，并复用 `app_*` 权限/审计 |
| P2-4 | `public_base_url` 未配置时回退 request origin，反向代理易产生错误 issuer/链接 | 启用 OAuth/MCP 时启动校验/告警；文档明确 HTTPS 与代理头要求；健康检查暴露当前 issuer |
| P2-5 | 缺少 OAuth/MCP metrics 与按客户端审计；代理日志可能记录 `code=`/`access_token=` | 增加指标、审计维度、日志脱敏与敏感端点限流告警 |
| P2-6 | 迁移/命名不一致：单流 v62 与上游拆分迁移存在未来合并重编号问题；`oauth_clients` TEXT 主键偏离资源表约定；`OAuthRepo.revoke_refresh` 未使用；`AppAccessExchangeOut` 注释仍写 always app；`apps_portal_links` 与上游 `auth_challenges` 分叉 | 合并上游前重编号/桥接；清理未用方法与过时注释；统一表约定；同步 API/OpenAPI 文档 |

### 建议修复顺序

1. **P0-1 → P0-2 → P0-3 → P0-4**：协议正确性、令牌失效、DCR/授权页安全与登录可用性；
2. **P1-1 → P1-2 → P1-3 → P1-4**：路由级 scope/resource 校验、MCP 身份审计、portal 最小权限、令牌管理；
3. **P1-5 → P1-6 → P2**：清理/缓存/工具补齐/观测与迁移治理。

---

## 13. 兼容性与演进

### 13.1 与上游分支的差异

- 上游新主线使用 `migrations/`（上游核心）+ `octopos_migrations/`（OctopOS 定制）双流与独立 `_extension_schema` 命名空间；当前分支是单流 `_schema_version`，因此新增迁移编号为 v61/v62。
- 上游认证体系有 `purpose`（access/oauth/agent）及 `password_version`/`mfa_version`、`auth_challenges`；当前分支只有 `scope` 模型，因此 OAuth token 使用 `scope="oauth"`，portal 链接使用独立 `apps_portal_links` 表。
- 后续合并上游时需处理迁移编号重排/桥接，并将本设计中的适配差异（尤其是密码版本、MFA、`auth_challenges`）重新对齐。

### 13.2 扩展点

- **新增 OAuth 作用域/工具**：在 `protocol.py` 的 `TOOL_SPECS` 与 `TOOL_SCOPES` 增加条目，或扩展 `REUSED_TOOLS` 映射；新增 scope 时同步 `oauth/service.py` 的 `SUPPORTED_SCOPES`、授权页标签和测试。
- **新增 MCP 资源**：建议同时实现路由能力注册表与 `aud`/`resource` 校验，不要继续扩大 `OAUTH_RESOURCE_PREFIXES` 前缀。
- **新增 WorkBuddy 回调域名**：更新 `src/octop/infra/oauth/service.py` 的 `ALLOWED_REDIRECT_HOSTS`，或升级为管理员可配置白名单。
- **令牌管理**：在 `oauth_refresh_tokens` 上按 `(user_id, client_id)` 聚合即可构建“已授权连接”页；需要长期 API 令牌时新增 PAT 表，复用统一 token 校验层。

---

## 14. 代码落点清单

### 后端新增

- `src/octop/api/routers/oauth_server.py`
- `src/octop/api/routers/miniapp_mcp.py`
- `src/octop/infra/oauth/__init__.py`、`src/octop/infra/oauth/service.py`
- `src/octop/infra/miniapp_mcp/__init__.py`、`protocol.py`、`service.py`
- `src/octop/infra/auth/oauth_access.py`、`portal_links.py`
- `src/octop/infra/db/repos/oauth.py`、`apps_portal_links.py`
- `src/octop/infra/db/migrations/061_oauth_server.{sql,pg.sql}`
- `src/octop/infra/db/migrations/062_apps_portal_links.{sql,pg.sql}`
- `tests/integration/test_oauth_server.py`、`tests/integration/test_miniapp_mcp.py`

### 后端修改

- `src/octop/api/app.py`：挂载 `oauth_server.router`（根路径）与 `miniapp_mcp.router`（`/api`）
- `src/octop/api/deps.py`：JWT 豁免路径、apps scope 白名单、oauth scope 边界、滑动续期排除
- `src/octop/api/routers/app_access_link.py`：portal preview/exchange 端点
- `src/octop/infra/apps/service.py`：允许 `miniapp_mcp` 访问链接 origin
- `src/octop/infra/db/migrate.py`：v61/v62 helper、启动修复
- `src/octop/infra/db/services.py`：`oauth_repo`、`apps_portal_link_repo`
- `src/octop/api/openapi_meta.py`：`miniapp-mcp`、`oauth` 标签
- `tests/unit/api/test_token_scopes.py`、`tests/unit/db/*`、`tests/unit/backup/test_system_archive.py`

### 前端修改

- `dashboard/src/api/request.ts`、`dashboard/src/api/index.ts`
- `dashboard/src/api/modules/auth.ts`
- `dashboard/src/pages/Login/AppAccessComplete.tsx`、`AppAccessComplete.test.tsx`
- `dashboard/src/App.tsx`
- `dashboard/src/layouts/MainLayout/index.tsx`
- `dashboard/src/pages/Apps/Detail.tsx`
