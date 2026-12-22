# -*- coding: utf-8 -*-
"""
通用备份文件筛选引擎（filters.py）：
  - 支持预设类型（all / media / video / custom）、自动跳过下载临时文件（.!qB / .part / .tmp 等）、
    文件大小上下限（MB）、扩展名白名单/黑名单、排除目录名、通配符/正则（re:...）包含与排除、
    以及本机写入静置保护（min_age_sec）；
  - 向后兼容旧版 filter_json（{"file_filter": "all" | "media"}）；
  - 提供目录级提前剪枝 should_skip_dir()、文件级判定 evaluate_file() 与面板在线规则测试 test_sample()。
"""

from __future__ import annotations

import fnmatch
import re
import time
from collections.abc import Iterable, Mapping
from typing import Any, Optional

DEFAULT_VIDEO_EXTS: frozenset[str] = frozenset(
    {
        ".mkv", ".mp4", ".ts", ".m2ts", ".iso", ".avi", ".mov", ".wmv",
        ".flv", ".webm", ".rmvb", ".m4v", ".mpg", ".mpeg", ".vob", ".strm",
    }
)
DEFAULT_SUB_EXTS: frozenset[str] = frozenset(
    {".srt", ".ass", ".ssa", ".vtt", ".sup", ".idx", ".sub"}
)
DEFAULT_EXCLUDE_DIRS: tuple[str, ...] = (
    "@eaDir",
    "#recycle",
    ".deletedByTMM",
    ".DS_Store",
    "System Volume Information",
    "$RECYCLE.BIN",
)
TEMP_SUFFIXES: tuple[str, ...] = (
    ".!qb",
    ".part",
    ".tmp",
    ".temp",
    ".crdownload",
    ".aria2",
    ".bc!",
    ".download",
    ".hub115.part",
    ".downloading",
    ".filepart",
)
TEMP_PREFIXES: tuple[str, ...] = (".~", "._", "~$")


def _split_tokens(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, str):
        raw_parts = re.split(r"[\r\n,;，；]+", val)
    elif isinstance(val, Iterable):
        raw_parts = [str(x) for x in val]
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for p in raw_parts:
        s = str(p or "").strip()
        if not s:
            continue
        k = s.casefold()
        if k not in seen:
            seen.add(k)
            out.append(s)
    return out


def _norm_exts(val: Any) -> list[str]:
    toks = _split_tokens(val)
    out: list[str] = []
    seen: set[str] = set()
    for t in toks:
        s = t.lstrip("*").strip().lower()
        if not s:
            continue
        if not s.startswith("."):
            s = "." + s
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _split_lines(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, str):
        parts = val.splitlines()
    elif isinstance(val, Iterable):
        parts = [str(x) for x in val]
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        s = str(p or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def normalize_filter_spec(raw: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """将任意前端输入或旧版 filter_json 规范化为统一结构，并校验非法正则。"""
    src = dict(raw) if isinstance(raw, Mapping) else {}
    preset = str(src.get("preset") or src.get("file_filter") or "all").strip().lower()
    if preset not in ("all", "media", "video", "custom"):
        preset = "all"

    skip_temp = bool(src.get("skip_temp_files", True))
    min_mb = max(0.0, float(src.get("min_size_mb") or 0.0))
    max_mb = max(0.0, float(src.get("max_size_mb") or 0.0))
    if max_mb > 0 and min_mb > max_mb:
        raise ValueError(f"最小文件体积 ({min_mb} MB) 不能大于最大文件体积 ({max_mb} MB)")

    min_age = max(0, min(86400 * 7, int(src.get("min_age_sec") or 0)))
    inc_exts = _norm_exts(src.get("include_exts"))
    exc_exts = _norm_exts(src.get("exclude_exts"))
    if "exclude_dirs" in src:
        exc_dirs = _split_tokens(src.get("exclude_dirs"))
    else:
        exc_dirs = list(DEFAULT_EXCLUDE_DIRS)

    inc_pats = _split_lines(src.get("include_patterns"))
    exc_pats = _split_lines(src.get("exclude_patterns"))

    # 预编译校验正则语法，保存规则前即刻暴露错误
    for label, pats in (("包含规则", inc_pats), ("排除规则", exc_pats)):
        for pat in pats:
            if pat.startswith("re:"):
                expr = pat[3:].strip()
                if not expr:
                    continue
                try:
                    re.compile(expr, re.IGNORECASE)
                except re.error as exc:
                    raise ValueError(f"{label}正则语法错误 ({pat!r}): {exc}") from exc

    return {
        "preset": preset,
        "file_filter": "media" if preset == "media" else ("video" if preset == "video" else "all"),
        "skip_temp_files": skip_temp,
        "min_size_mb": round(min_mb, 3) if min_mb > 0 else 0,
        "max_size_mb": round(max_mb, 3) if max_mb > 0 else 0,
        "min_age_sec": min_age,
        "include_exts": inc_exts,
        "exclude_exts": exc_exts,
        "exclude_dirs": exc_dirs,
        "include_patterns": inc_pats,
        "exclude_patterns": exc_pats,
    }


def _extract_ext(filename: str) -> str:
    nm = str(filename or "").strip()
    if not nm:
        return ""
    dot = nm.rfind(".")
    if dot <= 0 or dot == len(nm) - 1:
        return ""
    return nm[dot:].lower()


class _CompiledPattern:
    __slots__ = ("raw", "is_regex", "rx", "glob")

    def __init__(self, raw: str) -> None:
        self.raw = raw
        if raw.startswith("re:"):
            self.is_regex = True
            self.rx = re.compile(raw[3:].strip(), re.IGNORECASE)
            self.glob = ""
        else:
            self.is_regex = False
            self.rx = None
            self.glob = raw.casefold()

    def match(self, name: str, rel_path: str) -> bool:
        if self.is_regex and self.rx is not None:
            return bool(self.rx.search(rel_path) or self.rx.search(name))
        nm_l = name.casefold()
        rp_l = rel_path.casefold()
        if "/" in self.glob:
            return fnmatch.fnmatchcase(rp_l, self.glob)
        return fnmatch.fnmatchcase(nm_l, self.glob) or fnmatch.fnmatchcase(rp_l, self.glob)


class BackupFileFilter:
    """运行期高速零分配文件与目录筛选器。"""

    def __init__(
        self,
        spec: Optional[Mapping[str, Any]] = None,
        *,
        video_exts: Optional[Iterable[str]] = None,
        sub_exts: Optional[Iterable[str]] = None,
    ) -> None:
        self.spec = normalize_filter_spec(spec)
        self._video_exts = frozenset(_norm_exts(video_exts)) if video_exts else DEFAULT_VIDEO_EXTS
        self._sub_exts = frozenset(_norm_exts(sub_exts)) if sub_exts else DEFAULT_SUB_EXTS
        self._media_exts = self._video_exts | self._sub_exts

        self._preset = self.spec["preset"]
        self._skip_temp = bool(self.spec["skip_temp_files"])
        self._min_bytes = int(round(float(self.spec["min_size_mb"] or 0.0) * 1024 * 1024))
        self._max_bytes = int(round(float(self.spec["max_size_mb"] or 0.0) * 1024 * 1024))
        self._min_age_sec = int(self.spec["min_age_sec"] or 0)
        self._inc_exts = frozenset(self.spec["include_exts"])
        self._exc_exts = frozenset(self.spec["exclude_exts"])
        self._exc_dirs = frozenset(d.casefold() for d in self.spec["exclude_dirs"])
        self._inc_pats = [_CompiledPattern(p) for p in self.spec["include_patterns"] if p and p != "re:"]
        self._exc_pats = [_CompiledPattern(p) for p in self.spec["exclude_patterns"] if p and p != "re:"]

    def is_temp_filename(self, name: str) -> bool:
        nm_l = str(name or "").strip().lower()
        if not nm_l:
            return False
        if any(nm_l.startswith(pfx) for pfx in TEMP_PREFIXES):
            return True
        return any(nm_l.endswith(sfx) for sfx in TEMP_SUFFIXES)

    def should_skip_dir(self, dir_name: str, rel_path: str = "") -> tuple[bool, str]:
        dn = str(dir_name or "").strip()
        if not dn:
            return False, ""
        if dn.casefold() in self._exc_dirs:
            return True, f"命中排除目录名: {dn}"
        rp = str(rel_path or "").strip("/")
        if rp:
            for seg in rp.split("/"):
                if seg.casefold() in self._exc_dirs:
                    return True, f"命中排除目录名: {seg}"
        for pat in self._exc_pats:
            if pat.match(dn, rp or dn):
                return True, f"目录命中排除规则: {pat.raw}"
        return False, ""

    def excludes(self, rel_dir: str, name: str, size: int = 0, mtime: float = 0.0) -> bool:
        """镜像清理用：目标端文件是否在过滤范围外（含位于被排除目录内），范围外的不归本规则管辖。"""
        parts = [p for p in str(rel_dir or "").split("/") if p]
        if any(self.should_skip_dir(seg, "/".join(parts[: i + 1]))[0] for i, seg in enumerate(parts)):
            return True
        return not self.evaluate_file(name, rel_dir=rel_dir, size=size, mtime=mtime or 0.0)[0]

    def evaluate_file(
        self,
        name: str,
        *,
        rel_dir: str = "",
        size: int = 0,
        mtime: float = 0.0,
        now: Optional[float] = None,
    ) -> tuple[bool, str]:
        """返回 (是否放行传输, 被拦截原因)。"""
        nm = str(name or "").strip()
        rdir = str(rel_dir or "").strip("/")
        rel_path = f"{rdir}/{nm}" if rdir else nm

        if rdir:
            for seg in rdir.split("/"):
                if seg.casefold() in self._exc_dirs:
                    return False, f"位于排除目录: {seg}"

        if self._skip_temp and self.is_temp_filename(nm):
            return False, "自动跳过下载/临时文件"

        sz = max(0, int(size or 0))
        if self._min_bytes > 0 and sz < self._min_bytes:
            return False, f"体积小于最小限制 ({self.spec['min_size_mb']} MB)"
        if self._max_bytes > 0 and sz > self._max_bytes:
            return False, f"体积超过最大限制 ({self.spec['max_size_mb']} MB)"

        if self._min_age_sec > 0 and mtime > 0:
            cur_t = float(now if now is not None else time.time())
            if (cur_t - float(mtime)) < self._min_age_sec:
                return False, f"文件近期仍在修改（静置未满 {self._min_age_sec} 秒）"

        ext = _extract_ext(nm)
        if self._preset == "media" and ext not in self._media_exts:
            return False, "仅同步影音与字幕（非视频/字幕文件）"
        if self._preset == "video" and ext not in self._video_exts:
            return False, "仅同步视频文件（非视频扩展名）"

        if self._inc_exts and ext not in self._inc_exts:
            return False, f"扩展名 {ext or '(无)'} 不在白名单内"
        if self._exc_exts and ext in self._exc_exts:
            return False, f"扩展名 {ext} 在黑名单内"

        for pat in self._exc_pats:
            if pat.match(nm, rel_path):
                return False, f"命中排除规则: {pat.raw}"

        if self._inc_pats:
            if not any(pat.match(nm, rel_path) for pat in self._inc_pats):
                return False, "未命中任何包含规则"

        return True, ""

    def test_sample(self, sample_path: str, *, size_mb: float = 0.0) -> dict[str, Any]:
        s = str(sample_path or "").strip().replace("\\", "/").strip("/")
        if not s:
            return {"matched": False, "reason": "请输入测试文件名或相对路径"}
        if "/" in s:
            rdir, nm = s.rsplit("/", 1)
        else:
            rdir, nm = "", s
        sz = max(0, int(round(float(size_mb or 0.0) * 1024 * 1024)))
        ok, reason = self.evaluate_file(nm, rel_dir=rdir, size=sz)
        return {
            "matched": ok,
            "name": nm,
            "rel_dir": rdir,
            "size_bytes": sz,
            "reason": reason or "命中全部筛选条件，将执行同步传输",
        }

    def summary_tags(self) -> list[str]:
        tags: list[str] = []
        if self._preset == "media":
            tags.append("仅影音字幕")
        elif self._preset == "video":
            tags.append("仅视频")
        if self._min_bytes > 0 or self._max_bytes > 0:
            lo = f"{self.spec['min_size_mb']}M" if self._min_bytes > 0 else "0"
            hi = f"{self.spec['max_size_mb']}M" if self._max_bytes > 0 else "∞"
            tags.append(f"体积 {lo}~{hi}")
        if self._inc_exts:
            tags.append(f"白名单 {len(self._inc_exts)} 项")
        if self._exc_exts:
            tags.append(f"排除扩展 {len(self._exc_exts)} 项")
        if self._inc_pats or self._exc_pats:
            tags.append(f"自定义规则 {len(self._inc_pats) + len(self._exc_pats)} 条")
        return tags


__all__ = [
    "DEFAULT_VIDEO_EXTS",
    "DEFAULT_SUB_EXTS",
    "DEFAULT_EXCLUDE_DIRS",
    "normalize_filter_spec",
    "BackupFileFilter",
]
