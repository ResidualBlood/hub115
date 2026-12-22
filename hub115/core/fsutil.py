# -*- coding: utf-8 -*-
"""
跨平台文件系统原子操作工具（100% 纯 Python 标准库，兼容 Linux LXC 与 Windows）。

特性：
  - Windows 长路径（>=240 字符自动加 \\\\?\\ 或 \\\\?\\UNC\\ 前缀）
  - 短临时名原子写入（.hub115-<tag>-<pid>.tmp + os.replace，避免触发 ext4 255B NAME_MAX）
  - 仅大小写变更的两步安全 rename（兼容 NTFS / SMB / APFS）
  - Windows 文件被短暂占用（如 Emby 读锁）时的 PermissionError 有限退避重试
  - 受控空目录逐级剪枝（永不越界、永不删除 mapping 根目录）
"""

from __future__ import annotations

import os
import re
import stat as stat_mod
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

_SAFE_TAG_RE = re.compile(r"[^0-9A-Za-z_-]+")


@dataclass(frozen=True, slots=True)
class FilePerms:
    """POSIX 权限与属主对齐策略（Windows 下自动静默跳过）。"""

    uid: Optional[int] = None
    gid: Optional[int] = None
    file_mode: Optional[int] = None
    dir_mode: Optional[int] = None


def parse_octal_mode(raw: str) -> Optional[int]:
    s = str(raw or "").strip()
    if not s:
        return None
    if s.startswith(("0o", "0O")):
        s = s[2:]
    return int(s, 8)


def resolve_file_perms(
    *,
    owner: str = "",
    file_mode: str = "",
    dir_mode: str = "",
    inherit_from: Optional[Path] = None,
) -> FilePerms:
    """解析 POSIX 属主（如 'emby:emby' / '999:995'）与权限位（如 '0666' / '2777'），留空时自动继承目录根目录。"""
    if os.name != "posix":
        return FilePerms()

    uid: Optional[int] = None
    gid: Optional[int] = None
    f_mode = parse_octal_mode(file_mode)
    d_mode = parse_octal_mode(dir_mode)

    own = str(owner or "").strip()
    if own:
        import grp  # type: ignore[import-not-found]
        import pwd  # type: ignore[import-not-found]

        u_part, sep, g_part = own.partition(":")
        u_s = u_part.strip()
        g_s = g_part.strip()
        if u_s:
            uid = int(u_s) if u_s.isdigit() else int(pwd.getpwnam(u_s).pw_uid)
        if sep and g_s:
            gid = int(g_s) if g_s.isdigit() else int(grp.getgrnam(g_s).gr_gid)
        elif not sep and u_s and not u_s.isdigit():
            gid = int(pwd.getpwnam(u_s).pw_gid)

    if inherit_from is not None:
        st = stat_safe(inherit_from)
        if st is not None:
            if uid is None and gid is None:
                uid = st.st_uid
                gid = st.st_gid
            if d_mode is None:
                d_mode = stat_mod.S_IMODE(st.st_mode)

    return FilePerms(uid=uid, gid=gid, file_mode=f_mode, dir_mode=d_mode)


def apply_perms(path: Path | str, perms: Optional[FilePerms], *, is_dir: bool = False) -> None:
    """先 chown 再 chmod（防止 Linux 下 chown 清掉 SGID 2xxx 位）；非 POSIX 或无权时静默跳过。"""
    if os.name != "posix" or perms is None:
        return
    p = str(path)
    if perms.uid is not None or perms.gid is not None:
        try:
            os.chown(p, -1 if perms.uid is None else perms.uid, -1 if perms.gid is None else perms.gid)
        except OSError:
            pass
    mode = perms.dir_mode if is_dir else perms.file_mode
    if mode is not None:
        try:
            os.chmod(p, mode)
        except OSError:
            pass


def _clean_tag(tag: str) -> str:
    cleaned = _SAFE_TAG_RE.sub("", str(tag or ""))
    return (cleaned[-12:] if cleaned else "tmp")


def win_long_path(path: Path | str) -> str:
    """Windows 下对超长绝对路径添加 \\\\?\\ 扩展前缀；POSIX 原样返回。"""
    s = str(path)
    if os.name != "nt":
        return s
    if s.startswith("\\\\?\\"):
        return s
    abs_s = os.path.abspath(s)
    if len(abs_s) < 240:
        return abs_s
    if abs_s.startswith("\\\\"):
        return "\\\\?\\UNC\\" + abs_s[2:]
    return "\\\\?\\" + abs_s


def ensure_dir(path: Path, *, perms: Optional[FilePerms] = None) -> None:
    missing: list[Path] = []
    if perms is not None and os.name == "posix":
        cur = path
        while not os.path.exists(str(cur)):
            missing.append(cur)
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
    os.makedirs(win_long_path(path), exist_ok=True)
    if missing and perms is not None:
        for d in reversed(missing):
            apply_perms(d, perms, is_dir=True)


def stat_safe(path: Path) -> Optional[os.stat_result]:
    try:
        return os.stat(win_long_path(path))
    except OSError:
        return None


def exists_safe(path: Path) -> bool:
    return stat_safe(path) is not None


def read_bytes_safe(path: Path, max_bytes: int = 0) -> Optional[bytes]:
    try:
        with open(win_long_path(path), "rb") as fp:
            if max_bytes > 0:
                return fp.read(max_bytes)
            return fp.read()
    except OSError:
        return None


def _retry_win_perm(fn, *, retries: int = 3) -> None:
    attempts = max(1, int(retries))
    for i in range(attempts):
        try:
            fn()
            return
        except PermissionError:
            if os.name != "nt" or i + 1 >= attempts:
                raise
            time.sleep(0.1 * (i + 1))


def _apply_perms_fd(fd: int, perms: Optional[FilePerms], *, old_stat: Optional[os.stat_result] = None) -> None:
    """基于已打开文件描述符对齐属主与权限（零路径查找）。"""
    if os.name != "posix" or perms is None:
        return
    need_uid = perms.uid is not None and (old_stat is None or old_stat.st_uid != perms.uid)
    need_gid = perms.gid is not None and (old_stat is None or old_stat.st_gid != perms.gid)
    if need_uid or need_gid:
        try:
            os.fchown(fd, perms.uid if need_uid else -1, perms.gid if need_gid else -1)
        except OSError:
            pass
    if perms.file_mode is not None and (
        old_stat is None or stat_mod.S_IMODE(old_stat.st_mode) != perms.file_mode
    ):
        try:
            os.fchmod(fd, perms.file_mode)
        except OSError:
            pass


def atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    tag: str = "",
    fsync: bool = False,
    retries: int = 3,
    perms: Optional[FilePerms] = None,
    preserve_times_ns: Optional[tuple[int, int]] = None,
    skip_mkdir: bool = False,
    replace: bool = True,
) -> os.stat_result:
    """
    在目标同目录写入短名临时文件并原子替换，返回落盘后的 stat 结果：
      - POSIX 下直接在 fd 上对齐属主/权限/时间戳并 fstat（零多余路径查找）；
      - replace=False 时绝不覆盖：目标已存在抛 FileExistsError（POSIX 依赖硬链接，不支持的文件系统抛 OSError）；
      - 若传入 preserve_times_ns=(atime_ns, mtime_ns)，则在 os.replace 前即还原时间戳，
        替换瞬间亦无新 mtime 窗口，避免 Emby 误判文件变更触发全库重扫。
    """
    if not skip_mkdir:
        ensure_dir(path.parent, perms=perms)
    suffix = f"{os.getpid()}-{threading.get_ident() % 10000}" if replace else os.urandom(8).hex()
    tmp = path.parent / f".hub115-{_clean_tag(tag)}-{suffix}.tmp"
    tmp_p = win_long_path(tmp)
    dst_p = win_long_path(path)
    st_fd: Optional[os.stat_result] = None
    utime_done = False
    created = replace  # replace=False 时只清理本次独占创建的临时文件
    try:
        with open(tmp_p, "wb" if replace else "xb") as fp:
            created = True
            fp.write(data)
            fp.flush()
            if fsync:
                os.fsync(fp.fileno())
            if os.name == "posix":
                fd = fp.fileno()
                _apply_perms_fd(fd, perms)
                if preserve_times_ns is not None:
                    try:
                        os.utime(fd, ns=preserve_times_ns)
                        utime_done = True
                    except (OSError, NotImplementedError, TypeError):
                        pass
                st_fd = os.fstat(fd)
        if os.name != "posix":
            apply_perms(tmp_p, perms, is_dir=False)
        if preserve_times_ns is not None and not utime_done:
            try:
                os.utime(tmp_p, ns=preserve_times_ns)
            except OSError:
                pass
            if os.name == "posix":
                st_fd = None
        if replace:
            _retry_win_perm(lambda: os.replace(tmp_p, dst_p), retries=retries)
        elif os.name == "nt":
            os.rename(tmp_p, dst_p)  # Windows 的 rename 不覆盖已有目标
        else:
            os.link(tmp_p, dst_p)
            os.unlink(tmp_p)
    except BaseException:
        if created:
            try:
                os.unlink(tmp_p)
            except OSError:
                pass
        raise
    return st_fd if st_fd is not None else os.stat(dst_p)


def write_dir_batch_posix(
    root_str: str,
    dir_groups: list[tuple[str, list[tuple[int, str, bytes, bool, Optional[tuple[int, int, int, int, int]]]]]],
    *,
    uid: Optional[int],
    gid: Optional[int],
    file_mode: Optional[int],
    dir_mode: Optional[int],
    preserve_mtime: bool,
    drop_privs: bool = False,
) -> list[tuple[int, int, int, Optional[str]]]:
    """
    Linux/POSIX 极速按目录分组写盘内核（供多进程 fork 分片或线程池直接调用）：
      - 每个目录只打开 1 次 dir_fd（O_RDONLY|O_DIRECTORY），将 7 层深路径 VFS 解析降为 O(1)；
      - 全程纯 str/bytes，零 Path 对象分配；
      - 复用 planner 传入的 old_stat 元组 (st_uid, st_gid, st_mode, st_atime_ns, st_mtime_ns)，消灭重复 stat；
      - REWRITE 保留原 mtime 且 futimens 成功后跳过冗余 os.fstat；
      - 纯 CREATE 批量子进程可一次性 seteuid/setegid/umask，文件出生即带正确属主权限（0 次 fchown/fchmod、0 次 .tmp/rename）。
    返回列表：[(idx, size, mtime_ns, err_msg_or_None), ...]。
    """
    perms = FilePerms(uid=uid, gid=gid, file_mode=file_mode, dir_mode=dir_mode)
    privs_dropped = False
    old_umask: Optional[int] = None
    if drop_privs and os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() == 0:
        try:
            if file_mode is not None:
                old_umask = os.umask(0o777 & ~file_mode)
            if gid is not None:
                os.setegid(gid)
            if uid is not None:
                os.seteuid(uid)
            privs_dropped = True
        except OSError:
            privs_dropped = False
            try:
                os.seteuid(0)
            except OSError:
                pass
            try:
                os.setegid(0)
            except OSError:
                pass
            if old_umask is not None:
                os.umask(old_umask)
                old_umask = None

    o_dir = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    create_flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | o_nofollow
    rewrite_flags = os.O_WRONLY | os.O_TRUNC | o_nofollow
    eff_mode = (file_mode & 0o777) if file_mode is not None else 0o666
    results: list[tuple[int, int, int, Optional[str]]] = []

    try:
        for rel_dir, items in dir_groups:
            abs_dir = f"{root_str}/{rel_dir}" if rel_dir else root_str
            dfd = -1
            try:
                dfd = os.open(abs_dir, o_dir)
            except OSError:
                try:
                    ensure_dir(Path(abs_dir), perms=None if privs_dropped else perms)
                    dfd = os.open(abs_dir, o_dir)
                except OSError as exc:
                    for idx, fname, _data, is_create, _ost in items:
                        results.append((idx, 0, 0, f"{'CREATE' if is_create else 'REWRITE'} 打开目录失败 {rel_dir}/{fname}: {exc}"))
                    continue

            try:
                for idx, fname, data, is_create, ost in items:
                    n_tot = len(data)
                    try:
                        if is_create:
                            fd = os.open(fname, create_flags, eff_mode, dir_fd=dfd)
                            try:
                                w = os.write(fd, data)
                                if w < n_tot:
                                    mv = memoryview(data)
                                    off = max(0, w)
                                    while off < n_tot:
                                        w2 = os.write(fd, mv[off:])
                                        if w2 <= 0:
                                            raise OSError("short write")
                                        off += w2
                                if not privs_dropped:
                                    if uid is not None or gid is not None:
                                        try:
                                            os.fchown(fd, -1 if uid is None else uid, -1 if gid is None else gid)
                                        except OSError:
                                            pass
                                    if file_mode is not None:
                                        try:
                                            os.fchmod(fd, file_mode)
                                        except OSError:
                                            pass
                                mtime_ns = os.fstat(fd).st_mtime_ns
                            finally:
                                os.close(fd)
                            results.append((idx, n_tot, mtime_ns, None))
                            continue

                        # REWRITE：原地 O_TRUNC 覆写（零临时文件、零目录 inode 变更）
                        try:
                            fd = os.open(fname, rewrite_flags, dir_fd=dfd)
                        except OSError:
                            dst_p = Path(abs_dir) / fname
                            p_ns = (ost[3], ost[4]) if (preserve_mtime and ost is not None) else None
                            st_fb = atomic_write_bytes(
                                dst_p,
                                data,
                                tag=str(idx),
                                fsync=False,
                                perms=perms,
                                preserve_times_ns=p_ns,
                                skip_mkdir=True,
                            )
                            results.append((idx, st_fb.st_size, st_fb.st_mtime_ns, None))
                            continue

                        try:
                            w = os.write(fd, data)
                            if w < n_tot:
                                mv = memoryview(data)
                                off = max(0, w)
                                while off < n_tot:
                                    w2 = os.write(fd, mv[off:])
                                    if w2 <= 0:
                                        raise OSError("short write")
                                    off += w2
                            need_u = uid is not None and (ost is None or ost[0] != uid)
                            need_g = gid is not None and (ost is None or ost[1] != gid)
                            if need_u or need_g:
                                try:
                                    os.fchown(fd, uid if need_u else -1, gid if need_g else -1)
                                except OSError:
                                    pass
                            if file_mode is not None and (ost is None or stat_mod.S_IMODE(ost[2]) != file_mode):
                                try:
                                    os.fchmod(fd, file_mode)
                                except OSError:
                                    pass
                            if preserve_mtime and ost is not None:
                                try:
                                    os.utime(fd, ns=(ost[3], ost[4]))
                                    mtime_ns = ost[4]
                                except (OSError, NotImplementedError, TypeError):
                                    mtime_ns = os.fstat(fd).st_mtime_ns
                            else:
                                mtime_ns = os.fstat(fd).st_mtime_ns
                        finally:
                            os.close(fd)
                        results.append((idx, n_tot, mtime_ns, None))
                    except OSError as exc:
                        results.append((idx, 0, 0, f"{'CREATE' if is_create else 'REWRITE'} 失败 {rel_dir}/{fname}: {exc}"))
            finally:
                try:
                    os.close(dfd)
                except OSError:
                    pass
    finally:
        if privs_dropped:
            try:
                os.seteuid(0)
            except OSError:
                pass
            try:
                os.setegid(0)
            except OSError:
                pass
        if old_umask is not None:
            try:
                os.umask(old_umask)
            except OSError:
                pass
    return results


def fast_rewrite_bytes(
    path: Path,
    data: bytes,
    *,
    tag: str = "",
    old_stat: Optional[os.stat_result] = None,
    perms: Optional[FilePerms] = None,
    preserve_times_ns: Optional[tuple[int, int]] = None,
    retries: int = 3,
) -> os.stat_result:
    """
    POSIX 下对已存在的普通小文件（如 .strm 升级）执行原地覆写：
      - 零临时文件、零目录 inode 变更、零多余路径 stat/chown/chmod；
      - 写后立即通过 futimens(fd) 还原原 mtime 并 fstat(fd) 返回；
      - 遇到符号链接/权限受限或非 POSIX 环境时自动回退到 atomic_write_bytes。
    """
    if os.name != "posix" or (old_stat is not None and not stat_mod.S_ISREG(old_stat.st_mode)):
        return atomic_write_bytes(
            path,
            data,
            tag=tag,
            fsync=False,
            retries=retries,
            perms=perms,
            preserve_times_ns=preserve_times_ns,
            skip_mkdir=True,
        )
    dst_p = str(path)
    flags = os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(dst_p, flags)
    except OSError:
        return atomic_write_bytes(
            path,
            data,
            tag=tag,
            fsync=False,
            retries=retries,
            perms=perms,
            preserve_times_ns=preserve_times_ns,
            skip_mkdir=True,
        )
    try:
        mv = memoryview(data)
        off = 0
        n_tot = len(mv)
        while off < n_tot:
            w = os.write(fd, mv[off:])
            if w <= 0:
                raise OSError("short write")
            off += w
        _apply_perms_fd(fd, perms, old_stat=old_stat)
        if preserve_times_ns is not None:
            try:
                os.utime(fd, ns=preserve_times_ns)
            except (OSError, NotImplementedError, TypeError):
                pass
        return os.fstat(fd)
    finally:
        os.close(fd)


def safe_rename(
    src: Path,
    dst: Path,
    *,
    tag: str = "",
    retries: int = 3,
    replace_existing: bool = False,
    perms: Optional[FilePerms] = None,
) -> None:
    """
    安全重命名/移动文件或目录：
      - 自动创建 dst 父目录（并对齐新目录权限）；
      - 同一父目录下仅大小写变化时走两步临时名 rename（兼容 NTFS/SMB/APFS）；
      - replace_existing=True 时对文件使用 os.replace，否则使用 os.rename。
    """
    ensure_dir(dst.parent, perms=perms)
    src_parent_norm = os.path.normcase(os.path.abspath(str(src.parent)))
    dst_parent_norm = os.path.normcase(os.path.abspath(str(dst.parent)))
    is_case_only = (
        src_parent_norm == dst_parent_norm
        and src.name != dst.name
        and src.name.casefold() == dst.name.casefold()
    )

    src_p = win_long_path(src)
    dst_p = win_long_path(dst)

    if is_case_only:
        mid = src.parent / f".hub115-ci-{_clean_tag(tag)}-{os.getpid()}.tmp"
        mid_p = win_long_path(mid)
        _retry_win_perm(lambda: os.rename(src_p, mid_p), retries=retries)
        try:
            _retry_win_perm(lambda: os.rename(mid_p, dst_p), retries=retries)
        except Exception:
            try:
                os.rename(mid_p, src_p)
            except OSError:
                pass
            raise
        return

    if replace_existing:
        _retry_win_perm(lambda: os.replace(src_p, dst_p), retries=retries)
    else:
        # POSIX 下 os.rename 会静默覆盖已存在目标文件，显式拦截以保持跨平台一致安全语义
        if os.path.lexists(dst_p):
            raise FileExistsError(f"目标路径已存在，拒绝覆盖: {dst}")
        _retry_win_perm(lambda: os.rename(src_p, dst_p), retries=retries)


def delete_file_safe(path: Path, *, retries: int = 3) -> bool:
    """安全删除单个文件；文件已不存在时返回 False。"""
    p = win_long_path(path)
    try:
        _retry_win_perm(lambda: os.unlink(p), retries=retries)
        return True
    except FileNotFoundError:
        return False


def _is_strictly_inside(child: Path, root: Path) -> bool:
    c_abs = os.path.normcase(os.path.abspath(str(child)))
    r_abs = os.path.normcase(os.path.abspath(str(root)))
    if c_abs == r_abs:
        return False
    prefix = r_abs if r_abs.endswith(os.sep) else r_abs + os.sep
    return c_abs.startswith(prefix)


def prune_empty_dirs(start_dirs: Iterable[Path], stop_root: Path) -> int:
    """
    收集所有候选目录及其到 stop_root（不含）之间的全部祖先目录，统一按路径深度由深到浅执行 os.rmdir。
    这样能保证兄弟子目录（如 S01/2160p.dv 与 S01/2160p.hdr）全部先删完后再尝试删除父目录 S01，
    彻底避免提前缓存非空导致父目录遗漏；且 os.rmdir 天然拒绝非空目录，永不误删任何含文件目录。
    """
    all_dirs: dict[str, Path] = {}
    for d in start_dirs:
        if not d:
            continue
        cur = d
        while _is_strictly_inside(cur, stop_root):
            key = os.path.normcase(os.path.abspath(str(cur)))
            if key in all_dirs:
                break
            all_dirs[key] = cur
            cur = cur.parent

    # 严格按路径深度从深到浅逐个尝试 rmdir（同层全部删完后才处理父层）
    ordered = sorted(all_dirs.values(), key=lambda p: len(p.parts), reverse=True)
    removed = 0
    for cur in ordered:
        try:
            os.rmdir(win_long_path(cur))
            removed += 1
        except OSError:
            pass
    return removed


__all__ = [
    "FilePerms",
    "parse_octal_mode",
    "resolve_file_perms",
    "apply_perms",
    "win_long_path",
    "ensure_dir",
    "stat_safe",
    "exists_safe",
    "read_bytes_safe",
    "atomic_write_bytes",
    "write_dir_batch_posix",
    "fast_rewrite_bytes",
    "safe_rename",
    "delete_file_safe",
    "prune_empty_dirs",
]
