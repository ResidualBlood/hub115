# -*- coding: utf-8 -*-
"""
hub115 在线版本检测、一键更新、本地快照回退与服务无缝重启模块（100% 纯 Python 标准库）。

安全守卫：
  - 严格白名单同步：仅 `api115/`、`hub115/` 下的受控代码扩展名，外加 `hub115/config.example.json` 与
    `docker/entrypoint.py`；数据库、Cookie、密钥、日志等运行期数据既不进备份快照，也不会被覆盖或删除；
  - 删除旧文件只认「更新器记录过的已管理清单」与新版归档的差集，用户自建文件永不触碰；
  - 下载的 GitHub 源码归档先解包至隔离临时目录，拦截路径穿越/符号链接/特殊文件/超限解压，
    校验包内版本与 Tag 一致，并全量执行 `py_compile` 语法预校验，任意失败零改动退出；
  - 落盘前先生成源码快照并写入事务状态（`in_progress`），落盘异常自动从该快照恢复；
    进程中途被杀时，下次启动会识别中断事务并在状态中暴露，可一键恢复快照；
  - 更新、回退与重启共享同一把互斥锁：更新/回退进行中任何重启请求（含强制）一律拒绝；
  - systemd 环境通过 `systemd-run --no-block` 在独立临时单元重启所有活跃 `hub115-*.service`；
    Docker 环境通过哨兵文件通知 PID 1 `entrypoint.py` 优雅重启全部子服务。
"""

from __future__ import annotations

import io
import json
import os
import py_compile
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional

from .. import __version__
from ..core.config import HubConfig

GITHUB_REPO = "blu-jeans/hub115"
GITHUB_RELEASES_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases?per_page=15"
GITHUB_LATEST_URL = f"https://github.com/{GITHUB_REPO}/releases/latest"
GITHUB_TAG_ARCHIVE_TMPL = f"https://github.com/{GITHUB_REPO}/archive/refs/tags/{{tag}}.tar.gz"
GITHUB_TAG_PAGE_TMPL = f"https://github.com/{GITHUB_REPO}/releases/tag/{{tag}}"

CACHE_TTL_SEC = 3600
CHECK_FAIL_COOLDOWN_SEC = 60.0
SYSTEMD_CACHE_SEC = 10.0
RESTART_GUARD_SEC = 20.0
MAX_LOCAL_BACKUPS = 5
# 首个内置面板更新器的版本：回退到更早版本后无法再从网页升回
_FIRST_UPDATER_VERSION = (0, 12, 8)
MAX_ARCHIVE_BYTES = 50 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 2000
MAX_UNPACKED_BYTES = 80 * 1024 * 1024

_TAG_RE = re.compile(r"^v([0-9]+(?:\.[0-9]+){1,3}(?:[.-][0-9A-Za-z]+)?)$")
_BACKUP_NAME_RE = re.compile(r"^v[0-9A-Za-z._-]+\.tar\.gz$")
_BACKUP_VER_RE = re.compile(r"^v(.+?)_\d{8}_\d{6}(?:_\d+)?\.tar\.gz$")
_TMP_FILE_RE = re.compile(r"^\..+\.\d+\.upd$")
_VERSION_LINE_RE = re.compile(r'__version__\s*=\s*["\']([^"\']+)["\']')

_SYSTEMD_CANDIDATES: tuple[str, ...] = (
    "hub115-gateway.service",
    "hub115-proxy.service",
    "hub115-web.service",
)

_ALLOWED_TOP_DIRS: tuple[str, ...] = ("api115", "hub115")
_PROTECTED_DIR_NAMES = frozenset({
    "data",
    "logs",
    "secrets",
    "__pycache__",
    ".git",
    ".pytest_cache",
    ".venv",
    "venv",
    "node_modules",
})
_PROTECTED_PREFIX = "cookies"
_CODE_SUFFIXES: tuple[str, ...] = (".py", ".js", ".css", ".html", ".svg")
_EXACT_ALLOWED_FILES = frozenset({
    "hub115/config.example.json",
    "docker/entrypoint.py",
})


class UpdaterError(RuntimeError):
    def __init__(self, message: str, *, status: int = 400):
        super().__init__(message)
        self.status = int(status)


def _norm_ver(raw: str) -> str:
    s = str(raw or "").strip()
    return s[1:] if s.lower().startswith("v") else s


def _norm_tag(raw: str) -> str:
    v = _norm_ver(raw)
    return f"v{v}" if v else ""


def _parse_semver(raw: str) -> tuple[int, ...]:
    v = _norm_ver(raw)
    if not v:
        return (0, 0, 0)
    core = re.split(r"[-+]", v, maxsplit=1)[0]
    parts: list[int] = []
    for p in core.split("."):
        if p.isdigit():
            parts.append(int(p))
        else:
            m = re.match(r"^(\d+)", p)
            parts.append(int(m.group(1)) if m else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def _is_newer(candidate: str, current: str) -> bool:
    return _parse_semver(candidate) > _parse_semver(current)


def _is_syncable_code_rel(rel_posix: str) -> bool:
    """严格白名单：仅受控代码文件可被备份、覆盖或删除，其余一律视为运行期/用户数据。"""
    clean = str(rel_posix or "").replace("\\", "/")
    parts = clean.split("/")
    if any(seg in ("", ".", "..") for seg in parts):
        return False
    lowered = [seg.lower() for seg in parts]
    if any(seg in _PROTECTED_DIR_NAMES or seg.startswith(_PROTECTED_PREFIX) for seg in lowered):
        return False
    if clean in _EXACT_ALLOWED_FILES:
        return True
    if len(parts) < 2 or parts[0] not in _ALLOWED_TOP_DIRS:
        return False
    base = lowered[-1]
    return not base.startswith(".") and base.endswith(_CODE_SUFFIXES)


def _is_posix() -> bool:
    return os.name == "posix"


def _detect_in_docker() -> bool:
    return Path("/.dockerenv").is_file() or bool(os.environ.get("HUB115_IN_DOCKER"))


def _docker_restart_flag() -> Path:
    """容器重启哨兵路径，必须与 docker/entrypoint.py 的 _restart_flag_path() 保持一致。"""
    return Path(os.environ.get("HUB115_CONFIG_DIR") or "/config") / "data" / ".restart_all"


def _build_exec_argv() -> list[str]:
    """重拉当前进程的命令行：始终以 `-m hub115` 方式启动，避免直接执行 __main__.py 触发相对导入失败。"""
    orig = [str(x) for x in (getattr(sys, "orig_argv", None) or [])]
    if "-m" in orig[1:]:
        i = orig.index("-m", 1)
        if i + 1 < len(orig) and orig[i + 1] == "hub115":
            return [sys.executable, *orig[1:]]
    return [sys.executable, "-m", "hub115", *sys.argv[1:]]


def _run_restart_cmd(cmd: list[str]) -> None:
    """同步执行重启命令并检查返回码，失败时把 stderr 原样抛给前端。"""
    try:
        r = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
        )
    except subprocess.TimeoutExpired as exc:
        raise UpdaterError(f"重启命令执行超时: {cmd[0]}", status=500) from exc
    except OSError as exc:
        raise UpdaterError(f"无法执行重启命令 {cmd[0]}: {exc}", status=500) from exc
    if r.returncode != 0:
        raw = (r.stderr or r.stdout or b"").decode("utf-8", errors="replace").strip()
        raise UpdaterError(f"重启命令失败 ({cmd[0]} 返回 {r.returncode}): {raw[:400] or '无错误输出'}", status=500)


def _detect_active_systemd_units() -> list[str]:
    if not _is_posix() or _detect_in_docker():
        return []
    if not shutil.which("systemctl"):
        return []
    active: list[str] = []
    for unit in _SYSTEMD_CANDIDATES:
        try:
            r = subprocess.run(
                ["systemctl", "is-active", "--quiet", unit],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
            )
            if r.returncode == 0:
                active.append(unit)
        except Exception:
            pass
    return active


class SystemUpdater:
    def __init__(
        self,
        cfg_getter: Callable[[], HubConfig],
        repo_root: Path,
        *,
        logger: Optional[Callable[[str], None]] = None,
        busy_fn: Optional[Callable[[], bool]] = None,
        active_tasks_fn: Optional[Callable[[], list[dict[str, str]]]] = None,
    ):
        self._cfg_getter = cfg_getter
        self._repo_root = Path(repo_root).resolve()
        self._logger = logger
        self._busy_fn = busy_fn
        self._active_tasks_fn = active_tasks_fn

        self._boot_id = secrets.token_hex(8)
        self._lock = threading.Lock()
        # 更新 / 回退 / 重启共用的互斥锁：任一操作持有期间，其余操作一律 409
        self._op_lock = threading.Lock()
        self._updating = False
        self._progress = ""
        self._last_error = ""
        self._restart_at = 0.0
        self._mem_cache: Optional[dict[str, Any]] = None
        # GitHub 检查：单飞互斥 + 失败冷却
        self._check_lock = threading.Lock()
        self._check_gen = 0
        self._check_error = ""
        self._check_fail_at: Optional[float] = None
        self._sd_cache: Optional[tuple[float, list[str]]] = None
        self._reconcile_boot_state(boot=True)

    def _log(self, msg: str) -> None:
        if self._logger:
            self._logger(msg)

    def _get_active_tasks(self) -> list[dict[str, str]]:
        """探测活跃任务；探测本身失败时按「有任务」处理（fail-closed），绝不放行非强制操作。"""
        try:
            if self._active_tasks_fn is not None:
                out: list[dict[str, str]] = []
                for it in self._active_tasks_fn() or []:
                    if isinstance(it, dict) and it.get("label"):
                        out.append({"kind": str(it.get("kind") or "task"), "label": str(it["label"])})
                return out
            if self._busy_fn is not None and self._busy_fn():
                return [{"kind": "task", "label": "后台同步或备份任务"}]
            return []
        except Exception as exc:
            self._log(f"[hub115-updater] 活跃任务探测失败: {type(exc).__name__}: {exc}")
            return [{"kind": "probe_error", "label": f"后台任务状态探测失败（{type(exc).__name__}），无法确认是否空闲"}]

    def _raise_if_active(self, verb: str) -> None:
        active = self._get_active_tasks()
        if not active:
            return
        labels = "、".join(t["label"] for t in active[:4])
        if len(active) > 4:
            labels += f" 等 {len(active)} 项"
        raise UpdaterError(
            f"当前有后台任务正在运行（{labels}），已拦截{verb}；请等待任务完成后重试，或确认后强制执行",
            status=409,
        )

    def _raise_if_restarting(self) -> None:
        if self._restart_at and (time.monotonic() - self._restart_at) < RESTART_GUARD_SEC:
            raise UpdaterError("服务正在重启中，请等待重新上线后再操作", status=409)

    @contextmanager
    def _exclusive_op(self, action: str, progress: str, *, force: bool) -> Iterator[None]:
        if not self._op_lock.acquire(blocking=False):
            raise UpdaterError("已有更新、回退或重启操作正在进行中，请稍候", status=409)
        try:
            self._raise_if_restarting()
            if not force:
                self._raise_if_active("更新" if action == "update" else "回退")
            with self._lock:
                self._updating = True
                self._last_error = ""
                self._progress = progress
            try:
                yield
            except Exception as exc:
                with self._lock:
                    self._last_error = str(exc)
                self._log(f"[hub115-updater] {action} 失败: {exc}")
                raise
            finally:
                with self._lock:
                    self._updating = False
                    self._progress = ""
        finally:
            self._op_lock.release()

    def _data_dir(self) -> Path:
        cfg = self._cfg_getter()
        p = cfg.db_path.parent
        p.mkdir(parents=True, exist_ok=True)
        return p

    def _cache_path(self) -> Path:
        return self._data_dir() / "update_check_cache.json"

    def _state_path(self) -> Path:
        return self._data_dir() / "update_state.json"

    def _backups_dir(self) -> Path:
        d = self._data_dir() / "update_backups"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _restart_sentinel_path(self) -> Path:
        if _detect_in_docker():
            return _docker_restart_flag()
        return self._data_dir() / ".restart_all"

    def _read_state(self) -> dict[str, Any]:
        p = self._state_path()
        if not p.is_file():
            return {}
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception as exc:
            self._log(f"[hub115-updater] 读取更新状态失败: {type(exc).__name__}: {exc}")
            return {}

    def _write_state(self, data: dict[str, Any]) -> None:
        p = self._state_path()
        tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)

    def _disk_version(self) -> str:
        """当前磁盘源码的真实版本号（更新后未重启时与运行中的 __version__ 不同）。"""
        try:
            txt = (self._repo_root / "hub115" / "__init__.py").read_text(encoding="utf-8", errors="replace")
            m = _VERSION_LINE_RE.search(txt)
            if m:
                return _norm_ver(m.group(1))
        except OSError:
            pass
        return _norm_ver(__version__)

    def _reconcile_boot_state(self, *, boot: bool = False) -> None:
        """新进程启动后清除已生效的待重启标记；发现中断事务时记录警告并保留现场供一键恢复。"""
        try:
            st = self._read_state()
            if boot and st.get("in_progress"):
                self._log(
                    f"[hub115-updater] 警告：检测到上次{'回退' if st.get('action') == 'rollback' else '更新'}至 "
                    f"v{st.get('target_version') or '?'} 中途中断，源码可能新旧混杂；"
                    f"请在面板版本弹窗恢复更新前快照 {st.get('backup_id') or '（无）'}"
                )
                self._cleanup_leftovers()
                return
            if st.get("in_progress") or not st.get("pending_restart"):
                return
            # 本进程自己写入的待重启标记只能由新进程清除；新进程里磁盘版本即运行版本，说明已生效（或容器已重建）
            if st.get("staged_boot_id") == self._boot_id or self._disk_version() != _norm_ver(__version__):
                return
            if not self._op_lock.acquire(blocking=False):
                return
            try:
                st = self._read_state()
                if st.get("pending_restart") and not st.get("in_progress"):
                    st["pending_restart"] = False
                    st["applied_at"] = int(time.time())
                    self._write_state(st)
            finally:
                self._op_lock.release()
        except Exception as exc:
            self._log(f"[hub115-updater] 核对更新状态失败: {type(exc).__name__}: {exc}")

    def _cleanup_leftovers(self) -> None:
        """清理被强杀的更新遗留的临时解包目录与半成品临时文件。"""
        for d in self._data_dir().glob("update_staging_*"):
            shutil.rmtree(d, ignore_errors=True)
        for top in _ALLOWED_TOP_DIRS:
            for dirpath, dirnames, filenames in os.walk(self._repo_root / top):
                dirnames[:] = [d for d in dirnames if d.lower() not in _PROTECTED_DIR_NAMES]
                for fn in filenames:
                    if _TMP_FILE_RE.match(fn):
                        try:
                            (Path(dirpath) / fn).unlink()
                        except OSError:
                            pass

    # ------------------------------------------------------------ 网络请求（支持系统与面板配置代理回退）
    def _candidate_proxies(self) -> list[Optional[str]]:
        out: list[Optional[str]] = [None]
        try:
            cfg = self._cfg_getter()
            for raw in (getattr(cfg.proxy, "proxy_url", ""), getattr(cfg.tidy, "proxy", "")):
                s = str(raw or "").strip()
                if s and s.lower().startswith(("http://", "https://")) and s not in out:
                    out.append(s)
        except Exception:
            pass
        return out

    def _open_url(self, url: str, *, timeout: float = 15.0, accept: str = "*/*") -> tuple[bytes, str]:
        headers = {
            "User-Agent": f"hub115/{__version__}",
            "Accept": accept,
        }
        last_exc: Optional[Exception] = None
        for px in self._candidate_proxies():
            req = urllib.request.Request(url, headers=headers, method="GET")
            try:
                if px:
                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": px, "https": px}))
                    resp_ctx = opener.open(req, timeout=timeout)
                else:
                    resp_ctx = urllib.request.urlopen(req, timeout=timeout)
                with resp_ctx as resp:
                    final_url = str(resp.geturl() or url)
                    buf = bytearray()
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        buf.extend(chunk)
                        if len(buf) > MAX_ARCHIVE_BYTES:
                            raise UpdaterError("下载包超过 50 MiB 安全上限，已中止", status=502)
                    return bytes(buf), final_url
            except UpdaterError:
                raise
            except Exception as exc:
                last_exc = exc
        raise UpdaterError(f"连接 GitHub 失败: {last_exc}", status=502)

    def _fetch_github_releases(self) -> dict[str, Any]:
        """拉取 GitHub Releases 列表；若触发 API 限流（403）则回退解析 /releases/latest 重定向。"""
        now = int(time.time())
        try:
            raw_bytes, _ = self._open_url(
                GITHUB_RELEASES_API,
                timeout=12.0,
                accept="application/vnd.github+json",
            )
            arr = json.loads(raw_bytes.decode("utf-8"))
            if not isinstance(arr, list):
                raise ValueError("GitHub Releases 响应格式异常")
            releases: list[dict[str, Any]] = []
            for item in arr:
                if not isinstance(item, dict):
                    continue
                if item.get("draft") or item.get("prerelease"):
                    continue
                tag = str(item.get("tag_name") or "").strip()
                if not _TAG_RE.match(tag):
                    continue
                body = str(item.get("body") or "").strip()
                releases.append({
                    "tag": tag,
                    "version": _norm_ver(tag),
                    "name": str(item.get("name") or tag).strip(),
                    "published_at": str(item.get("published_at") or "").strip(),
                    "url": str(item.get("html_url") or GITHUB_TAG_PAGE_TMPL.format(tag=tag)),
                    "notes": body[:1600],
                })
            releases.sort(key=lambda r: _parse_semver(r["version"]), reverse=True)
            latest = releases[0] if releases else None
            return {
                "checked_at": now,
                "latest_tag": latest["tag"] if latest else _norm_tag(__version__),
                "latest_version": latest["version"] if latest else _norm_ver(__version__),
                "release_url": latest["url"] if latest else GITHUB_TAG_PAGE_TMPL.format(tag=_norm_tag(__version__)),
                "release_notes": latest["notes"] if latest else "",
                "published_at": latest["published_at"] if latest else "",
                "releases": releases[:12],
                "error": "",
            }
        except Exception as exc_api:
            # 降级：通过 /releases/latest 重定向无 API 限流读取最新 Tag
            try:
                _, final_url = self._open_url(GITHUB_LATEST_URL, timeout=10.0, accept="text/html")
                m = re.search(r"/releases/tag/(v[0-9]+(?:\.[0-9]+){1,3}(?:[.-][0-9A-Za-z]+)?)", final_url)
                if m:
                    tag = m.group(1)
                    return {
                        "checked_at": now,
                        "latest_tag": tag,
                        "latest_version": _norm_ver(tag),
                        "release_url": GITHUB_TAG_PAGE_TMPL.format(tag=tag),
                        "release_notes": "",
                        "published_at": "",
                        "releases": [{
                            "tag": tag,
                            "version": _norm_ver(tag),
                            "name": tag,
                            "published_at": "",
                            "url": GITHUB_TAG_PAGE_TMPL.format(tag=tag),
                            "notes": "",
                        }],
                        "error": "",
                    }
            except Exception:
                pass
            return {
                "checked_at": now,
                "latest_tag": "",
                "latest_version": "",
                "release_url": GITHUB_LATEST_URL,
                "release_notes": "",
                "published_at": "",
                "releases": [],
                "error": str(exc_api)[:240],
            }

    def _load_cached_check(self) -> Optional[dict[str, Any]]:
        if self._mem_cache is not None:
            return self._mem_cache
        p = self._cache_path()
        if not p.is_file():
            return None
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict) and d.get("latest_version"):
                self._mem_cache = d
                return d
        except Exception:
            pass
        return None

    def _save_cached_check(self, data: dict[str, Any]) -> None:
        self._mem_cache = data
        try:
            p = self._cache_path()
            tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, p)
        except Exception:
            pass

    def _check_github(self, *, force: bool = False) -> tuple[dict[str, Any], str]:
        """检查 GitHub 最新版本，返回 (缓存数据, 本次错误)。并发请求合并为一次；失败后 60 秒内非强制不再外连。"""
        cached = self._load_cached_check()
        if not force:
            if cached is not None and (time.time() - int(cached.get("checked_at") or 0)) < CACHE_TTL_SEC:
                return cached, self._check_error
            if self._check_fail_at is not None and (time.monotonic() - self._check_fail_at) < CHECK_FAIL_COOLDOWN_SEC:
                return cached or {}, self._check_error
        gen = self._check_gen
        # 已有旧数据可展示时，非强制请求不排队等待正在进行的检查
        if not self._check_lock.acquire(blocking=force or cached is None):
            return cached or {}, self._check_error
        try:
            if self._check_gen == gen:
                fresh = self._fetch_github_releases()
                if fresh.get("latest_version"):
                    self._save_cached_check(fresh)
                    self._check_error = ""
                    self._check_fail_at = None
                else:
                    self._check_error = str(fresh.get("error") or "未能获取最新版本信息")
                    self._check_fail_at = time.monotonic()
                self._check_gen += 1
            return self._load_cached_check() or {}, self._check_error
        finally:
            self._check_lock.release()

    def list_backups(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in self._backups_dir().glob("*.tar.gz"):
            if not _BACKUP_NAME_RE.match(p.name):
                continue
            m = _BACKUP_VER_RE.match(p.name)
            ver = m.group(1) if m else p.name[1:].removesuffix(".tar.gz")
            try:
                st = p.stat()
            except OSError:
                continue
            out.append({
                "id": p.name,
                "version": ver,
                "tag": f"v{ver}",
                "created_at": int(st.st_mtime),
                "size": int(st.st_size),
            })
        out.sort(key=lambda b: (b["created_at"], b["id"]), reverse=True)
        return out

    def _systemd_units(self) -> list[str]:
        """状态展示用的 systemd 单元列表（短缓存，避免进度轮询反复拉起子进程）。"""
        now = time.monotonic()
        if self._sd_cache is None or (now - self._sd_cache[0]) >= SYSTEMD_CACHE_SEC:
            self._sd_cache = (now, _detect_active_systemd_units())
        return self._sd_cache[1]

    def _interrupted_info(self, st: dict[str, Any], backups: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
        if not st.get("in_progress"):
            return None
        bid = str(st.get("backup_id") or "")
        hit = next((b for b in backups if b["id"] == bid), None)
        return {
            "action": str(st.get("action") or "update"),
            "target_version": str(st.get("target_version") or ""),
            "started_at": int(st.get("started_at") or 0),
            "backup_id": bid if hit else "",
            "backup_tag": hit["tag"] if hit else "",
            "message": str(st.get("error") or "上次更新中途中断，源码可能新旧混杂，请恢复更新前的本地快照"),
        }

    def get_status(self, *, force: bool = False, local_only: bool = False) -> dict[str, Any]:
        """local_only=True 时只读本地状态，保证零外网请求（供进度轮询与任务列表刷新使用）。"""
        self._reconcile_boot_state()
        if local_only:
            cached, check_error = self._load_cached_check() or {}, self._check_error
        else:
            cached, check_error = self._check_github(force=force)

        cur_ver = _norm_ver(__version__)
        cur_tag = _norm_tag(cur_ver)
        latest_ver = _norm_ver(str(cached.get("latest_version") or "")) or cur_ver
        latest_tag = _norm_tag(latest_ver)
        has_update = bool(cached.get("latest_version")) and _is_newer(latest_ver, cur_ver)

        in_docker = _detect_in_docker()
        sd_units = self._systemd_units()
        deploy_mode = "docker" if in_docker else ("systemd" if sd_units else "source")
        writable = (
            os.access(self._repo_root / "hub115", os.W_OK)
            and os.access(self._repo_root / "api115", os.W_OK)
        )
        can_restart = bool(in_docker or sd_units or _is_posix())

        with self._lock:
            updating = self._updating
            progress = self._progress
            last_err = self._last_error

        backups = self.list_backups()
        st = self._read_state()
        interrupted = None if updating else self._interrupted_info(st, backups)
        pending_restart = bool(st.get("pending_restart")) and not st.get("in_progress")
        staged_ver = _norm_ver(str(st.get("staged_version") or ""))
        # 待重启时磁盘已是目标版本，回退候选以磁盘版本为基准，从而可直接撤销尚未重启的更新
        base_ver = staged_ver if (pending_restart and staged_ver) else cur_ver
        undo_ver = cur_ver if base_ver != cur_ver else ""

        backup_by_ver: dict[str, dict[str, Any]] = {}
        for bk in backups:
            backup_by_ver.setdefault(bk["version"], bk)
        undo_bid = str(st.get("backup_id") or "")
        if undo_ver:
            hit = next((b for b in backups if b["id"] == undo_bid and b["version"] == undo_ver), None)
            if hit:
                backup_by_ver[undo_ver] = hit

        rollback_list: list[dict[str, Any]] = []
        seen_vers: set[str] = {base_ver}

        def _add(ver: str, tag: str, url: str, published_at: str) -> None:
            seen_vers.add(ver)
            bk = backup_by_ver.get(ver)
            rollback_list.append({
                "tag": tag,
                "version": ver,
                "published_at": published_at,
                "url": url,
                "has_backup": bk is not None,
                "backup_id": bk["id"] if bk else "",
                "backup_time": bk["created_at"] if bk else 0,
                "is_undo": ver == undo_ver,
                "lacks_updater": _parse_semver(ver) < _FIRST_UPDATER_VERSION,
            })

        # 先列出本地备份快照（秒级离线回退），再补充 GitHub 近期历史正式版本
        for bk in backups:
            if bk["version"] not in seen_vers:
                _add(bk["version"], bk["tag"], GITHUB_TAG_PAGE_TMPL.format(tag=bk["tag"]), "")
        for rel in (cached.get("releases") or []):
            v = _norm_ver(str(rel.get("version") or ""))
            if not v or v in seen_vers or _parse_semver(v) >= _parse_semver(base_ver):
                continue
            tag = str(rel.get("tag") or _norm_tag(v))
            _add(v, tag, str(rel.get("url") or GITHUB_TAG_PAGE_TMPL.format(tag=tag)), str(rel.get("published_at") or ""))
        rollback_list.sort(key=lambda x: (x["is_undo"], _parse_semver(x["version"])), reverse=True)

        active_tasks = self._get_active_tasks()

        return {
            "ok": True,
            "repo": GITHUB_REPO,
            "current_version": cur_ver,
            "current_tag": cur_tag,
            "current_release_url": GITHUB_TAG_PAGE_TMPL.format(tag=cur_tag),
            "latest_version": latest_ver,
            "latest_tag": latest_tag,
            "has_update": has_update,
            "release_url": str(cached.get("release_url") or GITHUB_TAG_PAGE_TMPL.format(tag=latest_tag)),
            "release_notes": str(cached.get("release_notes") or ""),
            "published_at": str(cached.get("published_at") or ""),
            "checked_at": int(cached.get("checked_at") or 0),
            "check_error": check_error,
            "deploy_mode": deploy_mode,
            "systemd_units": sd_units,
            "can_self_update": bool(writable),
            "can_restart": can_restart,
            "task_busy": bool(active_tasks),
            "active_tasks": active_tasks,
            "updating": updating,
            "progress": progress,
            "last_error": last_err,
            "interrupted_update": interrupted,
            "pending_restart": pending_restart,
            "staged_version": staged_ver,
            "staged_tag": _norm_tag(staged_ver) if staged_ver else "",
            "staged_action": str(st.get("staged_action") or ""),
            "previous_version": _norm_ver(str(st.get("previous_version") or "")),
            "backups": backups,
            "rollback_releases": rollback_list[:10],
        }

    # ------------------------------------------------------------ 备份与安全源码替换
    def _set_progress(self, msg: str) -> None:
        with self._lock:
            self._progress = msg

    def _disk_code_files(self) -> set[str]:
        """当前磁盘上全部符合白名单的代码文件（仅在尚无已管理清单时用于兜底）。"""
        out: set[str] = {rel for rel in _EXACT_ALLOWED_FILES if (self._repo_root / rel).is_file()}
        for top in _ALLOWED_TOP_DIRS:
            for dirpath, dirnames, filenames in os.walk(self._repo_root / top):
                dirnames[:] = [d for d in dirnames if d.lower() not in _PROTECTED_DIR_NAMES]
                for fn in filenames:
                    rel = (Path(dirpath) / fn).relative_to(self._repo_root).as_posix()
                    if _is_syncable_code_rel(rel):
                        out.add(rel)
        return out

    def _managed_files(self, st: dict[str, Any]) -> set[str]:
        """更新器已知由自己管理的文件清单；中断事务已写入的新文件也算在内。"""
        raw = list(st.get("managed_files") or [])
        if st.get("in_progress"):
            raw += list(st.get("manifest") or [])
        return {str(r) for r in raw if _is_syncable_code_rel(str(r))}

    def _create_backup_snapshot(
        self,
        rels: Optional[Iterable[str]] = None,
        *,
        keep: Iterable[str] = (),
    ) -> dict[str, Any]:
        """为 rels（即本次可能被覆盖或删除的文件）生成快照；清单外的用户自建文件不会入包。"""
        bdir = self._backups_dir()
        ver = self._disk_version()
        stem = f"v{ver}_{time.strftime('%Y%m%d_%H%M%S', time.localtime())}"
        fname = f"{stem}.tar.gz"
        n = 1
        while (bdir / fname).exists():
            n += 1
            fname = f"{stem}_{n}.tar.gz"
        dst = bdir / fname
        tmp = bdir / f".{fname}.{os.getpid()}.tmp"
        packed: list[str] = []
        try:
            with open(tmp, "wb") as raw_f:
                with tarfile.open(fileobj=raw_f, mode="w:gz", compresslevel=5) as tf:
                    for rel in sorted(set(self._disk_code_files() if rels is None else rels)):
                        full = self._repo_root / rel
                        if not _is_syncable_code_rel(rel) or full.is_symlink() or not full.is_file():
                            continue
                        tf.add(full, arcname=rel)
                        packed.append(rel)
                raw_f.flush()
                os.fsync(raw_f.fileno())
            os.replace(tmp, dst)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise

        # 清理超出上限的旧备份（保留最新 MAX_LOCAL_BACKUPS 份，且绝不清理本次事务用到的快照）
        protected = {fname, *keep}
        for old in self.list_backups()[MAX_LOCAL_BACKUPS:]:
            if old["id"] not in protected:
                try:
                    (bdir / old["id"]).unlink(missing_ok=True)
                except OSError:
                    pass
        return {"id": fname, "version": ver, "files": packed}

    def _extract_tar_to_staging(self, tar_bytes: bytes, staging: Path, *, strip_top: bool) -> list[str]:
        extracted: list[str] = []
        root = staging.resolve()
        n_members = 0
        total = 0
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
            for m in tf:
                n_members += 1
                if n_members > MAX_ARCHIVE_MEMBERS:
                    raise UpdaterError(f"归档成员数超过安全上限 ({MAX_ARCHIVE_MEMBERS})，已中止", status=400)
                # 必须先检查原始路径，再做任何前缀清理，避免 `..` 被清理动作掩盖
                raw_name = str(m.name or "").replace("\\", "/")
                if raw_name.startswith("/") or ".." in raw_name.split("/"):
                    raise UpdaterError(f"归档包含非法路径，已中止: {raw_name}", status=400)
                if not m.isfile():
                    continue
                total += max(0, int(m.size))
                if total > MAX_UNPACKED_BYTES:
                    raise UpdaterError(
                        f"归档解压后超过 {MAX_UNPACKED_BYTES // (1024 * 1024)} MiB 安全上限，已中止", status=400
                    )
                parts = [p for p in raw_name.split("/") if p not in ("", ".")]
                rel = "/".join(parts[1:] if strip_top else parts)
                if not _is_syncable_code_rel(rel):
                    continue
                dst = (staging / rel).resolve()
                if not dst.is_relative_to(root):
                    raise UpdaterError(f"归档路径越界，已中止: {rel}", status=400)
                src_f = tf.extractfile(m)
                if src_f is None:
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                with src_f, open(dst, "wb") as out_f:
                    shutil.copyfileobj(src_f, out_f)
                extracted.append(rel)
        return extracted

    def _validate_staging(self, staging: Path) -> str:
        for req_rel in ("api115/__init__.py", "hub115/__init__.py", "hub115/web/server.py"):
            if not (staging / req_rel).is_file():
                raise UpdaterError(f"更新包结构不完整，缺少关键文件: {req_rel}", status=400)
        init_txt = (staging / "hub115/__init__.py").read_text(encoding="utf-8", errors="replace")
        m = _VERSION_LINE_RE.search(init_txt)
        staged_ver = _norm_ver(m.group(1)) if m else ""
        if not staged_ver:
            raise UpdaterError("无法识别更新包中的 hub115 版本号", status=400)

        # 全量预编译校验：保证新版本零 Python 语法错误再落盘
        for py_file in sorted(staging.rglob("*.py")):
            try:
                py_compile.compile(str(py_file), doraise=True)
            except py_compile.PyCompileError as exc:
                rel = py_file.relative_to(staging).as_posix()
                raise UpdaterError(f"更新包预编译校验失败 ({rel}): {exc}", status=400) from exc
        return staged_ver

    def _install_file(self, src: Path, rel: str) -> None:
        """单文件原子落盘：同目录临时文件写完后替换，保留原文件权限位。"""
        dst = self._repo_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dst.parent.resolve().is_relative_to(self._repo_root):
            raise UpdaterError(f"目标目录指向源码目录之外，已中止: {rel}", status=400)
        tmp = dst.with_name(f".{dst.name}.{os.getpid()}.upd")
        try:
            with open(src, "rb") as in_f, open(tmp, "wb") as out_f:
                shutil.copyfileobj(in_f, out_f)
                out_f.flush()
                os.fsync(out_f.fileno())
            if dst.is_file():
                shutil.copymode(dst, tmp)
            os.replace(tmp, dst)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def _remove_managed(self, rels: Iterable[str]) -> int:
        removed = 0
        for rel in sorted(set(rels)):
            full = self._repo_root / rel
            if _is_syncable_code_rel(rel) and full.is_file() and not full.is_symlink():
                full.unlink()
                removed += 1
        return removed

    def _sync_staging_to_repo(self, staging: Path, rels: Iterable[str], managed_old: set[str]) -> tuple[int, int]:
        """落盘 rels，并只删除「旧清单里有、新版里没有」的文件。"""
        new_set = {rel for rel in rels if _is_syncable_code_rel(rel)}
        for rel in sorted(new_set):
            self._install_file(staging / rel, rel)
        return len(new_set), self._remove_managed(managed_old - new_set)

    def _restore_snapshot(self, backup_id: str, manifest: Iterable[str]) -> list[str]:
        """把源码恢复到快照状态：写回快照内文件，并删除事务 manifest 中新增的文件。返回快照文件清单。"""
        bpath = self._backups_dir() / backup_id
        tmp_dir = self._data_dir() / f"update_staging_restore_{os.getpid()}_{time.time_ns()}"
        try:
            tmp_dir.mkdir(parents=True)
            rels = self._extract_tar_to_staging(bpath.read_bytes(), tmp_dir, strip_top=False)
            if "hub115/__init__.py" not in rels:
                raise UpdaterError(f"本地快照不完整: {backup_id}", status=500)
            for rel in rels:
                dst = self._repo_root / rel
                # 未被改动的文件无需重写，磁盘已满时也能完成恢复
                if dst.is_file() and not dst.is_symlink() and dst.read_bytes() == (tmp_dir / rel).read_bytes():
                    continue
                self._install_file(tmp_dir / rel, rel)
            self._remove_managed(set(manifest) - set(rels))
            return rels
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _recover_interrupted(self, st: dict[str, Any]) -> dict[str, Any]:
        """把上次中断的事务恢复到其更新前快照，返回恢复后的状态。"""
        bid = str(st.get("backup_id") or "")
        self._set_progress(f"正在恢复中断前的本地快照 {bid}…")
        rels = self._restore_snapshot(bid, st.get("manifest") or [])
        ver = self._disk_version()
        new_st = {
            "pending_restart": True,
            "staged_version": ver,
            "staged_action": "rollback",
            "staged_boot_id": self._boot_id,
            "previous_version": _norm_ver(__version__),
            "backup_id": bid,
            "managed_files": sorted(set(st.get("managed_files") or []) or set(rels)),
            "updated_at": int(time.time()),
        }
        self._write_state(new_st)
        self._log(f"[hub115-updater] 已从快照 {bid} 恢复中断的更新，当前磁盘版本 v{ver}")
        return new_st

    def _has_recoverable_txn(self, st: dict[str, Any]) -> bool:
        bid = str(st.get("backup_id") or "")
        return bool(st.get("in_progress") and _BACKUP_NAME_RE.match(bid) and (self._backups_dir() / bid).is_file())

    def _apply_tarball(
        self,
        tar_bytes: bytes,
        *,
        strip_top: bool,
        action: str,
        label: str,
        expect_tag: str = "",
        keep_backup: str = "",
    ) -> dict[str, Any]:
        if not (os.access(self._repo_root / "hub115", os.W_OK) and os.access(self._repo_root / "api115", os.W_OK)):
            raise UpdaterError("当前代码目录不可写（可能为只读容器文件系统），请通过 docker compose pull 升级", status=400)

        staging = self._data_dir() / f"update_staging_{os.getpid()}_{time.time_ns()}"
        try:
            staging.mkdir(parents=True)
            self._set_progress(f"正在解压与校验 {label}…")
            extracted = self._extract_tar_to_staging(tar_bytes, staging, strip_top=strip_top)
            if not extracted:
                raise UpdaterError("更新包内未找到有效源码文件", status=400)
            staged_ver = self._validate_staging(staging)
            if expect_tag and _norm_ver(staged_ver) != _norm_ver(expect_tag):
                raise UpdaterError(f"更新包内版本 v{staged_ver} 与目标标签 {expect_tag} 不一致，已中止", status=400)

            prev_st = self._read_state()
            if self._has_recoverable_txn(prev_st):
                # 磁盘仍是上次中断留下的混合状态：先恢复干净快照，避免把坏状态当成备份
                prev_st = self._recover_interrupted(prev_st)
            managed_old = self._managed_files(prev_st)
            # 仅在目标环境已有 docker/entrypoint.py 时才同步该文件
            has_docker_ep = (self._repo_root / "docker" / "entrypoint.py").is_file()
            manifest = sorted(r for r in set(extracted) if r != "docker/entrypoint.py" or has_docker_ep)

            from_ver = self._disk_version()
            self._set_progress(f"正在备份当前版本 v{from_ver}…")
            bk_info = self._create_backup_snapshot(managed_old | set(manifest), keep=[keep_backup])

            txn = {
                "in_progress": True,
                "action": action,
                "backup_id": bk_info["id"],
                "target_version": staged_ver,
                "from_version": from_ver,
                "manifest": manifest,
                "managed_files": sorted(managed_old),
                "started_at": int(time.time()),
            }
            self._write_state(txn)
            run_ver = _norm_ver(__version__)
            pending = staged_ver != run_ver
            try:
                self._set_progress(f"正在写入 v{staged_ver}…")
                written, removed = self._sync_staging_to_repo(staging, manifest, managed_old)
                self._write_state({
                    "pending_restart": pending,
                    "staged_version": staged_ver,
                    "staged_action": action,
                    "staged_boot_id": self._boot_id,
                    "previous_version": from_ver,
                    "backup_id": bk_info["id"],
                    "managed_files": manifest,
                    "updated_at": int(time.time()),
                })
            except Exception as exc:
                raise self._auto_rollback(exc, txn, prev_st) from exc

            self._log(
                f"[hub115-updater] {action} 完成: v{from_ver} -> v{staged_ver} "
                f"(写入 {written} 文件, 清理 {removed} 旧文件, 备份 {bk_info['id']})"
            )
            return {
                "ok": True,
                "action": action,
                "previous_version": from_ver,
                "staged_version": staged_ver,
                "staged_tag": _norm_tag(staged_ver),
                "backup_id": bk_info["id"],
                "written": written,
                "removed": removed,
                "pending_restart": pending,
            }
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _auto_rollback(self, exc: Exception, txn: dict[str, Any], prev_st: dict[str, Any]) -> UpdaterError:
        """落盘失败后立即恢复刚建好的快照，返回带有恢复结果说明的错误。"""
        bid = str(txn["backup_id"])
        self._log(f"[hub115-updater] 落盘失败，正在从快照 {bid} 自动恢复: {type(exc).__name__}: {exc}")
        self._set_progress("写入失败，正在自动恢复更新前的源码…")
        try:
            self._restore_snapshot(bid, txn["manifest"])
            self._write_state(prev_st)
        except Exception as rb_exc:
            msg = (
                f"写入新版本失败: {exc}；自动恢复快照 {bid} 也失败: {rb_exc}。"
                "源码可能新旧混杂，请勿重启服务，并在版本弹窗中重试恢复快照"
            )
            self._log(f"[hub115-updater] {msg}")
            try:
                self._write_state({**txn, "error": msg})
            except Exception:
                pass  # 落盘前写入的 in_progress 状态仍在，下次启动照样会暴露中断事务
            return UpdaterError(msg, status=500)
        return UpdaterError(f"写入新版本失败: {exc}；已自动从快照 {bid} 恢复到更新前的版本", status=500)

    def apply_release(self, tag: str = "", *, action: str = "update", force: bool = False) -> dict[str, Any]:
        with self._exclusive_op(action, "正在获取目标版本信息…", force=force):
            tgt_tag = str(tag or "").strip()
            if not tgt_tag:
                data, err = self._check_github(force=True)
                if err or not data.get("latest_tag"):
                    raise UpdaterError(f"检查最新版本失败，已中止更新: {err or '未获取到最新版本'}", status=502)
                tgt_tag = str(data["latest_tag"]).strip()
                if not _is_newer(tgt_tag, self._disk_version()):
                    raise UpdaterError(f"当前已是最新版本 v{self._disk_version()}，无需更新", status=400)
            if not _TAG_RE.match(tgt_tag):
                raise UpdaterError(f"非法版本标签: {tgt_tag!r}", status=400)

            url = GITHUB_TAG_ARCHIVE_TMPL.format(tag=tgt_tag)
            self._set_progress(f"正在从 GitHub 下载 {tgt_tag} 源码包…")
            self._log(f"[hub115-updater] 开始下载 {tgt_tag}: {url}")
            tar_bytes, _ = self._open_url(url, timeout=90.0, accept="application/gzip, */*")
            return self._apply_tarball(tar_bytes, strip_top=True, action=action, label=tgt_tag, expect_tag=tgt_tag)

    def rollback(self, *, backup_id: str = "", tag: str = "", force: bool = False) -> dict[str, Any]:
        bid = str(backup_id or "").strip()
        if not bid:
            tgt_tag = str(tag or "").strip()
            if not tgt_tag:
                raise UpdaterError("请指定要回退的备份 ID 或历史版本号", status=400)
            return self.apply_release(tgt_tag, action="rollback", force=force)

        # 正则不含路径分隔符，备份名必然落在备份目录内
        if not _BACKUP_NAME_RE.match(bid):
            raise UpdaterError("非法备份文件名", status=400)
        bpath = self._backups_dir() / bid
        with self._exclusive_op("rollback", f"正在读取本地备份 {bid}…", force=force):
            if not bpath.is_file():
                raise UpdaterError(f"本地备份不存在: {bid}", status=404)
            st = self._read_state()
            if st.get("in_progress") and str(st.get("backup_id") or "") == bid:
                new_st = self._recover_interrupted(st)
                return {
                    "ok": True,
                    "action": "rollback",
                    "previous_version": _norm_ver(__version__),
                    "staged_version": new_st["staged_version"],
                    "staged_tag": _norm_tag(new_st["staged_version"]),
                    "backup_id": bid,
                    "pending_restart": True,
                }
            return self._apply_tarball(
                bpath.read_bytes(), strip_top=False, action="rollback", label=bid, keep_backup=bid
            )

    # ------------------------------------------------------------ 服务重启
    def trigger_restart(self, *, force: bool = False) -> dict[str, Any]:
        # 与更新 / 回退共用互斥锁：写盘期间重启会留下半新半旧的源码，force 也不允许绕过
        if not self._op_lock.acquire(blocking=False):
            raise UpdaterError("更新或回退正在进行中，禁止重启服务；请等待其完成后再试", status=409)
        try:
            self._raise_if_restarting()
            if not force:
                if self._has_recoverable_txn(self._read_state()):
                    raise UpdaterError("上次更新中途中断，源码可能新旧混杂；请先恢复本地快照再重启", status=409)
                self._raise_if_active("重启")
            res = self._start_restart()
            self._restart_at = time.monotonic()
            return res
        finally:
            self._op_lock.release()

    def _start_restart(self) -> dict[str, Any]:
        expected = self._disk_version()
        if _detect_in_docker():
            sentinel = self._restart_sentinel_path()
            try:
                sentinel.parent.mkdir(parents=True, exist_ok=True)
                tmp = sentinel.with_name(f"{sentinel.name}.{os.getpid()}.tmp")
                tmp.write_text(str(int(time.time())), encoding="utf-8")
                os.replace(tmp, sentinel)
            except OSError as exc:
                raise UpdaterError(f"写入容器重启信号失败 ({sentinel}): {exc}", status=500) from exc
            self._log("[hub115-updater] 已写入 Docker 重启信号，等待入口看护进程重启全部服务…")
            return {
                "ok": True,
                "mode": "docker",
                "expected_version": expected,
                "message": "已通知容器看护进程重启服务，请稍候片刻…",
            }

        sd_units = _detect_active_systemd_units()
        if sd_units:
            units_str = " ".join(sd_units)
            self._log(f"[hub115-updater] 即将重启 systemd 服务: {units_str}")
            if shutil.which("systemd-run"):
                _run_restart_cmd([
                    "systemd-run",
                    "--quiet",
                    "--no-block",
                    "--no-ask-password",
                    "--collect",
                    f"--unit=hub115-self-restart-{int(time.time())}",
                    "/bin/sh",
                    "-c",
                    f"sleep 0.6 && systemctl restart {units_str}",
                ])
            else:
                _run_restart_cmd(["systemctl", "--no-block", "--no-ask-password", "restart", *sd_units])
            return {
                "ok": True,
                "mode": "systemd",
                "units": sd_units,
                "expected_version": expected,
                "message": f"正在重启服务（{', '.join(sd_units)}），请稍候…",
            }

        if _is_posix():
            argv = _build_exec_argv()
            self._log(f"[hub115-updater] 即将原地重拉当前 Python 进程: {' '.join(argv)}")

            def _delayed_exec() -> None:
                time.sleep(0.6)
                try:
                    prev_pp = os.environ.get("PYTHONPATH", "")
                    os.environ["PYTHONPATH"] = str(self._repo_root) + (os.pathsep + prev_pp if prev_pp else "")
                    os.execv(argv[0], argv)
                except OSError as exc:
                    self._restart_at = 0.0
                    with self._lock:
                        self._last_error = f"重启进程失败: {exc}"
                    self._log(f"[hub115-updater] 重启进程失败: {exc}")

            threading.Thread(target=_delayed_exec, name="hub115-exec-restart", daemon=True).start()
            return {
                "ok": True,
                "mode": "exec",
                "expected_version": expected,
                "message": "正在重新启动进程，请稍候…",
            }

        raise UpdaterError("当前运行环境不支持自动重启，请手动重启 hub115 服务以使新版本生效", status=400)


__all__ = ["SystemUpdater", "UpdaterError"]
