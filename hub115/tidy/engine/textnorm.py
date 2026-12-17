# -*- coding: utf-8 -*-
"""统一文本归一化工具：繁简转换（优先 zhconv，回退内置 Unihan 单字表）、去拉丁变音符、保留日韩原文字母与续集序号提取。"""

from __future__ import annotations

import re
import unicodedata
from typing import Optional

try:
    import zhconv  # type: ignore[import-not-found]
except ImportError:
    zhconv = None

from .zh_t2s import t2s_builtin

ZH_BACKEND: str = "zhconv" if zhconv is not None else "builtin_unihan"

RE_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
RE_KANA = re.compile(r"[\u3040-\u30fa\u30fc-\u30ff]")
RE_HANGUL = re.compile(r"[\uac00-\ud7af]")
# 排除 U+30FB 片假名中点「・」，与离线主库 norm_key 口径 100% 对齐
RE_NON_ALNUM_DB = re.compile(r"[^\w\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30fa\u30fc-\u30ff\uac00-\ud7af]+", re.UNICODE)
RE_NORM_STRIP = re.compile(r"[^0-9a-z\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30fa\u30fc-\u30ff\uac00-\ud7af]")

_ROMAN_MAP = {
    "i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5,
    "vi": 6, "vii": 7, "viii": 8, "ix": 9, "x": 10,
    "xi": 11, "xii": 12,
}
_CN_SEQ_MAP = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}

_TAIL_LATIN_SEQ_RE = re.compile(
    r"(?i)^(.+?)(?:[\s:：\-_·]+(?:part|pt|vol\.?|chapter|episode)?\s*(\d{1,2}|i{1,3}|iv|v|vi{1,3}|ix|x|xi|xii))$"
)
_TAIL_CN_SEQ_RE = re.compile(
    r"^(.+?[\u3400-\u4dbf\u4e00-\u9fff])(?:\s*第\s*([2-9]|1[0-5]|[二三四五六七八九十])\s*[部集]?|\s*([2-9]|1[0-5]))$"
)


def to_simplified(s: Optional[str]) -> str:
    """将文本中的繁体中文统一转为简体中文（优先 zhconv，缺失时自动回退内置 Unihan 单字映射表）。"""
    if not s:
        return ""
    if not RE_CJK.search(s):
        return s
    if zhconv is not None:
        try:
            return zhconv.convert(s, "zh-cn")
        except Exception:
            pass
    return t2s_builtin(s)


def strip_diacritics(s: str) -> str:
    """剥离拉丁变音符号（如 Amélie -> Amelie, Shōgun -> Shogun），保留日文假名浊音与韩文音节。"""
    if not s:
        return ""
    out_chars = []
    for ch in s:
        if "\u3040" <= ch <= "\u30ff" or "\uac00" <= ch <= "\ud7af":
            out_chars.append(ch)
            continue
        decomp = unicodedata.normalize("NFKD", ch)
        filtered = "".join(c for c in decomp if unicodedata.category(c) != "Mn")
        out_chars.append(filtered)
    return unicodedata.normalize("NFKC", "".join(out_chars))


def norm(s: Optional[str]) -> str:
    """用于标题相似度比对、去重与缓存键的统一归一化。"""
    if not s:
        return ""
    t = to_simplified(s)
    t = strip_diacritics(t).lower().replace("&", "and")
    t = re.sub(r"^(?:the|a|an)[\s._-]+", "", t.strip())
    return RE_NORM_STRIP.sub("", t)


def db_norm_key(s: Optional[str], remove_diacritics: bool = False) -> str:
    """兼容既有 emby_meta.sqlite `media_aliases.norm_key` 索引格式的归一化键。"""
    if not s:
        return ""
    t = to_simplified(s)
    if remove_diacritics:
        t = strip_diacritics(t)
    t = re.sub(r"[\(（][^\)）]{1,12}[\)）]$", "", t.lower().strip()).strip()
    return RE_NON_ALNUM_DB.sub("", t)


def extract_sequel_num(title: Optional[str]) -> tuple[str, Optional[int]]:
    """提取片名主体与尾部续集编号，避免把 4 位年份或片名唯一数字误判为续集号。"""
    if not title:
        return "", None
    t = strip_diacritics(to_simplified(title)).strip()
    t = re.sub(r"[\(（][^\)）]{1,12}[\)）]$", "", t).strip()
    m = _TAIL_LATIN_SEQ_RE.match(t)
    if m:
        head, tok = m.group(1).strip(), m.group(2).lower()
        base_n = norm(head)
        if len(base_n) >= 3:
            if tok.isdigit():
                val = int(tok)
                if 1 <= val <= 20:
                    return base_n, val
            elif tok in _ROMAN_MAP:
                return base_n, _ROMAN_MAP[tok]

    m_cn = _TAIL_CN_SEQ_RE.match(t)
    if m_cn:
        head = m_cn.group(1).strip()
        tok = m_cn.group(2) or m_cn.group(3) or ""
        base_n = norm(head)
        if len(base_n) >= 2 and tok:
            if tok.isdigit():
                val = int(tok)
                if 2 <= val <= 15:
                    return base_n, val
            elif tok in _CN_SEQ_MAP and _CN_SEQ_MAP[tok] >= 2:
                return base_n, _CN_SEQ_MAP[tok]

    return norm(t), None
