# -*- coding: utf-8 -*-
"""
hub115 配置加载与强校验（100% 纯标准库）。

配置文件查找顺序：
  1) 显式 -c / --config
  2) 环境变量 $HUB115_CONFIG
  3) hub115/config.json
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import urllib.parse
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, Optional

from api115.auth import DEFAULT_OPEN_APP_ID
from api115.ratelimit import HARD_MAX_RATE
from api115.utils import parse_115_target

from .cronexpr import CronError, parse_cron

DEFAULT_VIDEO_EXTS: tuple[str, ...] = (
    ".mkv",
    ".mp4",
    ".ts",
    ".m2ts",
    ".iso",
    ".avi",
    ".mov",
    ".wmv",
    ".flv",
    ".webm",
    ".rmvb",
    ".m4v",
    ".mpg",
    ".mpeg",
    ".vob",
)

DEFAULT_SUBTITLE_EXTS: tuple[str, ...] = (
    ".srt",
    ".ass",
    ".ssa",
    ".vtt",
    ".sup",
    ".idx",
    ".sub",
)

DEFAULT_METADATA_EXTS: tuple[str, ...] = (".nfo", ".jpg", ".jpeg", ".png", ".webp")

DEFAULT_EXCLUDE_DIRS: tuple[str, ...] = ("@eaDir", "#recycle", ".deletedByTMM")
DEFAULT_EXCLUDE_REGEX: tuple[str, ...] = (r"(?i)(^|[ ._-])sample([ ._-]|$)",)


class ConfigError(ValueError):
    """配置缺失、格式错误或约束冲突（CLI 映射为退出码 2）。"""


@dataclass(frozen=True, slots=True)
class AccountCfg:
    cookie_path: str = ""
    auth_cookie_path: str | None | bool = None
    open_token_path: str = ""
    open_app_id: int = DEFAULT_OPEN_APP_ID
    rate: float = HARD_MAX_RATE
    cookie_only: bool = False
    lock_wait_seconds: float = 0.0


@dataclass(frozen=True, slots=True)
class FilterCfg:
    video_exts: frozenset[str]
    min_video_size_mb: float = 0.0
    exclude_dir_names: frozenset[str] = frozenset(d.casefold() for d in DEFAULT_EXCLUDE_DIRS)
    exclude_regex: tuple[re.Pattern[str], ...] = ()

    @property
    def min_video_size_bytes(self) -> int:
        return max(0, int(self.min_video_size_mb * 1024 * 1024))


@dataclass(frozen=True, slots=True)
class SubtitleCfg:
    enabled: bool = True
    exts: frozenset[str] = frozenset(DEFAULT_SUBTITLE_EXTS)
    match: Literal["stem_prefix", "same_dir"] = "stem_prefix"
    max_size_mb: float = 20.0
    max_downloads_per_run: int = 2000

    @property
    def max_size_bytes(self) -> int:
        return max(0, int(self.max_size_mb * 1024 * 1024))


@dataclass(frozen=True, slots=True)
class MetadataCfg:
    """115 → 本地单向补缺的元数据文件（.nfo / 图片），不入库、不覆盖、不删除。"""

    enabled: bool = False
    exts: frozenset[str] = frozenset(DEFAULT_METADATA_EXTS)
    max_size_mb: float = 20.0
    max_downloads_per_run: int = 500
    # 本地 -> 115 回传（与上面的下载开关相互独立，默认关闭）
    upload_enabled: bool = False
    upload_existing: bool = False
    upload_exts: frozenset[str] = frozenset(DEFAULT_METADATA_EXTS)
    upload_max_size_mb: float = 20.0
    upload_max_files_per_run: int = 200
    upload_interval_minutes: int = 10
    upload_stable_seconds: int = 120

    @property
    def max_size_bytes(self) -> int:
        return max(0, int(self.max_size_mb * 1024 * 1024))

    @property
    def upload_max_size_bytes(self) -> int:
        return max(1, int(self.upload_max_size_mb * 1024 * 1024))


@dataclass(frozen=True, slots=True)
class SafetyCfg:
    max_delete_ratio: float = 0.10
    max_delete_count: int = 500
    max_api_calls: int = 20000
    adopt_existing_strm: bool = True
    prune_orphan_strm: bool = True
    prune_orphan_mediainfo: bool = True
    preserve_mtime_on_rewrite: bool = True
    fsync: bool = False
    owner: str = ""
    file_mode: str = ""
    dir_mode: str = ""
    naming_mode: Literal["portable", "posix"] = "portable"


@dataclass(frozen=True, slots=True)
class GatewayCfg:
    host: str = "127.0.0.1"
    port: int = 8098
    link_cache_ttl: int = 900
    link_cache_max: int = 10000
    rate: float = 2.5
    allow_master_temp_mode: bool = False


@dataclass(frozen=True, slots=True)
class ProxyCfg:
    """Phase 2 Emby 反向代理 + 播放路由 + /hub/ 用户中心配置。"""

    host: str = "0.0.0.0"
    port: int = 8116
    emby_url: str = ""
    emby_api_key: str = ""
    vault_key_path: Path = Path("secrets/vault.key")
    match_base_urls: tuple[str, ...] = ()
    default_user_mode: str = "pool"
    require_relay: bool = False
    link_cache_ttl: int = 1800
    link_cache_max: int = 10000
    negative_cache_ttl: int = 1800
    account_max_concurrent: int = 5
    daily_transfer_limit: int = 200
    per_minute_transfer_limit: int = 6
    allow_transcode_strm: bool = False
    portal_enabled: bool = True
    external_emby_url: str = ""
    notice: str = ""
    rate: float = 2.5
    default_cache_dir: str = "/hub115_cache"
    default_cache_quota_gb: int = 500
    proxy_url: str = ""
    template_emby_user_id: str = ""
    fast_digit_search: bool = False  # 纯数字搜索快通路（配合 Emby 插件「纯数字视为 TMDB ID」使用）


MAPPING_GROUPS: tuple[str, ...] = ("daily", "movies", "series", "others")


def infer_mapping_group(name: str) -> str:
    """未显式配置 group 时按名称前缀推断分组（hot/daily -> daily，movies* -> movies，series* -> series）。"""
    n = str(name or "").strip().lower()
    if n.startswith(("hot", "daily", "new")):
        return "daily"
    if n.startswith(("movie", "film")):
        return "movies"
    if n.startswith(("series", "tv", "show", "anime")):
        return "series"
    return "others"


@dataclass(frozen=True, slots=True)
class MappingCfg:
    name: str
    cloud: str
    local_root: Path
    emby_root: str = ""
    subtitles: Optional[bool] = None
    files_type_filter: int = 0
    adopt_existing_strm: Optional[bool] = None
    label: str = ""
    group: str = ""
    enabled: bool = True
    metadata: Optional[bool] = None
    metadata_upload: bool = False
    emby_delete: bool = False

    @property
    def effective_group(self) -> str:
        return self.group or infer_mapping_group(self.name)

    @property
    def display_name(self) -> str:
        return self.label or self.name


@dataclass(frozen=True, slots=True)
class ScheduleCfg:
    """面板内置定时同步计划（mappings 与 groups 均为空表示全部启用映射）。"""

    name: str
    cron: str
    mappings: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()
    enabled: bool = True
    subs: bool = True
    emby: bool = True


@dataclass(frozen=True, slots=True)
class WebCfg:
    host: str = "0.0.0.0"
    port: int = 8115
    session_hours: int = 168
    gateway_url: str = ""
    schedules: tuple[ScheduleCfg, ...] = ()


@dataclass(frozen=True, slots=True)
class WebhookCfg:
    """外发状态通知（默认关闭）。url 与 header_value 均按密钥对待。"""

    enabled: bool = False
    url: str = ""
    header_name: str = "Authorization"
    header_value: str = ""


def webhook_from_raw(raw: dict[str, Any]) -> WebhookCfg:
    return WebhookCfg(
        enabled=raw.get("enabled", False),
        url=str(raw.get("url") or "").strip(),
        header_name=str(raw.get("header_name") or "").strip() or "Authorization",
        header_value=str(raw.get("header_value") or "").strip(),
    )


def webhook_problem(wh: WebhookCfg) -> str:
    """返回配置问题说明（不带任何取值）；空串表示可用或未配置。"""
    if not isinstance(wh.enabled, bool):
        return "webhook.enabled 须为 true 或 false"
    if wh.url:
        try:
            u = urllib.parse.urlsplit(wh.url)
            u.port  # 端口非法时抛 ValueError
            ok = (
                u.scheme in ("http", "https") and bool(u.hostname) and "@" not in u.netloc
                and all("!" <= c <= "~" for c in wh.url)
            )
        except ValueError:
            ok = False
        if not ok:
            return "webhook.url 须为不含账号密码的 http(s) 地址"
    elif wh.enabled:
        return "启用 webhook 须填写 webhook.url"
    reserved = ("host", "content-length", "content-type", "transfer-encoding", "connection")
    if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", wh.header_name) or wh.header_name.lower() in reserved:
        return "webhook.header_name 不是可用的请求头名"
    if not all(" " <= c <= "~" for c in wh.header_value):
        return "webhook.header_value 只能是可打印 ASCII 字符"
    return ""


@dataclass(frozen=True, slots=True)
class EmbyDeleteCfg:
    """Emby 删片联动 115（默认关闭；scope='all' 时覆盖全部启用映射，'selected' 时仅覆盖已勾选映射）。token 按密钥对待。"""

    enabled: bool = False
    token: str = ""
    scope: Literal["selected", "all"] = "selected"
    max_files_per_event: int = 100
    max_files_per_day: int = 300


def emby_delete_from_raw(raw: dict[str, Any]) -> EmbyDeleteCfg:
    raw_scope = raw.get("scope", "selected")
    if raw_scope is None or raw_scope == "":
        scope: Any = "selected"
    elif isinstance(raw_scope, str):
        scope = raw_scope.strip().lower()
    else:
        scope = raw_scope
    return EmbyDeleteCfg(
        enabled=raw.get("enabled", False),
        token=str(raw.get("token") or "").strip(),
        scope=scope,  # type: ignore[arg-type]
        max_files_per_event=raw.get("max_files_per_event", 100),
        max_files_per_day=raw.get("max_files_per_day", 300),
    )


def emby_delete_problem(ed: EmbyDeleteCfg) -> str:
    """返回配置问题说明（不带任何取值）；空串表示可用或未配置。"""
    if not isinstance(ed.enabled, bool):
        return "emby_delete.enabled 须为 true 或 false"
    if ed.scope not in ("selected", "all"):
        return "emby_delete.scope 须为 selected 或 all"
    if (ed.enabled or ed.token) and not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", ed.token):
        return "emby_delete.token 须为 16-128 位字母、数字、下划线或连字符"
    if any(type(n) is not int or n < 1 for n in (ed.max_files_per_event, ed.max_files_per_day)):
        return "emby_delete 的数量上限须为正整数"
    return ""


@dataclass(frozen=True, slots=True)
class TelegramCfg:
    """Telegram 通知（默认关闭）。bot_token 与带账号的 proxy 按密钥对待。"""

    enabled: bool = False
    bot_token: str = field(default="", repr=False)
    targets: tuple[str, ...] = ()  # "会话ID[:话题ID]" 或 "@公开群用户名[:话题ID]"，全程字符串
    alerts: bool = True
    tasks: bool = True
    ingest: bool = True
    proxy: str = field(default="", repr=False)
    api_base: str = ""
    # 机器人命令用。不参与比较：改这三项不应打断正在发送的通知
    commands: bool = field(default=False, compare=False)
    users: tuple[str, ...] = field(default=(), compare=False)
    link_dir: str = field(default="", compare=False)


_TG_TOKEN_LIKE = re.compile(r"[0-9]+:(?=[0-9_-]*[A-Za-z])[A-Za-z0-9_-]{10,}")
_TG_TARGET = re.compile(r"(-?[1-9][0-9]{0,19}|@[A-Za-z][A-Za-z0-9_]{3,31})(:[1-9][0-9]{0,9})?")


def telegram_from_raw(raw: dict[str, Any]) -> TelegramCfg:
    targets = raw.get("targets") or []
    targets = targets if isinstance(targets, list) else ["?"]  # 非数组交给 telegram_problem 报格式错误
    users = raw.get("users") or []
    users = users if isinstance(users, list) else ["?"]
    return TelegramCfg(
        enabled=raw.get("enabled", False),
        bot_token=str(raw.get("bot_token") or "").strip(),
        # General 话题 (1) 不能带 message_thread_id，等同于不带话题
        targets=tuple(dict.fromkeys(t for t in (re.sub(r":1$", "", str(x).strip()) for x in targets) if t)),
        **{k: raw.get(k, True) for k in ("alerts", "tasks", "ingest")},
        proxy=str(raw.get("proxy") or "").strip(),
        api_base=str(raw.get("api_base") or "").strip().rstrip("/"),
        commands=raw.get("commands", False),
        users=tuple(dict.fromkeys(u for u in (str(x).strip() for x in users) if u)),
        link_dir=str(raw.get("link_dir") or "").strip(),
    )


# 匿名管理员、频道身份、服务账号：它们背后是谁无法确认
_TG_NOT_PEOPLE = frozenset(("1087968824", "136817688", "777000"))


def telegram_commands_problem(tg: TelegramCfg) -> str:
    """机器人命令配置的问题；单独判断，出错只停用命令，不影响通知。"""
    if not isinstance(tg.commands, bool):
        return "telegram.commands 须为 true 或 false"
    if len(tg.users) > 20 or not all(re.fullmatch(r"[1-9][0-9]{0,19}", u) and u not in _TG_NOT_PEOPLE for u in tg.users):
        return "telegram.users 每项须为个人账号的数字用户 ID，最多 20 个"
    if tg.link_dir and not re.fullmatch(r"[1-9][0-9]{0,19}", tg.link_dir):
        return "telegram.link_dir 须为 115 目录的数字 ID（不能是根目录）"
    if not tg.commands:
        return ""
    if problem := telegram_problem(replace(tg, enabled=False)):
        return problem
    if not (tg.bot_token and tg.users and any(not t.startswith("@") for t in tg.targets)):
        return "启用机器人命令须填写 bot_token、允许的用户 ID，以及至少一个数字会话 ID 的目标"
    return ""


def _url_ok(url: str, schemes: tuple[str, ...]) -> bool:
    try:
        u = urllib.parse.urlsplit(url)
        u.port  # 端口非法时抛 ValueError
    except ValueError:
        return False
    return u.scheme in schemes and bool(u.hostname) and all("!" <= c <= "~" for c in url)


def _proxy_ok(url: str) -> bool:
    from ..tidy.net import parse_proxy_url

    try:  # 与实际连接用同一个解析器；路径、查询串、片段会被解析器忽略，一律拒绝
        u = urllib.parse.urlsplit(url) if _url_ok(url, ("http", "socks5", "socks5h")) else None
        return bool(u and u.path in ("", "/") and not (u.query or u.fragment) and parse_proxy_url(url))
    except Exception:
        return False


def _is_local_host(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return "." not in host or host.endswith((".local", ".lan", ".internal"))


def telegram_problem(tg: TelegramCfg) -> str:
    """返回配置问题说明（不带任何取值）；空串表示可用或未配置。"""
    if not all(isinstance(v, bool) for v in (tg.enabled, tg.alerts, tg.tasks, tg.ingest)):
        return "telegram 的开关字段须为 true 或 false"
    if tg.bot_token and not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{10,}", tg.bot_token):
        return "telegram.bot_token 格式不对（应形如 123456:ABC...）"
    if len(tg.targets) > 20 or not all(_TG_TARGET.fullmatch(t) for t in tg.targets):
        return "telegram.targets 每项须为 会话ID 或 @公开群用户名，可加 :话题ID，最多 20 项"
    if tg.proxy and not _proxy_ok(tg.proxy):
        return "telegram.proxy 须为 http://主机:端口 或 socks5://主机:端口，不带路径和参数（主机名只能用字母、数字、- 和 .）"
    if tg.api_base:
        u = urllib.parse.urlsplit(tg.api_base) if _url_ok(tg.api_base, ("http", "https")) else None
        if u is None or "@" in u.netloc or u.query or u.fragment or re.search(r"(?i)[0-9]:[A-Za-z0-9_-]{10}|%3a", u.path):
            return "telegram.api_base 须为不含账号密码、参数和 Token 的 http(s) 根地址"
        if u.scheme == "http" and not _is_local_host(u.hostname or ""):
            return "telegram.api_base 公网地址须用 https（http 只限本机或内网）"
    if tg.enabled and not (tg.bot_token and tg.targets):
        return "启用 Telegram 通知须填写 bot_token 和至少一个目标"
    return ""


def telegram_view(tg: TelegramCfg, migrated: dict[str, str]) -> dict[str, Any]:
    """设置接口回显用。手改配置时可能把 Token 填错地方，可回显的字段一律经过 clean。"""
    from ..tidy.net import proxy_safe_info

    secrets = [s.casefold() for s in (tg.bot_token, tg.bot_token.partition(":")[2]) if s]

    def clean(value: str) -> str:
        text = urllib.parse.unquote(value)
        leaked = _TG_TOKEN_LIKE.search(text) or any(s in text.casefold() for s in secrets)
        return "" if leaked else value

    info = proxy_safe_info(tg.proxy)  # 只用解析后重建的地址；带账号的整个不回显，避免原样存回丢掉账号
    proxy = f"{info['scheme']}://{info['host']}:{info['port']}" if info["enabled"] and "@" not in tg.proxy else ""
    return {
        **{k: getattr(tg, k) is True for k in ("enabled", "alerts", "tasks", "ingest", "commands")},
        "users": [u for u in tg.users if u.isdigit() and clean(u)],
        "link_dir": tg.link_dir if tg.link_dir.isdigit() and clean(tg.link_dir) else "",
        "api_base": "" if telegram_problem(TelegramCfg(api_base=tg.api_base)) else clean(tg.api_base),
        "targets": [t for t in tg.targets if clean(t)],
        "bot_token": "",
        "bot_token_set": bool(tg.bot_token),
        "proxy": clean(proxy),
        "proxy_auth_set": "@" in tg.proxy,
        "migrated": {k: v for k, v in migrated.items() if clean(k) and clean(v)},
    }


@dataclass(frozen=True, slots=True)
class EmbyCfg:
    enabled: bool = False
    url: str = "http://127.0.0.1:8096"
    api_key: str = ""
    timeout: float = 10.0
    batch_size: int = 50
    collapse_threshold: int = 20


@dataclass(frozen=True, slots=True)
class LifeCfg:
    """115 生活事件实时增量同步配置（仅监控已启用的 Emby 映射目录，其余目录全部剔除）。"""

    enabled: bool = False
    interval: int = 60                  # 轮询间隔（秒，[30, 3600]）
    channel: str = "app"                # app | web | auto
    app: str = "android"                # app 通道设备标识
    cooldown: float = 5.0               # 翻页冷却秒数（app >= 5.0 / web >= 2.0）
    max_pages: int = 20                 # 单轮最多翻页数（超限判为事件洪峰）
    budget_per_tick: int = 300          # 单轮 115 API 调用上限
    flood_events: int = 20000           # 单轮事件洪峰阈值（降级自动全量）
    backfill_max_hours: int = 72        # 首次开启时允许回放缺口的最大缓存年龄（小时）
    keep_days: int = 14                 # 已应用事件日志保留天数
    auto_full: bool = True              # 发生洪峰或断档时由 web 空闲自动补跑全量
    emby_delay: int = 60                # Emby 局部刷新去抖安静时间（秒）
    emby_max_items: int = 1000          # 单目录最大 .strm 守卫阈值（防大目录触发 Emby 慢扫）


@dataclass(frozen=True, slots=True)
class RapidCfg:
    """跨云（GD -> 115）纯秒传默认参数（115 全局频控仍受 account.rate 与跨进程 P115Gate 统一约束）。"""

    concurrency: int = 4                # 默认秒传工作线程数（1..5）
    max_concurrency: int = 5            # 并发上限（超过自动排队）
    gd_rate: float = 5.0                # 单个 GD 盘默认 API 速率（次/秒）
    default_conflict: str = "replace"   # replace（谷歌为主先验秒传再删旧） | skip | rename
    clean_empty_dirs: bool = True       # 自动清理因未命中产生的空目录


DEFAULT_DAILY_UPLOAD_BYTES = 750_000_000_000  # 750 GB（十进制 10^9 ≈ 698.5 GiB，远离 800 GB 封禁红线）
HARD_MAX_DAILY_UPLOAD_BYTES = 790_000_000_000 # 790 GB 硬上限，禁止调高超过此红线


@dataclass(frozen=True, slots=True)
class BackupCfg:
    """GD -> 115 备份与 24h 非秒传实体上传配额硬熔断配置。"""

    daily_limit_bytes: int = DEFAULT_DAILY_UPLOAD_BYTES
    window_slack_min: int = 30          # 滚动 24h 窗口保守余量（分钟）
    max_files: int = 5                  # 同时实体上传文件数上限（1..10，单文件 sequential 顺序传，靠多文件并行满载带宽）
    lanes_per_file: int = 1             # 单文件 OSS 上传通道（因 115 强校验 ${sha1} 固定为 1 顺序通道）
    max_threads: int = 10               # 全局 115 OSS 上传连接总数上限（1..16）
    part_size_mb: int = 32              # OSS 默认分片大小（MiB，8..128，跨境高 RTT 推荐 32~64 MiB）
    buffer_budget_mb: int = 512         # 流式内存缓冲池总预算（MiB，64..2048）
    bwlimit_mbps: float = 0.0           # 全局下载/上传带宽限速（MB/s，0=不限）


@dataclass(frozen=True, slots=True)
class MediaInfoCfg:
    """官方 MediaInfo CLI 洗版探测配置（独立于 Emby :8098 网关，仅限面板手动按需触发）。"""

    enabled: bool = True
    bin: str = ""                       # 可选自定义 mediainfo 可执行路径，留空自动探测 PATH
    max_concurrency: int = 2            # 全局同时运行的 mediainfo 进程数（1..4）
    timeout_sec: int = 45               # 单次探测硬超时（秒，10..120）
    max_bytes_mb: int = 64              # 单次探测上游累计拉流上限（MiB，8..256）
    range_cache_ttl: int = 60           # 回环分块内存缓存 TTL（秒，10..300）
    p115_probes_per_hour: int = 30      # 115 主账号每小时探测配额上限（1..300）
    parse_speed: str = "0"              # --ParseSpeed 白名单："0"（推荐云端快速头尾解析）/ "0.5" / "1" / ""(等同0)


@dataclass(frozen=True, slots=True)
class TidyMetaDbCfg:
    """离线元数据主库配置（支持 off 纯在线 / external 自有本地库 / managed 托管新建或在线导入库）。"""

    mode: str = "off"                   # off | external | managed
    external_path: str = ""             # mode=external 时的本地 v2 目录(/mnt/ctmdb)或 .sqlite 路径
    managed_file: str = ""              # mode=managed 时的公共元数据包文件名（位于 <data_dir>/tidy/metadb/，留空表示仅用本机叠加层）
    managed_fp_file: str = ""           # mode=managed 时的可选公共指纹包文件名（位于 <data_dir>/tidy/metadb/）
    writeback: bool = True              # 执行成功后自动回写主表与四层沉淀（只读库自动禁用）
    writeback_min_votes: int = 20       # 无 ID 锚点时允许回写的最低 TMDB 票数门槛
    trust_live_aliases: bool = True     # 允许高置信实时沉淀活别名在 L1 直接定案
    allow_private_urls: bool = False    # 仅手工配置启用：允许在线导入内网/私有地址
    max_download_mb: int = 8192         # 在线导入下载体积上限（MiB，64..65536）
    max_uncompressed_mb: int = 16384    # 在线导入解压体积上限（MiB，128..131072）


@dataclass(frozen=True, slots=True)
class TidyDefaultsCfg:
    """115 目录原地智能整理默认参数。"""

    wash_versions: bool = True          # 目录内自动洗版与同 SHA-1 去重（淘汰项删至 115 回收站）
    strip_movie_chinese: bool = True    # 电影及非华语/国漫剧集自动去除冗余中文前缀
    keep_subtitles: bool = True         # 同步重命名并搬移外挂字幕
    clean_junk: bool = False            # 清理 sample 与旧元数据小文件
    use_name_size_l0: bool = False      # 启用 L0.5 名+大小/唯一大小零哈希匹配
    align_movie_year: bool = False      # 是否改写电影文件名中的年份
    sha1_use_std_filename: bool = True  # L0 命中时复用离线库标准文件名
    movie_root_name: str = "电影"
    concert_root_name: str = "演唱会"
    series_root_name: str = "剧集"


@dataclass(frozen=True, slots=True)
class TidyMergeCfg:
    """115 已整理目录合并入库与跨库自动洗版默认路由与策略配置。"""

    configured: bool = False                            # 是否已显式保存过自定义路由（未保存时按当前映射智能自动推导）
    default_mode: str = "emby"                          # emby | folder（无启用 Emby 映射时自动回落 folder）
    movie_target_mapping: str = ""                      # 电影写入目标映射名（如 movies_new）
    movie_compare_mappings: tuple[str, ...] = ()        # 参与电影跨库比对与洗删的映射列表（含写入目标与其他只删库）
    concert_target_mapping: str = ""                    # 演唱会写入目标映射名（如 concert）
    concert_compare_mappings: tuple[str, ...] = ()      # 参与演唱会跨库比对与洗删的映射列表
    series_target_mappings: tuple[tuple[str, str], ...] = ()  # ((CAT, mapping_name), ...)，10 大分类各自映射
    series_default_mapping: str = ""                    # 剧集兜底映射（面向单一剧集库用户）
    series_compare_extra_mappings: tuple[str, ...] = () # 额外参与全剧集分类跨库比对洗删的映射（如 series_best）
    custom_folder_cid: str = ""                         # 无 Emby 自定义 115 文件夹默认目标 CID
    custom_folder_path: str = ""                        # 无 Emby 自定义 115 文件夹展示路径
    coexist_policy: str = "target"                      # target(双版共存时新版统一入目标库) | existing(合入旧库同作品目录)
    source_loser_action: str = "trash"                  # trash(源侧败者移入 115 回收站) | skip(保留在源目录)
    clean_empty_source_dirs: bool = True                # 清理已搬空的源子目录（永不删源根目录本身）
    keep_source_category_dirs: bool = False             # D6=B：默认连同空的电影/剧集/分类框架目录一并清空，仅保留源根
    wash_versions: bool = True                          # 默认开启跨库自动洗版
    hdr_wash_1080_web: bool = False                     # D5a：是否允许剧集 2160p.hdr/dv 洗掉非蓝光 1080p
    sink_metadb: bool = True                            # 若离线库就绪且可写，顺带更新新入库指纹
    emby_delete_prune_mode: str = "delayed"             # D4=A：delayed(延迟5m剪枝空本地壳以精准清旧) | immediate

    def series_target_dict(self) -> dict[str, str]:
        return {k: v for k, v in self.series_target_mappings if k and v}


@dataclass(frozen=True, slots=True)
class TidyCfg:
    """115 网盘媒体智能整理配置（TMDB / 可选豆瓣 / 代理 / 离线元数据库 / 默认参数 / 合并路由）。"""

    enabled: bool = True
    tmdb_api_key: str = ""
    tmdb_language: str = "zh-CN"
    douban_api_key: str = ""
    use_douban: bool = False
    proxy: str = ""                     # 可选代理地址（http:// 或 socks5://），仅用于 TMDB/豆瓣与可选在线导入
    max_workers: int = 6                # 刮削并发线程数（1..12）
    plan_ttl_hours: int = 24            # 预览计划有效期（小时，1..168）
    max_ops_per_job: int = 50000        # 单次整理最大操作数安全上限
    metadb: TidyMetaDbCfg = TidyMetaDbCfg()
    defaults: TidyDefaultsCfg = TidyDefaultsCfg()
    merge: TidyMergeCfg = TidyMergeCfg()


@dataclass(frozen=True, slots=True)
class HubConfig:
    config_path: Path
    base_url: str
    db_path: Path
    log_dir: Path
    account: AccountCfg
    filters: FilterCfg
    subtitles: SubtitleCfg
    safety: SafetyCfg
    mappings: tuple[MappingCfg, ...]
    emby: EmbyCfg
    gateway: GatewayCfg = GatewayCfg()
    proxy: ProxyCfg = ProxyCfg()
    web: WebCfg = WebCfg()
    life: LifeCfg = LifeCfg()
    rapid: RapidCfg = RapidCfg()
    backup: BackupCfg = BackupCfg()
    mediainfo: MediaInfoCfg = MediaInfoCfg()
    tidy: TidyCfg = TidyCfg()
    warnings: tuple[str, ...] = ()
    metadata: MetadataCfg = MetadataCfg()
    webhook: WebhookCfg = WebhookCfg()
    emby_delete: EmbyDeleteCfg = EmbyDeleteCfg()
    telegram: TelegramCfg = TelegramCfg()

    def emby_delete_allows(self, mapping: MappingCfg) -> bool:
        """判断指定映射是否允许参与 Emby 删片联动（映射必须处于启用状态，且全局为 all 或映射自身勾选）。"""
        return bool(mapping.enabled and (self.emby_delete.scope == "all" or mapping.emby_delete))

    def metadata_exts(self, mapping: MappingCfg) -> frozenset[str]:
        """某映射实际要同步的元数据扩展名；空集表示关闭。"""
        on = self.metadata.enabled if mapping.metadata is None else mapping.metadata
        if not on or mapping.files_type_filter == 4:
            return frozenset()
        return self.metadata.exts - self.filters.video_exts - self.subtitles.exts

    def metadata_upload_exts(self, mapping: MappingCfg) -> frozenset[str]:
        """某映射允许回传 115 的扩展名；空集表示关闭（需全局开关与映射开关同时打开）。"""
        if not (self.metadata.upload_enabled and mapping.enabled and mapping.metadata_upload):
            return frozenset()
        never = {".strm", ".part", ".tmp", ".temp", ".crdownload", ".!qb"}
        return self.metadata.upload_exts - self.filters.video_exts - self.subtitles.exts - never


def resolve_config_path(explicit: str = "") -> Path:
    """按 -c -> $HUB115_CONFIG -> hub115/config.json 顺序定位配置文件。"""
    if str(explicit or "").strip():
        return Path(explicit).expanduser().resolve()
    env_p = os.environ.get("HUB115_CONFIG", "").strip()
    if env_p:
        return Path(env_p).expanduser().resolve()
    hub_root = Path(__file__).resolve().parent.parent
    return (hub_root / "config.json").resolve()


def _resolve_rel_path(raw: str, base_dir: Path) -> Path:
    p = Path(str(raw).strip()).expanduser()
    if not p.is_absolute():
        p = base_dir / p
    return Path(os.path.abspath(str(p)))


def _norm_exts(raw: Any, default: tuple[str, ...], field_name: str) -> frozenset[str]:
    items = default if raw is None else raw
    if not isinstance(items, (list, tuple)):
        raise ConfigError(f"{field_name} 必须为字符串数组")
    out: set[str] = set()
    for it in items:
        s = str(it or "").strip().lower()
        if not s:
            continue
        if not s.startswith("."):
            s = "." + s
        out.add(s)
    return frozenset(out)


def _validate_base_url(raw: Any) -> str:
    s = str(raw or "").strip().rstrip("/")
    if not s:
        raise ConfigError("base_url 不能为空（例如 https://media.example.com）")
    if not s.startswith(("http://", "https://")):
        raise ConfigError(f"base_url 必须以 http:// 或 https:// 开头: {s!r}")
    try:
        s.encode("ascii")
    except UnicodeEncodeError as exc:
        raise ConfigError(f"base_url 必须为纯 ASCII 字符: {s!r}") from exc
    if "?" in s or "#" in s:
        raise ConfigError(f"base_url 不能包含 '?' 或 '#': {s!r}")
    return s


def _as_float(val: Any, default: float, field_name: str) -> float:
    if val is None or val == "":
        return float(default)
    if isinstance(val, bool):
        raise ConfigError(f"{field_name} 必须为数字，不能为布尔值")
    try:
        return float(val)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{field_name} 必须为数字: {val!r}") from exc


def _as_int(val: Any, default: int, field_name: str) -> int:
    if val is None or val == "":
        return int(default)
    if isinstance(val, bool):
        raise ConfigError(f"{field_name} 必须为整数，不能为布尔值")
    try:
        return int(val)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{field_name} 必须为整数: {val!r}") from exc


def _paths_overlap(a: Path, b: Path) -> bool:
    na = os.path.normcase(os.path.abspath(str(a)))
    nb = os.path.normcase(os.path.abspath(str(b)))
    if na == nb:
        return True
    pa = na if na.endswith(os.sep) else na + os.sep
    pb = nb if nb.endswith(os.sep) else nb + os.sep
    return nb.startswith(pa) or na.startswith(pb)


def load_config(config_path: str | Path = "") -> HubConfig:
    """加载并严格校验 hub115 JSON 配置文件。"""
    path = resolve_config_path(str(config_path or ""))
    if not path.is_file():
        raise ConfigError(
            f"找不到配置文件: {path}（请从 hub115/config.example.json 复制为 config.json 或通过 -c 指定）"
        )
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ConfigError(f"配置文件 JSON 解析失败 ({path}): {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"配置文件顶层必须为 JSON 对象: {path}")

    base_dir = path.parent
    warnings: list[str] = []

    base_url = _validate_base_url(raw.get("base_url"))
    db_raw = str(raw.get("db_path") or "data/hub115.db").strip()
    log_raw = str(raw.get("log_dir") or "logs").strip()
    db_path = _resolve_rel_path(db_raw, base_dir)
    log_dir = _resolve_rel_path(log_raw, base_dir)

    if str(db_path).startswith("\\\\"):
        warnings.append(f"db_path ({db_path}) 位于网络共享路径，SQLite WAL 建议放在本地磁盘。")

    # ---- account
    acc_raw = raw.get("account") or {}
    if not isinstance(acc_raw, dict):
        raise ConfigError("account 字段必须为对象")
    ck_raw = str(acc_raw.get("cookie_path") or "").strip()
    cookie_path = str(_resolve_rel_path(ck_raw, base_dir)) if ck_raw else ""

    auth_raw = acc_raw.get("auth_cookie_path", None)
    auth_cookie_path: str | None | bool
    if auth_raw is None:
        auth_cookie_path = None
    elif auth_raw is False or str(auth_raw).strip() == "":
        auth_cookie_path = False
    else:
        auth_cookie_path = str(_resolve_rel_path(str(auth_raw), base_dir))

    tok_raw = str(acc_raw.get("open_token_path") or "").strip()
    open_token_path = str(_resolve_rel_path(tok_raw, base_dir)) if tok_raw else ""

    rate_val = _as_float(acc_raw.get("rate"), HARD_MAX_RATE, "account.rate")
    if rate_val <= 0:
        raise ConfigError("account.rate 必须大于 0")
    if rate_val > HARD_MAX_RATE:
        warnings.append(f"account.rate={rate_val} 超过硬上限 {HARD_MAX_RATE}，已自动钳制为 {HARD_MAX_RATE}。")
        rate_val = HARD_MAX_RATE

    lock_wait = _as_float(acc_raw.get("lock_wait_seconds"), 0.0, "account.lock_wait_seconds")
    if lock_wait < 0:
        raise ConfigError("account.lock_wait_seconds 不能为负数")

    account = AccountCfg(
        cookie_path=cookie_path,
        auth_cookie_path=auth_cookie_path,
        open_token_path=open_token_path,
        open_app_id=_as_int(acc_raw.get("open_app_id"), DEFAULT_OPEN_APP_ID, "account.open_app_id"),
        rate=rate_val,
        cookie_only=bool(acc_raw.get("cookie_only", False)),
        lock_wait_seconds=lock_wait,
    )

    # ---- filters
    flt_raw = raw.get("filters") or {}
    if not isinstance(flt_raw, dict):
        raise ConfigError("filters 字段必须为对象")
    video_exts = _norm_exts(flt_raw.get("video_exts"), DEFAULT_VIDEO_EXTS, "filters.video_exts")
    if not video_exts:
        raise ConfigError("filters.video_exts 不能为空")
    min_mb = _as_float(flt_raw.get("min_video_size_mb"), 0.0, "filters.min_video_size_mb")
    if min_mb < 0:
        raise ConfigError("filters.min_video_size_mb 不能为负数")
    exc_dirs_raw = flt_raw.get("exclude_dir_names", DEFAULT_EXCLUDE_DIRS)
    if not isinstance(exc_dirs_raw, (list, tuple)):
        raise ConfigError("filters.exclude_dir_names 必须为字符串数组")
    exclude_dir_names = frozenset(str(x).strip().casefold() for x in exc_dirs_raw if str(x or "").strip())

    exc_re_raw = flt_raw.get("exclude_regex", DEFAULT_EXCLUDE_REGEX)
    if not isinstance(exc_re_raw, (list, tuple)):
        raise ConfigError("filters.exclude_regex 必须为字符串数组")
    compiled_re: list[re.Pattern[str]] = []
    for pat in exc_re_raw:
        ps = str(pat or "").strip()
        if not ps:
            continue
        try:
            compiled_re.append(re.compile(ps))
        except re.error as exc:
            raise ConfigError(f"filters.exclude_regex 正则非法 ({ps!r}): {exc}") from exc

    filters = FilterCfg(
        video_exts=video_exts,
        min_video_size_mb=min_mb,
        exclude_dir_names=exclude_dir_names,
        exclude_regex=tuple(compiled_re),
    )

    # ---- subtitles
    sub_raw = raw.get("subtitles") or {}
    if not isinstance(sub_raw, dict):
        raise ConfigError("subtitles 字段必须为对象")
    sub_exts = _norm_exts(sub_raw.get("exts"), DEFAULT_SUBTITLE_EXTS, "subtitles.exts")
    overlap_exts = video_exts & sub_exts
    if overlap_exts:
        warnings.append(f"video_exts 与 subtitles.exts 存在重叠扩展名 {sorted(overlap_exts)}，将优先按视频处理。")
    sub_match = str(sub_raw.get("match") or "stem_prefix").strip().lower()
    if sub_match not in ("stem_prefix", "same_dir"):
        raise ConfigError(f"subtitles.match 必须为 'stem_prefix' 或 'same_dir'，实际为: {sub_match!r}")
    sub_max_mb = _as_float(sub_raw.get("max_size_mb"), 20.0, "subtitles.max_size_mb")
    if sub_max_mb < 0:
        raise ConfigError("subtitles.max_size_mb 不能为负数")
    sub_max_dl = _as_int(sub_raw.get("max_downloads_per_run"), 2000, "subtitles.max_downloads_per_run")
    if sub_max_dl < 0:
        raise ConfigError("subtitles.max_downloads_per_run 不能为负数")

    subtitles = SubtitleCfg(
        enabled=bool(sub_raw.get("enabled", True)),
        exts=sub_exts,
        match=sub_match,  # type: ignore[arg-type]
        max_size_mb=sub_max_mb,
        max_downloads_per_run=sub_max_dl,
    )

    # ---- metadata
    meta_raw = raw.get("metadata") or {}
    if not isinstance(meta_raw, dict):
        raise ConfigError("metadata 字段必须为对象")
    meta_exts = _norm_exts(meta_raw.get("exts"), DEFAULT_METADATA_EXTS, "metadata.exts")
    if ".strm" in meta_exts:
        raise ConfigError("metadata.exts 不能包含 strm（会与 STRM 清理冲突）")
    meta_overlap = meta_exts & (video_exts | sub_exts)
    if meta_overlap:
        warnings.append(f"metadata.exts 与视频/字幕扩展名重叠 {sorted(meta_overlap)}，这些扩展名不按元数据处理。")
    meta_max_mb = _as_float(meta_raw.get("max_size_mb"), 20.0, "metadata.max_size_mb")
    if meta_max_mb < 0:
        raise ConfigError("metadata.max_size_mb 不能为负数")
    meta_max_dl = _as_int(meta_raw.get("max_downloads_per_run"), 500, "metadata.max_downloads_per_run")
    if meta_max_dl < 0:
        raise ConfigError("metadata.max_downloads_per_run 不能为负数")
    up_flags: dict[str, bool] = {}
    for key in ("upload_enabled", "upload_existing"):
        val = meta_raw.get(key, False)
        if not isinstance(val, bool):
            raise ConfigError(f"metadata.{key} 必须为布尔值")
        up_flags[key] = val
    up_exts = _norm_exts(meta_raw.get("upload_exts"), DEFAULT_METADATA_EXTS, "metadata.upload_exts")
    if ".strm" in up_exts:
        raise ConfigError("metadata.upload_exts 不能包含 strm")
    up_max_mb = _as_float(meta_raw.get("upload_max_size_mb"), 20.0, "metadata.upload_max_size_mb")
    if not (0 < up_max_mb <= 100):
        raise ConfigError("metadata.upload_max_size_mb 必须大于 0 且不超过 100")
    up_ints: dict[str, int] = {}
    for key, dflt, low in (
        ("upload_max_files_per_run", 200, 1),
        ("upload_interval_minutes", 10, 1),
        ("upload_stable_seconds", 120, 0),
    ):
        up_ints[key] = _as_int(meta_raw.get(key), dflt, f"metadata.{key}")
        if up_ints[key] < low:
            raise ConfigError(f"metadata.{key} 不能小于 {low}")
    metadata = MetadataCfg(
        enabled=bool(meta_raw.get("enabled", False)),
        exts=meta_exts,
        max_size_mb=meta_max_mb,
        max_downloads_per_run=meta_max_dl,
        upload_exts=up_exts,
        upload_max_size_mb=up_max_mb,
        **up_flags,
        **up_ints,
    )

    # ---- safety
    saf_raw = raw.get("safety") or {}
    if not isinstance(saf_raw, dict):
        raise ConfigError("safety 字段必须为对象")
    max_ratio = _as_float(saf_raw.get("max_delete_ratio"), 0.10, "safety.max_delete_ratio")
    if not (0.0 <= max_ratio <= 1.0):
        raise ConfigError("safety.max_delete_ratio 必须在 0.0 ~ 1.0 之间")
    max_del_cnt = _as_int(saf_raw.get("max_delete_count"), 500, "safety.max_delete_count")
    if max_del_cnt < 0:
        raise ConfigError("safety.max_delete_count 不能为负数")
    max_api_calls = _as_int(saf_raw.get("max_api_calls"), 20000, "safety.max_api_calls")
    if max_api_calls < 0:
        raise ConfigError("safety.max_api_calls 不能为负数")
    raw_naming_mode = saf_raw.get("naming_mode", None)
    if raw_naming_mode is None:
        naming_mode = "portable"
    elif not isinstance(raw_naming_mode, str):
        raise ConfigError(f"safety.naming_mode 必须为字符串（portable / posix）: {raw_naming_mode!r}")
    else:
        naming_mode = raw_naming_mode.strip().lower()
        if naming_mode not in ("portable", "posix"):
            raise ConfigError(f"safety.naming_mode 非法（仅支持 portable / posix）: {raw_naming_mode!r}")

    safety = SafetyCfg(
        max_delete_ratio=max_ratio,
        max_delete_count=max_del_cnt,
        max_api_calls=max_api_calls,
        adopt_existing_strm=bool(saf_raw.get("adopt_existing_strm", True)),
        prune_orphan_strm=bool(saf_raw.get("prune_orphan_strm", True)),
        prune_orphan_mediainfo=bool(saf_raw.get("prune_orphan_mediainfo", True)),
        preserve_mtime_on_rewrite=bool(saf_raw.get("preserve_mtime_on_rewrite", True)),
        fsync=bool(saf_raw.get("fsync", False)),
        owner=str(saf_raw.get("owner") or "").strip(),
        file_mode=str(saf_raw.get("file_mode") or "").strip(),
        dir_mode=str(saf_raw.get("dir_mode") or "").strip(),
        naming_mode=naming_mode,  # type: ignore[arg-type]
    )

    # ---- mappings（允许为空数组：纯多云文件管理 / 备份机无需配置 Emby 或 STRM 映射即可直接启动）
    maps_raw = raw.get("mappings")
    if maps_raw is None:
        maps_raw = []
    if not isinstance(maps_raw, list):
        raise ConfigError("mappings 必须为数组")
    mappings: list[MappingCfg] = []
    seen_names: set[str] = set()
    for idx, item in enumerate(maps_raw):
        if not isinstance(item, dict):
            raise ConfigError(f"mappings[{idx}] 必须为对象")
        name = str(item.get("name") or "").strip()
        if not name:
            raise ConfigError(f"mappings[{idx}].name 不能为空")
        if name in seen_names:
            raise ConfigError(f"mappings 中存在重复名称: {name!r}")
        seen_names.add(name)

        cloud = str(item.get("cloud") or "").strip()
        cid_t, cpath_t = parse_115_target(cloud, min_cid_digits=1, allow_slash_path=True)
        if not cid_t and not cpath_t:
            raise ConfigError(
                f"mappings[{idx}].cloud 格式无法识别: {cloud!r}（支持 CID、/路径、115://... 或 115 网页链接）"
            )

        local_raw = str(item.get("local_root") or "").strip()
        if not local_raw:
            raise ConfigError(f"mappings[{idx}].local_root 不能为空")
        local_root = _resolve_rel_path(local_raw, base_dir)
        emby_root = str(item.get("emby_root") or "").strip()

        m_sub_raw = item.get("subtitles", None)
        if m_sub_raw is None:
            m_sub: Optional[bool] = None
        elif isinstance(m_sub_raw, bool):
            m_sub = m_sub_raw
        else:
            raise ConfigError(f"mappings[{idx}].subtitles 必须为布尔值或 null")

        m_type_filter = _as_int(item.get("files_type_filter"), 0, f"mappings[{idx}].files_type_filter")
        if m_type_filter < 0:
            raise ConfigError(f"mappings[{idx}].files_type_filter 不能为负数")
        eff_sub_on = subtitles.enabled if m_sub is None else m_sub
        if m_type_filter == 4 and eff_sub_on:
            warnings.append(
                f"mapping '{name}' 配置了 files_type_filter=4（115 仅返回视频），同时开启了字幕同步，外挂字幕将不会被列举。"
            )

        m_meta = item.get("metadata", None)
        if m_meta is not None and not isinstance(m_meta, bool):
            raise ConfigError(f"mappings[{idx}].metadata 必须为布尔值或 null")
        if m_type_filter == 4 and (metadata.enabled if m_meta is None else m_meta):
            warnings.append(f"mapping '{name}' 配置了 files_type_filter=4（115 仅返回视频），元数据文件不会被同步。")

        m_up = item.get("metadata_upload", None)
        if m_up is not None and not isinstance(m_up, bool):
            raise ConfigError(f"mappings[{idx}].metadata_upload 必须为布尔值或 null")
        m_emby_delete = item.get("emby_delete", False)
        if not isinstance(m_emby_delete, bool):
            raise ConfigError(f"mappings[{idx}].emby_delete 必须为布尔值")

        m_adopt_raw = item.get("adopt_existing_strm", None)
        if m_adopt_raw is None:
            m_adopt: Optional[bool] = None
        elif isinstance(m_adopt_raw, bool):
            m_adopt = m_adopt_raw
        else:
            raise ConfigError(f"mappings[{idx}].adopt_existing_strm 必须为布尔值或 null")

        m_label = str(item.get("label") or "").strip()
        m_group = str(item.get("group") or "").strip().lower()
        if m_group and not re.fullmatch(r"[a-z0-9_-]{1,32}", m_group):
            raise ConfigError(f"mappings[{idx}].group 仅支持 1-32 位小写字母/数字/下划线/连字符: {m_group!r}")
        m_enabled_raw = item.get("enabled", True)
        if not isinstance(m_enabled_raw, bool):
            raise ConfigError(f"mappings[{idx}].enabled 必须为布尔值")

        for prev in mappings:
            if _paths_overlap(prev.local_root, local_root):
                raise ConfigError(
                    f"mappings 本地根目录互相重叠或嵌套: {prev.name}({prev.local_root}) <-> {name}({local_root})"
                )
        mappings.append(
            MappingCfg(
                name=name,
                cloud=cloud,
                local_root=local_root,
                emby_root=emby_root,
                subtitles=m_sub,
                files_type_filter=m_type_filter,
                adopt_existing_strm=m_adopt,
                label=m_label,
                group=m_group,
                enabled=m_enabled_raw,
                metadata=m_meta,
                metadata_upload=bool(m_up),
                emby_delete=m_emby_delete,
            )
        )

    # ---- emby
    emb_raw = raw.get("emby") or {}
    if not isinstance(emb_raw, dict):
        raise ConfigError("emby 字段必须为对象")
    emb_enabled = bool(emb_raw.get("enabled", False))
    emb_url = str(emb_raw.get("url") or "http://127.0.0.1:8096").strip().rstrip("/")
    proxy_raw_for_emb = raw.get("proxy") if isinstance(raw.get("proxy"), dict) else {}
    emb_key = str(emb_raw.get("api_key") or "").strip() or str(proxy_raw_for_emb.get("emby_api_key") or "").strip()
    if emb_enabled:
        if not emb_url.startswith(("http://", "https://")):
            raise ConfigError(f"emby.url 必须以 http:// 或 https:// 开头: {emb_url!r}")
        if not emb_key:
            raise ConfigError("emby.enabled=true 时必须填写 emby.api_key（或先配置 proxy.emby_api_key）")
    emby = EmbyCfg(
        enabled=emb_enabled,
        url=emb_url,
        api_key=emb_key,
        timeout=max(1.0, _as_float(emb_raw.get("timeout"), 10.0, "emby.timeout")),
        batch_size=max(1, _as_int(emb_raw.get("batch_size"), 50, "emby.batch_size")),
        collapse_threshold=max(1, _as_int(emb_raw.get("collapse_threshold"), 20, "emby.collapse_threshold")),
    )

    # ---- gateway (Phase 2 302 播放网关配置)
    gw_raw = raw.get("gateway") or {}
    if not isinstance(gw_raw, dict):
        raise ConfigError("gateway 字段必须为对象")
    gw_rate = _as_float(gw_raw.get("rate"), 2.5, "gateway.rate")
    if gw_rate <= 0:
        raise ConfigError("gateway.rate 必须大于 0")
    if gw_rate > HARD_MAX_RATE:
        gw_rate = HARD_MAX_RATE
    gateway = GatewayCfg(
        host=str(gw_raw.get("host") or "127.0.0.1").strip(),
        port=max(1, min(65535, _as_int(gw_raw.get("port"), 8098, "gateway.port"))),
        link_cache_ttl=max(30, _as_int(gw_raw.get("link_cache_ttl"), 900, "gateway.link_cache_ttl")),
        link_cache_max=max(100, _as_int(gw_raw.get("link_cache_max"), 10000, "gateway.link_cache_max")),
        rate=gw_rate,
        allow_master_temp_mode=bool(gw_raw.get("allow_master_temp_mode", False)),
    )

    # ---- proxy (Phase 2 Emby 反向代理 + 播放路由 + /hub/ 用户中心)
    px_raw = raw.get("proxy") or {}
    if not isinstance(px_raw, dict):
        raise ConfigError("proxy 字段必须为对象")
    px_rate = _as_float(px_raw.get("rate"), 2.5, "proxy.rate")
    if px_rate <= 0:
        raise ConfigError("proxy.rate 必须大于 0")
    if px_rate > HARD_MAX_RATE:
        px_rate = HARD_MAX_RATE
    px_def_mode = str(px_raw.get("default_user_mode") or "pool").strip().lower()
    if px_def_mode not in ("own", "assigned", "pool", "master", "local", "deny"):
        raise ConfigError(f"proxy.default_user_mode 非法: {px_def_mode!r}")
    vk_raw = str(px_raw.get("vault_key_path") or "secrets/vault.key").strip()
    px_match_raw = px_raw.get("match_base_urls") or []
    if not isinstance(px_match_raw, (list, tuple)):
        raise ConfigError("proxy.match_base_urls 必须为字符串数组")
    px_match = tuple(str(x).strip().rstrip("/") for x in px_match_raw if str(x or "").strip())
    proxy = ProxyCfg(
        host=str(px_raw.get("host") or "0.0.0.0").strip(),
        port=max(1, min(65535, _as_int(px_raw.get("port"), 8116, "proxy.port"))),
        emby_url=str(px_raw.get("emby_url") or emby.url or "http://127.0.0.1:8096").strip().rstrip("/"),
        emby_api_key=str(px_raw.get("emby_api_key") or emby.api_key or "").strip(),
        vault_key_path=_resolve_rel_path(vk_raw, base_dir),
        match_base_urls=px_match,
        default_user_mode=px_def_mode,
        require_relay=bool(px_raw.get("require_relay", False)),
        link_cache_ttl=max(60, _as_int(px_raw.get("link_cache_ttl"), 1800, "proxy.link_cache_ttl")),
        link_cache_max=max(100, _as_int(px_raw.get("link_cache_max"), 10000, "proxy.link_cache_max")),
        negative_cache_ttl=max(30, _as_int(px_raw.get("negative_cache_ttl"), 1800, "proxy.negative_cache_ttl")),
        account_max_concurrent=max(1, _as_int(px_raw.get("account_max_concurrent"), 5, "proxy.account_max_concurrent")),
        daily_transfer_limit=max(0, _as_int(px_raw.get("daily_transfer_limit"), 200, "proxy.daily_transfer_limit")),
        per_minute_transfer_limit=max(0, _as_int(px_raw.get("per_minute_transfer_limit"), 6, "proxy.per_minute_transfer_limit")),
        allow_transcode_strm=bool(px_raw.get("allow_transcode_strm", False)),
        portal_enabled=bool(px_raw.get("portal_enabled", True)),
        external_emby_url=str(px_raw.get("external_emby_url") or "").strip().rstrip("/"),
        notice=str(px_raw.get("notice") or "").strip(),
        rate=px_rate,
        default_cache_dir=str(px_raw.get("default_cache_dir") or "/hub115_cache").strip() or "/hub115_cache",
        default_cache_quota_gb=max(1, _as_int(px_raw.get("default_cache_quota_gb"), 500, "proxy.default_cache_quota_gb")),
        proxy_url=str(px_raw.get("proxy_url") or "").strip().rstrip("/"),
        template_emby_user_id=str(px_raw.get("template_emby_user_id") or "").strip(),
        fast_digit_search=bool(px_raw.get("fast_digit_search", False)),
    )

    # ---- web (管理面板 + 定时计划)
    web_raw = raw.get("web") or {}
    if not isinstance(web_raw, dict):
        raise ConfigError("web 字段必须为对象")
    map_names = {m.name for m in mappings}
    sched_raw = web_raw.get("schedules") or []
    if not isinstance(sched_raw, list):
        raise ConfigError("web.schedules 必须为数组")
    schedules: list[ScheduleCfg] = []
    seen_sched: set[str] = set()
    for sidx, s_item in enumerate(sched_raw):
        if not isinstance(s_item, dict):
            raise ConfigError(f"web.schedules[{sidx}] 必须为对象")
        s_name = str(s_item.get("name") or "").strip() or f"schedule_{sidx + 1}"
        if s_name in seen_sched:
            raise ConfigError(f"web.schedules 存在重复名称: {s_name!r}")
        seen_sched.add(s_name)
        s_cron = str(s_item.get("cron") or "").strip()
        try:
            s_cron = parse_cron(s_cron).expr
        except CronError as exc:
            raise ConfigError(f"web.schedules[{sidx}] ({s_name}) Cron 非法: {exc}") from exc
        s_maps = tuple(str(x).strip() for x in (s_item.get("mappings") or []) if str(x or "").strip())
        unknown = [x for x in s_maps if x not in map_names]
        if unknown:
            warnings.append(f"定时计划 '{s_name}' 引用了不存在的 mapping {unknown}，触发时将忽略。")
        s_groups = tuple(str(x).strip().lower() for x in (s_item.get("groups") or []) if str(x or "").strip())
        schedules.append(
            ScheduleCfg(
                name=s_name,
                cron=s_cron,
                mappings=s_maps,
                groups=s_groups,
                enabled=bool(s_item.get("enabled", True)),
                subs=bool(s_item.get("subs", True)),
                emby=bool(s_item.get("emby", True)),
            )
        )
    web = WebCfg(
        host=str(web_raw.get("host") or "0.0.0.0").strip(),
        port=max(1, min(65535, _as_int(web_raw.get("port"), 8115, "web.port"))),
        session_hours=max(1, _as_int(web_raw.get("session_hours"), 168, "web.session_hours")),
        gateway_url=str(web_raw.get("gateway_url") or "").strip().rstrip("/"),
        schedules=tuple(schedules),
    )

    # ---- webhook（配置有误只停用通知，不能连累同步与播放启动）
    wh_raw = raw.get("webhook") or {}
    webhook = webhook_from_raw(wh_raw if isinstance(wh_raw, dict) else {})
    wh_problem = webhook_problem(webhook) if isinstance(wh_raw, dict) else "webhook 字段必须为对象"
    if wh_problem:
        warnings.append(f"webhook 通知已停用: {wh_problem}")
        webhook = replace(webhook, enabled=False)

    # ---- emby_delete（同上：配置有误只停用本功能）
    ed_raw = raw.get("emby_delete") or {}
    emby_delete = emby_delete_from_raw(ed_raw if isinstance(ed_raw, dict) else {})
    ed_problem = emby_delete_problem(emby_delete) if isinstance(ed_raw, dict) else "emby_delete 字段必须为对象"
    if ed_problem:
        warnings.append(f"Emby 删片联动已停用: {ed_problem}")
        emby_delete = replace(emby_delete, enabled=False)

    # ---- telegram（同 webhook：配置有误只停用通知）
    tg_raw = raw.get("telegram") or {}
    telegram = telegram_from_raw(tg_raw if isinstance(tg_raw, dict) else {})
    tg_problem = telegram_problem(telegram) if isinstance(tg_raw, dict) else "telegram 字段必须为对象"
    if tg_problem:
        warnings.append(f"Telegram 通知已停用: {tg_problem}")
        telegram = replace(telegram, enabled=False)
    if problem := telegram_commands_problem(telegram):
        if telegram.commands:
            warnings.append(f"Telegram 机器人命令已停用: {problem}")
        telegram = replace(telegram, commands=False)

    # ---- life (115 生活事件实时增量同步)
    life_raw = raw.get("life") or {}
    if not isinstance(life_raw, dict):
        raise ConfigError("life 字段必须为对象")
    life_ch = str(life_raw.get("channel") or "app").strip().lower()
    if life_ch not in ("app", "web", "auto"):
        raise ConfigError(f"life.channel 非法（仅支持 app / web / auto）: {life_ch!r}")
    life_cd_raw = _as_float(life_raw.get("cooldown"), 5.0, "life.cooldown")
    life_cd = max(2.0 if life_ch == "web" else 5.0, life_cd_raw)
    life = LifeCfg(
        enabled=bool(life_raw.get("enabled", False)),
        interval=max(30, min(3600, _as_int(life_raw.get("interval"), 60, "life.interval"))),
        channel=life_ch,
        app=str(life_raw.get("app") or "android").strip().lower() or "android",
        cooldown=life_cd,
        max_pages=max(1, min(100, _as_int(life_raw.get("max_pages"), 20, "life.max_pages"))),
        budget_per_tick=max(20, _as_int(life_raw.get("budget_per_tick"), 300, "life.budget_per_tick")),
        flood_events=max(500, _as_int(life_raw.get("flood_events"), 20000, "life.flood_events")),
        backfill_max_hours=max(1, _as_int(life_raw.get("backfill_max_hours"), 72, "life.backfill_max_hours")),
        keep_days=max(1, _as_int(life_raw.get("keep_days"), 14, "life.keep_days")),
        auto_full=bool(life_raw.get("auto_full", True)),
        emby_delay=max(5, min(600, _as_int(life_raw.get("emby_delay"), 60, "life.emby_delay"))),
        emby_max_items=max(50, _as_int(life_raw.get("emby_max_items"), 1000, "life.emby_max_items")),
    )

    # ---- rapid (GD -> 115 纯秒传)
    rap_raw = raw.get("rapid") or {}
    if not isinstance(rap_raw, dict):
        raise ConfigError("rapid 字段必须为对象")
    rap_max_c = max(1, min(5, _as_int(rap_raw.get("max_concurrency"), 5, "rapid.max_concurrency")))
    rap_c = max(1, min(rap_max_c, _as_int(rap_raw.get("concurrency"), min(4, rap_max_c), "rapid.concurrency")))
    rap_gd_rate = max(0.5, min(20.0, _as_float(rap_raw.get("gd_rate"), 5.0, "rapid.gd_rate")))
    rap_conflict = str(rap_raw.get("default_conflict") or "replace").strip().lower()
    if rap_conflict not in ("replace", "skip", "rename"):
        raise ConfigError(f"rapid.default_conflict 非法（仅支持 replace / skip / rename）: {rap_conflict!r}")
    rapid = RapidCfg(
        concurrency=rap_c,
        max_concurrency=rap_max_c,
        gd_rate=rap_gd_rate,
        default_conflict=rap_conflict,
        clean_empty_dirs=bool(rap_raw.get("clean_empty_dirs", True)),
    )

    # ---- backup (GD -> 115 备份与 24h 非秒传实体上传配额硬熔断)
    bk_raw = raw.get("backup") or {}
    if not isinstance(bk_raw, dict):
        raise ConfigError("backup 字段必须为对象")
    bk_limit = _as_int(bk_raw.get("daily_limit_bytes"), DEFAULT_DAILY_UPLOAD_BYTES, "backup.daily_limit_bytes")
    if bk_limit < 10_000_000_000:
        bk_limit = 10_000_000_000
    if bk_limit > HARD_MAX_DAILY_UPLOAD_BYTES:
        warnings.append(
            f"backup.daily_limit_bytes 超过安全红线 {HARD_MAX_DAILY_UPLOAD_BYTES // 1_000_000_000} GB，已自动钳制。"
        )
        bk_limit = HARD_MAX_DAILY_UPLOAD_BYTES
    bk_max_f = max(1, min(10, _as_int(bk_raw.get("max_files"), 5, "backup.max_files")))
    bk_lanes = max(1, min(2, _as_int(bk_raw.get("lanes_per_file"), 1, "backup.lanes_per_file")))
    bk_max_t = max(1, min(16, _as_int(bk_raw.get("max_threads"), 10, "backup.max_threads")))
    bk_part = max(8, min(128, _as_int(bk_raw.get("part_size_mb"), 32, "backup.part_size_mb")))
    bk_buf = max(64, min(2048, _as_int(bk_raw.get("buffer_budget_mb"), 512, "backup.buffer_budget_mb")))
    bk_bw = max(0.0, _as_float(bk_raw.get("bwlimit_mbps"), 0.0, "backup.bwlimit_mbps"))
    bk_slack = max(0, min(180, _as_int(bk_raw.get("window_slack_min"), 30, "backup.window_slack_min")))
    backup = BackupCfg(
        daily_limit_bytes=bk_limit,
        window_slack_min=bk_slack,
        max_files=bk_max_f,
        lanes_per_file=bk_lanes,
        max_threads=bk_max_t,
        part_size_mb=bk_part,
        buffer_budget_mb=bk_buf,
        bwlimit_mbps=bk_bw,
    )

    # ---- mediainfo (官方 MediaInfo CLI 洗版探测)
    mi_raw = raw.get("mediainfo") or {}
    if not isinstance(mi_raw, dict):
        raise ConfigError("mediainfo 字段必须为对象")
    mi_ps = str(mi_raw.get("parse_speed") if mi_raw.get("parse_speed") is not None else "0").strip()
    if mi_ps not in ("", "0", "0.5", "1"):
        raise ConfigError(f"mediainfo.parse_speed 仅支持空串 / 0 / 0.5 / 1: {mi_ps!r}")
    mi_bin = str(mi_raw.get("bin") or "").strip()
    if mi_bin:
        p_mi = Path(mi_bin).expanduser()
        if not p_mi.is_absolute() or p_mi.name.lower() not in ("mediainfo", "mediainfo-cli", "mediainfo.exe", "mediainfo-cli.exe"):
            raise ConfigError("mediainfo.bin 必须为绝对路径且文件名须为 mediainfo 或 mediainfo-cli")
    mediainfo = MediaInfoCfg(
        enabled=bool(mi_raw.get("enabled", True)),
        bin=mi_bin,
        max_concurrency=max(1, min(4, _as_int(mi_raw.get("max_concurrency"), 2, "mediainfo.max_concurrency"))),
        timeout_sec=max(10, min(120, _as_int(mi_raw.get("timeout_sec"), 45, "mediainfo.timeout_sec"))),
        max_bytes_mb=max(8, min(256, _as_int(mi_raw.get("max_bytes_mb"), 64, "mediainfo.max_bytes_mb"))),
        range_cache_ttl=max(10, min(300, _as_int(mi_raw.get("range_cache_ttl"), 60, "mediainfo.range_cache_ttl"))),
        p115_probes_per_hour=max(
            1, min(300, _as_int(mi_raw.get("p115_probes_per_hour"), 30, "mediainfo.p115_probes_per_hour"))
        ),
        parse_speed=mi_ps,
    )

    # ---- tidy (115 媒体智能整理与离线元数据库)
    td_raw = raw.get("tidy") or {}
    if not isinstance(td_raw, dict):
        raise ConfigError("tidy 字段必须为对象")
    td_mdb_raw = td_raw.get("metadb") or {}
    if not isinstance(td_mdb_raw, dict):
        raise ConfigError("tidy.metadb 字段必须为对象")
    td_def_raw = td_raw.get("defaults") or {}
    if not isinstance(td_def_raw, dict):
        raise ConfigError("tidy.defaults 字段必须为对象")
    td_mode = str(td_mdb_raw.get("mode") or "off").strip().lower()
    if td_mode not in ("off", "external", "managed"):
        raise ConfigError(f"tidy.metadb.mode 非法（仅支持 off / external / managed）: {td_mode!r}")
    td_managed = str(td_mdb_raw.get("managed_file") or "").strip()
    if td_managed and ("/" in td_managed or "\\" in td_managed or ".." in td_managed):
        raise ConfigError(f"tidy.metadb.managed_file 不能包含路径分隔符: {td_managed!r}")
    td_managed_fp = str(td_mdb_raw.get("managed_fp_file") or "").strip()
    if td_managed_fp and ("/" in td_managed_fp or "\\" in td_managed_fp or ".." in td_managed_fp):
        raise ConfigError(f"tidy.metadb.managed_fp_file 不能包含路径分隔符: {td_managed_fp!r}")
    td_proxy = str(td_raw.get("proxy") or "").strip()
    if td_proxy:
        p_low = td_proxy.lower()
        if "://" in p_low:
            if p_low.startswith("https://"):
                raise ConfigError("tidy.proxy 暂不支持 https:// 代理协议（Clash/Mihomo 本地代理请使用 http:// 或 socks5://）")
            if not p_low.startswith(("http://", "socks5://", "socks5h://")):
                raise ConfigError("tidy.proxy 仅支持 http:// 或 socks5:// 协议")

    def _clean_root_name(val: Any, default_nm: str, field_nm: str) -> str:
        s = str(val if val is not None else default_nm).strip() or default_nm
        if any(ch in s for ch in ("/", "\\", "\x00", "\r", "\n")) or s in (".", ".."):
            raise ConfigError(f"{field_nm} 不能包含斜杠或非法字符: {s!r}")
        return s

    td_metadb = TidyMetaDbCfg(
        mode=td_mode,
        external_path=str(td_mdb_raw.get("external_path") or "").strip(),
        managed_file=td_managed,
        managed_fp_file=td_managed_fp,
        writeback=bool(td_mdb_raw.get("writeback", True)),
        writeback_min_votes=max(0, min(10000, _as_int(td_mdb_raw.get("writeback_min_votes"), 20, "tidy.metadb.writeback_min_votes"))),
        trust_live_aliases=bool(td_mdb_raw.get("trust_live_aliases", True)),
        allow_private_urls=bool(td_mdb_raw.get("allow_private_urls", False)),
        max_download_mb=max(64, min(65536, _as_int(td_mdb_raw.get("max_download_mb"), 8192, "tidy.metadb.max_download_mb"))),
        max_uncompressed_mb=max(128, min(131072, _as_int(td_mdb_raw.get("max_uncompressed_mb"), 16384, "tidy.metadb.max_uncompressed_mb"))),
    )
    td_defaults = TidyDefaultsCfg(
        wash_versions=bool(td_def_raw.get("wash_versions", True)),
        strip_movie_chinese=bool(td_def_raw.get("strip_movie_chinese", True)),
        keep_subtitles=bool(td_def_raw.get("keep_subtitles", True)),
        clean_junk=bool(td_def_raw.get("clean_junk", False)),
        use_name_size_l0=bool(td_def_raw.get("use_name_size_l0", False)),
        align_movie_year=bool(td_def_raw.get("align_movie_year", False)),
        sha1_use_std_filename=bool(td_def_raw.get("sha1_use_std_filename", True)),
        movie_root_name=_clean_root_name(td_def_raw.get("movie_root_name"), "电影", "tidy.defaults.movie_root_name"),
        concert_root_name=_clean_root_name(td_def_raw.get("concert_root_name"), "演唱会", "tidy.defaults.concert_root_name"),
        series_root_name=_clean_root_name(td_def_raw.get("series_root_name"), "剧集", "tidy.defaults.series_root_name"),
    )
    td_merge_raw = td_raw.get("merge")
    if td_merge_raw is not None and not isinstance(td_merge_raw, dict):
        raise ConfigError("tidy.merge 字段必须为对象")
    td_m = td_merge_raw if isinstance(td_merge_raw, dict) else {}

    def _clean_str_tuple(raw_v: Any, field_nm: str) -> tuple[str, ...]:
        if raw_v is None:
            return ()
        if not isinstance(raw_v, (list, tuple)):
            raise ConfigError(f"{field_nm} 必须为字符串数组")
        seen: list[str] = []
        for it in raw_v:
            s = str(it or "").strip()
            if s and s not in seen:
                seen.append(s)
        return tuple(seen)

    mg_mode = str(td_m.get("default_mode") or "emby").strip().lower()
    if mg_mode not in ("emby", "folder"):
        raise ConfigError(f"tidy.merge.default_mode 非法（仅支持 emby / folder）: {mg_mode!r}")
    mg_coexist = str(td_m.get("coexist_policy") or "target").strip().lower()
    if mg_coexist not in ("target", "existing"):
        raise ConfigError(f"tidy.merge.coexist_policy 非法（仅支持 target / existing）: {mg_coexist!r}")
    mg_loser = str(td_m.get("source_loser_action") or "trash").strip().lower()
    if mg_loser not in ("trash", "skip"):
        raise ConfigError(f"tidy.merge.source_loser_action 非法（仅支持 trash / skip）: {mg_loser!r}")
    mg_prune = str(td_m.get("emby_delete_prune_mode") or "delayed").strip().lower()
    if mg_prune not in ("delayed", "immediate"):
        raise ConfigError(f"tidy.merge.emby_delete_prune_mode 非法（仅支持 delayed / immediate）: {mg_prune!r}")
    mg_series_raw = td_m.get("series_target_mappings") or {}
    if not isinstance(mg_series_raw, dict):
        raise ConfigError("tidy.merge.series_target_mappings 必须为对象")
    mg_series_pairs = tuple(
        (str(k).strip().upper(), str(v).strip())
        for k, v in mg_series_raw.items()
        if str(k or "").strip() and str(v or "").strip()
    )
    mg_custom_cid = str(td_m.get("custom_folder_cid") or "").strip()
    if mg_custom_cid and not mg_custom_cid.isdigit():
        raise ConfigError(f"tidy.merge.custom_folder_cid 必须为纯数字 CID: {mg_custom_cid!r}")
    td_merge = TidyMergeCfg(
        configured=bool(td_m.get("configured", bool(td_m))),
        default_mode=mg_mode,
        movie_target_mapping=str(td_m.get("movie_target_mapping") or "").strip(),
        movie_compare_mappings=_clean_str_tuple(td_m.get("movie_compare_mappings"), "tidy.merge.movie_compare_mappings"),
        concert_target_mapping=str(td_m.get("concert_target_mapping") or "").strip(),
        concert_compare_mappings=_clean_str_tuple(td_m.get("concert_compare_mappings"), "tidy.merge.concert_compare_mappings"),
        series_target_mappings=mg_series_pairs,
        series_default_mapping=str(td_m.get("series_default_mapping") or "").strip(),
        series_compare_extra_mappings=_clean_str_tuple(
            td_m.get("series_compare_extra_mappings"), "tidy.merge.series_compare_extra_mappings"
        ),
        custom_folder_cid=mg_custom_cid,
        custom_folder_path=str(td_m.get("custom_folder_path") or "").strip(),
        coexist_policy=mg_coexist,
        source_loser_action=mg_loser,
        clean_empty_source_dirs=bool(td_m.get("clean_empty_source_dirs", True)),
        keep_source_category_dirs=bool(td_m.get("keep_source_category_dirs", False)),
        wash_versions=bool(td_m.get("wash_versions", True)),
        hdr_wash_1080_web=bool(td_m.get("hdr_wash_1080_web", False)),
        sink_metadb=bool(td_m.get("sink_metadb", True)),
        emby_delete_prune_mode=mg_prune,
    )
    tidy = TidyCfg(
        enabled=bool(td_raw.get("enabled", True)),
        tmdb_api_key=str(td_raw.get("tmdb_api_key") or "").strip(),
        tmdb_language=str(td_raw.get("tmdb_language") or "zh-CN").strip() or "zh-CN",
        douban_api_key=str(td_raw.get("douban_api_key") or "").strip(),
        use_douban=bool(td_raw.get("use_douban", False)),
        proxy=td_proxy,
        max_workers=max(1, min(12, _as_int(td_raw.get("max_workers"), 6, "tidy.max_workers"))),
        plan_ttl_hours=max(1, min(168, _as_int(td_raw.get("plan_ttl_hours"), 24, "tidy.plan_ttl_hours"))),
        max_ops_per_job=max(100, min(200000, _as_int(td_raw.get("max_ops_per_job"), 50000, "tidy.max_ops_per_job"))),
        metadb=td_metadb,
        defaults=td_defaults,
        merge=td_merge,
    )

    return HubConfig(
        config_path=path,
        base_url=base_url,
        db_path=db_path,
        log_dir=log_dir,
        account=account,
        filters=filters,
        subtitles=subtitles,
        safety=safety,
        mappings=tuple(mappings),
        emby=emby,
        gateway=gateway,
        proxy=proxy,
        web=web,
        life=life,
        rapid=rapid,
        backup=backup,
        mediainfo=mediainfo,
        tidy=tidy,
        metadata=metadata,
        webhook=webhook,
        emby_delete=emby_delete,
        telegram=telegram,
        warnings=tuple(warnings),
    )


__all__ = [
    "DEFAULT_VIDEO_EXTS",
    "DEFAULT_SUBTITLE_EXTS",
    "DEFAULT_METADATA_EXTS",
    "DEFAULT_EXCLUDE_DIRS",
    "DEFAULT_EXCLUDE_REGEX",
    "DEFAULT_DAILY_UPLOAD_BYTES",
    "HARD_MAX_DAILY_UPLOAD_BYTES",
    "ConfigError",
    "AccountCfg",
    "FilterCfg",
    "SubtitleCfg",
    "MetadataCfg",
    "SafetyCfg",
    "GatewayCfg",
    "ProxyCfg",
    "MAPPING_GROUPS",
    "infer_mapping_group",
    "MappingCfg",
    "ScheduleCfg",
    "WebCfg",
    "TelegramCfg",
    "EmbyCfg",
    "LifeCfg",
    "RapidCfg",
    "BackupCfg",
    "MediaInfoCfg",
    "TidyMetaDbCfg",
    "TidyDefaultsCfg",
    "TidyMergeCfg",
    "TidyCfg",
    "HubConfig",
    "resolve_config_path",
    "load_config",
]
