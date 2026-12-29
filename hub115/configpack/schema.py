# -*- coding: utf-8 -*-
"""
hub115 配置迁移包模块定义、字段分类、脱敏白名单与结构校验（schema.py）。
"""

from __future__ import annotations

import copy
import re
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .codec import PackageCorruptError, UnsupportedFormatError

PAYLOAD_SCHEMA_VERSION = 1


@dataclass(frozen=True, slots=True)
class ModuleSpec:
    key: str
    label: str
    description: str
    kind: str  # "cred" | "list" | "param" | "mixed"
    deps: tuple[str, ...] = ()
    default_export: bool = True
    default_import: bool = True
    sensitive: bool = False


MODULE_SPECS: tuple[ModuleSpec, ...] = (
    ModuleSpec(
        key="master_cred",
        label="115 主账号凭据",
        description="115 主账号工作 Cookie 与自动续登母 Cookie（不含易冲突的旧 OpenToken）",
        kind="cred",
        default_export=True,
        default_import=True,
        sensitive=True,
    ),
    ModuleSpec(
        key="mappings",
        label="STRM 媒体库映射",
        description="config.json 中的全部云端目录与本地 STRM 映射规则",
        kind="list",
        default_export=True,
        default_import=True,
    ),
    ModuleSpec(
        key="sync_settings",
        label="同步、Emby 与核心参数",
        description="过滤/字幕/元数据/安全保护/实时增量/Emby 通知/MediaInfo/秒传与备份限额/定时计划等",
        kind="param",
        default_export=True,
        default_import=True,
        sensitive=True,
    ),
    ModuleSpec(
        key="tidy",
        label="媒体智能整理配置",
        description="TMDB/豆瓣密钥、整理默认策略、合并入库路由与人工别名规则 (overrides.json)",
        kind="param",
        default_export=True,
        default_import=True,
        sensitive=True,
    ),
    ModuleSpec(
        key="integrations",
        label="通知与删片联动",
        description="Telegram 机器人与通知群（含升级群 ID）、Webhook、Emby 删片联动配置",
        kind="param",
        default_export=True,
        default_import=True,
        sensitive=True,
    ),
    ModuleSpec(
        key="cloud_drives",
        label="外部云盘（Google Drive）",
        description="Google Drive 挂载配置、OAuth 凭据与代理设置",
        kind="list",
        default_export=True,
        default_import=True,
        sensitive=True,
    ),
    ModuleSpec(
        key="p115_accounts",
        label="115 多账号（副号）",
        description="额外挂载的 115 副号列表与加密 Cookie 凭据",
        kind="list",
        default_export=True,
        default_import=True,
        sensitive=True,
    ),
    ModuleSpec(
        key="storage_mounts",
        label="本地 / SMB / SFTP 存储",
        description="本地文件夹、SMB 共享与 SFTP 挂载配置、账号密码/私钥及已信任 host_key",
        kind="list",
        default_export=True,
        default_import=True,
        sensitive=True,
    ),
    ModuleSpec(
        key="backup_rules",
        label="跨云备份计划规则",
        description="跨存储复制/镜像同步计划与定时调度规则（自动重映射所依赖云盘/挂载 ID）",
        kind="list",
        deps=("cloud_drives", "p115_accounts", "storage_mounts"),
        default_export=True,
        default_import=True,
    ),
    ModuleSpec(
        key="drive_prefs",
        label="云盘快捷目录与缓存策略",
        description="左侧固定快捷目录 (drive_pins) 与自定义目录缓存时长 (dir_cache_policies)",
        kind="list",
        deps=("cloud_drives", "p115_accounts", "storage_mounts"),
        default_export=True,
        default_import=True,
    ),
    ModuleSpec(
        key="playback",
        label="反代播放中枢与小号池",
        description="302 播放反代与网关业务参数、小号池/中转/用户自备 115 账号、Emby 用户策略与 UA 封禁",
        kind="mixed",
        default_export=True,
        default_import=True,
        sensitive=True,
    ),
    ModuleSpec(
        key="web_auth",
        label="面板管理员登录密码",
        description="管理面板登录密码哈希（不迁移会话密钥；勾选后新机登录密码将同步为旧机密码）",
        kind="cred",
        default_export=False,
        default_import=False,
        sensitive=True,
    ),
)

MODULE_ORDER: tuple[str, ...] = tuple(m.key for m in MODULE_SPECS)
MODULE_META: dict[str, ModuleSpec] = {m.key: m for m in MODULE_SPECS}
ALL_MODULES: frozenset[str] = frozenset(MODULE_ORDER)

# 导入时必须核对/允许改写的地址字段清单
REVIEW_URL_SPECS: tuple[tuple[str, str], ...] = (
    ("base_url", "STRM 302 网关基础地址 (base_url)"),
    ("emby.url", "Emby 通知服务器地址 (emby.url)"),
    ("proxy.emby_url", "反代上游 Emby 地址 (proxy.emby_url)"),
    ("proxy.external_emby_url", "反代外网 Emby 展示地址 (proxy.external_emby_url)"),
    ("proxy.proxy_url", "反代对外访问地址 (proxy.proxy_url)"),
    ("web.gateway_url", "面板内置 8098 网关地址 (web.gateway_url)"),
    ("tidy.proxy", "媒体整理代理地址 (tidy.proxy)"),
    ("telegram.api_base", "Telegram Bot API 地址 (telegram.api_base)"),
    ("telegram.proxy", "Telegram 代理地址 (telegram.proxy)"),
)

# 导入时保留本机值（不从旧机覆盖）的顶层/子字段
LOCAL_ONLY_TOP_KEYS = frozenset({"db_path", "log_dir"})
LOCAL_ONLY_SUB_KEYS: dict[str, frozenset[str]] = {
    "account": frozenset({"cookie_path", "open_token_path"}),
    "proxy": frozenset({"host", "port", "vault_key_path"}),
    "gateway": frozenset({"host", "port"}),
    "web": frozenset({"host", "port"}),
    "mediainfo": frozenset({"bin"}),
    "safety": frozenset({"owner"}),
}
LOCAL_ONLY_TIDY_METADB_KEYS = frozenset({"mode", "external_path", "managed_file", "managed_fp_file"})

# 脱敏 JSON 严格字段白名单（只放明确安全字段，未知字段与一切敏感凭据/URL 密码一律不输出）
REDACT_CONFIG_WHITELIST: dict[str, Any] = {
    "base_url": "url",
    "account": ("rate", "lock_wait_seconds", "open_app_id", "cookie_only"),
    "filters": ("video_exts", "min_video_size_mb", "exclude_dir_names", "exclude_regex"),
    "subtitles": ("enabled", "exts", "match", "max_size_mb", "max_downloads_per_run"),
    "metadata": (
        "enabled", "exts", "max_size_mb", "max_downloads_per_run",
        "upload_enabled", "upload_existing", "upload_exts", "upload_max_size_mb",
        "upload_max_files_per_run", "upload_interval_minutes", "upload_stable_seconds",
    ),
    "safety": (
        "max_delete_ratio", "max_delete_count", "max_api_calls", "adopt_existing_strm",
        "prune_orphan_strm", "prune_orphan_mediainfo", "preserve_mtime_on_rewrite",
        "fsync", "file_mode", "dir_mode", "naming_mode",
    ),
    "emby": ("enabled", "url_redacted", "timeout", "batch_size", "collapse_threshold"),
    "life": (
        "enabled", "interval", "channel", "app", "cooldown", "max_pages",
        "budget_per_tick", "flood_events", "backfill_max_hours", "keep_days",
        "auto_full", "emby_delay", "emby_max_items",
    ),
    "rapid": ("concurrency", "conflict", "clean_empty_dirs"),
    "backup": (
        "daily_limit_bytes", "window_slack_min", "max_files", "lanes_per_file",
        "max_threads", "part_size_mb", "buffer_budget_mb", "bwlimit_mbps",
    ),
    "mediainfo": (
        "enabled", "max_concurrency", "timeout_sec", "max_bytes_mb",
        "range_cache_ttl", "p115_probes_per_hour", "parse_speed",
    ),
    "gateway": ("link_cache_ttl", "link_cache_max", "rate", "allow_master_temp_mode"),
    "proxy": (
        "emby_url_redacted", "match_base_urls", "default_user_mode", "require_relay",
        "link_cache_ttl", "link_cache_max", "negative_cache_ttl",
        "account_max_concurrent", "daily_transfer_limit", "per_minute_transfer_limit",
        "allow_transcode_strm", "portal_enabled", "external_emby_url_redacted",
        "notice", "rate", "default_cache_dir", "default_cache_quota_gb",
        "proxy_url_redacted", "fast_digit_search",
    ),
    "web": ("session_hours", "gateway_url_redacted", "schedules"),
    "webhook": ("enabled", "header_name"),
    "emby_delete": ("enabled", "scope", "max_files_per_event", "max_files_per_day"),
    "telegram": ("enabled", "alerts", "tasks", "ingest", "api_base_redacted", "commands", "link_dir"),
    "tidy": (
        "enabled", "tmdb_language", "use_douban", "proxy_redacted",
        "max_workers", "plan_ttl_hours", "max_ops_per_job",
    ),
    "tidy_metadb": ("writeback", "writeback_min_votes", "trust_live_aliases", "max_download_mb", "max_uncompressed_mb", "allow_private_urls"),
    "tidy_defaults": (
        "wash_versions", "strip_movie_chinese", "keep_subtitles", "clean_junk",
        "use_name_size_l0", "align_movie_year", "sha1_use_std_filename",
        "movie_root_name", "concert_root_name", "series_root_name",
    ),
    "tidy_merge": (
        "configured", "default_mode", "movie_target_mapping", "movie_compare_mappings",
        "concert_target_mapping", "concert_compare_mappings", "series_target_mappings",
        "series_default_mapping", "series_compare_extra_mappings",
        "custom_folder_cid", "custom_folder_path", "coexist_policy",
        "source_loser_action", "clean_empty_source_dirs", "keep_source_category_dirs",
        "wash_versions", "hdr_wash_1080_web", "sink_metadb", "emby_delete_prune_mode",
    ),
    "mapping": (
        "name", "label", "group", "enabled", "cloud", "local_root", "emby_root",
        "subtitles", "metadata", "metadata_upload", "files_type_filter",
        "adopt_existing_strm", "emby_delete",
    ),
}

_URL_SCHEME_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*://)(.*)$")


def redact_url_userinfo(raw_url: Any) -> str:
    """去掉 URL 中的 user:pass@ 认证部分（支持密码含 @ 以及无协议头的 user:pass@host:port）。"""
    s = str(raw_url or "").strip()
    if not s:
        return ""
    m = _URL_SCHEME_RE.match(s)
    if m:
        scheme, rest = m.group(1), m.group(2)
        slash = rest.find("/")
        authority = rest if slash < 0 else rest[:slash]
        suffix = "" if slash < 0 else rest[slash:]
        if "@" in authority:
            _, hostport = authority.rsplit("@", 1)
            return f"{scheme}{hostport}{suffix}"
        return s
    # 无协议头但含 user:pass@host:port（仅检查首个 / 之前的 authority）
    slash = s.find("/")
    authority = s if slash < 0 else s[:slash]
    suffix = "" if slash < 0 else s[slash:]
    if "@" in authority:
        _, hostport = authority.rsplit("@", 1)
        return f"{hostport}{suffix}"
    return s


def normalize_modules(modules: Any) -> list[str]:
    """按固定拓扑顺序规范化模块列表；未传或空时返回默认勾选模块。"""
    if modules is None:
        return [m.key for m in MODULE_SPECS if m.default_export]
    if isinstance(modules, str):
        req = {x.strip() for x in modules.split(",") if x.strip()}
    elif isinstance(modules, (list, tuple, set, frozenset)):
        req = {str(x).strip() for x in modules if str(x).strip()}
    else:
        raise ValueError("modules 参数必须为列表")
    unknown = req - ALL_MODULES
    if unknown:
        raise ValueError(f"包含未知配置模块: {', '.join(sorted(unknown))}")
    return [k for k in MODULE_ORDER if k in req]


def get_nested(d: Mapping[str, Any], dotted: str, default: Any = None) -> Any:
    cur: Any = d
    for part in dotted.split("."):
        if not isinstance(cur, Mapping) or part not in cur:
            return default
        cur = cur[part]
    return cur


def set_nested(d: dict[str, Any], dotted: str, value: Any) -> None:
    parts = dotted.split(".")
    cur: dict[str, Any] = d
    for p in parts[:-1]:
        nxt = cur.get(p)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[p] = nxt
        cur = nxt
    cur[parts[-1]] = value


def validate_payload(raw: Any) -> dict[str, Any]:
    """校验解密后的迁移包载荷结构完整性，防止损坏/缺字段/恶意类型注入。"""
    if not isinstance(raw, Mapping):
        raise PackageCorruptError("迁移包载荷格式非法")
    manifest = raw.get("manifest")
    if not isinstance(manifest, Mapping):
        raise PackageCorruptError("迁移包缺少 manifest 元信息")
    sv = int(manifest.get("payload_version") or 0)
    if sv != PAYLOAD_SCHEMA_VERSION:
        raise UnsupportedFormatError(f"不支持的载荷结构版本: {sv!r}（当前仅支持 v{PAYLOAD_SCHEMA_VERSION}）")
    if manifest.get("redacted"):
        raise PackageCorruptError("脱敏 JSON 仅用于排查或对照，不含凭据，不能直接导入还原")

    mods = manifest.get("modules")
    if not isinstance(mods, list) or not all(isinstance(x, str) for x in mods):
        raise PackageCorruptError("manifest.modules 格式非法")
    known_mods = [k for k in MODULE_ORDER if k in set(mods)]

    config = raw.get("config")
    if config is not None and not isinstance(config, Mapping):
        raise PackageCorruptError("payload.config 必须为对象")
    credentials = raw.get("credentials")
    if credentials is not None and not isinstance(credentials, Mapping):
        raise PackageCorruptError("payload.credentials 必须为对象")
    tables = raw.get("tables")
    if tables is not None and not isinstance(tables, Mapping):
        raise PackageCorruptError("payload.tables 必须为对象")
    files = raw.get("files")
    if files is not None and not isinstance(files, Mapping):
        raise PackageCorruptError("payload.files 必须为对象")

    # 校验每个表为 list[dict]
    clean_tables: dict[str, list[dict[str, Any]]] = {}
    for tname in (
        "cloud_drives",
        "p115_accounts",
        "storage_mounts",
        "backup_rules",
        "dir_cache_policies",
        "drive_pins",
        "accounts",
        "emby_users",
        "ua_bans",
    ):
        rows = (tables or {}).get(tname)
        if rows is None:
            continue
        if not isinstance(rows, list) or not all(isinstance(r, Mapping) for r in rows):
            raise PackageCorruptError(f"payload.tables.{tname} 格式非法")
        clean_tables[tname] = [copy.deepcopy(dict(r)) for r in rows]

    out_manifest = copy.deepcopy(dict(manifest))
    out_manifest["modules"] = known_mods
    return {
        "manifest": out_manifest,
        "config": copy.deepcopy(dict(config or {})),
        "credentials": copy.deepcopy(dict(credentials or {})),
        "tables": clean_tables,
        "files": copy.deepcopy(dict(files or {})),
    }


__all__ = [
    "PAYLOAD_SCHEMA_VERSION",
    "ModuleSpec",
    "MODULE_SPECS",
    "MODULE_ORDER",
    "MODULE_META",
    "ALL_MODULES",
    "REVIEW_URL_SPECS",
    "LOCAL_ONLY_TOP_KEYS",
    "LOCAL_ONLY_SUB_KEYS",
    "LOCAL_ONLY_TIDY_METADB_KEYS",
    "REDACT_CONFIG_WHITELIST",
    "redact_url_userinfo",
    "normalize_modules",
    "get_nested",
    "set_nested",
    "validate_payload",
]
