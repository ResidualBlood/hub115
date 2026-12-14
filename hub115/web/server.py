# -*- coding: utf-8 -*-
"""
hub115 Web 管理面板（100% 纯标准库 ThreadingHTTPServer + 原生 HTML/CSS/JS 单页应用，零前端构建、零 CDN）。

页面分区：
  Phase 1  控制台总览 / 映射管理 / 任务与实时日志 / 系统日志 / 系统设置（含定时计划）
  Phase 2  播放网关监控（活跃时间线、客户端分布、最近 302 事件）+ 小号负载均衡池（预留只读视图）

安全：
  - 单管理员密码登录（PBKDF2 + HMAC 签名会话 Cookie，HttpOnly + SameSite=Strict）；
  - 所有写操作需携带自定义请求头 X-Hub115（阻断跨站表单伪造）；
  - 对外输出屏蔽 Emby API Key；绝不读取或输出 115 Cookie / Token 内容。
"""

from __future__ import annotations

import base64
import html
import http.server
import ipaddress
import json
import mimetypes
import os
import secrets
import signal
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from logging import Logger
from pathlib import Path
from typing import Any, Optional

from api115 import (
    NativeCookieClient,
    P115Gate,
    default_auth_cookie_path,
    default_cookie_path,
    default_open_token_path,
    load_or_mint_open_client,
    parse_cookie_meta,
    read_open_token_file,
    write_cookie_atomic,
)
from api115.client import P115ApiClient
from api115.life import BEHAVIOR_TYPE_TO_NAME

from .. import __version__
from ..core.config import MAPPING_GROUPS, ConfigError, HubConfig, load_config
from ..core.cronexpr import CronError, parse_cron
from ..core.db import connect, get_status_summary, life_set_state, transaction, utc_now_iso
from ..core.locks import AccountLockBusyError, LifeSingletonBusyError, WriteLockBusyError
from ..playback.accounts import AccountManager, mask_uid
from ..proxy.emby import EmbyBridge
from ..sync.life import LifeEngine, get_life_status_snapshot
from ..sync.remote import tree_cache_mtime
from ..vault import Vault
from .auth import COOKIE_NAME, AuthStore
from .config_store import ConfigStore
from .life_runner import LifeRunner
from .logs import clear_logs, read_system_logs
from .scheduler import Scheduler, schedule_next_runs
from .sysmon import SysMonitor
from .tasks import TaskBusyError, TaskManager, TaskRecord, TaskSpec

_LIFE_TYPE_ZH: dict[int, str] = {
    1: "上传图片",
    2: "上传/秒传",
    5: "移动图片",
    6: "移动",
    11: "媒体上传",
    14: "接收/转存",
    17: "新建目录",
    18: "复制目录",
    20: "目录改名",
    22: "删除",
    23: "复制文件",
    24: "文件改名",
}

_LIFE_ACTION_ZH: dict[str, str] = {
    "upsert_video": "新增/更新 STRM",
    "upsert_subtitle": "匹配外挂字幕",
    "delete_file": "删除 STRM",
    "delete_dir": "删除目录",
    "delete_filtered": "改名后过滤移除",
    "new_dir": "新建目录",
    "rename_dir": "目录改名",
    "move_dir": "目录移动",
    "cross_move_dir": "跨库移植目录",
    "dir_moved_out": "移出监控目录",
    "file_moved_out": "移出监控目录",
    "dir_excluded": "进入过滤规则",
    "dir_unexcluded_pull": "恢复受控·补拉子树",
    "dir_receive_files_pull": "接收目录·补拉子树",
    "dir_copy_folder_pull": "复制目录·补拉子树",
    "dir_move_in_pull": "外部移入·补拉子树",
    "dir_restored_in_batch": "批内移回还原",
    "root_renamed": "根目录改名告警",
    "root_deleted": "根目录删除熔断",
    "unknown_type_relist": "未知事件·重列目录",
    "ambiguous_relist": "重列目录确认",
}

STATIC_DIR = Path(__file__).resolve().parent / "static"
REPO_ROOT = Path(__file__).resolve().parent.parent.parent

GROUP_LABELS = {"daily": "日常热区", "movies": "电影库", "series": "剧集库", "others": "其他"}


_AVATAR_PALETTE: tuple[tuple[str, str], ...] = (
    ("#3b82f6", "#6366f1"),
    ("#8b5cf6", "#ec4899"),
    ("#06b6d4", "#2563eb"),
    ("#10b981", "#059669"),
    ("#f59e0b", "#ef4444"),
    ("#14b8a6", "#0284c7"),
)


def _ip_region_hint(ip_str: str) -> str:
    s = str(ip_str or "").strip()
    if not s:
        return "未知位置"
    try:
        ip = ipaddress.ip_address(s)
        if ip.is_loopback:
            return "本机"
        if ip.is_private or ip.is_link_local:
            return "局域网"
        return "公网"
    except ValueError:
        return "未知位置"


def _fallback_avatar_svg(name: str, uid: str) -> bytes:
    ch = (str(name or "").strip()[:1] or "U").upper()
    idx = sum(ord(c) for c in (uid or name or "u")) % len(_AVATAR_PALETTE)
    c1, c2 = _AVATAR_PALETTE[idx]
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
        f'<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0%" stop-color="{c1}"/><stop offset="100%" stop-color="{c2}"/></linearGradient></defs>'
        f'<rect width="64" height="64" rx="32" fill="url(#g)"/>'
        f'<text x="32" y="34" text-anchor="middle" dominant-baseline="central" '
        f'fill="#fff" font-family="system-ui,-apple-system,sans-serif" font-size="26" font-weight="700">'
        f'{html.escape(ch)}</text></svg>'
    )
    return svg.encode("utf-8")


_LIB_TYPE_LABELS: dict[str, str] = {
    "movies": "影片",
    "tvshows": "电视节目",
    "music": "音乐",
    "homevideos": "家庭视频",
    "musicvideos": "音乐视频",
    "books": "电子书",
    "boxsets": "合集",
    "playlists": "播放列表",
    "mixed": "混合内容",
    "": "混合内容",
}


def _norm_dir_path(p: str) -> str:
    s = str(p or "").strip().replace("\\", "/")
    while len(s) > 1 and s.endswith("/"):
        s = s[:-1]
    return s


def _fallback_library_svg(name: str, ctype: str = "") -> bytes:
    title = str(name or "媒体库").strip()[:16]
    sub = _LIB_TYPE_LABELS.get(str(ctype or "").lower(), "媒体库")
    idx = sum(ord(c) for c in (title or "L")) % len(_AVATAR_PALETTE)
    c1, c2 = _AVATAR_PALETTE[idx]
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 360">'
        f'<defs><linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0%" stop-color="#0f172a"/><stop offset="55%" stop-color="#172033"/>'
        f'<stop offset="100%" stop-color="{c1}" stop-opacity="0.45"/></linearGradient>'
        f'<radialGradient id="glow" cx="82%" cy="28%" r="58%">'
        f'<stop offset="0%" stop-color="{c2}" stop-opacity="0.45"/>'
        f'<stop offset="100%" stop-color="{c2}" stop-opacity="0"/></radialGradient></defs>'
        f'<rect width="640" height="360" fill="url(#bg)"/>'
        f'<rect width="640" height="360" fill="url(#glow)"/>'
        f'<rect x="44" y="108" width="38" height="4" rx="2" fill="{c1}"/>'
        f'<text x="44" y="164" fill="#f8fafc" font-family="system-ui,-apple-system,PingFang SC,Microsoft YaHei,sans-serif" '
        f'font-size="42" font-weight="700">{html.escape(title)}</text>'
        f'<text x="44" y="206" fill="#94a3b8" font-family="system-ui,-apple-system,PingFang SC,Microsoft YaHei,sans-serif" '
        f'font-size="20" font-weight="500">{html.escape(sub)}</text>'
        f'</svg>'
    )
    return svg.encode("utf-8")


def _json_default(o: Any) -> Any:
    if isinstance(o, Path):
        return str(o)
    if isinstance(o, (set, frozenset, tuple)):
        return list(o)
    return str(o)


class WebApp:
    def __init__(self, cfg: HubConfig, logger: Logger):
        self.cfg = cfg
        self.log = logger
        self._cfg_lock = threading.Lock()
        self.store = ConfigStore(cfg.config_path)
        self.auth = AuthStore(cfg.db_path.parent / "web_auth.json")
        # 确保 SQLite 升级到 schema v2
        conn0 = connect(cfg.db_path, readonly=False)
        conn0.close()
        self.vault = Vault(cfg.proxy.vault_key_path)
        self.accounts = AccountManager(cfg, self.vault, logger=self.log.info)
        self.emby = EmbyBridge(cfg, self.vault)
        self._summary_cache: tuple[float, Optional[dict[str, Any]]] = (0.0, None)
        self._summary_lock = threading.Lock()
        self.tasks = TaskManager(
            config_path=cfg.config_path,
            data_dir=cfg.db_path.parent,
            log_dir=cfg.log_dir,
            repo_root=REPO_ROOT,
            logger=self.log.info,
            on_finish=self._on_task_finish,
        )
        self.scheduler = Scheduler(lambda: self.cfg, self.tasks, logger=self.log.info)
        self.life_runner = LifeRunner(
            lambda: self.cfg,
            self.tasks,
            REPO_ROOT,
            logger=self.log.info,
            on_applied=self._invalidate_summary,
        )
        self.sysmon = SysMonitor(cfg.db_path.parent)
        self.started_at = time.time()

    def _invalidate_summary(self) -> None:
        with self._summary_lock:
            self._summary_cache = (0.0, None)

    # ------------------------------------------------------------ 配置（加锁从最新磁盘重读防并发写回退）
    def reload_cfg(self, new_cfg: Optional[HubConfig] = None) -> HubConfig:
        with self._cfg_lock:
            # 始终以磁盘最新文件为准（若 store 刚提交完），彻底消除并发保存 A/B 交错导致的内存配置回退
            self.cfg = load_config(self.cfg.config_path) if self.cfg.config_path.is_file() else (new_cfg or self.cfg)
            self.accounts.cfg = self.cfg
            self.emby.cfg = self.cfg
            self._summary_cache = (0.0, None)
            self.notify_proxy_reload()
            if self.cfg.life.enabled:
                self.life_runner.kick(force=False)
            return self.cfg

    def _on_task_finish(self, rec: TaskRecord) -> None:
        with self._summary_lock:
            self._summary_cache = (0.0, None)
        if self.cfg.life.enabled:
            self.life_runner.kick(force=False)

    def life_status_view(self, *, recent_limit: int = 50) -> dict[str, Any]:
        snap = get_life_status_snapshot(self.cfg, recent_limit=recent_limit)
        for ev in snap["recent_events"]:
            et = int(ev.get("type") or 0)
            ev["type_label"] = _LIFE_TYPE_ZH.get(et, BEHAVIOR_TYPE_TO_NAME.get(et, f"事件#{et}"))
            ev["action_label"] = _LIFE_ACTION_ZH.get(str(ev.get("action") or ""), str(ev.get("action") or ""))
        snap["config"] = {
            "enabled": self.cfg.life.enabled,
            "interval": self.cfg.life.interval,
            "channel": self.cfg.life.channel,
            "auto_full": self.cfg.life.auto_full,
            "emby_delay": self.cfg.life.emby_delay,
        }
        snap["runner"] = self.life_runner.status_view()
        return snap

    # ------------------------------------------------------------ 数据库汇总
    def db_summary(self, *, force: bool = False) -> Optional[dict[str, Any]]:
        with self._summary_lock:
            ts, data = self._summary_cache
            if not force and data is not None and time.time() - ts < 30:
                return data
            if not self.cfg.db_path.is_file():
                return None
            conn = connect(self.cfg.db_path, readonly=True)
            try:
                data = get_status_summary(conn)
                runs = conn.execute(
                    "SELECT id, started_at, finished_at, mappings, status, stats_json, api_calls, error "
                    "FROM sync_runs ORDER BY id DESC LIMIT 20"
                ).fetchall()
                runs_out: list[dict[str, Any]] = []
                for r in runs:
                    try:
                        stats = json.loads(r["stats_json"] or "{}")
                    except Exception:
                        stats = {}
                    totals: dict[str, int] = {}
                    for v in stats.values():
                        if isinstance(v, dict):
                            for k, n in v.items():
                                if isinstance(n, int):
                                    totals[k] = totals.get(k, 0) + n
                    try:
                        names = json.loads(r["mappings"] or "[]")
                    except Exception:
                        names = []
                    runs_out.append(
                        {
                            "id": r["id"],
                            "started_at": r["started_at"],
                            "finished_at": r["finished_at"],
                            "mappings": names,
                            "status": r["status"],
                            "api_calls": r["api_calls"],
                            "error": r["error"],
                            "totals": totals,
                        }
                    )
                data["sync_runs"] = runs_out
                data["workers"] = self.accounts.public_account_list(kinds=("pool", "relay"))
            finally:
                conn.close()
            data["db_size"] = self.cfg.db_path.stat().st_size
            self._summary_cache = (time.time(), data)
            return data

    def mapping_views(self, summary: Optional[dict[str, Any]]) -> list[dict[str, Any]]:
        by_name = {m["name"]: m for m in (summary or {}).get("mappings", [])}
        out: list[dict[str, Any]] = []
        for m in self.cfg.mappings:
            out.append(
                {
                    "name": m.name,
                    "label": m.label,
                    "display": m.display_name,
                    "group": m.group,
                    "effective_group": m.effective_group,
                    "enabled": m.enabled,
                    "cloud": m.cloud,
                    "local_root": str(m.local_root),
                    "emby_root": m.emby_root,
                    "subtitles": m.subtitles,
                    "files_type_filter": m.files_type_filter,
                    "adopt_existing_strm": m.adopt_existing_strm,
                    "cache_ts": int(tree_cache_mtime(self.cfg, m.name) or 0),
                    "db": by_name.get(m.name),
                }
            )
        return out

    def overview(self) -> dict[str, Any]:
        summary = self.db_summary()
        maps = self.mapping_views(summary)
        totals = {
            "mappings": len(maps),
            "enabled": sum(1 for m in maps if m["enabled"]),
            "videos": 0,
            "bytes": 0,
            "synced": 0,
            "legacy": 0,
            "subtitles": 0,
            "dirs": 0,
        }
        for m in maps:
            db = m["db"] or {}
            v = db.get("videos") or {}
            totals["videos"] += int(v.get("total") or 0)
            totals["bytes"] += int(v.get("bytes") or 0)
            bs = v.get("by_state") or {}
            totals["synced"] += int(bs.get("synced") or 0)
            totals["legacy"] += int(bs.get("legacy") or 0)
            totals["subtitles"] += int((db.get("subtitles") or {}).get("total") or 0)
            totals["dirs"] += int(db.get("dirs") or 0)
        return {
            "version": __version__,
            "now": int(time.time()),
            "started_at": int(self.started_at),
            "config_path": str(self.cfg.config_path),
            "base_url": self.cfg.base_url,
            "db_path": str(self.cfg.db_path),
            "db_exists": self.cfg.db_path.is_file(),
            "db_size": (summary or {}).get("db_size", 0),
            "schema_version": (summary or {}).get("schema_version"),
            "emby_enabled": self.cfg.emby.enabled,
            "sync_policy": {
                "subtitles": self.cfg.subtitles.enabled,
                "emby": self.cfg.emby.enabled,
                "adopt": self.cfg.safety.adopt_existing_strm,
                "preserve_mtime": self.cfg.safety.preserve_mtime_on_rewrite,
                "prune_orphan": self.cfg.safety.prune_orphan_strm,
            },
            "warnings": list(self.cfg.warnings),
            "totals": totals,
            "mappings": maps,
            "groups": [{"key": g, "label": GROUP_LABELS.get(g, g)} for g in self._all_groups()],
            "schedules": schedule_next_runs(self.cfg),
            "task": self.tasks.current(),
            "history": self.tasks.history(15),
            "sync_runs": (summary or {}).get("sync_runs", []),
            "phase2_pool": (summary or {}).get("phase2_pool", {}),
            "master": self.master_status(live=False),
            "life": self._life_overview_brief(),
        }

    def _life_overview_brief(self) -> dict[str, Any]:
        snap = get_life_status_snapshot(self.cfg, recent_limit=0)
        st = snap["state"]
        rv = self.life_runner.status_view()
        return {
            "enabled": self.cfg.life.enabled,
            "running": rv["running"],
            "status": str(st.get("status") or "idle"),
            "paused": int(st.get("paused") or 0),
            "needs_full": int(st.get("needs_full") or 0),
            "today_applied": snap["today_applied"],
            "emby_pending": snap["emby_pending"],
            "has_flags": bool(snap["mapping_flags"]),
            "monitored_count": len(snap["monitored_mappings"]),
        }

    # -------------------------------------------------------- 主账号（大号冷库）状态与网页扫码绑定
    def _master_paths(self) -> tuple[Path, Optional[Path], Path]:
        acc = self.cfg.account
        work_p = Path(acc.cookie_path).expanduser() if str(acc.cookie_path or "").strip() else default_cookie_path()
        auth_cfg = acc.auth_cookie_path
        if auth_cfg is False or auth_cfg == "":
            auth_p: Optional[Path] = None
        elif isinstance(auth_cfg, str) and auth_cfg.strip():
            auth_p = Path(auth_cfg).expanduser()
        else:
            det = default_auth_cookie_path()
            auth_p = det if det is not None else (work_p.parent / "cookies-115-auth.txt")
        open_p = default_open_token_path(work_p, str(acc.open_token_path or ""))
        return work_p, auth_p, open_p

    @staticmethod
    def _inspect_cookie_file(path: Optional[Path]) -> dict[str, Any]:
        if path is None or not path.is_file():
            return {"configured": False, "path": str(path) if path else "", "uid_masked": "", "ssoent": "", "app": "", "updated_at": 0}
        try:
            raw = path.read_text(encoding="utf-8", errors="ignore").strip()
            if not raw or "UID=" not in raw or "CID=" not in raw or "SEID=" not in raw:
                return {"configured": False, "path": str(path), "uid_masked": "", "ssoent": "", "app": "", "updated_at": 0}
            uid, ssoent, app_name = parse_cookie_meta(raw)
            mtime = int(path.stat().st_mtime)
            return {
                "configured": True,
                "path": str(path),
                "uid": uid or "",
                "uid_masked": mask_uid(uid) if uid else "****",
                "ssoent": ssoent or "",
                "app": app_name or ssoent or "cookie",
                "updated_at": mtime,
            }
        except OSError:
            return {"configured": False, "path": str(path), "uid_masked": "", "ssoent": "", "app": "", "updated_at": 0}

    def _master_profile_path(self) -> Path:
        return self.cfg.db_path.parent / "master_profile.json"

    def _load_master_profile(self, expected_uid: str = "") -> dict[str, Any]:
        p = self._master_profile_path()
        if not p.is_file():
            return {}
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(d, dict):
                return {}
            if expected_uid and d.get("uid") and str(d["uid"]) != str(expected_uid):
                return {}
            return d
        except Exception:
            return {}

    def _save_master_profile(self, prof: dict[str, Any]) -> None:
        p = self._master_profile_path()
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(prof, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, p)
        except OSError:
            pass

    @staticmethod
    def _parse_vip_info(vip_info: Any) -> tuple[str, int, str, bool]:
        if not isinstance(vip_info, dict):
            return "", 0, "", False
        level = str(vip_info.get("level_name") or vip_info.get("name") or "").strip()
        try:
            exp = int(vip_info.get("expire") or 0)
        except (TypeError, ValueError):
            exp = 0
        now_ts = int(time.time())
        if exp >= 4102444800 or ("长期" in level) or ("永久" in level):
            return level or "长期VIP", exp, "永久有效", True
        if exp > now_ts:
            dt = datetime.fromtimestamp(exp, tz=timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
            return level or "VIP", exp, f"{dt} 到期", True
        if exp > 0:
            dt = datetime.fromtimestamp(exp, tz=timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
            return level or "VIP", exp, f"已过期 ({dt})", False
        return level or "普通用户", 0, "非 VIP", False

    def master_status(self, *, live: bool = False) -> dict[str, Any]:
        """返回大号（冷库主账号）配置摘要（永不输出明文 Cookie / Token）；live=True 时联网验活、查 VIP/空间并签发 OpenAPI。"""
        work_p, auth_p, open_p = self._master_paths()
        w = self._inspect_cookie_file(work_p)
        a = self._inspect_cookie_file(auth_p) if auth_p is not None else {"configured": False, "disabled": True, "path": "", "uid_masked": "", "ssoent": "", "app": "", "updated_at": 0}
        tok = read_open_token_file(open_p)
        open_ready = bool(tok and (tok.get("access_token") or tok.get("refresh_token")))
        open_updated = int(tok.get("updated_at") or 0) if isinstance(tok, dict) else 0

        prof = self._load_master_profile(expected_uid=str(w.get("uid") or ""))
        sp_total = int(prof.get("space_total") or 0)
        sp_used = int(prof.get("space_used") or 0)
        sp_remain = int(prof.get("space_remain") if prof.get("space_remain") is not None else max(0, sp_total - sp_used))
        out: dict[str, Any] = {
            "configured": bool(w["configured"]),
            "cookie_path": str(work_p),
            "uid_masked": w["uid_masked"],
            "ssoent": w["ssoent"],
            "app": w["app"],
            "updated_at": w["updated_at"],
            "open_ready": open_ready,
            "open_updated_at": open_updated,
            "auth_disabled": auth_p is None,
            "auth_configured": bool(a.get("configured")),
            "auth_uid_masked": a.get("uid_masked") or "",
            "auth_ssoent": a.get("ssoent") or "",
            "auth_app": a.get("app") or "",
            "user_name": str(prof.get("user_name") or ""),
            "vip_level": str(prof.get("vip_level") or ""),
            "vip_expire": int(prof.get("vip_expire") or 0),
            "vip_expire_text": str(prof.get("vip_expire_text") or ""),
            "vip_active": bool(prof.get("vip_active")),
            "space_total": sp_total,
            "space_used": sp_used,
            "space_remain": sp_remain,
            "profile_at": int(prof.get("checked_at") or 0),
            "live_checked": False,
            "live_ok": None,
            "live_error": "",
            "open_status": "",
        }
        if not live:
            return out
        if not w["configured"]:
            out["live_checked"] = True
            out["live_ok"] = False
            out["live_error"] = "尚未配置主账号 Cookie"
            return out

        gate = P115Gate(rate=min(2.5, max(0.5, float(self.cfg.account.rate or 2.5))))
        try:
            ck_str = work_p.read_text(encoding="utf-8").strip()
            cc = NativeCookieClient(ck_str, timeout=15.0)
            uid_int, _uk = cc.verify_cookie_live()
            uid_s = str(uid_int)
            out["uid_masked"] = mask_uid(uid_s)
            out["live_checked"] = True
            out["live_ok"] = True
            if not self.cfg.account.cookie_only:
                oc, ost = load_or_mint_open_client(
                    cc,
                    open_p,
                    app_id=self.cfg.account.open_app_id,
                    gate=gate,
                    logger=lambda m: self.log.info("%s", m),
                )
                out["open_status"] = ost
                out["open_ready"] = oc is not None
                tok2 = read_open_token_file(open_p)
                if isinstance(tok2, dict):
                    out["open_updated_at"] = int(tok2.get("updated_at") or 0)
            # 拉取昵称、VIP 到期时间与网盘总/已用/剩余空间并持久化缓存（无任何敏感信息）
            try:
                api = P115ApiClient(
                    cookie_path=work_p,
                    auth_cookie_path=False,
                    open_token_path=open_p,
                    open_app_id=self.cfg.account.open_app_id,
                    cookie_only=self.cfg.account.cookie_only,
                    gate=gate,
                    timeout=12.0,
                    logger=lambda m: self.log.info("%s", m),
                )
                user_name = out["user_name"]
                vip_level = out["vip_level"]
                vip_expire = out["vip_expire"]
                vip_expire_text = out["vip_expire_text"]
                vip_active = out["vip_active"]
                total = out["space_total"]
                used = out["space_used"]
                remain = out["space_remain"]

                if api.has_open:
                    uinfo = api.get_user_info()
                    ud = uinfo.get("data") if isinstance(uinfo, dict) and isinstance(uinfo.get("data"), dict) else {}
                    if ud.get("user_name"):
                        user_name = str(ud["user_name"]).strip()
                    if isinstance(ud.get("vip_info"), dict):
                        vip_level, vip_expire, vip_expire_text, vip_active = self._parse_vip_info(ud["vip_info"])
                    rt_sp = ud.get("rt_space_info") if isinstance(ud.get("rt_space_info"), dict) else {}
                    if isinstance(rt_sp.get("all_total"), dict):
                        total = int(rt_sp["all_total"].get("size") or 0)
                    if isinstance(rt_sp.get("all_use"), dict):
                        used = int(rt_sp["all_use"].get("size") or 0)
                    if isinstance(rt_sp.get("all_remain"), dict):
                        remain = int(rt_sp["all_remain"].get("size") or max(0, total - used))
                    elif total > 0:
                        remain = max(0, total - used)
                if total <= 0:
                    sp = api.get_space_info()
                    total = int(sp.get("total") or 0)
                    used = int(sp.get("used") or 0)
                    remain = int(sp.get("remain") if sp.get("remain") is not None else max(0, total - used))

                now_ts = int(time.time())
                prof_new = {
                    "uid": uid_s,
                    "user_name": user_name,
                    "vip_level": vip_level,
                    "vip_expire": vip_expire,
                    "vip_expire_text": vip_expire_text,
                    "vip_active": vip_active,
                    "space_total": total,
                    "space_used": used,
                    "space_remain": remain,
                    "checked_at": now_ts,
                }
                self._save_master_profile(prof_new)
                out.update(
                    {
                        "user_name": user_name,
                        "vip_level": vip_level,
                        "vip_expire": vip_expire,
                        "vip_expire_text": vip_expire_text,
                        "vip_active": vip_active,
                        "space_total": total,
                        "space_used": used,
                        "space_remain": remain,
                        "profile_at": now_ts,
                    }
                )
            except Exception as exc:
                self.log.info("[hub115-web] 查询主账号空间/VIP信息失败（忽略）: %s", exc)
        except Exception as exc:
            out["live_checked"] = True
            out["live_ok"] = False
            out["live_error"] = str(exc)
        finally:
            gate.close()
        return out

    def save_master_cookie(
        self,
        *,
        role: str = "work",
        cookie_str: str = "",
        session_id: str = "",
        login_app: str = "",
    ) -> dict[str, Any]:
        """校验并原子写入主账号工作 Cookie 或续登母 Cookie（0600 权限），自动签发 OpenAPI 并通知反代热刷新。"""
        r_norm = str(role or "work").strip().lower()
        if r_norm not in ("work", "auth"):
            raise ValueError(f"非法角色: {role!r}（仅支持 work / auth）")
        ck = str(cookie_str or "").strip()
        app_hint = str(login_app or "").strip()
        if session_id:
            ck, app_hint = self.accounts.qr.peek_cookie(session_id, owner_scope="master")
        if not ck or "UID=" not in ck or "CID=" not in ck or "SEID=" not in ck:
            raise ValueError("Cookie 格式不完整，必须包含 UID / CID / SEID")

        work_p, auth_p, open_p = self._master_paths()
        if r_norm == "auth" and auth_p is None:
            raise ValueError("当前配置已显式禁用续登母 Cookie（account.auth_cookie_path=false）")

        cc = NativeCookieClient(ck, timeout=15.0)
        uid_int, _uk = cc.verify_cookie_live()
        uid_s = str(uid_int)
        meta_uid, ssoent, parsed_app = parse_cookie_meta(ck)
        eff_uid = uid_s or (meta_uid or "")
        eff_app = parsed_app or app_hint or ssoent or "cookie"

        # 1. 防止大小号混用：若该 115 UID 已在小号池/中转号中存在，拒绝设为大号
        uid_hash = self.vault.hash_lookup(eff_uid)
        conn = connect(self.cfg.db_path, readonly=True) if self.cfg.db_path.is_file() else None
        if conn is not None:
            try:
                dup = conn.execute(
                    "SELECT id, name, kind FROM accounts WHERE uid_hash = ? LIMIT 1",
                    (uid_hash,),
                ).fetchone()
                if dup is not None:
                    raise ValueError(
                        f"安全拦截：该 115 账号（{mask_uid(eff_uid)}）已作为「{dup['name']}」({dup['kind']}) 存在，"
                        "请将冷库大号与播放小号分开登录，避免互相触发风控"
                    )
            finally:
                conn.close()

        prev_work = self._inspect_cookie_file(work_p)
        if r_norm == "auth":
            if prev_work.get("configured"):
                if prev_work.get("uid") and eff_uid and prev_work["uid"] != eff_uid:
                    raise ValueError("续登母 Cookie 必须与当前主账号属于同一个 115 账号（UID 不一致）")
                if prev_work.get("ssoent") and ssoent and prev_work["ssoent"].upper() == ssoent.upper():
                    raise ValueError(
                        f"续登母 Cookie 与主账号工作端使用了相同设备端（{eff_app}），会被 115 互踢！请选择其他设备端扫码（如 iPad / 鸿蒙）"
                    )
            assert auth_p is not None
            write_cookie_atomic(auth_p, ck)
            if session_id:
                self.accounts.qr.discard(session_id)
            self.log.info("[hub115-web] 已通过网页保存主账号续登母 Cookie: uid=%s app=%s -> %s", mask_uid(eff_uid), eff_app, auth_p)
            return self.master_status(live=False)

        # role == "work"：若切换了不同的主账号 UID，先移除旧 OpenAPI token 再重新免扫码签发
        if prev_work.get("configured") and prev_work.get("uid") and eff_uid and prev_work["uid"] != eff_uid:
            for old_f in (open_p, self._master_profile_path()):
                try:
                    old_f.unlink(missing_ok=True)
                except OSError:
                    pass
        write_cookie_atomic(work_p, ck)
        if session_id:
            self.accounts.qr.discard(session_id)
        self.log.info("[hub115-web] 已通过网页保存主账号 Cookie: uid=%s app=%s -> %s", mask_uid(eff_uid), eff_app, work_p)
        st = self.master_status(live=True)
        self.notify_proxy_reload(reset_master=True)
        return st

    def _all_groups(self) -> list[str]:
        seen = list(MAPPING_GROUPS)
        for m in self.cfg.mappings:
            if m.effective_group not in seen:
                seen.append(m.effective_group)
        return seen

    # ------------------------------------------------------------ Emby 媒体库视图聚合（16:9 海报墙）
    def list_emby_libraries_view(self, *, force: bool = False) -> dict[str, Any]:
        """拉取 Emby 全部媒体库，并与 hub115 映射按目录前缀自动聚合关联。"""
        summary = self.db_summary(force=force)
        maps = self.mapping_views(summary)
        emby_libs = self.emby.list_libraries()
        if not emby_libs:
            return {
                "ok": True,
                "has_emby_api_key": bool(self.emby.emby_api_key),
                "libraries": [],
                "unmatched_mappings": maps,
            }

        lib_buckets: list[list[dict[str, Any]]] = [[] for _ in emby_libs]
        lib_norm_locs: list[list[str]] = [[_norm_dir_path(p) for p in lb.get("locations") or [] if _norm_dir_path(p)] for lb in emby_libs]
        unmatched: list[dict[str, Any]] = []

        for m in maps:
            cand_paths = []
            for raw_p in (m.get("emby_root") or "", m.get("local_root") or ""):
                np = _norm_dir_path(raw_p)
                if np and np not in cand_paths:
                    cand_paths.append(np)
            best_idx = -1
            best_score = (0, 0)
            for idx, locs in enumerate(lib_norm_locs):
                for loc in locs:
                    for mp in cand_paths:
                        sc = (0, 0)
                        if mp == loc:
                            sc = (3, len(loc))
                        elif mp.startswith(loc + "/"):
                            sc = (2, len(loc))
                        elif loc.startswith(mp + "/"):
                            sc = (1, len(mp))
                        if sc > best_score:
                            best_score = sc
                            best_idx = idx
            if best_idx >= 0:
                lib_buckets[best_idx].append(m)
            else:
                unmatched.append(m)

        libraries: list[dict[str, Any]] = []
        for idx, lb in enumerate(emby_libs):
            ms = lib_buckets[idx]
            videos = bytes_tot = synced = legacy = subs = 0
            for m in ms:
                db = m.get("db") or {}
                v = db.get("videos") or {}
                bs = v.get("by_state") or {}
                videos += int(v.get("total") or 0)
                bytes_tot += int(v.get("bytes") or 0)
                synced += int(bs.get("synced") or 0)
                legacy += int(bs.get("legacy") or 0)
                subs += int((db.get("subtitles") or {}).get("total") or 0)
            enabled_ms = [m for m in ms if m.get("enabled")]
            ctype = str(lb.get("collection_type") or "").lower()
            libraries.append(
                {
                    "id": lb["id"],
                    "image_id": lb.get("image_id") or lb["id"],
                    "name": lb["name"],
                    "collection_type": ctype,
                    "type_label": _LIB_TYPE_LABELS.get(ctype, "混合内容"),
                    "locations": lb.get("locations") or [],
                    "refresh_status": lb.get("refresh_status") or "",
                    "kind": "hub115" if ms else "local",
                    "mappings": ms,
                    "mapping_count": len(ms),
                    "enabled_count": len(enabled_ms),
                    "mapping_names": [m["name"] for m in ms],
                    "enabled_mapping_names": [m["name"] for m in enabled_ms],
                    "has_daily": any(m.get("effective_group") == "daily" for m in ms),
                    "stats": {
                        "videos": videos,
                        "bytes": bytes_tot,
                        "synced": synced,
                        "legacy": legacy,
                        "subtitles": subs,
                        "sha1_pct": int(round((synced * 100.0) / videos)) if videos else 0,
                    },
                }
            )
        return {
            "ok": True,
            "has_emby_api_key": bool(self.emby.emby_api_key),
            "libraries": libraries,
            "unmatched_mappings": unmatched,
        }

    def get_emby_library_image_bytes(self, item_id: str, *, name: str = "", ctype: str = "") -> tuple[bytes, str, bool]:
        got = self.emby.get_library_image(item_id, max_width=640)
        if got is not None:
            return got[0], got[1], True
        return _fallback_library_svg(name, ctype), "image/svg+xml; charset=utf-8", False

    def refresh_emby_library(self, item_id: str) -> dict[str, Any]:
        self.emby.refresh_library(item_id)
        self.log.info("[hub115-web] 已触发 Emby 单个媒体库扫描 item_id=%s", item_id)
        return {"ok": True, "item_id": item_id}

    # ------------------------------------------------------------ 8116 播放代理协同 + Phase 2 管理
    def proxy_base(self) -> str:
        if self.cfg.proxy.proxy_url:
            return self.cfg.proxy.proxy_url
        return f"http://127.0.0.1:{self.cfg.proxy.port}"

    def proxy_req(self, path: str, *, method: str = "GET", body: Optional[dict[str, Any]] = None) -> tuple[Optional[dict[str, Any]], str]:
        url = self.proxy_base() + path
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        hdrs = {
            "User-Agent": f"hub115-web/{__version__}",
            "X-Hub115-Internal": self.vault.internal_token,
        }
        if data is not None:
            hdrs["Content-Type"] = "application/json"
        try:
            req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                return json.loads(resp.read().decode("utf-8")), ""
        except urllib.error.HTTPError as exc:
            return None, f"HTTP {exc.code}"
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"

    def notify_proxy_reload(self, *, evict_account_id: Optional[int] = None, reset_master: bool = False) -> None:
        payload: dict[str, Any] = {}
        if evict_account_id is not None:
            payload["evict_account_id"] = int(evict_account_id)
        if reset_master:
            payload["reset_master"] = True
        try:
            self.proxy_req("/_internal/reload", method="POST", body=payload)
        except Exception:
            pass

    def proxy_dashboard(self) -> dict[str, Any]:
        st, err = self.proxy_req("/_internal/status")
        cache_d, _ = self.proxy_req("/_internal/cache") if st else (None, "")
        sess_d, _ = self.proxy_req("/_internal/sessions") if st else (None, "")
        # 从 SQLite play_events 聚合过去 24h 大号承压比
        since = int(time.time()) - 86400
        tier_counts: dict[str, int] = {}
        recent_db: list[dict[str, Any]] = []
        if self.cfg.db_path.is_file():
            conn = connect(self.cfg.db_path, readonly=True)
            try:
                for r in conn.execute(
                    "SELECT tier, COUNT(*) AS cnt FROM play_events WHERE ts >= ? AND status = 302 GROUP BY tier",
                    (since,),
                ).fetchall():
                    tier_counts[str(r["tier"] or "")] = int(r["cnt"])
                recent_db = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT ts, emby_user_name, account_name, tier, name, client_type, ip, status, ms, detail "
                        "FROM play_events ORDER BY id DESC LIMIT 80"
                    ).fetchall()
                ]
            finally:
                conn.close()
        master_hits = tier_counts.get("O2T", 0) + tier_counts.get("O2R+R2T", 0) + tier_counts.get("MASTER", 0)
        total_302 = sum(tier_counts.values())
        return {
            "online": st is not None,
            "error": err,
            "base": self.proxy_base(),
            "port": self.cfg.proxy.port,
            "status": st,
            "cache": cache_d or {"links": [], "negative": []},
            "sessions": (sess_d or {}).get("sessions", []),
            "tier_counts_24h": tier_counts,
            "master_pressure_pct": round((master_hits * 100.0) / total_302, 1) if total_302 else 0.0,
            "recent_events": recent_db,
        }

    def list_emby_users_view(self) -> dict[str, Any]:
        sess_d, _ = self.proxy_req("/_internal/sessions")
        online_map: dict[str, int] = {}
        for s in (sess_d or {}).get("sessions", []) or []:
            suid = str(s.get("emby_user_id") or "").strip()
            if suid:
                online_map[suid] = online_map.get(suid, 0) + 1

        conn = connect(self.cfg.db_path, readonly=True)
        try:
            now_ts = int(time.time())
            since_24h = now_ts - 86400
            since_30d = now_ts - 30 * 86400
            rows = conn.execute(
                "SELECT u.*, "
                "a.id AS own_acc_id, a.uid_masked AS own_uid_masked, a.state AS own_state, "
                "a.cache_dir_path AS own_cache_dir, a.space_total AS own_space_total, a.space_used AS own_space_used, "
                "pa.name AS assigned_name, pa.uid_masked AS assigned_uid_masked, "
                "(SELECT COUNT(*) FROM play_events p WHERE p.emby_user_id = u.emby_user_id AND p.ts >= ? AND p.tier IN ('O2T','R2T','O2R+R2T') AND p.status = 302) AS today_xfers, "
                "(SELECT COUNT(*) FROM play_events p WHERE p.emby_user_id = u.emby_user_id AND p.ts >= ? AND p.status = 302) AS today_plays, "
                "(SELECT COUNT(*) FROM play_events p WHERE p.emby_user_id = u.emby_user_id AND p.ts >= ? AND p.status = 302) AS month_plays, "
                "(SELECT COUNT(*) FROM play_events p WHERE p.emby_user_id = u.emby_user_id AND p.status = 302) AS total_plays, "
                "(SELECT COUNT(DISTINCT p.ip) FROM play_events p WHERE p.emby_user_id = u.emby_user_id AND p.ip != '' AND p.status = 302) AS distinct_ips, "
                "(SELECT p.ts FROM play_events p WHERE p.emby_user_id = u.emby_user_id AND p.status = 302 ORDER BY p.id DESC LIMIT 1) AS last_play_ts, "
                "(SELECT p.ip FROM play_events p WHERE p.emby_user_id = u.emby_user_id AND p.status = 302 ORDER BY p.id DESC LIMIT 1) AS last_ip, "
                "(SELECT p.client_type FROM play_events p WHERE p.emby_user_id = u.emby_user_id AND p.status = 302 ORDER BY p.id DESC LIMIT 1) AS last_client "
                "FROM emby_users u "
                "LEFT JOIN accounts a ON a.kind = 'user' AND a.owner_emby_user_id = u.emby_user_id "
                "LEFT JOIN accounts pa ON pa.id = u.assigned_account_id "
                "ORDER BY u.name COLLATE NOCASE",
                (since_24h, since_24h, since_30d),
            ).fetchall()
            users: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                uid = str(d["emby_user_id"])
                d["online_streams"] = int(online_map.get(uid, 0))
                d["online"] = d["online_streams"] > 0
                d["last_region"] = _ip_region_hint(d.get("last_ip") or "") if d.get("last_ip") else ""
                users.append(d)
        finally:
            conn.close()
        return {
            "ok": True,
            "users": users,
            "online_count": sum(1 for u in users if u["online"]),
            "has_emby_api_key": bool(self.emby.emby_api_key),
            "template_emby_user_id": self.cfg.proxy.template_emby_user_id,
            "default_user_mode": self.cfg.proxy.default_user_mode,
            "daily_transfer_limit": self.cfg.proxy.daily_transfer_limit,
            "allow_transcode_strm": self.cfg.proxy.allow_transcode_strm,
            "external_emby_url": self.cfg.proxy.external_emby_url,
            "proxy_port": self.cfg.proxy.port,
            "pool_accounts": self.accounts.public_account_list(kinds=("pool",)),
        }

    def get_emby_user_detail(self, uid: str, *, limit: int = 20, offset: int = 0) -> dict[str, Any]:
        uid_s = str(uid or "").strip()
        if not uid_s:
            raise ValueError("缺少用户 ID")
        lim = max(1, min(int(limit or 20), 200))
        off = max(0, int(offset or 0))
        conn = connect(self.cfg.db_path, readonly=True)
        try:
            urow = conn.execute(
                "SELECT u.*, a.uid_masked AS own_uid_masked, a.state AS own_state, "
                "pa.name AS assigned_name, pa.uid_masked AS assigned_uid_masked "
                "FROM emby_users u "
                "LEFT JOIN accounts a ON a.kind = 'user' AND a.owner_emby_user_id = u.emby_user_id "
                "LEFT JOIN accounts pa ON pa.id = u.assigned_account_id "
                "WHERE u.emby_user_id = ?",
                (uid_s,),
            ).fetchone()
            if urow is None:
                raise ValueError("未找到该用户")
            total = int(
                conn.execute(
                    "SELECT COUNT(*) FROM play_events WHERE emby_user_id = ?",
                    (uid_s,),
                ).fetchone()[0]
            )
            hist_rows = conn.execute(
                "SELECT id, ts, account_name, tier, name, client_type, ip, status, ms, detail "
                "FROM play_events WHERE emby_user_id = ? ORDER BY id DESC LIMIT ? OFFSET ?",
                (uid_s, lim, off),
            ).fetchall()
            history = []
            for r in hist_rows:
                it = dict(r)
                it["region"] = _ip_region_hint(it.get("ip") or "") if it.get("ip") else ""
                history.append(it)

            ip_rows = conn.execute(
                "SELECT ip, client_type, MAX(ts) AS last_ts, COUNT(*) AS cnt "
                "FROM play_events WHERE emby_user_id = ? AND ip != '' "
                "GROUP BY ip, client_type ORDER BY last_ts DESC LIMIT 100",
                (uid_s,),
            ).fetchall()
            ip_stats = [
                {
                    "ip": str(r["ip"]),
                    "region": _ip_region_hint(str(r["ip"])),
                    "client_type": str(r["client_type"] or "其他"),
                    "last_ts": int(r["last_ts"] or 0),
                    "count": int(r["cnt"] or 0),
                }
                for r in ip_rows
            ]
        finally:
            conn.close()
        return {
            "ok": True,
            "user": dict(urow),
            "history": {
                "total": total,
                "offset": off,
                "limit": lim,
                "has_more": (off + len(history)) < total,
                "items": history,
            },
            "ip_stats": ip_stats,
        }

    def clear_emby_user_history(self, uid: str) -> int:
        uid_s = str(uid or "").strip()
        if not uid_s:
            raise ValueError("缺少用户 ID")
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            with transaction(conn):
                cur = conn.execute("DELETE FROM play_events WHERE emby_user_id = ?", (uid_s,))
                return int(cur.rowcount or 0)
        finally:
            conn.close()

    def toggle_emby_user(self, uid: str, enabled: bool) -> dict[str, Any]:
        uid_s = str(uid or "").strip()
        if not uid_s:
            raise ValueError("缺少用户 ID")
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            with transaction(conn):
                conn.execute(
                    "UPDATE emby_users SET enabled = ?, updated_at = ? WHERE emby_user_id = ?",
                    (1 if enabled else 0, utc_now_iso(), uid_s),
                )
        finally:
            conn.close()
        return {"ok": True, "emby_user_id": uid_s, "enabled": bool(enabled)}

    def get_emby_user_avatar_bytes(self, uid: str) -> tuple[bytes, str, bool]:
        """返回 (bytes, content_type, is_custom)；若 Emby 未设置头像则自动生成精美 SVG 首字母头像。"""
        uid_s = str(uid or "").strip()
        got = self.emby.get_user_avatar(uid_s)
        if got is not None:
            return got[0], got[1], True
        uname = ""
        if self.cfg.db_path.is_file():
            conn = connect(self.cfg.db_path, readonly=True)
            try:
                row = conn.execute("SELECT name FROM emby_users WHERE emby_user_id = ?", (uid_s,)).fetchone()
                if row:
                    uname = str(row["name"] or "")
            finally:
                conn.close()
        return _fallback_avatar_svg(uname, uid_s), "image/svg+xml; charset=utf-8", False

    def upload_emby_user_avatar(self, uid: str, data_url: str) -> dict[str, Any]:
        raw_s = str(data_url or "").strip()
        if not raw_s.startswith("data:") or ";base64," not in raw_s:
            raise ValueError("请上传有效的图片文件")
        meta, b64_part = raw_s.split(";base64,", 1)
        ctype = meta[5:].strip().lower() or "image/jpeg"
        try:
            img_bytes = base64.b64decode(b64_part, validate=True)
        except Exception as exc:
            raise ValueError("图片 Base64 解码失败") from exc
        self.emby.upload_user_avatar(uid, img_bytes, ctype)
        return {"ok": True, "ts": int(time.time())}

    def delete_emby_user_avatar(self, uid: str) -> dict[str, Any]:
        self.emby.delete_user_avatar(uid)
        return {"ok": True, "ts": int(time.time())}

    def create_emby_user_and_policy(self, body: dict[str, Any]) -> dict[str, Any]:
        """一键在 Emby 创建用户（可选继承模板用户权限/配置）并写入 hub115 播放策略。"""
        name = str(body.get("name") or "").strip()
        password = str(body.get("password") or "")
        tpl_id = str(body.get("template_user_id") if body.get("template_user_id") is not None else self.cfg.proxy.template_emby_user_id).strip()
        mode = str(body.get("mode") or self.cfg.proxy.default_user_mode or "pool").strip().lower()
        if mode not in ("own", "assigned", "pool", "master", "local", "deny"):
            raise ValueError(f"非法播放线路: {mode!r}")
        assigned = body.get("assigned_account_id")
        assigned_id = int(assigned) if (mode == "assigned" and assigned not in (None, "", 0, "0")) else None
        max_s = max(1, int(body.get("max_streams") or 3))
        daily = max(0, int(body.get("daily_transfer_limit") if body.get("daily_transfer_limit") is not None else self.cfg.proxy.daily_transfer_limit))
        trans = 1 if body.get("allow_transcode", self.cfg.proxy.allow_transcode_strm) else 0
        exp = str(body.get("expires_at") or "").strip() or None
        note = str(body.get("note") or "").strip()

        created = self.emby.create_emby_user(name, password=password, copy_from_user_id=tpl_id)
        uid = created["id"]
        uname = created["name"]
        now = utc_now_iso()
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            with transaction(conn):
                conn.execute(
                    "INSERT INTO emby_users("
                    "emby_user_id, name, mode, assigned_account_id, max_streams, daily_transfer_limit, "
                    "allow_transcode, enabled, expires_at, note, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?) "
                    "ON CONFLICT(emby_user_id) DO UPDATE SET "
                    "name=excluded.name, mode=excluded.mode, assigned_account_id=excluded.assigned_account_id, "
                    "max_streams=excluded.max_streams, daily_transfer_limit=excluded.daily_transfer_limit, "
                    "allow_transcode=excluded.allow_transcode, enabled=1, expires_at=excluded.expires_at, "
                    "note=excluded.note, updated_at=excluded.updated_at",
                    (uid, uname, mode, assigned_id, max_s, daily, trans, exp, note, now, now),
                )
        finally:
            conn.close()

        invite_info: Optional[dict[str, Any]] = None
        if mode == "own" and bool(body.get("gen_invite")):
            invite_info = self.create_invite(
                {
                    "max_uses": 1,
                    "expires_hours": int(body.get("invite_hours") or 72),
                    "bind_emby_user_id": uid,
                    "note": f"开号自动生成 ({uname})",
                }
            )

        self.log.info("[hub115-web] 已创建 Emby 用户: %s (%s) mode=%s tpl=%s", uname, uid[:10], mode, created.get("inherited_from") or "无")
        return {
            "ok": True,
            "user": {"emby_user_id": uid, "name": uname, "mode": mode, "inherited_from": created.get("inherited_from") or ""},
            "invite": invite_info,
            "external_emby_url": self.cfg.proxy.external_emby_url,
            "proxy_port": self.cfg.proxy.port,
        }

    def reset_emby_user_password(self, uid: str, new_password: str) -> dict[str, Any]:
        self.emby.set_emby_user_password(uid, new_password)
        self.log.info("[hub115-web] 已重置 Emby 用户密码 uid=%s", str(uid)[:10])
        return {"ok": True}

    def delete_emby_user_record(self, uid: str, *, delete_in_emby: bool = False) -> dict[str, Any]:
        uid_s = str(uid or "").strip()
        if not uid_s:
            raise ValueError("缺少用户 ID")
        if delete_in_emby:
            self.emby.delete_emby_user(uid_s)
        # 若该用户绑定过自备 115 账号，同步执行不可逆密码学粉碎
        try:
            self.accounts.unbind_user_account(uid_s)
        except Exception:
            pass
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            with transaction(conn):
                conn.execute("DELETE FROM play_events WHERE emby_user_id = ?", (uid_s,))
                conn.execute("DELETE FROM emby_users WHERE emby_user_id = ?", (uid_s,))
        finally:
            conn.close()
        self.notify_proxy_reload()
        self.log.info("[hub115-web] 已删除用户记录 uid=%s delete_in_emby=%s", uid_s[:10], delete_in_emby)
        return {"ok": True}

    def sync_emby_users(self) -> dict[str, Any]:
        remote = self.emby.list_emby_users()
        now = utc_now_iso()
        added = 0
        updated = 0
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            with transaction(conn):
                for u in remote:
                    uid = u["id"]
                    name = u["name"]
                    cur = conn.execute("SELECT emby_user_id, name FROM emby_users WHERE emby_user_id = ?", (uid,)).fetchone()
                    if cur is None:
                        conn.execute(
                            "INSERT INTO emby_users("
                            "emby_user_id, name, mode, max_streams, daily_transfer_limit, allow_transcode, enabled, created_at, updated_at"
                            ") VALUES (?, ?, ?, 3, ?, ?, ?, ?, ?)",
                            (
                                uid,
                                name,
                                self.cfg.proxy.default_user_mode,
                                self.cfg.proxy.daily_transfer_limit,
                                1 if self.cfg.proxy.allow_transcode_strm else 0,
                                0 if u["is_disabled"] else 1,
                                now,
                                now,
                            ),
                        )
                        added += 1
                    else:
                        conn.execute(
                            "UPDATE emby_users SET name = ?, updated_at = ? WHERE emby_user_id = ?",
                            (name, now, uid),
                        )
                        updated += 1
        finally:
            conn.close()
        return {"ok": True, "total": len(remote), "added": added, "updated": updated}

    def save_emby_users(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        now = utc_now_iso()
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            with transaction(conn):
                for it in items:
                    uid = str(it.get("emby_user_id") or "").strip()
                    if not uid:
                        continue
                    mode = str(it.get("mode") or "pool").strip().lower()
                    if mode not in ("own", "assigned", "pool", "master", "local", "deny"):
                        raise ValueError(f"非法用户模式: {mode!r}")
                    assigned = it.get("assigned_account_id")
                    assigned_id = int(assigned) if assigned not in (None, "", 0, "0") else None
                    max_s = max(1, int(it.get("max_streams") or 3))
                    daily = max(0, int(it.get("daily_transfer_limit") if it.get("daily_transfer_limit") is not None else 200))
                    trans = 1 if it.get("allow_transcode") else 0
                    enabled = 1 if it.get("enabled", True) else 0
                    exp = str(it.get("expires_at") or "").strip() or None
                    note = str(it.get("note") or "").strip()
                    conn.execute(
                        "UPDATE emby_users SET mode=?, assigned_account_id=?, max_streams=?, daily_transfer_limit=?, "
                        "allow_transcode=?, enabled=?, expires_at=?, note=?, updated_at=? WHERE emby_user_id=?",
                        (mode, assigned_id, max_s, daily, trans, enabled, exp, note, now, uid),
                    )
        finally:
            conn.close()
        return {"ok": True, "updated": len(items)}

    def list_ua_bans(self) -> list[dict[str, Any]]:
        conn = connect(self.cfg.db_path, readonly=True)
        try:
            rows = conn.execute(
                "SELECT id, emby_user_id, ua_pattern, reason, created_at FROM ua_bans ORDER BY id DESC"
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def add_ua_ban(self, pattern: str, *, reason: str = "", emby_user_id: str = "") -> dict[str, Any]:
        pat = str(pattern or "").strip()
        if not pat:
            raise ValueError("UA 关键词不能为空")
        now = utc_now_iso()
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            ex = conn.execute(
                "SELECT id FROM ua_bans WHERE LOWER(ua_pattern) = LOWER(?) AND emby_user_id = ?",
                (pat, str(emby_user_id or "").strip()),
            ).fetchone()
            if ex is not None:
                return {"id": int(ex["id"]), "ua_pattern": pat, "existed": True}
            with transaction(conn):
                cur = conn.execute(
                    "INSERT INTO ua_bans(emby_user_id, ua_pattern, reason, created_at) VALUES (?, ?, ?, ?)",
                    (str(emby_user_id or "").strip(), pat, str(reason or "").strip(), now),
                )
                bid = int(cur.lastrowid)
        finally:
            conn.close()
        self.notify_proxy_reload()
        return {"id": bid, "ua_pattern": pat, "existed": False}

    def delete_ua_ban(self, ban_id: int) -> bool:
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            with transaction(conn):
                cur = conn.execute("DELETE FROM ua_bans WHERE id = ?", (int(ban_id),))
                ok = (cur.rowcount or 0) > 0
        finally:
            conn.close()
        if ok:
            self.notify_proxy_reload()
        return ok

    def dashboard_stats(self, rng: str = "24h") -> dict[str, Any]:
        """控制台可视化聚合（NextEmby 风格：承压圆环 / 三类成功率 / 主机监控 / 活跃时间线 / UA 统计与封禁）。"""
        rng_k = str(rng or "24h").strip().lower()
        if rng_k not in ("24h", "7d", "30d"):
            rng_k = "24h"
        hours = 24 if rng_k == "24h" else (168 if rng_k == "7d" else 720)
        now_ts = int(time.time())
        since = now_ts - hours * 3600

        sys_snap = self.sysmon.sample()
        proxy_st, proxy_err = self.proxy_req("/_internal/status")
        bans = self.list_ua_bans()
        ban_by_pat = {str(b["ua_pattern"]).strip().lower(): int(b["id"]) for b in bans if not b.get("emby_user_id")}

        xfer_ok = xfer_fail = 0
        direct_ok = direct_fail = 0
        probe_ok = probe_fail = 0
        master_hits = 0
        ua_play_map: dict[str, dict[str, Any]] = {}
        buckets: dict[int, int] = {}

        if self.cfg.db_path.is_file():
            conn = connect(self.cfg.db_path, readonly=True)
            try:
                rows = conn.execute(
                    "SELECT ts, emby_user_id, tier, client_type, ua, status FROM play_events WHERE ts >= ?",
                    (since,),
                ).fetchall()
                acc_active = int(
                    conn.execute("SELECT COUNT(*) FROM accounts WHERE kind IN ('pool','relay') AND enabled=1 AND state='active'").fetchone()[0]
                )
                acc_total = int(
                    conn.execute("SELECT COUNT(*) FROM accounts WHERE kind IN ('pool','relay')").fetchone()[0]
                )
                user_total = int(conn.execute("SELECT COUNT(*) FROM emby_users").fetchone()[0])
            finally:
                conn.close()
        else:
            rows = []
            acc_active = acc_total = user_total = 0

        for r in rows:
            ts = int(r["ts"] or 0)
            tier = str(r["tier"] or "")
            st = int(r["status"] or 0)
            ok = st == 302
            ct = str(r["client_type"] or "其他")
            uid = str(r["emby_user_id"] or "")
            if tier in ("O2T", "R2T", "O2R+R2T"):
                if ok:
                    xfer_ok += 1
                else:
                    xfer_fail += 1
            if tier in ("PROBE", "HIT"):
                if ok:
                    probe_ok += 1
                else:
                    probe_fail += 1
            if ok:
                direct_ok += 1
                if tier in ("O2T", "O2R+R2T", "MASTER"):
                    master_hits += 1
            elif tier != "LOCAL":
                direct_fail += 1

            if rng_k == "24h":
                bk = (ts // 3600) * 3600
            else:
                dt_l = datetime.fromtimestamp(ts)
                bk = int(datetime(dt_l.year, dt_l.month, dt_l.day).timestamp())
            if ok:
                buckets[bk] = buckets.get(bk, 0) + 1

            ent = ua_play_map.setdefault(ct, {"client": ct, "count": 0, "users": set(), "raw_sample": ""})
            ent["count"] += 1
            if uid:
                ent["users"].add(uid)
            if not ent["raw_sample"] and r["ua"]:
                ent["raw_sample"] = str(r["ua"]).split("/", 1)[0][:24]

        timeline: list[dict[str, Any]] = []
        if rng_k == "24h":
            cur_h = (now_ts // 3600) * 3600
            for i in range(23, -1, -1):
                h = cur_h - i * 3600
                dt_l = datetime.fromtimestamp(h)
                timeline.append({"label": dt_l.strftime("%H:00"), "plays": buckets.get(h, 0), "mem_mb": round(self.sysmon.mem_for_hour(h), 0)})
        else:
            days = 7 if rng_k == "7d" else 30
            today0 = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
            for i in range(days - 1, -1, -1):
                d0 = today0 - timedelta(days=i)
                bk = int(d0.timestamp())
                timeline.append({"label": f"{d0.month}/{d0.day}", "plays": buckets.get(bk, 0), "mem_mb": round(sys_snap.get("mem_used_mb") or 0.0, 0)})

        def _fmt_ua_list(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            out = []
            for it in items:
                cl = it["client"]
                bid = ban_by_pat.get(cl.lower())
                out.append({
                    "client": cl,
                    "count": int(it["count"]),
                    "users": int(it.get("users_cnt") or 0),
                    "hint": str(it.get("raw_sample") or ""),
                    "banned": bid is not None,
                    "ban_id": bid,
                })
            out.sort(key=lambda x: x["count"], reverse=True)
            return out[:20]

        ua_play = _fmt_ua_list([
            {"client": k, "count": v["count"], "users_cnt": len(v["users"]), "raw_sample": v["raw_sample"]}
            for k, v in ua_play_map.items()
        ])
        ua_direct_raw = ((proxy_st or {}).get("stats") or {}).get("ua") or []
        ua_direct = _fmt_ua_list([
            {"client": str(x.get("client") or "其他"), "count": int(x.get("req") or 0), "users_cnt": 0, "raw_sample": ""}
            for x in ua_direct_raw
        ])

        def _rate(ok_n: int, fail_n: int) -> int:
            tot = ok_n + fail_n
            return int(round((ok_n * 100.0) / tot)) if tot else 100

        source_pct = int(round((master_hits * 100.0) / direct_ok)) if direct_ok else 0
        ov_sum = self.db_summary()
        total_videos = sum(int((m.get("videos") or {}).get("total") or 0) for m in (ov_sum or {}).get("mappings", []))

        return {
            "ok": True,
            "range": rng_k,
            "proxy_online": proxy_st is not None,
            "proxy_error": proxy_err,
            "proxy_port": self.cfg.proxy.port,
            "active_sessions": int((proxy_st or {}).get("active_sessions") or 0),
            "cached_links": int((proxy_st or {}).get("cached_links") or 0),
            "source_pct": source_pct,
            "metrics": {
                "transfer": {"ok": xfer_ok, "fail": xfer_fail, "rate": _rate(xfer_ok, xfer_fail)},
                "direct": {"ok": direct_ok, "fail": direct_fail, "rate": _rate(direct_ok, direct_fail)},
                "probe": {"ok": probe_ok, "fail": probe_fail, "rate": _rate(probe_ok, probe_fail)},
            },
            "sys": sys_snap,
            "timeline": timeline,
            "ua_play": ua_play,
            "ua_direct": ua_direct,
            "ua_bans": bans,
            "summary": {
                "videos": total_videos,
                "mappings": len(self.cfg.mappings),
                "acc_active": acc_active,
                "acc_total": acc_total,
                "users": user_total,
            },
            "master": self.master_status(live=False),
            "life": self._life_overview_brief(),
        }

    def list_invites(self) -> list[dict[str, Any]]:
        conn = connect(self.cfg.db_path, readonly=True)
        try:
            rows = conn.execute("SELECT * FROM invites ORDER BY id DESC LIMIT 200").fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                try:
                    used_by = json.loads(r["used_by_json"] or "[]")
                except Exception:
                    used_by = []
                out.append(
                    {
                        "id": int(r["id"]),
                        "token_prefix": str(r["token_prefix"]),
                        "max_uses": int(r["max_uses"]),
                        "used": int(r["used"]),
                        "expires_at": r["expires_at"],
                        "bind_emby_user_id": str(r["bind_emby_user_id"] or ""),
                        "bind_emby_name": str(r["bind_emby_name"] or ""),
                        "revoked": bool(r["revoked"]),
                        "note": str(r["note"] or ""),
                        "used_by": used_by,
                        "created_at": str(r["created_at"]),
                    }
                )
            return out
        finally:
            conn.close()

    def create_invite(self, body: dict[str, Any]) -> dict[str, Any]:
        raw_tok = secrets.token_urlsafe(18)
        th = self.vault.hash_lookup(raw_tok)
        max_uses = max(0, int(body.get("max_uses") if body.get("max_uses") is not None else 1))
        exp_hours = int(body.get("expires_hours") if body.get("expires_hours") is not None else 72)
        exp_iso = (
            (datetime.now(timezone.utc) + timedelta(hours=exp_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
            if exp_hours > 0
            else None
        )
        bind_uid = str(body.get("bind_emby_user_id") or "").strip()
        bind_name = str(body.get("bind_emby_name") or "").strip()
        note = str(body.get("note") or "").strip()
        now = utc_now_iso()
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            if bind_uid and not bind_name:
                r = conn.execute("SELECT name FROM emby_users WHERE emby_user_id = ?", (bind_uid,)).fetchone()
                if r is not None:
                    bind_name = str(r["name"])
            with transaction(conn):
                cur = conn.execute(
                    "INSERT INTO invites("
                    "token_hash, token_prefix, max_uses, used, expires_at, bind_emby_user_id, bind_emby_name, revoked, note, created_at, updated_at"
                    ") VALUES (?, ?, ?, 0, ?, ?, ?, 0, ?, ?, ?)",
                    (th, raw_tok[:8] + "…", max_uses, exp_iso, bind_uid, bind_name, note, now, now),
                )
                inv_id = int(cur.lastrowid)
        finally:
            conn.close()
        ext_base = self.cfg.proxy.external_emby_url.rstrip("/")
        path_only = f"/hub/invite/{raw_tok}"
        return {
            "ok": True,
            "id": inv_id,
            "token": raw_tok,
            "invite_path": path_only,
            "invite_url": (ext_base + path_only) if ext_base else path_only,
            "proxy_port": self.cfg.proxy.port,
            "expires_at": exp_iso,
        }

    def revoke_invite(self, invite_id: int) -> None:
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            with transaction(conn):
                conn.execute("UPDATE invites SET revoked = 1, updated_at = ? WHERE id = ?", (utc_now_iso(), int(invite_id)))
        finally:
            conn.close()

    # ------------------------------------------------------------ 网关
    def gateway_base(self) -> str:
        if self.cfg.web.gateway_url:
            return self.cfg.web.gateway_url
        host = self.cfg.gateway.host
        if host in ("0.0.0.0", "::", ""):
            host = "127.0.0.1"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{self.cfg.gateway.port}"

    def _gw_get(self, path: str) -> tuple[Optional[dict[str, Any]], str]:
        url = self.gateway_base() + path
        try:
            req = urllib.request.Request(url, headers={"User-Agent": f"hub115-web/{__version__}"})
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                return json.loads(resp.read().decode("utf-8")), ""
        except urllib.error.HTTPError as exc:
            return None, f"HTTP {exc.code}"
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"

    def gateway_info(self) -> dict[str, Any]:
        health, err = self._gw_get("/health")
        stats, serr = (None, "")
        if health is not None:
            stats, serr = self._gw_get("/stats")
        summary = None
        try:
            summary = self.db_summary()
        except Exception:
            summary = None
        return {
            "base": self.gateway_base(),
            "online": health is not None,
            "error": err,
            "health": health,
            "stats": stats,
            "stats_error": serr,
            "config": {
                "host": self.cfg.gateway.host,
                "port": self.cfg.gateway.port,
                "link_cache_ttl": self.cfg.gateway.link_cache_ttl,
                "link_cache_max": self.cfg.gateway.link_cache_max,
                "rate": self.cfg.gateway.rate,
                "allow_master_temp_mode": self.cfg.gateway.allow_master_temp_mode,
                "base_url": self.cfg.base_url,
            },
            "workers": (summary or {}).get("workers", []),
            "phase2_pool": (summary or {}).get("phase2_pool", {}),
        }

    # ------------------------------------------------------------ 任务
    def resolve_run_request(self, body: dict[str, Any]) -> TaskSpec:
        scope = str(body.get("scope") or "all")
        names: list[str] = []
        all_names = [m.name for m in self.cfg.mappings]
        if scope == "all":
            enabled = [m.name for m in self.cfg.mappings if m.enabled]
            if not enabled:
                raise ConfigError("没有启用中的映射")
            label = f"全部启用映射 ({len(enabled)})"
        elif scope == "group":
            g = str(body.get("group") or "").strip().lower()
            names = [m.name for m in self.cfg.mappings if m.enabled and m.effective_group == g]
            if not names:
                raise ConfigError(f"分组 {g!r} 下没有启用中的映射")
            label = f"分组: {GROUP_LABELS.get(g, g)} ({len(names)})"
        elif scope == "mappings":
            req = [str(x).strip() for x in (body.get("mappings") or []) if str(x or "").strip()]
            unknown = [x for x in req if x not in all_names]
            if unknown:
                raise ConfigError(f"未知映射: {unknown}")
            if not req:
                raise ConfigError("请至少选择一个映射")
            names = req
            custom_label = str(body.get("label") or "").strip()
            if custom_label:
                label = custom_label[:64]
            elif len(names) == 1:
                m = next(mm for mm in self.cfg.mappings if mm.name == names[0])
                label = f"映射: {m.display_name}"
            else:
                label = f"多选映射 ({len(names)})"
        else:
            raise ConfigError(f"未知范围: {scope!r}")
        apply = bool(body.get("apply", False))
        # 日常热区一键按钮默认强刷云端（体量极小约 1 秒）；其他默认优先命中本地目录树缓存（缓存加速）
        if "force_refresh" in body:
            force_refresh = bool(body.get("force_refresh"))
        else:
            force_refresh = (scope == "group" and str(body.get("group") or "").strip().lower() == "daily")
        return TaskSpec(
            label=("" if apply else "[预览] ") + label,
            trigger="manual",
            mappings=names,
            apply=apply,
            subs=bool(body.get("subs", True)),
            emby=bool(body.get("emby", True)),
            adopt=bool(body.get("adopt", False)),
            force_delete=bool(body.get("force_delete", False)),
            force_refresh=force_refresh,
            verbose=bool(body.get("verbose", False)),
        )


class _Server(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, server_address: Any, RequestHandlerClass: Any) -> None:
        self._conn_sem = threading.BoundedSemaphore(64)
        super().__init__(server_address, RequestHandlerClass)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._conn_sem.acquire(blocking=False):
            try:
                self.shutdown_request(request)
            except Exception:
                pass
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._conn_sem.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_sem.release()


def effective_settings(app: WebApp) -> dict[str, Any]:
    """以已生效配置（含代码默认值）为准输出设置，避免面板把未显式配置的默认开关误存为 false。"""
    cfg = app.cfg
    s, sub, flt, em, gw, px, web = cfg.safety, cfg.subtitles, cfg.filters, cfg.emby, cfg.gateway, cfg.proxy, cfg.web
    try:
        raw_acc = app.store.read_raw().get("account") or {}
    except Exception:
        raw_acc = {}
    return {
        "config_path": str(cfg.config_path),
        "base_url": cfg.base_url,
        "safety": {
            "max_delete_ratio": s.max_delete_ratio,
            "max_delete_count": s.max_delete_count,
            "max_api_calls": s.max_api_calls,
            "adopt_existing_strm": s.adopt_existing_strm,
            "prune_orphan_strm": s.prune_orphan_strm,
            "prune_orphan_mediainfo": s.prune_orphan_mediainfo,
            "preserve_mtime_on_rewrite": s.preserve_mtime_on_rewrite,
            "fsync": s.fsync,
            "owner": s.owner,
            "file_mode": s.file_mode,
            "dir_mode": s.dir_mode,
        },
        "subtitles": {
            "enabled": sub.enabled,
            "exts": sorted(sub.exts),
            "match": sub.match,
            "max_size_mb": sub.max_size_mb,
            "max_downloads_per_run": sub.max_downloads_per_run,
        },
        "filters": {
            "video_exts": sorted(flt.video_exts),
            "min_video_size_mb": flt.min_video_size_mb,
            "exclude_dir_names": sorted(flt.exclude_dir_names),
            "exclude_regex": [p.pattern for p in flt.exclude_regex],
        },
        "emby": {
            "enabled": em.enabled,
            "url": em.url,
            "api_key": "",
            "api_key_set": bool(em.api_key),
            "timeout": em.timeout,
            "batch_size": em.batch_size,
            "collapse_threshold": em.collapse_threshold,
        },
        "gateway": {
            "host": gw.host,
            "port": gw.port,
            "link_cache_ttl": gw.link_cache_ttl,
            "link_cache_max": gw.link_cache_max,
            "rate": gw.rate,
            "allow_master_temp_mode": gw.allow_master_temp_mode,
        },
        "proxy": {
            "host": px.host,
            "port": px.port,
            "emby_url": px.emby_url,
            "emby_api_key": "",
            "emby_api_key_set": bool(px.emby_api_key),
            "match_base_urls": list(px.match_base_urls),
            "default_user_mode": px.default_user_mode,
            "require_relay": px.require_relay,
            "link_cache_ttl": px.link_cache_ttl,
            "link_cache_max": px.link_cache_max,
            "negative_cache_ttl": px.negative_cache_ttl,
            "account_max_concurrent": px.account_max_concurrent,
            "daily_transfer_limit": px.daily_transfer_limit,
            "per_minute_transfer_limit": px.per_minute_transfer_limit,
            "allow_transcode_strm": px.allow_transcode_strm,
            "portal_enabled": px.portal_enabled,
            "external_emby_url": px.external_emby_url,
            "notice": px.notice,
            "rate": px.rate,
            "default_cache_dir": px.default_cache_dir,
            "default_cache_quota_gb": px.default_cache_quota_gb,
            "template_emby_user_id": px.template_emby_user_id,
        },
        "web": {
            "host": web.host,
            "port": web.port,
            "session_hours": web.session_hours,
            "gateway_url": web.gateway_url,
            "schedules": [
                {
                    "name": sc.name,
                    "cron": sc.cron,
                    "mappings": list(sc.mappings),
                    "groups": list(sc.groups),
                    "enabled": sc.enabled,
                    "subs": sc.subs,
                    "emby": sc.emby,
                }
                for sc in web.schedules
            ],
        },
        "account": {
            "cookie_path": str(raw_acc.get("cookie_path") or ""),
            "rate": cfg.account.rate,
            "lock_wait_seconds": cfg.account.lock_wait_seconds,
        },
    }


def _make_handler(app: WebApp, *, verbose: bool) -> type[http.server.BaseHTTPRequestHandler]:
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = f"hub115-web/{__version__}"
        timeout = 30.0

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            if verbose:
                app.log.debug("[web] %s - %s", self.address_string(), format % args)

        # ---------------------------------------------------- 工具
        def _client_ip(self) -> str:
            return str(self.client_address[0] if self.client_address else "")

        def _cookie_token(self) -> str:
            raw = self.headers.get("Cookie") or ""
            for part in raw.split(";"):
                k, _, v = part.strip().partition("=")
                if k == COOKIE_NAME:
                    return v
            return ""

        def _authed(self) -> bool:
            return app.auth.verify_token(self._cookie_token())

        def _common_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "same-origin")

        def _send_bytes(
            self,
            code: int,
            data: bytes,
            ctype: str,
            *,
            cache: str = "no-store",
            extra: Optional[dict[str, str]] = None,
        ) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache)
            self._common_headers()
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _json(self, code: int, payload: Any, *, extra: Optional[dict[str, str]] = None) -> None:
            raw = json.dumps(payload, ensure_ascii=False, default=_json_default).encode("utf-8")
            self._send_bytes(code, raw, "application/json; charset=utf-8", extra=extra)

        def _err(self, code: int, msg: str) -> None:
            self._json(code, {"ok": False, "error": msg})

        def _redirect(self, loc: str) -> None:
            self.send_response(302)
            self.send_header("Location", loc)
            self.send_header("Content-Length", "0")
            self._common_headers()
            self.end_headers()

        def _read_json(self) -> dict[str, Any]:
            te = (self.headers.get("Transfer-Encoding") or "").lower()
            if "chunked" in te:
                self.close_connection = True
                raise ValueError("不支持 chunked 请求体")
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            if n > 2 * 1024 * 1024:
                self.close_connection = True
                raise ValueError("请求体过大")
            data = json.loads(self.rfile.read(n).decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("请求体必须为 JSON 对象")
            return data

        def _serve_static(self, rel: str) -> None:
            rel = rel.lstrip("/")
            p = (STATIC_DIR / rel).resolve()
            if STATIC_DIR not in p.parents or not p.is_file():
                self._err(404, "not found")
                return
            ctype = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                ctype += "; charset=utf-8"
            cache = "no-cache" if p.suffix == ".html" else "public, max-age=300"
            self._send_bytes(200, p.read_bytes(), ctype, cache=cache)

        # ---------------------------------------------------- 分发
        def do_HEAD(self) -> None:
            self.do_GET()

        def do_GET(self) -> None:
            try:
                self._route_get()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except ValueError as exc:
                self._err(400, str(exc))
            except Exception as exc:
                app.log.warning("[hub115-web] GET %s 异常: %s: %s", self.path, type(exc).__name__, exc)
                try:
                    self._err(500, f"{type(exc).__name__}: {exc}")
                except Exception:
                    pass

        def do_POST(self) -> None:
            try:
                self._route_post()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except ConfigError as exc:
                self._err(400, str(exc))
            except ValueError as exc:
                self._err(400, str(exc))
            except Exception as exc:
                app.log.warning("[hub115-web] POST %s 异常: %s: %s", self.path, type(exc).__name__, exc)
                try:
                    self._err(500, f"{type(exc).__name__}: {exc}")
                except Exception:
                    pass

        def _route_get(self) -> None:
            u = urllib.parse.urlsplit(self.path)
            path = u.path
            qs = urllib.parse.parse_qs(u.query)

            if path in ("/health", "/healthz"):
                self._json(200, {"status": "ok", "version": __version__, "task_running": app.tasks.busy})
                return
            if path == "/login":
                self._serve_static("login.html")
                return
            if path.startswith("/static/"):
                self._serve_static(path[len("/static/") :])
                return
            if path == "/favicon.ico":
                self._serve_static("favicon.svg")
                return
            if path == "/" or path == "/index.html":
                if not self._authed():
                    self._redirect("/login")
                    return
                self._serve_static("index.html")
                return

            if not path.startswith("/api/"):
                self._err(404, "not found")
                return
            if path == "/api/auth/me":
                self._json(200, {"ok": True, "authed": self._authed(), "version": __version__})
                return
            if not self._authed():
                self._err(401, "未登录或会话已过期")
                return

            if path == "/api/overview":
                if qs.get("force"):
                    app.db_summary(force=True)
                self._json(200, app.overview())
            elif path == "/api/emby/libraries":
                self._json(200, app.list_emby_libraries_view(force=bool(qs.get("force"))))
            elif path.startswith("/api/emby/libraries/image/"):
                iid = urllib.parse.unquote(path[len("/api/emby/libraries/image/") :]).strip("/")
                nm = (qs.get("name") or [""])[0]
                ct = (qs.get("ctype") or [""])[0]
                data, ctype_h, is_real = app.get_emby_library_image_bytes(iid, name=nm, ctype=ct)
                cache = "private, max-age=300" if is_real else "no-cache"
                self._send_bytes(200, data, ctype_h, cache=cache)
            elif path == "/api/dashboard/stats":
                rng = (qs.get("range") or ["24h"])[0]
                self._json(200, app.dashboard_stats(rng))
            elif path == "/api/ua-bans":
                self._json(200, {"ok": True, "bans": app.list_ua_bans()})
            elif path == "/api/settings":
                data = effective_settings(app)
                data["schedules_view"] = schedule_next_runs(app.cfg)
                data["groups"] = [{"key": g, "label": GROUP_LABELS.get(g, g)} for g in app._all_groups()]
                data["emby_users"] = app.list_emby_users_view().get("users", [])
                self._json(200, data)
            elif path == "/api/tasks/status":
                limit = int((qs.get("limit") or ["50"])[0])
                self._json(200, {"current": app.tasks.current(), "history": app.tasks.history(limit)})
            elif path == "/api/life/status":
                lim = int((qs.get("limit") or ["50"])[0] or 50)
                self._json(200, {"ok": True, **app.life_status_view(recent_limit=max(1, min(lim, 200)))})
            elif path == "/api/tasks/stream":
                self._sse(int((qs.get("since") or ["0"])[0] or 0))
            elif path.startswith("/api/tasks/log/"):
                self._task_log(path.rsplit("/", 1)[-1], download=bool(qs.get("download")))
            elif path == "/api/logs":
                kind = (qs.get("kind") or ["all"])[0]
                q = (qs.get("q") or [""])[0]
                limit = int((qs.get("limit") or ["500"])[0])
                self._json(200, read_system_logs(app.cfg.log_dir, kind=kind, q=q, limit=limit))
            elif path == "/api/gateway":
                info = app.gateway_info()
                info["proxy"] = app.proxy_dashboard()
                self._json(200, info)
            elif path == "/api/proxy/status":
                self._json(200, app.proxy_dashboard())
            elif path == "/api/master/status":
                self._json(200, {"ok": True, "master": app.master_status(live=bool(qs.get("live")))})
            elif path.startswith("/api/master/qr/image/"):
                qsid = path.rsplit("/", 1)[-1]
                try:
                    png = app.accounts.qr.fetch_qr_png(qsid, owner_scope="master")
                    self._send_bytes(200, png, "image/png")
                except Exception as exc:
                    self._err(404, str(exc))
            elif path.startswith("/api/master/qr/poll/"):
                qsid = path.rsplit("/", 1)[-1]
                self._json(200, {"ok": True, **app.accounts.qr.poll(qsid, owner_scope="master")})
            elif path == "/api/pool/accounts":
                self._json(
                    200,
                    {
                        "ok": True,
                        "master": app.master_status(live=False),
                        "accounts": app.accounts.public_account_list(kinds=("pool", "relay")),
                        "require_relay": app.cfg.proxy.require_relay,
                        "default_cache_dir": app.cfg.proxy.default_cache_dir,
                        "default_cache_quota_gb": app.cfg.proxy.default_cache_quota_gb,
                    },
                )
            elif path.startswith("/api/pool/qr/image/"):
                qsid = path.rsplit("/", 1)[-1]
                try:
                    png = app.accounts.qr.fetch_qr_png(qsid, owner_scope="admin")
                    self._send_bytes(200, png, "image/png")
                except Exception as exc:
                    self._err(404, str(exc))
            elif path.startswith("/api/pool/qr/poll/"):
                qsid = path.rsplit("/", 1)[-1]
                self._json(200, {"ok": True, **app.accounts.qr.poll(qsid, owner_scope="admin")})
            elif path == "/api/users":
                self._json(200, app.list_emby_users_view())
            elif path == "/api/users/detail":
                uid = (qs.get("uid") or [""])[0]
                lim = int((qs.get("limit") or ["20"])[0] or 20)
                off = int((qs.get("offset") or ["0"])[0] or 0)
                self._json(200, app.get_emby_user_detail(uid, limit=lim, offset=off))
            elif path.startswith("/api/users/avatar/"):
                uid = urllib.parse.unquote(path[len("/api/users/avatar/") :]).strip("/")
                data, ctype, is_custom = app.get_emby_user_avatar_bytes(uid)
                cache = "private, max-age=120" if is_custom else "no-cache"
                self._send_bytes(200, data, ctype, cache=cache)
            elif path == "/api/invites":
                self._json(200, {"ok": True, "invites": app.list_invites(), "external_emby_url": app.cfg.proxy.external_emby_url})
            elif path == "/api/fs/dirs":
                self._fs_dirs((qs.get("path") or ["/"])[0])
            elif path == "/api/cron/preview":
                self._cron_preview((qs.get("expr") or [""])[0])
            else:
                self._err(404, "unknown api")

        def _route_post(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path == "/api/auth/login":
                body = self._read_json()
                self._login(body)
                return
            if path == "/api/auth/logout":
                self._read_json()
                sec_attr = "; Secure" if (self.headers.get("X-Forwarded-Proto") or "").lower() == "https" else ""
                self._json(
                    200,
                    {"ok": True},
                    extra={"Set-Cookie": f"{COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict{sec_attr}"},
                )
                return
            # 先鉴权再读取请求体，防止未登录恶意声明 2MB Content-Length 耗尽内存与线程
            if not self._authed():
                self.close_connection = True
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    if 0 < n <= 4096:
                        self.rfile.read(n)
                except Exception:
                    pass
                self._err(401, "未登录或会话已过期")
                return
            if self.headers.get("X-Hub115") != "1":
                self.close_connection = True
                self._err(403, "缺少 X-Hub115 请求头")
                return
            body = self._read_json()

            if path == "/api/auth/password":
                old = str(body.get("old") or "")
                new = str(body.get("new") or "")
                if not app.auth.verify_password(old):
                    self._err(400, "原密码错误")
                    return
                if len(new) < 8:
                    self._err(400, "新密码至少 8 位")
                    return
                app.auth.set_password(new)
                token = app.auth.issue_token(app.cfg.web.session_hours)
                self._json(200, {"ok": True}, extra={"Set-Cookie": self._cookie(token)})
            elif path == "/api/tasks/run":
                spec = app.resolve_run_request(body)
                try:
                    rec = app.tasks.start(spec)
                except TaskBusyError as exc:
                    self._err(409, str(exc))
                    return
                self._json(200, {"ok": True, "task": rec})
            elif path == "/api/tasks/stop":
                self._json(200, {"ok": app.tasks.stop()})
            elif path == "/api/life/settings":
                patch: dict[str, Any] = {}
                for k in ("enabled", "interval", "channel", "auto_full", "emby_delay"):
                    if k in body:
                        patch[k] = body[k]
                cfg = app.store.save_settings({"life": patch})
                app.reload_cfg(cfg)
                if patch.get("enabled") is True and cfg.db_path.is_file():
                    try:
                        snap0 = get_life_status_snapshot(cfg, recent_limit=0)
                        if int((snap0.get("state") or {}).get("paused") or 0) == 1:
                            LifeEngine(cfg, app.log.info).resume()
                    except Exception:
                        pass
                if cfg.life.enabled:
                    app.life_runner.kick(force=True)
                self._json(200, {"ok": True, **app.life_status_view(recent_limit=20)})
            elif path == "/api/life/run":
                started = app.life_runner.kick(force=True)
                self._json(200, {"ok": True, "kicked": started})
            elif path == "/api/life/pause":
                LifeEngine(app.cfg, app.log.info).pause()
                self._json(200, {"ok": True, **app.life_status_view(recent_limit=20)})
            elif path == "/api/life/resume":
                LifeEngine(app.cfg, app.log.info).resume()
                app.life_runner.kick(force=True)
                self._json(200, {"ok": True, **app.life_status_view(recent_limit=20)})
            elif path == "/api/life/anchor":
                mode = str(body.get("mode") or "auto").strip().lower()
                if mode not in ("auto", "now"):
                    raise ValueError("mode 仅支持 auto 或 now")
                try:
                    res = LifeEngine(app.cfg, app.log.info).anchor(mode=mode, wait_lock_seconds=10.0)
                except (AccountLockBusyError, WriteLockBusyError, LifeSingletonBusyError) as exc:
                    self._err(409, f"当前有同步或增量任务正在执行，请稍后再重新锚定: {exc}")
                    return
                if app.cfg.life.enabled:
                    app.life_runner.kick(force=True)
                self._json(200, {"ok": True, "anchor": res, **app.life_status_view(recent_limit=20)})
            elif path == "/api/mappings/save":
                orig_name = body.get("original_name") or None
                mp_in = dict(body.get("mapping") or {})
                prev_enabled = {m.name for m in app.cfg.mappings if m.enabled}
                cfg = app.store.upsert_mapping(orig_name, mp_in)
                app.reload_cfg(cfg)
                new_enabled = {m.name for m in cfg.mappings if m.enabled}
                if cfg.life.enabled and (new_enabled - prev_enabled) and cfg.db_path.is_file():
                    conn_lf = connect(cfg.db_path, readonly=False)
                    try:
                        life_set_state(conn_lf, needs_full=1)
                    finally:
                        conn_lf.close()
                self._json(200, {"ok": True, "warnings": list(cfg.warnings)})
            elif path == "/api/mappings/delete":
                cfg = app.store.delete_mapping(str(body.get("name") or ""))
                app.reload_cfg(cfg)
                self._json(200, {"ok": True})
            elif path == "/api/mappings/toggle":
                m_name = str(body.get("name") or "")
                en_flag = bool(body.get("enabled"))
                was_enabled = any(m.name == m_name and m.enabled for m in app.cfg.mappings)
                cfg = app.store.toggle_mapping(m_name, en_flag)
                app.reload_cfg(cfg)
                if cfg.life.enabled and en_flag and not was_enabled and cfg.db_path.is_file():
                    conn_lf = connect(cfg.db_path, readonly=False)
                    try:
                        life_set_state(conn_lf, needs_full=1)
                    finally:
                        conn_lf.close()
                self._json(200, {"ok": True})
            elif path == "/api/mappings/reorder":
                cfg = app.store.reorder_mappings([str(x) for x in (body.get("names") or [])])
                app.reload_cfg(cfg)
                self._json(200, {"ok": True})
            elif path == "/api/emby/libraries/refresh":
                self._json(200, app.refresh_emby_library(str(body.get("item_id") or "")))
            elif path == "/api/settings":
                cfg = app.store.save_settings(body)
                app.reload_cfg(cfg)
                self._json(200, {"ok": True, "warnings": list(cfg.warnings)})
            elif path == "/api/schedules":
                items = body.get("schedules")
                if not isinstance(items, list):
                    raise ValueError("schedules 必须为数组")
                cfg = app.store.save_schedules(items)
                app.reload_cfg(cfg)
                self._json(200, {"ok": True, "schedules": schedule_next_runs(cfg), "warnings": list(cfg.warnings)})
            elif path == "/api/logs/clear":
                self._json(200, {"ok": True, "cleared": clear_logs(app.cfg.log_dir)})
            elif path == "/api/master/qr/start":
                role = str(body.get("role") or "work").strip().lower()
                default_app = "qipad" if role == "auth" else "wechatmini"
                res = app.accounts.qr.start(app=str(body.get("app") or default_app), owner_scope="master")
                self._json(200, {"ok": True, **res})
            elif path == "/api/master/save":
                st = app.save_master_cookie(
                    role=str(body.get("role") or "work"),
                    cookie_str=str(body.get("cookie") or ""),
                    session_id=str(body.get("session_id") or "").strip(),
                    login_app=str(body.get("login_app") or "").strip(),
                )
                self._json(200, {"ok": True, "master": st})
            elif path == "/api/master/verify":
                self._json(200, {"ok": True, "master": app.master_status(live=True)})
            elif path == "/api/pool/qr/start":
                res = app.accounts.qr.start(app=str(body.get("app") or "alipaymini"), owner_scope="admin")
                self._json(200, {"ok": True, **res})
            elif path == "/api/pool/accounts/save":
                qsid = str(body.get("session_id") or "").strip()
                raw_ck = str(body.get("cookie") or "").strip()
                login_app = str(body.get("login_app") or "").strip()
                if qsid:
                    raw_ck, login_app = app.accounts.qr.consume_cookie(qsid, owner_scope="admin")
                acc_id = int(body["id"]) if body.get("id") not in (None, "", 0) else None
                res = app.accounts.upsert_server_account(
                    account_id=acc_id,
                    kind=str(body.get("kind") or "pool").strip().lower(),
                    name=str(body.get("name") or "").strip(),
                    cookie_str=raw_ck,
                    login_app=login_app,
                    cache_dir_path=str(body.get("cache_dir_path") or "").strip(),
                    cache_quota_gb=int(body["cache_quota_gb"]) if body.get("cache_quota_gb") not in (None, "") else None,
                    max_concurrent=int(body["max_concurrent"]) if body.get("max_concurrent") not in (None, "") else None,
                    weight=int(body.get("weight") or 100),
                    rate=float(body["rate"]) if body.get("rate") not in (None, "") else None,
                    enabled=bool(body.get("enabled", True)),
                )
                app.notify_proxy_reload(evict_account_id=res["id"])
                self._json(200, {"ok": True, "account": res})
            elif path == "/api/pool/accounts/scan":
                res = app.accounts.scan_cache_dir(int(body.get("id") or 0))
                self._json(200, {"ok": True, **res})
            elif path == "/api/pool/accounts/space":
                res = app.accounts.refresh_space(int(body.get("id") or 0))
                self._json(200, {"ok": True, **res})
            elif path == "/api/pool/accounts/delete":
                aid = int(body.get("id") or 0)
                ok = app.accounts.delete_account(aid)
                app.notify_proxy_reload(evict_account_id=aid)
                self._json(200, {"ok": ok})
            elif path == "/api/users/sync-emby":
                self._json(200, app.sync_emby_users())
            elif path == "/api/users/create":
                self._json(200, app.create_emby_user_and_policy(body))
            elif path == "/api/users/password":
                self._json(200, app.reset_emby_user_password(str(body.get("emby_user_id") or ""), str(body.get("password") or "")))
            elif path == "/api/users/delete":
                self._json(200, app.delete_emby_user_record(str(body.get("emby_user_id") or ""), delete_in_emby=bool(body.get("delete_in_emby"))))
            elif path == "/api/users/save":
                items = body.get("users") if isinstance(body.get("users"), list) else [body]
                self._json(200, app.save_emby_users(items))
            elif path == "/api/users/toggle":
                self._json(200, app.toggle_emby_user(str(body.get("emby_user_id") or ""), bool(body.get("enabled"))))
            elif path == "/api/users/history/clear":
                n = app.clear_emby_user_history(str(body.get("emby_user_id") or ""))
                self._json(200, {"ok": True, "deleted": n})
            elif path == "/api/users/avatar":
                self._json(200, app.upload_emby_user_avatar(str(body.get("emby_user_id") or ""), str(body.get("data_url") or "")))
            elif path == "/api/users/avatar/delete":
                self._json(200, app.delete_emby_user_avatar(str(body.get("emby_user_id") or "")))
            elif path == "/api/invites/create":
                self._json(200, app.create_invite(body))
            elif path == "/api/invites/revoke":
                app.revoke_invite(int(body.get("id") or 0))
                self._json(200, {"ok": True})
            elif path == "/api/proxy/cache/clear":
                d, err = app.proxy_req("/_internal/cache/clear", method="POST", body=body)
                if d is None:
                    self._err(502, f"Emby 反代 (:{app.cfg.proxy.port}) 未响应: {err}")
                else:
                    self._json(200, d)
            elif path == "/api/proxy/negcache/clear":
                d, err = app.proxy_req("/_internal/negcache/clear", method="POST", body=body)
                if d is None:
                    self._err(502, f"Emby 反代 (:{app.cfg.proxy.port}) 未响应: {err}")
                else:
                    self._json(200, d)
            elif path == "/api/proxy/sessions/kill":
                d, err = app.proxy_req("/_internal/sessions/kill", method="POST", body=body)
                if d is None:
                    self._err(502, f"Emby 反代 (:{app.cfg.proxy.port}) 未响应: {err}")
                else:
                    self._json(200, d)
            elif path == "/api/proxy/reload":
                d, err = app.proxy_req("/_internal/reload", method="POST", body={})
                if d is None:
                    self._err(502, f"Emby 反代 (:{app.cfg.proxy.port}) 未响应: {err}")
                else:
                    self._json(200, {"ok": True})
            elif path == "/api/ua-bans/add":
                self._json(
                    200,
                    {
                        "ok": True,
                        **app.add_ua_ban(
                            str(body.get("ua_pattern") or ""),
                            reason=str(body.get("reason") or ""),
                            emby_user_id=str(body.get("emby_user_id") or ""),
                        ),
                    },
                )
            elif path == "/api/ua-bans/delete":
                self._json(200, {"ok": app.delete_ua_ban(int(body.get("id") or 0))})
            else:
                self._err(404, "unknown api")

        # ---------------------------------------------------- 具体处理
        def _cookie(self, token: str) -> str:
            max_age = int(app.cfg.web.session_hours * 3600)
            sec_attr = "; Secure" if (self.headers.get("X-Forwarded-Proto") or "").lower() == "https" else ""
            return f"{COOKIE_NAME}={token}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Strict{sec_attr}"

        def _login(self, body: dict[str, Any]) -> None:
            ip = self._client_ip()
            remain = app.auth.check_throttle(ip)
            if remain > 0:
                self._err(429, f"登录失败次数过多，请 {int(remain) + 1} 秒后再试")
                return
            if not app.auth.verify_login(ip, str(body.get("password") or "")):
                app.log.warning("[hub115-web] 登录失败 ip=%s", ip)
                self._err(401, "密码错误")
                return
            token = app.auth.issue_token(app.cfg.web.session_hours)
            app.log.info("[hub115-web] 登录成功 ip=%s", ip)
            self._json(200, {"ok": True}, extra={"Set-Cookie": self._cookie(token)})

        def _task_log(self, tid_s: str, *, download: bool) -> None:
            try:
                tid = int(tid_s)
            except ValueError:
                self._err(400, "invalid task id")
                return
            p = app.tasks.log_path(tid)
            if not p.is_file():
                self._err(404, "日志不存在（可能已被清理）")
                return
            size = p.stat().st_size
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-store")
            self._common_headers()
            if download:
                self.send_header("Content-Disposition", f'attachment; filename="hub115_task_{tid}.log"')
            self.end_headers()
            if self.command != "HEAD":
                with open(p, "rb") as fp:
                    while True:
                        blk = fp.read(65536)
                        if not blk:
                            break
                        self.wfile.write(blk)

        def _fs_dirs(self, raw: str) -> None:
            p = Path(raw or "/").expanduser()
            if not p.is_absolute():
                p = Path("/") / p
            try:
                p = p.resolve()
            except OSError:
                pass
            if not p.is_dir():
                self._err(404, f"目录不存在: {p}")
                return
            dirs: list[str] = []
            try:
                with os.scandir(p) as it:
                    for e in it:
                        try:
                            if e.is_dir(follow_symlinks=True) and not e.name.startswith("."):
                                dirs.append(e.name)
                        except OSError:
                            continue
            except OSError as exc:
                self._err(403, f"无法读取目录: {exc}")
                return
            dirs.sort(key=str.casefold)
            parent = str(p.parent) if p.parent != p else None
            self._json(200, {"path": str(p), "parent": parent, "dirs": dirs[:800], "truncated": len(dirs) > 800})

        def _cron_preview(self, expr: str) -> None:
            try:
                ce = parse_cron(expr)
            except CronError as exc:
                self._json(200, {"ok": False, "error": str(exc)})
                return
            from datetime import datetime

            runs: list[str] = []
            cur = datetime.now()
            for _ in range(5):
                n = ce.next_after(cur)
                if n is None:
                    break
                runs.append(n.strftime("%Y-%m-%d %H:%M"))
                cur = n
            self._json(200, {"ok": True, "expr": ce.expr, "next_runs": runs})

        def _sse(self, since: int) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self._common_headers()
            self.end_headers()
            self.close_connection = True
            cur0 = app.tasks.current()
            last_state = ((cur0 or {}).get("id"), (cur0 or {}).get("status"))
            init = json.dumps({"seq": since, "task": cur0}, ensure_ascii=False, default=_json_default)
            self.wfile.write(f"retry: 3000\ndata: {init}\n\n".encode("utf-8"))
            self.wfile.flush()
            deadline = time.time() + 3600
            while time.time() < deadline:
                lines, seq = app.tasks.wait_lines(since, timeout=12.0)
                cur = app.tasks.current()
                state_key = (cur or {}).get("id"), (cur or {}).get("status")
                payload: dict[str, Any] = {"seq": seq}
                if lines:
                    payload["lines"] = [[s, t] for s, t in lines[-1500:]]
                    since = lines[-1][0]
                if lines or state_key != last_state:
                    payload["task"] = cur
                    last_state = state_key
                    data = json.dumps(payload, ensure_ascii=False, default=_json_default)
                    self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                else:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()

    return Handler


def reset_admin_password(cfg: HubConfig) -> str:
    store = AuthStore(cfg.db_path.parent / "web_auth.json")
    store.load_or_init()
    return store.reset_random()


def serve_web(cfg: HubConfig, *, host: Optional[str] = None, port: Optional[int] = None, logger: Logger) -> int:
    app = WebApp(cfg, logger)
    init_pwd = app.auth.load_or_init()
    if init_pwd:
        # 先于端口绑定输出，避免绑定失败时初始密码丢失
        logger.warning("[hub115-web] 首次启动已生成管理员初始密码: %s （登录后请在「系统设置」修改）", init_pwd)
    bind_host = str(host or cfg.web.host or "0.0.0.0").strip()
    bind_port = int(port or cfg.web.port or 8099)
    httpd = _Server((bind_host, bind_port), _make_handler(app, verbose=logger.isEnabledFor(10)))

    def _shutdown(signum, _frame):
        logger.info("[hub115-web] 收到信号 %s，正在关闭管理面板...", signum)
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    for sig in (getattr(signal, "SIGINT", None), getattr(signal, "SIGTERM", None)):
        if sig is not None:
            try:
                signal.signal(sig, _shutdown)
            except Exception:
                pass

    app.scheduler.start()
    app.life_runner.start()
    logger.info(
        "[hub115-web] 管理面板已启动: http://%s:%s | config=%s | 定时计划 %d 个 | 实时增量=%s",
        bind_host,
        bind_port,
        cfg.config_path,
        len(cfg.web.schedules),
        "开" if cfg.life.enabled else "关",
    )
    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        app.life_runner.stop()
        app.scheduler.stop()
        app.tasks.shutdown()
        app.accounts.close_all()
        httpd.server_close()
        logger.info("[hub115-web] 管理面板已停止")
    return 0


__all__ = ["WebApp", "serve_web", "reset_admin_password"]
