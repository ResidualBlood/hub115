# -*- coding: utf-8 -*-
"""
Emby 协议适配层：
  - 多位置提取 Emby Token（X-Emby-Token / X-MediaBrowser-Token / X-Emby-Authorization / Authorization / URL api_key）；
  - Token -> Emby UserId/Name 解析（内存缓存，不存明文 Token）；
  - 匹配 hub115 STRM 路径并改写 PlaybackInfo（兼容 Infuse / SenPlayer / VidHub / Emby 全端 / 外置播放器 / Web）；
  - 当客户端（如 Kodi）跳过 PlaybackInfo 直拉流时，自动向 Emby 反查 Items/{id} 补齐 MediaSource。
"""

from __future__ import annotations

import base64
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from pathlib import Path
from typing import Any, Mapping, Optional

from ..core.config import HubConfig
from ..core.contracts import MasterFileRef, ParsedStrmPath
from ..core.db import connect, lookup_master_for_gateway
from ..core.naming import parse_strm_request_path
from ..vault import Vault

_AUTH_TOKEN_RE = re.compile(r'Token\s*=\s*"([^"]+)"', re.I)
_AUTH_USER_RE = re.compile(r'UserId\s*=\s*"([^"]+)"', re.I)
_GUID_RE = re.compile(
    r"^(?:[0-9a-fA-F]{32}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
)
_PATH_USER_RE = re.compile(r"^(?:/emby)?/Users/([0-9a-fA-F-]{32,36})(?:/|$)", re.I)


def is_valid_emby_guid(value: str) -> bool:
    return bool(_GUID_RE.match(str(value or "").strip()))


def _norm_guid(value: str) -> str:
    return str(value or "").strip().lower().replace("-", "")

_EXT_MIME: dict[str, str] = {
    ".mkv": "video/x-matroska",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".ts": "video/mp2t",
    ".m2ts": "video/mp2t",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".flv": "video/x-flv",
    ".wmv": "video/x-ms-wmv",
    ".mpg": "video/mpeg",
    ".mpeg": "video/mpeg",
    ".iso": "application/octet-stream",
}


def guess_video_mime(filename: str) -> str:
    ext = Path(str(filename or "")).suffix.lower()
    return _EXT_MIME.get(ext, "application/octet-stream")


def extract_emby_token(headers: Mapping[str, str], query_params: Mapping[str, list[str]]) -> str:
    """兼容所有 Emby 客户端与外置播放器的 Token 提取。"""
    for hkey in ("x-emby-token", "x-mediabrowser-token"):
        for k, v in headers.items():
            if k.lower() == hkey and str(v or "").strip():
                return str(v).strip()
    for hkey in ("x-emby-authorization", "authorization"):
        for k, v in headers.items():
            if k.lower() == hkey and v:
                m = _AUTH_TOKEN_RE.search(str(v))
                if m and m.group(1).strip():
                    return m.group(1).strip()
    for qk in ("api_key", "X-Emby-Token", "x-emby-token", "Token", "token"):
        vals = query_params.get(qk)
        if vals and str(vals[0] or "").strip():
            return str(vals[0]).strip()
    # 忽略大小写再扫一次 query
    for k, vals in query_params.items():
        if k.lower() in ("api_key", "x-emby-token") and vals and str(vals[0] or "").strip():
            return str(vals[0]).strip()
    return ""


def extract_auth_user_hint(
    headers: Mapping[str, str],
    query_params: Mapping[str, list[str]],
    path: str = "",
) -> str:
    if path:
        mp = _PATH_USER_RE.match(path)
        if mp and is_valid_emby_guid(mp.group(1)):
            return mp.group(1)
    for hkey in ("x-emby-authorization", "authorization"):
        for k, v in headers.items():
            if k.lower() == hkey and v:
                m = _AUTH_USER_RE.search(str(v))
                if m and is_valid_emby_guid(m.group(1)):
                    return m.group(1).strip()
    for k, vals in query_params.items():
        if k.lower() == "userid" and vals and is_valid_emby_guid(vals[0]):
            return str(vals[0]).strip()
    return ""


class _NonHubSentinel:
    pass


NON_HUB_SOURCE = _NonHubSentinel()


class EmbyBridge:
    def __init__(self, cfg: HubConfig, vault: Vault):
        self.cfg = cfg
        self.vault = vault
        self._lock = threading.Lock()
        # hmac(token) -> (user_id, user_name, expires_mono)
        self._token_cache: OrderedDict[str, tuple[str, str, float]] = OrderedDict()
        # hmac(token) -> user_id（从常规 Emby 请求被动采集，0 额外 API 开销）
        self._token_uid_hints: OrderedDict[str, str] = OrderedDict()
        # (item_id, ms_id) -> (MasterFileRef | NON_HUB_SOURCE, expires_mono)
        self._source_cache: OrderedDict[tuple[str, str], tuple[Any, float]] = OrderedDict()
        # 已知多版本 item_id -> expires_mono（避免 Path-only 补查回写默认键）
        self._multi_source_items: OrderedDict[str, float] = OrderedDict()

    @property
    def emby_url(self) -> str:
        return (self.cfg.proxy.emby_url or self.cfg.emby.url or "http://127.0.0.1:8096").rstrip("/")

    @property
    def emby_api_key(self) -> str:
        return self.cfg.proxy.emby_api_key or self.cfg.emby.api_key or ""

    def _match_prefixes(self) -> tuple[str, ...]:
        s = {
            self.cfg.base_url.rstrip("/"),
            f"http://127.0.0.1:{self.cfg.gateway.port}",
            f"http://localhost:{self.cfg.gateway.port}",
        }
        for u in self.cfg.proxy.match_base_urls:
            if u:
                s.add(u.rstrip("/"))
        return tuple(p for p in s if p)

    def match_hub115_path(self, raw_path: str) -> Optional[ParsedStrmPath]:
        """判断 Emby MediaSource.Path 是否指向本 hub115 的无路径 SHA-1 URL（兼容 URL 直出与本地 .strm 路径）。"""
        s = str(raw_path or "").strip()
        if not s:
            return None
        # 若 Emby 返回的是本地 .strm 路径（如 /mnt/strm/hot/...strm），读首行内容再按 URL 规则匹配
        if s.lower().endswith(".strm") and not s.startswith(("http://", "https://")):
            try:
                p = Path(s)
                if p.is_file() and p.stat().st_size <= 4096:
                    s = p.read_text(encoding="utf-8", errors="ignore").splitlines()[0].strip()
            except Exception:
                return None
        for prefix in self._match_prefixes():
            if s.startswith(prefix + "/d/"):
                return parse_strm_request_path(s[len(prefix) :])
        if s.startswith(("http://", "https://")) and "/d/" in s:
            u = urllib.parse.urlsplit(s)
            if u.path.startswith("/d/"):
                parsed = parse_strm_request_path(u.path)
                if parsed is not None:
                    return parsed
        return None

    # ---------------------------------------------------------------- Emby HTTP 工具
    def _emby_json(
        self,
        path: str,
        *,
        method: str = "GET",
        token: str = "",
        body: Optional[dict[str, Any]] = None,
        extra_headers: Optional[dict[str, str]] = None,
        timeout: float = 10.0,
    ) -> Any:
        url = self.emby_url + "/" + path.lstrip("/")
        hdrs: dict[str, str] = {"Accept": "application/json", "Accept-Encoding": "identity"}
        if token:
            hdrs["X-Emby-Token"] = token
        elif self.emby_api_key:
            hdrs["X-Emby-Token"] = self.emby_api_key
        if extra_headers:
            hdrs.update(extra_headers)
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return json.loads(raw.decode("utf-8")) if raw else {}

    def authenticate_by_name(self, username: str, password: str) -> tuple[str, str, str]:
        """调用本地 Emby /emby/Users/AuthenticateByName 校验已有账号密码，返回 (user_id, user_name, access_token)。"""
        auth_hdr = 'MediaBrowser Client="hub115", Device="Portal", DeviceId="hub115-portal", Version="2.0"'
        try:
            data = self._emby_json(
                "/emby/Users/AuthenticateByName",
                method="POST",
                body={"Username": str(username), "Pw": str(password)},
                extra_headers={"X-Emby-Authorization": auth_hdr},
            )
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise PermissionError("Emby 用户名或密码错误") from exc
            raise RuntimeError(f"Emby 登录接口返回 HTTP {exc.code}") from exc
        user = data.get("User") or {}
        uid = str(user.get("Id") or "").strip()
        uname = str(user.get("Name") or username).strip()
        tok = str(data.get("AccessToken") or "").strip()
        if not uid or not tok:
            raise RuntimeError("Emby 登录响应缺少 User.Id 或 AccessToken")
        self.cache_token_user(tok, uid, uname)
        return uid, uname, tok

    def list_emby_users(self) -> list[dict[str, Any]]:
        """拉取 Emby 已有用户列表（需配置 emby_api_key，供管理面板一键同步）。"""
        if not self.emby_api_key:
            raise RuntimeError("请先在「系统设置」配置 Emby API Key 后再同步用户")
        data = self._emby_json("/emby/Users", method="GET")
        out: list[dict[str, Any]] = []
        if isinstance(data, list):
            for u in data:
                if not isinstance(u, dict):
                    continue
                uid = str(u.get("Id") or "").strip()
                nm = str(u.get("Name") or "").strip()
                pol = u.get("Policy") or {}
                if uid:
                    out.append(
                        {
                            "id": uid,
                            "name": nm,
                            "is_admin": bool(pol.get("IsAdministrator")),
                            "is_disabled": bool(pol.get("IsDisabled")),
                            "last_activity": str(u.get("LastActivityDate") or ""),
                            "primary_image_tag": str(u.get("PrimaryImageTag") or ""),
                        }
                    )
        return out

    def get_user_avatar(self, emby_user_id: str, *, max_width: int = 160) -> Optional[tuple[bytes, str]]:
        """从本地 Emby 拉取用户头像，返回 (bytes, content_type)；用户未设置头像返回 None。"""
        uid = str(emby_user_id or "").strip()
        if not is_valid_emby_guid(uid):
            return None
        url = f"{self.emby_url}/emby/Users/{urllib.parse.quote(uid)}/Images/Primary?maxWidth={int(max_width)}&quality=90"
        hdrs: dict[str, str] = {"Accept-Encoding": "identity"}
        if self.emby_api_key:
            hdrs["X-Emby-Token"] = self.emby_api_key
        req = urllib.request.Request(url, headers=hdrs, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                data = resp.read(2 * 1024 * 1024)
                ctype = resp.headers.get("Content-Type") or "image/jpeg"
                return (data, ctype) if data else None
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 204):
                return None
            return None
        except Exception:
            return None

    def upload_user_avatar(self, emby_user_id: str, image_bytes: bytes, content_type: str) -> None:
        """上传新头像直接写回 Emby（POST /emby/Users/{Id}/Images/Primary，Emby 协议要求 body 为 Base64 编码）。"""
        uid = str(emby_user_id or "").strip()
        if not is_valid_emby_guid(uid):
            raise ValueError("无效的 Emby 用户 ID")
        if not self.emby_api_key:
            raise RuntimeError("请先在「系统设置」配置 Emby API Key 后再修改头像")
        if not image_bytes or len(image_bytes) > 2 * 1024 * 1024:
            raise ValueError("头像图片不能为空且不能超过 2 MB")
        ctype = str(content_type or "image/jpeg").split(";", 1)[0].strip().lower()
        if ctype not in ("image/jpeg", "image/jpg", "image/png", "image/webp", "image/gif"):
            raise ValueError(f"不支持的图片格式: {ctype}（请上传 JPG / PNG / WebP / GIF）")
        if ctype == "image/jpg":
            ctype = "image/jpeg"
        b64_body = base64.b64encode(image_bytes)
        url = f"{self.emby_url}/emby/Users/{urllib.parse.quote(uid)}/Images/Primary"
        req = urllib.request.Request(
            url,
            data=b64_body,
            headers={
                "Content-Type": ctype,
                "X-Emby-Token": self.emby_api_key,
                "Content-Length": str(len(b64_body)),
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                resp.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(512).decode("utf-8", "replace")
            except Exception:
                pass
            raise RuntimeError(f"Emby 更新头像失败 (HTTP {exc.code}): {detail or exc.reason}") from exc

    def delete_user_avatar(self, emby_user_id: str) -> None:
        """删除 Emby 用户头像以恢复默认头像。"""
        uid = str(emby_user_id or "").strip()
        if not is_valid_emby_guid(uid):
            raise ValueError("无效的 Emby 用户 ID")
        if not self.emby_api_key:
            raise RuntimeError("请先在「系统设置」配置 Emby API Key 后再修改头像")
        url = f"{self.emby_url}/emby/Users/{urllib.parse.quote(uid)}/Images/Primary"
        req = urllib.request.Request(url, headers={"X-Emby-Token": self.emby_api_key}, method="DELETE")
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return
            raise RuntimeError(f"Emby 删除头像失败 (HTTP {exc.code})") from exc

    def create_emby_user(
        self,
        name: str,
        *,
        password: str = "",
        copy_from_user_id: str = "",
    ) -> dict[str, Any]:
        """
        在本地 Emby 创建新用户；若指定 copy_from_user_id，则完整继承模板用户的
        媒体库访问权限、Policy 与 Configuration（自动清除管理员与禁用标记以防误赋权）。
        """
        uname = str(name or "").strip()
        if not uname:
            raise ValueError("用户名不能为空")
        if not self.emby_api_key:
            raise RuntimeError("请先在「系统设置」配置 Emby API Key 后再创建用户")

        tpl_id = str(copy_from_user_id or "").strip()
        if tpl_id and not is_valid_emby_guid(tpl_id):
            raise ValueError("无效的模板用户 ID")

        create_body: dict[str, Any] = {"Name": uname}
        if tpl_id:
            create_body["CopyFromUserId"] = tpl_id
            create_body["UserCopyOptions"] = ["UserPolicy", "UserConfiguration"]
        try:
            created = self._emby_json("/emby/Users/New", method="POST", body=create_body, timeout=15.0)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(512).decode("utf-8", "replace")
            except Exception:
                pass
            raise RuntimeError(f"Emby 创建用户失败 (HTTP {exc.code}): {detail or exc.reason}") from exc

        new_id = str((created or {}).get("Id") or "").strip()
        new_name = str((created or {}).get("Name") or uname).strip()
        if not new_id:
            raise RuntimeError("Emby 创建用户成功但未返回 User.Id")

        # 显式补同步模板的 Policy 与 Configuration，确保全版本 Emby 100% 精准继承且绝不误赋管理员权限
        inherited_from = ""
        if tpl_id:
            try:
                tpl = self._emby_json(f"/emby/Users/{urllib.parse.quote(tpl_id)}", method="GET", timeout=10.0)
                if isinstance(tpl, dict):
                    inherited_from = str(tpl.get("Name") or tpl_id)
                    pol = dict(tpl.get("Policy") or {})
                    if pol:
                        pol["IsAdministrator"] = False
                        pol["IsDisabled"] = False
                        self._emby_json(f"/emby/Users/{urllib.parse.quote(new_id)}/Policy", method="POST", body=pol, timeout=10.0)
                    cfg_obj = dict(tpl.get("Configuration") or {})
                    if cfg_obj:
                        self._emby_json(f"/emby/Users/{urllib.parse.quote(new_id)}/Configuration", method="POST", body=cfg_obj, timeout=10.0)
            except Exception:
                pass

        pw = str(password or "")
        if pw:
            self.set_emby_user_password(new_id, pw)

        return {"id": new_id, "name": new_name, "inherited_from": inherited_from}

    def set_emby_user_password(self, emby_user_id: str, new_password: str) -> None:
        """管理员直接重置/设置 Emby 用户密码（先清旧密再写入新密，不依赖旧密码）。"""
        uid = str(emby_user_id or "").strip()
        if not is_valid_emby_guid(uid):
            raise ValueError("无效的 Emby 用户 ID")
        if not self.emby_api_key:
            raise RuntimeError("请先在「系统设置」配置 Emby API Key")
        ep = f"/emby/Users/{urllib.parse.quote(uid)}/Password"
        # Emby 规则：有旧密码时管理员先 ResetPassword=True 清空，再设 NewPw
        try:
            self._emby_json(ep, method="POST", body={"Id": uid, "ResetPassword": True}, timeout=10.0)
        except Exception:
            pass
        pw = str(new_password or "")
        if pw:
            try:
                self._emby_json(ep, method="POST", body={"Id": uid, "NewPw": pw, "ResetPassword": False}, timeout=10.0)
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read(512).decode("utf-8", "replace")
                except Exception:
                    pass
                raise RuntimeError(f"Emby 设置密码失败 (HTTP {exc.code}): {detail or exc.reason}") from exc

    def delete_emby_user(self, emby_user_id: str) -> None:
        """从本地 Emby 服务器删除用户。"""
        uid = str(emby_user_id or "").strip()
        if not is_valid_emby_guid(uid):
            raise ValueError("无效的 Emby 用户 ID")
        if not self.emby_api_key:
            raise RuntimeError("请先在「系统设置」配置 Emby API Key")
        url = f"{self.emby_url}/emby/Users/{urllib.parse.quote(uid)}"
        req = urllib.request.Request(url, headers={"X-Emby-Token": self.emby_api_key}, method="DELETE")
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return
            raise RuntimeError(f"Emby 删除用户失败 (HTTP {exc.code})") from exc

    # ---------------------------------------------------------------- Emby 媒体库列举、海报与单库刷新
    def list_libraries(self) -> list[dict[str, Any]]:
        """拉取本地 Emby 全部媒体库（GET /emby/Library/VirtualFolders）。"""
        if not self.emby_api_key:
            return []
        try:
            data = self._emby_json("/emby/Library/VirtualFolders", method="GET", timeout=8.0)
        except Exception:
            return []
        out: list[dict[str, Any]] = []
        if isinstance(data, list):
            for it in data:
                if not isinstance(it, dict):
                    continue
                item_id = str(it.get("ItemId") or it.get("Id") or "").strip()
                name = str(it.get("Name") or "").strip()
                if not name:
                    continue
                locs = [str(p).strip() for p in (it.get("Locations") or []) if str(p or "").strip()]
                img_id = str(it.get("PrimaryImageItemId") or item_id).strip()
                out.append(
                    {
                        "id": item_id,
                        "image_id": img_id,
                        "name": name,
                        "collection_type": str(it.get("CollectionType") or "").strip().lower(),
                        "locations": locs,
                        "refresh_status": str(it.get("RefreshStatus") or "").strip(),
                    }
                )
        return out

    def get_library_image(self, item_id: str, *, max_width: int = 640) -> Optional[tuple[bytes, str]]:
        """从本地 Emby 代理拉取媒体库 16:9 封面海报（GET /emby/Items/{ItemId}/Images/Primary）。"""
        iid = str(item_id or "").strip()
        if not iid or not iid.replace("-", "").isalnum():
            return None
        url = f"{self.emby_url}/emby/Items/{urllib.parse.quote(iid)}/Images/Primary?maxWidth={int(max_width)}&quality=90"
        hdrs: dict[str, str] = {"Accept-Encoding": "identity"}
        if self.emby_api_key:
            hdrs["X-Emby-Token"] = self.emby_api_key
        req = urllib.request.Request(url, headers=hdrs, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                data = resp.read(3 * 1024 * 1024)
                ctype = resp.headers.get("Content-Type") or "image/jpeg"
                return (data, ctype) if data else None
        except Exception:
            return None

    def refresh_library(self, item_id: str) -> None:
        """触发 Emby 扫描指定单个媒体库（POST /emby/Items/{ItemId}/Refresh）。"""
        iid = str(item_id or "").strip()
        if not iid:
            raise ValueError("缺少媒体库 ID")
        if not self.emby_api_key:
            raise RuntimeError("请先在「系统设置」配置 Emby API Key")
        url = f"{self.emby_url}/emby/Items/{urllib.parse.quote(iid)}/Refresh?Recursive=true&ImageRefreshMode=Default&MetadataRefreshMode=Default&ReplaceAllImages=false&ReplaceAllMetadata=false"
        req = urllib.request.Request(url, data=b"", headers={"X-Emby-Token": self.emby_api_key}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                resp.read()
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"触发 Emby 媒体库刷新失败 (HTTP {exc.code})") from exc

    def cache_token_user(self, token: str, user_id: str, user_name: str, *, scoped_uid: str = "") -> None:
        if not token or not user_id:
            return
        tk = self.vault.hash_lookup(token)
        exp = time.monotonic() + 1800.0
        keys: list[str] = []
        if scoped_uid:
            keys.append(f"{tk}:{_norm_guid(scoped_uid)}")
            if is_valid_emby_guid(user_id) and _norm_guid(user_id) != _norm_guid(scoped_uid):
                keys.append(f"{tk}:{_norm_guid(user_id)}")
        else:
            keys.append(tk)
            if is_valid_emby_guid(user_id):
                keys.append(f"{tk}:{_norm_guid(user_id)}")
        with self._lock:
            for k in keys:
                self._token_cache[k] = (str(user_id), str(user_name), exp)
                self._token_cache.move_to_end(k)
            while len(self._token_cache) > 4096:
                self._token_cache.popitem(last=False)

    def observe_token_uid(self, token: str, uid: str) -> None:
        if not token or not is_valid_emby_guid(uid):
            return
        tk = self.vault.hash_lookup(token)
        with self._lock:
            self._token_uid_hints[tk] = uid.strip()
            self._token_uid_hints.move_to_end(tk)
            while len(self._token_uid_hints) > 4096:
                self._token_uid_hints.popitem(last=False)

    def observe_request(
        self,
        path: str,
        headers: Mapping[str, str],
        query_params: Mapping[str, list[str]],
    ) -> None:
        """零网络开销地从正常 Emby 请求中被动采集 token -> 合法 UserId GUID 映射。"""
        uid = extract_auth_user_hint(headers, query_params, path)
        if not uid:
            return
        tok = extract_emby_token(headers, query_params)
        if tok:
            self.observe_token_uid(tok, uid)

    def _lookup_local_user_name(self, uid: str) -> str:
        if not uid or not self.cfg.db_path.is_file():
            return ""
        try:
            conn = connect(self.cfg.db_path, readonly=True)
            try:
                row = conn.execute("SELECT name FROM emby_users WHERE emby_user_id = ?", (uid,)).fetchone()
                return str(row["name"] or "").strip() if row else ""
            finally:
                conn.close()
        except Exception:
            return ""

    def resolve_token_user(self, token: str, *, user_hint: str = "") -> Optional[tuple[str, str]]:
        """
        将 Emby AccessToken 解析为 (user_id, user_name)，带 30 分钟内存缓存。
        严禁调用 Emby 4.x 不存在的 /Users/Me（会触发 Emby Guid FormatException）。
        """
        token = str(token or "").strip()
        if not token:
            return None
        tk = self.vault.hash_lookup(token)
        explicit_uid = user_hint.strip() if is_valid_emby_guid(user_hint) else ""
        cache_key = f"{tk}:{_norm_guid(explicit_uid)}" if explicit_uid else tk
        now = time.monotonic()
        with self._lock:
            hit = self._token_cache.get(cache_key)
            if hit is not None and hit[2] > now:
                self._token_cache.move_to_end(cache_key)
                return hit[0], hit[1]
            self._token_cache.pop(cache_key, None)

        if explicit_uid:
            # 1) 显式携带 UserId 时，必须用调用方 token 向 Emby 实查 /emby/Users/{valid_guid}，禁止回退信任或污染无 UserId 缓存
            try:
                data = self._emby_json(f"/emby/Users/{urllib.parse.quote(explicit_uid)}", method="GET", token=token, timeout=6.0)
            except Exception:
                return None
            if isinstance(data, dict):
                uid = str(data.get("Id") or "").strip()
                if uid:
                    uname = str(data.get("Name") or "").strip() or self._lookup_local_user_name(uid) or uid
                    self.cache_token_user(token, uid, uname, scoped_uid=explicit_uid)
                    return uid, uname
            return None

        # 2) 未携带 UserId 且未绑定登录令牌时，用 /emby/System/Info 校验令牌有效性，绝不继承此前观测到的其他用户
        try:
            data = self._emby_json("/emby/System/Info", method="GET", token=token, timeout=6.0)
        except Exception:
            return None
        if isinstance(data, dict) and (data.get("Id") or data.get("ServerName") or data.get("Version")):
            uid = f"token:{tk[:16]}"
            uname = "emby-token"
            self.cache_token_user(token, uid, uname)
            return uid, uname
        return None

    def is_known_non_hub(self, item_id: str, media_source_id: str) -> bool:
        found, cached = self._get_source(item_id, media_source_id)
        return found and cached is NON_HUB_SOURCE

    def has_hub115_source(self, raw_body: bytes) -> bool:
        """快速检查 PlaybackInfo 响应是否包含任意 hub115 STRM，避免为本地盘视频做多余用户查询。"""
        try:
            obj = json.loads(raw_body.decode("utf-8"))
        except Exception:
            return False
        if not isinstance(obj, dict):
            return False
        sources = obj.get("MediaSources")
        if not isinstance(sources, list):
            return False
        for ms in sources:
            if isinstance(ms, dict) and self.match_hub115_path(str(ms.get("Path") or "")) is not None:
                return True
        return False

    # ---------------------------------------------------------------- MediaSource 缓存与反查
    def _mark_multi_source(self, item_id: str) -> None:
        iid = str(item_id)
        with self._lock:
            self._source_cache.pop((iid, ""), None)
            self._multi_source_items[iid] = time.monotonic() + 43200.0
            self._multi_source_items.move_to_end(iid)
            while len(self._multi_source_items) > 20000:
                self._multi_source_items.popitem(last=False)

    def _is_multi_source(self, item_id: str) -> bool:
        iid = str(item_id)
        now = time.monotonic()
        with self._lock:
            exp = self._multi_source_items.get(iid)
            if exp is not None:
                if exp > now:
                    self._multi_source_items.move_to_end(iid)
                    return True
                self._multi_source_items.pop(iid, None)
        return False

    def _put_source(
        self,
        item_id: str,
        ms_id: str,
        ref: Any,
        *,
        allow_default: bool = True,
        path_only: bool = False,
    ) -> bool:
        now = time.monotonic()
        exp = now + 43200.0
        iid = str(item_id)
        mid = str(ms_id)
        with self._lock:
            m_exp = self._multi_source_items.get(iid)
            is_multi = m_exp is not None and m_exp > now
            if m_exp is not None and not is_multi:
                self._multi_source_items.pop(iid, None)
            if path_only and is_multi:
                self._source_cache.pop((iid, ""), None)
                return False
            eff_default = bool(allow_default and not is_multi)
            if not eff_default:
                self._source_cache.pop((iid, ""), None)
            if mid:
                keys: tuple[tuple[str, str], ...] = ((iid, mid), (iid, "")) if eff_default else ((iid, mid),)
            else:
                keys = ((iid, ""),) if eff_default else ()
            for k in keys:
                self._source_cache[k] = (ref, exp)
                self._source_cache.move_to_end(k)
            while len(self._source_cache) > 20000:
                self._source_cache.popitem(last=False)
        return True

    def _get_source(self, item_id: str, ms_id: str) -> tuple[bool, Any]:
        now = time.monotonic()
        iid = str(item_id)
        mid = str(ms_id)
        key = (iid, mid) if mid else (iid, "")
        with self._lock:
            hit = self._source_cache.get(key)
            if hit is not None:
                if hit[1] > now:
                    self._source_cache.move_to_end(key)
                    return True, hit[0]
                self._source_cache.pop(key, None)
        return False, None

    def _resolve_parsed_to_master(self, parsed: ParsedStrmPath, size_hint: int = 0) -> MasterFileRef:
        if self.cfg.db_path.is_file():
            conn = connect(self.cfg.db_path, readonly=True)
            try:
                ref = lookup_master_for_gateway(conn, parsed.pickcode, parsed.sha1)
                if ref is not None:
                    return ref
            finally:
                conn.close()
        return MasterFileRef(
            fid="",
            pickcode=parsed.pickcode,
            sha1=parsed.sha1,
            size=int(size_hint or 0),
            name=parsed.decoded_filename,
        )

    def resolve_stream_target(
        self,
        item_id: str,
        media_source_id: str,
        *,
        token: str = "",
        user_id: str = "",
    ) -> Optional[MasterFileRef]:
        """
        根据 (item_id, media_source_id) 解析是否为 hub115 STRM 目标；
        若为本地文件 / 非 hub115 STRM，返回 None（交由代理原样透传 Emby）。
        """
        found, cached = self._get_source(item_id, media_source_id)
        if found:
            return None if cached is NON_HUB_SOURCE else cached
        if not media_source_id and self._is_multi_source(item_id):
            return None

        # 缓存未命中（如 Kodi 跳过 PlaybackInfo 直拉流）：向本地 Emby 补查一次 Items 详情
        try:
            if user_id and is_valid_emby_guid(user_id) and token:
                data = self._emby_json(
                    f"/emby/Users/{urllib.parse.quote(user_id)}/Items/{urllib.parse.quote(item_id)}",
                    method="GET",
                    token=token,
                    timeout=8.0,
                )
                items = [data] if isinstance(data, dict) else []
            else:
                data = self._emby_json(
                    f"/emby/Items?Ids={urllib.parse.quote(item_id)}&Fields=Path,MediaSources",
                    method="GET",
                    token=token or self.emby_api_key,
                    timeout=8.0,
                )
                items = list(data.get("Items") or []) if isinstance(data, dict) else []
        except Exception:
            return None

        matched_ref: Optional[MasterFileRef] = None
        for it in items:
            if not isinstance(it, dict):
                continue
            sources = it.get("MediaSources") or []
            if sources and isinstance(sources, list):
                dict_sources = [ms for ms in sources if isinstance(ms, dict)]
                is_single = len(dict_sources) == 1
                if len(dict_sources) > 1:
                    self._mark_multi_source(item_id)
                for ms in dict_sources:
                    msid = str(ms.get("Id") or "")
                    parsed = self.match_hub115_path(str(ms.get("Path") or ""))
                    if parsed is not None:
                        ref = self._resolve_parsed_to_master(parsed, int(ms.get("Size") or 0))
                        self._put_source(item_id, msid, ref, allow_default=is_single)
                        if (media_source_id and msid == media_source_id) or (not media_source_id and is_single):
                            matched_ref = ref
                    else:
                        self._put_source(item_id, msid, NON_HUB_SOURCE, allow_default=is_single)
            elif not self._is_multi_source(item_id):
                parsed = self.match_hub115_path(str(it.get("Path") or ""))
                if parsed is not None:
                    cand_ref = self._resolve_parsed_to_master(parsed)
                    if self._put_source(item_id, media_source_id or item_id, cand_ref, allow_default=True, path_only=True):
                        matched_ref = cand_ref
                else:
                    self._put_source(item_id, media_source_id or item_id, NON_HUB_SOURCE, allow_default=True, path_only=True)
        return matched_ref

    # ---------------------------------------------------------------- PlaybackInfo 精准改写（全客户端兼容核心）
    def rewrite_playback_info(
        self,
        raw_body: bytes,
        *,
        item_id: str,
        path_prefix: str,
        token: str,
        allow_transcode: bool,
        user_id: Optional[str] = None,
    ) -> tuple[bytes, int]:
        """
        改写 Emby PlaybackInfo JSON 响应：
          - 仅处理匹配 hub115 STRM 的 MediaSource，本地文件与 GD STRM 100% 原样不动；
          - 强制 SupportsDirectPlay=false（阻断客户端直连 127.0.0.1:8098）、SupportsDirectStream=true；
          - 重写相对路径 DirectStreamUrl 指向代理自身，保留 api_key（保障外置播放器）；
          - 完整保留 MediaStreams（音轨、HDR/DV、外挂/内封字幕元数据）。
        返回 (new_bytes, rewritten_count)。
        """
        try:
            obj = json.loads(raw_body.decode("utf-8"))
        except Exception:
            return raw_body, 0
        if not isinstance(obj, dict):
            return raw_body, 0
        sources = obj.get("MediaSources")
        if not isinstance(sources, list) or not sources:
            return raw_body, 0

        play_sid = str(obj.get("PlaySessionId") or "").strip()
        rewritten = 0
        dict_sources = [ms for ms in sources if isinstance(ms, dict)]
        if len(dict_sources) > 1:
            self._mark_multi_source(item_id)
        is_single = len(dict_sources) == 1 and not self._is_multi_source(item_id)

        for ms in dict_sources:
            ms_id = str(ms.get("Id") or "").strip() or (item_id if is_single else "")
            if not ms_id:
                continue
            parsed = self.match_hub115_path(str(ms.get("Path") or ""))
            if parsed is None:
                self._put_source(item_id, ms_id, NON_HUB_SOURCE, allow_default=is_single)
                continue

            ref = self._resolve_parsed_to_master(parsed, int(ms.get("Size") or 0))
            self._put_source(item_id, ms_id, ref, allow_default=is_single)

            ext = Path(ref.name).suffix.lstrip(".").lower() or str(ms.get("Container") or "mkv").split(",")[0].strip().lower() or "mkv"
            if not ext.isalnum():
                ext = "mkv"

            qs_parts = [f"Static=true", f"MediaSourceId={urllib.parse.quote(ms_id, safe='')}"]
            if play_sid:
                qs_parts.append(f"PlaySessionId={urllib.parse.quote(play_sid, safe='')}")
            if token:
                qs_parts.append(f"api_key={urllib.parse.quote(token, safe='')}")
            eff_uid = ""
            if user_id is not None:
                if is_valid_emby_guid(user_id):
                    eff_uid = user_id.strip()
            elif token:
                with self._lock:
                    cand = self._token_uid_hints.get(self.vault.hash_lookup(token), "")
                if is_valid_emby_guid(cand):
                    eff_uid = cand
            if eff_uid:
                qs_parts.append(f"UserId={urllib.parse.quote(eff_uid, safe='')}")
            # 严格遵循 Emby 原生规范：DirectStreamUrl 不带 /emby 前缀（由客户端自动拼接 /emby，避免 SenPlayer 拼出 /emby/emby/）
            direct_url = f"/Videos/{urllib.parse.quote(item_id, safe='')}/stream.{ext}?" + "&".join(qs_parts)

            ms["Protocol"] = "File"
            ms["IsRemote"] = False
            ms["Path"] = f"/hub115/{ref.name}"
            ms["SupportsDirectPlay"] = False
            ms["SupportsDirectStream"] = True
            ms["SupportsProbing"] = False
            ms["DirectStreamUrl"] = direct_url
            if ref.size > 0 and not ms.get("Size"):
                ms["Size"] = ref.size

            if not allow_transcode:
                ms["SupportsTranscoding"] = False
                ms.pop("TranscodingUrl", None)
                ms.pop("TranscodingSubProtocol", None)
                ms.pop("TranscodingContainer", None)

            rewritten += 1

        if rewritten == 0:
            return raw_body, 0
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), rewritten


__all__ = [
    "EmbyBridge",
    "NON_HUB_SOURCE",
    "extract_emby_token",
    "extract_auth_user_hint",
    "guess_video_mime",
]
