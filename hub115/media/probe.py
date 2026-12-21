# -*- coding: utf-8 -*-
"""
MediaInfo 官方 CLI 探测编排服务（MediaProbeService）：
  - 并发信号量（默认 2，排队超时 20s 返 429）+ 同 content_key single-flight 去重；
  - 115 侧每小时滚动探测配额（默认 30 次/小时，严格仅限面板手动触发）；
  - 单会话内按顺序运行 3 次官方 CLI（--Output=JSON --Full / 标准文本 / --Full 文本），
    仅第 1 次拉云端进入回环 1 MiB 块缓存，后 2 次 0 额外云端流量；
  - 子进程清理代理环境变量（NO_PROXY=*，去除 http_proxy/https_proxy/ALL_PROXY）、shell=False、超时杀进程组；
  - 存储前统一替换回环 URL 为 {{HUB115_NAME}}，展示时还原当前云端真实路径，零令牌泄露且改名后缓存仍有效。
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any, Optional

from ..clouds.gdrive.service import GDriveBrowseService, GDriveServiceError
from ..core.config import HubConfig
from ..drive.service import DriveError, DriveService
from .binary import detect_mediainfo_binary
from .loopback import MediaLoopbackServer
from .sources import GDriveRangeSource, P115ClientRangeSource, P115RangeSource, RangeSource, StorageMountRangeSource
from ..clouds.p115 import P115ExtraError
from ..storages.base import MOUNT_KINDS, StorageError
from .store import MediaProbeStore, PinStore
from .summary import summarize_mediainfo_json

LogFn = Callable[[str], None]
_NAME_PLACEHOLDER = "{{HUB115_NAME}}"
_MAX_STDOUT_BYTES = 16 * 1024 * 1024  # 16 MiB 防异常输出 OOM
_QUEUE_WAIT_TIMEOUT = 20.0


class MediaProbeError(RuntimeError):
    status: int = 400

    def __init__(self, msg: str, *, status: int = 400):
        super().__init__(msg)
        self.status = int(status)


def _sanitized_env(tmp_dir: str) -> dict[str, str]:
    """清理所有代理环境变量，防止 libcurl 将 127.0.0.1 回环请求错误转发给外部代理。"""
    env: dict[str, str] = {}
    for k in ("PATH", "SystemRoot", "WINDIR", "COMSPEC", "LD_LIBRARY_PATH"):
        v = os.environ.get(k)
        if v:
            env[k] = v
    env["LANG"] = "C.UTF-8"
    env["LC_ALL"] = "C.UTF-8"
    env["HOME"] = tmp_dir
    env["TMPDIR"] = tmp_dir
    env["NO_PROXY"] = "*"
    env["no_proxy"] = "*"
    return env


def _run_cli_once(argv: list[str], *, timeout_sec: float, tmp_dir: str) -> str:
    """运行单次官方 mediainfo CLI，严格 shell=False + 16 MiB 输出上限 + 超时杀整个进程组。"""
    kw: dict[str, Any] = {
        "shell": False,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "cwd": tmp_dir,
        "env": _sanitized_env(tmp_dir),
    }
    if os.name != "nt":
        kw["start_new_session"] = True
    proc = subprocess.Popen(argv, **kw)
    chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    truncated_out = [False]

    def _read_stream(stream: Any, target: list[bytes], cap: int) -> None:
        tot = 0
        try:
            while True:
                b = stream.read(65536)
                if not b:
                    break
                if tot < cap:
                    take = b[: cap - tot]
                    target.append(take)
                    tot += len(take)
                else:
                    truncated_out[0] = True
        except Exception:
            pass

    t_out = threading.Thread(target=_read_stream, args=(proc.stdout, chunks, _MAX_STDOUT_BYTES), daemon=True)
    t_err = threading.Thread(target=_read_stream, args=(proc.stderr, err_chunks, 256 * 1024), daemon=True)
    t_out.start()
    t_err.start()

    try:
        rc = proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired as exc:
        try:
            if os.name != "nt":
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            else:
                proc.kill()
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            proc.wait(timeout=3.0)
        except Exception:
            pass
        raise MediaProbeError(f"MediaInfo CLI 探测超时（>{int(timeout_sec)}s），已终止进程", status=504) from exc
    finally:
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)

    out_txt = b"".join(chunks).decode("utf-8", errors="replace")
    if rc != 0 and not out_txt.strip():
        err_txt = _scrub_url(b"".join(err_chunks).decode("utf-8", errors="replace").strip()[:240], "")
        raise MediaProbeError(f"MediaInfo CLI 执行失败 (exit={rc}): {err_txt or '未知错误'}", status=502)
    return out_txt


_LOOPBACK_URL_RE = re.compile(
    r"https?(?::\\?/\\?/|:\/\/)127\.0\.0\.1:\d+\\?/s\\?/[\w\-]+(?:\\?/[^\s\"'<>\\]*)?",
    re.IGNORECASE,
)


def _scrub_url(text: str, loopback_url: str, token: str = "") -> str:
    """彻底清洗所有形式的回环 URL 与 token（含完整路径、不带文件名的 Folder name、JSON 转义斜杠及错误消息）。"""
    if not text:
        return ""
    if loopback_url:
        text = text.replace(loopback_url, _NAME_PLACEHOLDER)
        text = text.replace(loopback_url.replace("/", "\\/"), _NAME_PLACEHOLDER)
    text = _LOOPBACK_URL_RE.sub(_NAME_PLACEHOLDER, text)
    if token:
        text = text.replace(token, "[redacted]")
    return text


def _fill_display_name(text: str, display_path: str) -> str:
    if not text:
        return ""
    return text.replace(_NAME_PLACEHOLDER, display_path or "")


class MediaProbeService:
    """官方 MediaInfo CLI 洗版探测服务（挂于 WebApp，退出时关闭回环服务）。"""

    def __init__(
        self,
        cfg_getter: Callable[[], HubConfig],
        drive_service: DriveService,
        gdrive_service: GDriveBrowseService,
        *,
        storage_service: Any = None,
        p115_extra_service: Any = None,
        logger: Optional[LogFn] = None,
    ):
        self._cfg_getter = cfg_getter
        self._drive = drive_service
        self._gd = gdrive_service
        self._storage = storage_service
        self._p115_extra = p115_extra_service
        self._logger = logger
        self.store = MediaProbeStore(cfg_getter)
        self.pins = PinStore(cfg_getter)
        self._loopback = MediaLoopbackServer()

        self._slot_cond = threading.Condition()
        self._active_probes = 0

        self._sf_lock = threading.Lock()
        self._inflight: dict[str, tuple[threading.Event, list[Any]]] = {}

        self._p115_lock = threading.Lock()
        self._p115_hits: deque[float] = deque()

    def _acquire_slot(self, timeout: float = _QUEUE_WAIT_TIMEOUT) -> bool:
        """动态读取当前配置的 max_concurrency（支持设置页热更新无需重启）。"""
        end_at = time.monotonic() + max(1.0, float(timeout))
        with self._slot_cond:
            while True:
                cap = max(1, int(self._cfg_getter().mediainfo.max_concurrency))
                if self._active_probes < cap:
                    self._active_probes += 1
                    return True
                rem = end_at - time.monotonic()
                if rem <= 0.0:
                    return False
                self._slot_cond.wait(timeout=min(1.0, rem))

    def _release_slot(self) -> None:
        with self._slot_cond:
            self._active_probes = max(0, self._active_probes - 1)
            self._slot_cond.notify()

    def _log(self, msg: str) -> None:
        if self._logger:
            self._logger(msg)

    def close(self) -> None:
        self._loopback.close()

    def _p115_hour_count(self) -> int:
        now = time.monotonic()
        with self._p115_lock:
            while self._p115_hits and (now - self._p115_hits[0]) > 3600.0:
                self._p115_hits.popleft()
            return len(self._p115_hits)

    def _consume_p115_quota(self, limit: int) -> None:
        now = time.monotonic()
        with self._p115_lock:
            while self._p115_hits and (now - self._p115_hits[0]) > 3600.0:
                self._p115_hits.popleft()
            if len(self._p115_hits) >= limit:
                raise MediaProbeError(
                    f"115 媒体探测已达每小时安全配额上限（{limit} 次/小时），请稍候再试或调高设置页配额",
                    status=429,
                )
            self._p115_hits.append(now)

    def status(self) -> dict[str, Any]:
        cfg = self._cfg_getter().mediainfo
        det = detect_mediainfo_binary(cfg.bin)
        with self._slot_cond:
            active = self._active_probes
        return {
            "enabled": True,
            "available": bool(det["available"]),
            "bin_available": bool(det["available"]),
            "bin": det["bin"],
            "version": det["version"],
            "raw_version": det["raw_version"],
            "hint": det["hint"],
            "install": det["install"],
            "active_probes": active,
            "max_concurrency": int(cfg.max_concurrency),
            "max_bytes_mb": int(cfg.max_bytes_mb),
            "p115_hour_used": self._p115_hour_count(),
            "p115_hour_limit": int(cfg.p115_probes_per_hour),
        }

    def _resolve_source(self, provider: str, file_id: str) -> tuple[RangeSource, dict[str, Any], str]:
        prov = str(provider or "").strip()
        fid = str(file_id or "").strip()
        if not prov or not fid:
            raise MediaProbeError("缺少 provider 或 file_id 参数", status=400)
        if prov == "115":
            try:
                ref = self._drive.resolve_media_ref(fid)
            except DriveError as exc:
                raise MediaProbeError(str(exc), status=exc.status) from exc
            if not ref.get("pickcode"):
                raise MediaProbeError("该 115 文件缺少 Pickcode，无法读取媒体信息", status=400)
            if int(ref.get("size") or 0) <= 0:
                raise MediaProbeError("空文件无法探测媒体信息", status=400)
            src: RangeSource = P115RangeSource(self._drive, pickcode=ref["pickcode"], size=ref["size"])
            sha1 = ref.get("sha1") or ""
            ck = f"sha1:{sha1}:{ref['size']}" if len(sha1) == 40 else f"115:{fid}:{ref.get('mtime', 0)}:{ref['size']}"
            return src, ref, ck

        if prov.startswith("gd:"):
            raw_did = prov[3:].strip()
            if not raw_did.isdigit():
                raise MediaProbeError(f"非法 Google Drive provider: {prov}", status=400)
            did = int(raw_did)
            try:
                cli, meta = self._gd.media_source(did, fid)
            except GDriveServiceError as exc:
                raise MediaProbeError(str(exc), status=exc.status) from exc
            if int(meta.get("size") or 0) <= 0:
                raise MediaProbeError("空文件无法探测媒体信息", status=400)
            src = GDriveRangeSource(cli, file_id=meta["id"], size=meta["size"])
            sha1 = meta.get("sha1") or ""
            if len(sha1) == 40:
                ck = f"sha1:{sha1}:{meta['size']}"
            else:
                tag = meta.get("md5") or str(meta.get("mtime") or 0)
                ck = f"gd:{did}:{meta['id']}:{tag}:{meta['size']}"
            return src, meta, ck

        if prov.startswith("p115:"):
            raw_aid = prov[5:].strip()
            if not raw_aid.isdigit():
                raise MediaProbeError(f"非法 115 账号标识: {prov}", status=400)
            if self._p115_extra is None:
                raise MediaProbeError("多 115 账号服务未就绪", status=503)
            aid = int(raw_aid)
            try:
                api, _, _rt = self._p115_extra.get_client(aid)
                info = self._p115_extra.get_item_info(aid, fid)
            except P115ExtraError as exc:
                raise MediaProbeError(str(exc), status=exc.status) from exc
            if info.get("is_dir"):
                raise MediaProbeError("文件夹无法探测媒体信息", status=400)
            pc = str(info.get("pickcode") or "").strip()
            if not pc:
                raise MediaProbeError("该 115 文件缺少 Pickcode，无法读取媒体信息", status=400)
            fsize = int(info.get("size") or 0)
            if fsize <= 0:
                raise MediaProbeError("空文件无法探测媒体信息", status=400)
            sha1 = str(info.get("sha1") or "").strip().upper()
            meta = {
                "id": fid,
                "name": str(info.get("name") or fid),
                "path": str(info.get("name") or fid),
                "size": fsize,
                "mtime": int(info.get("mtime") or 0),
                "sha1": sha1,
            }
            src = P115ClientRangeSource(api, pickcode=pc, size=fsize)
            ck = f"sha1:{sha1}:{fsize}" if len(sha1) == 40 else f"p115:{aid}:{fid}:{meta['mtime']}:{fsize}"
            return src, meta, ck

        if ":" in prov:
            mkind, raw_mid = prov.split(":", 1)
            mkind = mkind.strip().lower()
            raw_mid = raw_mid.strip()
            if mkind in MOUNT_KINDS and raw_mid.isdigit():
                if self._storage is None:
                    raise MediaProbeError("挂载存储服务未就绪", status=503)
                mid = int(raw_mid)
                try:
                    info = self._storage.stat(mid, fid)
                    drv = self._storage.get_driver(mid)
                except StorageError as exc:
                    raise MediaProbeError(str(exc), status=exc.status) from exc
                if info.get("is_dir"):
                    raise MediaProbeError("文件夹无法探测媒体信息", status=400)
                fsize = int(info.get("size") or 0)
                if fsize <= 0:
                    raise MediaProbeError("空文件无法探测媒体信息", status=400)
                rel = str(info.get("id") or fid)
                meta = {
                    "id": rel,
                    "name": str(info.get("name") or fid),
                    "path": f"/{rel}" if rel else "/",
                    "size": fsize,
                    "mtime": int(info.get("mtime") or 0),
                    "sha1": "",
                }
                src = StorageMountRangeSource(drv, rel_path=rel, size=fsize)
                ck = f"{mkind}:{mid}:{rel}:{meta['mtime']}:{fsize}"
                return src, meta, ck

        raise MediaProbeError(f"不支持的云存储类型: {prov}", status=400)

    def probe(self, *, provider: str, file_id: str, force: bool = False) -> dict[str, Any]:
        cfg = self._cfg_getter().mediainfo
        det = detect_mediainfo_binary(cfg.bin)
        if not det["available"]:
            raise MediaProbeError(det["hint"] or "系统未安装官方 mediainfo CLI", status=503)

        source, meta, content_key = self._resolve_source(provider, file_id)
        display_path = str(meta.get("path") or meta.get("name") or file_id)
        cur_ver = str(det["version"] or "")

        # 1) 优先命中持久化/内存缓存（跨云同 SHA-1 秒开！）
        if not force:
            cached = self.store.get_probe(content_key)
            if cached is not None:
                source.close()
                cached_ver = str((cached.get("meta") or {}).get("version") or "")
                res_out = {
                    "key": cached["key"],
                    "provider": provider,
                    "file_id": file_id,
                    "name": meta["name"],
                    "path": display_path,
                    "size": meta["size"],
                    "sha1": meta.get("sha1") or "",
                    "summary": cached["summary"],
                    "meta": {
                        **cached["meta"],
                        "cached": True,
                        "current_version": cur_ver,
                        "version_outdated": bool(cur_ver and cached_ver and cur_ver != cached_ver),
                    },
                    "text": _fill_display_name(cached["text"], display_path),
                }
                return res_out

        # 2) 同 content_key single-flight 合并并发请求
        is_owner = False
        with self._sf_lock:
            entry = self._inflight.get(content_key)
            if entry is None:
                ev = threading.Event()
                box: list[Any] = [None, None]  # [result, exc]
                self._inflight[content_key] = (ev, box)
                is_owner = True
            else:
                ev, box = entry

        if not is_owner:
            source.close()
            ev.wait(timeout=float(cfg.timeout_sec) + 25.0)
            if box[1] is not None:
                err_st, err_msg = box[1]
                raise MediaProbeError(err_msg, status=err_st)
            if box[0] is not None:
                got = dict(box[0])
                got["name"] = meta["name"]
                got["path"] = display_path
                got["text"] = _fill_display_name(got.get("_raw_text", got.get("text", "")), display_path)
                got.pop("_raw_text", None)
                return got
            raise MediaProbeError("并发探测结果为空，请重试", status=500)

        try:
            # 成为 owner 后二次检查缓存，避免前一个 owner 刚写完缓存时重复探测并多扣配额
            if not force:
                cached2 = self.store.get_probe(content_key)
                if cached2 is not None:
                    source.close()
                    cached_ver2 = str((cached2.get("meta") or {}).get("version") or "")
                    res_c2 = {
                        "key": cached2["key"],
                        "provider": provider,
                        "file_id": file_id,
                        "name": meta["name"],
                        "path": display_path,
                        "size": meta["size"],
                        "sha1": meta.get("sha1") or "",
                        "summary": cached2["summary"],
                        "meta": {
                            **cached2["meta"],
                            "cached": True,
                            "current_version": cur_ver,
                            "version_outdated": bool(cur_ver and cached_ver2 and cur_ver != cached_ver2),
                        },
                        "text": _fill_display_name(cached2["text"], display_path),
                        "_raw_text": cached2["text"],
                    }
                    box[0] = dict(res_c2)
                    res_c2.pop("_raw_text", None)
                    return res_c2

            # 3) 先抢动态并发槽位（429 忙时不白扣 115 小时配额！）
            if not self._acquire_slot(timeout=_QUEUE_WAIT_TIMEOUT):
                raise MediaProbeError("媒体探测繁忙（同时运行已达上限），请稍候重试", status=429)

            t0 = time.monotonic()
            sess = None
            try:
                # 4) 115 每小时安全配额（拿到并发槽后再扣）
                if provider == "115":
                    self._consume_p115_quota(int(cfg.p115_probes_per_hour))

                max_bytes = int(cfg.max_bytes_mb) * 1024 * 1024
                sess, loopback_url = self._loopback.open_session(
                    content_key=content_key,
                    filename=meta["name"],
                    source=source,
                    max_bytes=max_bytes,
                    ttl=float(cfg.timeout_sec) + 15.0,
                    range_cache_ttl=float(cfg.range_cache_ttl),
                )
                # 云端远程探测默认采用 --ParseSpeed=0（仅读头尾元数据，1~2 MiB 完成且完整读取 MKV 尾部与全轨信息），
                # 避免多字幕 MKV 在默认 0.5 模式下顺流扫描数十上百 MiB 触发截断；用户可在设置页显式切为 0.5 或 1
                eff_ps = cfg.parse_speed if cfg.parse_speed in ("0", "0.5", "1") else "0"
                extra_flags: list[str] = [f"--ParseSpeed={eff_ps}"]

                deadline = time.monotonic() + float(cfg.timeout_sec)

                def _rem_sec() -> float:
                    r = deadline - time.monotonic()
                    if r <= 0.5:
                        raise MediaProbeError(f"MediaInfo CLI 探测总时长超过 {int(cfg.timeout_sec)}s 上限", status=504)
                    return r

                with tempfile.TemporaryDirectory(prefix="hub115_mi_") as tmp_dir:
                    # Run 1: --Output=JSON --Full（唯一访问云端拉流的运行，顺带填满回环块缓存）
                    raw_json_str = _run_cli_once(
                        [det["bin"], "--Output=JSON", "--Full", *extra_flags, loopback_url],
                        timeout_sec=_rem_sec(),
                        tmp_dir=tmp_dir,
                    )
                    # Run 2: 官方标准 Text 报告（命中块缓存，0 云端流量）
                    text_std_raw = _run_cli_once(
                        [det["bin"], *extra_flags, loopback_url],
                        timeout_sec=_rem_sec(),
                        tmp_dir=tmp_dir,
                    )
                    # Run 3: 官方 --Full 完整 Text 报告（命中块缓存，0 云端流量）
                    text_full_raw = _run_cli_once(
                        [det["bin"], "--Full", *extra_flags, loopback_url],
                        timeout_sec=_rem_sec(),
                        tmp_dir=tmp_dir,
                    )

                elapsed_ms = max(1, int((time.monotonic() - t0) * 1000))
                bytes_read = int(sess.upstream_bytes)
                upstream_reqs = int(sess.upstream_reqs)
                truncated = bool(sess.truncated)

                raw_json_scrub = _scrub_url(raw_json_str, loopback_url, sess.token)
                text_std_scrub = _scrub_url(text_std_raw, loopback_url, sess.token)
                text_full_scrub = _scrub_url(text_full_raw, loopback_url, sess.token)

                try:
                    parsed_json = json.loads(raw_json_scrub)
                    if isinstance(parsed_json, list) and parsed_json:
                        parsed_json = parsed_json[0]
                    if not isinstance(parsed_json, dict):
                        parsed_json = {}
                except Exception as exc:
                    raise MediaProbeError(f"解析 MediaInfo JSON 输出失败: {exc}", status=502) from exc

                summary = summarize_mediainfo_json(
                    parsed_json,
                    fallback_name=meta["name"],
                    fallback_size=meta["size"],
                )

                saved = self.store.put_probe(
                    key=content_key,
                    provider=provider,
                    file_id=file_id,
                    name=meta["name"],
                    size=meta["size"],
                    sha1=meta.get("sha1") or "",
                    mi_version=cur_ver,
                    summary=summary,
                    raw_json_str=raw_json_scrub,
                    text_std=text_std_scrub,
                    text_full=text_full_scrub,
                    bytes_read=bytes_read,
                    upstream_reqs=upstream_reqs,
                    elapsed_ms=elapsed_ms,
                    truncated=truncated,
                )

                self._log(
                    f"[media-probe] {provider}:{file_id} ({meta['name'][:60]}) "
                    f"bytes={bytes_read} reqs={upstream_reqs} elapsed={elapsed_ms}ms "
                    f"truncated={truncated} ver={cur_ver}"
                )

                res = {
                    "key": saved["key"],
                    "provider": provider,
                    "file_id": file_id,
                    "name": meta["name"],
                    "path": display_path,
                    "size": meta["size"],
                    "sha1": meta.get("sha1") or "",
                    "summary": summary,
                    "meta": {
                        **saved["meta"],
                        "cached": False,
                        "current_version": cur_ver,
                        "version_outdated": False,
                    },
                    "text": _fill_display_name(text_std_scrub, display_path),
                    "_raw_text": text_std_scrub,
                }
                box[0] = dict(res)
                res.pop("_raw_text", None)
                return res
            finally:
                if sess is not None:
                    self._loopback.revoke_session(sess)
                else:
                    source.close()
                self._release_slot()
        except MediaProbeError as exc:
            box[1] = (exc.status, str(exc))
            raise
        except Exception as exc:
            box[1] = (500, f"{type(exc).__name__}: {exc}")
            raise
        finally:
            with self._sf_lock:
                self._inflight.pop(content_key, None)
            ev.set()

    def get_report(self, *, key: str, kind: str = "text", display_path: str = "") -> dict[str, Any]:
        rec = self.store.get_report(key, kind=kind)
        if rec is None:
            raise MediaProbeError("未找到对应的 MediaInfo 探测缓存，请重新探测", status=404)
        nm = display_path or rec.get("name") or ""
        return {
            "key": rec["key"],
            "kind": rec["kind"],
            "version": rec["version"],
            "content": _fill_display_name(rec["content"], nm),
        }


__all__ = ["MediaProbeError", "MediaProbeService"]
