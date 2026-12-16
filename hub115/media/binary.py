# -*- coding: utf-8 -*-
"""官方 MediaInfo CLI 可执行文件探测、版本解析与安装指引（纯 subprocess shell=False）。"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any

_VER_RE = re.compile(r"v(\d+\.\d+(?:\.\d+)?)", re.IGNORECASE)
_CACHE_LOCK = threading.Lock()
_CACHE_VAL: dict[tuple[str, int], dict[str, Any]] = {}

OFFICIAL_DEBIAN_INSTALL_CMD = (
    "cd /tmp && wget -q https://mediaarea.net/repo/deb/repo-mediaarea_1.0-27_all.deb "
    "&& dpkg -i repo-mediaarea_1.0-27_all.deb && apt-get update && apt-get install -y mediainfo "
    "&& mediainfo --Version"
)


_ALLOWED_BASENAMES = frozenset({"mediainfo", "mediainfo-cli", "mediainfo.exe", "mediainfo-cli.exe"})


def is_valid_mediainfo_bin_name(raw_path: str) -> bool:
    """仅允许绝对路径且文件名属于 mediainfo / mediainfo-cli 白名单（防止设置页注入任意可执行命令）。"""
    s = str(raw_path or "").strip()
    if not s:
        return True
    p = Path(s).expanduser()
    if not p.is_absolute():
        return False
    return p.name.lower() in _ALLOWED_BASENAMES


def _resolve_bin_path(custom_bin: str = "") -> str:
    raw = str(custom_bin or "").strip()
    if raw:
        if not is_valid_mediainfo_bin_name(raw):
            return ""
        p = Path(raw).expanduser()
        if p.is_file():
            return str(p.resolve())
        return ""
    found = shutil.which("mediainfo")
    if found:
        return str(Path(found).resolve())
    for cand in ("/usr/bin/mediainfo", "/usr/local/bin/mediainfo"):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return ""


def detect_mediainfo_binary(custom_bin: str = "") -> dict[str, Any]:
    """检测官方 mediainfo CLI 是否可用并解析版本号，按 (path, mtime_ns) 缓存结果。"""
    resolved = _resolve_bin_path(custom_bin)
    if not resolved:
        hint = (
            f"未找到指定的 mediainfo 可执行文件: {custom_bin}"
            if str(custom_bin or "").strip()
            else "未检测到系统安装官方 mediainfo CLI，请先安装 MediaArea 官方最新版"
        )
        return {
            "available": False,
            "bin": str(custom_bin or "").strip(),
            "version": "",
            "raw_version": "",
            "hint": hint,
            "install": OFFICIAL_DEBIAN_INSTALL_CMD,
        }

    try:
        mtime_ns = os.stat(resolved).st_mtime_ns
    except OSError:
        mtime_ns = 0

    ck = (resolved, int(mtime_ns))
    with _CACHE_LOCK:
        hit = _CACHE_VAL.get(ck)
        if hit is not None:
            return dict(hit)

    try:
        proc = subprocess.run(
            [resolved, "--Version"],
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=5.0,
            check=False,
        )
        out_txt = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
    except Exception as exc:
        return {
            "available": False,
            "bin": resolved,
            "version": "",
            "raw_version": "",
            "hint": f"执行 mediainfo --Version 失败: {exc}",
            "install": OFFICIAL_DEBIAN_INSTALL_CMD,
        }

    m = _VER_RE.search(out_txt)
    ver = m.group(1) if m else ""
    ok = proc.returncode == 0 and bool(out_txt)
    res = {
        "available": ok,
        "bin": resolved,
        "version": ver or ("unknown" if ok else ""),
        "raw_version": out_txt.splitlines()[0][:120] if out_txt else "",
        "hint": "" if ok else f"mediainfo 返回异常退出码 {proc.returncode}",
        "install": OFFICIAL_DEBIAN_INSTALL_CMD,
    }
    if ok:
        with _CACHE_LOCK:
            if len(_CACHE_VAL) > 16:
                _CACHE_VAL.clear()
            _CACHE_VAL[ck] = dict(res)
    return res


__all__ = ["OFFICIAL_DEBIAN_INSTALL_CMD", "detect_mediainfo_binary"]
