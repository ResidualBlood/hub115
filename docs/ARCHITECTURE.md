# hub115 架构速查手册

> 本文档面向新开会话的快速上下文对齐，持续随版本演进保持精简准确（当前基线：`v0.12.12`，SQLite Schema `v10`）。

## 1. 核心原则

- **零第三方强依赖**：核心同步、302 播放、Web 面板、自更新与 Docker 入口 100% 纯 Python 3.12 标准库；仅可选的 SMB/SFTP 远程挂载按需使用 `paramiko` / `smbprotocol`。
- **前后端零构建**：前端位于 `hub115/web/static/`，纯原生 HTML/CSS/JS，无打包步骤；修改静态资源后同步更新 `index.html` 中对应的 `?v=` 缓存参数。
- **全局锁序铁律（严禁违背）**：**`L`（生活事件单实例锁） → `A`（115 账号请求锁 / `P115Gate`） → `W`（本地写锁 `hub_write_lock`，保护 `tree_cache` / SQLite / STRM 落盘）**。

---

## 2. 目录与模块分工

| 目录 | 职责 | 关键文件 |
|---|---|---|
| `api115/` | 115 唯一底层 SDK（Cookie + OpenAPI、风控熔断闸门、平铺拉树、阿里云 OSS 分片上传、回收站、生活事件、离线/分享） | `client.py`, `transport.py`, `ratelimit.py`, `oss.py`, `tree.py`, `life.py`, `recycle.py` |
| `hub115/core/` | 配置加载校验、SQLite WAL (`v10`) 与全部表 DAO、跨进程文件锁、STRM 编解码、命名规范 | `config.py`, `db.py`, `locks.py`, `naming.py`, `fsutil.py` |
| `hub115/sync/` | 全量/增量 STRM 同步、tree_cache v2（非 ASCII 映射名哈希隔离）、115 生活事件实时增量、字幕/元数据下载与实时进度汇报 (`progress.py`)、元数据回传、Emby 持久化去抖局部刷新 | `__init__.py`, `remote.py`, `planner.py`, `executor.py`, `progress.py`, `life.py`, `lifeapply.py`, `emby.py` |
| `hub115/drive/` | 云盘多源浏览服务（主号/副号/Emby SQLite 0-API 索引/子树快照缓存/账号级星标索引/统一自然与拼音排序/文件筛选口径）、面板写操作本地联动 (`drive-apply`)、Emby 删片联动、零 115 API 本地海报直读与统一缩略图代理 (`ThumbService`) | `service.py`, `starindex.py`, `sorting.py`, `filetypes.py`, `emby_index.py`, `subtree.py`, `policy.py`, `linkage.py`, `applier.py`, `embydelete.py`, `thumbs.py` |
| `hub115/rapid/` | Google Drive → 115 多线程 4.0 秒传、OSS 流式分片兜底、24h 配额熔断、子进程调度 (`RapidRunner`) | `engine.py`, `runner.py`, `dao.py`, `quota.py`, `transfer.py`, `telemetry.py` |
| `hub115/backup/` | 全存储互备引擎（GD / 115 / 本机 / SMB / SFTP 全互通）、双长连接高速下载、定时调度 | `transfer_engine.py`, `p115_stream.py`, `rules.py`, `scheduler.py` |
| `hub115/clouds/` | 多云账号加密注册表与 Google Drive 浏览/上传客户端 | `registry.py`, `gdrive/` |
| `hub115/storages/` | 本机/SMB/SFTP 挂载驱动、后台有界文件筛选扫描器 (`MountFilterScanner`) 与 Web 端大文件直传 115 (`P115UploadManager`) | `service.py`, `filter_scan.py`, `p115_upload.py`, `local_driver.py`, `smb_driver.py`, `sftp_driver.py` |
| `hub115/tidy/` | 115 媒体智能整理、离线元数据库 MetaDB v2、跨库合并洗版与 0-API 树缓存复用 | `runner.py`, `worker.py`, `merge_executor.py`, `merge_planner.py`, `metadb.py` |
| `hub115/media/` | MediaInfo CLI 局部 Range 探测与多片洗版对比 | `service.py` |
| `hub115/proxy/` | Emby 反向代理（`:8097`）、PlaybackInfo 改写、302 多小号分流、纯数字 TMDB 搜索快通路、安全防护、`/hub/` 用户自助中心 | `server.py`, `emby.py`, `portal.py`, `security.py` |
| `hub115/gateway/` | 本机 MediaInfo 302 直链网关（`:8098`） | `server.py` |
| `hub115/playback/` | 多小号池调度、秒存转存、直链缓存与负缓存 | `accounts.py`, `router.py`, `transfer.py` |
| `hub115/web/` | Web 管理面板（`:8115`）、配置原子读写、配置迁移 API、健康检查、Webhook/Telegram 通知、在线自更新/回退/重启引擎 | `server.py`, `config_store.py`, `config_transfer_api.py`, `updater.py`, `health.py`, `tasks.py`, `life_runner.py` |
| `hub115/configpack/` | 零依赖配置迁移引擎（`.h115cfg` 口令加密包、脱敏导出、只读预演与 ID/路径重映射、单事务原子导入、本机加密回滚快照与崩溃恢复） | `codec.py`, `schema.py`, `remap.py`, `exporter.py`, `planner.py`, `applier.py`, `snapshots.py` |
| `docker/` | 多进程 PID 1 看护入口（按需自动拉起 proxy/gateway + 面板重启哨兵） | `entrypoint.py` |
| `tests/` | 离线单元测试套件（CI 全量约 694 项，零外网依赖） | `test_*.py` |

---

## 3. 前端模块分工（`hub115/web/static/`）

- `index.html` / `app.css`：全站壳、侧栏、弹窗模板与深浅双色主题样式。
- `app.js`：公共工具桥接 (`window.Hub`)、路由与最后页面记忆、控制台、STRM 同步与 Emby 海报墙、用户管理、账号与缓存、系统设置、**侧栏版本检测/一键更新/回退/重启 (`VUP`)**。
- `vscroll.js`：虚拟滚动内核与前缀连续窗口状态机 (`window.HubScroll`)——支撑万级目录固定视口 4ms 增量渲染、列表与网格双视图虚拟化、`local_only=1` 0-API 全量自动填充与 115 实时翻页防风控触底守卫。
- `views.js`：多视图共享引擎 (`window.HubViews`)——115 质感大图标、网格视图（三档尺寸 + 虚拟行渲染 + 跨视口框选 + 平面分组 + 0-API 本地海报墙与 GD/挂载缩略图懒加载）、Finder 横向多级分栏视图、四大特殊视图网格渲染器。
- `drive.js`：云盘文件主栏、多标签页、动作栏、右键菜单、115 星标文件独立视图与多视图快捷星标、文件筛选（3×3 分类面板 + 自定义后缀弹窗 + 定位所在目录）、预热原地回填不跳序、文件夹内联展开/平面显示、跨存储移动/复制/下载。
- `dual.js`：垂直/水平双栏独立标签页、导航锁、目录差异对比、双栏一键直传对侧。
- `recycle.js` / `links.js`：115 回收站（含 6 位本地安全密码）与云下载 / 链接分享 / 最近接收视图。
- `backup.js` / `tasks.js` / `rapid.js` / `clouds.js` / `media.js` / `tidy.js` / `merge.js` / `embydelete.js` / `configtransfer.js`：各自独立子页面/抽屉/设置标签模块。

---

## 4. 关键运行不变量（改代码必看）

1. **三服务进程分离**：`web` (`:8115`)、`proxy` (`:8097`)、`gateway` (`:8098`) 共享同一份 `config.json` 与 SQLite `hub115.db`；长时重任务（同步 / 生活事件 / 秒传备份 / 整理 / `drive-apply`）全部以短生命周期子进程隔离运行，退出即释放大树内存。
2. **备份任务结束后统一推 Emby**：`RapidEngine` 与 `UniversalTransferEngine` 任务期间对 `fs_ops` 标记 `defer_emby=True` 并在任务终态后于 `finally` 一次性 `flush_all_emby=True`；`LifeEngine` 通过 `emby_active_backup_mapping_ids()` 跳过正在被备份写入的映射，防止中途刷屏推 Emby。
3. **非 ASCII 映射缓存隔离**：`tree_cache_path()` 对含中文或特殊字符的映射名附加 16 位 SHA-256 哈希，所有读写入口均校验缓存头部 `mapping` 归属与显式 `scan_cid`。
4. **在线自更新事务安全**：`SystemUpdater` 严格白名单同步源码、按磁盘真实版本生成备份快照、事务写盘失败自动回滚、按已管理文件清单差集清理、全量 7 类活跃任务 fail-closed 拦截、`/health` 返回唯一 `boot_id` 防重启误报。
5. **Linux TCP 吞吐红线**：严禁对 115 / OSS / Google Drive 的 socket 手动 `setsockopt(SO_RCVBUF / SO_SNDBUF)`，保持 Linux 内核 TCP 动态窗口自动调优。
6. **跨存储移动按扫描明细清理**。`UniversalTransferEngine._scan_source()` 将源版本与传输明细一起落库，暂停续跑沿用原始版本。`ensure_schema()` 在可写打开时按需补齐 `move_source_snapshot`，保留数据库版本 v10 以兼容回滚。补列以前的明细没有版本凭据，目标存在但只按名称或大小跳过的明细也没有已完成传输的凭据，这些源文件均保留。`_cleanup_moved_sources()` 在任务终态落库前核对源文件大小及版本。本地挂载核对设备、inode 和纳秒时间戳，SMB/SFTP 核对修改时间和已传数据校验值，115 核对文件 ID、提取码、修改时间和校验值。源文件仅走单文件删除接口，挂载目录仅对扫描到的空子目录从深到浅调用 `rmdir()`。顶层源目录及 115 源目录保留。任务统计 `sync_stats.move_cleanup` 和任务告警记录清理结果。后端核对与删除是分开的操作，目录在核对后新增条目时由 `rmdir()` 的非空检查保护。
