# -*- coding: utf-8 -*-
"""
115 远端会话管理、目录树加载与完整性评估（唯一 115 出口：api115）。

关键保障：
  - 先从 Cookie 预解析 UID 并持有 P115AccountLock，再调用 create_client()，避免构造期联网突破限速；
  - 所有 mapping 串行复用同一把账号锁与同一个 P115Gate（硬钳制 <= 3.0 次/秒）；
  - 绝不信任 P115TreeSnapshot.files[].path，统一从 snap.dirs 的 pid 链向上重建到 scan_cid，
    避免文件名含 '/' 错层与 dir_map 缺失静默落到根目录；
  - 输出 RemoteTree.complete 与 unresolved_fids，为防误删熔断提供精确依据。
"""

from __future__ import annotations

import gzip
import json
import os
import re
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Optional

from api115 import (
    P115AccountLock,
    P115ApiClient,
    P115Gate,
    P115TreeLoader,
    create_client,
    default_cookie_path,
    parse_115_target,
    parse_cookie_meta,
)
from api115.utils import extract_file_ext

from ..core.config import ConfigError, HubConfig, MappingCfg
from ..core.db import DirRow, FileRow, MappingRow
from ..core.locks import AccountLockBusyError, acquire_lock_with_wait
from ..core.naming import normalize_sha1, split_stem_ext

LogFn = Callable[[str], None]
_SAFE_CACHE_NAME_RE = re.compile(r"[^0-9A-Za-z._-]+")


class MappingAbortError(RuntimeError):
    """单个 mapping 触发安全中止（如根目录被删除或 cloud_cid 变更），禁止删除并跳过本 mapping。"""


@dataclass(frozen=True, slots=True)
class RemoteFile:
    fid: str
    pid: str
    name: str
    size: int
    sha1: str
    pickcode: str
    mtime: int
    dir_parts: tuple[str, ...]
    ext: str
    kind: Literal["video", "subtitle", "metadata"]

    @property
    def rel_path(self) -> str:
        return "/".join((*self.dir_parts, self.name)) if self.dir_parts else self.name


@dataclass
class RemoteTree:
    mapping: MappingCfg
    scan_cid: str
    scan_path: str
    # cid -> (parent_cid, raw_name, dir_parts_relative_to_mapping_root)
    dirs: dict[str, tuple[str, str, tuple[str, ...]]] = field(default_factory=dict)
    # 扫描根下全部有效后代目录 cid（排除过滤前），用于跨 mapping 重叠校验
    all_descendant_cids: set[str] = field(default_factory=set)
    # 过滤后的视频与字幕文件（fid -> RemoteFile）
    files: dict[str, RemoteFile] = field(default_factory=dict)
    # pid 链无法追溯到 scan_cid 的孤儿文件 fid（必须冻结，不增不移不删）
    unresolved_fids: set[str] = field(default_factory=set)
    reported_count: int = 0
    listed_count: int = 0
    complete: bool = True
    incomplete_reasons: list[str] = field(default_factory=list)
    # Phase 3 (tree_cache v2 & 生活事件前滚基线字段)
    uid: str = ""
    snapshot_at: int = 0
    life_cursor: int = 0
    subs_complete: bool = True
    excluded_cids: set[str] = field(default_factory=set)
    # 未匹配上视频的候选外挂字幕池（fid -> RemoteFile），供后续视频到达/改名时零请求重新匹配
    aux_subs: dict[str, RemoteFile] = field(default_factory=dict)
    # 正在等待子树补拉的目录 cid 集合（规划期冻结其下所有 DB 行防误删）
    pending_cids: set[str] = field(default_factory=set)
    # 元数据文件清单（fid -> RemoteFile，dir_parts 不维护，本地目录按 pid 解析）；不进 DB、不参与删除
    meta_files: dict[str, RemoteFile] = field(default_factory=dict)
    # meta_files 完整覆盖的扩展名（只有完整拉树能扩大）；meta_stale 表示缓存里有需要落盘丢弃的旧覆盖声明
    meta_exts: frozenset[str] = frozenset()
    meta_stale: bool = False


def _peek_cookie_uid(cookie_path: str) -> str:
    p = Path(cookie_path).expanduser() if str(cookie_path or "").strip() else default_cookie_path()
    if p.is_file():
        try:
            uid, _, _ = parse_cookie_meta(p.read_text(encoding="utf-8").strip())
            if uid:
                return uid
        except OSError:
            pass
    return "default"


def _acquire_lock_with_wait(uid: str, wait_seconds: float, logger: Optional[LogFn] = None) -> P115AccountLock:
    return acquire_lock_with_wait(
        uid,
        wait_seconds=wait_seconds,
        busy_exc_cls=AccountLockBusyError,
        label="115 账号锁",
        logger=logger,
    )


class SyncSession:
    """持有同账号进程锁 + 统一 P115ApiClient/P115Gate 的会话上下文。"""

    def __init__(
        self,
        cfg: HubConfig,
        *,
        enable_call_log: bool = False,
        wait_seconds: Optional[float] = None,
        max_calls: Optional[int] = None,
        rate: Optional[float] = None,
        cookie_only: Optional[bool] = None,
        logger: Optional[LogFn] = None,
    ):
        self.cfg = cfg
        self.enable_call_log = bool(enable_call_log)
        self.wait_seconds = wait_seconds
        self.max_calls = max_calls
        self.rate = rate
        self.cookie_only = cookie_only
        self.logger = logger
        self._lock: Optional[P115AccountLock] = None
        self.api: Optional[P115ApiClient] = None
        self.gate: Optional[P115Gate] = None

    def __enter__(self) -> "SyncSession":
        uid = _peek_cookie_uid(self.cfg.account.cookie_path)
        eff_wait = self.cfg.account.lock_wait_seconds if self.wait_seconds is None else float(self.wait_seconds)
        background = self.cfg.life.enabled or self.cfg.metadata.upload_enabled  # 有后台任务占锁时多等一会
        if self.wait_seconds is None and background and eff_wait < 180:
            eff_wait = 180.0
        self._lock = _acquire_lock_with_wait(uid, eff_wait, self.logger)
        call_log = str(self.cfg.log_dir / "api_calls.jsonl") if self.enable_call_log else ""
        try:
            self.api, self.gate = create_client(
                cookie_path=self.cfg.account.cookie_path,
                auth_cookie_path=self.cfg.account.auth_cookie_path,
                open_token_path=self.cfg.account.open_token_path,
                open_app_id=self.cfg.account.open_app_id,
                cookie_only=self.cfg.account.cookie_only if self.cookie_only is None else bool(self.cookie_only),
                rate=self.cfg.account.rate if self.rate is None else float(self.rate),
                max_calls=self.cfg.safety.max_api_calls if self.max_calls is None else int(self.max_calls),
                call_log_path=call_log,
                logger=self.logger,
            )
        except Exception:
            self._cleanup()
            raise
        return self

    def yield_lock(self, seconds: float) -> None:
        """暂时让出账号锁给其他进程；拿不回时抛 AccountLockBusyError。"""
        if self._lock is not None:
            self._lock.__exit__(None, None, None)
            self._lock = None
        time.sleep(seconds)
        self._lock = _acquire_lock_with_wait(_peek_cookie_uid(self.cfg.account.cookie_path), 0.0, self.logger)

    def _cleanup(self) -> None:
        if self.gate is not None:
            try:
                self.gate.close()
            except Exception:
                pass
            self.gate = None
        if self._lock is not None:
            try:
                self._lock.__exit__(None, None, None)
            except Exception:
                pass
            self._lock = None

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._cleanup()
        return False


def resolve_mapping_cid(api: P115ApiClient, mapping_cfg: MappingCfg) -> tuple[str, str]:
    """解析 mapping.cloud 为 (cid, hint_cloud_path)。"""
    cid, cpath = parse_115_target(mapping_cfg.cloud, min_cid_digits=1, allow_slash_path=True)
    if cid:
        return cid, ""
    if cpath:
        resolved = api.resolve_path_to_cid(cpath)
        return str(resolved).strip(), cpath.strip("/")
    raise ConfigError(f"无法解析 mapping '{mapping_cfg.name}' 的 cloud 目标: {mapping_cfg.cloud!r}")


def _matches_any_regex(text: str, patterns: Sequence[Any]) -> bool:
    return any(p.search(text) for p in patterns)


def dir_parts_excluded(parts: Sequence[str], cfg: HubConfig) -> bool:
    """判断相对目录段是否命中 exclude_dir_names 或 exclude_regex（全量与增量共用）。"""
    exclude_names = cfg.filters.exclude_dir_names
    exclude_regex = cfg.filters.exclude_regex
    return any(
        seg.strip().casefold() in exclude_names or _matches_any_regex(seg, exclude_regex)
        for seg in parts
    )


def classify_file(
    name: str,
    size: int,
    cfg: HubConfig,
    *,
    include_subs: bool = True,
    files_type_filter: int = 0,
) -> Optional[Literal["video", "subtitle"]]:
    """统一文件分类函数（全量与生活事件增量共用，确保过滤规则逐字节一致）。"""
    if not name or _matches_any_regex(name, cfg.filters.exclude_regex):
        return None
    ext = extract_file_ext(name).lower()
    if ext in cfg.filters.video_exts:
        if int(size or 0) < cfg.filters.min_video_size_bytes:
            return None
        return "video"
    if include_subs and int(files_type_filter or 0) != 4 and ext in cfg.subtitles.exts:
        return "subtitle"
    return None


def is_metadata_file(name: str, cfg: HubConfig, exts: frozenset[str]) -> bool:
    """exts 为该映射生效的元数据扩展名（cfg.metadata_exts），空集恒为 False。"""
    if not exts or not name or _matches_any_regex(name, cfg.filters.exclude_regex):
        return False
    return extract_file_ext(name).lower() in exts and not name.casefold().endswith("-mediainfo.json")


def _sub_matches_video_stems(sub_stem_cf: str, video_stems_cf: set[str]) -> bool:
    if sub_stem_cf in video_stems_cf:
        return True
    for vs in video_stems_cf:
        if not vs:
            continue
        if sub_stem_cf.startswith(vs) and len(sub_stem_cf) > len(vs):
            if sub_stem_cf[len(vs)] in (".", "_", "-", " ", "[", "("):
                return True
    return False


def rematch_subtitles_in_dir(
    tree: RemoteTree,
    pid: str,
    cfg: HubConfig,
    *,
    include_subs: Optional[bool] = None,
) -> None:
    """在单目录 pid 内根据当前视频主名集合重新匹配字幕（在 tree.files 与 tree.aux_subs 之间无损双向移动）。"""
    subs_on = (
        (cfg.subtitles.enabled if tree.mapping.subtitles is None else bool(tree.mapping.subtitles))
        if include_subs is None
        else bool(include_subs)
    )
    preserve_leading = cfg.safety.naming_mode == "posix"
    video_stems: set[str] = set()
    dir_subs: dict[str, RemoteFile] = {}
    for fid, rf in list(tree.files.items()):
        if rf.pid != pid:
            continue
        if rf.kind == "video":
            st, _ = split_stem_ext(rf.name, preserve_leading=preserve_leading)
            video_stems.add(st.casefold())
        elif rf.kind == "subtitle":
            dir_subs[fid] = rf
            tree.files.pop(fid, None)
    for fid, rf in list(tree.aux_subs.items()):
        if rf.pid != pid:
            continue
        dir_subs[fid] = rf
        tree.aux_subs.pop(fid, None)

    if not dir_subs:
        return
    if not subs_on or not video_stems:
        tree.aux_subs.update(dir_subs)
        return
    match_mode = cfg.subtitles.match
    for fid, sub in dir_subs.items():
        if match_mode == "same_dir":
            tree.files[fid] = sub
        else:
            s_stem, _ = split_stem_ext(sub.name, preserve_leading=preserve_leading)
            if _sub_matches_video_stems(s_stem.casefold(), video_stems):
                tree.files[fid] = sub
            else:
                tree.aux_subs[fid] = sub


def load_remote_tree(
    api: P115ApiClient,
    mapping_cfg: MappingCfg,
    cfg: HubConfig,
    *,
    expected_cid: str = "",
    include_subtitles: Optional[bool] = None,
    type_filter: Optional[int] = None,
    life_cursor: int = 0,
    logger: Optional[LogFn] = None,
) -> RemoteTree:
    """
    通过 api115.P115TreeLoader 拉取单个 mapping 的远端目录树并构建 RemoteTree：
      - 若 expected_cid 非空且解析出的 cid 与其不符，抛出 MappingAbortError（防止同名替换目录误清库）；
      - 若根目录不存在或被删除（FileNotFoundError），抛出 MappingAbortError；
      - 严格通过 pid 链重建相对目录段，孤儿 pid 放入 unresolved_fids 冻结。
    """
    try:
        scan_cid, _ = resolve_mapping_cid(api, mapping_cfg)
    except FileNotFoundError as exc:
        raise MappingAbortError(f"mapping '{mapping_cfg.name}' 云端根目录不存在: {exc}") from exc

    if expected_cid and str(expected_cid).strip() != scan_cid:
        raise MappingAbortError(
            f"mapping '{mapping_cfg.name}' 解析出的 cloud_cid ({scan_cid}) 与数据库锁定值 ({expected_cid}) 不一致，"
            f"疑似云端根目录被替换或改名，已中止以防误删全库。"
        )

    eff_type_filter = mapping_cfg.files_type_filter if type_filter is None else int(type_filter)
    snapshot_at = int(time.time())
    loader = P115TreeLoader(api, logger=logger)
    try:
        snap = loader.load_snapshot(
            scan_cid=scan_cid,
            out_cid=scan_cid,
            load_out_index=False,
            type_filter=eff_type_filter,
        )
    except FileNotFoundError as exc:
        raise MappingAbortError(f"mapping '{mapping_cfg.name}' 扫描根目录 (cid={scan_cid}) 已被删除或不可访问: {exc}") from exc

    # 1. 从 snap.dirs 重建 cid -> (pid, name)，并严格校验可沿 pid 链回溯到 scan_cid
    raw_dir_map: dict[str, tuple[str, str]] = {}
    for d in snap.dirs:
        dcid = str(d.get("cid") or "").strip()
        dpid = str(d.get("pid") or "").strip()
        dname = str(d.get("name") or "")
        if dcid and dname:
            raw_dir_map[dcid] = (dpid, dname)

    resolved_parts: dict[str, Optional[tuple[str, ...]]] = {scan_cid: ()}

    def _trace_to_root(cid: str) -> Optional[tuple[str, ...]]:
        if cid in resolved_parts:
            return resolved_parts[cid]
        chain: list[tuple[str, str]] = []
        visiting: set[str] = set()
        cur = cid
        while cur != scan_cid:
            if cur in resolved_parts:
                base = resolved_parts[cur]
                if base is None:
                    for c_node, _ in chain:
                        resolved_parts[c_node] = None
                    return None
                acc = base
                for c_node, nm in reversed(chain):
                    acc = (*acc, nm)
                    resolved_parts[c_node] = acc
                return resolved_parts[cid]
            if cur == "0" or cur in visiting or len(chain) >= 128 or cur not in raw_dir_map:
                for c_node, _ in chain:
                    resolved_parts[c_node] = None
                return None
            visiting.add(cur)
            pid_c, nm_c = raw_dir_map[cur]
            chain.append((cur, nm_c))
            cur = pid_c
        acc = ()
        for c_node, nm in reversed(chain):
            acc = (*acc, nm)
            resolved_parts[c_node] = acc
        return resolved_parts[cid]

    all_descendant_cids: set[str] = set()
    included_dirs: dict[str, tuple[str, str, tuple[str, ...]]] = {}
    excluded_dir_cids: set[str] = set()

    exclude_names = cfg.filters.exclude_dir_names
    exclude_regex = cfg.filters.exclude_regex

    for dcid, (dpid, dname) in raw_dir_map.items():
        if dcid == scan_cid:
            continue
        parts = _trace_to_root(dcid)
        if parts is None:
            continue
        all_descendant_cids.add(dcid)
        if any(seg.strip().casefold() in exclude_names or _matches_any_regex(seg, exclude_regex) for seg in parts):
            excluded_dir_cids.add(dcid)
        else:
            included_dirs[dcid] = (dpid, dname, parts)

    # 2. 遍历 snap.files，分类 video / subtitle 并识别 unresolved_fids
    listed_count = len(snap.files)
    reported_count = int(getattr(snap, "files_reported_count", 0) or 0)
    video_exts = cfg.filters.video_exts
    min_video_bytes = cfg.filters.min_video_size_bytes
    subs_on = cfg.subtitles.enabled if include_subtitles is None else bool(include_subtitles)
    sub_exts = cfg.subtitles.exts

    meta_exts = cfg.metadata_exts(mapping_cfg)
    meta_files: dict[str, RemoteFile] = {}
    unresolved_fids: set[str] = set()
    videos: dict[str, RemoteFile] = {}
    video_stems_by_pid: dict[str, set[str]] = {}
    candidate_subs: list[RemoteFile] = []

    for f in snap.files:
        fid = str(f.get("fid") or "").strip()
        if not fid:
            continue
        fpid = str(f.get("pid") or "").strip()
        if not fpid:
            unresolved_fids.add(fid)
            continue
        if fpid in excluded_dir_cids:
            continue
        if fpid == scan_cid:
            dir_parts: tuple[str, ...] = ()
        elif fpid in included_dirs:
            dir_parts = included_dirs[fpid][2]
        else:
            unresolved_fids.add(fid)
            continue

        fname = str(f.get("name") or "")
        if not fname:
            continue
        if _matches_any_regex(fname, exclude_regex):
            continue

        ext = extract_file_ext(fname).lower()
        size = max(0, int(f.get("size") or 0))
        sha1 = normalize_sha1(str(f.get("sha1") or ""))
        pickcode = str(f.get("pickcode") or "").strip()
        mtime = int(f.get("mtime") or 0)

        if is_metadata_file(fname, cfg, meta_exts):
            meta_files[fid] = RemoteFile(fid, fpid, fname, size, sha1, pickcode, mtime, (), ext, "metadata")
        elif ext in video_exts:
            if size < min_video_bytes:
                continue
            rf = RemoteFile(
                fid=fid,
                pid=fpid,
                name=fname,
                size=size,
                sha1=sha1,
                pickcode=pickcode,
                mtime=mtime,
                dir_parts=dir_parts,
                ext=ext,
                kind="video",
            )
            videos[fid] = rf
            v_stem, _ = split_stem_ext(fname, preserve_leading=(cfg.safety.naming_mode == "posix"))
            video_stems_by_pid.setdefault(fpid, set()).add(v_stem.casefold())
        elif subs_on and ext in sub_exts:
            candidate_subs.append(
                RemoteFile(
                    fid=fid,
                    pid=fpid,
                    name=fname,
                    size=size,
                    sha1=sha1,
                    pickcode=pickcode,
                    mtime=mtime,
                    dir_parts=dir_parts,
                    ext=ext,
                    kind="subtitle",
                )
            )

    # 3. 按同目录视频匹配规则筛出目标字幕（未命中者存入 aux_subs 供增量期零请求重匹配）
    files: dict[str, RemoteFile] = dict(videos)
    aux_subs: dict[str, RemoteFile] = {}
    if subs_on and candidate_subs:
        match_mode = cfg.subtitles.match
        for sub in candidate_subs:
            v_stems = video_stems_by_pid.get(sub.pid)
            if not v_stems:
                aux_subs[sub.fid] = sub
                continue
            if match_mode == "same_dir":
                files[sub.fid] = sub
            else:
                s_stem, _ = split_stem_ext(sub.name, preserve_leading=(cfg.safety.naming_mode == "posix"))
                if _sub_matches_video_stems(s_stem.casefold(), v_stems):
                    files[sub.fid] = sub
                else:
                    aux_subs[sub.fid] = sub

    # 4. 完整性评估
    incomplete_reasons: list[str] = []
    if reported_count > 0 and listed_count != reported_count:
        incomplete_reasons.append(f"列举文件数与接口返回不一致 ({listed_count} != {reported_count})")
    unresolved_limit = max(50, int(listed_count * 0.01))
    if len(unresolved_fids) > unresolved_limit:
        incomplete_reasons.append(f"无法溯源到根目录的孤儿文件过多 ({len(unresolved_fids)} > {unresolved_limit})")

    return RemoteTree(
        mapping=mapping_cfg,
        scan_cid=scan_cid,
        scan_path=snap.scan_path,
        dirs=included_dirs,
        all_descendant_cids=all_descendant_cids,
        files=files,
        unresolved_fids=unresolved_fids,
        reported_count=reported_count,
        listed_count=listed_count,
        complete=not bool(incomplete_reasons),
        incomplete_reasons=incomplete_reasons,
        uid=_peek_cookie_uid(cfg.account.cookie_path),
        snapshot_at=snapshot_at,
        life_cursor=max(0, int(life_cursor or 0)),
        subs_complete=subs_on and (eff_type_filter != 4),
        excluded_cids=excluded_dir_cids,
        aux_subs=aux_subs,
        pending_cids=set(),
        meta_files=meta_files,
        meta_exts=meta_exts,
    )


def load_subtree_payload(
    api: P115ApiClient,
    root_cid: str,
    *,
    type_filter: int = 0,
    logger: Optional[LogFn] = None,
) -> dict[str, Any]:
    """拉取单个子目录（如 receive_files/copy_folder/外部移入目录）的平铺快照，返回可压缩序列化的原始载荷。"""
    pulled_at = int(time.time())
    loader = P115TreeLoader(api, logger=logger)
    snap = loader.load_snapshot(
        scan_cid=str(root_cid),
        out_cid=str(root_cid),
        load_out_index=False,
        type_filter=int(type_filter or 0),
    )
    return {
        "kind": "subtree",
        "root_cid": str(root_cid),
        "pulled_at": pulled_at,
        "dirs": [
            {"cid": str(d.get("cid") or ""), "pid": str(d.get("pid") or ""), "name": str(d.get("name") or "")}
            for d in snap.dirs
            if d.get("cid") and d.get("name")
        ],
        "files": [
            {
                "fid": str(f.get("fid") or ""),
                "pid": str(f.get("pid") or ""),
                "name": str(f.get("name") or ""),
                "size": int(f.get("size") or 0),
                "sha1": str(f.get("sha1") or ""),
                "pickcode": str(f.get("pickcode") or ""),
                "mtime": int(f.get("mtime") or 0),
            }
            for f in snap.files
            if f.get("fid")
        ],
    }


def relist_dir_payload(api: P115ApiClient, dir_cid: str) -> dict[str, Any]:
    """单层重列一个目录的直接子项（用于 sha1 暂空延迟回补、未知类型事件与字幕补全）。"""
    pulled_at = int(time.time())
    children = api.list_dir_children(str(dir_cid), dirs_only=False)
    dirs_out: list[dict[str, Any]] = []
    files_out: list[dict[str, Any]] = []
    for it in children:
        if it.get("is_dir"):
            dirs_out.append({"cid": str(it.get("id") or ""), "pid": str(dir_cid), "name": str(it.get("name") or "")})
        else:
            files_out.append(
                {
                    "fid": str(it.get("id") or ""),
                    "pid": str(dir_cid),
                    "name": str(it.get("name") or ""),
                    "size": int(it.get("size") or 0),
                    "sha1": str(it.get("sha1") or ""),
                    "pickcode": str(it.get("pickcode") or ""),
                    "mtime": int(it.get("mtime") or 0),
                }
            )
    return {
        "kind": "relist",
        "root_cid": str(dir_cid),
        "pulled_at": pulled_at,
        "dirs": dirs_out,
        "files": files_out,
    }


# ---------------------------------------------------------------- 本地目录树持久化缓存（参考 gd_strm_sync）

def tree_cache_path(cfg: HubConfig, mapping_name: str) -> Path:
    safe = _SAFE_CACHE_NAME_RE.sub("_", str(mapping_name or "default").strip()) or "default"
    return cfg.db_path.parent / "tree_cache" / f"{safe}.json.gz"


def tree_cache_mtime(cfg: HubConfig, mapping_name: str) -> Optional[float]:
    p = tree_cache_path(cfg, mapping_name)
    try:
        return p.stat().st_mtime
    except OSError:
        return None


def _uid_matches_cache(cached_uid: str, expected_uid: str) -> bool:
    c_uid = str(cached_uid or "").strip()
    e_uid = str(expected_uid or "").strip()
    if not e_uid or e_uid == "default":
        return not c_uid or c_uid == "default"
    return c_uid == e_uid


def prune_cached_meta(cfg: HubConfig, mapping_cfg: MappingCfg, *, logger: Optional[LogFn] = None) -> None:
    """保留旧缓存（--no-subs）时，仍把已不再同步的元数据从清单里去掉，避免重新开启后读回过期条目。"""
    p = tree_cache_path(cfg, mapping_cfg.name)
    exts = cfg.metadata_exts(mapping_cfg)
    try:
        with gzip.open(p, "rt", encoding="utf-8") as gz:
            raw = json.load(gz)
        raw["meta_exts"] = [x for x in raw.get("meta_exts") or [] if x in exts]
        raw["meta_files"] = [f for f in raw.get("meta_files") or [] if f[7] in exts]
        tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
        with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=3) as gz:
            json.dump(raw, gz, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, p)
    except Exception as exc:
        if logger:
            logger(f"[hub115-cache] 清理元数据清单失败 ({mapping_cfg.name}): {exc}")


def peek_tree_cache_meta(
    cfg: HubConfig,
    mapping_name: str,
    *,
    expected_uid: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """快速读取 tree_cache 头部元信息（v/uid/snapshot_at/fetched_at/life_cursor/scan_cid），用于首次开启 life 零成本判断锚定模式。"""
    p = tree_cache_path(cfg, mapping_name)
    if not p.is_file():
        return None
    try:
        with gzip.open(p, "rt", encoding="utf-8") as gz:
            head = gz.read(2048)
        m_v = re.search(r'"v"\s*:\s*(\d+)', head)
        m_uid = re.search(r'"uid"\s*:\s*"([^"]*)"', head)
        m_fa = re.search(r'"fetched_at"\s*:\s*(\d+)', head)
        m_sa = re.search(r'"snapshot_at"\s*:\s*(\d+)', head)
        m_lc = re.search(r'"life_cursor"\s*:\s*(\d+)', head)
        m_cid = re.search(r'"scan_cid"\s*:\s*"([^"]+)"', head)
        if not m_v:
            return None
        cached_uid = m_uid.group(1) if m_uid else ""
        eff_uid = _peek_cookie_uid(cfg.account.cookie_path) if expected_uid is None else str(expected_uid or "").strip()
        if not _uid_matches_cache(cached_uid, eff_uid):
            return None
        v = int(m_v.group(1))
        fa = int(m_fa.group(1)) if m_fa else int(p.stat().st_mtime)
        sa = int(m_sa.group(1)) if m_sa else max(0, fa - 3600)
        lc = int(m_lc.group(1)) if m_lc else 0
        m_nm = re.search(r'"naming_mode"\s*:\s*"([^"]*)"', head)
        cached_nm = (m_nm.group(1).strip().lower() if m_nm else "") or "portable"
        if cached_nm != cfg.safety.naming_mode:
            return None
        return {
            "v": v,
            "uid": cached_uid,
            "fetched_at": fa,
            "snapshot_at": sa,
            "life_cursor": lc,
            "scan_cid": m_cid.group(1) if m_cid else "",
            "naming_mode": cached_nm,
        }
    except Exception:
        return None


def tree_cache_uid_mismatched(
    cfg: HubConfig,
    mapping_name: str,
    *,
    expected_uid: Optional[str] = None,
) -> bool:
    """判断本地 tree_cache 是否存在且属于不同账号 UID（换号时禁止回退旧 SQLite 重建）。"""
    p = tree_cache_path(cfg, mapping_name)
    if not p.is_file():
        return False
    try:
        with gzip.open(p, "rt", encoding="utf-8") as gz:
            head = gz.read(2048)
        if not re.search(r'"v"\s*:\s*(\d+)', head):
            return False
        m_uid = re.search(r'"uid"\s*:\s*"([^"]*)"', head)
        cached_uid = m_uid.group(1) if m_uid else ""
        eff_uid = _peek_cookie_uid(cfg.account.cookie_path) if expected_uid is None else str(expected_uid or "").strip()
        return not _uid_matches_cache(cached_uid, eff_uid)
    except Exception:
        return False


def save_tree_cache(cfg: HubConfig, tree: RemoteTree, *, logger: Optional[LogFn] = None) -> bool:
    """将远端目录树原子持久化为 v2 格式（含 uid / snapshot_at / life_cursor / aux_subs / excluded_cids / pending_cids）。"""
    if not tree.complete:
        return False
    p = tree_cache_path(cfg, tree.mapping.name)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        now_ts = int(time.time())
        snap_ts = max(0, int(tree.snapshot_at or 0))
        cur_uid = str(tree.uid or "").strip() or _peek_cookie_uid(cfg.account.cookie_path)
        tree.uid = cur_uid
        payload = {
            "v": 2,
            "uid": cur_uid,
            "mapping": tree.mapping.name,
            "scan_cid": tree.scan_cid,
            "naming_mode": cfg.safety.naming_mode,
            "scan_path": tree.scan_path,
            "fetched_at": now_ts,
            "snapshot_at": snap_ts,
            "life_cursor": int(tree.life_cursor or 0),
            "subs_complete": bool(tree.subs_complete),
            "reported_count": tree.reported_count,
            "listed_count": tree.listed_count,
            "dirs": [[cid, pid, name, list(parts)] for cid, (pid, name, parts) in tree.dirs.items()],
            "excluded_cids": list(tree.excluded_cids),
            "all_descendant_cids": list(tree.all_descendant_cids | set(tree.dirs.keys()) | tree.excluded_cids),
            "files": [
                [rf.fid, rf.pid, rf.name, rf.size, rf.sha1, rf.pickcode, rf.mtime, list(rf.dir_parts), rf.ext, rf.kind]
                for rf in tree.files.values()
            ],
            "aux_subs": [
                [rf.fid, rf.pid, rf.name, rf.size, rf.sha1, rf.pickcode, rf.mtime, list(rf.dir_parts), rf.ext, rf.kind]
                for rf in tree.aux_subs.values()
            ],
            "pending_cids": list(tree.pending_cids),
            "unresolved_fids": list(tree.unresolved_fids),
        }
        if tree.meta_exts or tree.meta_files:
            payload["meta_exts"] = sorted(tree.meta_exts)
            payload["meta_files"] = [
                [rf.fid, rf.pid, rf.name, rf.size, rf.sha1, rf.pickcode, rf.mtime, rf.ext]
                for rf in tree.meta_files.values()
            ]
        tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
        with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=3) as gz:
            json.dump(payload, gz, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, p)
        return True
    except OSError as exc:
        if logger:
            logger(f"[hub115-cache] 写入目录树缓存失败 ({tree.mapping.name}): {exc}")
        return False


def load_tree_cache(
    cfg: HubConfig,
    mapping_cfg: MappingCfg,
    *,
    expected_cid: str = "",
    expected_uid: Optional[str] = None,
    include_subtitles: Optional[bool] = None,
    logger: Optional[LogFn] = None,
) -> Optional[tuple[RemoteTree, int]]:
    """读取 data/tree_cache/<mapping>.json.gz（兼容 v1 与 v2，校验账号 uid）；命中返回 (RemoteTree, fetched_at_ts)。"""
    p = tree_cache_path(cfg, mapping_cfg.name)
    if not p.is_file():
        return None
    try:
        with gzip.open(p, "rt", encoding="utf-8") as gz:
            raw = json.load(gz)
        if not isinstance(raw, dict) or raw.get("v") not in (1, 2):
            return None
        ver = int(raw.get("v"))
        cached_uid = str(raw.get("uid") or "").strip()
        eff_uid = _peek_cookie_uid(cfg.account.cookie_path) if expected_uid is None else str(expected_uid or "").strip()
        if not _uid_matches_cache(cached_uid, eff_uid):
            if logger:
                logger(f"[hub115-cache] 缓存 UID 不匹配 ({cached_uid or '<empty>'} != {eff_uid})，忽略旧缓存 ({mapping_cfg.name})")
            return None
        scan_cid = str(raw.get("scan_cid") or "").strip()
        if not scan_cid:
            return None
        if expected_cid and str(expected_cid).strip() != scan_cid:
            return None
        cached_nm = str(raw.get("naming_mode") or "").strip().lower() or "portable"
        if cached_nm != cfg.safety.naming_mode:
            if logger:
                logger(f"[hub115-cache] 缓存 naming_mode 不匹配 ({cached_nm} != {cfg.safety.naming_mode})，忽略旧缓存 ({mapping_cfg.name})")
            return None
        subs_on = cfg.subtitles.enabled if include_subtitles is None else bool(include_subtitles)
        dirs: dict[str, tuple[str, str, tuple[str, ...]]] = {}
        for item in raw.get("dirs") or []:
            if isinstance(item, list) and len(item) == 4:
                dirs[str(item[0])] = (str(item[1]), str(item[2]), tuple(str(x) for x in item[3]))
        all_desc = {str(x) for x in (raw.get("all_descendant_cids") or [])}
        excluded = {str(x) for x in (raw.get("excluded_cids") or [])}
        if ver == 1 and all_desc and not excluded:
            excluded = all_desc - set(dirs.keys())

        def _parse_file_list(arr: Any, *, filter_subs: bool) -> dict[str, RemoteFile]:
            out_f: dict[str, RemoteFile] = {}
            for f in arr or []:
                if not isinstance(f, list) or len(f) != 10:
                    continue
                kind: Literal["video", "subtitle"] = "subtitle" if f[9] == "subtitle" else "video"
                if filter_subs and kind == "subtitle" and not subs_on:
                    continue
                fid = str(f[0])
                out_f[fid] = RemoteFile(
                    fid=fid,
                    pid=str(f[1]),
                    name=str(f[2]),
                    size=int(f[3]),
                    sha1=str(f[4]),
                    pickcode=str(f[5]),
                    mtime=int(f[6]),
                    dir_parts=tuple(str(x) for x in f[7]),
                    ext=str(f[8]),
                    kind=kind,
                )
            return out_f

        files = _parse_file_list(raw.get("files"), filter_subs=True)
        aux_subs = _parse_file_list(raw.get("aux_subs"), filter_subs=False) if ver >= 2 else {}
        pending = {str(x) for x in (raw.get("pending_cids") or [])} if ver >= 2 else set()
        unresolved = {str(x) for x in (raw.get("unresolved_fids") or [])}
        fetched_at = int(raw.get("fetched_at") or 0)
        snapshot_at = int(raw.get("snapshot_at") or 0) if ver >= 2 else max(0, fetched_at - 3600)
        life_cursor = int(raw.get("life_cursor") or 0) if ver >= 2 else 0
        subs_complete = bool(raw.get("subs_complete", False)) if ver >= 2 else False
        if subs_on and int(mapping_cfg.files_type_filter or 0) != 4 and not subs_complete:
            if logger:
                logger(f"[hub115-cache] 缓存未含完整字幕 ({mapping_cfg.name})，忽略该缓存以防误删外挂字幕")
            return None
        meta_exts = cfg.metadata_exts(mapping_cfg)
        cached_meta_exts = frozenset(str(x) for x in (raw.get("meta_exts") or []))
        meta_files = {
            str(f[0]): RemoteFile(
                str(f[0]), str(f[1]), str(f[2]), int(f[3]), str(f[4]), str(f[5]), int(f[6]), (), str(f[7]), "metadata"
            )
            for f in (raw.get("meta_files") or [])
            if str(f[7]) in meta_exts
        }
        tree = RemoteTree(
            mapping=mapping_cfg,
            scan_cid=scan_cid,
            scan_path=str(raw.get("scan_path") or ""),
            dirs=dirs,
            all_descendant_cids=all_desc or (set(dirs.keys()) | excluded),
            files=files,
            unresolved_fids=unresolved,
            reported_count=int(raw.get("reported_count") or len(files)),
            listed_count=int(raw.get("listed_count") or len(files)),
            complete=True,
            incomplete_reasons=[],
            uid=cached_uid,
            snapshot_at=snapshot_at,
            life_cursor=life_cursor,
            subs_complete=subs_complete and subs_on,
            excluded_cids=excluded,
            aux_subs=aux_subs,
            pending_cids=pending,
            meta_files=meta_files,
            meta_exts=cached_meta_exts & meta_exts,
            meta_stale=bool(cached_meta_exts - meta_exts) or len(meta_files) < len(raw.get("meta_files") or []),
        )
        return tree, fetched_at
    except Exception as exc:
        if logger:
            logger(f"[hub115-cache] 读取缓存失败 ({mapping_cfg.name})，将回退重新拉取: {exc}")
        return None


def tree_cache_naming_mismatched(cfg: HubConfig, mapping_name: str) -> bool:
    """判断本地 tree_cache 是否存在且 naming_mode 与当前配置不匹配（缺失字段按 portable 计）。"""
    p = tree_cache_path(cfg, mapping_name)
    if not p.is_file():
        return False
    try:
        with gzip.open(p, "rt", encoding="utf-8") as gz:
            head = gz.read(2048)
        if not re.search(r'"v"\s*:\s*(\d+)', head):
            return False
        m_nm = re.search(r'"naming_mode"\s*:\s*"([^"]*)"', head)
        return ((m_nm.group(1).strip().lower() if m_nm else "") or "portable") != cfg.safety.naming_mode
    except Exception:
        return False


def build_tree_from_db(
    mapping_cfg: MappingCfg,
    db_m: Optional[MappingRow],
    db_dirs: Mapping[str, DirRow],
    db_files: Mapping[str, FileRow],
    cfg: HubConfig,
    *,
    include_subtitles: Optional[bool] = None,
) -> Optional[RemoteTree]:
    """
    当本地尚无 tree_cache 文件、但 SQLite 已有完整目录/文件索引时，直接从 SQLite 零请求重建 RemoteTree。
    适合历史已建库目录直接秒级升级/重写 STRM，彻底免去重新拉取云端目录树。
    """
    if cfg.safety.naming_mode != "portable" or tree_cache_naming_mismatched(cfg, mapping_cfg.name):
        return None
    if db_m is None or not db_m.cloud_cid or not db_files:
        return None
    scan_cid = str(db_m.cloud_cid).strip()
    subs_on = cfg.subtitles.enabled if include_subtitles is None else bool(include_subtitles)

    raw_dir_map: dict[str, tuple[str, str]] = {
        cid: (d.parent_cid, d.name) for cid, d in db_dirs.items() if cid and d.name
    }
    resolved_parts: dict[str, Optional[tuple[str, ...]]] = {scan_cid: ()}

    def _trace(cid: str) -> Optional[tuple[str, ...]]:
        if cid in resolved_parts:
            return resolved_parts[cid]
        chain: list[tuple[str, str]] = []
        visiting: set[str] = set()
        cur = cid
        while cur != scan_cid:
            if cur in resolved_parts:
                base = resolved_parts[cur]
                if base is None:
                    for cn, _ in chain:
                        resolved_parts[cn] = None
                    return None
                acc = base
                for cn, nm in reversed(chain):
                    acc = (*acc, nm)
                    resolved_parts[cn] = acc
                return resolved_parts[cid]
            if cur == "0" or cur in visiting or len(chain) >= 128 or cur not in raw_dir_map:
                for cn, _ in chain:
                    resolved_parts[cn] = None
                return None
            visiting.add(cur)
            pid_c, nm_c = raw_dir_map[cur]
            chain.append((cur, nm_c))
            cur = pid_c
        acc = ()
        for cn, nm in reversed(chain):
            acc = (*acc, nm)
            resolved_parts[cn] = acc
        return resolved_parts[cid]

    dirs: dict[str, tuple[str, str, tuple[str, ...]]] = {}
    for cid, d in db_dirs.items():
        if cid == scan_cid:
            continue
        parts = _trace(cid)
        if parts is None:
            parts = tuple(p for p in str(d.rel_path or "").strip("/").split("/") if p)
        dirs[cid] = (d.parent_cid, d.name, parts)

    files: dict[str, RemoteFile] = {}
    for fid, r in db_files.items():
        kind: Literal["video", "subtitle"] = "subtitle" if r.file_type == "subtitle" else "video"
        if kind == "subtitle" and not subs_on:
            continue
        if r.parent_cid == scan_cid:
            dparts: tuple[str, ...] = ()
        elif r.parent_cid in dirs:
            dparts = dirs[r.parent_cid][2]
        else:
            rp = str(r.rel_path or "").strip("/")
            dparts = tuple(p for p in rp.rsplit("/", 1)[0].split("/") if p) if "/" in rp else ()
        files[fid] = RemoteFile(
            fid=fid,
            pid=r.parent_cid,
            name=r.name,
            size=r.size,
            sha1=r.sha1,
            pickcode=r.pickcode,
            mtime=r.mtime,
            dir_parts=dparts,
            ext=r.ext,
            kind=kind,
        )

    return RemoteTree(
        mapping=mapping_cfg,
        scan_cid=scan_cid,
        scan_path=db_m.cloud_path,
        dirs=dirs,
        all_descendant_cids=set(dirs.keys()),
        files=files,
        unresolved_fids=set(),
        reported_count=len(files),
        listed_count=len(files),
        complete=True,
        incomplete_reasons=[],
        snapshot_at=0,
        life_cursor=int(getattr(db_m, "tree_life_id", 0) or 0),
        subs_complete=False,
    )


def validate_remote_overlaps(trees: Sequence[RemoteTree]) -> None:
    """校验多个 mapping 在 115 云端是否存在根重叠或父子嵌套，发现即抛出 ConfigError（exit 2）。"""
    for i in range(len(trees)):
        a = trees[i]
        for j in range(i + 1, len(trees)):
            b = trees[j]
            if (
                a.scan_cid == b.scan_cid
                or a.scan_cid in b.all_descendant_cids
                or b.scan_cid in a.all_descendant_cids
            ):
                raise ConfigError(
                    f"mappings 云端目录存在重叠或嵌套: "
                    f"{a.mapping.name}(cid={a.scan_cid}) <-> {b.mapping.name}(cid={b.scan_cid})"
                )


__all__ = [
    "AccountLockBusyError",
    "MappingAbortError",
    "RemoteFile",
    "RemoteTree",
    "SyncSession",
    "resolve_mapping_cid",
    "dir_parts_excluded",
    "classify_file",
    "is_metadata_file",
    "rematch_subtitles_in_dir",
    "load_remote_tree",
    "load_subtree_payload",
    "relist_dir_payload",
    "tree_cache_path",
    "tree_cache_mtime",
    "peek_tree_cache_meta",
    "tree_cache_uid_mismatched",
    "save_tree_cache",
    "load_tree_cache",
    "build_tree_from_db",
    "validate_remote_overlaps",
]
