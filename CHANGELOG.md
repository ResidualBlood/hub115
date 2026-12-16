# Changelog

所有值得关注的变更与版本更新记录均按时间倒序维护在此文件；每次推送 `v*` 标签时，GitHub Actions 会自动提取对应版本说明发布至 [GitHub Releases](https://github.com/blu-jeans/hub115/releases)。

---

## [v0.4.0] - 2026-12-16

### 核心亮点：官方 MediaInfo CLI 洗版探测与跨云对比、全能多存储互备矩阵（GD ↔ 115 ↔ 本机）与桌面级多标签云盘面板

面向多云管理与高阶影音洗版场景迎来重磅升级：集成 **官方 MediaArea 最新版 MediaInfo CLI** 打造 1~2 MiB 头尾零落盘洗版探测与跨云双栏对比；将备份引擎升级为 **`Google Drive ↔ 115 ↔ 本机目录` 全矩阵自由互备 + 4 步向导与完整文件过滤规则**；并全面重构云盘页为 **多目录标签页 + 常驻基础操作顶栏 + 分组右键菜单 + 完整快捷键**。

> **升级提示（SQLite Schema v6 → v7）**：本版本新增 `media_probes`（MediaInfo 跨云缓存）与 `drive_pins`（跨云快捷入口）表，并扩展 `fs_ops` 支持 `copy` 操作；升级前建议先停服备份 `hub115.db`。

### 新增功能 (Added)

- **官方最新 MediaInfo CLI 洗版探测与跨云双栏对比 (`hub115/media/`、`hub115/web/static/media.js`、`Dockerfile`)**
  - **独立 `127.0.0.1:0` 一次性回环 Range 代理 (`hub115/media/loopback.py`、`sources.py`)**：不挂在 `0.0.0.0:8115`、彻底隔离于 `:8098` Emby 网关，空闲 5 分钟自动释放；单次探测签发 32 字节一次性高熵令牌，`mediainfo` 子进程 `argv` 零凭据/零代理密码泄露并强制清空外部代理环境变量（`NO_PROXY=*`、`shell=False`）。
  - **1~2 MiB 极速头尾拉流 + 1 次拉流 3 份官方输出**：默认采用官方 `--ParseSpeed=0` 搭配 `256 KiB` 精细分块缓存与原子 `max_bytes` 并发硬上限，对 4K Blu-ray Remux 或 43 条内封字幕的 Apple TV+ WEB-DL 仅需拉取头尾 ~1–2 MiB（避免多字幕文件扫描数十 MiB 截断）；单会话顺序运行 `--Output=JSON --Full`、标准报告、`--Full` 完整报告，后两次 100% 命中本地块缓存（0 额外云端流量）。
  - **洗版核心摘要 + 跨云双栏对比**：自动提取分辨率/帧率、视频编码+位深、**Dolby Vision Profile (P7 FEL / P8.1) / HDR10+ / HDR10 / HLG**、总/视频码率、**TrueHD Atmos / DTS-HD MA / DTS:X 无损音轨**与**内封中文字幕**；全局 2 槽对比篮支持同目录或**跨标签、跨云盘（如 115 旧版 vs GD 新 Remux）**并排高亮对比差异；以 `sha1:<SHA1>:<size>` 跨云共享 SQLite LRU 缓存（最多 5000 条），同一片源秒开。
  - **Dockerfile 内置官方 MediaArea 最新源**：多架构（`amd64` / `arm64`）镜像默认通过 SHA256 强校验安装官方 MediaArea 最新 `mediainfo` CLI（传 `--build-arg WITH_MEDIAINFO=0` 可构建无 CLI 精简版）；设置页支持自定义白名单路径、动态热调并发数与每小时 115 探测配额，系统日志新增独立 **「媒体探测」** 分类。

- **全能多存储互备引擎（GD ↔ 115 ↔ 本机）与 4 步可视化向导 (`hub115/backup/`、`hub115/clouds/gdrive/upload.py`、`backup.js`)**
  - **全矩阵自由组合**：源端与目标端不再写死，全面支持 `Google Drive ↔ 115`、`本机目录 ↔ 115`、`本机目录 ↔ Google Drive`、`115 ↔ 115`、`GD ↔ GD`；新增纯标准库 Google Drive Resumable 分片上传（`GDriveWriter`）、115 CDN 流式 Range 读取器（`P115StreamReader`）、本机目录安全浏览器（拦截 `/proc` `/sys` `/etc` 与 config/db/secret 目录）及零落盘 `UniversalTransferEngine`（下载至本机走原子 `.hub115.part` + SHA-1 校验 + 保留 `mtime`）。
  - **4 步备份向导 + 统一多存储目录选择器 + 完整文件过滤引擎 (`hub115/backup/filters.py`)**：支持预设模板（全部/影音/仅视频/自定义）、自动跳过下载器临时文件（`.!qB`/`.part`/`.aria2` 等）、最小/最大体积、包含/排除扩展名、排除目录名、最小静止时间防抢读、通配符与 `re:` 正则，并内置**规则即时测试器**与 Cron 未来 5 次运行预览。

- **云盘文件页三层桌面级交互重构 (`hub115/web/static/drive.js`、`index.html`、`app.css`、`hub115/drive/service.py`)**
  - **多目录标签页（最多 10 个）**：支持 115 与 Google Drive 跨盘并开、中键 / `Ctrl+单击` / 右键「新标签页打开」、切页 0ms 还原内存列表与滚动位置、`localStorage` 持久还原。
  - **常驻基础操作顶栏 & 统一动作注册表**：单击行即聚焦点亮按钮，桌面端取消底部浮条、窄屏（`≤760px`）操作栏自动吸底复用同一 DOM；支持 **115 新建文件夹（严格防重名）**、**复制到（OpenAPI + 防自包含/重名跳过/空间预检/Emby 联动）**、**移入新建文件夹**、**导出 SHA-1 清单**与**跨云持久化快捷入口 (`drive_pins`)**。
  - **双云浏览器原生下载**：115 走一次性 60s 令牌 + 302 跳转（10 次/分防风控 + 防头注入校验）；Google Drive 走后端流式代理（`Content-Disposition: attachment` + `Range` 支持，直接弹出浏览器保存路径对话框，零临时盘占用）。
  - **增强分组右键菜单 + 快捷键系统**：区分文件/文件夹/空白处右键菜单并带 `<kbd>` 快捷键提示，支持 `F2`/`Delete`/`Enter`/`Backspace`/`I`/`M`/`Shift+M`/`Shift+N`/`Ctrl+A`/`Ctrl+C/X/V` 跨标签粘贴/`Alt+1..9/T/W` 与 `?` 快捷键速查弹窗。

### 性能优化与缺陷修复 (Improved & Fixed)

- **高并发小文件 115 回调保护 (`api115/oss.py`、`hub115/rapid/engine.py`)**：`OssMultipartClient` 提交回调前增加 `0.25s` 平滑节流（≤4 次/秒），消除万级 16 MB 小文件 8 线程并发集中回调触发的 `HTTP 203 CallbackFailed (-1)`；对 `≤ 256 MiB` 文件遇到 `203` 拒连或 115 服务端 `curl exec failed "Timeout was reached"` 瞬时异常自动按 `3s → 8s → 15s` 退避重试最多 3 次（重传前二次对账防白传）。
- **任务中心 0ms 瞬切标签与实时数字同步 (`server.py`、`dao.py`、`tasks.js`、`engine.py`)**：API JSON 响应启用紧凑编码 + `gzip` 自动压缩；≤2000 条明细的任务全量缓存在前端内存实现 0ms 切换状态/翻页/搜索；修复展开明细时下方标签页数字不随轮询刷新及进行中「实体上传完成」显示 `0.00 GB` 的问题；空闲轮询自动降频至 15s。
- **Google Drive 百 TB 超大团队盘目录缓存与大小回显优化 (`clouds/gdrive/tree_cache.py`、`service.py`、`drive.js`)**：放宽 `fast-list` 上限至 10 万项（永久缓存 25 万项），超限熔断时以当前目录为根汇总并回填全部直接子目录已扫描大小（带 `+` 号）并重置回退 BFS 计时；延长前端预热轮询并在状态栏清晰提示。
- **修复备份模块循环导入**：解耦 `hub115.backup` 与 `hub115.rapid.scanner` 顶层导入依赖，采用 CLI 延迟加载 `UniversalTransferEngine`。

---

## [v0.3.2] - 2026-12-16

### 核心亮点：彻底根治 115 大文件上传 `code: 10002`、跨境极速 80+ MB/s 实传优化与任务中心稳定性打磨

针对实战大批量 4K 实体分片上传中暴露的 `10002` 回调校验失败、隔夜 `access_token` 首次报错、跨境链路吞吐瓶颈以及任务中心首屏/排序抖动问题，进行全链路根治与性能升级（实测欧洲跨境直传 115 稳定突破 **82+ MB/s**、GD 下载 **126+ MB/s**，大文件 100% 校验入库）。

### 重要修复 (Fixed)

- **彻底根治阿里云 OSS 分片上传合并回调 `code: 10002`（校验文件失败）(`api115/oss.py`、`hub115/rapid/transfer.py`)**
  - 在 OSS V1 规范子资源签名表补齐 `sequential`、`x-oss-enable-sha1`、`x-oss-enable-md5`、`x-oss-enable-sha256`、`withHashContext`，并在 `InitiateMultipartUpload` 默认显式携带 `sequential` 与 `x-oss-enable-sha1`，确保阿里云 OSS 在服务端完整计算整文件 `${sha1}` 回传给 115 `completeupload.php`。
  - 新建会话写入 `_oss_seq_sha1` 标记；断点续传若检测到历史遗留的旧版非顺序会话，自动 `Abort` 并以新会话干净重传，避免继续耗费 24h 配额。
  - 任务队列补充 `n_uncertain`（待核对）计数，并提供 **「重试失败/待核对」** 一键重跑入口（同步修正任务中心重试接口路径）。
- **修复隔夜打开网盘首次报 `access_token` 过期 (`api115/client.py`)**
  - 跨进程检测到磁盘 `open-token-115.json` 被其他进程更新时，先校验 `updated_at` 是否仍在安全有效期内；若磁盘 token 也已超期，自动提取磁盘最新 `refresh_token` 原地静默续期，彻底消除首次加载报错。
- **修复「任务中心」刷新偶发空白无数据与列表上下乱跳 (`tasks.js`、`backup.js`、`dao.py`)**
  - 补齐 `tasks.js` 首屏自启动兜底钩子（解决刷新 `#tasks` 时因脚本加载顺序导致的白屏），将定时轮询重构为永不堆积的串行 `setTimeout` + 防重入保护，离页完整复位在途状态锁。
  - 实时传输与待传明细改按 `(job_id, 启动时间, item_id)` 固定稳定排序，彻底消除每 2 秒因瞬时速率波动引起的列表跳动。

### 性能优化与体验精简 (Improved)

- **跨境高延迟链路上传/下载全面提速 (`api115/oss.py`、`pool.py`、`transfer.py`、`config.py`、`budget.py`、`engine.py`)**
  - 适配 115 `sequential + x-oss-enable-sha1` 单文件顺序长连接模型，将**同时实体上传文件上限放宽至 `1–10`（OSS 连接上限 `1–16`）**，通过 8–10 条独立顺序长连接吃满出口带宽且零触发 `PartNotSequential`。
  - 分片大小上限放宽至 **`8–128 MiB`（默认 `32 MiB`，跨境推荐 `32–64 MiB`）**，显著压缩跨洲 RTT 等待气泡并让 BBR 拥塞窗口持续满速巡航；内存缓冲池放宽至 **`64–2048 MiB`（默认 `512 MiB`）**，配合单文件 `part_q(maxsize=2)` 双缓冲异步预读实现 GD 下载与 OSS 上传零间隙重叠。
  - OSS 发送块提至 **`1 MiB`** 并开启 `TCP_NODELAY=1` + `SO_SNDBUF=4 MiB`；GD 流式客户端新增 `StreamResponse.readinto()` **`1 MiB` 零拷贝读取**，大幅降低高吞吐下的 GC 与 CPU 开销。
- **精简「备份计划」页面布局 (`index.html`、`backup.js`)**
  - 移除「备份计划」页冗余的实时分片上传列表卡片，将所有实时传输流与任务明细统一归口至 **「任务中心」**，「备份计划」页聚焦 24h 配额仪表盘、资源限制与规则管理。

---

## [v0.3.1] - 2026-12-15

### 核心亮点：全屏系统任务中心、GD + 115 双向实时速率监控与并发通道满血热调

面向多云备份实战打磨监控体验与传输效率：推出独立全屏 **系统任务中心**，完整打通 **Google Drive 下载 + 115 分片上传双向实时速率**，修复并发连接预算误扣 GD 连接导致 OSS 通道减半的瓶颈，并支持运行中修改并发数/限速/24h 配额 **2 秒内无感热生效**。

### 新增功能 (Added)

- **全新独立「任务中心」全屏视图 (`hub115/web/static/tasks.js`、`/api/tasks/overview`、`/api/tasks/items`)**
  - **5 张彩色顶边 KPI 切换卡**：`备份 / 秒传任务`、`Google Drive 下载`、`115 分片上传`、`待上传 / 配额延后`、`已完成 / 异常`，支持自定义更新间隔（`1s/2s/5s/10s`）、暂停/恢复轮询、关键词搜索、按任务与状态交叉筛选。
  - **双向实时速率与双轨进度条 (`hub115/rapid/telemetry.py`、`api115/oss.py`)**：在 GD 256 KiB 流式读取与 OSS 256 KiB 分块发送两侧实时打点，跨进程原子 JSON 遥测（零 SQLite 写放大）；界面统一采用带 Google Drive / 115 官方独立图标的彩色速率胶囊与双层进度条（浅蓝 GD 下载缓冲 + 亮条 115 上传），并在背压满缓冲时直观显示 **`缓冲满`**。
  - **完整保留彩色分段进度与秒传/实传内联明细**：任务队列卡保留多段进度条与内联胶囊筛选明细；右侧快捷抽屉新增「全屏中心」一键直达。

### 优化与修复 (Improved & Fixed)

- **释放满血 `5 文件 × 2 通道 = 10 条` 115 OSS 上传通道 (`hub115/rapid/budget.py`、`transfer.py`)**：修正 `TransferBudget` 仅对 115 OSS 上传通道计费（不再将独立走 Google 的 GD 下载流扣入 115 `≤ 10` 连接额度），并将共享内存缓冲池放宽至 16 槽（256 MiB 上限），高延迟跨境链路实测总上传速率即时翻倍。
- **并发文件数 / 限速 / 24h 配额 2 秒热重载 (`hub115/rapid/engine.py`、`budget.py`、`quota.py`)**：上传线程池固定 5 槽由动态 `TransferBudget` 管控，心跳线程每 2 秒检测 `config.json` 变更自动热生效，并在分片边界优雅让渡多余第 2 通道以便立即拉起新增并发文件，无需暂停或重启任务。
- **待传明细“正在上传置顶”与状态精准拆分 (`hub115/rapid/dao.py`、`backup.js`、`rapid.js`)**：明细列表按 `实体上传中（已传降序）→ 待实体上传 → 配额延后 → 失败 → 其他` 排序，并拆分显示 `正在上传 / 待上传 / 配额延后`，消除排队待传文件被误标为“配额延后”的问题。
- **解决明细状态标签点击反应慢与吞点击 (`rapid.js`、`tasks.js`)**：明细展开后轮询改为原地局部刷新（绝不整块重建 DOM 吞掉点击），切换筛选标签 0ms 乐观高亮并通过 `AbortController` 取消过时在途请求。
- **多项开箱与交互细节优化**：
  - 全新部署未配置主账号 Cookie 时，「云盘文件」页显示友好引导空状态而非误报“115 主账号已失效”；通过网页保存主账号 Cookie 后自动即时刷新 `drive` 与 `backup` 页面；
  - 新增 Google Drive 默认采用 **直连**（切换 HTTP/SOCKS5 自动预填默认 `127.0.0.1:7890/7891`，清空主机端口自动回落直连）；
  - 修复 Google Drive 配置弹窗三列 Tab 折行与新建备份计划源空间下拉框文字裁剪问题；修复断点续传前缀校验阶段 ETA 偏短问题。

---

## [v0.3.0] - 2026-12-15

### 核心亮点：多云文件面板、GD → 115 备份计划（800 GB 防封硬熔断）与零 API 永久目录缓存

**100% 纯 Python 3.10+ 标准库、零第三方依赖**，正式引入 **115 + Google Drive 多云文件面板**、**目录级永久磁盘缓存与 Emby 零 API 本地索引直读**、以及原生解决 115 每日 800 GB 封禁痛点的 **GD → 115 秒传优先 + 阿里云 OSS 流式分片上传兜底 + 滚动 24h 配额硬熔断系统**。

### 新增功能 (Added)

- **GD → 115 备份计划 + 滚动 24h 800 GB 防封硬熔断 (`api115/oss.py`、`hub115/rapid/`、`hub115/backup/`)**
  - **纯标准库阿里云 OSS 分片上传引擎 (`api115/oss.py`)**：完整实现 OSS V1 HMAC-SHA1 签名、时钟自校准、STS 临时凭据双通道缓存（Cookie `3.0/gettoken.php` 主用 + OpenAPI 兜底）、直连 `*.aliyuncs.com` 旁路代理、`<4 MiB` 单次 PUT 与 HTTP 203 回调异常识别。
  - **秒传优先 + 零落盘流式分片直传**：先尝试 115 4.0 纯秒传（0 配额消耗）；未命中自动启动 **GD 单条连续 HTTP 流（40 GB 视频约 1 次 GD API，规避 GD 频控）→ 有界内存缓冲池 → 1~2 通道 OSS 分片直传**，全程**零本地大盘临时文件**。
  - **滚动 24 小时非秒传实体上传配额账本 (`QuotaLedger`)**：原生解决 115 滚动 24 小时非秒传上传超 800 GB 封禁上传 5 天的风险。默认 **750 GB**（十进制 `10⁹` 字节）、代码强制硬上限 **790 GB**；仅统计真实 OSS PUT 字节（含网络重试与小文件 PUT，秒传/已存在 0 消耗）；触顶在分片边界保留 `uploadId` 优雅挂起并释放进程锁，配额窗口滚动释放后自动断点续传（续传强校验 `sha1/size` 与每片 MD5/ETag）。
  - **严格并发护栏与 D2 镜像删保护**：支持配置同时上传文件数（1~5，默认 3）、单文件 OSS 通道（1~2）、全局总连接（≤10）与可选 MB/s 全局限速；镜像同步 (`rclone sync`) 在存在配额延后/上传中/失败项时整条规则自动暂缓删除 115 多余文件与空目录；每 6 小时自动回收孤儿 OSS 分片会话。
  - **全新「备份计划」管理页 & CLI**：24h 配额仪表盘（实色已用 + 斜纹预占 + 24 小时柱状图 + 最早释放倒计时 + 外部客户端手动校准）、实时活跃分片速率与 ETA、可视化定时备份规则卡片（支持手动 / Cron / 固定分钟间隔）以及 `hub115 backup quota|gc` 命令。

- **Google Drive 多盘只读接入 + 独立隔离代理 + 跨云秒传/镜像同步 (`hub115/clouds/`、`hub115/rapid/`)**
  - 纯标准库接入 Google Drive v3，支持 **OAuth2 PKCE 网页授权**、**一键解析 `rclone.conf`**、ChaCha20-Poly1305 金库加密存储，以及独立隔离的 HTTP / SOCKS5（远端 DNS）代理配置与分阶段延迟诊断（Proxy / TLS / OAuth / API）。
  - 支持我的云端硬盘 / 共享团队盘 / 与我共享 / 已加星标 / 链接直达，自适应 6 线程 + Gzip `fast-list` 子树缓存。
  - 3–5 线程并发纯 4.0 秒传与 `rclone sync` / `copy` 镜像同步，支持谷歌为主三步无损覆盖（`replace`）、Emby 0-API 本地索引对比、同 SHA-1 批量移动/改名复用与实时 STRM/Emby 联动；持久化右侧任务抽屉支持暂停/续跑/终止/重试/明细筛选与 CSV 导出。

- **115 + GD 多云文件面板、Emby 零 API 直读与永久目录缓存 (`hub115/drive/`)**
  - 原生 115 云盘文件管理器：分页防卡死浏览、官方 115 矢量图标、重命名 / 移动 / 删除（含 Emby 映射根保护、删前本地 STRM 影响预览与 `fs_ops` 实时联动本地 STRM）。
  - **Emby 映射库零 API 本地 SQLite 索引直读 (`emby_index.py`)**：已同步的 1.82 PB / 十余万集大媒体库及其聚合父目录直接读本地 `master_dirs` + `master_files`，**0 次 115 API 毫秒级秒开并回显全层级精确大小**（点刷新可临时回源云端查看非媒体文件）。
  - **目录级自定义缓存时间 + `0` 永久缓存（磁盘持久化）**：在右侧属性面板「缓存管理」支持对 115 与 GD 任意目录设定过期秒数并向下自动继承；设为 `0` 永久缓存自动 gzip 落盘重启不丢，且对静态大归档目录放宽上限至 15 万文件（115）/ 12 万项（GD）并单通道温和限速建树；面板内重命名/移动/删除原地增量修补内存树与磁盘快照（**0 次额外读 API**）；非永久目录底栏实时显示剩余过期倒计时。

### 优化与修复 (Improved & Fixed)

- **115 OpenAPI 懒初始化与跨进程续期优化**：按真实安全有效期按需续期，彻底消除日志中高频无意义续期刷新。
- **批量清理空目录与 `990019` 并发删除锁退避重试**：合并空目录批量删除并自动退避重试 `code=990019`。
- **SQLite 自动无损升级至 Schema v6**：新增 `fs_ops`、`cloud_drives`、`rapid_jobs`、`rapid_job_items`、`rapid_job_dirs`、`backup_rules`、`upload_sessions`、`upload_parts`、`upload_quota_*`、`dir_cache_policies` 表，完全保留既有数据与配置。

### 升级说明 (Upgrade Notes)

- **完全向后兼容**：现有 `config.json` 无需手工修改；若使用独立三服务 systemd 部署，因含 Schema v6 升级，建议短暂停服做一次 `hub115.db` 备份后再同启三项服务（Docker 单容器升级重启后自动完成无损迁移）。

---

## [v0.2.1] - 2026-12-14

### 修复 (Fixed)

- **修复添加/编辑映射无法保存并误弹主账号登录提示的问题**：`index.html` 中「新增/编辑映射」弹窗与「登录 115 主账号」弹窗的保存按钮重复使用了 `id="mfSaveBtn"`，导致后者覆盖前者点击事件。现已将主账号弹窗保存按钮独立命名为 `masterSaveBtn`，同时恢复：
  - 新增/编辑映射点击「保存」正常保存；
  - 主账号弹窗手动粘贴 Cookie 后点击「验证并保存」正常生效。

---

## [v0.2.0] - 2026-12-14

### 核心亮点：115 生活事件实时增量同步 + 夜间全量兜底

**100% 纯 Python 3.10+ 标准库、零第三方依赖**，正式引入 115 生活事件（操作记录）实时增量同步引擎。日常在 115 中的**上传、秒传、转存、复制、重命名、移动、删除**操作约 **1~2 分钟自动同步至本地 STRM 目录并精准通知 Emby 入库**，彻底告别高频手动强刷。

### 新增功能 (Added)

- **115 生活事件纯标准库协议层 (`api115/life.py`)**
  - 原生接入 App (`proapi.115.com/{app}/behavior/detail`)、Web (`webapi.115.com/behavior/detail`) 及 `auto` 自动降级三通道，内置每日自动保活开启 115 操作记录（`recent_operations_setoption`）。
  - 结合 `file_category` 与 115 `pick_code` 首字母规则（`f`=目录 / `a~e`=文件）实现精准目录与文件判型，支持翻页重叠去重与锁外冷却（App `>=5s` / Web `>=2s`）。
  - 新增只读排障命令 `python3 -m api115 life --limit 20`。
- **严格只监控已启用 Emby 映射目录 (`hub115/sync/life.py` / `lifeapply.py`)**
  - 非受控 115 目录的事件在极速通道下 **0 MB 内存、毫秒级彻底剔除**，不碰本地 STRM/DB、不滞留事件日志、不出现在面板「最近事件」中；未知外部父目录自动写入 **24 小时负缓存**，外部大批量上传零重复 API 消耗。
  - 支持外部目录移入、分享转存、复制目录自动补拉整棵子树（`life_pending_pull` 持久化队列 + 子树冻结防误删）；受控库内与跨媒体库移动零请求本地 `rename`（整目录连同 `-mediainfo.json`、外挂字幕、nfo/海报无损搬迁）；单文件改名伴随迁移 `<stem>-mediainfo.json`；未知父目录祖先链探测。
- **单真源一致性与三把跨进程锁 (`hub115/core/locks.py`)**
  - SQLite 自动无损升级至 **Schema v3**（新增 `life_state`、`life_events`、`life_pending_pull`、`life_dir_probe`、`emby_pending`），`tree_cache` 升级至 **v2**（完全向后兼容 v1）。
  - 严格遵守全局锁序 **`A（账号锁）→ W（本地写锁）`**，缓存同步与增量运行自动按 `life_cursor` 前滚重放，绝不回滚增量改动；全量强刷触发删除熔断时不覆盖旧 `tree_cache`。
  - `life` 统一以 `rate=3.0` 接入跨进程限速器（共享槽仅占 `0.33s`），全量任务运行时非阻塞让行（`yield`），**零影响 `:8097` 302 播放与 `:8098` MediaInfo 扫描**。
  - 已有几十万级大库开启实时增量**零重拉平滑锚定**；配合每晚 1 次定时全量对账兜底修复 115 协议盲区（回收站还原、部分 OpenAPI 漏事件）与事件洪峰自动全量保护。
- **持久化 Emby 精准去抖队列 (`hub115/sync/emby.py`)**
  - 新增/删除 STRM 升级为文件级 `Created` / `Deleted` 精准推送，修正 `MOVE_DIR` 刷新路径语义，内置持久化 SQLite 去抖队列（重启不丢，默认安静 60s）与单目录 `>1000` STRM 防全扫守卫。
- **Web 面板极简交互、CLI 与 Docker 接入**
  - **「STRM 同步」页**顶部新增「115 实时增量」卡片：一键开关、状态圆点、轮询间隔（`30s / 1m / 2m / 5m`）、通道切换（`App / Web / 自动`）、一键「立即拉取」、「最近事件」弹窗（仅展示已启用 Emby 目录的中文语义变动）以及熔断/缺口一键操作横幅；控制台底部追加实时增量状态徽标。
  - 新增 `hub115 life {status|once|run|anchor|pause|resume}` 子命令与无面板容器环境变量 `ENABLE_LIFE=true`。

### 升级说明 (Upgrade Notes)

- **完全向后兼容**：现有 `config.json` 无需改动，默认 `life.enabled = false`；升级后首次启动自动完成 SQLite Schema v2 → v3 无损迁移。
- **推荐配置**：在 Web 面板「STRM 同步」页打开 **「115 实时增量」** 开关，并在「系统设置 → 定时同步计划」保留每晚 1 次定时全量（如 `30 4 * * *`）兜底。

---

## [v0.1.0] - 2026-12-12

### 首个公开版本 (Initial Public Release)

- 100% 纯 Python 3.10+ 标准库、零第三方依赖、零 FUSE 挂载的 115 STRM 同步与 Emby 302 播放中枢（内置 `api115` 底层 SDK）。
- 本地目录树压缩缓存 + 8 线程并行 `os.scandir` + Linux `dir_fd` 多进程写盘 + SQLite 差量更新。
- 独创无索引分片 fMP4 1.5 秒内存补全 MediaInfo 秒扫通道（`:8098`）。
- 大号冷库隔离 + 小号池 4 级负载均衡 + 中转护盾号 + 纯 115 4.0 秒传 + `/hub/` ChaCha20-Poly1305 零知识用户自助绑定。
- 零构建原生 Web 管理面板（`:8115`），支持 Emby 16:9 媒体库海报墙、网页扫码绑定大小号（含 VIP 到期与空间进度条）、模板一键开号与 UA 封禁。
- 单镜像多架构 Docker（`linux/amd64` + `linux/arm64`）开箱即用。
