# -*- coding: utf-8 -*-
"""
SMB2/SMB3 网络共享存储驱动（基于可选依赖 smbprotocol / smbclient）。
未安装 smbprotocol 时给出清晰友好的安装提示，绝不影响 hub115 其他零依赖功能启动。
"""

from __future__ import annotations

import os
import posixpath
import stat as stat_mod
import threading
import time
from collections.abc import Callable
from typing import Any, Optional

from .base import (
    StorageEntry,
    StorageError,
    join_rel_path,
    normalize_rel_path,
    validate_entry_name,
)
from .registry import MountRuntimeConfig

_CHUNK = 1024 * 1024


def _import_smbclient() -> Any:
    try:
        import smbclient  # type: ignore

        return smbclient
    except ImportError as exc:
        raise StorageError(
            "当前运行环境尚未安装 SMB 驱动库 smbprotocol。请执行 `pip install smbprotocol` "
            "（或使用内置 WITH_REMOTE_FS=1 的最新版 Docker 镜像）后重试；"
            "也可先在宿主机通过 mount.cifs 挂载后改用「本地文件夹」添加。",
            status=501,
        ) from exc


class _SmbReadHandle:
    def __init__(self, smbclient: Any, unc_path: str, session_kw: dict[str, Any]):
        kw: dict[str, Any] = {"mode": "rb", "buffering": 0, **session_kw}
        self._fp = smbclient.open_file(unc_path, **kw)
        self._pos = 0

    def read_at(self, offset: int, length: int) -> bytes:
        """循环读满 length 字节（原始 IO 单次最多返回一个 SMB 协议块），仅在 EOF 时返回不足。"""
        off = max(0, int(offset))
        want = max(0, int(length))
        if self._pos != off:
            self._fp.seek(off)
            self._pos = off
        out = bytearray()
        while len(out) < want:
            data = self._fp.read(want - len(out))
            if not data:
                break
            out.extend(data)
            self._pos += len(data)
        return bytes(out)

    def readinto_at(self, offset: int, length: int, buf: bytearray) -> int:
        want = min(max(0, int(length)), len(buf))
        data = self.read_at(offset, want)
        n = len(data)
        if n > 0:
            buf[:n] = data
        return n

    def close(self) -> None:
        try:
            self._fp.close()
        except Exception:
            pass


class SmbStorageDriver:
    kind = "smb"
    backend = "smbprotocol"
    skipped_entries = 0

    def __init__(self, mount: MountRuntimeConfig):
        self._mount = mount
        self.read_only = bool((mount.options or {}).get("read_only", False))
        self._host = mount.host.strip()
        self._port = int(mount.port or 445)
        self._share = mount.share.strip().replace("\\", "/").strip("/")
        self._root_sub = normalize_rel_path(mount.root_path)
        self._domain = str((mount.options or {}).get("domain") or "").strip()
        self._encrypt = bool((mount.options or {}).get("encrypt", False))
        self._lock = threading.Lock()
        self._registered = False
        # 每个挂载独立的 smbclient 连接缓存：同一主机的多个挂载（不同共享/账号）互不干扰，关闭时也不会踢掉对方
        self._conn_cache: dict[str, Any] = {}

        if mount.auth_kind == "guest":
            self._username = "guest"
            self._password = ""
        elif self._domain and mount.user and "\\" not in mount.user and "@" not in mount.user:
            self._username = f"{self._domain}\\{mount.user}"
            self._password = mount.password
        else:
            self._username = mount.user
            self._password = mount.password

    def _unc(self, rel_path: str = "") -> str:
        rel = normalize_rel_path(rel_path)
        parts = [self._share]
        if self._root_sub:
            parts.extend(self._root_sub.split("/"))
        if rel:
            parts.extend(rel.split("/"))
        return "\\\\" + self._host + "\\" + "\\".join(parts)

    def _session_kw(self) -> dict[str, Any]:
        kw: dict[str, Any] = {"port": self._port, "encrypt": self._encrypt, "connection_cache": self._conn_cache}
        if self._username:
            kw["username"] = self._username
            kw["password"] = self._password
        return kw

    def _ensure_session(self) -> Any:
        sc = _import_smbclient()
        with self._lock:
            if not self._registered:
                try:
                    sc.register_session(
                        self._host,
                        username=self._username or None,
                        password=self._password or "",
                        port=self._port,
                        encrypt=self._encrypt,
                        connection_timeout=15,
                        connection_cache=self._conn_cache,
                    )
                    self._registered = True
                except Exception as exc:
                    raise StorageError(f"SMB 连接认证失败 ({self._host}:{self._port}/{self._share}): {exc}", status=502) from exc
        return sc

    def _exists(self, sc: Any, unc: str) -> bool:
        try:
            sc.stat(unc, **self._session_kw())
            return True
        except FileNotFoundError:
            return False
        except Exception as exc:
            low = str(exc).lower()
            if "status_object_name_not_found" in low or "status_object_path_not_found" in low:
                return False
            raise

    def _assert_writable(self) -> None:
        if self.read_only:
            raise StorageError(f"SMB 存储「{self._mount.name}」已设为只读模式", status=403)

    def _map_exc(self, exc: Exception, ctx: str) -> StorageError:
        msg = str(exc)
        low = msg.lower()
        if isinstance(exc, FileNotFoundError) or "status_object_name_not_found" in low or "status_object_path_not_found" in low:
            return StorageError(f"SMB 路径不存在 ({ctx})", status=404)
        if isinstance(exc, PermissionError) or "access_denied" in low or "logon_failure" in low:
            return StorageError(f"SMB 权限或认证失败 ({ctx}): {msg}", status=403)
        return StorageError(f"SMB 操作失败 ({ctx}): {msg}", status=502)

    def disk_usage(self, rel_path: str = "") -> dict[str, int]:
        try:
            sc = self._ensure_session()
            sv = sc.stat_volume(self._unc(rel_path), **self._session_kw())
            total = int(getattr(sv, "total_size", 0) or 0)
            free = int(getattr(sv, "caller_available_size", 0) or getattr(sv, "actual_available_size", 0) or 0)
            if total > 0:
                return {"total": total, "used": max(0, total - free), "free": free}
        except Exception:
            pass
        return {}

    def test(self) -> dict[str, Any]:
        t0 = time.monotonic()
        try:
            _import_smbclient()
        except StorageError as exc:
            return {"ok": False, "error_stage": "driver", "error": str(exc), "backend": "missing"}
        try:
            entries = self.list_dir("")
            du = self.disk_usage("")
            ms = round((time.monotonic() - t0) * 1000.0, 1)
            return {
                "ok": True,
                "backend": self.backend,
                "item_count": len(entries),
                "quota": du,
                "writable": not self.read_only,
                "stages": {"connect_ms": ms},
            }
        except StorageError as exc:
            return {"ok": False, "error_stage": "connect", "error": str(exc), "backend": self.backend}
        except Exception as exc:
            return {"ok": False, "error_stage": "connect", "error": str(exc), "backend": self.backend}

    def list_dir(self, rel_path: str = "") -> list[StorageEntry]:
        sc = self._ensure_session()
        rel = normalize_rel_path(rel_path)
        unc = self._unc(rel)
        out: list[StorageEntry] = []
        try:
            for ent in sc.scandir(unc, **self._session_kw()):
                nm = str(ent.name or "")
                if not nm or nm in (".", "..") or nm.endswith(".hub115.part"):
                    continue
                try:
                    is_d = bool(ent.is_dir(follow_symlinks=False))
                    st = ent.stat(follow_symlinks=False)
                    sz = 0 if is_d else int(st.st_size)
                    mt = int(st.st_mtime)
                    is_l = bool(ent.is_symlink())  # 客户端取不到真实指向，故不提供 real_path
                except Exception:
                    self.skipped_entries += 1
                    continue
                child_rel = f"{rel}/{nm}" if rel else nm
                out.append(
                    StorageEntry(
                        name=nm,
                        rel_path=child_rel,
                        is_dir=is_d,
                        size=sz,
                        mtime=mt,
                        ext="" if is_d else os.path.splitext(nm)[1].lower(),
                        is_link=is_l,
                    )
                )
        except StorageError:
            raise
        except Exception as exc:
            raise self._map_exc(exc, f"/{rel}") from exc
        return out

    def stat(self, rel_path: str) -> StorageEntry:
        sc = self._ensure_session()
        rel = normalize_rel_path(rel_path)
        try:
            st = sc.stat(self._unc(rel), **self._session_kw())
        except Exception as exc:
            raise self._map_exc(exc, f"/{rel}") from exc
        is_d = stat_mod.S_ISDIR(st.st_mode)
        nm = posixpath.basename(rel) if rel else (self._share or self._mount.name)
        return StorageEntry(
            name=nm,
            rel_path=rel,
            is_dir=is_d,
            size=0 if is_d else int(st.st_size),
            mtime=int(st.st_mtime),
            ext="" if is_d else os.path.splitext(nm)[1].lower(),
        )

    def mkdir(self, rel_path: str) -> None:
        self._assert_writable()
        sc = self._ensure_session()
        rel = normalize_rel_path(rel_path)
        if not rel:
            return
        try:
            sc.makedirs(self._unc(rel), exist_ok=True, **self._session_kw())
        except Exception as exc:
            raise self._map_exc(exc, f"/{rel}") from exc

    def rename(self, rel_path: str, new_name: str) -> str:
        self._assert_writable()
        sc = self._ensure_session()
        rel = normalize_rel_path(rel_path)
        if not rel:
            raise StorageError("禁止重命名 SMB 挂载根目录", status=403)
        clean_nm = validate_entry_name(new_name)
        parent_rel = posixpath.dirname(rel) if "/" in rel else ""
        dst_rel = join_rel_path(parent_rel, clean_nm)
        if dst_rel == rel:
            return rel
        try:
            if dst_rel.casefold() != rel.casefold() and self._exists(sc, self._unc(dst_rel)):
                raise StorageError(f"目标已存在同名项: {clean_nm}", status=409)
            sc.rename(self._unc(rel), self._unc(dst_rel), **self._session_kw())
        except StorageError:
            raise
        except Exception as exc:
            raise self._map_exc(exc, f"/{rel} -> /{dst_rel}") from exc
        return dst_rel

    def move(self, src_rel: str, dst_dir_rel: str) -> str:
        self._assert_writable()
        sc = self._ensure_session()
        srel = normalize_rel_path(src_rel)
        drel = normalize_rel_path(dst_dir_rel)
        if not srel:
            raise StorageError("禁止移动 SMB 挂载根目录", status=403)
        leaf = posixpath.basename(srel)
        new_rel = join_rel_path(drel, leaf)
        if new_rel == srel:
            return srel
        if new_rel.startswith(srel + "/"):
            raise StorageError("不能将文件夹移动到自身子目录中", status=400)
        try:
            if self._exists(sc, self._unc(new_rel)):
                raise StorageError(f"目标目录已存在同名项: {leaf}", status=409)
            sc.rename(self._unc(srel), self._unc(new_rel), **self._session_kw())
        except StorageError:
            raise
        except Exception as exc:
            raise self._map_exc(exc, f"/{srel} -> /{new_rel}") from exc
        return new_rel

    def _rmdir_recursive(self, sc: Any, unc: str, kw: dict[str, Any]) -> None:
        for ent in list(sc.scandir(unc, **kw)):
            nm = str(ent.name or "")
            if nm in (".", ".."):
                continue
            child_unc = unc + "\\" + nm
            if ent.is_dir(follow_symlinks=False):
                self._rmdir_recursive(sc, child_unc, kw)
            else:
                sc.remove(child_unc, **kw)
        sc.rmdir(unc, **kw)

    def delete(self, rel_path: str) -> None:
        self._assert_writable()
        sc = self._ensure_session()
        rel = normalize_rel_path(rel_path)
        if not rel:
            raise StorageError("安全拦截：禁止删除 SMB 挂载根目录本身", status=403)
        unc = self._unc(rel)
        kw = self._session_kw()
        try:
            st = sc.stat(unc, **kw)
            if stat_mod.S_ISDIR(st.st_mode):
                self._rmdir_recursive(sc, unc, kw)
            else:
                sc.remove(unc, **kw)
        except FileNotFoundError:
            return
        except Exception as exc:
            raise self._map_exc(exc, f"/{rel}") from exc

    def unlink(self, rel_path: str) -> None:
        self._assert_writable()
        self._ensure_session().remove(self._unc(normalize_rel_path(rel_path)), **self._session_kw())

    def rmdir(self, rel_path: str) -> None:
        """只删空目录，非空时抛错。"""
        self._assert_writable()
        sc = self._ensure_session()
        sc.rmdir(self._unc(normalize_rel_path(rel_path)), **self._session_kw())

    def open_read(self, rel_path: str, size: int = 0) -> _SmbReadHandle:
        sc = self._ensure_session()
        rel = normalize_rel_path(rel_path)
        try:
            return _SmbReadHandle(sc, self._unc(rel), self._session_kw())
        except Exception as exc:
            raise self._map_exc(exc, f"/{rel}") from exc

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
        sc = self._ensure_session()
        rel = normalize_rel_path(dst_rel)
        if not rel:
            raise StorageError("目标文件路径不能为空", status=400)
        parent_rel = posixpath.dirname(rel) if "/" in rel else ""
        kw = self._session_kw()
        final_unc = self._unc(rel)
        tmp_unc = (final_unc + ".hub115.part") if atomic else final_unc
        written = 0
        try:
            if parent_rel:
                sc.makedirs(self._unc(parent_rel), exist_ok=True, **kw)
            with sc.open_file(tmp_unc, mode="wb", buffering=0, **kw) as fp:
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
                raise StorageError(f"SMB 写入长度不完整 ({written}/{expected_size})", status=500)
            if atomic:
                sc.replace(tmp_unc, final_unc, **kw)
            if mtime > 0:
                try:
                    sc.utime(final_unc, (mtime, mtime), **kw)
                except Exception:
                    pass
            return {"rel_path": rel, "size": written}
        except InterruptedError:
            if atomic:
                try:
                    sc.remove(tmp_unc, **kw)
                except Exception:
                    pass
            raise
        except StorageError:
            raise
        except Exception as exc:
            if atomic:
                try:
                    sc.remove(tmp_unc, **kw)
                except Exception:
                    pass
            raise self._map_exc(exc, f"/{rel}") from exc

    def close(self) -> None:
        """仅断开本挂载自己的连接缓存，绝不影响同主机的其他挂载。"""
        with self._lock:
            conns = list(self._conn_cache.values())
            self._conn_cache.clear()
            self._registered = False
        for c in conns:
            try:
                c.disconnect(True)
            except TypeError:
                try:
                    c.disconnect()
                except Exception:
                    pass
            except Exception:
                pass
