# -*- coding: utf-8 -*-
"""
管理面板配置读写（直接编辑 config.json，保留未知字段）：
  - 写入前先在同目录生成临时文件并用 load_config() 完整强校验，通过后才原子替换；
  - 保留原文件属主与 0600 权限；
  - 对外输出时屏蔽 Emby API Key 等敏感字段。
"""

from __future__ import annotations

import copy
import json
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional

from ..core.config import (
    ConfigError,
    HubConfig,
    emby_delete_from_raw,
    emby_delete_problem,
    load_config,
    webhook_from_raw,
    webhook_problem,
)
from ..core.config import telegram_commands_problem, telegram_from_raw, telegram_problem

_SECTION_KEYS: dict[str, tuple[str, ...]] = {
    "safety": (
        "max_delete_ratio",
        "max_delete_count",
        "max_api_calls",
        "adopt_existing_strm",
        "prune_orphan_strm",
        "prune_orphan_mediainfo",
        "preserve_mtime_on_rewrite",
        "fsync",
        "owner",
        "file_mode",
        "dir_mode",
        "naming_mode",
    ),
    "subtitles": ("enabled", "exts", "match", "max_size_mb", "max_downloads_per_run"),
    "metadata": (
        "enabled", "exts", "max_size_mb", "max_downloads_per_run",
        "upload_enabled", "upload_existing", "upload_exts", "upload_max_size_mb",
        "upload_max_files_per_run", "upload_interval_minutes", "upload_stable_seconds",
    ),
    "filters": ("video_exts", "min_video_size_mb", "exclude_dir_names", "exclude_regex"),
    "emby": ("enabled", "url", "api_key", "timeout", "batch_size", "collapse_threshold"),
    "gateway": ("host", "port", "link_cache_ttl", "link_cache_max", "rate", "allow_master_temp_mode"),
    "proxy": (
        "host",
        "port",
        "emby_url",
        "emby_api_key",
        "match_base_urls",
        "default_user_mode",
        "require_relay",
        "link_cache_ttl",
        "link_cache_max",
        "negative_cache_ttl",
        "account_max_concurrent",
        "daily_transfer_limit",
        "per_minute_transfer_limit",
        "allow_transcode_strm",
        "portal_enabled",
        "external_emby_url",
        "notice",
        "rate",
        "default_cache_dir",
        "default_cache_quota_gb",
        "proxy_url",
        "template_emby_user_id",
        "fast_digit_search",
    ),
    "web": ("host", "port", "session_hours", "gateway_url", "schedules"),
    "life": (
        "enabled",
        "interval",
        "channel",
        "app",
        "cooldown",
        "max_pages",
        "budget_per_tick",
        "flood_events",
        "backfill_max_hours",
        "keep_days",
        "auto_full",
        "emby_delay",
        "emby_max_items",
    ),
    "backup": (
        "daily_limit_bytes",
        "window_slack_min",
        "max_files",
        "lanes_per_file",
        "max_threads",
        "part_size_mb",
        "buffer_budget_mb",
        "bwlimit_mbps",
    ),
    "mediainfo": (
        "enabled",
        "bin",
        "max_concurrency",
        "timeout_sec",
        "max_bytes_mb",
        "range_cache_ttl",
        "p115_probes_per_hour",
        "parse_speed",
    ),
    "tidy": (
        "enabled",
        "tmdb_api_key",
        "tmdb_language",
        "douban_api_key",
        "use_douban",
        "proxy",
        "max_workers",
        "plan_ttl_hours",
        "max_ops_per_job",
        "metadb",
        "defaults",
        "merge",
    ),
}

_TIDY_METADB_KEYS: tuple[str, ...] = (
    "mode",
    "external_path",
    "managed_file",
    "managed_fp_file",
    "writeback",
    "writeback_min_votes",
    "trust_live_aliases",
    "max_download_mb",
    "max_uncompressed_mb",
)
_TIDY_DEFAULTS_KEYS: tuple[str, ...] = (
    "wash_versions",
    "strip_movie_chinese",
    "keep_subtitles",
    "clean_junk",
    "use_name_size_l0",
    "align_movie_year",
    "sha1_use_std_filename",
    "movie_root_name",
    "concert_root_name",
    "series_root_name",
)
_TIDY_MERGE_KEYS: tuple[str, ...] = (
    "configured",
    "default_mode",
    "movie_target_mapping",
    "movie_compare_mappings",
    "concert_target_mapping",
    "concert_compare_mappings",
    "series_target_mappings",
    "series_default_mapping",
    "series_compare_extra_mappings",
    "custom_folder_cid",
    "custom_folder_path",
    "coexist_policy",
    "source_loser_action",
    "clean_empty_source_dirs",
    "keep_source_category_dirs",
    "wash_versions",
    "hdr_wash_1080_web",
    "sink_metadb",
    "emby_delete_prune_mode",
)

_MAPPING_KEYS: tuple[str, ...] = (
    "name",
    "label",
    "group",
    "enabled",
    "cloud",
    "local_root",
    "emby_root",
    "subtitles",
    "metadata",
    "metadata_upload",
    "files_type_filter",
    "adopt_existing_strm",
    "emby_delete",
)

SECRET_PLACEHOLDER = "********"


def _merge_webhook(cur: Any, patch: dict[str, Any]) -> dict[str, Any]:
    """地址与密钥留空即保留；换地址须重填或清除密钥，避免旧密钥发给新接收方。"""
    cur = cur if isinstance(cur, dict) else {}
    new = {**cur, **{k: patch[k] for k in ("enabled", "header_name") if k in patch}}
    typed = {k: str(patch.get(k) or "").strip() for k in ("url", "header_value")}
    typed = {k: v for k, v in typed.items() if v and v != SECRET_PLACEHOLDER}
    if patch.get("clear_header_value"):
        new["header_value"] = ""
    new.update(typed)
    if new.get("url") != cur.get("url") and new.get("header_value") and "header_value" not in typed:
        raise ConfigError("更换 webhook 地址时请重新填写密钥，或勾选清除已保存的密钥")
    problem = webhook_problem(webhook_from_raw(new))
    if problem:
        raise ConfigError(problem)
    return new


def _merge_emby_delete(cur: Any, patch: dict[str, Any]) -> dict[str, Any]:
    """token 留空即保留；scope 默认 selected（写入配置时省略默认值保持整洁）。"""
    cur = cur if isinstance(cur, dict) else {}
    new = {**cur, **{k: patch[k] for k in ("enabled", "scope", "max_files_per_event", "max_files_per_day") if k in patch}}
    if isinstance(new.get("scope"), str):
        new["scope"] = new["scope"].strip().lower() or "selected"
    token = str(patch.get("token") or "").strip()
    if token and token != SECRET_PLACEHOLDER:
        new["token"] = token
    problem = emby_delete_problem(emby_delete_from_raw(new))
    if problem:
        raise ConfigError(problem)
    if new.get("scope") == "selected":
        new.pop("scope", None)
    return new


def _merge_telegram(cur: Any, patch: dict[str, Any]) -> dict[str, Any]:
    """Token 留空即保留；换 API 地址须重填或清除，避免旧 Token 发给新接收方。"""
    cur = cur if isinstance(cur, dict) else {}
    keys = ("enabled", "targets", "alerts", "tasks", "ingest", "api_base", "commands", "users", "link_dir")
    new = {**cur, **{k: patch[k] for k in keys if k in patch}}
    token = str(patch.get("bot_token") or "").strip()
    if patch.get("clear_bot_token"):
        new["bot_token"] = ""
    if token and token != SECRET_PLACEHOLDER:
        new["bot_token"] = token
    proxy = patch.get("proxy")
    if patch.get("clear_proxy"):
        new["proxy"] = ""
    elif proxy is not None and proxy != SECRET_PLACEHOLDER:
        new["proxy"] = str(proxy).strip()
    moved = str(new.get("api_base") or "").strip().rstrip("/") != str(cur.get("api_base") or "").strip().rstrip("/")
    if moved and new.get("bot_token") and new["bot_token"] != token:
        raise ConfigError("更换 Telegram API 地址时请重新填写 Bot Token，或勾选清除已保存的 Token")
    tg = telegram_from_raw(new)
    if problem := telegram_problem(tg) or telegram_commands_problem(tg):
        raise ConfigError(problem)
    return new


class ConfigStore:
    def __init__(self, config_path: Path):
        self.path = Path(config_path)
        self._lock = threading.Lock()

    # ------------------------------------------------------------ 读取
    def read_raw(self) -> dict[str, Any]:
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ConfigError("配置文件顶层必须为 JSON 对象")
        return raw

    def public_settings(self) -> dict[str, Any]:
        raw = self.read_raw()
        out: dict[str, Any] = {"base_url": raw.get("base_url", ""), "db_path": raw.get("db_path", ""), "log_dir": raw.get("log_dir", "")}
        for sec in _SECTION_KEYS:
            out[sec] = copy.deepcopy(raw.get(sec) or {})
        emby = out["emby"]
        emby["api_key_set"] = bool(str(emby.get("api_key") or "").strip())
        emby["api_key"] = SECRET_PLACEHOLDER if emby["api_key_set"] else ""
        proxy = out.get("proxy")
        if isinstance(proxy, dict):
            pk = str(proxy.get("emby_api_key") or "").strip()
            proxy["emby_api_key_set"] = bool(pk)
            proxy["emby_api_key"] = SECRET_PLACEHOLDER if pk else ""
        td = out.get("tidy")
        if isinstance(td, dict):
            tk = str(td.get("tmdb_api_key") or "").strip()
            dk = str(td.get("douban_api_key") or "").strip()
            px = str(td.get("proxy") or "").strip()
            td["tmdb_api_key_set"] = bool(tk)
            td["tmdb_api_key"] = SECRET_PLACEHOLDER if tk else ""
            td["douban_api_key_set"] = bool(dk)
            td["douban_api_key"] = SECRET_PLACEHOLDER if dk else ""
            if px:
                from ..tidy.net import proxy_safe_info

                pi = proxy_safe_info(px)
                td["proxy_auth_set"] = bool(pi.get("auth_set"))
                td["proxy_display"] = str(pi.get("display") or "")
                td["proxy"] = SECRET_PLACEHOLDER if pi.get("auth_set") else str(pi.get("display") or px)
            else:
                td["proxy_auth_set"] = False
                td["proxy_display"] = ""
                td["proxy"] = ""
        acc = raw.get("account") or {}
        out["account"] = {
            "cookie_path": acc.get("cookie_path", ""),
            "open_token_path": acc.get("open_token_path", ""),
            "rate": acc.get("rate", 3.0),
            "lock_wait_seconds": acc.get("lock_wait_seconds", 0),
        }
        return out

    # ------------------------------------------------------------ 写入
    def _commit(self, raw: dict[str, Any]) -> HubConfig:
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.{threading.get_ident() % 10000}.edit.tmp")
        payload = (json.dumps(raw, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        try:
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, payload)
                os.fsync(fd)
            finally:
                os.close(fd)
            try:
                st = os.stat(self.path)
                if hasattr(os, "chown"):
                    try:
                        os.chown(str(tmp), st.st_uid, st.st_gid)
                    except OSError:
                        pass
            except OSError:
                pass
            cfg = load_config(tmp)
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        self._version = getattr(self, "_version", 0) + 1
        # 重新以正式路径加载，确保 config_path 指向真实文件
        return load_config(self.path)

    def replace_raw(self, builder: Callable[[dict[str, Any]], dict[str, Any]]) -> HubConfig:
        """在写锁保护下原子执行整份原始配置的读取-构建-强校验-替换（供配置迁移导入/回滚使用）。"""
        with self._lock:
            cur_raw = self.read_raw()
            new_raw = builder(copy.deepcopy(cur_raw))
            if not isinstance(new_raw, dict):
                raise ConfigError("配置构造结果必须为 JSON 对象")
            return self._commit(new_raw)

    def save_settings(self, patch: dict[str, Any]) -> HubConfig:
        with self._lock:
            raw = self.read_raw()
            if "base_url" in patch:
                raw["base_url"] = str(patch.get("base_url") or "").strip()
            for sec, keys in _SECTION_KEYS.items():
                sp = patch.get(sec)
                if not isinstance(sp, dict):
                    continue
                cur = raw.get(sec)
                if not isinstance(cur, dict):
                    cur = {}
                for k in keys:
                    if k not in sp:
                        continue
                    val = sp[k]
                    if (sec in ("emby", "proxy") and k == "api_key") or (sec == "proxy" and k == "emby_api_key"):
                        s = str(val or "").strip()
                        if not s or s == SECRET_PLACEHOLDER:
                            continue
                        val = s
                    elif sec == "tidy" and k in ("tmdb_api_key", "douban_api_key"):
                        s = str(val or "").strip()
                        if not s or s == SECRET_PLACEHOLDER:
                            continue
                        val = s
                    elif sec == "tidy" and k == "proxy":
                        s = str(val or "").strip()
                        if s == SECRET_PLACEHOLDER:
                            continue
                        if not s and not sp.get("clear_proxy"):
                            # 若当前代理含认证凭据，留空默认保留旧值（显式勾选清除才置空）
                            if "@" in str(cur.get("proxy") or ""):
                                continue
                        val = s
                    elif sec == "tidy" and k == "metadb" and isinstance(val, dict):
                        # 安全约束：mode / external_path / managed_file 必须经 /api/tidy/metadb/switch 路径与触发器校验写入，
                        # 禁止通过通用 /api/settings 直接覆盖绕过 UNC 与触发器安全检查
                        sub_cur = dict(cur.get("metadb") or {}) if isinstance(cur.get("metadb"), dict) else {}
                        for mk in _TIDY_METADB_KEYS:
                            if mk in ("mode", "external_path", "managed_file", "managed_fp_file"):
                                continue
                            if mk in val:
                                sub_cur[mk] = val[mk]
                        val = sub_cur
                    elif sec == "tidy" and k == "defaults" and isinstance(val, dict):
                        sub_cur = dict(cur.get("defaults") or {}) if isinstance(cur.get("defaults"), dict) else {}
                        for dk in _TIDY_DEFAULTS_KEYS:
                            if dk in val:
                                sub_cur[dk] = val[dk]
                        val = sub_cur
                    elif sec == "tidy" and k == "merge" and isinstance(val, dict):
                        sub_cur = dict(cur.get("merge") or {}) if isinstance(cur.get("merge"), dict) else {}
                        touched_route = False
                        for mgk in _TIDY_MERGE_KEYS:
                            if mgk in val:
                                sub_cur[mgk] = val[mgk]
                                if mgk in (
                                    "movie_target_mapping",
                                    "concert_target_mapping",
                                    "series_target_mappings",
                                    "series_default_mapping",
                                    "custom_folder_cid",
                                ) and val[mgk]:
                                    touched_route = True
                        if touched_route:
                            sub_cur["configured"] = True
                        val = sub_cur
                    cur[k] = val
                if sec == "tidy":
                    if sp.get("clear_tmdb_api_key"):
                        cur["tmdb_api_key"] = ""
                    if sp.get("clear_douban_api_key"):
                        cur["douban_api_key"] = ""
                    if sp.get("clear_proxy"):
                        cur["proxy"] = ""
                raw[sec] = cur
            if isinstance(patch.get("webhook"), dict):
                raw["webhook"] = _merge_webhook(raw.get("webhook"), patch["webhook"])
            if isinstance(patch.get("emby_delete"), dict):
                ed_patch = patch["emby_delete"]
                raw["emby_delete"] = _merge_emby_delete(raw.get("emby_delete"), ed_patch)
                if isinstance(ed_patch.get("mappings"), list):
                    chosen = {str(x).strip() for x in ed_patch["mappings"] if str(x).strip()}
                    for it in raw.get("mappings") or []:
                        if not isinstance(it, dict):
                            continue
                        if str(it.get("name") or "") in chosen:
                            it["emby_delete"] = True
                        else:
                            it.pop("emby_delete", None)
            if isinstance(patch.get("telegram"), dict):
                raw["telegram"] = _merge_telegram(raw.get("telegram"), patch["telegram"])
            return self._commit(raw)

    def update_tidy_metadb(self, patch: dict[str, Any]) -> HubConfig:
        """原子更新 tidy.metadb 指针配置（mode / external_path / managed_file 等）。"""
        with self._lock:
            raw = self.read_raw()
            td = dict(raw.get("tidy") or {}) if isinstance(raw.get("tidy"), dict) else {}
            mdb = dict(td.get("metadb") or {}) if isinstance(td.get("metadb"), dict) else {}
            for k in _TIDY_METADB_KEYS:
                if k in patch:
                    mdb[k] = patch[k]
            td["metadb"] = mdb
            raw["tidy"] = td
            return self._commit(raw)

    def update_tidy_merge(self, patch: dict[str, Any]) -> HubConfig:
        """原子更新 tidy.merge 合并入库默认路由与策略配置。"""
        with self._lock:
            raw = self.read_raw()
            td = dict(raw.get("tidy") or {}) if isinstance(raw.get("tidy"), dict) else {}
            mg = dict(td.get("merge") or {}) if isinstance(td.get("merge"), dict) else {}
            for k in _TIDY_MERGE_KEYS:
                if k in patch:
                    mg[k] = patch[k]
            mg["configured"] = True
            td["merge"] = mg
            raw["tidy"] = td
            return self._commit(raw)

    def save_schedules(self, schedules: list[dict[str, Any]]) -> HubConfig:
        with self._lock:
            raw = self.read_raw()
            web = raw.get("web") if isinstance(raw.get("web"), dict) else {}
            web["schedules"] = schedules
            raw["web"] = web
            return self._commit(raw)

    def upsert_mapping(self, original_name: Optional[str], data: dict[str, Any]) -> HubConfig:
        with self._lock:
            raw = self.read_raw()
            maps = raw.get("mappings")
            if not isinstance(maps, list):
                maps = []
            new_item: dict[str, Any] = {}
            idx_found = -1
            prev_local = ""
            prev_emby = ""
            if original_name:
                for i, it in enumerate(maps):
                    if isinstance(it, dict) and str(it.get("name")) == original_name:
                        idx_found = i
                        new_item = dict(it)
                        prev_local = str(it.get("local_root") or "").strip()
                        prev_emby = str(it.get("emby_root") or "").strip()
                        break
                if idx_found < 0:
                    raise ConfigError(f"未找到要编辑的 mapping: {original_name!r}")
            for k in _MAPPING_KEYS:
                if k in data:
                    new_item[k] = data[k]
            name = str(new_item.get("name") or "").strip()
            if original_name and name != original_name:
                raise ConfigError("mapping 名称与索引库绑定，创建后不可修改（如需改名请新建后删除旧映射）")
            if "emby_root" not in data and prev_emby and prev_emby == prev_local:
                new_item.pop("emby_root", None)
            for opt in ("label", "group", "emby_root"):
                if opt in new_item and not str(new_item.get(opt) or "").strip():
                    new_item.pop(opt, None)
            for tri in ("subtitles", "metadata", "adopt_existing_strm"):
                if tri in new_item and new_item[tri] is None:
                    new_item.pop(tri, None)
            if not new_item.get("metadata_upload"):
                new_item.pop("metadata_upload", None)
            if not new_item.get("files_type_filter"):
                new_item.pop("files_type_filter", None)
            if new_item.get("enabled", True) is True:
                new_item.pop("enabled", None)
            if new_item.get("emby_delete") is False:
                new_item.pop("emby_delete")
            if idx_found >= 0:
                maps[idx_found] = new_item
            else:
                if any(isinstance(it, dict) and str(it.get("name")) == name for it in maps):
                    raise ConfigError(f"mapping 名称已存在: {name!r}")
                maps.append(new_item)
            raw["mappings"] = maps
            return self._commit(raw)

    def delete_mapping(self, name: str) -> HubConfig:
        with self._lock:
            raw = self.read_raw()
            maps = [it for it in (raw.get("mappings") or []) if not (isinstance(it, dict) and str(it.get("name")) == name)]
            if len(maps) == len(raw.get("mappings") or []):
                raise ConfigError(f"未找到 mapping: {name!r}")
            raw["mappings"] = maps
            return self._commit(raw)

    def batch_update_mappings(self, names: list[str], patch: dict[str, Any]) -> tuple[HubConfig, int]:
        """原子批量更新多个映射的常用开关与策略字段（仅修改 patch 中显式传入的字段）。"""
        allowed = {"enabled", "emby_delete", "metadata_upload", "subtitles", "metadata", "adopt_existing_strm", "group"}
        target_names = {str(n or "").strip() for n in names if str(n or "").strip()}
        if not target_names:
            raise ConfigError("请至少选择一个映射")
        if not isinstance(patch, dict) or not patch:
            raise ConfigError("未指定需要批量修改的字段")
        unknown = set(patch.keys()) - allowed
        if unknown:
            raise ConfigError(f"不支持批量修改的字段: {', '.join(sorted(unknown))}")
        with self._lock:
            raw = self.read_raw()
            updated = 0
            for it in raw.get("mappings") or []:
                if not isinstance(it, dict) or str(it.get("name") or "") not in target_names:
                    continue
                updated += 1
                for k, v in patch.items():
                    if k == "enabled":
                        if bool(v):
                            it.pop("enabled", None)
                        else:
                            it["enabled"] = False
                    elif k == "emby_delete":
                        if bool(v):
                            it["emby_delete"] = True
                        else:
                            it.pop("emby_delete", None)
                    elif k == "metadata_upload":
                        if bool(v):
                            it["metadata_upload"] = True
                        else:
                            it.pop("metadata_upload", None)
                    elif k in ("subtitles", "metadata", "adopt_existing_strm"):
                        if v is None:
                            it.pop(k, None)
                        else:
                            it[k] = bool(v)
                    elif k == "group":
                        gs = str(v or "").strip().lower()
                        if gs:
                            it["group"] = gs
                        else:
                            it.pop("group", None)
            if updated == 0:
                raise ConfigError("未找到匹配的映射")
            return self._commit(raw), updated

    def toggle_mapping(self, name: str, enabled: bool) -> HubConfig:
        with self._lock:
            raw = self.read_raw()
            found = False
            for it in raw.get("mappings") or []:
                if isinstance(it, dict) and str(it.get("name")) == name:
                    found = True
                    if enabled:
                        it.pop("enabled", None)
                    else:
                        it["enabled"] = False
            if not found:
                raise ConfigError(f"未找到 mapping: {name!r}")
            return self._commit(raw)

    def reorder_mappings(self, names: list[str]) -> HubConfig:
        with self._lock:
            raw = self.read_raw()
            maps = [it for it in (raw.get("mappings") or []) if isinstance(it, dict)]
            order = {n: i for i, n in enumerate(names)}
            base = len(order)
            indexed = list(enumerate(maps))
            indexed.sort(key=lambda p: order.get(str(p[1].get("name")), base + p[0]))
            raw["mappings"] = [it for _, it in indexed]
            return self._commit(raw)


__all__ = ["ConfigStore", "SECRET_PLACEHOLDER"]
