# -*- coding: utf-8 -*-
"""
Google Drive API v3 纯标准库只读客户端（GDriveClient）：
  - 全部流量严格经由 ProxiedPool（按单盘 ProxySpec 隔离，零环境变量污染）；
  - 单盘令牌桶限速（默认 5 次/秒）+ 401 自动刷新 + 429/403/5xx 指数退避重试；
  - 完整支持 My Drive、Shared Drives（团队盘）、Shared with me、Starred、按文件夹 ID / URL 直达；
  - read_range 硬性校验 HTTP 206 + Content-Range 精确匹配 + <= 2 MiB 硬上限，收到 HTTP 200 整文件立即掐断。
"""

from __future__ import annotations

import json
import random
import re
import threading
import time
import urllib.parse
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any, Optional

from ..net.pool import DEFAULT_GOOGLE_ALLOWED_HOSTS, ProxiedPool, StreamResponse
from ..net.proxy import ProxyError, ProxySpec
from .auth import GDriveAuthError, OAuthTokenManager

DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
DRIVE_DRIVES_URL = "https://www.googleapis.com/drive/v3/drives"
DRIVE_ABOUT_URL = "https://www.googleapis.com/drive/v3/about"

FOLDER_MIME = "application/vnd.google-apps.folder"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
GOOGLE_APP_MIME_PREFIX = "application/vnd.google-apps."
MAX_RANGE_BYTES = 2 * 1024 * 1024

_LIST_FIELDS = (
    "nextPageToken,"
    "files(id,name,mimeType,size,sha1Checksum,md5Checksum,modifiedTime,parents,driveId,shortcutDetails,trashed)"
)
_LIST_FIELDS_WITH_THUMBS = (
    "nextPageToken,"
    "files(id,name,mimeType,size,sha1Checksum,md5Checksum,modifiedTime,parents,driveId,shortcutDetails,trashed,thumbnailLink)"
)
_FILE_FIELDS = "id,name,mimeType,size,sha1Checksum,md5Checksum,modifiedTime,parents,driveId,shortcutDetails,trashed"
_THUMB_LINK_HOST_RE = re.compile(r"^lh\d+\.googleusercontent\.com$", re.ASCII)
_THUMB_SIZE_SUFFIX_RE = re.compile(r"=s\d+$")
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.I)
_GD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_GD_FOLDER_URL_RE = re.compile(r"/folders/([A-Za-z0-9_-]{4,128})")
_GD_FILE_URL_RE = re.compile(r"/file/d/([A-Za-z0-9_-]{4,128})")
_RETRYABLE_403_REASONS = frozenset(
    {"rateLimitExceeded", "userRateLimitExceeded", "sharingRateLimitExceeded", "backendError"}
)


class GDriveApiError(RuntimeError):
    """Google Drive REST API 调用失败。"""

    def __init__(
        self,
        msg: str,
        *,
        status_code: int = 0,
        reason: str = "",
        retryable: bool = False,
        stage: str = "api",
    ):
        super().__init__(msg)
        self.status_code = int(status_code)
        self.reason = str(reason or "")
        self.retryable = bool(retryable)
        self.stage = str(stage or "api")


class RangeGuardError(GDriveApiError):
    """Range 区间读取触发安全守卫（例如服务端返回 HTTP 200 整文件或区间不匹配）。"""

    def __init__(self, msg: str, *, status_code: int = 0):
        super().__init__(msg, status_code=status_code, reason="range_guard", retryable=False, stage="api")


class _TokenBucket:
    """线程安全单盘令牌桶限速器。"""

    def __init__(self, rate: float = 5.0):
        self._rate = max(0.5, min(25.0, float(rate)))
        self._capacity = max(1.0, min(10.0, self._rate))
        self._tokens = self._capacity
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def wait(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = max(0.0, now - self._last)
                self._last = now
                self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                need = (1.0 - self._tokens) / self._rate
            time.sleep(min(0.5, max(0.01, need)))


def extract_gd_folder_id(raw: str) -> str:
    """从纯 ID、root 或 Google Drive 网页链接中安全提取文件夹/文件 ID。"""
    s = str(raw or "").strip()
    if not s:
        return "root"
    if s in ("root", "__shared_with_me__", "__starred__"):
        return s
    if "://" in s or "drive.google.com" in s:
        m = _GD_FOLDER_URL_RE.search(s) or _GD_FILE_URL_RE.search(s)
        if m:
            s = m.group(1)
        else:
            parsed = urllib.parse.urlsplit(s if "://" in s else f"https://{s}")
            qs = urllib.parse.parse_qs(parsed.query)
            if qs.get("id"):
                s = qs["id"][0].strip()
    if not _GD_ID_RE.match(s):
        raise GDriveApiError(f"非法的 Google Drive ID 或链接: {raw!r}", status_code=400)
    return s


def _parse_rfc3339(ts_str: str) -> int:
    s = str(ts_str or "").strip()
    if not s:
        return 0
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return int(datetime.fromisoformat(s).astimezone(timezone.utc).timestamp())
    except Exception:
        return 0


def normalize_gd_item(raw: Mapping[str, Any]) -> dict[str, Any]:
    """将 Google Drive v3 File 资源规范化为面板与秒传引擎统一结构。"""
    fid = str(raw.get("id") or "").strip()
    name = str(raw.get("name") or "").strip()
    mime = str(raw.get("mimeType") or "").strip()
    is_dir = mime == FOLDER_MIME
    is_shortcut = mime == SHORTCUT_MIME
    is_native_doc = (not is_dir) and (not is_shortcut) and mime.startswith(GOOGLE_APP_MIME_PREFIX)
    try:
        size = max(0, int(raw.get("size") or 0))
    except (TypeError, ValueError):
        size = 0
    sha1 = str(raw.get("sha1Checksum") or "").strip().upper()
    if len(sha1) != 40:
        sha1 = ""
    md5 = str(raw.get("md5Checksum") or "").strip().upper()
    mtime = _parse_rfc3339(str(raw.get("modifiedTime") or ""))
    parents = [str(p) for p in (raw.get("parents") or []) if p]
    drive_id = str(raw.get("driveId") or "").strip()
    sc = raw.get("shortcutDetails") if isinstance(raw.get("shortcutDetails"), Mapping) else {}
    sc_target_id = str(sc.get("targetId") or "").strip()
    sc_target_mime = str(sc.get("targetMimeType") or "").strip()

    no_rapid_reason = ""
    if not is_dir:
        if is_native_doc:
            no_rapid_reason = "Google 原生文档"
        elif is_shortcut:
            no_rapid_reason = "快捷方式"
        elif size <= 0:
            no_rapid_reason = "空文件 (0 B)"
        elif not sha1:
            no_rapid_reason = "缺少 SHA-1"

    can_rapid = bool(not is_dir and not no_rapid_reason and len(sha1) == 40 and size > 0)
    return {
        "id": fid,
        "name": name,
        "is_dir": is_dir,
        "mime": mime,
        "size": size,
        "sha1": sha1,
        "md5": md5,
        "mtime": mtime,
        "parents": parents,
        "parent_id": parents[0] if parents else "",
        "drive_id": drive_id,
        "is_shortcut": is_shortcut,
        "shortcut_target_id": sc_target_id,
        "shortcut_target_mime": sc_target_mime,
        "is_native_doc": is_native_doc,
        "can_rapid": can_rapid,
        "no_rapid_reason": no_rapid_reason,
        "trashed": bool(raw.get("trashed")),
    }


def validate_gd_thumb_url(url: str) -> str:
    """校验 Google Drive 缩略图链接仅允许 HTTPS 443 且主机严格匹配 lh<N>.googleusercontent.com，并统一尺寸为 =s400。"""
    s = str(url or "").strip()
    if not s:
        raise GDriveApiError("缩略图链接为空", status_code=400)
    parsed = urllib.parse.urlsplit(s)
    if parsed.scheme.lower() != "https":
        raise GDriveApiError(f"非法缩略图协议: {parsed.scheme!r}", status_code=400)
    if parsed.username or parsed.password:
        raise GDriveApiError("缩略图链接不允许包含认证凭据", status_code=400)
    host = (parsed.hostname or "").strip().lower()
    if not host or not _THUMB_LINK_HOST_RE.match(host):
        raise GDriveApiError(f"缩略图域名不在允许范围: {host!r}", status_code=400)
    if parsed.port not in (None, 443):
        raise GDriveApiError(f"缩略图端口不受支持: {parsed.port}", status_code=400)
    return _THUMB_SIZE_SUFFIX_RE.sub("=s400", s)


def _extract_raw_thumb_entry(raw: Mapping[str, Any]) -> tuple[str, int]:
    mime = str(raw.get("mimeType") or "").strip()
    mtime = _parse_rfc3339(str(raw.get("modifiedTime") or ""))
    if mime == FOLDER_MIME or mime == SHORTCUT_MIME or mime.startswith(GOOGLE_APP_MIME_PREFIX):
        return "", mtime
    link = str(raw.get("thumbnailLink") or "").strip()
    if not link:
        return "", mtime
    try:
        return validate_gd_thumb_url(link), mtime
    except GDriveApiError:
        return "", mtime


def _parse_google_api_error(body: bytes, status: int) -> tuple[str, str]:
    reason = ""
    msg = ""
    try:
        obj = json.loads(body.decode("utf-8", errors="replace"))
        err = obj.get("error") if isinstance(obj, Mapping) else None
        if isinstance(err, Mapping):
            msg = str(err.get("message") or "").strip()
            errs = err.get("errors")
            if isinstance(errs, list) and errs and isinstance(errs[0], Mapping):
                reason = str(errs[0].get("reason") or "").strip()
    except Exception:
        pass
    if not msg:
        msg = f"Google Drive API HTTP {status}"
    return reason, msg


class GDriveClient:
    """单盘 Google Drive v3 客户端（隔离代理池 + 单盘限速 + 401/429 自动恢复）。"""

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        proxy: ProxySpec,
        rate: float = 5.0,
        timeout: float = 25.0,
        on_refresh_token_rotated: Optional[Callable[[str], None]] = None,
        on_auth_expired: Optional[Callable[[str], None]] = None,
    ):
        self.proxy = proxy.validate()
        self.pool = ProxiedPool(self.proxy, allowed_hosts=DEFAULT_GOOGLE_ALLOWED_HOSTS, timeout=timeout)
        self.auth = OAuthTokenManager(
            client_id=client_id,
            client_secret=client_secret,
            refresh_token=refresh_token,
            pool=self.pool,
            on_refresh_token_rotated=on_refresh_token_rotated,
            on_auth_expired=on_auth_expired,
        )
        self._bucket = _TokenBucket(rate=rate)
        self._timeout = float(timeout)

    def close(self) -> None:
        self.pool.close()

    def _api_json(
        self,
        method: str,
        url: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
        headers: Optional[Mapping[str, str]] = None,
        body: Optional[bytes] = None,
        retry_max: int = 6,
        timeout: Optional[float] = None,
        fresh_conn: bool = False,
        timing_sink: Optional[dict[str, float]] = None,
    ) -> dict[str, Any]:
        full_url = url
        if params:
            q = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None and v != ""})
            if q:
                full_url = f"{url}?{q}"

        refreshed_once = False
        for attempt in range(max(1, int(retry_max))):
            tok = self.auth.get_token(force_refresh=False, fresh_conn=(fresh_conn and attempt == 0), timing_sink=timing_sink)
            self._bucket.wait()
            t0 = time.monotonic()
            req_hdrs = {"Authorization": f"Bearer {tok}", "Accept": "application/json"}
            if headers:
                req_hdrs.update(headers)
            req_kwargs: dict[str, Any] = {
                "headers": req_hdrs,
                "timeout": timeout or self._timeout,
                "follow_redirects": True,
            }
            if body is not None:
                req_kwargs["body"] = body
            resp = self.pool.request(method, full_url, **req_kwargs)
            api_ms = round((time.monotonic() - t0) * 1000.0, 1)
            if timing_sink is not None:
                timing_sink["api_ms"] = api_ms

            if resp.status in (200, 201, 204):
                if resp.status == 204 or not resp.body:
                    return {}
                try:
                    data = json.loads(resp.body.decode("utf-8"))
                    return data if isinstance(data, dict) else {}
                except Exception as exc:
                    raise GDriveApiError("Google Drive API 返回非 JSON 数据", status_code=resp.status) from exc

            if resp.status == 401 and not refreshed_once:
                refreshed_once = True
                self.auth.get_token(force_refresh=True, timing_sink=timing_sink)
                continue

            reason, msg = _parse_google_api_error(resp.body, resp.status)
            retryable = (
                resp.status in (429, 500, 502, 503, 504)
                or (resp.status == 403 and reason in _RETRYABLE_403_REASONS)
            )
            if retryable and attempt + 1 < max(1, int(retry_max)):
                ra = resp.headers.get("retry-after", "").strip()
                delay = 0.0
                if ra.isdigit():
                    delay = min(30.0, float(int(ra)))
                else:
                    delay = min(30.0, 0.8 * (2 ** attempt)) + random.uniform(0.05, 0.55)
                time.sleep(delay)
                continue

            raise GDriveApiError(
                f"{msg} ({reason})" if reason else msg,
                status_code=resp.status,
                reason=reason,
                retryable=retryable,
            )

        raise GDriveApiError("Google Drive API 重试次数耗尽", status_code=503, retryable=True)

    def about(
        self,
        *,
        fresh_conn: bool = False,
        timing_sink: Optional[dict[str, float]] = None,
    ) -> dict[str, Any]:
        data = self._api_json(
            "GET",
            DRIVE_ABOUT_URL,
            params={"fields": "user(emailAddress,displayName),storageQuota(limit,usage,usageInDrive,usageInDriveTrash)"},
            retry_max=2,
            fresh_conn=fresh_conn,
            timing_sink=timing_sink,
        )
        user = data.get("user") if isinstance(data.get("user"), Mapping) else {}
        sq = data.get("storageQuota") if isinstance(data.get("storageQuota"), Mapping) else {}

        def _int_or_zero(v: Any) -> int:
            try:
                return max(0, int(v))
            except (TypeError, ValueError):
                return 0

        return {
            "email": str(user.get("emailAddress") or "").strip(),
            "display_name": str(user.get("displayName") or "").strip(),
            "quota": {
                "used": _int_or_zero(sq.get("usage")),
                "limit": _int_or_zero(sq.get("limit")),
                "used_in_drive": _int_or_zero(sq.get("usageInDrive")),
                "used_in_trash": _int_or_zero(sq.get("usageInDriveTrash")),
            },
        }

    def list_shared_drives(self, *, page_token: str = "", page_size: int = 100) -> dict[str, Any]:
        ps = max(1, min(100, int(page_size or 100)))
        data = self._api_json(
            "GET",
            DRIVE_DRIVES_URL,
            params={
                "pageSize": ps,
                "pageToken": str(page_token or "").strip() or None,
                "fields": "nextPageToken,drives(id,name,createdTime)",
            },
        )
        drives = []
        for d in (data.get("drives") or []):
            if not isinstance(d, Mapping):
                continue
            did = str(d.get("id") or "").strip()
            if did:
                drives.append(
                    {
                        "id": did,
                        "name": str(d.get("name") or did).strip(),
                        "created_time": _parse_rfc3339(str(d.get("createdTime") or "")),
                    }
                )
        return {
            "drives": drives,
            "next_page_token": str(data.get("nextPageToken") or "").strip(),
        }

    def get_drive_meta(self, drive_id: str) -> dict[str, Any]:
        did = extract_gd_folder_id(drive_id)
        data = self._api_json(
            "GET",
            f"{DRIVE_DRIVES_URL}/{urllib.parse.quote(did, safe='')}",
            params={"fields": "id,name,createdTime"},
            retry_max=3,
        )
        return {"id": str(data.get("id") or did), "name": str(data.get("name") or did)}

    def get_file(self, file_id: str) -> dict[str, Any]:
        fid = extract_gd_folder_id(file_id)
        data = self._api_json(
            "GET",
            f"{DRIVE_FILES_URL}/{urllib.parse.quote(fid, safe='')}",
            params={"supportsAllDrives": "true", "fields": _FILE_FIELDS},
            retry_max=4,
        )
        return normalize_gd_item(data)

    def list_folder(
        self,
        folder_id: str = "root",
        *,
        drive_id: str = "",
        corpus_kind: str = "my_drive",
        page_token: str = "",
        page_size: int = 100,
        order_by: str = "folder,name_natural",
        with_thumbs: bool = False,
    ) -> dict[str, Any]:
        ps = max(1, min(1000, int(page_size or 100)))
        fid = extract_gd_folder_id(folder_id)
        params: dict[str, Any] = {
            "pageSize": ps,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "fields": _LIST_FIELDS_WITH_THUMBS if with_thumbs else _LIST_FIELDS,
        }
        if page_token:
            params["pageToken"] = str(page_token).strip()
        if order_by:
            params["orderBy"] = str(order_by).strip()

        ck = str(corpus_kind or "my_drive").strip()
        if ck == "shared_with_me" and fid in ("root", "__shared_with_me__"):
            params["q"] = "sharedWithMe = true and trashed = false"
        elif ck == "starred" and fid in ("root", "__starred__"):
            params["q"] = "starred = true and trashed = false"
        else:
            safe_fid = fid.replace("'", "")
            params["q"] = f"'{safe_fid}' in parents and trashed = false"
            if ck == "shared_drive" and drive_id:
                params["corpora"] = "drive"
                params["driveId"] = extract_gd_folder_id(drive_id)

        data = self._api_json("GET", DRIVE_FILES_URL, params=params)
        raw_files = [it for it in (data.get("files") or []) if isinstance(it, Mapping)]
        items = [normalize_gd_item(it) for it in raw_files]
        out: dict[str, Any] = {
            "items": items,
            "next_page_token": str(data.get("nextPageToken") or "").strip(),
        }
        if with_thumbs:
            thumbs: dict[str, tuple[str, int]] = {}
            for raw_it in raw_files:
                it_id = str(raw_it.get("id") or "").strip()
                if not it_id:
                    continue
                mime = str(raw_it.get("mimeType") or "").strip()
                if mime.startswith(("image/", "video/")) or raw_it.get("thumbnailLink"):
                    thumbs[it_id] = _extract_raw_thumb_entry(raw_it)
            out["thumbs"] = thumbs
        return out

    def list_thumb_links(
        self,
        parent_id: str,
        *,
        drive_id: str = "",
        max_pages: int = 5,
    ) -> dict[str, tuple[str, int]]:
        """按父目录批量拉取图片/视频的 thumbnailLink 与 modifiedTime（最多 5 页 × 1000 项）。"""
        pid = extract_gd_folder_id(parent_id)
        if pid in ("__shared_with_me__", "__starred__"):
            return {}
        safe_pid = pid.replace("'", "")
        base_params: dict[str, Any] = {
            "pageSize": 1000,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "q": f"'{safe_pid}' in parents and trashed = false and (mimeType contains 'image/' or mimeType contains 'video/')",
            "fields": "nextPageToken,files(id,mimeType,modifiedTime,thumbnailLink)",
        }
        if drive_id:
            base_params["corpora"] = "drive"
            base_params["driveId"] = extract_gd_folder_id(drive_id)

        thumbs: dict[str, tuple[str, int]] = {}
        ptok = ""
        for _ in range(max(1, int(max_pages))):
            params = dict(base_params)
            if ptok:
                params["pageToken"] = ptok
            data = self._api_json("GET", DRIVE_FILES_URL, params=params, retry_max=1)
            for raw_it in (data.get("files") or []):
                if not isinstance(raw_it, Mapping):
                    continue
                it_id = str(raw_it.get("id") or "").strip()
                if it_id:
                    thumbs[it_id] = _extract_raw_thumb_entry(raw_it)
            ptok = str(data.get("nextPageToken") or "").strip()
            if not ptok:
                break
        return thumbs

    def get_thumb_link(self, file_id: str) -> tuple[str, int]:
        """单文件查询 thumbnailLink 与 modifiedTime（仅在父目录未知或目录超大时兜底）。"""
        fid = extract_gd_folder_id(file_id)
        data = self._api_json(
            "GET",
            f"{DRIVE_FILES_URL}/{urllib.parse.quote(fid, safe='')}",
            params={"supportsAllDrives": "true", "fields": "id,mimeType,modifiedTime,thumbnailLink"},
            retry_max=1,
        )
        return _extract_raw_thumb_entry(data)

    def fetch_thumbnail(
        self,
        link: str,
        *,
        max_bytes: int = 1024 * 1024,
        timeout: float = 8.0,
    ) -> tuple[int, bytes]:
        """经由账号隔离 ProxiedPool 拉取 Google 缩略图字节（不占 Drive API 令牌桶，401 刷新一次）。"""
        clean_url = validate_gd_thumb_url(link)
        refreshed_once = False
        for _ in range(2):
            tok = self.auth.get_token(force_refresh=refreshed_once)
            resp = self.pool.request(
                "GET",
                clean_url,
                headers={"Authorization": f"Bearer {tok}", "Accept": "image/*"},
                timeout=timeout,
                follow_redirects=True,
                max_redirects=2,
                max_bytes=max_bytes,
            )
            if resp.status == 401 and not refreshed_once:
                refreshed_once = True
                continue
            if resp.status == 200:
                validate_gd_thumb_url(resp.url)
            return int(resp.status), resp.body
        return 401, b""

    def list_drive_flat_page(
        self,
        drive_id: str,
        *,
        page_token: str = "",
        page_size: int = 1000,
    ) -> dict[str, Any]:
        """
        rclone --fast-list 同款平铺拉取：单次请求拉回共享盘最多 1,000 条文件与目录（含 parents 与 SHA-1），
        不传 orderBy 以获得 Google Drive v3 最高服务端吞吐。
        """
        did = extract_gd_folder_id(drive_id)
        ps = max(1, min(1000, int(page_size or 1000)))
        params: dict[str, Any] = {
            "corpora": "drive",
            "driveId": did,
            "includeItemsFromAllDrives": "true",
            "supportsAllDrives": "true",
            "q": "trashed = false",
            "pageSize": ps,
            "fields": _LIST_FIELDS,
        }
        if page_token:
            params["pageToken"] = str(page_token).strip()
        data = self._api_json("GET", DRIVE_FILES_URL, params=params)
        items = [normalize_gd_item(it) for it in (data.get("files") or []) if isinstance(it, Mapping)]
        return {
            "items": items,
            "next_page_token": str(data.get("nextPageToken") or "").strip(),
        }

    def get_ancestors(
        self,
        folder_id: str,
        *,
        corpus_kind: str = "my_drive",
        drive_id: str = "",
        drive_name: str = "",
        max_depth: int = 24,
    ) -> list[dict[str, str]]:
        """向上追溯父目录链，构造面包屑数组 [{id, name}, ...]。"""
        ck = str(corpus_kind or "my_drive").strip()
        if ck == "shared_with_me" and folder_id in ("root", "__shared_with_me__"):
            return [{"id": "__shared_with_me__", "name": "与我共享"}]
        if ck == "starred" and folder_id in ("root", "__starred__"):
            return [{"id": "__starred__", "name": "已加星标"}]
        if ck == "my_drive" and folder_id == "root":
            return [{"id": "root", "name": "我的云端硬盘"}]
        if ck == "shared_drive" and drive_id and folder_id == drive_id:
            return [{"id": drive_id, "name": drive_name or "共享云端硬盘"}]

        chain: list[dict[str, str]] = []
        visited: set[str] = set()
        cur = str(folder_id)
        for _ in range(max(1, int(max_depth))):
            if not cur or cur in visited:
                break
            visited.add(cur)
            if cur == "root":
                chain.append({"id": "root", "name": "我的云端硬盘"})
                break
            if drive_id and cur == drive_id:
                chain.append({"id": drive_id, "name": drive_name or "共享云端硬盘"})
                break
            try:
                info = self.get_file(cur)
            except Exception:
                chain.append({"id": cur, "name": cur})
                break
            # 若没有父级且在 shared_drive 下，说明已达团队盘根
            if drive_id and info["id"] == drive_id:
                chain.append({"id": drive_id, "name": drive_name or info["name"] or "共享云端硬盘"})
                break
            chain.append({"id": info["id"] or cur, "name": info["name"] or cur})
            parents = info.get("parents") or []
            if not parents:
                if ck == "shared_with_me":
                    chain.append({"id": "__shared_with_me__", "name": "与我共享"})
                elif ck == "starred":
                    chain.append({"id": "__starred__", "name": "已加星标"})
                elif ck == "my_drive":
                    chain.append({"id": "root", "name": "我的云端硬盘"})
                break
            cur = str(parents[0])
        chain.reverse()
        return chain

    def read_range(
        self,
        file_id: str,
        start: int,
        end: int,
        *,
        timeout: float = 30.0,
    ) -> bytes:
        """
        严格区间读取 Google Drive 文件字节（专用于 115 秒传 status=7 二次校验）：
          - 闭区间 [start, end]，单次严格 <= 2 MiB；
          - 必须返回 HTTP 206 且 Content-Range 精确匹配 bytes start-end/...；
          - 若对端返回 HTTP 200 整文件或其他非 206，立即 abort() 断开 TCP 连接，绝不拉取整文件。
        """
        s = int(start)
        e = int(end)
        want = e - s + 1
        if s < 0 or e < s or want <= 0 or want > MAX_RANGE_BYTES:
            raise RangeGuardError(f"非法的 Range 校验区间: {s}-{e} (want={want}, 上限={MAX_RANGE_BYTES})")

        fid = extract_gd_folder_id(file_id)
        url = f"{DRIVE_FILES_URL}/{urllib.parse.quote(fid, safe='')}?alt=media&supportsAllDrives=true&acknowledgeAbuse=true"
        refreshed_once = False

        for attempt in range(4):
            tok = self.auth.get_token(force_refresh=False)
            self._bucket.wait()
            resp = self.pool.request(
                "GET",
                url,
                headers={
                    "Authorization": f"Bearer {tok}",
                    "Range": f"bytes={s}-{e}",
                    "Accept": "*/*",
                },
                timeout=timeout,
                follow_redirects=True,
                stream=True,
            )
            assert isinstance(resp, StreamResponse)
            try:
                if resp.status == 401 and not refreshed_once:
                    resp.abort()
                    refreshed_once = True
                    self.auth.get_token(force_refresh=True)
                    continue

                if resp.status == 206:
                    cr = str(resp.headers.get("content-range") or "").strip()
                    m = _CONTENT_RANGE_RE.match(cr)
                    if not m or int(m.group(1)) != s or int(m.group(2)) != e:
                        resp.abort()
                        raise RangeGuardError(
                            f"安全拦截：GD 返回 Content-Range ({cr!r}) 与请求 bytes={s}-{e} 不匹配，已断开连接",
                            status_code=206,
                        )
                    data = resp.read_exact(want, hard_cap=want)
                    if len(data) != want:
                        resp.abort()
                        raise RangeGuardError(
                            f"GD 区间读取字节不足: 期望 {want} 字节，实际仅读到 {len(data)} 字节",
                            status_code=206,
                        )
                    resp.close()
                    return data

                if resp.status == 200:
                    # 致命防线：服务端忽略 Range 返回整文件时立即掐断，0 字节读取
                    resp.abort()
                    raise RangeGuardError(
                        "安全拦截：Google Drive 返回 HTTP 200 整文件而非 206 区间，已立即断开连接",
                        status_code=200,
                    )

                # 其他错误状态仅读前 4 KiB 解析错误原因后立即释放
                err_body = resp.read_exact(4096, hard_cap=4096)
                resp.abort()
                reason, msg = _parse_google_api_error(err_body, resp.status)
                retryable = (
                    resp.status in (429, 500, 502, 503, 504)
                    or (resp.status == 403 and reason in _RETRYABLE_403_REASONS)
                )
                if retryable and attempt < 3:
                    delay = min(20.0, 0.8 * (2 ** attempt)) + random.uniform(0.05, 0.45)
                    time.sleep(delay)
                    continue
                if resp.status == 403 and reason in ("downloadQuotaExceeded", "cannotDownloadFile", "abuse"):
                    raise GDriveApiError(
                        f"GD 拒绝区间读取 ({reason}): {msg}",
                        status_code=403,
                        reason=reason,
                        retryable=False,
                    )
                raise GDriveApiError(
                    f"GD 区间读取失败 (HTTP {resp.status} {reason}): {msg}".strip(),
                    status_code=resp.status,
                    reason=reason,
                    retryable=retryable,
                )
            except (RangeGuardError, GDriveApiError, GDriveAuthError, ProxyError):
                resp.abort()
                raise
            except Exception as exc:
                resp.abort()
                raise GDriveApiError(f"GD 区间读取异常: {exc}", status_code=0, retryable=True) from exc

        raise GDriveApiError("GD 区间读取重试次数耗尽", status_code=503, retryable=True)

    def open_stream(
        self,
        file_id: str,
        *,
        offset: int = 0,
        expected_size: int = 0,
        timeout: float = 60.0,
    ) -> StreamResponse:
        """
        持续流式下载 Google Drive 大文件（单文件仅耗 1 次 GD API 请求，断线按分片边界 offset 续读）：
          - 独立于 read_range()，绝不放宽 read_range 的 2 MiB 硬守卫；
          - offset == 0 时接受 HTTP 200 并校验 Content-Length（如有）；
          - offset > 0 时携带 Range: bytes={offset}- 并强制校验 HTTP 206 及 Content-Range 起点精确匹配。
        """
        off = max(0, int(offset or 0))
        exp_sz = max(0, int(expected_size or 0))
        fid = extract_gd_folder_id(file_id)
        url = f"{DRIVE_FILES_URL}/{urllib.parse.quote(fid, safe='')}?alt=media&supportsAllDrives=true&acknowledgeAbuse=true"
        refreshed_once = False

        for attempt in range(5):
            tok = self.auth.get_token(force_refresh=False)
            self._bucket.wait()
            hdrs = {
                "Authorization": f"Bearer {tok}",
                "Accept": "*/*",
                "Accept-Encoding": "identity",
            }
            if off > 0:
                hdrs["Range"] = f"bytes={off}-"
            resp = self.pool.request(
                "GET",
                url,
                headers=hdrs,
                timeout=timeout,
                follow_redirects=True,
                stream=True,
            )
            assert isinstance(resp, StreamResponse)
            try:
                if resp.status == 401 and not refreshed_once:
                    resp.abort()
                    refreshed_once = True
                    self.auth.get_token(force_refresh=True)
                    continue

                if off == 0 and resp.status == 200:
                    cl_s = str(resp.headers.get("content-length") or "").strip()
                    if exp_sz > 0 and cl_s.isdigit() and int(cl_s) != exp_sz:
                        resp.abort()
                        raise GDriveApiError(
                            f"GD 下载流大小不匹配: 期望 {exp_sz} 字节，响应 Content-Length={cl_s}",
                            status_code=200,
                            retryable=True,
                        )
                    return resp

                if off > 0 and resp.status == 206:
                    cr = str(resp.headers.get("content-range") or "").strip()
                    m = _CONTENT_RANGE_RE.match(cr)
                    if not m or int(m.group(1)) != off:
                        resp.abort()
                        raise GDriveApiError(
                            f"GD 续传流 Content-Range ({cr!r}) 起点与请求 offset={off} 不匹配",
                            status_code=206,
                            retryable=True,
                        )
                    return resp

                err_body = resp.read_exact(4096, hard_cap=4096)
                resp.abort()
                reason, msg = _parse_google_api_error(err_body, resp.status)
                retryable = (
                    resp.status in (429, 500, 502, 503, 504)
                    or (resp.status == 403 and reason in _RETRYABLE_403_REASONS)
                )
                if retryable and attempt < 4:
                    delay = min(25.0, 1.0 * (2 ** attempt)) + random.uniform(0.1, 0.5)
                    time.sleep(delay)
                    continue
                raise GDriveApiError(
                    f"GD 流式下载失败 (HTTP {resp.status} {reason}): {msg}".strip(),
                    status_code=resp.status,
                    reason=reason,
                    retryable=retryable,
                )
            except (GDriveApiError, GDriveAuthError, ProxyError):
                resp.abort()
                raise
            except Exception as exc:
                resp.abort()
                raise GDriveApiError(f"GD 流式下载异常: {exc}", status_code=0, retryable=True) from exc

        raise GDriveApiError("GD 流式下载重试次数耗尽", status_code=503, retryable=True)


__all__ = [
    "DRIVE_FILES_URL",
    "DRIVE_DRIVES_URL",
    "DRIVE_ABOUT_URL",
    "FOLDER_MIME",
    "SHORTCUT_MIME",
    "GOOGLE_APP_MIME_PREFIX",
    "MAX_RANGE_BYTES",
    "GDriveApiError",
    "RangeGuardError",
    "GDriveClient",
    "extract_gd_folder_id",
    "normalize_gd_item",
    "validate_gd_thumb_url",
]
