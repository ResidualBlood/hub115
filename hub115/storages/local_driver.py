# -*- coding: utf-8 -*-
"""本地文件夹存储驱动（100% Python 标准库，内置 realpath 越权屏障保护）。"""

from __future__ import annotations

import os
import posixpath
import shutil
import time
from collections.abc import Callable
from typing import Any, Optional

from ..backup.endpoints import LocalBrowseError, LocalBrowseService
from .base import (
    StorageEntry,
    StorageError,
    join_rel_path,
    normalize_rel_path,
    validate_entry_name,
)
from .registry import MountRuntimeConfig

_CHUNK = 1024 * 1024


class _LocalReadHandle:
    def __init__(self, abs_path: str):
        self._fp = open(abs_path, "rb")
        self._pos = 0

    def read_at(self, offset: int, length: int) -> bytes:
        off = max(0, int(offset))
        if self._pos != off:
            self._fp.seek(off)
            self._pos = off
        data = self._fp.read(max(0, int(length)))
        self._pos += len(data)
        return data

    def readinto_at(self, offset: int, length: int, buf: bytearray) -> int:
        off = max(0, int(offset))
        if self._pos != off:
            self._fp.seek(off)
            self._pos = off
        want = min(max(0, int(length)), len(buf))
        mv = memoryview(buf)[:want]
        got = int(self._fp.readinto(mv) or 0)
        self._pos += got
        return got

    def close(self) -> None:
        try:
            self._fp.close()
        except Exception:
            pass


class LocalStorageDriver:
    kind = "local"
    backend = "stdlib"
    skipped_entries = 0  # list_dir 中读取失败而未返回的条目累计数

    def __init__(self, mount: MountRuntimeConfig, local_fs: LocalBrowseService):
        self._mount = mount
        self._local_fs = local_fs
        self.read_only = bool((mount.options or {}).get("read_only", False))
        self._root_abs = local_fs.assert_allowed_path(mount.root_path, must_exist=False, role="src")
        self._root_real = os.path.realpath(self._root_abs)

    def resolve_abs(self, rel_path: str = "", *, allow_root: bool = True) -> str:
        rel = normalize_rel_path(rel_path)
        if not rel:
            if not allow_root:
                raise StorageError("禁止直接操作挂载根目录本身", status=403)
            return self._root_abs
        target = os.path.normpath(os.path.join(self._root_abs, *rel.split("/")))
        real_t = os.path.realpath(target)
        sep = os.sep
        root_r = self._root_real.rstrip(sep)
        if os.name == "nt":
            if real_t.casefold() != root_r.casefold() and not real_t.casefold().startswith(root_r.casefold() + sep):
                raise StorageError("安全拦截：符号链接指向了挂载根目录之外", status=403)
        else:
            if real_t != root_r and not real_t.startswith(root_r + sep):
                raise StorageError("安全拦截：符号链接指向了挂载根目录之外", status=403)
        blocked, why = self._local_fs.is_blocked(real_t)
        if blocked:
            raise StorageError(why, status=403)
        return target

    def _assert_writable(self) -> None:
        if self.read_only:
            raise StorageError(f"存储「{self._mount.name}」已设为只读模式", status=403)

    def disk_usage(self, rel_path: str = "") -> dict[str, int]:
        try:
            target = self.resolve_abs(rel_path, allow_root=True)
            if not os.path.isdir(target):
                target = self._root_abs
            du = shutil.disk_usage(target)
            return {"total": int(du.total), "used": int(du.used), "free": int(du.free)}
        except OSError:
            return {}

    def dir_stats(self, rel_path: str = "", *, max_entries: int = 100000, timeout_sec: float = 8.0) -> dict[str, Any]:
        """按需统计本地文件夹总大小、文件数与子文件夹数（不跟随符号链接，防死循环与超时）。"""
        target = self.resolve_abs(rel_path, allow_root=True)
        if not os.path.isdir(target):
            return {}
        deadline = time.monotonic() + max(1.0, float(timeout_sec))
        stack = [target]
        file_cnt = 0
        folder_cnt = 0
        total_bytes = 0
        partial = False
        seen_entries = 0
        while stack:
            if time.monotonic() >= deadline:
                partial = True
                break
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for ent in it:
                        seen_entries += 1
                        if seen_entries > max_entries:
                            partial = True
                            break
                        if ent.name.endswith(".hub115.part"):
                            continue
                        try:
                            if ent.is_dir(follow_symlinks=False):
                                blk, _ = self._local_fs.is_blocked(ent.path)
                                if not blk:
                                    folder_cnt += 1
                                    stack.append(ent.path)
                            elif ent.is_file(follow_symlinks=False):
                                file_cnt += 1
                                total_bytes += int(ent.stat(follow_symlinks=False).st_size)
                        except OSError:
                            continue
            except OSError:
                continue
            if partial:
                break
        return {
            "size": int(total_bytes),
            "file_count": int(file_cnt),
            "folder_count": int(folder_cnt),
            "size_ready": True,
            "size_partial": bool(partial),
        }

    def test(self) -> dict[str, Any]:
        t0 = time.monotonic()
        try:
            self._local_fs.assert_allowed_path(self._root_abs, must_exist=True, role="src")
        except LocalBrowseError as exc:
            return {"ok": False, "error_stage": "path", "error": str(exc), "backend": self.backend}
        try:
            entries = self.list_dir("")
            du = self.disk_usage("")
            ms = round((time.monotonic() - t0) * 1000.0, 1)
            return {
                "ok": True,
                "backend": self.backend,
                "item_count": len(entries),
                "quota": du,
                "writable": (not self.read_only) and os.access(self._root_abs, os.W_OK),
                "stages": {"access_ms": ms},
            }
        except Exception as exc:
            return {"ok": False, "error_stage": "read", "error": str(exc), "backend": self.backend}

    def list_dir(self, rel_path: str = "") -> list[StorageEntry]:
        rel = normalize_rel_path(rel_path)
        abs_p = self.resolve_abs(rel, allow_root=True)
        if not os.path.isdir(abs_p):
            raise StorageError(f"目录不存在: /{rel}", status=404)
        out: list[StorageEntry] = []
        try:
            with os.scandir(abs_p) as it:
                for ent in it:
                    if ent.name.endswith(".hub115.part"):
                        continue
                    try:
                        is_d = ent.is_dir(follow_symlinks=True)
                        st = ent.stat(follow_symlinks=True)
                        is_l = ent.is_symlink() or getattr(ent, "is_junction", bool)()
                    except OSError:
                        self.skipped_entries += 1
                        continue
                    child_rel = f"{rel}/{ent.name}" if rel else ent.name
                    if is_d:
                        blk, _ = self._local_fs.is_blocked(ent.path)
                        if blk:
                            continue
                    out.append(
                        StorageEntry(
                            name=ent.name,
                            rel_path=child_rel,
                            is_dir=is_d,
                            size=0 if is_d else int(st.st_size),
                            mtime=int(st.st_mtime),
                            ext="" if is_d else os.path.splitext(ent.name)[1].lower(),
                            is_link=is_l,
                            version=(st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns) if not is_l else (),
                        )
                    )
        except PermissionError as exc:
            raise StorageError(f"无权限访问目录 /{rel}: {exc}", status=403) from exc
        except OSError as exc:
            raise StorageError(f"读取目录失败 /{rel}: {exc}", status=400) from exc
        return out

    def real_path(self, rel_path: str) -> str:
        """解析链接后的真实路径（"/" 分隔），供判断链接是否指出范围。"""
        return os.path.normcase(os.path.realpath(self.resolve_abs(rel_path))).replace(os.sep, "/")

    def stat(self, rel_path: str) -> StorageEntry:
        rel = normalize_rel_path(rel_path)
        abs_p = self.resolve_abs(rel, allow_root=True)
        try:
            st = os.stat(abs_p)
        except FileNotFoundError as exc:
            raise StorageError(f"路径不存在: /{rel}", status=404) from exc
        except OSError as exc:
            raise StorageError(f"读取属性失败: {exc}", status=400) from exc
        is_d = os.path.isdir(abs_p)
        nm = os.path.basename(abs_p.rstrip(os.sep)) or self._mount.name
        is_l = os.path.islink(abs_p) or getattr(os.path, "isjunction", lambda _: False)(abs_p)
        return StorageEntry(
            name=nm,
            rel_path=rel,
            is_dir=is_d,
            size=0 if is_d else int(st.st_size),
            mtime=int(st.st_mtime),
            ext="" if is_d else os.path.splitext(nm)[1].lower(),
            is_link=is_l,
            version=(st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns) if not is_l else (),
        )

    def mkdir(self, rel_path: str) -> None:
        self._assert_writable()
        rel = normalize_rel_path(rel_path)
        if not rel:
            os.makedirs(self._root_abs, exist_ok=True)
            return
        abs_p = self.resolve_abs(rel, allow_root=False)
        try:
            os.makedirs(abs_p, exist_ok=True)
        except PermissionError as exc:
            raise StorageError(f"无权限创建目录: {exc}", status=403) from exc
        except OSError as exc:
            raise StorageError(f"创建目录失败: {exc}", status=400) from exc

    def rename(self, rel_path: str, new_name: str) -> str:
        self._assert_writable()
        rel = normalize_rel_path(rel_path)
        if not rel:
            raise StorageError("禁止重命名挂载根目录", status=403)
        clean_nm = validate_entry_name(new_name)
        src_abs = self.resolve_abs(rel, allow_root=False)
        parent_rel = posixpath.dirname(rel) if "/" in rel else ""
        dst_rel = join_rel_path(parent_rel, clean_nm)
        dst_abs = self.resolve_abs(dst_rel, allow_root=False)
        if src_abs == dst_abs:
            return rel
        if not os.path.exists(src_abs):
            raise StorageError(f"源路径不存在: /{rel}", status=404)
        if os.path.exists(dst_abs):
            raise StorageError(f"目标已存在同名项: {clean_nm}", status=409)
        try:
            os.rename(src_abs, dst_abs)
        except OSError as exc:
            raise StorageError(f"重命名失败: {exc}", status=400) from exc
        return dst_rel

    def move(self, src_rel: str, dst_dir_rel: str) -> str:
        self._assert_writable()
        srel = normalize_rel_path(src_rel)
        drel = normalize_rel_path(dst_dir_rel)
        if not srel:
            raise StorageError("禁止移动挂载根目录", status=403)
        leaf = posixpath.basename(srel)
        new_rel = join_rel_path(drel, leaf)
        if new_rel == srel:
            return srel
        if new_rel.startswith(srel + "/"):
            raise StorageError("不能将文件夹移动到自身子目录中", status=400)
        src_abs = self.resolve_abs(srel, allow_root=False)
        dst_dir_abs = self.resolve_abs(drel, allow_root=True)
        dst_abs = self.resolve_abs(new_rel, allow_root=False)
        if not os.path.exists(src_abs):
            raise StorageError(f"源路径不存在: /{srel}", status=404)
        if not os.path.isdir(dst_dir_abs):
            raise StorageError(f"目标目录不存在: /{drel}", status=404)
        if os.path.exists(dst_abs):
            raise StorageError(f"目标目录已存在同名项: {leaf}", status=409)
        try:
            shutil.move(src_abs, dst_abs)
        except OSError as exc:
            raise StorageError(f"移动失败: {exc}", status=400) from exc
        return new_rel

    def delete(self, rel_path: str) -> None:
        self._assert_writable()
        rel = normalize_rel_path(rel_path)
        if not rel:
            raise StorageError("安全拦截：禁止删除挂载根目录本身", status=403)
        abs_p = self.resolve_abs(rel, allow_root=False)
        if not os.path.lexists(abs_p):
            return
        try:
            if os.path.isdir(abs_p) and not os.path.islink(abs_p):
                shutil.rmtree(abs_p)
            else:
                os.unlink(abs_p)
        except PermissionError as exc:
            raise StorageError(f"无权限删除: {exc}", status=403) from exc
        except OSError as exc:
            raise StorageError(f"删除失败: {exc}", status=400) from exc

    def unlink(self, rel_path: str) -> None:
        self._assert_writable()
        os.unlink(self.resolve_abs(rel_path, allow_root=False))

    def rmdir(self, rel_path: str) -> None:
        """只删空目录，非空时抛错。"""
        self._assert_writable()
        os.rmdir(self.resolve_abs(rel_path, allow_root=False))

    def open_read(self, rel_path: str, size: int = 0) -> _LocalReadHandle:
        abs_p = self.resolve_abs(rel_path, allow_root=False)
        if not os.path.isfile(abs_p):
            raise StorageError(f"文件不存在: /{normalize_rel_path(rel_path)}", status=404)
        return _LocalReadHandle(abs_p)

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
    ) -> dict[str, Any]:
        self._assert_writable()
        rel = normalize_rel_path(dst_rel)
        if not rel:
            raise StorageError("目标文件路径不能为空", status=400)
        dst_abs = self.resolve_abs(rel, allow_root=False)
        try:
            os.makedirs(os.path.dirname(dst_abs), exist_ok=True)
        except PermissionError as exc:
            raise StorageError(f"无权限创建目录: {exc}", status=403) from exc
        except OSError as exc:
            raise StorageError(f"创建目录失败: {exc}", status=400) from exc
        tmp_abs = (dst_abs + ".hub115.part") if atomic else dst_abs
        written = 0
        try:
            with open(tmp_abs, "wb") as fp:
                while True:
                    if check_stop is not None:
                        ctrl = check_stop()
                        if ctrl in ("pause", "cancel"):
                            raise InterruptedError(ctrl)
                    chunk = read_chunk(_CHUNK)
                    if not chunk:
                        break
                    fp.write(chunk)
                    written += len(chunk)
                    if on_progress is not None:
                        on_progress(len(chunk))
            if expected_size >= 0 and written != expected_size:
                raise StorageError(f"写入长度不完整 ({written}/{expected_size})", status=500)
            if atomic:
                os.replace(tmp_abs, dst_abs)
            if mtime > 0:
                try:
                    os.utime(dst_abs, (mtime, mtime))
                except OSError:
                    pass
            return {"rel_path": rel, "size": written}
        except Exception as exc:
            if atomic:
                try:
                    if os.path.exists(tmp_abs):
                        os.remove(tmp_abs)
                except OSError:
                    pass
            if isinstance(exc, (StorageError, InterruptedError)):
                raise
            if isinstance(exc, PermissionError):
                raise StorageError(f"无权限写入 /{rel}: {exc}", status=403) from exc
            if isinstance(exc, OSError):
                raise StorageError(f"写入失败 /{rel}: {exc}", status=500) from exc
            raise

    def close(self) -> None:
        return None
