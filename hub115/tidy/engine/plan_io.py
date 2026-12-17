# -*- coding: utf-8 -*-
"""
预览计划持久化、防覆盖目标路径分配与 Emby 多段电影命名辅助（无本地文件写入执行层）。
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from typing import Any, Optional

LOCK_FILENAME = ".media_tidy.lock"

_PART_PATTERNS = [
    (re.compile(r"(?i)([._\-\s]+)(?:cd|disc|disk|part|pt)[ ._-]?([1-9])(?=[._\-\s]|$)"), "digit"),
    (re.compile(r"([._\-\s]+)(I{1,3}|IV)(?=[._\-\s]+(?:19|20)\d{2}\b)"), "roman"),
    (re.compile(r"([._\-\s]*)(上集?|下集?|前[编篇]|后[编篇]|後[編篇])(?=[._\-\s]|$)"), "cn"),
]
_ROMAN_PART = {"I": 1, "II": 2, "III": 3, "IV": 4}
_CN_PART = {"上": 1, "上集": 1, "前编": 1, "前篇": 1, "下": 2, "下集": 2, "后编": 2, "后篇": 2, "後編": 2, "後篇": 2}


class NullLock:
    """空锁上下文（115 整理锁由 hub115.tidy.worker 统一管理）。"""

    def __init__(self, *_args: Any, **_kwargs: Any):
        pass

    def __enter__(self) -> "NullLock":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        return False


def unique_dest_path(
    dst: str,
    reserved: set[str],
    src_size: int = 0,
    fs: Any = None,
    src_sha1: str = "",
) -> tuple[str, bool]:
    """
    无损防覆盖：若目标路径已被其他文件占用，自动追加 .dup1/.dup2 后缀。
    115 模式下优先比对 40 位 SHA-1 一致才判重复（缺 SHA-1 时回退比对大小）。
    """
    exists_fn = fs.exists if fs is not None else os.path.exists
    norm_d = os.path.normcase(os.path.abspath(dst))
    if norm_d not in reserved:
        if not exists_fn(dst):
            reserved.add(norm_d)
            return dst, False
        if fs is not None and getattr(fs, "kind", "") == "p115":
            dst_node = fs.node(dst)
            if dst_node is not None:
                s_sha = (src_sha1 or "").strip().upper()
                d_sha = (dst_node.sha1 or "").strip().upper()
                if len(s_sha) == 40 and len(d_sha) == 40:
                    if s_sha == d_sha:
                        reserved.add(norm_d)
                        return dst, True
                elif src_size > 0 and dst_node.size == src_size:
                    reserved.add(norm_d)
                    return dst, True
    stem, ext = os.path.splitext(dst)
    idx = 1
    while True:
        cand = f"{stem}.dup{idx}{ext}"
        nc = os.path.normcase(os.path.abspath(cand))
        if nc not in reserved and not exists_fn(cand):
            reserved.add(nc)
            return cand, False
        idx += 1


def normalize_movie_multipart_filenames(video_entries: list[tuple[str, str]]) -> dict[str, str]:
    """Emby 多段电影自动堆叠命名规范化（-part1/-part2）。"""
    if len(video_entries) < 2:
        return {}
    for rx, kind in _PART_PATTERNS:
        parsed = []
        bases = set()
        part_nums = set()
        for vp, cand_fn in video_entries:
            stem, ext = os.path.splitext(cand_fn)
            m = rx.search(stem)
            if not m:
                parsed = []
                break
            tok = m.group(2)
            if kind == "digit":
                pno = int(tok)
            elif kind == "roman":
                pno = _ROMAN_PART.get(tok.upper(), 0)
            else:
                pno = _CN_PART.get(tok, 0)
            if pno <= 0 or pno in part_nums:
                parsed = []
                break
            base_stem = (stem[: m.start()] + stem[m.end() :]).strip(" ._-")
            base_stem = re.sub(r"\.{2,}", ".", base_stem)
            base_stem = re.sub(r"\s{2,}", " ", base_stem)
            bases.add(base_stem.lower())
            part_nums.add(pno)
            parsed.append((vp, base_stem, pno, ext))
        if parsed and len(bases) == 1 and sorted(part_nums) == list(range(1, len(parsed) + 1)):
            common_base = parsed[0][1]
            return {vp: f"{common_base}-part{pno}{ext}" for vp, _, pno, ext in parsed}
    return {}


def save_preview_plan(
    dest_root: str,
    scan_root: str,
    run_id: str,
    unit_ops: list[dict[str, Any]],
    fs: Any = None,
    report_dir: Optional[str] = None,
    plan_filename: Optional[str] = None,
    extra: Optional[dict[str, Any]] = None,
) -> str:
    """将预览阶段生成的精确操作计划序列化为 JSON，供确认后按计划严格直执。"""
    rdir = report_dir or os.path.join(dest_root, "tidy_reports")
    os.makedirs(rdir, exist_ok=True)
    fname = plan_filename or f"plan_{run_id}.json"
    plan_path = os.path.join(rdir, fname)
    is_p115 = bool(fs is not None and getattr(fs, "kind", "") == "p115")
    serializable_units = []
    for uo in unit_ops:
        ops_s = []
        for op in (uo.get("ops") or []):
            src = op["src"]
            fsize, fmtime = fs.stat_sig(src) if fs is not None else (0, 0)
            op_entry: dict[str, Any] = {
                "act": op["act"],
                "src": src,
                "dst": op["dst"],
                "reason": op.get("reason", ""),
                "is_video": bool(op.get("is_video", False)),
                "size": fsize,
                "mtime": fmtime,
            }
            if op.get("is_wash"):
                op_entry["is_wash"] = True
                if op.get("wash_winner_src"):
                    op_entry["wash_winner_src"] = op["wash_winner_src"]
                    if is_p115 and fs is not None:
                        wnd = fs.node(op["wash_winner_src"])
                        if wnd is not None and wnd.fid:
                            op_entry["wash_winner_fid"] = wnd.fid
                        if wnd is not None:
                            op_entry["wash_winner_name"] = wnd.name
                            op_entry["wash_winner_size"] = int(wnd.size or 0)
                            op_entry["wash_winner_sha1"] = str(wnd.sha1 or "").strip().upper()
            if op.get("meta"):
                op_entry["meta"] = op["meta"]
            if is_p115 and fs is not None:
                nd = fs.node(src)
                if nd is not None:
                    op_entry["fid"] = nd.fid
                    op_entry["parent_cid"] = nd.parent_cid
                    op_entry["sha1"] = nd.sha1
                    op_entry["pickcode"] = nd.pickcode
                    op_entry["orig_name"] = nd.name
            ops_s.append(op_entry)
        res = uo.get("resolved")
        unit_entry: dict[str, Any] = {
            "label": uo.get("label", ""),
            "tmdb_id": uo.get("tmdb_id"),
            "source_layer": uo.get("source_layer", ""),
            "pending_writeback": (res.pending_writeback if res and getattr(res, "pending_writeback", None) else None),
            "ops": ops_s,
        }
        if uo.get("ui"):
            unit_entry["ui"] = uo["ui"]
        if is_p115 or uo.get("sink_meta"):
            unit_entry["sink_meta"] = uo.get("sink_meta")
        if is_p115 and uo.get("dup_in_library"):
            unit_entry["dup_in_library"] = uo.get("dup_in_library")
        serializable_units.append(unit_entry)
    payload: dict[str, Any] = {
        "run_id": run_id,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "scan_root": os.path.abspath(scan_root),
        "dest_root": os.path.abspath(dest_root),
        "units": serializable_units,
    }
    if extra:
        payload.update(extra)
    tmp_path = plan_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as fp:
        json.dump(payload, fp, ensure_ascii=False, indent=2)
    os.replace(tmp_path, plan_path)
    return plan_path
