# -*- coding: utf-8 -*-
"""
通用混排发现与无损整理规划引擎（完全与 GD / 115 目录结构解耦，仅作用于当前/指定目录）。

核心特性：
  - 单次 O(N) 目录树发现（彻底消除网盘挂载平方级遍历）
  - L0 SHA-1 (--sha1) + 默认开启 L0.5 (filename, file_size) 零哈希精确匹配（带冲突与合理性自检）
  - 并发单元分析与单单元异常隔离（单个单元异常绝不中断整轮任务）
  - 并发预计算剧集季号/播出日期/动漫绝对集号（限定 ANI，支持季内偏移）
  - Emby 多段电影自动堆叠命名 (-part1/-part2)，默认不破坏原文件名年份证据
  - 执行、目录锁、ops.jsonl 回滚日志与延后回写统一交由 core/executor.py 原子调度
"""

import fnmatch
import os
import re
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Any, Optional

from .config import TidyConfig
from .mediafs import MediaFS, Sha1Provider
from .plan_io import (
    LOCK_FILENAME,
    NullLock,
    normalize_movie_multipart_filenames,
    save_preview_plan,
    unique_dest_path,
)


class TidyCancelledError(RuntimeError):
    """用户主动取消整理预览或执行任务。"""
from .parser import (
    ARCHIVE_EXTS,
    CN_EP_RE,
    CN_SEASON_RE,
    DISC_DIRS,
    DISC_EXTS,
    DOUBAN_ID_DIR_RE,
    EXTRA_DIR_RE,
    IMDB_ID_RE,
    INTERNAL_DIR_RE,
    MOVIE_PART_RE,
    MOVIE_SAMPLE_RE,
    PROTECT_EXTS,
    SEASON_EP_RE,
    SEASON_RANGE_RE,
    SEASON_RE,
    SPECIAL_DIR_RE,
    SUB_EXTS,
    TMDB_ID_DIR_RE,
    TVDB_ID_DIR_RE,
    VIDEO_EXTS,
    align_movie_filename_year,
    build_queries,
    cn2int,
    detect_platform_hints,
    detect_quality,
    has_resolution,
    has_strong_tv_episode_signal,
    human_size,
    is_extra,
    match_sidecar,
    merge_queries_with_dir_year,
    norm,
    normalize_series_ep_filename,
    parse_air_date,
    parse_episodes,
    parse_release,
    read_nfo_ids,
    safe_name,
    strip_chinese_keep_english,
    title_sim,
)
from .resolver import (
    MediaResolver,
    ResolvedMedia,
    VALID_SERIES_CATS,
    _normalize_countries,
    classify_series_category_from_local,
    classify_series_category_from_tmdb,
    detect_is_concert,
)
from .wash import decide_movie_wash, decide_series_season_wash

UNMATCHED_DIR = "_unmatched"
REVIEW_DIR = "_review"
EXTRAS_DIR = "extras"
JUNK_MAX_SIZE = 50 * 1024 * 1024  # 仅 --clean-junk 时清理 <50MB 的 NFO/垃圾小图/sample


def _file_size(p: str, fs: Any = None) -> int:
    return fs.getsize(p)


def _is_excluded(name: str, exclude_patterns: list[str], include_unmatched: bool = False) -> bool:
    if name in (REVIEW_DIR, "tidy_reports", LOCK_FILENAME) or name.startswith("."):
        return True
    if name == UNMATCHED_DIR and not include_unmatched:
        return True
    low = name.lower()
    for pat in (exclude_patterns or []):
        if fnmatch.fnmatch(low, pat.lower()):
            return True
    return False


def _extract_season_from_rel_dirs(rel: str) -> Optional[int]:
    """从相对路径各级目录中由深到浅提取季号，识别 Specials->S00 并跳过 S01-S10 季范围。"""
    parts = rel.replace("\\", "/").split("/")[:-1]
    for part in reversed(parts):
        ps = part.strip()
        if not ps:
            continue
        if SPECIAL_DIR_RE.match(ps):
            return 0
        cleaned = SEASON_RANGE_RE.sub(" ", ps)
        m = SEASON_RE.search(cleaned)
        if m:
            g = [x for x in m.groups() if x]
            if g:
                return int(g[0])
        m_cn = CN_SEASON_RE.search(ps)
        if m_cn:
            return cn2int(m_cn.group(1))
    return None


def _primary_title_key(fn: str) -> str:
    info = parse_release(fn)
    if info["en"]:
        return norm(info["en"])
    if info["cn"]:
        return norm(info["cn"])
    if info.get("native"):
        return norm(info["native"][0][0])
    return ""


# ============================== 1. 单次 O(N) 通用混合目录发现 ==============================
def _group_loose_files(
    cur_dir: str, direct_files: list[tuple[str, str]], fs: Any = None
) -> list[dict[str, Any]]:
    """把容器目录直接散落的裸视频分组：带季集号的归为 TV 散落簇，其余按 CD/Part 分段归为 Movie 单元。"""
    vids, subs = [], []
    for fn, fp in direct_files:
        ext = os.path.splitext(fn)[1].lower()
        if ext in VIDEO_EXTS and not is_extra(fn):
            vids.append((fp, fn, _file_size(fp, fs)))
        elif ext in SUB_EXTS:
            subs.append((fp, fn, _file_size(fp, fs)))
    if not vids:
        return []

    tv_buckets: dict[str, list] = defaultdict(list)
    movie_buckets: dict[str, list] = defaultdict(list)

    for vp, fn, sz in vids:
        if has_strong_tv_episode_signal(fn):
            key = _primary_title_key(fn) or norm(fn) or fn.lower()
            tv_buckets[key].append((vp, fn, sz))
        else:
            stem = os.path.splitext(fn)[0]
            base = MOVIE_PART_RE.sub("", stem)
            key = norm(base) or stem.lower()
            movie_buckets[key].append((vp, fn, sz))

    units = []
    all_vpaths = [vp for vp, _, _ in vids]
    sub_owner = {sp: match_sidecar(sp, all_vpaths) for sp, _, _ in subs}

    for _, vlist in sorted(tv_buckets.items()):
        vset = {vp for vp, _, _ in vlist}
        matched_subs = [s for s in subs if sub_owner.get(s[0]) in vset]
        units.append({
            "kind": "loose",
            "hint_type": "tv",
            "path": cur_dir,
            "files": vlist + matched_subs,
        })
    for _, vlist in sorted(movie_buckets.items()):
        vset = {vp for vp, _, _ in vlist}
        matched_subs = [s for s in subs if sub_owner.get(s[0]) in vset]
        units.append({
            "kind": "loose",
            "hint_type": "movie",
            "path": cur_dir,
            "files": vlist + matched_subs,
        })
    return units


def discover_media_units(
    root_dir: str,
    exclude_patterns: list[str] = (),
    include_unmatched: bool = False,
    fs: Any = None,
) -> list[dict[str, Any]]:
    """
    单次 O(N) 遍历构建内存目录树并自底向上标记“子树含视频”，
    彻底消除大型网盘剧集树上的平方级 os.walk IO 放大。
    """
    abs_root = os.path.abspath(root_dir)
    tree_dirs: dict[str, list[tuple[str, str]]] = {}
    tree_files: dict[str, list[tuple[str, str]]] = {}
    has_video_tree: dict[str, bool] = {}

    # 1. 单次 topdown 遍历，过滤排除目录并记录每层目录/文件
    visit_order: list[str] = []
    for dp, dnames, fnames in fs.walk(abs_root):
        kept_dirs = []
        for d in sorted(dnames):
            if not _is_excluded(d, exclude_patterns, include_unmatched):
                kept_dirs.append(d)
        dnames[:] = kept_dirs  # 原地裁剪子树
        tree_dirs[dp] = [(d, os.path.join(dp, d)) for d in kept_dirs]
        kept_files = []
        direct_has_vid = False
        for f in sorted(fnames):
            if _is_excluded(f, exclude_patterns, include_unmatched):
                continue
            fp = os.path.join(dp, f)
            kept_files.append((f, fp))
            if not direct_has_vid and os.path.splitext(f)[1].lower() in VIDEO_EXTS:
                direct_has_vid = True
        tree_files[dp] = kept_files
        has_video_tree[dp] = direct_has_vid
        visit_order.append(dp)

    # 2. 自底向上传播 has_video_tree（O(N)）
    for dp in reversed(visit_order):
        if not has_video_tree[dp]:
            has_video_tree[dp] = any(has_video_tree.get(cp, False) for _, cp in tree_dirs.get(dp, ()))

    # 3. 纯内存遍历拆分媒体单元
    units: list[dict[str, Any]] = []

    def _walk_mem(cur: str, is_root: bool):
        dirs = tree_dirs.get(cur, [])
        files = tree_files.get(cur, [])
        base = os.path.basename(cur)
        direct_vids = [e for e, _ in files if os.path.splitext(e)[1].lower() in VIDEO_EXTS and not is_extra(e)]
        has_true_disc = (
            any(e.upper() in DISC_DIRS for e, _ in dirs)
            or any(os.path.splitext(e)[1].lower() in DISC_EXTS for e, _ in files)
        )
        has_archive = any(os.path.splitext(e)[1].lower() in ARCHIVE_EXTS for e, _ in files)
        has_marker = (
            bool(TMDB_ID_DIR_RE.search(base))
            or bool(TVDB_ID_DIR_RE.search(base))
            or bool(DOUBAN_ID_DIR_RE.search(base))
            or any(e.lower() in ("tvshow.nfo", "movie.nfo", "season.nfo", ".plexmatch") for e, _ in files)
        )
        has_real_internal = any(INTERNAL_DIR_RE.match(d.strip()) for d, _ in dirs)
        outer_video_dirs = [
            d for d, dp in dirs
            if not INTERNAL_DIR_RE.match(d.strip()) and has_video_tree.get(dp, False)
        ]

        if not is_root:
            # 仅真原盘(BDMV/ISO/IMG)或“无正片/无子视频目录的纯压缩包目录”按保护单元整体停驻；
            # 含明确正片视频+附带小字幕压缩包的目录照常进入整理，不因压缩包阻断！
            if has_true_disc or has_marker or (has_archive and not direct_vids and not outer_video_dirs):
                units.append({"kind": "dir", "hint_type": None, "path": cur, "files": None})
                return
            if (direct_vids or has_real_internal) and not outer_video_dirs:
                units.append({"kind": "dir", "hint_type": None, "path": cur, "files": None})
                return

        if direct_vids:
            units.extend(_group_loose_files(cur, files, fs=fs))

        for _, dp in dirs:
            _walk_mem(dp, False)

    _walk_mem(abs_root, True)
    return units


def _scan_unit_files(unit: dict[str, Any], fs: Any = None) -> list[tuple[str, str, int]]:
    if unit["kind"] != "dir":
        return list(unit["files"] or [])
    upath = unit["path"]
    out = []
    for dp, _, fs_names in fs.walk(upath):
        for f in fs_names:
            if f.lower() in ("desktop.ini", "thumbs.db", ".ds_store", LOCK_FILENAME):
                continue
            p = os.path.join(dp, f)
            out.append((p, os.path.relpath(p, upath), _file_size(p, fs)))
    return out


def _classify_files(files: list[tuple[str, str, int]], is_tv_hint: bool) -> dict[str, list]:
    c = {"videos": [], "extras": [], "subs": [], "junk": [], "others": [], "protect": [], "nfos": []}
    loose_extra = []
    archives = []
    for p, rel, sz in files:
        ext = os.path.splitext(p)[1].lower()
        parts = rel.replace("\\", "/").split("/")
        in_disc = any(d.upper() in DISC_DIRS for d in parts[:-1])
        in_extra_dir = any(EXTRA_DIR_RE.match(d.strip()) for d in parts[:-1])
        if ext in DISC_EXTS or in_disc:
            c["protect"].append((p, rel, sz))
        elif ext in ARCHIVE_EXTS:
            archives.append((p, rel, sz))
        elif ext in VIDEO_EXTS:
            if in_extra_dir or MOVIE_SAMPLE_RE.search(parts[-1]):
                c["extras"].append((p, rel, sz))
            elif is_extra(rel):
                if is_tv_hint:
                    c["extras"].append((p, rel, sz))
                else:
                    loose_extra.append((p, rel, sz))
            else:
                c["videos"].append((p, rel, sz))
        elif ext in SUB_EXTS:
            c["subs"].append((p, rel, sz))
        elif sz <= JUNK_MAX_SIZE:
            c["junk"].append((p, rel, sz))
            if ext == ".nfo":
                c["nfos"].append(p)
        else:
            c["others"].append((p, rel, sz))

    biggest = max((v[2] for v in c["videos"]), default=0)
    for v in loose_extra:
        if biggest and v[2] < biggest * 0.25:
            c["extras"].append(v)
        else:
            c["videos"].append(v)
    if not is_tv_hint and c["videos"]:
        biggest = max(v[2] for v in c["videos"])
        if biggest >= 2 * 1024 ** 3:
            tiny = [v for v in c["videos"] if v[2] < 300 * 1024 ** 2]
            if tiny:
                c["videos"] = [v for v in c["videos"] if v not in tiny]
                c["extras"].extend(tiny)

    # 若目录含正片视频且无真原盘(BDMV/ISO/IMG)，附带压缩包（多为外挂字幕 .zip/.rar/.7z）归入 others 随作品无损保留，
    # 不再阻断整部剧集/电影的整理；仅在无正片视频（纯压缩包目录）或真原盘目录下保持 protect 跳过保护。
    if archives:
        if c["videos"] and not c["protect"]:
            c["others"].extend(archives)
        else:
            c["protect"].extend(archives)
    return c


def _is_same_movie_multiversion(video_rels: list[str]) -> bool:
    """判断同目录多视频是否为同一部电影的不同画质/压制版本（如 720p + 1080p + 2160p）。"""
    if len(video_rels) < 2:
        return False
    titles = []
    years = set()
    for rel in video_rels:
        fn = os.path.basename(rel)
        if has_strong_tv_episode_signal(fn):
            return False
        info = parse_release(fn)
        t = info["en"] or info["cn"] or (info["native"][0][0] if info.get("native") else "")
        if not t or len(norm(t)) < 2:
            return False
        titles.append(t)
        if info["year"]:
            years.add(info["year"])
    if len(years) > 1:
        return False
    anchor = titles[0]
    return all(title_sim(t, [anchor], is_tv=False) >= 0.90 for t in titles[1:])


def _detect_unit_type(unit: dict, files: list[tuple[str, str, int]], only_mode: Optional[str]) -> str:
    """自动判定单元初判类型：'tv' 或 'movie'。"""
    if only_mode in ("movie", "tv"):
        return only_mode
    if unit.get("hint_type") in ("movie", "tv"):
        return unit["hint_type"]

    video_rels = [rel for p, rel, _ in files if os.path.splitext(p)[1].lower() in VIDEO_EXTS and not is_extra(rel)]
    if not video_rels:
        return "movie"

    for _, rel, _ in files:
        parts = rel.replace("\\", "/").split("/")
        if parts[-1].lower() in ("tvshow.nfo", "season.nfo"):
            return "tv"
        for d in parts[:-1]:
            ds = d.strip()
            if SEASON_RE.fullmatch(ds) or SPECIAL_DIR_RE.fullmatch(ds):
                return "tv"

    base = os.path.basename(unit["path"])
    if SEASON_RE.search(base) or SEASON_RANGE_RE.search(base) or CN_SEASON_RE.search(base) or re.search(r"(?i)complete[ ._-](?:series|seasons?)", base):
        return "tv"

    ep_hits = sum(1 for rel in video_rels if has_strong_tv_episode_signal(os.path.basename(rel)))
    if ep_hits >= 1 and (len(video_rels) == 1 or ep_hits >= len(video_rels) / 2):
        return "tv"

    if _is_same_movie_multiversion(video_rels):
        return "movie"

    if len(video_rels) >= 3:
        non_part = sum(1 for rel in video_rels if not MOVIE_PART_RE.search(os.path.basename(rel)))
        if non_part >= 3:
            return "tv"
    return "movie"


def _split_mixed_tv_videos(videos: list[tuple[str, str, int]]) -> list[list[tuple[str, str, int]]]:
    """保守按片名拆簇：支持模糊合并、防单集名过度拆碎、兼容无集号电影合集拆簇。"""
    if len(videos) <= 1:
        return [videos]

    groups: list[tuple[str, list]] = []
    unnamed = []
    for item in videos:
        fn = os.path.basename(item[0])
        info = parse_release(fn)
        rep = info["en"] or info["cn"] or (info["native"][0][0] if info.get("native") else "")
        key = norm(rep)
        if len(key) < 2:
            unnamed.append(item)
            continue
        matched = False
        for g_rep, g_items in groups:
            if norm(g_rep) == key or title_sim(rep, [g_rep], is_tv=True) >= 0.85:
                g_items.append(item)
                matched = True
                break
        if not matched:
            groups.append((rep, [item]))

    if len(groups) <= 1:
        return [videos]

    tv_sig_cnt = sum(1 for item in videos if has_strong_tv_episode_signal(os.path.basename(item[0])))
    singleton_cnt = sum(1 for _, items in groups if len(items) == 1)
    if len(videos) >= 3 and tv_sig_cnt >= len(videos) / 2 and (singleton_cnt / len(groups)) >= 0.70:
        return [videos]

    out = [items for _, items in sorted(groups, key=lambda x: len(x[1]), reverse=True)]
    if unnamed:
        out[0].extend(unnamed)
    return out


def _split_mixed_movie_videos(videos: list[tuple[str, str, int]]) -> list[list[tuple[str, str, int]]]:
    """电影目录混装多部不同电影（如咒怨白老妇+黑少女）时自动拆簇；同片多画质/分段保持合簇。"""
    if len(videos) <= 1:
        return [videos]
    rels = [v[1] for v in videos]
    if _is_same_movie_multiversion(rels):
        return [videos]
    if all(MOVIE_PART_RE.search(os.path.basename(v[0])) for v in videos):
        return [videos]

    groups: list[tuple[str, Optional[int], list]] = []
    unnamed = []
    for item in videos:
        fn = os.path.basename(item[0])
        base_fn = MOVIE_PART_RE.sub("", os.path.splitext(fn)[0])
        info = parse_release(base_fn)
        rep = info["en"] or info["cn"] or (info["native"][0][0] if info.get("native") else "")
        yr = info.get("year")
        if len(norm(rep)) < 2:
            unnamed.append(item)
            continue
        matched = False
        for g_rep, g_yr, g_items in groups:
            same_yr = (yr is None or g_yr is None or yr == g_yr)
            if same_yr and (norm(g_rep) == norm(rep) or title_sim(rep, [g_rep], is_tv=False) >= 0.85):
                g_items.append(item)
                matched = True
                break
        if not matched:
            groups.append((rep, yr, [item]))

    if len(groups) <= 1:
        return [videos]
    out = [items for _, _, items in sorted(groups, key=lambda x: len(x[2]), reverse=True)]
    if unnamed:
        out[0].extend(unnamed)
    return out


def _estimate_local_season_counts(
    videos: list[tuple[str, str, int]], dir_season: Optional[int]
) -> tuple[dict[int, int], set[int]]:
    """返回 (season -> 估计集数, 显式出现的季号集合 explicit_seasons)。"""
    by_s: dict[int, set[int]] = defaultdict(set)
    explicit: set[int] = set()
    for p, rel, _ in videos:
        s, eps = parse_episodes(os.path.basename(p))
        if s is None:
            s = _extract_season_from_rel_dirs(rel)
        if s is not None:
            explicit.add(s)
        elif dir_season is not None:
            s = dir_season
            explicit.add(s)
        else:
            s = 1
        by_s[s].update(eps or [0])
    return {k: len(v) for k, v in by_s.items()}, explicit


def _select_representative_vnames(cl_vids: list[tuple[str, str, int]], limit: int = 4) -> list[str]:
    vnames_by_size = [os.path.basename(v[0]) for v in sorted(cl_vids, key=lambda x: -x[2])]
    if len(vnames_by_size) <= limit:
        return vnames_by_size
    freq = Counter(_primary_title_key(fn) for fn in vnames_by_size if _primary_title_key(fn))
    if not freq:
        return vnames_by_size[:limit]
    ordered = sorted(vnames_by_size, key=lambda fn: (freq.get(_primary_title_key(fn), 0), len(fn)), reverse=True)
    picked = []
    seen_k = set()
    for fn in ordered:
        k = _primary_title_key(fn)
        if k not in seen_k or len(picked) < limit:
            picked.append(fn)
            seen_k.add(k)
        if len(picked) >= limit:
            break
    return picked


def _build_resolved_from_sha1(
    resolver: MediaResolver,
    rec: dict[str, Any],
    hit_cnt: int,
    total_cnt: int,
    match_layer: str = "L0_sha1",
    sample_vnames: Optional[list[str]] = None,
) -> ResolvedMedia:
    """
    由 L0 SHA-1 或 L0.5 (filename, file_size) 构造权威 ResolvedMedia，并执行合理性自检
    （若文件名年份与 L0 年份差 >=2 且标题完全不符，拦截进 _review 防止历史库错刮传播）。
    """
    fp_layer = str(rec.get("fp_layer") or "")
    n_conf = max(1, int(rec.get("n_confirm") or 1))
    if fp_layer == "local":
        src_tag = "local"
    elif fp_layer == "v1":
        src_tag = "v1"
    else:
        src_tag = f"fp×{n_conf}" if n_conf > 1 else "fp"
    mtype = rec["media_type"]
    tid = int(rec["tmdb_id"])
    series_cat = (rec.get("series_category") or "").strip().upper()
    orig_lang = ""
    countries: set[str] = set()
    mrec = resolver.meta.get_by_tmdb(tid, mtype) if resolver.meta.enabled else None
    if mrec:
        orig_lang = (mrec.get("original_language") or "").lower()
        countries = _normalize_countries(mrec.get("countries"))
    if mtype == "tv" and series_cat not in VALID_SERIES_CATS:
        if mrec:
            series_cat = classify_series_category_from_local(mrec) or ""
        if series_cat not in VALID_SERIES_CATS and resolver.tmdb.enabled:
            td = resolver.tmdb.tv_details(tid)
            if td:
                series_cat = classify_series_category_from_tmdb(td)
                orig_lang = orig_lang or (td.get("original_language") or "").lower()
                countries = countries or _normalize_countries(td.get("origin_country") or td.get("production_countries"))
        if series_cat not in VALID_SERIES_CATS:
            series_cat = "OTS"
    # 若 ANI 剧集离线缺语种/国家，补查一次原名判断是否为国漫（含汉字且无假名/谚文）
    if mtype == "tv" and series_cat == "ANI" and not orig_lang and not countries and mrec:
        torig = (mrec.get("title_original") or "").strip()
        if torig and re.search(r"[\u4e00-\u9fff]", torig) and not re.search(r"[\u3040-\u30ff\uac00-\ud7af]", torig):
            orig_lang = "zh"

    # L0 合理性自检：仅当文件名同时满足“年份严重偏差(>=2)”与“与库内标题/原文件名毫不相干(<0.40)”时告警
    risks: list[str] = []
    fatal: list[str] = []
    rec_yr = rec.get("year")
    if sample_vnames and rec_yr:
        ref_titles = [t for t in (rec.get("title_best"), rec.get("folder_name"), rec.get("std_filename")) if t]
        if resolver.meta.enabled:
            mrec = resolver.meta.get_by_tmdb(tid, mtype)
            if mrec:
                for k in ("title_best_zh", "title_en", "title_original"):
                    if mrec.get(k):
                        ref_titles.append(mrec[k])
                ref_titles.extend(mrec.get("aliases") or [])
        qs = build_queries(sample_vnames[:2])
        f_yr = next((y for _, _, y in qs if y), None)
        if f_yr and abs(f_yr - int(rec_yr)) >= 2 and mtype == "movie":
            best_s = max((title_sim(q, ref_titles, is_tv=False) for q, _, _ in qs), default=1.0)
            if best_s < 0.40:
                msg = f"L0与文件名冲突(文件{f_yr}vs库{rec_yr}, sim={best_s:.2f})"
                risks.append(msg)
                fatal.append(msg)

    is_conc = False
    if mtype == "movie":
        m_genres = (mrec.get("genres") or []) if mrec else []
        m_titles = [t for t in (rec.get("title_best"), rec.get("folder_name"), rec.get("std_filename")) if t]
        if mrec:
            for k in ("title_best_zh", "title_en", "title_original"):
                if mrec.get(k):
                    m_titles.append(mrec[k])
        is_conc = detect_is_concert(m_titles, genres=m_genres, extra_texts=sample_vnames or ())

    status = "review" if fatal else "fixed"
    layer_tag = (
        "L0 SHA-1" if match_layer == "L0_sha1"
        else ("L0.5 名+大小" if match_layer == "L0_name_size" else "L0.5 唯一大小")
    )
    title_best = str(rec.get("title_best") or "").strip() or (
        str(mrec.get("title_best_zh") or "").strip() if mrec else f"TMDB-{tid}"
    )
    folder_name = str(rec.get("folder_name") or "").strip() or build_folder_name(
        title_best, rec_yr, tid, is_tv=(mtype == "tv")
    )
    return ResolvedMedia(
        media_type=mtype,
        tmdb_id=tid,
        title_best=title_best,
        year=rec_yr,
        folder_name=folder_name,
        series_category=series_cat if mtype == "tv" else "",
        is_concert=is_conc,
        original_language=orig_lang,
        countries=tuple(sorted(countries)),
        title_hints=(title_best,),
        status=status,
        note=f"{layer_tag}精确命中[{src_tag}] ({hit_cnt}/{total_cnt}文件)",
        risks=risks,
        fatal_risks=fatal,
        score=1.0,
        source_layer=f"{match_layer}/{src_tag}",
    )


def _precompute_tv_file_plan(
    resolver: MediaResolver,
    res: ResolvedMedia,
    videos: list[tuple[str, str, int]],
    sha1_map: dict[str, dict[str, Any]],
    unit_kind: str,
    label: str,
    use_std_filename: bool,
    strip_chinese: bool = True,
) -> dict[str, tuple[int, str, str]]:
    """
    在并发 worker 线程内预计算剧集每个视频的 (season_num, qdir, new_fn)，
    避免在主线程串行调用 TMDB 季表/播出日期接口；绝对集号换算严格限定在 ANI（动画）分类；
    除国产剧(CHN)/港台剧(HKG/TWN)/国漫(ANI+华语)外，一律去中文仅保留纯英文发行名。
    """
    dir_info = parse_release(label) if unit_kind == "dir" else {}
    dir_season = 0 if (unit_kind == "dir" and SPECIAL_DIR_RE.match(label.strip())) else dir_info.get("season")
    is_ani = (res.series_category == "ANI")
    do_strip_cn = bool(strip_chinese and res.should_strip_chinese_filename)
    plan: dict[str, tuple[int, str, str]] = {}

    for vp, rel, _ in videos:
        orig_fn = os.path.basename(vp)
        srec = sha1_map.get(vp)
        if srec:
            raw_s = srec.get("season_num") if srec.get("season_num") is not None else srec.get("season")
            raw_e = srec.get("ep_num") if srec.get("ep_num") is not None else srec.get("episode")
            std_fn_v = srec.get("std_filename") or srec.get("release_name") or ""
            orig_ext = os.path.splitext(orig_fn)[1].lower()
            std_ext = os.path.splitext(std_fn_v)[1].lower() if std_fn_v else ""
            same_ext = (not orig_ext) or (not std_ext) or (orig_ext == std_ext)
            season_num = int(raw_s) if raw_s is not None else 1
            qdir = srec.get("quality_dir") or detect_quality(orig_fn if has_resolution(orig_fn) else rel)[1]
            if use_std_filename and std_fn_v and same_ext:
                new_fn = std_fn_v
            else:
                work_fn = strip_chinese_keep_english(orig_fn) if do_strip_cn else orig_fn
                new_fn = normalize_series_ep_filename(work_fn, season_num=season_num, ep_num=raw_e)
            if do_strip_cn:
                new_fn = strip_chinese_keep_english(new_fn)
            plan[vp] = (season_num, qdir, new_fn)
            continue

        s, eps = parse_episodes(orig_fn)
        if s is None:
            s = _extract_season_from_rel_dirs(rel)
        if s is None and dir_season is not None:
            s = dir_season

        if s is None:
            f_info = parse_release(orig_fn)
            tail_s = f_info.get("cn_tail_season") or dir_info.get("cn_tail_season")
            if tail_s and not res.title_best.rstrip().endswith(str(tail_s)):
                num_s = (res.raw_tmdb or {}).get("number_of_seasons")
                if not num_s or tail_s <= num_s:
                    s = tail_s

        if s is None:
            inferred_s = resolver.infer_season_by_title(res.tmdb_id, f"{label} {rel} {orig_fn}")
            if inferred_s is not None:
                s = inferred_s

        if not eps:
            ad = parse_air_date(orig_fn)
            if ad:
                s, eps = resolver.resolve_air_date_episode(res.tmdb_id, ad, hint_season=s or dir_season)

        ep_first = eps[0] if eps else None
        abs_mapped = False
        # 绝对集号换算严格限定在动漫 (ANI)，支持无季号累加折算与已知季号(S2 - 13)减去前序季累计集数
        if is_ani and len(eps) == 1 and ep_first is not None and ep_first > 1 and (s is None or s > 1):
            mapped = resolver.resolve_absolute_episode(res.tmdb_id, ep_first, known_season=s)
            if mapped is not None:
                s, ep_first = mapped
                abs_mapped = True

        season_num = s if s is not None else 1
        _, qdir = detect_quality(orig_fn if has_resolution(orig_fn) else rel)
        work_fn = strip_chinese_keep_english(orig_fn) if do_strip_cn else orig_fn
        new_fn = normalize_series_ep_filename(
            work_fn, season_num=season_num, ep_num=ep_first, force_ep=abs_mapped
        )
        if do_strip_cn:
            new_fn = strip_chinese_keep_english(new_fn)
        plan[vp] = (season_num, qdir, new_fn)
    return plan


# ============================== 2. 单元分析与刮削 ==============================
def _analyze_unit(
    cfg: TidyConfig,
    resolver: MediaResolver,
    unit: dict[str, Any],
    scan_root: str,
    only_mode: Optional[str],
    ignore_neg_cache: bool = False,
    sha1_provider: Optional[Sha1Provider] = None,
    fs: Any = None,
) -> list[dict[str, Any]]:
    files = _scan_unit_files(unit, fs=fs)
    init_type = _detect_unit_type(unit, files, only_mode)
    classified = _classify_files(files, is_tv_hint=(init_type == "tv"))

    upath = unit["path"]
    parent_label = ""
    if unit["kind"] == "dir":
        label = os.path.basename(upath)
        rel_chain = os.path.relpath(upath, scan_root)
        if INTERNAL_DIR_RE.match(label.strip()):
            p_base = os.path.basename(os.path.dirname(upath))
            if p_base and not INTERNAL_DIR_RE.match(p_base.strip()):
                parent_label = p_base
    else:
        first = (classified["videos"] or files)[0][0]
        label = os.path.splitext(os.path.basename(first))[0]
        rel_chain = os.path.relpath(first, scan_root)

    base_res = {
        "kind": unit["kind"],
        "unit_dir": upath if unit["kind"] == "dir" else None,
        "unit_raw": unit,
        "label": label,
        "dir_label": label if unit["kind"] == "dir" else "",
        "parent_label": parent_label,
        "files": files,
        "init_type": init_type,
        "resolved": None,
        "status": "ok",
        "note": "",
        "primary_query_key": "",
        "has_id_anchor": False,
        "sha1_file_map": {},
        "tv_file_plan": {},
        **classified,
    }

    if classified["protect"]:
        base_res["status"] = "skip_disc"
        base_res["note"] = f"含原盘/压缩包 {len(classified['protect'])} 个，跳过保护"
        return [base_res]
    if not classified["videos"]:
        base_res["status"] = "empty"
        base_res["note"] = "无正片视频"
        return [base_res]

    # ===== L0 SHA-1 (--sha1) + 默认 L0.5 (filename, file_size) 零哈希精确锚定 =====
    out_results: list[dict[str, Any]] = []
    remaining_videos = classified["videos"]
    l0_active = resolver.meta.enabled and (
        (sha1_provider is not None and sha1_provider.enabled) or cfg.use_name_size_l0
    )
    if l0_active:
        l0_groups: dict[tuple[str, int], list[tuple[str, str, int]]] = defaultdict(list)
        l0_reps: dict[tuple[str, int], tuple[dict[str, Any], str]] = {}
        l0_file_map: dict[str, dict[str, Any]] = {}
        unmatched_vids: list[tuple[str, str, int]] = []

        for item in classified["videos"]:
            vp, rel, sz = item
            rec = None
            mlayer = ""
            if sha1_provider is not None and sha1_provider.enabled and sz > 0:
                sha = sha1_provider.get_sha1(vp, sz)
                if sha:
                    rec = resolver.meta.get_by_sha1(sha, file_size=sz)
                    if rec:
                        mlayer = "L0_sha1"
            if rec is None and cfg.use_name_size_l0 and sz > 0:
                rec = resolver.meta.get_by_filename_size(os.path.basename(vp), sz)
                if rec:
                    mlayer = "L0_name_size"
                else:
                    rec = resolver.meta.get_by_size_weak(os.path.basename(vp), sz)
                    if rec:
                        mlayer = "L0_size"
            if rec and (only_mode is None or rec["media_type"] == only_mode):
                gk = (rec["media_type"], int(rec["tmdb_id"]))
                l0_groups[gk].append(item)
                l0_reps.setdefault(gk, (rec, mlayer))
                l0_file_map[vp] = rec
            else:
                unmatched_vids.append(item)

        if l0_groups:
            total_vids = len(classified["videos"])
            if len(l0_groups) == 1:
                only_gk = next(iter(l0_groups))
                only_mtype = only_gk[0]
                matched_vids = l0_groups[only_gk]
                rep_rec, rep_layer = l0_reps[only_gk]

                # 收紧剧集吸收规则：未命中视频必须无片名（如 01.mkv）或主标题与已命中视频一致，防误吞衍生剧
                matched_keys = {_primary_title_key(os.path.basename(v[0])) for v in matched_vids} - {""}
                unmatched_compatible = True
                for uv in unmatched_vids:
                    uk = _primary_title_key(os.path.basename(uv[0]))
                    if uk and matched_keys and uk not in matched_keys:
                        if not any(title_sim(uk, [mk], is_tv=True) >= 0.80 for mk in matched_keys):
                            unmatched_compatible = False
                            break

                can_absorb_rest = (
                    not unmatched_vids
                    or (
                        only_mtype == "tv"
                        and unit["kind"] == "dir"
                        and len(matched_vids) >= len(unmatched_vids)
                        and unmatched_compatible
                    )
                )
                if can_absorb_rest:
                    stat_k = (
                        "l0_sha1_hits" if rep_layer == "L0_sha1"
                        else ("l0_name_size_hits" if rep_layer == "L0_name_size" else "l0_size_hits")
                    )
                    resolver.meta.inc_stat(stat_k, len(matched_vids))
                    res_l0 = _build_resolved_from_sha1(
                        resolver, rep_rec, len(matched_vids), total_vids,
                        match_layer=rep_layer,
                        sample_vnames=[os.path.basename(v[0]) for v in matched_vids[:2]],
                    )
                    item_res = dict(base_res)
                    item_res["init_type"] = only_mtype
                    item_res["resolved"] = res_l0
                    item_res["status"] = res_l0.status
                    item_res["note"] = res_l0.note
                    item_res["has_id_anchor"] = True
                    item_res["sha1_file_map"] = l0_file_map
                    if res_l0.media_type == "tv" and res_l0.status in ("ok", "fixed"):
                        item_res["tv_file_plan"] = _precompute_tv_file_plan(
                            resolver, res_l0, classified["videos"], l0_file_map,
                            unit["kind"], label, cfg.sha1_use_std_filename, cfg.strip_movie_chinese,
                        )
                    return [item_res]

            for gk, g_vids in l0_groups.items():
                rep_rec, rep_layer = l0_reps[gk]
                stat_k = (
                    "l0_sha1_hits" if rep_layer == "L0_sha1"
                    else ("l0_name_size_hits" if rep_layer == "L0_name_size" else "l0_size_hits")
                )
                resolver.meta.inc_stat(stat_k, len(g_vids))
                res_l0 = _build_resolved_from_sha1(
                    resolver, rep_rec, len(g_vids), len(g_vids),
                    match_layer=rep_layer,
                    sample_vnames=[os.path.basename(v[0]) for v in g_vids[:2]],
                )
                vset = {v[0] for v in g_vids}
                g_subs = [s for s in classified["subs"] if match_sidecar(s[0], list(vset)) in vset]
                sub_map = {v[0]: l0_file_map[v[0]] for v in g_vids}
                item_res = dict(base_res)
                item_res["init_type"] = gk[0]
                tag_lbl = "SHA1" if rep_layer == "L0_sha1" else "L0.5"
                item_res["label"] = f"{label} [{tag_lbl}:{res_l0.title_best}]"
                item_res["videos"] = g_vids
                item_res["subs"] = g_subs
                item_res["extras"] = []
                item_res["junk"] = []
                item_res["others"] = []
                item_res["resolved"] = res_l0
                item_res["status"] = res_l0.status
                item_res["note"] = res_l0.note
                item_res["has_id_anchor"] = True
                item_res["sha1_file_map"] = sub_map
                if res_l0.media_type == "tv" and res_l0.status in ("ok", "fixed"):
                    item_res["tv_file_plan"] = _precompute_tv_file_plan(
                        resolver, res_l0, g_vids, sub_map,
                        unit["kind"], label, cfg.sha1_use_std_filename, cfg.strip_movie_chinese,
                    )
                out_results.append(item_res)

            if not unmatched_vids:
                return out_results
            remaining_videos = unmatched_vids

    # 常规刮削分支（含混装拆簇）
    if init_type == "tv":
        clusters = _split_mixed_tv_videos(remaining_videos)
    else:
        clusters = _split_mixed_movie_videos(remaining_videos)
    is_single_unit = (len(clusters) == 1 and not out_results)

    for idx, cl_vids in enumerate(clusters):
        vpaths_set = {v[0] for v in cl_vids}
        cl_subs = [s for s in classified["subs"] if is_single_unit or match_sidecar(s[0], list(vpaths_set)) in vpaths_set]
        cl_label = label if is_single_unit else f"{label} [簇{idx + 1}]"
        vnames = _select_representative_vnames(cl_vids, limit=4)

        cl_type = init_type
        cl_tv_sigs = sum(1 for v in cl_vids if has_strong_tv_episode_signal(os.path.basename(v[0])))
        if only_mode is None and not is_single_unit and cl_type == "tv":
            if len(cl_vids) <= 2 and cl_tv_sigs == 0:
                cl_type = "movie"

        imdb_id = None
        imdb_from_nfo = False
        for s in ([rel_chain] if is_single_unit else []) + vnames:
            m = IMDB_ID_RE.search(s)
            if m:
                imdb_id = m.group(1).lower()
                break
        nfo_imdb, nfo_tmdb, nfo_douban, nfo_tvdb = fs.read_nfo_ids(classified["nfos"]) if is_single_unit else (None, None, None, None)
        if not imdb_id and nfo_imdb:
            imdb_id = nfo_imdb
            imdb_from_nfo = True

        old_tid = None
        dir_tvdb = None
        dir_douban = None
        if unit["kind"] == "dir" and is_single_unit:
            m = TMDB_ID_DIR_RE.search(label)
            if m:
                old_tid = int(m.group(1))
            m_tvdb = TVDB_ID_DIR_RE.search(label)
            if m_tvdb:
                dir_tvdb = int(m_tvdb.group(1))
            m_db = DOUBAN_ID_DIR_RE.search(label)
            if m_db:
                dir_douban = int(m_db.group(1))
        old_tid = old_tid or nfo_tmdb
        tvdb_id = dir_tvdb or nfo_tvdb
        douban_id = dir_douban or nfo_douban

        queries = build_queries(vnames)
        effective_dir_label = parent_label or label
        if unit["kind"] == "dir" and not old_tid and is_single_unit:
            queries = merge_queries_with_dir_year(queries, effective_dir_label)
        elif not queries and unit["kind"] == "dir":
            queries = build_queries([effective_dir_label])
        elif parent_label and not old_tid:
            queries = merge_queries_with_dir_year(queries, parent_label)

        is_rerelease = any(parse_release(s).get("is_rerelease") for s in ([effective_dir_label] + vnames[:2]))
        plat_hint = detect_platform_hints(" ".join([rel_chain, parent_label] + vnames[:3]))

        dir_season = None
        if unit["kind"] == "dir":
            if SPECIAL_DIR_RE.match(label.strip()):
                dir_season = 0
            else:
                dir_season = parse_release(label).get("season")

        local_sc, explicit_seasons = (
            _estimate_local_season_counts(cl_vids, dir_season) if cl_type == "tv" else (None, set())
        )
        has_multi_ep_evidence = bool(cl_type == "tv" and cl_tv_sigs >= 3 and sum((local_sc or {}).values()) >= 3)
        _hint_texts = [s for s in ([label] + vnames[:3]) if s]
        has_sp_hint = any(
            re.search(r"(?i)(?:^|[\s._\-\[\(])(?:sp\d*|ova\d*|oad\d*|special)(?:$|[\s._\-\]\)])|特别篇|特別篇|番外篇", s)
            for s in _hint_texts
        )
        has_tv_hint = bool(
            len(cl_vids) >= 2
            or cl_tv_sigs > 0
            or has_sp_hint
            or any(
                re.search(r"(?i)(?:^|[\s._\-\[\(])(?:s\d{1,2}e\d{1,3}|ep?\d{1,3}|season[\s._-]?\d+|mini[\s._-]?series|limited[\s._-]?series)(?:$|[\s._\-\]\)])|第\s*\d+\s*[集话話季]|全\s*\d+\s*[集话話]", s)
                for s in _hint_texts
            )
        )

        resolved: Optional[ResolvedMedia] = resolver.resolve(
            initial_type=cl_type,
            queries=queries,
            imdb_id=imdb_id,
            old_tmdb_id=old_tid,
            douban_id=douban_id,
            tvdb_id=tvdb_id,
            plat_hint=plat_hint,
            local_season_counts=local_sc,
            allow_type_switch=(only_mode is None),
            is_rerelease=is_rerelease,
            explicit_seasons=explicit_seasons,
            ignore_neg_cache=ignore_neg_cache,
            imdb_from_nfo=imdb_from_nfo,
            has_multi_ep_evidence=has_multi_ep_evidence,
            has_tv_hint=has_tv_hint,
            has_sp_hint=has_sp_hint,
        )

        item_res = dict(base_res)
        item_res["init_type"] = cl_type
        item_res["label"] = cl_label
        item_res["videos"] = cl_vids
        item_res["subs"] = cl_subs
        item_res["primary_query_key"] = norm(queries[0][0]) if queries else ""
        item_res["has_id_anchor"] = bool(imdb_id or old_tid or tvdb_id)
        if not is_single_unit:
            item_res["extras"] = []
            item_res["junk"] = []
            item_res["others"] = []
        item_res["resolved"] = resolved
        if resolved is None:
            item_res["status"] = "unmatched"
            item_res["note"] = "离线库与在线 API 均未高置信命中"
        else:
            if resolved.media_type == "movie" and not resolved.is_concert:
                raw_gs = [g.get("name") for g in ((resolved.raw_tmdb or {}).get("genres") or []) if isinstance(g, dict)]
                raw_gids = [g.get("id") for g in ((resolved.raw_tmdb or {}).get("genres") or []) if isinstance(g, dict)]
                if not raw_gs and resolver.meta.enabled:
                    mrec_c = resolver.meta.get_by_tmdb(resolved.tmdb_id, "movie")
                    if mrec_c:
                        raw_gs = list(mrec_c.get("genres") or [])
                if detect_is_concert(
                    list(resolved.title_hints or ()) or [resolved.title_best],
                    genres=raw_gs,
                    genre_ids=raw_gids,
                    extra_texts=[cl_label] + vnames,
                ):
                    resolved.is_concert = True
            item_res["status"] = resolved.status
            item_res["note"] = resolved.note
            if resolved.media_type == "tv" and resolved.status in ("ok", "fixed"):
                item_res["tv_file_plan"] = _precompute_tv_file_plan(
                    resolver, resolved, cl_vids, {},
                    unit["kind"], label, cfg.sha1_use_std_filename, cfg.strip_movie_chinese,
                )
        out_results.append(item_res)
    return out_results


def _analyze_unit_safe(
    cfg: TidyConfig,
    resolver: MediaResolver,
    unit: dict[str, Any],
    scan_root: str,
    only_mode: Optional[str],
    ignore_neg_cache: bool = False,
    sha1_provider: Optional[Sha1Provider] = None,
    fs: Any = None,
) -> list[dict[str, Any]]:
    """单单元异常隔离包装：任何单元解析报错仅标记为 error 并原地保留，绝不中断整轮任务。"""
    try:
        return _analyze_unit(cfg, resolver, unit, scan_root, only_mode, ignore_neg_cache, sha1_provider, fs=fs)
    except Exception as exc:
        lbl = os.path.basename(unit.get("path") or "unknown")
        return [{
            "kind": unit.get("kind", "dir"),
            "unit_dir": unit.get("path"),
            "unit_raw": unit,
            "label": lbl,
            "dir_label": lbl if unit.get("kind") == "dir" else "",
            "parent_label": "",
            "files": [],
            "videos": [],
            "subs": [],
            "extras": [],
            "junk": [],
            "others": [],
            "protect": [],
            "nfos": [],
            "init_type": "movie",
            "resolved": None,
            "status": "error",
            "note": f"单元分析异常(已原地保留): {type(exc).__name__}: {exc}",
            "primary_query_key": "",
            "has_id_anchor": False,
            "sha1_file_map": {},
            "tv_file_plan": {},
        }]


def _arbitrate_cross_unit_consistency(results: list[dict[str, Any]]) -> None:
    """跨单元一致性仲裁：防止同一部剧的不同季目录并发刮削成两部不同的剧（不洗白致命风险）。"""
    tv_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in results:
        res: Optional[ResolvedMedia] = r.get("resolved")
        pqk = r.get("primary_query_key") or ""
        if res and res.media_type == "tv" and len(pqk) >= 3:
            tv_groups[pqk].append(r)

    for _, items in tv_groups.items():
        tids = {r["resolved"].tmdb_id for r in items if r.get("resolved")}
        if len(tids) < 2:
            continue
        clean_votes: dict[int, list[ResolvedMedia]] = defaultdict(list)
        for r in items:
            res = r["resolved"]
            if res.status in ("ok", "fixed") and not res.risks and not res.fatal_risks:
                clean_votes[res.tmdb_id].append(res)
        if not clean_votes:
            continue
        best_tid, best_list = max(
            clean_votes.items(),
            key=lambda kv: (len(kv[1]), max(x.score for x in kv[1])),
        )
        winner = best_list[0]
        for r in items:
            res = r["resolved"]
            if res.tmdb_id == best_tid or r.get("has_id_anchor") or res.fatal_risks:
                continue
            if res.risks or res.score < winner.score - 0.08:
                aligned = ResolvedMedia(
                    media_type=winner.media_type,
                    tmdb_id=winner.tmdb_id,
                    title_best=winner.title_best,
                    year=winner.year,
                    folder_name=winner.folder_name,
                    imdb_id=winner.imdb_id,
                    douban_id=winner.douban_id,
                    series_category=winner.series_category,
                    original_language=winner.original_language,
                    countries=winner.countries,
                    all_titles=list(winner.all_titles),
                    title_hints=winner.title_hints,
                    status="fixed",
                    note=f"[跨单元一致性对齐] 原tmdb-{res.tmdb_id} -> tmdb-{winner.tmdb_id}",
                    risks=[],
                    fatal_risks=[],
                    score=winner.score,
                    source_layer=winner.source_layer,
                    raw_tmdb=winner.raw_tmdb,
                    pending_writeback=None,
                )
                r["resolved"] = aligned
                r["status"] = "fixed"
                r["note"] = aligned.note


# ============================== 3. 主整理流程 ==============================
def run_tidy(
    cfg: TidyConfig,
    resolver: MediaResolver,
    target_dir: str,
    out_dir: Optional[str] = None,
    apply: bool = False,
    only_mode: Optional[str] = None,
    exclude_patterns: list[str] = (),
    include_unmatched: bool = False,
    ignore_neg_cache: bool = False,
    save_report: bool = False,
    save_plan: bool = False,
    sha1_provider: Optional[Sha1Provider] = None,
    fs: Optional[MediaFS] = None,
    executor: Optional[Any] = None,
    lock: Any = None,
    report_dir: Optional[str] = None,
    sink_fn: Optional[Any] = None,
    nfo_prefetch_fn: Optional[Any] = None,
    plan_extra: Optional[dict[str, Any]] = None,
    plan_filename: Optional[str] = None,
    display_scan_root: str = "",
    display_dest_root: str = "",
    progress_fn: Optional[Any] = None,
    cancel_fn: Optional[Any] = None,
) -> dict[str, Any]:
    if fs is None:
        raise RuntimeError("hub115 整理引擎必须传入 P115FS 实例")
    t0 = time.time()
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    scan_root = os.path.abspath(target_dir)
    dest_root = os.path.abspath(out_dir or target_dir)
    movie_root = os.path.join(dest_root, cfg.movie_root_name)
    concert_root = os.path.join(dest_root, cfg.concert_root_name)
    series_root = os.path.join(dest_root, cfg.series_root_name)
    eff_ignore_neg = bool(ignore_neg_cache or include_unmatched)
    eff_report_dir = report_dir or os.path.join(dest_root, "tidy_reports")

    lines: list[str] = []
    w = 96

    def emit(msg: str = ""):
        print(msg)
        lines.append(msg)

    lock_ctx = lock if lock is not None else NullLock()
    with lock_ctx:
        units = discover_media_units(
            scan_root, exclude_patterns=exclude_patterns, include_unmatched=include_unmatched, fs=fs
        )

        mode_txt = f"正式执行 (--apply | run_id={run_id})" if apply else "只读预览 (加 --apply 或 --apply-plan 才会移动文件与回写主库)"
        db_txt = f"已接入 ({resolver.meta.db_path})" if resolver.meta.enabled else "未启用 (纯在线API模式)"
        backend_tag = " [115 直连]" if fs.kind == "p115" else ""
        emit("=" * w)
        emit(f" Media Tidy 通用电影/剧集无损刮削整理{backend_tag}  |  模式: {mode_txt}")
        emit(f" 工作目录: {display_scan_root or scan_root}")
        if dest_root != scan_root:
            emit(f" 输出目录: {display_dest_root or dest_root}")
        ov_txt = f" | 人工钉选: {resolver.overrides.count()}条" if (resolver.overrides and resolver.overrides.enabled) else ""
        l05_txt = "  |  L0.5名+大小: 开" if (cfg.use_name_size_l0 and resolver.meta.enabled) else ""
        wash_txt = "  |  洗版: 开" if cfg.wash_versions else "  |  洗版: 关(--no-wash无损)"
        emit(f" 离线主库: {db_txt}{l05_txt}{wash_txt}  |  豆瓣复核: {'开' if resolver.douban.enabled else '关'}{ov_txt}  |  发现单元: {len(units)} 个")
        if sha1_provider and sha1_provider.enabled:
            emit(f" SHA-1 L0: {sha1_provider.source_desc}  |  主库已索引视频指纹: {resolver.meta.sha1_count():,} 条（优先匹配，未命中回退默认规则）")
        emit("-" * w)

        if progress_fn is not None:
            progress_fn("resolve", 0, len(units), f"已发现 {len(units)} 个待识别单元")
        results: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=max(1, cfg.max_workers)) as ex:
            futs = [
                ex.submit(_analyze_unit_safe, cfg, resolver, u, scan_root, only_mode, eff_ignore_neg, sha1_provider, fs)
                for u in units
            ]
            for i, fut in enumerate(as_completed(futs), 1):
                if cancel_fn is not None and cancel_fn():
                    for f in futs:
                        f.cancel()
                    raise TidyCancelledError("整理预览已取消")
                results.extend(fut.result())
                if progress_fn is not None and (i % 5 == 0 or i == len(futs)):
                    progress_fn("resolve", i, len(futs), f"刮削识别 {i}/{len(futs)}")
                if i % 100 == 0 or i == len(futs):
                    print(f"  [刮削进度] {i}/{len(futs)} ({time.time() - t0:.1f}s)", flush=True)

        # 可选二轮 NFO 按需预取（115 模式加 --p115-read-nfo 时：仅对 unmatched/review 单元在主线程串行拉 NFO 重刮）
        if nfo_prefetch_fn is not None:
            retry_unit_ids: set[int] = set()
            retry_units: list[dict[str, Any]] = []
            retry_nfos: list[str] = []
            for r in results:
                if r["status"] in ("unmatched", "review") and r.get("nfos") and r.get("unit_raw") is not None:
                    uid_obj = id(r["unit_raw"])
                    if uid_obj not in retry_unit_ids:
                        retry_unit_ids.add(uid_obj)
                        retry_units.append(r["unit_raw"])
                        retry_nfos.extend(r["nfos"])
            if retry_nfos:
                fetched_cnt = int(nfo_prefetch_fn(retry_nfos) or 0)
                if fetched_cnt > 0:
                    emit(f" [NFO 按需补读] 串行读取 {fetched_cnt} 个 NFO，重分析 {len(retry_units)} 个待定单元...")
                    kept_results = [r for r in results if id(r.get("unit_raw")) not in retry_unit_ids]
                    with ThreadPoolExecutor(max_workers=max(1, cfg.max_workers)) as ex:
                        futs2 = [
                            ex.submit(_analyze_unit_safe, cfg, resolver, u, scan_root, only_mode, True, sha1_provider, fs)
                            for u in retry_units
                        ]
                        for fut in as_completed(futs2):
                            kept_results.extend(fut.result())
                    results = kept_results

        _arbitrate_cross_unit_consistency(results)
        results.sort(key=lambda r: r["label"])

        # 规划前置钩子：115 模式按需拉取“已存在”的目标作品目录文件列表（不存在的目标目录 0 次调用）
        if fs.kind != "local":
            planned_dest_dirs: set[str] = set()
            for r in results:
                st = r["status"]
                res_p: Optional[ResolvedMedia] = r.get("resolved")
                if st in ("error", "skip_disc", "empty"):
                    continue
                if st == "unmatched" or res_p is None:
                    planned_dest_dirs.add(os.path.join(dest_root, UNMATCHED_DIR, safe_name(r["label"])))
                elif st == "review":
                    planned_dest_dirs.add(os.path.join(dest_root, REVIEW_DIR, res_p.folder_name))
                elif res_p.media_type == "movie":
                    base_mr = concert_root if res_p.is_concert else movie_root
                    planned_dest_dirs.add(os.path.join(base_mr, res_p.folder_name))
                else:
                    cat_d = res_p.series_category if res_p.series_category in VALID_SERIES_CATS else "OTS"
                    planned_dest_dirs.add(os.path.join(series_root, cat_d, res_p.folder_name))
            if planned_dest_dirs:
                fs.prepare_destinations(planned_dest_dirs)

        # ---------- 预计算同一电影 tmdb_id 下多段视频的 Emby -part1/-part2 堆叠命名 ----------
        movie_group_entries: dict[int, list[tuple[str, str]]] = defaultdict(list)
        movie_base_fn: dict[str, str] = {}
        for r in results:
            res: Optional[ResolvedMedia] = r.get("resolved")
            if r["status"] in ("ok", "fixed") and res and res.media_type == "movie":
                smap = r.get("sha1_file_map") or {}
                for vp, _, _ in r["videos"]:
                    orig_fn = os.path.basename(vp)
                    srec = smap.get(vp)
                    srec_fn = (srec.get("std_filename") or srec.get("release_name") or "") if srec else ""
                    std_fn_clean = re.sub(r"\.dup\d+(?=\.[^.]+$)", "", srec_fn, flags=re.I) if srec_fn else ""
                    orig_ext = os.path.splitext(orig_fn)[1].lower()
                    std_ext = os.path.splitext(std_fn_clean)[1].lower() if std_fn_clean else ""
                    if srec and cfg.sha1_use_std_filename and std_fn_clean and (not orig_ext or not std_ext or orig_ext == std_ext):
                        cand_fn = std_fn_clean
                        if cfg.strip_movie_chinese:
                            cand_fn = strip_chinese_keep_english(cand_fn)
                    else:
                        cand_fn = strip_chinese_keep_english(orig_fn) if cfg.strip_movie_chinese else orig_fn
                        if cfg.align_movie_year and res.year:
                            cand_fn = align_movie_filename_year(cand_fn, res.year, res.title_hints)
                    movie_base_fn[vp] = cand_fn
                    movie_group_entries[res.tmdb_id].append((vp, cand_fn))

        movie_part_rename: dict[str, str] = {}
        for tid_m, entries in movie_group_entries.items():
            if len(entries) >= 2:
                movie_part_rename.update(normalize_movie_multipart_filenames(entries))

        def _resolve_src_sha1(vp: str, sz: int) -> str:
            nd = fs.node(vp)
            if nd is not None and nd.sha1:
                return nd.sha1
            if sha1_provider is not None and sha1_provider.enabled:
                return sha1_provider.get_sha1(vp, sz) or ""
            return ""

        # ---------- 自动洗版裁决（默认开启；加 --no-wash 时完全跳过，保证无损不删正片） ----------
        washed_src_videos: dict[str, tuple[str, str, str]] = {}  # loser_vpath -> (winner_vpath, winner_name, reason)
        washed_old_deletes_by_winner: dict[str, list[dict[str, Any]]] = defaultdict(list)  # winner_vpath -> [delete_op]
        wash_report_items: list[dict[str, Any]] = []

        if cfg.wash_versions:
            all_src_vpaths_norm = {
                os.path.normcase(os.path.abspath(vp))
                for r in results
                if r["status"] in ("ok", "fixed") and r.get("resolved") is not None
                for vp, _, _ in r.get("videos", ())
            }

            def _list_existing_dir_videos(dir_path: str) -> list[tuple[str, str, int, str]]:
                """列举目标目录中已存在且不在本轮源视频中的老库视频: [(vpath, name, size, sha1)]。"""
                if not fs.exists(dir_path):
                    return []
                found: list[tuple[str, str, int, str]] = []
                if fs.kind == "p115":
                    dir_nk = os.path.normcase(os.path.abspath(dir_path))
                    for vf in getattr(fs, "_file_by_vpath", {}).values():
                        if os.path.normcase(os.path.abspath(os.path.dirname(vf.path))) != dir_nk:
                            continue
                        if os.path.splitext(vf.name)[1].lower() not in VIDEO_EXTS or is_extra(vf.name):
                            continue
                        if os.path.normcase(os.path.abspath(vf.path)) in all_src_vpaths_norm:
                            continue
                        found.append((vf.path, vf.name, vf.size, vf.sha1))
                else:
                    if os.path.isdir(dir_path):
                        try:
                            for e in os.scandir(dir_path):
                                if not e.is_file(follow_symlinks=False):
                                    continue
                                if os.path.splitext(e.name)[1].lower() not in VIDEO_EXTS or is_extra(e.name):
                                    continue
                                if os.path.normcase(os.path.abspath(e.path)) in all_src_vpaths_norm:
                                    continue
                                try:
                                    sz_e = e.stat().st_size
                                except OSError:
                                    sz_e = 0
                                found.append((e.path, e.name, sz_e, ""))
                        except OSError:
                            pass
                return found

            # 1) 电影自动洗版（按 tmdb_id 汇总本轮全部新片 + 目标电影目录既有老片）
            movie_wash_groups: dict[int, tuple[ResolvedMedia, list[dict[str, Any]]]] = {}
            for r in results:
                res_m: Optional[ResolvedMedia] = r.get("resolved")
                if r["status"] not in ("ok", "fixed") or not res_m or res_m.media_type != "movie":
                    continue
                _, grp = movie_wash_groups.setdefault(res_m.tmdb_id, (res_m, []))
                for vp, _, sz in r["videos"]:
                    orig_fn = os.path.basename(vp)
                    cand_fn = movie_part_rename.get(vp) or movie_base_fn.get(vp) or orig_fn
                    grp.append({
                        "id": vp,
                        "path": vp,
                        "name": cand_fn,
                        "orig_name": orig_fn,
                        "size": sz,
                        "sha1": _resolve_src_sha1(vp, sz),
                        "origin": "new",
                    })
            for tid_m, (res_m, grp) in movie_wash_groups.items():
                base_mr = concert_root if res_m.is_concert else movie_root
                lbl_root = cfg.concert_root_name if res_m.is_concert else cfg.movie_root_name
                mdir = os.path.join(base_mr, res_m.folder_name)
                for evp, enm, esz, esha in _list_existing_dir_videos(mdir):
                    grp.append({
                        "id": evp,
                        "path": evp,
                        "name": enm,
                        "orig_name": enm,
                        "size": esz,
                        "sha1": esha,
                        "origin": "old",
                    })
                if len(grp) <= 1:
                    continue
                _, m_losers = decide_movie_wash(grp)
                for loser, winner, reason in m_losers:
                    wash_report_items.append({
                        "folder": f"{lbl_root}/{res_m.folder_name}",
                        "loser_name": loser["orig_name"],
                        "loser_size": loser["size"],
                        "winner_name": winner["name"],
                        "winner_size": winner["size"],
                        "reason": reason,
                        "origin": loser["origin"],
                    })
                    if loser["origin"] == "new":
                        washed_src_videos[loser["path"]] = (winner["path"], winner["name"], reason)
                    else:
                        washed_old_deletes_by_winner[winner["path"]].append({
                            "act": "delete",
                            "src": loser["path"],
                            "dst": "",
                            "reason": f"洗版淘汰老库({reason})",
                            "is_video": False,
                            "is_wash": True,
                            "wash_winner_src": winner["path"],
                        })

            # 2) 剧集自动洗版（按 (tmdb_id, season_num) 汇总本轮全部新集 + 目标季各画质目录既有老集）
            tv_wash_groups: dict[tuple[int, int], tuple[ResolvedMedia, str, list[dict[str, Any]]]] = {}
            for r in results:
                res_t: Optional[ResolvedMedia] = r.get("resolved")
                if r["status"] not in ("ok", "fixed") or not res_t or res_t.media_type != "tv":
                    continue
                cat_d = res_t.series_category if res_t.series_category in VALID_SERIES_CATS else "OTS"
                tv_pl = r.get("tv_file_plan") or _precompute_tv_file_plan(
                    resolver, res_t, r["videos"], r.get("sha1_file_map") or {},
                    r["kind"], r["label"], cfg.sha1_use_std_filename, cfg.strip_movie_chinese,
                )
                r["tv_file_plan"] = tv_pl
                for vp, _, sz in r["videos"]:
                    s_num, qdir, new_fn = tv_pl[vp]
                    _, eps = parse_episodes(new_fn)
                    if not eps:
                        _, eps = parse_episodes(os.path.basename(vp))
                    _, _, grp = tv_wash_groups.setdefault((res_t.tmdb_id, int(s_num)), (res_t, cat_d, []))
                    grp.append({
                        "id": vp,
                        "path": vp,
                        "name": new_fn,
                        "orig_name": os.path.basename(vp),
                        "size": sz,
                        "sha1": _resolve_src_sha1(vp, sz),
                        "qdir": qdir,
                        "eps": set(eps),
                        "origin": "new",
                    })
            for (tid_t, s_num), (res_t, cat_d, grp) in tv_wash_groups.items():
                s_dir = os.path.join(series_root, cat_d, res_t.folder_name, f"S{s_num:02d}")
                for qd in ("1080p", "2160p", "2160p.hdr", "2160p.dv"):
                    for evp, enm, esz, esha in _list_existing_dir_videos(os.path.join(s_dir, qd)):
                        _, eps_e = parse_episodes(enm)
                        grp.append({
                            "id": evp,
                            "path": evp,
                            "name": enm,
                            "orig_name": enm,
                            "size": esz,
                            "sha1": esha,
                            "qdir": qd,
                            "eps": set(eps_e),
                            "origin": "old",
                        })
                if len(grp) <= 1:
                    continue
                _, t_losers = decide_series_season_wash(grp)
                for loser, winner, reason in t_losers:
                    wash_report_items.append({
                        "folder": f"剧集/{cat_d}/{res_t.folder_name}/S{s_num:02d}",
                        "loser_name": loser["orig_name"],
                        "loser_size": loser["size"],
                        "winner_name": winner["name"],
                        "winner_size": winner["size"],
                        "reason": reason,
                        "origin": loser["origin"],
                    })
                    if loser["origin"] == "new":
                        washed_src_videos[loser["path"]] = (winner["path"], winner["name"], reason)
                    else:
                        washed_old_deletes_by_winner[winner["path"]].append({
                            "act": "delete",
                            "src": loser["path"],
                            "dst": "",
                            "reason": f"洗版淘汰老库({reason})",
                            "is_video": False,
                            "is_wash": True,
                            "wash_winner_src": winner["path"],
                        })

        # ---------- 按单元规划文件移动（默认开启洗版，--no-wash 时无损不删正片） ----------
        unit_ops_list: list[dict[str, Any]] = []
        all_ops_flat: list[dict[str, Any]] = []
        reserved_dsts: set[str] = set()
        movies_seen: dict[int, ResolvedMedia] = {}
        concerts_seen: dict[int, ResolvedMedia] = {}
        series_seen: dict[int, ResolvedMedia] = {}
        cat_counts = Counter()
        unmatched_items, review_items, skip_items, error_items = [], [], [], []
        fixed_notes = []
        dup_in_library_cnt = 0

        def _plan_op(
            cur_ops: list[dict[str, Any]],
            src: str,
            dst: str,
            reason: str,
            act: str = "move",
            is_video: bool = False,
            src_size: int = 0,
            op_meta: Optional[dict[str, Any]] = None,
            dup_bucket: Optional[list[dict[str, Any]]] = None,
        ) -> str:
            nonlocal dup_in_library_cnt
            abs_s = os.path.normcase(os.path.abspath(src))
            abs_d = os.path.normcase(os.path.abspath(dst))
            if abs_s == abs_d:
                reserved_dsts.add(abs_d)
                return dst
            src_sha1 = (op_meta or {}).get("sha1") or (_resolve_src_sha1(src, src_size) if fs.kind == "p115" else "")
            final_dst, is_exact_dup = unique_dest_path(
                dst, reserved_dsts, src_size=src_size, fs=(fs if fs.kind != "local" else None), src_sha1=src_sha1
            )
            if is_exact_dup:
                dup_in_library_cnt += 1
                if dup_bucket is not None:
                    nd = fs.node(src)
                    dup_bucket.append({
                        "src": src,
                        "dst": final_dst,
                        "fid": nd.fid if nd else "",
                        "parent_cid": nd.parent_cid if nd else "",
                        "sha1": src_sha1,
                        "size": src_size,
                        "is_video": is_video,
                    })
                return final_dst
            op: dict[str, Any] = {"act": act, "src": src, "dst": final_dst, "reason": reason, "is_video": is_video}
            if op_meta:
                op["meta"] = op_meta
            cur_ops.append(op)
            all_ops_flat.append(op)
            return final_dst

        for r in results:
            st = r["status"]
            if st == "error":
                error_items.append(r)
                continue
            if st == "skip_disc":
                skip_items.append(r)
                continue
            if st == "empty":
                if cfg.clean_junk and r["junk"]:
                    u_ops = [{"act": "delete", "src": jp, "dst": "", "reason": "空目录旧元数据", "is_video": False} for jp, _, _ in r["junk"]]
                    all_ops_flat.extend(u_ops)
                    unit_ops_list.append({
                        "label": r["label"], "tmdb_id": None, "source_layer": "", "resolved": None, "ops": u_ops,
                        "ui": {"kind": "junk", "status": "junk", "category": "junk", "folder_name": r["label"], "title": r["label"], "year": None, "risks": [], "fatal_risks": [], "is_concert": False, "source_layer": "", "note": "空目录杂项"},
                    })
                continue

            cur_ops: list[dict[str, Any]] = []
            cur_dups: list[dict[str, Any]] = []
            if st == "unmatched" or r["resolved"] is None:
                unmatched_items.append(r)
                park_base = os.path.join(dest_root, UNMATCHED_DIR, safe_name(r["label"]))
                for fp, rel, sz in r["files"]:
                    sub_rel = rel if r["kind"] == "dir" else os.path.basename(fp)
                    _plan_op(cur_ops, fp, os.path.join(park_base, sub_rel), "未匹配保护", act="park", src_size=sz, dup_bucket=cur_dups)
                if cur_ops:
                    unit_ops_list.append({
                        "label": r["label"], "tmdb_id": None, "source_layer": "", "resolved": None, "ops": cur_ops,
                        "ui": {"kind": "unmatched", "status": "unmatched", "category": "unmatched", "folder_name": safe_name(r["label"]), "title": r["label"], "year": None, "risks": [], "fatal_risks": [], "is_concert": False, "source_layer": "", "note": r.get("note", "")},
                    })
                continue

            res: ResolvedMedia = r["resolved"]
            if st == "review":
                review_items.append(r)
                rev_base = os.path.join(dest_root, REVIEW_DIR, res.folder_name)
                for fp, rel, sz in r["files"]:
                    sub_rel = rel if r["kind"] == "dir" else os.path.basename(fp)
                    _plan_op(cur_ops, fp, os.path.join(rev_base, sub_rel), f"待人工复核({';'.join(res.risks)})", act="review", src_size=sz, dup_bucket=cur_dups)
                if cur_ops:
                    unit_ops_list.append({
                        "label": r["label"], "tmdb_id": res.tmdb_id, "source_layer": res.source_layer, "resolved": None, "ops": cur_ops,
                        "ui": {"kind": res.media_type, "status": "review", "category": "review", "folder_name": res.folder_name, "title": res.title_best, "year": res.year, "risks": list(res.risks or []), "fatal_risks": list(res.fatal_risks or []), "is_concert": bool(res.is_concert), "source_layer": res.source_layer, "note": res.note or ""},
                    })
                continue

            if st == "fixed":
                fixed_notes.append((r["label"], res))

            # --- 电影 / 演唱会：平铺输出到 <out>/电影/ 或 <out>/演唱会/<片名 (年份) {tmdb-ID}>/ ---
            if res.media_type == "movie":
                if res.is_concert:
                    concerts_seen[res.tmdb_id] = res
                    movie_dir = os.path.join(concert_root, res.folder_name)
                    m_tag = cfg.concert_root_name
                else:
                    movies_seen[res.tmdb_id] = res
                    movie_dir = os.path.join(movie_root, res.folder_name)
                    m_tag = cfg.movie_root_name
                vid_stem_map: dict[str, str] = {}
                surviving_vpaths: set[str] = set()
                washed_vpaths_in_unit: set[str] = set()

                for vp, _, sz in r["videos"]:
                    orig_fn = os.path.basename(vp)
                    if vp in washed_src_videos:
                        w_vp, _, w_rsn = washed_src_videos[vp]
                        washed_vpaths_in_unit.add(vp)
                        op_w = {
                            "act": "delete", "src": vp, "dst": "",
                            "reason": f"洗版淘汰({w_rsn})", "is_video": False,
                            "is_wash": True, "wash_winner_src": w_vp,
                        }
                        cur_ops.append(op_w)
                        all_ops_flat.append(op_w)
                        continue
                    surviving_vpaths.add(vp)
                    new_fn = movie_part_rename.get(vp) or movie_base_fn.get(vp) or orig_fn
                    vsha = _resolve_src_sha1(vp, sz)
                    v_meta = {
                        "orig_name": orig_fn,
                        "season_num": None,
                        "ep_num": None,
                        "quality_dir": "",
                        "sha1": vsha,
                        "size": sz,
                    }
                    final_p = _plan_op(
                        cur_ops, vp, os.path.join(movie_dir, new_fn),
                        f"{m_tag}[{res.source_layer}]", is_video=True, src_size=sz,
                        op_meta=v_meta, dup_bucket=cur_dups,
                    )
                    final_fn = os.path.basename(final_p)
                    if final_fn != orig_fn:
                        vid_stem_map[os.path.splitext(orig_fn)[0]] = os.path.splitext(final_fn)[0]
                    # 挂载该胜出视频淘汰掉的目标库旧视频（保证胜出视频移动成功后再删旧版）
                    for old_del_op in washed_old_deletes_by_winner.pop(vp, ()):
                        cur_ops.append(old_del_op)
                        all_ops_flat.append(old_del_op)

                all_unit_vpaths = [vp for vp, _, _ in r["videos"]]
                if cfg.keep_subtitles:
                    for sp, _, sz in r["subs"]:
                        owner_sub = match_sidecar(sp, all_unit_vpaths)
                        if owner_sub in washed_vpaths_in_unit and owner_sub not in surviving_vpaths:
                            w_vp, _, w_rsn = washed_src_videos[owner_sub]
                            op_ws = {
                                "act": "delete", "src": sp, "dst": "",
                                "reason": f"洗版淘汰附属字幕({w_rsn})", "is_video": False,
                                "is_wash": True, "wash_winner_src": w_vp,
                            }
                            cur_ops.append(op_ws)
                            all_ops_flat.append(op_ws)
                            continue
                        sfn = os.path.basename(sp)
                        sst = os.path.splitext(sfn)[0]
                        for ost, nst in sorted(vid_stem_map.items(), key=lambda x: -len(x[0])):
                            if sst == ost or sst.startswith(ost + "."):
                                sfn = nst + sfn[len(ost):]
                                break
                        _plan_op(cur_ops, sp, os.path.join(movie_dir, sfn), "电影外挂字幕", src_size=sz, dup_bucket=cur_dups)

                for ep, rel, sz in r["extras"]:
                    if cfg.clean_junk and MOVIE_SAMPLE_RE.search(rel):
                        op_del = {"act": "delete", "src": ep, "dst": "", "reason": "sample", "is_video": False}
                        cur_ops.append(op_del)
                        all_ops_flat.append(op_del)
                    else:
                        _plan_op(cur_ops, ep, os.path.join(movie_dir, EXTRAS_DIR, os.path.basename(ep)), "电影花絮保留", src_size=sz, dup_bucket=cur_dups)

                for op_, _, sz in r["others"]:
                    _plan_op(cur_ops, op_, os.path.join(movie_dir, os.path.basename(op_)), "其他大文件保留", src_size=sz, dup_bucket=cur_dups)
                if cfg.clean_junk:
                    for jp, _, _ in r["junk"]:
                        op_del = {"act": "delete", "src": jp, "dst": "", "reason": "清理旧元数据", "is_video": False}
                        cur_ops.append(op_del)
                        all_ops_flat.append(op_del)

            # --- 剧集：10 分类 + Sxx + 画质子目录（复用并发预计算的 tv_file_plan） ---
            else:
                cat_dir = res.series_category if res.series_category in VALID_SERIES_CATS else "OTS"
                res.series_category = cat_dir
                if res.tmdb_id not in series_seen:
                    cat_counts[cat_dir] += 1
                series_seen[res.tmdb_id] = res
                show_dir = os.path.join(series_root, cat_dir, res.folder_name)

                tv_plan = r.get("tv_file_plan") or _precompute_tv_file_plan(
                    resolver, res, r["videos"], r.get("sha1_file_map") or {},
                    r["kind"], r["label"], cfg.sha1_use_std_filename, cfg.strip_movie_chinese,
                )
                video_target_dir: dict[str, str] = {}
                vid_stem_map = {}
                washed_tv_vpaths: set[str] = set()
                smap = r.get("sha1_file_map") or {}
                for vp, rel, sz in r["videos"]:
                    orig_fn = os.path.basename(vp)
                    if vp in washed_src_videos:
                        w_vp, _, w_rsn = washed_src_videos[vp]
                        washed_tv_vpaths.add(vp)
                        op_w = {
                            "act": "delete", "src": vp, "dst": "",
                            "reason": f"洗版淘汰({w_rsn})", "is_video": False,
                            "is_wash": True, "wash_winner_src": w_vp,
                        }
                        cur_ops.append(op_w)
                        all_ops_flat.append(op_w)
                        continue
                    season_num, qdir, new_fn = tv_plan[vp]
                    dst_dir = os.path.join(show_dir, f"S{season_num:02d}", qdir)
                    srec = smap.get(vp) or {}
                    ep_num = srec.get("ep_num")
                    if ep_num is None:
                        _, eps_p = parse_episodes(new_fn)
                        ep_num = eps_p[0] if eps_p else None
                    vsha = _resolve_src_sha1(vp, sz)
                    v_meta = {
                        "orig_name": orig_fn,
                        "season_num": int(season_num),
                        "ep_num": int(ep_num) if ep_num is not None else None,
                        "quality_dir": qdir,
                        "sha1": vsha,
                        "size": sz,
                    }
                    final_p = _plan_op(
                        cur_ops, vp, os.path.join(dst_dir, new_fn),
                        f"剧集[{cat_dir}/{res.source_layer}]", is_video=True, src_size=sz,
                        op_meta=v_meta, dup_bucket=cur_dups,
                    )
                    video_target_dir[vp] = dst_dir
                    final_fn = os.path.basename(final_p)
                    if final_fn != orig_fn:
                        vid_stem_map[os.path.splitext(orig_fn)[0]] = os.path.splitext(final_fn)[0]
                    for old_del_op in washed_old_deletes_by_winner.pop(vp, ()):
                        cur_ops.append(old_del_op)
                        all_ops_flat.append(old_del_op)

                all_tv_vpaths = [vp for vp, _, _ in r["videos"]]
                vpaths = list(video_target_dir.keys())
                if cfg.keep_subtitles:
                    for sp, _, sz in r["subs"]:
                        owner_all = match_sidecar(sp, all_tv_vpaths)
                        if owner_all in washed_tv_vpaths and owner_all not in video_target_dir:
                            w_vp, _, w_rsn = washed_src_videos[owner_all]
                            op_ws = {
                                "act": "delete", "src": sp, "dst": "",
                                "reason": f"洗版淘汰附属字幕({w_rsn})", "is_video": False,
                                "is_wash": True, "wash_winner_src": w_vp,
                            }
                            cur_ops.append(op_ws)
                            all_ops_flat.append(op_ws)
                            continue
                        owner = match_sidecar(sp, vpaths)
                        s_dst_dir = video_target_dir.get(owner, show_dir)
                        sfn = os.path.basename(sp)
                        sst = os.path.splitext(sfn)[0]
                        for ost, nst in sorted(vid_stem_map.items(), key=lambda x: -len(x[0])):
                            if sst == ost or sst.startswith(ost + "."):
                                sfn = nst + sfn[len(ost):]
                                break
                        _plan_op(cur_ops, sp, os.path.join(s_dst_dir, sfn), "剧集外挂字幕", src_size=sz, dup_bucket=cur_dups)

                for ep, rel, sz in r["extras"]:
                    if cfg.clean_junk and MOVIE_SAMPLE_RE.search(rel):
                        op_del = {"act": "delete", "src": ep, "dst": "", "reason": "sample", "is_video": False}
                        cur_ops.append(op_del)
                        all_ops_flat.append(op_del)
                    else:
                        _plan_op(cur_ops, ep, os.path.join(show_dir, EXTRAS_DIR, os.path.basename(ep)), "剧集花絮保留", src_size=sz, dup_bucket=cur_dups)

                for op_, _, sz in r["others"]:
                    _plan_op(cur_ops, op_, os.path.join(show_dir, os.path.basename(op_)), "其他大文件保留", src_size=sz, dup_bucket=cur_dups)
                if cfg.clean_junk:
                    for jp, _, _ in r["junk"]:
                        op_del = {"act": "delete", "src": jp, "dst": "", "reason": "清理旧元数据", "is_video": False}
                        cur_ops.append(op_del)
                        all_ops_flat.append(op_del)

            # 构造离线库实时沉淀所需的结构化元信息（仅零风险且非跨单元启发式对齐的定案单元）
            sink_meta = None
            is_heuristic_aligned = (res.note or "").startswith("[跨单元一致性对齐]")
            if not res.risks and not res.fatal_risks and res.status in ("ok", "fixed") and not is_heuristic_aligned:
                sink_meta = {
                    "unit_label": r["label"],
                    "dir_label": r.get("dir_label") or "",
                    "parent_label": r.get("parent_label") or "",
                    "media_type": res.media_type,
                    "tmdb_id": int(res.tmdb_id),
                    "title_best": res.title_best,
                    "year": res.year,
                    "folder_name": res.folder_name,
                    "series_category": res.series_category if res.media_type == "tv" else "",
                    "source_layer": res.source_layer,
                    "score": float(res.score or 0.0),
                    "has_id_anchor": bool(r.get("has_id_anchor", False)),
                    "all_titles": list(dict.fromkeys([t for t in ([res.title_best] + list(res.all_titles) + list(res.title_hints)) if t]))[:24],
                }

            _ui_cat = (
                f"tv:{res.series_category}" if res.media_type == "tv"
                else ("concert" if res.is_concert else "movie")
            )
            unit_ops_list.append({
                "label": r["label"],
                "tmdb_id": res.tmdb_id,
                "source_layer": res.source_layer,
                "resolved": res,
                "sink_meta": sink_meta,
                "dup_in_library": cur_dups,
                "ops": cur_ops,
                "ui": {
                    "kind": res.media_type,
                    "status": st,
                    "category": _ui_cat,
                    "folder_name": res.folder_name,
                    "title": res.title_best,
                    "year": res.year,
                    "risks": list(res.risks or []),
                    "fatal_risks": list(res.fatal_risks or []),
                    "is_concert": bool(res.is_concert),
                    "source_layer": res.source_layer,
                    "note": res.note or "",
                },
            })

        # ---------- 报告输出 ----------
        if fixed_notes:
            emit(f" [1. 刮削匹配 / 修正明细] ({len(fixed_notes)} 项)")
            for lb, res in fixed_notes[:60]:
                tag = f"剧集/{res.series_category}" if res.media_type == "tv" else (cfg.concert_root_name if res.is_concert else cfg.movie_root_name)
                emit(f"   ★ {lb}  ->  {tag}/{res.folder_name}  [{res.source_layer}] {res.note}")
            if len(fixed_notes) > 60:
                emit(f"   ... 其余 {len(fixed_notes) - 60} 项省略（可加 --save-report 查看完整清单）")
            emit("-" * w)

        if review_items:
            emit(f" [2. 高风险待人工复核 -> {REVIEW_DIR}/] ({len(review_items)} 项)")
            for r in review_items:
                emit(f"   ⚑ {r['label']}  | 风险: {'; '.join(r['resolved'].risks)}")
            emit("-" * w)

        if unmatched_items:
            emit(f" [3. 未匹配保护 -> {UNMATCHED_DIR}/] ({len(unmatched_items)} 项)")
            for r in unmatched_items:
                emit(f"   ⚠ {r['label']}  | {r['note']}")
            emit("-" * w)

        if skip_items:
            emit(f" [4. 原盘/压缩包跳过保护] ({len(skip_items)} 项)")
            for r in skip_items:
                emit(f"   🛡 {r['label']}  | {r['note']}")
            emit("-" * w)

        if error_items:
            emit(f" [5. 单元异常原地保留] ({len(error_items)} 项)")
            for r in error_items:
                emit(f"   ✖ {r['label']}  | {r['note']}")
            emit("-" * w)

        if wash_report_items:
            wash_bytes = sum(int(x.get("loser_size") or 0) for x in wash_report_items)
            emit(f" [6. 自动洗版 / 同指纹去重淘汰] ({len(wash_report_items)} 个视频，预计释放 {human_size(wash_bytes)})")
            for wi in wash_report_items[:60]:
                emit(
                    f"   ✗ [{wi['folder']}] {wi['loser_name']} ({human_size(wi['loser_size'])}) "
                    f" <- 保留 {wi['winner_name']} ({human_size(wi['winner_size'])}) | {wi['reason']}"
                )
            if len(wash_report_items) > 60:
                emit(f"   ... 其余 {len(wash_report_items) - 60} 项省略（可加 --save-report 查看完整清单）")
            emit("-" * w)

        act_cnt = Counter(o["act"] for o in all_ops_flat)
        wash_del_cnt = sum(1 for o in all_ops_flat if o["act"] == "delete" and o.get("is_wash"))
        junk_del_cnt = act_cnt["delete"] - wash_del_cnt
        cat_summary = ", ".join(f"{k}:{v}" for k, v in sorted(cat_counts.items())) or "无"
        err_tail = f" | 异常 {len(error_items)}" if error_items else ""
        dup_tail = f" | 库内已存在同文件跳过 {dup_in_library_cnt}" if dup_in_library_cnt else ""
        concert_tail = f" | 演唱会 {len(concerts_seen)} 部" if concerts_seen else ""
        emit(f" 汇总: 电影 {len(movies_seen)} 部{concert_tail} | 剧集 {len(series_seen)} 部 ({cat_summary}) | 待复核 {len(review_items)} | 未匹配 {len(unmatched_items)} | 跳过原盘 {len(skip_items)}{err_tail}")

        l0_parts = []
        if sha1_provider and sha1_provider.enabled:
            l0_parts.append(f"L0 SHA1命中 {resolver.meta.stats['l0_sha1_hits']}")
        if cfg.use_name_size_l0 and resolver.meta.stats.get("l0_name_size_hits", 0) > 0:
            l0_parts.append(f"L0.5 名+大小命中 {resolver.meta.stats['l0_name_size_hits']}")
        if cfg.use_name_size_l0 and resolver.meta.stats.get("l0_size_hits", 0) > 0:
            l0_parts.append(f"L0.5 唯一大小命中 {resolver.meta.stats['l0_size_hits']}")
        l0_prefix = (" | ".join(l0_parts) + " | ") if l0_parts else ""
        tmdb_cache_tail = ""
        if getattr(resolver.tmdb, "cache_hits", 0) > 0:
            tmdb_cache_tail = f" (缓存命中 {resolver.tmdb.cache_hits})"
        emit(
            f" 数据源: {l0_prefix}离线L1命中 {resolver.meta.stats['l1_hits']} | 离线L2跳板 {resolver.meta.stats['l2_bridge_hits']} | "
            f"TMDB API {resolver.tmdb.api_calls} 次{tmdb_cache_tail} | 豆瓣 API {resolver.douban.api_calls} 次"
        )
        emit(
            f" 计划操作: 移动 {act_cnt['move']} | 待复核移入 {act_cnt['review']} | 未匹配移入 {act_cnt['park']} | "
            f"洗版淘汰 {wash_del_cnt} | 清理杂项 {junk_del_cnt}{dup_tail} | 分析耗时 {time.time() - t0:.1f}s"
        )

        plan_path = ""
        if save_plan and not apply:
            plan_path = save_preview_plan(
                dest_root,
                scan_root,
                run_id,
                unit_ops_list,
                fs=(fs if fs.kind != "local" else None),
                report_dir=eff_report_dir,
                plan_filename=plan_filename,
                extra=plan_extra,
            )
            emit(f" 预览计划已保存: {plan_path}（确认无误后可用 --apply-plan 直接执行）")

        # ---------- 执行（按单元原子执行 + 实时写 ops.jsonl + 成功后统一提交延后回写与沉淀） ----------
        done = Counter()
        errs = 0
        empty_rm = 0
        ops_log_path = ""
        if apply:
            t1 = time.time()
            if executor is None:
                raise RuntimeError("hub115 115 整理执行阶段必须传入 P115Executor")
            done, errs, empty_rm, ops_log_path = executor(
                unit_ops=unit_ops_list,
                scan_root=scan_root,
                dest_root=dest_root,
                run_id=run_id,
                commit_wb_fn=resolver.commit_writeback,
                sink_fn=sink_fn,
                emit=emit,
                report_dir=eff_report_dir,
            )
            emit("-" * w)
            sink_sha_cnt = resolver.meta.stats.get("sink_sha1", 0)
            sink_alias_cnt = resolver.meta.stats.get("sink_live_aliases", 0)
            sink_tail = f" | 沉淀指纹 {sink_sha_cnt} / 活别名 {sink_alias_cnt}" if (sink_sha_cnt or sink_alias_cnt) else ""
            emit(
                f" 执行完成: 移动 {done['move']} | 待复核 {done['review']} | 未匹配 {done['park']} | "
                f"跳过重复 {done['skipped_dup']} | 清理杂项 {done['delete']} | 清理空目录 {empty_rm} | "
                f"安全回写 {resolver.meta.stats['writebacks']} 条{sink_tail} | 失败 {errs} | 用时 {time.time() - t1:.1f}s"
            )
            emit(f" 回滚凭证: run_id={run_id} | 操作日志: {ops_log_path}")
        emit("=" * w)

        if save_report:
            os.makedirs(eff_report_dir, exist_ok=True)
            prefix = "tidy_115" if fs.kind == "p115" else "tidy"
            rpath = os.path.join(eff_report_dir, f"{prefix}_{'apply' if apply else 'preview'}_{run_id}.txt")
            with open(rpath, "w", encoding="utf-8") as fp:
                fp.write("\n".join(lines) + "\n")
            print(f"报告已保存: {rpath}")

        wash_bytes_total = sum(int(x.get("loser_size") or 0) for x in wash_report_items)
        return {
            "run_id": run_id,
            "units_total": len(units),
            "movies": len(movies_seen),
            "concerts": len(concerts_seen),
            "series": len(series_seen),
            "series_cats": dict(cat_counts),
            "review": len(review_items),
            "unmatched": len(unmatched_items),
            "skip_disc": len(skip_items),
            "errors": errs + len(error_items),
            "wash_count": len(wash_report_items),
            "wash_bytes": wash_bytes_total,
            "wash_del_ops": wash_del_cnt,
            "junk_del_ops": junk_del_cnt,
            "dup_in_library": dup_in_library_cnt,
            "ops": dict(act_cnt),
            "done": dict(done),
            "ops_log": ops_log_path,
            "plan_path": plan_path,
            "elapsed_sec": round(time.time() - t0, 2),
            "source_stats": {
                "l0_sha1": int(resolver.meta.stats.get("l0_sha1_hits", 0)),
                "l0_name_size": int(resolver.meta.stats.get("l0_name_size_hits", 0)),
                "l0_size": int(resolver.meta.stats.get("l0_size_hits", 0)),
                "l1": int(resolver.meta.stats.get("l1_hits", 0)),
                "l2_bridge": int(resolver.meta.stats.get("l2_bridge_hits", 0)),
                "tmdb_api": int(getattr(resolver.tmdb, "api_calls", 0)),
                "tmdb_cache": int(getattr(resolver.tmdb, "cache_hits", 0)),
                "douban_api": int(getattr(resolver.douban, "api_calls", 0)),
            },
            "wash_items_preview": wash_report_items[:200],
            "skip_items_preview": [{"label": r["label"], "note": r.get("note", "")} for r in skip_items[:100]],
            "error_items_preview": [{"label": r["label"], "note": r.get("note", "")} for r in error_items[:100]],
        }
