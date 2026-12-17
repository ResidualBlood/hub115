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

import re
import secrets
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import contextmanager
from typing import Any, Iterator, Optional

from api115 import (
    BatchFatalError,
    P115ApiClient,
    P115Gate,
    PartialBatchError,
    create_client,
)
from api115.utils import RISK_PAT

from ..core.config import HubConfig
from ..core.db import connect, fs_ops_add, fs_ops_get, lookup_master_owners
from ..core.locks import AccountLockBusyError, acquire_lock_with_wait
from ..sync.remote import _peek_cookie_uid
from .cache import ItemRegistry, PageCache
from .emby_index import EmbyLocalIndex
from .policy import DirCachePolicyStore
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


class DriveService:
    """主账号 115 云盘文件浏览、搜索与安全写操作服务。"""

    def __init__(
        self,
        cfg_getter: Callable[[], HubConfig],
        *,
        logger: Optional[LogFn] = None,
        on_local_op_queued: Optional[Callable[[], None]] = None,
        policy_store: Optional[DirCachePolicyStore] = None,
    ):
        self._cfg_getter = cfg_getter
        self._logger = logger
        self._on_local_op_queued = on_local_op_queued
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

    def _log(self, msg: str) -> None:
        if self._logger:
            self._logger(msg)

    def reset(self) -> None:
        """主账号 Cookie 变更或重新验证时调用：关闭双客户端并清空缓存。"""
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
        self.cache.clear()
        self.registry.clear()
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
        for cid_k, rec in self.policies.load_dir_stats_index("115").items():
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
        self.policies.save_dir_stats_index("115", snap)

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
        cfg = self._cfg_getter()
        with self._ro_conn() as conn:
            if conn is None:
                return 0
            scopes = load_mapping_scopes(conn, cfg)
            return self.emby_index.prewarm_all(conn, scopes)

    def invalidate_browse_caches(self) -> None:
        """供外部同步/生活事件调用：仅清空非永久缓存；EmbyLocalIndex 改由单映射数据库指纹精准感知变动，未变更大库永久保热。"""
        self.cache.invalidate_volatile()
        self.subtree_cache.clear_volatile()

    def _invalidate_cids_deep(
        self,
        cids: Iterable[str],
        *,
        path_nodes_list: Sequence[Sequence[Mapping[str, Any]]] = (),
    ) -> None:
        """
        对目标目录及其完整祖先链（含所在内存子树根与继承策略祖先）同时失效内存分页、内存子树与磁盘持久化快照。
        确保在 hub115 面板内对永久缓存（ttl=0）目录或其任意深层子目录执行写操作/秒传/强制刷新后立即可见最新结果，
        且绝不影响其他无关的永久缓存目录。
        """
        all_cids: set[str] = set()
        for raw in cids:
            s = str(raw or "").strip()
            if s:
                all_cids.add(s)
        for pnodes in path_nodes_list:
            for nd in (pnodes or ()):
                nc = str(nd.get("cid") or "").strip()
                if nc:
                    all_cids.add(nc)

        # 必须在内存子树淘汰之前先反查所在子树根、子树祖先链、注册表路径与继承策略根！
        extra: set[str] = set()
        for c in list(all_cids):
            if c == "0":
                continue
            tree = self.subtree_cache.find_tree(c)
            if tree is not None:
                extra.add(tree.root_cid)
                extra.update(tree.ancestor_cids)
            rpath = self.registry.get_dir_path(c) or []
            for nd in rpath:
                nc = str(nd.get("cid") or "").strip()
                if nc:
                    extra.add(nc)
            pol = self._resolve_cache_policy(c, rpath)
            if pol.get("inherited_from"):
                extra.add(str(pol["inherited_from"]))
        all_cids.update(extra)

        self.policies.delete_disk_snapshots("115", all_cids)
        self.policies.delete_disk_snapshots("115_page", all_cids)
        self.cache.invalidate_cids(all_cids)
        self.subtree_cache.invalidate_cids(all_cids)
        self._forget_dir_stats(all_cids)

    def invalidate_target_dir(self, dst_cid: str) -> None:
        """供跨云秒传 / 备份计划写入 115 目标目录后定向刷新该目录及其祖先（即使设为 ttl=0 永久缓存也实时同步）。"""
        cid_s = str(dst_cid or "").strip()
        if not cid_s:
            return
        self._invalidate_cids_deep([cid_s])

    def invalidate_target_dirs(self, cids: Iterable[str]) -> None:
        """批量定向失效 115 目录及其祖先缓存（供媒体整理执行/回滚完成后一次刷新全部变动目录）。"""
        clean = [str(c).strip() for c in cids if str(c or "").strip()]
        if not clean:
            return
        self._invalidate_cids_deep(clean)
        self.emby_index.invalidate()

    def get_ancestors_pairs(self, cid: str) -> list[tuple[str, str]]:
        """只读获取 115 目录的完整祖先链 [(cid, name), ...]（优先命中内存路径缓存，否则走只读通道拉取）。"""
        cid_s = _validate_cid(cid, field="cid", allow_root=True)
        if cid_s == "0":
            return []
        cached = self.registry.get_dir_path(cid_s)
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

    def _sync_patched_trees_to_disk(
        self,
        modified_trees: Sequence[P115SubtreeSnapshot],
        evicted_roots: Sequence[str],
        *,
        unloaded_check_cids: Iterable[str] = (),
        unloaded_path_nodes: Sequence[Sequence[Mapping[str, Any]]] = (),
    ) -> None:
        """
        将原地修补后的内存子树同步覆写回持久化磁盘快照（0 次 115 读 API）：
          - 已被整体淘汰的根：删盘；
          - 已被原地修补的永久/长效树：立即原子覆写 .json.gz；
          - 若某受影响目录（或其持久化祖先）当前未加载到内存树，安全删其磁盘快照防下次读出旧盘。
        """
        if evicted_roots:
            self.policies.delete_disk_snapshots("115", evicted_roots)
            self.policies.delete_disk_snapshots("115_page", evicted_roots)
        if unloaded_check_cids:
            self.policies.delete_disk_snapshots("115_page", unloaded_check_cids)
        patched_roots: set[str] = set()
        policy_fids = self.policies.list_policy_folder_ids("115")
        stale_desc_disks: set[str] = set()
        now_wall = time.time()
        now_mono = time.monotonic()
        for tree in modified_trees:
            patched_roots.add(tree.root_cid)
            pol = self._resolve_cache_policy(tree.root_cid, tree.root_path)
            sb, sf, sd = tree.folder_stats.get(tree.root_cid, (0, 0, 0))
            self._remember_dir_stat(
                tree.root_cid,
                size=sb,
                file_count=sf,
                folder_count=sd,
                ttl=0.0 if pol["is_permanent"] else float(pol["effective_ttl"]),
            )
            if DirCachePolicyStore.should_persist_disk(pol["effective_ttl"], pol["source"]):
                orig_saved_at = now_wall - max(0.0, now_mono - float(tree.built_at))
                self.policies.save_disk_snapshot(
                    "115", tree.root_cid, tree.to_disk_dict(), saved_at=orig_saved_at
                )
            # P1-8：若该被修补父树内部存在曾独立落盘的子目录快照，一律清盘防父树淘汰/重启后命中旧子盘
            for pfid in policy_fids:
                if pfid != tree.root_cid and pfid in tree.folder_ids:
                    stale_desc_disks.add(pfid)

        # P1-8：对所有受影响但并非本次覆写根的目录与祖先，无论是否被上层内存树覆盖，一律清理其可能存在的旧磁盘快照
        stale_disk: set[str] = set(stale_desc_disks)
        for raw in unloaded_check_cids:
            c = str(raw or "").strip()
            if c and c != "0" and c not in patched_roots:
                stale_disk.add(c)
        for pnodes in unloaded_path_nodes:
            for nd in (pnodes or ()):
                nc = str(nd.get("cid") or "").strip()
                if nc and nc != "0" and nc not in patched_roots:
                    stale_disk.add(nc)
        stale_disk -= patched_roots
        if stale_disk:
            self.policies.delete_disk_snapshots("115", stale_disk)

    def _resolve_cache_policy(self, cid_s: str, path_nodes: Optional[Sequence[Mapping[str, Any]]] = None) -> dict[str, Any]:
        return self.policies.resolve(
            "115",
            cid_s,
            path_nodes,
            default_ttl=int(self.subtree_cache._ttl),
        )

    def set_dir_cache_policy(self, cid: str, ttl_sec: Optional[int]) -> dict[str, Any]:
        """设置或重置（ttl_sec=None）115 文件夹的自定义缓存时间（0 = 永久缓存，仅手动强制刷新失效）。"""
        cid_s = _validate_cid(cid, field="cid", allow_root=True)
        eff_own = self.policies.set_policy("115", cid_s, ttl_sec)
        if eff_own == 0:
            # 显式设为永久缓存(0)时解除超大黑名单，允许按温和限速模式为大归档目录建树并落盘
            self.subtree_cache.clear_oversized(cid_s)
        path_nodes = self.registry.get_dir_path(cid_s) or []
        pol = self._resolve_cache_policy(cid_s, path_nodes)
        new_ttl = float(pol["effective_ttl"])
        tree = self.subtree_cache.update_ttl_for_cid(cid_s, new_ttl)
        if tree is not None:
            if DirCachePolicyStore.should_persist_disk(pol["effective_ttl"], pol["source"]):
                self.policies.save_disk_snapshot("115", tree.root_cid, tree.to_disk_dict())
            elif eff_own is None:
                self.policies.delete_disk_snapshot("115", tree.root_cid)
        # 若缩短或恢复默认 TTL，同时清理该目录旧分页缓存以防旧永久页残留
        if eff_own is None or (eff_own > 0):
            self.cache.invalidate_cids([cid_s])
        return pol

    def close(self) -> None:
        self.reset()

    def _ensure_client(self, kind: str) -> tuple[P115ApiClient, P115Gate]:
        cfg = self._cfg_getter()
        with self._client_lock:
            if kind == "read" and self._read_api is not None and self._read_gate is not None:
                return self._read_api, self._read_gate
            if kind == "meta" and self._meta_api is not None and self._meta_gate is not None:
                return self._meta_api, self._meta_gate
            if kind == "write" and self._write_api is not None and self._write_gate is not None:
                return self._write_api, self._write_gate
            # 交互翻页(read)短超时快速返回；统计/子树预热(meta)独立通道保留 1 次重试防偶发 fs_info_open 瞬时抖动中止建树
            is_meta = kind == "meta"
            is_read = kind == "read"
            api, gate = create_client(
                cookie_path=cfg.account.cookie_path,
                auth_cookie_path=cfg.account.auth_cookie_path,
                open_token_path=cfg.account.open_token_path,
                open_app_id=cfg.account.open_app_id,
                cookie_only=cfg.account.cookie_only,
                rate=cfg.account.rate,
                max_calls=0,
                retries=1 if is_meta else (1 if is_read else 2),
                timeout=22.0 if is_meta else (10.0 if is_read else 15.0),
                logger=self._logger,
            )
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
        if isinstance(exc, BatchFatalError):
            raw_msg = str(exc)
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
            scopes = load_mapping_scopes(conn, cfg)
        mi = master_info or {}
        return {
            "provider": "115",
            "provider_label": "115 网盘",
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
    ) -> dict[str, Any]:
        cid_s = _validate_cid(cid, field="cid", allow_root=True)
        off = max(0, int(offset or 0))
        lim = max(1, min(int(limit or 100), 200))
        eff_order = str(order or "file_name").strip()
        if eff_order not in ("file_name", "file_size", "user_utime", "file_type"):
            eff_order = "file_name"
        key = ("l", cid_s, eff_order, bool(asc), bool(folders_first), bool(dirs_only), off, lim)
        known_path = self.registry.get_dir_path(cid_s) or []
        pol = self._resolve_cache_policy(cid_s, known_path)

        # 1) 强制刷新先按完整祖先链精准失效内存与磁盘持久化快照并短暂绕过 SQLite 直连云端；
        #    否则依次优先命中：内存子树 -> 永久/长效磁盘快照 -> Emby 本地 SQLite 实时索引（均 0 次 115 API！）
        if force:
            self._invalidate_cids_deep([cid_s], path_nodes_list=[known_path])
            if cid_s != "0":
                self._mark_live_bypass([cid_s], ttl=300.0)
        elif cid_s != "0":
            hit_tree = self.subtree_cache.find_tree(cid_s)
            if hit_tree is None and DirCachePolicyStore.should_persist_disk(pol["effective_ttl"], pol["source"]):
                for cand_id in (cid_s, pol.get("inherited_from") or ""):
                    if not cand_id:
                        continue
                    disk_hit = self.policies.load_disk_snapshot("115", cand_id, effective_ttl=pol["effective_ttl"])
                    if disk_hit is not None:
                        snap_disk = P115SubtreeSnapshot.from_disk_dict(
                            disk_hit[0], ttl=float(pol["effective_ttl"]), age_sec=disk_hit[1]
                        )
                        if cid_s in snap_disk.folder_ids:
                            self.subtree_cache.put_loaded_snapshot(snap_disk.root_cid, snap_disk)
                            hit_tree = snap_disk
                            break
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
                    scopes = load_mapping_scopes(conn, cfg)
                    dir_scope, decorated = decorate_page_items(scopes, cfg, cid_s, path_nodes, raw_page.get("items") or [])
                rem_tree = hit_tree.remaining_ttl()
                exp_ts = int(time.time() + rem_tree) if rem_tree > 0.0 else 0
                return {
                    "cid": cid_s,
                    "path": path_nodes,
                    "count": int(raw_page.get("count") or 0),
                    "offset": off,
                    "limit": lim,
                    "items": decorated,
                    "scope": dir_scope,
                    "from_cache": True,
                    "tree_cached": True,
                    "tree_warming": False,
                    "sqlite_index": False,
                    "cache_policy": pol,
                    "cache_expires_at": exp_ts,
                    "cooldown": self._cooldown_seconds(),
                }

            # 1b) Emby 映射库零 API 本地 SQLite 直读（1.82 PB / 十万级大库 0 API 毫秒级秒开，自带递归文件夹大小）
            if not self._is_live_bypassed(cid_s):
                cfg = self._cfg_getter()
                with self._ro_conn() as conn:
                    scopes = load_mapping_scopes(conn, cfg)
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
                            "cache_policy": pol,
                            "cooldown": self._cooldown_seconds(),
                        }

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
                disk_pg = self.policies.load_disk_snapshot("115_page", cid_s, effective_ttl=pol["effective_ttl"])
                if disk_pg is not None and isinstance(disk_pg[0], dict):
                    cached_pg = dict(disk_pg[0])
                    if int(cached_pg.get("limit") or 0) >= lim or int(cached_pg.get("count") or 0) <= len(cached_pg.get("items") or []):
                        cached_pg["items"] = list(cached_pg.get("items") or [])[:lim]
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
                    self.policies.save_disk_snapshot("115_page", cid_s, {"limit": lim, **fetched})
                except Exception:
                    pass
            return fetched

        page_ttl = (
            0.0
            if pol["is_permanent"]
            else (float(pol["effective_ttl"]) if pol["source"] != "default" else self.cache.list_ttl)
        )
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
        raw_items = raw_page.get("items") or []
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
        with self._ro_conn() as conn:
            scopes = load_mapping_scopes(conn, cfg)
            # 用本地 SQLite 零 API 回填所有 Emby 映射根及其中间聚合父目录（如 01.Emby_Movies_Done）大小
            self.emby_index.backfill_mapping_root_sizes(conn, scopes, raw_items, parent_path_nodes=path_nodes)
            dir_scope, decorated = decorate_page_items(scopes, cfg, cid_s, path_nodes, raw_items)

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

                is_large = f_cnt > 25_000 or d_cnt > 15_000
                held_large = False
                if is_large:
                    if not self.subtree_cache._large_warm_lock.acquire(blocking=False):
                        return {"aborted": True}
                    held_large = True
                    self._log(
                        f"[hub115-drive] 永久缓存大目录开始限速建树 (cid={rcid}, 预计 {f_cnt} 文件 / {d_cnt} 目录, 页间节流 0.35s)..."
                    )
                try:
                    p_sleep = 0.35 if is_large else 0.0

                    def _abort_chk() -> bool:
                        return self._cooldown_seconds() > 0 or self.subtree_cache.current_gen() != start_gen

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
                sb, sf, sd = snap.folder_stats.get(snap.root_cid, (0, 0, 0))
                self._remember_dir_stat(
                    snap.root_cid,
                    size=sb,
                    file_count=sf,
                    folder_count=sd,
                    ttl=0.0 if pol["is_permanent"] else float(pol["effective_ttl"]),
                )
                if DirCachePolicyStore.should_persist_disk(pol["effective_ttl"], pol["source"]):
                    if self.subtree_cache.current_gen() != start_gen:
                        return
                    self.policies.save_disk_snapshot("115", snap.root_cid, snap.to_disk_dict())
                    # 落盘期间若发生了写失效（gen 递增），立刻删盘防旧预热覆盖最新状态
                    if self.subtree_cache.current_gen() != start_gen:
                        self.policies.delete_disk_snapshot("115", snap.root_cid)

            tree_warming = self.subtree_cache.trigger_warmup(
                cid_s,
                path_nodes,
                initial_items=raw_items,
                total_count=tot_cnt,
                fetch_bundle_fn=_fetch_subtree_bundle,
                ttl=float(pol["effective_ttl"]),
                is_permanent=is_perm_dir,
                on_stored=_on_tree_stored,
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
            "sqlite_index": False,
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
    ) -> dict[str, Any]:
        cid_s = _validate_cid(cid, field="cid", allow_root=True)
        kw = str(keyword or "").strip()
        if not kw:
            raise DriveError("请输入搜索关键词", status=400)
        off = max(0, int(offset or 0))
        lim = max(1, min(int(limit or 100), 200))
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

        cfg = self._cfg_getter()
        path_nodes = self.registry.get_dir_path(cid_s) or []
        with self._ro_conn() as conn:
            scopes = load_mapping_scopes(conn, cfg)
            dir_scope, decorated = decorate_page_items(
                scopes, cfg, cid_s, path_nodes, raw_res.get("items") or [], is_search=True
            )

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
            "cooldown": self._cooldown_seconds(),
        }

    def get_item_info(self, fid: str, *, force: bool = False) -> dict[str, Any]:
        """单次请求获取文件或文件夹统计详情（2 分钟 LRU + single-flight 缓存），并附带 0 API Emby 受控与本地 STRM 数。"""
        fid_s = _validate_cid(fid, field="fid", allow_root=False)
        key = ("info", fid_s)

        if force:
            self.subtree_cache.invalidate_cids([fid_s])
            sub_hit = None
        else:
            sub_hit = self.subtree_cache.find_item(fid_s)
            if sub_hit is None and not self._is_live_bypassed(fid_s):
                cfg_i = self._cfg_getter()
                with self._ro_conn() as conn_i:
                    scopes_i = load_mapping_scopes(conn_i, cfg_i)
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

        # paths 是父级祖先链；计算目录自身或文件所在父目录的 Emby 受控状态与本地 STRM 数（0 API）
        parent_paths = info.get("paths") or []
        is_dir = bool(info.get("is_dir"))
        self_nodes = [*parent_paths, {"cid": fid_s, "name": str(info.get("name") or "")}] if is_dir else parent_paths
        parent_cid = str(parent_paths[-1]["cid"]) if parent_paths else "0"

        cfg = self._cfg_getter()
        local_strm = 0
        with self._ro_conn() as conn:
            scopes = load_mapping_scopes(conn, cfg)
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

    def _ensure_dir_path(self, cid: str) -> list[dict[str, str]]:
        """获取目录完整祖先链（优先命中 ItemRegistry 0 API；未命中再发 1 次 get_dir_ancestors）。"""
        cid_s = _validate_cid(cid, field="cid", allow_root=True)
        if cid_s == "0":
            return []
        cached = self.registry.get_dir_path(cid_s)
        if cached is not None:
            return cached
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

    def _resolve_item_parent_paths(
        self,
        items: Sequence[Mapping[str, Any]],
        fallback_cid: str,
    ) -> dict[str, list[dict[str, str]]]:
        """按每个条目真实的 parent_id 去重获取完整祖先链（常规浏览仅 1 个父目录 0 API；搜索结果精准逐父补查）。"""
        pids = {str(it.get("parent_id") or fallback_cid or "0") for it in items}
        pids.add(str(fallback_cid or "0"))
        out: dict[str, list[dict[str, str]]] = {}
        for pid in sorted(pids):
            out[pid] = self._ensure_dir_path(pid)
        return out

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
        items, missing = self.registry.get_many(fid_list)
        if missing:
            raise DriveConflictError("文件列表已过期，请刷新当前目录后再试")
        path_by_pid = self._resolve_item_parent_paths(items, from_s)
        from_path = path_by_pid.get(from_s, [])
        cfg = self._cfg_getter()
        with self._ro_conn() as conn:
            scopes = load_mapping_scopes(conn, cfg)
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
        cfg = self._cfg_getter()
        uid = _peek_cookie_uid(cfg.account.cookie_path)
        lock = None
        if controlled:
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
        item = self.registry.get(fid_s)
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
        from_path = self._ensure_dir_path(eff_pid)
        cfg = self._cfg_getter()
        with self._ro_conn() as conn:
            scopes = load_mapping_scopes(conn, cfg)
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
            # 异常结果不确定，降级按祖先链深度失效防陈旧
            self._invalidate_cids_deep([*inv_cids, fid_s], path_nodes_list=[from_path])
            raise

        # 写成功：原地增量修补已加载的内存子树并同步覆写磁盘快照（0 次 115 读 API，无需重拉大目录！）
        self.cache.invalidate_cids(inv_cids)
        self.emby_index.invalidate()
        if controlled:
            self._mark_live_bypass(inv_cids, ttl=15.0)
        mod_trees = self.subtree_cache.patch_rename(fid_s, clean_name)
        self._sync_patched_trees_to_disk(
            mod_trees,
            [],
            unloaded_check_cids=[*inv_cids, fid_s],
            unloaded_path_nodes=[from_path],
        )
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
        return {
            "ok": True,
            "op_id": op_id,
            "cloud": {"done": [fid_s], "skipped_conflicts": [], "failed": []},
            "local": {"state": local_state},
        }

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

        items, missing = self.registry.get_many(fid_list)
        if missing:
            raise DriveConflictError("部分文件信息已过期，请刷新当前目录后再移动")

        # 逐项过滤已在目标目录中的条目（支持从搜索结果移动到搜索根目录）
        movable_items = [it for it in items if str(it.get("parent_id") or from_s or "0") != dst_s]
        if not movable_items:
            return {
                "ok": True,
                "op_id": 0,
                "cloud": {"done": [], "skipped_conflicts": [], "failed": []},
                "local": {"state": "skipped_outside"},
            }
        movable_fids = [it["id"] for it in movable_items]

        path_by_pid = self._resolve_item_parent_paths(movable_items, from_s)
        dst_path = self._ensure_dir_path(dst_s)
        dst_anc_cids = {dst_s, *(n["cid"] for n in dst_path if n.get("cid"))}

        cfg = self._cfg_getter()
        eff_confirm_local = 0
        with self._ro_conn() as conn:
            scopes = load_mapping_scopes(conn, cfg)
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
                    expect = movable_items[0]["name"] if len(movable_items) == 1 else "DELETE"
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
        merged_file_conflicts: list[str] = []
        emptied_src_parents: dict[str, str] = {}  # emptied_cid -> parent_cid

        all_move_inv = {from_s, dst_s}
        for it in movable_items:
            all_move_inv.add(str(it.get("parent_id") or from_s))
            if it["is_dir"]:
                all_move_inv.add(it["id"])

        item_by_id = {it["id"]: it for it in movable_items}

        self._raise_if_cooldown()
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
            self._invalidate_cids_deep(
                [*all_move_inv, *movable_fids],
                path_nodes_list=[dst_path, *path_by_pid.values()],
            )
            raise

        moved_items = [item_by_id[f] for f in moved_fids if f in item_by_id]
        did_merge = bool(merged_top_dirs or merged_moved_items or emptied_src_parents)
        if partial_err or failed_fids or did_merge:
            self._invalidate_cids_deep(
                [*all_move_inv, *movable_fids],
                path_nodes_list=[dst_path, *path_by_pid.values()],
            )
            self.emby_index.invalidate()
            if controlled or did_merge:
                self._mark_live_bypass(all_move_inv, ttl=30.0)
        elif moved_items:
            # 移动全部成功且无目录合并：原地增量修补源/目标内存子树并覆写持久化磁盘快照（0 API）
            self.cache.invalidate_cids(all_move_inv)
            self.emby_index.invalidate()
            if controlled:
                self._mark_live_bypass(all_move_inv, ttl=15.0)
            mod_trees, ev_roots = self.subtree_cache.patch_move(moved_items, dst_s)
            self._sync_patched_trees_to_disk(
                mod_trees,
                ev_roots,
                unloaded_check_cids=[*all_move_inv, dst_s],
                unloaded_path_nodes=[dst_path, *path_by_pid.values()],
            )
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
    ) -> dict[str, Any]:
        fid_list = _validate_fids(list(fids))
        from_s = _validate_cid(from_cid, field="from_cid", allow_root=True)
        items, missing = self.registry.get_many(fid_list)
        if missing:
            raise DriveConflictError("部分文件信息已过期，请刷新当前目录后再删除")

        path_by_pid = self._resolve_item_parent_paths(items, from_s)
        cfg = self._cfg_getter()
        eff_confirm_local = 0
        with self._ro_conn() as conn:
            scopes = load_mapping_scopes(conn, cfg)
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
        try:
            with self._write_lane.acquire():
                with self._account_lock_if_needed(controlled):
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
            self._invalidate_cids_deep(
                [*all_del_inv, *fid_list],
                path_nodes_list=list(path_by_pid.values()),
            )
            raise

        item_by_id = {it["id"]: it for it in items}
        del_items = [item_by_id[f] for f in deleted_fids if f in item_by_id]
        if partial_err or failed_fids:
            self._invalidate_cids_deep(
                [*all_del_inv, *fid_list],
                path_nodes_list=list(path_by_pid.values()),
            )
        elif deleted_fids:
            # 删除成功：原地从内存子树摘除节点、重算所有父目录递归大小并覆写持久化磁盘快照（0 API）
            self.cache.invalidate_cids(all_del_inv)
            self.emby_index.invalidate()
            if controlled:
                self._mark_live_bypass(all_del_inv, ttl=15.0)
            mod_trees, ev_roots = self.subtree_cache.patch_delete(deleted_fids)
            self._sync_patched_trees_to_disk(
                mod_trees,
                ev_roots,
                unloaded_check_cids=[*all_del_inv, *deleted_fids],
                unloaded_path_nodes=list(path_by_pid.values()),
            )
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
            scopes = load_mapping_scopes(conn, cfg)
            dir_scope = resolve_dir_scope(scopes, cfg, parent_s, parent_path)
            extra_maps: set[str] = set()
            if conn is not None and parent_s != "0":
                enabled_set = {s.name for s in scopes if s.enabled}
                _, co = lookup_master_owners(conn, fids=[], cids=[parent_s])
                extra_maps = {m for m in co.values() if m in enabled_set}

        controlled = bool(dir_scope["controlled"] or extra_maps)
        target_maps = sorted({*([dir_scope["mapping"]] if dir_scope.get("mapping") else []), *extra_maps})

        self._raise_if_cooldown()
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
            self._invalidate_cids_deep([parent_s], path_nodes_list=[parent_path])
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
        self._sync_patched_trees_to_disk(
            mod_trees,
            [],
            unloaded_check_cids=[parent_s],
            unloaded_path_nodes=[parent_path],
        )
        self.registry.remember_items([new_node], default_parent_id=parent_s)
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
        items, missing = self.registry.get_many(fid_list)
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
            scopes = load_mapping_scopes(conn, cfg)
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
                    if existing_names:
                        kept: list[dict[str, Any]] = []
                        for it in items:
                            if str(it["name"]).casefold() in existing_names:
                                skipped_names.append(str(it["name"]))
                            else:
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
            self._invalidate_cids_deep([dst_s], path_nodes_list=[dst_path])
            raise

        # 115 batch_copy 不返回新 ID，失效目标目录与相关子树缓存以便下次刷新直连最新结果
        self._invalidate_cids_deep([dst_s], path_nodes_list=[dst_path])
        self.emby_index.invalidate()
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
