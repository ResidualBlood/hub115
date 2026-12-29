# Changelog

所有值得关注的变更与版本更新记录均按时间倒序维护在此文件；每次推送 `v*` 标签时，GitHub Actions 会自动提取对应版本说明发布至 [GitHub Releases](https://github.com/blu-jeans/hub115/releases)。

---

## [v0.12.12] - 2026-12-29

### 核心亮点：全面支持 115「星标文件」官方同步与拓展（主副号独立索引、多视图/双栏/快捷键一键星标与本地筛选搜索）、统一自然排序与简体中文拼音序、消除目录预热完成后列表突然跳序防误点

### 新增 (Added)

- **115「星标文件」全链路功能（`api115/{transport,utils,client}.py`、`hub115/drive/{starindex,scope,policy,service}.py`、`hub115/web/server.py`、`hub115/web/static/{index.html,app.css,app.js,views.js,drive.js,dual.js}`）**：
  - **底层通道与三态归一化**：`normalize_115_item` 实现三态 `is_star`（仅当响应显式返回星标字段时输出 `1`/`0`，缺失不伪造）及 `star_time`；查询采用官方 `star=1, cid=0, cur=0, show_dir=1`（OpenAPI 优先、Cookie 兜底，内置 `is_star==0` 502 护栏防全盘误判）；写入按数量自动路由（单条走 OpenAPI `fs_update_open`，批量或仅 Cookie 走 `POST /files/star` 每批 ≤1,000、`reuse=False`、命中风控立即停止且保留前序批次 `star_done`）。
  - **账号级独立星标索引 `StarIndex`（零 SQLite Schema 变更）**：每个 115 主/副账号独立持久化至 `dir_cache/_star_index_{provider}.json`，不污染目录树快照；支持单飞并发共享、切号 `epoch` 防旧数据回写、120s 内 0-API 复用与 6 小时低优先级后台预热、冷却期降级旧索引并标注 `stale=True`，缓存命中绝不用旧 `is_star` 覆盖新写入；本地 0-API 完成星标时间/名称/大小/修改时间/类型排序、官方分类与后缀筛选及名称搜索，并与重命名/移动/删除及副号清理自动联动。
  - **主副号对称 API 与多视图交互**：新增 `GET/POST /api/drive/{starred,star}` 与 `GET/POST /api/p115/{id}/{starred,star}`（严格布尔校验）；侧栏「全部文件」下方新增 `☆ 星标文件` 入口（主/副 115 可见，GD 与挂载隐藏；GD「已加星标」图标统一为星形）；列表/网格/分栏/双栏均支持单击一键星标（含双击/中键/右键防误写守卫与双栏不抢焦点）、右键菜单、顶栏批量操作与 `S` 快捷键，星标视图内取消星标即时移除并支持安全回滚（部分/整体失败绝不覆盖已切走目录）。

### 修复与优化 (Fixed & Improved)

- **统一本地自然排序与简体中文拼音序（`hub115/drive/sorting.py`、`hub115/drive/{subtree,emby_index,starindex}.py`）**：新增零依赖共享排序键 `natural_name_sort_key`，连续数字按整数值排序（`2` 排在 `10` 前），GB2312 一级简体汉字按拼音首字母与英文字母穿插并按拼音序排列，使本地子树、Emby 索引与星标索引的名称排序高度对齐 115 云端原生顺序。
- **消除目录预热完成后列表突然跳序导致误点（`hub115/web/static/{drive,dual,index.html}`）**：首次进入未缓存目录后，若几秒后后台子树构建完成得到的新行序与当前屏幕顺序不同（典型如按「大小」排序时文件夹从 `0` 更新为真实递归大小），改为原地补全文件夹大小并触发虚拟列表重绘、严格保持当前行序不跳动，同时在顶部展示轻提示条支持一键「按真实大小重排」或忽略（主栏与双栏 115/GD 均已覆盖）。
- **修复 115「置顶」命中内存子树缓存时报错（`hub115/drive/service.py`）**：修正 `set_top` 误调不存在的持久化方法名及未走 `_call_cookie` 的既有隐患，确保已缓存子树内置顶/取消置顶即时生效并落盘。

> **测试覆盖**：新增 `tests/test_drive_star.py` 与 `tests/test_drive_sorting.py` 全离线单元测试（覆盖三态归一化、查询/写入路由与风控截断、单飞与切号防串写、冷却降级、>20 父目录防护、4 条星标 HTTP 路由、`set_top` 回归及自然+拼音排序），零 SQLite Schema 变更（保持 `v10`）。

---

## [v0.12.11] - 2026-12-29

### 核心亮点：新增零依赖「配置迁移」跨机加密导入/导出与本机回滚快照（覆盖全量云盘与凭据）、根治 OSS 长连接掉速锁死与「终止任务」卡死、修复跨存储移动无反应及完成后双栏自动双向刷新

### 新增 (Added)

- **配置与云盘信息「备份迁移」跨机导入/导出系统（`hub115/configpack/{codec,schema,remap,exporter,planner,applier,snapshots}.py`、`hub115/web/config_transfer_api.py`、`hub115/web/static/configtransfer.js`、`hub115/cli.py`）**：
  - **零新增依赖跨机加密容器（`.h115cfg`）**：复用 `hub115/vault` 的 ChaCha20-Poly1305 AEAD 与标准库 `scrypt`（`N=2¹⁷`，`maxmem=160 MiB`，KDF 白名单校验、全头部 AAD 认证、流式限量解压防压缩炸弹、4 MiB 包 / 16 MiB 明文上限）。提供**口令加密完整迁移包**（强制 ≥10 位口令 + 二次管理员密码校验）与**严格白名单脱敏 JSON** 两种模式。
  - **覆盖 12 大主流配置与云盘模块**：`115 主账号凭据`（自动续登母 Cookie 路径显式写回，有 Cookie 时默认不打包易互顶的旧 OpenToken）、`STRM 映射`、`同步/Emby/限额/实时增量/定时计划`、`媒体整理 + overrides.json`、`Telegram（合并 telegram_chats.json 升级群 ID）/Webhook/Emby 删片联动`、`Google Drive`、`115 副号`、`本地/SMB/SFTP 挂载`、`跨云备份计划规则`、`云盘快捷入口 + 目录缓存策略`、`反代播放中枢/小号池/中转/用户自备账号（改包新机 KEK）/Emby 用户/UA 封禁`及可选的`面板管理员密码`；自动排除大体积索引/缓存/任务台账，本机 `db_path`/`log_dir`/监听端口/`vault_key_path`/离线库路径默认保留本机值。
  - **两步式预演 + 单事务原子导入 + 自动回滚快照 + 崩溃恢复**：上传解密存纯内存会话（15 分钟过期）→ 四步向导支持模块勾选、合并/覆盖策略、跨 Windows/Linux 本地路径最长前缀替换、脱敏地址核对、严格递增不复用历史 ID 与全量外键/provider 重映射、主账号 UID 不一致与受保护目录拦截；导入前进入全局维护态（拦截全部 10 处后台调度器与写接口）、自动加密留存本机回滚快照（`data/config_snapshots/`，最多 10 份）、单 SQLite 事务 + `PRAGMA foreign_key_check` + 文件恢复日志防中断撕裂（启动前自动 `recover_pending`）；导入后默认暂停自动任务防双机并发冲突并在结果页提供一键恢复按钮，同时热重载全量内存组件与 `DirCachePolicyStore.reload()`。
  - **Web 与 CLI 双入口**：Web 面板在「系统设置」新增第 6 个标签页 **「备份迁移」**（导出卡片 + 四步导入向导 + 本机回滚快照）；CLI 新增 `hub115 config export / import / snapshots list|restore|delete`（口令仅支持交互输入或 `--passphrase-file`）。

### 修复与优化 (Fixed & Improved)

- **根治 OSS 长连接劣化掉速锁死与「终止任务」卡在「终止中…」的问题（`api115/oss.py`、`hub115/rapid/{budget,transfer,engine,runner}.py`、`hub115/backup/transfer_engine.py`）**：
  - `OssMultipartClient` 启用 `SO_KEEPALIVE` 与 Linux `TCP_USER_TIMEOUT`（30s），Keep-Alive 连接满 10 分钟或 64 次请求自动轮换；大分片（≥4 MiB）耗时 ≥45s 且均速 <512 KiB/s 时片尾 0 配额损耗丢弃劣化连接并下片重连；未开启手动低速限流时发送中持续低速（≥90s 且 <128 KiB/s）或单尝试超 240s 主动断开换新连接重试。
  - 分片发送调整为 256 KiB 分块并每块实时检查 `stop_check()`，新增 `OssCancelledError` 与 `interrupt_all()`（先 `shutdown(SHUT_RDWR)` 再 `close()` 毫秒级打断阻塞 socket）；`StreamingUploader`、`RapidEngine`、`UniversalTransferEngine` 等待循环改为 0.5s 轮询控制信号并限时强断卡死连接；`RapidRunner` 取消兜底升级为 **8s `SIGTERM` → 20s 强制 `SIGKILL`** 并自动收敛清理 OSS 分片会话。
- **修复跨存储「移动」无反应、抽屉文案误显与移动完成后双栏未自动刷新（`hub115/web/static/{drive,dual,rapid,tasks}.js`、`index.html`、`app.css`、`hub115/rapid/runner.py`、`hub115/web/server.py`）**：
  - 补齐 `drive.js` 缺失的 `confirmDlg` 解构并提升 `#confirmModal` 层级，修复跨存储点击「移动」静默无反应的问题；任务抽屉标题与卡片状态改为按实际源/目标端点与移动模式动态渲染（不再硬编码 `GD → 115` / `秒传中`）。
  - 统一识别 `move_delete_source` 并在任务完成后失效源挂载与目标 115 缓存；`rapid.js` 与 `tasks.js` 协同监测任务完结，无论留在云盘双栏还是切去「任务中心」再切回，源本地与目标 115 两侧均自动双向静默刷新（含副栏永久缓存目录 `tree_dirty` 自动补刷与已移走项勾选态自动清空）。
- **修复新建带密码的 SMB/SFTP 挂载触发嵌套事务异常（`hub115/vault/store.py`）**：`Vault` 写操作改为 `_vault_tx`（外层已开事务时自动使用 `SAVEPOINT`，消除 `cannot start a transaction within a transaction` 报错）。

> **测试覆盖**：新增 `tests/test_configpack.py`（覆盖 Vault 嵌套事务与带密 SMB 挂载、`.h115cfg` 加解密/篡改/KDF 白名单/超限校验、脱敏白名单零泄密、跨机迁移 ID 不复用与全引用重映射、用户自备号新机密码解锁、一键恢复暂停任务与快照回滚），零 SQLite Schema 变更（保持 `v10`）。

---

## [v0.12.10] - 2026-12-28

### 核心亮点：元数据与外挂字幕下载新增实时可视化进度卡与节流日志、同步历史日志页新增快捷退回按钮并修复历史时间 `1970-01-22` 显示异常、信号中断优雅收口与数据库事务回滚加固

### 新增 (Added)

- **元数据与外挂字幕下载实时进度显示（`hub115/sync/{progress,executor,__init__}.py`、`hub115/web/{tasks,server,logs}.py`、`hub115/web/static/{index.html,app.css,app.js}`）**：
  - **统一进度汇报引擎 `StageProgress`**：精确区分本地共缺数（`need`）、单次上限（`limit`，默认 500）与本次计划数（`planned`），进度百分比严格单调且自然完成必达 100%，预算耗尽/中断/异常时冻结在真实进度；独立 1s 心跳线程从 `api.gate.pause.until` 实时感知 115 风控暂停倒计时；最近 30s 滑窗计算速率（个/秒与 KB/s）及未舍入精准 ETA，暂停恢复自动清窗。
  - **防刷屏日志与异常日志防误标**：按 20 秒或每跨 10%（最少间隔 5 秒）节流输出进度，小批量（<10 个且 <20 秒）静默不刷屏；同步修正「本地缺少 N 个元数据文件，开始下载…」过早打印的问题（移至拿锁且字幕全部完成后），并在 `web/logs.py` 豁免正常进度/汇总行，避免片名或映射名含敏感词误归入异常日志。
  - **跨进程结构化 SSE 推送与 `#conProg` 实时进度卡**：仅由 `TaskManager` 注入 `HUB115_PROGRESS=1` 时向 stdout 输出单行 `@@HUB115_PROGRESS@@` 标记并被 `_reader` 截获（零临时文件、不污染日志文件与历史记录、零 SQLite Schema 变更），随现有 SSE 实时推送；「STRM 同步 → 实时输出」顶部展示进度条、成功/未成功/保留本地计数、已下体积/速率/ETA、单次上限剩余提示、当前文件名与可折叠「各映射进度」，风控暂停切琥珀色倒计时，顶栏任务胶囊同步显示百分比，历史回看自动隐藏；进程强杀或字幕中断时由面板自动补一条停驻兜底行。
- **同步历史日志页快捷退回按钮（`hub115/web/static/{index.html,app.js}`）**：从「同步历史」点击「查看日志」进入只读回看时，卡片标题栏左侧新增 **「← 返回同步历史」** 按钮，一键返回历史记录列表。

### 修复与优化 (Fixed & Improved)

- **修复同步历史「时间」列显示 `1970-01-22` 的问题（`hub115/web/static/app.js`）**：`TaskRecord.started_at` 为 Unix 秒级时间戳，改用 `fmtYmdHm` 渲染并加固 `fmtIso` 自动识别秒级数字时间戳。
- **信号中断优雅收口与数据库事务回滚加固（`hub115/cli.py`、`hub115/core/db.py`）**：`sync` 子命令将 `SIGTERM`/`SIGBREAK` 转为 `KeyboardInterrupt` 以便优雅输出进度汇总并标记中断；`db.transaction()` 改为捕获 `BaseException` 执行 `ROLLBACK`，防止中断信号遗留未提交写事务。

> **测试覆盖**：新增 `tests/test_meta_progress.py`（覆盖 200 组随机单调性、4,000 文件节流、异常日志豁免、预算/中断冻结、`TaskManager` 截获与强退兜底、`transaction` 中断回滚），零 SQLite Schema 变更（保持 `v10`）。

---

## [v0.12.9] - 2026-12-28

### 核心亮点：云盘全面支持「文件筛选」（7 大官方分类 + 自定义后缀名）、默认窗口内连续虚拟滚动与可拖拽满宽表头、网格视图 0-API 本地海报墙与 GD/挂载缩略图代理、跨子目录写操作安全加固与发布 CI 校验

### 新增 (Added)

- **云盘「文件筛选」全存储统一支持（`hub115/drive/{filetypes,subtree,cache,scope,service}.py`、`api115/client.py`、`hub115/clouds/gdrive/{tree_cache,service}.py`、`hub115/storages/{filter_scan,service}.py`、`hub115/web/server.py`、`hub115/web/static/{vscroll,drive,dual,app}.js`、`index.html`、`app.css`）**：
  - **统一分类与后缀规范**：新增唯一真源 `hub115/drive/filetypes.py`，与 115 官方 7 大分类（视频 / 音频 / 图片 / 文档 / 软件 / 压缩包 / 书籍）严格互斥对齐并按真机实测校准（`.iso` 归属视频 `type=4`），支持单个扩展名 NFKC 规范化与大小写不敏感筛选。
  - **115 主/副账号零浪费筛选**：禁止 `cid=0` 根目录全盘递归筛选（前后端统一拦阻）；非根目录未脏子树走 0-API 瞬筛（LRU 4 排序缓存、`rev` 失效、`rel_nodes` 精准标注 Emby 受控态），未建树时走 115 原生分页递归筛选（`cur=0, show_dir=0, stdir=0`，严格 1 页 1 API，内置 502 防忽略参数护栏，绝不用 SQLite 充当结果源，深层写失效无条件淘汰筛选缓存）。
  - **Google Drive 与挂载盘支持**：GD 已建树目录支持递归筛选，未建树目录仅筛当前文件夹（最多消费 5 个上游页、修复空页翻页 `next_page_token` 截断）；本地 / SMB / SFTP 挂载新增独立 2 线程有界后台单飞扫描器 `filter_scan.py`（HTTP 最多等 1.2s 返回 `scanning=true` 供 1s 轮询，槽满 429，15s 无轮询中止，60s 全量文件快照绑定 `_ls_gen` 写后即失效）。
  - **前后端交互打磨**：主栏与对侧栏搜索框左侧新增 `[筛选]` 按钮与胶囊、3×3 官方同款弹出面板 +「按后缀名筛选」弹窗、`Shift+F` 快捷键、排序与本地搜索叠加、分栏视图临时回退列表、右键「定位所在目录」、删除/移动弹窗「来自 N 个文件夹」提示，重开浏览器不自动恢复筛选。
- **云盘文件列表默认连续滚动浏览、表头自由拖拽列宽与底部快跳导航（`hub115/web/static/{vscroll,views,drive,dual}.js`、`index.html`、`app.css`、`hub115/drive/{service,subtree,emby_index}.py`、`hub115/clouds/gdrive/{service,tree_cache}.py`）**：
  - 新增虚拟滚动内核 `vscroll.js` 与后端 `local_only=1` 零回源硬守卫（2,000 条/块）；单栏与双栏统一固定视口、吸顶表头、紧凑行高与底栏 `[滚动|分页]` 切换 + `∧/∨` 快速回到顶部/末尾按钮；已缓存目录树 / Emby 本地 SQLite 索引 / 挂载盘自动 0-API 填满全目录畅滚万级文件，115 实时翻页严守用户手势触底 / 单飞 / 1.2s 节流 / 10 页软停 / 429 不自动重试。
  - 列表表头采用满宽均衡布局（名称列弹性铺满，属性列稳贴右缘，消除右侧留白）并支持每列右缘手柄自由拖拽宽度与双击复位，持久化列宽偏好。
- **网格视图 0-API 本地海报墙直读与 GD / 挂载存储统一缩略图代理（`hub115/drive/thumbs.py`、`hub115/clouds/gdrive/{api,service}.py`、`hub115/storages/service.py`、`hub115/web/server.py`、`hub115/web/static/{views,drive,dual}.js`）**：
  - 新增零 115 API 依赖的 `ThumbService` 与 `/api/drive/thumb` 统一代理（`ETag`/`304`/`204`、魔数校验、分级并发限流）：115 网格视图直读本地 `local_root` 落盘的 `poster`/`folder`/`cover`/`fanart` 渲染 2:3 海报墙，GD 按父目录单飞采集 `thumbnailLink` 经账号代理拉取，挂载存储复用列表缓存并做根目录越界与符号链接防护。
- **工程文档与 CI 校验（`.github/workflows/release.yml`、`ROADMAP.md`、`docs/ARCHITECTURE.md`）**：
  - 发布工作流新增 `Verify tag matches hub115.__version__` 校验步骤，防止发版 Tag 与代码版本号不一致；新增长期协作文档 `ROADMAP.md` 与 `docs/ARCHITECTURE.md`。

### 修复与优化 (Fixed & Improved)

- **跨子目录多选写操作安全加固（`hub115/drive/{service,emby_index}.py`、`hub115/storages/sftp_driver.py`、`hub115/backup/transfer_engine.py`、`hub115/web/server.py`）**：
  - 补全深层条目 0-API 写前回填与子树搜索/筛选注册，避免 LRU 淘汰后误报「已过期」；父路径 live 补查设硬上限 20（超限 409「请分批操作」），SQLite 写前祖先链断裂自动回退 live；115 `move`/`copy` 批内按 `casefold(name)` 去重入 `skipped_conflicts`（重复目录不进入合并分支，且确认词按去重前数量判定）。
  - 修复 SFTP `rename`/`move` 未查重名且优先 `posix_rename` 可能静默覆盖目标文件的问题，统一预检目标存在报 409（CLI 禁 shell 账号优雅回退 `list_dir` 检查）；跨存储传输入口与引擎精准拦截不同源顶层重名冲突（409），防止 `replace+move` 覆盖后清理双源。
- **界面体验优化（`hub115/web/static/{index.html,app.css,app.js}`、`hub115/web/config_store.py`）**：
  - 顶栏图标工具条新增「显示 / 文件夹 / 窗口 / 联动」分组文字标签；精简新增/编辑映射表单，合并为单一「名称」并移除容易引起困惑的「Emby 容器路径」输入框（无损兼容已有自定义配置）。
- **修复大库 STRM 全量扫描期间云端删目录导致 `code=20018` 中断与本机受保护目录兜底失效（`api115/tree.py`、`hub115/backup/endpoints.py`）**：
  - `P115TreeLoader.export_tree()` 按需回补未命中子目录祖先链时，遇到云端已删除/不存在（`code=20018` / `FileNotFoundError`）或已移出扫描根的子目录改为记录告警并跳过该目录及孤儿文件（防止误落入根目录生成错误 STRM，同时保持鉴权/网络异常 fail-closed）。
  - 修复 `LocalBrowseService._protected_roots()` 中 `cfg.account.cookie_path` 为 `str` 触发 `AttributeError` 导致 `config.json` / `db` / `vault.key` / `cookie` 受保护目录黑名单失效的安全隐患。
- **修复 Linux CI 临时目录清理竞态与大目录截断缺陷（`hub115/web/server.py`、`hub115/drive/{service,subtree,emby_index}.py`、`hub115/storages/p115_upload.py`、`tests/`）**：
  - 新增幂等 `WebApp.close()` 收口后台线程，消除 `TemporaryDirectory.cleanup` 偶发 `Directory not empty`；修复 SQLite `cache_rev` 指纹滞后与子树 200 条隐式截断；增加超 500 项批量删除二次确认保护。

> **测试覆盖**：新增 `tests/test_drive_thumb.py`、`tests/test_drive_local_only.py` 与 `tests/test_drive_filter.py` 三套全离线单元测试，零 SQLite Schema 变更（保持 `v10`）。

---

## [v0.12.8] - 2026-12-28

### 核心亮点：云盘全面新增网格视图与 Finder 多级分栏视图（覆盖回收站/云下载/分享/最近接收）、侧边栏在线版本检测/一键更新/版本回退/防任务中断重启系统、修复 `proxy.fast_digit_search` 设置回显

### 新增 (Added)

- **云盘多视图体系：列表视图 + 网格视图 + Finder 风格多级分栏视图（`hub115/web/static/{views.js,drive.js,dual.js,recycle.js,links.js,app.js,app.css,index.html}`）**：
  - **顶栏视图切换组**：集成至 Directory Opus 风格顶栏图标条，支持 `Ctrl+Shift+1`（列表）/ `Ctrl+Shift+2`（网格）/ `Ctrl+Shift+3`（分栏）快捷切换与悬停说明浮层，所有标签页独立持久化视图模式与网格尺寸。
  - **网格视图（主栏 + 双栏 + 四大特殊视图全覆盖）**：定制 115 质感大号文件夹与分类型角标文件图标（含手机相册/云下载/最近接收专属图标、视频时长与当年 `MM-DD`/往年 `YYYY-MM-DD` 日期）、底部悬停快捷操作栏（下载/移动/复制/更多）、小/中/大三档尺寸及 `Ctrl+滚轮` 节流缩放、空白处拖曳框选、`Shift` 区间连选、`←/→/↑/↓` 精确二维键盘导航、平面显示按子目录分组展示（严格按可见卡片选择，绝不误选隐藏的已展开目录）、触屏无悬停适配；**回收站**（优先利用列表自带缩略图）、**云下载**、**链接分享**与**最近接收**同步支持网格视图与各自独立记忆。
  - **第三视图 — Finder 风格横向多级分栏（单栏专用）**：单击文件夹即在右侧展开下级目录列（独立短期缓存与防抖请求，保留滚动位置），单击文件弹出右侧预览与一键操作栏（下载/媒体信息/移动/复制/重命名/删除），支持 `↑/↓/←/→` 键盘跨层穿梭与任意层级右键操作。
- **侧边栏在线版本检测、一键更新、本地快照回退与安全重启（`hub115/web/{updater.py,server.py}`、`docker/entrypoint.py`、`hub115/web/static/{app.js,app.css,index.html}`）**：
  - **侧边栏品牌区版本徽章与悬浮卡片**：左上角 `hub115` 下展示当前版本胶囊（自动后台 60 分钟缓存检查 GitHub Releases，遇限流自动降级重定向解析，支持代理回退与手动点 `↻` 实时检查）；发现新版本高亮绿点提示并展示发布摘要，支持一键下载更新与底部折叠「版本回退」（含本地备份快照秒级离线回退与 GitHub 历史正式版回退）。
  - **安全事务更新与防误删白名单**：下载归档严格拦截路径穿越/符号链接/体积与条目数超限，校验包内 `__version__` 与目标 Tag 一致并全量 `py_compile` 预编译；落盘前自动按磁盘真实版本创建源码备份并持久化事务状态，中途失败自动回滚恢复；严格白名单源码同步与已管理文件清单差集清理，绝不触碰 `config.json`、`data/`、`logs/`、`secrets/`、`cookies*`、`*.db*` 或用户自建文件。
  - **全量后台任务防中断守卫与 `boot_id` 真重启校验**：更新/回退/重启实时探测全部 7 类运行中任务（STRM 同步、备份/秒传、媒体整理/合并、Web 上传、生活事件同步、本地联动落盘、元数据回传），探测失败 fail-closed，更新中严格 `409` 拦截重启；systemd 通过 `systemd-run --no-block` 独立重启全部活跃 `hub115-*.service` 并校验返回码，Docker 通过统一哨兵通知 `entrypoint.py` 优雅重启全部子服务，`/health` 新增唯一 `boot_id` 确保页面观测到真实新进程上线后再刷新。

### 修复与优化 (Fixed & Improved)

- **修复「纯数字搜索快通路」(`proxy.fast_digit_search`) 在设置页勾选保存后界面不回显的问题（`hub115/web/server.py`）**：补齐 `effective_settings()` 中 `proxy.fast_digit_search` 返回字段。
- **界面精简**：移除右上角冗余「秒传」胶囊按钮与侧边栏左下角重复版本号，清理 `rapid.js` / `app.css` 对应残留代码；删除确认弹窗选中文件夹时明确列出被删目录名称防误操作。

> **测试覆盖**：新增 `tests/test_updater.py`（34 项单元测试，覆盖事务自动回滚、白名单与受保护文件、并发重启拦截、Tag 一致性校验、Docker 哨兵路径与 systemd 报错上报），零 SQLite Schema 变更（保持 `v10`）。

---

## [v0.12.7] - 2026-12-27

### 核心亮点：云盘顶栏工具组全面升级为 Directory Opus 风格清爽图标栏与定制悬停说明浮层，精简冗余按钮

### 优化 (Improved)

- **云盘顶栏 Directory Opus 风格图标工具组与悬停说明浮层（`hub115/web/static/{index.html,app.css,app.js,drive.js,dual.js}`）**：
  - 移除顶栏冗余的「云端搜索」与「秒传任务」按钮（搜索框已支持无结果自动云搜与回车直搜，传输任务统一在任务中心查看），第二行文件操作栏在 115 与本地存储视图下自动隐藏空白工具区，视觉更通透。
  - 将「平面显示」「全部收起」「单栏 / 垂直双栏 / 水平双栏」「右侧详情面板」「双栏联动（互换 / 导航锁 / 目录差异对比）」与「快捷键速查」统一收归至顶栏右侧紧凑图标工具条，按细竖线分组呈现，重绘带窗口标题条的视图/布局与四宫格平面显示矢量图标，激活态采用柔和绿/蓝高亮框并完整适配深浅双色主题。
  - 新增 Directory Opus 风格定制悬停说明浮层：悬停任意顶栏图标即展示「功能标题 + 快捷键徽标 + 详细说明 + 蓝色 `i` 状态/提示信息」（自动防越界遮挡，根目录暂不可用平面显示时悬停亦可查看原因说明）。

> **兼容性**：纯前端静态资源优化，零后端接口与 SQLite Schema 变更（保持 `v10`）。

---

## [v0.12.6] - 2026-12-27

### 核心亮点：Emby 反代新增「纯数字搜索快通路」，配合「纯数字视为 TMDB ID」插件时数字搜索提速约 29 倍

### 新增 (Added)

- **纯数字 TMDB ID 搜索快通路（`hub115/proxy/server.py`、`core/config.py`、`web/{config_store.py,static/index.html}`）**：
  - Emby 开启「纯数字搜索词视为 TMDB ID」类插件后，Emby Web 搜索页一次并发 10~12 路分类搜索，演员 / 分集 / 音乐 / 工作室 / 流派 / 标签等分类会被改写为全表 `ProviderIds` 扫描（单路 1.5~3.2s），手动连续输入数字时极易排满 Emby 数据库连接池导致整页卡死 15~25 秒。
  - 新增 `proxy.fast_digit_search` 开关（**默认关闭**，在「设置 → 播放与反代策略」勾选「纯数字搜索快通路」即可开启）：仅对 `GET/HEAD` 且 `SearchTerm` 为 ≥2 位纯 ASCII 数字的请求生效——`/Persons`、`/Studios`、`/Genres`、`/MusicGenres`、`/Artists`、`/Tags` 及纯非影视类型的 `/Items` 查询直接返回空列表；`TopResults` 等混合类型查询仅剔除慢类型、保留 `Movie / Series / BoxSet / Playlist / Video` 后透传；纯影视查询、中文 / 英文 / 混合词、1 位数字及其他接口完全不受影响，并与安全层已有的请求改写叠加生效。
  - 线上 110 万条目库实测：单波 12 路并发数字搜索 `4.70s → 0.16s`，连续 4 波 48 路请求由卡死 15~25s 降至合计 `1.25s`。
  - 未安装该插件的用户请保持关闭（否则纯数字词将搜不到同名演员、分集或专辑）。

> **测试覆盖**：新增 `tests/test_proxy_digit_search.py`（6 项），零 SQLite Schema 变更（保持 `v10`）。

---

## [v0.12.5] - 2026-12-26

### 核心亮点：修复中文/非 ASCII 唯一名称映射目录树缓存碰撞串库缺陷、备份与秒传任务结束后统一合并推送 Emby 刷新

### 修复 (Fixed)

- **彻底修复纯中文或非 ASCII 唯一名称映射目录树缓存碰撞导致第 2 个映射错误生成第 1 个库内容的问题（`hub115/sync/{remote,__init__}.py`、`web/server.py`、`web/static/index.html`）**：
  - `tree_cache_path()` 原先将非英文字符统一替换为 `_`，导致多个纯中文唯一名称映射（如 `华语剧` 与 `电影测试`）共用同一个 `_.json.gz` 缓存文件。现改为纯安全 ASCII 名称继续沿用 `<name>.json.gz`（现有缓存零失效），含中文/空格/特殊字符的映射名自动附加 16 位 SHA-256 哈希实现严格隔离，并对历史单中文映射缓存提供基于头部 `mapping` 校验的平滑迁移兼容。
  - `load_tree_cache()`、`peek_tree_cache_meta()`、`tree_cache_mtime()`、`tree_cache_uid_mismatched()`、`tree_cache_naming_mismatched()` 与 `prune_cached_meta()` 全部补齐 `mapping` 归属与显式 `scan_cid` 一致性校验，彻底杜绝跨映射误命中。
  - 编辑映射修改云端目标目录时自动失效旧目录树缓存；删除映射时同步清理该映射自身的目录树缓存与 SQLite `mappings` / `emby_pending` 残留索引，避免删除重建同名映射时读回旧目录记录；面板唯一名称提示调整为「唯一名称（推荐英文/数字，支持中文）」。

### 优化 (Improved)

- **备份 / 秒传任务结束后统一合并推送一次 Emby 刷新，消除任务运行期间每 8–10 秒反复刷屏（`hub115/rapid/{engine,runner}.py`、`backup/transfer_engine.py`、`drive/linkage.py`、`sync/{emby,life}.py`、`core/db.py`）**：
  - `RapidEngine` 与 `UniversalTransferEngine` 移除运行期间每 8–10 秒 / 每 30–50 文件自动唤醒 `drive-apply` 推 Emby 的逻辑；仅在大任务累计 500 文件时做防崩检查点落盘（带 `defer_emby=True` 暂缓推 Emby），镜像复用（`move`/`rename`）与镜像清理（`delete`）同步暂缓并保持先上传后删除的严格时序。
  - 任务状态收敛（完成 / 暂停 / 终止 / 配额与风控冷却 / 异常退出）后，在 `finally` 统一落盘剩余变更并下发 `flush_all_emby=True`（或轻量 `emby_flush` 信号），`RapidRunner` 先收敛终态再唤醒 `drive-apply`，实现单次合并去重推送 Emby；普通云盘面板手动操作仍保持即时刷新。
  - `core/db.py` 新增基于运行态与 90 秒心跳防死锁的 `emby_active_backup_mapping_ids()`，`EmbyQueue.flush()` 新增 `exclude_mapping_ids` 支持；并发运行的 115 生活事件同步继续正常消费事件（防大任务触发洪峰），但暂不中途抢推正在被备份任务写入的媒体库，其余空闲库保持实时推送。

> **兼容性**：零 SQLite Schema 变更（保持 `v10`），纯 ASCII 映射缓存文件零失效，历史单个中文映射旧缓存平滑自动迁移。

---

## [v0.12.4] - 2026-12-25

### 核心亮点：115 双长连接满速下载与全库 Linux TCP 窗口调优（提速 13×）、全存储互通复制/移动/下载与 Directory Opus 双栏一键直传、Emby 删片全局范围与日志独立分页、离线 500 行自动分批提交、OSS 409 恢复（PR #50）与 Life 瞬时抖动防误报（PR #51）

### 新增与优化 (Added & Improved)

- **115 高速双长连接直写引擎与全库 Linux TCP 动态窗口修复（`hub115/backup/{p115_stream,transfer_engine}.py`、`api115/oss.py`、`clouds/gdrive/upload.py`）**：
  - 移除 `p115_stream.py`、`api115/oss.py` 与 `clouds/gdrive/upload.py` 中 3 处 `setsockopt(SO_RCVBUF / SO_SNDBUF, 4MB)` 调用，彻底解除 Linux 默认 `rmem_max/wmem_max=208KB` 锁死内核动态窗口（单流被限死在 ~3.5 MB/s）的瓶颈，115 下载、OSS 分片上传与 Google Drive 上传全面恢复内核 `tcp_rmem/tcp_wmem` 动态窗口自动调优。
  - `115 → 本机 / 本地存储` 对 `>= 8 MiB` 文件采用双持久长连接并行直写（整文件仅 2 次 HTTP GET，消除短分段重建 TLS 触发 403；统一 Chrome UA 并按小写去重；第 2 路遇 403 自动零浪费回退单流；页缓存内补算 SHA-1 完整校验），单文件实测满速 50+ MB/s 追平官方客户端。
- **云盘全存储互通复制 / 移动 / 下载与 Directory Opus 风格双栏一键直传（`hub115/web/server.py`、`backup/transfer_engine.py`、`web/static/{drive,dual}.js`、`index.html`、`app.css`）**：
  - 新增 `POST /api/drive/transfer` 与 `UniversalTransferEngine` 多选文件/文件夹混合精准扫描（单文件 0 额外列举、复制模式对本地挂载与 GD 目标仅按需列举涉及子目录、跨存储移动全量确认传输一致后才将源 115 移入回收站或清理源挂载，严禁只读源与 Emby 映射根目录跨盘移出）。
  - 「移动 / 复制」弹窗顶部新增目标存储切换条（`115 主账号`、`115 副号`、`Google Drive`、可写本地/SMB/SFTP 挂载全互通），「下载」在多选或选文件夹时自动变为「下载到本地」并一键定位本地存储。
  - **双栏一键直传与交互打磨**：双栏同存储点「移动 / 复制」直接以对侧目录为目标 **0 弹窗秒执行**并自动静默刷新对侧栏；不同存储点「复制」0 弹窗直接创建后台下载/秒传/上传任务，点「移动」简洁二次确认后执行；补齐副栏「每页显示条数」选择器并改为**按标签页独立持久化**；关闭双栏某侧最后一个标签页自动平滑退出双栏回到单栏。
  - **高效多选与快捷键**：修复按住 `Shift` 直接勾选复选框无法触发区间连选的问题（同步支持 `Shift+↑/↓` 键盘连选与双栏副栏转发）；新增全局与双栏通用的复制/移动快捷键 **`Alt+C / F5`**（复制）与 **`Alt+M / F6`**（移动，独立窗口模式兼容 `Ctrl+1/2`）。
- **Emby 删片联动全局范围开关、映射批量设置与系统日志独立分页分栏（`hub115/core/config.py`、`drive/embydelete.py`、`web/{config_store,server}.py`、`web/static/{embydelete,app}.js`、`index.html`、`app.css`）**：
  - 全局「Emby 删片联动 115」卡片新增 **`全部已启用映射`**（覆盖全部启用及后续新建映射，无需逐个媒体库配置）与 **`仅指定映射`**（卡片内一屏 `全选 / 仅已启用 / 反选 / 清空` 批量勾选）；卡片已启用且未改动时按钮静默显示柔和绿 `✓ 已启用`，改动配置后再点亮保存按钮。
  - 历史删片记录迁入 **「系统日志 → 删片联动」** 独立分栏，接入统一分页条（`20/50/100` + `1～200` 自定义 + `GO` 跳页）、状态筛选、关键字搜索与待确认处理；设置页仅保留状态摘要、一键跳转与待确认快捷区。
  - 「STRM 同步 → 全部目录」新增 `POST /api/mappings/batch`、`全选本组` 与「批量设置…」弹窗，支持一次批量调整多个映射的 `Emby 删片联动`、启用状态、元数据回传、字幕/元数据同步与接管旧 STRM。
- **云下载链接识别上限升至 500 行 + 每批 50 条自动分批提交（`hub115/web/links_api.py`、`web/static/links.js`、`index.html`）**：
  - 文本识别上限 `MAX_LINES` 提升至 `500`，前端自动按每批 `50` 条顺序分批提交并实时展示批次进度与结果汇总，命中风控/配额/空间限制即停后续批次，支持一键「重试全部失败」，彻底消除此前 200 行识别与 50 条提交的上限冲突。
- **任务中心全视图快捷控制与精准传输标签（`hub115/web/static/tasks.js`）**：
  - 「源端读取/下载」「目标写入/上传」「待上传/配额延后」「已完成/异常」四个视图行内直接补齐 `暂停 / 继续 / 终止 / 重试` 按钮；按目标存储类型精准展示「下载到本地 / 本地复制 / 流式上传 / 跨盘直传 / 跨盘移动 / 秒传+上传兜底」及对应完成计数。

### 修复 (Fixed)

- **阿里云 OSS 顺序分片重发遇 `409 PartAlreadyExist` 自动对账恢复（PR #50，`api115/oss.py`、`hub115/backup/{rules,transfer_engine}.py`、`rapid/transfer.py`）**：
  - 分片已落盘但响应丢失触发重发被 409 拒绝时，自动调用 `ListParts` 严格核对分片号、大小与 MD5，全部一致即续传，不一致则报错并放弃会话；修复 `_transfer_to_115` 中 `except OssError` 排在 `RuntimeError` 后从未生效的缺陷及分片异常时读取线程阻塞问题，提交结果不明记为 `uncertain` 并在规则摘要透出 `n_uncertain`。
- **Life 增量同步偶发单次网络抖动不再误触告警刷屏（PR #51，`hub115/web/health.py`、`README.md`）**：
  - 仅对非认证失败的瞬时 `backoff` 或含 `COOKIE_UNCONFIRMED` 的 `error` 要求连续失败 `fail_streak >= 3` 才在 `/health` 报 `error`，未满 3 次继续走 `held / stale / cookie` 检查，避免单次代理/网络超时穿透去抖窗口造成 Webhook/Telegram 成对刷屏；认证失效、母 Cookie 续登失败、本地应用错误与熔断暂停等保持首次即报。

> **测试覆盖**：PR `#50` 与 `#51` 新增 `tests/fake_oss.py`、`tests/test_oss_part_exists.py` 及健康状态回归用例（Linux CI 全量 654 项测试全绿通过），零 SQLite Schema 变更（保持 `v10`）。

---

## [v0.12.3] - 2026-12-24

### 核心亮点：谷歌盘 → 115 风控即停冷却（PR #48）、本机 → 115 按需列举与大目录原生目录树导出（PR #49）、云盘搜索框无结果自动搜索 + 子树 0-API 秒搜、离线元数据源模式卡状态优化

### 新增与优化 (Improved)

- **本机 → 115 增量备份按需局部列举 + 大目录原生目录树导出核对（PR #49，`api115/{client,transport,utils}.py`、`hub115/backup/transfer_engine.py`、`web/server.py`）**：
  - `copy` 模式不再每次全量列举整个 115 目标目录，改为只列待写入的对应子目录；已存在目录必先列举确认再写入，且不再复用 900 秒旧树快照，彻底避免传出同名副本；定时任务按本计划已有记录跳过未变更文件，手动触发则忽略历史重新核对 115，方便一键补回云端误删文件（`sync` 镜像模式保持全量列举不变）。
  - 主账号 `copy + skip` 需核对的已有目录超过 50 个时，改用 115 官方原生「导出目录树」一次拉回比对（仅用于确认「文件已存在」，未命中项上传前仍会列目录确认；导出失败、超 30 分钟超时、层级跳增或缺失超 0.1% 自动回退逐目录列举；等待期间支持暂停/取消，完成后自动清理本次生成的导出 txt）。
- **云盘文件智能搜索：当前页秒滤 + 无结果自动防抖搜索 + 115 子树 0-API 递归秒搜（`hub115/drive/{subtree,service}.py`、`web/static/{drive,dual}.js`、`index.html`）**：
  - 主栏与双栏副栏搜索框输入关键词后先零延迟过滤当前页（含已展开目录），有命中立即显示；当前页无命中时在中文输入法上屏后自动防抖触发搜索（已缓存子树 `260ms`、云端接口 `480ms`），无需再手动按回车；清空关键词或改回当前页已有词时基于本页快照 **0-API 瞬间还原**（保留原页码）；按回车或点「云端搜索」仍支持强制全目录搜索。
  - 后端 `DriveService.search` 针对 115 主号与全部副号的非根目录查询，优先在有效且未标脏的子树内存快照内做 0-API 递归搜索（支持多词空格与匹配），大幅降低频繁搜索触发风控的风险；多页本地挂载目录同步支持自动跨页过滤。
- **离线元数据源（MetaDB v2）四张模式卡状态视觉优化（`hub115/web/static/{index.html,app.css,tidy.js}`）**：
  - 当前生效卡片标题栏新增绿色 `● 当前已启用`（或异常态 `路径异常 · 需重新校验`）徽标，按钮切换为柔和绿色禁用态 `✓ 已启用`（自有本地目录旁附「重载」按钮，改动路径时实时点亮蓝色 `校验并切换`）；在线导入卡片启用后文案切换为 `导入 / 更新公开包`；其余未启用卡片退为次级按钮，主次清晰无误导。

### 修复 (Fixed)

- **谷歌盘 → 115 秒传与镜像同步命中 115 风控即停冷却（PR #48，`api115/client.py`、`hub115/rapid/engine.py`）**：
  - 与 PR #47 保持一致规则：首次命中 115 限流/风控后其余线程、客户端重试与批量接口不再发请求，保留待传条目进入 2 小时冷却并自动续传，冷却期间其他涉及 115 的任务统一等待；暂停与取消在列举、建目录、上传与清理阶段数秒内生效；GD 自身限流不误判为 115 风控。
  - 115 列表返回不完整时不再当成空目录处理，新建目录若发现已存在先列内容再写，防止产生同名副本；镜像清理分批登记已删 ID，中途停止不丢失本地联动事件。
- **修复 115 副号在搜索结果中双击进入子目录时未重置 `searchMode` 的问题**（`hub115/web/static/drive.js`），以及 `.td-mode-card.on` 引用未定义 CSS 变量导致激活边框显白的问题（`app.css`）。

> **测试覆盖**：PR `#48` 与 `#49` 共新增 4 个离线测试模块（`test_rapid_115_stop.py`、`test_backup_115_export.py`、`test_backup_115_listing.py`、`test_backup_115_trigger.py`），Linux CI 全量单元测试全部通过，零 SQLite Schema 变更（保持 `v10`）。

---

## [v0.12.2] - 2026-12-24

### 核心亮点：备份任务命中 115 风控即停冷却与列举可秒级响应暂停/终止（PR #47）、侧边栏左下角版本号实时同步

### 修复与优化 (Fixed)

- **备份任务命中 115 风控即停冷却，列举与传输阶段即时响应暂停与终止（PR #47，`api115/{__init__,errors,ratelimit}.py`、`hub115/backup/transfer_engine.py`、`web/static/{backup,rapid,tasks}.js`）**：
  - **首个风控响应即停且统一排队冷却**：115 目标端或源端平铺列举遇到风控/限流时不再回退逐目录列举；首个风控响应在串行锁内登记后，传输阶段其余线程、客户端自带重试及批量接口一律不再继续发请求（115 → 本机取直链同步生效，GD 侧限流不误判为 115 风控），任务保留待传条目按配额等待同一机制进入 2 小时风控冷却并自动续传，冷却期间其他涉及 115 的备份任务统一等待。
  - **列举与等待期间秒级响应终止/暂停**：`P115Gate` 每次请求前及风控暂停期间均检查取消与暂停标记，面板手动停止/暂停与 `SIGTERM` 数秒内生效；任务中心、秒传与备份页面同步展示「风控冷却中」状态徽标。
  - **覆盖替换原子收尾与不完整列举防重名副本**：已完成临时名上传的覆盖替换（`_finalize_replace_115`）会继续收尾不受停机中断，且改名因风控失败时不删除原文件；逐目录回退列举强制校验响应携带 `count` 且翻页取齐，列表不完整的目录拒绝盲目写入，避免产生同名副本。
- **修复侧边栏左下角版本号长期停留在旧占位文本 `v0.1.0` 的问题（`hub115/web/static/{app.js,index.html}`）**：
  - 此前仅在打开「STRM 同步」页时才会更新 `#verText`，若直接停留或收藏在「云盘文件」「用户管理」等页面会一直显示模板静态文本 `v0.1.0`。现改为在全局启动心跳 `heartbeat()` 请求 `/health` 时实时写入服务端当前版本号（模板初始占位改为 `v—`），并刷新本次改动前端脚本缓存参数。

> **测试覆盖**：新增 16 项离线单元测试（`tests/fake115.py`、`tests/test_backup_115_stop.py`），全量 571 项测试套件在 Linux CI 全绿通过，零 SQLite Schema 变更（保持 `v10`）。

---

## [v0.12.1] - 2026-12-23

### 核心亮点：Emby 媒体库归属与子目录精准统计（PR #42）、备份覆盖与镜像清理防越界保护（PR #44）、断网/SSL/5xx 不再误报「Cookie 无效」（PR #46）

### 修复与优化 (Fixed)

- **Emby 媒体库页不再把已同步的库误标为「本地直通」（PR #42，Closes #41，`hub115/core/db.py`、`web/server.py`、`app.js`、`index.html`）**：
  - 同一映射目录下挂载多个 Emby 子目录库时，改为按目录包含关系归属（一个映射可关联多个 Emby 库），优先匹配 `emby_root`，避免容器路径巧合误认本地库。
  - 新增只读单次扫描查询 `get_subtree_stats`（随现有 30 秒汇总缓存失效），对仅覆盖部分映射目录的库精准统计视频数、容量、SHA-1 与字幕，并在同步/强刷/预览按钮及详情弹窗注明实际处理范围仍为整个映射。
  - 将合集、播放列表及无目录的系统库独立归为「Emby 系统库」，不再混入本地硬盘媒体库计数。
- **备份「覆盖」与镜像清理严守目标目录边界（PR #44，Closes #43，`hub115/backup/transfer_engine.py`、`storages/{base,local_driver,sftp_driver,smb_driver}.py`）**：
  - 修复目标端存在仅大小写不同的重名目录/文件（如 `Movies/` 与 `movies/`）时错盖其他目录的问题：同名精确匹配优先，无精确匹配且存在多个大小写候选时拒绝猜测并记为失败项（覆盖本机、挂载、115、Google Drive 目标）。
  - 挂载目标下指向范围外的目录链接（含 `keep_root` 外层目录自身为链接）一律拒绝穿透写入与列举清理，无法解析指向的 SMB 链接同样拒绝写入与清理；修复 SFTP（paramiko）删除链接时递归误删目标的问题（改用 `lstat` 仅删除链接本身）；目标目录列举失败时拒绝盲写。
- **网络异常 / SSL 断连 / 5xx 不再误报「Cookie 无效」（PR #46，Closes #45，`api115/{auth,errors}.py`、`hub115/drive/service.py`、`backup/transfer_engine.py`、`rapid/engine.py`、`web/{health,server}.py`）**：
  - 在 `load_cookie_client` 与 `CookieReloginManager.relogin` 源头区分「无法向 115 确认登录状态（断网、SSL 断连、超时、代理、5xx、408、限流风控、验证页）」与「115 明确拒绝登录（401、99、990001 等）」，前者抛 `CookieUnconfirmedError`（`BatchFatalError` 子类），提示暂不可用且跳过注定失败的自动续登。
  - 云盘页返回 503 且不再弹出重新扫码引导，`/health`、Webhook 与 Telegram 告警不再把此类瞬时断网误判为 `master_cookie: invalid`；明确登录拒绝仍保持最高判定优先级与即时告警。

> **测试覆盖**：新增 34 项离线单元测试（`tests/test_emby_libraries_view.py` 4 项 + `tests/test_backup_replace_scope.py` 21 项 + `tests/test_login_unconfirmed.py` 9 项），全量 550+ 项测试套件在 Linux CI 全绿通过，零 SQLite Schema 变更（保持 `v10`）。

---

## [v0.12.0] - 2026-12-23

### 核心亮点：垂直/水平双栏独立分屏与实时目录差异对比、全账号 115 云下载 / 链接分享 / 最近接收深度集成、115 原生置顶与三大系统目录守护、全云盘统一自定义分页（1～200）及自动记忆上次停留页

### 新增功能 (Added)

- **Directory Opus 风格垂直 / 水平双栏分屏与实时目录对比（`hub115/web/static/dual.js`、`drive.js`、`index.html`、`app.css`、`app.js`、`rapid.js`）**：
  - 支持 **单栏 / 垂直双栏（左右，`Alt+V`）/ 水平双栏（上下，`Alt+H`）** 一键切换，可拖拽极简分割条调整比例（垂直/水平比例独立记忆，双击复位 50/50，键盘方向键微调）及一键互换位置（`Alt+S`）。
  - **两栏各自独立标签组**：双栏模式下左右（或上下）面板顶部各挂独立标签条与 `+` 新建按钮（总上限 20 个，持久化归属各自面板），切换、新建、关闭互不干扰；右键标签支持「移动到对侧面板」「在对侧面板复制打开」「关闭本栏其他标签」，切回单栏自动汇总保留全部标签。
  - **共享全局命令栏 + 零闪烁焦点互换**：将「云端搜索 / 镜像同步 / 秒传任务 / 全部收起 / 平面显示 / 详情开关」统一收至顶部全局工具栏右侧，两栏地址栏与表格列 1:1 完全对称；点击副栏或按 `Tab` 时同帧互换焦点高亮且屏幕内容原地不动（30 秒新鲜期内 0 额外请求），切走自动收起旧面板详情并清空旧勾选防止误操作。
  - **实时目录差异对比（`Alt+X`）**：按 `文件名 + 大小 + 40 位 SHA-1` 实时比对（含 `115 ↔ GD` 跨网盘内容比对及平面展开相对路径比对），行尾右侧色条清晰区分「独有 / 差异 / 相同 / 未定（分页未拉全如实提示）」；汇总条支持「仅看差异」「忽略大小写」及一键勾选活动栏独有/差异项。
  - **双向导航锁（`Alt+L`）与跨栏协同（`Alt+C` / `Alt+M`）**：同步进入/返回同名子目录（失步自动暂停、回退同级恢复）；同账号 115 主/副号与可写挂载支持预置对侧目录发起复制/移动（完整保留 Emby 受控预览、防误删校验及禁移入自身子目录保护）；支持从 Google Drive 一键预置对侧 115 主号目录创建秒传任务。
  - **按分屏方向自适应详情停靠**：垂直双栏（高而窄）下详情栏内嵌于当前活动面板底部并采用双列紧凑横排（零滚动条、不挤窄双栏）；水平双栏（宽而矮）与单栏下自动停靠于最右侧第三列，零遮挡上下文件列表；切换回收站/云下载/分享/最近接收子视图自动挂起与恢复。
- **115 云下载、链接分享与最近接收原生嵌入云盘侧栏（全部 115 账号通用，`api115/transport.py`、`hub115/web/links_api.py`、`server.py`、`links.js`）**：
  - 将「云下载」「链接分享」「最近接收」从独立入口重构并原生嵌入云盘左侧「回收站」下方，全面覆盖主账号与全部已添加 115 副号（`/api/p115/<id>/links/*`），移除旧入口视觉割裂。
  - **云下载**：接入 115 原生任务计数与状态筛选（全部 / 正在下载 / 下载失败 / 完成记录）、完整不截断自动换行标题、批量勾选删除记录（`flag=0` 严守保留网盘文件）与复制脱敏链接（自动剥离磁力 `tr=` 参数防泄露私有站 passkey）。
  - **链接分享**：支持全部 / 正常 / 已失效筛选、完整带标题与访问码一键复制弹窗、分享详情查看与差量编辑（保留非预设有效期，仅提交实际变更字段）、变更访问码（自定义/随机/取消，采用 `crypto.getRandomValues`）、重置接收次数、开关免登录下载与批量取消分享（原文件保留）；接收分享弹窗首次加载根目录默认自动勾选待转存项。
  - **最近接收**：完整历史记录浏览、点击文件夹/位置直达目标云盘目录、右侧详情属性栏联动查看完整路径与体积统计，支持批量清理历史记录（`with_file=0` 保留网盘文件）。
- **115 原生置顶、三大系统目录守护与全云盘统一自定义分页（`hub115/drive/service.py`、`subtree.py`、`scope.py`、`recycle.js`）**：
  - 支持 115 文件与文件夹云端原生置顶/取消置顶（`/api/drive/top`、`/api/p115/<id>/top`），列表严格按五段排序（用户置顶目录 → 根目录 `手机相册 / 云下载 / 最近接收` → 普通目录 → 置顶文件 → 普通文件，文件夹永不与文件混排）；三大系统目录展示专属图标并前后端双重禁止重命名。
  - **全云盘 5 处分页统一与自定义条数**：将「全部文件」「回收站」「云下载」「链接分享」「最近接收」统一为官方风格分页条（含内嵌 `GO` 正整数跳页）与 `1～200` 自定义每页条数弹窗（按视图独立持久化）。
  - **记住上次最后停留页面**：无显式 `#hash` 重新打开面板时，自动恢复上次离开前停留的侧栏页面与云盘子视图/标签页。

### 修复与优化 (Fixed & Improved)

- **置顶状态全链路一致性修复**：补齐 `P115SubtreeSnapshot.to_disk_dict()` `is_top` 序列化、`reconcile_dirs()` 对账同步、平铺建树与 `replace_subtree()` 嫁接保留，以及 Emby SQLite 直读目录写后 `_mark_live_bypass`；根目录（`cid="0"`）在 `off + lim <= 2000` 内一次拉齐做全局五段置顶排序再分页切片，解决小分页下三大系统目录跑到第 2 页的问题，翻页 0 API。
- **多账号隔离与分享/接收性能提速**：非主号 `Pause` 不写入全局风控冷却文件，副号风控不再牵连主号与其他副号；`LinksApi` 新增线程安全带代际号防旧读污染的 120 秒分享/接收短缓存，首页全覆盖时省掉多余的计数请求；前端配合按账号内存缓存与本地快照实现切换秒开；批量操作上限提升至 200 并拆分数量超限与格式错误提示。
- **前端健壮性加固**：修复切换账号在途响应串号、末页删空自动回退、当前页本地筛选不误清已选项、回收站分页事件绑定修复，以及双栏跨栏快捷键切换状态机与副栏 `DS.loading` 泄漏防护。

> **测试覆盖**：`tests/test_links.py` 扩充至 44 项离线单元测试（覆盖置顶落盘往返/对账/嫁接、三大系统目录禁改名、多账号风控隔离、根目录 2000 边界分页、缓存并发代际防污染、多账号路由鉴权/CSRF 与严格布尔校验），全部通过；全量 14 个前端 JS 文件语法校验、双栏状态机冒烟测试与 `tidy selftest` 均通过，零 SQLite Schema 变更（保持 `v10`）。

---

## [v0.11.0] - 2026-12-23

### 核心亮点：内置 Telegram 通知（组件告警、任务摘要与按剧/季聚合入库汇总，PR #37）与 Telegram 机器人交互命令（发链接、查状态、触发同步与处理冻结库，PR #39）

### 新增功能 (Added)

- **内置 Telegram 通知（PR #37，Closes #36，`hub115/web/telegram.py`、`tgapi.py`、`sync/ingest.py`、`sync/executor.py`、`web/webhook.py`）**：
  - 默认关闭、纯标准库零新依赖、零 SQLite Schema 变更；仅调用 Bot API `sendMessage`，支持私聊、普通群、超级群组与群内话题（最多 20 个发送目标），支持 HTTP / SOCKS5 代理与自建 Bot API 地址。
  - 支持三类可独立开关的通知：**组件异常与恢复**（复用 `WebhookNotifier` 轮询与去抖逻辑，状态独立记录）、**面板同步任务完成摘要**、以及**按映射 / 剧 / 季合并的入库汇总**（`sync` 子进程写本地记录，由面板统一聚合发送，自动过滤洗版与重复通知）。
  - 严格凭据与内容边界：Token 仅用于请求路径且永不落日志与 `/health`、更换 API 地址强制重填 Token、通知内容不含报错原文/路径/Cookie/直链；支持 429 `retry_after` 退避与群升级超级群组自动迁投提示；系统设置「STRM 同步」新增 Telegram 配置卡片与「发送测试」按钮。
- **内置 Telegram 机器人命令（PR #39，Closes #38，`hub115/web/tgbot.py`、`tgapi.py`、`links_api.py`、`server.py`、`index.html`、`app.js`）**：
  - 独立开关且默认关闭，基于长轮询 `getUpdates`，无需公网地址或反向代理。
  - 支持发送磁力 / `ed2k` / `HTTP(S)` / 115 分享链接，自动解析回显并经按钮确认后复走面板「添加链接」同一后端提交至预设目录；支持 `/status`、`/sync [库名]`、`/tasks`、`/id`、`/help`，以及查看冻结映射明细与二次确认单库重新对账（超删除上限仍保持冻结，不在聊天内放行删除）。
  - 严格安全守卫：仅响应配置中的白名单用户 ID 且限定在发送目标的数字会话内，忽略转发/编辑/匿名管理员/频道身份；确认按钮一次性、绑定发起人且带有效期；启动与断线后自动丢弃积压命令；遇 `409` 多实例冲突自动停止轮询不抢占。

> **测试覆盖**：新增 90 项离线单元测试（`tests/test_telegram.py` 54 项 + `tests/test_tgbot.py` 36 项），全量 505 项测试套件全部通过，零 SQLite Schema 变更（保持 `v10`）。

---

## [v0.10.2] - 2026-12-22

### 核心亮点：115 永久违规字幕隔离跳过不再锁死缓存缺口标记、服务重启后云盘写操作预检自动回填缓存

### 修复与优化 (Fixed)

- **修复 115 永久违规字幕（`code=50038`）导致全量对账永远无法清除 `needs_full`（缓存缺口）的问题（`hub115/sync/executor.py`、`planner.py`）**：
  - 外挂字幕拉取遇到 115 永久违规限制（`code=50038` / `违规内容`）时，写入 `master_files(state='skipped', state_detail='banned:...')` 并计入 `sub_skip`，不再反复重试或阻断全量对账清除 `needs_full=0`；临时网络/限速字幕失败仍严格保留原重试与洪峰保护语义，文件更换内容（SHA-1/大小变更）后自动重新拉取。
- **修复服务重启后云盘写操作预检误报「文件列表已过期」（`hub115/drive/service.py`）**：
  - 新增 `_get_items_or_rehydrate`，在删除、移动、复制、重命名与影响预检遇到进程内条目注册表缺失（如升级重启后浏览器停留在旧页面）时，自动按当前目录（优先永久子树磁盘缓存与 Emby 索引，0 API）回填一次；仅当目标条目确实已不在目录内时才提示刷新。

---

## [v0.10.1] - 2026-12-22

### 核心亮点：空文件 SHA-1 四层拦截与改名隔离修复、媒体整理「执行与历史」面板收起/展开优化、MetaDB v2 公开离线库 GitHub Release 分发

### 修复与优化 (Fixed & Improved)

- **根治 0 字节空文件通用 SHA-1 误匹配导致 115 整理 P3 批量改名中断（`hub115/tidy/engine/metadb_schema_v2.py`、`meta_store.py`、`organizer.py`、`p115_executor.py`、`metadb.py`）**：
  - 在 `MetaStore`（L0 查询与沉淀写入）、Outbox 消费端、`organizer.py` 计划生成及 `audit_public_db` 公开库审计四层统一拦截空文件通用 SHA-1（`DA39A3EE5E6B4B0D3255BFEF95601890AFD80709`）与 `file_size <= 0` 指纹。
  - `organizer.py` 仅当源视频与离线库标准名扩展名一致时才套用 `std_filename`，避免 `.mp4` 被错误改名为 `.mkv`。
  - `p115_executor.py` 在 P1 前置改名与 P3 后置改名执行前逐条预检扩展名一致性，自动隔离单条异常项，避免单文件异常拖累整批数千项改名。
- **优化 115 媒体智能整理「执行与历史」面板交互（`hub115/web/static/index.html`、`app.css`、`tidy.js`）**：
  - 作业详情卡片新增「收起日志 / 展开日志」「放大日志 / 还原大小」「收起详情」按钮，历史作业列表新增折叠按钮、数量计数及当前查看行高亮切换（再点「收起日志」即可隐藏详情），详情收起后历史列表自动扩展可视高度。
- **公开离线元数据库（MetaDB v2）上架 GitHub Releases（[`metadb-v2`](https://github.com/blu-jeans/hub115/releases/tag/metadb-v2)）**：
  - 发布已清理 0 字节脏指纹并通过全库防泄漏审计的 `ctmdb-2026-12-22.sqlite.gz`、`ctmdb_fp-2026-12-22.sqlite.gz`、`.sha256` 校验文件及 `manifest.json`，并在 `README.md` 补充直链与一键导入说明。

> **测试覆盖**：新增空文件 SHA-1 四层拦截、审计闸门及跨扩展名保护回归单测，全量测试套件通过，零 SQLite Schema 变更（保持 `v10`）。

---

## [v0.10.0] - 2026-12-22

### 核心亮点：离线元数据源 Schema v2.0（存储彻底解耦、可公开分发与防泄漏审计）、面板离线下载/分享转存（PR #35）、Emby 删片联动 115 回收站（PR #33）、本地 `.nfo`/图片回传 115（PR #31）与原地同 SHA-1 重写免刷 Emby

### 新增功能 (Added)

- **离线元数据源 Schema v2.0：公共只读数据集 + 独立本机叠加层（`hub115/tidy/`、`web/static/tidy.js`、`index.html`）**：
  - 彻底剥离任何网盘路径、私有来源标记与单机运行日志，拆分为三层结构：公共只读元数据包 `ctmdb.sqlite`、可选公共只读指纹包 `ctmdb_fp.sqlite`（合并视频与原盘 SHA-1，按中性 `n_confirm` 排序并动态推导画质/目录名）、以及永不对外分发的本机可写叠加层 `ctmdb_local.sqlite`（采用 `journal_mode=DELETE` 兼容 SMB 跨机只读）。
  - 所有查询优先命中本机叠加层（支持人工修正墓碑屏蔽公开包旧指纹），实时沉淀、人工修正、负缓存与撤销日志均只落本机层，升级公共包零合并、彻底移除旧版 `migrate_sink` 链路。
  - 新增公开库防泄漏审计闸门（`audit_public_db`）：在线 URL 导入与 `inbox/` 识别自动区分元数据包/指纹包并强制扫描禁用表/列、绝对路径、网盘标识、触发器/视图及 `content_sha256` 完整性，未通过即拒绝导入。
  - 支持目录挂载（如 `/mnt/ctmdb`）、内置 `TidyRunner` 空闲 60 秒自动幂等吸收 `outbox/*.jsonl` 跨机投递，同时对旧版 v1.x 单文件库保留一个版本周期的只读兼容与升级提示。
- **面板「添加链接」：115 离线下载与分享链接转存（PR #35，Closes #34，`api115/transport.py`、`hub115/web/links_api.py`、`links.js`）**：
  - 侧边栏新增「添加链接」页，支持磁力 / `ed2k` / `HTTP(S)` 批量添加 115 离线下载（配额与任务列表查看、仅移除记录且 `flag=0` 保留文件）及 115 分享链接内容预览勾选转存，全程走 Cookie 通道（`cookie_only` 可用）。
  - 写请求新建连接不自动重发（`reuse=False`），内置同链接同目录去重保护、目标目录实时核对、与整理写云盘互斥、风控即停及完整 XSS/CSRF 防护；纯手动按需触发，无后台轮询、零 SQLite Schema 变更。
- **Emby 删片联动 115 移入回收站（PR #33，Closes #32，`hub115/drive/embydelete.py`、`service.py`、`sync/executor.py`、`web/static/embydelete.js`）**：
  - 默认关闭，需全局与映射开关同时启用；新增独立令牌鉴权的 `POST /api/emby/webhook`，仅对神医助手 / MediaInfoKeeper 主动删片的 `deep.delete` 事件在逐项核对 `fid` / `pickcode` / `sha1` / 文件名 / 目录 / 本地 STRM 已消失后自动移入 115 回收站；原生 `library.deleted` 一律进人工「待确认」队列。
  - 含单次事件（100）与 24h 累计（300）熔断保护、疑似掉盘拦截、连续删同季多集防误判（`recreated` 标记）与独立台账 `emby_delete.json`，零 SQLite Schema 变更。
- **本地刮削 `.nfo` 与图片元数据单向补传回 115（PR #31，Closes #30，`hub115/sync/meta_upload.py`、`web/meta_upload_runner.py`、`cli.py`）**：
  - 默认关闭，全局与映射开关均启用后按间隔定时扫描本地 STRM 目录（或通过 `hub115 meta-upload` 手动/Cron 执行），文件写稳后优先秒传、未命中走现有 OSS 分片上传补缺回 115 已有目录。
  - 严格只补缺不覆盖云端、不建新目录、不删除云端文件，自动跳过从 115 下载回来的元数据与 `-mediainfo.json`/字幕/隐藏文件，遵循全局限速、风控与 24h 上传配额熔断。

### 修复与优化 (Fixed)

- **修复同 SHA-1 同大小 STRM 原地重写触发 Emby 重复刷新的问题（`hub115/sync/planner.py`、`hub115/sync/executor.py`）**：
  - 当秒传/上传后 115 临时 `pickcode` 在后续 Life 增量中被更新为正式 `pickcode`（同一 `fid`、相同 `sha1` 与文件大小且开启 `preserve_mtime_on_rewrite`）时，原地重写 `.strm` URL 不再向 Emby 推送冗余局部目录刷新，避免同季多个画质子目录反复触发 Emby 复扫。

> **测试覆盖**：新增 144 项离线单测（MetaDB v2 全链路与同 SHA-1 守卫 6 项 + 元数据补传 37 项 + Emby 删片联动 64 项 + 添加链接 31 项等），Linux 全量测试套件全部通过，零 SQLite Schema 变更（保持 `v10`）。

---

## [v0.9.1] - 2026-12-22

### 核心亮点：通用外发 Webhook 告警（PR #28）、备份路径穿越安全修复、镜像清理与 Life 探测精确化（PR #27 / #29）

### 新增功能 (Added)

- **组件状态通用外发 Webhook 通知（PR #28，Closes #13，`hub115/web/webhook.py`、`core/config.py`、`web/server.py`、`app.js`、`index.html`）**：
  - 默认关闭；开启后复用 `/health` 组件状态枚举每 20 秒检测一次，连续两次状态变化才发送 `alert` / `recovery` JSON 通知（去抖且持久化于 `webhook_state.json`，重启不重复发，零 SQLite Schema 变更）。
  - 支持自定义请求头认证（如 `Authorization`），URL 与密钥均按敏感凭据脱敏保存、绝不落日志，失败退避重试（5s / 30s）不阻断同步与播放；系统设置「STRM 同步」新增配置卡片与「发送测试」按钮。

### 安全与稳定性修复 (Fixed & Security)

- **修复备份到本机及挂载目录的路径穿越安全漏洞（`hub115/backup/transfer_engine.py`、`hub115/storages/base.py`）**：
  - 当源端（如 Google Drive / 115）存在名为 `..` / `.`、含路径分隔符、控制字符或盘符前缀的目录或文件时，备份写入本机/挂载目录前严格逐段校验并在本机写入/建目录/镜像清理前执行 `os.path.realpath` 根目录硬边界与符号链接防逃逸检查，杜绝越权读写目标目录之外的宿主机文件。
- **收紧 Life 未知父目录删除判定，仅认 115 业务错误码 `20018`（PR #29，`api115/client.py`、`errors.py`、`hub115/sync/life.py`）**：
  - `BatchError` 新增 `errno` 字段（仅在 115 HTTP 2xx 业务响应上填充）；`_probe_unknown_parents` 仅当 `errno == "20018"` 时记 `outside` 放行，HTTP 404/429/502/代理错误及风控正文中的 `not found`/`不存在` 一律保留重试，避免瞬时错误导致变动丢失或误删 STRM。
- **镜像同步再加固：外层重名目录与 GD 超深源目录保护（PR #27，Refs #15/#16，`hub115/backup/transfer_engine.py`、`rapid/engine.py`）**：
  - `keep_root` 模式下目标根存在多个同名或仅大小写不同的外层目录时自动标记扫描不完整，暂缓清理与移动/改名复用；Google Drive 源超过深度上限（40 层 / 64 层）同样标记不完整防误删。

> **测试覆盖**：新增 34 项离线安全与功能单测（路径穿越防护 4 项 + 镜像身份/深度 14 项 + Webhook 13 项 + Life 探测错误分类 3 项），零 SQLite Schema 变更（保持 `v10`）。

---

## [v0.9.0] - 2026-12-22

### 核心亮点：115 `.nfo`/图片元数据单向补缺同步（PR #23）、`/health` 组件状态枚举（PR #25）、Life 已删父目录探测死锁根治、墓碑行与镜像防误删加固（PR #24 / #26）

### 新增功能 (Added)

- **115 `.nfo` 与图片元数据单向补缺同步（PR #23，Closes #12，`hub115/sync/`、`core/`、`web/`、`cli.py`）**：
  - 默认关闭、按映射独立开关控制；新增独立 `metadata` 配置节（`enabled` / `exts` / `max_size_mb` / `max_downloads_per_run`），不占用字幕额度与配额。
  - 单向 115 → 本地、**只补缺不覆盖、不删除、不计入删除熔断**，支持剧集根目录 `tvshow.nfo` / 海报等无视频目录；全量同步与 Life 实时增量均支持，失败项跨映射排入队尾（`<db>.metadata_retry.json`），零 SQLite Schema 变更。
  - 系统设置「STRM 同步」卡片与映射编辑弹窗均同步新增元数据开关与高级参数（首次开启或修改扩展名后勾选「强制拉取云端」建立清单即可）。
- **`/health` 新增脱敏组件状态枚举（PR #25，Refs #13，`hub115/web/health.py`、`server.py`、`tasks.py`、`api115/ratelimit.py`）**：
  - 保留原有 `status` / `version` / `task_running` 字段及恒定 HTTP 200（兼容 Docker `HEALTHCHECK`），新增 `components` 枚举：`life`（`ok/partial/stopped/error/disabled/unknown`）、`master_cookie`（`ok/invalid/missing/unknown`）、`last_task`（`ok/partial/tripped/failed/stopped/none/unknown`）与跨进程可见的 `risk_pause`（`none/active/unknown`）；纯本地只读不发 115 请求、不写库、不等锁，绝不暴露账号、路径或错误明细。

### 安全与稳定性修复 (Fixed & Security)

- **根治 Life 未知父目录探测遇已删目录（`code=20018`）永久卡死后续事件的队头死锁，并精简 115 实时增量面板（`hub115/sync/life.py`、`web/static/app.js`、`app.css`、`index.html`）**：
  - `_probe_unknown_parents` 识别 115 `20018/50038/990002/不存在/已删除` 后立即写入 `outside` 负缓存，不再无限落入 `deferred_pids` 触发全局序号屏障卡死后续事件；状态接口补充 `pending_new` 待应用积压计数。
  - 115 实时增量卡片移除无意义的 19 位原始游标数字，改为直观展示监控目录数、上次检查、最新云端变动与 24h 同步数；告警条按问题类型分行并各自配对操作按钮与悬浮说明。
- **修复跨映射移动残留 `__relocated__` 墓碑行引起的误冻结与写库冲突（PR #26，Refs #21，`hub115/sync/executor.py`）**：
  - 执行器在同事务内按实际磁盘结果精确结算墓碑行（路径已写入新内容、文件确已不存在或新行以相同指纹接管时清除；不可读或失败时保留），消除目标先提交导致的假性删除熔断及同轮同名补入 `UNIQUE constraint failed`。
- **备份镜像清理三处边界再加固（PR #24，Refs #16，`hub115/backup/`、`rapid/engine.py`）**：
  - Google Drive 目标端处理同目录同名文件、名称含 `/` 的目录及超过 25 层未列举子树时一律保留目录防误删；GD → 115 空目录清理改为按子目录 ID 核对（避免同名空子目录掩护有文件子目录）；115 源端回退扫描超过 40 层时标记扫描不完整暂缓清理。

> **测试覆盖**：新增 85 项离线单元测试（元数据同步 33 项 + 镜像防护 13 项 + `/health` 21 项 + 墓碑行 17 项 + Life 已删目录探测 1 项），零 SQLite Schema 变更（保持 `v10`）。

---

## [v0.8.1] - 2026-12-22

### 核心亮点：修复任务中心展开明细时状态徽章、耗时、分段进度条与右上角胶囊未同步刷新

### 修复 (Fixed)

- **修复任务中心展开任务明细后的就地轮询刷新遗漏（`hub115/web/static/tasks.js`、`rapid.js`、`index.html`）**：
  - `updateOpenJobHeaderInPlace` 补齐全部任务卡的状态徽章、实时运行/最终耗时、镜像清理摘要栏、错误条与操作按钮同步；当任务从 `scanning`（`n_total=0` 占位条）切换至 `running`/`done` 时自动重建分段进度条，彻底解决后端已完成但界面仍停留在「扫描目录…」的视觉卡死问题。
  - 在任务中心页轮询时由 `tasks.js` 同步刷新右上角「秒传」状态胶囊（`#rapidPill`），修复任务结束后胶囊仍停留在运行态的问题；右侧抽屉展开明细且任务状态切换时亦同步刷新卡片头部与进度条。

---

## [v0.8.0] - 2026-12-22

### 核心亮点：115 回收站管理与独立本地 6 位安全密码、系统设置页 Tab 化与按卡片保存、Life 单映射冻结解冻（PR #22）及 8 项稳定性修复

### 新增功能 (Added)

- **115 回收站全栈管理（主账号与全部已添加 115 账号同构复用）**：
  - **独立入口与官方一致列结构**（`hub115/web/static/recycle.js`、`drive.js`、`index.html`、`app.css`）：在 115 左侧「全部文件」下方新增「回收站」入口（支持 `#drive/rb` 与 `#drive/rb/p/{id}`，Google Drive 及本机/SMB/SFTP 挂载自动隐藏）；表格展示勾选框、文件名、原位置（可点击直达原目录）、大小、类型、删除时间（`YYYY-MM-DD HH:MM`）与行尾快捷操作，支持 50/100/200 服务端分页与当前页过滤（过滤时自动收敛已选项防误删隐藏条目）。
  - **四层防误清空保护与批量分片**（`api115/recycle.py`、`transport.py`、`client.py`、`hub115/drive/recycle.py`、`web/recycle_api.py`）：定点彻底删除与清空回收站采用物理隔离接口，四层严格 ASCII 纯数字 `tid` 校验杜绝空参数触发清空；200 项/批串行分片并内置 `990019` 异步退避与 `PartialBatchError` 明细；还原操作免密并在完成后自动触发 `notify_cloud_changed` 刷新父目录缓存；纯 Cookie 账号自动降级只读浏览。
  - **hub115 独立本地 6 位安全密码与离线 CLI 维护**（`hub115/vault/pin.py`、`hub115/cli.py`）：针对 115 OpenAPI 删除/清空不校验官方密码的特性，新增独立本地 6 位防误删安全密码（`HMAC-SHA256(vault.pepper)` + `PBKDF2-HMAC-SHA256(200,000)`，独立存储 `data/recycle_pin.json`，零数据库 Schema 变更），具备一次性 `PinGrant` 能力凭据、先占后验全局持久化防爆破（5 次锁定 5→10→20→40→60 分钟）、文件损坏 fail-closed 保护，以及离线维护命令 `python -m hub115 recycle-pin {status|unlock|reset [--yes]}`。
- **系统设置页按主题拆分为 5 个 Tab 并改为按卡片独立保存（#20，`index.html`、`app.js`、`tidy.js`、`merge.js`、`core/config.py`）**：
  - 拆分为「播放与反代」「STRM 同步」「媒体整理」「合并入库」「账号安全」五个顶部 Tab（支持 `#settings/<tab>` 直达）；保存按钮仅收集并刷新当前卡片字段，避免误提或冲掉其他卡片未保存草稿；同步将 `proxy.negative_cache_ttl` 移回播放策略卡、为端口项补充重启生效提示，并使 `emby.api_key` 留空时真实回退复用 `proxy.emby_api_key`。

### 安全与稳定性修复 (Fixed & Security)

- **Life 增量删除熔断改为单映射独立冻结与安全解冻（PR #22，`hub115/sync/`、`core/db.py`、`core/locks.py`、`drive/linkage.py`、`cli.py`、`app.js`）**：
  - 单个映射触发删除熔断时仅冻结该映射（`life_flag='held'` 并持久化冻结原因），其余映射继续正常增量同步；全量 `--apply` 同步全程持有 Life 锁（锁序 `L -> A -> W`）并支持面板一键「重新对账解冻」；同步修复补拉耗尽重试未置 `needs_full`、批内移出再移回缺名事件丢失及 `fs_ops` 按完成时间清理等一致性问题。
- **修复默认 `fsync=false` 下新写 STRM 大小记为 0 导致后续无法清理（#17，`hub115/core/fsutil.py`）**：`atomic_write_bytes` 在设置时间戳与 `os.fstat(fd)` 前无条件执行 `fp.flush()`，确保库内记录的 `local_size` 与 `local_mtime_ns` 与磁盘完全一致。
- **修复跨映射移动视频时用户改过的 STRM 因同步顺序不同被误删（#21，`hub115/core/db.py`、`sync/planner.py`）**：`apply_file_changes` 在跨映射接管 `fid` 前为原映射保留清零 `pickcode/sha1` 的 `__relocated__` 墓碑行（零 Schema 变更），原映射后续同步时完整走 `_verify_managed_for_delete` 校验，两种同步顺序行为完全一致。
- **修复全量拉树窗口内复制目录导致视频漏拉（#18，`hub115/sync/lifeapply.py`）**：同映射已存在目录收到 `SUBTREE_TYPES`（14 接收 / 18 复制目录）事件时强制登记子树补拉。
- **修复镜像同步 `keep_root` 越界清理与三处目标信息不全误删（#15 & #16，`hub115/backup/transfer_engine.py`、`rapid/engine.py`）**：`UniversalTransferEngine` 补齐 `keep_root` 清理与复用边界隔离；115 同目录同名文件纳入真实总数计算熔断且禁止整删冲突目录；`RapidEngine._cleanup_empty_dirs` 改为由深到浅校验整棵子树为空后再删；本机目标 `stat()` 失败文件按受保护项保留。
- **修复合并入库部分回滚误删未回滚文件的本地 STRM（#11，`api115/undo.py`、`hub115/tidy/worker.py`）**：`undo_115_ops_log` 返回实际移回成功的 `restored_fids`，`_do_undo_cloud` 仅对实际恢复成功的条目登记删除联动。
- **修复备份目标为 Google Drive 时的写接口与错误解析异常（#10，`hub115/clouds/gdrive/api.py`、`upload.py`）**：`_api_json` 补齐 `headers` / `body` 支持与 201/204 处理，`upload.py` 统一改用 `_parse_google_api_error`。

> **测试覆盖**：新增 73 项离线单元测试（回收站与安全密码 28 项 + 8 项 Issue 回归测试 + PR #22 单映射冻结 37 项），全仓累计 **149 项**单元测试在 Linux 下全部通过；无 SQLite Schema 变更（保持 `v10`）。

---

## [v0.7.3] - 2026-12-22

### 核心亮点：备份镜像清理过滤范围与扫描完整性防误删加固（PR #19）+ CI 自动化测试发版门禁（PR #14）

### 安全与稳定性修复 (Fixed & Security)

- **备份镜像清理严格遵守过滤范围与防误删加固（PR #19，`hub115/backup/`、`rapid/engine.py`、`storages/`、`web/static/`）**：
  - 通用引擎与 GD → 115 引擎的镜像清理及搬移复用均全面遵守规则过滤器：被排除的目标文件绝不删除、不移动，且包含这类文件的祖先目录一律保留。
  - 50% 删除熔断比例的分母改为「过滤范围内的受管文件数」，防止范围外文件稀释比例绕过熔断保护。
  - 挂载目标（本机 / SMB / SFTP）空目录清理改用非递归 `rmdir()`，杜绝连带误删未列举文件。
  - 源端或目标端出现无权读取目录、条目读取失败、目录层级超限、115 分页缺项或跨页重复 ID 时，持久化 `_scan_incomplete` 标记跨续跑暂缓清理，并在规则卡片与任务中心展示琥珀色「扫描不全」提示；镜像 `sync` 模式目标端强制实时平铺核对防脏缓存误删（源端与增量 `copy` 模式仍保持 0-API 快照复用）。
  - GD → 115 删除顶层多余目录前，结合详情接口递归总数二次核对实得列表（扣除已移动复用文件）。
- **新建备份规则默认改为增量复制 `copy`（PR #19，`backup/rules.py`、`core/db.py`、`backup.js`、`index.html`）**：
  - 前后端新建表单默认选用安全的增量模式；已有规则保持原有模式不变（更新不传 `sync_mode` 时沿用原配置），无数据库 Schema 升级。

### 工程与发布流水线 (CI)

- **新增 GitHub Actions 自动化测试发版门禁（PR #14，`.github/workflows/test.yml`、`docker-publish.yml`、`release.yml`）**：
  - 在 `python:3.12-slim` 隔离容器中自动运行 `tests/` 全部单元测试（只读权限、无需密钥）；Docker 多架构镜像构建与 GitHub Release 发布均通过 `needs: test` 门禁保护，测试未通过自动拦截发版。

---

## [v0.7.2] - 2026-12-21

### 核心亮点：修复跨 115 快照祖先链字段名失配（恢复父级永久缓存继承）+ 详情「位置」完整绝对路径展示

### 修复 (Fixed)

- **修复快照回写 `root_path` 字段名不一致 (`hub115/backup/transfer_engine.py`、`hub115/drive/subtree.py`)**：
  - `_save_115_disk_snapshot` 写入 `root_path` 时改为与 `P115SubtreeSnapshot` 一致的 `"cid"` 键（此前写入 `"id"` 导致加载快照时祖先链被丢空，「位置」退化成 `根目录` 且无法继承父级永久缓存策略）；
  - `P115SubtreeSnapshot.__init__` 增加 `"cid" or "id"` 兼容读取，无缝兼容既有快照。
- **详情栏「位置」改为完整绝对路径 (`hub115/web/static/drive.js`、`index.html`)**：
  - 详情栏「位置」统一展示含自身的完整绝对路径（如 `/#Best_Media/01.Emby_Movies_Done`），点击仍跳转父目录、点击复制直接复制完整路径；更新前端缓存版本号 `drive.js?v=20261221p115r6`。

---

## [v0.7.1] - 2026-12-21

### 核心亮点：合并社区 9 项安全与稳定性 PR（Emby 字幕 RCE 防护、反代鉴权加固、Life/删除护栏升级、`posix` 命名模式）+ 修复「更多 / 标签页」菜单常驻 bug

### 新增功能 (Added)

- **可选 Linux `posix` 文件命名模式（PR #4）**：`safety.naming_mode` 支持 `"portable"`（默认，100% 兼容既有行为）与 `"posix"`（保留 Linux 合法字符 `:?*"<>|`、首尾空格、尾点及 Windows 保留名，仍严格过滤控制字符与路径分隔符，并在 `tree_cache v2` 头部校验隔离）。
- **Emby 反向代理安全防护层（PR #7）**：新增纯标准库 `hub115/proxy/security.py`，拦截字幕 `Stream.{Format}` 参数注入/RCE（`GHSA-vfxf-qh5w-fjfw`）、反代头 IP 伪造（`CVE-2023-33193`）、登录用户名与 Header 存储型 XSS（`GHSA-7mh4-f5q4-9j8m` / `CVE-2025-64325`）、`/Users/Public` 空 `DeviceId` fail-open（`GHSA-vjwp-fc43-pwj2`）、`/Connect/Exchange` 空 `ConnectUserId` 提权（`CVE-2026-144410`）与 `SortBy` SQL 盲注（`GHSA-qr2q-5c67-6r93`）。

### 安全与稳定性修复 (Fixed & Security)

- **修复「更多」与「标签页右键」菜单漏挂 `drv-menu` 类导致常驻左下角无法消失（`hub115/web/static/index.html`）**：为 `#drvMoreMenu` 与 `#drvTabCtxMenu` 补回 `drv-menu` 基础类，恢复深色浮层定位、隐藏与 `.show` 切换。
- **Emby 流媒体鉴权前置与 `/_internal/*` 加固（PR #6）**：Token 实查校验按 `(token_hash, user_id)` 隔离缓存；流媒体 `401` 鉴权前置至 `resolve_stream_target` 与 `HEAD` 探针前，阻断伪造 Token 劫持 Vault DEK；`/_internal/*` 移除无令牌回环放行，强制 `X-Hub115-Internal` 常量时间校验并拒绝转发头请求。
- **`cookie_only` 风控停顿重试、多版本 `MediaSource` 隔离与 WebSocket 加固（PR #9）**：`cookie_only` 命中风控触发停顿重试且 HTTP 401 优先按鉴权处理；多版本条目禁止写入/命中 `(item_id, "")` 兜底键防串流；WebSocket 隧道开启 `SO_KEEPALIVE` / 600s 空闲超时 / 30s 写超时与 `SSLSocket.pending()` 消费。
- **Life 增量同步与 `tree_cache v2` 一致性全面加固（PR #1 & PR #8）**：已锚定游标按事件 ID 比较防时钟偏差漏事件；洪峰截断不推进游标并返回退出码 `5`；`tree_cache v2` 绑定并校验账号 `uid`；`delete_held` / `cache_stale` 保护旧缓存与游标；`life_pending_pull` 幂等补齐 `mapping_name` / `ancestors_json` 可空列；`deferred_probe_pids` 全局事件序号屏障；防止 `--no-subs` 污染完整缓存。
- **删除护栏统一计数与主槽位粘性（PR #2 & PR #3）**：将伴随 `-mediainfo.json`、空目录剪枝与受管字幕替换统一纳入 `max_delete_count` 校验，`max_delete_count=0` 时在执行器入口硬拒绝一切本地删除；冲突组保留 DB 已绑定主 `.strm` 槽位粘性；`adopt_existing_strm=false` 严格校验 `(pickcode, sha1)` 防误认领。
- **Web 面板与 Docker PID 1 运维修复（PR #5）**：修复 `_is_life_busy` 调用错误、控制台直链 UA 统计字段、`do_PATCH`/`do_PUT` 误删分支、`POST /api/local/list` 参数读取、`proxy.emby_api_key` 脱敏及 `docker/entrypoint.py` 子进程退出码回收。

> **升级留意**：无数据库破坏性升级（`SCHEMA_VERSION` 保持 `v10`，`life_pending_pull` 自动幂等补齐可空列）。`/_internal/*` 现强制要求 `X-Hub115-Internal` 令牌；`hub115-proxy` 仅采信回环/RFC1918/ULA 来源的 `X-Forwarded-For`。

---

## [v0.7.0] - 2026-12-21

### 核心亮点：多 115 账号独立挂载、本地/SMB/SFTP 存储接入、跨 115 4.0 秒传镜像同步与三层极速复用引擎

这是一次面向**多存储统一管理与大规模跨账号镜像同步**的大版本升级：新增多 115 账号独立挂载（与主账号 100% 隔离、界面/缓存/能力完全对齐），接入本机目录 / SMB / SFTP 存储挂载（含 Docker 默认集成驱动），并将 115 ↔ 115 镜像同步全面升级为“永久树快照 0-API 复用 + 占位空目录清理 + 整目录改名/跨桶搬移 + 4.0 秒传并发兜底”。

### 新增功能 (Added)

- **多 115 账号独立挂载与全功能对齐 (`hub115/clouds/p115/`、`core/db.py`、`drive/service.py`、`web/server.py`、`clouds.js`、`drive.js`)**
  - 新增 `p115_accounts` 表（SQLite Schema `v9 → v10` 自动迁移），凭据经 Vault 独立加密（`AAD="p115:<id>:cred"`）并按账号物理隔离在 `<data_dir>/p115_accounts/<id>/`（0700/0600 权限，自动受本机浏览安全屏障屏蔽），绝不影响主账号冷库或 Emby STRM 同步。
  - 支持扫码登录或直接粘贴 Cookie 添加多个 115 账号（自动校验 UID 唯一性、自动签发/续期 OpenAPI、支持单独启停/编辑名称与限速/删除即销毁凭据）。
  - 为每个已添加的 115 账号挂载完全独立的 `DriveService`：与主账号共享同等浏览体验、VIP/UID/空间展示、独立 `data/dir_cache/` TTL/永久缓存与磁盘快照、云端搜索、平面显示（`0ms`）、文件夹内联展开、新建/改名/移动/复制/移入新建目录/删除、下载、MediaInfo 探测与跨账号快捷入口（同步隔离剪贴板与 `EmbyLocalIndex`/`fs_ops`）。

- **本机文件夹 / SMB / SFTP 存储挂载 (`hub115/storages/`、`backup/endpoints.py`、`Dockerfile`、`requirements.txt`、`clouds.js`)**
  - 统一抽象 `StorageDriver` 驱动层，支持分组卡片式添加并管理 **本机目录**、**SMB**、**SFTP**（独立凭据加密存储与连接测试），左侧边栏明确区分「云存储」与「本地存储」。
  - `Dockerfile` 新增可选构建参数 `WITH_REMOTE_FS=1`（默认开启，安装 `paramiko` 与 `smbprotocol`；传 `--build-arg WITH_REMOTE_FS=0` 可构建零第三方依赖精简版）。
  - 全面打通挂载存储的文件浏览、CRUD、流式上传/下载及作为备份/镜像同步的源或目标端；同步收紧备份任务历史记录与每次运行时间展示。

- **跨 115 4.0 秒传镜像同步与三层极速复用引擎 (`hub115/backup/transfer_engine.py`、`rapid/engine.py`、`rapid/runner.py`、`cli.py`)**
  - **严格路由隔离**：`cli.py` 与 `rapid/engine.py` 双重校验，仅 `gdrive → 115 主账号` 走旧 `RapidEngine`，其余全部组合（含跨 115 账号与本地/SMB/SFTP）统一走 `UniversalTransferEngine`。
  - **三层高效复用（`sync` 镜像模式）**：
    - `Pass 0`：规划前批量删除挡路的纯空占位目标目录（0 文件 0 子目录，`batch_delete 200/批`）；
    - `Pass 1a`：同父桶纯叶子目录整目录批量改名（`batch_rename 1,000/批, allow_ext_change=True`）；
    - `Pass 1b`：跨父桶整目录按目标父桶分组批量移动（实测最稳 `Cookie fs_move chunk=50` + 目标计数实时轮询 + `990009` 退避重试 + 冲突二分隔离），移入后如需改名紧接批量改名，且逐批实时提交 SQLite 进度与文案；
    - `Pass 2`：同目录纯文件批量改名（含 Pass 1 带出的目录内文件名差异，`batch_rename 1,000/批`）；
    - `Pass 3`：对 `115 → 115` 自动跳过 `< 20` 文件的低效单/小目录跨目录散搬移，直接交由阶段 3 并发 4.0 秒传（`0` 配额 / `0` 实体流量）+ 阶段 4 顶层空子树折叠 `batch_delete(200/批)` 一键收尾。
  - **全量树快照 0-API 复用与回写**：`_scan_115_source_fast` 与 `_preload_dest_snapshot` 优先从 `data/dir_cache/*.json.gz` 加载干净未过期/永久树快照，未命中时完成平铺扫树与完整性校验后自动原子回写 `.json.gz` + `.idx.json`（携带 `root_path` 祖先链以自动继承父级永久策略）。
  - **同步后实时刷缓存**：`RapidRunner` 对所有 115 账号（主账号与全部已添加账号）均触发 `on_target_changed(dst_cid, account_id)` 自动预装载并刷新磁盘永久快照。

### 重要修复与安全加固 (Fixed & Security)

- **同步安全护栏补强 (`hub115/backup/transfer_engine.py`)**：
  - `replace` 覆盖模式严格校对 SHA-1（无 SHA-1 本地/挂载源追加 `mtime` 校验）；
  - 扫描完整性校验（`pending_dirs` / `reported_cnt` / `orphan_files`）+ `_scan_incomplete` 守卫 + 待删文件超 50% 自动熔断；
  - 同名覆盖采用临时名上传 + 先改名后删旧原子替换，失败标 `uncertain` 严防丢旧文件；
  - 115 目标平铺快照失败自动回退真实 BFS 逐目录列举；统一 `QuotaLedger` UID；修复 `_flush_fs_ops` 调用参数与事务边界。
- **多 115 账号审查修复与细节打磨 (`clouds/p115/`、`web/server.py`、`drive.js`、`backup.js`、`clouds.js`、`index.html`、`app.css`)**：
  - 修复 `parse_cookie_meta` 元组返回值解析、Vault 加解密嵌套事务报错、VIP 等级字段读取与 `same-115` 目录嵌套校验；
  - 修复跨账号剪贴板隔离、`masterSnap` 状态切换保存/恢复、`loadedKinds` 标签修剪、扫码轮询竞态与默认启用 MediaInfo 精简设置面板。
- **Emby 刷新折叠去重优化 (`hub115/sync/executor.py`)**：剔除已被本批非空现存祖先桶覆盖的非删除冗余子项，防止重复刷屏 Emby。
- **MediaInfo 探测与来源兼容 (`hub115/media/probe.py`、`sources.py`)**：适配多 115 账号与挂载存储的探测链路。

> **升级提醒**：本版本含 SQLite Schema `v9 → v10` 自动迁移（新增 `p115_accounts` 表），升级前请先停服并备份 `hub115.db`。

---

## [v0.6.1] - 2026-12-18

### 核心亮点：合并入库 M5 源空目录清理提速百倍（6 分钟 → 3 秒）与实时进度推送

### 性能优化 (Changed)

- **合并入库 M5 空源目录平铺极速实查 (`hub115/tidy/merge_executor.py`)**
  - 原 5B 源空目录清理会对全部候选目录逐个发起 `list_dir_children` 查询（如 1094 个源目录需发 ~1100 次 API、耗时约 6 分钟），且进度条只在整层查完后才刷新，导致界面长时间停留在 `(0/N)`。
  - 现升级为 **2 次平铺实查（`list_files_flat` + `list_dirs_flat`）+ 顶层全空目录折叠 200/批删除**：一次性核验所有剩余文件与云端并发新建目录，遇接口 count 不一致或异常自动安全降级逐层核验（严防误删非空/新建目录），千级空目录清理降至约 8 次 API、3 秒内完成。
  - 补齐 5A 旧库空目录、5B 分批删除与降级逐层核验的实时进度推送。

---

## [v0.6.0] - 2026-12-18

### 核心亮点：类 Directory Opus 文件夹内联展开与平面显示、单作品右键错刮修正引擎、永久缓存防重扫架构彻底重构

这是一次聚焦**高频云盘浏览效率、零重复建树稳定性与媒体识别精度**的大版本升级：彻底根治了永久缓存在写操作/重启后反复整树重扫的顽疾，新增了贴近桌面文件管理器的内联展开与平面显示视图，并补齐了单作品错刮一键修正闭环。

### 新增功能 (Added)

- **类 Directory Opus 文件夹内联树形展开与一键「平面显示」 (`hub115/drive/subtree.py`、`service.py`、`web/server.py`、`drive.js`、`app.css`)**
  - **单文件夹原地展开（115 & GD 双云支持）**：每个文件夹左侧新增 `▸ / ▾` 展开箭头（支持键盘 `→ / ←` 与右键菜单），点击在当前行下方原地多级缩进展开子内容（带垂直层级参考线）；展开出来的子孙文件/文件夹全面支持单选/多选/父子去重、下载、重命名、移动、复制、剪切粘贴、移入新建文件夹、删除、详情、MediaInfo 探测/对比、媒体整理、合并入库、设为快捷入口与新标签页打开。
  - **一键「平面显示」（`Alt+F`）**：工具栏与空白处右键新增「平面显示」与「全部收起」按钮；115 侧新增 `GET /api/drive/flat` 与 `P115SubtreeSnapshot.list_folder_all` 一次排序零分页开销，支持透传当前页一级子目录 `roots`，0 API 毫秒级平铺展开当前目录子孙内容（自动区分风控冷却、Emby 映射容器、超限等状态）；GD 侧支持客户端广度优先并发展开。
  - **千行展开零卡顿优化**：抽取原地 DOM 状态同步 `syncRowSelectionUI()`，单击、方向键移动与 Ctrl/Shift 多选不再整表重建 HTML。

- **单作品右键「修正识别 / 重新整理…」引擎 (`hub115/tidy/reidentify.py`、`web/server.py`、`reidentify.js`、`drive.js`)**
  - 右键 115 任意未锁定的错刮文件夹或单个视频文件（含平面展开子项及右侧详情栏）即可打开修正弹窗。
  - **智能解析与多格式秒搜**：自动绕开外层错刮目录名上的旧 `{tmdb-xxx}`，从内部视频文件名提取建议片名与年份自动检索；支持直接粘贴 **IMDb 链接/ID**（如 `tt13234058`）、**TMDB 链接/ID** 或中英文关键词，展示带海报/评分/票数/简介的候选卡片。
  - **一键纠偏、拆包与归位**：支持在电影/演唱会/剧集 10 分类间自由切换；自动识别整理批次根目录并默认归位至对应 `电影/`、`演唱会/` 或 `剧集/<分类>/`（亦支持原地修正）；电影/演唱会模式自动拆平错套的 `S01/1080p/` 子目录、剥离误加的 `S01E00 - ` 前缀、实盘复核并清理彻底为空的原目录；同步沉淀正确作品与视频 SHA-1 回离线库并自动覆写旧错指纹。

### 架构重构与性能升级 (Changed)

- **永久缓存全链路彻底根治重构 (`drive/policy.py`、`subtree.py`、`service.py`、`clouds/gdrive/`、`tidy/`、`drive.js`)**
  - **彻底告别隐式删盘与整树重扫**：移除 `_invalidate_cids_deep`，新增统一 `notify_cloud_changed` 入口；整理、合并、单作品修正、新建/改名/移动/删除/复制、详情刷新、同账号验证及前端 `HubDrive.invalidate` 均**绝不再隐式删除永久缓存磁盘快照或淘汰整棵父树**。
  - **先 0-API 回放修补，再单线程定点局部对账**：整理/合并作业结束携带 `ops` 日志 0-API 批量回放修补内存与磁盘树（保留 `unresolved` 多层新建目录与需复核脏标）；无法原地修补的仅标脏受影响的最小目录，由单线程限速对账器延迟局部拉取/定点嫁接（防 115 列表延迟；超阈值降级后台重建且期间继续用旧树服务，建完原子替换）；修补落盘 3 秒防抖合并并在服务关闭时优雅刷盘。
  - **冷启动持久化轻量索引 (`{sha}.idx.json`)**：磁盘快照落盘同步写出轻量索引（重启时自动一次性为旧快照后台补建索引），`find_disk_root` 0 解压定位目录所属父树，解决重启后直接进入子/孙目录因内存路径注册表为空而无法命中永久快照的问题；`load_dir_stats_index` 只读轻量索引消除启动卡顿；读盘异常自动改名隔离为 `.bad` 绝不直接删盘。
  - **按树隔离版本与脏树安全防线**：取消全局 `_gen` 互相杀建树，改为单树独立 `rev` + `dirty_cids` + 建树期写日志回放；孤儿节点放弃入库退避 120s 且感知整理写入状态；整理/合并预览复用缓存树（`tidy/tree_cache.py`）在内存与磁盘双路径校验 `dirty_cids` 相交即回退实时扫描；GD 侧同步完成按树版本隔离、`find_disk_root` 冷启动命中与不删旧树重建改造；前端修复 `pageMemKey()` 漏传参 bug，延长永久目录预热轮询至 240s，并接入 `cache_rev` 与「增量同步中 / 后台刷新中」无闪烁状态展示。

- **界面布局与视觉质感全面打磨 (`index.html`、`app.css`、`merge.js`、`drive.js`)**
  - **右侧详情栏重构为宽屏三栏并排停靠**：`#drvInspector` 移入 `.drive-shell` 第三栏随页面 `sticky` 吸附，彻底不再遮挡上方「平面显示」「搜索」「刷新」工具栏与表格右侧列（窄屏自动回落避让顶栏抽屉）。
  - **合并预览弹窗暗色美化**：补齐缺失的 `.td-cat-chip`、`.td-kpi-v/.td-kpi-l`、`.td-prev-head`、`.td-exec-card` 样式，消除原生白底黑字方框与刺眼纯白大字，支持 KPI 卡片与筛选胶囊双向联动。
  - **全站深色自适应滚动条与原生控件**：全局添加 `color-scheme: dark / light` 与 `6px` 透明轨道极简半透明细滚动条，彻底消除深色主题下的 Windows 刺眼白条滚动条与白底下拉框。

### 重要修复 (Fixed)

- **媒体识别三大高危误判根治 (`hub115/tidy/engine/parser.py`、`resolver.py`、`organizer.py`)**
  - **修复单集电影被 `[自动纠偏为剧集]` 跨多年劫持错归剧集**：为 `movie -> tv` 兜底新增三道硬守卫（电影分支已命中有效候选严禁转剧集；无 `SP`/`OVA` 信号时严禁跨多年配老剧；裸单视频无剧集信号不静默转正 `fixed`）；同步优化 L1 离线与 L3 在线的同年同名电影热度压倒性消歧（`>= 150` 票且 `>= 8` 倍于次选直接精确命中主流大片，避免撞冷门小片进歧义）。
  - **精准收紧演唱会分类规则**：纯 `Music` 无叙事无纪录片直通演唱会（完整覆盖演唱会、歌剧与芭蕾）；移除弱词中过宽的 `音乐|音樂`、`mtv`、孤立 `live` 等泛词，仅依核心主标题与文件名判定并增加音乐人物传记纪录片负向守卫，彻底解决音乐人物纪录片（如《禁止吸烟》《阿姆斯特朗》）误归演唱会的问题。
  - **增强 DVD/标清发行标签截断**：`STOP_RE` 与 `EDITION_TAIL_RE` 补充 `DVDRip / DVD5 / DVD9 / NTSC / PAL / SECAM / SDTV / 480p / 576p` 等截断词，大幅提升老片识别率。
- **修复新建文件夹 `TypeError` 报错不刷新 (`hub115/drive/service.py`)**：修正 `DriveService.mkdir` 调用 `registry.remember_items` 时将 `fallback_pid` 误写为 `default_parent_id` 的笔误。
- **修复整理/合并弹窗步骤 2 预览守卫与历史任务错位 (`tidy.js`、`merge.js`)**：预览未完成前禁止提前进入步骤 2；点击历史任务「日志」自动同步绑定该作业关联的预览计划（点击步骤 2 精准加载对应历史预览并在顶部标注 `预览 #ID`），同时修复合并历史预览点「日志」误跳转的问题。
- **修复移动/删除后已勾选状态与右侧多选属性残留 (`drive.js`)**：操作完成后立即清理已移走/删除项的选区与焦点，`fetchPage` 与点击属性按钮前自动剔除幽灵选区。

---

## [v0.5.1] - 2026-12-18

### 核心亮点：根治隔夜首次打开云盘报 `OpenAPI 重试耗尽: None` 需手动重试的问题

### 重要修复 (Fixed)

- **OpenAPI / Cookie 续期不消耗重试次数 + 临期主动预刷新 (`api115/client.py`)**
  - 修复 `_call_open` 与 `_call_cookie` 使用固定 `for attempt in range(self.retries)` 导致的逻辑缺陷：云盘交互通道 `read` / `meta` 传入 `retries=1`，隔夜 `access_token` 过期后虽然已在第 1 次请求内成功完成刷新，但紧接的 `continue` 直接耗尽循环次数并抛出 `OpenAPI fs_files_open_page 重试耗尽: None`（导致次日首开必报错、点一次「重试」即正常）。现改为 `while attempt < max_attempts`，OpenAPI 自动续期与 Cookie 自动续登不再消耗业务重试次数，当场用新凭据原地重放一次成功。
  - 新增 `_open_token_updated_at` 追踪与临期主动静默预刷新：长驻进程发起请求前若检测到距上次续期已达安全有效期（`OPEN_TOKEN_SAFE_TTL`），自动先静默续期再发请求，彻底省去次日首开撞过期报错的往返。
  - 补齐刷新/重签生成的新 `open_client` 继承调用方 `timeout` 超时配置。

---

## [v0.5.0] - 2026-12-17

### 核心亮点：115 云端媒体智能整理、已整理目录跨库合并自动洗版（含 Emby 精准联动）与 0 请求缓存树复用

彻底打通 **115 云端刮削整理 → 已整理目录跨库合并洗版 → 本地 STRM 实时落盘 → Emby 零全扫精准局部刷新** 全链路闭环，同时全面攻克大目录永久缓存、生活事件无损防洪与公网 IP 中文归属地展示等生产细节。

> **升级提示（SQLite Schema v7 → v8）**：本版本新增 `tidy_jobs`（媒体整理/合并作业记录）表，纯新增表向下兼容；升级前建议先停服备份 `hub115.db`。

### 新增功能 (Added)

- **115 云端媒体智能整理与离线元数据库管理 (`hub115/tidy/`、`hub115/web/static/tidy.js`)**
  - **云盘右键原地智能整理**：支持在任意非受控 115 目录右键一键发起「只读预览 → 明细审阅 → 执行（P0~P6）→ 一键云端逆向回滚 / 撤销沉淀」两步安全流，自动识别电影、演唱会与剧集 10 大分类（`ANI/DOC/SHOW/CHN/HKG/TWN/JPN/KOR/ENG/OTS`），按统一规则执行目录内洗版与伴随字幕归属，被洗版本统一移入 115 回收站。
  - **离线元数据库全生命周期管理 (`metadb.py`、`importer.py`)**：支持开箱新建空离线库、防 SSRF 在线流式导入（含 SHA-256 校验与旧四层 SHA-1 沉淀自动迁移）、本地 `inbox/` 目录识别接管、外部数据库挂载校验（强制路径安全与无触发器检查）以及 `PRAGMA quick_check` 一键体检；内置轻量繁简词表零依赖运行，同时兼容自定义 `overrides.json` 纠偏与 TMDB/豆瓣在线补全。

- **115 已整理目录合并入库 & 跨库自动洗版引擎 (`merge_router.py`、`merge_planner.py`、`merge_executor.py`、`merge.js`)**
  - **零刮削跳过重整理 + 内容驱动穿透**：直接按 `{tmdb-ID}` 与标准目录层级合并，自动穿透多级自定义批次包装目录并拆分嵌套 `{tmdb-ID}` 合集，安全跳过 `_unmatched`/`_review`/非标准目录及其全部后代。
  - **Emby 媒体库模式 & 自定义 115 文件夹模式双支持**：
    - Emby 模式 **0-API 直查本地 `master_dirs` + `master_files` SQLite 索引**（数十万文件毫秒级比对），支持自定义电影单写入目标 + 多旧电影库只删不写、自动识别并归入电影年份分桶目录（如 `2024`/`2022-2023`/`1980-1989`）、剧集 10 分类自动路由 + 精选库（如 `series_best`）额外跨库洗删；
    - 无 Emby 用户可无缝切换「自定义 115 文件夹」模式纯云端合并洗版。
  - **数据安全硬护栏（Fail-Closed）**：
    - 严格隔离电影与剧集 TMDB 命名空间（杜绝跨类型 ID 撞库误洗）；剧集覆盖键扩展为 `(集号, 上下期/Part/加更, 冲突日期)`，防止综艺上下期或分段剧集被误洗；
    - 先行计算旧库洗删再做源字幕去重，彻底消除同名字幕双删；
    - M1 实盘校验 + M1.5 同目录同名安全腾位（分块落盘 `rename_pre` + 条件无损补偿）+ M3 胜出方硬验收（校验 `size`/`sha1`、`winner_fid != fid` 且不在待删列表）+ M5 硬保护本轮新搬入目标目录及祖先（防 115 异步移动延迟误删）；
    - 完整记录搬运、旧库洗删、源侧回收站与空目录清理明细至实时日志与可下载执行报告，支持断点续跑与云端移动逆向回滚。
  - **STRM / Emby / 生活事件防洪无缝联动 (`drive/linkage.py`、`sync/executor.py`)**：
    - 合并结束写入单条原子 `fs_ops` 立即落盘 STRM、补拉外挂字幕并精准局部刷新 Emby；大旧库被整部洗空时默认启用 **D4 延迟 5 分钟静默剪枝本地空壳**（非阻塞持 W 锁、绝不回溯扫库根）；
    - 大批量合并（`>400` 次云端写）拉取区间生活事件剔除本轮自身操作，**无损保留并发外部变更**（离线下载 / App 上传）写入 `life_events` 增量队列，零并发外部事件时平滑推进水位避免误触发洪峰全量。

- **已缓存目录树 0 请求复用 (`hub115/tidy/tree_cache.py`)**
  - 合并预览与媒体整理预览自动优先复用未过期云盘内存子树与 `data/dir_cache/` 永久/长效磁盘快照（支持从祖先永久缓存目录精准切片，多候选优先最新 `age_sec`），Emby 模式下源目录 + 目标索引全程 **0 次 115 API 请求** 秒出预览计划；正式执行仍强制实盘复核确保零陈旧误操作。

- **公网 IP 中文归属地解析 (`hub115/web/ipgeo.py`、`server.py`、`app.js`)**
  - 纯标准库实现公网 IPv4（PConline 强校验 → 百度 OpenData `origip` 校验 → ip-api）与 IPv6（自动避开不兼容源）中文地区+运营商解析，30 天持久化磁盘缓存 + 内存上限 + 非阻塞超时预算 + 坏数据容错；用户管理活跃度列、用户详情历史与播放事件全面展示中文归属地（悬停可看完整 IP）。

### 性能优化与缺陷修复 (Improved & Fixed)

- **Emby 批量新建目录与伴随字幕精准折叠 (`hub115/sync/executor.py`)**：将 `create_new_ancestor` 快照移至 `ensure_dir` 之前执行，同属同一现存父目录（如年份桶或剧集分类根）的批量新建作品及伴随字幕仅发送 1 条代表性通知，实测 61 部剧集 965 个新 STRM 仅向 Emby 提交 30 条精准刷新。
- **彻底修复永久缓存目录不显示文件夹大小与建树被误中止 (`hub115/drive/subtree.py`、`service.py`、`policy.py`、`drive.js`)**：
  - `clear_volatile()` 不再递增 `_gen` 或清空 `_warming`，防止生活事件定时刷新误杀后台永久目录建树；`meta` 预热通道增至 1 次重试防偶发 `fs_info_open` 瞬断；
  - 前端非根目录仅命中未建树单页快照（`treeCached: false`）时不再短路跳过后端请求，建树完成后立即同步覆写 `PAGE_MEM` 与 `localStorage` 永久快照；父树原地修补同步清理旧子盘快照并保留长效 TTL 原始建树时间。
- **115 批量移动并发重试与同名目录递归合并 (`api115/client.py`、`hub115/drive/service.py`)**：`batch_move` 补齐 115 异步队列互斥码 `990019` 退避重试；云盘移动支持同名文件夹自动递归合并。
- **多项面板与安全细节打磨 (`merge.js`、`tidy.js`、`tasks.js`、`config_store.py`、`endpoints.py`)**：
  - 合并路由界面拆分为电影 / 演唱会 / 剧集独立分组卡片，严格按分组过滤媒体库（其他分组折叠进「+ 显示其他库」）并采用通俗直白中文文案；
  - 修复任务中心 `ov is not defined` 报错、修复从历史作业切回「1 发起合并 / 2 预览审阅」空状态或不可点击问题；为 `merge.js`/`tidy.js` 轮询增加 `pollSeq` 防切任务串号；封堵 `/api/settings` 绕过路径校验修改 `tidy.metadb` 指针，并为续跑/回滚补齐事务内防并发校验。

---

## [v0.4.1] - 2026-12-17

### 核心亮点：根治整剧删除触发 Emby 媒体库根目录反复刷屏与同目录多集重复刷新

修复在云盘文件面板或实时增量中删除整部剧集/电影目录时，Emby 反复触发几十次库根刷新以及大库防误扫守卫未覆盖文件级删除的问题。

### 重要修复 (Fixed)

- **根治整剧/整片删除触发 Emby 库根反复刷新 (`hub115/sync/emby.py`)**
  - 新增 `highest_missing_rel_dir()`：当删除 `.strm` 文件导致其季/剧集空目录被剪枝清除时，不再把几十条已不存在的文件路径逐条提交给 Emby（此前 Emby `LibraryMonitor` 会将每条不存在的文件路径逐一向上回溯到库根，删 48 集剧即连续刷屏 48 次库根）；现在自动向上归并到最高被删目录并按现存父目录去重，**整部 48 集剧（乃至同批删多部剧）仅向 Emby 提交 1 条精准删除通知**。
  - **补齐超大媒体库防全扫硬守卫**：将已删目录归并条目的 `local_path` 绑定到其现存父目录，提交前统一执行 `_dir_exceeds_strm_limit()` 校验；若删除发生在万级超大媒体库（`.strm > 1000`），自动拦截跳过根目录刷新，彻底杜绝删片卡死 Emby。
  - **同父目录多集新增 / 单季删多集折叠**：同一父目录下同类型（`Created` / `Deleted`）多个文件仅发送 1 条代表性路径，既确保新剧首次入库立即识别，又避免新增或删除几十集时把同一季目录反复刷新几十次。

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
