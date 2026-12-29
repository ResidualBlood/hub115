# -*- coding: utf-8 -*-
"""
统一本地与网络存储驱动抽象（local / smb / sftp）。
所有路径对上层均以相对挂载根的 POSIX 路径表示（"" 或 "/" 表示根，例如 "movies/foo.mkv"），
内置严格的路径穿越拦截与控制字符校验。
"""

from __future__ import annotations

import os
import posixpath
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Optional, Protocol

MOUNT_KINDS: tuple[str, ...] = ("local", "smb", "sftp")
MOUNT_LABELS: dict[str, str] = {
    "local": "本地文件夹",
    "smb": "SMB",
    "sftp": "SFTP",
}


class StorageError(RuntimeError):
    status: int = 400
    extra: dict[str, Any]

    def __init__(self, msg: str, *, status: int = 400, extra: Optional[dict[str, Any]] = None):
        super().__init__(msg)
        self.status = int(status)
        self.extra = dict(extra or {})


@dataclass(frozen=True, slots=True)
class StorageEntry:
    name: str
    rel_path: str
    is_dir: bool
    size: int = 0
    mtime: int = 0
    ext: str = ""
    is_link: bool = False  # 条目本身是链接
    version: tuple[int, ...] = ()

    def to_item_dict(self) -> dict[str, Any]:
        ext = "" if self.is_dir else (self.ext or os.path.splitext(self.name)[1].lower())
        return {
            "id": self.rel_path,
            "name": self.name,
            "is_dir": self.is_dir,
            "size": 0 if self.is_dir else max(0, int(self.size)),
            "mtime": max(0, int(self.mtime)),
            "ext": ext,
            "parent_id": posixpath.dirname(self.rel_path) if "/" in self.rel_path else "",
        }


class ReadHandle(Protocol):
    def read_at(self, offset: int, length: int) -> bytes: ...
    def readinto_at(self, offset: int, length: int, buf: bytearray) -> int: ...
    def close(self) -> None: ...


class StorageDriver(Protocol):
    kind: str
    backend: str
    read_only: bool

    def test(self) -> dict[str, Any]: ...
    def disk_usage(self, rel_path: str = "") -> dict[str, int]: ...
    def list_dir(self, rel_path: str = "") -> list[StorageEntry]: ...
    def stat(self, rel_path: str) -> StorageEntry: ...
    def mkdir(self, rel_path: str) -> None: ...
    def rename(self, rel_path: str, new_name: str) -> str: ...
    def move(self, src_rel: str, dst_dir_rel: str) -> str: ...
    def delete(self, rel_path: str) -> None: ...
    def unlink(self, rel_path: str) -> None: ...
    def rmdir(self, rel_path: str) -> None: ...
    def open_read(self, rel_path: str, size: int = 0) -> ReadHandle: ...
    def write_stream(
        self,
        dst_rel: str,
        read_chunk: Callable[[int], bytes],
        *,
        expected_size: int = -1,
        mtime: int = 0,
        atomic: bool = True,
        check_stop: Optional[Callable[[], str]] = None,
        on_progress: Optional[Callable[[int], None]] = None,
    ) -> dict[str, Any]: ...
    def close(self) -> None: ...


def normalize_rel_path(raw: str = "") -> str:
    """将任意相对路径规范为无前导/尾随斜杠的 POSIX 相对路径（根目录返回 ''），严防 '..' 与盘符穿越。"""
    s = str(raw or "").replace("\\", "/")
    if "\x00" in s or "\r" in s or "\n" in s:
        raise StorageError("路径包含非法控制字符", status=400)
    parts: list[str] = []
    for seg in s.split("/"):
        seg_s = seg.strip()
        if not seg_s or seg_s == ".":
            continue
        if seg_s == ".." or (len(seg_s) >= 2 and seg_s[1] == ":" and seg_s[0].isalpha()):
            raise StorageError("安全拦截：禁止使用 '..' 或盘符跨出挂载根目录", status=403)
        parts.append(seg_s)
    return "/".join(parts)


def validate_entry_name(raw: str) -> str:
    name = str(raw or "").strip()
    if not name or name in (".", ".."):
        raise StorageError("名称不能为空或为保留目录名", status=400)
    if any(c in name for c in ("/", "\\", "\x00", "\r", "\n")):
        raise StorageError("名称包含非法字符（不允许 / \\ 或控制字符）", status=400)
    if len(name) >= 2 and name[1] == ":" and name[0].isalpha():
        raise StorageError("名称包含非法盘符前缀", status=400)
    return name


def join_rel_path(parent_rel: str, leaf: str) -> str:
    p = normalize_rel_path(parent_rel)
    nm = validate_entry_name(leaf)
    return f"{p}/{nm}" if p else nm


def build_crumbs(rel_path: str, root_label: str = "根目录") -> list[dict[str, str]]:
    p = normalize_rel_path(rel_path)
    crumbs = [{"id": "", "name": root_label or "根目录"}]
    if not p:
        return crumbs
    acc = ""
    for seg in p.split("/"):
        acc = f"{acc}/{seg}" if acc else seg
        crumbs.append({"id": acc, "name": seg})
    return crumbs


def detect_storage_capabilities() -> dict[str, Any]:
    """检测当前运行环境对 SMB 与 SFTP 驱动的支持状态（无副作用，毫秒级）。"""
    has_paramiko = False
    paramiko_ver = ""
    try:
        import paramiko  # type: ignore

        has_paramiko = True
        paramiko_ver = str(getattr(paramiko, "__version__", "") or "")
    except Exception:
        pass

    has_smb = False
    smb_ver = ""
    try:
        import smbclient  # type: ignore  # noqa: F401
        import smbprotocol  # type: ignore

        has_smb = True
        smb_ver = str(getattr(smbprotocol, "__version__", "") or "")
    except Exception:
        pass

    sftp_bin = shutil.which("sftp") or ""
    ssh_bin = shutil.which("ssh") or ""
    return {
        "local": {"available": True, "backend": "stdlib"},
        "sftp": {
            "available": bool(has_paramiko or sftp_bin),
            "backend": "paramiko" if has_paramiko else ("sftp_cli" if sftp_bin else "missing"),
            "paramiko": has_paramiko,
            "paramiko_version": paramiko_ver,
            "sftp_cli": bool(sftp_bin),
            "ssh_cli": bool(ssh_bin),
            "install_hint": "" if has_paramiko else "pip install paramiko",
        },
        "smb": {
            "available": has_smb,
            "backend": "smbprotocol" if has_smb else "missing",
            "smbprotocol": has_smb,
            "smbprotocol_version": smb_ver,
            "install_hint": "" if has_smb else "pip install smbprotocol",
        },
    }
