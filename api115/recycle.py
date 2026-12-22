# -*- coding: utf-8 -*-
"""115 回收站纯解析函数、ID 校验与常量（零网络依赖，便于单测与跨通道复用）。"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any, Optional

from .utils import extract_file_ext, parse_int_safe

RB_MAX_LIMIT = 200
RB_CHUNK = 200
RB_OP_MAX = 1000

TID_RE = re.compile(r"^[0-9]{1,20}$")
TID_JOINED_RE = re.compile(r"^[0-9]{1,20}(,[0-9]{1,20})*$")
CID_RE = re.compile(r"^[0-9]+$")
RB_META_KEYS = frozenset({"offset", "limit", "count", "rb_pass"})


def validate_tids(tids: Iterable[Any]) -> list[str]:
    """
    严格校验并按原序去重回收站条目 tid 列表：
      - 禁止传入 str/bytes 误拆单字符；
      - 任何一项为 None、空串或非 1~20 位纯数字立即抛 ValueError；
      - 去重后为空列表立即抛 ValueError（严禁静默返回空列表，防止误触发清空回收站）。
    """
    if isinstance(tids, (str, bytes, bytearray)) or not isinstance(tids, Iterable):
        raise ValueError("回收站 tid 必须为非空字符串列表")
    out: list[str] = []
    seen: set[str] = set()
    for raw in tids:
        if raw is None or isinstance(raw, bool):
            raise ValueError(f"回收站 tid 非法: {raw!r}")
        s = str(raw).strip()
        if not TID_RE.fullmatch(s):
            raise ValueError(f"回收站 tid 格式非法: {raw!r}")
        if s not in seen:
            seen.add(s)
            out.append(s)
    if not out:
        raise ValueError("回收站 tid 列表不能为空")
    return out


def normalize_rb_item(key: str, raw: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """
    将 115 OpenAPI / Web Cookie 返回的单条回收站原始字典归一化为统一结构。
    所有 19 位 ID 均保持 str，避免前端 JS 2^53 精度丢失。
    """
    if not isinstance(raw, Mapping):
        return None
    rid_raw = raw.get("id")
    rid = str(rid_raw if rid_raw is not None else key).strip()
    if not TID_RE.fullmatch(rid):
        k_s = str(key or "").strip()
        if TID_RE.fullmatch(k_s):
            rid = k_s
        else:
            return None

    name = str(raw.get("file_name") or raw.get("name") or raw.get("n") or "").strip()
    if not name:
        name = f"({rid})"

    type_raw = str(raw.get("type") if raw.get("type") is not None else "").strip()
    is_dir = type_raw == "2"

    size = 0 if is_dir else max(0, parse_int_safe(raw.get("file_size") if raw.get("file_size") is not None else raw.get("size"), 0))
    dtime = max(0, parse_int_safe(raw.get("dtime"), 0))

    cid_raw = raw.get("cid")
    cid = str(cid_raw).strip() if cid_raw is not None else ""
    if cid and not CID_RE.fullmatch(cid):
        cid = ""

    parent_name = str(raw.get("parent_name") or "").strip()
    pickcode = str(raw.get("pick_code") or raw.get("pickcode") or raw.get("pc") or "").strip()
    sha1 = str(raw.get("sha1") or "").strip().upper()
    thumb = str(raw.get("thumb_url") or raw.get("thumb") or "").strip()

    if is_dir:
        ext = ""
    else:
        ico = str(raw.get("ico") or "").strip().lstrip(".").lower()
        if ico:
            ext = ico
        else:
            ext = extract_file_ext(name).lstrip(".").lower()

    return {
        "id": rid,
        "name": name,
        "is_dir": is_dir,
        "size": size,
        "ext": ext,
        "cid": cid,
        "parent_name": parent_name,
        "pickcode": pickcode,
        "sha1": sha1,
        "dtime": dtime,
        "thumb": thumb,
    }


def _parse_bool_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return int(val) != 0
    s = str(val or "").strip().lower()
    return s in ("1", "true", "yes", "on")


def parse_rb_list(resp: Any, *, req_offset: int = 0, req_limit: int = 50) -> tuple[list[dict[str, Any]], int, dict[str, Any]]:
    """
    兼容解析 115 回收站列表响应：
      - OpenAPI `/open/rb/list`: data 为 dict，元信息标量键与条目子 dict 混排；空回收站时 PHP 可能返回 []；
      - Web Cookie `/rb`: data 为 list[dict]，count / rb_pass 位于顶层 resp。
    返回 (items_sorted_by_dtime_desc, total, meta)。
    """
    if not isinstance(resp, Mapping):
        return [], 0, {"rb_pass": False, "offset": max(0, int(req_offset)), "limit": max(1, int(req_limit))}

    data = resp.get("data")
    items: list[dict[str, Any]] = []
    meta_src: Mapping[str, Any] = resp

    if isinstance(data, Mapping):
        meta_src = data
        for k, v in data.items():
            if not isinstance(v, Mapping):
                continue
            item = normalize_rb_item(str(k), v)
            if item is not None:
                items.append(item)
    elif isinstance(data, list):
        for idx, v in enumerate(data):
            if not isinstance(v, Mapping):
                continue
            item = normalize_rb_item("", v)
            if item is not None:
                items.append(item)

    # 稳定按删除时间倒序排列（OpenAPI dict 键序无语义保证）
    items.sort(key=lambda x: (-int(x.get("dtime") or 0), str(x.get("id") or "")))

    offset_val = max(0, parse_int_safe(meta_src.get("offset") if "offset" in meta_src else resp.get("offset"), int(req_offset)))
    limit_val = max(
        1,
        parse_int_safe(
            meta_src.get("limit") if "limit" in meta_src else (resp.get("page_size") if "page_size" in resp else resp.get("limit")),
            int(req_limit),
        ),
    )

    raw_cnt = meta_src.get("count") if "count" in meta_src else resp.get("count")
    if raw_cnt is not None and str(raw_cnt).strip() != "":
        total = max(0, parse_int_safe(raw_cnt, offset_val + len(items)))
    else:
        total = offset_val + len(items) if items else 0

    raw_pass = meta_src.get("rb_pass") if "rb_pass" in meta_src else resp.get("rb_pass")
    meta = {
        "rb_pass": _parse_bool_flag(raw_pass),
        "offset": offset_val,
        "limit": limit_val,
    }
    return items, total, meta


__all__ = [
    "RB_MAX_LIMIT",
    "RB_CHUNK",
    "RB_OP_MAX",
    "TID_RE",
    "TID_JOINED_RE",
    "RB_META_KEYS",
    "validate_tids",
    "normalize_rb_item",
    "parse_rb_list",
]
