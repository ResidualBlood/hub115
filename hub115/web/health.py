# -*- coding: utf-8 -*-
"""/health 组件状态：只读本地记录并归为脱敏枚举；不发 115 请求、不写库、不等锁，读不到报 unknown。"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import time
import urllib.parse
from functools import cache
from pathlib import Path
from typing import Any

from api115.auth import default_cookie_path, parse_cookie_meta
from api115.errors import COOKIE_UNCONFIRMED
from api115.ratelimit import risk_pause_path
from api115.utils import LOGIN_PAT

from ..core.config import HubConfig

_AUTH_FAIL = re.compile(
    LOGIN_PAT.pattern + r"|登录已失效|Cookie 可能已失效|Cookie \S+ (?:失败 \(HTTP 401\)|HTTP 异常.*\b401\b)"
    r"|cookie 无效或已过期.*(?:HTTP\s*|code=)401\b",
    re.I,
)
_TASK_STATES = {
    "ok": "ok", "partial": "partial", "tripped": "tripped", "stopped": "stopped",
    "failed": "failed", "lock_busy": "failed", "config_error": "failed",
}
_LIFE_ERROR_STREAK = 3


def _auth_failed(error: str) -> bool:
    # 产生处已标明“没问到 115”的，其后附带的网络报错原文里即使有 99 之类也不算
    return COOKIE_UNCONFIRMED not in error and bool(_AUTH_FAIL.search(error))


def _read_cookie(cfg: HubConfig) -> tuple[str, float] | None:
    raw_path = str(cfg.account.cookie_path or "").strip()
    path = Path(raw_path).expanduser() if raw_path else default_cookie_path()
    try:
        mtime = path.stat().st_mtime
    except FileNotFoundError:
        return None
    raw = path.read_text(encoding="utf-8", errors="ignore").strip()
    if not all(re.search(rf"\b{k}=\s*[^;\s]", raw) for k in ("UID", "CID", "SEID")):
        return None
    return parse_cookie_meta(raw)[0] or "", mtime


def _read_db(cfg: HubConfig, timeout: float = 0) -> tuple[dict[str, Any], dict[str, str]]:
    # 不用 core.db.connect：它的 busy_timeout 为 30 秒
    uri = f"file:{urllib.parse.quote(cfg.db_path.resolve().as_posix(), safe='/:')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=timeout)
    try:
        conn.row_factory = sqlite3.Row
        state = dict(conn.execute("SELECT * FROM life_state WHERE id = 1").fetchone())
        flags = {r["name"]: r["life_flag"] for r in conn.execute("SELECT name, life_flag FROM mappings")}
        return state, flags
    finally:
        conn.close()


def _read_history(path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    if not isinstance(data, list) or not all(isinstance(h, dict) for h in data):
        raise ValueError("task history is not a list of records")
    return data


def _life(cfg: HubConfig, cookie, db) -> str:
    names = [m.name for m in cfg.mappings if m.enabled]
    if not cfg.life.enabled or not names:
        return "disabled"
    st, flags = db()
    held = sum(flags.get(n) == "held" for n in names)
    if st["paused"] or st["status"] in ("tripped", "paused", "flood", "disabled") or held == len(names):
        return "stopped"
    last_error = st["last_error"] or ""
    if st["needs_full"] and last_error:
        return "error"
    if st["status"] in ("error", "backoff"):
        transient = (
            (st["status"] == "backoff" and not _auth_failed(last_error))
            or (st["status"] == "error" and COOKIE_UNCONFIRMED in last_error)
        )
        if not transient or int(st.get("fail_streak") or 0) >= _LIFE_ERROR_STREAK:
            return "error"
    if held:
        return "partial"
    ck = cookie()
    stale = st["last_poll_at"] < time.time() - max(3600, 10 * cfg.life.interval)
    return "unknown" if stale or not ck or ck[0] != st["uid"] else "ok"


def _master_cookie(cookie, db, history) -> str:
    """没有专门的登录状态记录：比较晚于 Cookie 文件的最近一次成功与最近一次登录失败。"""
    ck = cookie()
    if not ck:
        return "missing"
    uid, mtime = ck
    st = db()[0]
    good, bad = [0], [0]
    if st["uid"] == uid:
        good.append(st["last_poll_at"])
    # yield / paused 会保留上一次的错误
    if st["uid"] in (uid, "") and st["status"] in ("error", "backoff", "yield", "paused"):
        if _auth_failed(st["last_error"] or ""):
            bad.append(st["updated_at"])
    for rec in history():
        ts, calls = rec.get("finished_at"), rec.get("api_calls", 0)
        if not isinstance(ts, (int, float)) or not isinstance(calls, int):
            raise ValueError("task record fields have unexpected types")
        if _auth_failed(str(rec.get("fatal_error") or "")):
            bad.append(ts)
        elif rec.get("status") == "ok" and calls:
            good.append(ts)
    # 记录时间只到秒：与 Cookie 改写同一秒的旧记录不算数
    if max(bad) >= mtime and max(bad) >= max(good):
        return "invalid"
    recent = max(good) >= max(mtime, time.time() - 86400)
    return "ok" if recent and st["status"] not in ("error", "backoff") else "unknown"


def _last_task(history) -> str:
    records = history()
    return _TASK_STATES.get(records[0].get("status"), "unknown") if records else "none"


def _risk_pause() -> str:
    try:
        until = float(risk_pause_path().read_text(encoding="ascii"))
    except FileNotFoundError:
        return "none"
    now = time.time()
    if not math.isfinite(until) or until > now + 86400:
        return "unknown"
    return "active" if until > now else "none"


def components(cfg: HubConfig, history_path: Path) -> dict[str, str]:
    cookie = cache(lambda: _read_cookie(cfg))
    db = cache(lambda: _read_db(cfg))
    history = cache(lambda: _read_history(history_path))
    checks = {
        "life": lambda: _life(cfg, cookie, db),
        "master_cookie": lambda: _master_cookie(cookie, db, history),
        "last_task": lambda: _last_task(history),
        "risk_pause": _risk_pause,
    }
    out: dict[str, str] = {}
    for name, check in checks.items():
        try:
            out[name] = check()
        except Exception:  # 健康检查不得因单项读取失败而报错
            out[name] = "unknown"
    return out
