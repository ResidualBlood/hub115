# -*- coding: utf-8 -*-
"""
hub115 配置加载与强校验（100% 纯标准库）。

配置文件查找顺序：
  1) 显式 -c / --config
  2) 环境变量 $HUB115_CONFIG
  3) hub115/config.json
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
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
    warnings: tuple[str, ...] = ()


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
            )
        )

    # ---- emby
    emb_raw = raw.get("emby") or {}
    if not isinstance(emb_raw, dict):
        raise ConfigError("emby 字段必须为对象")
    emb_enabled = bool(emb_raw.get("enabled", False))
    emb_url = str(emb_raw.get("url") or "http://127.0.0.1:8096").strip().rstrip("/")
    emb_key = str(emb_raw.get("api_key") or "").strip()
    if emb_enabled:
        if not emb_url.startswith(("http://", "https://")):
            raise ConfigError(f"emby.url 必须以 http:// 或 https:// 开头: {emb_url!r}")
        if not emb_key:
            raise ConfigError("emby.enabled=true 时必须填写 emby.api_key")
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
        warnings=tuple(warnings),
    )


__all__ = [
    "DEFAULT_VIDEO_EXTS",
    "DEFAULT_SUBTITLE_EXTS",
    "DEFAULT_EXCLUDE_DIRS",
    "DEFAULT_EXCLUDE_REGEX",
    "DEFAULT_DAILY_UPLOAD_BYTES",
    "HARD_MAX_DAILY_UPLOAD_BYTES",
    "ConfigError",
    "AccountCfg",
    "FilterCfg",
    "SubtitleCfg",
    "SafetyCfg",
    "GatewayCfg",
    "ProxyCfg",
    "MAPPING_GROUPS",
    "infer_mapping_group",
    "MappingCfg",
    "ScheduleCfg",
    "WebCfg",
    "EmbyCfg",
    "LifeCfg",
    "RapidCfg",
    "BackupCfg",
    "MediaInfoCfg",
    "HubConfig",
    "resolve_config_path",
    "load_config",
]
