# Changelog

所有值得关注的变更与版本更新记录均按时间倒序维护在此文件；每次推送 `v*` 标签时，GitHub Actions 会自动提取对应版本说明发布至 [GitHub Releases](https://github.com/blu-jeans/hub115/releases)。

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

- 100% 纯 Python 3.10+ 标准库、零第三方依赖的去 CD2 115 STRM 同步与 Emby 302 播放中枢（内置 `api115` 底层 SDK）。
- 本地目录树压缩缓存 + 8 线程并行 `os.scandir` + Linux `dir_fd` 多进程写盘 + SQLite 差量更新。
- 独创无索引分片 fMP4 1.5 秒内存补全 MediaInfo 秒扫通道（`:8098`）。
- 大号冷库隔离 + 小号池 4 级负载均衡 + 中转护盾号 + 纯 115 4.0 秒传 + `/hub/` ChaCha20-Poly1305 零知识用户自助绑定。
- 零构建原生 Web 管理面板（`:8115`），支持 Emby 16:9 媒体库海报墙、网页扫码绑定大小号（含 VIP 到期与空间进度条）、模板一键开号与 UA 封禁。
- 单镜像多架构 Docker（`linux/amd64` + `linux/arm64`）开箱即用。
