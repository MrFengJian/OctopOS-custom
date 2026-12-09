# MiniApp 引擎升级方案与落地计划

> 快照：2026-12-09，分支 `feature/interior-design-miniapp`，schema **v56**。
>
> 范围：同一个 MiniApp 在 PC / 移动 / IM / 公开链接上的渲染升级，含 2D / 2.5D / 3D、宿主引擎运行时、资产管线、安全与分阶段落地。
>
> 关系：产品边界以 [MiniApp 产品定位与路线图](./miniapp-product-plan.md) 为准；当前能力以 [MiniApp 功能与架构现状](./miniapp-overview.md) 为准；装修场景见 [对话式装修设计 MiniApp](./interior-design-miniapp-plan.md)；几何内核见 [几何内核运行态](./geometry-kernel-runtime.md)。本文是**跨端渲染与 3D 引擎细节的唯一来源**；[MiniApp 平台蓝图](./miniapp-blueprint.md) 与 [MiniApp 功能与架构（完整版）](./miniapp-architecture.md) 只保留摘要和链接，避免三处并行维护。
>
> **状态**：P0 ✅ 已落地；P1 ◐ 大部分落地（Form B 评估、设备矩阵/性能签收待做）；P2/P3 ⛔ 未开始。以当前工作区代码与 [`miniapp-overview.md`](./miniapp-overview.md) 的 2026-12-05 增量为准。

---

## 0. 结论摘要

现在缺的不是“某个 3D 引擎”，而是**分层运行时**：

1. **App Contract 不变**：同一份 schema / actions / events / artifacts，在 PC 和移动上是同一个应用。
2. **宿主提供引擎**：Three.js / WebGL2 作为默认 3D 档，WebGPU 作为高端档，2D / 2.5D 永远保底。不要把 Three.js 写进应用的 2MB HTML——装修文档已经验证过塞不下（[`interior-design-miniapp-plan.md:156`](./interior-design-miniapp-plan.md)）；宿主注入 runtime 不属于应用 HTML，不占写入期预算。
3. **资产走 Artifact Service**：GLB / 视频 / 报告通过 artifact / asset 服务加载，不进 2MB HTML，不走远程 URL；KTX2 等压缩资产在 P2 引入。
4. **manifest 声明 render profile**：应用可声明 `html2d` / `css3d` / `svg2.5d` / `webgl2` / `webgpu`；`native3d` / `stream` 由宿主环境启用；宿主按设备能力选档、降级。
5. **重 3D 走逃生舱**：服务端 3D 作业、原生引擎或云渲染只作为扩展，不进入 MiniApp 核心运行时。

默认技术组合：**Three.js + WebGL2**；高端 **WebGPU**；物理 **Rapier（宿主 Worker / WASM）**；资产 **P1 未压缩 GLB + PNG/JPEG，P2 再引入 Draco/Meshopt/KTX2/Basis**；Babylon.js 作为可选高级 runtime；Unity/Godot/云渲染只用于确实需要原生级 3D 的扩展应用。

---

## 1. 背景与现状

### 1.1 当前运行时

- 应用界面是**一个自包含 HTML**，运行在 `sandbox="allow-scripts"` 的 opaque-origin iframe 中（`dashboard/src/components/MiniAppFrame/index.tsx:542`）。
- 页面没有 JWT、没有网络，所有读写经 `window.octopApp` → postMessage → 宿主桥（`dashboard/src/components/MiniAppFrame/sdk.ts:98`）。
- HTML 上限 2MB（`src/octop/infra/apps/models.py` 的 `MAX_HTML_BYTES`）；素材只收 PNG/JPEG/GIF/WebP，单文件 5MB（`src/octop/infra/apps/service.py:199-223`）。
- 生效 CSP：`default-src 'none'; script-src 'unsafe-inline'; connect-src 'none'; …`（`dashboard/src/components/MiniAppFrame/appCsp.ts:16`）。
- 实时刷新靠宿主每 5 秒轮询 `data_version`（`dashboard/src/components/MiniAppFrame/useMiniAppDataVersion.ts:7`）。
- 宿主有 Dashboard、对话侧栏、Board、桌面窗口、公开链接、IM 链接等多种形态。

### 1.2 硬约束

| 约束 | 现状 | 对 3D/跨端的影响 |
|---|---|---|
| 单文件 HTML ≤2MB | 所有 CSS/JS 内联 | Three.js 压缩后约 600KB，占掉大半预算，不能每应用自带 |
| 无外部脚本/网络 | 写入时拒绝 `<script src>`；CSP `connect-src 'none'` | 不能 CDN 加载引擎，也不能远程拉 GLB/贴图 |
| 无 Worker / WASM | `worker-src` 未声明，回退到 `script-src`；`script-src` 只有 `'unsafe-inline'`，没有可加载的 URL source，Worker 仍被拦；无 `wasm-unsafe-eval` | 物理、Draco/KTX2 解码、复杂计算受限 |
| 素材仅图片 | `assets/` 只允许图片 | 不能存 GLB、KTX2、音频、视频 |
| 无设备/视口 API | 页面拿不到 DPR、safe-area、GPU、输入类型 | 同一份 HTML 难以适配 PC / 移动 |
| 同 renderer process | srcdoc iframe 与 Dashboard 同进程 | 3D/死循环可能卡死宿主（[`miniapp-overview.md`](./miniapp-overview.md) §3.7） |
| 3D 作业未落地 | 装修文档 `POST /jobs` 仍为待实现（[`interior-design-miniapp-plan.md:297`](./interior-design-miniapp-plan.md)） | 重 3D 渲染没有异步通道 |

### 1.3 为什么现在升级

- **跨端**：同一应用已经同时出现在 PC Dashboard、桌面窗口、移动公开链接和 IM WebView；当前只有响应式 CSS，没有运行时档位。
- **装修场景**：页面已经有 SVG 平面图 + 自绘 2.5D（[`interior-design-miniapp-plan.md:404`](./interior-design-miniapp-plan.md)），下一步需要 3D 视图；但 Three.js 不能写进应用的 2MB HTML。
- **AI-native**：Agent 需要能生成、预览、验证 3D 场景；没有宿主 runtime 和资产管线，Agent 只能写 2D HTML。
- **产物化**：用户要上传模型/图片/视频，也要拿到生成的渲染图/视频；3D 资产必须和 Artifact Service 打通。

---

## 2. 目标与非目标

### 2.1 目标

| 目标 | 验收口径 |
|---|---|
| 同一 App Contract 跨端 | 同一应用在 PC / 移动 / 公开链接上读写同一份表；差异只在 render profile |
| 分层渲染 | `html2d` / `svg2.5d` / `webgl2` / `webgpu` 可独立选择、可降级 |
| 3D 可用 | PC 60fps、移动 30fps 的典型装修/数据 3D 场景；低端回退 2D（应用若有自绘 2.5D 视图则优先） |
| 引擎不占应用预算 | 引擎由宿主注入，不写进 2MB HTML；按需执行/隐藏释放由宿主处理（跨 iframe 的源码缓存依赖宿主构建产物） |
| 资产可管 | GLB/视频/报告有元数据、ACL、校验、配额、签名访问；KTX2 在 P2 纳入 |
| Agent 可生成 3D | 声明式 `scene.json` + 校验 + 截图预览；命令式 API 作为逃生舱 |
| 安全不倒退 | 不加 `allow-same-origin`；不开放远程任意资产；页面仍无 JWT、无 raw network |

### 2.2 非目标

- 不做“每应用自带引擎/每应用原生二进制”。
- 不把 MiniApp 核心迁到 Unity/Godot/Flutter；它们是重 3D 的逃生舱。
- 不开放任意远程 3D 资产 URL；不开放页面任意网络。
- 不在浏览器里跑重 CSG、路径追踪、CAD 内核；这些走服务端作业。
- 不替代 2D/2.5D；3D 是可选档位，不是所有应用的默认。
- 不做多页应用、BI 钻取、逐帧剪辑；沿用 [`miniapp-product-plan.md:32`](./miniapp-product-plan.md) 的非目标。

---

## 3. 总体架构

### 3.1 分层

```
                    ┌──────────────────────────────┐
                    │        App Contract           │
                    │ schema / actions / events /   │
                    │ artifacts / render profile    │
                    └──────────────┬───────────────┘
                                   │
          ┌────────────────────────┴────────────────────────┐
          │                                                 │
   Human Surface                                     Agent Surface
   HTML / 2D / 2.5D / 3D canvas                      app_* tools / preview
          │                                                 │
          └────────────────────────┬────────────────────────┘
                                   │
                    Host Runtime (trusted, versioned)
       SDK / input / viewport / device / asset loader
       render tiers: html2d → css3d → svg2.5d → webgl2 → webgpu
       optional: native3d / cloud stream
                                   │
                    Artifact / Asset Service
       GLB / 压缩资产（P2）/ video / report, signed + validated
```

### 3.2 渲染档位

| 档位 | 适用设备 | 能力 | 回退 |
|---|---|---|---|
| `html2d` | 所有 | 当前 HTML/CSS/SVG/Canvas2D | — |
| `css3d` | 所有 | 卡片翻转、层叠、简单透视，不引入引擎 | `html2d` |
| `svg2.5d` | 所有 | 轴测视图、剖切、房间/家具盒体 | `html2d` |
| `webgl2` | PC + 中高端移动 | Three.js/Babylon，GLB/PBR/动画 | `svg2.5d`（应用提供时）/ `html2d` |
| `webgpu` | PC + 高端移动 | 高画质、compute、后处理 | `webgl2` |
| `native3d` | 桌面/移动原生壳 | 原生引擎/原生 GPU | `webgl2` |
| `stream` | 低端设备/超大场景 | 宿主侧视频流（同源 `<video>` 或云渲染串流） | `html2d`（应用若有 2.5D 则优先） |

> `native3d` / `stream` 由宿主或原生壳实现，不进入应用可声明档位：应用 iframe 冻结了 `RTCPeerConnection`，CSP 又是 `connect-src 'none'`，页面内不能自己跑 WebRTC；同样也不直接持有原生引擎。

选择原则：

- **默认 2D**；manifest 声明 `webgl2` 才加载引擎。
- 宿主先做能力检测，再让应用请求档位；应用不能强开设备不支持的档。
- 任何档位都必须有**可读的 2D 回退**，不能白屏；应用若自带 `svg2.5d` 视图则优先使用，但宿主不能凭空生成 2.5D。
- `native3d` / `stream` 是逃生舱，不进入默认发布路径；manifest 的 `render.tiers` 只允许 `html2d` / `css3d` / `svg2.5d` / `webgl2` / `webgpu`。

### 3.3 Host Runtime

宿主在 app script 之前注入一个受信任、带版本的 runtime：

```js
octopApp.device = {
  platform: "pc" | "mobile" | "tablet",
  layout: "compact" | "regular" | "expanded",
  input: ["touch", "pointer", "keyboard"],
  dpr: 2,
  viewport: { width: 1280, height: 800 },
  safeArea: { top: 0, right: 0, bottom: 0, left: 0 },
  gpu: { webgl2: true, webgpu: false, maxTextureSize: 8192 },
  renderTier: "webgl2",
  quality: "medium"
};

octopApp.viewport.onResize(cb);
octopApp.viewport.onVisibility(cb);
octopApp.assets.load(artifactId, { onProgress });
octopApp.engine.mount(canvas, scene, { tier, quality });
octopApp.engine.THREE;      // 高级逃生舱
octopApp.engine.dispose();
```

要点：

- **注入方式**：与现有 `APP_SDK` 一样，由 `buildSrcDoc` / `build_app_doc` 在 app 脚本之前**内联注入**；不使用宿主 origin 的 `blob:`——iframe 是 opaque origin，读不到父页面创建的 blob URL。需要懒加载时，把源码放在不执行的 `<script type="text/plain">` 中，进入 3D 视图时再插入内联 script，或直接重建 srcDoc。
- 引擎代码**不计入应用 HTML**（不占写入期 2MB 预算），但每个 iframe 仍会解析一份；进入 3D 视图才加载，隐藏/最小化释放 WebGL 上下文。
- 引擎版本由 manifest pin，宿主维护 allowlist 和兼容矩阵；只接受已打包/验证的版本，支持灰度、回滚；pin 到不支持版本时降级 `html2d` 并记审计。
- **宿主 Worker 位于宿主上下文，不在 iframe 内**：承担 WASM/物理/解码（Rapier、Draco、KTX2），页面通过 bridge 拿解码后的数据；页面不直接实例化任意 WASM，因此 iframe CSP 不需要开放 `wasm-unsafe-eval`。宿主 Worker 的解码产物契约要在 P2 写清楚，stock `GLTFLoader.parse()` 不能直接消费宿主 Worker 的解码结果。
- **SDK 单源**：页面 SDK 已收敛到 `src/octop/infra/apps/app_sdk.js`；Dashboard 通过 Vite `?raw` 引用，公开链接由 `app_sdk_source()` 读取同一文件。公开链接注入 `__OCTOP_PUBLIC__=true`，SDK 本地拒绝写/上传方法，只放行 `schema` / `tables` / `rows` / `asset` / `service`；CSP、注入顺序与方法表由 parity 测试守护。
- **分发**：引擎随 Dashboard 构建产物提供；公开链接由服务端同源静态路由加载后内联/转发，不依赖 CDN。P1 要明确 wheel、Dashboard bundle、公开链接三条路径的打包与缓存方式。

### 3.4 App Contract 扩展

App Contract（以及工作区 `manifest.json` 快照）增加：

```jsonc
{
  "render": {
    "default": "html2d",
    "tiers": ["html2d", "svg2.5d", "webgl2", "webgpu"],
    "fallback": "html2d",
    "engine": { "name": "three", "version": "0.180.0" },
    "quality": { "mobile": "medium", "desktop": "high" },
    "scene": "scene.json",
    "assets": ["scene.glb", "textures.png"]
  }
}
```

约定：

- `render.tiers` 是**声明**，不是强制；宿主可以降档。只允许 `html2d` / `css3d` / `svg2.5d` / `webgl2` / `webgpu`；`native3d` / `stream` 由宿主环境启用，应用不能声明。
- `engine.version` 必须是宿主 allowlist 中的真实版本（示例 `0.180.0`，实施时按打包版本替换），不是 `0.17x` 这类占位符。
- `assets` 是 artifact/asset id 或工作区相对路径；校验时解析，禁止远程 URL。
- 3D 不单独设高风险能力位；资产读取沿用 `asset.read`，写入沿用 `asset.write`。`quality` 在 Form A 下是**协作预算**，不是硬限制；公开链接/多应用场景要用档位白名单或 Form B（见 §5.2）。
- **持久化**：`render` 存 `light_apps.render_json`（或独立表），由 `AppView` / API 暴露给 Dashboard；`manifest.json` 只是工作区快照，不作为运行时事实源。迁移按 [AGENTS.md](../AGENTS.md) §7 成对新增，未发布版本折叠，不预占编号。
- `app_create` / `app_update` 接受 `render` 声明；服务端校验 tiers、fallback（必须是应用实际实现的视图，通常 `html2d`）、engine allowlist，并把结果写入备份/恢复。
- 旧应用没有 `render` 字段 = `html2d`，行为不变；`svg2.5d` 是应用自绘视图，不是宿主默认能力。

---

## 4. 跨端适配

### 4.1 宿主矩阵

| 宿主 | 输入 | 建议渲染档 | 备注 |
|---|---|---|---|
| PC 浏览器（Dashboard） | 鼠标/键盘/滚轮 | `webgl2` / `webgpu` | 大屏、多窗口、全屏 |
| 桌面壳（Electron/Tauri，后续） | 鼠标/键盘/手柄 | `webgpu` / `native3d` | 文件/相机/窗口管理 |
| 移动浏览器 / WKWebView | 触摸/手势/陀螺仪 | `webgl2` / `svg2.5d` | safe-area、虚拟键盘、相机 |
| Android WebView | 触摸 | `webgl2` / `svg2.5d` | 机型差异大，需降级 |
| IM WebView | 触摸 | `html2d` / `svg2.5d` | 不跑重 3D |
| 公开链接 | 触摸/鼠标 | `svg2.5d` 优先，`webgl2` 可选 | 无聊天，签名资产 |

### 4.2 设备 / 视口 / 输入

- `octopApp.device`：平台、布局档、输入类型、DPR、视口、safe-area、GPU 能力、当前 render tier、quality。
- 能力检测：宿主侧创建 WebGL2 上下文、尝试 `navigator.gpu.requestAdapter()`、读取 DPR/视口、`navigator.deviceMemory` / `hardwareConcurrency`、`Save-Data`、`prefers-reduced-motion`；**不以 UA 判断**。探测失败按 `html2d` 回退。
- `octopApp.viewport.onResize` / `onVisibility` / `onTheme` / `onLocale`。
- `octopApp.input`：pointer / touch / keyboard / gamepad / XR 统一事件。
- 布局档：`compact` / `regular` / `expanded`；触控目标 ≥44px；hover 不可用时提供点击替代。
- 移动：以 `octopApp.device.safeArea` 为主（iframe 内 `env(safe-area-inset-*)` 不保证反映设备缺口），配合 `dvh/svh`、虚拟键盘避让、横竖屏切换。
- PC：大屏、多窗口、全屏、鼠标滚轮/右键、键盘快捷键。
- WebGPU / WebXR 需要 secure context；部署在纯 HTTP 局域网时只应选择 WebGL2/2D，并逐项确认 iframe 的 Permissions-Policy（如 `webgpu`、`xr-spatial-tracking`）。

### 4.3 性能档位与降级

| 指标 | PC `webgl2` | 移动 `webgl2` | 低端回退 |
|---|---:|---:|---|
| 目标 FPS | 60 | 30 | 2.5D |
| 三角面 | ≤2M | ≤500k | — |
| Draw calls | ≤150 | ≤80 | — |
| 纹理内存 | ≤512MB | ≤128MB | — |
| 首次加载 | ≤3s | ≤5s | ≤2s |
| Frame time | ≤16ms | ≤33ms | — |

降级手段：动态分辨率、LOD、instancing、frustum culling、纹理压缩、阴影/后处理关闭、隐藏暂停、context loss 恢复。

---

## 5. 3D 技术方案

### 5.1 引擎选型

| 方案 | 跨端 | 3D 能力 | Agent 友好 | 沙箱/安全 | 建议 |
|---|---|---|---|---|---|
| **Three.js** | ✅ | ✅ 中高 | ✅ 生态大、示例多 | ✅ | **默认 3D 档** |
| **Babylon.js** | ✅ | ✅ 高（PBR/物理/GUI/XR） | ✅ | ✅ | 高级档，按需 |
| **PlayCanvas** | ✅ | ✅ 游戏向 | ◐ | ✅ | 可选 |
| **Unity / Godot** | ✅ 构建 | ✅✅ | ❌ 二进制/打包 | 复杂 | 仅重 3D 逃生舱 |
| **Flutter / RN** | ✅ | ◐ 靠插件 | ◐ | ◐ | 不适合 MiniApp 核心 |
| **云渲染/串流** | ✅ | ✅✅ | ◐ | ✅ | CAD/数字孪生，非默认 |

默认组合：

- 渲染：Three.js（WebGL2；WebGPU 可用时 `WebGPURenderer`）。
- 物理：Rapier（宿主 Worker/WASM）。
- 资产：P1 只支持**未压缩 GLB + PNG/JPEG 贴图**；P2 再引入 Draco/Meshopt/KTX2/Basis（宿主 Worker 解码或服务端转码）。
- 高级：Babylon.js 作为可选 runtime；P1/P2 不默认引入——第二套引擎会带来额外的包体、资产加载和兼容矩阵，有明确需求时再立项。
- 逃生舱：Unity/Godot/云渲染，作为扩展服务，不是 MiniApp 核心。

### 5.2 运行形态

**形态 A：iframe 内宿主 runtime（P1 默认）**

- 宿主把 Three.js runtime **内联注入** sandbox 文档；页面通过 `octopApp.engine` 使用。
- 优点：应用可写自定义 3D 代码；与现有 HTML 应用模型一致；改造集中在 `buildSrcDoc` / `build_app_doc`。
- 缺点：引擎代码在每个 iframe 解析；同 renderer process 风险仍在；quality cap 只能靠 runtime 在 app script 前包装 WebGL/canvas API，属于**协作预算**，应用自建上下文无法被可靠阻止。

**形态 B：宿主侧 3D surface（P1 末尾评估，P2 视结论落地）**

- 3D canvas 由宿主（React 层或独立同源文档）渲染，iframe 只提供 UI；页面通过 bridge 发送声明式 scene/命令。
- 优点：引擎在受信任宿主上下文，不需要放宽 iframe CSP；天然支持统一质量/资源控制，可配合独立 origin/进程隔离。
- 缺点：应用不能自由写 shader/自定义渲染；输入/合成/窗口管理更复杂。
- **P1 末尾评估内容**：用公开链接、多应用 Board、一个重 3D 场景做 Form B 原型，对比 Form A 的安全边界、GPU/上下文控制、输入合成、首屏/帧时间、公开链接 CSP 复杂度；输出「P2 是否切换/混合」的结论，不把原型直接当生产实现。

建议：P1 先做形态 A，保持应用自由度和交付速度；**P1 末尾必须完成 Form B 评估**，再决定 P2 是全面切换、混合（声明式 scene 走 B、逃生舱走 A）还是维持 A + 白名单。

### 5.3 资产管线

- 存储：复用 P0 的 Artifact/Media Service（`light_app_artifacts`），不进 HTML base64；工作区内容走 `HarnessAgent.workspace` / `BackendWorkspace`，对象存储复用 `infra/backend`，不要直接 `Path.read_text` / `write_text`。
- 格式：P1 只支持**未压缩 GLB + PNG/JPEG 贴图**；KTX2/Basis、Draco/Meshopt 放 P2，由宿主 Worker 解码或服务端转码，页面内不跑 WASM。
- 加载：`octopApp.assets.load(artifactId) -> ArrayBuffer`，页面用 `GLTFLoader.parse()`；分片/进度/取消。bridge 需要支持 ArrayBuffer/transferable、进度、取消和更长超时（当前是 JSON + 30s）。
- 校验：服务端校验。glTF Validator 官方是 JS/WASM，Python 后端需要 Node/JS sidecar，或 `pygltflib` + 容器/accessor 预算检查；拒绝外部 URI、解压炸弹、超大贴图。P1 至少做 GLB 容器/JSON chunk/accessor 预算校验。
- 优化：LOD、instancing、纹理压缩、缩略图/poster、内容哈希缓存。
- 安全：无远程 URL、无脚本、无超大贴图；artifact 读取必须走 `authorize()` + 表可见性/行级 PII（见 §7.2）；公开链接只给显式公开资产。
- 配额：P1 默认单 GLB ≤50MB、单应用 ≤500MB（部署可调，与现有 50MB 分片上传对齐）；超限返回 `APP_ASSET_TOO_LARGE`；3D 资产生成计入应用 owner 预算。
- 公开链接：复用现有 media proxy / 短时 token，不新增第四条资产链路；视频/大文件优先走 `POST .../media-token` + `GET .../media/{id}`（Range/206）。

### 5.4 场景契约

两种形态并存：

1. **声明式 `scene.json`**（推荐给 Agent 生成）：

```jsonc
{
  "version": 1,
  "camera": { "type": "orbit", "target": [0, 0, 0], "distance": 8000 },
  "lights": [{ "type": "ambient", "intensity": 0.6 }],
  "nodes": [
    {
      "id": "wall-1",
      "type": "mesh",
      "geometry": { "kind": "box", "size": [3600, 2800, 120] },
      "material": "wall",
      "transform": { "position": [0, 0, 0], "rotation": [0, 0, 0] }
    },
    {
      "id": "sofa-1",
      "type": "model",
      "asset": "artifact_sofa_glb",
      "transform": { "position": [1200, 0, 800], "rotation": [0, 90, 0] }
    }
  ],
  "interactions": [
    { "on": "click", "node": "sofa-1", "action": "select_row", "row_id": "element_sofa" }
  ],
  "bindings": [
    { "node": "wall-1", "row_id": "element_wall_1" }
  ]
}
```

- schema 校验、diff、patch、预览；服务端校验入口是 `app_validate_scene`，运行时也要用同一 schema 拒绝非法 scene，避免应用传入错误结构导致引擎崩溃。
- 存储：`scene.json` 是应用工作区文件，随版本/备份走；资产引用只能是 artifact id 或工作区相对路径，禁止远程 URL。
- 依赖：`interactions.action` 依赖尚未落地的 Action 层；P1 只允许现有 SDK 动作（如选中行、打开详情），不要提前承诺任意 action 名。
- 适合装修、产品配置、数字孪生、数据可视化。

2. **命令式 `octopApp.engine`**（逃生舱）：

- 暴露 `THREE` 或封装 API，允许自定义 shader/交互。
- 仍受 CSP、资产校验约束；GPU 预算是协作预算（见 §5.2）。
- 只对确实需要的应用开启；默认不鼓励 Agent 直接写 WebGL。

### 5.5 3D UI 与交互

- HTML 覆盖层做标签/表单/按钮；WebGL 只做场景。
- Raycasting 选中、高亮、测量、剖切、相机预设。
- 可访问性：2D 回退、键盘控制、文字描述、减少动态效果。
- 移动：触摸 orbit/pinch、陀螺仪、AR 可选；PC：鼠标键盘、高质量。
- 与数据绑定：3D 节点 ↔ 行 id；点击节点高亮诊断/打开详情。

### 5.6 异步 3D 作业

重 3D 不放在页面主线程：

- `POST /jobs` 属于**几何内核/扩展服务**的 REST 接口（见 [`interior-design-miniapp-plan.md:297`](./interior-design-miniapp-plan.md)，当前待实现），不是 Octop 平台路由。页面通过 extension service 调用，Agent 通过 MCP/工具；Octop 只负责 artifact 落库、ACL、配额和审计。
- 页面/Agent 轮询或订阅进度；产物写入 Artifact Service。
- 几何内核负责确定性几何/校验/算量；渲染服务负责图片/视频；页面只做实时预览。高质量效果图/视频优先复用现有 `media_generation`，不要新建第二套渲染服务。
- 装修场景：IR → 内核 → GLB / 渲染图；页面加载 GLB 做实时 3D，高质量效果图走异步作业/媒体生成。
- 若未来出现跨应用通用作业需求，再单独立项 `/api/apps/{app_id}/jobs`；不要与内核 `/jobs` 同名混用。

---

## 6. 安全与隔离

### 6.1 CSP 约束（保持现状）

| 指令 | 现状 | 目标 | 原因 |
|---|---|---|---|
| `script-src` | `'unsafe-inline'` | **保持 `'unsafe-inline'` 不变**；宿主 runtime 与 `APP_SDK` 一样内联注入（`buildSrcDoc` / `build_app_doc`）。不要用宿主 origin 的 `blob:`（opaque-origin iframe 读不到），也不要加 nonce/hash（CSP3 下会使 `'unsafe-inline'` 失效） | 注入受信任引擎，同时不破坏应用内联脚本 |
| `worker-src` | 未声明；按 CSP 回退到 `script-src` | 默认仍不开；宿主 Worker 在宿主上下文 | `script-src` 没有可加载的 URL source，Worker 仍被拦；WASM/物理/解码在宿主侧 |
| `wasm-unsafe-eval` | 无 | **不开放给 iframe** | 页面不直接实例化任意 WASM |
| `connect-src` | `'none'` | 保持 `'none'` | 资产仍走宿主 bridge，不走网络 |
| `img-src` / `media-src` | `data: blob:` + `media_paths` | 保持；继续用 `media_paths` 放行同源媒体前缀。blob URL 必须由 iframe 内创建，宿主 origin 的 blob 不可用 | 3D 贴图/视频预览 |
| `frame-src` | wrapper `'none'` | 保持 | 防止导航逃逸 |

补充：

- iframe `allow="fullscreen; gamepad; xr-spatial-tracking; autoplay"`；需要 WebGPU/WebXR 时逐项确认 Permissions-Policy 和 secure context；sandbox 可加 `allow-pointer-lock`，**绝不加 `allow-same-origin`**。
- 公开链接的 top-level host page 不受 iframe CSP 限制，可以 fetch 引擎/资产；wrapper/app 文档仍按上表执行。公开链接 `sandbox.py` 与 Dashboard 的 CSP、注入顺序、SDK 方法表必须一致；扩展现有 parity 测试。
- 资产校验：magic bytes、GLB 容器/accessor 预算、外部 URI 拒绝、解压炸弹上限；glTF Validator 的 Python 集成方案见 §5.3。
- GPU：最大贴图/几何/绘制调用、WebGL 上下文数量上限（浏览器通常约 16 个）、context loss 恢复、隐藏暂停。`quality` 在 Form A 是协作预算；要硬约束需 runtime 在 app script 前包装 WebGL/canvas API（不可配置），并限制 canvas 尺寸。
- 同 renderer process 仍是已知风险；帧时间 watchdog 只能发现异步长帧，同步死循环会卡同进程。P1 优先评估独立 origin/内容域；公开链接/多应用 Board 的 3D 用 Form B 或白名单。
- 如果未来确实要让页面内跑 Worker/WASM（例如极端自定义场景），必须单独立项做威胁建模，不要顺手放宽全局 CSP。

### 6.2 资源与审计

- 每应用/每用户 3D 资源配额：显存、三角面、贴图、加载时间、并发作业。
- WebGL 上下文预算：建议同时存活 ≤2–4 个（浏览器通常约 16 个上限）；Board/多窗口只给可见窗口挂载 3D，隐藏即释放。
- artifact 授权：读取必须经过 `authorize()` + 表可见性/行级 PII；公开链接只读显式公开 artifact。
- 指标：`light_app_render_tier_total`、`light_app_webgl_context_lost_total`、`light_app_asset_load_total`、`light_app_asset_load_failed_total`、`light_app_3d_job_total`、`light_app_frame_time_ms`。
- 审计：3D 资产上传/生成/公开、引擎版本、降级原因、context loss。

---

## 7. 关键接口与数据模型

### 7.1 SDK

```js
// 设备/视口
octopApp.device
octopApp.viewport.onResize(cb)
octopApp.viewport.onVisibility(cb)

// 资产
octopApp.assets.load(artifactId, { onProgress })
octopApp.assets.list({ kind: "model" })

// 3D
octopApp.engine.mount(canvas, sceneJson, { tier, quality })
octopApp.engine.THREE
octopApp.engine.dispose()

// 降级
octopApp.render.requestTier("webgl2")
octopApp.render.onTierChange(cb)
```

- `assets.load` 需要 bridge 支持 `ArrayBuffer` / transferable、进度事件、取消和更长超时；当前 bridge 是 JSON + 30s，P1 要扩展。
- 公开链接必须提供同一组 `device` / `assets` / `engine` 方法；不能只实现 Dashboard 一侧。

### 7.2 Artifact / Asset 元数据

建议新增 `light_app_artifacts`（或扩展现有 asset 注册表），至少包含：

| 字段 | 说明 |
|---|---|
| `id` | 整数 surrogate PK（按 AGENTS.md 资源表约定） |
| `artifact_id` | 稳定公开字符串 ID（ULID），不暴露存储路径 |
| `app_id` / `table_key` / `row_id` | 可挂行，也可独立（`table_key` 与 `light_app_tables` 一致） |
| `kind` | `model` / `texture` / `image` / `audio` / `video` / `report` / `file` |
| `name` / `mime` / `bytes` / `sha256` | 元数据 |
| `storage_path` | 工作区/对象存储路径 |
| `visibility` | `private` / `app` / `public_link` |
| `source` | `human_upload` / `agent_generated` / `task_output` / `kernel` / `service` |
| `metadata_json` | 三角面、贴图尺寸、时长、页数、LOD 等 |
| `created_by` / `agent_id` / `task_id` | 归因 |
| `expires_at` / `retention` | 生命周期 |

约定：

- **授权**：读取统一走 `infra/apps/access.py` 的 `authorize()` + 表 `member_visible` + 行级 PII；`app` 不等于所有成员可读；`public_link` 只对已发布公开链接可见。上传/删除按 `asset.write` + owner/role。
- **存储**：工作区内容走 `BackendWorkspace`；对象存储复用 `infra/backend`；不要直接操作 `~/.octop/agents/<id>/`。
- **复用 media proxy**：视频/大文件走 `POST .../media-token` + `GET .../media/{id}`（Range/206）；GLB 等需要 `ArrayBuffer` 的走 bridge，由宿主 fetch。不要新造签名/代理链路。
- **生命周期**：`expires_at` / `retention` 要有 GC 任务；配额单文件/单应用/单用户三层。
- **备份/导出**：元数据和显式公开资产默认包含；大 GLB 是否打包进 app backup 需要明确策略（建议元数据 + 可选文件，默认排除以避免 64MB 备份上限被占满）。
- **路由（P1）**：`POST /api/apps/{app_id}/artifacts`、`GET /api/apps/{app_id}/artifacts`、`GET /api/apps/{app_id}/artifacts/{artifact_id}`、`GET .../download`；公开链接沿用 `/api/public/apps/{token}/...`，只读显式公开 artifact。现有 `/{app_id}/assets` 继续服务旧图片；新 3D/媒体走 `artifacts`，二选一扩展时不要同时保留两套同义接口。
- **Agent 工具**：沿用蓝图规划的 `app_list_artifacts` / `app_create_artifact` / `app_attach_artifact` / `app_import_artifact` / `app_share_artifact`；P1 至少落 `app_create_artifact` / `app_attach_artifact`，供 Agent 生成 3D 资产后挂到应用/行。

迁移编号在实施时按当时未发布版本决定；不要预占编号。旧 `assets/` 图片继续兼容，新资产走 artifact 元数据。

### 7.3 错误码

**API 错误**（进入 `ErrorCode` + `errors.<CODE>` + dashboard `apiErrors.*`）：

- `APP_RENDER_TIER_UNAVAILABLE`（422）
- `APP_ASSET_INVALID`（422）
- `APP_ASSET_TOO_LARGE`（413）
- `APP_ASSET_FORBIDDEN`（403）
- `APP_ENGINE_UNSUPPORTED`（422）

**非 HTTP 错误**：

- `APP_GPU_CONTEXT_LOST` 是页面/遥测事件，不是 HTTP API 错误；走指标/审计，不要放进全局 `ErrorCode`。
- `APP_3D_JOB_FAILED` 是 job 状态（内核/扩展返回），除非平台确有对应 HTTP 响应，否则不放进全局错误表。

i18n / 文档要求：每个 API 错误码要同时更新 `src/octop/i18n/{en,zh}.json` 的 `errors.*` 与 dashboard `apiErrors.*`；新增 Agent 工具补 `tools.*`；新路由补 `summary` / `tags` 和 `docs/api.md`；跑 `uv run pytest tests/unit/i18n -q`。

---

## 8. 落地计划

### P0 跨端基线（✅ 已落地）

> 已落地：`render_json`/API、`octopApp.device` / `viewport` / `input`、render tier 选择、SDK 单源与公开链接 parity。以 `src/octop/infra/apps/render.py`、`dashboard/src/components/MiniAppFrame/renderTier.ts`、`app_sdk.js` 为准。

| 任务 | 落点 |
|---|---|
| 设备/视口/输入 API | `MiniAppFrame/sdk.ts`、`index.tsx` |
| `buildSrcDoc` 注入 device/viewport | `MiniAppFrame/sdk.ts` |
| 宿主能力检测 + render tier 选择（WebGL2 探测、WebGPU adapter、DPR/内存/省电；失败回退 `html2d`） | `MiniAppFrame/index.tsx`、新增 `renderTier.ts` |
| 响应式布局/安全区/虚拟键盘 | 系统模板、`src/octop/infra/agents/experts/library/light-apps/AGENTS.md`、宿主样式 |
| **render profile 持久化 + API**：`light_apps.render_json`（或独立表）、`AppView`/API、`app_create`/`app_update` 参数、校验/备份 | `infra/db/migrations`、`infra/apps/models.py`、`service.py`、`api/routers/apps.py` |
| **SDK 单源 + 公开链接 parity**（CSP/注入顺序/方法表） | `src/octop/infra/apps/app_sdk.js`、`MiniAppFrame/sdk.ts`、`api/routers/public_apps.py`、`tests/unit/apps/test_sandbox.py` |

验收：

- 同一测试应用在 PC Chrome、iOS Safari、Android Chrome 上可读写同一份表。
- 2D 不回退白屏；safe-area/横竖屏/键盘可用；WebGL 探测失败或禁用时仍渲染 `html2d`。
- 同一应用在 Dashboard 与公开链接上 `octopApp.device` / `octopApp.assets` 方法表一致（parity 测试）。
- `uv run pytest tests/unit/apps tests/integration/test_apps_api.py -q` 通过；`cd dashboard && npx tsc -b` 通过。

### P1 3D-lite（宿主 Three.js + WebGL2 + GLB）（◐ 大部分落地）

> 已落地：Artifact/Media Service v1、GLB 校验、`octopApp.artifacts` / `assets` / `scene` / `engine`、宿主 Three.js runtime、`scene.json` 校验、Playwright 截图预览、`interior-plan` 3D 视图与 2.5D 回退。
>
> 剩余：**Form B 原型评估（P1 末尾必须做）**、设备矩阵/性能签收、公开链接 3D 默认策略。

| 任务 | 落点 |
|---|---|
| 宿主 runtime **内联注入**（Three.js 版本化、按需加载；不做宿主 blob） | `MiniAppFrame/sdk.ts`、`index.tsx`、`build_app_doc`、构建产物 |
| CSP 保持现状；验证 wrapper/app parity 与注入顺序；不做 wasm/worker 放宽 | `appCsp.ts`、`sandbox.py`、parity 测试 |
| **3D 资产扩展**（基于 P0 Artifact/Media Service v1）：未压缩 GLB、上传、元数据、签名/短时 token、ACL、配额 | `infra/apps/service.py`、新 repo、API |
| `octopApp.assets.load` + GLTFLoader 适配 + **bridge 二进制/进度/取消/超时** | `MiniAppFrame/sdk.ts`、`bridge.ts`、host handler、公开链接 host |
| **SDK 单源 + 公开链接注入**（同一 `app_sdk.js`；`__OCTOP_PUBLIC__` 只读模式；方法表 parity） | `src/octop/infra/apps/app_sdk.js`、`MiniAppFrame/sdk.ts`、`api/routers/public_apps.py`、parity 测试 |
| `scene.json` schema + 服务端校验 + 工作区存储 | 新增 `infra/apps/scene.py`、`app_validate_scene` |
| 装修 3D 视图（IR → GLB → Three.js；2D/2.5D 回退） | `interior-plan` 模板、几何内核 |
| 截图/预览/性能指标 | 现有 preview + Playwright（可选 extra）、`app_validate_scene`/`app_preview_scene` |
| **Form B 原型评估（P1 末尾）**：公开链接/多应用 Board/重 3D 的宿主侧 3D surface；对比安全、GPU/上下文控制、输入合成、首屏/帧时间 | 宿主 React/独立同源文档、bridge、scene 校验 |
| 错误码 / 工具标签 / API docs（i18n + dashboard apiErrors + `/api/docs`） | `infra/errors.py`、`src/octop/i18n/*`、`api/openapi_meta.py`、`docs/api.md` |

验收：

- 装修方案在 PC 上 60fps、移动 30fps 预览 3D；低端自动回退 2D（应用若有自绘 2.5D 视图则优先）。
- GLB 经 artifact 加载，无远程 URL；CSP/沙箱测试通过；公开链接与 Dashboard 使用同一 SDK 构建产物。
- 3D 场景截图可被 Agent 读取（需安装 `browser` extra；未安装时只做 scene 校验与封面预览）；`app_validate_scene` 能拒绝外部引用/超预算资产。
- WebGL 上下文丢失、引擎 chunk 加载失败时回退 2D（有自绘 2.5D 则优先），不白屏；多应用 Board 的 WebGL 上下文数量在预算内。
- **P1 末尾产出 Form B 评估结论**（原型 + 安全/性能/输入合成对比），明确 P2 切换/混合/维持 A 的决策。
- `make lint` / `make typecheck` 通过；`uv run pytest tests/unit/i18n -q` 通过；3D 浏览器回归用例通过。

### P2 3D-full（WebGPU、物理、LOD、异步作业）（⛔ 未开始）

| 任务 | 落点 |
|---|---|
| Form B 落地（仅当 P1 末尾评估结论为切换/混合） | 宿主 surface、bridge、scene 校验 |
| WebGPU 档 + fallback；确认 Permissions-Policy / secure context | runtime、`appCsp`、设备检测 |
| Rapier 物理（宿主 Worker/WASM；定义每帧同步协议） | 宿主 runtime、`octopApp.engine` |
| KTX2/Draco/Meshopt：宿主 Worker 解码或服务端转码；定义解码产物契约 | 资产管线、runtime、Worker |
| LOD/instancing、质量档位/动态分辨率/thermal/battery | runtime、device API |
| 3D UI（overlay/raycast/measure） | runtime、模板 |
| 异步 3D 作业（内核/扩展 `/jobs`，Agent `app_render_3d`；平台不新增同名路由） | 几何内核/渲染服务、artifact |
| 3D 预览/评测/性能面板 | Dashboard、Agent tools |

验收：

- PC WebGPU 与 WebGL2 在同一基准场景视觉一致；WebGPU 需要单独的材质/后处理路径，不能假定自动一致；不可用时无感回退。
- 移动端内存/帧时间在预算内；context loss 可恢复。
- 异步作业产物进 Artifact；页面/Agent 可订阅进度；job 归属内核/扩展，Octop 只做 artifact/配额/审计。
- 设备矩阵 + 性能预算通过；WebGPU 不进默认无头 CI，用真机/手动矩阵。

### P3 XR / 重 3D 逃生舱（可选）（⛔ 可选，未排期）

| 任务 | 落点 |
|---|---|
| WebXR AR/VR（可选） | runtime、权限策略、模板 |
| 原生壳（Electron/Tauri/Capacitor） | 桌面/移动壳 |
| 原生引擎/云渲染扩展 | 扩展服务、宿主窗口 |
| 手柄/空间输入 | input API |

验收：

- 支持的设备可进入 AR 预览；不支持时回退 3D/2.5D。
- 原生/流式 3D 作为扩展，不改变 MiniApp 核心模型。

### 依赖顺序

```
P0 跨端基线 + render profile 持久化
  └─► Artifact/Media Service v1（共享 P0 依赖）+ 宿主 runtime + bridge/SDK 单源
        └─► P1 3D-lite（装修场景首个验证）
              └─► P2 WebGPU/物理/LOD/异步作业
                    └─► P3 XR/原生/云渲染
```

### PR 拆分建议

| PR | 内容 | 可独立验收 |
|---|---|---|
| PR-1 | `octopApp.device/viewport/input` + **render 持久化/API** + 宿主选档 + **SDK 单源/公开链接 parity** | 同一测试应用在 PC/移动尺寸下布局/输入正确；公开链接方法表一致 |
| PR-2 | **3D 资产扩展**（基于 P0 Artifact/Media Service v1；未压缩 GLB、ACL、配额、签名） | 上传 GLB 并取回；ACL/配额/校验生效 |
| PR-3 | 宿主 runtime **内联注入** + Three.js + **bridge 二进制/进度** + `octopApp.assets/engine` + 公开链接注入 | 最小 3D 场景在 iframe 内渲染；进度/取消可用 |
| PR-4 | `scene.json` schema + 服务端校验 + 工作区存储 + 截图预览 + `app_validate_scene`/`app_preview_scene` | Agent 可生成/校验/预览 3D 场景 |
| PR-5 | 装修 `interior-plan` 3D 视图 + IR → GLB + 2D/2.5D 回退 | 真实户型 PC 60fps / 移动 30fps |
| PR-5b | **Form B 原型评估（P1 末尾）**：公开链接/多应用 Board/重 3D 的宿主侧 surface 对比 | 输出 P2 切换/混合/维持 A 的结论 |
| PR-6 | WebGPU 档 + Rapier 物理（同步协议）+ KTX2/Draco/Meshopt 宿主 Worker 解码 + LOD/instancing + quality tiers | 高端/低端自动选档与降级 |
| PR-7 | 内核/扩展 `/jobs` + 指标/审计 + 公开链接资产 + i18n/API docs | 作业产物进 artifact；公开链接 3D 可用 |
| PR-8 | WebXR / 原生壳 / 云渲染评估（可选） | 支持设备 AR 预览；不支持回退 |

排期说明：以上 PR 只定依赖顺序，不含人日估算；PR-2/PR-3 是 P1 的关键路径，需在评审时确认人力、灰度与回滚计划。

### 兼容与迁移

- 旧应用没有 `render` 字段：按 `html2d` 处理，不重新渲染、不改变安全策略；`svg2.5d` 是应用自绘视图，不是宿主默认档。
- `render` 持久化走新列/表；迁移按 AGENTS.md 成对新增，未发布版本折叠，不预占编号；备份/恢复带 render 元数据。
- 引擎版本 allowlist：宿主只接受已打包/验证的版本；应用 pin 到不支持版本时降级 `html2d` 并记审计。
- 现有 `assets/` 图片：继续可用；新 3D/媒体资产走 artifact 元数据，旧的 `asset(name)` 行为不变；公开链接只暴露显式公开 artifact。
- 现有 CSS/HTML 不接受 `<script src>` 的规则不变；宿主注入的 runtime 不属于应用 HTML，但仍受 CSP 和校验约束。
- 公开链接的 SDK/CSP 由服务端生成；Dashboard 侧改动必须同步 `sandbox.py` 和同一份 SDK 构建产物，否则同一应用在两个入口表现不一致。

---

## 9. 验证与测试

> 完整真机执行手册、设备矩阵、记录表见 [MiniApp 真机测试方案](./miniapp-device-test-plan.md)。本节保留测试范围与命令摘要。

### 9.1 设备矩阵

- PC：Chrome / Edge / Safari / Firefox；Windows / macOS；WebGL2 + WebGPU。
- 移动：iOS Safari / WKWebView；Android Chrome / WebView；低端 Android。
- IM WebView：微信/飞书/钉钉内打开公开链接（2D 回退；应用若有自绘 2.5D 则优先）。
- 公开链接：移动浏览器、无 JWT、签名资产。

### 9.2 自动化

- 浏览器沙箱回归：现有 `tests/integration/test_miniapp_sandbox.py` 扩展 3D/CSP 用例。
- SDK parity：Dashboard 与公开链接的方法表/注入顺序/CSP；`tests/unit/apps/test_sandbox.py` 扩展。
- render profile：API/DB/备份、非法 tiers/fallback/engine 版本拒绝；旧应用默认 `html2d`。
- 视觉回归：2D/2.5D/3D 截图对比；低端/高端档位。
- 性能：帧时间、加载时间、显存、context loss；CI 用 headless Chromium + SwiftShader 做冒烟，真机做基准；WebGPU 不进默认 CI。
- 降级：WebGL 创建失败、context lost、引擎 chunk 加载失败、隐藏/多应用上下文预算。
- Agent 预览：`app_validate_scene` / `app_preview_scene` 返回截图与错误；Agent 可迭代；现有 `app_set_preview` 只存 SVG 封面，不能替代 3D 截图。
- 安全：外部 URI、解压炸弹、超大贴图、WASM/Worker 越权、公开资产 IDOR、artifact 行级 PII 越权。
- i18n：新增错误码/工具标签的 en/zh + dashboard `apiErrors` parity。

### 9.3 命令

```bash
uv run pytest tests/unit/apps tests/integration/test_apps_api.py -q
uv run pytest tests/integration/test_miniapp_sandbox.py -q
uv run pytest tests/unit/i18n -q
cd dashboard && npx tsc -b
make lint
make typecheck
```

完整 ship bar 仍是 `make all`；3D 真机/GPU 基准在设备农场或本地停服窗口补跑。

---

## 10. 风险与回滚

| 风险 | 控制 |
|---|---|
| CSP 放宽导致攻击面扩大 | 宿主 runtime **内联注入**，不新增 blob/nonce；WASM/物理/解码放宿主 Worker；资产仍走 bridge/同源代理；公开链接只读显式公开资产 |
| SDK 双实现漂移 | Dashboard 与公开链接共用一份 SDK 构建产物；方法表/注入顺序 parity 测试 |
| quality cap 失效 | Form A 下明确协作预算；需要硬约束时用 Form B/白名单/独立 origin；限制 WebGL 上下文数量和 canvas 尺寸 |
| 引擎分发/版本漂移 | Dashboard bundle + 公开链接同源静态资源；版本 allowlist、灰度、回滚；chunk 加载失败降级 |
| 引擎解析/内存开销 | 按需加载、隐藏释放、低端回退、版本固定 |
| WebView/GPU 碎片化 | 能力检测 + 档位降级；不以 UA 判断 |
| 同 renderer process 卡死 | 帧时间 watchdog、超时熔断、可见性暂停；同步死循环无法抢占，后续独立 origin/内容域 |
| 3D 资产恶意/炸弹 | 服务端校验、预算、解压上限、外部 URI 拒绝 |
| 移动端发热/耗电 | 30fps、LOD、动态分辨率、隐藏暂停、quality 档 |
| Agent 生成 3D 不可靠 | 声明式 `scene.json` + 校验 + 截图反馈；命令式仅逃生舱 |
| artifact 越权/PII | `authorize()` + 表可见性/行级策略；公开链接显式公开；IDOR/ACL 测试 |
| 改造影响 2D 应用 | `render` 缺省 = 2D；feature flag + 回退；现有测试保持绿 |

回滚：

- `render.tiers` 可按应用关闭；强制 `html2d`；应用若有自绘 2.5D 视图则优先使用。
- 引擎版本 pin + 灰度；宿主可回滚 runtime。
- CSP 默认不变；如未来单独立项放宽，按 feature flag / 应用能力位逐步放量。
- Artifact Service additive；旧 `assets/` 路径继续兼容。

---

## 11. 未决项

1. **形态 A vs B**：iframe 内宿主 runtime（灵活）vs 宿主侧 3D surface（安全/可控）；**P1 末尾**用公开链接/多应用 Board/重 3D 场景评估，P2 按结论切换/混合/维持。
2. **WebGPU 基线**：哪些设备/浏览器进入默认 high 档；需要真机矩阵。
3. **3D 能力位**：仍倾向 manifest 声明 + 宿主 quality cap；但 Form A 下 cap 不是硬约束，公开链接/多应用场景需要档位白名单/Form B；由 P1 末尾 Form B 评估给出结论。
4. **资产配额**：P1 暂定单 GLB ≤50MB、单应用 ≤500MB（部署可调）；是否单独计费待定。
5. **物理引擎**：Rapier 是否默认；与 Three.js/Babylon 的适配成本；每帧同步协议待 P2 设计。
6. **原生壳范围**：Electron/Tauri/Capacitor 是否进入近期路线；当前 Web 优先。
7. **公开链接 3D 默认**：是否默认 2D、2.5D 作为可选，用户手动开 3D；移动流量/电量考虑。
8. **Agent 3D 校验**：scene schema 的稳定版本、服务端校验位置（`infra/apps/scene.py`）、预览截图的可信度、失败重试策略。
9. **迁移编号**：`light_app_artifacts` 在合入时按未发布版本折叠，不预占编号。
10. **引擎分发**：Dashboard bundle、Python wheel、公开链接同源静态资源、原生壳四条路径的打包/缓存/版本 allowlist；P1 确认后固化。

---

## 12. 附录

### 12.1 术语

- **Render profile**：应用声明的渲染档位与回退策略。
- **Host Runtime**：宿主注入的受信任 SDK/引擎/资产加载器。
- **Artifact / Asset**：应用可引用的文件、模型、贴图、视频、报告等。
- **Scene contract**：声明式 3D 场景 JSON，可由 Agent 生成/校验/预览。

### 12.2 相关文档

- [MiniApp 功能与架构现状](./miniapp-overview.md)
- [MiniApp 平台蓝图](./miniapp-blueprint.md)
- [MiniApp 功能与架构（完整版）](./miniapp-architecture.md)
- [MiniApp 产品定位与路线图](./miniapp-product-plan.md)
- [MiniApp AI-native 增强开发计划](./miniapp-ai-native-plan.md)
- [对话式装修设计 MiniApp](./interior-design-miniapp-plan.md)
- [几何内核运行态](./geometry-kernel-runtime.md)
- [MiniApp 沙箱加固](./miniapp-sandbox-hardening.md)
