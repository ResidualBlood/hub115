# -*- coding: utf-8 -*-
"""
零依赖自然排序与中文拼音序键生成器（供 115 子树、Emby 本地索引与星标索引共用）：
  - 连续数字按整数值比较（如 2 < 10，而非字典序 '10' < '2'）；
  - 英文字母大小写不敏感；
  - GB2312 一级简体汉字（3,755 字）按拼音首字母与英文字母穿插排序，且同首字母内严格按 GB2312 拼音序排列，
    与 115 云端名称排序高度一致；
  - 所有分段令牌均为纯整数 4 元组，杜绝混合类型比较异常，配合单字符 LRU 缓存可高速处理十万级条目。
"""

from __future__ import annotations

from functools import lru_cache
import re

_NUM_SPLIT_RE = re.compile(r"(\d+)")

# GB2312 一级汉字（0xB0A1 - 0xD7F9）按拼音首字母划分的编码下界（与 23 个拼音首字母对应，不含 i/u/v）
_GB2312_PINYIN_BOUNDS: tuple[tuple[int, int], ...] = (
    (0xB0A1, ord("a")),
    (0xB0C5, ord("b")),
    (0xB2C1, ord("c")),
    (0xB4EE, ord("d")),
    (0xB6EA, ord("e")),
    (0xB7A2, ord("f")),
    (0xB8C1, ord("g")),
    (0xB9FE, ord("h")),
    (0xBBF7, ord("j")),
    (0xBFA6, ord("k")),
    (0xC0AC, ord("l")),
    (0xC2E8, ord("m")),
    (0xC4C3, ord("n")),
    (0xC5B6, ord("o")),
    (0xC5BE, ord("p")),
    (0xC6DA, ord("q")),
    (0xC8BB, ord("r")),
    (0xC8F6, ord("s")),
    (0xCBFA, ord("t")),
    (0xCDDA, ord("w")),
    (0xCEF4, ord("x")),
    (0xD1B9, ord("y")),
    (0xD4D1, ord("z")),
)

_Token = tuple[int, int, int, int]


@lru_cache(maxsize=8192)
def _non_ascii_char_token(ch: str) -> _Token:
    """将非 ASCII 字符映射为统一 4 元组令牌；一级简体汉字落入对应拼音首字母桶并按 GB2312 拼音序排列。"""
    try:
        raw = ch.encode("gbk")
    except UnicodeEncodeError:
        return (3, ord(ch), 0, 0)
    if len(raw) == 2:
        code = (raw[0] << 8) | raw[1]
        if 0xB0A1 <= code <= 0xD7F9:
            # 二分查找所属拼音首字母区间
            lo, hi = 0, len(_GB2312_PINYIN_BOUNDS) - 1
            letter = ord("a")
            while lo <= hi:
                mid = (lo + hi) // 2
                if _GB2312_PINYIN_BOUNDS[mid][0] <= code:
                    letter = _GB2312_PINYIN_BOUNDS[mid][1]
                    lo = mid + 1
                else:
                    hi = mid - 1
            # 桶 2 与英文小写字母共享，二级键 0 使同首字母汉字按 115 习惯紧邻对应英文前，三级键为 GB2312 拼音码
            return (2, letter, 0, code)
    return (3, ord(ch), 0, 0)


def natural_name_sort_key(name: object) -> tuple[_Token, ...]:
    """生成可直接用于 Python sort(key=...) 的自然排序 + 简体拼音序比较键。"""
    s = str(name or "")
    if not s:
        return ()
    out: list[_Token] = []
    for part in _NUM_SPLIT_RE.split(s):
        if not part:
            continue
        if part.isascii() and part.isdigit():
            out.append((1, int(part), len(part), 0))
            continue
        for ch in part:
            oc = ord(ch)
            if oc < 128:
                if 65 <= oc <= 90:  # A-Z
                    out.append((2, oc + 32, 1, 0))
                elif 97 <= oc <= 122:  # a-z
                    out.append((2, oc, 1, 0))
                else:
                    # 常见符号（# / . / - / _ / 空格等）排在数字与字母前
                    out.append((0, oc, 0, 0))
            else:
                out.append(_non_ascii_char_token(ch))
    return tuple(out)
