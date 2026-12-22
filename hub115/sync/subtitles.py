# -*- coding: utf-8 -*-
"""
外挂字幕按需拉取与完整性校验（唯一 115 出口：api115.P115ApiClient.read_small_file）。

边界保障：
  - 0 字节字幕直接原子写空文件，0 次 API 请求（避免 Range: bytes=0-0 触发 HTTP 416）；
  - 严格传 max_bytes=rf.size，并强制校验 len(data) == rf.size；
  - 若云端提供 40 位 sha1，强制比对本地计算 SHA-1 一致后再原子替换；
  - 单文件下载失败隔离返回错误详情，绝不中断整批 STRM 同步；仅 BudgetExceededError / BatchFatalError 向上抛出。
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Optional

from api115 import BatchFatalError, BudgetExceededError, P115ApiClient

from ..core.fsutil import FilePerms, atomic_write_bytes
from .remote import RemoteFile


def download_verified(api: P115ApiClient, rf: RemoteFile) -> tuple[Optional[bytes], str]:
    """经 read_small_file 拉取非空小文件并校验长度与 sha1；返回 (data | None, detail)。"""
    if not rf.pickcode:
        return None, "missing_pickcode"

    try:
        data = api.read_small_file(rf.pickcode, max_bytes=rf.size)
    except (BudgetExceededError, BatchFatalError):
        raise
    except Exception as exc:
        return None, f"download_error:{type(exc).__name__}:{exc}"

    if not data:
        return None, "empty_response"

    if len(data) != rf.size:
        return None, f"size_mismatch:{len(data)}!={rf.size}"

    if rf.sha1:
        actual_sha1 = hashlib.sha1(data).hexdigest().upper()
        if actual_sha1 != rf.sha1:
            return None, f"sha1_mismatch:{actual_sha1}!={rf.sha1}"

    return data, "ok"


def fetch_subtitle(
    api: P115ApiClient,
    rf: RemoteFile,
    dst_path: Path,
    *,
    fsync: bool = False,
    perms: Optional[FilePerms] = None,
) -> tuple[bool, Optional[os.stat_result], str]:
    """
    拉取单个外挂字幕并原子写入 dst_path。
    返回 (ok, stat_result | None, detail)。
    """
    if rf.size == 0:
        try:
            st = atomic_write_bytes(dst_path, b"", tag=rf.fid, fsync=fsync, perms=perms)
            return True, st, "empty_zero_api"
        except OSError as exc:
            return False, None, f"write_empty_failed:{type(exc).__name__}:{exc}"

    data, detail = download_verified(api, rf)
    if data is None:
        return False, None, detail

    try:
        st = atomic_write_bytes(dst_path, data, tag=rf.fid, fsync=fsync, perms=perms)
    except OSError as exc:
        return False, None, f"write_failed:{type(exc).__name__}:{exc}"

    return True, st, "ok"


__all__ = ["download_verified", "fetch_subtitle"]
