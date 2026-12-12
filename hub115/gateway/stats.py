# -*- coding: utf-8 -*-
"""
302 网关轻量运行统计（100% 纯标准库，线程安全）。

  - 按小时分桶记录请求数 / 缓存命中 / 未命中 / 失败（保留 31 天，供面板 24h/7d/30d 活跃时间线）；
  - 按客户端类型（User-Agent 归类）累计请求；
  - 保留最近 300 条 302 事件明细；
  - 每 60 秒及停机时原子落盘到 JSON（重启后自动恢复），绝不写 SQLite（网关保持只读库）。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Optional

_KEEP_HOURS = 31 * 24
_RECENT_MAX = 300

_UA_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"Lavf|ffprobe|ffmpeg", re.I), "Emby ffprobe (MediaInfo)"),
    (re.compile(r"RodelPlayer", re.I), "小幻影视"),
    (re.compile(r"Infuse", re.I), "Infuse"),
    (re.compile(r"VidHub", re.I), "VidHub"),
    (re.compile(r"SenPlayer", re.I), "SenPlayer"),
    (re.compile(r"Forward", re.I), "Forward"),
    (re.compile(r"Hills", re.I), "Hills"),
    (re.compile(r"Yamby", re.I), "Yamby"),
    (re.compile(r"AfuseKt", re.I), "AfuseKt"),
    (re.compile(r"Fileball|Filebar", re.I), "Fileball"),
    (re.compile(r"PotPlayer", re.I), "PotPlayer"),
    (re.compile(r"IINA", re.I), "IINA"),
    (re.compile(r"nPlayer", re.I), "nPlayer"),
    (re.compile(r"Emby.*Android|AndroidTV", re.I), "Emby for Android"),
    (re.compile(r"Emby.*(iOS|iPhone|iPad)", re.I), "Emby for iOS"),
    (re.compile(r"Emby Theater|Emby.*Windows", re.I), "Emby Theater"),
    (re.compile(r"Emby", re.I), "Emby"),
    (re.compile(r"Kodi", re.I), "Kodi"),
    (re.compile(r"libmpv|mpv", re.I), "mpv"),
    (re.compile(r"VLC", re.I), "VLC"),
    (re.compile(r"ExoPlayer|okhttp", re.I), "Android ExoPlayer"),
    (re.compile(r"AppleCoreMedia|AVPlayer", re.I), "Apple AVPlayer"),
    (re.compile(r"curl|wget|python", re.I), "CLI / 脚本"),
    (re.compile(r"Chrome|Safari|Firefox|Edg", re.I), "浏览器"),
)


def classify_ua(ua: str) -> str:
    s = str(ua or "")
    for pat, label in _UA_RULES:
        if pat.search(s):
            return label
    return "其他"


class GatewayStats:
    def __init__(self, persist_path: Optional[Path] = None, *, flush_interval: float = 60.0):
        self._lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._persist_path = persist_path
        self._flush_interval = max(10.0, float(flush_interval))
        self._hours: dict[int, dict[str, int]] = {}
        self._ua: dict[str, dict[str, int]] = {}
        self._status: dict[str, int] = {}
        self._recent: deque[dict[str, Any]] = deque(maxlen=_RECENT_MAX)
        self._started_at = time.time()
        self._dirty = False
        self._stop = threading.Event()
        self._load()
        self._flusher: Optional[threading.Thread] = None
        if self._persist_path is not None:
            self._flusher = threading.Thread(target=self._flush_loop, name="hub115-gw-stats", daemon=True)
            self._flusher.start()

    # ------------------------------------------------------------ 记录
    def record(
        self,
        *,
        status: int,
        hit: Optional[bool],
        ua: str,
        pickcode: str = "",
        name: str = "",
        ms: int = 0,
        route: str = "",
        method: str = "GET",
        client: str = "",
    ) -> None:
        now = time.time()
        hour = int(now // 3600) * 3600
        ua_label = classify_ua(ua)
        ok = 200 <= int(status) < 400
        with self._lock:
            b = self._hours.setdefault(hour, {"req": 0, "hit": 0, "miss": 0, "err": 0})
            b["req"] += 1
            if ok:
                b["hit" if hit else "miss"] += 1
            else:
                b["err"] += 1
            u = self._ua.setdefault(ua_label, {"req": 0, "err": 0})
            u["req"] += 1
            if not ok:
                u["err"] += 1
            sk = str(int(status))
            self._status[sk] = self._status.get(sk, 0) + 1
            self._recent.append(
                {
                    "ts": int(now),
                    "status": int(status),
                    "hit": bool(hit) if hit is not None else None,
                    "ms": int(ms),
                    "method": method,
                    "pickcode": pickcode,
                    "name": name,
                    "ua": str(ua or "")[:160],
                    "client_type": ua_label,
                    "route": route,
                    "client": client,
                }
            )
            self._dirty = True
            if len(self._hours) > _KEEP_HOURS + 48:
                self._prune_locked(now)

    def _prune_locked(self, now: float) -> None:
        cutoff = int(now // 3600) * 3600 - _KEEP_HOURS * 3600
        for k in [k for k in self._hours if k < cutoff]:
            self._hours.pop(k, None)

    # ------------------------------------------------------------ 查询
    def snapshot(self, *, recent_limit: int = 100) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            hours = sorted(self._hours.items())
            ua = dict(self._ua)
            status = dict(self._status)
            recent = list(self._recent)[-max(0, int(recent_limit)) :]
        tot = {"req": 0, "hit": 0, "miss": 0, "err": 0}
        last24 = {"req": 0, "hit": 0, "miss": 0, "err": 0}
        cut24 = int(now // 3600) * 3600 - 23 * 3600
        for h, b in hours:
            for k in tot:
                tot[k] += int(b.get(k, 0))
                if h >= cut24:
                    last24[k] += int(b.get(k, 0))
        recent.reverse()
        return {
            "started_at": int(self._started_at),
            "now": int(now),
            "totals": tot,
            "last24h": last24,
            "hours": [{"t": h, **b} for h, b in hours],
            "user_agents": sorted(
                ({"label": k, **v} for k, v in ua.items()), key=lambda x: x["req"], reverse=True
            ),
            "status_codes": status,
            "recent": recent,
        }

    # ------------------------------------------------------------ 持久化
    def _load(self) -> None:
        p = self._persist_path
        if p is None or not p.is_file():
            return
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            self._hours = {int(k): {kk: int(vv) for kk, vv in v.items()} for k, v in (raw.get("hours") or {}).items()}
            self._ua = {str(k): {kk: int(vv) for kk, vv in v.items()} for k, v in (raw.get("ua") or {}).items()}
            self._status = {str(k): int(v) for k, v in (raw.get("status") or {}).items()}
            for ev in (raw.get("recent") or [])[-_RECENT_MAX:]:
                if isinstance(ev, dict):
                    self._recent.append(ev)
        except Exception:
            pass

    def flush(self) -> None:
        p = self._persist_path
        if p is None:
            return
        with self._flush_lock:
            with self._lock:
                if not self._dirty:
                    return
                payload = {
                    "version": 1,
                    "saved_at": int(time.time()),
                    "hours": {str(k): dict(v) for k, v in self._hours.items()},
                    "ua": {str(k): dict(v) for k, v in self._ua.items()},
                    "status": dict(self._status),
                    "recent": list(self._recent),
                }
                self._dirty = False
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
                tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, p)
            except Exception:
                with self._lock:
                    self._dirty = True

    def _flush_loop(self) -> None:
        while not self._stop.wait(self._flush_interval):
            self.flush()

    def close(self) -> None:
        self._stop.set()
        self.flush()


__all__ = ["GatewayStats", "classify_ua"]
