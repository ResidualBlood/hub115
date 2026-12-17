# -*- coding: utf-8 -*-
"""
hub115 媒体整理目录布局、路径解析与引擎配置组装（Docker 与裸机统一锚定 cfg.db_path.parent/tidy）。
"""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

from ..core.config import HubConfig
from .engine.config import TidyConfig

_SAFE_MANAGED_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}\.(?:sqlite|db)$")


@dataclass(frozen=True, slots=True)
class TidyPaths:
    root: Path
    metadb_dir: Path
    inbox_dir: Path
    cache_dir: Path
    downloads_dir: Path
    runs_dir: Path
    overrides_path: Path
    cache_db_path: Path
    manifest_path: Path


def get_tidy_paths(cfg: HubConfig, *, ensure: bool = False) -> TidyPaths:
    root = cfg.db_path.parent / "tidy"
    paths = TidyPaths(
        root=root,
        metadb_dir=root / "metadb",
        inbox_dir=root / "inbox",
        cache_dir=root / "cache",
        downloads_dir=root / "downloads",
        runs_dir=root / "runs",
        overrides_path=root / "overrides.json",
        cache_db_path=root / "cache" / "media_tidy_cache.sqlite",
        manifest_path=root / "metadb" / "manifest.json",
    )
    if ensure:
        for d in (paths.root, paths.metadb_dir, paths.inbox_dir, paths.cache_dir, paths.downloads_dir, paths.runs_dir):
            d.mkdir(parents=True, exist_ok=True)
        if not paths.overrides_path.is_file():
            ex = Path(__file__).resolve().parent / "overrides.example.json"
            if ex.is_file():
                try:
                    shutil.copyfile(ex, paths.overrides_path)
                except OSError:
                    pass
    return paths


def get_job_dir(cfg: HubConfig, job_id: int, *, ensure: bool = False) -> Path:
    d = get_tidy_paths(cfg, ensure=ensure).runs_dir / str(int(job_id))
    if ensure:
        d.mkdir(parents=True, exist_ok=True)
    return d


def is_safe_managed_filename(name: str) -> bool:
    s = str(name or "").strip()
    if not s or ".." in s or "/" in s or "\\" in s:
        return False
    return bool(_SAFE_MANAGED_RE.match(s))


def resolve_active_metadb_path(cfg: HubConfig) -> tuple[str, str]:
    """
    解析当前生效的离线库绝对路径与模式：返回 (mode, path_str)。
    mode 为 'off' / 'external' / 'managed'。
    """
    mdb = cfg.tidy.metadb
    mode = (mdb.mode or "off").strip().lower()
    if mode == "external":
        ext = (mdb.external_path or "").strip()
        if not ext:
            return "external", ""
        return "external", str(Path(ext).expanduser())
    if mode == "managed":
        fn = (mdb.managed_file or "").strip()
        if not is_safe_managed_filename(fn):
            return "managed", ""
        paths = get_tidy_paths(cfg, ensure=False)
        return "managed", str(paths.metadb_dir / fn)
    return "off", ""


def build_engine_config(
    cfg: HubConfig,
    options: Optional[Mapping[str, Any]] = None,
    *,
    writeback_override: Optional[bool] = None,
) -> TidyConfig:
    """将 HubConfig.tidy 与单次任务选项合并为引擎 TidyConfig。"""
    opts = dict(options or {})
    td = cfg.tidy
    defs = td.defaults
    mdb = td.metadb
    paths = get_tidy_paths(cfg, ensure=True)
    mode, db_path = resolve_active_metadb_path(cfg)
    if mode == "off" or not db_path or not os.path.isfile(db_path):
        db_path = ""

    def _opt_bool(key: str, default: bool) -> bool:
        return bool(opts[key]) if key in opts and opts[key] is not None else default

    keep_cn = opts.get("keep_cn")
    strip_cn = (not bool(keep_cn)) if keep_cn is not None else defs.strip_movie_chinese
    wb = mdb.writeback if writeback_override is None else bool(writeback_override)
    if "sink" in opts and opts["sink"] is not None:
        wb = bool(wb and opts["sink"])

    return TidyConfig(
        tmdb_api_key=td.tmdb_api_key,
        tmdb_language=td.tmdb_language,
        douban_api_key=td.douban_api_key,
        use_douban=bool(td.use_douban),
        meta_db_path=db_path,
        meta_db_writeback=bool(wb and db_path),
        writeback_min_votes=mdb.writeback_min_votes,
        tidy_cache_db_path=str(paths.cache_db_path),
        trust_live_aliases=mdb.trust_live_aliases,
        proxy=td.proxy,
        max_workers=td.max_workers,
        movie_root_name=defs.movie_root_name,
        concert_root_name=defs.concert_root_name,
        series_root_name=defs.series_root_name,
        keep_subtitles=defs.keep_subtitles,
        clean_junk=_opt_bool("clean_junk", defs.clean_junk),
        wash_versions=_opt_bool("wash", defs.wash_versions),
        allow_copy=False,
        align_movie_year=defs.align_movie_year,
        strip_movie_chinese=strip_cn,
        use_name_size_l0=_opt_bool("match_name_size", defs.use_name_size_l0),
        sha1_use_std_filename=defs.sha1_use_std_filename,
        overrides_path=str(paths.overrides_path) if paths.overrides_path.is_file() else "",
    )


def load_overrides_rules(cfg: HubConfig) -> dict[str, Any]:
    """读取人工钉选 rules 字典（跳过以 _ 开头的注释键）。"""
    paths = get_tidy_paths(cfg, ensure=True)
    if not paths.overrides_path.is_file():
        return {}
    try:
        raw = json.loads(paths.overrides_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if not str(k).startswith("_") and isinstance(v, dict)}


def save_overrides_rules(cfg: HubConfig, rules: Mapping[str, Any]) -> int:
    """强校验并原子保存 overrides.json，返回有效规则条数。"""
    if not isinstance(rules, Mapping):
        raise ValueError("rules 必须为 JSON 对象")
    cleaned: dict[str, Any] = {
        "_comment": "人工别名钉选表：键为待匹配片名/发布名，值为 {media_type: movie|tv, tmdb_id: 正整数, note?: 备注}",
    }
    count = 0
    for k, v in rules.items():
        ks = str(k or "").strip()
        if not ks or ks.startswith("_"):
            continue
        if not isinstance(v, Mapping):
            raise ValueError(f"规则 {ks!r} 的值必须为对象")
        mtype = str(v.get("media_type") or "").strip().lower()
        if mtype not in ("movie", "tv"):
            raise ValueError(f"规则 {ks!r} 的 media_type 必须为 movie 或 tv")
        try:
            tid = int(v.get("tmdb_id") or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"规则 {ks!r} 的 tmdb_id 必须为正整数") from exc
        if tid <= 0:
            raise ValueError(f"规则 {ks!r} 的 tmdb_id 必须 > 0")
        entry: dict[str, Any] = {"media_type": mtype, "tmdb_id": tid}
        if v.get("note"):
            entry["note"] = str(v["note"]).strip()[:200]
        cleaned[ks] = entry
        count += 1

    paths = get_tidy_paths(cfg, ensure=True)
    tmp = paths.overrides_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, paths.overrides_path)
    return count
