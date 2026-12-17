# -*- coding: utf-8 -*-
"""
人工别名 / 钉选规则表（overrides.json）。

用于解决“发行商自拟英文名未录入 TMDB 别名”（如 CATCHPLAY 的 The Fixer / Vice / Killer Angel / Black Dawn）
或“同名同年歧义作品”等纯文件名规则存在理论上限的场景。

支持键格式（由精确到宽松匹配，标题自动经 textnorm.norm 归一化）：
  1. "<title>|<year>|<platform_label>"  例: "The Fixer|2023|台区平台"
  2. "<title>|<year>"                   例: "Black Dawn|2012"
  3. "<title>|<platform_label>"         例: "The Fixer|台区平台"
  4. "<title>"                          例: "Special Custom Title"
"""

import json
import os
from typing import Any, Optional

from .textnorm import norm


def _make_key(title: str, year: Optional[int] = None, platform: str = "") -> str:
    nt = norm(title)
    parts = [nt]
    if year:
        parts.append(str(int(year)))
    if platform:
        parts.append(platform.strip().lower())
    return "|".join(parts)


class UserOverrides:
    """加载并查询 overrides.json 中的人工钉选条目（优先级仅次于 L0 SHA-1/L0.5）。"""

    def __init__(self, path: str = ""):
        self.path = (path or "").strip()
        self._rules: dict[str, dict[str, Any]] = {}
        self._raw: dict[str, Any] = {}
        if self.path and os.path.isfile(self.path):
            self._load()

    @property
    def enabled(self) -> bool:
        return bool(self._rules)

    def count(self) -> int:
        return len(self._rules)

    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as fp:
                raw = json.load(fp)
            if not isinstance(raw, dict):
                return
            self._raw = raw
            entries = raw.get("rules") if isinstance(raw.get("rules"), dict) else raw
            for raw_k, val in entries.items():
                if str(raw_k).startswith("_") or not isinstance(val, dict):
                    continue
                mtype = str(val.get("media_type") or "").strip().lower()
                tid = val.get("tmdb_id")
                if mtype not in ("movie", "tv") or not tid:
                    continue
                try:
                    tid_int = int(tid)
                except (TypeError, ValueError):
                    continue
                if tid_int <= 0:
                    continue
                segs = [s.strip() for s in str(raw_k).split("|")]
                t_norm = norm(segs[0])
                if not t_norm:
                    continue
                yr_part = None
                plat_part = ""
                for s in segs[1:]:
                    if s.isdigit() and len(s) == 4 and yr_part is None:
                        yr_part = int(s)
                    elif s:
                        plat_part = s.lower()
                norm_k = _make_key(t_norm, yr_part, plat_part)
                self._rules[norm_k] = {
                    "media_type": mtype,
                    "tmdb_id": tid_int,
                    "note": str(val.get("note") or raw_k),
                }
        except Exception as exc:
            print(f"[警告] 读取人工钉选表失败 ({self.path}): {exc}")

    def lookup(
        self,
        queries: list[tuple[str, str, Optional[int]]],
        plat_hint: Optional[dict[str, Any]] = None,
    ) -> Optional[dict[str, Any]]:
        if not self._rules or not queries:
            return None
        plat_label = str((plat_hint or {}).get("label") or "").strip().lower()
        for q, _, y in queries:
            nq = norm(q)
            if not nq:
                continue
            cand_keys = []
            if y and plat_label:
                cand_keys.append(f"{nq}|{y}|{plat_label}")
            if y:
                cand_keys.append(f"{nq}|{y}")
            if plat_label:
                cand_keys.append(f"{nq}|{plat_label}")
            cand_keys.append(nq)
            for ck in cand_keys:
                hit = self._rules.get(ck)
                if hit:
                    return dict(hit)
        return None
