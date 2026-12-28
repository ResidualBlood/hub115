# -*- coding: utf-8 -*-
"""
系统日志聚合读取（只读尾部，不加载整个文件）：
  - proxy.log   -> 播放（play：真实用户 Emby 播放 / 秒传 / 探测 / 会话）
  - gateway.log -> MediaInfo（mediainfo：Emby ffprobe 扫库专用网关）
  - hub115.log  -> 同步（sync）
  - web.log     -> 面板（web）
按「全部 / 播放 / MediaInfo / 同步 / 面板 / 异常」分类过滤，按时间倒序返回。
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

_LINE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) \[(\w+)\] (.*)$")
_SOURCES: tuple[tuple[str, str], ...] = (
    ("hub115.log", "sync"),
    ("life.log", "sync"),
    ("rapid.log", "sync"),
    ("proxy.log", "proxy"),
    ("gateway.log", "gateway"),
    ("media.log", "media"),
    ("web.log", "web"),
)
_ERR_HINT = re.compile(r"\[302-[45]\d\d\]|\[play-[45]\d\d\]|失败|异常|错误|熔断|Traceback|Error|中止")
# 豁免元数据/字幕正常进度与汇总行（文件名或映射名本身可能含「异常」「错误」「Error」等词，不得误标为异常日志；
# 真正的「下载失败（已隔离跳过）」与「写入失败记录出错」仍正常命中 _ERR_HINT）
_PROGRESS_INFO_RE = re.compile(r"^\[hub115-(?:meta|sub)\]\s+(?:本次计划下载|下载进度|下载结束|115 风控暂停|  )")


def _tail_lines(path: Path, max_bytes: int) -> list[str]:
    try:
        size = path.stat().st_size
        with open(path, "rb") as fp:
            if size > max_bytes:
                fp.seek(size - max_bytes)
                data = fp.read()
                nl = data.find(b"\n")
                data = data[nl + 1 :] if nl >= 0 else data
            else:
                data = fp.read()
        return data.decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []


def _parse(lines: list[str], source: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for ln in lines:
        m = _LINE_RE.match(ln)
        if m:
            msg = m.group(3)
            level = m.group(2).upper()
            if source == "gateway":
                kind = "mediainfo"
            elif source == "proxy":
                kind = "play"
            elif source == "media":
                kind = "media"
            else:
                kind = source
            out.append({"ts": m.group(1), "level": level, "source": source, "kind": kind, "msg": msg})
        elif out and ln.strip():
            out[-1]["msg"] += "\n" + ln
    for it in out:
        if it["level"] in ("WARNING", "ERROR", "CRITICAL"):
            it["error"] = True
        elif it["level"] == "INFO" and _PROGRESS_INFO_RE.match(it["msg"]):
            it["error"] = False
        else:
            it["error"] = bool(_ERR_HINT.search(it["msg"]))
    return out


def read_system_logs(log_dir: Path, *, kind: str = "all", q: str = "", limit: int = 500) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    for fname, source in _SOURCES:
        p = log_dir / fname
        if not p.is_file():
            continue
        files.append({"name": fname, "size": p.stat().st_size})
        entries.extend(_parse(_tail_lines(p, 768 * 1024), source))

    kind = (kind or "all").lower()
    if kind == "sync":
        entries = [e for e in entries if e["kind"] == "sync"]
    elif kind == "play":
        entries = [e for e in entries if e["kind"] == "play"]
    elif kind in ("mediainfo", "gateway"):
        entries = [e for e in entries if e["kind"] == "mediainfo"]
    elif kind == "media":
        entries = [e for e in entries if e["kind"] == "media"]
    elif kind == "web":
        entries = [e for e in entries if e["kind"] == "web"]
    elif kind == "error":
        entries = [e for e in entries if e["error"]]
    qs = str(q or "").strip().lower()
    if qs:
        entries = [e for e in entries if qs in e["msg"].lower()]
    # 稳定排序：同一秒内保持文件内原始顺序
    entries = [e for _, e in sorted(enumerate(entries), key=lambda p: (p[1]["ts"], p[0]))]
    entries.reverse()
    return {"files": files, "total": len(entries), "entries": entries[: max(1, min(int(limit), 3000))]}


def clear_logs(log_dir: Path) -> int:
    n = 0
    for fname, _ in _SOURCES:
        p = log_dir / fname
        if p.is_file():
            try:
                with open(p, "r+b") as fp:
                    fp.truncate(0)
                n += 1
            except OSError:
                pass
        for i in range(1, 10):
            rp = Path(f"{p}.{i}")
            if rp.is_file():
                try:
                    os.unlink(rp)
                except OSError:
                    pass
    return n


__all__ = ["read_system_logs", "clear_logs"]
