# -*- coding: utf-8 -*-
"""
云盘文件面板核心服务（DriveService）：
  - 读写双常驻客户端：read_api（浏览/搜索/选目录）与 write_api（改名/移动/删除）各自独立 gate.lock，
    避免大批量删除阻塞同进程浏览；两者共享同一 uid 跨进程限速槽（rate 与系统配置一致，不拖慢 302 播放）；
  - 背压守卫：读写各自独立串行执行，等待排队超过 6 个直接抛出 DriveBusyError (429)；
  - 锁策略：只读浏览/搜索不加锁；涉及已启用 Emby 受控目录的写操作先持账号锁 A（等 8s，冲突返 409），
    云端写完立刻落 fs_ops 持久台账并释放 A，再唤醒 drive-apply 子进程持 W 锁做本地 STRM 实时联动；
  - 移动采用 check_conflict=True 且不传 fid_to_name（走 1 次 check_move_conflicts，绝不翻完万级目标目录）。
"""

from __future__ import annotations

import json
import re
import secrets
import threading
import time
from pathlib import Path
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from typing import Any, Iterator, Optional

from api115 import (
    BatchFatalError,
    P115ApiClient,
    P115Gate,
    PartialBatchError,
    create_client,
)
from api115.errors import CookieUnconfirmedError, HttpApiError
from api115.utils import RISK_PAT

from ..core.config import HubConfig
from ..core.db import connect, fs_ops_add, fs_ops_get, lookup_master_owners
from ..core.locks import AccountLockBusyError, acquire_lock_with_wait
from ..sync.remote import _peek_cookie_uid
from .cache import ItemRegistry, PageCache
from .emby_index import EmbyLocalIndex
from .filetypes import FileFilter
from .policy import DirCachePolicyStore
from .recycle import RecycleMixin
from .starindex import StarIndex
from .subtree import P115SubtreeCache, P115SubtreeSnapshot
from .scope import (
    check_protected_node,
    decorate_page_items,
    load_mapping_scopes,
    preview_delete_impact,
    resolve_dir_scope,
)

LogFn = Callable[[str], None]

_CID_RE = re.compile(r"^\d{1,20}$", re.ASCII)
_MAX_BATCH_FIDS = 5000
_MAX_WAITERS = 6

# 缓存根治（波次 1）：写后对账参数
_RECON_DEFAULT_DELAY = 4.0        # 写后延迟 3~5 秒再对账，规避 115 列表最终一致性延迟
_RECON_MAX_DIRTY_DIRS = 300       # 单树待对账目录超过该值降级为「后台全量重建 + 期间继续用旧树服务」
_RECON_MAX_GRAFT_FILES = 20_000   # 单次对账定点嫁接累计文件超过该值同样降级为后台全量重建
_RECON_MAX_ROUNDS = 6
_RECON_CALL_SLEEP = 0.2           # 对账逐目录列举之间的温和节流
_PERSIST_DEBOUNCE_SEC = 3.0       # 修补落盘防抖合并写入（避免单作品修正连写 10 次 4MB 快照）
_PERSIST_DEBOUNCE_MAX_SEC = 10.0
_RECON_GRAFT_MAX_DIRS = 50_000


class DriveError(RuntimeError):
    status: int = 400
    extra: dict[str, Any]

    def __init__(self, msg: str, *, status: int = 400, extra: Optional[dict[str, Any]] = None):
        super().__init__(msg)
        self.status = int(status)
        self.extra = dict(extra or {})


class DriveBusyError(DriveError):
    def __init__(self, msg: str = "请求过于频繁，请稍候重试", *, cooldown: int = 0):
        super().__init__(msg, status=429, extra={"cooldown": int(cooldown)} if cooldown else {})


class DriveConflictError(DriveError):
    def __init__(self, msg: str):
        super().__init__(msg, status=409)


class DriveForbiddenError(DriveError):
    def __init__(self, msg: str):
        super().__init__(msg, status=403)


class DriveNotFoundError(DriveError):
    def __init__(self, msg: str = "目标目录在云端已不存在"):
        super().__init__(msg, status=404)


def _validate_cid(raw: Any, *, field: str = "cid", allow_root: bool = True) -> str:
    s = str(raw if raw is not None else "").strip()
    if not s:
        if allow_root:
            return "0"
        raise DriveError(f"缺少 {field}", status=400)
    if not _CID_RE.match(s):
        raise DriveError(f"非法的 {field}: {s!r}", status=400)
    s = str(int(s))
    if not allow_root and s == "0":
        raise DriveError(f"{field} 不能为根目录 0", status=400)
    return s


def _validate_fids(raw_fids: Any) -> list[str]:
    if not isinstance(raw_fids, list) or not raw_fids:
        raise DriveError("请选择至少一个文件或文件夹", status=400)
    if len(raw_fids) > _MAX_BATCH_FIDS:
        raise DriveError(f"单次批量操作最多支持 {_MAX_BATCH_FIDS} 项", status=400)
    out: list[str] = []
    seen: set[str] = set()
    for x in raw_fids:
        s = _validate_cid(x, field="fid", allow_root=False)
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _validate_new_name(raw: Any) -> str:
    name = str(raw or "")
    if not name.strip():
        raise DriveError("新名称不能为空", status=400)
    if len(name) > 255:
        raise DriveError("名称长度不能超过 255 字符", status=400)
    if any(ch in name for ch in ("/", "\\", "\x00", "\r", "\n")):
        raise DriveError("名称不能包含斜杠或控制字符", status=400)
    if name.strip() in (".", ".."):
        raise DriveError("名称不能为 '.' 或 '..'", status=400)
    return name


class _LaneGate:
    """单通道串行 + 最大排队背压守卫（排队超限直接抛 429）。"""

    def __init__(self, max_waiters: int = _MAX_WAITERS):
        self._max_waiters = max(1, int(max_waiters))
        self._cnt_lock = threading.Lock()
        self._waiters = 0
        self._exec_lock = threading.Lock()

    @contextmanager
    def acquire(self) -> Iterator[None]:
        with self._cnt_lock:
            if self._waiters >= self._max_waiters:
                raise DriveBusyError("云盘请求排队过多，请稍候片刻再试")
            self._waiters += 1
        try:
            with self._exec_lock:
                yield
        finally:
            with self._cnt_lock:
                self._waiters -= 1


class DriveService(RecycleMixin):
    """115 云盘文件浏览、搜索、回收站与安全写操作服务。"""

    def __init__(
        self,
        cfg_getter: Callable[[], HubConfig],
        *,
        logger: Optional[LogFn] = None,
        on_local_op_queued: Optional[Callable[[], None]] = None,
        policy_store: Optional[DirCachePolicyStore] = None,
        provider: str = "115",
        account_id: int = 0,
        account_label: str = "115 网盘",
        account_cfg_getter: Optional[Callable[[], dict[str, Any]]] = None,
    ):
        self._cfg_getter = cfg_getter
        self._logger = logger
        self._on_local_op_queued = on_local_op_queued
        self._provider = str(provider or "115").strip() or "115"
        self._page_provider = f"{self._provider}_page"
        self._account_id = int(account_id or 0)
        self._is_master = self._account_id == 0
        self._account_label = str(account_label or "115 网盘").strip() or "115 网盘"
        self._account_cfg_getter = account_cfg_getter
        self.policies = policy_store if policy_store is not None else DirCachePolicyStore(cfg_getter)

        self._client_lock = threading.Lock()
        self._read_api: Optional[P115ApiClient] = None
        self._read_gate: Optional[P115Gate] = None
        self._meta_api: Optional[P115ApiClient] = None
        self._meta_gate: Optional[P115Gate] = None
        self._write_api: Optional[P115ApiClient] = None
        self._write_gate: Optional[P115Gate] = None

        self._read_lane = _LaneGate(max_waiters=_MAX_WAITERS)
        self._meta_lane = _LaneGate(max_waiters=8)
        self._write_lane = _LaneGate(max_waiters=_MAX_WAITERS)
        # 写操作与手动刷新均会精准失效；与默认策略 15 分钟（900s）对齐，大幅减少超大容器重复翻页
        self.cache = PageCache(max_entries=240, list_ttl=900.0, search_ttl=20.0)
        self.registry = ItemRegistry(max_items=20000, max_paths=2000)
        self.star_index = StarIndex(cfg_getter, provider=self._provider, logger=self._logger)
        self._star_warm_lock = threading.Lock()
        self._star_warm_timer: Optional[threading.Timer] = None
        self._star_warm_thread: Optional[threading.Thread] = None
        # 非根目录子文件夹按需内存子树缓存（15 分钟 TTL，<=2.5 万文件自动平铺成树，0ms 瞬开 + 文件夹大小）
        self.subtree_cache = P115SubtreeCache(
            ttl=900.0,
            max_subtrees=8,
            max_files=25000,
            max_dirs=15000,
            logger=self._logger,
        )
        # Emby 映射库零 API 本地 SQLite 索引直读（1.82 PB 大库毫秒秒开，手动刷新时短暂回源云端）
        self.emby_index = EmbyLocalIndex()
        self._bypass_lock = threading.Lock()
        self._live_bypass: dict[str, float] = {}
        # 轻量目录统计缓存：cid -> (stat_dict, wall_ts, ttl_sec)；自动持久化到 _dir_stats_115.json，重启服务依然瞬间回显大小
        self._stat_lock = threading.Lock()
        self._dir_stats: OrderedDict[str, tuple[dict[str, Any], float, float]] = OrderedDict()
        self._stats_loaded = False
        # 115 浏览器一次性下载令牌与速率窗口（10 次/分钟）
        self._dl_lock = threading.Lock()
        self._dl_tokens: dict[str, dict[str, Any]] = {}
        self._dl_hits: deque[float] = deque()
        self._init_recycle_state()

        # ---------- 缓存根治（波次 1）
        if hasattr(self.policies, "set_logger"):
            self.policies.set_logger(self._logger)
        self._cache_uid: Optional[str] = None  # 当前内存缓存所属 115 uid（uid 未变时 reset 只重建客户端）
        self._busy_fn: Optional[Callable[[], bool]] = None  # 外部云端写入感知（整理/合并执行中）
        # 磁盘树装载 single-flight：root_cid -> Event
        self._disk_load_lock = threading.Lock()
        self._disk_loading: dict[str, threading.Event] = {}
        # 修补落盘防抖：root_cid -> [tree, due_mono, first_mono]
        self._persist_cv = threading.Condition()
        self._persist_pending: dict[str, list[Any]] = {}
        self._persist_thread: Optional[threading.Thread] = None
        # 单线程限速后台对账队列：root_cid -> task
        self._recon_cv = threading.Condition()
        self._recon_tasks: dict[str, dict[str, Any]] = {}
        self._recon_thread: Optional[threading.Thread] = None
        self._recon_running_root = ""
        # 整理/合并作业运行中由本服务新增的脏标记：job_key -> {root_cid: {cid,...}}
        self._job_marks_lock = threading.Lock()
        self._job_marks: dict[str, dict[str, set[str]]] = {}
        self._closing = threading.Event()
        self._idx_warm_thread: Optional[threading.Thread] = None
        # 启动后台预热磁盘快照轻量索引（仅主账号实例启动一次，避免多个实例重复扫描）
        if self._is_master and hasattr(self.policies, "ensure_index_loaded"):
            try:
                t_idx = threading.Thread(
                    target=self.policies.ensure_index_loaded, name="hub115-dircache-idx", daemon=True
                )
                self._idx_warm_thread = t_idx
                t_idx.start()
            except Exception:
                self._idx_warm_thread = None

    def _account_cfg(self) -> dict[str, Any]:
        if self._account_cfg_getter is not None:
            return dict(self._account_cfg_getter())
        acc = self._cfg_getter().account
        return {
            "cookie_path": acc.cookie_path,
            "auth_cookie_path": acc.auth_cookie_path,
            "open_token_path": acc.open_token_path,
            "open_app_id": acc.open_app_id,
            "cookie_only": acc.cookie_only,
            "rate": acc.rate,
        }

    def _load_scopes(self, conn: Any, cfg: HubConfig) -> list[Any]:
        if not self._is_master:
            return []
        return load_mapping_scopes(conn, cfg)

    def _log(self, msg: str) -> None:
        if self._logger:
            self._logger(msg)

    def set_external_busy_fn(self, fn: Optional[Callable[[], bool]]) -> None:
        """注入外部云端写入感知（如 tidy_runner.is_cloud_writing）：作业期间暂停新建树与对账，结束后自动继续。"""
        self._busy_fn = fn
        self.subtree_cache.set_busy_fn(fn)

    def _is_external_busy(self) -> bool:
        fn = self._busy_fn
        if fn is None:
            return False
        try:
            return bool(fn())
        except Exception:
            return False

    def reset_clients_only(self) -> None:
        """仅关闭并重建 115 读/元/写三通道客户端（Cookie/Token 刷新后生效），保留全部内存与磁盘缓存。"""
        with self._client_lock:
            for g in (self._read_gate, self._meta_gate, self._write_gate):
                if g is not None:
                    try:
                        g.close()
                    except Exception:
                        pass
            self._read_api = None
            self._read_gate = None
            self._meta_api = None
            self._meta_gate = None
            self._write_api = None
            self._write_gate = None

    def reset(self, *, uid: Optional[str] = None, keep_cache_if_same_uid: bool = True) -> None:
        """
        主账号 Cookie 变更或重新验证时调用：
          - 传入 uid 且与当前缓存所属 uid 相同（或此前尚未记录）：仅重建客户端，内存树 / 注册表 / 目录大小全部保留；
          - uid 变化或未提供 uid：关闭客户端并清空全部内存缓存（磁盘快照不删）。
        """
        uid_s = str(uid or "").strip()
        if uid_s and keep_cache_if_same_uid and (self._cache_uid is None or self._cache_uid == uid_s):
            self._cache_uid = uid_s
            self.reset_clients_only()
            return
        uid_changed = bool(uid_s and self._cache_uid and self._cache_uid != uid_s)
        if uid_changed:
            self._log(f"[hub115-cache] 主账号 uid 已变化，清空全部内存缓存（磁盘快照保留）")
        self.flush_pending_persists()
        self.reset_clients_only()
        self._cache_uid = uid_s or None
        with self._recon_cv:
            self._recon_tasks.clear()
        self.cache.clear()
        self.registry.clear()
        with self._star_warm_lock:
            sw_tm = self._star_warm_timer
            self._star_warm_timer = None
        if sw_tm is not None:
            try:
                sw_tm.cancel()
            except Exception:
                pass
        self.star_index.reset(delete_disk=uid_changed)
        self.subtree_cache.clear()
        self.emby_index.invalidate()
        with self._bypass_lock:
            self._live_bypass.clear()
        with self._stat_lock:
            self._dir_stats.clear()
            self._stats_loaded = False

    def _ensure_dir_stats_loaded_locked(self) -> None:
        if self._stats_loaded:
            return
        self._stats_loaded = True
        now = time.time()
        for cid_k, rec in self.policies.load_dir_stats_index(self._provider).items():
            ttl_v = max(0.0, float(rec.get("ttl") or 0.0))
            ts_v = float(rec.get("saved_at") or now)
            if ttl_v > 0.0 and (now - ts_v) > ttl_v:
                continue
            self._dir_stats[cid_k] = (
                {
                    "size": max(0, int(rec.get("size") or 0)),
                    "file_count": max(0, int(rec.get("file_count") or 0)),
                    "folder_count": max(0, int(rec.get("folder_count") or 0)),
                    "size_ready": True,
                },
                ts_v,
                ttl_v,
            )

    def _flush_dir_stats_disk(self) -> None:
        with self._stat_lock:
            snap = {
                k: {
                    "size": v[0]["size"],
                    "file_count": v[0]["file_count"],
                    "folder_count": v[0]["folder_count"],
                    "saved_at": v[1],
                    "ttl": v[2],
                }
                for k, v in self._dir_stats.items()
            }
        self.policies.save_dir_stats_index(self._provider, snap)

    def _remember_dir_stat(
        self,
        cid: str,
        *,
        size: int,
        file_count: int,
        folder_count: int,
        ttl: float = 900.0,
    ) -> None:
        cid_s = str(cid or "").strip()
        if not cid_s or cid_s == "0":
            return
        st = {
            "size": max(0, int(size or 0)),
            "file_count": max(0, int(file_count or 0)),
            "folder_count": max(0, int(folder_count or 0)),
            "size_ready": True,
        }
        with self._stat_lock:
            self._ensure_dir_stats_loaded_locked()
            self._dir_stats[cid_s] = (st, time.time(), max(0.0, float(ttl)))
            self._dir_stats.move_to_end(cid_s)
            while len(self._dir_stats) > 2000:
                self._dir_stats.popitem(last=False)
        self._flush_dir_stats_disk()

    def _get_dir_stat(self, cid: str) -> Optional[dict[str, Any]]:
        cid_s = str(cid or "").strip()
        if not cid_s or cid_s == "0":
            return None
        now = time.time()
        with self._stat_lock:
            self._ensure_dir_stats_loaded_locked()
            hit = self._dir_stats.get(cid_s)
            if hit is None:
                return None
            st, ts, ttl = hit
            if ttl > 0.0 and (now - ts) > ttl:
                self._dir_stats.pop(cid_s, None)
                return None
            self._dir_stats.move_to_end(cid_s)
            return dict(st)

    def _forget_dir_stats(self, cids: Iterable[str]) -> None:
        changed = False
        with self._stat_lock:
            self._ensure_dir_stats_loaded_locked()
            for c in cids:
                s = str(c or "").strip()
                if s and self._dir_stats.pop(s, None) is not None:
                    changed = True
        if changed:
            self._flush_dir_stats_disk()

    def _mark_live_bypass(self, cids: Iterable[str], ttl: float = 300.0) -> None:
        exp = time.monotonic() + max(5.0, float(ttl))
        with self._bypass_lock:
            for c in cids:
                s = str(c or "").strip()
                if s and s != "0":
                    self._live_bypass[s] = exp
            if len(self._live_bypass) > 512:
                now = time.monotonic()
                for k in [k for k, v in self._live_bypass.items() if v <= now]:
                    self._live_bypass.pop(k, None)

    def _is_live_bypassed(self, cid: str) -> bool:
        now = time.monotonic()
        with self._bypass_lock:
            exp = self._live_bypass.get(cid)
            if exp is None:
                return False
            if exp <= now:
                self._live_bypass.pop(cid, None)
                return False
            return True

    def prewarm_emby_index(self) -> int:
        """后台预热全部已启用 Emby 映射的本地统计索引（启动后约 1.5s 执行，首点 #Best_Media 毫秒秒开）。"""
        if not self._is_master:
            return 0
        cfg = self._cfg_getter()
        with self._ro_conn() as conn:
            if conn is None:
                return 0
            scopes = self._load_scopes(conn, cfg)
            return self.emby_index.prewarm_all(conn, scopes)

    def invalidate_browse_caches(self) -> None:
        """供外部同步/生活事件调用：仅清空非永久缓存；EmbyLocalIndex 改由单映射数据库指纹精准感知变动，未变更大库永久保热。"""
        self.cache.invalidate_volatile()
        self.subtree_cache.clear_volatile()

    # ------------------------------------------------------------ 缓存根治（波次 1）：便宜缓存失效 / 写后通知 / 对账 / 防抖落盘

    def _expand_with_ancestors(
        self,
        cids: Iterable[str],
        path_nodes_list: Sequence[Sequence[Mapping[str, Any]]] = (),
    ) -> set[str]:
        """目标 cid 及其祖先链（来自内存树 / 注册表 / 调用方路径）；仅用于便宜缓存失效，绝不用于删树。"""
        out: set[str] = set()
        for raw in cids:
            s = str(raw or "").strip()
            if s:
                out.add(s)
        for pnodes in path_nodes_list:
            for nd in (pnodes or ()):
                nc = str(nd.get("cid") or "").strip()
                if nc:
                    out.add(nc)
        extra: set[str] = set()
        for c in list(out):
            if c == "0":
                continue
            tree = self.subtree_cache.find_tree(c)
            if tree is not None:
                for nd in tree.get_ancestors(c):
                    nc = str(nd.get("cid") or "").strip()
                    if nc:
                        extra.add(nc)
            for nd in (self.registry.get_dir_path(c) or []):
                nc = str(nd.get("cid") or "").strip()
                if nc:
                    extra.add(nc)
        out.update(extra)
        return out

    def _invalidate_cheap(
        self,
        cids: Iterable[str],
        path_nodes_list: Sequence[Sequence[Mapping[str, Any]]] = (),
    ) -> set[str]:
        """只失效便宜缓存（PageCache / 115_page 首页快照 / _dir_stats，按 cid + 祖先）；永不删 115 子树快照、永不淘汰内存树。"""
        all_cids = self._expand_with_ancestors(cids, path_nodes_list)
        if not all_cids:
            return all_cids
        self.cache.invalidate_cids(all_cids)
        self.policies.delete_disk_snapshots(self._page_provider, all_cids, reason="cheap-invalidate")
        # 位于已加载树内的目录大小由树实时提供（且修补/对账后会重新登记树根大小），不必遗忘，避免界面闪「—」
        self._forget_dir_stats(
            c for c in all_cids if c != "0" and self.subtree_cache.find_tree(c) is None
        )
        return all_cids

    def _cache_rev_token(self, tree: Optional[P115SubtreeSnapshot] = None) -> str:
        if tree is not None:
            return f"t:{tree.root_cid}:{tree.rev}"
        return f"p:{int(getattr(self.cache, '_gen', 0) or 0)}"

    # ---------- 磁盘树装载（内存 -> 轻量索引 find_disk_root -> 单飞读盘），用快照自带 root_path 解析策略

    def _load_disk_tree(self, root_cid: str, idx_rec: Optional[Mapping[str, Any]] = None) -> Optional[P115SubtreeSnapshot]:
        r = str(root_cid or "").strip()
        if not r or r == "0":
            return None
        hit = self.subtree_cache.get_tree_by_root(r)
        if hit is not None:
            return hit
        owner = False
        with self._disk_load_lock:
            ev = self._disk_loading.get(r)
            if ev is None:
                ev = threading.Event()
                self._disk_loading[r] = ev
                owner = True
        if not owner:
            ev.wait(timeout=60.0)
            return self.subtree_cache.get_tree_by_root(r) or (
                self.subtree_cache.find_tree(r)
            )
        try:
            rpath = [dict(n) for n in ((idx_rec or {}).get("root_path") or [])]
            pol = self._resolve_cache_policy(r, rpath)
            if not DirCachePolicyStore.should_persist_disk(pol["effective_ttl"], pol["source"]):
                return None
            disk_hit = self.policies.load_disk_snapshot(self._provider, r, effective_ttl=pol["effective_ttl"])
            if disk_hit is None:
                return None
            snap_disk = P115SubtreeSnapshot.from_disk_dict(
                disk_hit[0], ttl=float(pol["effective_ttl"]), age_sec=disk_hit[1]
            )
            if snap_disk.root_cid != r:
                return None
            eff = self.subtree_cache.put_loaded_snapshot(r, snap_disk)
            if eff.root_path:
                self.registry.remember_dir_path(eff.root_cid, eff.root_path)
            if eff is snap_disk:
                sb, sf, sd = snap_disk.folder_stats.get(r, (0, 0, 0))
                self._remember_dir_stat(
                    r, size=sb, file_count=sf, folder_count=sd,
                    ttl=0.0 if pol["is_permanent"] else float(pol["effective_ttl"]),
                )
            if eff is snap_disk and (snap_disk.dirty_cids or snap_disk.needs_full_rebuild):
                self._enqueue_reconcile(r, delay=2.0, source="disk-load-dirty")
            return eff
        except Exception as exc:
            self._log(f"[hub115-cache] 读取磁盘子树快照失败 (root={r}): {exc}")
            return None
        finally:
            with self._disk_load_lock:
                self._disk_loading.pop(r, None)
            ev.set()

    def _find_tree_or_disk(
        self, cid_s: str, pol: Optional[Mapping[str, Any]] = None
    ) -> Optional[P115SubtreeSnapshot]:
        """
        依次命中：内存子树 -> 持久化轻量索引 find_disk_root（冷启动不依赖内存注册表）-> 单飞读盘回灌内存，均 0 次 115 API。
        命中后用快照自身 root_path 解析策略，并把该目录完整路径回填注册表；父树存在时绝不再为子目录另建小树。
        """
        hit_tree = self.subtree_cache.find_tree(cid_s)
        if hit_tree is not None:
            return hit_tree
        if not cid_s or cid_s == "0":
            return None
        try:
            rec = self.policies.find_disk_root(self._provider, cid_s)
        except Exception:
            rec = None
        if rec is None or not rec.get("root_cid"):
            return None
        tree = self._load_disk_tree(str(rec["root_cid"]), rec)
        if tree is None or cid_s not in tree.folder_ids:
            return None
        try:
            self.registry.remember_dir_path(cid_s, tree.get_ancestors(cid_s))
        except Exception:
            pass
        return tree

    def _ensure_trees_loaded_for(self, cids: Iterable[str]) -> None:
        """写操作修补前：把包含这些目录的持久树从磁盘装载进内存（之后原地修补再防抖写回，绝不删祖先快照）。"""
        seen: set[str] = set()
        for raw in cids:
            c = str(raw or "").strip()
            if not c or c == "0" or c in seen:
                continue
            seen.add(c)
            if self.subtree_cache.find_tree(c) is not None:
                continue
            try:
                self._find_tree_or_disk(c)
            except Exception:
                pass

    # ---------- 防抖落盘

    def _ensure_persist_thread(self) -> None:
        if self._persist_thread is not None and self._persist_thread.is_alive():
            return
        t = threading.Thread(target=self._persist_loop, name="hub115-tree-persist", daemon=True)
        self._persist_thread = t
        t.start()

    def _schedule_persist(self, trees: Iterable[P115SubtreeSnapshot], *, delay: float = _PERSIST_DEBOUNCE_SEC) -> None:
        if self._closing.is_set():
            return
        now = time.monotonic()
        with self._persist_cv:
            if self._closing.is_set():
                return
            for t in trees:
                if t is None:
                    continue
                ent = self._persist_pending.get(t.root_cid)
                if ent is None:
                    self._persist_pending[t.root_cid] = [t, now + delay, now]
                else:
                    ent[0] = t
                    ent[1] = min(now + delay, ent[2] + _PERSIST_DEBOUNCE_MAX_SEC)
            self._ensure_persist_thread()
            self._persist_cv.notify_all()

    def _persist_loop(self) -> None:
        while not self._closing.is_set():
            due: list[P115SubtreeSnapshot] = []
            with self._persist_cv:
                while not self._persist_pending and not self._closing.is_set():
                    self._persist_cv.wait(timeout=60.0)
                if self._closing.is_set():
                    return
                now = time.monotonic()
                nxt = min(ent[1] for ent in self._persist_pending.values())
                if nxt > now:
                    self._persist_cv.wait(timeout=max(0.05, nxt - now))
                    continue
                for r in [r for r, ent in self._persist_pending.items() if ent[1] <= now]:
                    due.append(self._persist_pending.pop(r)[0])
            for tree in due:
                self._persist_tree_now(tree)

    def _persist_tree_now(self, tree: P115SubtreeSnapshot, *, reason: str = "patch") -> bool:
        try:
            pol = self._resolve_cache_policy(tree.root_cid, tree.root_path)
            if not DirCachePolicyStore.should_persist_disk(pol["effective_ttl"], pol["source"]):
                return False
            now_wall = time.time()
            orig_saved_at = now_wall - max(0.0, time.monotonic() - float(tree.built_at))
            self.policies.save_disk_snapshot(self._provider, tree.root_cid, tree.to_disk_dict(), saved_at=orig_saved_at)
            if hasattr(self.policies, "cleanup_covered_snapshots"):
                self.policies.cleanup_covered_snapshots(self._provider, tree.root_cid, set(tree.folder_ids))
            return True
        except Exception as exc:
            self._log(f"[hub115-cache] 子树快照落盘失败 (root={tree.root_cid}, {reason}): {exc}")
            return False

    def flush_pending_persists(self) -> int:
        """立即落盘全部防抖中的修补快照（服务关闭 / 账号切换前调用）。"""
        with self._persist_cv:
            items = [ent[0] for ent in self._persist_pending.values()]
            self._persist_pending.clear()
        n = 0
        for t in items:
            if self._persist_tree_now(t, reason="flush"):
                n += 1
        return n

    def _sync_patched_trees_to_disk(
        self,
        modified_trees: Sequence[P115SubtreeSnapshot],
        evicted_roots: Sequence[str],
        *,
        unloaded_check_cids: Iterable[str] = (),
        unloaded_path_nodes: Sequence[Sequence[Mapping[str, Any]]] = (),
    ) -> None:
        """
        将原地修补后的内存子树防抖覆写回持久化磁盘快照（0 次 115 读 API）：
          - evicted_roots 仅包含「树根本身在云端已被删除」的根：删其快照（目录确已不存在）；
          - 已修补的永久/长效树：约 3 秒防抖合并后原子覆写 .json.gz（连续修补只写一次）；
          - 受影响目录只清 115_page 首页快照；**绝不再删除任何祖先 115 子树快照**（树不在内存时调用方已先读盘装载再修补）；
          - 修补中产生的脏目录（如外部未缓存目录移入）排队后台对账 / 定点嫁接。
        """
        _ = unloaded_path_nodes
        for r in evicted_roots:
            self.policies.delete_disk_snapshot(self._provider, r, reason="root-deleted-in-cloud")
            self.policies.delete_disk_snapshot(self._page_provider, r, reason="root-deleted-in-cloud")
        page_cids = [str(c).strip() for c in unloaded_check_cids if str(c or "").strip()]
        if page_cids:
            self.policies.delete_disk_snapshots(self._page_provider, page_cids, reason="patched")
        persist_list: list[P115SubtreeSnapshot] = []
        for tree in modified_trees:
            pol = self._resolve_cache_policy(tree.root_cid, tree.root_path)
            sb, sf, sd = tree.folder_stats.get(tree.root_cid, (0, 0, 0))
            self._remember_dir_stat(
                tree.root_cid,
                size=sb,
                file_count=sf,
                folder_count=sd,
                ttl=0.0 if pol["is_permanent"] else float(pol["effective_ttl"]),
            )
            persist_list.append(tree)
            if tree.dirty_cids or tree.needs_full_rebuild:
                self._enqueue_reconcile(tree.root_cid, source="patch-dirty")
        if persist_list:
            self._schedule_persist(persist_list)

    # ---------- 写后通知

    def notify_cloud_changed(
        self,
        cids: Iterable[str],
        *,
        source: str = "",
        ops_log: Any = None,
        path_nodes_list: Sequence[Sequence[Mapping[str, Any]]] = (),
        delay: float = _RECON_DEFAULT_DELAY,
        extra_delays: Sequence[float] = (),
        regraft_names: Optional[Mapping[str, Iterable[str]]] = None,
        reconcile: bool = True,
        job_key: str = "",
        final: bool = True,
    ) -> dict[str, Any]:
        """
        统一的「云端已变更」通知入口（替代旧 invalidate_target_dir(s) 与全部隐式 _invalidate_cids_deep）：
          1) 便宜缓存（PageCache / 115_page / _dir_stats）按 cid + 祖先失效；
          2) 若提供 ops_log（整理 / 合并执行器的 ops_115_*.jsonl 路径、路径列表或已解析记录），先 0 API 原地回放修补内存/磁盘树；
          3) 其余无法原地修补的 cid：定位所属树（内存 -> find_disk_root 读盘装载）-> 标脏 -> 入单线程限速后台对账队列
             （延迟 3~5 秒防 115 列表延迟；超阈值降级为后台全量重建且期间继续用旧树服务，建完原子替换）；
          4) **绝不隐式删除 115 子树磁盘快照，绝不淘汰整棵永久树。**
        job_key/final：整理作业运行中（final=False）的标脏会登记在 job_key 名下；作业结束（final=True）且 ops 回放成功时，
        这些中途标记由回放结果接管（回放无法解析的部分仍保持脏并对账）。
        返回 {cids, trees, replayed_ops, dirty_marked, scheduled}。
        """
        clean: list[str] = []
        seen: set[str] = set()
        for raw in cids or ():
            s = str(raw or "").strip()
            if s and s not in seen:
                seen.add(s)
                clean.append(s)
        out: dict[str, Any] = {"cids": len(clean), "trees": 0, "replayed_ops": 0, "dirty_marked": 0, "scheduled": 0}
        if not clean and not ops_log:
            return out
        src = str(source or "notify")
        try:
            self._notify_cloud_changed_impl(
                clean, out, src=src, ops_log=ops_log, path_nodes_list=path_nodes_list, delay=delay,
                extra_delays=extra_delays, regraft_names=regraft_names, reconcile=reconcile,
                job_key=job_key, final=final,
            )
        except Exception as exc:
            # 通知常在写操作异常分支中调用：自身绝不抛出掩盖原始异常；至少保证便宜缓存已失效
            self._log(f"[hub115-cache] notify_cloud_changed 处理异常 ({src}): {exc}")
            try:
                self.cache.invalidate_cids(clean)
            except Exception:
                pass
        return out

    def _notify_cloud_changed_impl(
        self,
        clean: list[str],
        out: dict[str, Any],
        *,
        src: str,
        ops_log: Any,
        path_nodes_list: Sequence[Sequence[Mapping[str, Any]]],
        delay: float,
        extra_delays: Sequence[float],
        regraft_names: Optional[Mapping[str, Iterable[str]]],
        reconcile: bool,
        job_key: str,
        final: bool,
    ) -> None:
        self._invalidate_cheap(clean, path_nodes_list)
        self.emby_index.invalidate()
        tree_cids = [c for c in clean if c != "0"]
        self.subtree_cache.record_external_write(tree_cids)
        self._ensure_trees_loaded_for(tree_cids)

        touched_trees: dict[str, P115SubtreeSnapshot] = {}
        replay_ok = False
        replay_keep: dict[str, set[str]] = {}
        if ops_log:
            ops, unresolved = self._parse_ops_log(ops_log)
            if ops or unresolved:
                # 回放前确保回放目标与 unresolved 所在的持久树已装载
                self._ensure_trees_loaded_for(
                    {str(o.get("pid") or "") for o in ops if o.get("pid")} | set(unresolved)
                )
            if ops:
                pre_dirty = {t.root_cid: set(t.dirty_cids) for t in self.subtree_cache.all_trees()}
                explicit_dirty: dict[str, set[str]] = {}
                try:
                    mod, ev = self.subtree_cache.replay_ops(ops, out_dirty=explicit_dirty)
                    replay_ok = True
                except Exception as exc:
                    mod, ev = [], []
                    self._log(f"[hub115-cache] ops 日志 0-API 回放异常，回退标脏对账 ({src}): {exc}")
                for r in ev:
                    self.policies.delete_disk_snapshot(self._provider, r, reason=f"root-deleted-by-{src}")
                for t in mod:
                    touched_trees[t.root_cid] = t
                    ks = replay_keep.setdefault(t.root_cid, set())
                    ks.update(set(t.dirty_cids) - pre_dirty.get(t.root_cid, set()))
                    ks.update(explicit_dirty.get(t.root_cid, set()))
                out["replayed_ops"] = len(ops)
            if unresolved:
                for t in self.subtree_cache.mark_dirty(unresolved):
                    touched_trees[t.root_cid] = t
                    ks = replay_keep.setdefault(t.root_cid, set())
                    ks.update(unresolved & t.folder_ids)
                    for uc in unresolved:
                        it = t.items_by_id.get(uc)
                        if it and it.get("parent_id") in t.folder_ids:
                            ks.add(str(it["parent_id"]))

        # 作业结束且回放成功：清理该作业运行中登记的中途脏标记（保留回放显式标脏与 unresolved 目录！）
        if job_key and final:
            with self._job_marks_lock:
                marks = self._job_marks.pop(job_key, {})
            if replay_ok and marks:
                for r, cset in marks.items():
                    t = self.subtree_cache.get_tree_by_root(r)
                    if t is None:
                        continue
                    keep = replay_keep.get(r, set())
                    if t.clear_dirty(cset - keep):
                        touched_trees[r] = t

        need_mark = reconcile and tree_cids and not (replay_ok and final)
        if need_mark:
            pre_marks = {t.root_cid: set(t.dirty_cids) for t in self.subtree_cache.all_trees()}
            for t in self.subtree_cache.mark_dirty(tree_cids):
                touched_trees[t.root_cid] = t
                added = set(t.dirty_cids) - pre_marks.get(t.root_cid, set())
                out["dirty_marked"] += len(added)
                if job_key and not final and added:
                    with self._job_marks_lock:
                        self._job_marks.setdefault(job_key, {}).setdefault(t.root_cid, set()).update(added)

        names_map: dict[str, set[str]] = {}
        for k, v in (regraft_names or {}).items():
            names_map[str(k)] = {str(x).casefold() for x in v if str(x or "").strip()}

        out["trees"] = len(touched_trees)
        if touched_trees:
            for t in touched_trees.values():
                sb, sf, sd = t.folder_stats.get(t.root_cid, (0, 0, 0))
                pol = self._resolve_cache_policy(t.root_cid, t.root_path)
                self._remember_dir_stat(
                    t.root_cid, size=sb, file_count=sf, folder_count=sd,
                    ttl=0.0 if pol["is_permanent"] else float(pol["effective_ttl"]),
                )
            self._schedule_persist(touched_trees.values())
            for r, t in touched_trees.items():
                if not (t.dirty_cids or t.needs_full_rebuild or names_map):
                    continue
                if not reconcile and not t.needs_full_rebuild:
                    continue
                self._enqueue_reconcile(r, delay=delay, source=src, regraft_names=names_map)
                out["scheduled"] += 1
                for ed in extra_delays:
                    self._enqueue_reconcile_later(r, float(ed), source=f"{src}+{int(ed)}s", regraft_names=names_map)

    def invalidate_target_dir(self, dst_cid: str) -> None:
        """跨云秒传 / 备份计划写入 115 目标目录后：便宜缓存失效 + 定点重扫目标子树并嫁接回父树（不删盘、不重扫父树）。"""
        cid_s = str(dst_cid or "").strip()
        if not cid_s:
            return
        self._invalidate_cheap([cid_s], ())
        try:
            self._ensure_trees_loaded_for([cid_s])
            touched = self.subtree_cache.mark_dirty([cid_s])
        except Exception:
            touched = []
        if not touched:
            self.notify_cloud_changed([cid_s], source="rapid-or-backup")
            return
        for t in touched:
            if cid_s == t.root_cid:
                self._enqueue_reconcile(t.root_cid, delay=2.0, full=True, source="rapid-or-backup-full")
            else:
                self._enqueue_reconcile(
                    t.root_cid,
                    delay=2.0,
                    grafts=[cid_s],
                    graft_fallback_full=False,
                    source="rapid-or-backup-graft",
                )

    def invalidate_target_dirs(self, cids: Iterable[str]) -> None:
        """兼容旧调用：批量通知目录已变更（等价 notify_cloud_changed，绝不删盘）。"""
        clean = [str(c).strip() for c in cids if str(c or "").strip()]
        if clean:
            self.notify_cloud_changed(clean, source="batch")

    # ---------- ops 日志解析（整理 / 合并执行器 ops_115_*.jsonl）

    def _parse_ops_log(self, ops_log: Any) -> tuple[list[dict[str, Any]], set[str]]:
        """解析为规范化 op 列表 + 无法解析父目录的目录集合（这些目录随后标脏走对账）。"""
        records: list[dict[str, Any]] = []
        if isinstance(ops_log, (str, Path)):
            paths: list[Any] = [ops_log]
        elif isinstance(ops_log, (list, tuple)) and ops_log and all(isinstance(x, (str, Path)) for x in ops_log):
            paths = list(ops_log)
        elif isinstance(ops_log, (list, tuple)):
            records = [dict(x) for x in ops_log if isinstance(x, Mapping)]
            paths = []
        else:
            paths = []
        for p in paths:
            try:
                with open(str(p), "r", encoding="utf-8") as fp:
                    for line in fp:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(rec, dict):
                            records.append(rec)
            except OSError as exc:
                self._log(f"[hub115-cache] 读取 ops 日志失败 ({p}): {exc}")
        if not records:
            return [], set()

        out_cid = ""
        rel_map: dict[str, str] = {}
        for rec in records:
            ph = rec.get("phase")
            if ph == "meta":
                out_cid = str(rec.get("out_cid") or out_cid or "").strip()
            elif ph == "mkdir" and rec.get("cid"):
                rp = str(rec.get("rel_path") or "").strip("/")
                if rp:
                    rel_map[rp] = str(rec["cid"])
            elif ph in ("move", "rename_post") and rec.get("new_pid"):
                nrd = str(rec.get("new_rel_dir") or "").strip("/")
                if nrd:
                    rel_map.setdefault(nrd, str(rec["new_pid"]))
        ops: list[dict[str, Any]] = []
        unresolved: set[str] = set()
        for rec in records:
            ph = rec.get("phase")
            if ph == "mkdir":
                cid = str(rec.get("cid") or "").strip()
                if not cid or rec.get("preexisting"):
                    continue
                parent = str(rec.get("parent_cid") or "").strip()
                rp = str(rec.get("rel_path") or "").strip("/")
                name = str(rec.get("name") or "").strip() or (rp.rsplit("/", 1)[-1] if rp else "")
                if not parent and rp:
                    parent_rel = rp.rsplit("/", 1)[0] if "/" in rp else ""
                    parent = rel_map.get(parent_rel, "") if parent_rel else out_cid
                if parent and name:
                    ops.append({"op": "mkdir", "fid": cid, "pid": parent, "name": name})
                elif out_cid:
                    unresolved.add(out_cid)
            elif ph in ("rename_pre", "rename_post", "compensate"):
                fid = str(rec.get("fid") or "").strip()
                if not fid:
                    continue
                old_pid = str(rec.get("old_pid") or "").strip()
                new_pid = str(rec.get("new_pid") or "").strip()
                nm = str(rec.get("new_name") or "").strip()
                if new_pid and old_pid and new_pid != old_pid:
                    ops.append({"op": "move", "fid": fid, "pid": new_pid, "name": nm})
                elif nm:
                    ops.append({"op": "rename", "fid": fid, "name": nm})
            elif ph == "move":
                fid = str(rec.get("fid") or "").strip()
                new_pid = str(rec.get("new_pid") or "").strip()
                if fid and new_pid:
                    ops.append({"op": "move", "fid": fid, "pid": new_pid, "name": str(rec.get("new_name") or "").strip()})
            elif ph == "delete":
                fid = str(rec.get("fid") or "").strip()
                if fid:
                    ops.append({"op": "delete", "fid": fid})
            elif ph == "rmdir":
                cid = str(rec.get("cid") or "").strip()
                if cid:
                    # rmdir 为「先记意图后删除」：回放删除的同时把父目录标脏，由对账 1 次 API 复核
                    ops.append({"op": "delete", "fid": cid, "verify": True})
        return ops, unresolved

    # ---------- 单线程限速后台对账器

    def _ensure_recon_thread(self) -> None:
        if self._recon_thread is not None and self._recon_thread.is_alive():
            return
        t = threading.Thread(target=self._recon_loop, name="hub115-tree-reconcile", daemon=True)
        self._recon_thread = t
        t.start()

    def _enqueue_reconcile(
        self,
        root_cid: str,
        *,
        delay: float = _RECON_DEFAULT_DELAY,
        full: bool = False,
        grafts: Iterable[str] = (),
        regraft_names: Optional[Mapping[str, set[str]]] = None,
        graft_fallback_full: bool = True,
        source: str = "",
    ) -> None:
        r = str(root_cid or "").strip()
        if not r or r == "0" or self._closing.is_set():
            return
        now = time.monotonic()
        with self._recon_cv:
            if self._closing.is_set():
                return
            t = self._recon_tasks.get(r)
            if t is None:
                t = {
                    "due": now + max(0.0, float(delay)),
                    "first": now,
                    "full": False,
                    "grafts": set(),
                    "names": {},
                    "fallback_full": True,
                    "sources": set(),
                    "attempts": 0,
                }
                self._recon_tasks[r] = t
            else:
                # 防抖：同一棵树的连续通知合并，但最长不超过首次入队后 30 秒
                t["due"] = min(max(t["due"], now + max(0.0, float(delay))), t["first"] + 30.0)
            t["full"] = bool(t["full"] or full)
            t["grafts"].update(str(g) for g in grafts if str(g or "").strip())
            for k, v in (regraft_names or {}).items():
                t["names"].setdefault(str(k), set()).update(v)
            if not graft_fallback_full:
                t["fallback_full"] = False
            if source:
                t["sources"].add(source)
            self._ensure_recon_thread()
            self._recon_cv.notify_all()

    def _enqueue_reconcile_later(self, root_cid: str, after: float, **kw: Any) -> None:
        try:
            tm = threading.Timer(max(0.5, float(after)), lambda: self._enqueue_reconcile(root_cid, delay=0.0, **kw))
            tm.daemon = True
            tm.start()
        except Exception:
            pass

    def is_reconcile_pending(self, root_cid: str) -> bool:
        r = str(root_cid or "").strip()
        with self._recon_cv:
            return r in self._recon_tasks or self._recon_running_root == r

    def _recon_loop(self) -> None:
        while not self._closing.is_set():
            with self._recon_cv:
                while not self._recon_tasks and not self._closing.is_set():
                    self._recon_cv.wait(timeout=60.0)
                if self._closing.is_set():
                    return
                now = time.monotonic()
                root, task = min(self._recon_tasks.items(), key=lambda kv: kv[1]["due"])
                if task["due"] > now:
                    self._recon_cv.wait(timeout=max(0.05, task["due"] - now))
                    continue
                # 风控冷却 / 外部整理写入进行中：顺延，不与写入抢通道也不读到挪动中的数据
                if self._cooldown_seconds() > 0 or self._is_external_busy():
                    task["due"] = now + 10.0
                    task["first"] = now
                    continue
                self._recon_tasks.pop(root, None)
                self._recon_running_root = root
            try:
                self._run_reconcile(root, task)
            except DriveBusyError as exc:
                self._requeue_failed_task(root, task, f"busy: {exc}")
            except Exception as exc:
                self._requeue_failed_task(root, task, str(exc))
            finally:
                with self._recon_cv:
                    self._recon_running_root = ""

    def _requeue_failed_task(self, root: str, task: dict[str, Any], err: str) -> None:
        task["attempts"] = int(task.get("attempts") or 0) + 1
        if task["attempts"] > 5:
            self._log(f"[hub115-cache] 后台对账多次失败已放弃（脏标记保留，下次写入/读盘时重试） root={root}: {err}")
            return
        self._log(f"[hub115-cache] 后台对账失败将在 {30 * task['attempts']}s 后重试 root={root}: {err}")
        with self._recon_cv:
            cur = self._recon_tasks.get(root)
            if cur is None:
                task["due"] = time.monotonic() + 30.0 * task["attempts"]
                task["first"] = time.monotonic()
                self._recon_tasks[root] = task
            else:
                cur["full"] = bool(cur["full"] or task["full"])
                cur["grafts"].update(task["grafts"])
            self._recon_cv.notify_all()

    def _live_children(self, api: P115ApiClient, cid: str, *, lane: Optional[_LaneGate] = None) -> Optional[list[dict[str, Any]]]:
        """实时拉取单个目录的直接子项（1150/页，绝大多数目录 1 次 API）；目录已不存在返回 None。"""
        gate = lane or self._meta_lane
        with gate.acquire():
            self._raise_if_cooldown()
            try:
                return list(api.list_dir_children(cid))
            except FileNotFoundError:
                return None
            except Exception as exc:
                raise self._wrap_api_exc(exc) from exc

    def _start_tree_rebuild(self, tree: P115SubtreeSnapshot, *, reason: str) -> bool:
        """后台全量重建（期间继续用旧树服务，建完原子替换并落盘；绝不先删盘）。"""
        ok = self._start_tree_build(tree.root_cid, tree.root_path, force_rebuild=True)
        self._log(
            f"[hub115-cache] 后台全量重建 root={tree.root_cid}（{tree.root_name}）原因={reason}，"
            f"期间继续用旧树服务{'' if ok else '（已在进行中或被跳过）'}"
        )
        return ok

    def _run_reconcile(self, root: str, task: Mapping[str, Any]) -> None:
        tree = self.subtree_cache.get_tree_by_root(root) or self._load_disk_tree(root)
        if tree is None:
            return
        if self.subtree_cache.is_warming(root):
            # 全量重建进行中：写入已记入建树写日志，入库时自动标脏；稍后再看
            self._enqueue_reconcile(root, delay=60.0, source="wait-rebuild")
            return
        srcs = ",".join(sorted(task.get("sources") or ())) or "-"
        if task.get("full") or tree.needs_full_rebuild:
            self._start_tree_rebuild(tree, reason=f"explicit({srcs})")
            return
        if len(tree.dirty_cids) > _RECON_MAX_DIRTY_DIRS:
            self._start_tree_rebuild(tree, reason=f"dirty>{_RECON_MAX_DIRTY_DIRS}({len(tree.dirty_cids)} 目录, {srcs})")
            return

        api, _ = self._ensure_client("meta")
        names_map: Mapping[str, set[str]] = task.get("names") or {}
        grafts: set[str] = {g for g in (task.get("grafts") or set()) if g in tree.folder_ids}
        fallback_full = bool(task.get("fallback_full", True))
        listed: set[str] = set()
        calls = 0
        graft_files = 0
        t0 = time.monotonic()
        stats = {"added": 0, "removed": 0, "moved": 0, "updated": 0, "grafted": 0}
        rounds = 0
        pending = [c for c in sorted(tree.dirty_cids) if c not in grafts]
        while (pending or grafts) and rounds < _RECON_MAX_ROUNDS:
            rounds += 1
            listings: dict[str, Optional[list[dict[str, Any]]]] = {}
            for cid in pending:
                if cid not in tree.folder_ids or cid in listed:
                    continue
                # 内容完全未知的新目录（无任何已知子项且标脏）直接走平铺嫁接，比逐层列举更省 API
                if cid != tree.root_cid and not tree.children_by_parent.get(cid) and cid not in names_map:
                    grafts.add(cid)
                    continue
                listings[cid] = self._live_children(api, cid)
                listed.add(cid)
                calls += 1
                time.sleep(_RECON_CALL_SLEEP)
            for pc in list(names_map.keys()):
                if pc in tree.folder_ids and pc not in listed and pc not in listings:
                    listings[pc] = self._live_children(api, pc)
                    listed.add(pc)
                    calls += 1
            if listings:
                res = self.subtree_cache.reconcile(root, listings) or {}
                for k in ("added", "removed", "moved", "updated"):
                    stats[k] += int(res.get(k) or 0)
                grafts.update(res.get("new_dirs") or [])
                for pc, names in names_map.items():
                    for it in (listings.get(pc) or []):
                        if it.get("is_dir") and str(it.get("name") or "").casefold() in names:
                            grafts.add(str(it.get("id") or ""))
                if res.get("gone_root"):
                    self.subtree_cache.invalidate_cids([root], reason="root-gone-in-cloud")
                    self.policies.delete_disk_snapshot(self._provider, root, reason="root-gone-in-cloud")
                    return
            for g in sorted(grafts):
                if not g or g not in tree.folder_ids:
                    continue
                remain = _RECON_MAX_GRAFT_FILES - graft_files
                with self._meta_lane.acquire():
                    self._raise_if_cooldown()
                    try:
                        g_dirs = api.list_dirs_flat(g, max_items=_RECON_GRAFT_MAX_DIRS)
                        g_files, _anc, rep_cnt = api.list_files_flat(g, max_items=max(1, remain))
                    except FileNotFoundError:
                        self.subtree_cache.reconcile(root, {g: None})
                        continue
                    except Exception as exc:
                        raise self._wrap_api_exc(exc) from exc
                calls += 2
                if len(g_files) >= remain or rep_cnt > remain:
                    if fallback_full:
                        self._start_tree_rebuild(tree, reason=f"graft>{_RECON_MAX_GRAFT_FILES} 文件 (cid={g}, {srcs})")
                        return
                    self._log(f"[hub115-cache] 定点嫁接超出 {_RECON_MAX_GRAFT_FILES} 文件上限，保留单层对账结果 (cid={g})")
                    tree.clear_dirty([g])
                    continue
                if rep_cnt > 0 and len(g_files) < rep_cnt:
                    # 平铺结果不完整（115 最终一致性），保留脏标记稍后重试
                    self._enqueue_reconcile(root, delay=30.0, grafts=[g], source="graft-incomplete")
                    continue
                gres = self.subtree_cache.graft(root, g, g_dirs, g_files)
                if gres is not None:
                    stats["grafted"] += 1
                    graft_files += int(gres.get("files") or 0)
                time.sleep(_RECON_CALL_SLEEP)
            grafts = set()
            names_map = {}
            pending = [c for c in sorted(tree.dirty_cids) if c not in listed]

        changed = any(stats.values())
        self.cache.invalidate_cids(listed | {root})
        sb, sf, sd = tree.folder_stats.get(root, (0, 0, 0))
        pol = self._resolve_cache_policy(root, tree.root_path)
        self._remember_dir_stat(
            root, size=sb, file_count=sf, folder_count=sd,
            ttl=0.0 if pol["is_permanent"] else float(pol["effective_ttl"]),
        )
        self._schedule_persist([tree], delay=0.5)
        self._log(
            f"[hub115-cache] 后台对账完成 root={root}（{tree.root_name}）来源={srcs} | 列目录 {len(listed)} / API {calls} 次 / "
            f"{time.monotonic() - t0:.1f}s | 新增 {stats['added']} 删除 {stats['removed']} 移动 {stats['moved']} "
            f"更新 {stats['updated']} 嫁接 {stats['grafted']} | 剩余脏目录 {len(tree.dirty_cids)}"
            + ("" if changed else "（云端无变化）")
        )
        if tree.dirty_cids and rounds >= _RECON_MAX_ROUNDS:
            self._enqueue_reconcile(root, delay=30.0, source="recon-continue")

    # ---------- 树构建（首次进入 / 后台全量重建共用）

    def _make_build_callbacks(
        self, pol: Mapping[str, Any]
    ) -> tuple[Callable[[str, int, int], Optional[dict[str, Any]]], Callable[[P115SubtreeSnapshot], None]]:
        is_perm_dir = bool(pol["is_permanent"])
        start_gen = self.subtree_cache.current_gen()

        def _fetch_subtree_bundle(rcid: str, max_files: int, max_dirs: int) -> Optional[dict[str, Any]]:
            if self._cooldown_seconds() > 0:
                return {"aborted": True}
            # 0-API 快速超大预判：若持久化 _dir_stats 已记录该目录远超平铺上限（如 394 万文件的 PB 级容器），
            # 立刻返回 None 熔断，绝不再白等 16 秒调用 get_item_info！
            known_st = self._get_dir_stat(rcid)
            if known_st is not None:
                kf = int(known_st.get("file_count") or 0)
                kd = int(known_st.get("folder_count") or 0)
                if kf > max_files or kd > max_dirs:
                    return None
            # 后台预热强制走独立 meta 通道，绝不阻塞前台交互式 list_dir_page！
            api, _ = self._ensure_client("meta")
            try:
                info = api.get_item_info(rcid)
            except Exception as exc_info:
                # 百万级超大目录偶发 22s 仍超时：直接按超大熔断处理，避免每次进入重复打慢接口
                if "timed out" in str(exc_info).lower() or "timeout" in str(exc_info).lower():
                    return None
                raise
            f_cnt = int(info.get("file_count") or 0)
            d_cnt = int(info.get("folder_count") or 0)
            # 无论后续是否因超阈值跳过平铺或仍在后台慢速建树，立刻记住精确云端大小，返回父目录瞬间回显！
            self._remember_dir_stat(
                rcid,
                size=int(info.get("size") or 0),
                file_count=f_cnt,
                folder_count=d_cnt,
                ttl=0.0 if is_perm_dir else max(3600.0, float(pol["effective_ttl"])),
            )
            if f_cnt > max_files or d_cnt > max_dirs:
                return None

            def _abort_chk() -> bool:
                # 只在风控冷却或账号切换（clear）时中止；普通写操作绝不再误杀进行中的建树
                return self._cooldown_seconds() > 0 or self.subtree_cache.current_gen() != start_gen

            is_large = f_cnt > 25_000 or d_cnt > 15_000
            held_large = False
            if is_large:
                waited = 0.0
                while not self.subtree_cache._large_warm_lock.acquire(timeout=5.0):
                    waited += 5.0
                    if _abort_chk() or waited >= 1800.0:
                        return {"aborted": True}
                held_large = True
                self._log(
                    f"[hub115-drive] 永久缓存大目录开始限速建树 (cid={rcid}, 预计 {f_cnt} 文件 / {d_cnt} 目录, 页间节流 0.35s)..."
                )
            try:
                p_sleep = 0.35 if is_large else 0.0
                if _abort_chk():
                    return {"aborted": True}
                dirs = (
                    api.list_dirs_flat(rcid, page_sleep=p_sleep, should_abort=_abort_chk, max_items=max_dirs)
                    if d_cnt > 0
                    else []
                )
                if _abort_chk():
                    return {"aborted": True}
                if len(dirs) > max_dirs:
                    return None
                if f_cnt > 0:
                    files, _, rep_cnt = api.list_files_flat(
                        rcid, page_sleep=p_sleep, should_abort=_abort_chk, max_items=max_files
                    )
                    if _abort_chk():
                        return {"aborted": True}
                    if len(files) > max_files or (rep_cnt > max_files):
                        return None
                    if rep_cnt > 0 and len(files) < rep_cnt:
                        return {"aborted": True}
                else:
                    files = []
                if is_large:
                    self._log(
                        f"[hub115-drive] 永久缓存大目录建树完成 (cid={rcid}, {len(files)} 文件 / {len(dirs)} 目录)，即将落盘持久化"
                    )
                return {"dirs": dirs, "files": files, "root_info": info}
            finally:
                if held_large:
                    self.subtree_cache._large_warm_lock.release()

        def _on_tree_stored(snap: P115SubtreeSnapshot) -> None:
            pol_s = self._resolve_cache_policy(snap.root_cid, snap.root_path)
            sb, sf, sd = snap.folder_stats.get(snap.root_cid, (0, 0, 0))
            self._remember_dir_stat(
                snap.root_cid,
                size=sb,
                file_count=sf,
                folder_count=sd,
                ttl=0.0 if pol_s["is_permanent"] else float(pol_s["effective_ttl"]),
            )
            if snap.root_path:
                self.registry.remember_dir_path(snap.root_cid, snap.root_path)
            # 新树入库即原子覆写落盘（无条件，不再因无关写入的全局版本号变化而放弃落盘）
            if DirCachePolicyStore.should_persist_disk(pol_s["effective_ttl"], pol_s["source"]):
                with self._persist_cv:
                    self._persist_pending.pop(snap.root_cid, None)
                self._persist_tree_now(snap, reason="build")
            if snap.dirty_cids or snap.needs_full_rebuild:
                self._enqueue_reconcile(snap.root_cid, delay=2.0, source="build-write-log")

        return _fetch_subtree_bundle, _on_tree_stored

    def _start_tree_build(
        self,
        rcid: str,
        path_nodes: Sequence[Mapping[str, Any]],
        *,
        initial_items: Optional[Sequence[Mapping[str, Any]]] = None,
        total_count: int = 0,
        force_rebuild: bool = False,
    ) -> bool:
        pol = self._resolve_cache_policy(rcid, path_nodes)
        fetch_fn, on_stored = self._make_build_callbacks(pol)
        return self.subtree_cache.trigger_warmup(
            rcid,
            path_nodes,
            initial_items=initial_items,
            total_count=total_count,
            fetch_bundle_fn=fetch_fn,
            ttl=float(pol["effective_ttl"]),
            is_permanent=bool(pol["is_permanent"]),
            on_stored=on_stored,
            force_rebuild=force_rebuild,
        )

    # ---------- 无损单目录实时拉取（供单作品修正 reidentify 等调用：拉一层并对账，绝不删祖先树）

    def list_children_live(self, cid: str, *, cap: int = 5000) -> list[dict[str, Any]]:
        """
        实时拉取单个目录的全部直接子项（读通道，绝大多数目录 1 次 API），并：
          - 若该目录位于某棵内存/磁盘树内：两阶段对账进树（新出现的未知子目录排队定点嫁接）并防抖落盘；
          - 失效该目录的便宜分页缓存、登记注册表条目；
          - 绝不删除任何子树快照、绝不淘汰整树。
        返回与 list_dir items 兼容的条目列表（id / parent_id / name / is_dir / size / sha1 / pickcode / mtime）。
        """
        cid_s = _validate_cid(cid, field="cid", allow_root=True)
        self._raise_if_cooldown()
        api, _ = self._ensure_client("read")
        items = self._live_children(api, cid_s, lane=self._read_lane)
        if items is None:
            raise DriveNotFoundError()
        items = items[: max(1, int(cap or 5000))]
        tree = self._find_tree_or_disk(cid_s) if cid_s != "0" else None
        if tree is not None:
            res = self.subtree_cache.reconcile(tree.root_cid, {cid_s: items}) or {}
            if res.get("changed") or res.get("new_dirs"):
                self._schedule_persist([tree])
            if res.get("new_dirs"):
                self._enqueue_reconcile(tree.root_cid, delay=1.0, grafts=res.get("new_dirs") or [], source="live-list")
        self.cache.invalidate_cids([cid_s])
        self.policies.delete_disk_snapshot(self._page_provider, cid_s, reason="live-list")
        path_nodes = (tree.get_ancestors(cid_s) if tree is not None else None) or self.registry.get_dir_path(cid_s)
        self.registry.remember_items(items, fallback_pid=cid_s, parent_path_nodes=path_nodes)
        return items

    def _force_refresh_in_tree(self, tree: P115SubtreeSnapshot, cid_s: str) -> bool:
        """
        用户对树内目录显式强制刷新：
          - 立即单层实时对账当前目录（1 次 API，马上看到最新直接子项）；
          - 非树根：后台只重扫该 cid 子树（平铺限定 cid）并嫁接回父树，绝不删父树盘、不淘汰父树；
          - 树根：继续用旧树服务，后台全量重建完成后原子替换落盘（绝不先删盘）。
        返回是否已启动后台全量重建。
        """
        self._invalidate_cheap([cid_s])
        api, _ = self._ensure_client("read")
        live = self._live_children(api, cid_s, lane=self._read_lane)
        res = self.subtree_cache.reconcile(tree.root_cid, {cid_s: live}) or {}
        if res.get("gone_root"):
            self.subtree_cache.invalidate_cids([tree.root_cid], reason="root-gone-in-cloud")
            self.policies.delete_disk_snapshot(self._provider, tree.root_cid, reason="root-gone-in-cloud")
            raise DriveNotFoundError()
        if res.get("changed") or live is None:
            self._schedule_persist([tree])
        if live is None:
            raise DriveNotFoundError()
        if cid_s == tree.root_cid:
            return self._start_tree_rebuild(tree, reason="user-force-refresh-root")
        self._enqueue_reconcile(
            tree.root_cid,
            delay=0.5,
            grafts=[cid_s, *(res.get("new_dirs") or [])],
            graft_fallback_full=False,
            source="user-force-refresh-subdir",
        )
        return False

    def get_ancestors_pairs(self, cid: str, *, live: bool = False) -> list[tuple[str, str]]:
        """只读获取 115 目录的完整祖先链 [(cid, name), ...]（优先命中内存路径缓存，否则走只读通道拉取；live 强制回源）。"""
        cid_s = _validate_cid(cid, field="cid", allow_root=True)
        if cid_s == "0":
            return []
        cached = None if live else self.registry.get_dir_path(cid_s)
        if cached:
            return [(str(n.get("cid") or ""), str(n.get("name") or "")) for n in cached if n.get("cid")]
        with self._read_lane.acquire():
            api, _ = self._ensure_client("read")
            try:
                anc = api.get_dir_ancestors(cid_s)
            except Exception as exc:
                raise self._wrap_api_exc(exc) from exc
        nodes = [{"cid": str(c), "name": str(nm)} for c, nm in anc if str(c) != "0" and str(nm)]
        if nodes:
            self.registry.remember_dir_path(cid_s, nodes)
        return [(str(c), str(nm)) for c, nm in anc]

    def _resolve_cache_policy(self, cid_s: str, path_nodes: Optional[Sequence[Mapping[str, Any]]] = None) -> dict[str, Any]:
        return self.policies.resolve(
            self._provider,
            cid_s,
            path_nodes,
            default_ttl=int(self.subtree_cache._ttl),
        )

    def set_dir_cache_policy(self, cid: str, ttl_sec: Optional[int]) -> dict[str, Any]:
        """设置或重置（ttl_sec=None）115 文件夹的自定义缓存时间（0 = 永久缓存，仅手动强制刷新失效）。"""
        cid_s = _validate_cid(cid, field="cid", allow_root=True)
        eff_own = self.policies.set_policy(self._provider, cid_s, ttl_sec)
        if eff_own == 0:
            # 显式设为永久缓存(0)时解除超大黑名单，允许按温和限速模式为大归档目录建树并落盘
            self.subtree_cache.clear_oversized(cid_s)
        path_nodes = self.registry.get_dir_path(cid_s) or []
        pol = self._resolve_cache_policy(cid_s, path_nodes)
        new_ttl = float(pol["effective_ttl"])
        tree = self.subtree_cache.update_ttl_for_cid(cid_s, new_ttl)
        if tree is not None:
            if DirCachePolicyStore.should_persist_disk(pol["effective_ttl"], pol["source"]):
                self._persist_tree_now(tree, reason="policy-change")
            elif eff_own is None:
                self.policies.delete_disk_snapshot(self._provider, tree.root_cid, reason="user-policy-reset")
        # 若缩短或恢复默认 TTL，同时清理该目录旧分页缓存以防旧永久页残留
        if eff_own is None or (eff_own > 0):
            self.cache.invalidate_cids([cid_s])
        return pol

    def close(self) -> None:
        """服务关闭：停止后台线程、先把防抖中的修补快照立即落盘，再关闭客户端（不清缓存、不删盘）。"""
        self._closing.set()
        with self._star_warm_lock:
            sw_tm = self._star_warm_timer
            self._star_warm_timer = None
            sw_th = self._star_warm_thread
        if sw_tm is not None:
            try:
                sw_tm.cancel()
            except Exception:
                pass
        cur = threading.current_thread()
        if sw_th is not None and sw_th is not cur and sw_th.is_alive():
            sw_th.join(timeout=3.0)
        self.star_index.close()
        with self._persist_cv:
            self._persist_cv.notify_all()
        with self._recon_cv:
            self._recon_tasks.clear()
            self._recon_cv.notify_all()
        for t in (self._idx_warm_thread, self._persist_thread, self._recon_thread):
            if t is not None and t is not cur and t.is_alive():
                t.join(timeout=5.0)
        with self._persist_cv:
            if self._persist_thread is not None and not self._persist_thread.is_alive():
                self._persist_thread = None
        with self._recon_cv:
            if self._recon_thread is not None and not self._recon_thread.is_alive():
                self._recon_thread = None
        self._closing.clear()
        self.flush_pending_persists()
        self.reset_clients_only()

    def _ensure_client(self, kind: str) -> tuple[P115ApiClient, P115Gate]:
        cfg = self._cfg_getter()
        with self._client_lock:
            if kind == "read" and self._read_api is not None and self._read_gate is not None:
                return self._read_api, self._read_gate
            if kind == "meta" and self._meta_api is not None and self._meta_gate is not None:
                return self._meta_api, self._meta_gate
            if kind == "write" and self._write_api is not None and self._write_gate is not None:
                return self._write_api, self._write_gate
            acc_cfg = self._account_cfg()
            if self._cache_uid is None:
                try:
                    peek = _peek_cookie_uid(acc_cfg["cookie_path"])
                    if peek and peek != "default":
                        self._cache_uid = str(peek)
                except Exception:
                    pass
            # 交互翻页(read)短超时快速返回；统计/子树预热(meta)独立通道保留 1 次重试防偶发 fs_info_open 瞬时抖动中止建树
            is_meta = kind == "meta"
            is_read = kind == "read"
            api, gate = create_client(
                cookie_path=acc_cfg["cookie_path"],
                auth_cookie_path=acc_cfg["auth_cookie_path"],
                open_token_path=acc_cfg["open_token_path"],
                open_app_id=acc_cfg.get("open_app_id") or "",
                cookie_only=bool(acc_cfg.get("cookie_only", False)),
                rate=float(acc_cfg.get("rate") or 2.0),
                max_calls=0,
                retries=1 if is_meta else (1 if is_read else 2),
                timeout=22.0 if is_meta else (10.0 if is_read else 15.0),
                logger=self._logger,
            )
            if not self._is_master and getattr(gate, "pause", None) is not None:
                gate.pause._record_global = False
            if is_read:
                self._read_api, self._read_gate = api, gate
            elif is_meta:
                self._meta_api, self._meta_gate = api, gate
            else:
                self._write_api, self._write_gate = api, gate
            return api, gate

    def _cooldown_seconds(self) -> int:
        rem = 0.0
        now = time.monotonic()
        with self._client_lock:
            for g in (self._read_gate, self._meta_gate, self._write_gate):
                if g is not None and getattr(g, "pause", None) is not None:
                    rem = max(rem, float(getattr(g.pause, "until", 0.0) or 0.0) - now)
        return max(0, int(rem + 0.99)) if rem > 0.2 else 0

    def _raise_if_cooldown(self) -> None:
        cd = self._cooldown_seconds()
        if cd > 0:
            raise DriveBusyError(f"115 触发风控冷却中，请 {cd} 秒后再试", cooldown=cd)

    def _wrap_api_exc(self, exc: Exception) -> DriveError:
        if isinstance(exc, DriveError):
            return exc
        if isinstance(exc, FileNotFoundError):
            return DriveNotFoundError(str(exc) or "目标目录在云端已不存在")
        if isinstance(exc, HttpApiError) and exc.status_code >= 500:
            return DriveError(str(exc), status=exc.status_code)
        if isinstance(exc, CookieUnconfirmedError):
            return DriveError(str(exc), status=503)
        if isinstance(exc, BatchFatalError):
            raw_msg = str(exc)
            if not self._is_master:
                return DriveError(
                    f"115 账号「{self._account_label}」登录已失效，请重新扫码或粘贴新 Cookie: {raw_msg}",
                    status=424,
                    extra={"need_p115_login": True},
                )
            if ("找不到 cookie 文件" in raw_msg) or ("cookie 文件为空" in raw_msg):
                return DriveError(
                    "尚未登录 115 主账号，请点击扫码或粘贴 Cookie 接入",
                    status=424,
                    extra={"need_master_login": True, "unconfigured": True},
                )
            return DriveError(
                f"115 主账号登录已失效，请重新扫码或粘贴新 Cookie: {raw_msg}",
                status=424,
                extra={"need_master_login": True},
            )
        msg = str(exc)
        cd = self._cooldown_seconds()
        if cd > 0 or RISK_PAT.search(msg):
            return DriveBusyError(f"115 风控或频控限制，请稍后再试: {msg}", cooldown=cd or 30)
        return DriveError(msg, status=400)

    @contextmanager
    def _ro_conn(self) -> Iterator[Any]:
        cfg = self._cfg_getter()
        if not cfg.db_path.is_file():
            yield None
            return
        conn = connect(cfg.db_path, readonly=True)
        try:
            yield conn
        finally:
            conn.close()

    # ------------------------------------------------------------ 只读查询（无账号锁）

    def shortcuts(self, master_info: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """返回左侧快捷入口（全部文件 + 已配置映射列表 + 缓存空间信息），全程 0 次 115 API。"""
        cfg = self._cfg_getter()
        with self._ro_conn() as conn:
            scopes = self._load_scopes(conn, cfg)
        mi = master_info or {}
        return {
            "provider": self._provider,
            "provider_label": self._account_label,
            "configured": bool(mi.get("configured", True)),
            "uid_masked": str(mi.get("uid_masked") or ""),
            "profile": {
                "user_name": str(mi.get("user_name") or ""),
                "uid_masked": str(mi.get("uid_masked") or ""),
                "vip_level": str(mi.get("vip_level") or ""),
                "vip_expire_text": str(mi.get("vip_expire_text") or ""),
                "vip_active": bool(mi.get("vip_active")),
                "open_ready": bool(mi.get("open_ready")),
                "app": str(mi.get("app") or ""),
            },
            "root": {"cid": "0", "name": "全部文件"},
            "mappings": [
                {
                    "name": s.name,
                    "label": s.label,
                    "cid": s.cloud_cid,
                    "cloud_path": s.cloud_path,
                    "enabled": s.enabled,
                    "has_baseline": s.has_baseline,
                }
                for s in scopes
            ],
            "space": {
                "total": int(mi.get("space_total") or 0),
                "used": int(mi.get("space_used") or 0),
                "remaining": int(mi.get("space_remain") if mi.get("space_remain") is not None else (mi.get("space_remaining") or 0)),
            },
            "cooldown": self._cooldown_seconds(),
        }

    def list_flat(
        self,
        cid: str,
        *,
        order: str = "file_name",
        asc: bool = True,
        max_items: int = 5000,
        roots: Optional[Sequence[str]] = None,
        _retry: bool = True,
    ) -> dict[str, Any]:
        """平面显示：0 API 返回 cid 下子文件夹的全部后代（按父目录分组，广度优先，超出上限截断）。

        - 根层 cid 仅作为种子目录来源（或直接使用前端传入的当前页一级子目录 roots），不消耗 max_items 预算；
        - 数据源优先级：内存/磁盘子树快照（一次排序零分页开销） -> Emby 本地 SQLite 索引；
        - 两者都未命中时触发一次常规 list_dir 拉起后台建树，并返回明确状态 reason 供前端轮询或提示。
        """
        cid_s = _validate_cid(cid, field="cid", allow_root=True)
        if cid_s == "0":
            raise DriveError("根目录不支持平面显示，请先进入具体文件夹")
        eff_order = str(order or "file_name").strip()
        if eff_order not in ("file_name", "file_size", "user_utime", "file_type"):
            eff_order = "file_name"
        cap = max(100, min(int(max_items or 5000), 20000))
        clean_roots: list[str] = []
        if roots:
            seen_r: set[str] = set()
            for r in roots:
                rs = str(r or "").strip()
                if rs and rs != "0" and _CID_RE.match(rs) and rs not in seen_r:
                    seen_r.add(rs)
                    clean_roots.append(rs)
                    if len(clean_roots) >= 200:
                        break
        known_path = self.registry.get_dir_path(cid_s) or []
        pol = self._resolve_cache_policy(cid_s, known_path)
        tree = self._find_tree_or_disk(cid_s, pol)
        cfg = self._cfg_getter()
        with self._ro_conn() as conn:
            scopes = self._load_scopes(conn, cfg)
            fetch_all: Optional[Callable[[str, bool, int], Optional[tuple[list[dict[str, Any]], int, list[dict[str, str]], bool]]]] = None
            source = ""
            root_path: list[dict[str, str]] = []
            if tree is not None:
                snap = tree
                root_path = snap.get_ancestors(cid_s)

                def fetch_all(c: str, dirs_only: bool, remain: int) -> Optional[tuple[list[dict[str, Any]], int, list[dict[str, str]], bool]]:
                    pg = snap.list_folder_all(c, order=eff_order, asc=asc, dirs_only=dirs_only)
                    if pg is None:
                        return None
                    items_all = pg["items"]
                    cnt = int(pg["count"])
                    pnodes = list(pg.get("path") or [])
                    if remain >= 0 and len(items_all) > remain:
                        return items_all[:remain], cnt, pnodes, True
                    return items_all, cnt, pnodes, False

                source = "tree"
            elif not self._is_live_bypassed(cid_s):
                probe = self.emby_index.list_dir(
                    conn, scopes, cid_s, offset=0, limit=1, order=eff_order, asc=asc,
                    root_ancestors_fn=self.registry.get_dir_path,
                )
                if probe is not None:
                    root_path = list(probe.get("path") or [])

                    def fetch_all(c: str, dirs_only: bool, remain: int) -> Optional[tuple[list[dict[str, Any]], int, list[dict[str, str]], bool]]:
                        off = 0
                        cnt = 0
                        group: list[dict[str, Any]] = []
                        pnodes: list[dict[str, str]] = []
                        hit_any = False
                        trunc = False
                        while True:
                            pg = self.emby_index.list_dir(
                                conn, scopes, c, offset=off, limit=200, order=eff_order, asc=asc,
                                dirs_only=dirs_only, root_ancestors_fn=self.registry.get_dir_path,
                            )
                            if pg is None:
                                return None if not hit_any else (group, cnt, pnodes, trunc)
                            hit_any = True
                            page_items = list(pg.get("items") or [])
                            cnt = int(pg.get("count") or 0)
                            pnodes = list(pg.get("path") or pnodes)
                            off += len(page_items)
                            if remain >= 0:
                                left = remain - len(group)
                                if len(page_items) > left:
                                    page_items = page_items[: max(0, left)]
                                    trunc = True
                            group.extend(page_items)
                            if trunc or not page_items or off >= cnt:
                                break
                        return group, cnt, pnodes, trunc

                    source = "sqlite"

            if fetch_all is not None:
                if root_path:
                    self.registry.remember_dir_path(cid_s, root_path)
                # 根层只取待展开的子文件夹种子，绝不消耗 cap 预算
                seed_dirs: list[str] = []
                if clean_roots:
                    seed_dirs = list(clean_roots)
                else:
                    root_dirs_res = fetch_all(cid_s, True, -1)
                    if root_dirs_res is not None:
                        seed_dirs = [str(it.get("id") or "") for it in root_dirs_res[0] if it.get("id")]

                children: dict[str, list[dict[str, Any]]] = {}
                counts: dict[str, int] = {}
                total = 0
                truncated = False
                queue: deque[str] = deque(seed_dirs)
                seen: set[str] = {cid_s, *seed_dirs}
                while queue and not truncated:
                    if total >= cap:
                        truncated = True
                        break
                    pcid = queue.popleft()
                    remain = cap - total
                    res_dir = fetch_all(pcid, False, remain)
                    if res_dir is None:
                        continue
                    group, cnt, path_nodes, dir_trunc = res_dir
                    if dir_trunc:
                        truncated = True
                    if path_nodes:
                        self.registry.remember_dir_path(pcid, path_nodes)
                    self.registry.remember_items(group, fallback_pid=pcid, parent_path_nodes=path_nodes)
                    _, decorated = decorate_page_items(scopes, cfg, pcid, path_nodes, group)
                    self.star_index.overlay_items(decorated)
                    children[pcid] = decorated
                    counts[pcid] = cnt
                    total += len(decorated)
                    for it in decorated:
                        did = str(it.get("id") or "")
                        if it.get("is_dir") and did and did not in seen:
                            seen.add(did)
                            queue.append(did)
                return {
                    "cid": cid_s,
                    "ready": True,
                    "source": source,
                    "path": root_path,
                    "children": children,
                    "counts": counts,
                    "total": total,
                    "folders": len(children),
                    "truncated": truncated or bool(queue),
                    "max_items": cap,
                    "star_rev": self.star_index.star_rev,
                    "cooldown": self._cooldown_seconds(),
                }

        # 未命中任何 0-API 数据源：先检风控冷却，再走一次常规列表拉起后台单飞建树
        cd_now = self._cooldown_seconds()
        if cd_now > 0:
            return {
                "cid": cid_s,
                "ready": False,
                "tree_warming": False,
                "tree_oversized": False,
                "reason": "cooldown",
                "cooldown": cd_now,
            }
        res = self.list_dir(cid_s, offset=0, limit=100, order=eff_order, asc=asc)
        if _retry and (res.get("tree_cached") or res.get("sqlite_index")):
            return self.list_flat(cid_s, order=eff_order, asc=asc, max_items=cap, roots=clean_roots, _retry=False)
        warming = bool(res.get("tree_warming")) or self.subtree_cache.is_warming(cid_s)
        oversized = self.subtree_cache.is_oversized(cid_s)
        cd_after = self._cooldown_seconds()
        # 识别仅含 Emby 映射根的容器目录（list_dir 会主动跳过云端全量平铺）
        res_items = res.get("items") or []
        is_emby_container = bool(res_items) and all(it.get("is_dir") and it.get("ctrl") == "root" for it in res_items)
        if warming:
            reason = "warming"
        elif cd_after > 0:
            reason = "cooldown"
        elif is_emby_container:
            reason = "emby_container"
        elif oversized:
            reason = "oversized"
        else:
            reason = "busy"
        return {
            "cid": cid_s,
            "ready": False,
            "tree_warming": warming,
            "tree_oversized": oversized,
            "reason": reason,
            "cooldown": cd_after,
        }

    def list_dir(
        self,
        cid: str,
        *,
        offset: int = 0,
        limit: int = 100,
        order: str = "file_name",
        asc: bool = True,
        folders_first: bool = True,
        dirs_only: bool = False,
        force: bool = False,
        local_only: bool = False,
    ) -> dict[str, Any]:
        if local_only and force:
            raise DriveError("local_only 与 force 不能同时启用", status=400)
        cid_s = _validate_cid(cid, field="cid", allow_root=True)
        off = max(0, int(offset or 0))
        max_lim = 2000 if local_only else 200
        lim = max(1, min(int(limit or 100), max_lim))
        eff_order = str(order or "file_name").strip()
        if eff_order not in ("file_name", "file_size", "user_utime", "file_type"):
            eff_order = "file_name"
        key = ("l", cid_s, eff_order, bool(asc), bool(folders_first), bool(dirs_only), off, lim)
        known_path = self.registry.get_dir_path(cid_s) or []
        pol = self._resolve_cache_policy(cid_s, known_path)

        # 1) 依次优先命中：内存子树 -> 轻量索引定位的永久/长效磁盘树 -> Emby 本地 SQLite 实时索引（均 0 次 115 API！）
        #    强制刷新（force）语义（缓存根治）：
        #      - cid 在某棵树内且不是树根：立即单层实时对账 + 后台只重扫该 cid 子树嫁接回父树（不删父树盘、不淘汰父树）；
        #      - cid 是树根：继续用旧树服务，后台全量重建完成后原子替换落盘（绝不先删盘）；
        #      - 不在任何树内：只失效便宜缓存并短暂绕过 SQLite 直连云端。
        force_rebuilding = False
        if cid_s == "0":
            if force:
                self.cache.invalidate_cids(["0"])
        else:
            hit_tree = self._find_tree_or_disk(cid_s, pol)
            if force:
                if hit_tree is not None:
                    force_rebuilding = self._force_refresh_in_tree(hit_tree, cid_s)
                    hit_tree = self.subtree_cache.find_tree(cid_s) or hit_tree
                else:
                    self._invalidate_cheap([cid_s], [known_path])
                    self._mark_live_bypass([cid_s], ttl=300.0)
            if hit_tree is not None:
                raw_page = hit_tree.list_folder(
                    cid_s,
                    offset=off,
                    limit=lim,
                    order=eff_order,
                    asc=asc,
                    folders_first=folders_first,
                    dirs_only=dirs_only,
                )
                path_nodes = raw_page.get("path") or []
                pol = self._resolve_cache_policy(cid_s, path_nodes)
                self.registry.remember_dir_path(cid_s, path_nodes)
                self.registry.remember_items(raw_page.get("items") or [], fallback_pid=cid_s, parent_path_nodes=path_nodes)
                cfg = self._cfg_getter()
                with self._ro_conn() as conn:
                    scopes = self._load_scopes(conn, cfg)
                    dir_scope, decorated = decorate_page_items(scopes, cfg, cid_s, path_nodes, raw_page.get("items") or [])
                self.star_index.overlay_items(decorated)
                if not local_only:
                    self._maybe_bg_warm_stars()
                rem_tree = hit_tree.remaining_ttl()
                exp_ts = int(time.time() + rem_tree) if rem_tree > 0.0 else 0
                t_root = hit_tree.root_cid
                rebuilding = force_rebuilding or self.subtree_cache.is_warming(t_root)
                with hit_tree._op_lock:
                    dir_dirty = cid_s in hit_tree.dirty_cids or hit_tree.needs_full_rebuild
                if dir_dirty and not local_only and not self.is_reconcile_pending(t_root) and not rebuilding:
                    self._enqueue_reconcile(t_root, delay=1.0, source="read-dirty")
                return {
                    "cid": cid_s,
                    "path": path_nodes,
                    "count": int(raw_page.get("count") or 0),
                    "offset": off,
                    "limit": lim,
                    "items": decorated,
                    "scope": dir_scope,
                    "from_cache": not force,
                    "tree_cached": True,
                    # 后台全量重建 / 对账进行中时保持 warming=True，前端据此继续轮询并对比 cache_rev
                    "tree_warming": bool(rebuilding),
                    "tree_dirty": bool(dir_dirty),
                    "tree_reconciling": self.is_reconcile_pending(t_root),
                    "tree_root": t_root,
                    "cache_rev": self._cache_rev_token(hit_tree),
                    "star_rev": self.star_index.star_rev,
                    "sqlite_index": False,
                    "cache_policy": pol,
                    "cache_expires_at": exp_ts,
                    "cooldown": self._cooldown_seconds(),
                }

            # 1b) Emby 映射库零 API 本地 SQLite 直读（1.82 PB / 十万级大库 0 API 毫秒级秒开，手动刷新时短暂回源云端）
            if self._is_master and not self._is_live_bypassed(cid_s):
                cfg = self._cfg_getter()
                with self._ro_conn() as conn:
                    scopes = self._load_scopes(conn, cfg)
                    sq_page = self.emby_index.list_dir(
                        conn,
                        scopes,
                        cid_s,
                        offset=off,
                        limit=lim,
                        order=eff_order,
                        asc=asc,
                        folders_first=folders_first,
                        dirs_only=dirs_only,
                        root_ancestors_fn=self.registry.get_dir_path,
                    )
                    if sq_page is not None:
                        path_nodes = sq_page.get("path") or []
                        pol = self._resolve_cache_policy(cid_s, path_nodes)
                        self.registry.remember_dir_path(cid_s, path_nodes)
                        self.registry.remember_items(sq_page.get("items") or [], fallback_pid=cid_s, parent_path_nodes=path_nodes)
                        dir_scope, decorated = decorate_page_items(scopes, cfg, cid_s, path_nodes, sq_page.get("items") or [])
                        self.star_index.overlay_items(decorated)
                        if not local_only:
                            self._maybe_bg_warm_stars()
                        return {
                            "cid": cid_s,
                            "path": path_nodes,
                            "count": int(sq_page.get("count") or 0),
                            "offset": off,
                            "limit": lim,
                            "items": decorated,
                            "scope": dir_scope,
                            "from_cache": True,
                            "tree_cached": False,
                            "tree_warming": False,
                            "sqlite_index": True,
                            "cache_rev": str(sq_page.get("cache_rev") or "s:0"),
                            "star_rev": self.star_index.star_rev,
                            "cache_policy": pol,
                            "cooldown": self._cooldown_seconds(),
                        }

        # local_only 硬守卫：未命中子树缓存与 Emby SQLite 索引时，绝不回源打 115 云端 API
        if local_only:
            raise DriveError("本地目录树缓存或索引未命中，已跳过 115 云端回源", status=409, extra={"local_miss": True})

        _SYS_ROOT_ORDER = {"手机相册": 0, "云下载": 1, "最近接收": 2}

        def _sort_direct_items(items_in: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
            arr = [dict(x) for x in items_in]
            if not arr:
                return arr
            if folders_first:
                dirs_all = [x for x in arr if x.get("is_dir")]
                files_all = [x for x in arr if not x.get("is_dir")]
                top_dirs = [x for x in dirs_all if int(x.get("is_top") or 0)]
                if cid_s == "0":
                    sys_dirs = [
                        x for x in dirs_all
                        if not int(x.get("is_top") or 0) and str(x.get("name") or "") in _SYS_ROOT_ORDER
                    ]
                    sys_dirs.sort(key=lambda x: _SYS_ROOT_ORDER[str(x.get("name") or "")])
                    norm_dirs = [
                        x for x in dirs_all
                        if not int(x.get("is_top") or 0) and str(x.get("name") or "") not in _SYS_ROOT_ORDER
                    ]
                else:
                    sys_dirs = []
                    norm_dirs = [x for x in dirs_all if not int(x.get("is_top") or 0)]
                top_files = [x for x in files_all if int(x.get("is_top") or 0)]
                norm_files = [x for x in files_all if not int(x.get("is_top") or 0)]
                return top_dirs + sys_dirs + norm_dirs + top_files + norm_files
            user_top = [x for x in arr if int(x.get("is_top") or 0)]
            if cid_s == "0":
                sys_dirs = [
                    x for x in arr
                    if x.get("is_dir") and not int(x.get("is_top") or 0) and str(x.get("name") or "") in _SYS_ROOT_ORDER
                ]
                sys_dirs.sort(key=lambda x: _SYS_ROOT_ORDER[str(x.get("name") or "")])
                rest = [
                    x for x in arr
                    if not int(x.get("is_top") or 0) and not (x.get("is_dir") and str(x.get("name") or "") in _SYS_ROOT_ORDER)
                ]
                return user_top + sys_dirs + rest
            rest = [x for x in arr if not int(x.get("is_top") or 0)]
            return user_top + rest

        page_ttl = (
            0.0
            if pol["is_permanent"]
            else (float(pol["effective_ttl"]) if pol["source"] != "default" else self.cache.list_ttl)
        )

        # 根目录（cid="0"）：一次拉齐全部根条目（常规 <=200 项仅 1 次 API）并在全量上执行五段置顶排序再分页切片，
        # 确保无论自定义每页多少条，用户置顶与「手机相册 / 云下载 / 最近接收」三大系统目录始终稳定置顶在第一页，翻页 0 API；
        # 超大根目录（off + lim > 2000）整页回落至 115 原生偏移分页，避免 2000 边界跨页漏项。
        use_full_root = cid_s == "0" and (off + lim) <= 2000
        if use_full_root:
            root_key = ("l_root", eff_order, bool(asc), bool(folders_first), bool(dirs_only))

            def _fetch_root() -> dict[str, Any]:
                should_disk_page = DirCachePolicyStore.should_persist_disk(pol["effective_ttl"], pol["source"])
                is_disk_default = (
                    should_disk_page
                    and not force
                    and not dirs_only
                    and eff_order == "file_name"
                    and bool(asc)
                    and bool(folders_first)
                )
                if is_disk_default:
                    disk_pg = self.policies.load_disk_snapshot(self._page_provider, "0", effective_ttl=pol["effective_ttl"])
                    if disk_pg is not None and isinstance(disk_pg[0], dict) and disk_pg[0].get("full_root"):
                        return dict(disk_pg[0])
                self._raise_if_cooldown()
                with self._read_lane.acquire():
                    self._raise_if_cooldown()
                    try:
                        api, _ = self._ensure_client("read")
                        first = api.list_dir_page(
                            "0",
                            offset=0,
                            limit=200,
                            order=eff_order,
                            asc=asc,
                            folders_first=folders_first,
                            dirs_only=dirs_only,
                        )
                        all_rows = list(first.get("items") or [])
                        tot_c = int(first.get("count") or len(all_rows))
                        cur_off = len(all_rows)
                        while tot_c > cur_off and cur_off < 2000:
                            nxt = api.list_dir_page(
                                "0",
                                offset=cur_off,
                                limit=200,
                                order=eff_order,
                                asc=asc,
                                folders_first=folders_first,
                                dirs_only=dirs_only,
                            )
                            batch = list(nxt.get("items") or [])
                            if not batch:
                                break
                            all_rows.extend(batch)
                            cur_off += len(batch)
                            if len(batch) < 200:
                                break
                    except Exception as exc:
                        raise self._wrap_api_exc(exc) from exc
                sorted_all = _sort_direct_items(all_rows)
                bundle = {
                    **first,
                    "items": sorted_all,
                    "count": max(tot_c, len(sorted_all)),
                    "full_root": True,
                }
                if should_disk_page and not dirs_only and eff_order == "file_name" and bool(asc) and bool(folders_first):
                    try:
                        self.policies.save_disk_snapshot(self._page_provider, "0", bundle)
                    except Exception:
                        pass
                return bundle

            raw_page, from_cache = self.cache.get_or_fetch(
                root_key,
                ttl=page_ttl,
                force=bool(force),
                owner_cid="0",
                fetch_fn=_fetch_root,
                ancestors_fn=lambda d: [n.get("cid", "") for n in (d.get("path") or [])],
            )
            path_nodes = raw_page.get("path") or []
            pol = self._resolve_cache_policy(cid_s, path_nodes)
            raw_items = [dict(x) for x in (raw_page.get("items") or [])[off : off + lim]]
        else:
            def _fetch() -> dict[str, Any]:
                # 永久或长效缓存目录（含百万级 PB 超大容器如 萌新群_RIP / #Best_Media）：
                # 首页列表直接落盘持久化，即使超限无法建整棵子树，服务重启依然 0 API 毫秒秒开！
                should_disk_page = DirCachePolicyStore.should_persist_disk(pol["effective_ttl"], pol["source"])
                is_disk_first_page = (
                    should_disk_page
                    and not force
                    and off == 0
                    and not dirs_only
                    and eff_order == "file_name"
                    and bool(asc)
                    and bool(folders_first)
                )
                if is_disk_first_page:
                    disk_pg = self.policies.load_disk_snapshot(self._page_provider, cid_s, effective_ttl=pol["effective_ttl"])
                    if disk_pg is not None and isinstance(disk_pg[0], dict):
                        cached_pg = dict(disk_pg[0])
                        if int(cached_pg.get("limit") or 0) >= lim or int(cached_pg.get("count") or 0) <= len(cached_pg.get("items") or []):
                            cached_pg["items"] = list(cached_pg.get("items") or [])[:lim]
                            cached_pg["_from_disk"] = True
                            return cached_pg
                self._raise_if_cooldown()
                with self._read_lane.acquire():
                    self._raise_if_cooldown()
                    try:
                        api, _ = self._ensure_client("read")
                        fetched = api.list_dir_page(
                            cid_s,
                            offset=off,
                            limit=lim,
                            order=eff_order,
                            asc=asc,
                            folders_first=folders_first,
                            dirs_only=dirs_only,
                        )
                    except Exception as exc:
                        raise self._wrap_api_exc(exc) from exc
                if should_disk_page and off == 0 and not dirs_only and eff_order == "file_name" and bool(asc) and bool(folders_first):
                    try:
                        self.policies.save_disk_snapshot(self._page_provider, cid_s, {"limit": lim, **fetched})
                    except Exception:
                        pass
                return fetched

            raw_page, from_cache = self.cache.get_or_fetch(
                key,
                ttl=page_ttl,
                force=bool(force),
                owner_cid=cid_s,
                fetch_fn=_fetch,
                ancestors_fn=lambda d: [n.get("cid", "") for n in (d.get("path") or [])],
            )
            path_nodes = raw_page.get("path") or []
            pol = self._resolve_cache_policy(cid_s, path_nodes)
            raw_items = _sort_direct_items(raw_page.get("items") or [])
        # 若子文件夹已在子树缓存或目录统计缓存中，直接回填精确大小（0 API）
        for it in raw_items:
            if it.get("is_dir") and not it.get("size_ready"):
                sub_id = str(it.get("id") or "")
                th = self.subtree_cache.find_item(sub_id)
                if th is not None and th.get("is_dir") and th.get("size_ready"):
                    it["size"] = int(th.get("size") or 0)
                    it["file_count"] = int(th.get("file_count") or 0)
                    it["folder_count"] = int(th.get("folder_count") or 0)
                    it["size_ready"] = True
                    continue
                ds = self._get_dir_stat(sub_id)
                if ds is not None:
                    it.update(ds)

        cfg = self._cfg_getter()
        is_real_live = (not from_cache) and (not bool(raw_page.get("_from_disk")))
        if is_real_live:
            self.star_index.absorb_live_items(raw_items)
        with self._ro_conn() as conn:
            scopes = self._load_scopes(conn, cfg)
            # 用本地 SQLite 零 API 回填所有 Emby 映射根及其中间聚合父目录（如 01.Emby_Movies_Done）大小
            self.emby_index.backfill_mapping_root_sizes(conn, scopes, raw_items, parent_path_nodes=path_nodes)
            dir_scope, decorated = decorate_page_items(scopes, cfg, cid_s, path_nodes, raw_items)
        self.star_index.overlay_items(decorated, from_live=is_real_live)
        self._maybe_bg_warm_stars()

        # 若当前页已涵盖本目录全部子项且所有子目录都已有精确大小，顺手向上汇总记录本目录大小（0 API）
        tot_cnt = int(raw_page.get("count") or 0)
        if cid_s != "0" and off == 0 and not dirs_only and tot_cnt <= len(raw_items):
            if all((not it.get("is_dir")) or it.get("size_ready") for it in raw_items):
                sb = sum(max(0, int(it.get("size") or 0)) for it in raw_items)
                sf = sum(int(it.get("file_count") or 0) if it.get("is_dir") else 1 for it in raw_items)
                sd = sum((int(it.get("folder_count") or 0) + 1) for it in raw_items if it.get("is_dir"))
                self._remember_dir_stat(
                    cid_s,
                    size=sb,
                    file_count=sf,
                    folder_count=sd,
                    ttl=0.0 if pol["is_permanent"] else float(pol["effective_ttl"]),
                )

        self.registry.remember_dir_path(cid_s, path_nodes)
        self.registry.remember_items(raw_items, fallback_pid=cid_s, parent_path_nodes=path_nodes)

        # 2) 仅对非根目录子文件夹（cid != "0"）首页触发后台单飞子树预热（根目录永不扫全盘！）
        #    若该目录直接子项全都是 Emby 映射根（如 01.Emby_Movies_Done），子项全部走本地 SQLite 0-API，跳过冗余云端平铺！
        emby_root_cids = {s.cloud_cid for s in scopes if s.enabled and s.has_baseline and s.cloud_cid}
        all_children_are_emby_roots = (
            tot_cnt > 0
            and tot_cnt <= len(raw_items)
            and all(it.get("is_dir") and str(it.get("id") or "") in emby_root_cids for it in raw_items)
        )
        tree_cached = False
        tree_warming = False
        if cid_s != "0" and off == 0 and not dirs_only and not all_children_are_emby_roots and self._cooldown_seconds() == 0:
            # 首次进入（或该目录尚无任何覆盖它的内存/磁盘父树）：后台单飞建树；
            # 父树存在时 trigger_warmup 直接返回，绝不再为子目录另建独立小树
            tree_warming = self._start_tree_build(
                cid_s,
                path_nodes,
                initial_items=raw_items,
                total_count=tot_cnt,
            )
            if not tree_warming and self.subtree_cache.find_tree(cid_s) is not None:
                tree_cached = True

        return {
            "cid": cid_s,
            "path": path_nodes,
            "count": tot_cnt,
            "offset": off,
            "limit": lim,
            "items": decorated,
            "scope": dir_scope,
            "from_cache": from_cache,
            "tree_cached": tree_cached,
            "tree_warming": tree_warming,
            "tree_oversized": bool((not tree_warming) and (not tree_cached) and cid_s != "0" and self.subtree_cache.is_oversized(cid_s)),
            "sqlite_index": False,
            "cache_rev": self._cache_rev_token(self.subtree_cache.find_tree(cid_s) if tree_cached else None),
            "star_rev": self.star_index.star_rev,
            "cache_policy": pol,
            "cache_expires_at": (
                int(time.time() + (self.subtree_cache.find_tree(cid_s).remaining_ttl() if tree_cached and self.subtree_cache.find_tree(cid_s) is not None else (self.cache.get_remaining_ttl(key) or 0.0)))
                if not pol["is_permanent"]
                and (
                    (tree_cached and self.subtree_cache.find_tree(cid_s) is not None and self.subtree_cache.find_tree(cid_s).remaining_ttl() > 0.0)
                    or ((self.cache.get_remaining_ttl(key) or 0.0) > 0.0)
                )
                else 0
            ),
            "cooldown": self._cooldown_seconds(),
        }

    def search(
        self,
        cid: str,
        keyword: str,
        *,
        offset: int = 0,
        limit: int = 100,
        force: bool = False,
        local_only: bool = False,
    ) -> dict[str, Any]:
        if local_only and force:
            raise DriveError("local_only 与 force 不能同时启用", status=400)
        cid_s = _validate_cid(cid, field="cid", allow_root=True)
        kw = str(keyword or "").strip()
        if not kw:
            raise DriveError("请输入搜索关键词", status=400)
        off = max(0, int(offset or 0))
        max_lim = 2000 if local_only else 200
        lim = max(1, min(int(limit or 100), max_lim))

        # 优先在已就绪的子树内存快照内做 0-API 递归秒搜（免消耗 115 搜索接口额度与风控风险）
        tree_cached = False
        sub_res: Optional[dict[str, Any]] = None
        if not force and cid_s != "0":
            sub_tree = self.subtree_cache.find_tree(cid_s)
            if sub_tree is not None and not sub_tree.is_dirty_within(cid_s):
                sub_res = sub_tree.search_subtree(cid_s, kw, offset=off, limit=lim)

        if sub_res is not None:
            raw_res = sub_res
            from_cache = True
            tree_cached = True
            path_nodes = sub_res.get("path") or self.registry.get_dir_path(cid_s) or []
            self.registry.remember_items(raw_res.get("items") or [], fallback_pid=cid_s)
        elif local_only:
            raise DriveError("本地子树缓存未命中，已跳过 115 云端搜索", status=409, extra={"local_miss": True})
        else:
            key = ("s", cid_s, kw, off, lim)

            def _fetch() -> dict[str, Any]:
                self._raise_if_cooldown()
                with self._read_lane.acquire():
                    self._raise_if_cooldown()
                    try:
                        api, _ = self._ensure_client("read")
                        return api.search_page(kw, cid=cid_s, offset=off, limit=lim)
                    except Exception as exc:
                        raise self._wrap_api_exc(exc) from exc

            raw_res, from_cache = self.cache.get_or_fetch(
                key,
                ttl=self.cache.search_ttl,
                force=bool(force),
                owner_cid=cid_s,
                fetch_fn=_fetch,
            )
            self.registry.remember_items(raw_res.get("items") or [], fallback_pid=cid_s)
            path_nodes = self.registry.get_dir_path(cid_s) or []

        cfg = self._cfg_getter()
        is_live_s = (not from_cache) and (not tree_cached)
        if is_live_s:
            self.star_index.absorb_live_items(raw_res.get("items") or [])
        with self._ro_conn() as conn:
            scopes = self._load_scopes(conn, cfg)
            dir_scope, decorated = decorate_page_items(
                scopes, cfg, cid_s, path_nodes, raw_res.get("items") or [], is_search=True
            )
        self.star_index.overlay_items(decorated, from_live=is_live_s)

        return {
            "cid": cid_s,
            "keyword": kw,
            "path": path_nodes,
            "count": int(raw_res.get("count") or 0),
            "offset": off,
            "limit": lim,
            "items": decorated,
            "scope": dir_scope,
            "from_cache": from_cache,
            "tree_cached": tree_cached,
            "star_rev": self.star_index.star_rev,
            "cooldown": self._cooldown_seconds(),
        }

    def list_filtered(
        self,
        cid: str,
        spec: FileFilter,
        *,
        offset: int = 0,
        limit: int = 200,
        order: str = "file_name",
        asc: bool = True,
        force: bool = False,
        local_only: bool = False,
    ) -> dict[str, Any]:
        """
        非根目录递归文件筛选（绝不修改 list_dir 主流程、不使用 SQLite 作为结果源、不主动触发建树）：
          - 禁止 cid="0" 全盘递归筛选（400）；
          - 非 force 且命中未脏子树 -> filter_source="tree" (0 API，local_only 允许单块最高 2000)；
          - 否则 local_only=True -> 409 local_miss；
          - 否则 -> filter_source="live"（115 原生单页递归筛选，严格 1 次 API/页，缓存沿用 search_ttl，不套永久策略/不落盘）。
        """
        if local_only and force:
            raise DriveError("local_only 与 force 不能同时启用", status=400)
        cid_s = _validate_cid(cid, field="cid", allow_root=True)
        if cid_s == "0":
            raise DriveError("115 根目录不允许全盘递归筛选，请先进入子目录", status=400)
        off = max(0, int(offset or 0))
        eff_order = str(order or "file_name").strip()
        if eff_order not in ("file_name", "file_size", "user_utime", "file_type"):
            eff_order = "file_name"

        tree_cached = False
        filter_source = "live"
        cache_rev = ""
        sub_res: Optional[dict[str, Any]] = None
        sub_tree: Optional[P115SubtreeSnapshot] = None

        if not force:
            pol = self._resolve_cache_policy(cid_s, self.registry.get_dir_path(cid_s) or [])
            sub_tree = self._find_tree_or_disk(cid_s, pol)
            if sub_tree is not None and not sub_tree.is_dirty_within(cid_s):
                lim_tree = max(1, min(int(limit or 200), 2000 if local_only else 200))
                sub_res = sub_tree.filter_files(
                    cid_s,
                    spec,
                    offset=off,
                    limit=lim_tree,
                    order=eff_order,
                    asc=bool(asc),
                )

        if sub_res is not None:
            raw_res = sub_res
            lim = int(sub_res.get("limit") or limit or 200)
            from_cache = True
            tree_cached = True
            filter_source = "tree"
            path_nodes = sub_res.get("path") or self.registry.get_dir_path(cid_s) or []
            if path_nodes:
                self.registry.remember_dir_path(cid_s, path_nodes)
            self.registry.remember_items(raw_res.get("items") or [], fallback_pid=cid_s)
            cache_rev = self._cache_rev_token(sub_tree)
        elif local_only:
            raise DriveError("本地子树缓存未命中，已跳过 115 云端筛选", status=409, extra={"local_miss": True})
        else:
            lim = max(1, min(int(limit or 200), 200))
            key = ("f", cid_s, spec.file_type, spec.suffix, eff_order, bool(asc), off, lim)

            def _fetch() -> dict[str, Any]:
                self._raise_if_cooldown()
                with self._read_lane.acquire():
                    self._raise_if_cooldown()
                    try:
                        api, _ = self._ensure_client("read")
                        return api.list_filter_page(
                            cid_s,
                            file_type=spec.type_id,
                            suffix=spec.suffix,
                            offset=off,
                            limit=lim,
                            order=eff_order,
                            asc=bool(asc),
                            page_cap=200,
                            other_category_exts=spec.other_category_exts,
                        )
                    except Exception as exc:
                        raise self._wrap_api_exc(exc) from exc

            raw_res, from_cache = self.cache.get_or_fetch(
                key,
                ttl=self.cache.search_ttl,
                force=bool(force),
                owner_cid=cid_s,
                fetch_fn=_fetch,
                ancestors_fn=lambda d: [n.get("cid", "") for n in (d.get("path") or [])],
            )
            path_nodes = raw_res.get("path") or self.registry.get_dir_path(cid_s) or []
            if path_nodes:
                self.registry.remember_dir_path(cid_s, path_nodes)
            self.registry.remember_items(raw_res.get("items") or [], fallback_pid=cid_s)

        cfg = self._cfg_getter()
        is_live_f = (not from_cache) and (filter_source == "live")
        if is_live_f:
            self.star_index.absorb_live_items(raw_res.get("items") or [])
        with self._ro_conn() as conn:
            scopes = self._load_scopes(conn, cfg)
            dir_scope, decorated = decorate_page_items(
                scopes, cfg, cid_s, path_nodes, raw_res.get("items") or [], is_search=True
            )
        self.star_index.overlay_items(decorated, from_live=is_live_f)

        next_off = int(
            raw_res.get("next_offset")
            if raw_res.get("next_offset") is not None
            else (off + len(decorated))
        )
        return {
            "cid": cid_s,
            "path": path_nodes,
            "filter": spec.to_dict(),
            "recursive": True,
            "filter_source": filter_source,
            "count": int(raw_res.get("count") or 0),
            "offset": off,
            "limit": lim,
            "next_offset": next_off,
            "has_more": bool(raw_res.get("has_more")),
            "partial": False,
            "partial_reason": "",
            "scanning": False,
            "scan": {"dirs": 0, "entries": 0},
            "items": decorated,
            "scope": dir_scope,
            "from_cache": from_cache,
            "tree_cached": tree_cached,
            "tree_warming": False,
            "cache_rev": cache_rev,
            "star_rev": self.star_index.star_rev,
            "cooldown": self._cooldown_seconds(),
        }

    # ============================================================ 星标文件（账号级 StarIndex）

    def _refresh_star_index(self, *, force: bool = True) -> dict[str, Any]:
        """单飞拉取当前 115 账号全部星标文件并更新本地 StarIndex，同时登记注册表供跨目录操作使用。"""
        def _fetch_page(off: int, lim: int) -> dict[str, Any]:
            self._raise_if_cooldown()
            with self._read_lane.acquire():
                self._raise_if_cooldown()
                try:
                    api, _ = self._ensure_client("read")
                    pg = api.list_starred_page(offset=off, limit=lim)
                except Exception as exc:
                    raise self._wrap_api_exc(exc) from exc
            if pg.get("items"):
                self.registry.remember_items(pg["items"])
            return pg

        return self.star_index.refresh(_fetch_page, force=force)

    def _maybe_bg_warm_stars(self) -> None:
        """首次浏览目录或超过 6 小时未同步时，延迟 2s 在后台低优先级拉取一次星标索引（不与首屏目录争抢通道，关服可取消）。"""
        if self._closing.is_set() or self._cooldown_seconds() > 0:
            return
        with self._star_warm_lock:
            if self._star_warm_timer is not None:
                return
            if not self.star_index.should_bg_warm():
                return

            def _bg() -> None:
                with self._star_warm_lock:
                    self._star_warm_timer = None
                    self._star_warm_thread = threading.current_thread()
                try:
                    if self._closing.is_set() or self._cooldown_seconds() > 0:
                        return
                    try:
                        if not self._cfg_getter().db_path.parent.exists():
                            return
                    except Exception:
                        return
                    self._refresh_star_index(force=False)
                except Exception:
                    pass
                finally:
                    with self._star_warm_lock:
                        if self._star_warm_thread is threading.current_thread():
                            self._star_warm_thread = None

            try:
                tm = threading.Timer(2.0, _bg)
                tm.name = f"hub115-star-warm-{self._provider}"
                tm.daemon = True
                self._star_warm_timer = tm
                tm.start()
            except Exception:
                self._star_warm_timer = None

    def _lookup_item_for_star(self, fid: str) -> Optional[dict[str, Any]]:
        it = self.registry.get(fid)
        if it is not None and it.get("name"):
            return dict(it)
        sub = self.subtree_cache.find_item(fid)
        if sub is not None and sub.get("name"):
            return dict(sub)
        return None

    def list_starred(
        self,
        *,
        offset: int = 0,
        limit: int = 200,
        order: str = "star_time",
        asc: bool = False,
        file_filter: Optional[FileFilter] = None,
        q: str = "",
        force: bool = False,
        local_only: bool = False,
    ) -> dict[str, Any]:
        """列出当前 115 账号全部星标文件与文件夹（120s 内 0 API，支持排序、分类/后缀筛选与本地搜索）。"""
        if local_only and force:
            raise DriveError("local_only 与 force 不能同时启用", status=400)
        eff_order = str(order or "star_time").strip()
        if eff_order not in ("star_time", "file_name", "file_size", "user_utime", "file_type"):
            raise DriveError(f"不支持的星标排序字段: {eff_order!r}", status=400)

        from_cache = True
        served_stale = False
        if not local_only and self.star_index.needs_sync_refresh(force=force):
            st_cur = self.star_index.status()
            if self._cooldown_seconds() > 0 and not force and st_cur["fetched_at"] > 0:
                served_stale = True
            else:
                try:
                    self._refresh_star_index(force=force)
                    from_cache = False
                except Exception:
                    if not force and st_cur["fetched_at"] > 0:
                        served_stale = True
                    else:
                        raise

        res = self.star_index.query(
            offset=offset,
            limit=limit,
            order=eff_order,
            asc=bool(asc),
            file_filter=file_filter,
            q=q,
        )
        raw_items = res.get("items") or []
        if raw_items:
            self.registry.remember_items(raw_items)

        cfg = self._cfg_getter()
        with self._ro_conn() as conn:
            scopes = self._load_scopes(conn, cfg)
            dir_scope, decorated = decorate_page_items(scopes, cfg, "0", [], raw_items, is_search=True)
        for row in decorated:
            row["is_star"] = 1

        return {
            "cid": "0",
            "star_mode": True,
            "path": [],
            "count": int(res.get("count") or 0),
            "total_starred": int(res.get("total_starred") or 0),
            "offset": int(res.get("offset") or 0),
            "limit": int(res.get("limit") or limit),
            "has_more": bool(res.get("has_more")),
            "items": decorated,
            "scope": dir_scope,
            "from_cache": from_cache,
            "tree_cached": True,
            "tree_warming": False,
            "sqlite_index": False,
            "filter": file_filter.to_dict() if file_filter is not None else None,
            "filter_source": "tree" if file_filter is not None else "",
            "keyword": str(q or "").strip(),
            "cache_rev": f"star:{res['star_rev']}",
            "star_rev": int(res["star_rev"]),
            "fetched_at": int(res.get("fetched_at") or 0),
            "stale": bool(res.get("stale") or served_stale),
            "complete": bool(res.get("complete")),
            "cooldown": self._cooldown_seconds(),
        }

    def set_star(
        self,
        *,
        fids: Sequence[str],
        star: bool = True,
        from_cid: Optional[str] = None,
    ) -> dict[str, Any]:
        """
        设置或取消 115 文件/文件夹星标（O(k) 原地修补 StarIndex，绝不触发整树重扫、STRM 同步或 Emby 通知）。
        """
        del from_cid
        if not isinstance(star, bool):
            raise DriveError("star 参数必须为布尔值 (true / false)", status=400)
        fid_list = _validate_fids(list(fids))
        if not fid_list:
            raise DriveError("请至少选择一项", status=400)
        if len(fid_list) > 5000:
            raise DriveError(f"单次最多批量操作 5,000 项（当前 {len(fid_list)} 项）", status=400)

        self._raise_if_cooldown()
        with self._write_lane.acquire():
            self._raise_if_cooldown()
            try:
                api, _ = self._ensure_client("write")
                res = api.set_star(fid_list, star=star)
            except Exception as exc:
                partial_done = getattr(exc, "star_done", None)
                if partial_done:
                    self.star_index.apply_local_write(
                        partial_done,
                        star=star,
                        item_lookup=self._lookup_item_for_star,
                    )
                raise self._wrap_api_exc(exc) from exc

        done_ids = list(res.get("done") or [])
        uncertain_ids = list(res.get("uncertain") or [])
        failed_ids = list(res.get("failed") or [])

        if uncertain_ids:
            reconciled = False
            try:
                self._refresh_star_index()
                reconciled = True
            except Exception:
                reconciled = False
            if reconciled:
                for ufid in uncertain_ids:
                    in_star = self.star_index.has_id(ufid)
                    if in_star == star:
                        done_ids.append(ufid)
                    else:
                        failed_ids.append(ufid)
            else:
                failed_ids.extend(uncertain_ids)

        star_rev = self.star_index.star_rev
        if done_ids:
            star_rev = self.star_index.apply_local_write(
                done_ids,
                star=star,
                item_lookup=self._lookup_item_for_star,
            )
        if not done_ids and failed_ids:
            raise DriveError("设置星标失败（部分或全部文件在云端可能已被删除或暂时不可操作）", status=409)
        return {
            "ok": True,
            "star": star,
            "channel": str(res.get("channel") or ""),
            "done": done_ids,
            "failed": failed_ids,
            "star_rev": star_rev,
        }

    def get_item_info(self, fid: str, *, force: bool = False) -> dict[str, Any]:
        """单次请求获取文件或文件夹统计详情（2 分钟 LRU + single-flight 缓存），并附带 0 API Emby 受控与本地 STRM 数。"""
        fid_s = _validate_cid(fid, field="fid", allow_root=False)
        key = ("info", fid_s)

        if force:
            # 缓存根治：详情强制刷新只回源该条目详情，绝不淘汰其所在的整棵内存树（偏差较大时再标脏对账）
            sub_hit = None
        else:
            sub_hit = self.subtree_cache.find_item(fid_s)
            if sub_hit is None and not self._is_live_bypassed(fid_s):
                cfg_i = self._cfg_getter()
                with self._ro_conn() as conn_i:
                    scopes_i = self._load_scopes(conn_i, cfg_i)
                    sub_hit = self.emby_index.get_item_info(
                        conn_i,
                        scopes_i,
                        fid_s,
                        root_ancestors_fn=self.registry.get_dir_path,
                    )

        if sub_hit is not None:
            info, from_cache = sub_hit, True
        else:
            def _fetch() -> dict[str, Any]:
                self._raise_if_cooldown()
                # 详情统计（对百万级目录可达 16s）走独立 _meta_lane + _meta_api，绝不堵死前台目录翻页！
                with self._meta_lane.acquire():
                    self._raise_if_cooldown()
                    try:
                        api, _ = self._ensure_client("meta")
                        return api.get_item_info(fid_s)
                    except Exception as exc:
                        raise self._wrap_api_exc(exc) from exc

            info, from_cache = self.cache.get_or_fetch(
                key,
                ttl=600.0,
                force=bool(force),
                owner_cid=fid_s,
                fetch_fn=_fetch,
                ancestors_fn=lambda d: [n.get("cid", "") for n in (d.get("paths") or [])],
            )
            if info.get("is_dir"):
                self._remember_dir_stat(
                    fid_s,
                    size=int(info.get("size") or 0),
                    file_count=int(info.get("file_count") or 0),
                    folder_count=int(info.get("folder_count") or 0),
                    ttl=3600.0,
                )
                if force and not from_cache:
                    self._check_tree_drift(fid_s, info)

        # paths 是父级祖先链；计算目录自身或文件所在父目录的 Emby 受控状态与本地 STRM 数（0 API）
        parent_paths = info.get("paths") or []
        is_dir = bool(info.get("is_dir"))
        self_nodes = [*parent_paths, {"cid": fid_s, "name": str(info.get("name") or "")}] if is_dir else parent_paths
        parent_cid = str(parent_paths[-1]["cid"]) if parent_paths else "0"

        cfg = self._cfg_getter()
        local_strm = 0
        with self._ro_conn() as conn:
            scopes = self._load_scopes(conn, cfg)
            eff_scope = resolve_dir_scope(scopes, cfg, fid_s if is_dir else parent_cid, self_nodes)
            if eff_scope["controlled"] and conn is not None:
                ms = next((s for s in scopes if s.name == eff_scope["mapping"]), None)
                if ms is not None and ms.db_id is not None:
                    try:
                        if not is_dir:
                            row = conn.execute(
                                "SELECT COUNT(*) FROM master_files WHERE mapping_id = ? AND fid = ? "
                                "AND file_type = 'video' AND state IN ('synced', 'legacy')",
                                (ms.db_id, fid_s),
                            ).fetchone()
                            local_strm = int(row[0] or 0) if row else 0
                        elif eff_scope.get("is_root"):
                            row = conn.execute(
                                "SELECT COUNT(*) FROM master_files WHERE mapping_id = ? "
                                "AND file_type = 'video' AND state IN ('synced', 'legacy')",
                                (ms.db_id,),
                            ).fetchone()
                            local_strm = int(row[0] or 0) if row else 0
                        else:
                            row = conn.execute(
                                "WITH RECURSIVE sub(cid) AS ("
                                "  SELECT ? "
                                "  UNION ALL "
                                "  SELECT d.cid FROM master_dirs d JOIN sub s ON d.parent_cid = s.cid WHERE d.mapping_id = ?"
                                ") "
                                "SELECT COUNT(*) FROM master_files "
                                "WHERE mapping_id = ? AND file_type = 'video' AND state IN ('synced', 'legacy') "
                                "AND parent_cid IN (SELECT cid FROM sub)",
                                (fid_s, ms.db_id, ms.db_id),
                            ).fetchone()
                            local_strm = int(row[0] or 0) if row else 0
                    except Exception:
                        local_strm = 0

        cache_pol = self._resolve_cache_policy(fid_s, self_nodes) if is_dir else None
        if is_dir:
            self._remember_dir_stat(
                fid_s,
                size=int(info.get("size") or 0),
                file_count=int(info.get("file_count") or 0),
                folder_count=int(info.get("folder_count") or 0),
                ttl=0.0 if (cache_pol and cache_pol["is_permanent"]) else float((cache_pol or {}).get("effective_ttl") or 900),
            )
        return {
            **info,
            "parent_cid": parent_cid,
            "scope": eff_scope,
            "local_strm": local_strm,
            "cache_policy": cache_pol,
            "from_cache": from_cache,
            "cooldown": self._cooldown_seconds(),
        }

    def _check_tree_drift(self, fid_s: str, info: Mapping[str, Any]) -> None:
        """详情实时统计与树内统计偏差明显时：非树根目录排队定点嫁接，树根只标脏单层对账（绝不整树淘汰）。"""
        try:
            live_f = int(info.get("file_count") or 0)
            live_b = int(info.get("size") or 0)
            for tree in self.subtree_cache.find_trees_containing(fid_s):
                if fid_s not in tree.folder_ids:
                    continue
                tb, tf, _td = tree.folder_stats.get(fid_s, (0, 0, 0))
                if tf == live_f and (tb == live_b or live_b == 0):
                    continue
                self._log(
                    f"[hub115-cache] 详情统计与缓存树偏差 (cid={fid_s}, 树 {tf} 文件/{tb}B vs 实时 {live_f} 文件/{live_b}B)，排队对账"
                )
                if fid_s == tree.root_cid:
                    tree.mark_dirty([fid_s])
                    self._enqueue_reconcile(tree.root_cid, delay=1.0, source="info-drift-root")
                else:
                    self._enqueue_reconcile(
                        tree.root_cid, delay=1.0, grafts=[fid_s], graft_fallback_full=False, source="info-drift"
                    )
                self._schedule_persist([tree])
        except Exception:
            pass

    _MAX_LIVE_PARENT_PATH_LOOKUPS = 20

    def _resolve_dir_path_local(
        self,
        cid: str,
        *,
        conn: Any = None,
        scopes: Optional[Sequence[Any]] = None,
    ) -> Optional[list[dict[str, str]]]:
        """0-API 尝试从 ItemRegistry / 内存子树 / Emby SQLite（映射根路径已知时）解析目录完整祖先链。"""
        cid_s = _validate_cid(cid, field="cid", allow_root=True)
        if cid_s == "0":
            return []
        cached = self.registry.get_dir_path(cid_s)
        if cached is not None:
            return cached
        hit_tree = self.subtree_cache.find_tree(cid_s)
        if hit_tree is not None:
            with hit_tree._op_lock:
                nodes = hit_tree.get_ancestors(cid_s)
            if nodes:
                self.registry.remember_dir_path(cid_s, nodes)
                return nodes
        if self._is_master and conn is not None and scopes is not None:
            ms = self.emby_index._resolve_dir_mapping(conn, scopes, cid_s)
            if ms is not None and ms.db_id is not None:
                root_nodes = self.registry.get_dir_path(ms.cloud_cid)
                if root_nodes is None:
                    rt_tree = self.subtree_cache.find_tree(ms.cloud_cid)
                    if rt_tree is not None:
                        with rt_tree._op_lock:
                            root_nodes = rt_tree.get_ancestors(ms.cloud_cid)
                        if root_nodes:
                            self.registry.remember_dir_path(ms.cloud_cid, root_nodes)
                if root_nodes:
                    nodes = self.emby_index._build_path_nodes(
                        conn,
                        ms,
                        cid_s,
                        root_ancestors_fn=lambda _c, _rn=root_nodes: _rn,
                        strict=True,
                    )
                    if nodes:
                        self.registry.remember_dir_path(cid_s, nodes)
                        return nodes
        return None

    def _fetch_dir_path_live(self, cid_s: str) -> list[dict[str, str]]:
        self._raise_if_cooldown()
        with self._read_lane.acquire():
            try:
                api, _ = self._ensure_client("read")
                anc = api.get_dir_ancestors(cid_s)
            except Exception as exc:
                raise self._wrap_api_exc(exc) from exc
        nodes = [{"cid": str(c), "name": str(n)} for c, n in anc if c]
        self.registry.remember_dir_path(cid_s, nodes)
        return nodes

    def _ensure_dir_path(self, cid: str) -> list[dict[str, str]]:
        """获取目录完整祖先链（依次命中 ItemRegistry -> 内存子树 -> SQLite 祖先链 -> 1 次 live get_dir_ancestors）。"""
        cid_s = _validate_cid(cid, field="cid", allow_root=True)
        if cid_s == "0":
            return []
        local = self._resolve_dir_path_local(cid_s)
        if local is not None:
            return local
        if self._is_master:
            cfg = self._cfg_getter()
            with self._ro_conn() as conn:
                if conn is not None:
                    scopes = self._load_scopes(conn, cfg)
                    local = self._resolve_dir_path_local(cid_s, conn=conn, scopes=scopes)
                    if local is not None:
                        return local
                    ms = self.emby_index._resolve_dir_mapping(conn, scopes, cid_s)
                    if ms is not None and ms.db_id is not None and ms.cloud_cid and ms.cloud_cid != cid_s:
                        root_nodes = self._fetch_dir_path_live(ms.cloud_cid)
                        nodes = self.emby_index._build_path_nodes(
                            conn,
                            ms,
                            cid_s,
                            root_ancestors_fn=lambda _c, _rn=root_nodes: _rn,
                            strict=True,
                        )
                        if nodes:
                            self.registry.remember_dir_path(cid_s, nodes)
                            return nodes
        return self._fetch_dir_path_live(cid_s)

    def _resolve_item_parent_paths(
        self,
        items: Sequence[Mapping[str, Any]],
        fallback_cid: str,
    ) -> dict[str, list[dict[str, str]]]:
        """按每个条目真实的 parent_id 去重获取完整祖先链；单次操作预检 live 补查上限（<=20），超限直接 409。"""
        pids = {str(it.get("parent_id") or fallback_cid or "0") for it in items}
        pids.add(str(fallback_cid or "0"))
        out: dict[str, list[dict[str, str]]] = {}
        unresolved: list[str] = []
        sqlite_pending: list[tuple[str, Any]] = []  # (pid, MappingScopeInfo)
        sqlite_roots_needed: set[str] = set()

        cfg = self._cfg_getter() if self._is_master else None
        with (self._ro_conn() if self._is_master else nullcontext(None)) as conn:
            scopes = self._load_scopes(conn, cfg) if (conn is not None and cfg is not None) else None
            for pid in sorted(pids):
                hit = self._resolve_dir_path_local(pid, conn=conn, scopes=scopes)
                if hit is not None:
                    out[pid] = hit
                    continue
                if conn is not None and scopes is not None:
                    ms = self.emby_index._resolve_dir_mapping(conn, scopes, pid)
                    if ms is not None and ms.db_id is not None and ms.cloud_cid:
                        sqlite_pending.append((pid, ms))
                        sqlite_roots_needed.add(ms.cloud_cid)
                        continue
                unresolved.append(pid)

            live_targets = set(unresolved) | sqlite_roots_needed
            if len(live_targets) > self._MAX_LIVE_PARENT_PATH_LOOKUPS:
                raise DriveConflictError(
                    f"选中条目横跨 {len(live_targets)} 个未缓存文件夹（单次最多实时补查 {self._MAX_LIVE_PARENT_PATH_LOOKUPS} 个父目录），请分批操作"
                )

            if sqlite_roots_needed and conn is not None:
                root_map: dict[str, list[dict[str, str]]] = {}
                for rcid in sorted(sqlite_roots_needed):
                    root_map[rcid] = self._fetch_dir_path_live(rcid)
                for pid, ms in sqlite_pending:
                    rnodes = root_map.get(ms.cloud_cid) or []
                    nodes = self.emby_index._build_path_nodes(
                        conn,
                        ms,
                        pid,
                        root_ancestors_fn=lambda _c, _rn=rnodes: _rn,
                        strict=True,
                    )
                    if nodes:
                        self.registry.remember_dir_path(pid, nodes)
                        out[pid] = nodes
                    else:
                        unresolved.append(pid)

        for pid in unresolved:
            out[pid] = self._fetch_dir_path_live(pid)
        return out

    def _rehydrate_item_from_info(self, info: Mapping[str, Any], *, fallback_pid: str, trust_paths: bool) -> None:
        fid = str(info.get("id") or "").strip()
        if not fid:
            return
        paths = info.get("paths") or []
        pid = str(paths[-1]["cid"]) if paths and paths[-1].get("cid") else (fallback_pid or "0")
        node = {
            "id": fid,
            "parent_id": pid,
            "name": str(info.get("name") or ""),
            "is_dir": bool(info.get("is_dir")),
            "size": int(info.get("size") or 0),
            "sha1": str(info.get("sha1") or "").strip().upper(),
            "pickcode": str(info.get("pickcode") or "").strip(),
            "mtime": int(info.get("mtime") or 0),
        }
        self.registry.remember_items(
            [node],
            fallback_pid=pid,
            parent_path_nodes=paths if trust_paths else None,
        )

    def _get_items_or_rehydrate(
        self,
        fid_list: list[str],
        from_cid: str,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """从内存注册表读取条目；若因服务重启或 LRU 淘汰缺失，依次按内存子树、磁盘子树、SQLite（按 fid）与直接子项回填。"""
        items, missing = self.registry.get_many(fid_list)
        if not missing:
            return items, missing
        try:
            # 1) 内存子树按任意深度 fid 零 API 精准查找（支持跨子目录筛选/搜索结果）
            for mfid in list(missing):
                sub_info = self.subtree_cache.find_item(mfid)
                if sub_info is not None:
                    self._rehydrate_item_from_info(sub_info, fallback_pid=from_cid or "0", trust_paths=True)
            items, missing = self.registry.get_many(fid_list)
            if not missing:
                return items, missing

            # 2) from_cid 对应磁盘子树（任意深度按 fid 查找，不只看直接子项）
            if from_cid:
                pol = self._resolve_cache_policy(from_cid, self.registry.get_dir_path(from_cid) or [])
                hit_tree = self._find_tree_or_disk(from_cid, pol)
                if hit_tree is not None:
                    with hit_tree._op_lock:
                        pnodes = hit_tree.get_ancestors(from_cid)
                    if pnodes:
                        self.registry.remember_dir_path(from_cid, pnodes)
                    for mfid in list(missing):
                        sub_info = hit_tree.get_item_info(mfid)
                        if sub_info is not None:
                            self._rehydrate_item_from_info(sub_info, fallback_pid=from_cid, trust_paths=True)
                    items, missing = self.registry.get_many(fid_list)
                    if not missing:
                        return items, missing

            # 3) Emby SQLite 按 fid/cid 直接查表回填（任意深度，不限于 from_cid 直接子项，只登记缺失条目）
            if self._is_master and missing:
                cfg = self._cfg_getter()
                with self._ro_conn() as conn:
                    if conn is not None:
                        scopes = self._load_scopes(conn, cfg)
                        enabled_mids = {s.db_id for s in scopes if s.enabled and s.has_baseline and s.db_id is not None}
                        if enabled_mids:
                            need_list = list(missing)
                            ph = ",".join("?" for _ in need_list)
                            found_nodes: list[dict[str, Any]] = []
                            for r in conn.execute(
                                f"SELECT fid, mapping_id, parent_cid, name, size, mtime, pickcode, sha1 "
                                f"FROM master_files WHERE fid IN ({ph})",
                                need_list,
                            ).fetchall():
                                if int(r["mapping_id"]) not in enabled_mids:
                                    continue
                                found_nodes.append(
                                    {
                                        "id": str(r["fid"]),
                                        "parent_id": str(r["parent_cid"] or from_cid or "0"),
                                        "name": str(r["name"] or ""),
                                        "is_dir": False,
                                        "size": max(0, int(r["size"] or 0)),
                                        "mtime": max(0, int(r["mtime"] or 0)),
                                        "pickcode": str(r["pickcode"] or ""),
                                        "sha1": str(r["sha1"] or "").strip().upper(),
                                    }
                                )
                            got_ids = {x["id"] for x in found_nodes}
                            rem_dirs = [x for x in need_list if x not in got_ids]
                            if rem_dirs:
                                ph_d = ",".join("?" for _ in rem_dirs)
                                for r in conn.execute(
                                    f"SELECT cid, mapping_id, parent_cid, name FROM master_dirs WHERE cid IN ({ph_d})",
                                    rem_dirs,
                                ).fetchall():
                                    if int(r["mapping_id"]) not in enabled_mids:
                                        continue
                                    found_nodes.append(
                                        {
                                            "id": str(r["cid"]),
                                            "parent_id": str(r["parent_cid"] or from_cid or "0"),
                                            "name": str(r["name"] or ""),
                                            "is_dir": True,
                                            "size": 0,
                                            "mtime": 0,
                                            "pickcode": "",
                                            "sha1": "",
                                        }
                                    )
                            if found_nodes:
                                self.registry.remember_items(found_nodes, fallback_pid=from_cid or "0")
                items, missing = self.registry.get_many(fid_list)
                if not missing:
                    return items, missing

            # 4) 兜底：回源拉取 from_cid 首页直接子项
            if from_cid:
                self.list_dir(from_cid, offset=0, limit=200)
                items, missing = self.registry.get_many(fid_list)
        except Exception:
            pass
        return items, missing

    # ------------------------------------------------------------ 影响预览与安全写操作

    def preview(
        self,
        *,
        op: str,
        fids: Sequence[str],
        from_cid: str,
        dst_cid: str = "",
    ) -> dict[str, Any]:
        op_k = str(op or "").strip().lower()
        if op_k not in ("delete", "move"):
            raise DriveError("op 仅支持 delete 或 move", status=400)
        fid_list = _validate_fids(list(fids))
        from_s = _validate_cid(from_cid, field="from_cid", allow_root=True)
        items, missing = self._get_items_or_rehydrate(fid_list, from_s)
        if missing:
            raise DriveConflictError("文件列表已过期，请刷新当前目录后再试")
        path_by_pid = self._resolve_item_parent_paths(items, from_s)
        from_path = path_by_pid.get(from_s, [])
        cfg = self._cfg_getter()
        with self._ro_conn() as conn:
            scopes = self._load_scopes(conn, cfg)
            impact = preview_delete_impact(
                conn, cfg, scopes, items, from_s, from_path, path_by_pid=path_by_pid
            )
            dst_scope = None
            if op_k == "move" and dst_cid != "":
                dst_s = _validate_cid(dst_cid, field="dst_cid", allow_root=True)
                dst_path = self._ensure_dir_path(dst_s)
                dst_scope = resolve_dir_scope(scopes, cfg, dst_s, dst_path)
                # 移动到其他受控或同受控目录不会删除本地 STRM；仅移出受控目录才会删本地 STRM
                if dst_scope["controlled"]:
                    impact["local"] = {"strm": 0, "by_mapping": {}}
                    impact["need_typed"] = False
            impact["dst_scope"] = dst_scope
        return impact

    @contextmanager
    def _account_lock_if_needed(self, controlled: bool) -> Iterator[None]:
        uid = _peek_cookie_uid(self._account_cfg()["cookie_path"])
        eff_ctrl = bool(controlled and self._is_master)
        lock = None
        if eff_ctrl:
            try:
                lock = acquire_lock_with_wait(
                    uid,
                    wait_seconds=8.0,
                    busy_exc_cls=AccountLockBusyError,
                    label="115 账号锁",
                    logger=self._logger,
                )
            except AccountLockBusyError as exc:
                raise DriveConflictError("全量同步或媒体整理任务正在进行中，Emby 受控目录暂时只读，请稍后再试") from exc
        else:
            try:
                lock = acquire_lock_with_wait(
                    uid,
                    wait_seconds=0.0,
                    busy_exc_cls=AccountLockBusyError,
                    label="115 账号锁",
                )
            except AccountLockBusyError:
                lock = None
        try:
            yield
        finally:
            if lock is not None:
                try:
                    lock.__exit__(None, None, None)
                except Exception:
                    pass

    def _record_and_kick(
        self,
        *,
        op: str,
        payload: dict[str, Any],
        controlled: bool,
        cloud_state: str = "done",
        cloud_detail: Any = "",
    ) -> tuple[int, str]:
        if not self._is_master:
            return 0, "skipped_outside"
        cfg = self._cfg_getter()
        uid = _peek_cookie_uid(cfg.account.cookie_path)
        local_state = "queued" if controlled else "skipped_outside"
        conn = connect(cfg.db_path, readonly=False)
        try:
            op_id = fs_ops_add(
                conn,
                op=op,
                uid=uid,
                payload=payload,
                cloud_state=cloud_state,
                cloud_detail=cloud_detail,
                local_state=local_state,
            )
        finally:
            conn.close()
        if controlled and self._on_local_op_queued is not None:
            try:
                self._on_local_op_queued()
            except Exception:
                pass
        return op_id, local_state

    # ---------- 浏览器直传 115 支撑接口（复用写通道共享限速 / 风控冷却 / 账号锁 / STRM 联动）

    def web_upload_scope(self, parent_cid: str) -> dict[str, Any]:
        """解析上传目标目录的路径与 Emby 受控归属（与 mkdir 完全一致的判定口径）。"""
        parent_s = _validate_cid(parent_cid, field="cid", allow_root=True)
        parent_path = self._ensure_dir_path(parent_s)
        cfg = self._cfg_getter()
        with self._ro_conn() as conn:
            scopes = self._load_scopes(conn, cfg)
            dir_scope = resolve_dir_scope(scopes, cfg, parent_s, parent_path)
            extra_maps: set[str] = set()
            if conn is not None and parent_s != "0":
                enabled_set = {s.name for s in scopes if s.enabled}
                _, co = lookup_master_owners(conn, fids=[], cids=[parent_s])
                extra_maps = {m for m in co.values() if m in enabled_set}
        controlled = bool(dir_scope["controlled"] or extra_maps)
        target_maps = sorted({*([dir_scope["mapping"]] if dir_scope.get("mapping") else []), *extra_maps})
        return {"cid": parent_s, "path": list(parent_path or []), "controlled": controlled, "target_maps": target_maps}

    def web_upload_api(self) -> P115ApiClient:
        """返回与面板写操作共享 P115Gate 的写客户端（全局 3 次/秒硬上限与风控冷却统一生效）。"""
        self._raise_if_cooldown()
        api, _ = self._ensure_client("write")
        return api

    @contextmanager
    def web_upload_guard(self, controlled: bool) -> Iterator[None]:
        """仅包裹短促的 115 API 调用（列目录 / 秒传初始化 / 删除旧文件），OSS 分片传输期间不占用写通道与账号锁。"""
        self._raise_if_cooldown()
        with self._write_lane.acquire():
            with self._account_lock_if_needed(controlled):
                yield

    def record_web_upload(
        self,
        *,
        scope: Mapping[str, Any],
        fid: str,
        name: str,
        sha1: str,
        size: int,
        pickcode: str,
    ) -> tuple[int, str]:
        """上传成功后：刷新目录缓存，并在 Emby 受控目录下登记 fs_ops 实时生成 STRM。"""
        parent_s = str(scope.get("cid") or "0")
        path_nodes = list(scope.get("path") or [])
        controlled = bool(scope.get("controlled"))
        self.notify_cloud_changed([parent_s], source="web-upload", path_nodes_list=[path_nodes])
        try:
            self.emby_index.invalidate()
        except Exception:
            pass
        if controlled:
            self._mark_live_bypass([parent_s], ttl=15.0)
        payload = {
            "items": [
                {
                    "fid": str(fid),
                    "is_dir": False,
                    "pid": parent_s,
                    "new_pid": parent_s,
                    "name": str(name),
                    "new_name": str(name),
                    "sha1": str(sha1 or "").upper(),
                    "size": int(size or 0),
                    "pickcode": str(pickcode or ""),
                    "kind": "file",
                }
            ],
            "target_mappings": list(scope.get("target_maps") or []),
        }
        return self._record_and_kick(
            op="upload",
            payload=payload,
            controlled=controlled,
            cloud_state="done",
            cloud_detail={"fid": str(fid), "name": str(name), "source": "web_upload"},
        )

    def rename(
        self,
        *,
        fid: str,
        from_cid: str,
        new_name: str,
        allow_ext_change: bool = False,
    ) -> dict[str, Any]:
        fid_s = _validate_cid(fid, field="fid", allow_root=False)
        from_s = _validate_cid(from_cid, field="from_cid", allow_root=True)
        clean_name = _validate_new_name(new_name)
        items, missing = self._get_items_or_rehydrate([fid_s], from_s)
        item = items[0] if (items and not missing) else None
        if item is None:
            raise DriveConflictError("文件信息已过期，请刷新当前目录后再重命名")
        if item["name"] == clean_name:
            return {
                "ok": True,
                "op_id": 0,
                "cloud": {"done": [], "skipped_conflicts": [], "failed": []},
                "local": {"state": "skipped_outside"},
            }

        eff_pid = str(item.get("parent_id") or from_s or "0")
        if eff_pid == "0" and bool(item.get("is_dir")) and str(item.get("name") or "") in ("手机相册", "云下载", "最近接收"):
            raise DriveForbiddenError(f"系统内置目录「{item['name']}」禁止重命名")
        from_path = self._ensure_dir_path(eff_pid)
        cfg = self._cfg_getter()
        with self._ro_conn() as conn:
            scopes = self._load_scopes(conn, cfg)
            dir_scope = resolve_dir_scope(scopes, cfg, eff_pid, from_path)
            base_p = "/" + "/".join(n["name"] for n in from_path if n.get("name"))
            full_p = (base_p.rstrip("/") + "/" + item["name"]) if base_p != "/" else ("/" + item["name"])
            lock_r = check_protected_node(scopes, cid=fid_s, full_path=full_p, is_dir=bool(item["is_dir"]))
            if lock_r:
                raise DriveForbiddenError(lock_r)
            extra_maps: set[str] = set()
            if conn is not None:
                enabled_set = {s.name for s in scopes if s.enabled}
                fo, co = lookup_master_owners(conn, fids=[fid_s], cids=[eff_pid, fid_s])
                extra_maps = {m for m in (*fo.values(), *co.values()) if m in enabled_set}

        controlled = bool(dir_scope["controlled"] or extra_maps)
        target_maps = sorted({*( [dir_scope["mapping"]] if dir_scope.get("mapping") else [] ), *extra_maps})
        inv_cids = [eff_pid, from_s]
        if item["is_dir"]:
            inv_cids.append(fid_s)
        self._raise_if_cooldown()
        # 修补前先把包含受影响目录的持久树从磁盘装载进内存（之后原地修补 + 防抖写回，绝不删祖先快照）
        self._ensure_trees_loaded_for([eff_pid, from_s, fid_s])
        try:
            with self._write_lane.acquire():
                with self._account_lock_if_needed(controlled):
                    try:
                        api, _ = self._ensure_client("write")
                        # 目录名中的点号不是文件扩展名，目录改名放开 allow_ext_change；文件改名默认受扩展名保护
                        api.batch_rename(
                            [(fid_s, clean_name)],
                            old_names={fid_s: item["name"]},
                            allow_ext_change=True if item["is_dir"] else bool(allow_ext_change),
                        )
                    except Exception as exc:
                        raise self._wrap_api_exc(exc) from exc
        except Exception:
            # 异常结果不确定：便宜缓存失效 + 受影响目录标脏延迟对账（不删盘、不淘汰树）
            self.notify_cloud_changed([*inv_cids, fid_s], source="rename-uncertain", path_nodes_list=[from_path])
            raise

        # 写成功：原地增量修补已加载的内存子树并同步覆写磁盘快照（0 次 115 读 API，无需重拉大目录！）
        self.cache.invalidate_cids(inv_cids)
        self.emby_index.invalidate()
        if controlled:
            self._mark_live_bypass(inv_cids, ttl=15.0)
        mod_trees = self.subtree_cache.patch_rename(fid_s, clean_name)
        self._sync_patched_trees_to_disk(mod_trees, [], unloaded_check_cids=[*inv_cids, fid_s])
        self.registry.update_renamed(fid_s, clean_name)

        payload = {
            "items": [
                {
                    "fid": fid_s,
                    "is_dir": bool(item["is_dir"]),
                    "pid": eff_pid,
                    "new_pid": eff_pid,
                    "name": item["name"],
                    "new_name": clean_name,
                    "sha1": item["sha1"],
                    "size": item["size"],
                    "pickcode": item["pickcode"],
                }
            ],
            "target_mappings": target_maps,
        }
        op_id, local_state = self._record_and_kick(
            op="rename",
            payload=payload,
            controlled=controlled,
            cloud_state="done",
            cloud_detail={"renamed": [fid_s]},
        )
        self.star_index.on_rename(fid_s, clean_name)
        return {
            "ok": True,
            "op_id": op_id,
            "cloud": {"done": [fid_s], "skipped_conflicts": [], "failed": []},
            "local": {"state": local_state},
        }

    def set_top(
        self,
        *,
        fids: Sequence[str],
        from_cid: str,
        top: bool = True,
    ) -> dict[str, Any]:
        """设置或取消 115 文件/文件夹置顶（同步 115 云端原生置顶状态并原地刷新缓存）。"""
        fid_list = _validate_fids(list(fids))
        from_s = _validate_cid(from_cid, field="from_cid", allow_root=True)
        if self._is_master and self._is_external_busy():
            raise DriveConflictError("媒体整理或合并入库正在写云盘，请稍后再调整置顶")
        self._raise_if_cooldown()
        with self._write_lane.acquire():
            self._raise_if_cooldown()
            try:
                api, _ = self._ensure_client("write")
            except Exception as exc:
                raise self._wrap_api_exc(exc) from exc
            try:
                if hasattr(api, "_call_cookie"):
                    resp = api._call_cookie("fs_top", lambda c: c.fs_top, fid_list, top=bool(top))
                else:
                    resp = api.gate.call(
                        "fs_top",
                        lambda: api.cookie_client.fs_top(fid_list, top=bool(top)),
                        channel="cookie",
                    )
            except Exception as exc:
                raise self._wrap_api_exc(exc) from exc
        if not isinstance(resp, dict) or resp.get("state") not in (True, 1, "1"):
            msg = str((resp or {}).get("error") or (resp or {}).get("message") or "设置置顶失败") if isinstance(resp, dict) else "设置置顶失败"
            raise DriveError(msg, status=409)

        # 原地修补内存树、对 Emby SQLite 直读目录开启短暂回源，并失效父目录分页缓存与磁盘首页快照
        t_hit = self.subtree_cache.find_tree(from_s)
        if t_hit is not None and t_hit.patch_top(fid_list, top=bool(top)):
            self._schedule_persist([t_hit])
        self._invalidate_cheap([from_s], [self.registry.get_dir_path(from_s) or []])
        self._mark_live_bypass([from_s], ttl=300.0)
        try:
            self.policies.delete_disk_snapshot(self._page_provider, from_s)
        except Exception:
            pass
        return {"ok": True, "top": bool(top), "fids": fid_list}

    def move(
        self,
        *,
        fids: Sequence[str],
        from_cid: str,
        dst_cid: str,
        confirm_local: int = 0,
        confirm_text: str = "",
    ) -> dict[str, Any]:
        fid_list = _validate_fids(list(fids))
        from_s = _validate_cid(from_cid, field="from_cid", allow_root=True)
        dst_s = _validate_cid(dst_cid, field="dst_cid", allow_root=True)

        items, missing = self._get_items_or_rehydrate(fid_list, from_s)
        if missing:
            raise DriveConflictError("部分文件信息已过期，请刷新当前目录后再移动")

        # 逐项过滤已在目标目录中的条目（支持从搜索/筛选结果移动到根目录）
        movable_items = [it for it in items if str(it.get("parent_id") or from_s or "0") != dst_s]
        if not movable_items:
            return {
                "ok": True,
                "op_id": 0,
                "cloud": {"done": [], "skipped_conflicts": [], "failed": []},
                "local": {"state": "skipped_outside"},
            }
        # 记录批内重名去重前的数量（S2：与前端多选确认词 "DELETE" 保持一致）
        orig_movable_count = len(movable_items)
        # 批内同名去重（W4）：跨子目录多选同名文件/文件夹时仅移动首个，其余计入 skipped_conflicts 且不进入同名目录合并分支
        seen_move_names: set[str] = set()
        dedup_movable: list[dict[str, Any]] = []
        batch_dup_names: list[str] = []
        for it in movable_items:
            nk = str(it.get("name") or "").casefold()
            if nk and nk in seen_move_names:
                batch_dup_names.append(str(it["name"]))
            else:
                if nk:
                    seen_move_names.add(nk)
                dedup_movable.append(it)
        movable_items = dedup_movable
        movable_fids = [it["id"] for it in movable_items]

        path_by_pid = self._resolve_item_parent_paths(movable_items, from_s)
        dst_path = self._ensure_dir_path(dst_s)
        dst_anc_cids = {dst_s, *(n["cid"] for n in dst_path if n.get("cid"))}

        cfg = self._cfg_getter()
        eff_confirm_local = 0
        with self._ro_conn() as conn:
            scopes = self._load_scopes(conn, cfg)
            dst_scope = resolve_dir_scope(scopes, cfg, dst_s, dst_path)
            src_maps: set[str] = set()
            src_any_ctrl = False
            for it in movable_items:
                eff_pid = str(it.get("parent_id") or from_s or "0")
                p_nodes = path_by_pid.get(eff_pid, [])
                base_p = "/" + "/".join(n["name"] for n in p_nodes if n.get("name"))
                full_p = (base_p.rstrip("/") + "/" + it["name"]) if base_p != "/" else ("/" + it["name"])
                lock_r = check_protected_node(scopes, cid=it["id"], full_path=full_p, is_dir=bool(it["is_dir"]))
                if lock_r:
                    raise DriveForbiddenError(lock_r)
                if it["is_dir"] and it["id"] in dst_anc_cids:
                    raise DriveForbiddenError(f"不能将文件夹「{it['name']}」移动到自身或其子目录中")
                sc_i = resolve_dir_scope(scopes, cfg, eff_pid, p_nodes)
                if sc_i["controlled"]:
                    src_any_ctrl = True
                    if sc_i.get("mapping"):
                        src_maps.add(sc_i["mapping"])

            extra_maps: set[str] = set()
            if conn is not None:
                enabled_set = {s.name for s in scopes if s.enabled}
                item_cids = list(
                    {str(it.get("parent_id") or "") for it in movable_items}
                    | {it["id"] for it in movable_items if it["is_dir"]}
                )
                fo, co = lookup_master_owners(conn, fids=movable_fids, cids=item_cids)
                extra_maps = {m for m in (*fo.values(), *co.values()) if m in enabled_set}

            # 移出受控目录到非受控目录会删除本地 STRM：服务端独立复算影响量并强制校验确认词
            if (src_any_ctrl or extra_maps) and not dst_scope["controlled"]:
                impact = preview_delete_impact(
                    conn, cfg, scopes, movable_items, from_s, path_by_pid.get(from_s, []), path_by_pid=path_by_pid
                )
                srv_strm = int((impact.get("local") or {}).get("strm") or 0)
                if impact.get("need_typed"):
                    expect = movable_items[0]["name"] if orig_movable_count == 1 else "DELETE"
                    if str(confirm_text or "").strip() != expect:
                        raise DriveError(
                            f"移出受控目录将同步删除 {srv_strm} 个本地 STRM（超过安全阈值），请输入「{expect}」确认后再执行",
                            status=400,
                        )
                eff_confirm_local = min(max(0, int(confirm_local or 0)), srv_strm)

        controlled = bool(src_any_ctrl or dst_scope["controlled"] or extra_maps)
        target_maps = sorted({*src_maps, *([dst_scope["mapping"]] if dst_scope.get("mapping") else []), *extra_maps})

        moved_fids: list[str] = []
        skipped_conflicts: list[str] = []
        failed_fids: list[str] = []
        partial_err = ""
        merged_top_dirs: list[str] = []
        merged_moved_items: list[dict[str, Any]] = []
        merged_file_conflicts: list[str] = list(batch_dup_names)
        emptied_src_parents: dict[str, str] = {}  # emptied_cid -> parent_cid

        all_move_inv = {from_s, dst_s}
        for it in movable_items:
            all_move_inv.add(str(it.get("parent_id") or from_s))
            if it["is_dir"]:
                all_move_inv.add(it["id"])

        item_by_id = {it["id"]: it for it in movable_items}

        self._raise_if_cooldown()
        self._ensure_trees_loaded_for(all_move_inv)
        try:
            with self._write_lane.acquire():
                with self._account_lock_if_needed(controlled):
                    try:
                        api, _ = self._ensure_client("write")
                        # 1) 不传 fid_to_name，先走 1 次 check_move_conflicts 批量移走所有无冲突项
                        res = api.batch_move(movable_fids, dst_s, check_conflict=True)
                        moved_fids = list(res.get("moved_fids") or [])
                        skipped_conflicts = list(res.get("skipped_conflicts") or [])
                    except PartialBatchError as exc:
                        pr = exc.partial_result or {}
                        moved_fids = list(pr.get("moved_fids") or [])
                        skipped_conflicts = list(pr.get("skipped_conflicts") or [])
                        done_set = set(moved_fids) | set(skipped_conflicts)
                        failed_fids = [x for x in movable_fids if x not in done_set]
                        partial_err = str(exc)
                    except Exception as exc:
                        raise self._wrap_api_exc(exc) from exc

                    # 2) 同名文件夹自动递归合并（仅同名文件跳过防覆盖，变空的源文件夹二次核验后清理）
                    dir_conflict_items = [
                        item_by_id[f] for f in skipped_conflicts if f in item_by_id and item_by_id[f]["is_dir"]
                    ]
                    non_dir_conflict_names = [
                        item_by_id[f]["name"] for f in skipped_conflicts if f in item_by_id and not item_by_id[f]["is_dir"]
                    ]
                    merged_file_conflicts.extend(non_dir_conflict_names)

                    if dir_conflict_items:
                        def _list_sub_dir_map(parent_cid: str) -> dict[str, str]:
                            ch_dirs = api.list_dir_children(parent_cid, dirs_only=True)
                            return {str(d["name"]).casefold(): str(d["id"]) for d in ch_dirs if d.get("id") and d.get("name")}

                        def _merge_dir_recursive(src_cid: str, src_parent: str, target_cid: str, rel_label: str, depth: int) -> bool:
                            if depth > 16 or not src_cid or not target_cid or src_cid == target_cid:
                                merged_file_conflicts.append(rel_label)
                                return False
                            all_move_inv.add(src_cid)
                            all_move_inv.add(target_cid)
                            src_children = api.list_dir_children(src_cid, dirs_only=False)
                            if not src_children:
                                emptied_src_parents[src_cid] = src_parent
                                return True

                            ch_by_id = {str(c["id"]): c for c in src_children if c.get("id")}
                            ch_ids = list(ch_by_id.keys())
                            sub_moved: list[str] = []
                            sub_skipped: list[str] = []
                            sub_failed = False
                            try:
                                mres = api.batch_move(ch_ids, target_cid, check_conflict=True)
                                sub_moved = list(mres.get("moved_fids") or [])
                                sub_skipped = list(mres.get("skipped_conflicts") or [])
                            except PartialBatchError as exc_m:
                                pr_m = exc_m.partial_result or {}
                                sub_moved = list(pr_m.get("moved_fids") or [])
                                sub_skipped = list(pr_m.get("skipped_conflicts") or [])
                                sub_failed = True
                                failed_fids.extend(x for x in ch_ids if x not in set(sub_moved) and x not in set(sub_skipped))
                            except Exception:
                                sub_failed = True
                                failed_fids.extend(ch_ids)

                            for mfid in sub_moved:
                                ch = ch_by_id.get(mfid)
                                if ch is None:
                                    continue
                                if ch.get("is_dir"):
                                    all_move_inv.add(mfid)
                                merged_moved_items.append(
                                    {
                                        "fid": mfid,
                                        "is_dir": bool(ch.get("is_dir")),
                                        "pid": src_cid,
                                        "new_pid": target_cid,
                                        "name": str(ch.get("name") or ""),
                                        "new_name": str(ch.get("name") or ""),
                                        "sha1": str(ch.get("sha1") or "").upper(),
                                        "size": int(ch.get("size") or 0),
                                        "pickcode": str(ch.get("pickcode") or ""),
                                    }
                                )

                            all_cleared = not sub_failed
                            dst_sub_map: Optional[dict[str, str]] = None
                            for sfid in sub_skipped:
                                ch = ch_by_id.get(sfid)
                                if ch is None:
                                    all_cleared = False
                                    continue
                                cname = str(ch.get("name") or sfid)
                                if ch.get("is_dir"):
                                    if dst_sub_map is None:
                                        dst_sub_map = _list_sub_dir_map(target_cid)
                                    sub_dst = dst_sub_map.get(cname.casefold())
                                    if sub_dst and sub_dst != sfid:
                                        ok_sub = _merge_dir_recursive(sfid, src_cid, sub_dst, f"{rel_label}/{cname}", depth + 1)
                                        if not ok_sub:
                                            all_cleared = False
                                    else:
                                        merged_file_conflicts.append(f"{rel_label}/{cname}")
                                        all_cleared = False
                                else:
                                    # 同名文件不覆盖，保留源件与上级目录
                                    merged_file_conflicts.append(f"{rel_label}/{cname}")
                                    all_cleared = False

                            if all_cleared:
                                # 二次核验源目录确实已空，绝不误删任何残留项
                                rem_ch = api.list_dir_children(src_cid, dirs_only=False)
                                if not rem_ch:
                                    emptied_src_parents[src_cid] = src_parent
                                    return True
                            return False

                        try:
                            top_dst_dirs = _list_sub_dir_map(dst_s)
                            for d_it in dir_conflict_items:
                                dst_match = top_dst_dirs.get(str(d_it["name"]).casefold())
                                if dst_match and dst_match != d_it["id"]:
                                    before_cnt = len(merged_moved_items)
                                    emptied_ok = _merge_dir_recursive(
                                        d_it["id"],
                                        str(d_it.get("parent_id") or from_s),
                                        dst_match,
                                        d_it["name"],
                                        depth=1,
                                    )
                                    if emptied_ok or len(merged_moved_items) > before_cnt:
                                        merged_top_dirs.append(d_it["name"])
                                else:
                                    # 目标同名项是文件而非文件夹，无法合并
                                    merged_file_conflicts.append(d_it["name"])

                            # 仅删除每个已清空分支最顶层的源目录（父目录同样已空时由父目录一并清理）
                            if emptied_src_parents:
                                rm_targets = [
                                    cid_e for cid_e, pid_e in emptied_src_parents.items()
                                    if pid_e not in emptied_src_parents
                                ]
                                if rm_targets:
                                    api.batch_delete(rm_targets)
                        except Exception as exc_mg:
                            partial_err = (partial_err + "; " if partial_err else "") + f"同名文件夹合并异常: {exc_mg}"
        except Exception:
            self.notify_cloud_changed(
                [*all_move_inv, *movable_fids],
                source="move-uncertain",
                path_nodes_list=[dst_path, *path_by_pid.values()],
            )
            raise

        moved_items = [item_by_id[f] for f in moved_fids if f in item_by_id]
        did_merge = bool(merged_top_dirs or merged_moved_items or emptied_src_parents)
        if moved_items:
            # 确定成功移动的条目：原地增量修补源/目标内存子树（外部未缓存目录移入 -> 插入节点 + 标脏嫁接），防抖覆写磁盘（0 API）
            mod_trees, _mem_ev = self.subtree_cache.patch_move(moved_items, dst_s, dst_path_nodes=dst_path)
            self._sync_patched_trees_to_disk(mod_trees, [], unloaded_check_cids=[*all_move_inv, dst_s])
        if partial_err or failed_fids or did_merge:
            # 部分失败 / 同名目录递归合并：结果不完全确定 -> 受影响目录标脏延迟对账（不删盘、不淘汰树）
            self.notify_cloud_changed(
                [*all_move_inv, *movable_fids],
                source="move-merge" if did_merge else "move-partial",
                path_nodes_list=[dst_path, *path_by_pid.values()],
            )
            if controlled or did_merge:
                self._mark_live_bypass(all_move_inv, ttl=30.0)
        elif moved_items:
            self.cache.invalidate_cids(all_move_inv)
            self.emby_index.invalidate()
            if controlled:
                self._mark_live_bypass(all_move_inv, ttl=15.0)
        if moved_fids:
            self.registry.update_moved(moved_fids, dst_s)

        if not moved_items and not merged_moved_items and not emptied_src_parents:
            return {
                "ok": True,
                "op_id": 0,
                "cloud": {
                    "done": [],
                    "merged_dirs": [],
                    "merged_items": 0,
                    "skipped_conflicts": merged_file_conflicts,
                    "failed": failed_fids,
                },
                "local": {"state": "skipped_outside"},
            }

        payload_items = [
            {
                "fid": it["id"],
                "is_dir": bool(it["is_dir"]),
                "pid": str(it.get("parent_id") or from_s or "0"),
                "new_pid": dst_s,
                "name": it["name"],
                "new_name": it["name"],
                "sha1": it["sha1"],
                "size": it["size"],
                "pickcode": it["pickcode"],
            }
            for it in moved_items
        ]
        payload_items.extend(merged_moved_items)
        payload = {
            "items": payload_items,
            "target_mappings": target_maps,
            "confirm_local": eff_confirm_local,
        }
        op_id, local_state = self._record_and_kick(
            op="move",
            payload=payload,
            controlled=controlled,
            cloud_state="partial" if failed_fids else "done",
            cloud_detail={
                "moved": len(moved_fids) + len(merged_moved_items),
                "merged_dirs": len(merged_top_dirs),
                "skipped": len(merged_file_conflicts),
                "error": partial_err,
            },
        )
        if moved_fids:
            self.star_index.on_move(moved_fids, dst_s)
        return {
            "ok": True,
            "op_id": op_id,
            "cloud": {
                "done": moved_fids,
                "merged_dirs": merged_top_dirs,
                "merged_items": len(merged_moved_items),
                "skipped_conflicts": merged_file_conflicts,
                "failed": failed_fids,
                "error": partial_err,
            },
            "local": {"state": local_state},
        }

    def delete(
        self,
        *,
        fids: Sequence[str],
        from_cid: str,
        confirm_local: int = 0,
        confirm_text: str = "",
        precheck: Optional[Callable[[], None]] = None,
    ) -> dict[str, Any]:
        """precheck 在持有账号锁、即将提交云端前调用；抛出异常即放弃本次删除。"""
        fid_list = _validate_fids(list(fids))
        from_s = _validate_cid(from_cid, field="from_cid", allow_root=True)
        items, missing = self._get_items_or_rehydrate(fid_list, from_s)
        if missing:
            raise DriveConflictError("部分文件信息已过期，请刷新当前目录后再删除")

        path_by_pid = self._resolve_item_parent_paths(items, from_s)
        cfg = self._cfg_getter()
        eff_confirm_local = 0
        with self._ro_conn() as conn:
            scopes = self._load_scopes(conn, cfg)
            src_maps: set[str] = set()
            src_any_ctrl = False
            for it in items:
                eff_pid = str(it.get("parent_id") or from_s or "0")
                p_nodes = path_by_pid.get(eff_pid, [])
                base_p = "/" + "/".join(n["name"] for n in p_nodes if n.get("name"))
                full_p = (base_p.rstrip("/") + "/" + it["name"]) if base_p != "/" else ("/" + it["name"])
                lock_r = check_protected_node(scopes, cid=it["id"], full_path=full_p, is_dir=bool(it["is_dir"]))
                if lock_r:
                    raise DriveForbiddenError(lock_r)
                sc_i = resolve_dir_scope(scopes, cfg, eff_pid, p_nodes)
                if sc_i["controlled"]:
                    src_any_ctrl = True
                    if sc_i.get("mapping"):
                        src_maps.add(sc_i["mapping"])
            extra_maps: set[str] = set()
            if conn is not None:
                enabled_set = {s.name for s in scopes if s.enabled}
                item_cids = list({str(it.get("parent_id") or "") for it in items} | {it["id"] for it in items if it["is_dir"]})
                fo, co = lookup_master_owners(conn, fids=fid_list, cids=item_cids)
                extra_maps = {m for m in (*fo.values(), *co.values()) if m in enabled_set}

            # 服务端独立复算删除影响量并强制校验确认词，绝不盲信客户端 confirm_local
            impact = preview_delete_impact(
                conn, cfg, scopes, items, from_s, path_by_pid.get(from_s, []), path_by_pid=path_by_pid
            )
            srv_strm = int((impact.get("local") or {}).get("strm") or 0)
            if impact.get("need_typed"):
                expect = items[0]["name"] if len(items) == 1 else "DELETE"
                if str(confirm_text or "").strip() != expect:
                    raise DriveError(
                        f"本次删除将同步移除 {srv_strm} 个本地 STRM（超过安全阈值），请输入「{expect}」确认后再执行",
                        status=400,
                    )
            eff_confirm_local = min(max(0, int(confirm_local or 0)), srv_strm)

        controlled = bool(src_any_ctrl or extra_maps)
        target_maps = sorted({*src_maps, *extra_maps})
        deleted_fids: list[str] = []
        failed_fids: list[str] = []
        partial_err = ""

        all_del_inv = {from_s}
        for it in items:
            all_del_inv.add(str(it.get("parent_id") or from_s))
            if it["is_dir"]:
                all_del_inv.add(it["id"])

        self._raise_if_cooldown()
        self._ensure_trees_loaded_for(all_del_inv)
        try:
            with self._write_lane.acquire():
                with self._account_lock_if_needed(controlled):
                    if precheck is not None:
                        precheck()
                    try:
                        api, _ = self._ensure_client("write")
                        res = api.batch_delete(fid_list)
                        deleted_fids = list(res.get("deleted_fids") or [])
                    except PartialBatchError as exc:
                        pr = exc.partial_result or {}
                        deleted_fids = list(pr.get("deleted_fids") or [])
                        done_set = set(deleted_fids)
                        failed_fids = [x for x in fid_list if x not in done_set]
                        partial_err = str(exc)
                    except Exception as exc:
                        raise self._wrap_api_exc(exc) from exc
        except Exception:
            self.notify_cloud_changed(
                [*all_del_inv, *fid_list],
                source="delete-uncertain",
                path_nodes_list=list(path_by_pid.values()),
            )
            raise

        item_by_id = {it["id"]: it for it in items}
        del_items = [item_by_id[f] for f in deleted_fids if f in item_by_id]
        if deleted_fids:
            # 删除成功的条目：原地从内存子树摘除节点、重算所有父目录递归大小并防抖覆写磁盘快照（0 API）
            mod_trees, ev_roots = self.subtree_cache.patch_delete(deleted_fids)
            self._sync_patched_trees_to_disk(mod_trees, ev_roots, unloaded_check_cids=[*all_del_inv, *deleted_fids])
        if partial_err or failed_fids:
            self.notify_cloud_changed(
                [*all_del_inv, *fid_list],
                source="delete-partial",
                path_nodes_list=list(path_by_pid.values()),
            )
        elif deleted_fids:
            self.cache.invalidate_cids(all_del_inv)
            self.emby_index.invalidate()
            if controlled:
                self._mark_live_bypass(all_del_inv, ttl=15.0)
        if deleted_fids:
            self.registry.remove(deleted_fids)

        if not del_items:
            return {
                "ok": True,
                "op_id": 0,
                "cloud": {"done": [], "skipped_conflicts": [], "failed": failed_fids, "error": partial_err},
                "local": {"state": "skipped_outside"},
            }

        payload = {
            "items": [
                {
                    "fid": it["id"],
                    "is_dir": bool(it["is_dir"]),
                    "pid": str(it.get("parent_id") or from_s or "0"),
                    "new_pid": str(it.get("parent_id") or from_s or "0"),
                    "name": it["name"],
                    "new_name": it["name"],
                    "sha1": it["sha1"],
                    "size": it["size"],
                    "pickcode": it["pickcode"],
                }
                for it in del_items
            ],
            "target_mappings": target_maps,
            "confirm_local": eff_confirm_local,
        }
        op_id, local_state = self._record_and_kick(
            op="delete",
            payload=payload,
            controlled=controlled,
            cloud_state="partial" if failed_fids else "done",
            cloud_detail={"deleted": len(deleted_fids), "error": partial_err},
        )
        if deleted_fids:
            del_set = set(deleted_fids)
            had_dirs_del = any(bool(it.get("is_dir")) for it in items if str(it.get("id") or "") in del_set)
            self.star_index.on_delete(deleted_fids, had_dirs=had_dirs_del)
        return {
            "ok": True,
            "op_id": op_id,
            "cloud": {"done": deleted_fids, "skipped_conflicts": [], "failed": failed_fids, "error": partial_err},
            "local": {"state": local_state},
        }

    def mkdir(self, *, parent_cid: str, name: str) -> dict[str, Any]:
        """在指定父目录下新建单级文件夹（严格防重名静默复用 + 内存子树增量修补 + Emby 联动）。"""
        parent_s = _validate_cid(parent_cid, field="parent_cid", allow_root=True)
        clean_name = _validate_new_name(name)
        parent_path = self._ensure_dir_path(parent_s)
        cfg = self._cfg_getter()
        with self._ro_conn() as conn:
            scopes = self._load_scopes(conn, cfg)
            dir_scope = resolve_dir_scope(scopes, cfg, parent_s, parent_path)
            extra_maps: set[str] = set()
            if conn is not None and parent_s != "0":
                enabled_set = {s.name for s in scopes if s.enabled}
                _, co = lookup_master_owners(conn, fids=[], cids=[parent_s])
                extra_maps = {m for m in co.values() if m in enabled_set}

        controlled = bool(dir_scope["controlled"] or extra_maps)
        target_maps = sorted({*([dir_scope["mapping"]] if dir_scope.get("mapping") else []), *extra_maps})

        self._raise_if_cooldown()
        self._ensure_trees_loaded_for([parent_s])
        try:
            with self._write_lane.acquire():
                with self._account_lock_if_needed(controlled):
                    try:
                        api, _ = self._ensure_client("write")
                        new_cid = api.mkdir(clean_name, parent_s, exist_ok=False)
                    except FileExistsError as exc:
                        raise DriveConflictError(str(exc)) from exc
                    except Exception as exc:
                        raise self._wrap_api_exc(exc) from exc
        except DriveError:
            raise
        except Exception:
            self.notify_cloud_changed([parent_s], source="mkdir-uncertain", path_nodes_list=[parent_path])
            raise

        now_ts = int(time.time())
        new_node = {
            "id": str(new_cid),
            "parent_id": parent_s,
            "name": clean_name,
            "is_dir": True,
            "size": 0,
            "ctime": now_ts,
            "mtime": now_ts,
            "pickcode": "",
            "sha1": "",
            "ext": "",
            "size_ready": True,
            "file_count": 0,
            "folder_count": 0,
        }
        self.cache.invalidate_cids([parent_s])
        self.emby_index.invalidate()
        if controlled:
            self._mark_live_bypass([parent_s], ttl=15.0)
        mod_trees = self.subtree_cache.patch_insert([new_node], parent_s)
        self._sync_patched_trees_to_disk(mod_trees, [], unloaded_check_cids=[parent_s])
        self.registry.remember_items([new_node], fallback_pid=parent_s, parent_path_nodes=parent_path)
        self.registry.remember_dir_path(
            str(new_cid),
            [*parent_path, {"cid": str(new_cid), "name": clean_name}],
        )

        payload = {
            "items": [
                {
                    "fid": str(new_cid),
                    "is_dir": True,
                    "pid": parent_s,
                    "new_pid": parent_s,
                    "name": clean_name,
                    "new_name": clean_name,
                    "sha1": "",
                    "size": 0,
                    "pickcode": "",
                }
            ],
            "target_mappings": target_maps,
        }
        op_id, local_state = self._record_and_kick(
            op="mkdir",
            payload=payload,
            controlled=controlled,
            cloud_state="done",
            cloud_detail={"cid": str(new_cid), "name": clean_name},
        )
        return {
            "ok": True,
            "cid": str(new_cid),
            "item": new_node,
            "op_id": op_id,
            "local": {"state": local_state},
        }

    def copy(
        self,
        *,
        fids: Sequence[str],
        from_cid: str,
        dst_cid: str,
        space_remaining: Optional[int] = None,
    ) -> dict[str, Any]:
        """批量复制文件/目录到目标目录（依赖 115 OpenAPI batch_copy，含防自包含、重名、剩余空间预检与受控目录补拉联动）。"""
        fid_list = _validate_fids(list(fids))
        from_s = _validate_cid(from_cid, field="from_cid", allow_root=True)
        dst_s = _validate_cid(dst_cid, field="dst_cid", allow_root=True)
        items, missing = self._get_items_or_rehydrate(fid_list, from_s)
        if missing:
            raise DriveConflictError("部分文件信息已过期，请刷新当前目录后再复制")

        dst_path = self._ensure_dir_path(dst_s)
        dst_anc_cids = {dst_s, *(n["cid"] for n in dst_path if n.get("cid"))}
        for it in items:
            if it["is_dir"] and it["id"] in dst_anc_cids:
                raise DriveForbiddenError(f"不能将文件夹「{it['name']}」复制到自身或其子目录中")

        # 粗略空间预检（仅当已传入剩余空间且估算待复制大小超过剩余空间时拦下）
        if space_remaining is not None and int(space_remaining) > 0:
            est_need = 0
            for it in items:
                if it["is_dir"]:
                    st = self._get_dir_stat(it["id"])
                    if st and int(st.get("size") or 0) > 0:
                        est_need += int(st["size"])
                    else:
                        th = self.subtree_cache.find_item(it["id"])
                        if th and int(th.get("size") or 0) > 0:
                            est_need += int(th["size"])
                else:
                    est_need += max(0, int(it.get("size") or 0))
            if est_need > int(space_remaining):
                raise DriveConflictError("115 云盘剩余空间不足，无法完成复制")

        cfg = self._cfg_getter()
        with self._ro_conn() as conn:
            scopes = self._load_scopes(conn, cfg)
            dst_scope = resolve_dir_scope(scopes, cfg, dst_s, dst_path)
            extra_maps: set[str] = set()
            if conn is not None and dst_s != "0":
                enabled_set = {s.name for s in scopes if s.enabled}
                _, co = lookup_master_owners(conn, fids=[], cids=[dst_s])
                extra_maps = {m for m in co.values() if m in enabled_set}

        controlled = bool(dst_scope["controlled"] or extra_maps)
        target_maps = sorted({*([dst_scope["mapping"]] if dst_scope.get("mapping") else []), *extra_maps})

        self._raise_if_cooldown()
        skipped_names: list[str] = []
        to_copy_items = list(items)

        try:
            with self._write_lane.acquire():
                with self._account_lock_if_needed(controlled):
                    api, _ = self._ensure_client("write")
                    if not api.has_open:
                        raise DriveError(
                            "复制功能依赖 115 OpenAPI 授权，当前仅 Cookie 模式不可用，请先在「账号与缓存」刷新 OpenAPI 令牌",
                            status=400,
                        )
                    # 优先从内存子树或首屏目标目录做轻量同名预检（不强行翻完万级大目录）
                    existing_names: set[str] = set()
                    hit_tree = self.subtree_cache.find_tree(dst_s)
                    if hit_tree is not None:
                        pg_t = hit_tree.list_folder(dst_s, offset=0, limit=50000)
                        existing_names = {str(x["name"]).casefold() for x in pg_t.get("items") or []}
                    else:
                        try:
                            pg_d = api.list_dir_page(dst_s, offset=0, limit=200)
                            existing_names = {str(x["name"]).casefold() for x in pg_d.get("items") or []}
                        except Exception:
                            existing_names = set()
                    seen_copy_names: set[str] = set(existing_names)
                    kept: list[dict[str, Any]] = []
                    for it in items:
                        nk = str(it["name"]).casefold()
                        if nk and nk in seen_copy_names:
                            skipped_names.append(str(it["name"]))
                        else:
                            if nk:
                                seen_copy_names.add(nk)
                            kept.append(it)
                    to_copy_items = kept
                    if not to_copy_items:
                        return {
                            "ok": True,
                            "op_id": 0,
                            "cloud": {"done": [], "skipped_conflicts": skipped_names, "failed": []},
                            "local": {"state": "skipped_outside"},
                        }
                    copy_fids = [it["id"] for it in to_copy_items]
                    try:
                        res = api.batch_copy(copy_fids, dst_s, nodupli=1)
                        copied_fids = list(res.get("copied_fids") or [])
                        failed_fids: list[str] = []
                        partial_err = ""
                    except PartialBatchError as exc:
                        pr = exc.partial_result or {}
                        copied_fids = list(pr.get("copied_fids") or [])
                        done_set = set(copied_fids)
                        failed_fids = [x for x in copy_fids if x not in done_set]
                        partial_err = str(exc)
                    except Exception as exc:
                        raise self._wrap_api_exc(exc) from exc
        except DriveError:
            raise
        except Exception:
            self.notify_cloud_changed([dst_s], source="copy-uncertain", path_nodes_list=[dst_path])
            raise

        # 115 batch_copy 不返回新 ID 且目录复制为异步：目标目录标脏，延迟约 5s / 30s 各对账一次
        # （复制出的同名子目录强制定点嫁接，适应 115 异步复制）；不删盘、不淘汰树
        self.notify_cloud_changed(
            [dst_s],
            source="copy",
            path_nodes_list=[dst_path],
            delay=5.0,
            extra_delays=(30.0,),
            regraft_names={dst_s: [it["name"] for it in to_copy_items if it["is_dir"]]},
        )
        self._mark_live_bypass([dst_s], ttl=60.0)

        has_dirs = any(bool(it["is_dir"]) for it in to_copy_items)
        payload = {
            "dst_cid": dst_s,
            "has_dirs": has_dirs,
            "names": [it["name"] for it in to_copy_items],
            "target_mappings": target_maps,
        }
        op_id, local_state = self._record_and_kick(
            op="copy",
            payload=payload,
            controlled=controlled,
            cloud_state="partial" if failed_fids else "done",
            cloud_detail={"copied": len(copied_fids), "skipped": len(skipped_names), "error": partial_err},
        )
        return {
            "ok": True,
            "op_id": op_id,
            "async_hint": has_dirs,
            "life_enabled": bool(cfg.life.enabled),
            "cloud": {
                "done": copied_fids,
                "skipped_conflicts": skipped_names,
                "failed": failed_fids,
                "error": partial_err,
            },
            "local": {"state": local_state},
        }

    def resolve_media_ref(self, fid: str) -> dict[str, Any]:
        """解析 115 文件的探测/下载所需基础元数据（id / name / size / sha1 / pickcode / path）。"""
        fid_s = _validate_cid(fid, field="fid", allow_root=False)
        item = self.registry.get(fid_s)
        if item is None or not item.get("pickcode"):
            info = self.get_item_info(fid_s, force=False)
            if info.get("is_dir"):
                raise DriveError("文件夹不支持此操作，请选择单个文件", status=400)
            p_nodes = info.get("paths") or []
            base_p = "/" + "/".join(str(n.get("name") or "") for n in p_nodes if n.get("name"))
            full_p = (base_p.rstrip("/") + "/" + str(info.get("name") or "")) if base_p != "/" else ("/" + str(info.get("name") or ""))
            return {
                "id": fid_s,
                "name": str(info.get("name") or fid_s),
                "size": max(0, int(info.get("size") or 0)),
                "sha1": str(info.get("sha1") or "").strip().upper(),
                "pickcode": str(info.get("pickcode") or "").strip(),
                "mtime": max(0, int(info.get("mtime") or 0)),
                "path": full_p,
            }
        if item.get("is_dir"):
            raise DriveError("文件夹不支持此操作，请选择单个文件", status=400)
        pid_s = str(item.get("parent_id") or "0")
        p_nodes = self.registry.get_dir_path(pid_s) or []
        base_p = "/" + "/".join(str(n.get("name") or "") for n in p_nodes if n.get("name"))
        full_p = (base_p.rstrip("/") + "/" + str(item.get("name") or "")) if base_p != "/" else ("/" + str(item.get("name") or ""))
        return {
            "id": fid_s,
            "name": str(item.get("name") or fid_s),
            "size": max(0, int(item.get("size") or 0)),
            "sha1": str(item.get("sha1") or "").strip().upper(),
            "pickcode": str(item.get("pickcode") or "").strip(),
            "mtime": max(0, int(item.get("mtime") or 0)),
            "path": full_p,
        }

    def probe_download_url(self, pickcode: str, *, user_agent: str) -> dict[str, Any]:
        """通过 read client 与 gate 申请 115 下载直链（遵守冷却与限速，仅供面板手动下载与 MediaInfo 探测）。"""
        pc = str(pickcode or "").strip()
        if not pc:
            raise DriveError("缺少文件 Pickcode，无法获取下载直链", status=400)
        self._raise_if_cooldown()
        with self._read_lane.acquire():
            try:
                api, _ = self._ensure_client("read")
                u = api.get_download_url(pc, user_agent=user_agent, strict=True)
            except Exception as exc:
                raise self._wrap_api_exc(exc) from exc
        url_s = str(u or "").strip()
        if not url_s.startswith(("http://", "https://")) or re.search(r"[\x00-\x20\x7f]", url_s):
            raise DriveError("115 未返回有效的下载直链", status=502)
        hdrs = dict(getattr(u, "headers", None) or {})
        return {"url": url_s, "headers": hdrs}

    def make_download_link(self, *, fid: str, user_agent: str) -> dict[str, Any]:
        """签发 115 一次性浏览器下载令牌（限速 10 次/分钟，TTL 60s，302 跳转并严格校验无额外 Cookie 依赖）。"""
        now = time.monotonic()
        with self._dl_lock:
            while self._dl_hits and (now - self._dl_hits[0]) > 60.0:
                self._dl_hits.popleft()
            if len(self._dl_hits) >= 10:
                raise DriveBusyError("浏览器下载请求过于频繁（上限 10 次/分钟），请稍候重试")
            self._dl_hits.append(now)

        ref = self.resolve_media_ref(fid)
        if not ref.get("pickcode"):
            raise DriveError("该文件缺少 Pickcode，无法获取下载直链", status=400)
        ua = str(user_agent or "").strip() or "Mozilla/5.0"
        dl = self.probe_download_url(ref["pickcode"], user_agent=ua)
        extra_hdrs = {
            k: v
            for k, v in (dl.get("headers") or {}).items()
            if k.lower() not in ("user-agent", "accept", "accept-encoding", "connection")
        }
        if extra_hdrs:
            raise DriveError(
                f"当前 115 直链需要额外请求头 ({', '.join(extra_hdrs.keys())})，无法直接通过浏览器 302 下载",
                status=400,
            )
        tok = secrets.token_urlsafe(24)
        exp = time.monotonic() + 60.0
        with self._dl_lock:
            # 顺手清理过期令牌
            for k in [k for k, v in self._dl_tokens.items() if v["exp"] < now]:
                self._dl_tokens.pop(k, None)
            self._dl_tokens[tok] = {
                "url": dl["url"],
                "name": ref["name"],
                "size": ref["size"],
                "exp": exp,
            }
        return {"url": f"/api/drive/dl/{tok}", "name": ref["name"], "size": ref["size"]}

    def consume_download_token(self, token: str) -> Optional[dict[str, Any]]:
        """消费一次性 115 下载令牌（消费即删，过期返回 None）。"""
        tok = str(token or "").strip()
        if not tok:
            return None
        now = time.monotonic()
        with self._dl_lock:
            rec = self._dl_tokens.pop(tok, None)
        if rec is None or rec["exp"] < now:
            return None
        return rec

    def get_op_status(self, op_id: int) -> Optional[dict[str, Any]]:
        with self._ro_conn() as conn:
            if conn is None:
                return None
            row = fs_ops_get(conn, int(op_id))
            if row is None:
                return None
            return {
                "id": int(row["id"]),
                "op": row["op"],
                "cloud_state": row["cloud_state"],
                "local_state": row["local_state"],
                "local_detail": row["local_detail"],
                "mappings": [x for x in str(row.get("mappings") or "").split(",") if x],
                "applied_at": row.get("applied_at"),
            }


__all__ = [
    "DriveError",
    "DriveBusyError",
    "DriveConflictError",
    "DriveForbiddenError",
    "DriveNotFoundError",
    "DriveService",
]
