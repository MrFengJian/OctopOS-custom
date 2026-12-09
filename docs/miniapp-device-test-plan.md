# MiniApp 真机测试方案

> 快照：2026-12-09，分支 `feature/interior-design-miniapp`，schema **v56**。
>
> 范围：MiniApp 在 PC / iPhone / Android / 平板 / IM WebView / 公开链接上的真机验收，重点覆盖 render tier、3D-lite、artifact、回退、安全与性能。
>
> 关系：本文是 [MiniApp 引擎升级方案与落地计划](./miniapp-engine-upgrade-plan.md) §9 的执行 runbook；Gate 1 的验收口径见 [MiniApp 平台蓝图 §6](./miniapp-blueprint.md#6-统一路线图)；当前实现以 [MiniApp 功能与架构现状](./miniapp-overview.md) 为准。
>
> 用法：先按 §2 跑通链路，再按 §3 矩阵与 §4 用例执行，记录到 §8 表格；§6 是是否进入下一阶段的判定标准。

---

## 0. 结论摘要

- **先测一条垂直链路，不铺全矩阵。** 先用 1 台 iPhone、1 台 Android 中端、1 台低端 Android 和 PC Chrome，验证「同一 MiniApp → 选档 → 3D → 回退 → 公开链接」。
- **核心不是「能不能画 3D」，而是「失败时能不能优雅回退」。** `webgl2 → svg2.5d → html2d` 每一档都不能白屏。
- **公开链接只读**；写数据、AI 任务、事件和 3D 全交互要在登录态 Dashboard 测。
- **真机负责 GPU、内存、发热、WebView 差异和 WebGPU**；Playwright/SwiftShader 只做冒烟，不作为性能结论。
- **测试应用建议分两种**：引擎 smoke（专用极小应用）测选档/回退；装修端到端（专家建全表）测真实场景。

---

## 1. 测试拓扑

```
手机 / 平板 / PC
   │  Wi-Fi 或 HTTPS
   ▼
Octop 服务（bind_host=0.0.0.0，public_base_url 指向可达地址）
   ├─ Dashboard（登录态，全功能）
   ├─ /p/{token}（公开链接，只读，无 JWT）
   ├─ /api/apps/{id}/artifacts（签名下载 / ACL）
   └─ geometry 内核 :8848（仅装修诊断需要）
```

要点：

- 手机和服务器在同一 Wi-Fi 时，用 `http://<LAN-IP>:8088`；访客网络/AP 隔离会挡住。
- 公网/IM 场景必须用 **外部可达 HTTPS**；`public_base_url` 要写成外部地址。
- 公开链接是 bearer token 语义；测试链接用短 TTL，测完撤销。

---

## 2. 五分钟跑通

### 2.1 服务端

默认 `bind_host` 是 `127.0.0.1`，手机连不上。前台测试：

```bash
uv run octop run --host 0.0.0.0 --port 8088
```

或在 `config.json` 写：

```json
{
  "bind_host": "0.0.0.0",
  "port": 8088,
  "public_base_url": "http://192.168.1.20:8088"
}
```

检查：

```bash
ip -4 addr | grep inet        # 找局域网 IP
ss -ltnp | grep 8088           # 确认监听
```

> 仅限可信局域网。公网必须加 TLS/反代，不要把 `0.0.0.0:8088` 裸奔到互联网。

### 2.2 测试应用

#### 路线 A：引擎 smoke（推荐先做）

让 Agent 创建一个专用 MiniApp：

> 创建一个真机 3D smoke MiniApp：全屏 canvas，一个按钮调 `octopApp.engine.mount` 渲染 3 个盒子；render profile 用 `webgl2` 优先、`svg2.5d` 回退；不依赖任何外部资源。

这个应用不依赖装修表，最适合验证：

- `octopApp.device` / `render.tier()` 是否正确；
- 引擎是否注入；
- 回退、context loss、resize、dispose 是否正常。

#### 路线 B：装修端到端

用装修专家创建完整应用。注意：**系统模板 `interior-plan` 只带主表**，还需要 `rooms` / `diagnostics` / `bom` / `operations` 四张辅助表；列定义必须逐字照抄，见：

`src/octop/infra/agents/experts/library/interior-design/skills/mini-app-delivery/SKILL.md:20-57`

要点：

- 模板默认 render profile 是 `svg2.5d`，**3D 按钮需要 `webgl2` 档才会注入引擎**。
- 辅助表为空或 `public_visible=false` 时，公开链接会提示「读不到 rooms/diagnostics/bom」；测试公开页前先设置可见性。
- 装修「校验」依赖 geometry 内核 `:8848`；3D 视图本身不依赖它。

### 2.3 把 render profile 改成 3D

二选一：

- 对话里让 Agent 调 `app_set_render`；
- 或 `PATCH /api/apps/{app_id}`：

```json
{
  "render": {
    "default": "webgl2",
    "tiers": ["html2d", "svg2.5d", "webgl2"],
    "fallback": "svg2.5d",
    "quality": { "mobile": "medium", "desktop": "high" }
  }
}
```

确认应用详情返回的 `render.default` 是 `webgl2`，再打开页面点「3D」。

### 2.4 发布公开链接

App 详情 → 公开链接 → 创建；或（`$HOST` / `$TOKEN` / `$APP_ID` 替换成你的环境，应用创建见 §2.2）：

```bash
curl -s -X POST "$HOST/api/apps/$APP_ID/publication" \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"ttl_days":7}'
```

返回的 `url` 若以 `/p/` 开头，补上 `http://<LAN-IP>:8088`。本机生成二维码：

```bash
qrencode -t ansiutf8 'http://192.168.1.20:8088/p/<token>'
```

不要把带 token 的链接发到在线二维码网站。

### 2.5 登录态入口

公开链接只读，不能写数据、不能跑 AI 任务、不能收事件。需要测这些时：

1. 手机浏览器打开 `http://<LAN-IP>:8088`；
2. 正常登录 Dashboard；
3. 打开同一个应用，走完整宿主桥。

### 2.6 几何内核（仅装修诊断）

```bash
uv run python -m octop.infra.design --host 127.0.0.1 --port 8848
curl -fsS http://127.0.0.1:8848/health
```

页面通过服务端调用 `127.0.0.1:8848`，不需要手机直连。公开链接只读缓存，不发起 live 调用。

---

## 3. 设备矩阵

| 类别 | 设备/浏览器 | 必测 |
|---|---|---|
| PC | Chrome / Edge / Safari / Firefox | WebGL2、WebGPU、3D 交互、DevTools 性能 |
| iPhone | iOS Safari / WKWebView | 安全区、旋转、触摸、内存、3D 回退 |
| Android 中端 | Chrome / WebView | WebGL2、30fps、键盘、旋转 |
| Android 低端 | 2–4GB 内存机 | 低端回退、context loss、发热 |
| 平板 | iPad / Android tablet | 布局、DPR、触摸、横屏 |
| IM WebView | 微信 / 飞书 / 钉钉 | 公开链接、2D/2.5D 回退、分享卡片 |
| 公开链接 | 移动浏览器 | 无 JWT、只读、CSP、资产 ACL |
| 桌面壳 / Board | 若启用 | 窗口 resize、多应用 WebGL 上下文预算 |

首轮最少：**PC Chrome + iPhone Safari + Android 中端 Chrome + 低端 Android**。

---

## 4. 测试用例

### 4.1 选档与回退

| 用例 | 操作 | 通过标准 |
|---|---|---|
| WebGL2 可用 | 打开应用，控制台执行 `octopApp.render.tier()`，点「3D」 | 返回 `webgl2`；canvas 出现并渲染 |
| WebGL2 不可用 | 低端机 / Chrome `--disable-webgl` / 关闭 WebGL | 回退 `svg2.5d` 或 `html2d`；提示「已回退 2.5D」；不白屏 |
| `navigator.gpu` 存在但无 adapter | 在支持 WebGPU 的浏览器上测实际 mount | 不能卡死在 `webgpu`；应回退 `webgl2` 或 `svg2.5d` |
| 引擎缺失 | iframe 控制台设 `window.__OCTOP_ENGINE__ = null`，点「3D」 | 显示不可用提示并回退 2.5D，不抛未捕获异常 |
| context loss | 对 `#three` 调 `WEBGL_lose_context.loseContext()` | 不崩溃；能回退或恢复；2.5D 仍可用 |
| 多应用 Board | 同时打开 4–6 个 3D 应用 | 不超浏览器 WebGL 上下文上限；无黑屏 |

### 4.2 3D 与资产

| 用例 | 通过标准 |
|---|---|
| 墙体/门窗洞口/家具盒体 | 几何正确，门窗洞口不穿帮；层高生效 |
| orbit / zoom / pan / pick | 触摸和鼠标都能操作；选中高亮正确 |
| 平面图 → 2.5D → 3D → 平面图 | 反复切换不泄漏 canvas/context；`dispose` 生效 |
| GLB artifact 加载 | `octopApp.assets.load` 有进度/取消/超时；签名 URL 生效 |
| 未授权 artifact | 403/404；不泄露元数据；公开链接只读 `public_link` artifact |
| 大 GLB / 弱网 | 失败/超时有明确错误；不白屏；可重试 |
| resize / 旋转 | canvas 尺寸和 DPR 正确；不拉伸、不模糊 |

### 4.3 移动布局与数据

| 用例 | 通过标准 |
|---|---|
| 320 / 375 / 390 / 414 / 768 宽度 | 不横向溢出；按钮可点；表格可滚动 |
| 竖屏 / 横屏 / 刘海安全区 | 不遮挡标题和底部操作；`device.safeArea` 合理 |
| 软键盘弹出 | 输入框不被遮挡；页面可滚动 |
| `listRows` / `updateRow` / `updateRows` / `deleteRow` | 页面写入成功；CAS 409 有提示 |
| 5 秒 `data_version` 刷新 | 另一端改数据后 5 秒内可见；不可见时暂停轮询 |
| 公开链接只读 | 写方法被拒；`row_scope=user` 表不出现；PII 脱敏 |

### 4.4 安全

| 用例 | 通过标准 |
|---|---|
| 公开链接无 JWT | 页面拿不到凭证；写接口 401/403 |
| 页面无网络 | `fetch` / `WebSocket` / `EventSource` 被 CSP 拦；`connect-src 'none'` |
| 导航/嵌入逃逸 | `iframe` / `location` / `window.open` 被拦；无 `allow-same-origin` |
| CSP 不倒退 | 无 `worker-src`、无 `wasm-unsafe-eval`、无 `allow-same-origin` |
| artifact IDOR / PII | 未授权 artifact 403；行级 PII 不泄露 |
| 公开服务 | 只读缓存；不发起 live 外部调用 |

### 4.5 性能与稳定性

| 用例 | 通过标准 |
|---|---|
| 首帧 | 点击 3D 到 canvas 首帧有记录；卡顿可定位 |
| FPS | PC 60fps、移动中端 30fps；p95 不掉到不可用 |
| 内存 | 10 分钟连续 orbit 内存稳定；无持续增长 |
| 前后台 / 锁屏 | 回来能恢复；不重复 mount；context 不丢 |
| 网络断开/恢复 | 页面不崩；资产加载失败有提示 |
| 低端机发热 | 30 分钟不崩、不严重掉帧；必要时回退 2.5D |
| 页面刷新 | 重新注入 SDK/引擎；无重复事件监听 |

### 4.6 Agent 闭环

| 用例 | 通过标准 |
|---|---|
| `app_validate_scene` | 拒绝外部 URI、超预算资产、非法节点 |
| `app_preview_scene` | 返回截图；与真机同场景基本一致 |
| Agent 迭代 | Agent 能根据截图/错误修改 scene；多轮后收敛 |
| 失败可解释 | 错误码/提示能让人和 Agent 定位问题 |

---

## 5. 调试与度量

### 5.1 真机调试入口

- **iPhone**：设置 → Safari → 高级 → 打开 Web Inspector；Mac Safari → 开发 → 选择 iPhone 页面/iframe。没有 Mac 可用 `ios-webkit-debug-proxy`，能力有限。
- **Android**：USB 调试 + `chrome://inspect`；`adb logcat` 看 WebView 日志；DevTools 选 iframe 上下文。
- **PC**：DevTools Performance / Rendering → Frame Rendering Stats；`chrome://gpu` 看 WebGL/WebGPU。
- **微信/飞书 WebView**：调试能力受限；优先看页面内提示、服务端日志和公开链接返回。

### 5.2 查看档位与设备信息

在 iframe 的 JS 上下文执行：

```js
JSON.stringify({
  tier: octopApp.render.tier(),
  device: octopApp.device
}, null, 2)
```

重点看：

- `device.gpu.webgl2` / `device.gpu.webgpu`
- `device.renderTier` / `device.quality`
- `device.platform` / `device.layout` / `device.input`
- `device.safeArea` / `device.dpr`

### 5.3 强制回退 / context loss

- Chrome 启动参数 `--disable-webgl`，或 `chrome://flags` 禁用 WebGL；低端机直接测。
- 在 3D canvas 上下文里（以装修模板 `#three` 为例；smoke 应用换成你的 canvas id）：

```js
const gl = document.querySelector('#three').getContext('webgl2');
gl.getExtension('WEBGL_lose_context').loseContext();
```

确认提示回退、2.5D 仍可用、无未捕获异常。

### 5.4 FPS / 首帧 / 内存

FPS 采样：

```js
let n = 0, t0 = performance.now();
(function tick(t) {
  n++;
  if (t - t0 < 5000) requestAnimationFrame(tick);
  else console.log('fps', n / ((t - t0) / 1000));
})(t0);
```

首帧：在点击 3D 前记 `performance.now()`，canvas 首次可见时再记一次；或用 DevTools Performance 录屏。

内存：

- Chrome DevTools → Memory；
- Android Studio Profiler；
- Xcode Instruments（Allocations / Leaks）。

网络：DevTools 节流到 3G/4G；记录公开链接首屏和 GLB 加载时间。

---

## 6. Gate 1 通过标准

| 项 | 通过标准 |
|---|---|
| 档位 | 支持 WebGL2 时 `webgl2`；不支持时 `svg2.5d`/`html2d`；不误选 `webgpu` |
| 回退 | 引擎失败 / context loss / WebGL 禁用时 2 秒内回退，不白屏 |
| 性能 | PC 60fps、移动中端 30fps；低端可接受降级 |
| 公开链接 | 与 Dashboard 同一 SDK/方法表；只读、无 JWT、无网络 |
| 安全 | CSP 不倒退；无新增 Worker/WASM/allow-same-origin |
| Agent | `app_preview_scene` 截图与真机一致，Agent 能迭代 |
| 稳定性 | 10 分钟连续运行内存稳定；多应用 Board 不超上下文预算 |
| 证据 | 设备矩阵、录屏、首帧/FPS/内存数据、console 日志、失败截图 |

**未通过时不要进入 Phase 2。** 先修回退、档位或安全缺口，再补设备矩阵。

---

## 7. 常见坑

| 现象 | 原因 | 处理 |
|---|---|---|
| 点 3D 没反应 / 提示不可用 | 模板默认 `svg2.5d`，引擎未注入 | 把 render profile 改成 `webgl2` |
| 手机打不开链接 | `bind_host=127.0.0.1`；防火墙；AP 隔离 | `--host 0.0.0.0`；开放端口；换 Wi-Fi |
| 公开链接是相对路径 | `public_base_url` 为空 | 配置为手机可达的绝对地址 |
| WebGPU 不可用 | LAN HTTP 非 secure context；无 adapter | 用 HTTPS/localhost；测实际 mount，不只看 `navigator.gpu` |
| 微信分享卡片没图 | 抓不到局域网/HTTP；缓存 | 外部可达 HTTPS；换 `?v=N` 或旋转换 token |
| 公开页读不到辅助表 | `rooms/diagnostics/bom` 为空或不可见 | 让专家补表；设置公开/成员可见 |
| 公开页不能写 | 公开链接只读 | 写入/AI 任务改用登录态 Dashboard |
| 公开 artifact 404 | artifact 未标 `public_link` | 在应用详情设为公开 |
| 装修校验失败 | geometry 内核 8848 未启动 | `python -m octop.infra.design --port 8848`；查 `/health` |
| iOS 低内存崩溃 / Android context loss | 设备 GPU/内存限制 | 优先 2.5D 回退；限制 canvas 尺寸和上下文数量 |
| Board 多应用黑屏 | 浏览器 WebGL 上下文上限 | 减少并发 3D 应用；隐藏时 dispose |

---

## 8. 测试记录表

### 8.1 设备记录

| 日期 | 设备/OS/浏览器 | 入口 | 网络 | tier | 3D | 回退 | 首帧 ms | FPS p95 | 内存 MB | 结果 | 备注 |
|---|---|---|---|---|---:|---:|---:|---:|---:|---|---|
| | | Dashboard / `/p/` / IM | Wi-Fi / 4G | | ✅/❌ | ✅/❌ | | | | PASS/FAIL | |

### 8.2 缺陷记录

| ID | 设备 | 用例 | 现象 | 日志/截图 | 结论 |
|---|---|---|---|---|---|
| | | | | | 待修 / 可接受 / 不修复 |

建议把截图、录屏、console 日志按 `device-YYYYMMDD-<case>/` 归档，和 Gate 1 结论放在一起。

### 8.3 2026-12-05 执行记录

| 范围 | 结果 | 证据/备注 |
|---|---|---|
| 自动回归 | PASS | MiniApp Vitest 86（含 `sdk` 24、`engineRuntime` 1、`renderTier` 8）；后端 MiniApp 回归 617 passed |
| 本地公开链接（Chromium 390×844） | PASS | `tier=webgl2`；3D 正常；context loss 回退 2.5D；无 404 |
| 本地 Dashboard（Chromium 1440×900） | PASS | `tier=webgl2`；3D 正常；禁用 WebGL 后 `tier=svg2.5d` |
| 公网 HTTPS 8443 公开链接 | PASS | 证书有效、`secure context=true`、`tier=webgl2`、3D 正常 |
| 公网 HTTPS 8443 Dashboard | PASS | 首次加载约 9.5s；`tier=webgl2`、3D 正常 |
| Android 浏览器 | PASS（用户口述） | 公开链接页面正常；**3D 完全支持**；待补机型/系统版本/截图 |
| 微信 WebView | PASS（用户口述） | 公开链接页面正常；3D 是否走 WebGL2 或回退待确认 |
| macOS | PASS（用户口述） | **Safari + Chrome，3D 均通过**；待补系统版本/截图 |

> 测试实例已于 2026-12-06 停止并清理；8443 公网链接失效，生产 443 未动。
| 数据编辑 / 3D 刷新 | PASS（用户口述） | `F-001` 宽度 2000→1200（version 1→2）；手机端看到变化 |
| 并发 CAS | PASS | 用旧 `expected_version=1` 改版本 2 的行返回 409 `APP_CONFLICT`，数据未变 |
| 新增记录 | PASS（用户口述） | `F-002` 双人床；`main` 8 条，摘要「元素 8 个 · 家具 2」；用户确认在 3D 看到新增物 |

### 8.4 本次修复

| 问题 | 修复 | 验证 |
|---|---|---|
| WebGL2 不可用时跳过 `svg2.5d` 直接选 `html2d` | `renderTier.ts` 与 `app_sdk.js` 的 `chooseTier` 改为优先使用声明的 fallback | `renderTier` 8 tests；本地/公网禁用 WebGL 后 `tier=svg2.5d` |
| context loss 后 canvas 空白、页面仍显示 3D | `engine_runtime.js` 派发 `octop:engine-context-lost`；装修页监听并回退 2.5D | Playwright `WEBGL_lose_context` → 标题变 2.5D、提示「WebGL 上下文丢失」 |
| `app_sdk.js` 的 2.5D 回退缺少回归 | `sdk.test.ts` 执行 `APP_SDK`，模拟无 WebGL2 的设备 | 24 tests；`tier=svg2.5d` |
| `engine_runtime.js` 的 context-loss 缺少回归 | `engineRuntime.test.ts` 用 THREE stub 触发 `webglcontextlost` | 1 test；断言事件 detail 与 `preventDefault` |

### 8.5 Gate 1 结论（2026-12-06）

- **功能**：Android 浏览器 3D、微信 WebView、macOS Safari/Chrome 3D、公开链接、Dashboard、数据编辑/刷新、CAS、新增记录、context loss 均通过。
- **性能**：真机 FPS/首帧未量化；本地 Chromium 只验证功能，不作为性能结论。
- **未覆盖**：iPhone Safari、真实低端机回退（本地禁用 WebGL 已覆盖）。
- **结论**：功能 Gate 通过；性能与 iOS/低端机作为已知缺口，建议进入 Phase 2 前补测。

---

## 9. 自动化与参考

### 9.1 先跑自动化回归

```bash
uv run pytest tests/integration/test_miniapp_sandbox.py tests/integration/test_interior_plan_page.py -q
uv run pytest tests/unit/apps -q
cd dashboard && npx vitest run src/components/MiniAppFrame
cd dashboard && npx tsc -b
```

Playwright 没装 Chromium 时：

```bash
uv run playwright install chromium
```

自动化覆盖沙箱、页面回归、scene 预览和 SwiftShader 冒烟；**不能替代真机 GPU/内存/发热/WebView 结论**。

### 9.2 参考

- 引擎计划 §9 验证与测试：`docs/miniapp-engine-upgrade-plan.md:579`
- MiniApp HTML 契约、CSP、沙箱：`docs/miniapp-overview.md:464`
- render tier 检测：`dashboard/src/components/MiniAppFrame/renderTier.ts`
- 宿主 3D runtime：`src/octop/infra/apps/engine_runtime.js`
- scene 截图：`src/octop/infra/apps/scene_preview.py`
- 装修应用交付与表结构：`src/octop/infra/agents/experts/library/interior-design/skills/mini-app-delivery/SKILL.md`
- 沙箱回归：`tests/integration/test_miniapp_sandbox.py`
- 装修页回归：`tests/integration/test_interior_plan_page.py`
