# -*- coding: utf-8 -*-
"""
「添加链接」：115 离线下载与分享转存（仅主账号，Cookie 通道）。

每个 115 请求只发一次（不重试，写请求结果不明绝不自动重发）；写之前实时核对目标目录，只新增、不改动已有文件；
日志与错误文字不带链接、分享码、提取码、Cookie；Hub115 自己从不请求用户粘贴的地址。
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
import urllib.parse
from collections import OrderedDict
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional

from api115.errors import HttpApiError
from api115.ratelimit import risk_pause_path
from api115.utils import RISK_PAT, verify_resp_cid

from ..core.db import connect
from ..drive.scope import load_mapping_scopes, resolve_dir_scope
from ..drive.service import DriveBusyError, DriveError, DriveNotFoundError, DriveService
from ..sync.remote import dir_parts_excluded

MAX_LINES, MAX_URL_LEN, MAX_OFFLINE, MAX_RECEIVE, SHARE_PAGE, MAX_SEEN = 200, 4096, 50, 500, 100, 2000
_OFFLINE_SCHEMES = ("magnet:?", "ed2k://", "http://", "https://")
_DOMAINS_115 = ("115.com", "115cdn.com", "anxia.com")
_SHARE_HOSTS = frozenset(p + d for d in _DOMAINS_115 for p in ("", "www.")) | {"share.115.com"}
_URL_IN_TEXT = re.compile(r"https?://[^\s，。；、（）()<>\"']+", re.I)
_RECEIVE_CODE = re.compile(r"(?:提取码|访问码|密码|password)\s*[:：=]?\s*([0-9a-z]{4})(?![0-9a-z])", re.I)
_SECRET_TEXT = re.compile(r"(?:https?|ftp|ed2k|magnet):\S+|\b(?:UID|CID|SEID|KID)=[^;\s&]+", re.I)
_RISK_CODES = frozenset((911, 990009, 590075, 190044))
_LOGIN_CODES = frozenset((99, 990001, 40101032))
_EXISTS_TASK, _EXISTS_SHARE = 10008, 4100024
_ERRORS = {
    4100008: "提取码错误", 4100012: "这个分享需要提取码",
    4100009: "分享已取消", 4100010: "分享已取消", 4100033: "分享已取消",
    4100018: "分享链接已过期", 4100026: "分享不存在或已被删除",
    4100030: "超出 115 单次接收数量限制，请减少勾选", 91005: "115 网盘空间不足",
    10004: "115 判定链接无效", 10010: "离线下载配额已用完",
    _EXISTS_TASK: "任务已存在，没有重复添加", _EXISTS_SHARE: "这些内容已经接收过，115 不会重复接收",
}
_RISK_TEXT = "115 触发风控或要求验证，已停止请求。请到 115 网页或 App 完成验证，稍后再试"
CANCELLED = "机器人命令已关闭或设置已变，没有提交"
_UNKNOWN_TEXT = "提交结果不明（超时或连接中断），没有自动重发。请先查看任务列表或目标目录"


class _Rejected(Exception):
    """115 明确没有执行。"""


class _Unknown(Exception):
    """请求可能已经送达，结果不明。"""


class _HttpFail(Exception):
    """脱敏后的传输异常：只带类别与状态码，避免响应正文进入审计日志。"""

    def __init__(self, status: int, non_json: bool, kind: str):
        super().__init__(f"{kind} HTTP {status}" if status else kind)
        self.status, self.non_json = status, non_json


# ---------------------------------------------------------------- 链接识别（纯本地）

def _on_115(host: str) -> bool:
    return any(host == d or host.endswith("." + d) for d in _DOMAINS_115)


def _split_url(url: str) -> tuple[str, str, str]:
    try:
        u = urllib.parse.urlsplit(url)
        return (u.hostname or "").rstrip("."), u.path, u.query
    except ValueError:
        return "", "", ""


def classify(line: str) -> dict[str, Any]:
    """单行文本 → {kind: offline|share|invalid, ...}。"""
    text = line.strip()

    def bad(reason: str) -> dict[str, Any]:
        return {"kind": "invalid", "reason": reason}

    if len(text) > MAX_URL_LEN:
        return bad("内容过长")
    if any(ord(c) < 32 or ord(c) == 127 for c in text.replace("\t", " ")):
        return bad("包含控制字符")
    lower = text.lower()
    found = None if lower.startswith(("magnet:", "ed2k:")) else _URL_IN_TEXT.search(text)
    if found:
        host, path, query = _split_url(found.group(0))
        m = re.fullmatch(r"/(?:s/)?([0-9a-z]+)/?" if host == "share.115.com" else r"/s/([0-9a-z]+)/?", path, re.I)
        if host in _SHARE_HOSTS and m:
            rc = urllib.parse.parse_qs(query).get("password", [""])[0]
            if not re.fullmatch(r"[0-9a-zA-Z]{4}", rc):
                hit = _RECEIVE_CODE.search(text)
                rc = hit.group(1) if hit else ""
            return {"kind": "share", "share_code": m.group(1), "receive_code": rc}
    if not lower.startswith(_OFFLINE_SCHEMES):
        return bad("不支持的内容（只接受 magnet、ed2k、http(s) 和 115 分享链接）")
    if lower.startswith("http"):
        if any(c.isspace() for c in text):
            return bad("链接中含空格")
        host = _split_url(text)[0]
        if not host:
            return bad("链接格式错误")
        if _on_115(host):
            return bad("这是 115 的页面地址但不是分享链接，不能离线下载")
    return {"kind": "offline", "url": text}


def parse_text(text: str) -> list[dict[str, Any]]:
    lines = str(text or "").splitlines()
    if len(lines) > MAX_LINES:
        raise DriveError(f"一次最多识别 {MAX_LINES} 行", status=400)
    items: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for no, line in enumerate(lines, 1):
        if not line.strip():
            continue
        code_only = _RECEIVE_CODE.fullmatch(line.strip())
        if code_only and items and items[-1]["kind"] == "share" and not items[-1]["receive_code"]:
            items[-1]["receive_code"] = code_only.group(1)
            continue
        it = classify(line)
        key = it.get("url") or it.get("share_code")
        if key and key in seen:
            it = {"kind": "invalid", "reason": f"与第 {seen[key]} 行重复"}
        elif key:
            seen[key] = no
        items.append({"line": no, "text": line.strip()[:MAX_URL_LEN], **it})
    return items


# ---------------------------------------------------------------- 115 响应判读

def _ok(d: dict[str, Any]) -> bool:
    return d.get("state") in (True, 1, "1")


def _code(d: dict[str, Any]) -> int:
    for k in ("errno", "errNo", "errcode", "errCode", "code"):
        try:
            v = int(d.get(k) or 0)
        except (TypeError, ValueError):
            continue
        if v:
            return v
    return 0


def _raw_msg(d: dict[str, Any]) -> str:
    return str(d.get("error_msg") or d.get("error") or d.get("message") or d.get("msg") or "")


def _is_risk(d: dict[str, Any]) -> bool:
    msg = _raw_msg(d)
    return not _ok(d) and (_code(d) in _RISK_CODES or bool(RISK_PAT.search(msg)) or "验证账号" in msg)


def _scrub(text: str, secrets: tuple[str, ...] = ()) -> str:
    text = _SECRET_TEXT.sub("[已隐藏]", str(text or ""))
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return text[:200]


def _explain(d: dict[str, Any], secrets: tuple[str, ...] = ()) -> str:
    code, msg = _code(d), _raw_msg(d)
    if _is_risk(d):
        return _RISK_TEXT
    if code in _ERRORS:
        return _ERRORS[code]
    if "空间不足" in msg or "容量不足" in msg:
        return "115 网盘空间不足"
    if "无需重复接收" in msg:
        return _ERRORS[_EXISTS_SHARE]
    return f"115 返回：{_scrub(msg, secrets) or '未说明原因'}（代码 {code or '无'}）"


def _cid(raw: Any, *, root: bool = False) -> str:
    s = str(raw if raw is not None else "").strip()
    if not re.fullmatch(r"\d{1,20}", s) or (not root and int(s) == 0):
        raise DriveError("请选择一个具体的 115 目录（不能是根目录）" if not root else "非法的目录 ID", status=400)
    return str(int(s))


def _share_args(body: dict[str, Any]) -> tuple[str, str]:
    sc, rc = str(body.get("share_code") or ""), str(body.get("receive_code") or "")
    if not re.fullmatch(r"[0-9a-zA-Z]{1,40}", sc) or not re.fullmatch(r"[0-9a-zA-Z]{0,8}", rc):
        raise DriveError("分享码或提取码格式错误", status=400)
    return sc, rc


def _key(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _norm(url: str) -> str:
    """同一资源的不同写法归一：磁力按 info hash，ed2k 按大小和哈希，http(s) 忽略主机大小写与片段。"""
    low = url.lower()
    if low.startswith("magnet:"):
        hit = re.search(r"[?&]xt=urn:btih:([0-9a-z]+)", low)
        return hit.group(1) if hit else url
    if low.startswith("ed2k:"):
        parts = low.split("|")
        return "|".join(parts[3:5]) if len(parts) > 5 else url
    u = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((u.scheme.lower(), u.netloc.lower(), u.path, u.query, ""))


class LinksApi:
    def __init__(self, drive: DriveService, *, logger: Optional[Callable[[str], None]] = None):
        self.drive = drive
        self._logger = logger
        self._lock = threading.Lock()
        self._local = threading.local()
        self._seen: OrderedDict[str, dict[str, str]] = OrderedDict()  # 指纹 -> 已收下 / 已存在 / 结果不明
        self._busy: set[str] = set()

    def handle(self, sub: str, body: dict[str, Any], guard: Optional[Callable[[], bool]] = None) -> dict[str, Any]:
        """guard 供机器人使用：每个 115 请求真正发出前复核一次，返回 False 就不发。"""
        fn = {
            "parse": self.parse, "target": self.target,
            "share/list": self.share_list, "share/receive": self.share_receive,
            "share/my": self.share_my_list, "share/cancel": self.share_cancel,
            "offline/add": self.offline_add, "offline/list": self.offline_list, "offline/delete": self.offline_delete,
        }.get(sub)
        if fn is None:
            raise DriveError("未知接口", status=404, extra={"submitted": False})
        self._local.guard = guard
        try:
            return {"ok": True, **fn(body)}
        except DriveError as exc:
            # 写请求发出后只返回结果、不抛 DriveError，因此走到这里一定没有提交
            exc.extra.setdefault("submitted", False)
            raise
        finally:
            self._local.guard = None

    def _log(self, msg: str) -> None:
        if self._logger:
            self._logger(f"[links] {msg}")

    # ------------------------------------------------------------ 115 单次调用

    def _check_cooldown(self) -> None:
        self.drive._raise_if_cooldown()
        try:
            left = float(risk_pause_path().read_text(encoding="ascii")) - time.time()
        except (OSError, ValueError):
            return
        if 1 <= left <= 86400:
            raise DriveBusyError(f"115 风控冷却中，请 {int(left)} 秒后再试", cooldown=int(left))

    @contextmanager
    def _session(self, kind: str) -> Iterator[Any]:
        """冷却检查 + 现有串行通道与限速客户端。"""
        self._check_cooldown()
        with (self.drive._write_lane if kind == "write" else self.drive._read_lane).acquire():
            self._check_cooldown()
            try:
                api, _ = self.drive._ensure_client(kind)
            except Exception as exc:
                raise self.drive._wrap_api_exc(exc) from None
            yield api

    def _call(self, api: Any, name: str, fn: Callable[[Any], Any]) -> dict[str, Any]:
        """发且只发一次。返回 115 的 JSON；传输层问题抛 _Rejected / _Unknown。"""
        def run() -> Any:
            self._check_cooldown()  # 限速等待结束后、发送前复查：别的通道可能刚触发风控
            guard = getattr(self._local, "guard", None)
            if guard and not guard():
                raise DriveError(CANCELLED, status=409)
            try:
                return fn(api.cookie_client)
            except HttpApiError as exc:
                raise _HttpFail(exc.status_code, exc.non_json, "HttpApiError") from None
            except Exception as exc:
                raise _HttpFail(0, False, type(exc).__name__) from None

        relogin = api.relogin_mgr
        generation = relogin.generation if relogin is not None else 0
        try:
            resp = api.gate.call(name, run, channel="cookie")
        except _HttpFail as exc:
            blocked = exc.status in (405, 429) or (exc.status == 403 and exc.non_json)
            if blocked or (exc.non_json and exc.status == 200):  # 200 非 JSON 通常是验证页
                api.gate.pause.hit(api.gate.risk_pause_seconds)
                raise (_Rejected if blocked else _Unknown)(_RISK_TEXT) from None
            raise _Unknown(f"连接 115 失败（{exc}）") from None
        if not isinstance(resp, dict):
            raise _Unknown("115 返回格式异常")
        if _is_risk(resp):
            api.gate.pause.hit(api.gate.risk_pause_seconds)
            raise _Rejected(_RISK_TEXT)
        if not _ok(resp) and (_code(resp) in _LOGIN_CODES or "登录" in _raw_msg(resp)):
            if relogin is not None:
                try:
                    client, _ = relogin.relogin(api.cookie_client, seen_generation=generation, reason="115 返回登录失效")
                    api.cookie_client = api.batch_ops.client = client
                except Exception:
                    raise _Rejected("115 登录已失效，自动续登失败，请重新扫码登录") from None
                raise _Rejected("115 登录已过期并已自动续登，请重新操作")
            raise _Rejected("115 登录已失效，请重新扫码或更新 Cookie")
        return resp

    def _read(self, api: Any, name: str, fn: Callable[[Any], Any], secrets: tuple[str, ...] = ()) -> dict[str, Any]:
        try:
            resp = self._call(api, name, fn)
        except (_Rejected, _Unknown) as exc:
            raise DriveError(str(exc), status=409) from None
        if not _ok(resp):
            raise DriveError(_explain(resp, secrets), status=409)
        return resp

    # ------------------------------------------------------------ 目标目录

    def _dir_nodes(self, api: Any, cid: str) -> tuple[list[dict[str, str]], str]:
        """实时读取目标目录的面包屑；目录不在了就拒绝（115 对已删 cid 会静默回到根目录）。"""
        query = {"cid": cid, "limit": 1, "offset": 0, "show_dir": 1, "cur": 1, "record_open_time": 0}
        resp = self._read(api, "links_dir", lambda c: c.fs_files_app(query))
        nodes = [
            {"cid": str(n.get("cid") or n.get("file_id") or n.get("id") or ""), "name": str(n.get("name") or n.get("n") or n.get("file_name") or "")}
            for n in (resp.get("path") or [])
            if isinstance(n, dict)
        ]
        try:
            verify_resp_cid(resp, cid, "links_dir")
        except FileNotFoundError:
            nodes = []
        if not nodes or nodes[-1]["cid"] != cid:
            raise DriveNotFoundError("目标目录不存在或已被删除，请重新选择")
        nodes = [n for n in nodes if n["cid"] not in ("", "0")]
        return nodes, "/" + "/".join(n["name"] for n in nodes)

    def _confirmed_target(self, api: Any, body: dict[str, Any], cid: str) -> None:
        if self.drive._is_external_busy():
            raise DriveError("整理或合并入库作业正在写云盘，请等作业结束后再提交", status=409)
        if self._dir_nodes(api, cid)[1] != str(body.get("path") or ""):
            raise DriveError("目标目录已被移动或改名，请重新选择后再提交", status=409)

    def _strm_target(self, cid: str, nodes: list[dict[str, str]], path: str) -> dict[str, Any]:
        cfg = self.drive._cfg_getter()
        conn = connect(cfg.db_path, readonly=True) if cfg.db_path.is_file() else None
        try:
            scopes = load_mapping_scopes(conn, cfg)
        finally:
            if conn is not None:
                conn.close()
        hit = resolve_dir_scope(scopes, cfg, cid, nodes)
        if hit["controlled"]:
            return {"generates": True, "mapping": hit["label"]}
        if not hit["mapping"]:  # 还没同步过的路径映射没有 cid，按路径前缀认
            for s in scopes:
                base = s.cloud_path.rstrip("/")
                if s.enabled and s.cloud_path and (path == base or path.startswith(base + "/")):
                    if not dir_parts_excluded([p for p in path[len(base):].split("/") if p], cfg):
                        return {"generates": True, "mapping": s.label}
        return {"generates": False, "mapping": ""}

    def parse(self, body: dict[str, Any]) -> dict[str, Any]:
        return {"items": parse_text(body.get("text"))}

    def target(self, body: dict[str, Any]) -> dict[str, Any]:
        cid = _cid(body.get("cid"))
        with self._session("read") as api:
            nodes, path = self._dir_nodes(api, cid)
        return {"cid": cid, "path": path, "strm": self._strm_target(cid, nodes, path)}

    # ------------------------------------------------------------ 防重复提交（进程内记忆，重启即清）

    def _submit(self, keys: list[str], resubmit: bool, send: Callable[[list[int]], list[dict[str, str]]]) -> list[dict[str, Any]]:
        """keys 是「链接或分享条目 + 目标目录」的指纹。记得结果的不再发给 115、原样回报；只有 resubmit 放行。"""
        with self._lock:
            if self._busy.intersection(keys):
                raise DriveError("相同内容正在提交中，请等待结果", status=409, extra={"submitted": "pending"})
            old = {} if resubmit else {k: self._seen.move_to_end(k) or self._seen[k] for k in keys if k in self._seen}  # 命中的排到最新，免得随即被淘汰
            self._busy.update(keys)
        new = [i for i, k in enumerate(keys) if k not in old]
        fresh: dict[int, dict[str, str]] = {}
        try:
            if new:
                fresh = dict(zip(new, send(new)))
        except DriveError:
            raise  # 一定发生在写请求之前
        except BaseException:
            fresh = {i: {"status": "unknown", "message": _UNKNOWN_TEXT} for i in new}
            raise
        finally:
            with self._lock:
                for i, r in fresh.items():
                    self._seen.pop(keys[i], None)  # 重提失败要清掉旧记录，普通重试才会真的发送
                    if r["status"] != "failed":  # 明确没提交的不记，可直接重试
                        self._seen[keys[i]] = r
                while len(self._seen) > MAX_SEEN:
                    self._seen.popitem(last=False)
                self._busy.difference_update(keys)
        counts = {v: sum(r["status"] == v for r in fresh.values()) for v in ("added", "exists", "failed", "unknown")}
        self._log(f"提交 {len(new)} 项，未重发 {len(old)} 项：" + " ".join(f"{k}={v}" for k, v in counts.items() if v))
        return [fresh[i] if i in fresh else {**old[k], "repeat": True, "message": old[k]["message"] + "（此前已提交，这次没有重发）"}
                for i, k in enumerate(keys)]

    # ------------------------------------------------------------ 离线下载

    def offline_add(self, body: dict[str, Any]) -> dict[str, Any]:
        cid = _cid(body.get("cid"))
        keys: list[str] = []
        urls: dict[str, str] = {}
        for raw in body.get("urls") if isinstance(body.get("urls"), list) else []:
            item = classify(str(raw))
            if item["kind"] != "offline":
                raise DriveError("只能提交 magnet、ed2k、http(s) 链接", status=400)
            keys.append(_key("offline", cid, _norm(item["url"])))
            urls.setdefault(keys[-1], item["url"])
        if not 1 <= len(urls) <= MAX_OFFLINE:
            raise DriveError(f"每次提交 1～{MAX_OFFLINE} 条链接", status=400)
        uniq = list(urls)

        def send(new: list[int]) -> list[dict[str, str]]:
            batch = [urls[uniq[i]] for i in new]
            with self._session("write") as api:
                self._confirmed_target(api, body, cid)
                try:
                    resp = self._call(api, "offline_add", lambda c: c.offline_add_urls(batch, cid))
                except _Rejected as exc:
                    return [{"status": "failed", "message": str(exc)}] * len(batch)
                except _Unknown as exc:
                    return [{"status": "unknown", "message": f"{_UNKNOWN_TEXT}。{exc}"}] * len(batch)
                return self._offline_results(api, batch, resp)

        done = dict(zip(uniq, self._submit(uniq, body.get("resubmit") is True, send)))
        return {"results": [{**done[k], "url_index": i} for i, k in enumerate(keys)]}

    def _offline_results(self, api: Any, urls: list[str], resp: dict[str, Any]) -> list[dict[str, Any]]:
        inner = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        rows = inner.get("result") or resp.get("result")
        rows = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
        rejected = next((d for d in (resp, inner) if d.get("state") is not None and not _ok(d)), None)
        echo = [str(r.get("url") or "") for r in rows]
        matched = {i: rows[echo.index(u)] for i, u in enumerate(urls) if echo.count(u) == 1}  # 同一链接回了多行就不采信
        left = [r for r, u in zip(rows, echo) if u not in urls]  # 回显了本批链接的行不再另配给别的链接
        todo = [i for i in range(len(urls)) if i not in matched]
        if len(todo) == len(left) and (len(todo) == 1 or not matched):  # 对不上号的宁可报结果不明
            matched.update(zip(todo, left))
        out = []
        for i, url in enumerate(urls):
            row = matched.get(i)
            src = row if row is not None else (rejected if not rows else None)
            if src is None:
                status, msg = "unknown", _UNKNOWN_TEXT
            elif row is not None and _ok(row):
                status, msg = "added", "已添加"
            elif _code(src) == _EXISTS_TASK:
                status, msg = "exists", _ERRORS[_EXISTS_TASK]
            elif _code(src) or src.get("state") is not None:
                status, msg = "failed", _explain(src)
            else:
                status, msg = "unknown", _UNKNOWN_TEXT
            out.append({"status": status, "message": msg})
        if any(_is_risk(d) for d in (inner, *rows) if d):
            api.gate.pause.hit(api.gate.risk_pause_seconds)
        return out

    @staticmethod
    def _safe_task_url(raw_url: Any) -> str:
        """仅对磁力、ed2k 与不含 query 参数的普通链接返回原始地址，避免回传带凭据 query 的 HTTP(S) 链接。"""
        u = str(raw_url or "").strip()
        low = u.lower()
        if low.startswith(("magnet:", "ed2k:")):
            return u
        if low.startswith(("http://", "https://")) and "?" not in u:
            return u
        return ""

    def offline_list(self, body: dict[str, Any]) -> dict[str, Any]:
        page = max(1, int(body.get("page") or 1))
        with self._session("read") as api:
            resp = self._read(api, "offline_list", lambda c: c.offline_task_list(page))
        tasks = [
            {
                "info_hash": str(t.get("info_hash") or ""),
                "name": str(t.get("name") or ""),
                "size": int(t.get("size") or 0),
                "percent": t.get("percentDone") or 0,
                "status": t.get("status"),
                "status_text": str(t.get("status_text") or ""),
                "add_time": int(t.get("add_time") or 0),
                "wp_path_id": str(t.get("wp_path_id") or ""),
                "file_id": str(t.get("file_id") or ""),
                "is_dir": str(t.get("file_category")) == "0",
                "url": self._safe_task_url(t.get("url")),
                "reason": _scrub(t.get("error_msg") or t.get("err_msg") or ""),
            }
            for t in (resp.get("tasks") or [])
            if isinstance(t, dict)
        ]
        return {"tasks": tasks, "count": int(resp.get("count") or len(tasks)),
                "page": page, "page_count": resp.get("page_count") or 1,
                "quota": resp.get("quota"), "quota_total": resp.get("total")}

    def offline_delete(self, body: dict[str, Any]) -> dict[str, Any]:
        info_hash = str(body.get("info_hash") or "")
        if not re.fullmatch(r"[0-9a-zA-Z]{8,80}", info_hash):
            raise DriveError("任务标识格式错误", status=400)
        key = _key("delete", info_hash)
        with self._lock:
            if key in self._busy:
                raise DriveError("正在移除中", status=409, extra={"submitted": "pending"})
            self._busy.add(key)
        try:
            with self._session("write") as api:
                try:
                    resp = self._call(api, "offline_del", lambda c: c.offline_task_del(info_hash))
                except _Rejected as exc:
                    return {"status": "failed", "message": str(exc)}
                except _Unknown:
                    return {"status": "unknown", "message": "移除结果不明，请刷新任务列表查看"}
            if _ok(resp):
                return {"status": "removed", "message": "任务记录已移除（已下载的文件保留）"}
            return {"status": "failed", "message": _explain(resp)}
        finally:
            with self._lock:
                self._busy.discard(key)

    # ------------------------------------------------------------ 分享转存

    def _snap(self, api: Any, sc: str, rc: str, cid: str, offset: int, limit: int) -> dict[str, Any]:
        """读分享的一页；失效 / 审核中直接报错。"""
        resp = self._read(api, "share_snap", lambda c: c.share_snap(sc, rc, cid=cid, offset=offset, limit=limit), (rc, sc))
        data = resp.get("data") or {}
        info = data.get("shareinfo") or data.get("share_info") or {}
        state = data.get("share_state", info.get("share_state"))
        if state is not None and str(state) != "1":
            reason = {"0": "分享还在审核中，请稍后再试", "8": "分享还在生成中，请稍后再试", "4": "分享已取消", "7": "分享链接已过期"}
            why = _scrub(info.get("forbid_reason") or "", (rc, sc))
            raise DriveError(reason.get(str(state)) or f"分享已失效 {why}".strip(), status=409)
        owner = str((data.get("userinfo") or {}).get("user_id") or "")
        return {**data, "title": str(info.get("share_title") or ""), "own": bool(owner) and owner == str(api.user_id)}

    def share_list(self, body: dict[str, Any]) -> dict[str, Any]:
        sc, rc = _share_args(body)
        cid = _cid(body.get("cid") or "0", root=True)
        offset = max(0, int(body.get("offset") or 0))
        with self._session("read") as api:
            data = self._snap(api, sc, rc, cid, offset, SHARE_PAGE)
        rows = [r for r in (data.get("list") or []) if isinstance(r, dict)]
        items = []
        for r in rows:
            fid, dcid = str(r.get("fid") or ""), str(r.get("cid") or "")
            is_dir = str(r["fc"]) == "0" if r.get("fc") is not None else not fid
            item_id = dcid if is_dir else fid
            if item_id.isdigit() and item_id != "0":
                items.append({"id": item_id, "name": str(r.get("n") or ""), "is_dir": is_dir, "size": r.get("s") or 0})
        count = int(data.get("count") or len(rows))
        return {"title": data["title"], "own": data["own"], "items": items, "count": count,
                "next_offset": offset + len(rows), "has_more": bool(rows) and offset + len(rows) < count}

    def share_receive(self, body: dict[str, Any]) -> dict[str, Any]:
        cid = _cid(body.get("cid"))
        sc, rc = _share_args(body)
        raw = body.get("ids") if isinstance(body.get("ids"), list) else []
        ids = list(dict.fromkeys(str(x) for x in raw if isinstance(x, str) and re.fullmatch(r"[1-9]\d{0,19}", x)))
        if not ids or len(ids) != len(set(map(str, raw))):
            raise DriveError("请勾选要转存的内容", status=400)
        if len(ids) > MAX_RECEIVE:
            raise DriveError(f"超出数量限制：一次最多转存 {MAX_RECEIVE} 项，请分批勾选", status=400)

        def send(new: list[int]) -> list[dict[str, str]]:
            batch = [ids[i] for i in new]
            with self._session("write") as api:
                self._confirmed_target(api, body, cid)
                if self._snap(api, sc, rc, "0", 0, 1)["own"]:
                    raise DriveError("这是你自己账号创建的分享，文件已经在你的网盘里，无需转存", status=409)
                try:
                    resp = self._call(api, "share_receive", lambda c: c.share_receive(sc, rc, batch, cid))
                except _Rejected as exc:
                    status, msg = "failed", str(exc)
                except _Unknown as exc:
                    status, msg = "unknown", f"{_UNKNOWN_TEXT}。{exc}"
                else:
                    if _ok(resp):
                        status, msg = "added", f"已转存 {len(batch)} 项"
                        self.drive.invalidate_target_dir(cid)
                    elif _code(resp) == _EXISTS_SHARE or "无需重复接收" in _raw_msg(resp):
                        status, msg = "exists", _ERRORS[_EXISTS_SHARE]
                    elif resp.get("state") is not None or _code(resp):
                        status, msg = "failed", _explain(resp, (rc, sc))
                    else:
                        status, msg = "unknown", _UNKNOWN_TEXT
            return [{"status": status, "message": msg}] * len(batch)

        done = self._submit([_key("share", sc, cid, i) for i in ids], body.get("resubmit") is True, send)  # 逐项记，部分重叠也拦
        fresh, old = [r for r in done if not r.get("repeat")], [r for r in done if r.get("repeat")]
        one = dict(fresh[0] if fresh else next((r for r in old if r["status"] == "unknown"), old[0]))
        if fresh and old:
            one.update(repeat=True, message=f"{one['message']}；另有 {len(old)} 项此前已提交，没有重发")
        return {"results": [one]}

    # ------------------------------------------------------------ 我的分享列表与取消

    def share_my_list(self, body: dict[str, Any]) -> dict[str, Any]:
        offset = max(0, int(body.get("offset") or 0))
        limit = max(1, min(int(body.get("limit") or 50), 200))
        with self._session("read") as api:
            resp = self._read(api, "share_my_list", lambda c: c.share_my_list(offset=offset, limit=limit))
        rows = [r for r in (resp.get("list") or []) if isinstance(r, dict)]
        items = []
        for r in rows:
            sc = str(r.get("share_code") or "").strip()
            rc = str(r.get("receive_code") or "").strip()
            base_url = str(r.get("share_url") or (f"https://115cdn.com/s/{sc}" if sc else "")).strip()
            full_url = f"{base_url}?password={rc}" if (base_url and rc and "password=" not in base_url) else base_url
            try:
                state_i = int(r.get("share_state")) if r.get("share_state") is not None else -1
            except (TypeError, ValueError):
                state_i = -1
            try:
                ex_time = int(r.get("share_ex_time") if r.get("share_ex_time") is not None else -1)
            except (TypeError, ValueError):
                ex_time = -1
            try:
                recv_lim = int(r.get("receive_user_limit") or 0)
            except (TypeError, ValueError):
                recv_lim = 0
            items.append({
                "share_code": sc,
                "receive_code": rc,
                "title": str(r.get("share_title") or ""),
                "size": int(r.get("file_size") or 0),
                "create_time": int(r.get("create_time") or 0),
                "expire_time": ex_time,
                "duration": str(r.get("share_duration") if r.get("share_duration") is not None else "-1"),
                "state": state_i,
                "state_text": str(r.get("share_state_text") or ""),
                "receive_count": int(r.get("receive_count") or 0),
                "receive_limit": recv_lim,
                "share_url": base_url,
                "copy_url": full_url,
                "is_dir": str(r.get("file_category")) == "0" or int(r.get("folder_count") or 0) > 0,
            })
        count = int(resp.get("count") or len(rows))
        return {"items": items, "count": count, "offset": offset, "limit": limit}

    def share_cancel(self, body: dict[str, Any]) -> dict[str, Any]:
        sc = str(body.get("share_code") or "").strip()
        if not re.fullmatch(r"[0-9a-zA-Z]{1,40}", sc):
            raise DriveError("分享码格式错误", status=400)
        key = _key("share_cancel", sc)
        with self._lock:
            if key in self._busy:
                raise DriveError("正在取消分享中", status=409, extra={"submitted": "pending"})
            self._busy.add(key)
        try:
            with self._session("write") as api:
                try:
                    resp = self._call(api, "share_cancel", lambda c: c.share_cancel(sc))
                except _Rejected as exc:
                    return {"status": "failed", "message": str(exc)}
                except _Unknown:
                    return {"status": "unknown", "message": "取消结果不明，请刷新分享列表确认"}
            if _ok(resp):
                return {"status": "cancelled", "message": "已取消分享（原文件保留）"}
            return {"status": "failed", "message": _explain(resp, (sc,))}
        finally:
            with self._lock:
                self._busy.discard(key)
