# -*- coding: utf-8 -*-
"""
115 已整理目录合并入库：源目录结构识别、目标路由解析与防环安全护栏（merge_router.py）。

核心特性：
  - 零刮削、零重整理：直接识别已经过第一轮整理的标准结构（含 `{tmdb-ID}` 目录与 `Sxx/<画质>` 层级）；
  - 内容驱动自适应探测：不仅支持 `电影`/`演唱会`/`剧集`/`ANI..OTS`/单作品入口，也自动穿透识别如
    `batch-series-01` 等自定义批次包装目录（内部含 10 大剧集分类、`电影`/`剧集`/`演唱会` 或 `{tmdb-ID}`）；
  - 真正未整理/无 `{tmdb-ID}` 的杂项目录与 `_unmatched`/`_review` 一律安全跳过，绝不误删乱动；
  - 支持「Emby 媒体库模式（自定义电影/演唱会/剧集10分类路由 + 跨库洗删列表）」与「无 Emby 自定义 115 文件夹模式」。
"""

from __future__ import annotations

import os
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from api115.tree import P115TreeSnapshot

from ..core.config import HubConfig, MappingCfg
from ..core.db import connect, load_mapping_row
from ..drive.scope import MappingScopeInfo, check_protected_node, load_mapping_scopes, resolve_dir_scope
from ..sync.remote import peek_tree_cache_meta
from .engine.parser import (
    SUB_EXTS,
    VIDEO_EXTS,
    detect_quality,
    has_strong_tv_episode_signal,
    is_extra,
    parse_episodes,
)
from .guards import TidyError, validate_tidy_cid

SERIES_CATS: tuple[str, ...] = ("ANI", "DOC", "SHOW", "CHN", "HKG", "TWN", "JPN", "KOR", "ENG", "OTS")
SERIES_CAT_SET: frozenset[str] = frozenset(SERIES_CATS)

TMDB_DIR_RE = re.compile(r"\{tmdb-(\d+)\}", re.I)
SEASON_DIR_RE = re.compile(r"^(?:S(\d{1,3})|Season[ ._-]*(\d{1,3}))$", re.I)
SPECIAL_DIR_RE = re.compile(r"^(?:Specials?|S00|Season[ ._-]*0+)$", re.I)

QUALITY_DIR_CANON: dict[str, str] = {
    "1080p": "1080p",
    "2160p": "2160p",
    "2160p.hdr": "2160p.hdr",
    "2160p.dv": "2160p.dv",
}

SKIP_DIR_NAMES: frozenset[str] = frozenset({"_unmatched", "_review", "tidy_reports", ".hub115_tidy.lock"})
EXTRA_DIR_NAMES: frozenset[str] = frozenset({
    "extras",
    "extra",
    "featurettes",
    "behind the scenes",
    "trailers",
    "shorts",
    "interviews",
    "deleted scenes",
    "scenes",
    "bonus",
    "sp",
    "special features",
})

_MAX_WRAPPER_DEPTH = 4


def extract_tmdb_id(name: str) -> Optional[int]:
    m = TMDB_DIR_RE.search(str(name or ""))
    if not m:
        return None
    try:
        val = int(m.group(1))
        return val if val > 0 else None
    except ValueError:
        return None


def parse_season_dir_name(name: str) -> Optional[int]:
    s = str(name or "").strip()
    if not s:
        return None
    if SPECIAL_DIR_RE.match(s):
        return 0
    m = SEASON_DIR_RE.match(s)
    if not m:
        return None
    raw = m.group(1) or m.group(2)
    return int(raw) if raw is not None else None


def normalize_qdir_name(name: str) -> str:
    return QUALITY_DIR_CANON.get(str(name or "").strip().lower(), "")


# ============================================================ 源目录结构发现


@dataclass
class SourceFileEntry:
    fid: str
    parent_cid: str
    name: str
    size: int
    sha1: str
    pickcode: str
    mtime: int
    cloud_path: str
    rel_to_work: str
    kind: str  # video | subtitle | extra | other
    season_num: Optional[int] = None
    season_dir_name: str = ""
    qdir: str = ""
    has_explicit_qdir: bool = False
    eps: tuple[int, ...] = ()


@dataclass
class SourceWorkUnit:
    work_cid: str
    parent_cid: str
    folder_name: str
    cloud_path: str
    tmdb_id: int
    media_kind: str  # movie | concert | tv
    series_cat: str  # '' for movie/concert, ANI..OTS for tv
    wrapper_trail: tuple[str, ...] = ()
    videos: list[SourceFileEntry] = field(default_factory=list)
    subtitles: list[SourceFileEntry] = field(default_factory=list)
    extras: list[SourceFileEntry] = field(default_factory=list)
    others: list[SourceFileEntry] = field(default_factory=list)
    subdir_cids: list[str] = field(default_factory=list)  # 作品内部所有子目录 CID（含 work_cid 本身）


@dataclass
class SourceDiscoveryResult:
    scan_cid: str
    scan_path: str
    entry_kind: str  # mixed | movie | concert | series | series_cat | single_work
    works: list[SourceWorkUnit] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    detected_wrappers: list[str] = field(default_factory=list)
    wrapper_cids: set[str] = field(default_factory=set)
    category_cids: set[str] = field(default_factory=set)


def _match_root_role(name: str, movie_nm: str, concert_nm: str, series_nm: str) -> str:
    s = str(name or "").strip()
    low = s.lower()
    if s == movie_nm or low in ("movies", "movie"):
        return "movie"
    if s == concert_nm or low in ("concerts", "concert"):
        return "concert"
    if s == series_nm or low in ("series", "tv", "tvshows", "shows"):
        return "tv"
    return ""


def discover_organized_works(
    snapshot: P115TreeSnapshot,
    cfg: HubConfig,
    *,
    ancestors: Optional[list[tuple[str, str]]] = None,
    single_kind_override: str = "",
    single_cat_override: str = "",
) -> SourceDiscoveryResult:
    """
    从 P115TreeSnapshot 中内容驱动递归发现所有已整理作品目录（零刮削、不重整理）。
    """
    defs = cfg.tidy.defaults
    movie_nm = defs.movie_root_name or "电影"
    concert_nm = defs.concert_root_name or "演唱会"
    series_nm = defs.series_root_name or "剧集"

    scan_cid = str(snapshot.scan_cid)
    scan_path = "/" + snapshot.scan_path.strip("/") if snapshot.scan_path else f"cid:{scan_cid}"

    dirs_by_cid: dict[str, dict[str, str]] = {}
    child_dirs: dict[str, list[dict[str, str]]] = defaultdict(list)
    for d in (snapshot.dirs or ()):
        dcid = str(d.get("cid") or "").strip()
        dpid = str(d.get("pid") or "").strip()
        if not dcid:
            continue
        rec_d = {
            "cid": dcid,
            "pid": dpid,
            "name": str(d.get("name") or ""),
            "path": str(d.get("path") or ""),
        }
        dirs_by_cid[dcid] = rec_d
        if dcid != scan_cid:
            child_dirs[dpid].append(rec_d)
    for lst in child_dirs.values():
        lst.sort(key=lambda x: x["name"].lower())

    child_files: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for f in (snapshot.files or ()):
        fpid = str(f.get("pid") or "").strip()
        if fpid:
            child_files[fpid].append(f)
    for lst in child_files.values():
        lst.sort(key=lambda x: str(x.get("name") or "").lower())

    # 预判任意子目录内部是否存在已整理作品（{tmdb-ID} 目录），用于自动穿透自定义批次包装目录如 batch-series-01
    has_tmdb_memo: dict[tuple[str, int], bool] = {}

    def _subtree_has_organized_work(cid: str, rem_depth: int) -> bool:
        key = (cid, rem_depth)
        if key in has_tmdb_memo:
            return has_tmdb_memo[key]
        if rem_depth <= 0:
            has_tmdb_memo[key] = False
            return False
        for ch in child_dirs.get(cid, ()):
            nm = ch["name"].strip()
            if not nm or nm in SKIP_DIR_NAMES or nm.startswith("."):
                continue
            if extract_tmdb_id(nm) is not None:
                has_tmdb_memo[key] = True
                return True
            if _subtree_has_organized_work(ch["cid"], rem_depth - 1):
                has_tmdb_memo[key] = True
                return True
        has_tmdb_memo[key] = False
        return False

    def _collect_work_unit(
        work_dir: dict[str, str],
        *,
        ctx_kind: str,
        ctx_cat: str,
        wrapper_trail: tuple[str, ...],
        is_single_root: bool = False,
    ) -> Optional[SourceWorkUnit]:
        w_name = work_dir["name"]
        tid = extract_tmdb_id(w_name)
        if tid is None:
            return None, []
        w_cid = work_dir["cid"]
        subdir_cids: list[str] = [w_cid]
        raw_entries: list[tuple[dict[str, Any], tuple[str, ...], bool]] = []
        has_season_subdir = False

        # BFS 遍历作品目录内部所有子目录与文件（P1-5 遇独立嵌套 {tmdb-ID} 子目录立刻截断，防合集目录被压成单部作品洗删）
        nested_tmdb_dirs: list[dict[str, str]] = []
        stack: list[tuple[str, tuple[str, ...], bool]] = [(w_cid, (), False)]
        while stack:
            cur_c, rel_parts, in_extra = stack.pop()
            for fn_node in child_files.get(cur_c, ()):
                raw_entries.append((fn_node, rel_parts, in_extra))
            for sd in child_dirs.get(cur_c, ()):
                sd_cid = sd["cid"]
                sd_name = sd["name"]
                sd_tid = extract_tmdb_id(sd_name)
                if sd_tid is not None and sd_tid != tid:
                    nested_tmdb_dirs.append(sd)
                    continue
                subdir_cids.append(sd_cid)
                sd_low = sd_name.strip().lower()
                if not in_extra and parse_season_dir_name(sd_name) is not None:
                    has_season_subdir = True
                sd_extra = in_extra or (sd_low in EXTRA_DIR_NAMES)
                stack.append((sd_cid, (*rel_parts, sd_name), sd_extra))

        # 判别作品类型（movie / concert / tv）
        eff_kind = ctx_kind
        eff_cat = ctx_cat
        if is_single_root and single_kind_override in ("movie", "concert", "tv"):
            eff_kind = single_kind_override
        if is_single_root and single_cat_override and single_cat_override.upper() in SERIES_CAT_SET:
            eff_cat = single_cat_override.upper()

        if eff_kind == "concert":
            media_kind = "concert"
        elif eff_kind == "tv" or eff_cat in SERIES_CAT_SET or has_season_subdir:
            media_kind = "tv"
        elif eff_kind == "movie":
            media_kind = "movie"
        else:
            # 无祖先上下文且无季目录时，按视频名季集特征判定
            vid_names = [
                str(f.get("name") or "")
                for f, _, in_ex in raw_entries
                if not in_ex
                and os.path.splitext(str(f.get("name") or ""))[1].lower() in VIDEO_EXTS
                and not is_extra(str(f.get("name") or ""))
            ]
            has_tv_sig = any(has_strong_tv_episode_signal(vn) for vn in vid_names)
            media_kind = "tv" if has_tv_sig else "movie"

        if media_kind == "tv":
            if eff_cat not in SERIES_CAT_SET:
                eff_cat = "OTS"
        else:
            eff_cat = ""

        videos: list[SourceFileEntry] = []
        subtitles: list[SourceFileEntry] = []
        extras: list[SourceFileEntry] = []
        others: list[SourceFileEntry] = []

        for fnode, rel_parts, in_extra in raw_entries:
            fname = str(fnode.get("name") or "")
            ext = os.path.splitext(fname)[1].lower()
            rel_s = "/".join((*rel_parts, fname))
            is_vid = ext in VIDEO_EXTS
            is_sub = ext in SUB_EXTS

            if in_extra or (is_vid and is_extra(fname)):
                fkind = "extra"
            elif is_vid:
                fkind = "video"
            elif is_sub:
                fkind = "subtitle"
            else:
                fkind = "other"

            s_num: Optional[int] = None
            s_dir_nm = ""
            qdir = ""
            has_exp_qdir = False
            eps_t: tuple[int, ...] = ()

            if media_kind == "tv" and fkind in ("video", "subtitle"):
                for part in rel_parts:
                    sn = parse_season_dir_name(part)
                    if sn is not None:
                        s_num = sn
                        s_dir_nm = part
                    qn = normalize_qdir_name(part)
                    if qn:
                        qdir = qn
                        has_exp_qdir = True
                if fkind == "video":
                    ep_s, ep_list = parse_episodes(fname)
                    if s_num is None:
                        s_num = int(ep_s) if ep_s is not None else 1
                    if not s_dir_nm:
                        s_dir_nm = f"S{s_num:02d}"
                    if not qdir:
                        _, qdir = detect_quality(fname)
                    eps_t = tuple(sorted(set(int(e) for e in (ep_list or ()))))
                elif s_num is not None and not s_dir_nm:
                    s_dir_nm = f"S{s_num:02d}"

            fpath = str(fnode.get("path") or "")
            entry = SourceFileEntry(
                fid=str(fnode.get("fid") or ""),
                parent_cid=str(fnode.get("pid") or ""),
                name=fname,
                size=int(fnode.get("size") or 0),
                sha1=str(fnode.get("sha1") or "").strip().upper(),
                pickcode=str(fnode.get("pickcode") or "").strip(),
                mtime=int(fnode.get("mtime") or 0),
                cloud_path="/" + fpath.strip("/") if fpath else fname,
                rel_to_work=rel_s,
                kind=fkind,
                season_num=s_num,
                season_dir_name=s_dir_nm,
                qdir=qdir,
                has_explicit_qdir=has_exp_qdir,
                eps=eps_t,
            )
            if fkind == "video":
                videos.append(entry)
            elif fkind == "subtitle":
                subtitles.append(entry)
            elif fkind == "extra":
                extras.append(entry)
            else:
                others.append(entry)

        wpath = work_dir["path"]
        unit_obj = SourceWorkUnit(
            work_cid=w_cid,
            parent_cid=work_dir["pid"],
            folder_name=w_name,
            cloud_path="/" + wpath.strip("/") if wpath else w_name,
            tmdb_id=tid,
            media_kind=media_kind,
            series_cat=eff_cat,
            wrapper_trail=wrapper_trail,
            videos=videos,
            subtitles=subtitles,
            extras=extras,
            others=others,
            subdir_cids=subdir_cids,
        )
        return unit_obj, nested_tmdb_dirs

    works: list[SourceWorkUnit] = []
    skipped: list[dict[str, Any]] = []
    detected_wrappers: list[str] = []
    wrapper_cids: set[str] = set()
    category_cids: set[str] = set()

    # 从祖先链推导进入 scan_cid 时的默认上下文（如右键点击 剧集/CHN 或 单部作品 目录）
    init_kind = ""
    init_cat = ""
    scan_node = dirs_by_cid.get(scan_cid)
    scan_name = scan_node["name"] if scan_node else (scan_path.rstrip("/").rsplit("/", 1)[-1] if "/" in scan_path else "")

    anc_names = [str(n or "").strip() for c, n in (ancestors or []) if str(c) != "0" and str(n or "").strip()]
    # 检查祖先链（不含自身）
    for anm in anc_names[:-1] if anc_names and anc_names[-1] == scan_name else anc_names:
        role = _match_root_role(anm, movie_nm, concert_nm, series_nm)
        if role:
            init_kind = role
            if role != "tv":
                init_cat = ""
        elif anm.upper() in SERIES_CAT_SET and init_kind in ("", "tv"):
            init_kind = "tv"
            init_cat = anm.upper()

    def _emit_work_and_nested(
        work_dir: dict[str, str],
        *,
        ctx_kind: str,
        ctx_cat: str,
        wrapper_trail: tuple[str, ...],
        is_single_root: bool = False,
    ) -> None:
        unit, nested_dirs = _collect_work_unit(
            work_dir,
            ctx_kind=ctx_kind,
            ctx_cat=ctx_cat,
            wrapper_trail=wrapper_trail,
            is_single_root=is_single_root,
        )
        if unit is not None:
            if unit.videos:
                works.append(unit)
            elif not nested_dirs:
                skipped.append({
                    "cid": unit.work_cid,
                    "name": unit.folder_name,
                    "path": unit.cloud_path,
                    "kind": "empty_work",
                    "reason": "作品目录下无正片视频文件，已跳过",
                })
        # 嵌套合集子目录作为独立作品继续采集（不再并入外层目录误洗）
        for nd in nested_dirs:
            _emit_work_and_nested(
                nd,
                ctx_kind=ctx_kind,
                ctx_cat=ctx_cat,
                wrapper_trail=(*wrapper_trail, work_dir["name"]),
                is_single_root=False,
            )

    # 入口情况 1：用户直接右键了单个 `{tmdb-ID}` 作品目录
    if scan_node is not None and extract_tmdb_id(scan_node["name"]) is not None:
        _emit_work_and_nested(
            scan_node,
            ctx_kind=init_kind,
            ctx_cat=init_cat,
            wrapper_trail=(),
            is_single_root=True,
        )
        return SourceDiscoveryResult(
            scan_cid=scan_cid,
            scan_path=scan_path,
            entry_kind="single_work" if len(works) <= 1 else "mixed",
            works=works,
            skipped=skipped,
        )

    # 入口情况 2：检查 scan_cid 自身是否为大类或剧集单分类
    root_role = _match_root_role(scan_name, movie_nm, concert_nm, series_nm)
    entry_kind = "mixed"
    if root_role:
        init_kind = root_role
        init_cat = ""
        entry_kind = "series" if root_role == "tv" else root_role
    elif scan_name.upper() in SERIES_CAT_SET and init_kind in ("", "tv"):
        init_kind = "tv"
        init_cat = scan_name.upper()
        entry_kind = "series_cat"

    def _walk(cur_cid: str, depth: int, ctx_kind: str, ctx_cat: str, trail: tuple[str, ...]) -> None:
        # 容器级散落文件一律安全跳过
        for lf in child_files.get(cur_cid, ()):
            lfn = str(lf.get("name") or "")
            ext = os.path.splitext(lfn)[1].lower()
            if ext in VIDEO_EXTS or ext in SUB_EXTS:
                lfp = str(lf.get("path") or "")
                skipped.append({
                    "cid": str(lf.get("fid") or ""),
                    "name": lfn,
                    "path": "/" + lfp.strip("/") if lfp else lfn,
                    "kind": "loose_file",
                    "reason": "位于容器目录的散落文件（未归入 {tmdb-ID} 作品目录），已安全跳过",
                })

        for d in child_dirs.get(cur_cid, ()):
            dcid = d["cid"]
            dname = d["name"].strip()
            dpath = "/" + d["path"].strip("/") if d["path"] else dname

            if not dname or dname in SKIP_DIR_NAMES or dname.startswith("."):
                skipped.append({
                    "cid": dcid,
                    "name": dname or d["name"],
                    "path": dpath,
                    "kind": "protected_skip",
                    "reason": "整理隔离/隐藏目录，不参与合并入库",
                })
                continue

            # 1) 命中 {tmdb-ID} 作品目录 -> 直接采集（若内含独立 {tmdb-ID} 合集子目录则自动拆分）
            if extract_tmdb_id(dname) is not None:
                _emit_work_and_nested(d, ctx_kind=ctx_kind, ctx_cat=ctx_cat, wrapper_trail=trail)
                continue

            # 2) 命中大类目录（电影 / 演唱会 / 剧集）
            role = _match_root_role(dname, movie_nm, concert_nm, series_nm)
            if role:
                category_cids.add(dcid)
                _walk(dcid, depth + 1, role, "", (*trail, dname))
                continue

            # 3) 命中 10 大剧集分类目录（ANI / DOC / SHOW / CHN / HKG / TWN / JPN / KOR / ENG / OTS）
            if dname.upper() in SERIES_CAT_SET and ctx_kind in ("", "tv"):
                category_cids.add(dcid)
                _walk(dcid, depth + 1, "tv", dname.upper(), (*trail, dname))
                continue

            # 4) 内容驱动穿透：任意自定义批次包装目录（如 batch-series-01），只要子树内存在 {tmdb-ID} 作品即自动展开
            if depth < _MAX_WRAPPER_DEPTH and _subtree_has_organized_work(dcid, _MAX_WRAPPER_DEPTH - depth):
                wrapper_cids.add(dcid)
                rel_wrap = "/".join((*trail, dname)) if trail else dname
                detected_wrappers.append(rel_wrap)
                _walk(dcid, depth + 1, ctx_kind, ctx_cat, (*trail, dname))
                continue

            # 5) 其余非标准/未整理目录 -> 安全跳过
            skipped.append({
                "cid": dcid,
                "name": dname,
                "path": dpath,
                "kind": "nonstandard_dir",
                "reason": "非已整理目录（未包含 {tmdb-ID} 作品或标准分类结构），已安全跳过",
            })

    _walk(scan_cid, 0, init_kind, init_cat, ())

    return SourceDiscoveryResult(
        scan_cid=scan_cid,
        scan_path=scan_path,
        entry_kind=entry_kind,
        works=works,
        skipped=skipped,
        detected_wrappers=detected_wrappers,
        wrapper_cids=wrapper_cids,
        category_cids=category_cids,
    )


# ============================================================ 合并目标路由与智能默认推导


def list_enabled_mapping_infos(cfg: HubConfig) -> list[dict[str, Any]]:
    """读取全部已启用 Emby 映射的元数据、云端根 CID 与本地索引基线状态。"""
    out: list[dict[str, Any]] = []
    conn = connect(cfg.db_path, readonly=True) if cfg.db_path.is_file() else None
    try:
        for m in cfg.mappings:
            if not m.enabled:
                continue
            db_m = load_mapping_row(conn, m.name) if conn is not None else None
            meta = peek_tree_cache_meta(cfg, m.name)
            cloud_cid = ""
            if db_m is not None and db_m.cloud_cid:
                cloud_cid = str(db_m.cloud_cid)
            elif meta and meta.get("scan_cid"):
                cloud_cid = str(meta["scan_cid"])
            elif str(m.cloud or "").strip().isdigit():
                cloud_cid = str(m.cloud).strip()

            file_count = 0
            dir_count = 0
            has_baseline = False
            if conn is not None and db_m is not None:
                try:
                    file_count = int(
                        conn.execute("SELECT COUNT(*) FROM master_files WHERE mapping_id = ?", (db_m.id,)).fetchone()[0]
                    )
                    dir_count = int(
                        conn.execute("SELECT COUNT(*) FROM master_dirs WHERE mapping_id = ?", (db_m.id,)).fetchone()[0]
                    )
                    has_baseline = bool(file_count > 0 or dir_count > 0 or (meta and meta.get("scan_cid")))
                except Exception:
                    has_baseline = bool(meta and meta.get("scan_cid"))
            else:
                has_baseline = bool(meta and meta.get("scan_cid"))

            out.append({
                "name": m.name,
                "label": m.label or m.name,
                "group": m.effective_group,
                "cloud": m.cloud,
                "cloud_cid": cloud_cid,
                "local_root": str(m.local_root),
                "emby_root": m.emby_root or str(m.local_root),
                "db_id": db_m.id if db_m is not None else None,
                "has_baseline": has_baseline,
                "file_count": file_count,
                "dir_count": dir_count,
                "last_ok_at": db_m.last_ok_at if db_m is not None else None,
            })
    finally:
        if conn is not None:
            conn.close()
    return out


def _auto_derive_emby_routes(enabled_infos: list[dict[str, Any]]) -> dict[str, Any]:
    """根据已启用 Emby 映射列表智能自动推导默认路由（D2=B 自动纳入 series_best / #Best）。"""
    movie_maps = [x for x in enabled_infos if x["group"] == "movies"]
    series_maps = [x for x in enabled_infos if x["group"] == "series"]

    # 电影：优先挑名称/路径含 new / incoming / in 的映射作为写入目标，全部 movies 映射参与比对洗删
    movie_target = ""
    for m in movie_maps:
        nm_l = m["name"].lower()
        cl_l = str(m["cloud"] or "").lower()
        if any(tok in nm_l or cl_l.endswith("/" + tok) for tok in ("new", "incoming", "movies_new", "movie_new")):
            movie_target = m["name"]
            break
    if not movie_target and movie_maps:
        movie_target = movie_maps[0]["name"]
    movie_compare = [m["name"] for m in movie_maps]
    if movie_target and movie_target in movie_compare:
        movie_compare = [movie_target] + [x for x in movie_compare if x != movie_target]

    # 演唱会：名称或云端路径含 concert
    concert_maps = [
        x for x in enabled_infos
        if "concert" in x["name"].lower() or "concert" in str(x["cloud"] or "").lower()
    ]
    concert_target = concert_maps[0]["name"] if concert_maps else ""
    concert_compare = [m["name"] for m in concert_maps]

    # 剧集：自动按后缀或云端路径末级匹配 10 大分类；D2=B 自动将 series_best/#Best 纳入额外跨库比对洗删列表
    series_targets: dict[str, str] = {}
    used_series: set[str] = set()
    for cat in SERIES_CATS:
        cat_l = cat.lower()
        hit = ""
        for m in series_maps:
            nm_l = m["name"].lower()
            tail = str(m["cloud"] or "").rstrip("/").rsplit("/", 1)[-1].upper()
            if nm_l == cat_l or nm_l.endswith("_" + cat_l) or nm_l.endswith("-" + cat_l) or tail == cat:
                hit = m["name"]
                break
        if hit:
            series_targets[cat] = hit
            used_series.add(hit)

    series_default = ""
    if not series_targets and len(series_maps) == 1:
        series_default = series_maps[0]["name"]
        used_series.add(series_default)

    series_extra: list[str] = []
    for m in series_maps:
        if m["name"] in used_series:
            continue
        nm_l = m["name"].lower()
        tail_l = str(m["cloud"] or "").rstrip("/").rsplit("/", 1)[-1].lower()
        if "best" in nm_l or tail_l in ("#best", "best"):
            series_extra.append(m["name"])

    return {
        "movie_target_mapping": movie_target,
        "movie_compare_mappings": movie_compare,
        "concert_target_mapping": concert_target,
        "concert_compare_mappings": concert_compare,
        "series_target_mappings": series_targets,
        "series_default_mapping": series_default,
        "series_compare_extra_mappings": series_extra,
    }


def resolve_effective_merge_config(
    cfg: HubConfig,
    overrides: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """
    合并「自动智能推导 + config.json 已保存 tidy.merge + 单次任务覆盖」，返回完整可用路由配置。
    """
    enabled_infos = list_enabled_mapping_infos(cfg)
    enabled_names = {x["name"] for x in enabled_infos}
    auto = _auto_derive_emby_routes(enabled_infos)
    mg = cfg.tidy.merge
    ov = dict(overrides or {})

    if mg.configured:
        movie_target = mg.movie_target_mapping if mg.movie_target_mapping in enabled_names else ""
        movie_compare = [x for x in mg.movie_compare_mappings if x in enabled_names]
        concert_target = mg.concert_target_mapping if mg.concert_target_mapping in enabled_names else ""
        concert_compare = [x for x in mg.concert_compare_mappings if x in enabled_names]
        series_targets = {k: v for k, v in mg.series_target_dict().items() if k in SERIES_CAT_SET and v in enabled_names}
        series_default = mg.series_default_mapping if mg.series_default_mapping in enabled_names else ""
        series_extra = [x for x in mg.series_compare_extra_mappings if x in enabled_names]
        eff_mode = mg.default_mode
    else:
        movie_target = auto["movie_target_mapping"]
        movie_compare = list(auto["movie_compare_mappings"])
        concert_target = auto["concert_target_mapping"]
        concert_compare = list(auto["concert_compare_mappings"])
        series_targets = dict(auto["series_target_mappings"])
        series_default = auto["series_default_mapping"]
        series_extra = list(auto["series_compare_extra_mappings"])
        eff_mode = "emby" if enabled_infos else "folder"

    # 若无任何启用 Emby 映射，自动切回 folder 模式
    if not enabled_infos:
        eff_mode = "folder"

    # 应用单次覆盖
    if ov.get("mode") in ("emby", "folder"):
        eff_mode = str(ov["mode"])
    if "movie_target_mapping" in ov:
        v = str(ov.get("movie_target_mapping") or "").strip()
        movie_target = v if v in enabled_names else ""
    if "movie_compare_mappings" in ov and isinstance(ov["movie_compare_mappings"], (list, tuple)):
        movie_compare = [str(x).strip() for x in ov["movie_compare_mappings"] if str(x).strip() in enabled_names]
    if "concert_target_mapping" in ov:
        v = str(ov.get("concert_target_mapping") or "").strip()
        concert_target = v if v in enabled_names else ""
    if "concert_compare_mappings" in ov and isinstance(ov["concert_compare_mappings"], (list, tuple)):
        concert_compare = [str(x).strip() for x in ov["concert_compare_mappings"] if str(x).strip() in enabled_names]
    if "series_target_mappings" in ov and isinstance(ov["series_target_mappings"], Mapping):
        series_targets = {
            str(k).strip().upper(): str(v).strip()
            for k, v in ov["series_target_mappings"].items()
            if str(k).strip().upper() in SERIES_CAT_SET and str(v).strip() in enabled_names
        }
    if "series_default_mapping" in ov:
        v = str(ov.get("series_default_mapping") or "").strip()
        series_default = v if v in enabled_names else ""
    if "series_compare_extra_mappings" in ov and isinstance(ov["series_compare_extra_mappings"], (list, tuple)):
        series_extra = [
            str(x).strip() for x in ov["series_compare_extra_mappings"] if str(x).strip() in enabled_names
        ]

    # 保证写入目标一定在比对列表内（去重保序）
    if movie_target and movie_target not in movie_compare:
        movie_compare = [movie_target] + movie_compare
    else:
        movie_compare = list(dict.fromkeys(movie_compare))
    if concert_target and concert_target not in concert_compare:
        concert_compare = [concert_target] + concert_compare
    else:
        concert_compare = list(dict.fromkeys(concert_compare))
    series_extra = list(dict.fromkeys(series_extra))

    custom_cid = str(ov.get("custom_folder_cid") if "custom_folder_cid" in ov else mg.custom_folder_cid or "").strip()
    custom_path = str(ov.get("custom_folder_path") if "custom_folder_path" in ov else mg.custom_folder_path or "").strip()

    coexist_policy = str(ov.get("coexist_policy") or mg.coexist_policy or "target").strip().lower()
    if coexist_policy not in ("target", "existing"):
        coexist_policy = "target"
    source_loser_action = str(ov.get("source_loser_action") or mg.source_loser_action or "trash").strip().lower()
    if source_loser_action not in ("trash", "skip"):
        source_loser_action = "trash"
    emby_prune_mode = str(ov.get("emby_delete_prune_mode") or mg.emby_delete_prune_mode or "delayed").strip().lower()
    if emby_prune_mode not in ("delayed", "immediate"):
        emby_prune_mode = "delayed"

    def _b(k: str, default: bool) -> bool:
        return bool(ov[k]) if k in ov and ov[k] is not None else default

    return {
        "configured": bool(mg.configured),
        "mode": eff_mode,
        "default_mode": eff_mode,
        "has_emby_mappings": bool(enabled_infos),
        "movie_target_mapping": movie_target,
        "movie_compare_mappings": movie_compare,
        "concert_target_mapping": concert_target,
        "concert_compare_mappings": concert_compare,
        "series_target_mappings": series_targets,
        "series_default_mapping": series_default,
        "series_compare_extra_mappings": series_extra,
        "custom_folder_cid": custom_cid,
        "custom_folder_path": custom_path,
        "coexist_policy": coexist_policy,
        "source_loser_action": source_loser_action,
        "clean_empty_source_dirs": _b("clean_empty_source_dirs", mg.clean_empty_source_dirs),
        "keep_source_category_dirs": _b("keep_source_category_dirs", mg.keep_source_category_dirs),
        "wash_versions": _b("wash_versions", mg.wash_versions),
        "hdr_wash_1080_web": _b("hdr_wash_1080_web", mg.hdr_wash_1080_web),
        "sink_metadb": _b("sink_metadb", mg.sink_metadb),
        "emby_delete_prune_mode": emby_prune_mode,
        "available_mappings": enabled_infos,
        "auto_derived": auto,
        "series_cats": list(SERIES_CATS),
    }


def collect_involved_emby_mappings(eff_cfg: Mapping[str, Any]) -> list[str]:
    """收集当前 Emby 合并路由涉及的所有映射名称（去重保序）。"""
    out: list[str] = []
    for key in ("movie_target_mapping", "concert_target_mapping", "series_default_mapping"):
        v = str(eff_cfg.get(key) or "").strip()
        if v and v not in out:
            out.append(v)
    for key in ("movie_compare_mappings", "concert_compare_mappings", "series_compare_extra_mappings"):
        for v in (eff_cfg.get(key) or []):
            s = str(v or "").strip()
            if s and s not in out:
                out.append(s)
    for v in (eff_cfg.get("series_target_mappings") or {}).values():
        s = str(v or "").strip()
        if s and s not in out:
            out.append(s)
    return out


# ============================================================ 安全作用域与防环护栏


def _load_scopes_safe(cfg: HubConfig) -> list[MappingScopeInfo]:
    if cfg.db_path.is_file():
        conn = connect(cfg.db_path, readonly=True)
        try:
            return load_mapping_scopes(conn, cfg)
        finally:
            conn.close()
    return load_mapping_scopes(None, cfg)


def inspect_merge_scope(
    cfg: HubConfig,
    scan_cid: str,
    *,
    scan_ancestors: list[tuple[str, str]],
    eff_cfg: Mapping[str, Any],
    custom_target_ancestors: Optional[list[tuple[str, str]]] = None,
) -> dict[str, Any]:
    """
    合并入库安全作用域与防环预检：
      - 禁止合并根目录 (cid=0)；
      - 禁止合并受保护的 Emby 映射根或其祖先目录；
      - Emby 模式下禁止源目录位于任何参与合并/比对的 Emby 映射内部（防自己合并自己、自己洗自己）；
      - 自定义文件夹模式下禁止源目录与目标文件夹相同或互为父子目录。
    """
    cid = validate_tidy_cid(scan_cid, field="scan_cid")
    scan_nodes = [{"cid": str(c), "name": str(n)} for c, n in scan_ancestors if str(c) != "0" and str(n)]
    scan_path = "/" + "/".join(n["name"] for n in scan_nodes) if scan_nodes else f"cid:{cid}"
    scan_anc_cids = {str(c) for c, _ in scan_ancestors if str(c) != "0"} | {cid}

    scopes = _load_scopes_safe(cfg)
    dir_scope = resolve_dir_scope(scopes, cfg, cid, scan_nodes)
    prot_reason = check_protected_node(
        scopes,
        cid=cid,
        full_path=scan_path if scan_path.startswith("/") else "",
        is_dir=True,
    )

    blockers: list[str] = []
    warnings: list[str] = []

    if prot_reason:
        blockers.append(f"{prot_reason}，禁止直接将其作为合并源目录")

    mode = str(eff_cfg.get("mode") or "emby")
    if mode == "emby":
        involved = set(collect_involved_emby_mappings(eff_cfg))
        avail_by_name = {x["name"]: x for x in (eff_cfg.get("available_mappings") or [])}
        if not avail_by_name:
            blockers.append("当前未启用任何 Emby 映射，请切换为「自定义 115 文件夹」模式")
        elif not involved:
            blockers.append("当前尚未指定任何 Emby 目标映射，请至少选择一个电影、演唱会或剧集映射")

        # 源目录不得位于参与合并/比对的 Emby 映射内，也不得是其祖先
        src_mp = str(dir_scope.get("mapping") or "")
        if dir_scope.get("controlled") and src_mp in involved:
            blockers.append(f"源目录位于参与合并/洗版的 Emby 映射「{src_mp}」内部，禁止自合并")
        for mname in sorted(involved):
            info = avail_by_name.get(mname)
            if not info:
                continue
            mcid = str(info.get("cloud_cid") or "").strip()
            raw_cloud_s = str(info.get("cloud") or "").strip()
            if not mcid and raw_cloud_s.isdigit():
                mcid = raw_cloud_s
            if mcid and (mcid == cid or mcid in scan_anc_cids):
                blockers.append(f"源目录与 Emby 映射「{mname}」存在祖先包含关系，禁止合并")
            if raw_cloud_s and not raw_cloud_s.isdigit():
                m_cloud = "/" + raw_cloud_s.strip("/")
                if m_cloud != "/" and (m_cloud == scan_path or m_cloud.startswith(scan_path.rstrip("/") + "/")):
                    blockers.append(f"源目录是 Emby 映射「{mname}」({m_cloud}) 的上级目录，禁止合并")

        # 检查受涉及映射是否有本地基线索引
        no_base = [
            mname for mname in sorted(involved)
            if mname in avail_by_name and not avail_by_name[mname].get("has_baseline")
        ]
        if no_base:
            warnings.append(
                f"以下 Emby 映射尚未建立本地索引基线：{', '.join(no_base)}（建议先在「映射管理」同步一次；否则将按 0 旧文件对待或仅走云端探测）"
            )
    else:
        tcid_raw = str(eff_cfg.get("custom_folder_cid") or "").strip()
        if not tcid_raw:
            blockers.append("自定义文件夹模式尚未选择目标 115 目录")
        else:
            tcid = validate_tidy_cid(tcid_raw, field="custom_folder_cid")
            if tcid == cid:
                blockers.append("源目录与目标 115 文件夹不能为同一目录")
            if custom_target_ancestors is not None:
                tgt_anc_cids = {str(c) for c, _ in custom_target_ancestors if str(c) != "0"} | {tcid}
                if cid in tgt_anc_cids:
                    blockers.append("目标 115 文件夹位于源目录内部（父子包含），禁止合并以防死循环")
                if tcid in scan_anc_cids:
                    blockers.append("源目录位于目标 115 文件夹内部，禁止向上回并（如需原地整理请使用媒体智能整理）")

    return {
        "scan": {
            "cid": cid,
            "path": scan_path,
            "mapping": str(dir_scope.get("mapping") or ""),
            "label": str(dir_scope.get("label") or ""),
            "controlled": bool(dir_scope.get("controlled")),
        },
        "mode": mode,
        "blockers": blockers,
        "warnings": warnings,
    }


__all__ = [
    "SERIES_CATS",
    "SERIES_CAT_SET",
    "SourceFileEntry",
    "SourceWorkUnit",
    "SourceDiscoveryResult",
    "extract_tmdb_id",
    "parse_season_dir_name",
    "normalize_qdir_name",
    "discover_organized_works",
    "list_enabled_mapping_infos",
    "resolve_effective_merge_config",
    "collect_involved_emby_mappings",
    "inspect_merge_scope",
]
