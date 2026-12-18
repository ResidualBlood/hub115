# -*- coding: utf-8 -*-
"""
单作品错刮修正引擎（reidentify）：
  - 右键 115 任意错刮文件夹或单个视频文件，支持粘贴 TMDB/IMDb 链接/ID 或自由关键词搜索；
  - 精准拉取候选卡片（离线主库 + TMDB 在线），允许人工切换类型（电影 / 演唱会 / 剧集 10 分类）；
  - 复用 DriveService 统一写通道执行：自动拆包错套的 S01/1080p 子目录、剥离误加的 S01E00 前缀、
    归位到同批次的 电影/演唱会/剧集/<CAT>/（或原地改名）、安全清理彻底为空的原目录、
    并按需沉淀作品元数据与视频 SHA-1 回离线主库（Emby 受控目录同步触发 STRM + 局部刷新）。
"""

from __future__ import annotations

import os
import re
import uuid
from collections import defaultdict
from typing import Any, Optional

from ..core.db import connect
from ..drive.scope import check_protected_node, load_mapping_scopes
from ..drive.service import DriveConflictError, DriveError
from .engine.meta_store import MetaStore
from .engine.online_api import TMDBClient
from .engine.parser import (
    SUB_EXTS,
    VIDEO_EXTS,
    build_queries,
    detect_quality,
    is_extra,
    norm,
    parse_release,
    safe_name,
    title_sim,
)
from .engine.resolver import (
    VALID_SERIES_CATS,
    _normalize_countries,
    build_folder_name,
    classify_series_category_from_local,
    classify_series_category_from_tmdb,
    detect_is_concert,
    extract_tmdb_titles_by_tier,
    strip_season_title,
    tmdb_item_year,
)
from .guards import TidyError
from .metadb import metadb_status
from .settings import get_tidy_paths, resolve_active_metadb_path

_TMDB_URL_RE = re.compile(r"themoviedb\.org/(movie|tv)/(\d+)", re.I)
_IMDB_ID_RE = re.compile(r"\b(tt\d{6,10})\b", re.I)
_TMDB_EXPLICIT_RE = re.compile(r"^(?:tmdb[\s:\-_#]*)(\d{1,9})$", re.I)
_BAD_MOVIE_EP_PREFIX_RE = re.compile(
    r"^(?:S\d{1,2}E\d{1,3}(?:[-–]E?\d{1,3})?|E\d{1,3})\s*[-–—]\s+",
    re.I,
)
_SEASON_DIR_RE = re.compile(r"^(?:S\d{1,2}|Season\s*\d{1,2}|Specials|SP)$", re.I)
_QUAL_DIR_RE = re.compile(
    r"^(?:2160p|1080p|720p|480p|576p|4k|remux|bluray|web-dl)(?:[._-](?:dv|hdr|hdr10|hdr10\+|remux|encode|sdr))*$",
    re.I,
)
_EXTRA_DIR_NAMES = {"extras", "extra", "featurettes", "behind the scenes", "deleted scenes", "trailers", "samples", "sample"}
_MAX_SCAN_ITEMS = 400


def _make_tmdb_client(app: Any) -> TMDBClient:
    td = app.cfg.tidy
    paths = get_tidy_paths(app.cfg, ensure=True)
    return TMDBClient(
        td.tmdb_api_key,
        language=td.tmdb_language,
        proxy=td.proxy,
        cache_db_path=str(paths.cache_db_path),
    )


def _open_metadb(app: Any, *, writeback: bool = False) -> Optional[MetaStore]:
    mode, mpath = resolve_active_metadb_path(app.cfg)
    if mode == "off" or not mpath or not os.path.isfile(mpath):
        return None
    try:
        return MetaStore(mpath, writeback=writeback)
    except Exception:
        return None


def _list_all_children(drive: Any, cid: str, *, force: bool = False, cap: int = _MAX_SCAN_ITEMS) -> list[dict[str, Any]]:
    """
    列举目录全部直接子项：
      - force=False：走 DriveService.list_dir（内存/磁盘树 0 API 优先）；
      - force=True：走无损单目录实时拉取 list_children_live（拉一层并对账进树），绝不触发删盘 / 整树淘汰。
    """
    if force and hasattr(drive, "list_children_live"):
        return list(drive.list_children_live(cid, cap=cap))[:cap]
    out: list[dict[str, Any]] = []
    off = 0
    while len(out) < cap:
        res = drive.list_dir(cid, offset=off, limit=200, order="file_name", asc=True, force=force)
        items = list(res.get("items") or [])
        out.extend(items)
        total = int(res.get("count") or len(out))
        off += len(items)
        if not items or off >= total:
            break
    return out[:cap]


def _scan_work_entries(drive: Any, root_item: dict[str, Any]) -> dict[str, Any]:
    """扫描待修正作品目录（或单文件）内的视频/字幕/花絮/子目录结构。"""
    fid = str(root_item["id"])
    is_dir = bool(root_item.get("is_dir"))
    videos: list[dict[str, Any]] = []
    subtitles: list[dict[str, Any]] = []
    extras: list[dict[str, Any]] = []
    others: list[dict[str, Any]] = []
    subdirs: list[dict[str, Any]] = []
    has_season_nested = False
    truncated = False

    def _classify_file(f: dict[str, Any], rel_dirs: tuple[str, ...], in_extra: bool) -> None:
        name = str(f.get("name") or "")
        ext = os.path.splitext(name)[1].lower()
        rel_path = "/".join((*rel_dirs, name)) if rel_dirs else name
        entry = {
            "id": str(f.get("id") or ""),
            "parent_id": str(f.get("parent_id") or ""),
            "name": name,
            "rel_path": rel_path,
            "rel_dirs": list(rel_dirs),
            "size": int(f.get("size") or 0),
            "sha1": str(f.get("sha1") or "").upper(),
            "pickcode": str(f.get("pickcode") or ""),
            "ext": ext,
        }
        if in_extra or (ext in VIDEO_EXTS and is_extra(name)):
            extras.append(entry)
        elif ext in VIDEO_EXTS:
            videos.append(entry)
        elif ext in SUB_EXTS:
            subtitles.append(entry)
        else:
            others.append(entry)

    if not is_dir:
        _classify_file(root_item, (), False)
    else:
        stack: list[tuple[str, tuple[str, ...], bool]] = [(fid, (), False)]
        visited: set[str] = {fid}
        total_seen = 0
        while stack:
            cur_cid, rel_dirs, in_ex = stack.pop()
            if len(rel_dirs) >= 6:
                continue
            kids = _list_all_children(drive, cur_cid, force=False, cap=_MAX_SCAN_ITEMS)
            for it in kids:
                total_seen += 1
                if total_seen > _MAX_SCAN_ITEMS:
                    truncated = True
                    break
                iid = str(it.get("id") or "")
                nm = str(it.get("name") or "")
                if it.get("is_dir"):
                    if iid and iid not in visited:
                        visited.add(iid)
                        subdirs.append({"id": iid, "parent_id": cur_cid, "name": nm, "rel_dirs": list((*rel_dirs, nm))})
                        if not in_ex and (_SEASON_DIR_RE.match(nm.strip()) or _QUAL_DIR_RE.match(nm.strip())):
                            has_season_nested = True
                        child_ex = in_ex or (nm.strip().lower() in _EXTRA_DIR_NAMES)
                        stack.append((iid, (*rel_dirs, nm), child_ex))
                else:
                    _classify_file(it, rel_dirs, in_ex)
            if truncated:
                break

    bad_ep_prefixes = [
        f["name"]
        for f in (videos + subtitles)
        if _BAD_MOVIE_EP_PREFIX_RE.match(f["name"])
    ]
    return {
        "videos": videos,
        "subtitles": subtitles,
        "extras": extras,
        "others": others,
        "subdirs": subdirs,
        "has_season_nested": has_season_nested,
        "bad_ep_prefixes": bad_ep_prefixes,
        "truncated": truncated,
    }


def _detect_batch_root(parent_paths: list[dict[str, str]], cfg: Any) -> Optional[dict[str, Any]]:
    """
    从父级祖先链推导是否位于已整理批次目录下：
      - .../批次目录/电影
      - .../批次目录/演唱会
      - .../批次目录/_review 或 _unmatched
      - .../批次目录/剧集/<ANI|CHN|ENG|...>
      - .../批次目录/剧集
    返回 { cid, path, name, current_role, current_cat } 或 None。
    """
    if not parent_paths:
        return None
    defs = cfg.tidy.defaults
    movie_nm = getattr(defs, "movie_root_name", "电影") or "电影"
    concert_nm = getattr(defs, "concert_root_name", "演唱会") or "演唱会"
    series_nm = getattr(defs, "series_root_name", "剧集") or "剧集"
    review_nm = getattr(defs, "review_dir_name", "_review") or "_review"
    unmatched_nm = getattr(defs, "unmatched_dir_name", "_unmatched") or "_unmatched"

    def _path_str(nodes: list[dict[str, str]]) -> str:
        return "/" + "/".join(str(n.get("name") or "") for n in nodes if n.get("name"))

    last = parent_paths[-1]
    last_nm = str(last.get("name") or "").strip()
    last_up = last_nm.upper()
    last_low = last_nm.lower()

    # 情形 1：.../批次目录/剧集/<CAT>
    if len(parent_paths) >= 3 and last_up in VALID_SERIES_CATS:
        prev = parent_paths[-2]
        prev_nm = str(prev.get("name") or "").strip()
        if prev_nm == series_nm or prev_nm.lower() in ("series", "tv"):
            root_nodes = parent_paths[:-2]
            root = root_nodes[-1]
            return {
                "cid": str(root.get("cid") or "0"),
                "name": str(root.get("name") or ""),
                "path": _path_str(root_nodes),
                "current_role": "tv",
                "current_cat": last_up,
            }

    # 情形 2：.../批次目录/(电影|演唱会|剧集|_review|_unmatched)
    role = ""
    if last_nm == movie_nm or last_low in ("movies", "movie"):
        role = "movie"
    elif last_nm == concert_nm or last_low in ("concerts", "concert"):
        role = "concert"
    elif last_nm == series_nm or last_low in ("series", "tv"):
        role = "tv"
    elif last_nm == review_nm or last_low == "_review":
        role = "review"
    elif last_nm == unmatched_nm or last_low == "_unmatched":
        role = "unmatched"

    if role and len(parent_paths) >= 2:
        root_nodes = parent_paths[:-1]
        root = root_nodes[-1]
        return {
            "cid": str(root.get("cid") or "0"),
            "name": str(root.get("name") or ""),
            "path": _path_str(root_nodes),
            "current_role": role,
            "current_cat": "",
        }
    return None


def _check_protected(app: Any, *, cid: str, full_path: str, is_dir: bool) -> Optional[str]:
    cfg = app.cfg
    try:
        conn = connect(cfg.db_path, readonly=True)
    except Exception:
        conn = None
    try:
        scopes = load_mapping_scopes(conn, cfg)
        return check_protected_node(scopes, cid=cid, full_path=full_path, is_dir=is_dir)
    finally:
        if conn is not None:
            conn.close()


def inspect_target(app: Any, fid: str) -> dict[str, Any]:
    """探测待修正的 115 文件夹/单文件信息、内部视频与推荐搜索词。"""
    fid_s = str(fid or "").strip()
    if not fid_s or fid_s == "0":
        raise TidyError("请选择具体的文件或文件夹进行修正", status=400)
    try:
        info = app.drive.get_item_info(fid_s)
    except DriveError as exc:
        raise TidyError(str(exc), status=exc.status) from exc

    parent_paths = list(info.get("paths") or [])
    parent_cid = str(parent_paths[-1].get("cid") or "0") if parent_paths else "0"
    base_p = "/" + "/".join(str(n.get("name") or "") for n in parent_paths if n.get("name"))
    name = str(info.get("name") or "")
    full_path = (base_p.rstrip("/") + "/" + name) if base_p != "/" else ("/" + name)
    is_dir = bool(info.get("is_dir"))

    if not is_dir:
        ext = os.path.splitext(name)[1].lower()
        if ext not in VIDEO_EXTS:
            raise TidyError("仅支持对文件夹或视频文件执行修正识别", status=400)

    scope = info.get("scope") or {}
    lock_reason = _check_protected(app, cid=fid_s, full_path=full_path, is_dir=is_dir)
    if lock_reason:
        raise TidyError(lock_reason, status=403)

    scan = _scan_work_entries(app.drive, {
        "id": fid_s,
        "parent_id": parent_cid,
        "name": name,
        "is_dir": is_dir,
        "size": int(info.get("size") or 0),
        "sha1": str(info.get("sha1") or ""),
        "pickcode": str(info.get("pickcode") or ""),
    })

    # 从内部视频文件名提取最干净的默认搜索词与年份（绕开外层错刮目录名上的旧 {tmdb-xxx}！）
    sample_names = []
    for v in scan["videos"][:5]:
        cleaned = _BAD_MOVIE_EP_PREFIX_RE.sub("", v["name"])
        sample_names.append(cleaned)
    if not sample_names:
        sample_names.append(re.sub(r"\s*\{(?:tmdb|imdb|tvdb)-\w+\}", "", name, flags=re.I).strip())

    queries = build_queries(sample_names)
    suggested_query = ""
    suggested_year: Optional[int] = None
    if queries:
        suggested_query = queries[0][0]
        for _, _, y in queries:
            if y:
                suggested_year = int(y)
                break
    if not suggested_query:
        pr = parse_release(sample_names[0])
        suggested_query = (pr.get("title_en") or pr.get("title_zh") or name).strip()
        suggested_year = pr.get("year")

    # 推测建议搜索类型：多个视频或带季集号倾向 tv，否则 auto
    has_ep_sig = any(parse_release(v["name"]).get("season") is not None or parse_release(v["name"]).get("episodes") for v in scan["videos"][:5])
    if len(scan["videos"]) >= 2 and has_ep_sig:
        suggested_type = "tv"
    elif len(scan["videos"]) == 1 and not scan["bad_ep_prefixes"]:
        suggested_type = "movie"
    else:
        suggested_type = "auto"

    batch_root = _detect_batch_root(parent_paths, app.cfg)
    # Emby 受控目录内默认只允许原地重命名整理（跨库迁移请使用合并功能）
    if scope.get("controlled"):
        batch_root = None

    mdb = metadb_status(app.cfg)
    defs = app.cfg.tidy.defaults

    return {
        "ok": True,
        "item": {
            "id": fid_s,
            "parent_id": parent_cid,
            "name": name,
            "is_dir": is_dir,
            "full_path": full_path,
            "parent_path": base_p if base_p != "/" else "/",
            "size": int(info.get("size") or 0),
        },
        "scope": scope,
        "batch_root": batch_root,
        "layout_names": {
            "movie": defs.movie_root_name or "电影",
            "concert": defs.concert_root_name or "演唱会",
            "series": defs.series_root_name or "剧集",
        },
        "summary": {
            "video_count": len(scan["videos"]),
            "subtitle_count": len(scan["subtitles"]),
            "extra_count": len(scan["extras"]),
            "other_count": len(scan["others"]),
            "subdir_count": len(scan["subdirs"]),
            "has_season_nested": scan["has_season_nested"],
            "bad_ep_prefix_count": len(scan["bad_ep_prefixes"]),
            "truncated": scan["truncated"],
            "sample_videos": [
                {"name": v["name"], "rel_path": v["rel_path"], "size": v["size"]}
                for v in scan["videos"][:8]
            ],
        },
        "suggested_query": suggested_query,
        "suggested_year": suggested_year,
        "suggested_type": suggested_type,
        "tmdb_ready": bool(app.cfg.tidy.tmdb_api_key and app.cfg.tidy.tmdb_api_key != "YOUR_TMDB_API_KEY_OR_V4_BEARER_TOKEN"),
        "metadb_writable": bool(mdb.get("ready") and mdb.get("writable")),
    }


def _candidate_from_tmdb_detail(d: dict[str, Any], is_tv: bool, *, source: str = "tmdb") -> dict[str, Any]:
    tid = int(d["id"])
    t_zh, t_en, t_orig = extract_tmdb_titles_by_tier(d, is_tv)
    title_best = t_zh or t_en or t_orig or f"TMDB-{tid}"
    if is_tv:
        title_best = strip_season_title(title_best) or title_best
    yr = tmdb_item_year(d, is_tv)
    ext = d.get("external_ids") or {}
    imdb_id = (d.get("imdb_id") or ext.get("imdb_id") or "").strip().lower()
    genres = [g.get("name") for g in (d.get("genres") or []) if isinstance(g, dict) and g.get("name")]
    gids = {g.get("id") for g in (d.get("genres") or []) if isinstance(g, dict) and g.get("id")}
    core_titles = [t for t in (title_best, t_zh, t_en, t_orig) if t]
    is_conc = (not is_tv) and detect_is_concert(core_titles, genres=genres, genre_ids=gids)
    series_cat = classify_series_category_from_tmdb(d) if is_tv else ""
    poster = str(d.get("poster_path") or "").strip()
    overview = str(d.get("overview") or "").strip()
    if len(overview) > 140:
        overview = overview[:140] + "…"
    return {
        "tmdb_id": tid,
        "imdb_id": imdb_id,
        "media_type": "tv" if is_tv else ("concert" if is_conc else "movie"),
        "tmdb_media_type": "tv" if is_tv else "movie",
        "series_cat": series_cat,
        "title_best": title_best,
        "title_en": t_en or "",
        "title_original": t_orig or "",
        "year": yr,
        "folder_name": build_folder_name(title_best, yr, tid, is_tv),
        "genres": genres,
        "votes": int(d.get("vote_count") or 0),
        "rating": round(float(d.get("vote_average") or 0.0), 1),
        "poster_url": f"https://image.tmdb.org/t/p/w185{poster}" if poster.startswith("/") else "",
        "overview": overview,
        "tmdb_url": f"https://www.themoviedb.org/{'tv' if is_tv else 'movie'}/{tid}",
        "imdb_url": f"https://www.imdb.com/title/{imdb_id}/" if imdb_id else "",
        "source": source,
    }


def _candidate_from_local_rec(rec: dict[str, Any]) -> Optional[dict[str, Any]]:
    tid = rec.get("tmdb_id")
    if not tid:
        return None
    is_tv = rec.get("media_type") == "tv"
    title_best = (
        rec.get("title_best_zh")
        or rec.get("title_tmdb_zh")
        or rec.get("title_douban_zh")
        or rec.get("title_en")
        or rec.get("title_original")
        or f"TMDB-{tid}"
    )
    if is_tv:
        title_best = strip_season_title(title_best) or title_best
    yr = rec.get("year")
    genres = list(rec.get("genres") or [])
    core_titles = [t for t in (rec.get("title_best_zh"), rec.get("title_tmdb_zh"), rec.get("title_douban_zh"), rec.get("title_en"), rec.get("title_original")) if t]
    is_conc = (not is_tv) and detect_is_concert(core_titles, genres=genres)
    series_cat = (classify_series_category_from_local(rec) or "OTS") if is_tv else ""
    poster = str(rec.get("poster_tmdb") or "").strip()
    imdb_id = str(rec.get("imdb_id") or "").strip().lower()
    overview = str(rec.get("overview_zh") or "").strip()
    if len(overview) > 140:
        overview = overview[:140] + "…"
    return {
        "tmdb_id": int(tid),
        "imdb_id": imdb_id,
        "media_type": "tv" if is_tv else ("concert" if is_conc else "movie"),
        "tmdb_media_type": "tv" if is_tv else "movie",
        "series_cat": series_cat,
        "title_best": title_best,
        "title_en": str(rec.get("title_en") or ""),
        "title_original": str(rec.get("title_original") or ""),
        "year": int(yr) if yr else None,
        "folder_name": build_folder_name(title_best, int(yr) if yr else None, int(tid), is_tv),
        "genres": genres,
        "votes": int(rec.get("tmdb_votes") or 0),
        "rating": round(float(rec.get("tmdb_rating") or 0.0), 1),
        "poster_url": f"https://image.tmdb.org/t/p/w185{poster}" if poster.startswith("/") else "",
        "overview": overview,
        "tmdb_url": f"https://www.themoviedb.org/{'tv' if is_tv else 'movie'}/{int(tid)}",
        "imdb_url": f"https://www.imdb.com/title/{imdb_id}/" if imdb_id else "",
        "source": "offline",
    }


def search_candidates(app: Any, body: dict[str, Any]) -> dict[str, Any]:
    """支持 TMDB 链接/ID、IMDb 链接/ID、自由关键词+年份检索作品候选列表。"""
    raw_q = str(body.get("query") or "").strip()
    if not raw_q:
        raise TidyError("请输入片名、TMDB 链接/ID 或 IMDb 链接/ID", status=400)
    raw_yr = str(body.get("year") or "").strip()
    year: Optional[int] = int(raw_yr) if re.match(r"^(?:19|20)\d{2}$", raw_yr) else None
    mtype = str(body.get("media_type") or "auto").strip().lower()
    if mtype not in ("auto", "movie", "tv"):
        mtype = "auto"

    tmdb = _make_tmdb_client(app)
    meta = _open_metadb(app, writeback=False)
    results: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, int]] = set()
    detected_mode = "keyword"

    def _add(cand: Optional[dict[str, Any]], *, priority: float = 0.0) -> None:
        if not cand:
            return
        k = (cand["tmdb_media_type"], int(cand["tmdb_id"]))
        if k in seen_keys:
            return
        seen_keys.add(k)
        cand["_prio"] = priority
        results.append(cand)

    try:
        # 1) TMDB 链接直接锚定
        m_url = _TMDB_URL_RE.search(raw_q)
        if m_url:
            detected_mode = "tmdb_url"
            is_tv = m_url.group(1).lower() == "tv"
            tid = int(m_url.group(2))
            if tmdb.enabled:
                d = tmdb.tv_details(tid) if is_tv else tmdb.movie_details(tid)
                if d:
                    _add(_candidate_from_tmdb_detail(d, is_tv, source="tmdb"), priority=10.0)
            if not results and meta is not None:
                rec = meta.get_by_tmdb(tid, "tv" if is_tv else "movie")
                if rec:
                    _add(_candidate_from_local_rec(rec), priority=9.0)

        # 2) IMDb 链接或 ttXXXXXXX 精确锚定
        elif _IMDB_ID_RE.search(raw_q):
            detected_mode = "imdb_id"
            imdb_id = _IMDB_ID_RE.search(raw_q).group(1).lower()
            if meta is not None:
                for ct in (("movie", "tv") if mtype == "auto" else (mtype,)):
                    rec = meta.get_by_imdb(imdb_id, ct)
                    if rec:
                        _add(_candidate_from_local_rec(rec), priority=9.5)
            if tmdb.enabled:
                found = tmdb.find_imdb(imdb_id)
                for is_tv, arr_k in ((False, "movie_results"), (True, "tv_results")):
                    if mtype == "movie" and is_tv:
                        continue
                    if mtype == "tv" and not is_tv:
                        continue
                    for it in (found.get(arr_k) or [])[:3]:
                        tid = it.get("id")
                        if not tid:
                            continue
                        d = tmdb.tv_details(int(tid)) if is_tv else tmdb.movie_details(int(tid))
                        if d:
                            _add(_candidate_from_tmdb_detail(d, is_tv, source="tmdb_imdb"), priority=10.0)

        # 3) 显式 TMDB ID（tmdb-750253 或纯数字）
        elif _TMDB_EXPLICIT_RE.match(raw_q):
            detected_mode = "tmdb_id"
            tid = int(_TMDB_EXPLICIT_RE.match(raw_q).group(1))
            types_to_try = [False, True] if mtype == "auto" else [mtype == "tv"]
            for is_tv in types_to_try:
                added = False
                if tmdb.enabled:
                    d = tmdb.tv_details(tid) if is_tv else tmdb.movie_details(tid)
                    if d:
                        _add(_candidate_from_tmdb_detail(d, is_tv, source="tmdb"), priority=10.0 if not is_tv else 9.8)
                        added = True
                if not added and meta is not None:
                    rec = meta.get_by_tmdb(tid, "tv" if is_tv else "movie")
                    if rec:
                        _add(_candidate_from_local_rec(rec), priority=9.0)

        # 4) 自由关键词搜索（离线主库 + TMDB 在线，合并去重精排）
        else:
            q_clean = raw_q
            # 若用户在关键词末尾顺手带了年份且年份框为空，自动拆出年份辅助排序
            if year is None:
                m_tail_yr = re.search(r"[\s\(\[]+((?:19|20)\d{2})[\)\]]*$", q_clean)
                if m_tail_yr and len(q_clean[: m_tail_yr.start()].strip()) >= 2:
                    year = int(m_tail_yr.group(1))
                    q_clean = q_clean[: m_tail_yr.start()].strip()

            types_to_try = ["movie", "tv"] if mtype == "auto" else [mtype]
            # 4a) 离线主库快速命中
            if meta is not None:
                for ct in types_to_try:
                    for rec in meta.search_title(q_clean, year=year, media_type=ct, limit=8):
                        cand = _candidate_from_local_rec(rec)
                        if not cand:
                            continue
                        sim = title_sim(q_clean, [cand["title_best"], cand["title_en"], cand["title_original"]], is_tv=(ct == "tv"))
                        yr_b = 0.35 if (year and cand["year"] == year) else (0.15 if (year and cand["year"] and abs(cand["year"] - year) == 1) else 0.0)
                        v_b = min(cand["votes"], 3000) / 3000.0 * 0.20
                        _add(cand, priority=sim + yr_b + v_b)

            # 4b) 在线 TMDB 搜索并补全头部候选详情
            if tmdb.enabled:
                raw_tmdb_hits: list[tuple[float, bool, int, dict[str, Any]]] = []
                for ct in types_to_try:
                    is_tv = ct == "tv"
                    items_yr = (
                        tmdb.search_tv(q_clean, year, "zh-CN")
                        if (is_tv and year)
                        else (tmdb.search_movie(q_clean, year, "zh-CN") if (not is_tv and year) else [])
                    )
                    items_all = tmdb.search_tv(q_clean, None, "zh-CN") if is_tv else tmdb.search_movie(q_clean, None, "zh-CN")
                    merged_items: dict[int, dict[str, Any]] = {}
                    for it in list(items_yr[:8]) + list(items_all[:10]):
                        iid = int(it.get("id") or 0)
                        if iid and iid not in merged_items:
                            merged_items[iid] = it
                    for iid, it in merged_items.items():
                        titles = [it.get("name") or it.get("title"), it.get("original_name") or it.get("original_title")]
                        sim = title_sim(q_clean, [t for t in titles if t], is_tv=is_tv)
                        ry = tmdb_item_year(it, is_tv)
                        yr_b = 0.40 if (year and ry == year) else (0.15 if (year and ry and abs(ry - year) == 1) else 0.0)
                        votes = int(it.get("vote_count") or 0)
                        v_b = min(votes, 3000) / 3000.0 * 0.22
                        raw_tmdb_hits.append((sim + yr_b + v_b, is_tv, iid, it))

                raw_tmdb_hits.sort(key=lambda x: x[0], reverse=True)
                # 对前 10 个在线候选拉详情（有持久化缓存，二次几乎 0ms）以获取准确中文名、IMDb ID 与剧集分类
                for prio, is_tv, iid, it in raw_tmdb_hits[:10]:
                    if ( ("tv" if is_tv else "movie"), iid ) in seen_keys:
                        continue
                    d = tmdb.tv_details(iid) if is_tv else tmdb.movie_details(iid)
                    if d:
                        _add(_candidate_from_tmdb_detail(d, is_tv, source="tmdb"), priority=prio + 0.05)

        results.sort(key=lambda x: (float(x.get("_prio") or 0.0), int(x.get("votes") or 0)), reverse=True)
        for r in results:
            r.pop("_prio", None)
        return {
            "ok": True,
            "mode": detected_mode,
            "query": raw_q,
            "year": year,
            "items": results[:15],
            "tmdb_enabled": bool(tmdb.enabled),
            "tmdb_auth_failed": bool(tmdb.auth_failed),
        }
    finally:
        tmdb.close()
        if meta is not None:
            try:
                meta.close()
            except Exception:
                pass


def _ensure_subdir(drive: Any, parent_cid: str, name: str) -> str:
    """确保 parent_cid 下存在名为 name 的子文件夹，已存在则直接复用其 CID。"""
    clean = safe_name(name).strip()
    if not clean:
        raise TidyError("目标目录名称无效", status=400)
    kids = _list_all_children(drive, parent_cid, force=False, cap=1000)
    for it in kids:
        if it.get("is_dir") and str(it.get("name") or "").strip() == clean:
            return str(it["id"])
    try:
        res = drive.mkdir(parent_cid=parent_cid, name=clean)
        return str(res["cid"])
    except DriveConflictError:
        # 并发或缓存未命中导致已存在：强制刷新一次拿准确 CID
        kids2 = _list_all_children(drive, parent_cid, force=True, cap=1000)
        for it in kids2:
            if it.get("is_dir") and str(it.get("name") or "").strip() == clean:
                return str(it["id"])
        raise


def _dir_is_strictly_empty(drive: Any, cid: str) -> bool:
    """实盘复核目录及其所有子目录中是否彻底不含任何文件。"""
    stack = [str(cid)]
    seen = {str(cid)}
    while stack:
        cur = stack.pop()
        kids = _list_all_children(drive, cur, force=True, cap=500)
        for it in kids:
            if not it.get("is_dir"):
                return False
            iid = str(it.get("id") or "")
            if iid and iid not in seen:
                seen.add(iid)
                stack.append(iid)
    return True


def _remember_entries_in_drive(drive: Any, entries: list[dict[str, Any]]) -> None:
    """确保待移动/改名的条目在 DriveService.registry 中有记录（兼容从缓存树/深层子目录发现的条目）。"""
    by_pid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in entries:
        pid = str(e.get("parent_id") or "")
        if pid:
            by_pid[pid].append({
                "id": str(e["id"]),
                "parent_id": pid,
                "name": str(e["name"]),
                "is_dir": bool(e.get("is_dir", False)),
                "size": int(e.get("size") or 0),
                "sha1": str(e.get("sha1") or ""),
                "pickcode": str(e.get("pickcode") or ""),
            })
    for pid, arr in by_pid.items():
        drive.registry.remember_items(arr, fallback_pid=pid)


def apply_reidentify(app: Any, body: dict[str, Any]) -> dict[str, Any]:
    """按用户选定的正确作品立即执行 115 云端修正整理、清理空目录与离线库沉淀。"""
    fid = str(body.get("fid") or "").strip()
    if not fid or fid == "0":
        raise TidyError("缺少待修正的源目录/文件 ID", status=400)
    target = body.get("target") or {}
    tmdb_id = int(target.get("tmdb_id") or 0)
    if tmdb_id <= 0:
        raise TidyError("请先选择一个正确的 TMDB 作品", status=400)

    media_type = str(target.get("media_type") or "movie").strip().lower()
    if media_type not in ("movie", "concert", "tv"):
        raise TidyError("无效的目标作品类型", status=400)
    series_cat = str(target.get("series_cat") or "OTS").strip().upper()
    if series_cat not in VALID_SERIES_CATS:
        series_cat = "OTS"
    title_best = str(target.get("title_best") or "").strip() or f"TMDB-{tmdb_id}"
    year_raw = target.get("year")
    year: Optional[int] = int(year_raw) if str(year_raw or "").isdigit() else None
    is_tv = media_type == "tv"
    folder_name = build_folder_name(title_best, year, tmdb_id, is_tv)

    relocate_mode = str(body.get("relocate_mode") or "batch").strip().lower()
    if relocate_mode not in ("batch", "inplace"):
        relocate_mode = "batch"
    strip_ep_prefix = bool(body.get("strip_ep_prefix", True))
    sink_metadb = bool(body.get("sink_metadb", True))

    drive = app.drive
    try:
        # 缓存根治：不再 force（旧写法会把整棵所在树踢出内存并连带删盘）；树内条目 0 API 命中，其余走 2 分钟详情缓存
        info = drive.get_item_info(fid, force=False)
    except DriveError as exc:
        raise TidyError(str(exc), status=exc.status) from exc

    parent_paths = list(info.get("paths") or [])
    src_parent_cid = str(parent_paths[-1].get("cid") or "0") if parent_paths else "0"
    src_name = str(info.get("name") or "")
    src_is_dir = bool(info.get("is_dir"))
    scope = info.get("scope") or {}
    base_p_chk = "/" + "/".join(str(n.get("name") or "") for n in parent_paths if n.get("name"))
    full_p_chk = (base_p_chk.rstrip("/") + "/" + src_name) if base_p_chk != "/" else ("/" + src_name)
    lock_reason = _check_protected(app, cid=fid, full_path=full_p_chk, is_dir=src_is_dir)
    if lock_reason:
        raise TidyError(lock_reason, status=403)
    if scope.get("controlled"):
        relocate_mode = "inplace"

    # 确保源条目自身登记在 registry 中
    drive.registry.remember_dir_path(src_parent_cid, parent_paths)
    if src_is_dir:
        drive.registry.remember_dir_path(fid, [*parent_paths, {"cid": fid, "name": src_name}])
    drive.registry.remember_items([{
        "id": fid,
        "parent_id": src_parent_cid,
        "name": src_name,
        "is_dir": src_is_dir,
        "size": int(info.get("size") or 0),
        "sha1": str(info.get("sha1") or ""),
        "pickcode": str(info.get("pickcode") or ""),
    }], fallback_pid=src_parent_cid, parent_path_nodes=parent_paths)

    scan = _scan_work_entries(drive, {
        "id": fid,
        "parent_id": src_parent_cid,
        "name": src_name,
        "is_dir": src_is_dir,
        "size": int(info.get("size") or 0),
        "sha1": str(info.get("sha1") or ""),
        "pickcode": str(info.get("pickcode") or ""),
    })
    if scan["truncated"]:
        raise TidyError(f"该目录文件数超过单作品修正上限（{_MAX_SCAN_ITEMS} 项），请改用「媒体智能整理」批量处理", status=400)

    batch_root = _detect_batch_root(parent_paths, app.cfg) if relocate_mode == "batch" else None
    defs = app.cfg.tidy.defaults
    touched_cids: set[str] = {src_parent_cid, fid}

    # 1) 确定目标父目录（dst_parent_cid）和最终路径展示
    if batch_root is not None:
        br_cid = batch_root["cid"]
        br_path = batch_root["path"].rstrip("/")
        touched_cids.add(br_cid)
        if media_type == "movie":
            cat_dir_nm = defs.movie_root_name or "电影"
            dst_parent_cid = _ensure_subdir(drive, br_cid, cat_dir_nm)
            dst_parent_path = f"{br_path}/{cat_dir_nm}"
        elif media_type == "concert":
            cat_dir_nm = defs.concert_root_name or "演唱会"
            dst_parent_cid = _ensure_subdir(drive, br_cid, cat_dir_nm)
            dst_parent_path = f"{br_path}/{cat_dir_nm}"
        else:
            s_root_nm = defs.series_root_name or "剧集"
            s_root_cid = _ensure_subdir(drive, br_cid, s_root_nm)
            touched_cids.add(s_root_cid)
            dst_parent_cid = _ensure_subdir(drive, s_root_cid, series_cat)
            dst_parent_path = f"{br_path}/{s_root_nm}/{series_cat}"
    else:
        dst_parent_cid = src_parent_cid
        base_p = "/" + "/".join(str(n.get("name") or "") for n in parent_paths if n.get("name"))
        dst_parent_path = base_p if base_p != "/" else ""

    touched_cids.add(dst_parent_cid)
    dst_work_path = f"{dst_parent_path.rstrip('/')}/{folder_name}"

    moved_count = 0
    renamed_count = 0
    cleaned_dirs = 0
    skipped_conflicts = 0
    renamed_map: dict[str, str] = {}

    try:
        # 2) 判断是否可以走 1 次 API 原地改名快路径（源是文件夹 + 目标父目录相同 + 电影/演唱会 + 无需拆包/无需去前缀）
        need_movie_restructure = (not is_tv) and (
            scan["has_season_nested"]
            or any(len(f["rel_dirs"]) > 0 for f in (scan["videos"] + scan["subtitles"]))
            or (strip_ep_prefix and bool(scan["bad_ep_prefixes"]))
        )
        can_fast_rename = (
            src_is_dir
            and dst_parent_cid == src_parent_cid
            and not is_tv
            and not need_movie_restructure
        )

        if can_fast_rename:
            dst_work_cid = fid
            if src_name != folder_name:
                # 若目标父目录已存在同名目标作品目录，则回落到合并搬迁而非改名冲突
                siblings = _list_all_children(drive, dst_parent_cid, force=False, cap=1000)
                dup = next((x for x in siblings if x.get("is_dir") and str(x["id"]) != fid and str(x.get("name") or "") == folder_name), None)
                if dup is None:
                    drive.rename(fid=fid, from_cid=src_parent_cid, new_name=folder_name, allow_ext_change=True)
                    renamed_count += 1
                    touched_cids.add(dst_work_cid)
                else:
                    can_fast_rename = False

        if not can_fast_rename:
            # 确保目标作品目录存在（若与源同父且同名直接复用 src，否则在 dst_parent_cid 下建/复用）
            if src_is_dir and dst_parent_cid == src_parent_cid and src_name == folder_name:
                dst_work_cid = fid
            else:
                dst_work_cid = _ensure_subdir(drive, dst_parent_cid, folder_name)
            touched_cids.add(dst_work_cid)

            all_files = scan["videos"] + scan["subtitles"] + scan["extras"] + scan["others"]
            _remember_entries_in_drive(drive, all_files)

            # 2a) 电影/演唱会模式下：按需先剥离误加的 S01E00 - 前缀
            if not is_tv and strip_ep_prefix:
                used_names: set[str] = {f["name"].lower() for f in (scan["videos"] + scan["subtitles"])}
                for f in (scan["videos"] + scan["subtitles"]):
                    if _BAD_MOVIE_EP_PREFIX_RE.match(f["name"]):
                        cleaned_nm = _BAD_MOVIE_EP_PREFIX_RE.sub("", f["name"]).strip()
                        if cleaned_nm and cleaned_nm.lower() not in used_names:
                            drive.rename(fid=f["id"], from_cid=f["parent_id"], new_name=cleaned_nm, allow_ext_change=False)
                            used_names.add(cleaned_nm.lower())
                            renamed_map[f["id"]] = cleaned_nm
                            f["name"] = cleaned_nm
                            renamed_count += 1

            # 2b) 按目标目录分组批量移动文件
            moves_by_dst: dict[str, list[dict[str, Any]]] = defaultdict(list)
            if not is_tv:
                # 电影 / 演唱会：视频与字幕全部平铺到作品目录根，花絮进 extras/
                for f in (scan["videos"] + scan["subtitles"]):
                    if f["parent_id"] != dst_work_cid:
                        moves_by_dst[dst_work_cid].append(f)
                if scan["extras"]:
                    ex_cid = _ensure_subdir(drive, dst_work_cid, "extras")
                    touched_cids.add(ex_cid)
                    for f in scan["extras"]:
                        if f["parent_id"] != ex_cid:
                            moves_by_dst[ex_cid].append(f)
                # 其他有效小文件（如海报/NFO 以外或原根目录附带文件）不留在错刮目录
                for f in scan["others"]:
                    if f["parent_id"] != dst_work_cid:
                        moves_by_dst[dst_work_cid].append(f)
            else:
                # 剧集：按 Sxx/<画质>/ 分组归位
                dir_cache: dict[tuple[str, str], str] = {}

                def _get_tv_bucket(season_no: int, q_dir: str) -> str:
                    s_lbl = f"S{season_no:02d}"
                    s_cid = dir_cache.get((dst_work_cid, s_lbl))
                    if not s_cid:
                        s_cid = _ensure_subdir(drive, dst_work_cid, s_lbl)
                        dir_cache[(dst_work_cid, s_lbl)] = s_cid
                        touched_cids.add(s_cid)
                    if not q_dir:
                        return s_cid
                    q_cid = dir_cache.get((s_cid, q_dir))
                    if not q_cid:
                        q_cid = _ensure_subdir(drive, s_cid, q_dir)
                        dir_cache[(s_cid, q_dir)] = q_cid
                        touched_cids.add(q_cid)
                    return q_cid

                vid_bucket_by_stem: dict[str, str] = {}
                for f in scan["videos"]:
                    pr = parse_release(f["name"])
                    sn = pr.get("season")
                    if sn is None:
                        # 检查原有目录层级是否带 Sxx
                        for dn in f["rel_dirs"]:
                            m_s = re.match(r"^(?:S|Season\s*)(\d{1,2})$", dn.strip(), re.I)
                            if m_s:
                                sn = int(m_s.group(1))
                                break
                    sn = int(sn) if sn is not None else 1
                    _, qdir = detect_quality(f["name"])
                    bucket_cid = _get_tv_bucket(sn, qdir or "1080p")
                    stem = os.path.splitext(f["name"])[0].lower()
                    vid_bucket_by_stem[stem] = bucket_cid
                    if f["parent_id"] != bucket_cid:
                        moves_by_dst[bucket_cid].append(f)

                for f in scan["subtitles"]:
                    sub_stem = os.path.splitext(f["name"])[0].lower()
                    # 优先跟随同前缀视频所在目录
                    target_cid = ""
                    for vs, bc in vid_bucket_by_stem.items():
                        if sub_stem == vs or sub_stem.startswith(vs + "."):
                            target_cid = bc
                            break
                    if not target_cid:
                        pr = parse_release(f["name"])
                        sn = int(pr.get("season")) if pr.get("season") is not None else 1
                        _, qdir = detect_quality(f["name"])
                        target_cid = _get_tv_bucket(sn, qdir or "1080p")
                    if f["parent_id"] != target_cid:
                        moves_by_dst[target_cid].append(f)

                if scan["extras"]:
                    ex_cid = _ensure_subdir(drive, dst_work_cid, "extras")
                    touched_cids.add(ex_cid)
                    for f in scan["extras"]:
                        if f["parent_id"] != ex_cid:
                            moves_by_dst[ex_cid].append(f)

                for f in scan["others"]:
                    if f["parent_id"] != dst_work_cid:
                        moves_by_dst[dst_work_cid].append(f)

            for dst_c, flist in moves_by_dst.items():
                if not flist:
                    continue
                fids_mv = [x["id"] for x in flist]
                r_mv = drive.move(fids=fids_mv, from_cid=src_parent_cid, dst_cid=dst_c)
                cl = r_mv.get("cloud") or {}
                moved_count += len(cl.get("done") or [])
                skipped_conflicts += len(cl.get("skipped_conflicts") or [])
                touched_cids.add(dst_c)

            # 2c) 严格实盘复核并清理彻底为空的原目录 / 旧嵌套子目录
            if src_is_dir and dst_work_cid != fid:
                if _dir_is_strictly_empty(drive, fid):
                    drive.delete(fids=[fid], from_cid=src_parent_cid)
                    cleaned_dirs += 1
            elif src_is_dir and dst_work_cid == fid and scan["subdirs"]:
                # 原地拆包：仅清理彻底为空的一级旧嵌套目录（排除 extras）
                top_kids = _list_all_children(drive, fid, force=True, cap=200)
                empty_sub_ids: list[str] = []
                for it in top_kids:
                    if not it.get("is_dir"):
                        continue
                    snm = str(it.get("name") or "").strip()
                    if snm.lower() == "extras":
                        continue
                    if is_tv and _SEASON_DIR_RE.match(snm):
                        continue
                    if _dir_is_strictly_empty(drive, str(it["id"])):
                        empty_sub_ids.append(str(it["id"]))
                if empty_sub_ids:
                    drive.delete(fids=empty_sub_ids, from_cid=fid)
                    cleaned_dirs += len(empty_sub_ids)
    except DriveError as exc:
        raise TidyError(str(exc), status=exc.status) from exc

    # 3) 按需同步沉淀正确作品与视频 SHA-1 回离线主库
    sink_stats = {"written": False, "sha1": 0}
    if sink_metadb:
        meta_w = _open_metadb(app, writeback=True)
        tmdb_w = _make_tmdb_client(app)
        try:
            if meta_w is not None and meta_w.writeback:
                d_full = (tmdb_w.tv_details(tmdb_id) if is_tv else tmdb_w.movie_details(tmdb_id)) if tmdb_w.enabled else None
                run_id = f"reid_{uuid.uuid4().hex[:10]}"
                if d_full:
                    t_zh, t_en, t_orig = extract_tmdb_titles_by_tier(d_full, is_tv)
                    ext_ids = d_full.get("external_ids") or {}
                    imdb_s = (d_full.get("imdb_id") or ext_ids.get("imdb_id") or "").strip().lower() or None
                    tvdb_i = ext_ids.get("tvdb_id")
                    ol = (d_full.get("original_language") or "").lower()
                    countries = sorted(_normalize_countries(d_full.get("origin_country") or d_full.get("production_countries")))
                    gnames = [g.get("name") for g in (d_full.get("genres") or []) if isinstance(g, dict) and g.get("name")]
                    meta_w.upsert_live_record(
                        media_type="tv" if is_tv else "movie",
                        tmdb_id=tmdb_id,
                        imdb_id=imdb_s,
                        tvdb_id=tvdb_i,
                        douban_id=None,
                        title_tmdb_zh=t_zh,
                        title_douban_zh=None,
                        title_en=t_en,
                        title_original=t_orig,
                        title_best_zh=title_best,
                        year=year,
                        original_language=ol,
                        countries=countries,
                        genres=gnames,
                        aliases=TMDBClient.filtered_aliases(d_full, is_tv=is_tv),
                        tmdb_rating=d_full.get("vote_average"),
                        tmdb_votes=d_full.get("vote_count"),
                        poster_tmdb=d_full.get("poster_path"),
                        overview_zh=d_full.get("overview"),
                        number_of_seasons=d_full.get("number_of_seasons") if is_tv else None,
                        number_of_episodes=d_full.get("number_of_episodes") if is_tv else None,
                        locked=False,
                        run_id=run_id,
                    )
                    sink_stats["written"] = True

                # 沉淀视频 SHA-1 指纹，后续再遇到同文件直接 0 请求 L0 秒中
                succ_vids = []
                for v in scan["videos"]:
                    if not v.get("sha1"):
                        continue
                    cur_nm = renamed_map.get(v["id"], v["name"])
                    succ_vids.append({
                        "sha1": v["sha1"],
                        "size": int(v["size"] or 0),
                        "orig_name": cur_nm,
                        "std_name": cur_nm,
                        "season_num": 1 if is_tv else None,
                        "ep_num": None,
                        "quality_dir": "",
                    })
                if succ_vids:
                    # 人工明确修正时，先清理这些 SHA-1 原先在离线库中可能错绑到其他作品的脏指纹，避免 sink 判冲突跳过
                    try:
                        with meta_w._write_lock:
                            wconn = meta_w._get_write_conn()
                            for sv in succ_vids:
                                sh = str(sv.get("sha1") or "").upper()
                                if not sh:
                                    continue
                                row_old = wconn.execute(
                                    "SELECT media_type, tmdb_id FROM media_file_sha1 WHERE upper(sha1) = ?",
                                    (sh,),
                                ).fetchone()
                                if row_old and (str(row_old[0]) != ("tv" if is_tv else "movie") or int(row_old[1] or 0) != tmdb_id):
                                    wconn.execute("DELETE FROM media_file_sha1 WHERE upper(sha1) = ?", (sh,))
                                    wconn.execute("DELETE FROM media_file_names WHERE upper(sha1) = ?", (sh,))
                            wconn.commit()
                    except Exception:
                        pass
                    sc = meta_w.sink_organized_unit(
                        {
                            "sink_meta": {
                                "media_type": "tv" if is_tv else "movie",
                                "tmdb_id": tmdb_id,
                                "title_best": title_best,
                                "year": year,
                                "folder_name": folder_name,
                                "series_category": series_cat if is_tv else "",
                                "source_layer": "manual_reidentify",
                                "score": 1.0,
                                "has_id_anchor": True,
                                "all_titles": [title_best],
                                "dir_label": folder_name,
                                "parent_label": "",
                            },
                            "succeeded_videos": succ_vids,
                        },
                        run_id=run_id,
                    )
                    sink_stats["sha1"] = int(sc.get("sha1") or 0)
                    if sink_stats["sha1"] > 0:
                        sink_stats["written"] = True
        except Exception:
            pass
        finally:
            tmdb_w.close()
            if meta_w is not None:
                try:
                    meta_w.close()
                except Exception:
                    pass

    # 收尾：各步 rename/move/delete/mkdir 已由 DriveService 0-API 原地修补；此处统一通知受影响目录
    # （便宜缓存按祖先失效 + 定点单目录对账），绝不删除任何永久子树快照
    if hasattr(drive, "notify_cloud_changed"):
        drive.notify_cloud_changed(list(touched_cids), source="reidentify")
    else:
        drive.invalidate_target_dirs(list(touched_cids))

    return {
        "ok": True,
        "dst_cid": dst_work_cid,
        "dst_path": dst_work_path,
        "folder_name": folder_name,
        "media_type": media_type,
        "series_cat": series_cat if is_tv else "",
        "moved": moved_count,
        "renamed": renamed_count,
        "cleaned_dirs": cleaned_dirs,
        "skipped_conflicts": skipped_conflicts,
        "sink": sink_stats,
        "touched_cids": sorted(touched_cids),
    }
