# `hub115` — 零依赖开源 115 多云管理、备份与 Emby 302 播放中枢

> 所属总仓：[`115_api`](../README.md) · 唯一底层出口：[`api115`](../api115/README.md) · **100% 纯 Python 3.10+ 标准库，零第三方依赖**

`hub115` 基于 100% 纯 Python 标准库原生实现的 `api115`（底层协议设计致敬开源项目 [`p115client`](https://github.com/ChenyangGao/p115client)），无需任何 FUSE 网盘挂载或闭源客户端，独立提供可控、低惊扰的 115 网盘 STRM 目录树同步、多云文件管理与永久目录缓存、GD → 115 防封备份计划、外挂字幕按需拉取、Emby 精准局部刷新、独创分片 fMP4 秒扫 MediaInfo 网关，以及大号冷库隔离的小号池 302 播放中枢。

---

## 一、三阶段路线与分层结构

- **Phase 1（已实现）**：基于 `api115` 的全量平铺拉树 + 目录树压缩缓存 v2 + SQLite WAL 差量同步、无 `?` 去路径化 STRM 输出、目录级与文件级本地 `os.rename` 最小惊扰迁移（含伴随 `-mediainfo.json` 随行改名）、外挂字幕按需拉取与校验、保留 `mtime` 零重扫改写、可选 Emby 精准局部刷新。
- **Phase 2（已实现）**：Emby 反代 302 播放中枢（`hub115 proxy`，默认 `:8097`）+ 大号冷库与播放彻底隔离 + 纯标准库 RFC 8439 ChaCha20-Poly1305 加密凭据保险箱（`hub115/vault/`）+ 纯 115 4.0 秒传（无分享兜底）+ 可选中转护盾号（`relay`）+ 小号池 4 级负载均衡（支持管理员指定固定小号 `assigned`）+ 邀请 Token 与用户自助绑定自有 115 门户（`/hub/`，用户密封加密，管理员零明文可见）。
- **Phase 3（已实现）**：115 生活事件实时增量同步（`hub115 life` + 面板内置 `LifeRunner`）——支持 App / Web / 自动通道，**严格只监控已启用 Emby 映射目录**（外部目录事件 0 内存剔除 + 24h 负缓存），三把跨进程锁严格有序 `A -> W`、零影响 302 播放、持久化 Emby 去抖队列与大目录防全扫守卫，配合夜间定时全量对账兜底与事件洪峰自动全量。

```text
hub115/
├── __init__.py           # 版本与顶层导出
├── __main__.py           # python3 -m hub115 入口
├── cli.py                # 极简 CLI（sync / status / life / serve / proxy / web）
├── core/                 # 【共享底座】Phase 1 / 2 / 3 共用
│   ├── config.py         # JSON 配置模型（含 life / gateway / proxy / web）与重叠校验
│   ├── db.py             # SQLite WAL、PRAGMA user_version v1->v2->v3 无损迁移、建表与 DAO
│   ├── locks.py          # 三把跨进程锁：账号锁 A、本地写锁 W、生活事件单实例锁 L（严格有序 A->W）
│   ├── naming.py         # 无 `?` STRM URL 编解码（Phase 1 生成 & Phase 2 解析共用）+ Portable 路径清洗
│   ├── fsutil.py         # 原子写、保留 mtime 替换、两步大小写 rename、空目录剪枝
│   └── contracts.py      # WorkerPool / TransferStrategy / DirectLinkResolver Protocol 契约
├── vault/                # 【加密凭据保险箱】纯标准库 ChaCha20-Poly1305 + scrypt + HKDF-SHA256
│   ├── aead.py           # RFC 8439 AEAD 认证加密
│   ├── kdf.py            # HKDF-SHA256 / scrypt / HMAC-SHA256 查找摘要
│   └── store.py          # 服务端密封（pool/relay）+ 用户密封（own）+ 密码学粉碎
├── sync/                 # 【STRM 同步与 115 生活事件实时增量子系统】
│   ├── __init__.py       # run_sync() / apply_trees_locked() / catch_up_single_tree()
│   ├── remote.py         # 账号锁 -> create_client -> P115TreeLoader -> tree_cache v2 与子树补拉
│   ├── planner.py        # 纯函数差量 Diff 状态机（支持 PlanScope 局部规划、熔断、MOVE_DIR、pending 冻结）
│   ├── executor.py       # 按物理依赖落盘、受管三重校验、单文件改名伴随迁移 mediainfo、分批落库
│   ├── lifeapply.py      # 纯函数 115 生活事件应用状态机（零 I/O，跨库内存移植、批内移回还原）
│   ├── life.py           # LifeEngine 增量调度引擎（N1 拉取 / N2 补拉与未知父探测 / L1~L4 / S / E / H）
│   ├── subtitles.py      # 外挂字幕按需经 api115.read_small_file 拉取与完整性校验
│   └── emby.py           # 持久化 EmbyQueue 去抖队列 + 大目录守卫 + /Library/Media/Updated 精准刷新
├── playback/             # 【Phase 2：播放调度、秒传与小号池】
│   ├── links.py          # 30 分钟滑动 TTL 直链 LRU 缓存 + 30 分钟防穿透负缓存
│   ├── accounts.py       # 115 扫码代理、账号生命周期、目录扫描入库、配额 LRU 清理
│   ├── transfer.py       # 纯 115 4.0 秒传引擎（单飞防重复 + 可选 relay 中转护盾）
│   ├── scheduler.py      # 会话追踪 + 4 级小号池调度（用户粘合/已缓存/并发/历史均衡）
│   └── router.py         # 统一播放路由（own / assigned / pool / master / local / deny）
├── proxy/                # 【Phase 2：Emby 302 反代与用户自助门户（:8116）】
│   ├── emby.py           # Token 提取、MediaSources STRM 解析、PlaybackInfo 全端改写
│   ├── portal.py         # `/hub/` 与 `/hub/invite/{token}` 用户自助服务
│   ├── server.py         # HTTP + 原始 TCP WebSocket 透明隧道 + 302 播放转发
│   └── static/portal.html
├── gateway/              # 【MediaInfo 网关（:8098）】大号本机只读供 Emby ffprobe 扫 MediaInfo
├── web/                  # 【管理面板（:8115）】纯标准库 HTTP + 原生 HTML/CSS/JS 单页应用
│   ├── server.py         # 路由 / 登录鉴权 / 账号池 / 用户策略 / 邀请码 / 代理监控
│   ├── tasks.py          # 子进程执行 `hub115 sync` + 任务历史
│   ├── scheduler.py      # 内置 Cron 定时计划
│   ├── config_store.py   # 面板编辑 config.json（强校验后原子替换）
│   ├── auth.py / logs.py # PBKDF2 密码 + HMAC 会话 / 系统日志聚合（含 proxy.log）
│   └── static/           # index.html / login.html / app.css / app.js
├── config.example.json   # 配置示例
└── .gitignore
```

---

## 二、去路径化 STRM 规范（无 `?` 路径式）

每个 `.strm` 文件仅含单行纯 ASCII URL（LF `\n` 结尾，无 BOM，不含任何目录路径、token 或 cookie）：

```text
{base_url}/d/{pickcode}/{sha1}/{encoded_filename}
```

- **`{pickcode}`**：大号文件提取码（校验非空且首字母为 `a-e`）。
- **`{sha1}`**：统一 **40 位大写**十六进制内容指纹（与 `api115` 一致；Phase 2 网关路由不区分大小写兼容）。云端 `sha1` 为空的临时文件标记为 `deferred`，不写出占位 STRM。
- **`{encoded_filename}`**：先经 `NFC` 归一化与 `api115.escape_seg`（`/` → `／`，`\` → `＼`）杜绝 `%2F`/`%5C` 反代截断，再经 `urllib.parse.quote(..., safe="")` 编码空格、`#`、`%`、`?`、`+`、中文与 Emoji，同时保留真实扩展名明文（如 `.mkv`/`.mp4`），兼容 Nginx / Cloudflare 反代及 Emby `ffprobe` / Infuse / VidHub。

---

## 三、快速上手

前置条件：已完成 `api115` 登录（`python3 -m api115 whoami` 正常），且 `/opt/115_api`（或本机仓库路径）已通过 `api115.pth` / `PYTHONPATH` 注册到 Python 3.10+ 环境。

```bash
# 1. 复制配置并按需修改
cp hub115/config.example.json hub115/config.json

# 2. 默认只读预览（dry-run：需联网持有账号锁并以只读方式查库，绝不写本地 STRM/字幕或改业务索引）
python3 -m hub115 sync
# 或简写（默认执行 sync --dry-run）
python3 -m hub115

# 3. 核对预览无误后落盘
python3 -m hub115 sync --apply

# 4. 仅同步指定 mapping、或单次跳过字幕（保留已同步字幕不删）/Emby；确认大批量删除无误时加 --force-delete；临时放行接管升级旧 STRM 加 --adopt-strm
python3 -m hub115 sync --apply -m movies --no-emby
python3 -m hub115 sync --apply --adopt-strm -m hot
python3 -m hub115 sync --apply --no-subs
python3 -m hub115 sync --apply --force-delete

# 5. 只读查看本地 SQLite 索引库统计（不联网、不加锁）
python3 -m hub115 status
python3 -m hub115 status --json

# 6. 115 生活事件实时增量同步 CLI（无面板部署或排障使用；有 Web 面板时直接在「STRM 同步」页开关即可）
python3 -m hub115 life status                # 查看游标、待补拉队列、Emby 队列与最近受控目录事件
python3 -m hub115 life anchor --auto         # 零重拉平滑锚定游标（默认开启增量时也会自动执行）
python3 -m hub115 life once --dry-run -v     # 单轮只读试跑
python3 -m hub115 life once                  # 执行单轮生活事件增量落盘
python3 -m hub115 life run                   # 前台常驻监听（适合无 Web 面板部署）
python3 -m hub115 life pause / resume        # 暂停或恢复（同时清除全局熔断）
# 删除熔断只冻结出事的映射，其余映射照常增量。解冻：调高 safety 删除阈值后对它全量对账；仍超限则继续冻结，对账期间其余映射的增量延后
python3 -m hub115 sync --apply --force-refresh -m movies
```

配置文件查找顺序：`-c / --config` > 环境变量 `$HUB115_CONFIG` > `hub115/config.json`。

---

## 三·五、Web 管理面板（`hub115 web`）

```bash
python3 -m hub115 web                  # 默认监听 0.0.0.0:8115（web.host / web.port）
python3 -m hub115 web --reset-password # 忘记密码时重置为随机密码并打印
```

- **首次启动**自动生成管理员初始密码并写入 `logs/web.log`（密码哈希与会话密钥存于 `data/web_auth.json`，权限 0600），登录后可在「系统设置」修改。
- **页面**：
  - 控制台：映射 / 索引视频 / SHA-1 覆盖率 / 字幕 / 最近任务统计，同步任务控制中心（只读预览、字幕、通知 Emby、接管旧 STRM、突破熔断），定时计划、映射概览与同步历史；
  - 映射管理：按分组筛选、启停、单映射预览/同步、多选批量同步、新增/编辑/删除（本地目录可浏览选择）；
  - 添加链接：磁力 / ed2k / HTTP(S) 提交 115 离线下载，115 分享链接勾选转存，存到主账号指定目录（仅主账号 Cookie；提交结果不明时不自动重发；后端按「链接或分享条目 + 目标目录」拦重复提交，记录在内存中，重启后清空；不能选根目录）；
  - 任务日志：SSE 实时滚动输出、终止任务、历史任务日志回看与下载；
  - 系统日志：聚合 `hub115.log`（同步）/ `gateway.log`（播放网关）/ `web.log`（面板），按全部 / 同步 / 播放 / 网关 / 面板 / 异常分类与搜索；
  - 播放中枢：查看 `:8116` Emby 反代状态、实时活跃会话（支持强踢）、30 分钟直链 LRU 缓存、负缓存管理以及 `:8098` MediaInfo 网关统计；
  - 账号池：管理小号池（`pool`）与可选中转护盾号（`relay`），支持 115 扫码登录或粘贴 Cookie 加密封存、扫描已有 `/最近接收` 缓存目录入库与刷新空间；
  - 用户与邀请：同步已有 Emby 用户、分配播放模式（`pool` 池化 / `assigned` 指定小号 / `own` 自备 115 / `master` / `local` / `deny`），生成一次或多次邀请链接 `/hub/invite/{token}`；
  - 系统设置：base_url / Emby 反代（`:8116`）/ MediaInfo 网关（`:8098`）/ 安全熔断 / 过滤 / 字幕 / Emby / 定时计划 / 状态通知 Webhook / Emby 删片联动 / 管理员密码。

## 三·六、Emby 302 反代播放与用户自助门户（`hub115 proxy`）

```bash
python3 -m hub115 proxy                 # 默认监听 0.0.0.0:8116，转发至 proxy.emby_url
```

- **客户端接入**：Emby 客户端（Infuse / SenPlayer / VidHub / Forward / Hills / Yamby / Fileball / Emby Android / iOS / Desktop / Web）直接连接 `http://<host>:8116` 即可获得自动小号 302 播放；本地盘媒体（非 `hub115` STRM）完全透明直通上游 Emby。
- **用户自助接入自有 115**：管理员在面板「用户与邀请」生成邀请链接发给用户，用户打开 `http://<host>:8116/hub/invite/{token}`（已绑定用户日常访问 `/hub/`）输入已有 Emby 账号密码后扫码或粘贴 115 Cookie 即可完成绑定。
- **加密与零明文隐私**：所有 Cookie 经纯标准库 ChaCha20-Poly1305 AEAD 加密入库；用户自备账号（`own`）额外以「服务端主密钥 `KEK` + `scrypt(Emby 密码)` / `HKDF(Emby Token)`」双层封装，仅凭数据库与 `secrets/vault.key` 无法解密，管理面板无任何查看/导出 Cookie 接口，解绑时执行不可逆密码学粉碎。

systemd 示例（`/etc/systemd/system/hub115-proxy.service`）：

```ini
[Unit]
Description=hub115 Emby 302 Proxy & User Portal
After=network-online.target emby-server.service

[Service]
Type=simple
WorkingDirectory=/opt/115_api
ExecStart=/usr/local/bin/python3 -m hub115 proxy
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
```
- **任务执行**：面板以子进程运行 `python3 -m hub115 sync ... --json-report`，与 CLI / cron 完全同一代码路径并共享 api115 账号锁；同一时刻仅允许一个任务，定时触发时若已有任务则跳过。
- **安全**：HttpOnly + SameSite=Strict 会话 Cookie，写操作强制 `X-Hub115` 请求头，登录失败 5 次锁定 60 秒；面板不读取、不输出任何 115 Cookie / Token 内容。公网访问请务必经 HTTPS 反代。

systemd 示例（`/etc/systemd/system/hub115-web.service`）：

```ini
[Unit]
Description=hub115 Web Panel
After=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/115_api
ExecStart=/usr/local/bin/python3 -m hub115 web
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

---

## 四、配置字段说明（`config.example.json`）

| 字段 | 默认值 | 说明 |
|---|---|---|
| `base_url` | 必填 | Phase 2 302 播放网关基址（纯 ASCII，不含 `?`/`#`，如 `https://media.example.com`） |
| `db_path` | `"data/hub115.db"` | SQLite WAL 索引库路径（相对配置文件所在目录，强烈建议放本地磁盘） |
| `log_dir` | `"logs"` | 日志目录（`--apply` 时写入 `hub115.log` 轮转日志与 `api_calls.jsonl` 审计日志） |
| `account.cookie_path` | `""` | 工作 Cookie 路径；留空沿用 `api115` 默认路径与 `$P115_COOKIE` |
| `account.auth_cookie_path` | `null` | 续登母 Cookie：`null` 自动探测、`false`/空串显式禁用、非空为指定路径 |
| `account.open_token_path` | `""` | OpenAPI token 路径；留空沿用 `api115` 默认 |
| `account.rate` | `3.0` | 全局 115 API 限速（次/秒），受 `api115.P115Gate` 硬钳制 `<= 3.0` |
| `account.lock_wait_seconds` | `0` | 账号进程锁被占用时的最大等待秒数；超时返回退出码 `75` |
| `filters.video_exts` | 常见视频格式 | 纳入 STRM 生成的视频扩展名白名单 |
| `filters.min_video_size_mb` | `0` | 视频最小体积阈值（MB），可用于忽略极小样片 |
| `filters.exclude_dir_names` | `@eaDir` 等 | 大小写不敏感排除的云端目录名 |
| `filters.exclude_regex` | `sample` | 排除目录/文件名的正则表达式数组 |
| `subtitles.enabled` | `true` | 是否按需同步同目录外挂字幕；设为 `false` 或传 `--no-subs` 时跳过字幕同步并保留已同步字幕不删除 |
| `subtitles.exts` | `.srt/.ass/...` | 外挂字幕扩展名白名单 |
| `subtitles.match` | `"stem_prefix"` | `stem_prefix`（仅拉取与同目录视频主名前缀匹配的字幕，最贴合 Emby）或 `same_dir` |
| `subtitles.max_size_mb` | `20` | 超过该体积（MB）的字幕标记为 `skipped/too_large`，零请求跳过 |
| `subtitles.max_downloads_per_run` | `2000` | 单次运行最多拉取字幕数（`0` 表示不限），首次全量可分批平滑拉取 |
| `metadata.enabled` | `false` | 是否把 115 上的 `.nfo` / 图片单向同步到本地 STRM 目录（见下方说明） |
| `metadata.exts` | `.nfo/.jpg/.jpeg/.png/.webp` | 元数据扩展名；与视频/字幕扩展名重叠的部分不按元数据处理，不允许 `.strm` |
| `metadata.max_size_mb` | `20` | 单文件体积上限（`0` 表示不限） |
| `metadata.max_downloads_per_run` | `500` | 单次运行最多下载数（`0` 表示不限），独立于字幕配额 |
| `metadata.upload_enabled` | `false` | 本地元数据回传 115 的总开关（见下方说明），与 `metadata.enabled` 相互独立 |
| `metadata.upload_existing` | `false` | 是否连同启用前本地已有的文件一起补传；默认只传启用后新增或改动的 |
| `metadata.upload_exts` | `.nfo/.jpg/.jpeg/.png/.webp` | 回传扩展名白名单；不允许 `.strm`，视频、字幕和临时文件扩展名始终不传 |
| `metadata.upload_max_size_mb` | `20` | 回传单文件上限（大于 0，不超过 100） |
| `metadata.upload_max_files_per_run` | `200` | 单轮最多回传文件数（同时限制单轮列目录次数） |
| `metadata.upload_interval_minutes` | `10` | 面板内置扫描间隔 |
| `metadata.upload_stable_seconds` | `120` | 文件大小和修改时间保持不变这么久后才上传 |
| `safety.max_delete_ratio` | `0.10` | 删除熔断比例阈值（受管文件 ≥ 20 且待删占比超限时抑制本 mapping 全部删除） |
| `safety.max_delete_count` | `500` | 删除熔断数量阈值（待删超限时抑制删除，加 `--force-delete` 放行） |
| `safety.max_api_calls` | `20000` | 单次运行 115 API 调用预算上限（`0` 表示不限，超限安全停机返回退出码 `5`） |
| `safety.adopt_existing_strm` | `true` | `false` 时进入**补缺+建库模式**：保留已有历史旧格式 `.strm` 不覆写并记为 `state='legacy'` 入库，仅补齐缺失的新格式 `.strm`；设为 `true`（或 CLI 临时传 `--adopt-strm`）时接管/升级旧 `.strm` 为新格式；字幕永不覆盖 |
| `safety.preserve_mtime_on_rewrite` | `true` | 覆盖改写已有 `.strm`（如旧格式升级为无路径 SHA-1 URL）时，在 `os.replace` 前精确还原原文件的纳秒级 `(atime_ns, mtime_ns)` 且不主动推 Emby 刷新，避免 Emby 误判 `DateModified` 变更触发全库重扫 |
| `safety.prune_orphan_strm` | `true` | 清理映射目录内云端已不存在的孤儿 `.strm`（及伴生 `*-mediainfo.json`）与彻底变空的残留目录 |
| `safety.fsync` | `false` | 原子写是否调用 `os.fsync` |
| `mappings[].name` | 必填 | 映射唯一名称（用于 CLI `-m` 与 SQLite 关联） |
| `mappings[].cloud` | 必填 | 115 目录目标（支持 CID、`/路径`、`115://...` 或 115 网页链接）；首次落盘后锁定 `cloud_cid` |
| `mappings[].local_root` | 必填 | 本地 STRM 输出根目录（各 mapping 之间不可重叠或嵌套） |
| `mappings[].emby_root` | `""` | Emby 容器/服务端看到的对应根路径（用于精准局部刷新路径换算） |
| `mappings[].subtitles` | `null` | 可选单区覆盖是否同步字幕（`null` 继承全局、`false` 关闭） |
| `mappings[].metadata` | `null` | 可选单区覆盖是否同步元数据（`null` 继承全局、`true` 开启、`false` 关闭） |
| `mappings[].metadata_upload` | `false` | 该映射是否回传本地元数据；还需 `metadata.upload_enabled=true`，不继承 |
| `mappings[].adopt_existing_strm` | `null` | 可选单区覆盖是否接管升级已有旧 `.strm`（`null` 继承全局 `safety.adopt_existing_strm`） |
| `mappings[].files_type_filter` | `0` | 可选 115 接口文件类型过滤（`0` 全量，`4` 仅视频，适合含大量图片/NFO 且无需字幕的目录大幅提速） |
| `mappings[].emby_delete` | `false` | 是否允许 Emby 删片联动删除该映射的 115 文件，须同时开启全局 `emby_delete.enabled` |
| `mappings[].label` | `""` | 面板显示名称（如「华语剧」） |
| `mappings[].group` | `""` | 分组（`daily` / `movies` / `series` / `others` 或自定义小写英文）；留空按名称前缀自动推断 |
| `mappings[].enabled` | `true` | `false` 时不参与「全部启用映射」与定时计划（显式 `-m` 指定仍可单独执行） |
| `web.host` / `web.port` | `0.0.0.0` / `8115` | 管理面板监听地址 |
| `web.session_hours` | `168` | 登录会话有效期（小时） |
| `web.gateway_url` | `""` | 面板访问 302 网关 `/health`、`/stats` 的地址；留空按 `gateway.host:port` 推导 |
| `web.schedules[]` | `[]` | 定时计划：`name` / `cron`（5 段）/ `mappings` / `groups`（均空=全部启用映射）/ `enabled` / `subs` / `emby`；一律以落盘模式执行 |
| `webhook.enabled` / `url` | `false` / `""` | 组件异常与恢复时向该地址 POST JSON，见根目录 README「状态通知 Webhook」 |
| `webhook.header_name` / `header_value` | `Authorization` / `""` | 可选密钥请求头 |
| `emby_delete.enabled` / `token` | `false` / `""` | 在 Emby 删片时把对应 115 文件移入回收站，见根目录 README「Emby 删片联动 115」；`token` 为 16-128 位字母、数字、`_`、`-` |
| `emby_delete.max_files_per_event` / `max_files_per_day` | `100` / `300` | 单个事件 / 24 小时累计的自动删除文件上限（含字幕），超出则整批转人工确认 |
| `emby.enabled` | `false` | Phase 2 网关上线前建议保持 `false`；启用后仅精准刷新变更目录，永不扫全库 |
| `emby.url` / `api_key` | — | Emby 服务地址（老版本可填 `http://host:8096/emby`）与 API Key |
| `emby.batch_size` / `collapse_threshold` | `50` / `20` | 单批刷新目录上限与同父目录向上折叠阈值 |
| `life.enabled` | `false` | 是否开启 115 生活事件实时增量同步（仅监控已启用 Emby 映射目录） |
| `life.interval` | `60` | 轮询间隔（秒，自动钳制在 `30..3600`） |
| `life.channel` | `"app"` | 接口通道：`app`（无 1 万条 offset 上限）/ `web`（轻风控，上限 1 万条）/ `auto`（优先 app，风控自动切 web） |
| `life.auto_full` | `true` | 发生单轮事件洪峰（超 2 万条或截断）且空闲时自动提交一次全量对账任务 |
| `life.emby_delay` / `life.emby_max_items` | `60` / `1000` | Emby 持久化去抖安静等待秒数与单目录 `.strm` 防全扫上限 |

### 元数据单向同步（`metadata`）

- 方向固定为 115 → 本地，只补本地缺少的文件：同名文件（含手改、Emby 写入、符号链接）一律保留；云端删除、改名、移走元数据后本地文件不动，也不计入删除熔断。
- 包含没有视频的目录（如剧集根目录的 `tvshow.nfo`、海报）。全量同步与 Life 增量都会处理；dry-run 只统计不下载。
- 开启后（或修改 `metadata.exts` 后）需勾选「强制拉取云端」（CLI `--force-refresh`）同步一次建立清单；默认缓存模式不会为此联网，只给出提示。
- 超出单次上限、下载失败或中断的文件，下一次全量同步（缓存模式即可）继续补齐；下载失败过的文件排到队尾（记录在数据库同目录的 `<数据库文件名>.metadata_retry.json`），不会长期占住额度。
- `files_type_filter=4` 的映射不同步元数据。本地文件系统需支持硬链接（用于“不覆盖”落盘），否则跳过并告警。
- 已知限制：
  - 本地保留的元数据文件若与云端后来新建的文件夹同名（如 `tvshow.nfo` 移走后又建了名为 `tvshow.nfo` 的目录放视频），该目录下的 STRM 会写入失败（部分失败）；删除本地这个同名文件后重新同步即可。
  - 把已在清单里的元数据文件移进关闭了元数据同步的映射时，该映射不会为这条事件登记目录重列（本地文件与 STRM 无差异）。
  - 缺父目录 ID 的元数据删除事件，若对应映射的缓存或 STRM 写入失败，全局事件游标会停在该事件之前，直到写入成功；其他映射照常处理。
  - 删除事件带的父目录 ID 错误时，缓存清单里可能残留旧条目；本地缺这个文件时，缓存模式同步会反复尝试下载并告警，强制拉取云端同步一次即清除。

---

### 本地元数据回传 115（`metadata.upload_*`）

把 Emby 在 STRM 目录里刮削生成的 `.nfo` 和图片补传到 115 对应目录，与上面的下载方向相反，开关独立，**默认关闭**。

- 开启：`metadata.upload_enabled=true`，并在映射上设 `metadata_upload=true`。面板按 `upload_interval_minutes` 扫描；无面板部署用 cron 执行 `python -m hub115 -c config.json meta-upload`。不引入文件监听。
- 只补缺：115 上已有同名文件时不覆盖、不删除、不改名；内容不同只记一次日志。本地删除不影响 115。
- 只传到 115 上**已存在且已同步过**的目录，不会建目录。上传前实时核对目录的祖先链，目录在云端改名或移走时顺延。
- 默认只传启用之后新增或改动的文件；要补传已有文件请开 `upload_existing`（大库需要多轮逐目录核对）。
- 前提：该映射用当前账号成功全量同步过一次（本地有目录树缓存）。
- 先秒传，不中再走 OSS，计入备份的 24h 实体上传配额；遵守全局限速与风控停顿。`cookie_only` 账号按代码路径支持。
- 上传结果不明时至少 30 分钟后先列目录核对再决定；失败退避重试，连续 5 次后停止，直到本地文件变化。
- 运行中配置文件有任何改动，本轮立即结束，下轮按新配置重新核对。
- 状态记录在数据库同目录的 `<数据库文件名>.metadata_upload.db`。
- 不传：`.strm`、视频、字幕、`-mediainfo.json`、临时与隐藏文件、符号链接、超限文件，以及排除目录和排除正则命中项；文件名经下载命名规则清洗后会变化的也不传。
- 已知限制：
  - 保留旧修改时间复制进来的文件，默认视为启用前已有，不传。
  - `upload_existing=true` 时，以前下载过、后来在 115 上删掉的文件会被补传。
  - 在 115 上删掉已回传过的文件、本地没改动，不会再传。
  - 映射的 `local_root` 路径中含符号链接时不回传（下载与 STRM 同步不受影响）。
  - 115 上没有的本地子目录（如 `extrafanart`）里的文件一直等待。
  - 秒传命中时提交与本地复核之间有极短窗口；其他工具同时写同名文件时仍可能出现同名。
  - 115 列表若延迟超过 30 分钟，结果不明的上传可能出现同名文件。
  - 原地改写且目录时间不变的文件，最长 24 小时后才发现。
  - 镜像备份以该 115 目录为目标时，回传的文件可能被镜像清理。

## 五、退出码与定时任务（cron / systemd）约定

| 退出码 | 含义 |
|---|---|
| `0` | 成功（`dry-run` 下存在待执行变更也返回 `0`） |
| `1` | 未预期异常 |
| `2` | 配置或参数错误、mapping 本地或云端重叠 |
| `3` | 安全熔断触发（列举不完整、待删超阈值、根目录缺失或 `cloud_cid` 变化） |
| `4` | 部分失败（单文件 IO 错误或个别字幕拉取失败） |
| `5` | 115 鉴权致命错误（`BatchFatalError`）或调用预算耗尽（`BudgetExceededError`） |
| `75` | 同账号进程锁被其他任务占用且等待超时（cron 可静默待下次重试） |

> **安全边界提示**：
> - 删除文件前执行**三重校验**（DB 受管记录 + 本地 `st_size/st_mtime_ns` 一致 + 视频 STRM 单行内容匹配），绝不删除用户手放的 `.nfo` / 海报图或外部编辑过的 `.strm`；
> - 仅清理彻底变空的目录，且永不删除 `local_root` 根目录本身。
