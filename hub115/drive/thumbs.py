# -*- coding: utf-8 -*-
"""
统一网格视图海报与缩略图服务（ThumbService）：
  - 结构级隔离：不持有 DriveService 或任何 api115 客户端，保证 115 侧严格 0 次云端 API 请求；
  - 115 主账号：通过 cid 只读查询 SQLite mappings / master_dirs.local_rel，直读本地已落盘海报；
  - Google Drive：复用账号专属代理通道与父目录批量 thumbnailLink 缓存，严禁 SSRF；
  - 本机 / SMB / SFTP 挂载：复用 StorageBrowseService 目录缓存与越界屏障，禁止任意绝对路径；
  - 统一实现魔数格式校验、ETag / 304、204 无图降级、分级并发限流与单图体积硬上限。
"""

from __future__ import annotations

import hashlib
import os
import re
import stat as stat_mod
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Optional

from ..backup.endpoints import LocalBrowseError
from ..core.config import HubConfig
from ..core.db import connect
from ..core.fsutil import win_long_path
from ..storages.base import StorageError

_CID_RE = re.compile(r"^\d{1,20}$", re.ASCII)
_GD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$", re.ASCII)
_POSTER_EXTS: tuple[str, ...] = (".jpg", ".jpeg", ".png", ".webp")
_POSTER_EXT_RANK: dict[str, int] = {ext: idx for idx, ext in enumerate(_POSTER_EXTS)}
MOUNT_THUMB_EXTS: frozenset[str] = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"})

_MAX_BYTES_115 = 12 * 1024 * 1024
_MAX_BYTES_LOCAL = 12 * 1024 * 1024
_MAX_BYTES_REMOTE = 6 * 1024 * 1024
_MAX_BYTES_GD = 1 * 1024 * 1024
_MOUNT_MAX_BYTES: dict[str, int] = {
    "local": _MAX_BYTES_LOCAL,
    "smb": _MAX_BYTES_REMOTE,
    "sftp": _MAX_BYTES_REMOTE,
}

_GLOBAL_CONCURRENCY = 8
_SLOT_WAIT_SEC = 3.0
_SCANDIR_LIMIT = 4000
_P115_LRU_MAX = 4096
_P115_LRU_TTL = 60.0

_SEASON_NUM_RE = re.compile(
    r"^(?:season\s*0*(\d{1,3})|s0*(\d{1,3})|第\s*0*(\d{1,3})\s*季)$",
    re.I,
)
_SEASON_SPECIAL_RE = re.compile(r"^(?:specials?|season\s*0+|s0+|特别篇|特典)$", re.I)

_CACHE_204 = "private, max-age=120"
_CACHE_115 = "private, max-age=600"
_CACHE_SHORT = "private, max-age=60"
_CACHE_IMMUTABLE = "private, max-age=604800, immutable"


class ThumbError(RuntimeError):
    """客户端参数错误或安全拦截（400 / 403 / 404）。"""

    def __init__(self, msg: str, *, status: int = 400):
        super().__init__(msg)
        self.status = int(status)


class ThumbBusyError(RuntimeError):
    """并发槽等待超时（503 + Retry-After）。"""

    def __init__(self, msg: str = "缩略图服务繁忙，请稍候重试", *, retry_after: int = 2):
        super().__init__(msg)
        self.status = 503
        self.retry_after = max(1, int(retry_after))


@dataclass(frozen=True, slots=True)
class ThumbResult:
    status: int
    data: bytes = b""
    content_type: str = ""
    etag: str = ""
    cache_control: str = _CACHE_204


def sniff_image(data: bytes, *, ext_hint: str = "") -> str:
    """按文件头魔数识别图片类型，不信任扩展名或上游 Content-Type；SVG / HEIC 等返回空串。"""
    if not data or len(data) < 3:
        return ""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(data) >= 6 and data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:2] == b"BM" and str(ext_hint or "").strip().lower() == ".bmp":
        return "image/bmp"
    return ""


def make_etag(*parts: Any) -> str:
    raw = "|".join(str(p) for p in parts).encode("utf-8", errors="replace")
    return f'"{hashlib.sha1(raw).hexdigest()[:20]}"'


def etag_matches(if_none_match: str, etag: str) -> bool:
    """支持 RFC 9110 弱比较：逗号列表、W/ 前缀与 * 通配。"""
    hdr = str(if_none_match or "").strip()
    target = str(etag or "").strip()
    if not hdr or not target:
        return False

    def _norm(tag: str) -> str:
        s = tag.strip()
        if s.startswith(("W/", "w/")):
            s = s[2:].strip()
        return s

    t_norm = _norm(target)
    for part in hdr.split(","):
        p = part.strip()
        if not p:
            continue
        if p == "*":
            return True
        if _norm(p) == t_norm:
            return True
    return False


def _norm_root_key(path_like: Path | str) -> str:
    return os.path.normcase(os.path.normpath(str(path_like)))


def _strip_win_long_prefix(path_str: str) -> str:
    s = str(path_str or "")
    if os.name == "nt":
        if s.startswith("\\\\?\\UNC\\"):
            return "\\\\" + s[8:]
        if s.startswith("\\\\?\\"):
            return s[4:]
    return s


def _is_inside_real(target_real: str, root_real: str) -> bool:
    t_cmp = os.path.normcase(os.path.normpath(_strip_win_long_prefix(target_real)))
    r_cmp = os.path.normcase(os.path.normpath(_strip_win_long_prefix(root_real)))
    try:
        return os.path.commonpath([t_cmp, r_cmp]) == r_cmp
    except ValueError:
        return False


def _season_fallback_stems(dir_name: str) -> tuple[str, ...]:
    nm = str(dir_name or "").strip()
    if not nm:
        return ()
    if _SEASON_SPECIAL_RE.match(nm):
        return ("season-specials-poster", "season00-poster")
    m = _SEASON_NUM_RE.match(nm)
    if not m:
        return ()
    num_s = next((g for g in m.groups() if g is not None), "")
    if not num_s:
        return ()
    n = int(num_s)
    if n == 0:
        return ("season-specials-poster", "season00-poster")
    padded = f"season{n:02d}-poster"
    plain = f"season{n}-poster"
    return (padded,) if padded == plain else (padded, plain)


def _rank_poster_candidate(filename: str) -> Optional[tuple[int, int]]:
    """
    评估目录内单个文件名的海报优先级，返回 (tier, ext_rank) 或 None：
      0: poster.*
      1: folder.*
      2: cover.*
      3: <任意名>-poster.*（排除 season*，仅目录内唯一时采用）
      5: fanart.* / backdrop.* / landscape.*
    （tier 4 留给季目录父级 seasonNN-poster.* 回退）
    """
    low = filename.lower()
    stem, ext = os.path.splitext(low)
    ext_rank = _POSTER_EXT_RANK.get(ext)
    if ext_rank is None:
        return None
    if stem == "poster":
        return (0, ext_rank)
    if stem == "folder":
        return (1, ext_rank)
    if stem == "cover":
        return (2, ext_rank)
    if stem.endswith("-poster") and len(stem) > len("-poster") and not stem.startswith("season"):
        return (3, ext_rank)
    if stem in ("fanart", "backdrop", "landscape"):
        sub = 0 if stem == "fanart" else (1 if stem == "backdrop" else 2)
        return (5, sub * 10 + ext_rank)
    return None


def _is_usable_regular_file(path_str: str, max_bytes: int) -> Optional[os.stat_result]:
    try:
        st = os.lstat(win_long_path(path_str))
    except OSError:
        return None
    if not stat_mod.S_ISREG(st.st_mode):
        return None
    if st.st_size <= 0 or st.st_size > max_bytes:
        return None
    return st


def _read_regular_file_safe(
    root_real: str,
    file_path: Path,
    max_bytes: int,
    expected_st: Optional[os.stat_result] = None,
) -> Optional[bytes]:
    """
    防符号链接逃逸 + 防 TOCTOU 打开本地普通文件：
      - 父目录 realpath 必须在 root_real 之内；
      - 文件本身禁止为符号链接（O_NOFOLLOW），打开后用 fstat 再次校验类型、大小与 inode/dev。
    """
    parent_real = os.path.realpath(win_long_path(file_path.parent))
    if not _is_inside_real(parent_real, root_real):
        raise ThumbError("安全拦截：目标目录超出映射根目录", status=403)

    lp = win_long_path(file_path)
    try:
        lst = os.lstat(lp)
    except OSError:
        return None
    if stat_mod.S_ISLNK(lst.st_mode) or not stat_mod.S_ISREG(lst.st_mode):
        return None
    if lst.st_size <= 0 or lst.st_size > max_bytes:
        return None

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = -1
    try:
        fd = os.open(lp, flags)
        fst = os.fstat(fd)
        if not stat_mod.S_ISREG(fst.st_mode):
            return None
        if fst.st_size <= 0 or fst.st_size > max_bytes:
            return None
        if expected_st is not None and expected_st.st_ino and fst.st_ino:
            if fst.st_ino != expected_st.st_ino or fst.st_dev != expected_st.st_dev:
                return None
        chunks: list[bytes] = []
        total = 0
        cap = max_bytes + 1
        while total < cap:
            buf = os.read(fd, min(262144, cap - total))
            if not buf:
                break
            chunks.append(buf)
            total += len(buf)
        if total <= 0 or total > max_bytes:
            return None
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


class ThumbService:
    """统一网格视图海报与缩略图读取/代理服务（零 115 API 依赖）。"""

    def __init__(
        self,
        cfg_getter: Callable[[], HubConfig],
        gdrive_service: Any,
        storage_service: Any,
        *,
        logger: Optional[Callable[[str], None]] = None,
    ):
        self._cfg_getter = cfg_getter
        self._gdrive = gdrive_service
        self._storage = storage_service
        self._logger = logger

        self._global_sem = threading.BoundedSemaphore(_GLOBAL_CONCURRENCY)
        self._sem_lock = threading.Lock()
        self._source_sems: dict[str, threading.BoundedSemaphore] = {}

        # cid -> (monotonic_ts, None | (mapping_name, local_root_str, rel_dir, rel_file_from_root))
        self._p115_lock = threading.Lock()
        self._p115_cache: OrderedDict[str, tuple[float, Optional[tuple[str, str, str, str]]]] = OrderedDict()

    def _source_sem(self, key: str, limit: int) -> threading.BoundedSemaphore:
        with self._sem_lock:
            sem = self._source_sems.get(key)
            if sem is None:
                sem = threading.BoundedSemaphore(max(1, int(limit)))
                self._source_sems[key] = sem
            return sem

    @contextmanager
    def _acquire_slots(self, source_key: str, source_limit: int) -> Iterator[None]:
        s_sem = self._source_sem(source_key, source_limit)
        if not s_sem.acquire(timeout=_SLOT_WAIT_SEC):
            raise ThumbBusyError(retry_after=2)
        try:
            if not self._global_sem.acquire(timeout=_SLOT_WAIT_SEC):
                raise ThumbBusyError(retry_after=2)
            try:
                yield
            finally:
                self._global_sem.release()
        finally:
            s_sem.release()

    # ------------------------------------------------------------ 统一入口

    def get(
        self,
        *,
        src: str,
        cid: str = "",
        drive_id: str = "",
        file_id: str = "",
        mount_id: str = "",
        rel_path: str = "",
        client_v: str = "",
        if_none_match: str = "",
    ) -> ThumbResult:
        kind = str(src or "").strip().lower()
        if kind == "115":
            return self._get_115_poster(cid=cid, if_none_match=if_none_match)
        if kind == "gd":
            return self._get_gd_thumb(
                drive_id=drive_id,
                file_id=file_id,
                client_v=client_v,
                if_none_match=if_none_match,
            )
        if kind == "mount":
            return self._get_mount_thumb(
                mount_id=mount_id,
                rel_path=rel_path,
                client_v=client_v,
                if_none_match=if_none_match,
            )
        raise ThumbError(f"不支持的缩略图来源: {kind!r}", status=400)

    # ------------------------------------------------------------ 115 本地海报（0 次 115 API）

    def _resolve_115_dirs(self, cid: str, cfg: HubConfig) -> list[tuple[str, Path, str]]:
        if not cid or cid == "0" or not cfg.db_path.is_file():
            return []
        enabled_maps = {m.name: m for m in cfg.mappings if m.enabled}
        if not enabled_maps:
            return []

        rows_out: list[tuple[str, Path, str]] = []
        seen: set[tuple[str, str]] = set()
        try:
            conn = connect(cfg.db_path, readonly=True)
        except Exception:
            return []
        try:
            # 1) 映射根优先（与 EmbyLocalIndex 归属优先级一致）
            for r in conn.execute(
                "SELECT name, local_root FROM mappings WHERE cloud_cid = ?",
                (cid,),
            ).fetchall():
                mname = str(r["name"] or "")
                mcfg = enabled_maps.get(mname)
                if mcfg is None:
                    continue
                if _norm_root_key(mcfg.local_root) != _norm_root_key(str(r["local_root"] or "")):
                    continue
                key = (mname, "")
                if key not in seen:
                    seen.add(key)
                    rows_out.append((mname, mcfg.local_root, ""))

            # 2) 子目录（master_dirs.local_rel 已包含全角转义、同名 ~cid 消歧与 naming_mode）
            for r in conn.execute(
                "SELECT d.local_rel, m.name AS mapping, m.local_root "
                "FROM master_dirs d JOIN mappings m ON m.id = d.mapping_id "
                "WHERE d.cid = ?",
                (cid,),
            ).fetchall():
                mname = str(r["mapping"] or "")
                mcfg = enabled_maps.get(mname)
                if mcfg is None:
                    continue
                if _norm_root_key(mcfg.local_root) != _norm_root_key(str(r["local_root"] or "")):
                    continue
                rel = str(r["local_rel"] or "").replace("\\", "/").strip("/")
                key = (mname, rel)
                if key not in seen:
                    seen.add(key)
                    rows_out.append((mname, mcfg.local_root, rel))
        except Exception:
            return []
        finally:
            conn.close()
        return rows_out

    def _safe_subdir_path(self, local_root: Path, rel_dir: str) -> Optional[tuple[str, Path]]:
        root_real = os.path.realpath(win_long_path(local_root))
        if not os.path.isdir(win_long_path(root_real)):
            return None
        rel = str(rel_dir or "").replace("\\", "/").strip("/")
        if rel:
            parts = [p for p in rel.split("/") if p]
            if any(p in (".", "..") or "\x00" in p for p in parts):
                return None
            target = local_root.joinpath(*parts)
        else:
            target = local_root
        target_real = os.path.realpath(win_long_path(target))
        if not _is_inside_real(target_real, root_real):
            return None
        if not os.path.isdir(win_long_path(target_real)):
            return None
        return root_real, Path(target_real)

    def _find_poster_in_dir(self, root_real: str, dir_real: Path) -> Optional[tuple[Path, os.stat_result]]:
        best_non_named: Optional[tuple[tuple[int, int], Path, os.stat_result]] = None
        named_posters: list[tuple[int, Path, os.stat_result]] = []
        overflow = False
        scanned = 0

        try:
            with os.scandir(win_long_path(dir_real)) as it:
                for ent in it:
                    scanned += 1
                    if scanned > _SCANDIR_LIMIT:
                        overflow = True
                        break
                    rank = _rank_poster_candidate(ent.name)
                    if rank is None:
                        continue
                    try:
                        if ent.is_symlink():
                            continue
                        st = ent.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if not stat_mod.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > _MAX_BYTES_115:
                        continue
                    p = dir_real / ent.name
                    if rank[0] == 3:
                        named_posters.append((rank[1], p, st))
                    elif best_non_named is None or rank < best_non_named[0]:
                        best_non_named = (rank, p, st)
        except OSError:
            return None

        if overflow and (best_non_named is None or best_non_named[0][0] > 2):
            for tier, stem in ((0, "poster"), (1, "folder"), (5, "fanart")):
                for ext_rank, ext in enumerate(_POSTER_EXTS):
                    cand = dir_real / f"{stem}{ext}"
                    st = _is_usable_regular_file(str(cand), _MAX_BYTES_115)
                    if st is not None:
                        rank = (tier, ext_rank)
                        if best_non_named is None or rank < best_non_named[0]:
                            best_non_named = (rank, cand, st)
                        break

        # 优先级 0/1/2 直接胜出
        if best_non_named is not None and best_non_named[0][0] <= 2:
            return best_non_named[1], best_non_named[2]

        # 优先级 3：目录内唯一 <name>-poster.*
        if len(named_posters) == 1:
            return named_posters[0][1], named_posters[0][2]

        # 优先级 4：季目录回退到父目录查找 seasonNN-poster.* / season-specials-poster.*
        stems = _season_fallback_stems(dir_real.name)
        if stems:
            parent_dir = dir_real.parent
            parent_real = os.path.realpath(win_long_path(parent_dir))
            if parent_real != str(dir_real) and _is_inside_real(parent_real, root_real):
                parent_best: Optional[tuple[tuple[int, int], Path, os.stat_result]] = None
                stem_rank = {s: idx for idx, s in enumerate(stems)}
                try:
                    with os.scandir(win_long_path(parent_real)) as pit:
                        p_cnt = 0
                        for ent in pit:
                            p_cnt += 1
                            if p_cnt > _SCANDIR_LIMIT:
                                break
                            low = ent.name.lower()
                            st_nm, ext = os.path.splitext(low)
                            sr = stem_rank.get(st_nm)
                            er = _POSTER_EXT_RANK.get(ext)
                            if sr is None or er is None:
                                continue
                            try:
                                if ent.is_symlink():
                                    continue
                                pst = ent.stat(follow_symlinks=False)
                            except OSError:
                                continue
                            if not stat_mod.S_ISREG(pst.st_mode) or pst.st_size <= 0 or pst.st_size > _MAX_BYTES_115:
                                continue
                            rk = (sr, er)
                            if parent_best is None or rk < parent_best[0]:
                                parent_best = (rk, Path(parent_real) / ent.name, pst)
                except OSError:
                    parent_best = None
                if parent_best is not None:
                    return parent_best[1], parent_best[2]

        # 优先级 5：fanart / backdrop / landscape
        if best_non_named is not None:
            return best_non_named[1], best_non_named[2]
        return None

    def _p115_cache_get(self, cid: str) -> tuple[bool, Optional[tuple[str, str, str, str]]]:
        now = time.monotonic()
        with self._p115_lock:
            hit = self._p115_cache.get(cid)
            if hit is None:
                return False, None
            ts, val = hit
            if (now - ts) > _P115_LRU_TTL:
                self._p115_cache.pop(cid, None)
                return False, None
            self._p115_cache.move_to_end(cid)
            return True, val

    def _p115_cache_put(self, cid: str, val: Optional[tuple[str, str, str, str]]) -> None:
        now = time.monotonic()
        with self._p115_lock:
            self._p115_cache[cid] = (now, val)
            self._p115_cache.move_to_end(cid)
            while len(self._p115_cache) > _P115_LRU_MAX:
                self._p115_cache.popitem(last=False)

    def _p115_cache_drop(self, cid: str) -> None:
        with self._p115_lock:
            self._p115_cache.pop(cid, None)

    def _locate_115_poster(
        self,
        cid: str,
        cfg: HubConfig,
        *,
        bypass_cache: bool = False,
    ) -> Optional[tuple[str, Path, str, Path, os.stat_result]]:
        if not bypass_cache:
            found, cached = self._p115_cache_get(cid)
            if found:
                if cached is None:
                    return None
                mname, root_s, rel_file, _ = cached
                mcfg = next((m for m in cfg.mappings if m.enabled and m.name == mname), None)
                if mcfg is not None and _norm_root_key(mcfg.local_root) == _norm_root_key(root_s):
                    root_real = os.path.realpath(win_long_path(mcfg.local_root))
                    parts = [p for p in rel_file.replace("\\", "/").split("/") if p]
                    if parts and not any(p in (".", "..") or "\x00" in p for p in parts):
                        fpath = Path(root_real).joinpath(*parts)
                        if _is_inside_real(os.path.realpath(win_long_path(fpath.parent)), root_real):
                            st = _is_usable_regular_file(str(fpath), _MAX_BYTES_115)
                            if st is not None:
                                return mname, mcfg.local_root, rel_file, fpath, st
                # 缓存指向的配置变更或文件已删除：丢弃缓存立即重探一次
                self._p115_cache_drop(cid)

        for mname, local_root, rel_dir in self._resolve_115_dirs(cid, cfg):
            safe = self._safe_subdir_path(local_root, rel_dir)
            if safe is None:
                continue
            root_real, dir_real = safe
            hit = self._find_poster_in_dir(root_real, dir_real)
            if hit is None:
                continue
            fpath, st = hit
            try:
                rel_file = os.path.relpath(str(fpath), root_real).replace("\\", "/")
            except ValueError:
                continue
            self._p115_cache_put(cid, (mname, str(local_root), rel_file, fpath.name))
            return mname, local_root, rel_file, fpath, st

        self._p115_cache_put(cid, None)
        return None

    def _get_115_poster(self, *, cid: str, if_none_match: str) -> ThumbResult:
        cid_s = str(cid or "").strip()
        if not cid_s or not _CID_RE.match(cid_s):
            raise ThumbError("非法的 115 目录 CID", status=400)
        cid_s = str(int(cid_s))
        if cid_s == "0":
            return ThumbResult(status=204, cache_control=_CACHE_204)

        cfg = self._cfg_getter()
        with self._acquire_slots("115", 4):
            loc = self._locate_115_poster(cid_s, cfg)
            if loc is None:
                return ThumbResult(status=204, cache_control=_CACHE_204)
            mname, local_root, rel_file, fpath, st = loc
            etag = make_etag("115", mname, rel_file, fpath.name, int(st.st_size), int(st.st_mtime_ns))
            if etag_matches(if_none_match, etag):
                return ThumbResult(status=304, etag=etag, cache_control=_CACHE_115)
            root_real = os.path.realpath(win_long_path(local_root))
            data = _read_regular_file_safe(root_real, fpath, _MAX_BYTES_115, expected_st=st)
            if data is None:
                # 若并发期间文件被替换或删除，清缓存重试一次
                self._p115_cache_drop(cid_s)
                loc2 = self._locate_115_poster(cid_s, cfg, bypass_cache=True)
                if loc2 is None:
                    return ThumbResult(status=204, cache_control=_CACHE_204)
                mname, local_root, rel_file, fpath, st = loc2
                etag = make_etag("115", mname, rel_file, fpath.name, int(st.st_size), int(st.st_mtime_ns))
                if etag_matches(if_none_match, etag):
                    return ThumbResult(status=304, etag=etag, cache_control=_CACHE_115)
                root_real = os.path.realpath(win_long_path(local_root))
                data = _read_regular_file_safe(root_real, fpath, _MAX_BYTES_115, expected_st=st)
                if data is None:
                    return ThumbResult(status=204, cache_control=_CACHE_204)
            ctype = sniff_image(data, ext_hint=fpath.suffix)
            if not ctype:
                return ThumbResult(status=204, cache_control=_CACHE_204)
            return ThumbResult(
                status=200,
                data=data,
                content_type=ctype,
                etag=etag,
                cache_control=_CACHE_115,
            )

    # ------------------------------------------------------------ Google Drive 缩略图

    def _get_gd_thumb(
        self,
        *,
        drive_id: str,
        file_id: str,
        client_v: str,
        if_none_match: str,
    ) -> ThumbResult:
        did_s = str(drive_id or "").strip()
        if not did_s.isdigit() or int(did_s) <= 0:
            raise ThumbError("非法的 Google Drive drive 参数", status=400)
        did = int(did_s)
        fid = str(file_id or "").strip()
        if not fid or fid in ("root", "__shared_with_me__", "__starred__") or not _GD_ID_RE.match(fid):
            raise ThumbError("非法的 Google Drive id 参数", status=400)

        with self._acquire_slots(f"gd:{did}", 3):
            res = self._gdrive.fetch_thumb(
                did,
                fid,
                if_none_match=if_none_match,
                etag_matches_fn=etag_matches,
                max_bytes=_MAX_BYTES_GD,
                timeout=8.0,
            )

        status = int(res.get("status") or 204)
        mtime = max(0, int(res.get("mtime") or 0))
        etag = str(res.get("etag") or "")
        if status == 503:
            raise ThumbBusyError(retry_after=int(res.get("retry_after") or 2))
        if status == 204:
            return ThumbResult(status=204, cache_control=_CACHE_204)

        v_ok = bool(client_v and mtime > 0 and str(client_v).strip() == str(mtime))
        cache_ctrl = _CACHE_IMMUTABLE if v_ok else _CACHE_SHORT
        if status == 304:
            return ThumbResult(status=304, etag=etag, cache_control=cache_ctrl)

        data = res.get("data") or b""
        if not isinstance(data, (bytes, bytearray)) or not data or len(data) > _MAX_BYTES_GD:
            return ThumbResult(status=204, cache_control=_CACHE_204)
        ctype = sniff_image(bytes(data))
        if not ctype:
            return ThumbResult(status=204, cache_control=_CACHE_204)
        return ThumbResult(
            status=200,
            data=bytes(data),
            content_type=ctype,
            etag=etag,
            cache_control=cache_ctrl,
        )

    # ------------------------------------------------------------ 挂载存储图片缩略图

    def _get_mount_thumb(
        self,
        *,
        mount_id: str,
        rel_path: str,
        client_v: str,
        if_none_match: str,
    ) -> ThumbResult:
        mid_s = str(mount_id or "").strip()
        if not mid_s.isdigit() or int(mid_s) <= 0:
            raise ThumbError("非法的挂载 mount 参数", status=400)
        mid = int(mid_s)
        raw_path = str(rel_path or "")
        if not raw_path.strip():
            raise ThumbError("缺少挂载文件路径 path", status=400)

        try:
            mkind, mbackend = self._storage.mount_thumb_profile(mid)
        except LocalBrowseError as exc:
            raise ThumbError("挂载访问被拒绝", status=403) from exc
        except StorageError as exc:
            msg_map = {400: "非法的挂载参数", 403: "挂载访问被拒绝", 404: "挂载不存在"}
            raise ThumbError(msg_map.get(exc.status, "挂载不可用"), status=exc.status if exc.status in msg_map else 400) from exc
        except Exception as exc:
            if self._logger:
                self._logger(f"[hub115-thumb] 获取挂载信息异常 (mount={mid}): {type(exc).__name__}")
            return ThumbResult(status=204, cache_control=_CACHE_204)

        if mkind == "sftp" and mbackend != "paramiko":
            return ThumbResult(status=204, cache_control=_CACHE_204)

        if mkind == "local":
            slot_key, slot_lim = "mount:local", 4
        elif mkind == "smb":
            slot_key, slot_lim = f"mount:smb:{mid}", 3
        elif mkind == "sftp":
            slot_key, slot_lim = f"mount:sftp:{mid}", 2
        else:
            return ThumbResult(status=204, cache_control=_CACHE_204)

        max_bytes = _MOUNT_MAX_BYTES.get(mkind, _MAX_BYTES_REMOTE)

        with self._acquire_slots(slot_key, slot_lim):
            try:
                res = self._storage.read_thumb(
                    mid,
                    raw_path,
                    allowed_exts=MOUNT_THUMB_EXTS,
                    max_bytes=max_bytes,
                    etag_fn=lambda rel, name, size, mtime: make_etag("mount", mid, rel, name, size, mtime),
                    if_none_match=if_none_match,
                    etag_matches_fn=etag_matches,
                )
            except LocalBrowseError as exc:
                raise ThumbError("访问被拒绝", status=403) from exc
            except StorageError as exc:
                if exc.status in (400, 403, 404):
                    msg_map = {400: "非法的路径参数", 403: "访问被拒绝", 404: "目标不存在"}
                    raise ThumbError(msg_map[exc.status], status=exc.status) from exc
                return ThumbResult(status=204, cache_control=_CACHE_204)
            except Exception as exc:
                if self._logger:
                    self._logger(f"[hub115-thumb] 读取挂载缩略图异常 (mount={mid}): {type(exc).__name__}")
                return ThumbResult(status=204, cache_control=_CACHE_204)

        status = int(res.get("status") or 204)
        if status == 204:
            return ThumbResult(status=204, cache_control=_CACHE_204)

        size = max(0, int(res.get("size") or 0))
        mtime = max(0, int(res.get("mtime") or 0))
        etag = str(res.get("etag") or "")
        v_ok = bool(client_v and mtime > 0 and size > 0 and str(client_v).strip() == f"{mtime}-{size}")
        cache_ctrl = _CACHE_IMMUTABLE if v_ok else _CACHE_SHORT
        if status == 304:
            return ThumbResult(status=304, etag=etag, cache_control=cache_ctrl)

        data = res.get("data") or b""
        ext_hint = str(res.get("ext") or "")
        if not isinstance(data, (bytes, bytearray)) or not data or len(data) > max_bytes:
            return ThumbResult(status=204, cache_control=_CACHE_204)
        ctype = sniff_image(bytes(data), ext_hint=ext_hint)
        if not ctype:
            return ThumbResult(status=204, cache_control=_CACHE_204)
        return ThumbResult(
            status=200,
            data=bytes(data),
            content_type=ctype,
            etag=etag,
            cache_control=cache_ctrl,
        )


__all__ = [
    "MOUNT_THUMB_EXTS",
    "ThumbBusyError",
    "ThumbError",
    "ThumbResult",
    "ThumbService",
    "etag_matches",
    "make_etag",
    "sniff_image",
]
