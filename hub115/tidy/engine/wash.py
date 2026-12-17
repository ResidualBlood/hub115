# -*- coding: utf-8 -*-
"""
统一电影与剧集自动洗版引擎（core/wash.py）。

100% 沿用既有生产洗版铁律（来自 标准电影洗版策略 & 标准剧集洗版策略），同时兼容本地与 115：
  1. 通用前置：40 位 SHA-1 逐字节完全相同自动去重（彻底消除同批重复文件生成 .dup1）；
  2. 压制电影洗版（分段 -part1/-part2、不同剪辑版/3D 自动隔离保护）：
     - 精确去中文同名去重；
     - 存在非 3D >=1080p BluRay 时，删除非纯 CMCT 的 720p/SD；
     - 同 (剪辑版, 分辨率)：BluRay 洗 WEB；纯 CMCT (非 CMCTV/3D/WEB) 洗 FRDS；纯 PTer 洗 XPcl@PTer/WiKi；1080p 无 BD 时多 WEB 留最优；
     - 跨分辨率：存在 2160p 时仅淘汰低分辨率 WEB-DL/WEB（严保 1080p BluRay 不被 2160p WEB-DL 洗掉）；
     - 多 2160p WEB-DL/WEB：有 DV+HDR 留最优 1 个；否则有 DV/HDR 留 DV 与 HDR 各最优 1 个（自动淘汰单纯 2160p SDR）；全 SDR 留最优 1 个；
  3. Remux 电影洗版：按 (res, normalized_edition, part) 分桶，Remux > 非Remux，中文组 > EPSiLON，DV > HDR > SDR，
     同档体积绝对优势 (>=25%且>=5GiB 或 >=20%且>=10GiB) 覆盖组名，组名 CMCT > ADE > CHD > 其他；
  4. 压制剧集 / 动漫洗版（仅按集号覆盖裁决，不做整季完整度淘汰，完美支持连载追更与补集）：
     - 同 (季, 画质)：40 位同 SHA-1 去重 -> 封装铁律 (.mkv 覆盖 .ts 时删 .ts) -> 发行版本桶选优去重（自动从次优桶补齐缺集）；
     - 跨画质：同季有 2160p.hdr/2160p.dv 时淘汰已覆盖的 2160p(SDR)；无 hdr/dv 且同时有 1080p + 2160p(SDR) 时淘汰已覆盖的非蓝光 1080p；
     - 无论普通剧还是动漫，1080p BluRay/Remux 始终保护不被洗掉。
"""

from __future__ import annotations

import os
import re
from collections import defaultdict
from typing import Any

from .parser import human_size, strip_chinese_keep_english

# ============================== 正则与常量（与 标准电影洗版策略 对齐） ==============================

YEAR_TOKEN_RE = re.compile(r"(?:^|[^0-9])(19\d{2}|20\d{2})(?:$|[^0-9])")
REMUX_RE = re.compile(r"(?i)(?:^|[^a-z0-9])remux(?:$|[^a-z0-9])")
RES_2160_RE = re.compile(r"(?i)(?:^|[^a-z0-9])(?:2160p|4k|uhd)(?:$|[^a-z0-9])")
RES_1080_RE = re.compile(r"(?i)(?:^|[^a-z0-9])1080[pi](?:$|[^a-z0-9])")
RES_720_RE = re.compile(r"(?i)(?:^|[^a-z0-9])720p(?:$|[^a-z0-9])")
AVC_1080_HINT_RE = re.compile(r"(?i)(?:^|[^a-z0-9])(?:avc|vc-?1|mpeg-?2)(?:$|[^a-z0-9])")

SRC_BLURAY_RE = re.compile(r"(?i)(?:^|[^a-z0-9])(?:blue?-?r+ay|bdrip|bdremux)(?:$|[^a-z0-9])")
DV_RE = re.compile(r"(?i)(?:^|[^a-z0-9])(?:dv|dovi|dolby[ ._-]?vision)(?:$|[^a-z])")
HDR_RE = re.compile(r"(?i)(?:^|[^a-z0-9])(?:hdr10\+|hdr10|hdr|hlg)(?:$|[^a-z0-9])")
GRP_RE = re.compile(r"-([A-Za-z0-9._@]+)$")
LEADING_FANSUB_RE = re.compile(r"^\[([^\]]{1,40})\]")
V2_RE = re.compile(r"(?i)(?:^|[^a-z0-9])(?:v([2-9])|proper|repack)(?:$|[^a-z0-9])")
PART_RE = re.compile(r"(?i)(?:^|[^a-z0-9])(?:part|pt|disc|disk|cd)[ ._-]?([1-9])(?:$|[^a-z0-9])")
DUP_COPY_SUFFIX_RE = re.compile(r"(?:\s*\(\d+\)|\.dup\d+)$", re.I)

# 剧集/综艺同集分段与衍生期标识（防将「第1期上/下」「Part 1/2」「加更/先导/纯享」误判为重复集洗删）
_TV_EN_PART_RE = re.compile(r"(?i)(?:^|[^a-z0-9])(?:part|pt|disc|disk|cd)[ ._-]?([1-9]|[a-d])(?:$|[^a-z0-9])")
_TV_CN_PART_AFTER_EP_RE = re.compile(
    r"(?i)(?:第\s*[0-9零〇一二两三四五六七八九十百]+\s*[期集话話回]|(?:s\d{1,3}[ ._-]*)?ep?\d{1,4}|(?:19|20)\d{2}[.\-_]?\d{2}[.\-_]?\d{2})"
    r"\s*[\(\[（【._\-\s]*([上中下])(?:[集期篇部])?[\)\]）】]?(?![\u4e00-\u9fff])"
)
_TV_CN_PART_BRACKET_RE = re.compile(r"[\(\[（【]\s*([上中下])(?:[集期篇部])?\s*[\)\]）】]")
_TV_CN_PART_WORD_RE = re.compile(r"(?:^|[\s._\-\(\[（【])([上中下])[集篇部](?:$|[\s._\-\)\]）】])")
_TV_VARIETY_SEG_RULES = (
    ("加更", r"加更版?"),
    ("先导", r"先导片?"),
    ("纯享", r"纯享版?"),
    ("未播", r"未播(?:花絮|片段|版)?"),
    ("超前", r"超前(?:营业|看|篇|聚会)?"),
    ("陪看", r"陪看版?"),
    ("精编", r"精编版?"),
    ("衍生", r"衍生版?"),
    ("抢先", r"抢先看?"),
    ("番外", r"番外篇?"),
    ("彩蛋", r"彩蛋篇?"),
    ("特别企划", r"特别企划"),
    ("直拍", r"直拍"),
)
_TV_DATE_TOKEN_RE = re.compile(
    r"(?<!\d)(19\d{2}|20\d{2})(?:[.\-_ ](0[1-9]|1[0-2])[.\-_ ](0[1-9]|[12]\d|3[01])|(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01]))(?!\d)"
)


def _extract_tv_part_and_date(fn: str) -> tuple[str, str]:
    """提取剧集/综艺的分段标识（Part 1/2、上/中/下、加更/先导/纯享等）与播映日期 token。"""
    stem = _clean_stem(fn)
    tags: list[str] = []

    mp = _TV_EN_PART_RE.search(stem)
    if mp:
        tags.append(f"part:{mp.group(1).lower()}")

    cn_part = ""
    m_cn = _TV_CN_PART_AFTER_EP_RE.search(stem) or _TV_CN_PART_BRACKET_RE.search(stem) or _TV_CN_PART_WORD_RE.search(stem)
    if m_cn:
        cn_part = m_cn.group(1)
        tags.append(f"cn:{cn_part}")

    for lbl, pat in _TV_VARIETY_SEG_RULES:
        if re.search(pat, stem):
            tags.append(f"var:{lbl}")

    date_tok = ""
    md = _TV_DATE_TOKEN_RE.search(stem)
    if md:
        mm = md.group(2) or md.group(4) or ""
        dd = md.group(3) or md.group(5) or ""
        if mm and dd:
            date_tok = f"{md.group(1)}{mm}{dd}"

    return ("|".join(sorted(set(tags))), date_tok)


def _assign_series_ep_keys(items: list[dict[str, Any]]) -> None:
    """为同季剧集候选生成分段安全的覆盖键 `_ep_keys`（(ep, part_tag, date_tag_if_conflict)）。"""
    raw_meta: list[tuple[dict[str, Any], str, str]] = []
    dates_by_ep_part: dict[tuple[int, str], set[str]] = defaultdict(set)
    for x in items:
        ptag, dtok = _extract_tv_part_and_date(str(x.get("name") or ""))
        raw_meta.append((x, ptag, dtok))
        if dtok:
            for e in (x.get("eps") or ()):
                dates_by_ep_part[(int(e), ptag)].add(dtok)

    for x, ptag, dtok in raw_meta:
        ekeys: set[tuple[int, str, str]] = set()
        for e in (x.get("eps") or ()):
            ei = int(e)
            # 仅当同一 (ep, part_tag) 下存在多个不同明确播映日期时才按日期区分，防止无日期压制版与带日期版本无法互相洗版
            use_dt = dtok if (dtok and len(dates_by_ep_part.get((ei, ptag), ())) > 1) else ""
            ekeys.add((ei, ptag, use_dt))
        x["_ep_keys"] = ekeys

_ENC_CMCT_RE = re.compile(r"(?i)(?:^|[.\s_\-@\[\(])cmct(?:$|[.\s_\-\]\).])")
_ENC_FRDS_RE = re.compile(r"(?i)(?:^|[.\s_\-@\[\(])frds(?:$|[.\s_\-\]\).])")
_ENC_XPCL_PTER_RE = re.compile(r"(?i)-xpcl@pter$")
_ENC_PURE_PTER_RE = re.compile(r"(?i)-pter$")
_ENC_WIKI_RE = re.compile(r"(?i)(?:-|@)wiki$")
_ENC_3D_RE = re.compile(r"(?i)(?:^|[.\s_\-\[\(])(3d|h-?sbs|hou|half-sbs|sbs)(?:$|[.\s_\-\]\)])")
_ENC_RES_2160_RE = re.compile(r"(?i)(?:^|[^a-z0-9])2160p(?:$|[^a-z0-9])")
_ENC_RES_4K_RE = re.compile(r"(?i)(?:^|[^a-z0-9])(?:uhd|4k(?![ ._-]*(?:restor|remaster|scan)))(?:$|[^a-z0-9])")
_ENC_RES_SD_RE = re.compile(r"(?i)(?:^|[^a-z0-9])(?:576[pi]|480[pi])(?:$|[^a-z0-9])")
_ENC_TV_DVD_RE = re.compile(r"(?i)(?:^|[^a-z0-9])(?:hdtv|dvdrip|dvd\d?|sdtv|pdtv)(?:$|[^a-z0-9])")
_ENC_DVHDR_RE = re.compile(r"(?i)(?:^|[^a-z0-9])(?:dvhdr|hdrdv)(?:$|[^a-z0-9])")
_ENC_DV_RE = re.compile(r"(?i)(?:^|[^a-z0-9])(?:dv|dovi|dolby[ ._-]?vision)(?:$|[^a-z0-9])")
_ENC_HDR_RE = re.compile(r"(?i)(?:^|[^a-z0-9])(?:hdr10\+|hdr10plus|hdr10|hdr|hlg)(?:$|[^a-z0-9])")
_ENC_HDR_PLUS_RE = re.compile(r"(?i)(?:^|[^a-z0-9])(?:hdr10\+|hdr10plus)(?:$|[^a-z0-9])")
_ENC_HLG_RE = re.compile(r"(?i)(?:^|[^a-z0-9])hlg(?:$|[^a-z0-9])")
_ENC_ED_FULL_RE = re.compile(
    r"(?i)(?:^|[^a-z0-9])(extended|unrated|uncut|directors?[ ._\'’-]*s?[ ._-]?cut|theatrical|final[ ._-]?cut|"
    r"imax|open[ ._-]?matte|3d|h-?sbs|sbs|b&w|black[ ._-]?(?:and|&)[ ._-]?white|redux|"
    r"part[ ._-]?\d|cd\d|disc[ ._-]?\d)(?:$|[^a-z0-9])"
)
_ENC_ED_TAIL_DC_RE = re.compile(r"(?i)(?:^|[^a-z0-9])dc(?:$|[^a-z0-9])")
_ENC_ATMOS_RE = re.compile(r"(?i)(?:^|[^a-z0-9])(?:truehd|atmos|dts[ ._-]?hd|dts[ ._-]?x)(?:$|[^a-z0-9])")
_ENC_DDP_RE = re.compile(r"(?i)(?:^|[^a-z0-9])(?:ddp|dd\+|eac3|e-ac-3|dd5\.1|ac3)(?:$|[^a-z0-9])")
_ENC_HEVC_RE = re.compile(r"(?i)(?:^|[^a-z0-9])(?:h\.?265|x265|hevc)(?:$|[^a-z0-9])")
_ENC_WEBDL_RE = re.compile(r"(?i)(?:^|[^a-z0-9])web[ ._-]?dl(?:$|[^a-z0-9])")
_ENC_WEB_RE = re.compile(
    r"(?i)(?:^|[^a-z0-9])(?:web[ ._-]?dl|webrip|web|amzn|dsnp|atvp|hmax|nf|netflix|hulu|pcok|iqy|iqiyi|friday|hami|kktv|myvideo)(?:$|[^a-z0-9])"
)
_ENC_SERIES_BLURAY_RE = re.compile(
    r"(?i)(?<![a-z0-9])("
    r"remux|bdremux|bd[ ._-]?remux|blu-?ray|blu_ray|bdrip|bd_rip|brrip|bdmv|"
    r"bd-?box|bdbox|uhdbd|uhd-?bd|bd1080p|bd720p|bd2160p|bd"
    r")(?![a-z0-9])"
)
_ENC_TIER_LBL = {4: "2160p", 3: "1080p", 2: "720p", 1: "SD"}

REMUX_EDITION_RULES = [
    ("CC",            r"cc|criterion(?:\s+collection)?"),
    ("BFI",           r"bfi"),
    ("Arrow",         r"arrow(?:\s+video)?"),
    ("Eureka",        r"eureka|moc|masters[ ._-]of[ ._-]cinema"),
    ("Indicator",     r"indicator"),
    ("SecondSight",   r"second[ ._-]sight"),
    ("Shout",         r"shout[ ._-]factory|scream[ ._-]factory"),
    ("Vinegar",       r"vinegar[ ._-]syndrome"),
    ("88Films",       r"88[ ._-]films"),
    ("Imprint",       r"imprint"),
    ("DC",            r"dc|director\'?s?[ ._-]cut"),
    ("Extended",      r"extended(?:\s+cut|\s+edition)?|ext"),
    ("Unrated",       r"unrated"),
    ("Uncut",         r"uncut"),
    ("FinalCut",      r"final[ ._-]cut"),
    ("Ultimate",      r"ultimate[ ._-](?:cut|edition)"),
    ("Redux",         r"redux"),
    ("AssemblyCut",   r"assembly[ ._-]cut|workprint|recut|roadshow"),
    ("IMAX",          r"imax"),
    ("OpenMatte",     r"open[ ._-]matte"),
    ("3D",            r"3d|hsbs|sbs|hou|mvc"),
    ("B&W",           r"b&w|black[ ._-]and[ ._-]white|monochrome|noir[ ._-]edition|chrome[ ._-]edition"),
    ("International", r"international(?:[ ._-](?:cut|version|edition))?|\beur[ ._-]cut\b"),
    ("Theatrical",    r"theatrical(?:[ ._-](?:cut|version|edition))?|us[ ._-]version"),
]
REMUX_GROUP_PRIO = {"CMCT": 3, "ADE": 2, "CHD": 1}
REMUX_FOREIGN_NO_SUB_GROUPS = {"EPSILON"}
SIZE_DOMINANCE_RATIO = 1.25
SIZE_DOMINANCE_MIN_BYTES = 5 * 1024 ** 3
SIZE_DOMINANCE_10G_RATIO = 1.20
SIZE_DOMINANCE_10G_BYTES = 10 * 1024 ** 3
MAX_MISSING_EPS = 2


def _clean_stem(fn: str) -> str:
    return os.path.splitext(fn)[0].rstrip(" .")


def _tech_tail(fn: str) -> str:
    stem = _clean_stem(fn)
    for m in YEAR_TOKEN_RE.finditer(stem):
        if m.start() > 0 and stem[:m.start()].strip(" ._-[("):
            return stem[m.end():]
    return stem


def _extract_remux_group(fn: str) -> tuple[str, int]:
    m = GRP_RE.search(_clean_stem(fn))
    if not m:
        return "OTHER", 0
    raw = m.group(1)
    base = raw.split("@")[-1].upper()
    if base in ("CMCT", "CMCTV"):
        return raw, REMUX_GROUP_PRIO["CMCT"]
    if base in ("ADE", "ADWEB"):
        return raw, REMUX_GROUP_PRIO["ADE"]
    if base in ("CHD", "CHDPAD", "CHDWEB"):
        return raw, REMUX_GROUP_PRIO["CHD"]
    if base in REMUX_FOREIGN_NO_SUB_GROUPS:
        return raw, -1
    return raw, 0


def detect_series_source_label(filename: str) -> str:
    """识别剧集片源标签（用于保护 1080p BluRay/Remux 不被 2160p WEB-DL 洗掉）。"""
    low = (filename or "").lower()
    if REMUX_RE.search(low) or low.endswith((".iso", ".m2ts")):
        return "Remux"
    if _ENC_SERIES_BLURAY_RE.search(low):
        return "BluRay"
    if _ENC_WEB_RE.search(low):
        return "WEB"
    if _ENC_TV_DVD_RE.search(low):
        return "TV_DVD"
    return "OTHER"


# ============================== 1. 电影洗版（Encode + Remux） ==============================

def parse_encode_movie_meta(fn: str, size: int) -> dict[str, Any]:
    s = os.path.splitext(fn)[0]
    if _ENC_RES_2160_RE.search(s):
        tier = 4
    elif RES_1080_RE.search(s):
        tier = 3
    elif RES_720_RE.search(s):
        tier = 2
    elif _ENC_RES_SD_RE.search(s):
        tier = 1
    elif _ENC_RES_4K_RE.search(s):
        tier = 4
    else:
        tier = 1 if _ENC_TV_DVD_RE.search(s) else 3

    if REMUX_RE.search(s) or fn.lower().endswith(".iso"):
        src = "Remux"
    elif SRC_BLURAY_RE.search(s):
        src = "BluRay"
    elif _ENC_WEBDL_RE.search(s):
        src = "WEB-DL"
    elif _ENC_WEB_RE.search(s):
        src = "WEB"
    elif _ENC_TV_DVD_RE.search(s):
        src = "TV_DVD"
    else:
        src = "UNKNOWN"

    if _ENC_DVHDR_RE.search(s):
        dr = "DV+HDR"
    else:
        d, h = bool(_ENC_DV_RE.search(s)), bool(_ENC_HDR_RE.search(s))
        dr = "DV+HDR" if (d and h) else ("DV" if d else ("HDR" if h else "SDR"))

    tags = set()
    for x in _ENC_ED_FULL_RE.findall(s):
        nm = re.sub(r"[ ._\'’-]+", "_", x.lower())
        if "director" in nm:
            nm = "directors_cut"
        elif nm in ("h_sbs", "sbs"):
            nm = "3d"
        tags.add(nm)
    ym = YEAR_TOKEN_RE.search(s)
    if ym and _ENC_ED_TAIL_DC_RE.search(s[ym.end():]):
        tags.add("directors_cut")

    gm = GRP_RE.search(s.rstrip(" ."))
    grp_raw = gm.group(1) if gm else "-"
    clean_name = strip_chinese_keep_english(fn)
    return {
        "tier": tier,
        "res": _ENC_TIER_LBL[tier],
        "src": src,
        "dr": dr,
        "ed": tuple(sorted(tags)),
        "grp_raw": grp_raw,
        "size": int(size or 0),
        "clean_name": clean_name,
        "is_dup_copy": bool(DUP_COPY_SUFFIX_RE.search(_clean_stem(fn))),
    }


def _parse_remux_meta(fn: str, size: int) -> dict[str, Any]:
    tail = _tech_tail(fn)
    stem = _clean_stem(fn)
    low = fn.lower()
    if RES_2160_RE.search(stem):
        res = "2160p"
    elif RES_1080_RE.search(stem) or AVC_1080_HINT_RE.search(tail):
        res = "1080p"
    elif RES_720_RE.search(stem):
        res = "720p"
    elif low.endswith((".iso", ".m2ts")):
        res = "2160p" if size >= 48 * 1024 ** 3 else "1080p"
    else:
        res = "1080p"

    dv, hdr = bool(DV_RE.search(tail)), bool(HDR_RE.search(tail))
    if res == "2160p":
        dr_tier, dr_label = (2, "DV+HDR" if hdr else "DV") if dv else ((1, "HDR") if hdr else (0, "SDR"))
    else:
        dr_tier, dr_label = 0, "SDR"

    eds = []
    for label, pat in REMUX_EDITION_RULES:
        if re.search(r"(?i)(?:^|[^a-z0-9])(?:" + pat + r")(?:$|[^a-z0-9])", tail):
            eds.append(label)
    mp = PART_RE.search(tail)
    part = f"Part{mp.group(1)}" if mp else ""
    mv = V2_RE.search(tail)
    rev = (int(mv.group(1)) if (mv and mv.group(1)) else (2 if mv else 1))
    grp_raw, grp_prio = _extract_remux_group(fn)
    return {
        "res": res,
        "dr_tier": dr_tier,
        "dr_label": dr_label,
        "editions": tuple(sorted(set(eds))),
        "part": part,
        "rev": rev,
        "grp_raw": grp_raw,
        "grp_prio": grp_prio,
        "is_remux": bool(REMUX_RE.search(stem) or low.endswith((".iso", ".m2ts"))),
        "is_dup_copy": bool(DUP_COPY_SUFFIX_RE.search(stem)),
        "size": int(size or 0),
    }


def _encode_web_rank(c: dict[str, Any]) -> tuple:
    m = c["meta"]
    s = os.path.splitext(m["clean_name"])[0]
    hdr_sub = 2 if _ENC_HDR_PLUS_RE.search(s) else (0 if _ENC_HLG_RE.search(s) else 1)
    audio = 2 if _ENC_ATMOS_RE.search(s) else (1 if _ENC_DDP_RE.search(s) else 0)
    codec = 1 if _ENC_HEVC_RE.search(s) else 0
    is_mkv = 1 if m["clean_name"].lower().endswith(".mkv") else 0
    not_dup = 0 if m.get("is_dup_copy") else 1
    prefer_old = 1 if c.get("origin") == "old" else 0
    return (hdr_sub, audio, codec, is_mkv, m["size"], not_dup, prefer_old)


def _pick_remux_bucket_winner(bcands: list[dict[str, Any]]) -> tuple[dict[str, Any], list[tuple[dict[str, Any], str]]]:
    if len(bcands) == 1:
        return bcands[0], []
    normal = [c for c in bcands if c["rmeta"]["grp_prio"] >= 0]
    foreign_losers = [c for c in bcands if c["rmeta"]["grp_prio"] < 0] if normal else []
    pool = normal if normal else bcands

    max_dr = max(c["rmeta"]["dr_tier"] for c in pool)
    top_dr = [c for c in pool if c["rmeta"]["dr_tier"] == max_dr]

    def base_k(c: dict) -> tuple:
        m = c["rmeta"]
        return (m["grp_prio"], m["rev"], m["size"], 0 if m["is_dup_copy"] else 1, 1 if c.get("origin") == "old" else 0)

    def size_k(c: dict) -> tuple:
        m = c["rmeta"]
        return (m["size"], m["grp_prio"], m["rev"], 0 if m["is_dup_copy"] else 1, 1 if c.get("origin") == "old" else 0)

    prio_best = max(top_dr, key=base_k)
    size_best = max(top_dr, key=size_k)
    sz_p, sz_s = prio_best["rmeta"]["size"], size_best["rmeta"]["size"]
    diff = sz_s - sz_p
    is_size_dom = (
        size_best is not prio_best
        and sz_p > 0
        and (
            (sz_s >= sz_p * SIZE_DOMINANCE_RATIO and diff >= SIZE_DOMINANCE_MIN_BYTES)
            or (sz_s >= sz_p * SIZE_DOMINANCE_10G_RATIO and diff >= SIZE_DOMINANCE_10G_BYTES)
        )
    )
    winner = size_best if is_size_dom else prio_best
    wm = winner["rmeta"]
    losers: list[tuple[dict[str, Any], str]] = []
    for c in foreign_losers:
        losers.append((c, f"Remux 无中字外组 ({c['rmeta']['grp_raw']})，保留 {wm['grp_raw']}"))
    for c in pool:
        if c is winner:
            continue
        cm = c["rmeta"]
        if cm["dr_tier"] < wm["dr_tier"]:
            reason = f"Remux 2160p 动态范围更优 ({wm['dr_label']} > {cm['dr_label']})"
        elif is_size_dom and cm["grp_prio"] > wm["grp_prio"]:
            reason = f"Remux 同画质体积明显更优 ({human_size(wm['size'])} vs {human_size(cm['size'])})"
        elif cm["grp_prio"] < wm["grp_prio"]:
            reason = f"Remux 组名优先级更高 ({wm['grp_raw']} > {cm['grp_raw']})"
        elif cm["rev"] < wm["rev"]:
            reason = f"Remux 修订版更优 (V{wm['rev']} > V{cm['rev']})"
        elif cm["size"] < wm["size"]:
            reason = f"Remux 同级体积更大 ({human_size(wm['size'])} > {human_size(cm['size'])})"
        else:
            reason = "Remux 同级重复，保留已有版本"
        losers.append((c, reason))
    return winner, losers


def decide_movie_wash(
    raw_candidates: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], dict[str, Any], str]]]:
    """
    对同一部电影 (同 tmdb_id) 的全部候选视频执行洗版裁决（含同 SHA-1 去重 + 压制洗版 + Remux 洗版）。
    每个候选 dict 需包含: {'id': 唯一标识, 'name': 目标标准文件名, 'size': int, 'sha1': str, 'origin': 'new'|'old'}。
    返回 (winners, [(loser, winner, reason), ...])。
    """
    if len(raw_candidates) <= 1:
        return list(raw_candidates), []

    cands = []
    for raw in raw_candidates:
        c = dict(raw)
        c["meta"] = parse_encode_movie_meta(c["name"], int(c.get("size") or 0))
        orig_n = str(c.get("orig_name") or c["name"])
        c["meta"]["is_dup_copy"] = bool(
            DUP_COPY_SUFFIX_RE.search(_clean_stem(orig_n)) or DUP_COPY_SUFFIX_RE.search(_clean_stem(c["name"]))
        )
        cands.append(c)

    deleted: dict[int, tuple[dict[str, Any], str]] = {}

    def mark_del(loser: dict, winner: dict, reason: str) -> None:
        if id(loser) not in deleted and loser is not winner:
            deleted[id(loser)] = (winner, reason)

    # 0A) 40 位 SHA-1 逐字节完全相同去重（优先老库 > 无 .dupN > 顺序靠前）
    by_sha: dict[str, list[dict]] = defaultdict(list)
    for c in cands:
        sha = str(c.get("sha1") or "").strip().upper()
        if len(sha) == 40:
            by_sha[sha].append(c)
    for _, grp in by_sha.items():
        if len(grp) > 1:
            grp.sort(
                key=lambda x: (1 if x.get("origin") == "old" else 0, 0 if x["meta"]["is_dup_copy"] else 1, -len(x["name"])),
                reverse=True,
            )
            best = grp[0]
            tag = "目标库已有" if best.get("origin") == "old" else "同批已有"
            for dup in grp[1:]:
                mark_del(dup, best, f"SHA-1 完全相同去重（{tag}）")

    # 0B) 去中文后精确同名去重（老库优先 > 无 .dupN > 体积更大）
    by_clean: dict[str, list[dict]] = defaultdict(list)
    for c in cands:
        if id(c) in deleted:
            continue
        base_nm = DUP_COPY_SUFFIX_RE.sub("", _clean_stem(c["meta"]["clean_name"])).lower() + os.path.splitext(c["meta"]["clean_name"])[1].lower()
        by_clean[base_nm].append(c)
    for _, grp in by_clean.items():
        if len(grp) > 1:
            grp.sort(
                key=lambda x: (1 if x.get("origin") == "old" else 0, 0 if x["meta"]["is_dup_copy"] else 1, x["meta"]["size"]),
                reverse=True,
            )
            best = grp[0]
            tag = "目标库" if best.get("origin") == "old" else "同批"
            for dup in grp[1:]:
                mark_del(dup, best, f"去重：同名文件已存在于{tag}")

    # 0C) Remux 子集独立按 Remux 铁律洗版（Remux 与压制版互不干扰，避免压制误洗 Remux）
    remux_active = [c for c in cands if id(c) not in deleted and c["meta"]["src"] == "Remux"]
    if len(remux_active) > 1:
        for c in remux_active:
            c["rmeta"] = _parse_remux_meta(c["name"], c["meta"]["size"])
        by_res_ed: dict[str, set[str]] = defaultdict(set)
        for c in remux_active:
            for e in c["rmeta"]["editions"]:
                by_res_ed[c["rmeta"]["res"]].add(e)
        rbuckets: dict[tuple, list[dict]] = defaultdict(list)
        for c in remux_active:
            rm = c["rmeta"]
            eds = rm["editions"]
            if "Theatrical" in eds and not (by_res_ed[rm["res"]] - {"Theatrical", "CC", "BFI", "Arrow", "Eureka", "Indicator", "SecondSight", "Shout", "Vinegar", "88Films", "Imprint"}):
                eds = tuple(e for e in eds if e != "Theatrical")
            rbuckets[(rm["res"], eds, rm["part"])].append(c)
        for _, bcands in rbuckets.items():
            if len(bcands) > 1:
                w, ls = _pick_remux_bucket_winner(bcands)
                for l_c, rsn in ls:
                    mark_del(l_c, w, rsn)

    # ===== 压制电影铁律（100% 沿用 decide_encode_candidates） =====
    active = [c for c in cands if id(c) not in deleted and c["meta"]["src"] != "Remux"]

    # 1) 存在非 3D >=1080p BluRay 一律删非纯 CMCT 720p/SD
    hd_bds = [c for c in active if c["meta"]["tier"] >= 3 and c["meta"]["src"] == "BluRay" and not _ENC_3D_RE.search(c["meta"]["clean_name"])]
    if hd_bds:
        ref = hd_bds[0]
        for c in active:
            if c["meta"]["tier"] <= 2 and not _ENC_CMCT_RE.search(c["meta"]["clean_name"]):
                mark_del(c, ref, f"铁律：存在 >=1080p BD，删除非 CMCT {c['meta']['res']}")

    # 2) 同画质同剪辑版本规则
    active = [c for c in cands if id(c) not in deleted and c["meta"]["src"] != "Remux"]
    by_et: dict[tuple, list[dict]] = defaultdict(list)
    for c in active:
        by_et[(c["meta"]["ed"], c["meta"]["tier"])].append(c)
    for (ed, tier), vs in by_et.items():
        if len(vs) <= 1:
            continue
        tl = _ENC_TIER_LBL[tier]
        bds = [x for x in vs if x["meta"]["src"] == "BluRay"]
        webs = [x for x in vs if x["meta"]["src"] in ("WEB-DL", "WEB")]
        if bds and webs:
            for w in webs:
                mark_del(w, bds[0], f"同画质({tl})存在 BluRay，洗掉 WEB 源")

        rem = [x for x in vs if id(x) not in deleted]
        cmcts = [
            x for x in rem
            if _ENC_CMCT_RE.search(x["meta"]["clean_name"])
            and not _ENC_3D_RE.search(x["meta"]["clean_name"])
            and x["meta"]["src"] not in ("WEB-DL", "WEB")
        ]
        cmct_bds = [x for x in cmcts if x["meta"]["src"] == "BluRay"]
        pters = [
            x for x in rem
            if _ENC_PURE_PTER_RE.search(_clean_stem(x["meta"]["clean_name"]))
            and not _ENC_3D_RE.search(x["meta"]["clean_name"])
        ]
        pter_bds = [x for x in pters if x["meta"]["src"] == "BluRay"]
        for x in rem:
            stem = _clean_stem(x["meta"]["clean_name"])
            if _ENC_FRDS_RE.search(x["meta"]["clean_name"]):
                if x["meta"]["src"] == "BluRay":
                    if cmct_bds:
                        mark_del(x, cmct_bds[0], f"同画质({tl}) 纯 CMCT BluRay 胜出洗掉 FRDS")
                elif cmcts:
                    mark_del(x, (cmct_bds[0] if cmct_bds else cmcts[0]), f"同画质({tl}) 纯 CMCT 胜出洗掉 FRDS")
            elif pters and _ENC_XPCL_PTER_RE.search(stem) and not (x["meta"]["src"] == "BluRay" and not pter_bds):
                mark_del(x, (pter_bds[0] if pter_bds else pters[0]), f"同画质({tl}) 纯 PTer 胜出洗掉 XPcl@PTer")
            elif pters and _ENC_WIKI_RE.search(stem) and not (x["meta"]["src"] == "BluRay" and not pter_bds):
                mark_del(x, (pter_bds[0] if pter_bds else pters[0]), f"同画质({tl}) 纯 PTer 胜出洗掉 WiKi")

        rem = [x for x in vs if id(x) not in deleted]
        if tier == 3 and not bds:
            w3 = [x for x in rem if x["meta"]["src"] in ("WEB-DL", "WEB")]
            if len(w3) > 1:
                best = max(w3, key=_encode_web_rank)
                for x in w3:
                    if x is not best:
                        mark_del(x, best, "同画质(1080p WEB)多版本只留最优")

    # 3) 跨画质 & 2160p WEB-DL 多版本规则（严格保护 1080p BluRay 不被 2160p WEB-DL 洗掉）
    active = [c for c in cands if id(c) not in deleted and c["meta"]["src"] != "Remux"]
    by_ed: dict[tuple, list[dict]] = defaultdict(list)
    for c in active:
        by_ed[c["meta"]["ed"]].append(c)
    for ed, vs in by_ed.items():
        p2160 = [x for x in vs if x["meta"]["tier"] == 4]
        if p2160:
            ref4k = max(p2160, key=_encode_web_rank)
            for x in vs:
                if x["meta"]["tier"] < 4 and x["meta"]["src"] in ("WEB-DL", "WEB"):
                    mark_del(x, ref4k, f"跨画质洗版：存在 2160p，删除 {x['meta']['res']} {x['meta']['src']}")
        w2160 = [x for x in vs if id(x) not in deleted and x["meta"]["tier"] == 4 and x["meta"]["src"] in ("WEB-DL", "WEB")]
        if len(w2160) > 1:
            by_dr: dict[str, list[dict]] = defaultdict(list)
            for x in w2160:
                by_dr[x["meta"]["dr"]].append(x)
            if by_dr["DV+HDR"]:
                keep_w = [max(by_dr["DV+HDR"], key=_encode_web_rank)]
                tag = "2160p WEB-DL 仅留最优 DV+HDR"
            elif by_dr["DV"] or by_dr["HDR"]:
                keep_w = []
                if by_dr["DV"]:
                    keep_w.append(max(by_dr["DV"], key=_encode_web_rank))
                if by_dr["HDR"]:
                    keep_w.append(max(by_dr["HDR"], key=_encode_web_rank))
                tag = "2160p WEB-DL 仅留 DV/HDR 各一，淘汰单纯 2160p SDR"
            else:
                keep_w = [max(w2160, key=_encode_web_rank)]
                tag = "2160p WEB-DL 仅留最优 SDR"
            kids = {id(k) for k in keep_w}
            for x in w2160:
                if id(x) not in kids:
                    mark_del(x, keep_w[0], tag)

    winners = [c for c in cands if id(c) not in deleted]
    losers = [(c, deleted[id(c)][0], deleted[id(c)][1]) for c in cands if id(c) in deleted]
    return winners, losers


# ============================== 2. 压制剧集 / 动漫同季洗版 ==============================

def _extract_tv_release_profile(fn: str, vsize: int) -> tuple[str, tuple]:
    """100% 沿用 gd_series_tidy.extract_release_profile 桶键与排序规则。"""
    stem, ext = os.path.splitext(fn)
    low = stem.lower()
    m = GRP_RE.search(stem.rstrip(" ."))
    if m:
        group = m.group(1)
    else:
        m2 = LEADING_FANSUB_RE.match(stem)
        group = m2.group(1).strip() if m2 else "UNKNOWN"

    if re.search(r"(?<![a-z0-9])(2160p|4k|uhd)(?![a-z0-9])", low):
        res_score, res_tag = 3, "2160p"
    elif re.search(r"(?<![a-z0-9])1080[pi](?![a-z0-9])", low):
        res_score, res_tag = 2, "1080p"
    elif re.search(r"(?<![a-z0-9])720p(?![a-z0-9])", low):
        res_score, res_tag = 1, "720p"
    else:
        res_score, res_tag = 0, "SD"

    has_dv = bool(re.search(r"(?<![a-z0-9])(dv|dovi|dolby[ ._-]?vision)(?![a-z])", low))
    has_hdr = bool(re.search(r"(?<![a-z0-9])(hdr\d*\+?|hlg)", low))
    has_edr = bool(re.search(r"(?<![a-z0-9])edr(?![a-z0-9])", low))
    if has_dv and has_hdr:
        dr_score, dr_tag = 3, "DV.HDR"
    elif has_dv:
        dr_score, dr_tag = 2, "DV"
    elif has_hdr:
        dr_score, dr_tag = 1, "HDR"
    else:
        dr_score, dr_tag = 0, ("EDR" if has_edr else "SDR")

    if re.search(r"(?<![a-z0-9])remux(?![a-z0-9])", low):
        src_score, src_tag = 3, "Remux"
    elif re.search(r"(?<![a-z0-9])(blu-?ray|bdrip|\bbd\b)(?![a-z0-9])", low):
        src_score, src_tag = 2, "BluRay"
    elif re.search(r"(?<![a-z0-9])hq(?![a-z0-9])", low):
        src_score, src_tag = 1, "HQ"
    elif re.search(r"(?<![a-z0-9])(web-?dl|webdl)(?![a-z0-9])", low):
        src_score, src_tag = 0, "WEB-DL"
    else:
        src_score, src_tag = 0, "OTHER"

    is_hfr = bool(re.search(r"(?<![a-z0-9])(hfr|60fps|50fps|120fps)(?![a-z0-9])", low))
    is_hevc = bool(re.search(r"(?<![a-z0-9])(x265|h[ .]?265|hevc)(?![a-z0-9])", low))
    codec_tag = "H265" if is_hevc else "H264"
    is_mkv = 1 if ext.lower() == ".mkv" else 0
    audio_score = 2 if re.search(r"(?<![a-z0-9])(atmos|truehd|dts-?hd)", low) else (
        1 if re.search(r"(?<![a-z0-9])(ddp|dd\+|e-?ac-?3|dts|flac)", low) else 0
    )

    parts = [group, res_tag, dr_tag, src_tag]
    if is_hfr:
        parts.append("60fps")
    parts.extend([codec_tag, ext.lower().lstrip(".")])
    bkey = ".".join(parts)
    qrank = (res_score, dr_score, src_score, int(vsize or 0), int(has_edr), audio_score, is_mkv, int(is_hfr), int(is_hevc))
    return bkey, qrank


def _dedup_series_same_qdir(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], dict[str, Any], str]]]:
    if len(items) <= 1:
        return list(items), []

    def _ext_prio(fn: str) -> int:
        ext = os.path.splitext(fn)[1].lower()
        return 0 if ext == ".mkv" else (2 if ext == ".ts" else 1)

    losers: list[tuple[dict[str, Any], dict[str, Any], str]] = []
    # 0) 40 位同 SHA-1 先去重（老库优先）
    sha_seen: dict[str, dict[str, Any]] = {}
    after_sha: list[dict[str, Any]] = []
    for x in sorted(items, key=lambda z: (0 if z.get("origin") == "old" else 1, _ext_prio(z["name"]), z["name"].lower())):
        sha = str(x.get("sha1") or "").strip().upper()
        if len(sha) == 40 and sha in sha_seen:
            losers.append((x, sha_seen[sha], "剧集同画质 SHA-1 完全相同去重"))
        else:
            if len(sha) == 40:
                sha_seen[sha] = x
            after_sha.append(x)

    ordered = sorted(after_sha, key=lambda x: (0 if x.get("origin") == "old" else 1, -int(x.get("size") or 0), x["name"].lower()))
    _assign_series_ep_keys(ordered)
    with_eps = [x for x in ordered if x.get("_ep_keys")]
    no_eps = [x for x in ordered if not x.get("_ep_keys")]

    kept: list[dict[str, Any]] = []
    # 无集号文件按主名去重（.mkv 优于 .ts，同封装老库优先）
    seen_no_ep: dict[str, dict[str, Any]] = {}
    for x in sorted(no_eps, key=lambda it: (_ext_prio(it["name"]), 0 if it.get("origin") == "old" else 1, -int(it.get("size") or 0), it["name"].lower())):
        k = _clean_stem(x["name"]).lower()
        if k in seen_no_ep:
            w = seen_no_ep[k]
            rsn = "剧集封装优先：同名已有 .mkv，淘汰 .ts" if (x["name"].lower().endswith(".ts") and w["name"].lower().endswith(".mkv")) else "同画质精确同名重复（保留已有）"
            losers.append((x, w, rsn))
        else:
            seen_no_ep[k] = x
            kept.append(x)

    if len(with_eps) <= 1:
        kept.extend(with_eps)
        return kept, losers

    # 无重复 (集号, 分段/加更) 键直接全部保留（完美支持追更新集、补集以及上下期/Part分段/加更隔离）
    ep_seen: set[tuple[int, str, str]] = set()
    has_dup = False
    for x in with_eps:
        for e in x["_ep_keys"]:
            if e in ep_seen:
                has_dup = True
                break
            ep_seen.add(e)
        if has_dup:
            break
    if not has_dup:
        kept.extend(with_eps)
        return kept, losers

    # 封装铁律：同季同画质存在 .mkv 覆盖某 .ts 的全部 (集号, 分段) 时，优先淘汰 .ts
    mkv_eps = {ep for x in with_eps if x["name"].lower().endswith(".mkv") for ep in x["_ep_keys"]}
    ts_dropped: list[dict[str, Any]] = []
    rem_eps: list[dict[str, Any]] = []
    for x in with_eps:
        if mkv_eps and x["name"].lower().endswith(".ts") and set(x["_ep_keys"]).issubset(mkv_eps):
            ts_dropped.append(x)
        else:
            rem_eps.append(x)

    kept_eps_items: list[dict[str, Any]] = []
    if len(rem_eps) <= 1:
        kept_eps_items = list(rem_eps)
    else:
        buckets: dict[str, dict[str, Any]] = {}
        all_eps = {ep for x in rem_eps for ep in x["_ep_keys"]}
        total_unique = len(all_eps)
        for x in rem_eps:
            bkey, qrank = _extract_tv_release_profile(x["name"], int(x.get("size") or 0))
            b = buckets.setdefault(bkey, {"items": [], "eps": set(), "ranks": [], "sizes": [], "old_cnt": 0})
            b["items"].append((x, qrank))
            b["eps"].update(x["_ep_keys"])
            b["ranks"].append(qrank)
            b["sizes"].append(int(x.get("size") or 0))
            if x.get("origin") == "old":
                b["old_cnt"] += 1

        def _bscore(b: dict[str, Any]) -> tuple:
            ep_cnt = len(b["eps"])
            enough = 1 if ep_cnt >= max(1, total_unique - MAX_MISSING_EPS) else 0
            avg_sz = sum(b["sizes"]) / max(1, len(b["sizes"]))
            sz_tier = int(avg_sz // (256 * 1024 * 1024))
            rep = b["ranks"][0]
            return (enough, ep_cnt, rep[0], rep[1], rep[2], sz_tier, rep[4], rep[5], rep[6], rep[7], avg_sz, b["old_cnt"])

        ranked_buckets = sorted(buckets.items(), key=lambda kv: _bscore(kv[1]), reverse=True)
        best_key = ranked_buckets[0][0]
        covered: dict[tuple[int, str, str], dict[str, Any]] = {}
        dropped_eps: list[dict[str, Any]] = []

        for _, b in ranked_buckets:
            for x, qrank in sorted(b["items"], key=lambda pair: (pair[1], 1 if pair[0].get("origin") == "old" else 0), reverse=True):
                ekeys = x["_ep_keys"]
                if any(e not in covered for e in ekeys):
                    kept_eps_items.append(x)
                    for e in ekeys:
                        covered.setdefault(e, x)
                else:
                    dropped_eps.append(x)

        for d_item in dropped_eps:
            w_item = covered.get(min(d_item["_ep_keys"]), kept_eps_items[0] if kept_eps_items else d_item)
            losers.append((d_item, w_item, f"同季同画质选优去重（保留 [{best_key}]）"))

    kept.extend(kept_eps_items)
    for d_item in ts_dropped:
        w_item = next(
            (k for k in kept_eps_items if k["name"].lower().endswith(".mkv") and (set(k["_ep_keys"]) & set(d_item["_ep_keys"]))),
            kept_eps_items[0] if kept_eps_items else d_item,
        )
        losers.append((d_item, w_item, "剧集封装优先：同集已有 .mkv，淘汰 .ts"))

    return kept, losers


def decide_series_season_wash(
    season_candidates: list[dict[str, Any]],
    *,
    hdr_wash_1080_web: bool = False,
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], dict[str, Any], str]]]:
    """
    对同一部剧同一季 (tmdb_id, season_num) 的全部候选视频执行洗版裁决（100% 沿用 run_encode_series_wash）：
      每个候选 dict 需包含: {'id': 唯一标识, 'name': 文件名, 'size': int, 'sha1': str,
                            'qdir': '1080p'|'2160p'|'2160p.hdr'|'2160p.dv', 'eps': set[int], 'origin': 'new'|'old'}。
      hdr_wash_1080_web=False（默认）：无 2160p SDR 时保留 1080p WEB 兼顾非 HDR 设备；
      hdr_wash_1080_web=True ：允许 2160p.hdr/dv 一并洗掉已覆盖集号的非蓝光 1080p（仍严保 1080p BluRay/Remux）。
    返回 (winners, [(loser, winner, reason), ...])。
    """
    if len(season_candidates) <= 1:
        return list(season_candidates), []

    by_q: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for raw in season_candidates:
        c = dict(raw)
        c["eps"] = set(c.get("eps") or ())
        c["src_lbl"] = c.get("src_lbl") or detect_series_source_label(c["name"])
        raw_q = c.get("qdir")
        if isinstance(raw_q, (tuple, list)):
            raw_q = raw_q[-1] if raw_q else ""
        q_key = str(raw_q or "1080p")
        c["qdir"] = q_key
        by_q[q_key].append(c)

    all_losers: list[tuple[dict[str, Any], dict[str, Any], str]] = []
    qmap: dict[str, list[dict[str, Any]]] = {}

    # Step 1: 同 (季, 画质) 去重选优
    for qdir, grp in sorted(by_q.items()):
        k_g, l_g = _dedup_series_same_qdir(grp)
        if k_g:
            qmap[qdir] = k_g
        all_losers.extend(l_g)

    # 统一跨画质分段覆盖键（保证跨画质洗版同样隔离上下期 / Part / 加更 / 不同播映日期）
    all_surv_q = [it for q_items in qmap.values() for it in q_items]
    _assign_series_ep_keys(all_surv_q)

    # Step 2: 同季跨画质洗版精简（严格保护 1080p BluRay/Remux，按 (集号, 分段) 覆盖淘汰防误删追更与上下期）
    hi_items = qmap.get("2160p.hdr", []) + qmap.get("2160p.dv", [])
    has_hi = bool(hi_items)
    hi_winner_by_ep: dict[tuple[int, str, str], dict[str, Any]] = {}
    if has_hi:
        for hi in hi_items:
            for epk in hi["_ep_keys"]:
                hi_winner_by_ep.setdefault(epk, hi)

    # 2A: 有 2160p.hdr / 2160p.dv 时，淘汰已覆盖的 2160p(SDR)
    if has_hi and "2160p" in qmap:
        hi_eps = set(hi_winner_by_ep)
        surv_sdr = []
        for item in qmap["2160p"]:
            if item["_ep_keys"] and item["_ep_keys"].issubset(hi_eps):
                w = hi_winner_by_ep[min(item["_ep_keys"])]
                all_losers.append((item, w, f"剧集跨画质洗版：同季已有 {w['qdir']} 覆盖，淘汰 2160p(SDR)"))
            else:
                surv_sdr.append(item)
        qmap["2160p"] = surv_sdr

    # 2B: 可选策略：开启 hdr_wash_1080_web 时，允许 2160p.hdr/dv 一并淘汰已覆盖的非蓝光 1080p（严保 1080p BluRay/Remux）
    if has_hi and hdr_wash_1080_web and "1080p" in qmap:
        hi_eps = set(hi_winner_by_ep)
        surv_1080_hi = []
        for item in qmap["1080p"]:
            if item["_ep_keys"] and item["_ep_keys"].issubset(hi_eps):
                if item["src_lbl"] in ("BluRay", "Remux"):
                    surv_1080_hi.append(item)
                    continue
                w = hi_winner_by_ep[min(item["_ep_keys"])]
                all_losers.append((item, w, f"剧集跨画质洗版：同季已有 {w['qdir']} 覆盖，淘汰非蓝光 1080p"))
            else:
                surv_1080_hi.append(item)
        qmap["1080p"] = surv_1080_hi

    # 2C: 无 2160p.hdr/dv，且同时有 1080p 与 2160p(SDR) 时，淘汰已覆盖的非蓝光 1080p；保护 1080p BluRay/Remux
    elif (not has_hi) and ("1080p" in qmap) and ("2160p" in qmap):
        sdr4k_winner_by_ep: dict[tuple[int, str, str], dict[str, Any]] = {}
        for it4k in qmap["2160p"]:
            for epk in it4k["_ep_keys"]:
                sdr4k_winner_by_ep.setdefault(epk, it4k)
        sdr4k_eps = set(sdr4k_winner_by_ep)
        surv_1080 = []
        for item in qmap["1080p"]:
            if item["_ep_keys"] and item["_ep_keys"].issubset(sdr4k_eps):
                if item["src_lbl"] in ("BluRay", "Remux"):
                    surv_1080.append(item)
                    continue
                w = sdr4k_winner_by_ep[min(item["_ep_keys"])]
                all_losers.append((item, w, "剧集跨画质洗版：同季已有 2160p(SDR) 覆盖，淘汰非蓝光 1080p"))
            else:
                surv_1080.append(item)
        qmap["1080p"] = surv_1080

    winners = [item for q_items in qmap.values() for item in q_items]
    for it in winners:
        it.pop("_ep_keys", None)
    for l_it, w_it, _ in all_losers:
        l_it.pop("_ep_keys", None)
        w_it.pop("_ep_keys", None)
    return winners, all_losers
