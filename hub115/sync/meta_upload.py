# -*- coding: utf-8 -*-
"""
本地元数据回传 115：把 STRM 目录里新生成的 .nfo / 图片补传到 115 上对应的已有目录。

只补缺：不覆盖、不删除、不改名、不建目录。默认关闭。
状态放在数据库旁的 `<db>.metadata_upload.db`（不改 hub115.db 结构）：
  files      待传与已处理的本地文件
  dirs       目录 mtime 缓存（没变化的目录不再列举）
  downloaded 下载功能写下的文件（不传回去）
  holds      结果不明的上传，在核对等待期内不再提交（按目标目录 + 文件名）
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
import stat as stat_mod
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional

from api115 import BatchFatalError, BudgetExceededError, OssMultipartClient, compute_part_size, parse_115_target
from api115.ratelimit import risk_pause_path
from api115.utils import extract_file_ext

from ..core.config import HubConfig, MappingCfg, load_config
from ..core.db import connect, life_get_state, load_mapping_row
from ..core.locks import AccountLockBusyError, WriteLockBusyError, acquire_lock_with_wait, hub_write_lock
from ..core.naming import local_key
from ..rapid.quota import QuotaLedger, resolve_master_uid
from ..rapid.scanner import sanitize_115_name
from .planner import metadata_leaf
from .remote import SyncSession, _peek_cookie_uid, dir_parts_excluded, peek_tree_cache_meta

LogFn = Callable[[str], None]

HOLD_SECONDS = 1800  # 结果不明后至少等这么久再核对重传
BACKOFF_SECONDS = (1800, 3600, 7200, 21600)  # 第 5 次失败置 failed，直到本地文件变化
RUN_SECONDS = 120  # 单轮上传时长上限
LOCK_SLICE_SECONDS = 6  # 每持账号锁这么久就让出一次（面板写操作只等 8 秒）
LOCK_YIELD_SECONDS = 2  # 大于抢锁方的 1.5 秒轮询间隔
FULL_SCAN_SECONDS = 86400
DIR_DEFER_SECONDS = 3600
_PAGE = 200

_SCHEMA = """
CREATE TABLE IF NOT EXISTS files(
  mapping TEXT, rel TEXT, size INTEGER, mtime_ns INTEGER, state TEXT, since REAL,
  next_try REAL DEFAULT 0, attempts INTEGER DEFAULT 0, noted INTEGER DEFAULT 0, PRIMARY KEY(mapping, rel));
CREATE INDEX IF NOT EXISTS idx_files_state ON files(mapping, state);
CREATE TABLE IF NOT EXISTS dirs(mapping TEXT, rel TEXT, mtime_ns INTEGER, subdirs TEXT, PRIMARY KEY(mapping, rel));
CREATE TABLE IF NOT EXISTS downloaded(mapping TEXT, name_key TEXT, sha1 TEXT, PRIMARY KEY(mapping, name_key, sha1));
CREATE TABLE IF NOT EXISTS holds(cid TEXT, name_key TEXT, until REAL, PRIMARY KEY(cid, name_key));
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
"""


class _Abort(ValueError):
    """提交前守卫不通过（开关关闭、文件变化、风控停顿）：本次一定没有提交。"""


class _Quota(Exception):
    def __init__(self, until: int):
        super().__init__("115 24h 实体上传配额不足")
        self.until = until


def state_path(cfg: HubConfig) -> Path:
    return cfg.db_path.with_name(f"{cfg.db_path.name}.metadata_upload.db")


def _open_state(cfg: HubConfig, timeout: float = 30.0) -> sqlite3.Connection:
    path = state_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=timeout, isolation_level=None)
    conn.executescript(_SCHEMA)
    return conn


def _kv_get(st: sqlite3.Connection, key: str) -> str:
    row = st.execute("SELECT v FROM kv WHERE k = ?", (key,)).fetchone()
    return str(row[0]) if row else ""


def _kv_set(st: sqlite3.Connection, key: str, value: Any) -> None:
    st.execute("INSERT OR REPLACE INTO kv(k, v) VALUES (?, ?)", (key, str(value)))


def note_downloaded(cfg: HubConfig, mapping_cfg: MappingCfg, name: str, data: bytes) -> None:
    """下载功能落盘前记录来源。从未开启过回传的安装不建任何文件，行为与原来一致。"""
    active = bool(cfg.metadata_upload_exts(mapping_cfg))
    if not (active or state_path(cfg).is_file()):
        return
    try:
        st = _open_state(cfg, 30.0 if active else 0)  # 关着时不让下载等锁
        try:
            st.execute(
                "INSERT OR IGNORE INTO downloaded VALUES (?, ?, ?)",
                (mapping_cfg.name, local_key(name), hashlib.sha1(data).hexdigest().upper()),
            )
        finally:
            st.close()
    except (sqlite3.Error, OSError) as exc:
        if active:  # 记不下来就不落盘，下次同步再下载
            raise OSError(f"无法记录元数据下载来源: {exc}") from exc
        try:  # 回传关着时不能拖垮下载：留个标记，下次回传按首次启用处理
            _stale_path(cfg, mapping_cfg.name).touch()
        except OSError:
            pass


def _stale_path(cfg: HubConfig, mapping: str) -> Path:
    tag = hashlib.sha1(mapping.encode("utf-8")).hexdigest()[:12]
    return state_path(cfg).with_name(f"{state_path(cfg).name}.{tag}.stale")


def _risk_paused() -> bool:
    try:
        until = float(risk_pause_path().read_text(encoding="ascii"))
    except (OSError, ValueError):
        return False
    return time.time() < until <= time.time() + 86400


# ---------------------------------------------------------------- 本地扫描

def _eligible_name(name: str, exts: frozenset[str], cfg: HubConfig) -> bool:
    return (
        extract_file_ext(name).lower() in exts
        and not name.startswith(".")
        and not name.lower().endswith("-mediainfo.json")
        and not any(p.search(name) for p in cfg.filters.exclude_regex)
    )


def _utf8_ok(name: str) -> bool:
    try:
        name.encode("utf-8")
    except UnicodeError:
        return False
    return True


def _scan(st: sqlite3.Connection, cfg: HubConfig, mcfg: MappingCfg, exts: frozenset[str], since_ns: int, full: bool) -> None:
    """发现新增或变化的元数据文件。目录 mtime 未变时只 stat 目录本身。"""
    name, root = mcfg.name, str(mcfg.local_root)
    now = time.time()
    st.execute("BEGIN")
    if full:
        st.execute("DELETE FROM dirs WHERE mapping = ?", (name,))
    cache = {r[0]: (r[1], r[2]) for r in st.execute("SELECT rel, mtime_ns, subdirs FROM dirs WHERE mapping = ?", (name,))}
    known = {r[0]: (r[1], r[2]) for r in st.execute("SELECT rel, size, mtime_ns FROM files WHERE mapping = ?", (name,))}
    stack = [""]
    while stack:
        rel = stack.pop()
        path = os.path.join(root, rel) if rel else root
        try:
            dst = os.lstat(path) if rel else os.stat(path)
            if not stat_mod.S_ISDIR(dst.st_mode):
                continue
            hit = cache.get(rel)
            if hit and hit[0] == dst.st_mtime_ns:
                stack.extend(json.loads(hit[1]))
                continue
            subdirs: list[str] = []
            with os.scandir(path) as entries:
                for e in entries:
                    if e.name.startswith(".") or not _utf8_ok(e.name):
                        continue
                    child = f"{rel}/{e.name}" if rel else e.name
                    if e.is_dir(follow_symlinks=False):
                        if not dir_parts_excluded((e.name,), cfg):
                            subdirs.append(child)
                        continue
                    if not (_eligible_name(e.name, exts, cfg) and e.is_file(follow_symlinks=False)):
                        continue
                    fst = e.stat(follow_symlinks=False)
                    old = known.get(child)
                    if old is None:
                        if fst.st_mtime_ns > since_ns:
                            st.execute(
                                "INSERT INTO files(mapping, rel, size, mtime_ns, state, since) VALUES (?, ?, ?, ?, 'pending', ?)",
                                (name, child, fst.st_size, fst.st_mtime_ns, time.time()),
                            )
                    elif old != (fst.st_size, fst.st_mtime_ns):
                        st.execute(
                            "UPDATE files SET size = ?, mtime_ns = ?, state = 'pending', since = ?, attempts = 0 "
                            "WHERE mapping = ? AND rel = ?",
                            (fst.st_size, fst.st_mtime_ns, time.time(), name, child),
                        )
        except OSError:
            continue  # 读不了的目录不缓存，下轮再看
        # 刚改过的目录不缓存：同一时间戳内后续新增的文件会被漏掉
        if now - dst.st_mtime > 60:
            st.execute("INSERT OR REPLACE INTO dirs VALUES (?, ?, ?, ?)", (name, rel, dst.st_mtime_ns, json.dumps(subdirs)))
        else:
            st.execute("DELETE FROM dirs WHERE mapping = ? AND rel = ?", (name, rel))
        stack.extend(subdirs)
    st.execute("COMMIT")


# ---------------------------------------------------------------- 映射与目录身份

def _qualify(hub: sqlite3.Connection, cfg: HubConfig, mcfg: MappingCfg, uid: str) -> tuple[Any, str]:
    """只有“当前账号成功同步过、目录对应关系仍可信”的映射才允许回传。"""
    row = load_mapping_row(hub, mcfg.name)
    if row is None or not row.last_ok_at:
        return None, "尚未成功同步过"
    if row.life_flag in ("held", "cache_stale"):
        return None, "映射处于冻结或缓存过期状态"
    meta = peek_tree_cache_meta(cfg, mcfg.name, expected_uid=uid)  # uid 不符时返回 None
    life_uid = str(life_get_state(hub).get("uid") or "").strip()
    if not meta or meta["scan_cid"] != row.cloud_cid or (life_uid and life_uid != uid):
        return None, "缺少当前账号的目录树缓存"
    cid, path = parse_115_target(mcfg.cloud, min_cid_digits=1, allow_slash_path=True)
    cid = cid or ("" if path.strip("/") else "0")
    if os.path.normpath(row.local_root) != os.path.normpath(str(mcfg.local_root)) or (cid and cid != row.cloud_cid):
        return None, "配置的目录与上次同步时不同"
    if not os.path.isdir(mcfg.local_root) or _linked(mcfg.local_root):
        return None, "本地目录不存在，或路径中含符号链接"
    return row, ""


def _dir_chain(hub: sqlite3.Connection, mapping_id: int, root_cid: str, rel: str) -> Optional[list[tuple[str, str]]]:
    """本地相对目录 -> 从映射根往下的 [(cid, 云端名)]；115 上没有或尚未同步时返回 None。"""
    if not rel:
        return []
    query = "SELECT cid, parent_cid, name, local_rel FROM master_dirs WHERE mapping_id = ? AND "
    row = hub.execute(query + "local_key = ?", (mapping_id, local_key(rel))).fetchone()
    if row is None or row["local_rel"] != rel:
        return None
    chain: list[tuple[str, str]] = []
    while row is not None and len(chain) < 200:
        chain.append((str(row["cid"]), str(row["name"]).strip()))
        if str(row["parent_cid"]) == root_cid:
            return chain[::-1]
        row = hub.execute(query + "cid = ?", (mapping_id, row["parent_cid"])).fetchone()
    return None


def _list_verified(api: Any, cid: str, root_cid: str, chain: list[tuple[str, str]], cloud_path: str) -> Optional[list[dict]]:
    """列出目标目录；祖先链与同步记录不符（改名/移走）或列表不完整时返回 None。"""
    items: dict[str, dict] = {}
    offset = 0
    while True:
        page = api.list_dir_page(cid, offset=offset, limit=_PAGE, strict_count=True)
        nodes = [(str(n["cid"]), str(n["name"]).strip()) for n in page["path"]]
        if cid != "0" and (not nodes or nodes[-1][0] != cid):
            return None
        head: list[tuple[str, str]] = []
        if root_cid != "0":
            at = next((i for i, (c, _) in enumerate(nodes) if c == root_cid), -1)
            if at < 0:
                return None
            head, nodes = nodes[: at + 1], nodes[at + 1:]
        if nodes != chain or (cloud_path and [n for _, n in head] != [s.strip() for s in cloud_path.split("/")]):
            return None
        before = len(items)
        items.update((str(i["id"]), i) for i in page["items"])
        offset += len(page["items"])
        if len(items) == before or offset >= page["count"]:
            break
    return list(items.values()) if len(items) == page["count"] else None


def _cloud_names(items: list[dict], naming_mode: str) -> dict[str, set[str]]:
    """名字键 -> sha1 集合（目录记为空串）。云端名和它下载到本地后的名字都算已占用。"""
    out: dict[str, set[str]] = {}
    for it in items:
        keys = {local_key(it["name"])}
        if not it["is_dir"]:
            keys.add(local_key(metadata_leaf(it["name"], str(it["id"]), naming_mode)))
        for key in keys:
            out.setdefault(key, set()).add("" if it["is_dir"] else str(it["sha1"]).upper())
    return out


# ---------------------------------------------------------------- 读取与上传

def _identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _linked(root: Path) -> bool:
    """映射根或它的任一上级是符号链接（事后换成链接即可指向映射外）。"""
    path = Path(os.path.abspath(root))
    return any(os.path.islink(p) for p in (path, *path.parents))


def _lstat_inside(root: Path, rel: str) -> Optional[os.stat_result]:
    """仅当 rel 仍是映射根内的普通文件且路径上没有任何符号链接时返回其 lstat。"""
    parent_rel, _, name = rel.rpartition("/")
    real_root = os.path.realpath(root)
    expected = os.path.join(real_root, parent_rel) if parent_rel else real_root
    parent = os.path.join(str(root), parent_rel)
    try:
        if _linked(root) or os.path.realpath(parent) != expected:
            return None
        info = os.lstat(os.path.join(parent, name))
    except OSError:
        return None
    return info if stat_mod.S_ISREG(info.st_mode) else None


def _read_stable(root: Path, rel: str, max_bytes: int) -> Optional[tuple[bytes, tuple]]:
    """一次读入内存快照；读取期间文件有变化返回 None。之后只上传这份字节。"""
    info = _lstat_inside(root, rel)
    if info is None or not 0 < info.st_size <= max_bytes:
        return None
    try:
        fd = os.open(os.path.join(root, rel), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as fp:
            data = fp.read(max_bytes + 1)
            after = os.fstat(fp.fileno())
    except OSError:
        return None
    if _identity(after) != _identity(info) or len(data) != info.st_size:
        return None
    return data, _identity(info)


def _upload(
    api: Any, cfg: HubConfig, quota_db: sqlite3.Connection, guard: Callable[[], None], cid: str, name: str, data: bytes
) -> str:
    """秒传，不中再走 OSS 分片；只有拿到明确成功凭据才返回，否则抛异常。"""
    sha1 = hashlib.sha1(data).hexdigest().upper()

    def _range(spec: str) -> bytes:
        start, end = map(int, str(spec).split("-", 1))
        return data[start : end + 1]

    init = api.upload_init_full(
        filename=name, sha1=sha1, filesize=len(data), pid=cid,
        preid=hashlib.sha1(data[: 128 * 1024]).hexdigest().upper(), read_range_fn=_range, before_send=guard,
    )
    if init.get("reuse"):
        return "秒传"
    if int(init.get("status") or 0) != 1:
        raise RuntimeError(f"115 初始化上传失败 (status={init.get('status')}): {init.get('statusmsg') or ''}")

    bucket, key = str(init.get("bucket") or ""), str(init.get("object") or "")
    callback = dict(init.get("callback") or {})
    part_size = compute_part_size(len(data), cfg.backup.part_size_mb)
    uid = resolve_master_uid(cfg)
    ledger = QuotaLedger(daily_limit_bytes=cfg.backup.daily_limit_bytes, window_slack_min=cfg.backup.window_slack_min)
    reservation, until = ledger.reserve_file(
        quota_db, uid=uid, job_id=0, item_id=0, filesize=len(data), part_size=part_size
    )
    if reservation is None:
        raise _Quota(until)
    oss = None
    upload_id = ""

    def _before_put(size: int) -> None:
        guard()
        ok, defer = ledger.consume_part_before_put(quota_db, uid=uid, reservation_id=reservation, part_bytes=size)
        if not ok:
            raise _Quota(defer)

    try:
        oss = OssMultipartClient(lambda force: api.get_upload_token(force_refresh=force))
        upload_id = oss.initiate(bucket, key, enable_sha1=True, sequential=True)
        parts = []
        for number, start in enumerate(range(0, len(data), part_size), 1):
            chunk = data[start : start + part_size]
            etag = oss.upload_part(
                bucket, key, upload_id, number, chunk,
                md5_b64=base64.b64encode(hashlib.md5(chunk).digest()).decode("ascii"), before_send=_before_put,
            )
            parts.append((number, etag))
        guard()  # complete 是唯一提交点
        done = oss.complete(
            bucket, key, upload_id, parts,
            callback=str(callback.get("callback") or ""), callback_var=str(callback.get("callback_var") or ""),
            max_retries=1,
        )
        if not (done.get("file_id") or done.get("pickcode")):
            raise RuntimeError("OSS 返回成功但 115 回调未确认登记")
        upload_id = ""
        return "上传"
    finally:
        if oss is not None:
            if upload_id:
                try:
                    oss.abort(bucket, key, upload_id)
                except Exception:
                    pass
            oss.close()
        ledger.release_reservation(quota_db, reservation)


# ---------------------------------------------------------------- 单轮

class _Run:
    def __init__(self, cfg: HubConfig, st: sqlite3.Connection, hub: sqlite3.Connection, logger: Optional[LogFn]):
        self.cfg, self.st, self.hub = cfg, st, hub
        self.log = logger or (lambda _msg: None)
        self.stats = {"秒传": 0, "上传": 0, "云端已有": 0, "同名不同内容": 0, "失败": 0, "目录顺延": 0}
        self.attempts = 0
        self.listed = 0
        self.stop = False
        self.uid = ""
        self.config_id: tuple = ()

    def unchanged(self) -> bool:
        """配置文件一改就结束本轮（关闭、改目标、收紧白名单等都算），下轮按新配置重新核对。"""
        try:
            return _identity(os.stat(self.cfg.config_path)) == self.config_id
        except OSError:
            return False

    def set(self, mapping: str, rel: str, **fields: Any) -> None:
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.st.execute(f"UPDATE files SET {cols} WHERE mapping = ? AND rel = ?", (*fields.values(), mapping, rel))

    def finish(self, mcfg: MappingCfg, rel: str, same: bool, noted: int) -> None:
        if same:
            self.stats["云端已有"] += 1
            self.set(mcfg.name, rel, state="done")
            return
        if not noted:
            self.stats["同名不同内容"] += 1
            self.log(f"[hub115-upload] 115 上已有同名但内容不同，保留云端不覆盖: {mcfg.name}/{rel}")
        self.set(mcfg.name, rel, state="conflict", noted=1)

    def held(self, cid: str, key: str) -> bool:
        query = "SELECT 1 FROM holds WHERE cid = ? AND name_key = ? AND until > ?"
        return self.st.execute(query, (cid, key, time.time())).fetchone() is not None

    def candidates(self, mcfg: MappingCfg, cid: str, rows: list) -> list[tuple[str, int, int, int]]:
        """过滤出现在就能处理的文件（不发任何 115 请求）。"""
        out = []
        now = time.time()
        for rel, size, mtime_ns, noted in rows:
            name = rel.rpartition("/")[2]
            info = _lstat_inside(mcfg.local_root, rel)
            if info is None:
                self.st.execute("DELETE FROM files WHERE mapping = ? AND rel = ?", (mcfg.name, rel))
                continue
            if (info.st_size, info.st_mtime_ns) != (size, mtime_ns):
                self.set(mcfg.name, rel, size=info.st_size, mtime_ns=info.st_mtime_ns, since=time.time(), attempts=0)
                continue
            if (
                not 0 < info.st_size <= self.cfg.metadata.upload_max_size_bytes
                or not _eligible_name(name, self.cfg.metadata_upload_exts(mcfg), self.cfg)
                or dir_parts_excluded(rel.split("/")[:-1], self.cfg)
                # 只传名字能原样往返的文件，否则下载侧会在本地再生成一个改过名的副本
                or sanitize_115_name(name) != name
                or metadata_leaf(name, "000000", self.cfg.safety.naming_mode) != name
                or self.held(cid, local_key(name))
            ):
                continue
            key = (mcfg.name, local_key(name))
            if self.st.execute("SELECT 1 FROM downloaded WHERE mapping = ? AND name_key = ?", key).fetchone():
                snap = _read_stable(mcfg.local_root, rel, self.cfg.metadata.upload_max_size_bytes)
                if snap and self.st.execute(
                    "SELECT 1 FROM downloaded WHERE mapping = ? AND name_key = ? AND sha1 = ?",
                    (*key, hashlib.sha1(snap[0]).hexdigest().upper()),
                ).fetchone():
                    self.set(mcfg.name, rel, state="done")
                    continue
            out.append((rel, noted, size, mtime_ns))
        return out

    def directory(self, api: Any, quota_db: sqlite3.Connection, job: dict, deadline: float) -> list:
        """核对并上传一个目录；到了让锁时间则返回还没处理的行。"""
        mcfg, cid, rows = job["mcfg"], job["cid"], job["rows"]

        def _defer(why: str) -> None:
            self.stats["目录顺延"] += 1
            for rel, *_ in rows:
                self.set(mcfg.name, rel, next_try=time.time() + DIR_DEFER_SECONDS)
            self.log(f"[hub115-upload] 目录顺延 {mcfg.name}/{job['rel']}: {why}")

        # 持 W 后重新确认目录对应关系：缓存同步不持账号锁，可能刚移动过目录
        chain = _dir_chain(self.hub, job["row"].id, job["row"].cloud_cid, job["rel"])
        if chain != job["chain"] or not self.unchanged():
            return []
        _, cloud_path = parse_115_target(mcfg.cloud, min_cid_digits=1, allow_slash_path=True)
        self.listed += 1
        try:
            items = _list_verified(api, cid, job["row"].cloud_cid, chain, cloud_path.strip("/"))
        except (BatchFatalError, BudgetExceededError):
            raise
        except Exception as exc:
            if _risk_paused():
                self.stop = True
                return []
            _defer(f"{type(exc).__name__}: {exc}")
            return []
        if items is None:
            _defer("115 目录已改名、移走或列表不完整")
            return []
        names = _cloud_names(items, self.cfg.safety.naming_mode)
        tried: set[str] = set()
        limit = self.cfg.metadata.upload_max_files_per_run
        for index, (rel, noted, size, mtime_ns) in enumerate(rows):
            name = rel.rpartition("/")[2]
            key = local_key(name)
            if self.stop or self.attempts >= limit or not self.unchanged():
                break
            if index and time.monotonic() > deadline:  # 至少处理一个，避免反复列目录却没有进展
                return rows[index:]
            if key in tried or self.held(cid, key):  # 已提交过同名（大小写 / NFC 撞名），含让锁前那一段
                continue
            snap = _read_stable(mcfg.local_root, rel, self.cfg.metadata.upload_max_size_bytes)
            if snap is None or (snap[1][2], snap[1][3]) != (size, mtime_ns):
                continue  # 排队后又变了：下轮重新计稳定时间
            data, ident = snap
            if key in names:
                self.finish(mcfg, rel, hashlib.sha1(data).hexdigest().upper() in names[key], noted)
                continue
            tried.add(key)
            self.one(api, quota_db, mcfg, cid, rel, data, ident)
        return []

    def one(self, api: Any, quota_db: sqlite3.Connection, mcfg: MappingCfg, cid: str, rel: str, data: bytes, ident: tuple) -> None:
        name = rel.rpartition("/")[2]
        hold = (cid, local_key(name))

        def guard() -> None:
            info = _lstat_inside(mcfg.local_root, rel)
            if info is None or _identity(info) != ident or _risk_paused() or not self.unchanged():
                raise _Abort()

        def release() -> None:
            self.st.execute("DELETE FROM holds WHERE cid = ? AND name_key = ?", hold)

        attempts = self.st.execute("SELECT attempts FROM files WHERE mapping = ? AND rel = ?", (mcfg.name, rel)).fetchone()[0]
        self.st.execute("INSERT OR REPLACE INTO holds VALUES (?, ?, ?)", (*hold, time.time() + HOLD_SECONDS))
        self.set(mcfg.name, rel, state="uploading")
        self.attempts += 1
        try:
            via = _upload(api, self.cfg, quota_db, guard, cid, name, data)
        except _Abort:
            release()
            self.set(mcfg.name, rel, state="pending")
        except _Quota as exc:
            release()
            self.set(mcfg.name, rel, state="pending")
            _kv_set(self.st, f"quota_until:{resolve_master_uid(self.cfg)}", exc.until)
            self.log("[hub115-upload] 24h 实体上传配额不足，到点后再试")
            self.stop = True
        except (BatchFatalError, BudgetExceededError):
            self.set(mcfg.name, rel, state="pending")
            raise
        except Exception as exc:  # 结果不明：保留 hold，下次先列目录核对
            if _risk_paused():
                self.set(mcfg.name, rel, state="pending")
                self.stop = True
                return
            attempts += 1
            self.stats["失败"] += 1
            if attempts > len(BACKOFF_SECONDS):
                self.set(mcfg.name, rel, state="failed", attempts=attempts)
            else:
                self.set(mcfg.name, rel, state="pending", attempts=attempts,
                         next_try=time.time() + BACKOFF_SECONDS[attempts - 1])
            self.log(f"[hub115-upload] 上传失败（第 {attempts} 次）{mcfg.name}/{rel}: {type(exc).__name__}: {exc}"[:300])
        else:
            release()
            self.stats[via] += 1
            self.set(mcfg.name, rel, state="done", attempts=0)
            self.log(f"[hub115-upload] {via} {mcfg.name}/{rel}")

    def prepare(self, uid: str) -> list[dict]:
        """扫描本地并整理出按目标目录分组的待办；不发任何 115 请求。"""
        cfg, st = self.cfg, self.st
        jobs: list[dict] = []
        st.execute("UPDATE files SET state = 'pending' WHERE state = 'uploading'")  # 上次中断：靠 hold 与核对
        st.execute("DELETE FROM holds WHERE until <= ?", (time.time(),))
        for mcfg in cfg.mappings:
            exts = cfg.metadata_upload_exts(mcfg)
            if not exts:
                continue
            row, why = _qualify(self.hub, cfg, mcfg, uid)
            if row is None:
                self.log(f"[hub115-upload] 跳过映射 {mcfg.name}: {why}（请先全量同步一次）")
                continue
            name = mcfg.name
            identity = f"{uid}|{row.cloud_cid}|{mcfg.local_root}"
            stale = _stale_path(cfg, name)  # 关闭期间有下载来源没记上：按首次启用处理
            if stale.is_file() or _kv_get(st, f"id:{name}") != identity:
                for table in ("files", "dirs"):
                    st.execute(f"DELETE FROM {table} WHERE mapping = ?", (name,))
                st.execute("DELETE FROM kv WHERE k IN (?, ?)", (f"sig:{name}", f"full:{name}"))
                _kv_set(st, f"id:{name}", identity)
                _kv_set(st, f"since:{name}", min(time.time_ns(), os.stat(cfg.config_path).st_mtime_ns))
                stale.unlink(missing_ok=True)
                self.log(f"[hub115-upload] {name}: 首次启用" + ("，补传本地已有文件" if cfg.metadata.upload_existing else "，之前已有的文件不回传"))
            since_ns = 0 if cfg.metadata.upload_existing else int(_kv_get(st, f"since:{name}"))
            # 关掉补传存量后，撤掉还没传的旧文件
            st.execute("DELETE FROM files WHERE mapping = ? AND state = 'pending' AND mtime_ns <= ?", (name, since_ns))
            sig = json.dumps([sorted(exts), since_ns, sorted(cfg.filters.exclude_dir_names),
                              [p.pattern for p in cfg.filters.exclude_regex]])
            full = _kv_get(st, f"sig:{name}") != sig or time.time() - float(_kv_get(st, f"full:{name}") or 0) > FULL_SCAN_SECONDS
            _scan(st, cfg, mcfg, exts, since_ns, full)
            if full:
                _kv_set(st, f"sig:{name}", sig)
                _kv_set(st, f"full:{name}", time.time())

            now = time.time()
            pending = st.execute(
                "SELECT rel, size, mtime_ns, noted FROM files WHERE mapping = ? AND state = 'pending' "
                "AND since <= ? AND next_try <= ? ORDER BY mtime_ns DESC",
                (name, now - cfg.metadata.upload_stable_seconds, now),
            ).fetchall()
            if not pending:
                continue
            by_dir: dict[str, list] = {}
            for item in pending:
                by_dir.setdefault(item[0].rpartition("/")[0], []).append(item)
            found = 0
            for rel, group in by_dir.items():  # 按最新文件排序，凑够一轮的量就停
                if found >= cfg.metadata.upload_max_files_per_run:
                    break
                chain = _dir_chain(self.hub, row.id, row.cloud_cid, rel)
                if chain is None:
                    continue  # 115 上没有这个目录（或尚未同步）：不建目录，留待以后
                cid = chain[-1][0] if chain else row.cloud_cid
                ready = self.candidates(mcfg, cid, group)
                if ready:
                    found += 1
                    jobs.append({"mcfg": mcfg, "row": row, "rel": rel, "chain": chain, "cid": cid,
                                 "rows": ready, "newest": group[0][2]})
        jobs.sort(key=lambda j: -j["newest"])  # 新刮削的不被存量堵住
        return jobs

    def upload_all(self, jobs: list[dict]) -> None:
        cfg = self.cfg
        quota_db = connect(cfg.db_path)
        try:
            with SyncSession(cfg, enable_call_log=True, wait_seconds=0, logger=self.log) as sess:
                sess.api.retries = 1  # 客户端内部不自动重发：风控或超时后由本模块下一轮先核对
                deadline = time.monotonic() + RUN_SECONDS
                slice_end = time.monotonic() + LOCK_SLICE_SECONDS
                queue = jobs[::-1]
                while queue and not (self.stop or _risk_paused() or time.monotonic() > deadline
                                     or max(self.attempts, self.listed) >= cfg.metadata.upload_max_files_per_run):
                    if time.monotonic() >= slice_end:
                        sess.yield_lock(LOCK_YIELD_SECONDS)
                        slice_end = time.monotonic() + LOCK_SLICE_SECONDS
                    # 资格按本轮开头的账号核对过；扫描或让锁期间换了账号、触发了风控就停
                    if {str(sess.api.user_id), _peek_cookie_uid(cfg.account.cookie_path)} != {self.uid} or _risk_paused():
                        break
                    job = queue.pop()
                    with hub_write_lock(cfg, wait_seconds=0):
                        rest = self.directory(sess.api, quota_db, job, min(deadline, slice_end))
                    if rest:
                        queue.append({**job, "rows": rest})
        finally:
            quota_db.close()


def run_meta_upload(cfg: HubConfig, *, logger: Optional[LogFn] = None) -> dict[str, int]:
    """扫描一轮并回传。未开启时不创建任何文件。另一实例在跑时抛 AccountLockBusyError。"""
    if not any(cfg.metadata_upload_exts(m) for m in cfg.mappings):
        if logger:
            logger("[hub115-upload] 元数据回传未开启")
        return {}
    config_id = _identity(os.stat(cfg.config_path))  # 先记版本再读，读到的配置不会比记录的旧
    cfg = load_config(cfg.config_path)
    cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
    single = acquire_lock_with_wait("hub115-meta-upload", lock_dir=cfg.db_path.parent, label="元数据回传锁")
    try:
        uid = _peek_cookie_uid(cfg.account.cookie_path)
        if uid == "default" or not cfg.db_path.is_file():
            if logger:
                logger("[hub115-upload] 缺少可用的 115 Cookie 或数据库（请先完成登录和全量同步）")
            return {}
        st = _open_state(cfg)
        hub = connect(cfg.db_path, readonly=True)
        try:
            run = _Run(cfg, st, hub, logger)
            run.uid, run.config_id = uid, config_id
            jobs = run.prepare(uid)
            quota_until = float(_kv_get(st, f"quota_until:{resolve_master_uid(cfg)}") or 0)
            if jobs and time.time() >= quota_until and not _risk_paused():
                try:
                    run.upload_all(jobs)
                except (AccountLockBusyError, WriteLockBusyError):
                    run.log("[hub115-upload] 账号或本地写锁忙，本轮跳过")
                except BudgetExceededError as exc:
                    run.log(f"[hub115-upload] 本轮 API 预算用尽: {exc}")
            if any(run.stats.values()):
                run.log("[hub115-upload] " + " · ".join(f"{k} {v}" for k, v in run.stats.items() if v))
            return run.stats
        finally:
            hub.close()
            st.close()
    finally:
        single.__exit__(None, None, None)


__all__ = ["run_meta_upload", "note_downloaded", "state_path"]
