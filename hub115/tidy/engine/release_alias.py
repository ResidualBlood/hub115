# -*- coding: utf-8 -*-
"""
发布别名键提炼工具（由 sync_sha1_index.py 全量同步与 MetaStore 实时沉淀共同复用，确保口径 100% 一致）。
"""

from __future__ import annotations

from typing import Iterable

from .parser import build_queries
from .textnorm import RE_CJK, RE_HANGUL, RE_KANA, db_norm_key, norm


def is_valid_release_norm_key(nk: str) -> bool:
    if not nk:
        return False
    min_len = 2 if (RE_CJK.search(nk) or RE_KANA.search(nk) or RE_HANGUL.search(nk)) else 3
    return len(nk) >= min_len


def derive_alias_keys(names: Iterable[str]) -> list[tuple[str, str]]:
    """
    从一组文件名或目录名中提炼规范化的发布别名映射 [(norm_key, sample_alias), ...]。
    同时保留原始大小写样本（同 norm_key 优先较短较干净的样本）。
    """
    best_sample: dict[str, str] = {}
    clean_names = [str(n).strip() for n in names if n and str(n).strip()]
    if not clean_names:
        return []

    for name in clean_names:
        for q, _, _ in build_queries([name]):
            if not q or len(q) > 160:
                continue
            keys = {
                db_norm_key(q, remove_diacritics=False),
                db_norm_key(q, remove_diacritics=True),
                norm(q),
            }
            for nk in keys:
                if not is_valid_release_norm_key(nk):
                    continue
                prev = best_sample.get(nk)
                if prev is None or (len(q) < len(prev) and len(q) >= 2):
                    best_sample[nk] = q
    return list(best_sample.items())
