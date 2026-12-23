# -*- coding: utf-8 -*-
"""入库事件暂存（仅 Telegram 入库汇总启用时）：从执行结果里认出真正新增的视频，写到数据目录的
telegram_spool/，由面板进程汇总发送。这里不发网络；任何失败只记日志，不影响同步。"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Optional

from ..core.config import HubConfig
from ..core.naming import local_key

SPOOL_DIR = "telegram_spool"
_SPOOL_MAX = 500  # 面板长期不运行时不无限堆积
_DETAIL_MAX = 2000  # 单批超过这个数只记数量
_SCOPE_MAX = 5000  # 作品目录内视频超过这个数就不做同键核对
BULK_OVER = 200

_SEASON_DIR = re.compile(r"(?i)^(?:season[ ._-]*(\d{1,3})|s(\d{1,3})|specials?)$")
_QUALITY_DIR = re.compile(r"(?i)^(?:2160p(?:[ ._-]?(?:dv|hdr|sdr))?|1080[pi]|720p|4k(?:[ ._-]?hdr)?|uhd|remux)$")
_ID_TAG = re.compile(r"(?i)\s*[\[{(]\s*(?:tmdb|tvdb|imdb|douban)(?:id)?\s*[-=:]\s*\w+\s*[\]})]")
_YEAR_TAG = re.compile(r"^(.*?)\s*[(（]((?:19|20)\d{2})[)）]")
_QUALITY_WORD = re.compile(r"(?i)(?<![a-z0-9])(?:2160p|1080[pi]|720p|4k|uhd|hdr|dv|web-?dl|blu-?ray|remux|[xh]26[45]|hevc)(?![a-z0-9])")
_VIDEO_TAIL = re.compile(r"(?i)\.(?:mkv|mp4|ts|m2ts|iso|avi|mov|wmv|flv|webm|rmvb|m4v|mpg|mpeg|vob)$")


@dataclass(frozen=True)
class Media:
    title: str  # 认不出时为空
    year: str
    season: int
    eps: tuple[int, ...]  # 空表示电影或认不出集号
    stem: str  # 文件名（去扩展名）
    scope: str  # 作品所在目录（映射内相对路径），根目录为空串

    @property
    def display(self) -> str:
        return f"{self.title} ({self.year})" if self.title and self.year else self.title

    def keys(self) -> list[str]:
        """判断「是不是同一部/同一集」用的键；信息不足时限定在所在目录内。"""
        name = _norm(self.title)
        if self.eps:
            base = f"t:{name}:{self.year}" if name else f"d:{self.scope}"
            return [f"{base}:{self.season}:{ep}" for ep in self.eps] if name or self.scope else []
        if name and self.year:
            return [f"m:{name}:{self.year}"]
        return [f"f:{self.scope}:{self.needle}"] if self.needle else []

    @property
    def needle(self) -> str:
        """同一作品的文件路径里带着的片段：片名，或去掉清晰度字样的文件名；空串表示不能据此筛选。"""
        return _norm(self.title) or ("" if self.eps else _norm(_QUALITY_WORD.sub("", self.stem)))


def _norm(text: str) -> str:
    return re.sub(r"[\W_]+", "", text.casefold())


def _dir_title(name: str) -> tuple[str, str]:
    name = _ID_TAG.sub("", name).strip()
    m = _YEAR_TAG.match(name)
    return (m.group(1).strip(), m.group(2)) if m and m.group(1).strip() else (name, "")


def describe(local_rel: str) -> Media:
    """按 Emby 常见布局从 STRM 相对路径认出片名/剧名与季集。"""
    from ..tidy.engine.parser import has_strong_tv_episode_signal, parse_episodes, parse_release

    parts = str(local_rel or "").replace("\\", "/").strip("/").split("/")
    stem = parts[-1][:-5] if parts[-1].lower().endswith(".strm") else parts[-1]
    stem = _VIDEO_TAIL.sub("", stem)
    dirs = parts[:-1]
    parsed = parse_release(stem)
    name = str(parsed.get("cn") or parsed.get("en") or "").strip()
    year = str(parsed.get("year") or "")
    season_at = next((i for i in range(len(dirs) - 1, -1, -1) if _SEASON_DIR.match(dirs[i])), None)
    work = list(dirs if season_at is None else dirs[:season_at])  # 作品目录：去掉季目录和清晰度目录
    while work and _QUALITY_DIR.match(work[-1]):
        work.pop()
    if season_at is not None or has_strong_tv_episode_signal(stem):
        season, eps = parse_episodes(stem)
        if eps:
            if season_at is not None:
                m = _SEASON_DIR.match(dirs[season_at])
                if season is None:
                    season = int(m.group(1) or m.group(2) or 0)
                title, show_year = _dir_title(work[-1]) if work else (name, year)
            else:
                season = 1 if season is None else season
                title, show_year = _dir_title(work[-1]) if work else ("", "")
                # 文件名里另有剧名时以文件名为准（剧集平铺在分类目录）；同名目录则沿用它的年份
                if name and not name.isdigit() and _norm(name) != _norm(title):
                    title, show_year = name, year
            return Media(title, show_year, season, tuple(eps), stem, "/".join(work))
    if not year and work:  # 文件名没有年份时，认 Emby 布局的「片名 (年)」目录
        dir_name, dir_year = _dir_title(work[-1])
        if dir_year:
            name, year = dir_name, dir_year
    return Media(name if year else "", year, 0, (), stem, "/".join(work))


def _chunks(items: list[str]) -> Iterable[list[str]]:
    for i in range(0, len(items), 500):
        yield items[i : i + 500]


def _existing_keys(conn: sqlite3.Connection, mapping_id: int, scope: str, parent_cid: str,
                   skip: set[str], needles: set[str]) -> set[str]:
    """作品目录内已经写过 STRM 的视频的媒体键（提交前查询，本批要删的旧版本还在库里）。"""
    sql = "SELECT fid, local_rel FROM master_files WHERE mapping_id = ? AND file_type = 'video' AND local_mtime_ns IS NOT NULL "
    if scope:  # 走 (mapping_id, local_key) 索引做目录前缀范围查询
        low = local_key(scope)
        sql += "AND local_key IS NOT NULL AND local_key >= ? AND local_key < ?"
        args: tuple[Any, ...] = (mapping_id, low + "/", low + "0")
    else:
        sql += "AND parent_cid = ?"
        args = (mapping_id, parent_cid)
    rows = conn.execute(f"{sql} LIMIT {_SCOPE_MAX + 1}", args).fetchall()
    if len(rows) > _SCOPE_MAX:
        return set()

    def related(rel: str) -> bool:  # 解析文件名较慢，只解析路径里带着本批片名的旧行；每行只归一化一次
        forms = (_norm(rel), _norm(_QUALITY_WORD.sub("", rel)))
        return any(n in form for n in needles for form in forms)

    return {k for fid, rel in rows if fid not in skip and not fid.startswith("__relocated__:") and related(rel)
            for k in describe(rel).keys()}


def collect(conn: sqlite3.Connection, *, mapping_id: int, mapping_name: str, created: list[Any],
            paired: Mapping[str, str], deletes: list[str],
            logger: Optional[Callable[[str], None]] = None) -> Optional[dict[str, Any]]:
    """必须在 apply_file_changes 之前调用。created 是本批成功写出的 CREATE 视频操作。"""
    try:
        # 只有占位（缺 SHA-1 等）、从没写出过 STRM 的旧行不算历史
        new = [op for op in created if op.prev_row is None or op.prev_row.local_mtime_ns is None]
        # 跨映射墓碑与 sha1 配对换号的旧行是同一个文件换了记录，不算删除
        swapped = set(paired.values())
        gone = [f for f in deletes if not f.startswith("__relocated__:") and f not in swapped]
        written = "file_type = 'video' AND local_mtime_ns IS NOT NULL"  # 写出过 STRM 的视频
        removed = [row for part in _chunks(gone) for row in conn.execute(
            f"SELECT fid, sha1, local_rel FROM master_files WHERE mapping_id = ? AND {written} "
            f"AND fid IN ({','.join('?' * len(part))})", (mapping_id, *part))]
        if not new and not removed:
            return None
        batch: dict[str, Any] = {"ts": time.time(), "mapping": mapping_name}
        if len(new) + len(removed) > _DETAIL_MAX:
            batch.update(n_added=len(new), n_removed=len(removed))
            return batch
        batch["bulk"] = len(new) > BULK_OVER or bool(new) and not conn.execute(
            f"SELECT 1 FROM master_files WHERE mapping_id = ? AND {written} LIMIT 1", (mapping_id,)).fetchone()

        def tokens(fid: str, sha1: str, media: Media) -> list[str]:
            return [f"i:{fid}"] + ([f"h:{sha1}"] if sha1 else []) + [f"k:{mapping_name}:{k}" for k in media.keys()]

        fids = [op.fid for op in new]
        elsewhere = {r[0] for part in _chunks(fids) for r in conn.execute(  # 别的映射里已经写过：跨映射移动
            f"SELECT fid FROM master_files WHERE local_mtime_ns IS NOT NULL AND fid IN ({','.join('?' * len(part))})", part)}
        parsed = [(op, m, (m.scope, "" if m.scope else op.remote_file.pid)) for op in new for m in [describe(op.dst_rel)]]
        needles: dict[tuple[str, str], set[str]] = {}
        for _, media, where in parsed:
            needles.setdefault(where, set()).add(media.needle)
        scopes = {where: _existing_keys(conn, mapping_id, *where, set(fids), found) for where, found in needles.items()}
        added = []
        for op, media, where in parsed:
            replaced = op.fid in elsewhere or op.fid in paired or bool(scopes[where].intersection(media.keys()))
            added.append([tokens(op.fid, op.remote_file.sha1, media), op.dst_rel, int(replaced)])
        batch["added"] = added
        batch["removed"] = [tokens(fid, sha1, describe(rel or "")) for fid, sha1, rel in removed]
        return batch
    except Exception as exc:
        if logger:
            logger(f"[hub115] Telegram 入库记录生成失败: {type(exc).__name__}")
        return None


def write(cfg: HubConfig, batch: dict[str, Any], logger: Optional[Callable[[str], None]] = None) -> None:
    log = logger or (lambda _: None)
    try:
        spool = cfg.db_path.parent / SPOOL_DIR
        spool.mkdir(parents=True, exist_ok=True)
        if sum(1 for _ in spool.glob("*.json")) >= _SPOOL_MAX:
            return log("[hub115] Telegram 入库暂存已满（面板是否在运行？），本批不记录")
        name = f"{time.time_ns()}-{os.getpid()}.json"
        tmp = spool / f".{name}.tmp"
        tmp.write_text(json.dumps({**batch, "to": list(cfg.telegram.targets)}), encoding="ascii")  # 本进程当时的目标
        os.replace(tmp, spool / name)
    except Exception as exc:
        log(f"[hub115] Telegram 入库记录写入失败: {type(exc).__name__}")
