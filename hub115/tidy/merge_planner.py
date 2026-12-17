# -*- coding: utf-8 -*-
"""
115 已整理目录合并入库：跨库目标索引、洗版规划与预览计划生成（merge_planner.py）。

核心特性：
  - Emby 模式：直接查询本地 hub115.db 的 `master_dirs` + `master_files`（~38.8 万文件毫秒级 0-API 检索），
    对尚未建立基线的映射自动兜底按需查云端；
  - 非 Emby 自定义文件夹模式：仅拉取目标目录骨架 `list_dirs_flat`，再仅对 `{tmdb-ID}` 撞库的极少数目标作品目录
    按需拉取文件列表，API 消耗极低；
  - 100% 复用 `hub115/tidy/engine/wash.py` 的电影（Encode + Remux）、演唱会与剧集（按季+画质+集号覆盖）铁律；
  - 完整落实 D1=A（电影双版共存统一写入目标库）、D2=B（默认纳入 series_best 跨库洗删）、
    D3=A（源侧败者默认删至回收站）、D6=B（清空源根下全部已掏空子目录仅保留源根）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from api115.tree import P115TreeLoader, P115TreeSnapshot

from ..core.config import HubConfig, MappingCfg
from ..core.db import connect, load_mapping_row
from .engine.parser import (
    SUB_EXTS,
    VIDEO_EXTS,
    detect_quality,
    has_strong_tv_episode_signal,
    human_size,
    is_extra,
    match_sidecar,
    parse_episodes,
)
from .engine.wash import decide_movie_wash, decide_series_season_wash
from .merge_router import (
    EXTRA_DIR_NAMES,
    SERIES_CAT_SET,
    SourceDiscoveryResult,
    SourceFileEntry,
    SourceWorkUnit,
    collect_involved_emby_mappings,
    discover_organized_works,
    extract_tmdb_id,
    normalize_qdir_name,
    parse_season_dir_name,
)

ProgressFn = Callable[[str, int, int, str], None]
CancelFn = Callable[[], bool]


class MergeCancelledError(RuntimeError):
    """用户主动取消合并预览或执行任务。"""


@dataclass
class TargetFileEntry:
    fid: str
    parent_cid: str
    name: str
    size: int
    sha1: str
    pickcode: str
    rel_to_work: str
    kind: str  # video | subtitle | extra | other
    mapping_name: str
    work_cid: str
    work_folder: str
    season_num: Optional[int] = None
    season_dir_name: str = ""
    qdir: str = ""
    eps: tuple[int, ...] = ()


@dataclass
class TargetWorkRecord:
    mapping_name: str  # Emby 模式为 mapping.name；自定义文件夹模式为空串
    mapping_root_cid: str
    mapping_cloud_path: str
    work_cid: str
    parent_cid: str
    folder_name: str
    rel_path: str  # 相对映射根或自定义目标根的路径
    tmdb_id: int
    tmdb_ns: str = "movie"  # TMDB 命名空间隔离：movie (含电影与演唱会) | tv (剧集)
    # 相对 work_cid 的子目录映射: "" -> (work_cid, parent_cid, folder_name), "S01/2160p" -> (cid, pid, name)
    subdirs: dict[str, tuple[str, str, str]] = field(default_factory=dict)
    files: list[TargetFileEntry] = field(default_factory=list)


@dataclass
class TargetIndex:
    mode: str  # emby | folder
    # mapping_name -> {cloud_cid, cloud_path, dir_rel_to_cid}
    roots: dict[str, dict[str, Any]] = field(default_factory=dict)
    # (mapping_name, tmdb_ns, tmdb_id) -> [TargetWorkRecord, ...]（严格隔离 movie 与 tv 独立编号空间）
    by_mapping_tmdb: dict[tuple[str, str, int], list[TargetWorkRecord]] = field(default_factory=dict)
    # 仅 folder 模式：目标根下的顶层/分类目录相对路径 -> cid
    folder_dirs_by_rel: dict[str, str] = field(default_factory=dict)
    folder_has_typed_layout: bool = False
    folder_direct_tmdb_count: int = 0
    # 目标映射的年份分桶目录（仅当该映射顶层已有 >=2 个年份桶时启用，如 movies_new 的 2024 / 2022-2023 / 1959_before）
    # mapping_name -> [(y_min, y_max, dir_name, dir_cid), ...]
    year_buckets: dict[str, list[tuple[int, int, str, str]]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


_YR_SINGLE_RE = re.compile(r"^(?:movies?[_-])?(19\d{2}|20\d{2})$", re.I)
_YR_RANGE_RE = re.compile(r"^(?:movies?[_-])?(19\d{2}|20\d{2})[_-](19\d{2}|20\d{2})$", re.I)
_YR_BEFORE_RE = re.compile(r"^(?:movies?[_-])?(19\d{2}|20\d{2})[_-]before$", re.I)
_YR_AFTER_RE = re.compile(r"^(?:movies?[_-])?(19\d{2}|20\d{2})[_-](?:after|plus|\+)$", re.I)
_WORK_YEAR_RE = re.compile(r"\((19\d{2}|20\d{2})\)")


def _parse_year_bucket(dir_name: str) -> Optional[tuple[int, int]]:
    s = str(dir_name or "").strip()
    if not s or extract_tmdb_id(s) is not None:
        return None
    m = _YR_SINGLE_RE.match(s)
    if m:
        y = int(m.group(1))
        return (y, y)
    m = _YR_RANGE_RE.match(s)
    if m:
        y1, y2 = int(m.group(1)), int(m.group(2))
        if y1 <= y2:
            return (y1, y2)
    m = _YR_BEFORE_RE.match(s)
    if m:
        return (0, int(m.group(1)))
    m = _YR_AFTER_RE.match(s)
    if m:
        return (int(m.group(1)), 9999)
    return None


def _match_year_bucket(
    buckets: list[tuple[int, int, str, str]],
    folder_name: str,
) -> tuple[str, str]:
    """根据作品目录名中的 (YYYY) 匹配目标库既有的年份分桶，返回 (bucket_name, bucket_cid)。"""
    if len(buckets) < 2:
        return "", ""
    ym = _WORK_YEAR_RE.search(str(folder_name or ""))
    if not ym:
        return "", ""
    yr = int(ym.group(1))
    # 优先选区间最窄的匹配桶（如精确单年 2024 优于范围）
    hits = [b for b in buckets if b[0] <= yr <= b[1]]
    if hits:
        hits.sort(key=lambda b: (b[1] - b[0], b[2]))
        return hits[0][2], hits[0][3]
    # 若该库采用单年目录且片子年份比最新桶还新（如明年 2027 新片），自动沿用单年目录名
    single_years = [b for b in buckets if b[0] == b[1] and b[0] >= 2000]
    if single_years and yr > max(b[1] for b in single_years):
        return str(yr), ""
    return "", ""


def _classify_target_file(
    *,
    fid: str,
    parent_cid: str,
    name: str,
    size: int,
    sha1: str,
    pickcode: str,
    rel_parts: tuple[str, ...],
    mapping_name: str,
    work_cid: str,
    work_folder: str,
    is_tv_hint: bool,
) -> TargetFileEntry:
    ext = os.path.splitext(name)[1].lower()
    in_extra = any(p.strip().lower() in EXTRA_DIR_NAMES for p in rel_parts)
    if in_extra or (ext in VIDEO_EXTS and is_extra(name)):
        fkind = "extra"
    elif ext in VIDEO_EXTS:
        fkind = "video"
    elif ext in SUB_EXTS:
        fkind = "subtitle"
    else:
        fkind = "other"

    s_num: Optional[int] = None
    s_dir_nm = ""
    qdir = ""
    eps_t: tuple[int, ...] = ()
    for part in rel_parts:
        sn = parse_season_dir_name(part)
        if sn is not None:
            s_num = sn
            s_dir_nm = part
        qn = normalize_qdir_name(part)
        if qn:
            qdir = qn

    if (is_tv_hint or s_num is not None) and fkind == "video":
        ep_s, ep_list = parse_episodes(name)
        if s_num is None:
            s_num = int(ep_s) if ep_s is not None else 1
        if not s_dir_nm:
            s_dir_nm = f"S{s_num:02d}"
        if not qdir:
            _, qdir = detect_quality(name)
        eps_t = tuple(sorted(set(int(e) for e in (ep_list or ()))))
    elif s_num is not None and not s_dir_nm:
        s_dir_nm = f"S{s_num:02d}"

    rel_to_work = "/".join((*rel_parts, name))
    return TargetFileEntry(
        fid=str(fid),
        parent_cid=str(parent_cid),
        name=name,
        size=int(size or 0),
        sha1=str(sha1 or "").strip().upper(),
        pickcode=str(pickcode or "").strip(),
        rel_to_work=rel_to_work,
        kind=fkind,
        mapping_name=mapping_name,
        work_cid=work_cid,
        work_folder=work_folder,
        season_num=s_num,
        season_dir_name=s_dir_nm,
        qdir=qdir,
        eps=eps_t,
    )


def _infer_target_tmdb_ns(
    rel_path: str,
    subdirs: Mapping[str, Any],
    files: Optional[list[TargetFileEntry]] = None,
    *,
    is_tv_mapping: Optional[bool] = None,
    movie_nm: str = "电影",
    concert_nm: str = "演唱会",
    series_nm: str = "剧集",
) -> str:
    """判定目标作品目录所属 TMDB 编号空间（'tv' 或 'movie'），杜绝电影与剧集 TMDB ID 重叠串洗。"""
    # 1) 作品内部存在季子目录（S01 / Season 1 / Specials 等，排除 extras）-> 必为 tv
    for rel_sub in subdirs:
        if not rel_sub:
            continue
        segs = [s for s in rel_sub.split("/") if s]
        if any(s.strip().lower() in EXTRA_DIR_NAMES for s in segs):
            continue
        if any(parse_season_dir_name(s) is not None for s in segs):
            return "tv"

    # 2) 祖先路径显式指示分类（剧集 / ANI..OTS vs 电影 / 演唱会）
    anc_parts = [p.strip() for p in str(rel_path or "").replace("\\", "/").strip("/").split("/")[:-1] if p.strip()]
    for seg in reversed(anc_parts):
        low = seg.lower()
        if seg == series_nm or low in ("series", "tv", "tvshows", "shows") or seg.upper() in SERIES_CAT_SET:
            return "tv"
        if seg == movie_nm or seg == concert_nm or low in ("movies", "movie", "concerts", "concert"):
            return "movie"

    # 3) Emby 映射已知分组
    if is_tv_mapping is not None:
        return "tv" if is_tv_mapping else "movie"

    # 4) 自定义文件夹扁平根兜底：按视频文件名剧集季集特征判定
    if files:
        if any(f.kind == "video" and has_strong_tv_episode_signal(f.name) for f in files):
            return "tv"
    return "movie"


def _fetch_cloud_target_for_root(
    api: Any,
    root_cid: str,
    root_path: str,
    mapping_name: str,
    needed_tids: set[int],
    *,
    is_tv_hint: bool = False,
    cancel_fn: Optional[CancelFn] = None,
) -> tuple[list[TargetWorkRecord], dict[str, str], int]:
    """对无本地基线的 Emby 映射或自定义文件夹，用 list_dirs_flat + 仅撞库目录 list_files_flat 按需拉取。"""
    raw_dirs = api.list_dirs_flat(root_cid)
    children: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_cid: dict[str, dict[str, Any]] = {}
    for d in raw_dirs:
        dcid = str(d.get("id") or d.get("cid") or "").strip()
        dpid = str(d.get("parent_id") or d.get("pid") or "").strip()
        dname = str(d.get("name") or "").strip()
        if not dcid or dcid == root_cid:
            continue
        item = {"cid": dcid, "pid": dpid, "name": dname}
        by_cid[dcid] = item
        children[dpid].append(item)

    # 重建每个目录相对 root_cid 的路径
    rel_of: dict[str, tuple[str, ...]] = {root_cid: ()}
    stack = [root_cid]
    while stack:
        cur = stack.pop()
        base_parts = rel_of[cur]
        for ch in children.get(cur, ()):
            cc = ch["cid"]
            if cc in rel_of:
                continue
            rel_of[cc] = (*base_parts, ch["name"])
            stack.append(cc)

    dir_rel_to_cid: dict[str, str] = {"": root_cid}
    direct_tmdb_cnt = 0
    matched_works: list[TargetWorkRecord] = []

    for cid, parts in rel_of.items():
        if cid == root_cid:
            continue
        rel_str = "/".join(parts)
        dir_rel_to_cid[rel_str] = cid
        if len(parts) == 1 and extract_tmdb_id(parts[0]) is not None:
            direct_tmdb_cnt += 1
        tid = extract_tmdb_id(parts[-1])
        if tid is None or tid not in needed_tids:
            continue
        # 避免把作品目录内部又含 {tmdb-ID} 的异常子目录误当成独立作品
        if any(extract_tmdb_id(p) is not None for p in parts[:-1]):
            continue

        # 收集该作品目录的全部后代子目录
        sub_map: dict[str, tuple[str, str, str]] = {"": (cid, by_cid[cid]["pid"], parts[-1])}
        w_stack = [(cid, ())]
        while w_stack:
            wc, wparts = w_stack.pop()
            for ch in children.get(wc, ()):
                c_parts = (*wparts, ch["name"])
                sub_map["/".join(c_parts)] = (ch["cid"], wc, ch["name"])
                w_stack.append((ch["cid"], c_parts))

        matched_works.append(
            TargetWorkRecord(
                mapping_name=mapping_name,
                mapping_root_cid=root_cid,
                mapping_cloud_path=root_path,
                work_cid=cid,
                parent_cid=by_cid[cid]["pid"],
                folder_name=parts[-1],
                rel_path=rel_str,
                tmdb_id=tid,
                subdirs=sub_map,
            )
        )

    # 仅对撞库的极少数作品目录按需拉取文件列表
    for wr in matched_works:
        if cancel_fn and cancel_fn():
            raise MergeCancelledError("合并预览已取消")
        cid_to_subparts: dict[str, tuple[str, ...]] = {}
        for rel_sub, (scid, _, _) in wr.subdirs.items():
            cid_to_subparts[scid] = tuple(p for p in rel_sub.split("/") if p)
        try:
            raw_files, _, _ = api.list_files_flat(wr.work_cid, type_filter=0)
        except FileNotFoundError:
            continue
        for rf in raw_files:
            fid = str(rf.get("id") or rf.get("fid") or "").strip()
            pid = str(rf.get("parent_id") or rf.get("pid") or "").strip()
            nm = str(rf.get("name") or "").strip()
            if not fid or not nm:
                continue
            rparts = cid_to_subparts.get(pid, ())
            wr.files.append(
                _classify_target_file(
                    fid=fid,
                    parent_cid=pid,
                    name=nm,
                    size=int(rf.get("size") or 0),
                    sha1=str(rf.get("sha1") or ""),
                    pickcode=str(rf.get("pickcode") or ""),
                    rel_parts=rparts,
                    mapping_name=mapping_name,
                    work_cid=wr.work_cid,
                    work_folder=wr.folder_name,
                    is_tv_hint=is_tv_hint,
                )
            )
    return matched_works, dir_rel_to_cid, direct_tmdb_cnt


def _build_target_from_cached_snapshot(
    snap: P115TreeSnapshot,
    mapping_name: str,
    needed_tids: set[int],
    *,
    is_tv_hint: bool = False,
) -> tuple[list[TargetWorkRecord], dict[str, str], int]:
    """从已缓存的 P115TreeSnapshot 0-API 构建自定义目标文件夹的目标索引。"""
    root_cid = str(snap.scan_cid)
    root_path = "/" + str(snap.scan_path or "").strip("/")
    children: dict[str, list[dict[str, str]]] = defaultdict(list)
    by_cid: dict[str, dict[str, str]] = {}
    for d in (snap.dirs or ()):
        dcid = str(d.get("cid") or "").strip()
        dpid = str(d.get("pid") or "").strip()
        dname = str(d.get("name") or "").strip()
        if not dcid or dcid == root_cid:
            continue
        item = {"cid": dcid, "pid": dpid, "name": dname}
        by_cid[dcid] = item
        children[dpid].append(item)

    rel_of: dict[str, tuple[str, ...]] = {root_cid: ()}
    stack = [root_cid]
    while stack:
        cur = stack.pop()
        base_parts = rel_of[cur]
        for ch in children.get(cur, ()):
            cc = ch["cid"]
            if cc in rel_of:
                continue
            rel_of[cc] = (*base_parts, ch["name"])
            stack.append(cc)

    dir_rel_to_cid: dict[str, str] = {"": root_cid}
    direct_tmdb_cnt = 0
    matched_works: list[TargetWorkRecord] = []
    owner_by_cid: dict[str, tuple[TargetWorkRecord, tuple[str, ...]]] = {}

    for cid, parts in rel_of.items():
        if cid == root_cid:
            continue
        rel_str = "/".join(parts)
        dir_rel_to_cid[rel_str] = cid
        if len(parts) == 1 and extract_tmdb_id(parts[0]) is not None:
            direct_tmdb_cnt += 1
        tid = extract_tmdb_id(parts[-1])
        if tid is None or tid not in needed_tids:
            continue
        if any(extract_tmdb_id(p) is not None for p in parts[:-1]):
            continue
        sub_map: dict[str, tuple[str, str, str]] = {"": (cid, by_cid[cid]["pid"], parts[-1])}
        wr = TargetWorkRecord(
            mapping_name=mapping_name,
            mapping_root_cid=root_cid,
            mapping_cloud_path=root_path,
            work_cid=cid,
            parent_cid=by_cid[cid]["pid"],
            folder_name=parts[-1],
            rel_path=rel_str,
            tmdb_id=tid,
            subdirs=sub_map,
        )
        owner_by_cid[cid] = (wr, ())
        w_stack = [(cid, ())]
        while w_stack:
            wc, wparts = w_stack.pop()
            for ch in children.get(wc, ()):
                c_parts = (*wparts, ch["name"])
                sub_map["/".join(c_parts)] = (ch["cid"], wc, ch["name"])
                owner_by_cid[ch["cid"]] = (wr, c_parts)
                w_stack.append((ch["cid"], c_parts))
        matched_works.append(wr)

    if owner_by_cid:
        for rf in (snap.files or ()):
            pid = str(rf.get("pid") or "").strip()
            own = owner_by_cid.get(pid)
            if own is None:
                continue
            wr, rparts = own
            fid = str(rf.get("fid") or "").strip()
            nm = str(rf.get("name") or "").strip()
            if not fid or not nm:
                continue
            wr.files.append(
                _classify_target_file(
                    fid=fid,
                    parent_cid=pid,
                    name=nm,
                    size=int(rf.get("size") or 0),
                    sha1=str(rf.get("sha1") or ""),
                    pickcode=str(rf.get("pickcode") or ""),
                    rel_parts=rparts,
                    mapping_name=mapping_name,
                    work_cid=wr.work_cid,
                    work_folder=wr.folder_name,
                    is_tv_hint=is_tv_hint,
                )
            )
    return matched_works, dir_rel_to_cid, direct_tmdb_cnt


def build_target_index(
    cfg: HubConfig,
    api: Any,
    eff_cfg: Mapping[str, Any],
    needed_tids_by_kind: dict[str, set[int]],
    *,
    progress_fn: Optional[ProgressFn] = None,
    cancel_fn: Optional[CancelFn] = None,
    emit: Optional[Callable[[str], None]] = None,
) -> TargetIndex:
    """构建目标侧跨库索引（Emby 模式 0-API 查 SQLite；自定义文件夹模式优先复用未过期磁盘缓存，否则按需查撞库目录）。"""
    mode = str(eff_cfg.get("mode") or "emby")
    idx = TargetIndex(mode=mode)
    all_needed = set().union(*needed_tids_by_kind.values()) if needed_tids_by_kind else set()

    if mode == "folder":
        tcid = str(eff_cfg.get("custom_folder_cid") or "").strip()
        tpath = str(eff_cfg.get("custom_folder_path") or "").strip()
        cached_target = None
        try:
            from .tree_cache import try_load_cached_tree_snapshot

            cached_target = try_load_cached_tree_snapshot(
                cfg,
                tcid,
                user_id=str(getattr(api, "user_id", "") or ""),
                emit=emit,
            )
        except Exception:
            cached_target = None

        if cached_target is not None:
            t_snap, _, _ = cached_target
            if not tpath:
                tpath = "/" + str(t_snap.scan_path or "").strip("/")
            if progress_fn:
                progress_fn("index", 0, 1, f"正在 0 请求读取目标目录缓存 {tpath}…")
            works, dir_rel_to_cid, direct_cnt = _build_target_from_cached_snapshot(
                t_snap,
                "",
                all_needed,
                is_tv_hint=bool(needed_tids_by_kind.get("tv")),
            )
        else:
            if not tpath:
                anc = api.get_dir_ancestors(tcid)
                tpath = "/" + "/".join(str(n) for c, n in anc if str(c) != "0" and str(n))
            if progress_fn:
                progress_fn("index", 0, 1, f"正在按需扫描自定义目标目录 {tpath}（仅拉取撞库作品文件）…")
            works, dir_rel_to_cid, direct_cnt = _fetch_cloud_target_for_root(
                api,
                tcid,
                tpath,
                "",
                all_needed,
                is_tv_hint=bool(needed_tids_by_kind.get("tv")),
                cancel_fn=cancel_fn,
            )
        idx.roots[""] = {"cloud_cid": tcid, "cloud_path": tpath, "dir_rel_to_cid": dir_rel_to_cid}
        idx.folder_dirs_by_rel = dir_rel_to_cid
        idx.folder_direct_tmdb_count = direct_cnt
        defs = cfg.tidy.defaults
        typed_names = {
            defs.movie_root_name or "电影",
            defs.concert_root_name or "演唱会",
            defs.series_root_name or "剧集",
            *SERIES_CAT_SET,
        }
        idx.folder_has_typed_layout = any(k.split("/", 1)[0] in typed_names for k in dir_rel_to_cid if k)
        m_nm = defs.movie_root_name or "电影"
        c_nm = defs.concert_root_name or "演唱会"
        s_nm = defs.series_root_name or "剧集"
        for wr in works:
            wr.tmdb_ns = _infer_target_tmdb_ns(
                wr.rel_path, wr.subdirs, wr.files, is_tv_mapping=None, movie_nm=m_nm, concert_nm=c_nm, series_nm=s_nm
            )
            idx.by_mapping_tmdb.setdefault(("", wr.tmdb_ns, wr.tmdb_id), []).append(wr)
        return idx

    # ---- Emby 模式：0-API 检索本地 hub115.db (master_dirs + master_files)
    involved = collect_involved_emby_mappings(eff_cfg)
    map_cfg_by_name: dict[str, MappingCfg] = {m.name: m for m in cfg.mappings if m.enabled}
    conn = connect(cfg.db_path, readonly=True) if cfg.db_path.is_file() else None
    try:
        total_m = max(1, len(involved))
        for i_m, mname in enumerate(involved):
            if cancel_fn and cancel_fn():
                raise MergeCancelledError("合并预览已取消")
            mcfg = map_cfg_by_name.get(mname)
            if mcfg is None:
                continue
            if progress_fn:
                progress_fn("index", i_m, total_m, f"正在 0-API 检索本地 Emby 索引：{mcfg.label or mname}…")

            db_m = load_mapping_row(conn, mname) if conn is not None else None
            is_tv_m = mcfg.effective_group == "series"
            root_cid = str(db_m.cloud_cid) if (db_m is not None and db_m.cloud_cid) else ""
            root_path = str(db_m.cloud_path or mcfg.cloud) if db_m is not None else str(mcfg.cloud)

            has_db_index = False
            if conn is not None and db_m is not None and root_cid:
                cnt_row = conn.execute(
                    "SELECT (SELECT COUNT(*) FROM master_dirs WHERE mapping_id = ?) + "
                    "(SELECT COUNT(*) FROM master_files WHERE mapping_id = ?)",
                    (db_m.id, db_m.id),
                ).fetchone()
                has_db_index = bool(cnt_row and int(cnt_row[0] or 0) > 0)

            if has_db_index and conn is not None and db_m is not None:
                idx.roots[mname] = {"cloud_cid": root_cid, "cloud_path": root_path, "mapping_id": db_m.id}
                if not all_needed:
                    continue
                # 读取该映射的 master_dirs（单表扫描 ~5-20ms），同时自动识别顶层年份分桶目录
                dir_rows = conn.execute(
                    "SELECT cid, parent_cid, name, rel_path FROM master_dirs WHERE mapping_id = ?",
                    (db_m.id,),
                ).fetchall()
                children: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
                work_candidates: list[tuple[str, str, str, str, int]] = []
                yr_bks: list[tuple[int, int, str, str]] = []
                for dr in dir_rows:
                    dcid = str(dr["cid"])
                    dpid = str(dr["parent_cid"])
                    dnm = str(dr["name"])
                    drel = str(dr["rel_path"] or "").replace("\\", "/").strip("/")
                    children[dpid].append((dcid, dpid, dnm))
                    if dpid == root_cid:
                        yb = _parse_year_bucket(dnm)
                        if yb is not None:
                            yr_bks.append((yb[0], yb[1], dnm, dcid))
                    tid = extract_tmdb_id(dnm)
                    if tid is not None and tid in all_needed:
                        # 确保上级路径不含其他 {tmdb-ID}
                        parts = [p for p in drel.split("/") if p]
                        if not any(extract_tmdb_id(p) is not None for p in parts[:-1]):
                            work_candidates.append((dcid, dpid, dnm, drel, tid))
                if len(yr_bks) >= 2:
                    idx.year_buckets[mname] = yr_bks

                if not work_candidates:
                    continue

                # 收集命中作品的所有目录 CID，再按 parent_cid 精确点查 master_files（走 idx_files_parent）
                matched_records: list[TargetWorkRecord] = []
                parent_cid_owner: dict[str, tuple[TargetWorkRecord, tuple[str, ...]]] = {}
                for wcid, wpid, wnm, wrel, tid in work_candidates:
                    sub_map: dict[str, tuple[str, str, str]] = {"": (wcid, wpid, wnm)}
                    rec = TargetWorkRecord(
                        mapping_name=mname,
                        mapping_root_cid=root_cid,
                        mapping_cloud_path=root_path,
                        work_cid=wcid,
                        parent_cid=wpid,
                        folder_name=wnm,
                        rel_path=wrel,
                        tmdb_id=tid,
                        subdirs=sub_map,
                    )
                    parent_cid_owner[wcid] = (rec, ())
                    w_stack = [(wcid, ())]
                    while w_stack:
                        cur_c, cur_parts = w_stack.pop()
                        for scid, spid, snm in children.get(cur_c, ()):
                            nparts = (*cur_parts, snm)
                            sub_map["/".join(nparts)] = (scid, spid, snm)
                            parent_cid_owner[scid] = (rec, nparts)
                            w_stack.append((scid, nparts))
                    matched_records.append(rec)

                all_pcids = list(parent_cid_owner.keys())
                for off in range(0, len(all_pcids), 400):
                    chunk = all_pcids[off : off + 400]
                    qmarks = ",".join("?" for _ in chunk)
                    frows = conn.execute(
                        f"SELECT fid, parent_cid, pickcode, sha1, size, name FROM master_files "
                        f"WHERE mapping_id = ? AND parent_cid IN ({qmarks})",
                        [db_m.id, *chunk],
                    ).fetchall()
                    for fr in frows:
                        pc = str(fr["parent_cid"])
                        owner_info = parent_cid_owner.get(pc)
                        if owner_info is None:
                            continue
                        rec, rparts = owner_info
                        rec.files.append(
                            _classify_target_file(
                                fid=str(fr["fid"]),
                                parent_cid=pc,
                                name=str(fr["name"]),
                                size=int(fr["size"] or 0),
                                sha1=str(fr["sha1"] or ""),
                                pickcode=str(fr["pickcode"] or ""),
                                rel_parts=rparts,
                                mapping_name=mname,
                                work_cid=rec.work_cid,
                                work_folder=rec.folder_name,
                                is_tv_hint=is_tv_m,
                            )
                        )
                defs_e = cfg.tidy.defaults
                for rec in matched_records:
                    rec.tmdb_ns = _infer_target_tmdb_ns(
                        rec.rel_path,
                        rec.subdirs,
                        rec.files,
                        is_tv_mapping=is_tv_m,
                        movie_nm=defs_e.movie_root_name or "电影",
                        concert_nm=defs_e.concert_root_name or "演唱会",
                        series_nm=defs_e.series_root_name or "剧集",
                    )
                    idx.by_mapping_tmdb.setdefault((mname, rec.tmdb_ns, rec.tmdb_id), []).append(rec)
            else:
                # 兜底：若某已启用 Emby 映射从未建立本地基线，按需解析其 cloud_cid 并轻扫撞库目录
                if not root_cid:
                    try:
                        c_raw = str(mcfg.cloud or "").strip()
                        root_cid = c_raw if c_raw.isdigit() else str(api.resolve_path(c_raw))
                    except Exception as exc:
                        idx.warnings.append(f"映射 {mname} 无法解析云端路径 {mcfg.cloud}: {exc}")
                        continue
                idx.warnings.append(f"映射 {mname} 尚无本地索引基线，已按需直查云端撞库目录")
                works, dir_rel_to_cid, _ = _fetch_cloud_target_for_root(
                    api,
                    root_cid,
                    root_path,
                    mname,
                    all_needed,
                    is_tv_hint=is_tv_m,
                    cancel_fn=cancel_fn,
                )
                idx.roots[mname] = {"cloud_cid": root_cid, "cloud_path": root_path, "dir_rel_to_cid": dir_rel_to_cid}
                defs_e = cfg.tidy.defaults
                for wr in works:
                    wr.tmdb_ns = _infer_target_tmdb_ns(
                        wr.rel_path,
                        wr.subdirs,
                        wr.files,
                        is_tv_mapping=is_tv_m,
                        movie_nm=defs_e.movie_root_name or "电影",
                        concert_nm=defs_e.concert_root_name or "演唱会",
                        series_nm=defs_e.series_root_name or "剧集",
                    )
                    idx.by_mapping_tmdb.setdefault((mname, wr.tmdb_ns, wr.tmdb_id), []).append(wr)
    finally:
        if conn is not None:
            conn.close()

    return idx


# ============================================================ 跨库洗版与合并计划生成


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        while True:
            b = fp.read(262144)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _dedup_exact_sha1_only(
    cands: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], dict[str, Any], str]]]:
    """当用户显式关闭自动洗版时，仍执行 40 位同 SHA-1 去重以防完全相同文件重复入库。"""
    by_sha: dict[str, list[dict[str, Any]]] = defaultdict(list)
    losers: list[tuple[dict[str, Any], dict[str, Any], str]] = []
    del_ids: set[int] = set()
    for c in cands:
        sha = str(c.get("sha1") or "").strip().upper()
        if len(sha) == 40:
            by_sha[sha].append(c)
    for grp in by_sha.values():
        if len(grp) <= 1:
            continue
        grp.sort(key=lambda x: (1 if x.get("origin") == "old" else 0, -len(x["name"])), reverse=True)
        best = grp[0]
        tag = "目标库已有" if best.get("origin") == "old" else "同批已有"
        for dup in grp[1:]:
            del_ids.add(id(dup))
            losers.append((dup, best, f"SHA-1 完全相同去重（{tag}）"))
    winners = [c for c in cands if id(c) not in del_ids]
    return winners, losers


def _join_rel(*parts: str) -> str:
    clean = [str(p or "").replace("\\", "/").strip("/") for p in parts if str(p or "").strip("/")]
    return "/".join(clean)


def _select_existing_season_dir(work_rec: Optional[TargetWorkRecord], season_num: int, fallback: str) -> tuple[str, bool]:
    """
    复用目标库已有的季目录命名风格（如已有 S01 则用 S01，已有 Season 01 则用 Season 01）。
    同时检测目标该季是否已采用画质子目录（1080p/2160p/...）。
    """
    if work_rec is None:
        return fallback or f"S{season_num:02d}", True
    matched_sdir = ""
    has_qdir = False
    has_flat_vid = False
    for rel_sub in work_rec.subdirs:
        if not rel_sub:
            continue
        parts = rel_sub.split("/")
        if len(parts) == 1 and parse_season_dir_name(parts[0]) == season_num:
            matched_sdir = parts[0]
        elif len(parts) == 2 and parse_season_dir_name(parts[0]) == season_num and normalize_qdir_name(parts[1]):
            matched_sdir = parts[0]
            has_qdir = True
    if matched_sdir and not has_qdir:
        for tf in work_rec.files:
            if tf.kind == "video" and tf.season_num == season_num:
                p_parts = [p for p in tf.rel_to_work.split("/")[:-1] if p]
                if len(p_parts) == 1:
                    has_flat_vid = True
                elif len(p_parts) >= 2 and normalize_qdir_name(p_parts[1]):
                    has_qdir = True
    use_qdir = True if (has_qdir or not has_flat_vid) else False
    return (matched_sdir or fallback or f"S{season_num:02d}"), use_qdir


def _folder_mode_rel_prefix(
    discovery: SourceDiscoveryResult,
    target_idx: TargetIndex,
    media_kind: str,
    series_cat: str,
    cfg: HubConfig,
) -> str:
    """无 Emby 自定义文件夹模式：决定新作品在自定义目标目录下的相对父目录。"""
    defs = cfg.tidy.defaults
    movie_nm = defs.movie_root_name or "电影"
    concert_nm = defs.concert_root_name or "演唱会"
    series_nm = defs.series_root_name or "剧集"
    dirs = target_idx.folder_dirs_by_rel

    if media_kind == "movie":
        if movie_nm in dirs:
            return movie_nm
        if discovery.entry_kind in ("movie", "single_work") and not target_idx.folder_has_typed_layout:
            return ""
        return movie_nm
    if media_kind == "concert":
        if concert_nm in dirs:
            return concert_nm
        if discovery.entry_kind in ("concert", "single_work") and not target_idx.folder_has_typed_layout:
            return ""
        return concert_nm
    # tv
    cat = series_cat if series_cat in SERIES_CAT_SET else "OTS"
    if f"{series_nm}/{cat}" in dirs or series_nm in dirs:
        return f"{series_nm}/{cat}"
    if cat in dirs:
        return cat
    if discovery.entry_kind in ("series_cat", "single_work") and not target_idx.folder_has_typed_layout:
        return ""
    if discovery.entry_kind == "series" and not target_idx.folder_has_typed_layout:
        return cat
    return f"{series_nm}/{cat}"


def _lookup_subdir_cid(work_rec: Optional[TargetWorkRecord], sub_rel: str) -> str:
    """按精确匹配优先、大小写无关兜底查找目标作品已有子目录 CID。"""
    if work_rec is None:
        return ""
    hit = work_rec.subdirs.get(sub_rel)
    if hit:
        return hit[0]
    if sub_rel:
        low = sub_rel.lower()
        for k, val in work_rec.subdirs.items():
            if k.lower() == low:
                return val[0]
    return ""


def build_merge_preview_plan(
    cfg: HubConfig,
    api: Any,
    scan_cid: str,
    eff_cfg: Mapping[str, Any],
    job_dir: Path,
    *,
    ancestors: list[tuple[str, str]],
    preloaded_snapshot: Optional[P115TreeSnapshot] = None,
    single_kind_override: str = "",
    single_cat_override: str = "",
    progress_fn: Optional[ProgressFn] = None,
    cancel_fn: Optional[CancelFn] = None,
    emit: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """
    执行只读合并预览：
      1. 拉取源目录树快照（若已命中未过期云盘缓存则 0 请求复用，否则仅扫待合并目录，不扫媒体库）；
      2. 内容驱动自动发现所有已整理作品（零刮削，自动穿透如 batch-series-01 的批次目录）；
      3. 0-API 查询本地 Emby SQLite 索引（或非 Emby 按需查撞库目录）；
      4. 运行洗版引擎生成 plan_merge.json 与人类可读报告 merge_115_<run_id>.txt；
      5. 返回汇总字典（写入 tidy_jobs.summary_json）。
    """
    t0 = time.monotonic()
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    mode = str(eff_cfg.get("mode") or "emby")
    wash_on = bool(eff_cfg.get("wash_versions", True))
    hdr_wash_1080 = bool(eff_cfg.get("hdr_wash_1080_web", False))
    coexist_policy = str(eff_cfg.get("coexist_policy") or "target")
    source_loser_action = str(eff_cfg.get("source_loser_action") or "trash")
    keep_cat_dirs = bool(eff_cfg.get("keep_source_category_dirs", False))
    clean_empty_src = bool(eff_cfg.get("clean_empty_source_dirs", True))

    if preloaded_snapshot is not None:
        snapshot = preloaded_snapshot
        if progress_fn:
            progress_fn("tree", 1, 1, "已 0 请求复用有效目录树缓存…")
    else:
        if progress_fn:
            progress_fn("tree", 0, 1, "正在拉取待合并源目录树…")
        loader = P115TreeLoader(api, logger=emit)
        snapshot = loader.load_snapshot(scan_cid=scan_cid, out_cid=scan_cid, load_out_index=False)
    if cancel_fn and cancel_fn():
        raise MergeCancelledError("合并预览已取消")
    if emit:
        emit(f"[源目录快照完成] 目录 {len(snapshot.dirs)} 个，文件 {len(snapshot.files)} 个")

    if progress_fn:
        progress_fn("discover", 0, 1, "正在解析已整理目录结构（零刮削）…")
    discovery = discover_organized_works(
        snapshot,
        cfg,
        ancestors=ancestors,
        single_kind_override=single_kind_override,
        single_cat_override=single_cat_override,
    )
    if emit:
        wrap_txt = f"，自动识别批次目录 {len(discovery.detected_wrappers)} 个 ({', '.join(discovery.detected_wrappers[:5])})" if discovery.detected_wrappers else ""
        emit(
            f"[结构识别完成] 入口={discovery.entry_kind} | 已整理作品 {len(discovery.works)} 个，"
            f"忽略非标准项 {len(discovery.skipped)} 个{wrap_txt}"
        )

    # 聚合源目录中可能分布在多个子批次（如 剧集/CHN + batch-series-01/CHN）里的同 (kind, tmdb_id) 作品
    agg_groups: dict[tuple[str, int], list[SourceWorkUnit]] = defaultdict(list)
    needed_by_kind: dict[str, set[int]] = {"movie": set(), "concert": set(), "tv": set()}
    for u in discovery.works:
        agg_groups[(u.media_kind, u.tmdb_id)].append(u)
        needed_by_kind[u.media_kind].add(u.tmdb_id)

    target_idx = build_target_index(
        cfg,
        api,
        eff_cfg,
        needed_by_kind,
        progress_fn=progress_fn,
        cancel_fn=cancel_fn,
        emit=emit,
    )

    if progress_fn:
        progress_fn("wash", 0, max(1, len(agg_groups)), "正在执行跨库对比与自动洗版规划…")

    plan_items: list[dict[str, Any]] = []
    skipped_items: list[dict[str, Any]] = list(discovery.skipped)
    group_counts: Counter = Counter()
    media_counts: Counter = Counter()
    involved_write_mappings: set[str] = set()
    involved_delete_mappings: set[str] = set()

    total_moves = 0
    total_old_del_vids = 0
    total_old_del_subs = 0
    total_src_del_vids = 0
    total_src_del_subs = 0
    total_old_freed_bytes = 0
    total_src_freed_bytes = 0
    est_strm_add = 0
    est_strm_del = 0

    movie_target_mp = str(eff_cfg.get("movie_target_mapping") or "")
    movie_compare_mps = list(eff_cfg.get("movie_compare_mappings") or [])
    concert_target_mp = str(eff_cfg.get("concert_target_mapping") or "")
    concert_compare_mps = list(eff_cfg.get("concert_compare_mappings") or [])
    series_targets_map = dict(eff_cfg.get("series_target_mappings") or {})
    series_default_mp = str(eff_cfg.get("series_default_mapping") or "")
    series_extra_mps = list(eff_cfg.get("series_compare_extra_mappings") or [])
    avail_label_by_name = {x["name"]: (x.get("label") or x["name"]) for x in (eff_cfg.get("available_mappings") or [])}

    sorted_keys = sorted(agg_groups.keys(), key=lambda kv: (kv[0], agg_groups[kv][0].folder_name.lower()))
    for idx_g, (media_kind, tmdb_id) in enumerate(sorted_keys):
        if cancel_fn and cancel_fn():
            raise MergeCancelledError("合并预览已取消")
        if progress_fn and (idx_g % 15 == 0 or idx_g + 1 == len(sorted_keys)):
            progress_fn("wash", idx_g + 1, len(sorted_keys), f"洗版规划 {idx_g + 1}/{len(sorted_keys)}…")

        src_units = agg_groups[(media_kind, tmdb_id)]
        primary_src = src_units[0]
        # 剧集分类取首个非 OTS 分类
        series_cat = ""
        if media_kind == "tv":
            non_ots = [u.series_cat for u in src_units if u.series_cat in SERIES_CAT_SET and u.series_cat != "OTS"]
            series_cat = non_ots[0] if non_ots else (primary_src.series_cat or "OTS")

        # 解析写入目标与参与跨库洗删比对的映射列表
        if mode == "emby":
            if media_kind == "movie":
                write_mp = movie_target_mp
                compare_mps = list(movie_compare_mps)
            elif media_kind == "concert":
                write_mp = concert_target_mp
                compare_mps = list(concert_compare_mps)
            else:
                write_mp = series_targets_map.get(series_cat) or series_default_mp
                compare_mps = ([write_mp] if write_mp else []) + [m for m in series_extra_mps if m != write_mp]

            if not write_mp or write_mp not in target_idx.roots:
                cat_lbl = f"剧集/{series_cat}" if media_kind == "tv" else ("演唱会" if media_kind == "concert" else "电影")
                for u in src_units:
                    skipped_items.append({
                        "cid": u.work_cid,
                        "name": u.folder_name,
                        "path": u.cloud_path,
                        "kind": "unmapped_route",
                        "reason": f"未配置「{cat_lbl}」对应的 Emby 目标映射，已跳过（请在合并路由设置中指定）",
                    })
                continue
            if write_mp not in compare_mps:
                compare_mps.insert(0, write_mp)
            write_root_info = target_idx.roots[write_mp]
        else:
            write_mp = ""
            compare_mps = [""]
            write_root_info = target_idx.roots[""]

        # 收集所有比对库中同 TMDB 命名空间 (movie vs tv) 的既有同 {tmdb-ID} 作品记录（P0-3 杜绝电影/剧集跨空间碰撞）
        tmdb_ns = "tv" if media_kind == "tv" else "movie"
        old_records: list[TargetWorkRecord] = []
        for cmp_mp in compare_mps:
            for wr in target_idx.by_mapping_tmdb.get((cmp_mp, tmdb_ns, tmdb_id), ()):
                old_records.append(wr)

        old_record_by_wcid = {wr.work_cid: wr for wr in old_records}
        old_videos: list[TargetFileEntry] = [tf for wr in old_records for tf in wr.files if tf.kind == "video"]

        # 收集源侧全部视频，构建洗版候选列表
        src_videos_all: list[tuple[SourceWorkUnit, SourceFileEntry]] = [
            (u, v) for u in src_units for v in u.videos
        ]
        if not src_videos_all:
            continue

        # P1-2 防环硬熔断：若源侧与目标库存在重叠 file_id，说明源目录与目标库实际指向同一区域，立即拒绝以防自删
        src_fid_set = {v.fid for _, v in src_videos_all if v.fid}
        old_fid_set = {tf.fid for tf in old_videos if tf.fid}
        overlap_fids = src_fid_set & old_fid_set
        if overlap_fids:
            raise RuntimeError(
                f"防环熔断：作品「{primary_src.folder_name}」检测到源目录与目标库存在 {len(overlap_fids)} 个相同文件 ID，"
                "已中止合并以防自洗自删（请检查映射路径配置）"
            )

        cands: list[dict[str, Any]] = []
        src_entry_by_fid: dict[str, tuple[SourceWorkUnit, SourceFileEntry]] = {}
        old_entry_by_fid: dict[str, TargetFileEntry] = {}

        for u, v in src_videos_all:
            src_entry_by_fid[v.fid] = (u, v)
            cands.append({
                "id": v.fid,
                "fid": v.fid,
                "parent_cid": v.parent_cid,
                "name": v.name,
                "orig_name": v.name,
                "size": v.size,
                "sha1": v.sha1,
                "origin": "new",
                "qdir": str(v.qdir or "1080p"),
                "eps": set(v.eps),
                "season_num": v.season_num if v.season_num is not None else 1,
                "mapping_name": "",
                "work_cid": u.work_cid,
                "work_folder": u.folder_name,
            })
        for tf in old_videos:
            old_entry_by_fid[tf.fid] = tf
            cands.append({
                "id": tf.fid,
                "fid": tf.fid,
                "parent_cid": tf.parent_cid,
                "name": tf.name,
                "orig_name": tf.name,
                "size": tf.size,
                "sha1": tf.sha1,
                "origin": "old",
                "qdir": tf.qdir or "1080p",
                "eps": set(tf.eps),
                "season_num": tf.season_num if tf.season_num is not None else 1,
                "mapping_name": tf.mapping_name,
                "work_cid": tf.work_cid,
                "work_folder": tf.work_folder,
            })

        # 执行洗版裁决（电影/演唱会走 decide_movie_wash；剧集按季走 decide_series_season_wash）
        losers_tuples: list[tuple[dict[str, Any], dict[str, Any], str]] = []
        if len(cands) > 1:
            if media_kind in ("movie", "concert"):
                if wash_on:
                    _, losers_tuples = decide_movie_wash(cands)
                else:
                    _, losers_tuples = _dedup_exact_sha1_only(cands)
            else:
                by_season: dict[int, list[dict[str, Any]]] = defaultdict(list)
                for c in cands:
                    by_season[int(c["season_num"])].append(c)
                for s_num in sorted(by_season):
                    s_cands = by_season[s_num]
                    if len(s_cands) <= 1:
                        continue
                    if wash_on:
                        _, s_losers = decide_series_season_wash(s_cands, hdr_wash_1080_web=hdr_wash_1080)
                    else:
                        _, s_losers = _dedup_exact_sha1_only(s_cands)
                    losers_tuples.extend(s_losers)

        washed_src_map: dict[str, tuple[dict[str, Any], str]] = {}  # loser_fid -> (winner_cand, reason)
        washed_old_map: dict[str, tuple[dict[str, Any], str]] = {}  # loser_fid -> (winner_cand, reason)
        for loser_c, winner_c, rsn in losers_tuples:
            if loser_c["origin"] == "new":
                washed_src_map[loser_c["fid"]] = (winner_c, rsn)
            else:
                washed_old_map[loser_c["fid"]] = (winner_c, rsn)

        surviving_src_fids = [v.fid for _, v in src_videos_all if v.fid not in washed_src_map]
        surviving_old_by_wcid: dict[str, set[str]] = defaultdict(set)
        for tf in old_videos:
            if tf.fid not in washed_old_map:
                surviving_old_by_wcid[tf.work_cid].add(tf.fid)

        # 决定最终写入目标目录（D1=A：电影双版共存默认写入 movies_new；剧集复用目标映射既有作品目录）
        write_existing_rec: Optional[TargetWorkRecord] = None
        for wr in old_records:
            if wr.mapping_name == write_mp:
                write_existing_rec = wr
                break

        dst_mapping_name = write_mp
        dst_root_cid = str(write_root_info["cloud_cid"])
        dst_root_path = "/" + str(write_root_info["cloud_path"]).strip("/")
        dst_work_rec: Optional[TargetWorkRecord] = write_existing_rec

        if (
            mode == "emby"
            and media_kind in ("movie", "concert")
            and dst_work_rec is None
            and coexist_policy == "existing"
        ):
            # 可选策略 B：仅当存在未被删空的旧库同作品目录时合入旧库
            for wr in old_records:
                if surviving_old_by_wcid.get(wr.work_cid):
                    dst_work_rec = wr
                    dst_mapping_name = wr.mapping_name
                    rinfo = target_idx.roots[dst_mapping_name]
                    dst_root_cid = str(rinfo["cloud_cid"])
                    dst_root_path = "/" + str(rinfo["cloud_path"]).strip("/")
                    break

        if dst_work_rec is not None:
            dst_work_rel = dst_work_rec.rel_path
            dst_work_folder = dst_work_rec.folder_name
            dst_work_cid = dst_work_rec.work_cid
        else:
            dst_work_folder = primary_src.folder_name
            dst_work_cid = ""
            if mode == "folder":
                pref = _folder_mode_rel_prefix(discovery, target_idx, media_kind, series_cat, cfg)
                dst_work_rel = _join_rel(pref, dst_work_folder)
            else:
                # 若目标电影/演唱会库顶层自带年份分桶（如 movies_new 的 2024 / 2022-2023 / 1980-1989），自动落入对应年份桶
                bk_name, _ = (
                    _match_year_bucket(target_idx.year_buckets.get(dst_mapping_name) or [], dst_work_folder)
                    if media_kind in ("movie", "concert")
                    else ("", "")
                )
                dst_work_rel = _join_rel(bk_name, dst_work_folder) if bk_name else dst_work_folder

        # 组装当前作品的全部操作指令（move / old_delete / src_delete / old_prune_dirs）
        move_ops: list[dict[str, Any]] = []
        old_delete_ops: list[dict[str, Any]] = []
        src_delete_ops: list[dict[str, Any]] = []
        src_skip_losers: list[dict[str, Any]] = []
        old_prune_dirs: list[dict[str, Any]] = []

        # ---- P0-1 先行计算旧库洗版删除（被洗掉的旧视频 + 其专属伴随字幕），再构建目标留存文件集合，
        # 彻底杜绝「同名字幕既在源侧被判与旧字幕重复而删，又在旧库随旧视频被洗删」导致的双删丢字幕！
        washed_old_by_wcid: dict[str, list[tuple[TargetFileEntry, dict[str, Any], str]]] = defaultdict(list)
        for lfid, (win_c, rsn) in washed_old_map.items():
            tf = old_entry_by_fid[lfid]
            washed_old_by_wcid[tf.work_cid].append((tf, win_c, rsn))

        work_fully_emptied_by_wcid: dict[str, bool] = {}
        for wcid, washed_list in washed_old_by_wcid.items():
            wr = old_record_by_wcid[wcid]
            if mode == "emby" and wr.mapping_name:
                involved_delete_mappings.add(wr.mapping_name)
            washed_fids_in_w = {tf.fid for tf, _, _ in washed_list}
            surv_fids_in_w = surviving_old_by_wcid.get(wcid, set())
            will_receive_new = bool(surviving_src_fids and dst_work_cid == wcid)
            work_fully_emptied = (not surv_fids_in_w) and (not will_receive_new)
            work_fully_emptied_by_wcid[wcid] = work_fully_emptied

            for tf, win_c, rsn in washed_list:
                old_delete_ops.append({
                    "fid": tf.fid,
                    "parent_cid": tf.parent_cid,
                    "name": tf.name,
                    "rel_to_work": tf.rel_to_work,
                    "mapping_name": wr.mapping_name,
                    "mapping_label": avail_label_by_name.get(wr.mapping_name, wr.mapping_name or "目标目录"),
                    "work_cid": wr.work_cid,
                    "work_folder": wr.folder_name,
                    "display_path": f"{wr.mapping_cloud_path.rstrip('/')}/{_join_rel(wr.rel_path, tf.rel_to_work)}",
                    "size": tf.size,
                    "sha1": tf.sha1,
                    "pickcode": tf.pickcode,
                    "file_kind": "video",
                    "reason": rsn,
                    "winner_fid": str(win_c.get("fid") or ""),
                    "winner_parent_cid": str(win_c.get("parent_cid") or ""),
                    "winner_origin": str(win_c.get("origin") or ""),
                    "winner_name": str(win_c.get("name") or ""),
                    "winner_size": int(win_c.get("size") or 0),
                    "winner_sha1": str(win_c.get("sha1") or ""),
                    "winner_mapping": dst_mapping_name if win_c.get("origin") == "new" else str(win_c.get("mapping_name") or ""),
                })
                total_old_del_vids += 1
                total_old_freed_bytes += tf.size
                if mode == "emby":
                    est_strm_del += 1

            # 精准清理旧库中归属被洗视频的伴随字幕（或在旧目录全洗空时清理全部残余字幕）
            w_all_vrels = [f.rel_to_work for f in wr.files if f.kind == "video"]
            w_vid_by_rel = {f.rel_to_work: f for f in wr.files if f.kind == "video"}
            rep_win_c = washed_list[0][1]
            rep_rsn = washed_list[0][2]
            for fsub in wr.files:
                if fsub.kind != "subtitle":
                    continue
                if work_fully_emptied:
                    matched_del = True
                    sub_win_c, sub_rsn = rep_win_c, f"旧作品目录整部洗空清理字幕（{rep_rsn}）"
                else:
                    own_rel = match_sidecar(fsub.rel_to_work, w_all_vrels) if w_all_vrels else None
                    own_v = w_vid_by_rel.get(own_rel) if own_rel else None
                    if own_v is not None and own_v.fid in washed_fids_in_w and own_v.fid not in surv_fids_in_w:
                        w_hit = washed_old_map[own_v.fid]
                        matched_del = True
                        sub_win_c, sub_rsn = w_hit[0], f"旧版附属字幕随主视频洗删（{w_hit[1]}）"
                    else:
                        matched_del = False
                        sub_win_c, sub_rsn = {}, ""
                if matched_del:
                    old_delete_ops.append({
                        "fid": fsub.fid,
                        "parent_cid": fsub.parent_cid,
                        "name": fsub.name,
                        "rel_to_work": fsub.rel_to_work,
                        "mapping_name": wr.mapping_name,
                        "mapping_label": avail_label_by_name.get(wr.mapping_name, wr.mapping_name or "目标目录"),
                        "work_cid": wr.work_cid,
                        "work_folder": wr.folder_name,
                        "display_path": f"{wr.mapping_cloud_path.rstrip('/')}/{_join_rel(wr.rel_path, fsub.rel_to_work)}",
                        "size": fsub.size,
                        "sha1": fsub.sha1,
                        "pickcode": fsub.pickcode,
                        "file_kind": "subtitle",
                        "reason": sub_rsn,
                        "winner_fid": str(sub_win_c.get("fid") or ""),
                        "winner_parent_cid": str(sub_win_c.get("parent_cid") or ""),
                        "winner_origin": str(sub_win_c.get("origin") or ""),
                        "winner_name": str(sub_win_c.get("name") or ""),
                        "winner_size": int(sub_win_c.get("size") or 0),
                        "winner_sha1": str(sub_win_c.get("sha1") or ""),
                        "winner_mapping": dst_mapping_name if sub_win_c.get("origin") == "new" else str(sub_win_c.get("mapping_name") or ""),
                    })
                    total_old_del_subs += 1
                    total_old_freed_bytes += fsub.size

        old_delete_fids: set[str] = {str(od["fid"]) for od in old_delete_ops if od.get("fid")}

        # 仅用本轮完成后「仍然留存」的目标目录文件构建去重集合（严格排除将被洗删的旧视频与旧字幕）
        surviving_dst_files = [
            tf for tf in (dst_work_rec.files if dst_work_rec else ())
            if tf.fid not in old_delete_fids
        ]
        existing_dst_sha1s = {tf.sha1 for tf in surviving_dst_files if len(tf.sha1) == 40}
        existing_dst_rel_names = {tf.rel_to_work.lower() for tf in surviving_dst_files}
        planned_dst_rel_names: set[str] = set(existing_dst_rel_names)

        # 每个源胜出视频的目标子目录（供伴随字幕跟随）
        src_vid_dst_subrel: dict[str, str] = {}

        for fid in surviving_src_fids:
            u, v = src_entry_by_fid[fid]
            if media_kind in ("movie", "concert"):
                sub_rel = ""
            else:
                s_num = v.season_num if v.season_num is not None else 1
                s_dir_nm, use_qdir = _select_existing_season_dir(
                    dst_work_rec, s_num, v.season_dir_name or f"S{s_num:02d}"
                )
                sub_rel = _join_rel(s_dir_nm, v.qdir or "1080p") if use_qdir else s_dir_nm
            src_vid_dst_subrel[v.fid] = sub_rel
            dst_rel_dir = _join_rel(dst_work_rel, sub_rel)
            vid_rel_key = _join_rel(sub_rel, v.name).lower()
            if (len(v.sha1) == 40 and v.sha1 in existing_dst_sha1s) or (
                not wash_on and vid_rel_key in planned_dst_rel_names
            ):
                # 关闭洗版时若目标或同批已有同名文件且未走洗版淘汰，避免同批向同一目录发送重复文件名
                if vid_rel_key in planned_dst_rel_names and not any(
                    od.get("rel_to_work", "").lower() == vid_rel_key for od in old_delete_ops
                ):
                    src_skip_losers.append({
                        "fid": v.fid,
                        "src_parent_cid": v.parent_cid,
                        "name": v.name,
                        "src_path": v.cloud_path,
                        "size": v.size,
                        "sha1": v.sha1,
                        "file_kind": "video",
                        "reason": "目标目录或同批已存在同名视频（未开启洗版覆盖），已安全跳过",
                        "winner_fid": "",
                        "winner_parent_cid": "",
                        "winner_origin": "old",
                        "winner_name": v.name,
                        "winner_size": v.size,
                        "winner_sha1": "",
                        "winner_mapping": dst_mapping_name,
                    })
                    continue
            dst_full_rel = _join_rel(dst_rel_dir, v.name)
            dst_existing_cid = _lookup_subdir_cid(dst_work_rec, sub_rel)
            move_ops.append({
                "fid": v.fid,
                "src_parent_cid": v.parent_cid,
                "src_name": v.name,
                "src_path": v.cloud_path,
                "dst_mapping": dst_mapping_name,
                "dst_root_cid": dst_root_cid,
                "dst_root_path": dst_root_path,
                "dst_rel_dir": dst_rel_dir,
                "dst_existing_dir_cid": dst_existing_cid,
                "dst_name": v.name,
                "dst_display": f"{dst_root_path.rstrip('/')}/{dst_full_rel}",
                "size": v.size,
                "sha1": v.sha1,
                "pickcode": v.pickcode,
                "mtime": v.mtime,
                "file_kind": "video",
                "season_num": v.season_num,
                "qdir": v.qdir,
                "ep_num": v.eps[0] if v.eps else None,
            })
            planned_dst_rel_names.add(_join_rel(sub_rel, v.name).lower())
            total_moves += 1
            if mode == "emby":
                est_strm_add += 1
                involved_write_mappings.add(dst_mapping_name)

        # 源侧败者视频（被旧库洗掉或重复）
        for fid, (win_c, rsn) in washed_src_map.items():
            u, v = src_entry_by_fid[fid]
            rec_item = {
                "fid": v.fid,
                "src_parent_cid": v.parent_cid,
                "name": v.name,
                "src_path": v.cloud_path,
                "size": v.size,
                "sha1": v.sha1,
                "file_kind": "video",
                "reason": rsn,
                "winner_fid": str(win_c.get("fid") or ""),
                "winner_parent_cid": str(win_c.get("parent_cid") or ""),
                "winner_origin": str(win_c.get("origin") or ""),
                "winner_name": str(win_c.get("name") or ""),
                "winner_size": int(win_c.get("size") or 0),
                "winner_sha1": str(win_c.get("sha1") or ""),
                "winner_mapping": str(win_c.get("mapping_name") or ""),
            }
            if source_loser_action == "trash":
                src_delete_ops.append(rec_item)
                total_src_del_vids += 1
                total_src_freed_bytes += v.size
            else:
                src_skip_losers.append(rec_item)

        # 源侧外挂字幕与花絮处理（精准跟随胜出者或随败者清理）
        for u in src_units:
            u_all_vpaths = [v.rel_to_work for v in u.videos]
            u_v_by_rel = {v.rel_to_work: v for v in u.videos}
            u_surv_vpaths = [v.rel_to_work for v in u.videos if v.fid in src_vid_dst_subrel]
            for sub in u.subtitles:
                owner_rel = match_sidecar(sub.rel_to_work, u_all_vpaths) if u_all_vpaths else None
                owner_v = u_v_by_rel.get(owner_rel) if owner_rel else None
                if owner_v is not None and owner_v.fid in washed_src_map:
                    win_c, rsn = washed_src_map[owner_v.fid]
                    s_rec = {
                        "fid": sub.fid,
                        "src_parent_cid": sub.parent_cid,
                        "name": sub.name,
                        "src_path": sub.cloud_path,
                        "size": sub.size,
                        "sha1": sub.sha1,
                        "file_kind": "subtitle",
                        "reason": f"源侧败者附属字幕（{rsn}）",
                        "winner_fid": str(win_c.get("fid") or ""),
                        "winner_parent_cid": str(win_c.get("parent_cid") or ""),
                        "winner_origin": str(win_c.get("origin") or ""),
                        "winner_name": str(win_c.get("name") or ""),
                        "winner_size": int(win_c.get("size") or 0),
                        "winner_sha1": str(win_c.get("sha1") or ""),
                        "winner_mapping": str(win_c.get("mapping_name") or ""),
                    }
                    if source_loser_action == "trash":
                        src_delete_ops.append(s_rec)
                        total_src_del_subs += 1
                        total_src_freed_bytes += sub.size
                    else:
                        src_skip_losers.append(s_rec)
                    continue

                if not surviving_src_fids:
                    # 整个源作品所有视频均被旧库淘汰，且字幕无胜出归属 -> 随源侧清理
                    any_win = next(iter(washed_src_map.values()))[0] if washed_src_map else {}
                    s_rec = {
                        "fid": sub.fid,
                        "src_parent_cid": sub.parent_cid,
                        "name": sub.name,
                        "src_path": sub.cloud_path,
                        "size": sub.size,
                        "sha1": sub.sha1,
                        "file_kind": "subtitle",
                        "reason": "源作品全部视频已被目标库覆盖，清理孤儿字幕",
                        "winner_fid": str(any_win.get("fid") or ""),
                        "winner_parent_cid": str(any_win.get("parent_cid") or ""),
                        "winner_origin": str(any_win.get("origin") or ""),
                        "winner_name": str(any_win.get("name") or ""),
                        "winner_size": int(any_win.get("size") or 0),
                        "winner_sha1": str(any_win.get("sha1") or ""),
                        "winner_mapping": str(any_win.get("mapping_name") or ""),
                    }
                    if source_loser_action == "trash":
                        src_delete_ops.append(s_rec)
                        total_src_del_subs += 1
                        total_src_freed_bytes += sub.size
                    else:
                        src_skip_losers.append(s_rec)
                    continue

                # 归属胜出视频或作品通用字幕 -> 随胜出视频迁入目标目录
                if owner_v is not None and owner_v.fid in src_vid_dst_subrel:
                    sub_rel = src_vid_dst_subrel[owner_v.fid]
                elif media_kind == "tv" and sub.season_num is not None:
                    s_dir_nm, use_qdir = _select_existing_season_dir(
                        dst_work_rec, sub.season_num, sub.season_dir_name or f"S{sub.season_num:02d}"
                    )
                    sub_rel = _join_rel(s_dir_nm, sub.qdir) if (use_qdir and sub.qdir) else s_dir_nm
                elif u_surv_vpaths:
                    first_sv = u_v_by_rel[u_surv_vpaths[0]]
                    sub_rel = src_vid_dst_subrel.get(first_sv.fid, "")
                else:
                    sub_rel = ""

                rel_key = _join_rel(sub_rel, sub.name).lower()
                if (len(sub.sha1) == 40 and sub.sha1 in existing_dst_sha1s) or rel_key in planned_dst_rel_names:
                    # 目标库已有完全相同字幕
                    if source_loser_action == "trash":
                        matched_old_tf = None
                        for dtf in surviving_dst_files:
                            if (len(sub.sha1) == 40 and dtf.sha1 == sub.sha1) or dtf.rel_to_work.lower() == rel_key:
                                matched_old_tf = dtf
                                break
                        if matched_old_tf is not None:
                            src_delete_ops.append({
                                "fid": sub.fid,
                                "src_parent_cid": sub.parent_cid,
                                "name": sub.name,
                                "src_path": sub.cloud_path,
                                "size": sub.size,
                                "sha1": sub.sha1,
                                "file_kind": "subtitle",
                                "reason": "目标目录已存在相同外挂字幕，去重清理",
                                "winner_fid": matched_old_tf.fid,
                                "winner_parent_cid": matched_old_tf.parent_cid,
                                "winner_origin": "old",
                                "winner_name": matched_old_tf.name,
                                "winner_size": matched_old_tf.size,
                                "winner_sha1": matched_old_tf.sha1,
                                "winner_mapping": dst_mapping_name,
                            })
                            total_src_del_subs += 1
                            total_src_freed_bytes += sub.size
                        else:
                            first_mv = next((m for m in move_ops if m["file_kind"] == "video"), None)
                            if first_mv is not None:
                                src_delete_ops.append({
                                    "fid": sub.fid,
                                    "src_parent_cid": sub.parent_cid,
                                    "name": sub.name,
                                    "src_path": sub.cloud_path,
                                    "size": sub.size,
                                    "sha1": sub.sha1,
                                    "file_kind": "subtitle",
                                    "reason": "同批已存在相同外挂字幕，去重清理",
                                    "winner_fid": first_mv["fid"],
                                    "winner_parent_cid": first_mv.get("src_parent_cid") or "",
                                    "winner_origin": "new",
                                    "winner_name": first_mv["dst_name"],
                                    "winner_size": int(first_mv.get("size") or 0),
                                    "winner_sha1": str(first_mv.get("sha1") or ""),
                                    "winner_mapping": dst_mapping_name,
                                })
                                total_src_del_subs += 1
                                total_src_freed_bytes += sub.size
                    continue

                dst_rel_dir = _join_rel(dst_work_rel, sub_rel)
                dst_existing_cid = _lookup_subdir_cid(dst_work_rec, sub_rel)
                move_ops.append({
                    "fid": sub.fid,
                    "src_parent_cid": sub.parent_cid,
                    "src_name": sub.name,
                    "src_path": sub.cloud_path,
                    "dst_mapping": dst_mapping_name,
                    "dst_root_cid": dst_root_cid,
                    "dst_root_path": dst_root_path,
                    "dst_rel_dir": dst_rel_dir,
                    "dst_existing_dir_cid": dst_existing_cid,
                    "dst_name": sub.name,
                    "dst_display": f"{dst_root_path.rstrip('/')}/{_join_rel(dst_rel_dir, sub.name)}",
                    "size": sub.size,
                    "sha1": sub.sha1,
                    "pickcode": sub.pickcode,
                    "mtime": sub.mtime,
                    "file_kind": "subtitle",
                })
                planned_dst_rel_names.add(rel_key)
                total_moves += 1

            # 花絮 extras/
            if surviving_src_fids:
                for ex in u.extras:
                    ex_sub = "extras"
                    ex_key = _join_rel(ex_sub, ex.name).lower()
                    if (len(ex.sha1) == 40 and ex.sha1 in existing_dst_sha1s) or ex_key in planned_dst_rel_names:
                        continue
                    dst_rel_dir = _join_rel(dst_work_rel, ex_sub)
                    dst_existing_cid = _lookup_subdir_cid(dst_work_rec, ex_sub)
                    move_ops.append({
                        "fid": ex.fid,
                        "src_parent_cid": ex.parent_cid,
                        "src_name": ex.name,
                        "src_path": ex.cloud_path,
                        "dst_mapping": dst_mapping_name,
                        "dst_root_cid": dst_root_cid,
                        "dst_root_path": dst_root_path,
                        "dst_rel_dir": dst_rel_dir,
                        "dst_existing_dir_cid": dst_existing_cid,
                        "dst_name": ex.name,
                        "dst_display": f"{dst_root_path.rstrip('/')}/{_join_rel(dst_rel_dir, ex.name)}",
                        "size": ex.size,
                        "sha1": ex.sha1,
                        "pickcode": ex.pickcode,
                        "mtime": ex.mtime,
                        "file_kind": "extra",
                    })
                    planned_dst_rel_names.add(ex_key)
                    total_moves += 1

        # ---- P1-1 收集可能变空的旧库子目录（硬排除本轮接收新文件的所有目标目录及其祖先，防止 115 异步延迟误删新入库目录）
        protected_move_dst_cids: set[str] = set()
        protected_move_subrels_in_dst: set[str] = set()
        for mv in move_ops:
            ex_c = str(mv.get("dst_existing_dir_cid") or "").strip()
            if ex_c:
                protected_move_dst_cids.add(ex_c)
            if dst_work_cid and str(mv.get("dst_mapping") or "") == dst_mapping_name:
                mv_rel = _join_rel(str(mv.get("dst_rel_dir") or ""))
                w_rel_clean = _join_rel(dst_work_rel)
                if mv_rel == w_rel_clean:
                    protected_move_subrels_in_dst.add("")
                elif w_rel_clean and mv_rel.startswith(w_rel_clean + "/"):
                    sub_tail = mv_rel[len(w_rel_clean) + 1 :]
                    parts_t = [p for p in sub_tail.split("/") if p]
                    protected_move_subrels_in_dst.add("")
                    acc_p = ""
                    for p_seg in parts_t:
                        acc_p = f"{acc_p}/{p_seg}" if acc_p else p_seg
                        protected_move_subrels_in_dst.add(acc_p.lower())

        for wcid in washed_old_by_wcid:
            wr = old_record_by_wcid[wcid]
            work_fully_emptied = bool(work_fully_emptied_by_wcid.get(wcid))
            cand_old_dirs = sorted(
                wr.subdirs.items(),
                key=lambda kv: (kv[0].count("/") + (1 if kv[0] else 0)),
                reverse=True,
            )
            for rel_sub, (dcid, dpid, dname) in cand_old_dirs:
                if rel_sub == "" and not work_fully_emptied:
                    continue
                if dcid in protected_move_dst_cids:
                    continue
                if wcid == dst_work_cid and (rel_sub.lower() in protected_move_subrels_in_dst):
                    continue
                old_prune_dirs.append({
                    "cid": dcid,
                    "parent_cid": dpid,
                    "name": dname,
                    "mapping_name": wr.mapping_name,
                    "work_cid": wr.work_cid,
                    "rel_sub": rel_sub,
                })

        # 确定分组标签
        has_new_moves = any(m["file_kind"] == "video" for m in move_ops)
        has_old_dels = any(d["file_kind"] == "video" for d in old_delete_ops)
        if has_old_dels:
            group = "upgrade"
        elif has_new_moves and not old_videos:
            group = "new"
        elif has_new_moves and old_videos:
            group = "coexist"
        else:
            group = "src_loser"

        group_counts[group] += 1
        media_counts[media_kind] += 1

        src_work_cids = [u.work_cid for u in src_units]
        src_subdir_cids = [c for u in src_units for c in u.subdir_cids]
        plan_items.append({
            "idx": len(plan_items),
            "tmdb_id": tmdb_id,
            "media_kind": media_kind,
            "series_cat": series_cat,
            "folder_name": dst_work_folder,
            "src_folders": [u.cloud_path for u in src_units],
            "src_work_cids": src_work_cids,
            "src_subdir_cids": src_subdir_cids,
            "group": group,
            "dst_mapping": dst_mapping_name,
            "dst_mapping_label": avail_label_by_name.get(dst_mapping_name, dst_mapping_name or dst_root_path),
            "dst_work_path": f"{dst_root_path.rstrip('/')}/{dst_work_rel}",
            "move_ops": move_ops,
            "old_delete_ops": old_delete_ops,
            "src_delete_ops": src_delete_ops,
            "src_skip_losers": src_skip_losers,
            "old_prune_dirs": old_prune_dirs,
            "stats": {
                "move_videos": sum(1 for m in move_ops if m["file_kind"] == "video"),
                "move_subs": sum(1 for m in move_ops if m["file_kind"] == "subtitle"),
                "move_extras": sum(1 for m in move_ops if m["file_kind"] == "extra"),
                "old_del_videos": sum(1 for d in old_delete_ops if d["file_kind"] == "video"),
                "old_del_subs": sum(1 for d in old_delete_ops if d["file_kind"] == "subtitle"),
                "old_freed_bytes": sum(int(d.get("size") or 0) for d in old_delete_ops),
                "src_del_videos": sum(1 for d in src_delete_ops if d["file_kind"] == "video"),
                "src_del_subs": sum(1 for d in src_delete_ops if d["file_kind"] == "subtitle"),
                "src_freed_bytes": sum(int(d.get("size") or 0) for d in src_delete_ops),
                "src_skip_videos": sum(1 for d in src_skip_losers if d["file_kind"] == "video"),
            },
        })

    # 构建源目录待清理空目录候选表（D6=B：默认包含所有源子目录，按深度降序，绝不包含 scan_cid 自身）
    src_children_by_pid: dict[str, list[str]] = defaultdict(list)
    for d in (snapshot.dirs or ()):
        dc = str(d.get("cid") or "").strip()
        dp = str(d.get("pid") or "").strip()
        if dc and dp:
            src_children_by_pid[dp].append(dc)

    # 递归收集所有被跳过非标准/隔离目录及其全部后代子目录，绝对禁止 M5 触碰其内部任何子目录
    excluded_src_cids: set[str] = set()
    sk_stack = [str(x.get("cid") or "").strip() for x in skipped_items if x.get("cid")]
    while sk_stack:
        cur_sk = sk_stack.pop()
        if not cur_sk or cur_sk in excluded_src_cids:
            continue
        excluded_src_cids.add(cur_sk)
        for ch_c in src_children_by_pid.get(cur_sk, ()):
            if ch_c not in excluded_src_cids:
                sk_stack.append(ch_c)

    src_dir_map: dict[str, list[str]] = {}
    scan_pref = snapshot.scan_path.strip("/")
    for d in (snapshot.dirs or ()):
        dcid = str(d.get("cid") or "").strip()
        if not dcid or dcid == scan_cid or dcid in excluded_src_cids:
            continue
        if keep_cat_dirs and dcid in discovery.category_cids:
            continue
        cp = str(d.get("path") or "").strip("/")
        rel = cp[len(scan_pref) + 1 :] if (scan_pref and cp.startswith(scan_pref + "/")) else cp
        src_dir_map[dcid] = [str(d.get("pid") or ""), rel, str(d.get("name") or "")]

    total_ops = total_moves + total_old_del_vids + total_old_del_subs + total_src_del_vids + total_src_del_subs
    involved_all = sorted(involved_write_mappings | involved_delete_mappings)

    plan_doc: dict[str, Any] = {
        "schema": "hub115_merge_plan_v1",
        "run_id": run_id,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "user_id": snapshot.user_id,
        "mode": mode,
        "scan_cid": scan_cid,
        "scan_path": discovery.scan_path,
        "entry_kind": discovery.entry_kind,
        "detected_wrappers": discovery.detected_wrappers,
        "options": {
            "mode": mode,
            "wash_versions": wash_on,
            "hdr_wash_1080_web": hdr_wash_1080,
            "coexist_policy": coexist_policy,
            "source_loser_action": source_loser_action,
            "clean_empty_source_dirs": clean_empty_src,
            "keep_source_category_dirs": keep_cat_dirs,
            "sink_metadb": bool(eff_cfg.get("sink_metadb", True)),
            "emby_delete_prune_mode": str(eff_cfg.get("emby_delete_prune_mode") or "delayed"),
            "custom_folder_cid": str(eff_cfg.get("custom_folder_cid") or ""),
            "custom_folder_path": str(eff_cfg.get("custom_folder_path") or ""),
            "movie_target_mapping": movie_target_mp,
            "movie_compare_mappings": movie_compare_mps,
            "concert_target_mapping": concert_target_mp,
            "concert_compare_mappings": concert_compare_mps,
            "series_target_mappings": series_targets_map,
            "series_default_mapping": series_default_mp,
            "series_compare_extra_mappings": series_extra_mps,
        },
        "target_roots": {
            k: {"cloud_cid": v["cloud_cid"], "cloud_path": v["cloud_path"]}
            for k, v in target_idx.roots.items()
        },
        "target_dir_rel_cache": (
            target_idx.folder_dirs_by_rel if mode == "folder" else {}
        ),
        "target_bucket_cids": {
            f"{mp_b}/{bk_nm}": bk_cid
            for mp_b, bk_list in target_idx.year_buckets.items()
            for _, _, bk_nm, bk_cid in bk_list
            if bk_cid
        },
        "src_dir_map": src_dir_map,
        "items": plan_items,
        "skipped": skipped_items,
        "warnings": target_idx.warnings,
    }

    plan_path = job_dir / "plan_merge.json"
    plan_path.write_text(json.dumps(plan_doc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    plan_sha = _sha256_file(plan_path)

    # 生成人类可读预览报告
    report_path = job_dir / f"merge_115_{run_id}.txt"
    lines = [
        f"========== hub115 合并入库与跨库洗版预览报告 ({run_id}) ==========",
        f"源目录    : {discovery.scan_path} (cid={scan_cid}, 入口={discovery.entry_kind})",
        f"合并模式  : {'Emby 媒体库（自动 STRM + 精确局部刷新）' if mode == 'emby' else '自定义 115 文件夹（无 Emby）'}",
        f"洗版策略  : {'开启' if wash_on else '仅同 SHA-1 去重'} | 电影共存={coexist_policy} | 源侧败者={source_loser_action} | 清源空目录={clean_empty_src}(保留框架={keep_cat_dirs})",
        f"汇总统计  : 作品 {len(plan_items)} 部 (全新 {group_counts['new']} / 跨库洗版升级 {group_counts['upgrade']} / 双版共存 {group_counts['coexist']} / 源侧淘汰重复 {group_counts['src_loser']}) | 跳过非标准 {len(skipped_items)} 项",
        f"操作统计  : 迁入文件 {total_moves} | 旧库洗删视频 {total_old_del_vids} + 字幕 {total_old_del_subs} (释放 {human_size(total_old_freed_bytes)}) | 源侧清理视频 {total_src_del_vids} + 字幕 {total_src_del_subs} (释放 {human_size(total_src_freed_bytes)})",
    ]
    if discovery.detected_wrappers:
        lines.append(f"自动穿透批次目录: {', '.join(discovery.detected_wrappers)}")
    if mode == "emby":
        lines.append(f"涉及 Emby 映射 ({len(involved_all)} 个): {', '.join(involved_all) or '无'} | 预计 STRM +{est_strm_add} / -{est_strm_del}")
    if target_idx.warnings:
        lines.append("告警:")
        for w in target_idx.warnings:
            lines.append(f"  ! {w}")
    lines.append("")
    for it in plan_items:
        st_i = it["stats"]
        lines.append(
            f"[{it['group'].upper():9s}] ({it['media_kind']}{':' + it['series_cat'] if it['series_cat'] else ''}) "
            f"{it['folder_name']} -> {it['dst_work_path']} | "
            f"迁入={st_i['move_videos']}视频/{st_i['move_subs']}字幕 | 旧删={st_i['old_del_videos']} | 源删={st_i['src_del_videos']}"
        )
        for d in it["old_delete_ops"]:
            if d["file_kind"] == "video":
                lines.append(f"    - [洗删旧库 {d['mapping_label']}] {d['name']} ({human_size(d['size'])}) <= {d['winner_name']} | {d['reason']}")
        for d in it["src_delete_ops"]:
            if d["file_kind"] == "video":
                lines.append(f"    - [源侧回收站] {d['name']} ({human_size(d['size'])}) <= {d['winner_name']} | {d['reason']}")
    if skipped_items:
        lines.append("")
        lines.append("---- 已安全跳过的非标准/未映射项 ----")
        for sk in skipped_items[:200]:
            lines.append(f"  [SKIP] {sk.get('path') or sk.get('name')} | {sk.get('reason')}")
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    elapsed = round(time.monotonic() - t0, 2)
    return {
        "task_mode": "merge",
        "run_id": run_id,
        "mode": mode,
        "plan_file": plan_path.name,
        "plan_sha256": plan_sha,
        "report_file": report_path.name,
        "scan_path": discovery.scan_path,
        "entry_kind": discovery.entry_kind,
        "detected_wrappers": discovery.detected_wrappers,
        "tree_dirs": len(snapshot.dirs),
        "tree_files": len(snapshot.files),
        "works_total": len(plan_items),
        "groups": {
            "new": int(group_counts["new"]),
            "upgrade": int(group_counts["upgrade"]),
            "coexist": int(group_counts["coexist"]),
            "src_loser": int(group_counts["src_loser"]),
            "skipped": len(skipped_items),
        },
        "media": {
            "movie": int(media_counts["movie"]),
            "concert": int(media_counts["concert"]),
            "tv": int(media_counts["tv"]),
        },
        "move_ops": total_moves,
        "old_del_videos": total_old_del_vids,
        "old_del_subs": total_old_del_subs,
        "old_del_ops": total_old_del_vids + total_old_del_subs,
        "old_freed_bytes": total_old_freed_bytes,
        "src_del_videos": total_src_del_vids,
        "src_del_subs": total_src_del_subs,
        "src_del_ops": total_src_del_vids + total_src_del_subs,
        "src_freed_bytes": total_src_freed_bytes,
        "wash_del_ops": total_old_del_vids + total_old_del_subs + total_src_del_vids + total_src_del_subs,
        "total_ops": total_ops,
        "est_strm_add": est_strm_add,
        "est_strm_del": est_strm_del,
        "involved_mappings": involved_all,
        "write_mappings": sorted(involved_write_mappings),
        "delete_mappings": sorted(involved_delete_mappings),
        "warnings": target_idx.warnings,
        "elapsed_sec": elapsed,
    }


__all__ = [
    "MergeCancelledError",
    "TargetFileEntry",
    "TargetWorkRecord",
    "TargetIndex",
    "build_target_index",
    "build_merge_preview_plan",
]
