# -*- coding: utf-8 -*-
"""
115 网盘 pickcode <-> 文件/目录 ID 双向编解码（纯 Python 标准库，零外部依赖）。

pickcode 结构：
  - 仅由 0-9 和 a-z 共 36 个字符构成；
  - 目录前缀为 fa/fb/fc/fd/fe，文件前缀为 a/b/c/d/e；
  - 末尾 4 字符是同一用户固定“不动点”（明文首位固定为 '0'）经前缀替换表加密的结果；
  - 中间部分解密后是文件/目录 ID 的 36 进制表示；
  - 根目录 id=0 对应空字符串 ""。
"""

from __future__ import annotations

from string import ascii_lowercase, digits
from typing import Final

ALPHABET: Final[str] = digits + ascii_lowercase

PREFIX_TO_TRANSTAB: Final[dict[str, dict[int, int]]] = {
    "a": str.maketrans("fuln1ytpj3smg8d5a094qh7cxkbi62zvewro", ALPHABET),
    "b": str.maketrans("sk721n9a0emlfpcrzbqdw3gjh6ty5xui48vo", ALPHABET),
    "c": str.maketrans("ywcz3hite6f1j0guoakvdb2ns7p8qr9ml5x4", ALPHABET),
    "d": str.maketrans("rq2vl5o7wsken9u8tp4jg3zbyc6xmhifd01a", ALPHABET),
    "e": str.maketrans("ljm9eqbcfhw7ktv3x1dgp5ua8y6s4znr2io0", ALPHABET),
    "fa": str.maketrans("fumk0ytpj3sng8d5a194qh7cxlbi62zvewro", ALPHABET),
    "fb": str.maketrans("sk732o9a1enmfpcrzbqdw4gjh6ty5xui08vl", ALPHABET),
    "fc": str.maketrans("ywcz6hite9f4j3gup2kvdb5osal0qr1nm8x7", ALPHABET),
    "fd": str.maketrans("on6vl0r2wpkeq9u3ts8jg7zbyc1xmhifd45a", ALPHABET),
    "fe": str.maketrans("ljm0es2cfhwakqv6x4dgp8r1by9u7znt5io3", ALPHABET),
}

PREFIX_TO_TRANSTAB_REV: Final[dict[str, dict[int, int]]] = {
    k: {v: k2 for k2, v in tab.items()} for k, tab in PREFIX_TO_TRANSTAB.items()
}

PREFIX_TO_FIRST_SUFFIX: Final[dict[str, str]] = {
    k: chr(tab[ord("0")]) for k, tab in PREFIX_TO_TRANSTAB.items()
}

FIRST_SUFFIX_TO_PREFIX: Final[dict[str, str]] = {
    v: k for k, v in PREFIX_TO_FIRST_SUFFIX.items()
}


def b36encode(n: int) -> str:
    if n < 0:
        return "-" + b36encode(-n)
    if n < 36:
        return ALPHABET[n]
    chars: list[str] = []
    while n:
        n, r = divmod(n, 36)
        chars.append(ALPHABET[r])
    return "".join(reversed(chars))


def b36decode(s: str) -> int:
    return int(s, 36)


def get_stable_point(pickcode: str) -> str:
    """从任意属于该用户的有效 pickcode 推导 4 位不动点（首位恒为 '0'）。"""
    pc = str(pickcode or "").strip()
    n = len(pc)
    if n < 4:
        return "0" * (4 - n) + pc
    if n >= 6 and pc[:2] in ("fa", "fb", "fc", "fd", "fe"):
        prefix = pc[:2]
    elif n >= 5 and pc[0] in ("a", "b", "c", "d", "e"):
        prefix = pc[0]
    elif pc[-4] == "0":
        return pc[-4:]
    else:
        prefix = FIRST_SUFFIX_TO_PREFIX[pc[-4]]
    return pc[-4:].translate(PREFIX_TO_TRANSTAB_REV[prefix])


def is_valid_pickcode(pickcode: str) -> bool:
    if not pickcode:
        return True
    if pickcode.strip(ALPHABET):
        return False
    n = len(pickcode)
    if (pickcode.startswith("f") and n < 7) or n < 6:
        return False
    prefix = pickcode[:2] if pickcode.startswith("f") else pickcode[0]
    return prefix in PREFIX_TO_TRANSTAB and prefix == FIRST_SUFFIX_TO_PREFIX.get(pickcode[-4])


def pickcode_to_id(pickcode: str) -> int:
    if not pickcode:
        return 0
    if pickcode.startswith("f"):
        prefix = pickcode[:2]
        cipher = pickcode[2:-4]
    else:
        prefix = pickcode[0]
        cipher = pickcode[1:-4]
    return b36decode(cipher.translate(PREFIX_TO_TRANSTAB_REV[prefix]))


def id_to_pickcode(
    file_id: int,
    stable_point: str = "0000",
    prefix: str = "a",
) -> str:
    if not file_id:
        return ""
    if file_id < 0:
        raise ValueError(f"文件/目录 ID 不能为负数: {file_id!r}")
    sp = str(stable_point or "0000")
    n = len(sp)
    prefix_ = prefix or "a"
    is_plain_sp = True
    if n < 4:
        sp = "0" * (4 - n) + sp
    elif n >= 6 and sp[:2] in ("fa", "fb", "fc", "fd", "fe"):
        prefix_ = sp[:2]
        is_plain_sp = False
    elif n >= 5 and sp[0] in ("a", "b", "c", "d", "e"):
        prefix_ = sp[0]
        is_plain_sp = False
    elif sp[-4] != "0":
        prefix_ = FIRST_SUFFIX_TO_PREFIX[sp[-4]]
        is_plain_sp = False
    if n > 4:
        sp = sp[-4:]

    eff_prefix = prefix or prefix_
    transtab = PREFIX_TO_TRANSTAB[eff_prefix]
    if is_plain_sp:
        suffix = sp.translate(transtab)
    elif not prefix or prefix == prefix_:
        suffix = sp
        prefix_ = eff_prefix
    else:
        plain_sp = sp.translate(PREFIX_TO_TRANSTAB_REV[prefix_])
        suffix = plain_sp.translate(transtab)
        prefix_ = prefix
    cipher = b36encode(file_id).translate(transtab)
    return prefix_ + cipher + suffix


def to_id(pickcode_or_id: int | str) -> int:
    if isinstance(pickcode_or_id, int):
        if pickcode_or_id < 0:
            raise ValueError(f"文件/目录 ID 不能为负数: {pickcode_or_id!r}")
        return pickcode_or_id
    s = str(pickcode_or_id or "").strip()
    if not s:
        return 0
    if s[0] in ("a", "b", "c", "d", "e", "f"):
        return pickcode_to_id(s)
    return int(s)


def to_pickcode(
    id_or_pickcode: int | str,
    stable_point: str = "0000",
    prefix: str = "a",
) -> str:
    if not id_or_pickcode:
        return ""
    if isinstance(id_or_pickcode, str):
        s = id_or_pickcode.strip()
        if not s:
            return ""
        if s[0] in ("a", "b", "c", "d", "e", "f"):
            return s
        file_id = int(s)
    else:
        file_id = int(id_or_pickcode)
    return id_to_pickcode(file_id, stable_point=stable_point, prefix=prefix)


__all__ = [
    "ALPHABET",
    "PREFIX_TO_TRANSTAB",
    "PREFIX_TO_TRANSTAB_REV",
    "PREFIX_TO_FIRST_SUFFIX",
    "FIRST_SUFFIX_TO_PREFIX",
    "b36encode",
    "b36decode",
    "get_stable_point",
    "is_valid_pickcode",
    "pickcode_to_id",
    "id_to_pickcode",
    "to_id",
    "to_pickcode",
]
