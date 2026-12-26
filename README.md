# MUSE2API

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.10%2B-blue?logo=python" alt="Python Version" />
  <img src="https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi" alt="FastAPI" />
  <img src="https://img.shields.io/badge/Docker-Ready-2496ED?logo=docker" alt="Docker" />
  <img src="https://img.shields.io/badge/API-OpenAI%20Compatible-green" alt="OpenAI API Compatible" />
  <img src="https://img.shields.io/badge/License-MIT-orange" alt="License" />
</p>

将 **[muse.ai](https://muse.ai/)** 网页端的前沿多模态能力逆向工程封装为标准的 **OpenAI 兼容 RESTful API**。通过无头浏览器 CDP 协议穿透、热备 WebSocket 隧道复用与动态 Session 管理，原生支持文本对话（2~3 秒级流式首字响应）、文生图、图生图编辑、文生视频、首帧图生视频，并提供多账号池亲和轮转、双层全自动保活（48 小时 VM 续租 + 原生 One-Tap 30/90 天静默免密续签），以及配套 Chrome 一键导号扩展。

---


## v1.6.20 升级事项

- **修复多参考图编辑误返参考原图或等待超时（#100）**：图片查看器（`_full_image_src`）取原图时先快照打开前页面已有的全部 `<img>` 地址，并严格限定只读取 `[role=dialog]` 弹窗内新挂载的原图（排除用户上传气泡 `group/msg` 等区域），彻底解决双参考图局部重绘时 `1024x1024` 标注参考图抢占成品、以及三参考图命中上传哈希后误把真缩略图拉黑导致等待超时的问题；若查看器异常命中参考图哈希，自动回退读取当前结果卡片而不拉黑成品。
- **单图 `[图1]` / `@Image1` 角色对照与强制直出免反问**：当提示词包含 `[图1]` / `@Image1` 标记时，即便只上传 **1 张**参考图也自动输出附件角色对照，不再强行套用「必须作为第 0 秒起始第一帧」指令（避免商品在中后段镜头出场时与开场分镜冲突；无标记的普通单图仍保持首帧图生视频）；视频与生图提示词同步加固「直出执行铁律」，禁止 Muse 助手在出片前因台词字速或细微设定差异停下来反问等定版。
- **视频公平轮询选号、周重置时间冷却与新限额码识别（#101、#102）**：视频选号排序改为「避开失败代理 → 最久未用（`last_used`） → 24h 成片数最少」，防止单个未出片异常号因 `24h视频: 0条` 反复粘滞吸单（#101）；周/7 天视频限额冷却优先解析账号额度快照中的真实 `weekly_reset` 日期（无快照时回退 7 天冷却）；补齐 `video_daily_budget_exhausted — Your video limit for the last 7 days has been reached.` 识别并自动冷却换号（#102）。
- **Windows 无黑窗检查与管理台导号体验优化（#103、#104）**：Windows 下由 `pythonw.exe` 运行时为后台 Git 子进程附加 `CREATE_NO_WINDOW`，消除版本检查弹窗闪烁（#103）；管理台导入账号请求报错后自动重拉账号池与统计，避免部分写入或响应丢失时页面停留在旧数量（#104）。**只需更新服务，浏览器扩展（1.0.3）与油猴脚本（1.1.2）无需升级。**

**English:** v1.6.20 scopes full-size lightbox image extraction strictly to newly mounted dialog images so multi-reference user previews never hijack results or blacklist the generated thumbnail into timeout (#100); enables `[图1]` / `@Image1` attachment legends for single-image prompts without forcing frame-0 I2V and forbids pre-generation editorial confirmation pauses; switches video account scheduling to least-recently-used round-robin, cools weekly-exhausted accounts until their parsed `weekly_reset` date when available (#101), and detects `video_daily_budget_exhausted` 7-day limit messages for instant failover (#102); plus hides background Git console flashes under `pythonw.exe` on Windows (#103) and refreshes the account pool after import errors (#104). Update the service only; extension (`1.0.3`) and userscript (`1.1.2`) are unchanged.


## v1.6.19 升级事项

- **参考图 8 MiB 内联预算预压缩与上传拒收秒级快败（#92）**：适配 `muse.ai` 输入框多图共享 8 MiB 内联总预算限制（超预算 WebP/大图会被前端直接拒收），上传前通过 FFmpeg 按 7 MiB 安全预算公平分配并自动预转码为 JPEG；捕获输入框附件拒收提示（`too large to attach` 等）时 1 秒内立即返回 `MuseAttachmentRejectedError`，不再空等 60 秒或无意义切换第二账号重传。
- **视频周/7 天额度冷却换号、丢附件 30s 兜底与异代理故障转移（#92、#95、#97）**：
  - 修复单号命中周/过去 7 天视频额度上限时未继续换号的问题：自动将该号视频通道冷却 7 天（生图与对话不受影响）并在同一任务内无缝切换池内健康账号继续出片；当池内所有可用账号均在冷却中时，`POST /v1/videos` 立即返回 `HTTP 503 无可用渠道` 供上游网关秒切渠道。
  - 精细区分「正在生成」前置状态气泡（继续等待至任务超时，不在 420 秒重提吞配额）与「成品好了/视频已生成」完成宣称：若模型宣称已完成但逾 **30 秒**仍未挂载任何媒体卡片，或单账号返回风控/异常占位（`This message couldn’t be displayed.` / 自建 `Scheduled task`），或网关 30 秒 `Still sending` 未确认送达（`MuseDeliveryError`，额外提供 `MUSE2API_DELIVERY_RETRIES=1` 次重试），均自动换号重试且**优先挑选不同代理出口**的账号；同时忽略 `presentation-file` 非媒体文档卡片对拒答/通道按钮点击的干扰。
- **更新链路专属 GitHub 加速前缀与代理支持（#99）**：新增可选环境变量 `GITHUB_PROXY_PREFIX`（如 `https://gh-proxy.com`）与 `GITHUB_UPDATE_PROXY`（标准 HTTP/HTTPS/SOCKS5 代理）以及 `MUSE2API_GITHUB_TIMEOUT`（默认 12 秒），**仅作用于版本检查与在线升级出口**（`api.github.com`、`raw.githubusercontent.com`、`codeload.github.com` 及更新 `git fetch`），绝不干扰 Muse 与 Chromium 业务流量；配置了 `GITHUB_TOKEN` 时默认禁止走公共加速前缀以防凭据外泄，镜像站不支持 API 域名或超时时自动回退直连。**只需更新服务，浏览器扩展（1.0.3）与油猴脚本（1.1.2）无需升级。**

**English:** v1.6.19 adds FFmpeg fair-share pre-compression for Muse's 8 MiB inline image budget and fast-fail composer rejection detection (#92); fixes intra-task failover on weekly/7-day video quota exhaustion (7-day video-only cooldown + HTTP 503 fast-fail when the entire pool is cooling), 30s missing-attachment failover on completion claims, proxy-diverse retries on `Still sending` (`MuseDeliveryError`), and single-account `couldn't be displayed` / `Scheduled task` rotation (#92, #95, #97); and adds updater-only `GITHUB_PROXY_PREFIX` & `GITHUB_UPDATE_PROXY` options with token-leak protection and direct fallback (#99). Update the service only; extension (`1.0.3`) and userscript (`1.1.2`) are unchanged.


## v1.6.18 升级事项

- **视频回传（#98、#92、#95）**：先收到「正在生成」再出现视频卡片时，继续等待至原任务时限。封面、空卡片和文档预览不算成片；不因等待满 420 秒而重新提交。明确拒答、服务故障与额度不足仍分别报告。
- **视频额度和调度（#92、#97）**：明确的周额度耗尽会暂停该号视频调度 6 小时，图片与聊天不受影响。这是本地复查间隔，不是 Muse 的恢复承诺。修复重启重复统计成片、无其他候选账号时重试卡住的问题。
- **Docker 管理密钥（#94）**：旧容器的自动密钥可能只在容器内部。**重建前**请在受信任的管理终端从已登录面板或旧容器的 `/app/.env` 确认原密钥，在宿主机项目的 `.env` 设定相同的 `MUSE2API_KEY`，备份好数据卷再重建。不要在 Issue、截图或日志中公开密钥。
- 只读检查、手动升级。浏览器扩展 1.0.3 和油猴脚本 1.1.2 不变。

### 接入和诊断

- **OpenClaw（#91）**：将 `muse-spark` 配为聊天模型不会自动注册本地工具。请在调用端分别接入下方媒体接口：图片用 `POST /v1/images/generations`；视频用 `POST /v1/videos`，保存返回的 `id`，再轮询 `GET /v1/videos/{id}`。只有完成后才取结果；不要在轮询时重复创建任务。对外接入请使用独立前置密钥。
- **账号需要重新登录（#93）**：登录页只表明该会话需要重新验证，不能据此断言封号或判定限制范围。检查管理页的单号状态、备注、到期时间与视频冷却，先在官网核对账号，再更新对应 Cookie。失败记录与账号状态分开；备份后可通过 `DELETE /admin/tasks/{id}` 删除仍存在的单条已结束记录，已删除的记录无需再次清理。
- **找不到聊天输入框（#96）**：检查页面是否加载完成，以及部署端的网络、代理连通性、工作区和登录状态。仅凭这一条错误无法确定 Cookie 过期或网络受限。

**English:** Before recreating a pre-1.6.18 container, pin its existing key as `MUSE2API_KEY` in the host `.env` and back up the volume. New Docker-generated keys live in `/app/data/muse2api.key`. Explicit deployment keys take precedence. A weekly video limit pauses video scheduling for six hours before recheck; it is not a confirmed reset. For OpenClaw, configure the image and video endpoints separately from chat.

## v1.6.17 升级事项

- **适配 Muse Video 2 / Muse Image 2（Meta 2026-12-16 发布）**：Muse 网页已经换成新一代模型，视频单段 **4–30 秒**（实测 20 秒、30 秒原样出片，720P / 24fps / 原生音画同步），网关时长范围同步放开到 4–30 秒（超出自动收紧到边界）；`/v1/models` 新增官方模型名 `muse-video-2.0` / `muse-image-2.0`（另有 `muse-video-2` / `muse-image-2` 别名），与 `muse-video` / `muse-image` 走同一条网页通道（网页由助手自动路由，没有可切换的旧模型）。
- **视频六种画幅**：`21:9` / `16:9` / `4:3` / `1:1` / `3:4` / `9:16` 都会写进生成指令。以前只认 `9:16` 与 `16:9`，传 `1:1` 等比例会出横屏；`size` 传 `1280x720` 这类像素尺寸时按最接近的比例处理。
- **官方素材写法与视频编辑模式**：提示词可直接用 `@Image1` / `@Video1` / `@Audio1` 指代附件（按类型、按上传顺序编号；旧写法 `[图1]` / `[视频1]` 继续可用，附件对照同时列出两种写法）。`/v1/videos` 新增 `video_mode`：`edit` 按要求修改参考视频、**不续拍**（参考视频自动排到第一个附件，解决换人 / 换装后「不认原视频」）；`extend` 接着参考视频结尾往下拍。**只需更新服务，浏览器扩展（1.0.3）与油猴脚本（1.1.2）无需升级。**

Muse Video 2 / Muse Image 2 support: 4–30 s video durations, official model ids `muse-video-2.0` / `muse-image-2.0`, all six aspect ratios (`21:9` … `9:16`) passed to the prompt, `@Image1` / `@Video1` / `@Audio1` reference tags, and a new `video_mode` (`edit` / `extend`) for `/v1/videos`. Update the service only; extension (`1.0.3`) and userscript (`1.1.2`) are unchanged.


## v1.6.16 升级事项

- **滚动 24h 视频额度追踪、自动冷却与任务内无缝换号（#89）**：识别 `muse.ai` 滚动 24 小时视频额度耗尽提示并在 5~10 秒内快速失败（不再傻等 600 秒或误点预约生成）；基于最早出片时间戳智能计算账号视频冷却时长（30 分钟～6 小时阶梯递增，仅限制视频通道，不影响生图与对话），并在同一视频任务内自动换号继续生成；视频选号优先挑选 24h 出片数最少的健康账号，管理台支持查看 `⏳ 冷却` 倒计时、`24h视频` 计数及手动「解除视频冷却」。
- **管理台登录态校验与镜像同版本提示修复（#87、#88）**：修复公开接口 `/admin/update/check` 返回 200 导致顶栏误报「✓ 已登录」的问题；粘贴保存 API Key 时先通过 `/admin/status` 验真再覆盖，支持回车保存与任意自定义前缀密钥；容器托管部署（`MUSE2API_MANAGED_DEPLOYMENT=1`）在本地与远端版本号一致、仅提交哈希不同时显示「同版本，提交不同」，不再反复弹出升级提醒。**只需更新服务，浏览器扩展（1.0.3）与油猴脚本（1.1.2）无需升级。**

Rolling 24h video quota fast-fail, video-only smart cooldown, lowest-24h-usage scheduling, and intra-task account failover (#89), plus admin API key verification & managed deployment commit-drift notice fixes (#87, #88). Update the service only; extension (`1.0.3`) and userscript (`1.1.2`) are unchanged.


## v1.6.15 升级事项

- **修复视频生成超时与内置通道确认拦截（#81、#82、#86、#79）**：适配 `muse.ai` 2026-12 聊天视频懒加载封面卡片改版（`data-hatch-video-wrapper`），自动打开媒体查看器提取真实 `<video>` 视频流并可靠关闭弹窗；提示词预授权且自动点击「改用内置通道」选项；修复「已按你上传的那张图作为第一帧生成」中文回复在附件延迟挂载前被误判为纯文字拒答的问题。
- **双层静默保活与 One-Tap 30/90 天自动免密续签**：`muse.ai/api/session` 仅续签 48 小时 `hatch_vml` 工作区租约，不延长 30 天 `hatch_sess` 主登录态。现打通原生 One-Tap 免密续签协议：当 `hatch_sess`（`<15 天`）、`hatch_native_auth_device`（`<15 天`）或 `__Host-hatch_one_tap`（`<30 天`）临期，或遇到 `HTTP 401` 时，自动按账号独立代理静默刷新 **30 天 `hatch_sess` + 90 天 `__Host-hatch_one_tap`**；有效期改为 `min(hatch_vml, hatch_sess)` 并在管理台展示 `会话 30d · 免密✓`。
- **对话多模态看图、长检索不断流与弱网重导航（#22、#77、#61、#85、#84）**：`/v1/chat/completions` 与 `/v1/responses` 支持标准 `image_url` / `input_image` 真实图片上传；放宽助手后台检索阶段（Stop 按钮仍在时）流式等待阈值至 90 秒，防止多阶段排查在 5 秒停顿后被提前截断；`ensure_page` 在 `login_wait > 20s` 时支持两阶段自动重发 `Page.navigate`。
- **Windows 裸机一键部署与底层加固（#59）**：新增 `deploy/windows/muse2api.bat` 与 `muse2api.ps1` 控制脚本；修复 Chromium CDP `__Host-` 前缀 Cookie 注入丢失及浏览器回写伪造 7 天有效期问题；`Store` 全面加 `RLock`、任务进度写盘节流并定时回收超期临时下载目录。
- **自 v1.6.12 以来的其它新增能力（v1.6.13 ~ v1.6.14）**：新增 OpenAI 兼容 `GET /v1/videos/{task_id}/content` 视频流端点（#72）、Anthropic `/v1/messages` 纯文本接口与 `x-api-key` 鉴权（#65）、多参考图逐张顺序上传确认（#71）、上游过载时双账号并行竞速生视频（Video Hedge）以及全新侧边栏管理台 UI（#74）。**只需更新服务，浏览器扩展（1.0.3）与油猴脚本（1.1.2）无需升级。**

Lazy-loaded video viewer extraction & built-in channel auto-pick (#81, #82, #86, #79), native One-Tap 30d/90d silent session renewal over per-account proxies, multimodal `image_url` / `input_image` support in `/v1/chat/completions` & `/v1/responses` (#22, #77), multi-stage retrieval stream persistence (#61, #85), two-stage `Page.navigate` retry (#84), and Windows 10/11 bare-metal control scripts (#59). Update the service only; the extension (`1.0.3`) and userscript (`1.1.2`) are unchanged.


## v1.6.12 升级事项

- **生成的图片恢复原图尺寸（#62）**：muse.ai 从 2026-11-19 起聊天里只显示约 498px 的缩略图，原图要点开图片查看器才会加载。图片任务现在会自动打开查看器取原图（实测 1344x1792）；取不到时仍返回缩略图，并在服务日志写一条提示。只更新服务即可，插件不用升级。

Generated images are full size again (#62): image tasks open muse.ai's image viewer to fetch the original instead of the ~498px chat thumbnail. Update the service only; the extension is unchanged.


## v1.6.11 升级事项

- **扩展必须手动升级至 1.0.3**：先更新服务，从管理页下载本实例的扩展包，替换原扩展目录后在浏览器扩展管理页重新加载；不同浏览器个人资料分别升级。无痕/InPrivate 使用时，需允许扩展在无痕窗口运行。导入只表示保存登录态，请继续测试账号。
- **检查更新不会自动改动代码或重启**：面板显示真实已安装版本和远端状态，由管理员手动确认升级；已有排队或运行任务时拒绝升级。镜像部署可设置 MUSE2API_MANAGED_DEPLOYMENT=1，通过重建镜像更新。
- **排队与生成分开计时**：管理页可设置独立排队时限，默认 3600 秒，0 表示不限；图片长任务仍推荐异步任务接口。
- **视频库使用缩略图**：源码部署需安装 FFmpeg；Docker 用户请重建镜像。仅更新 Python 源码不会为旧容器安装系统依赖。

Extension 1.0.3 requires a manual reload in every browser profile. Update checks are read-only; confirm upgrades explicitly. Rebuild Docker images for FFmpeg thumbnail support.


## 🌟 核心特性

- 💬 **标准对话接口（Chat Completions、Responses & Anthropic Messages API）**
  - 兼容 `/v1/chat/completions`、新版 Codex 默认使用的 `/v1/responses`，以及 Anthropic `/v1/messages`（纯文本对话，支持 `x-api-key` 鉴权；不支持结构化工具调用）。
  - 原生支持 SSE 流式打字机输出（`stream=True`）与同步完整返回，内置热标签页与 Noise WebSocket 隧道亲和复用，**连续对话首字延迟仅需 2~3 秒**。
  - 支持多轮对话上下文、System Prompt 设定。
  - 内置模型智能别名映射，`gpt-4o`、`gpt-5`、`claude-sonnet-4`、`deepseek-chat` 等常用模型名自动路由。
- 🎨 **高质量生图与图像编辑（Images Generations & Edits）**
  - 完全兼容 `/v1/images/generations`（文生图）与 `/v1/images/edits`（图生图/参考图编辑）接口。
  - 支持 `1:1`、`16:9`、`9:16`、`4:3`、`3:4` 等多画幅生成，支持单图或多图参考直传与去水印纯净输出。
  - 支持 `url` 直链或 `b64_json` 两种返回格式，内置纯文本拒答秒级快速检测，杜绝队列死锁。
  - 图生图仅返回本次新生成的媒体：排除上传预览与历史附件，下载绑定选中的结果；参考图上传或提示词发送未确认时明确报错，不再静默返回原图。
- 🎬 **文生视频 / 图生视频（Videos）**
  - 原生对接 Muse Video 2（Meta 2026-12-16 发布）：单段 **4–30 秒**、720P / 24fps、原生音画同步，支持 `21:9` / `16:9` / `4:3` / `1:1` / `3:4` / `9:16` 六种画幅；模型名 `muse-video` 或官方名 `muse-video-2.0` 均可。
  - 支持视频编辑（`video_mode: "edit"`，改参考视频不续拍）与续拍（`video_mode: "extend"`）；提示词可用官方写法 `@Image1` / `@Video1` / `@Audio1` 指代附件。
  - 支持上传单张首帧参考图，或通过 `images` 数组上传多张内容与风格参考图；多图模式以第一张作为主要起始画面。
  - 异步任务架构（`/v1/videos` 创建任务 + `/v1/videos/{task_id}` 状态轮询）。
  - 内置媒体资源服务 `/v1/media/{filename}`，自动持久化存储生成的 MP4 / WebP 资源。
- ⚡ **真多账号并行并发（Multi-Account Parallel Execution）**
  - 基于 Chromium 原生 `Target.createBrowserContext` 隐身隔离容器，多任务在独立沙箱中并发执行。
  - 多账号同时生图、生视频、流式对话零互相阻塞，Cookie 与 Session 100% 隔离绝不串扰。
  - 内置智能账号冲突调度器，同账号自动互斥防踩踏，多账号自动并行跑满。
  - 可通过 `MUSE2API_CONCURRENCY` 随机器性能灵活调大并发上限（默认 2 并发）。
- 🔄 **多账号池与热连接亲和调度**
  - 支持导入无上限的 Muse 账号矩阵。
  - 基于热连接亲和（Warm-Tab Affinity）与 LRU 策略智能分发，兼顾 2 秒级极速响应与多号均衡消耗。
  - 遇到单号额度耗尽或会话异常时，自动标记并 0 秒无感故障转移至备用健康账号。
- 🛡️ **会话状态检测与云端 VM 保活**
  - 后台请求 `/api/session` 检查会话，并按需调用 `/api/hatch/vm/wake` 唤醒工作区；配置账号代理后，这些请求与浏览器使用同一出口。
  - 只保存上游实际返回的 Cookie 和到期时间，不会因检测成功而虚增有效期。上游未续签、会话被撤销或账号受限时，仍需在官网确认并重新导入。
- 🌐 **账号独立 HTTP / SOCKS5 代理**
  - 每个账号可配置不同的 HTTP 或 SOCKS5 代理及认证信息，并发任务的浏览器上下文与会话请求按账号隔离；代理失败不会静默回退直连。
- 🧩 **配套 Chrome 一键导号扩展**
  - 无需手工 F12 抓包，点一下扩展图标即刻将当前浏览器登录态（含 `HttpOnly` 核心 Cookie 与真实过期时间）提取并安全推送至账号池。
- 🖥️ **现代化深色运维面板（Web Console）与实时在线热升级**
  - 内置开箱即用的 Web UI，支持实时查看服务健康度、账号池额度与状态、一键全池保活、任务进度回放、媒体库管理与在线接口调试。
  - 媒体库的视频列表仅懒加载 JPEG 缩略图，点击封面或「打开」才加载该视频，关闭预览即释放播放器。缩略图由 FFmpeg 按需生成，缓存在 `data/thumbnails/`，删除媒体时同步清理；旧视频无需重新生成。Docker 镜像已包含 FFmpeg，手动部署需安装 `ffmpeg`；缺少依赖或视频损坏时显示播放占位，不会回退为预加载原视频。
  - **全网节点实时更新广播与一键升级**：当官方 GitHub 仓库发布新版本或修复时，所有已部署节点的管理后台顶部会自动弹出更新通知横幅，点击 **「⚡ 一键在线升级并重启」** 即可自动拉取最新代码并平滑重启（自动保留本地 `.env` 配置与账号数据）。

---

## 🚀 极速部署

### 方式一：Docker Compose（推荐，一行命令开箱即用）

默认直接拉取**上游原作者的 GHCR 预构建镜像**（Alpine 最小化，由 GitHub Actions 自动构建并推送），无需在本地编译：

| 来源 | 镜像地址 | 说明 |
| --- | --- | --- |
| GHCR（默认） | `ghcr.io/czg86389-hub/muse2api:latest` | 上游原作者发布，`docker-compose.yml` 默认使用 |
| Docker Hub | `<DOCKERHUB_USERNAME>/muse2api:latest` | 同一份镜像的 Docker Hub 副本；地址由仓库 Secrets 里的 `DOCKERHUB_USERNAME` 决定，上游未配置 Docker Hub 凭据时不存在 |
| 自建 / fork | `MUSE2API_IMAGE=<镜像地址>` | 在 `.env` 里覆盖，例如 `ghcr.io/<你的用户名>/muse2api:latest` |

标签：`latest`（main 最新）、`main`、`X.Y.Z`（`version.json` 的版本号，随 main 更新）、`vX.Y.Z` 与 `X.Y`（版本标签）、`sha-<40 位提交哈希>`（可复现）；均为 `linux/amd64` + `linux/arm64` 多架构镜像。

> 上游合并本仓库的构建工作流并完成首次发布后，默认镜像才能直接拉取。在此之前请用 `MUSE2API_IMAGE` 指向自己的镜像（例如 fork 的 GHCR），或用下文的本地构建覆盖层。

1. **克隆代码并进入目录**：
   ```bash
   git clone https://github.com/czg86389-hub/muse2api.git
   cd muse2api
   ```

2. **配置环境变量（可选）**：
   ```bash
   cp .env.example .env
   # 按需编辑 .env，建议修改 MUSE2API_KEY 为你自己的管理密钥
   ```

   Docker Compose 优先采用宿主环境或 `.env` 明确指定的 `MUSE2API_KEY`，请在同一处修改后重建容器。留空则在数据卷 `/app/data/muse2api.key` 自动生成并保存（默认对应宿主机 `./data/muse2api.key`，仅文件所有者可读写），在服务器本地查看。轮换自动密钥后旧密钥立即失效；请保留数据卷，不要把数据目录公开。

3. **拉取镜像并启动容器**：
   ```bash
   docker compose pull
   docker compose up -d
   ```
   升级到新版本同样是 `docker compose pull && docker compose up -d`（数据卷 `./data` 不受影响）。

   需要从本地源码构建镜像（改过源码，或想固定依赖）时，叠加构建覆盖层：
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build
   ```

4. **访问管理面板**：
   通过受信任的 HTTPS 地址或本机隧道打开 `/admin`，在面板粘贴密钥并保存。不要将密钥写入 URL。

#### 镜像自动构建（GitHub Actions）

`.github/workflows/docker-publish.yml` 负责构建与发布：

- 触发：`main` 分支推送、`v*.*.*` 标签推送、面向 `main` 的 PR（只构建 + 冒烟测试，不推送）、手动触发（`workflow_dispatch`，可选择是否推送）。
- 产物：`linux/amd64` + `linux/arm64` 的 Alpine 镜像，同时推送 GHCR（`ghcr.io/<仓库所有者>/muse2api`）与 Docker Hub（`<DOCKERHUB_USERNAME>/muse2api`）。
- 凭据：GHCR 用工作流自带的 `GITHUB_TOKEN`（已声明 `packages: write`）；Docker Hub 需在仓库 Secrets 配置 `DOCKERHUB_USERNAME` 与 `DOCKERHUB_TOKEN`，未配置时只推 GHCR。
- 自检：PR 与发布前都在容器内跑冒烟测试（`tini` / `chromium` / `ffmpeg` / 中文字体 / Python 依赖 / `import app`），发布后回拉镜像再测一次。

---

### 方式二：裸机 / VPS 部署（Ubuntu / Debian）

1. **安装系统依赖与 Chromium**：
   ```bash
   sudo apt-get update
   sudo apt-get install -y chromium ffmpeg fonts-wqy-zenhei python3 python3-pip python3-venv
   ```

2. **配置 Python 虚拟环境**：
   ```bash
   cd /opt/muse2api
   python3 -m venv venv
   source venv/bin/activate
   pip install -r requirements.txt
   ```

3. **配置 systemd 服务**：
   ```bash
   sudo cp deploy/muse2api.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now muse2api
   ```

4. **Nginx 反向代理配置（重要：防止 502 超时与流式卡顿）**：
   如使用 Nginx / 宝塔 / 1Panel 反代，务必将 `proxy_read_timeout` 调大至 `600s` 并关闭 `proxy_buffering`（详见 `deploy/nginx.example.conf`）：
   ```nginx
   location / {
       proxy_pass http://127.0.0.1:18610;
       proxy_read_timeout 600s;      # 避免生图/视频耗时较长被 Nginx 报 502 Bad Gateway
       proxy_send_timeout 600s;
       proxy_buffering off;          # 保证 SSE 对话流式打字机 0 延迟吐字
       client_max_body_size 200M;    # 支持视频/音频等大参考素材上传
       proxy_set_header Host $host;
       proxy_set_header X-Real-IP $remote_addr;
       proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
   }
   ```

### 小内存 VPS / 前置网关部署要点（Small VPS & front-key notes）

以下来自一台 2 vCPU / 2 GB 内存 VPS 上的实测（v1.6.12，systemd 裸机部署）。

- **服务只听 `127.0.0.1`，对外套一层独立的前置 key。** 管理接口和 `/v1` 共用 `MUSE2API_KEY`，发给下游就等于交出管理权。反代校验下游的前置 key，再换成内部 key 转发；只放 `/v1/*`，生成的媒体 `/v1/media/*` 免 key，其余一律 404。Caddy 示例（两把 key 从环境变量读，文件里不写密钥）：
  ```caddyfile
  api.example.com {
    @media {
      method GET HEAD
      path /v1/media/*
    }
    handle @media {
      reverse_proxy 127.0.0.1:18610
    }
    @authed {
      path /v1/*
      header Authorization "Bearer {$MUSE_FRONT_KEY}"
    }
    handle @authed {
      reverse_proxy 127.0.0.1:18610 {
        header_up Authorization "Bearer {$MUSE2API_KEY}"
        flush_interval -1
        transport http {
          read_timeout 720s
        }
      }
    }
    handle {
      respond 404
    }
  }
  ```
  管理页走 SSH 隧道：`ssh -L 18610:127.0.0.1:18610 <服务器>`，再开 `http://127.0.0.1:18610/admin`。
- **管理页不要用 `?key=` 打开。** 直接开 `/admin`，在页面的 API Key 输入框里粘贴即可（保存在本机浏览器）。带 `?key=` 的地址会原样写进 uvicorn 访问日志（journald / `docker logs`）、反代日志和浏览器历史。
- **参考图是本服务自己生成的媒体时，用 data URL 传。** 参考图 URL 只允许公网地址（防 SSRF），所以把 `http://127.0.0.1:18610/v1/media/xxx.webp` 或内网地址当 `image_url` 传给 `/v1/videos` 会被拒绝。先下载再转成 `data:image/webp;base64,...` 传；只有可信的单用户部署才考虑 `MUSE2API_REF_IMAGE_PRIVATE_FETCH=1`。
- **`POST /v1/images/tasks` 返回 HTTP 202 是正常受理**，按下文「v1.5.2」一节轮询；`POST /v1/videos` 返回 200 和 `status: queued`，同样轮询 `GET /v1/videos/{id}`。
- **并发要按账号数和内存定。** 没设置 `MUSE2API_CONCURRENCY` 时 `config.py` 的默认值是 8（`.env.example` 写的是 2）。每次对话或生成都要独占一个账号，所以只有一个账号时并发设多少都是串行，调大只会多占内存。2 GB 机器上服务（含 Chromium）空闲约 600 MB，对话 + 生图 + 文生视频一轮峰值约 870 MB：建议设为 `1`，加 swap，并在 systemd 里设 `OOMScoreAdjust=600`、`MemoryHigh=`（内存紧张时先回收、必要时先杀本服务，而不是 sshd 等关键进程）。
- **锁定版本部署时设 `MUSE2API_MANAGED_DEPLOYMENT=1`**：管理页的一键升级会拒绝执行（409），升级改为人工 `git checkout <commit>`、读 diff、重启。
- **`usage` 恒为 0**：muse.ai 网页不返回 token 数。需要计量时在网关侧按请求计数，或定期读 `POST /admin/accounts/{id}/quota` 的周额度百分比（约 8 秒，会占用生成锁，别频繁调）。

> English summary: bind to 127.0.0.1 and put a reverse proxy in front that checks a separate front key and swaps it for `MUSE2API_KEY` (the admin key); open `/admin` without `?key=` (it lands in access logs) and paste the key into the page; pass self-hosted reference images as data URLs (private/loopback URLs are rejected by design); `202` from `/v1/images/tasks` means accepted, poll it; with one account, concurrency > 1 only costs memory (code default is 8 when unset); set `MUSE2API_MANAGED_DEPLOYMENT=1` for pinned deployments; `usage` is always 0, meter elsewhere.

---

### 方式三：Windows 裸机部署（Win10 / Win11）

> 脚本本身只用 ASCII 字符，菜单与输出为英文，因此在任何语言的 Windows 控制台上都不会乱码；说明文字见本节。

1. **安装 Python 3.10+**：官网安装包，安装时勾选 *Add python.exe to PATH*。浏览器装 Chrome 或 Edge 其一即可，程序会自动探测（也可用 `MUSE2API_CHROMIUM` 指定路径）。

2. **创建虚拟环境并安装依赖**（CMD 或 PowerShell）：
   ```bat
   git clone https://github.com/czg86389-hub/muse2api.git
   cd muse2api
   python -m venv venv
   venv\Scripts\python.exe -m pip install -r requirements.txt
   copy .env.example .env
   ```

3. **用控制脚本启动（推荐）**：

   双击 `deploy\windows\muse2api.bat` 打开菜单，或带参数直接执行：

   ```bat
   deploy\windows\muse2api.bat start      :: 启动并在浏览器打开管理面板
   deploy\windows\muse2api.bat stop       :: 停止（含本实例浏览器残留清理）
   deploy\windows\muse2api.bat restart    :: 重启
   deploy\windows\muse2api.bat status     :: 查看状态（进程、归属、健康检查）
   ```

   `muse2api.bat` 只是包装器，实际逻辑在同目录的 `muse2api.ps1`（PowerShell 5.1，Windows 10 自带）。脚本会从 `.env` 读取 `MUSE2API_PORT`、`MUSE2API_CDP_PORT`、`MUSE2API_HOST`、`MUSE2API_PROFILE_ROOT`、`MUSE2API_KEY`，未配置时用默认值。

4. **手动命令行启动**（不使用脚本时）：
   ```bat
   venv\Scripts\python.exe -m uvicorn app:app --host 127.0.0.1 --port 18610
   ```
   用 `venv\Scripts\pythonw.exe` 代替 `python.exe` 可避免控制台黑框（脚本默认就是这样启动的，日志写入仓库根目录 `server.log`）。

5. **访问管理面板**：`http://127.0.0.1:18610/admin`（脚本会自动带上 `?key=`）。

**进程归属规则**（脚本防止误杀他人进程）：

- 判断“本仓库的服务”时，要求监听该端口的进程命令行是 `uvicorn app:app` 且端口匹配，并且该进程或其祖先进程是本仓库 `venv\Scripts` 下的解释器（Windows 的 venv 解释器是启动器，真正的监听进程是它的子进程，因此按祖先链判断）。
- 端口被别的程序占用时，`start` 与 `stop` 都只报告占用者（PID / 进程名 / 路径 / 命令行）并退出，不会动它。
- 端口上跑着 muse2api 但不是本脚本启动的（例如你手动敲过命令），`stop` 会拒绝并提示；确认无误后可用 `muse2api.bat stop -Force`。
- 浏览器清理只匹配**同时**带有本实例 profile 完整路径与 `--remote-debugging-port=<本实例 CDP 端口>` 的进程，所以另一个 checkout 的实例、以及你自己的浏览器窗口都不会被牵连。

**多实例并存**：不同 checkout 若要同时运行，请给每个实例配置不同的 `MUSE2API_PORT` 与 `MUSE2API_CDP_PORT`，并各自指定独立的 `MUSE2API_PROFILE_ROOT`（默认值 `%USERPROFILE%\muse2api-profiles` 是共享的）。

**其它注意**：浏览器 profile 默认在 `%USERPROFILE%\muse2api-profiles`，浏览器相关报错时可整个删除后重试。账号导入扩展在 Edge 上同样可用（`edge://extensions` 开发者模式加载 `extension/` 目录）。

---

## 🧩 账号导入（Chrome 扩展 / 油猴脚本）

> **v1.6.6 用户请务必手动升级插件：Chrome/Edge 扩展最低 1.0.2，油猴脚本最低 1.1.2。**
> 服务端更新不会自动替换已加载的扩展。下载本 Release 的 ZIP，覆盖原扩展目录文件，在 chrome://extensions / edge://extensions 点击“重新加载”；不同个人资料分别升级。弹窗标题旁应显示 **v1.0.2**。
> [下载扩展 1.0.2](https://github.com/czg86389-hub/muse2api/releases/download/v1.6.6/muse2api-chrome-extension-v1.6.6.zip)。只有 hatch_sess 是导入必要项；hatch_vml 和 hatch_gw 缺失不能据此判定未登录。重新导入后再点击账号“测试”。
>
> **Manual extension upgrade required:** extension 1.0.2+ / userscript 1.1.2+. A server update does not upgrade unpacked extensions. Replace files in the original folder and click Reload, separately for every browser profile.


### 方式 A：Chrome / Edge 扩展
项目内置了专用 Chrome 导号扩展（目录位于 `extension/`），告别复杂的 F12 Cookie 提取：

1. 打开 Chrome / Edge 浏览器，访问 `chrome://extensions`，开启右上角的 **「开发者模式」**。
2. 点击 **「加载已解压的扩展程序」**，选择本项目中的 `extension` 目录。
3. 在该浏览器中登录 [muse.ai](https://muse.ai/) 至聊天主界面。
4. 点击浏览器右上角插件图标，填入你的服务地址（例如 `http://1.2.3.4:18610`）和 `MUSE2API_KEY`。
5. 点击 **「读取并导入」**，秒级同步入库！

### 方式 B：Tampermonkey 油猴脚本（跨浏览器免安装扩展）
对于不想开启开发者模式或使用 Firefox / Safari 的用户，推荐直接使用油猴脚本一键安装：

👉 **[⚡ 点击一键安装油猴脚本 (Raw UserJS)](https://raw.githubusercontent.com/czg86389-hub/muse2api/main/tools/muse2api_cookie_importer.user.js)**

1. 在浏览器安装 [Tampermonkey](https://www.tampermonkey.net/) 插件。
2. 点击上方 **「⚡ 点击一键安装油猴脚本」** 链接，Tampermonkey 将自动弹出安装窗口，点击「安装」即可（无需手动复制粘贴代码）。
3. 打开 [muse.ai](https://muse.ai/) 网页，右下角将出现 **「⚡」** 悬浮图标，点击即可展开配置面板并一键推送入库（亦支持自动复制剪贴板兜底）。

---

## 📖 API 调用示例

### 账号独立代理 / Per-account proxy

在账号池点击账号旁的 **代理 / Proxy**：

1. 选择 **指定代理 / Use a proxy**，直接粘贴完整链接，例如 `socks5://your-user:your-password@proxy.example.com:1080`。用户名和密码会自动解析；也可展开可选的手动认证项分开填写。
2. 立即点击 **测试连通性 / Test connection**，无需先保存或重新打开窗口。结果分别显示代理连通性、出口 IP 与 Muse 会话状态；测试不同的未保存配置不会改变账号已保存的代理、健康状态或代理检测记录；测试内容与已保存代理一致时会更新该代理的检测记录。确认后再点击 **保存 / Save**，下次请求生效。
3. 继续使用账号的 **测试 / Test** 按钮，确认浏览器能加载聊天输入框。会话验证成功不保证上游一定允许某次图片或视频生成。

支持 HTTP 代理端点（可选 Basic 认证）与 SOCKS5 代理端点（可选用户名/密码认证），例如 `http://proxy.example.com:8080`、`socks5://proxy.example.com:1080` 或 `socks5h://proxy.example.com:1080`。SOCKS5 的目标主机名经代理解析；HTTPS 网站照常支持。**HTTPS 代理端点、VLESS、VMess 与订阅链接暂不支持直接填写**；使用 Clash/Mihomo 等工具时，应填部署服务器可访问的 HTTP 或 SOCKS5 代理入口。`127.0.0.1:7890` 指的是部署服务器自身，不是导入 Cookie 的电脑。没有配置代理的旧账号保持原有网络行为。

聊天、生图、视频、浏览器下载、账号检测、额度查询、会话续签与 VM 唤醒使用账号代理。代理断线、认证失败或浏览器上下文创建失败会报告错误，**不会静默回退直连**。账号切换同时切换代理。外部参考图在账号选取前按现有安全策略预取，继续执行公网地址、重定向与 DNS 重绑定防护，不承诺任意参考图 URL 都通过账号代理。

账号忙碌时修改代理会返回 HTTP 409，请等待当前任务结束。修改后，下次请求会重建连接，不复用旧节点。代理连通性与账号会话是不同状态：HTTP 407、连接超时不会直接把 Cookie 标成失效；代理测试也不会覆盖账号已有的认证结果。

完整链接中的认证信息优先于手动认证字段；用户名或密码中的 `@`、`#`、`/` 等特殊字符应使用 URL 百分号编码。保存后地址规范化为不含认证信息的形式，重新打开不会回显密码。

代理密码与 Cookie 一起保存在本机 `data/accounts.json`，应保护此目录及备份。接口、日志和页面不回显密码。修改时地址与用户名不变，密码留空表示保留；改变地址或用户名时应重新输入认证密码。选择 **默认网络 / Default network** 或 **移除代理 / Remove proxy** 清除配置并恢复默认网络。

管理 API 示例（需鉴权）：

```http
PATCH /admin/accounts/{account_id}
Content-Type: application/json
Authorization: Bearer <MUSE2API_KEY>

{
  "proxy": {
    "server": "http://proxy.example.com:8080",
    "username": "your-proxy-user",
    "password": "your-proxy-password"
  }
}
```

省略 `proxy` 不修改设置；提交 `{"proxy": null}` 移除代理。`POST /admin/accounts` 也接受同一 `proxy` 对象，包括为本次批量导入设置相同代理。响应仅包含服务器、用户名和 `has_password`，不返回密码。

```http
POST /admin/accounts/{account_id}/proxy/test
Authorization: Bearer <MUSE2API_KEY>
```

不带请求体时测试已保存代理。要测试尚未保存的代理，发送 `Content-Type: application/json` 和 `{"proxy":{"server":"socks5://your-user:your-password@proxy.example.com:1080"}}`；`server` 同样支持完整 HTTP/SOCKS5h 链接，旧版分栏认证仍兼容。响应 `tested_saved_proxy=false` 表示测试内容不同于当前保存代理，账号保存内容不变；为 `true` 时会更新当前代理的检测记录。

从 1.6.8 升级后，之前未保存检测结果的账号需要重新点击一次“测试连通性”。空记录会显示“代理未测试”，完成实际检测后才显示“代理已连通”或“代理未通过”，不会自动将未知状态标成成功。

先测试再保存时，服务端可沿用当前进程内 5 分钟内的实测记录；必须是同一账号、相同节点与认证、相同登录 Cookie。改动配置、换 Cookie、过期或服务重启后不会沿用旧成功。只复用实际结果，测试失败不会被改成成功；这不代表账号浏览器或生成能力已验证。

该测试通过所选代理访问无 Cookie 的 HTTPS 出口检测，再验证 Muse 会话；返回的 `proxy_reachable`、`exit_ip`、`session_ok` 与 `workspace_status` 分别表示各层结果。既无临时配置又无已保存代理时返回 400，账号忙碌时返回 409。此操作不生成内容，也不消耗图片/视频生成额度。

**English:** Each account can use its own HTTP proxy with optional Basic authentication or a SOCKS5 proxy with optional username/password authentication. Select **Use a proxy**, paste a full URL such as `socks5://your-user:your-password@proxy.example.com:1080`, and click **Test connection** immediately. Saving and reopening are not required. Tests of a different unsaved route leave the saved route, account health and saved test status unchanged. Testing the exact saved configuration updates its connectivity record; click **Save** separately to apply the route. Manual credential fields remain optional. Credentials in the URL take precedence; percent-encode special characters. Both `socks5://` and `socks5h://` proxy origins are accepted, and target hostnames are resolved by the proxy. HTTPS sites are supported; HTTPS proxy endpoints, VLESS/VMess and subscription URLs are not supported directly. The proxy address must be reachable from the deployment server. A proxy failure never falls back to direct access. Unconfigured accounts retain their existing network behavior. Active accounts cannot change proxies (HTTP 409); the next request recreates the context after a saved change. Keep the password blank only to preserve it with an unchanged server and username. Neither API responses nor logs expose it. Saving the exact configuration may adopt a server-observed result from the last five minutes in the same process, bound to the account, route, credentials and cookies. Changed/expired inputs never inherit success, and failed results remain failed. The test API accepts an optional `{"proxy":{"server":"socks5://your-user:your-password@proxy.example.com:1080"}}` body for a draft test; an empty body retains saved-proxy testing. The proxy test reports connectivity, egress IP and Muse session status separately; it does not prove generation capability or replace the account's browser test.

---

所有受保护接口均需在 Header 中携带：
```http
Authorization: Bearer <你的MUSE2API_KEY>
```
也支持 Anthropic 协议客户端常用的 `x-api-key: <你的MUSE2API_KEY>` 请求头。

### 1. 对话补全（Chat Completions）

```bash
curl -X POST "http://localhost:18610/v1/chat/completions" \
  -H "Authorization: Bearer m2a_your_secret_key" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "muse-spark",
    "messages": [
      {"role": "user", "content": "写一首关于赛博朋克与霓虹夜雨的七言绝句"}
    ],
    "stream": false
  }'
```

### 1.1 Anthropic Messages API（`/v1/messages`）

提供 Anthropic `/v1/messages` 兼容端点，支持流式（SSE）与非流式返回，鉴权支持 `x-api-key` 或 `Authorization: Bearer` 请求头。

> **能力边界说明**：与 `/v1/responses` 一致，`/v1/messages` **仅支持纯文本对话，不支持结构化工具调用**。请求中的历史 `tool_use` / `tool_result` 内容块仅会被扁平化为纯文本上下文，不会处理 `tools` 定义，输出也固定返回纯文本块（`text` / `text_delta`）与 `stop_reason: "end_turn"`。因此**不适用于依赖结构化 `tool_use` 闭环的 Agent 场景**（如 Claude Code / Cursor Agent 的工具执行流程），仅适合纯文本对话场景。

```bash
curl -X POST "http://localhost:18610/v1/messages" \
  -H "x-api-key: m2a_your_secret_key" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4",
    "max_tokens": 1024,
    "messages": [
      {"role": "user", "content": "用三句话介绍 FastAPI"}
    ],
    "stream": false
  }'
```

离线回归检查（无需真实账号与网络）：

```bash
python tests/test_anthropic_messages.py
```

### 2. 文生图（Image Generation）

```bash
curl -X POST "http://localhost:18610/v1/images/generations" \
  -H "Authorization: Bearer m2a_your_secret_key" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "muse-image",
    "prompt": "一只穿着反重力宇航服的机械柴犬，电影级光影，8k分辨率",
    "size": "16:9",
    "response_format": "url"
  }'
```

**响应示例**：
```json
{
  "created": 1790148495,
  "data": [
    {
      "revised_prompt": "一只穿着反重力宇航服的机械柴犬，电影级光影，8k分辨率",
      "url": "http://localhost:18610/v1/media/img_abc123.webp",
      "kind": "image",
      "bytes": 54210
    }
  ]
}
```

多图参考使用 `images` 数组（最多 10 个素材；单个不超过 40 MiB、合计不超过 100 MiB，详见下方「参考素材」）；服务会按数组顺序逐张上传，并在全部附件得到网页确认后才发送提示词。`images` 不可与 `image` / `reference_image` 等旧版单图字段混用：

```bash
curl -X POST "http://localhost:18610/v1/images/generations" \
  -H "Authorization: Bearer m2a_your_secret_key" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "muse-image",
    "prompt": "结合第一张图的主体与第二张图的配色生成海报",
    "images": [
      {"url": "https://example.com/subject.png"},
      {"url": "https://example.com/style.png"}
    ],
    "response_format": "url"
  }'
```

`/v1/images/edits` 的 multipart 请求可以重复提交同名的 `image` 字段：

```bash
curl -X POST "http://localhost:18610/v1/images/edits" \
  -H "Authorization: Bearer m2a_your_secret_key" \
  -F "prompt=结合两张参考图生成一张新图" \
  -F "image=@subject.png" \
  -F "image=@style.png"
```

### 3. 文生视频 / 图生视频（Videos）

- **第一步：创建生成任务**
  ```bash
  curl -X POST "http://localhost:18610/v1/videos" \
    -H "Authorization: Bearer m2a_your_secret_key" \
    -H "Content-Type: application/json" \
    -d '{
      "prompt": "金色的枫叶在微风中轻盈飘落，阳光穿透树梢",
      "duration": 20,
      "aspect_ratio": "16:9"
    }'
  ```
  返回任务 ID：`{"id": "task_xyz789", "status": "queued"}`

  - `duration`：4–30 秒（Muse Video 2 单段上限 30 秒，超出自动收紧到边界；官方建议约 10 秒质量最好，13–29 秒一条出比拆段效果好）。
  - `aspect_ratio`（或 `size`）：`21:9` / `16:9` / `4:3` / `1:1` / `3:4` / `9:16`，`1280x720` 这类像素尺寸按最接近的比例处理。
  - `model`：`muse-video` 或 `muse-video-2.0`（同一条网页通道）。

  多图参考视频在同一个请求中使用有序的 `images` 数组（参考视频 / 音频见下方「参考素材」一节）；提示词里可以用 `@Image1`、`@Image2` 指代第几张图：
  ```bash
  curl -X POST "http://localhost:18610/v1/videos" \
    -H "Authorization: Bearer m2a_your_secret_key" \
    -H "Content-Type: application/json" \
    -d '{
      "prompt": "@Image1 的主体在 @Image2 的场景与配色中运动",
      "images": [
        {"url": "https://example.com/start.png"},
        {"url": "https://example.com/style.png"}
      ],
      "duration": 6,
      "size": "16:9"
    }'
  ```

- **第二步：轮询任务进度**
  ```bash
  curl "http://localhost:18610/v1/videos/task_xyz789" \
    -H "Authorization: Bearer m2a_your_secret_key"
  ```
  完成时返回：
  ```json
  {
    "id": "task_xyz789",
    "status": "succeeded",
    "progress": 100,
    "result": {
      "url": "http://localhost:18610/v1/media/vid_xyz789.mp4"
    }
  }
  ```

- **第三步：取回成片（OpenAI Videos 兼容）**
  ```bash
  curl -L "http://localhost:18610/v1/videos/task_xyz789/content" \
    -H "Authorization: Bearer m2a_your_secret_key" -o out.mp4
  ```
  返回 `video/mp4` 文件流，支持 `HEAD` 与 `Range`（可边下边播）。OpenAI Videos 客户端、
  New API / One API 这类网关在拿不到上游直链时会退回请求这个地址；有这个路由之后网关
  可以直接代理成片，不会再把结果地址写成它自己的 `/content`（那会形成代理回环，取片恒
  返回 `410 Artifact content is no longer available`）。

---

## 🎞️ 参考素材：图片 / 视频 / 音频 / 文档

生图、图像编辑、图片任务与视频接口都可以附带参考素材，限制与 muse.ai 网页端一致：

| 项目 | 限制 |
|---|---|
| 数量 | 每次最多 10 个（所有字段合计） |
| 单个大小 | 40 MiB；合计 100 MiB |
| 图片 | jpg / png / gif / webp / heic / heif / avif |
| 视频 | mp4 / mov / webm / 3gp，时长不超过 120 秒（mp4/mov 会预先校验） |
| 音频 | mp3 / wav / m4a / ogg / flac / aac / opus |
| 文档 | pdf / doc / docx |

- JSON 字段：`images`（可混放任意素材）、`videos`、`audios`、`files`，按此顺序依次上传；每项可以是 URL、Data URL、Base64，或 `{"url": ...}` / `{"video_url": ...}` / `{"audio_url": ...}` 对象。
- 类型取 Data URL / 响应头 / multipart 声明的 MIME；声明为空或 `application/octet-stream` 时按文件头识别。
- `/v1/images/edits` 的 multipart 可重复提交 `image`、`video`、`audio`、`file` 字段。
- 视频任务若第一个素材是图片，以它作为主要起始画面；成品绝不会是本次上传的素材本身（按内容哈希排除）。
- 提示词可用官方写法 `@Image1` / `@Video1` / `@Audio1`（按类型、按上传顺序编号），旧写法 `[图1]` / `[视频1]` / `[音频1]` 同样可用。
- `/v1/videos` 的 `video_mode`：`edit` = 按要求修改参考视频、不续拍（参考视频自动排到第一个附件）；`extend` = 接着参考视频结尾往下拍；不填时按提示词理解。

```bash
curl -X POST "http://localhost:18610/v1/videos"   -H "Authorization: Bearer m2a_your_secret_key"   -H "Content-Type: application/json"   -d '{
    "prompt": "把 @Video1 里跳舞的女人换成 @Image1 里的男孩，动作和场景不变",
    "videos": [{"url": "https://example.com/dance.mp4"}],
    "images": [{"url": "https://example.com/boy.jpg"}],
    "video_mode": "edit",
    "duration": 5,
    "aspect_ratio": "9:16"
  }'
```

```bash
curl -X POST "http://localhost:18610/v1/videos"   -H "Authorization: Bearer m2a_your_secret_key"   -H "Content-Type: application/json"   -d '{
    "prompt": "参考视频的运镜节奏，配合音频的情绪，生成一段新的城市夜景",
    "videos": [{"url": "https://example.com/ref.mp4"}],
    "audios": [{"url": "https://example.com/bgm.mp3"}],
    "duration": 8,
    "size": "16:9"
  }'
```

Nginx 反代需把 `client_max_body_size` 调到 200M 左右，否则大素材会被 413 拒绝。

---

## ⚙️ 环境变量配置一览

| 变量名 | 默认值 | 作用与说明 |
|---|---|---|
| `MUSE2API_KEY` | 自动生成 | 管理控制台与 API 鉴权密钥（以 `m2a_` 开头） |
| `MUSE2API_HOST` | `127.0.0.1` | 监听 IP（Docker 内建议 `0.0.0.0`） |
| `MUSE2API_PORT` | `18610` | 服务运行端口 |
| `MUSE2API_PUBLIC_BASE` | `空` | 对外完整 URL 前缀，留空时前端自动识别访问来源 |
| `MUSE2API_CHROMIUM` | `chromium` | 浏览器可执行程序完整路径 |
| `MUSE2API_CDP_PORT` | `19210` | 内部 CDP 调试通信端口 |
| `MUSE2API_CONCURRENCY` | `2` | 最大并发生成任务数（支持随服务器资源自由调高，默认 2） |
| `MUSE2API_IMAGE_TIMEOUT` | `240` | 生图超时上限（秒） |
| `MUSE2API_VIDEO_TIMEOUT` | `600` | 生视频超时上限（秒） |
| `MUSE2API_CHAT_TIMEOUT` | `300` | 对话生成超时上限（秒） |
| `MUSE2API_BUSY_RETRIES` | `3` | muse.ai 回复“视频/图片服务过载、503、暂时不可用”时额外重试的次数（0 = 不重试）；拒绝生成、地区不支持、额度不足不重试 |
| `MUSE2API_BUSY_RETRY_DELAY` | `20` | 上述重试前的等待秒数 |
| `MUSE2API_BUSY_RETRY_MIN_REMAINING` | `180` | 剩余生成时限少于该秒数（加等待时间）时不再重试，直接返回失败 |
| `MUSE2API_VIDEO_HEDGE` | `1` | muse.ai 最近出现过“过载/503”时，视频同时在 2 个空闲账号上生成，先出片者为准，另一路立即取消；设为 `0` 关闭。只影响视频，且要求至少 2 个空闲账号和 1 个空闲并发槽位 |
| `MUSE2API_VIDEO_HEDGE_WINDOW` | `1200` | 最近一次过载回复后多少秒内保持并行模式（重启后会从最近的任务记录恢复） |
| `MUSE2API_VIDEO_HEDGE_LEASE_TIMEOUT` | `5` | 第二路等待空闲账号的最长秒数，等不到就只跑一路 |
| `MUSE2API_REF_IMAGE_LOCAL_FILES` | `0` | 默认禁止读取服务器本地路径；仅可信单用户部署可显式设为 `1` 恢复 |
| `MUSE2API_REF_IMAGE_PRIVATE_FETCH` | `0` | 默认仅允许公网 URL，并逐跳检查 DNS/重定向、固定已检查 IP、不使用环境代理；显式设为 `1` 才允许私网/本机 URL |
| `MUSE2API_ESTIMATE_USAGE` | `0` | 对话接口（chat / responses / messages）的 `usage` 默认全 0（muse.ai 网页不给 token 数）；设为 `1` 时按字符粗估（CJK 每字 1，其余每 4 字符 1），并加响应头 `X-Muse2api-Usage: estimated`。只是估算，不是上游计量 |

两个开关默认均为 `0`：所有生图、图像编辑、图片任务及视频接口都禁止服务器本地路径和私网/本机 URL。Data URL、有效 Base64 和公网 URL 正常使用。只有确认调用方可信且确有需要时，才显式设为 `1` 恢复对应旧能力。
策略拒绝、下载失败、MIME 或大小不合规都会在提交任务前返回 HTTP 400，不会创建一个随后才失败的后台任务。

参考图安全回归检查（模拟 DNS 和 HTTP，无真实网络或账号）：

```bash
python tests/test_ref_image_safety.py
```

管理后台前端源码位于 `web/` 目录（零 Node 依赖），修改后台页面后请使用标准库脚本重新构建单文件 `admin.html` 并校验一致性：

```bash
python3 tools/build_admin.py
python3 tools/build_admin.py --check
```

---

## 🔒 安全与隐私声明

- **零数据外泄**：本软件全部数据（包括账号凭据、任务队列、媒体文件）均持久化在本地 `data/` 目录中，不依赖任何第三方遥测或外部中转服务。
- **开源合规**：本项目仅供技术交流、系统自动化运维研究与自动化测试。请勿将本项目用于违反 Meta 平台服务条款或任何国家法律法规之用途。

---

## 👥 贡献者致谢 (Contributors)

<p align="center">
  <a href="https://github.com/czg86389-hub/muse2api/graphs/contributors">
    <img src="web/contributors.svg" width="100%" alt="MUSE2API All 34 Contributors" />
  </a>
</p>

感谢以下开发者对 MUSE2API 的代码贡献、问题定位与功能优化（按合入顺序排列）：

- <img src="https://avatars.githubusercontent.com/u/99266074?s=48&v=4" width="20" height="20" align="absmiddle" alt="@cpt-kenvie" /> **[@cpt-kenvie](https://github.com/cpt-kenvie)** (PR [#2](https://github.com/czg86389-hub/muse2api/pull/2)) —— 修复 Docker Compose 读取 `.env` 环境变量与示例配置覆盖问题
- <img src="https://avatars.githubusercontent.com/u/98939852?s=48&v=4" width="20" height="20" align="absmiddle" alt="@djs-91" /> **[@djs-91](https://github.com/djs-91)** (PR [#9](https://github.com/czg86389-hub/muse2api/pull/9)) —— 修复未配置 `MUSE2API_PUBLIC_BASE` 时 Base URL 坍缩导致管理页地址解析异常
- <img src="https://avatars.githubusercontent.com/u/59594712?s=48&v=4" width="20" height="20" align="absmiddle" alt="@toby-bridges" /> **[@toby-bridges](https://github.com/toby-bridges)** (PR [#8](https://github.com/czg86389-hub/muse2api/pull/8)) —— 适配 muse.ai 现网中文 UI、修复附件上传确认与 Stop 状态误判、强化视频成品与封面防误选
- <img src="https://avatars.githubusercontent.com/u/124897774?s=48&v=4" width="20" height="20" align="absmiddle" alt="@LF2023" /> **[@LF2023](https://github.com/LF2023)** (PR [#18](https://github.com/czg86389-hub/muse2api/pull/18)) —— 修复视频生成仅凭 tid 命中封面静帧问题，规范预期匹配与防误选机制
- <img src="https://avatars.githubusercontent.com/u/66822162?s=48&v=4" width="20" height="20" align="absmiddle" alt="@wuliaolaozi" /> **[@wuliaolaozi](https://github.com/wuliaolaozi)** (PR [#27](https://github.com/czg86389-hub/muse2api/pull/27)) —— 适配中英文额度查询，修复额度读取与管理页错误提示
- <img src="https://avatars.githubusercontent.com/u/43057312?s=48&v=4" width="20" height="20" align="absmiddle" alt="@CarloCPP" /> **[@CarloCPP](https://github.com/CarloCPP)** (PR [#6](https://github.com/czg86389-hub/muse2api/pull/6), [#26](https://github.com/czg86389-hub/muse2api/pull/26)) —— 贡献 Tampermonkey 油猴一键导号脚本、放宽必要 Cookie 校验至 session 凭证与一键安装
- <img src="https://avatars.githubusercontent.com/u/7593131?s=48&v=4" width="20" height="20" align="absmiddle" alt="@gr219" /> **[@gr219](https://github.com/gr219)** (PR [#31](https://github.com/czg86389-hub/muse2api/pull/31)) —— 为管理后台及 Chrome 扩展提供中英文国际化双语动态切换支持
- <img src="https://avatars.githubusercontent.com/u/169969531?s=48&v=4" width="20" height="20" align="absmiddle" alt="@Yeadon8888" /> **[@Yeadon8888](https://github.com/Yeadon8888)** (PR [#32](https://github.com/czg86389-hub/muse2api/pull/32), [#60](https://github.com/czg86389-hub/muse2api/pull/60)) —— 增加有序多参考图生图/编辑/图生视频支持，保留未分配会话响应中的 Cookie 轮换
- <img src="https://avatars.githubusercontent.com/u/36265525?s=48&v=4" width="20" height="20" align="absmiddle" alt="@pandalaohe" /> **[@pandalaohe](https://github.com/pandalaohe)** (PR [#24](https://github.com/czg86389-hub/muse2api/pull/24)) —— 提供参考图本地文件与私网 URL 安全策略、重定向复查和 DNS 重绑定防护
- <img src="https://avatars.githubusercontent.com/u/74436633?s=48&v=4" width="20" height="20" align="absmiddle" alt="@QuartzWarrior" /> **[@QuartzWarrior](https://github.com/QuartzWarrior)** (PR [#25](https://github.com/czg86389-hub/muse2api/pull/25)) —— 贡献账号独立 HTTP 代理基础、认证转接、配置界面与隔离回归测试
- <img src="https://avatars.githubusercontent.com/u/205754028?s=48&v=4" width="20" height="20" align="absmiddle" alt="@Roins-hub" /> **[@Roins-hub](https://github.com/Roins-hub)** (PR [#40](https://github.com/czg86389-hub/muse2api/pull/40)) —— 新版 Muse 输入区兼容、视频/音频/文档参考素材支持
- <img src="https://avatars.githubusercontent.com/u/48200602?s=48&v=4" width="20" height="20" align="absmiddle" alt="@WXJJ0520" /> **[@WXJJ0520](https://github.com/WXJJ0520)** (PR [#48](https://github.com/czg86389-hub/muse2api/pull/48)) —— 限定当前输入区域的发送按钮，修复侧栏历史误匹配并增加真实 Chromium 回归
- <img src="https://avatars.githubusercontent.com/u/60731384?s=48&v=4" width="20" height="20" align="absmiddle" alt="@ALight777" /> **[@ALight777](https://github.com/ALight777)** (PR [#51](https://github.com/czg86389-hub/muse2api/pull/51), [#55](https://github.com/czg86389-hub/muse2api/pull/55), [#57](https://github.com/czg86389-hub/muse2api/pull/57), [#58](https://github.com/czg86389-hub/muse2api/pull/58)) —— 当前窗口 Cookie 存储区隔离、独立排队预算、真实版本报告与只读更新检查、视频缩略图
- <img src="https://avatars.githubusercontent.com/u/114595163?s=48&v=4" width="20" height="20" align="absmiddle" alt="@Aster110" /> **[@Aster110](https://github.com/Aster110)** (PR [#66](https://github.com/czg86389-hub/muse2api/pull/66), [#67](https://github.com/czg86389-hub/muse2api/pull/67)) —— 补充小内存 VPS 与前置双 Key 网关部署要点，新增可选的对话用量估算（`MUSE2API_ESTIMATE_USAGE`）及离线单测
- <img src="https://avatars.githubusercontent.com/u/33584939?s=48&v=4" width="20" height="20" align="absmiddle" alt="@hikenshi" /> **[@hikenshi](https://github.com/hikenshi)** (Issue [#68](https://github.com/czg86389-hub/muse2api/issues/68)) —— 排查并定位 Docker 环境下 Chromium / `chrome_crashpad` 僵尸进程累积问题并提供根因修复方案
- <img src="https://avatars.githubusercontent.com/u/291273753?s=48&v=4" width="20" height="20" align="absmiddle" alt="@The-Roundtable-king" /> **[@The-Roundtable-king](https://github.com/The-Roundtable-king)** (PR [#65](https://github.com/czg86389-hub/muse2api/pull/65)) —— 新增 Anthropic `/v1/messages` 纯文本对话兼容端点、`x-api-key` 鉴权与离线回归测试
- <img src="https://avatars.githubusercontent.com/u/97792708?s=48&v=4" width="20" height="20" align="absmiddle" alt="@mianfeikejiwl" /> **[@mianfeikejiwl](https://github.com/mianfeikejiwl)** (PR [#72](https://github.com/czg86389-hub/muse2api/pull/72)) —— 新增 OpenAI Videos 兼容的 `GET`/`HEAD /v1/videos/{task_id}/content` 取片路由，解决网关代理回环 410 问题
- <img src="https://avatars.githubusercontent.com/u/28707029?s=48&v=4" width="20" height="20" align="absmiddle" alt="@camelys624" /> **[@camelys624](https://github.com/camelys624)** (PR [#74](https://github.com/czg86389-hub/muse2api/pull/74)) —— 重构管理后台信息架构与 UI/UX（侧边栏导航、系统设置页、任务与媒体库筛选分页、账号 Toggle 与折叠操作菜单），并引入零依赖 `web/` 模块化构建脚本
- <img src="https://avatars.githubusercontent.com/u/78256338?s=48&v=4" width="20" height="20" align="absmiddle" alt="@miaocell" /> **[@miaocell](https://github.com/miaocell)** (PR [#59](https://github.com/czg86389-hub/muse2api/pull/59)) —— 新增 Windows 10/11 裸机部署文档与 `deploy/windows` 一键启停控制脚本（严格校验进程归属与独立 Profile）
- <img src="https://avatars.githubusercontent.com/u/194059172?s=48&v=4" width="20" height="20" align="absmiddle" alt="@qingxingLi" /> **[@qingxingLi](https://github.com/qingxingLi)** (PR [#77](https://github.com/czg86389-hub/muse2api/pull/77)) —— 为 `/v1/chat/completions` 与 `/v1/responses` 增加 `image_url` / `input_image` 多模态图片上传与离线回归测试
- <img src="https://avatars.githubusercontent.com/u/206566255?s=48&v=4" width="20" height="20" align="absmiddle" alt="@PIRLO0204" /> **[@PIRLO0204](https://github.com/PIRLO0204)** (PR [#79](https://github.com/czg86389-hub/muse2api/pull/79)) —— 修复中文首帧生成回复在视频附件延迟挂载前被误判为纯文字拒答的问题
- <img src="https://avatars.githubusercontent.com/u/62228193?s=48&v=4" width="20" height="20" align="absmiddle" alt="@falser101" /> **[@falser101](https://github.com/falser101)** (PR [#86](https://github.com/czg86389-hub/muse2api/pull/86))、**[@EvanYan1024](https://github.com/EvanYan1024)** (PR [#80](https://github.com/czg86389-hub/muse2api/pull/80), [#92](https://github.com/czg86389-hub/muse2api/pull/92))、**[@hhui0001](https://github.com/hhui0001)** (PR [#83](https://github.com/czg86389-hub/muse2api/pull/83)) —— 适配 muse.ai 视频懒加载封面查看器取流与内置通道自动确认；贡献两段式状态气泡识别、7 天视频额度冷却与全池冷却 503 快败、参考图 8 MiB 内联预算预压缩、丢附件 30s 兜底及异代理送达换号
- <img src="https://avatars.githubusercontent.com/u/18278604?s=48&v=4" width="20" height="20" align="absmiddle" alt="@joslynSmall" /> **[@joslynSmall](https://github.com/joslynSmall)** (Issue [#84](https://github.com/czg86389-hub/muse2api/issues/84)) —— 定位并提供 `ensure_page` 弱网单次导航卡住时的两阶段自动重导航方案
- <img src="https://avatars.githubusercontent.com/u/3941038?s=48&v=4" width="20" height="20" align="absmiddle" alt="@breakplus" /> **[@breakplus](https://github.com/breakplus)** (Issue [#85](https://github.com/czg86389-hub/muse2api/issues/85)) —— 定位并提供助手后台检索/多阶段输出在 5 秒停顿后提前截断 `chat_stream` 的修复方案
- <img src="https://avatars.githubusercontent.com/u/65352820?s=48&v=4" width="20" height="20" align="absmiddle" alt="@p369349074" /> **[@p369349074](https://github.com/p369349074)** (PR [#87](https://github.com/czg86389-hub/muse2api/pull/87), [#88](https://github.com/czg86389-hub/muse2api/pull/88)) —— 修复镜像托管部署同版本提交差异误报升级、公开更新检查误置登录态及粘贴 API Key 验真交互问题
- <img src="https://avatars.githubusercontent.com/u/191546630?s=48&v=4" width="20" height="20" align="absmiddle" alt="@laolaoshiren" /> **[@laolaoshiren](https://github.com/laolaoshiren)** (PR [#89](https://github.com/czg86389-hub/muse2api/pull/89)) —— 贡献滚动 24h 视频额度耗尽检测、账号级动态冷却、24h 视频均衡选号与任务内无缝换号机制
- <img src="https://avatars.githubusercontent.com/u/46592377?s=48&v=4" width="20" height="20" align="absmiddle" alt="@puyujian" /> **[@puyujian](https://github.com/puyujian)** (PR [#95](https://github.com/czg86389-hub/muse2api/pull/95)) —— 贡献两段式生成中状态语区分、Muse Video 2 服务端错误识别与单账号风控/定时任务异常自动换号
- <img src="https://avatars.githubusercontent.com/u/7278262?s=48&v=4" width="20" height="20" align="absmiddle" alt="@blueslmj" /> **[@blueslmj](https://github.com/blueslmj)** (PR [#97](https://github.com/czg86389-hub/muse2api/pull/97)) —— 贡献每周视频生成上限话术识别、拒答分支前置额度拦截与自动换号机制
- <img src="https://avatars.githubusercontent.com/u/142058098?s=48&v=4" width="20" height="20" align="absmiddle" alt="@aier2023" /> **[@aier2023](https://github.com/aier2023)** (Issue [#98](https://github.com/czg86389-hub/muse2api/issues/98)) —— 排查并提供视频生成过渡确认气泡被提前误判为拒答的实测定位与修复验证
- <img src="https://avatars.githubusercontent.com/u/133436357?s=48&v=4" width="20" height="20" align="absmiddle" alt="@shixiawuheng" /> **[@shixiawuheng](https://github.com/shixiawuheng)** (Issue [#99](https://github.com/czg86389-hub/muse2api/issues/99)) —— 提出并梳理更新链路独立 GitHub 加速前缀、代理隔离与私有 Token 防外泄方案

欢迎大家提交 PR 与 Issue，共同把项目打磨得更强更好用！

---

## 📄 开源许可证

本项目基于 [MIT License](LICENSE) 开源发布。


## 媒体选择回归测试

修复上传参考图被误判为生成结果、下载过程被页面其他媒体覆盖的问题。
测试使用独立临时 Chromium profile 和本地合成 DOM，不访问 Muse、不读取账号、不会消耗生成额度。
安装项目依赖和 Chromium 后，从仓库根目录运行：

```bash
python tests/test_media_selection.py
```

如浏览器不在 PATH，可设置 `MUSE2API_CHROMIUM` 为可执行文件路径。
覆盖上传预览排除、结果去重、历史附件排除、精确来源下载、视频来源保持、
禁止全局下载回退，以及参考图读取失败时中止。最终图片编辑效果仍需通过真实接口验收。


## v1.5.2：反向代理/CDN 后的长耗时生图

同步 OpenAI 图片接口仍保留兼容，但 CDN/客户端可能在生成结束前截断长请求。
生产客户端应使用短提交 + 轮询，而不是延长 HTTP 超时后重复生成：

1. `POST /v1/images/tasks`：JSON 与 `/v1/images/generations` 相同，可用 `reference_image` 传入单张参考图，或用 `images` 数组传入多张参考图；建议添加稳定的 `Idempotency-Key` 请求头。
2. 接收 HTTP 202 和 `id`，每 3 秒调用 `GET /v1/images/tasks/{id}`。
3. `status=completed` 时读取 `url` 或 `data[0]`；`status=failed` 时显示 `error`。查询失败只重试查询，不要重新 POST 生图。
4. 相同幂等键及相同输入返回原任务；同键不同输入返回 409；队列满返回 429。一个进程共享一个浏览器，最多接收 8 个未结束图片任务。

原 `/v1/images/generations` JSON 和 `/v1/images/edits` JSON/multipart 也可传 `async=true`，切换到同一异步处理。默认同步行为不变。
`timeout` 为排队及生成等待预算（1–600 秒），浏览器初始化与取回另有各自超时；客户端应继续轮询任务终态。
任务元数据持久化；进程重启时尚未完成的图片任务标记失败，不会悄悄再次生成。
管理页图片接口测试也已改为任务轮询。

回归检查（不消耗真实生成额度）：

```bash
python tests/test_async_images.py
python tests/test_vm_wait.py engine.py --assert
```

修复共享浏览器异常处理在解锁后重置其他任务的竞争；不再把页面侧栏残留的
`Connecting...` / `Still sending` 文本当作当前生图在 16 秒内失败的证据。


## v1.5.3：账号状态异常与自建实例排查

保活请求来自**部署服务器的出口**，并非导出 Cookie 的浏览器。作者服务器可用，不能证明另一台服务器的网络、地区、代理配置或同一账号会话也正常。

- `/api/session HTTP 401`：上游拒绝认证。先确认该账号能在 muse.ai 官网登录，再重新导入 Cookie。
- `HTTP 403`：访问被拒绝，可能涉及账号权限、服务器出口或地区/访问限制；**不等同于 Cookie 过期**。检查完整错误和部署网络，不要反复盲目重导。
- `HTTP 429`、`5xx`、超时、非 JSON 或未返回 `assigned`：本次保活未确认，不再假报成功或覆盖上次已确认的账号状态；备注显示诊断。原状态为“未检测”或“异常”时也不会被强行改成“可用”。
- 浏览器页面加载超时也不再直接当成认证失效；只有明确认证失败才标记账号异常。
- “可用”是最近一次已确认结果，不保证本次网络可达；“剩余有效期”是 Cookie 时间/估算值，不是服务端会话有效的证明。成功检测不再凭空延长 48 小时，续期以实际返回的 Cookie 为准。

更新到 v1.5.3 并重启服务后，点击账号“测试”重新确认。旧版已写入的异常不会被无条件洗成正常。鼠标悬停备注可查看完整错误；反馈请提供 HTTP 状态、版本与部署环境，**不要公开 Cookie、API Key 或带 key 的管理页链接**。

裸机 Git 部署：`git pull --ff-only` 后重启对应服务；Docker Compose（预构建镜像）：`docker compose pull && docker compose up -d`；Docker Compose（本地构建）：`git pull --ff-only && docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build`。请先保存本地自定义修改，保留 `.env` 与 `data/`。

不使用真实账号、不消耗生成额度的回归测试：

```bash
python tests/test_session_health.py
```
# MUSE2API 1.6.1

## 更新说明（2026-10-13）

- 修复多账号额度查询串读：额度查询绑定对应账号的浏览器页面，避免不同账号之间显示错误余额和用量。
- 额度读取失败或未读到有效数据时保留旧缓存，并明确报告读取失败，避免将无效结果当成实时额度。
- 修复保活成功误报：区分唤醒请求已接受与 VM 已运行，只有复核状态为 RUNNING 才报告唤醒成功。
- 管理页显示额度查询时间和过期提示；账号测试分别反馈会话有效性与额度读取状态。
- 新增离线回归测试，覆盖账号额度隔离及 VM 唤醒状态确认。

参考素材校验说明：视频必须含有可解析且不超过 120 秒的时长信息（MP4/MOV/3GP/WebM）；
缺失或损坏的时长信息会被拒绝。PDF 页数、文档解析和账号权限仍由 Muse 上游校验，
本项目的附件确认只表示文件进入输入区，不保证上游能够读取每一种文件。
Chromium 与服务必须能访问同一份素材文件；临时素材位于浏览器 profile 目录并在任务结束后清理。
