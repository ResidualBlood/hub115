# `api115` 核心 SDK 文档 (v2.0 零依赖原生版)

> 所属总仓：[`115_api`](../README.md)（115 零依赖统一底层与去 CD2 工具总仓）

通用 **115 网盘 Python API 封装库**，**100% 纯 Python 标准库原生实现（零第三方依赖）**，彻底告别 **CloudDrive2 (CD2)**，支持 **Python 3.10+**（Windows & Linux 通用）。底层 115 协议设计深受 [`p115client`](https://github.com/ChenyangGao/p115client) 作者 ChenyangGao 启发并致以诚挚感谢。

---

## 核心特性

1. **零第三方依赖，100% 自主可控**
   - 原生标准库实现全部底层协议：`urllib.request` HTTPS + gzip/deflate 自动解压、PKCE OAuth2、扫码登录、双 Cookie 自动续登、M115 RSA+XOR 报文加解密（内置大整数模幂 `pow(m, e, n)`）与 `pickcode <-> id` 不动点编解码。
   - 零第三方加密/网络依赖，无需 `pip install`，天然兼容 Python 3.10+ 全平台，单容器开箱即用。

2. **官方 OpenAPI 优先 + 仅 3 处高倍效接口借道 Cookie**
   - 默认走官方 `NativeOpenClient`：通过已有工作 Cookie 自动调用 `login_another_open(app_id=100195125)` 免扫码签发令牌，原子保存至 `open-token-115.json`（POSIX/Linux 下自动设置 `0600` 权限），后续自动复用并在到期前通过 `refresh_token` 无感续期；若 OpenAPI 不可用则自动降级至 Cookie 通道。
   - 仅在效率比 OpenAPI 高出量级的 **3 处批量场景**自动走 Cookie 原生接口：
     | 操作 | 走什么通道 | 效率对比 |
     |---|---|---|
     | 跨目录批量改名（≥ 5 个） | Cookie `fs_rename` | **1,000 个/批** vs OpenAPI 1 个/次 |
     | 全量平铺拉子目录树 | Cookie `download_folders_app` | **5,000 目录/页** vs OpenAPI 逐层递归 |
     | 多级目录创建（深度 ≥ 2） | Cookie `fs_makedirs_app` | **1 次最多建 25 级** vs OpenAPI 1 级/次 |
   - 其余全部接口（查路径 CID、平铺拉全量文件自带 40 位 SHA-1、列单目录、单级建目录、少量改名、50,000/批移动、50,000/批复制、200/批删除、搜索、用户信息、下载直链与小文件读取）默认全走官方 OpenAPI。

3. **全局统一频控与账号安全**
   - **`P115Gate` 硬钳制 ≤ 3.0 次/秒**（115 官方上限 5 次/秒），OpenAPI 与 Cookie（含多步续登/签发内部请求）共用同一把限速器、风控自动暂停器（默认 60s）和可重入串行锁。
   - 支持调用预算上限 `max_calls`（触发 `BudgetExceededError` 安全停机）与逐调用 JSONL 审计日志。
   - **`P115AccountLock` 账号级进程锁**（`~/.p115_api/p115_<user_id>.lock`）：同机所有调用 `api115` 的脚本共享同一把锁防 QPS 翻倍，Windows 下支持自动回收已退出进程遗留的过期锁。

4. **双 Cookie 无人值守自动续登**
   - 配置闲置设备端母 Cookie（如 `qipad` / `harmony`）后，工作 Cookie 失效时自动走 `login_another_app` 重签并原子回写；内置同设备端防互踢校验、同账号 UID 校验与 60s 冷却防死循环。

5. **低频目录树导出、无碰撞调度与逆向回滚**
   - **`P115TreeLoader` & `P115TreeSnapshot`**：平铺文件（1,150/页自带 SHA-1，自动提取并缓存账号 `pickcode` 不动点省去额外查根）+ 平铺目录（5,000/页）+ 缺失父目录自动回补，支持原子保存 `.json.gz` 快照。
   - **`compile_collision_free_schedule`**：针对 115 允许同目录重名的陷阱，编译 `SKIP / INPLACE / TMP_INPLACE / MR / RM / TMP` 无碰撞三态调度。
   - **`undo_115_ops_log`**：读取 `ops_115_<run_id>.jsonl` 逐文件核验名称与 SHA-1 后逆向无损回滚并逐层清理新建空目录。

---

## 模块结构

```text
api115/
├── README.md          # 本文档
├── __init__.py        # 统一导出 + create_client() 工厂
├── __main__.py        # 内置 CLI：python -m api115 <login|whoami|ls|tree|mkdir|undo>
├── transport.py       # 纯标准库原生协议层（NativeOpenClient / NativeCookieClient / P115URL）
├── pickcode.py        # 纯标准库 pickcode <-> id 双向编解码与不动点推导
├── cipher.py          # 纯标准库 M115 RSA+XOR 报文加解密
├── client.py          # P115ApiClient（OpenAPI 优先 + 3 处 Cookie 批量封装 + 直链/搜索/复制）
├── batch.py           # P115BatchOps（Cookie 原生批量接口，含冲突策略与批量计划）
├── auth.py            # Cookie/OpenAPI 令牌持久化、双 Cookie 自动续登
├── ratelimit.py       # P115Gate（<=3次/秒硬上限）、RateLimiter、Pause、P115AccountLock
├── tree.py            # P115TreeLoader、P115TreeSnapshot、DirNode、虚拟路径辅助
├── planner.py         # 无碰撞批量调度编译器（MR / RM / TMP）与叶目录剪枝
├── undo.py            # ops_115_*.jsonl 逆向无损回滚
├── login.py           # 交互式扫码登录（工作端 & 续登母端）
├── utils.py           # 路径/ID/扩展名/冲突响应/四端字段归一化/115 URL 解析
└── errors.py          # BatchError / BatchFatalError / BatchConflictError / BudgetExceededError
```

---

## 凭证与环境变量

凭证统一存放在 `115_api` 独立目录 `~/.config/115_api/`（与代码仓库分离，避免误提交且重拉代码不丢凭证；也支持主动放在项目根目录 `credentials/cookies-115.txt`）：

| 用途 | 默认路径 | 环境变量覆盖 |
|---|---|---|
| 工作 Cookie（必需） | `~/.config/115_api/cookies-115.txt` | `P115_COOKIE` |
| 续登母 Cookie（推荐，存在即启用） | `~/.config/115_api/cookies-115-auth.txt` | `P115_AUTH_COOKIE` |
| OpenAPI 持久化令牌（自动生成） | 与工作 Cookie 同目录 `open-token-115.json` | `P115_OPEN_TOKEN` |
| 凭证根目录 | `~/.config/115_api` | `P115_CRED_DIR` |
| 同账号进程锁目录 | `~/.p115_api` | `P115_LOCK_DIR` |

首次扫码登录与核验（任意 Python 3.10+ 均可直接跑，无需虚拟环境）：

```bash
# 1. 登录工作端（默认 wechatmini）
python3 -m api115 login

# 2. 可选：登录不同设备端作为无人值守续登母 Cookie（默认 qipad，绝不要与工作端相同）
python3 -m api115 login --auth --app qipad

# 3. 检查本地凭证状态（只读，无写副作用；加 --mint-open 可联网校验并签发/续期 OpenAPI）
python3 -m api115 whoami
python3 -m api115 whoami --mint-open
```

---

## 快速上手（Python 调用示例）

### 1. 最简读取、路径解析与 302 直链

```python
from api115 import create_client, parse_115_target

api, gate = create_client(rate=3.0, logger=print)
try:
    # 支持直接传 115 网页链接、CID 或 115:///路径
    cid, cpath = parse_115_target("https://115.com/storage/allfiles?cid=1234567890123456789")
    if not cid:
        cid = api.resolve_path_to_cid(cpath)

    # 列直接子项（OpenAPI fs_files_open）
    for item in api.list_dir_children(cid):
        print(item["is_dir"], item["id"], item["size"], item["sha1"], item["name"])

    # 递归平铺全部文件（自带 40 位 SHA-1、size、pickcode、parent_id）
    files, ancestors, total = api.list_files_flat(cid)
    if files:
        # 获取文件 302 下载直链（附带请求所需 headers，供播放器/去 CD2 服务使用）
        dl = api.get_download_url(files[0]["pickcode"])
        print("直链:", str(dl), "请求头:", dl.headers)
    print(f"共 {len(files)} 个文件 | {gate.summary_line()}")
finally:
    gate.close()
```

### 2. 低频导出整棵目录树并保存快照

```python
from api115 import create_client, P115TreeLoader, P115AccountLock

api, gate = create_client(rate=3.0, logger=print)
try:
    with P115AccountLock(api.user_id):
        loader = P115TreeLoader(api, logger=print)
        snap = loader.load_snapshot(scan_cid="1234567890123456789", load_out_index=False)
        snap.save("/tmp/my_tree.json.gz")
        print(f"目录 {len(snap.dirs)} | 文件 {len(snap.files)} | {gate.summary_line()}")
finally:
    gate.close()
```

离线加载快照：

```python
from api115 import P115TreeSnapshot

snap = P115TreeSnapshot.load("/tmp/my_tree.json.gz")
for f in snap.files[:5]:
    print(f["fid"], f["sha1"], f["size"], f["path"])
```

### 3. 幂等建目录、批量改名、批量移动、批量删除

```python
from api115 import create_client, P115AccountLock

api, gate = create_client(rate=3.0, call_log_path="/tmp/p115_calls.jsonl", logger=print)
try:
    with P115AccountLock(api.user_id):
        dst_cid = api.ensure_dir("电影/2026/某电影 (2026) {tmdb-12345}", pid="1234567890123456789")

        # 批量改名（>=5 自动走 Cookie 1,000/批，<5 走 OpenAPI；传 old_names 防扩展名截断）
        api.batch_rename(
            [("111111", "New.Name.2026.2160p.mkv")],
            old_names={"111111": "Old.Name.mkv"},
        )

        # 批量移动（OpenAPI fs_move_open 50,000/批，自动查重跳过同名冲突；
        # 传 fid_to_name 时按目录名比对，未传时自动回退 Cookie fs_move_check_conflict 查重）
        mv = api.batch_move(
            ["111111"],
            dst_cid,
            fid_to_name={"111111": "New.Name.2026.2160p.mkv"},
            check_conflict=True,
        )
        print("已移动:", mv["moved_fids"], "跳过冲突:", mv["skipped_conflicts"])

        # 批量删除（OpenAPI fs_delete_open 200/批防超时）
        api.batch_delete(["222222", "333333"])
finally:
    gate.close()
```

### 4. 无碰撞调度器（避免 115 同目录改名+移动产生重名）

```python
from api115 import FileMoveTask, compile_collision_free_schedule

tasks = [
    FileMoveTask(
        fid="1001",
        src_pid="10",
        src_dir_key="cid:10",
        src_rel_dir="raw",
        dst_dir_key="cid:20",
        dst_rel_dir="movies/Demo",
        old_name="a.mkv",
        final_name="b.mkv",
        size=1024,
        unit_idx=0,
    ),
]
sched = compile_collision_free_schedule(
    tasks,
    existing_names_by_dir={"cid:10": {"a.mkv"}, "cid:20": set()},
)
print("mkdirs:", sched.mkdirs)
print("P1 pre_renames:", sched.pre_renames)
print("P2 moves_by_dst:", sched.moves_by_dst)
print("P3 post_renames:", sched.post_renames)
```

---

## 内置 CLI 速查

```bash
# 扫码登录工作 Cookie / 续登母 Cookie
python3 -m api115 login
python3 -m api115 login --auth --app qipad

# 检查本地凭证状态（加 --mint-open 联网校验并自动签发/续期 OpenAPI）
python3 -m api115 whoami
python3 -m api115 whoami --mint-open

# 列目录（支持 CID / 115 链接 / 115:///路径 / /路径）
python3 -m api115 ls "https://115.com/storage/allfiles?cid=1234567890123456789"
python3 -m api115 ls /Media --dirs-only

# 平铺导出整棵目录树并保存快照
python3 -m api115 tree 1234567890123456789 --out /tmp/tree.json.gz

# 幂等创建多级目录
python3 -m api115 mkdir "电影/测试/子目录" --pid 1234567890123456789

# 逆向无损回滚某次操作日志
python3 -m api115 undo tidy_reports/ops_115_20261210_180000.jsonl
```

---

## 常用方法速查（`P115ApiClient`）

| 方法 | 说明 | 默认通道 |
|---|---|---|
| `resolve_path_to_cid(cloud_path)` | 按 115 路径查目录 CID（不建目录） | OpenAPI `fs_info_open` |
| `get_dir_ancestors(cid)` | 获取目录祖先链 `[(cid, name), ...]` | OpenAPI `fs_files_open` / `fs_info_open` |
| `list_dir_children(cid, dirs_only=False)` | 列举单目录直接子项 | OpenAPI `fs_files_open` |
| `list_files_flat(cid, type_filter=0)` | 平铺拉子树全部文件（含 SHA-1/大小/pickcode） | OpenAPI `fs_files_open` |
| `list_dirs_flat(root_cid)` | 平铺拉子树全部子目录（5,000/页） | **Cookie `download_folders_app`** |
| `seed_dir_cache(base_pid, rel_to_cid)` | 预填已知目录缓存（减少重复 mkdir） | 纯内存 |
| `ensure_dir(rel_path, pid="0")` | 幂等建目录返回叶子 CID | 单级 OpenAPI / 多级 **Cookie `fs_makedirs_app`** |
| `batch_rename(pairs, old_names=None)` | 安全批量改名（含扩展名防截断） | <5 OpenAPI / ≥5 **Cookie `fs_rename` (1,000/批)** |
| `batch_move(fids, dst_cid, ...)` | 串行防冲突批量移动（50,000/批） | OpenAPI `fs_move_open` |
| `batch_copy(fids, dst_cid, nodupli=1)` | 批量复制（50,000/批） | OpenAPI `fs_copy_open` |
| `batch_delete(fids, chunk_size=200)` | 串行批量删除（200/批防超时） | OpenAPI `fs_delete_open` |
| `search_files(keyword, cid="0")` | 目录子树关键词搜索 | OpenAPI `fs_search_open` |
| `get_user_info()` | 查询账号空间与会员信息 | OpenAPI `user_info_open` |
| `get_download_url(pickcode, user_agent=None)` | 获取 302 下载直链及必需请求头 | OpenAPI `download_url_open`（回退 Cookie M115 RSA） |
| `read_small_file(pickcode, max_bytes=65536)` | Range GET 读取小文件（如 NFO/字幕） | OpenAPI `download_url_open` |

---

## 注意事项

- **限速硬约束**：`P115Gate` 硬钳制最大 `3.0` 次/秒，即使传入更高数值也会自动压回 `3.0`；如需更保守可传 `rate=1.5` 或 `interval=0.5, gap_mode="end"`。
- **母 Cookie 安全与开关**：母 Cookie 与工作 Cookie **绝不能绑定同一个设备端（`--app`）**，否则会被 115 在 60 秒内互踢下线。调用 `create_client()` / `P115ApiClient()` 时，`auth_cookie_path=None`（默认）表示存在母 Cookie 文件则自动启用，传入 `auth_cookie_path=""` 或 `False` 可显式禁用续登。
- **文件权限**：敏感凭证写入时在 Linux/macOS (POSIX) 下强制 `0600` 权限原子替换；Windows 不支持 POSIX 模式位，请依托系统用户目录 ACL 保护凭证文件。
- **切勿提交凭证**：`.gitignore` 已默认屏蔽 `*cookie*.txt`、`*token*.json`、`.*.tmp.*` 与快照日志。
