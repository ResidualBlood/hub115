# -*- coding: utf-8 -*-
"""
本地离线元数据主库客户端（兼容 emby_meta.sqlite Schema v1.2 / v1.3）。

特性：
  - 每线程独立只读连接（threading.local），支持多线程并发 <0.2ms 极速查询
  - 写操作（upsert_live_record / mark_negative_cache）走单写连接 + 全局锁，绝不触发 database is locked
  - Write-Through 安全回写：按 (media_type, tmdb_id) 冲突保护、不覆盖已有 locked 权威记录、支持豆瓣季级 season_no
  - FTS5 排序防随机截断 + 年份降级 + 相似度重排
  - 当本地未提供或不存在 sqlite 文件时自动优雅降级为禁用态，不影响纯 API 运行
"""

import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from .parser import INTERNAL_DIR_RE, build_queries, title_sim
from .release_alias import derive_alias_keys
from .sha1_schema import (
    DDL_ALL_SHA1_AND_SINK,
    DDL_SINK_TABLES,
    SQL_UPSERT_MEDIA_FILE_SHA1,
    SRC_MASK_115,
    SRC_MASK_TIDY,
)
from .textnorm import RE_CJK, RE_HANGUL, RE_KANA, db_norm_key, norm

RE_WIN_BAD = re.compile(r'[\\/:*?"<>|]')

# 发布别名键映射到 >= 该数量的不同作品时视为垃圾/泛化键（语言标签 jpn、栏目名、合集名等），不参与候选召回
RELEASE_ALIAS_MAX_WORKS = 8


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_key(s: Optional[str]) -> str:
    return db_norm_key(s, remove_diacritics=False)


def _clean_imdb(imdb_id: Optional[str]) -> Optional[str]:
    if not imdb_id:
        return None
    m = re.search(r"(tt\d{5,9})", str(imdb_id), re.I)
    return m.group(1).lower() if m else None


def _pos_int(val: Any) -> Optional[int]:
    if val is None or val == "":
        return None
    try:
        v = int(str(val).strip())
        return v if v > 0 else None
    except Exception:
        return None


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    for jk in ("countries_json", "genres_json", "languages_json", "directors_json", "writers_json", "cast_json"):
        raw = d.pop(jk, None)
        short = jk[:-5]
        if raw:
            try:
                d[short] = json.loads(raw)
            except Exception:
                d[short] = []
        else:
            d[short] = []
    return d


def _is_safe_alias(txt: str) -> bool:
    if not txt or len(txt) > 200:
        return False
    nk = norm(txt)
    if not nk:
        return False
    if RE_CJK.search(nk) or RE_KANA.search(nk) or RE_HANGUL.search(nk):
        return len(nk) >= 2
    return len(nk) >= 3


class MetaStore:
    """线程安全的 emby_meta.sqlite v1.2/v1.3/v1.4 访问与 Write-Through 自动回写/四层沉淀客户端。"""

    def __init__(
        self,
        db_path: str = "",
        writeback: bool = True,
        trust_live_aliases: bool = True,
        cache_size_kb: int = 65536,
    ):
        self.db_path = db_path or ""
        self.enabled = bool(self.db_path and os.path.isfile(self.db_path))
        self._cache_size_kb = max(4096, int(cache_size_kb or 65536))
        self._immutable = False
        if self.enabled:
            parent_d = os.path.dirname(os.path.abspath(self.db_path)) or "."
            if (not os.access(self.db_path, os.W_OK)) or (not os.access(parent_d, os.W_OK)):
                self._immutable = True
        self.writeback = bool(writeback and self.enabled and (not self._immutable))
        self.trust_live_aliases = bool(trust_live_aliases)
        self._local = threading.local()
        self._write_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._write_conn: Optional[sqlite3.Connection] = None
        self._all_read_conns: list[sqlite3.Connection] = []
        self._conn_list_lock = threading.Lock()
        self._id_map_has_season = False
        self._has_sha1_table = False
        self._has_file_names_table = False
        self._has_release_aliases_table = False
        self._has_live_aliases_table = False
        self._has_sink_journal_table = False
        self.stats = {
            "l0_sha1_hits": 0,
            "l0_name_size_hits": 0,
            "l0_size_hits": 0,
            "l1_hits": 0,
            "l2_bridge_hits": 0,
            "writebacks": 0,
            "sink_sha1": 0,
            "sink_file_names": 0,
            "sink_live_aliases": 0,
            "neg_hits": 0,
        }
        if self.enabled:
            self._ensure_schema_compatible()

    def inc_stat(self, key: str, delta: int = 1) -> None:
        with self._stats_lock:
            self.stats[key] = self.stats.get(key, 0) + delta

    def _ensure_schema_compatible(self) -> None:
        conn = self._get_read_conn()
        objs = conn.execute("SELECT type, name FROM sqlite_master").fetchall()
        bad_objs = [f"{r[0]}:{r[1]}" for r in objs if r[0] in ("trigger", "view")]
        if bad_objs:
            raise RuntimeError(f"安全拦截：离线元数据库包含非法触发器或视图 ({bad_objs[:3]})")
        cols = {r[1] for r in conn.execute("PRAGMA table_info(media_id_map)")}
        self._id_map_has_season = "season_no" in cols
        tables = {r[1] for r in objs if r[0] == "table"}
        self._has_sha1_table = "media_file_sha1" in tables
        self._has_file_names_table = "media_file_names" in tables
        self._has_release_aliases_table = "media_release_aliases" in tables
        self._has_live_aliases_table = "media_release_aliases_live" in tables
        self._has_sink_journal_table = "sink_journal" in tables

    @staticmethod
    def _harden_conn(conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA trusted_schema=OFF;")
        if hasattr(conn, "setconfig") and hasattr(sqlite3, "SQLITE_DBCONFIG_DEFENSIVE"):
            try:
                conn.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
            except Exception:
                pass

    def _get_read_conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            try:
                base_uri = Path(self.db_path).resolve().as_uri()
            except Exception:
                base_uri = f"file:{self.db_path}"
            suffix = "?mode=ro&immutable=1" if self._immutable else "?mode=ro"
            try:
                conn = sqlite3.connect(base_uri + suffix, uri=True, timeout=30)
                self._harden_conn(conn)
                conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            except sqlite3.OperationalError:
                if not self._immutable:
                    self._immutable = True
                    self.writeback = False
                    conn = sqlite3.connect(base_uri + "?mode=ro&immutable=1", uri=True, timeout=30)
                    self._harden_conn(conn)
                else:
                    raise
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA cache_size=-{self._cache_size_kb};")
            self._local.conn = conn
            with self._conn_list_lock:
                self._all_read_conns.append(conn)
        return conn

    def _get_write_conn(self) -> sqlite3.Connection:
        if self._write_conn is None:
            conn = sqlite3.connect(self.db_path, timeout=60, check_same_thread=False)
            self._harden_conn(conn)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=30000;")
            self._write_conn = conn
        return self._write_conn

    def close(self) -> None:
        with self._conn_list_lock:
            for c in self._all_read_conns:
                try:
                    c.close()
                except Exception:
                    pass
            self._all_read_conns.clear()
        with self._write_lock:
            if self._write_conn is not None:
                try:
                    self._write_conn.close()
                except Exception:
                    pass
                self._write_conn = None

    def _fetch_by_uid(self, uid: int) -> Optional[dict[str, Any]]:
        conn = self._get_read_conn()
        row = conn.execute("SELECT * FROM media_master WHERE media_uid=?", (uid,)).fetchone()
        if not row:
            return None
        rec = _row_to_dict(row)
        aliases = [r[0] for r in conn.execute("SELECT alias FROM media_aliases WHERE media_uid=?", (uid,))]
        rec["aliases"] = aliases
        # 若剧集主表缺少原始语言与出品国家，补充读取 raw_emby_gd.cat_hint 避免误落 OTS
        if (
            rec.get("media_type") == "tv"
            and rec.get("tmdb_id")
            and not rec.get("original_language")
            and not rec.get("countries")
        ):
            try:
                crow = conn.execute(
                    "SELECT cat_hint FROM raw_emby_gd WHERE media_type='tv' AND tmdb_id=? LIMIT 1",
                    (rec["tmdb_id"],),
                ).fetchone()
                if crow and crow[0]:
                    rec["cat_hint"] = str(crow[0]).strip().upper()
            except sqlite3.Error:
                pass
        return rec

    def get_by_id(
        self, id_type: str, id_value: Any, media_type: Optional[str] = None
    ) -> Optional[dict[str, Any]]:
        if not self.enabled or id_value in (None, ""):
            return None
        if id_type == "imdb":
            val = _clean_imdb(id_value)
        else:
            pv = _pos_int(id_value)
            val = str(pv) if pv else None
        if not val:
            return None

        conn = self._get_read_conn()
        if media_type:
            row = conn.execute(
                "SELECT media_uid, source FROM media_id_map "
                "WHERE id_type=? AND id_value=? AND media_type=? "
                "ORDER BY is_primary DESC, confidence DESC LIMIT 1",
                (id_type, val, media_type),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT media_uid, source FROM media_id_map "
                "WHERE id_type=? AND id_value=? "
                "ORDER BY is_primary DESC, confidence DESC LIMIT 1",
                (id_type, val),
            ).fetchone()
        if not row:
            return None
        rec = self._fetch_by_uid(row["media_uid"])
        if rec:
            rec["_matched_source"] = row["source"]
        return rec

    def get_by_imdb(self, imdb_id: str, media_type: Optional[str] = None) -> Optional[dict[str, Any]]:
        return self.get_by_id("imdb", imdb_id, media_type=media_type)

    def get_by_tmdb(self, tmdb_id: int, media_type: Optional[str] = "movie") -> Optional[dict[str, Any]]:
        return self.get_by_id("tmdb", tmdb_id, media_type=media_type)

    def get_by_douban(self, douban_id: int, media_type: Optional[str] = None) -> Optional[dict[str, Any]]:
        return self.get_by_id("douban", douban_id, media_type=media_type)

    def get_by_tvdb(self, tvdb_id: int, media_type: Optional[str] = "tv") -> Optional[dict[str, Any]]:
        return self.get_by_id("tvdb", tvdb_id, media_type=media_type)

    def sha1_count(self) -> int:
        if not self.enabled or not self._has_sha1_table:
            return 0
        try:
            row = self._get_read_conn().execute("SELECT COUNT(*) FROM media_file_sha1").fetchone()
            return int(row[0]) if row else 0
        except sqlite3.Error:
            return 0

    def get_by_sha1(self, sha1: Optional[str], file_size: int = 0) -> Optional[dict[str, Any]]:
        """L0 毫秒级视频文件 SHA-1 精确反查（带文件字节大小二次防碰撞校验）。"""
        if not self.enabled or not self._has_sha1_table or not sha1:
            return None
        s = str(sha1).strip().upper()
        if len(s) != 40:
            return None
        conn = self._get_read_conn()
        row = conn.execute("SELECT * FROM media_file_sha1 WHERE sha1=? LIMIT 1", (s,)).fetchone()
        if not row:
            return None
        rec = dict(row)
        # 若双方均有文件大小且明显不一致，拒绝碰撞命中
        if file_size > 0 and (rec.get("file_size") or 0) > 0 and int(rec["file_size"]) != int(file_size):
            return None
        return rec

    def get_by_filename_size(self, filename: str, file_size: int) -> Optional[dict[str, Any]]:
        """
        L0.5 零哈希毫秒级精确反查：按 (file_size, LOWER(filename)) 查 GD+115 全库已整理视频。
        仅当全库所有同名同大小命中的记录指向唯一的 (media_type, tmdb_id) 时才放行，冲突率 0。
        """
        if not self.enabled or not self._has_sha1_table or not filename or not file_size or file_size <= 0:
            return None
        fn_low = os.path.basename(filename).strip().lower()
        if not fn_low:
            return None
        conn = self._get_read_conn()
        matched: list[dict[str, Any]] = []
        if self._has_file_names_table:
            rows = conn.execute(
                "SELECT s.* FROM media_file_names n "
                "JOIN media_file_sha1 s ON s.sha1 = n.sha1 "
                "WHERE n.file_size=? AND n.name_lower=? LIMIT 5",
                (int(file_size), fn_low),
            ).fetchall()
            matched = [dict(r) for r in rows]
        if not matched:
            rows = conn.execute(
                "SELECT * FROM media_file_sha1 WHERE file_size=? LIMIT 16",
                (int(file_size),),
            ).fetchall()
            matched = [dict(r) for r in rows if (r["std_filename"] or "").strip().lower() == fn_low]
        if not matched:
            return None
        distinct_works = {(r["media_type"], int(r["tmdb_id"])) for r in matched}
        if len(distinct_works) != 1:
            return None
        # 若有多条同一作品的记录，优先选 sources_mask 含 GD 的记录
        matched.sort(key=lambda r: (1 if (int(r.get("sources_mask") or 0) & 1) else 0), reverse=True)
        return matched[0]

    def get_by_size_weak(
        self, filename: str, file_size: int, min_size: int = 100 * 1024 * 1024
    ) -> Optional[dict[str, Any]]:
        """
        L0.5 放宽通道（仅文件大小 >= 100MB 且全库唯一指向一部作品 + 弱标题/年份校验）：
        覆盖改过名但内容完全相同的视频文件（60.5 万个不同大小仅 46 处冲突），无需算 SHA-1。
        """
        if not self.enabled or not self._has_sha1_table or not file_size or file_size < min_size:
            return None
        conn = self._get_read_conn()
        rows = conn.execute(
            "SELECT * FROM media_file_sha1 WHERE file_size=? LIMIT 8",
            (int(file_size),),
        ).fetchall()
        if not rows:
            return None
        matched = [dict(r) for r in rows]
        distinct_works = {(r["media_type"], int(r["tmdb_id"])) for r in matched}
        if len(distinct_works) != 1:
            return None
        matched.sort(key=lambda r: (1 if (int(r.get("sources_mask") or 0) & 1) else 0), reverse=True)
        rec = matched[0]

        # 弱合理性校验：至少满足“标题相似度 >= 0.50”或“文件年份与库年份差 <= 1”
        qs = build_queries([filename])
        if not qs:
            return None
        is_tv = (rec["media_type"] == "tv")
        ref_titles = [t for t in (rec.get("title_best"), rec.get("folder_name"), rec.get("std_filename")) if t]
        # 同时补充 media_master 与发布别名中的标题做弱比对（兼容英文名 vs 中文库名）
        mrec = self.get_by_tmdb(int(rec["tmdb_id"]), rec["media_type"])
        if mrec:
            for k in ("title_best_zh", "title_en", "title_original"):
                if mrec.get(k):
                    ref_titles.append(mrec[k])
            ref_titles.extend(mrec.get("aliases") or [])
        if self._has_release_aliases_table:
            for ra in conn.execute(
                "SELECT sample_alias FROM media_release_aliases WHERE media_type=? AND tmdb_id=? LIMIT 8",
                (rec["media_type"], int(rec["tmdb_id"])),
            ):
                if ra[0]:
                    ref_titles.append(ra[0])

        # 仅认标题相似度：年份单独放行过松（无关片名 + 近似年份 6.7% 误过，剧集几乎无条件放行）。
        # 同内容改过发布组/画质标签的文件标题不变，不受影响；片名被改成无关内容的文件交回常规刮削链路。
        best_sim = max((title_sim(q, ref_titles, is_tv=is_tv) for q, _, _ in qs), default=0.0)
        if best_sim >= 0.50:
            return rec
        return None

    def search_title(
        self,
        title: str,
        year: Optional[int] = None,
        media_type: Optional[str] = None,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        if not self.enabled:
            return []
        nk_raw = db_norm_key(title, remove_diacritics=False)
        nk_ascii = db_norm_key(title, remove_diacritics=True)
        nk_norm = norm(title)
        nks = [k for k in dict.fromkeys((nk_raw, nk_ascii, nk_norm)) if k]
        if not nks:
            return []
        nk = nks[0]
        conn = self._get_read_conn()
        uids: list[int] = []
        seen: set[int] = set()
        extra_aliases_by_uid: dict[int, list[str]] = {}
        fallback_sha1_recs: list[dict[str, Any]] = []
        ra_only_uids: set[int] = set()
        placeholders = ",".join("?" for _ in nks)

        def _add_rows(rows) -> None:
            for r in rows:
                u = r[0]
                if u not in seen:
                    seen.add(u)
                    uids.append(u)

        # 1. 精确 norm_key + 年份窗口命中
        sql = f"SELECT DISTINCT media_uid FROM media_aliases WHERE norm_key IN ({placeholders})"
        params: list[Any] = list(nks)
        if media_type:
            sql += " AND media_type=?"
            params.append(media_type)
        if year:
            sql += " AND (year BETWEEN ? AND ?)"
            params.extend([year - 1, year + 1])
        sql += " LIMIT ?"
        params.append(max(limit * 4, 30))
        _add_rows(conn.execute(sql, params))

        # 2. 合并无年份精确 norm_key（剧集常带当季播出年、电影可能有重映/重拍同名条目，不能被 step1 阻断）
        if year and (media_type == "tv" or len(uids) < limit):
            sql2 = f"SELECT DISTINCT media_uid FROM media_aliases WHERE norm_key IN ({placeholders})"
            p2: list[Any] = list(nks)
            if media_type:
                sql2 += " AND media_type=?"
                p2.append(media_type)
            sql2 += " LIMIT ?"
            p2.append(max(limit * 4, 30))
            _add_rows(conn.execute(sql2, p2))

        # 2.5 发布别名表 media_release_aliases + 实时沉淀权威表 media_release_aliases_live
        if self._has_release_aliases_table or self._has_live_aliases_table:
            combined_ra: list[tuple[str, str, int, str, int, int]] = []  # (nk, mtype, tid, sample, n_files, live_trust)
            if self._has_release_aliases_table:
                ra_sql = (
                    f"SELECT norm_key, media_type, tmdb_id, sample_alias, n_files "
                    f"FROM media_release_aliases WHERE norm_key IN ({placeholders})"
                )
                ra_p: list[Any] = list(nks)
                if media_type:
                    ra_sql += " AND media_type=?"
                    ra_p.append(media_type)
                ra_sql += " ORDER BY n_files DESC LIMIT 60"
                for r in conn.execute(ra_sql, ra_p).fetchall():
                    combined_ra.append((r[0], r[1], int(r[2]), r[3] or "", int(r[4] or 1), 0))
            if self._has_live_aliases_table:
                lv_sql = (
                    f"SELECT norm_key, media_type, tmdb_id, sample_alias, n_confirm, trust "
                    f"FROM media_release_aliases_live WHERE norm_key IN ({placeholders})"
                )
                lv_p: list[Any] = list(nks)
                if media_type:
                    lv_sql += " AND media_type=?"
                    lv_p.append(media_type)
                lv_sql += " ORDER BY trust DESC, n_confirm DESC LIMIT 60"
                for r in conn.execute(lv_sql, lv_p).fetchall():
                    combined_ra.append((r[0], r[1], int(r[2]), r[3] or "", int(r[4] or 1), int(r[5] or 0)))

            # 跨两表联合统计泛化键：同一 (norm_key, media_type) 指向 >= RELEASE_ALIAS_MAX_WORKS 部不同作品时整体丢弃
            works_per_key: dict[tuple[str, str], set[int]] = {}
            trusted_live_by_work: set[tuple[str, int]] = set()
            for ra_nk, ra_mt, ra_t, _a, _n, lv_tr in combined_ra:
                works_per_key.setdefault((ra_nk, ra_mt), set()).add(ra_t)
            if self.trust_live_aliases:
                for ra_nk, ra_mt, ra_t, _a, _n, lv_tr in combined_ra:
                    # 仅当该键跨两表唯一指向 1 部作品且在 live 表中标记 trust=1 时，才免打 _via_release_alias 标记
                    if lv_tr == 1 and len(works_per_key[(ra_nk, ra_mt)]) == 1:
                        trusted_live_by_work.add((ra_mt, ra_t))

            # 可信活别名优先排序，保证先被纳入候选
            combined_ra.sort(key=lambda x: (1 if (x[1], x[2]) in trusted_live_by_work else 0, x[5], x[4]), reverse=True)
            seen_ra_works: set[tuple[str, int]] = set()
            for ra_nk, ra_mtype, ra_tid, ra_alias, _, _ in combined_ra:
                if len(works_per_key[(ra_nk, ra_mtype)]) >= RELEASE_ALIAS_MAX_WORKS:
                    continue
                wk = (ra_mtype, ra_tid)
                if wk in seen_ra_works:
                    continue
                seen_ra_works.add(wk)
                is_trusted_live = (wk in trusted_live_by_work)
                mrow = conn.execute(
                    "SELECT media_uid FROM media_master WHERE media_type=? AND tmdb_id=? LIMIT 1",
                    (ra_mtype, ra_tid),
                ).fetchone()
                if mrow:
                    u = mrow[0]
                    if u not in seen:
                        seen.add(u)
                        uids.append(u)
                        if not is_trusted_live:
                            ra_only_uids.add(u)
                    if ra_alias:
                        extra_aliases_by_uid.setdefault(u, []).append(ra_alias)
                elif self._has_sha1_table:
                    srow = conn.execute(
                        "SELECT media_type, tmdb_id, title_best, year, series_category "
                        "FROM media_file_sha1 WHERE media_type=? AND tmdb_id=? LIMIT 1",
                        (ra_mtype, ra_tid),
                    ).fetchone()
                    if srow:
                        frec: dict[str, Any] = {
                            "media_uid": -ra_tid,
                            "media_type": srow["media_type"],
                            "tmdb_id": int(srow["tmdb_id"]),
                            "title_best_zh": srow["title_best"],
                            "year": srow["year"],
                            "cat_hint": srow["series_category"] or "",
                            "original_language": "",
                            "countries": [],
                            "genres": [],
                            "aliases": [srow["title_best"], ra_alias],
                            "tmdb_votes": 0,
                            "douban_votes": 0,
                        }
                        if not is_trusted_live:
                            frec["_via_release_alias"] = True
                        fallback_sha1_recs.append(frec)

        # 3. FTS5 trigram 子串检索（按长度接近度排序，放宽截断，支持去变音与带年份 -> 无年份降级）
        if len(uids) < limit:
            fts_keys = [k for k in nks if len(k) >= 3]
            fts_modes = [True, False] if year else [False]
            for fk in fts_keys:
                safe_nk = fk.replace('"', "")
                for use_year in fts_modes:
                    fts_sql = "SELECT media_uid FROM media_aliases_fts WHERE media_aliases_fts MATCH ?"
                    fts_params: list[Any] = [f'norm_key : "{safe_nk}"']
                    if media_type:
                        fts_sql += " AND media_type=?"
                        fts_params.append(media_type)
                    if use_year and year:
                        fts_sql += " AND year BETWEEN ? AND ?"
                        fts_params.extend([year - 1, year + 1])
                    fts_sql += " ORDER BY ABS(LENGTH(norm_key) - ?) ASC LIMIT ?"
                    fts_params.extend([len(fk), 50])
                    before = len(uids)
                    try:
                        _add_rows(conn.execute(fts_sql, fts_params))
                    except sqlite3.OperationalError:
                        pass
                    if len(uids) > before and (media_type != "tv" or len(uids) >= limit):
                        break
                if len(uids) >= limit:
                    break

        if not uids and not fallback_sha1_recs:
            return []

        results = []
        for uid in uids[: max(limit * 5, 40)]:
            rec = self._fetch_by_uid(uid)
            if rec:
                ex_a = extra_aliases_by_uid.get(uid)
                if ex_a:
                    cur_a = list(rec.get("aliases") or [])
                    for a in ex_a:
                        if a and a not in cur_a:
                            cur_a.append(a)
                    rec["aliases"] = cur_a
                if uid in ra_only_uids:
                    rec["_via_release_alias"] = True
                results.append(rec)
        results.extend(fallback_sha1_recs)

        is_tv = (media_type == "tv")

        def _rank(rec: dict) -> tuple:
            rec_titles = [
                t for t in [
                    rec.get("title_tmdb_zh"), rec.get("title_douban_zh"),
                    rec.get("title_en"), rec.get("title_original"), rec.get("title_best_zh"),
                ] + (rec.get("aliases") or []) if t
            ]
            sim = title_sim(title, rec_titles, is_tv=is_tv)
            ry = rec.get("year")
            if year and ry:
                if ry == year:
                    y_score = 3
                elif abs(ry - year) == 1:
                    y_score = 2
                elif is_tv and year > ry:
                    y_score = 1
                else:
                    y_score = 0
            else:
                y_score = 0
            has_tmdb = 1 if rec.get("tmdb_id") else 0
            id_score = has_tmdb + int(bool(rec.get("imdb_id"))) + int(bool(rec.get("douban_id")))
            votes = (rec.get("tmdb_votes") or 0) + (rec.get("douban_votes") or 0)
            return (round(sim, 3), y_score, has_tmdb, id_score, votes)

        results.sort(key=_rank, reverse=True)
        return results[:limit]

    def is_negative_cached(self, cache_key: str) -> bool:
        if not self.enabled or not cache_key:
            return False
        conn = self._get_read_conn()
        row = conn.execute("SELECT expires_at FROM api_miss_cache WHERE cache_key=?", (cache_key,)).fetchone()
        hit = bool(row and row[0] > _now_iso())
        if hit:
            self.inc_stat("neg_hits")
        return hit

    def mark_negative_cache(self, cache_key: str, reason: str = "not_found", ttl_days: int = 3) -> None:
        if not self.writeback or not cache_key:
            return
        exp = (datetime.now(timezone.utc) + timedelta(days=ttl_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._write_lock:
            conn = self._get_write_conn()
            try:
                conn.execute("INSERT OR REPLACE INTO api_miss_cache VALUES (?,?,?)", (cache_key, reason, exp))
                conn.commit()
            except sqlite3.Error as exc:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                print(f"[警告] 写入负缓存失败 ({cache_key}): {exc}")

    def _ensure_journal_table(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS writeback_journal (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id              TEXT NOT NULL,
                override_key        TEXT NOT NULL,
                media_type          TEXT NOT NULL,
                tmdb_id             INTEGER,
                was_new_master      INTEGER NOT NULL DEFAULT 0,
                prev_master_json    TEXT,
                prev_override_json  TEXT,
                created_at          TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_wb_journal_run ON writeback_journal(run_id)")

    def _ensure_sink_tables(self, conn: sqlite3.Connection) -> None:
        conn.executescript(DDL_ALL_SHA1_AND_SINK)
        self._has_sha1_table = True
        self._has_file_names_table = True
        self._has_release_aliases_table = True
        self._has_live_aliases_table = True
        self._has_sink_journal_table = True

    def sink_organized_unit(
        self,
        unit_payload: dict[str, Any],
        run_id: str,
        *,
        source_bit: int = SRC_MASK_115 | SRC_MASK_TIDY,
        conflict_log_path: str = "",
    ) -> dict[str, int]:
        """
        单单元事务沉淀：在文件整理成功后，同步将视频 SHA-1、双文件名、派生发布别名、
        高置信活别名（media_release_aliases_live）及回滚账本（sink_journal）原子写入离线主库。
        """
        counts = {"sha1": 0, "file_names": 0, "rel_aliases": 0, "live_aliases": 0, "conflicts": 0}
        if not self.writeback:
            return counts
        smeta = unit_payload.get("sink_meta")
        videos = unit_payload.get("succeeded_videos") or []
        if not isinstance(smeta, dict) or not videos:
            return counts

        mtype = str(smeta.get("media_type") or "")
        tid = _pos_int(smeta.get("tmdb_id"))
        if mtype not in ("movie", "tv") or not tid:
            return counts

        title_best = str(smeta.get("title_best") or "").strip() or f"TMDB-{tid}"
        yr = _pos_int(smeta.get("year"))
        folder_name = str(smeta.get("folder_name") or "").strip() or title_best
        series_cat = str(smeta.get("series_category") or "").strip().upper() if mtype == "tv" else ""
        src_layer = str(smeta.get("source_layer") or "")
        score = float(smeta.get("score") or 0.0)
        has_anchor = bool(smeta.get("has_id_anchor", False))
        all_titles = [str(t) for t in (smeta.get("all_titles") or [title_best]) if t]
        dir_label = str(smeta.get("dir_label") or "").strip()
        parent_label = str(smeta.get("parent_label") or "").strip()
        ts = _now_iso()

        conflicts_to_log: list[dict[str, Any]] = []

        with self._write_lock:
            conn = self._get_write_conn()
            try:
                self._ensure_sink_tables(conn)

                def _log_j(tbl: str, pk_obj: dict[str, Any], op: str, prev_obj: Optional[dict[str, Any]] = None, delta: int = 0, w_ts: str = "") -> None:
                    if not run_id:
                        return
                    conn.execute(
                        """
                        INSERT INTO sink_journal (run_id, tbl, pk_json, op, prev_json, delta, written_updated_at, created_at)
                        VALUES (?,?,?,?,?,?,?,?)
                        """,
                        (
                            run_id,
                            tbl,
                            json.dumps(pk_obj, ensure_ascii=False, separators=(",", ":")),
                            op,
                            json.dumps(prev_obj, ensure_ascii=False, separators=(",", ":")) if prev_obj is not None else None,
                            int(delta),
                            w_ts,
                            ts,
                        ),
                    )

                newly_inserted_names: list[str] = []
                orig_names_for_live: list[str] = []

                for v in videos:
                    sha = str(v.get("sha1") or "").strip().upper()
                    fsize = int(v.get("size") or 0)
                    orig_fn = str(v.get("orig_name") or "").strip()
                    final_fn = str(v.get("final_name") or orig_fn).strip()
                    s_num = v.get("season_num")
                    e_num = v.get("ep_num")
                    qdir = str(v.get("quality_dir") or "").strip() if mtype == "tv" else ""
                    if len(sha) == 40 and final_fn:
                        prev_row = conn.execute("SELECT * FROM media_file_sha1 WHERE sha1=?", (sha,)).fetchone()
                        if prev_row is not None:
                            if prev_row["media_type"] != mtype or int(prev_row["tmdb_id"]) != tid:
                                # 同 SHA-1 指向不同作品：绝不静默覆盖，也不让其原名污染 live 别名表
                                counts["conflicts"] += 1
                                conflicts_to_log.append({
                                    "run_id": run_id,
                                    "ts": ts,
                                    "sha1": sha,
                                    "existing": {"media_type": prev_row["media_type"], "tmdb_id": prev_row["tmdb_id"], "title_best": prev_row["title_best"]},
                                    "incoming": {"media_type": mtype, "tmdb_id": tid, "title_best": title_best, "orig_name": orig_fn},
                                })
                                continue
                            _log_j("media_file_sha1", {"sha1": sha}, "update", dict(prev_row), delta=int(source_bit), w_ts=ts)
                        else:
                            _log_j("media_file_sha1", {"sha1": sha}, "insert", None, delta=int(source_bit), w_ts=ts)

                        conn.execute(
                            SQL_UPSERT_MEDIA_FILE_SHA1,
                            (
                                sha, mtype, tid, title_best, yr,
                                folder_name, series_cat, s_num, e_num,
                                qdir, final_fn, fsize, int(source_bit), ts,
                            ),
                        )
                        counts["sha1"] += 1
                        if orig_fn:
                            orig_names_for_live.append(orig_fn)

                        # 双文件名侧表：同时记整理前原名与整理后标准名
                        if fsize > 0:
                            for nm in dict.fromkeys(x for x in (orig_fn, final_fn) if x):
                                nm_low = nm.lower()
                                cur_n = conn.execute(
                                    "INSERT OR IGNORE INTO media_file_names (file_size, name_lower, sha1) VALUES (?,?,?)",
                                    (fsize, nm_low, sha),
                                )
                                if cur_n.rowcount == 1:
                                    counts["file_names"] += 1
                                    newly_inserted_names.append(nm)
                                    _log_j(
                                        "media_file_names",
                                        {"file_size": fsize, "name_lower": nm_low, "sha1": sha},
                                        "insert",
                                    )
                    elif orig_fn:
                        orig_names_for_live.append(orig_fn)

                # 派生表 media_release_aliases：仅按本轮新插入的文件名增量 +1，防重复计数
                if newly_inserted_names:
                    for nk, sample in derive_alias_keys(newly_inserted_names):
                        ex_ra = conn.execute(
                            "SELECT n_files FROM media_release_aliases WHERE norm_key=? AND media_type=? AND tmdb_id=?",
                            (nk, mtype, tid),
                        ).fetchone()
                        if ex_ra is not None:
                            conn.execute(
                                "UPDATE media_release_aliases SET n_files = n_files + 1 WHERE norm_key=? AND media_type=? AND tmdb_id=?",
                                (nk, mtype, tid),
                            )
                            _log_j(
                                "media_release_aliases",
                                {"norm_key": nk, "media_type": mtype, "tmdb_id": tid},
                                "incr",
                                delta=1,
                            )
                        else:
                            conn.execute(
                                "INSERT INTO media_release_aliases (norm_key, media_type, tmdb_id, sample_alias, n_files) VALUES (?,?,?,?,1)",
                                (nk, mtype, tid, sample),
                            )
                            _log_j(
                                "media_release_aliases",
                                {"norm_key": nk, "media_type": mtype, "tmdb_id": tid},
                                "insert",
                            )
                        counts["rel_aliases"] += 1

                # 权威活别名表 media_release_aliases_live（若本单元出现 SHA-1 跨作品冲突则不写活别名防污染）
                live_candidates: list[tuple[str, str, str]] = []  # (nk, sample, origin)
                if counts["conflicts"] == 0:
                    for nk, sample in derive_alias_keys(orig_names_for_live):
                        live_candidates.append((nk, sample, "file"))
                    dir_sources = [
                        d for d in (dir_label, parent_label)
                        if d and not INTERNAL_DIR_RE.match(d)
                    ]
                    for nk, sample in derive_alias_keys(dir_sources):
                        live_candidates.append((nk, sample, "dir"))

                seen_live_nk: set[str] = set()
                # 仅 L0_sha1 / L0_override / 显式 ID 锚点 / 无风险 L3 高分视作强证据（排除 L0_size 弱匹配）
                strong_evidence = bool(
                    has_anchor
                    or src_layer.startswith(("L0_sha1", "L0_override"))
                    or (src_layer.startswith("L3") and score >= 0.85)
                )
                for nk, sample, origin in live_candidates:
                    if nk in seen_live_nk:
                        continue
                    seen_live_nk.add(nk)
                    sim_ok = title_sim(sample, all_titles, is_tv=(mtype == "tv")) >= 0.80
                    # 目录名来源强制要求标题相似度 >= 0.80，防止通用文件夹名被标为 trust=1
                    want_trust = 1 if (sim_ok if origin == "dir" else (sim_ok or strong_evidence)) else 0

                    # 跨作品冲突检查：同一 (norm_key, media_type) 若已指向其他作品，双方均降级 trust=0
                    other_rows = conn.execute(
                        "SELECT * FROM media_release_aliases_live WHERE norm_key=? AND media_type=? AND tmdb_id!=?",
                        (nk, mtype, tid),
                    ).fetchall()
                    if other_rows:
                        want_trust = 0
                        for orow in other_rows:
                            if int(orow["trust"]) != 0:
                                _log_j(
                                    "media_release_aliases_live",
                                    {"norm_key": nk, "media_type": mtype, "tmdb_id": int(orow["tmdb_id"])},
                                    "update",
                                    dict(orow),
                                    w_ts=ts,
                                )
                                conn.execute(
                                    "UPDATE media_release_aliases_live SET trust=0, updated_at=? WHERE norm_key=? AND media_type=? AND tmdb_id=?",
                                    (ts, nk, mtype, int(orow["tmdb_id"])),
                                )

                    cur_lv = conn.execute(
                        "SELECT * FROM media_release_aliases_live WHERE norm_key=? AND media_type=? AND tmdb_id=?",
                        (nk, mtype, tid),
                    ).fetchone()
                    if cur_lv is not None:
                        _log_j(
                            "media_release_aliases_live",
                            {"norm_key": nk, "media_type": mtype, "tmdb_id": tid},
                            "update",
                            dict(cur_lv),
                            w_ts=ts,
                        )
                        new_trust = 0 if other_rows else max(int(cur_lv["trust"]), want_trust)
                        conn.execute(
                            """
                            UPDATE media_release_aliases_live
                            SET n_confirm = n_confirm + 1, trust=?, last_run_id=?, updated_at=?
                            WHERE norm_key=? AND media_type=? AND tmdb_id=?
                            """,
                            (new_trust, run_id, ts, nk, mtype, tid),
                        )
                    else:
                        conn.execute(
                            """
                            INSERT INTO media_release_aliases_live (
                                norm_key, media_type, tmdb_id, sample_alias, origin,
                                n_confirm, trust, first_run_id, last_run_id, updated_at
                            ) VALUES (?,?,?,?,?,1,?,?,?,?)
                            """,
                            (nk, mtype, tid, sample, origin, want_trust, run_id, run_id, ts),
                        )
                        _log_j(
                            "media_release_aliases_live",
                            {"norm_key": nk, "media_type": mtype, "tmdb_id": tid},
                            "insert",
                            w_ts=ts,
                        )
                        counts["live_aliases"] += 1

                conn.commit()
            except Exception as exc:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                print(f"[警告] 离线库四层沉淀失败 ({mtype}/tmdb-{tid}): {exc}")
                return counts

        self.inc_stat("sink_sha1", counts["sha1"])
        self.inc_stat("sink_file_names", counts["file_names"])
        self.inc_stat("sink_live_aliases", counts["live_aliases"])

        if conflicts_to_log and conflict_log_path:
            try:
                Path(conflict_log_path).parent.mkdir(parents=True, exist_ok=True)
                with open(conflict_log_path, "a", encoding="utf-8") as fp:
                    for c in conflicts_to_log:
                        fp.write(json.dumps(c, ensure_ascii=False) + "\n")
            except OSError:
                pass
        return counts

    def undo_sink(self, run_id: str) -> dict[str, int]:
        """按 run_id 倒序撤销 sink_journal 记录的全部四层沉淀（insert 删除、incr 减 delta、update 乐观校验恢复）。"""
        stats = {"reverted": 0, "deleted_new": 0, "decremented": 0, "skipped": 0}
        if not self.enabled or not run_id:
            return stats
        with self._write_lock:
            conn = self._get_write_conn()
            conn.executescript(DDL_SINK_TABLES)
            rows = conn.execute(
                "SELECT * FROM sink_journal WHERE run_id=? ORDER BY id DESC",
                (run_id,),
            ).fetchall()
            if not rows:
                return stats
            try:
                for row in rows:
                    tbl = row["tbl"]
                    pk = json.loads(row["pk_json"])
                    op = row["op"]
                    prev = json.loads(row["prev_json"]) if row["prev_json"] else None
                    delta = int(row["delta"] or 0)
                    w_ts = str(row["written_updated_at"] or "")

                    if tbl not in ("media_file_sha1", "media_file_names", "media_release_aliases", "media_release_aliases_live"):
                        stats["skipped"] += 1
                        continue

                    where_cols = list(pk.keys())
                    if not where_cols or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(c)) for c in where_cols):
                        stats["skipped"] += 1
                        continue
                    where_sql = " AND ".join(f"{c}=?" for c in where_cols)
                    where_vals = [pk[c] for c in where_cols]

                    if op == "insert":
                        if tbl == "media_file_sha1":
                            # 保护后续同步写入的 GD/115 数据：仅当 updated_at 未变且未合入其他来源位时才删行，否则仅清 TIDY 位
                            cur_r = conn.execute(
                                f"SELECT sources_mask, updated_at FROM {tbl} WHERE {where_sql}", where_vals
                            ).fetchone()
                            if not cur_r:
                                stats["skipped"] += 1
                            else:
                                cur_mask = int(cur_r[0] or 0)
                                cur_ts = str(cur_r[1] or "")
                                written_mask = int(delta or (SRC_MASK_115 | SRC_MASK_TIDY))
                                if (not w_ts or cur_ts == w_ts) and (cur_mask & ~written_mask) == 0:
                                    conn.execute(f"DELETE FROM {tbl} WHERE {where_sql}", where_vals)
                                    stats["deleted_new"] += 1
                                elif cur_mask & SRC_MASK_TIDY:
                                    conn.execute(
                                        f"UPDATE {tbl} SET sources_mask = sources_mask & ~? WHERE {where_sql}",
                                        [SRC_MASK_TIDY, *where_vals],
                                    )
                                    stats["reverted"] += 1
                                else:
                                    stats["skipped"] += 1
                        elif tbl == "media_release_aliases":
                            cur_r = conn.execute(f"SELECT n_files FROM {tbl} WHERE {where_sql}", where_vals).fetchone()
                            if not cur_r:
                                stats["skipped"] += 1
                            else:
                                new_cnt = int(cur_r[0]) - 1
                                if new_cnt <= 0:
                                    conn.execute(f"DELETE FROM {tbl} WHERE {where_sql}", where_vals)
                                    stats["deleted_new"] += 1
                                else:
                                    conn.execute(f"UPDATE {tbl} SET n_files=? WHERE {where_sql}", [new_cnt, *where_vals])
                                    stats["decremented"] += 1
                        elif tbl == "media_release_aliases_live":
                            cur_r = conn.execute(
                                f"SELECT n_confirm, last_run_id FROM {tbl} WHERE {where_sql}", where_vals
                            ).fetchone()
                            if not cur_r:
                                stats["skipped"] += 1
                            elif int(cur_r[0] or 0) <= 1 and str(cur_r[1] or "") == run_id:
                                conn.execute(f"DELETE FROM {tbl} WHERE {where_sql}", where_vals)
                                stats["deleted_new"] += 1
                            elif int(cur_r[0] or 0) > 1:
                                conn.execute(
                                    f"UPDATE {tbl} SET n_confirm = n_confirm - 1 WHERE {where_sql}", where_vals
                                )
                                stats["decremented"] += 1
                            else:
                                stats["skipped"] += 1
                        else:
                            cur = conn.execute(f"DELETE FROM {tbl} WHERE {where_sql}", where_vals)
                            if cur.rowcount > 0:
                                stats["deleted_new"] += 1
                            else:
                                stats["skipped"] += 1
                    elif op == "incr" and tbl == "media_release_aliases":
                        cur_r = conn.execute(f"SELECT n_files FROM {tbl} WHERE {where_sql}", where_vals).fetchone()
                        if not cur_r:
                            stats["skipped"] += 1
                        else:
                            new_cnt = int(cur_r[0]) - max(1, delta)
                            if new_cnt <= 0:
                                conn.execute(f"DELETE FROM {tbl} WHERE {where_sql}", where_vals)
                                stats["deleted_new"] += 1
                            else:
                                conn.execute(f"UPDATE {tbl} SET n_files=? WHERE {where_sql}", [new_cnt, *where_vals])
                                stats["decremented"] += 1
                    elif op == "update" and prev:
                        # 乐观校验：仅当当前行的 updated_at 仍是本轮写入的值时才恢复快照，防止冲掉后续轮次写入
                        cur_r = conn.execute(f"SELECT updated_at FROM {tbl} WHERE {where_sql}", where_vals).fetchone()
                        if cur_r and (not w_ts or str(cur_r[0] or "") == w_ts):
                            cols = [c for c in prev.keys() if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(c))]
                            if not cols:
                                stats["skipped"] += 1
                                continue
                            ph = ",".join("?" for _ in cols)
                            conn.execute(
                                f"INSERT OR REPLACE INTO {tbl} ({','.join(cols)}) VALUES ({ph})",
                                [prev[k] for k in cols],
                            )
                            stats["reverted"] += 1
                        else:
                            stats["skipped"] += 1
                    else:
                        stats["skipped"] += 1

                conn.execute("DELETE FROM sink_journal WHERE run_id=?", (run_id,))
                conn.commit()
            except Exception as exc:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                print(f"[错误] 撤销四层沉淀失败 (run_id={run_id}): {exc}")
                stats["error"] = str(exc)  # type: ignore[assignment]
        return stats

    def sink_result_file(self, result_json_path: str) -> dict[str, int]:
        """读取 115 执行产出的 result_115_<run_id>.json，将主库回写与四层沉淀补写进本地离线库。"""
        with open(result_json_path, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        run_id = str(data.get("run_id") or datetime.now().strftime("%Y%m%d_%H%M%S"))
        conflict_path = os.path.join(os.path.dirname(os.path.abspath(result_json_path)), f"sink_conflicts_{run_id}.jsonl")
        tot = {"units": 0, "master_wb": 0, "sha1": 0, "file_names": 0, "live_aliases": 0, "conflicts": 0}
        for u in (data.get("units") or []):
            tot["units"] += 1
            wb = u.get("pending_writeback")
            if isinstance(wb, dict):
                if self.upsert_live_record(**wb, run_id=run_id) is not None:
                    tot["master_wb"] += 1
            sc = self.sink_organized_unit(u, run_id, conflict_log_path=conflict_path)
            tot["sha1"] += sc["sha1"]
            tot["file_names"] += sc["file_names"]
            tot["live_aliases"] += sc["live_aliases"]
            tot["conflicts"] += sc["conflicts"]
        return tot

    def undo_writeback(self, run_id: str) -> dict[str, int]:
        """按 run_id 同时撤销该轮对 live_api_overrides/media_master 以及四层沉淀表的全部变更。"""
        stats = {"reverted": 0, "deleted_new": 0, "skipped": 0, "sink_reverted": 0, "sink_deleted": 0, "sink_decremented": 0}
        if not self.enabled or not run_id:
            return stats
        with self._write_lock:
            conn = self._get_write_conn()
            self._ensure_journal_table(conn)
            rows = conn.execute(
                "SELECT * FROM writeback_journal WHERE run_id=? ORDER BY id DESC",
                (run_id,),
            ).fetchall()
            if rows:
                try:
                    for row in rows:
                        ov_key = row["override_key"]
                        mtype = row["media_type"]
                        tid = row["tmdb_id"]
                        prev_ov = json.loads(row["prev_override_json"]) if row["prev_override_json"] else None
                        prev_m = json.loads(row["prev_master_json"]) if row["prev_master_json"] else None

                        if prev_ov:
                            cols = [c for c in prev_ov.keys() if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(c))]
                            if cols:
                                ph = ",".join("?" for _ in cols)
                                conn.execute(
                                    f"INSERT OR REPLACE INTO live_api_overrides ({','.join(cols)}) VALUES ({ph})",
                                    [prev_ov[k] for k in cols],
                                )
                        else:
                            conn.execute("DELETE FROM live_api_overrides WHERE override_key=?", (ov_key,))

                        if row["was_new_master"] == 1 and tid:
                            mrow = conn.execute(
                                "SELECT media_uid FROM media_master WHERE media_type=? AND tmdb_id=? AND link_method='live_api'",
                                (mtype, tid),
                            ).fetchone()
                            if mrow:
                                uid = mrow[0]
                                conn.execute("DELETE FROM media_aliases_fts WHERE media_uid=?", (uid,))
                                conn.execute("DELETE FROM media_aliases WHERE media_uid=?", (uid,))
                                conn.execute("DELETE FROM media_id_map WHERE media_uid=?", (uid,))
                                conn.execute("DELETE FROM media_master WHERE media_uid=?", (uid,))
                                stats["deleted_new"] += 1
                        elif prev_m:
                            # 按 (media_type, tmdb_id) 或 imdb_id 重定位主表记录，防止 --rebuild-master 后 media_uid 漂移错改别的作品
                            target_uid = None
                            if tid:
                                r_loc = conn.execute(
                                    "SELECT media_uid FROM media_master WHERE media_type=? AND tmdb_id=? LIMIT 1",
                                    (mtype, tid),
                                ).fetchone()
                                if r_loc:
                                    target_uid = r_loc[0]
                            if target_uid is None and prev_m.get("imdb_id"):
                                r_loc = conn.execute(
                                    "SELECT media_uid FROM media_master WHERE media_type=? AND imdb_id=? LIMIT 1",
                                    (mtype, prev_m["imdb_id"]),
                                ).fetchone()
                                if r_loc:
                                    target_uid = r_loc[0]
                            if target_uid is not None:
                                conn.execute(
                                    """
                                    UPDATE media_master SET
                                        tmdb_id=?, imdb_id=?, douban_id=?, tvdb_id=?,
                                        title_tmdb_zh=?, title_douban_zh=?, title_en=?, title_original=?,
                                        title_best_zh=?, title_source=?, year=?, emby_folder_name=?,
                                        sources_mask=?, locked=?, updated_at=?
                                    WHERE media_uid=?
                                    """,
                                    (
                                        prev_m.get("tmdb_id"), prev_m.get("imdb_id"), prev_m.get("douban_id"), prev_m.get("tvdb_id"),
                                        prev_m.get("title_tmdb_zh"), prev_m.get("title_douban_zh"), prev_m.get("title_en"), prev_m.get("title_original"),
                                        prev_m.get("title_best_zh"), prev_m.get("title_source"), prev_m.get("year"), prev_m.get("emby_folder_name"),
                                        prev_m.get("sources_mask"), prev_m.get("locked"), prev_m.get("updated_at"), target_uid,
                                    ),
                                )
                                stats["reverted"] += 1
                            else:
                                stats["skipped"] += 1
                        else:
                            stats["skipped"] += 1

                    conn.execute("DELETE FROM writeback_journal WHERE run_id=?", (run_id,))
                    conn.commit()
                except Exception as exc:
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        pass
                    print(f"[错误] 撤销回写失败 (run_id={run_id}): {exc}")
                    stats["error"] = str(exc)  # type: ignore[assignment]

        sink_st = self.undo_sink(run_id)
        stats["sink_reverted"] = sink_st["reverted"]
        stats["sink_deleted"] = sink_st["deleted_new"]
        stats["sink_decremented"] = sink_st["decremented"]
        stats["skipped"] += sink_st["skipped"]
        if sink_st.get("error"):
            prev_e = str(stats.get("error") or "")
            stats["error"] = f"{prev_e}; {sink_st['error']}".strip("; ")  # type: ignore[assignment]
        return stats

    def upsert_live_record(
        self,
        media_type: str,
        tmdb_id: Optional[int] = None,
        imdb_id: Optional[str] = None,
        douban_id: Optional[int] = None,
        tvdb_id: Optional[int] = None,
        title_tmdb_zh: Optional[str] = None,
        title_douban_zh: Optional[str] = None,
        title_en: Optional[str] = None,
        title_original: Optional[str] = None,
        year: Optional[int] = None,
        overview_zh: Optional[str] = None,
        original_language: Optional[str] = None,
        countries: Optional[list[str]] = None,
        genres: Optional[list[str]] = None,
        languages: Optional[list[str]] = None,
        aliases: Optional[list[str]] = None,
        extra: Optional[dict[str, Any]] = None,
        locked: bool = False,
        season_no: int = 0,
        run_id: str = "",
    ) -> Optional[int]:
        """线程安全 Write-Through 回写：按 (media_type, tmdb_id) 防错覆盖，保护既有 locked 权威记录并记录回滚日志。"""
        if not self.writeback:
            return None
        tid = _pos_int(tmdb_id)
        did = _pos_int(douban_id)
        tvid = _pos_int(tvdb_id)
        iid = _clean_imdb(imdb_id)
        if not (tid or iid or did):
            return None

        extra = dict(extra or {})
        if original_language:
            extra.setdefault("original_language", original_language)
        if countries:
            extra.setdefault("countries", countries)
        if genres:
            extra.setdefault("genres", genres)
        if languages:
            extra.setdefault("languages", languages)

        with self._write_lock:
            conn = self._get_write_conn()
            try:
                return self._upsert_live_record_locked(
                    conn=conn, media_type=media_type, tid=tid, iid=iid, did=did, tvid=tvid,
                    title_tmdb_zh=title_tmdb_zh, title_douban_zh=title_douban_zh,
                    title_en=title_en, title_original=title_original, year=year,
                    overview_zh=overview_zh, original_language=original_language,
                    countries=countries, genres=genres, languages=languages,
                    aliases=aliases, extra=extra, locked=locked, season_no=season_no,
                    run_id=run_id,
                )
            except sqlite3.Error as exc:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                print(f"[警告] 回写离线主库失败 ({media_type}/tmdb-{tid}): {exc}")
                return None

    def _upsert_live_record_locked(
        self,
        conn: sqlite3.Connection,
        media_type: str,
        tid: Optional[int],
        iid: Optional[str],
        did: Optional[int],
        tvid: Optional[int],
        title_tmdb_zh: Optional[str],
        title_douban_zh: Optional[str],
        title_en: Optional[str],
        title_original: Optional[str],
        year: Optional[int],
        overview_zh: Optional[str],
        original_language: Optional[str],
        countries: Optional[list[str]],
        genres: Optional[list[str]],
        languages: Optional[list[str]],
        aliases: Optional[list[str]],
        extra: dict[str, Any],
        locked: bool,
        season_no: int,
        run_id: str = "",
    ) -> Optional[int]:
        existing = None
        # 严格按 (media_type, tmdb_id) 定位；仅当无 tmdb_id 时才按 imdb_id 定位，绝不用 douban_id 盲覆盖其他作品
        if tid is not None:
            row = conn.execute(
                "SELECT * FROM media_master WHERE media_type=? AND tmdb_id=?",
                (media_type, tid),
            ).fetchone()
            if row:
                existing = _row_to_dict(row)
        elif iid is not None:
            row = conn.execute(
                "SELECT * FROM media_master WHERE media_type=? AND imdb_id=?",
                (media_type, iid),
            ).fetchone()
            if row:
                existing = _row_to_dict(row)

        # 若已有非 live_api 锁定权威记录，仅补全空字段，绝不覆盖主标题/年份/主ID
        is_protected_locked = bool(
            existing and existing.get("locked") == 1 and existing.get("link_method") != "live_api"
        )

        ts = _now_iso()
        cand_tmdb_zh = title_tmdb_zh if (title_tmdb_zh and RE_CJK.search(title_tmdb_zh)) else None
        cand_db_zh = title_douban_zh if (title_douban_zh and RE_CJK.search(title_douban_zh)) else None

        if is_protected_locked and existing:
            t_tmdb_zh = existing.get("title_tmdb_zh") or cand_tmdb_zh
            t_db_zh = existing.get("title_douban_zh") or cand_db_zh
            t_en = existing.get("title_en") or title_en
            t_orig = existing.get("title_original") or title_original
            yr = existing.get("year") or year
        else:
            t_tmdb_zh = cand_tmdb_zh or (existing.get("title_tmdb_zh") if existing else None)
            t_db_zh = cand_db_zh or (existing.get("title_douban_zh") if existing else None)
            t_en = title_en or (existing.get("title_en") if existing else None)
            t_orig = title_original or (existing.get("title_original") if existing else None)
            yr = year or (existing.get("year") if existing else None)

        if t_tmdb_zh:
            t_best, t_src = t_tmdb_zh, "tmdb_zh"
        elif t_db_zh:
            t_best, t_src = t_db_zh, "douban_zh"
        elif t_en:
            t_best, t_src = t_en, "en"
        elif t_orig:
            t_best, t_src = t_orig, "original"
        else:
            t_best, t_src = f"LIVE-{tid or iid or did}", "fallback_id"

        if is_protected_locked and existing and existing.get("title_best_zh"):
            t_best = existing["title_best_zh"]
            t_src = existing.get("title_source") or t_src

        tid = tid or (existing.get("tmdb_id") if existing else None)
        did = did or (existing.get("douban_id") if existing else None)
        tvid = tvid or (existing.get("tvdb_id") if existing else None)
        iid = iid or (existing.get("imdb_id") if existing else None)

        # 避免违反唯一约束 uq_master_type_imdb / uq_master_douban，且防止劫持其他条目的外部 ID
        if existing:
            uid_cur = existing["media_uid"]
            if iid:
                clash = conn.execute(
                    "SELECT media_uid FROM media_master WHERE media_type=? AND imdb_id=? AND media_uid!=?",
                    (media_type, iid, uid_cur),
                ).fetchone()
                if clash:
                    iid = existing.get("imdb_id")
            if did:
                clash = conn.execute(
                    "SELECT media_uid FROM media_master WHERE douban_id=? AND media_uid!=?",
                    (did, uid_cur),
                ).fetchone()
                if clash:
                    did = existing.get("douban_id")
        else:
            if iid and conn.execute("SELECT 1 FROM media_master WHERE media_type=? AND imdb_id=?", (media_type, iid)).fetchone():
                iid = None
            if did and conn.execute("SELECT 1 FROM media_master WHERE douban_id=?", (did,)).fetchone():
                did = None

        orig_lang = original_language or (existing.get("original_language") if existing else None)
        c_list = countries or (existing.get("countries") if existing else None)
        g_list = genres or (existing.get("genres") if existing else None)
        l_list = languages or (existing.get("languages") if existing else None)

        safe_t = re.sub(r"\s+", " ", RE_WIN_BAD.sub(" ", t_best)).strip(" .") or "Untitled"
        folder = (
            f"{safe_t} ({yr}) {{tmdb-{tid}}}" if (yr and tid)
            else (f"{safe_t} {{tmdb-{tid}}}" if tid else (f"{safe_t} ({yr})" if yr else safe_t))
        )
        if is_protected_locked and existing and existing.get("emby_folder_name"):
            folder = existing["emby_folder_name"]

        final_locked = 1 if (locked or is_protected_locked or (existing and existing.get("locked") == 1)) else 0

        ov_key = f"{media_type}:tmdb:{tid}" if tid else (f"{media_type}:imdb:{iid}" if iid else f"{media_type}:douban:{did}")
        if run_id:
            self._ensure_journal_table(conn)
            prev_ov_row = conn.execute("SELECT * FROM live_api_overrides WHERE override_key=?", (ov_key,)).fetchone()
            prev_ov_json = json.dumps(dict(prev_ov_row), ensure_ascii=False) if prev_ov_row else None
            prev_m_snap = None
            if existing:
                prev_m_snap = {
                    k: existing.get(k)
                    for k in (
                        "media_uid", "tmdb_id", "imdb_id", "douban_id", "tvdb_id",
                        "title_tmdb_zh", "title_douban_zh", "title_en", "title_original",
                        "title_best_zh", "title_source", "year", "emby_folder_name",
                        "sources_mask", "locked", "updated_at",
                    )
                }
            conn.execute(
                """
                INSERT INTO writeback_journal (
                    run_id, override_key, media_type, tmdb_id,
                    was_new_master, prev_master_json, prev_override_json, created_at
                ) VALUES (?,?,?,?,?,?,?,?)
                """,
                (
                    run_id, ov_key, media_type, tid,
                    0 if existing else 1,
                    json.dumps(prev_m_snap, ensure_ascii=False) if prev_m_snap else None,
                    prev_ov_json, ts,
                ),
            )
        conn.execute(
            """
            INSERT OR REPLACE INTO live_api_overrides (
                override_key, media_type, tmdb_id, imdb_id, douban_id, tvdb_id,
                title_tmdb_zh, title_douban_zh, title_en, title_original, year,
                overview_zh, aliases_json, extra_json, locked, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                ov_key, media_type, tid, iid, did, tvid,
                t_tmdb_zh, t_db_zh, t_en, t_orig, yr,
                overview_zh,
                json.dumps([a for a in (aliases or []) if _is_safe_alias(a)], ensure_ascii=False),
                json.dumps(extra, ensure_ascii=False),
                final_locked, ts,
            ),
        )

        c_json = json.dumps(c_list, ensure_ascii=False) if c_list else None
        g_json = json.dumps(g_list, ensure_ascii=False) if g_list else None
        l_json = json.dumps(l_list, ensure_ascii=False) if l_list else None

        if existing:
            uid = existing["media_uid"]
            new_mask = (existing.get("sources_mask") or 0) | 32
            conn.execute(
                """
                UPDATE media_master SET
                    tmdb_id=?, imdb_id=?, douban_id=?, tvdb_id=?,
                    title_tmdb_zh=?, title_douban_zh=?, title_en=?, title_original=?,
                    title_best_zh=?, title_source=?, year=?, emby_folder_name=?,
                    original_language=COALESCE(?, original_language),
                    countries_json=COALESCE(?, countries_json),
                    genres_json=COALESCE(?, genres_json),
                    languages_json=COALESCE(?, languages_json),
                    overview_zh=COALESCE(?, overview_zh),
                    poster_tmdb=COALESCE(?, poster_tmdb),
                    backdrop_tmdb=COALESCE(?, backdrop_tmdb),
                    sources_mask=?, locked=?, updated_at=?
                WHERE media_uid=?
                """,
                (
                    tid, iid, did, tvid,
                    t_tmdb_zh, t_db_zh, t_en, t_orig,
                    t_best, t_src, yr, folder,
                    orig_lang, c_json, g_json, l_json,
                    overview_zh, extra.get("poster_tmdb"), extra.get("backdrop_tmdb"),
                    new_mask, final_locked, ts, uid,
                ),
            )
        else:
            cur = conn.execute(
                """
                INSERT INTO media_master (
                    media_type, tmdb_id, imdb_id, douban_id, tvdb_id,
                    title_tmdb_zh, title_douban_zh, title_en, title_original,
                    title_best_zh, title_source, year, emby_folder_name,
                    release_date, runtime, original_language,
                    countries_json, genres_json, languages_json, overview_zh,
                    number_of_seasons, number_of_episodes,
                    tmdb_rating, tmdb_votes, douban_rating, douban_votes,
                    poster_tmdb, backdrop_tmdb, poster_douban,
                    sources_mask, link_confidence, link_method, locked, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    media_type, tid, iid, did, tvid,
                    t_tmdb_zh, t_db_zh, t_en, t_orig,
                    t_best, t_src, yr, folder,
                    extra.get("release_date"), extra.get("runtime"), orig_lang,
                    c_json, g_json, l_json, overview_zh,
                    extra.get("number_of_seasons"), extra.get("number_of_episodes"),
                    extra.get("tmdb_rating"), extra.get("tmdb_votes"),
                    extra.get("douban_rating"), extra.get("douban_votes"),
                    extra.get("poster_tmdb"), extra.get("backdrop_tmdb"), extra.get("poster_douban"),
                    32, 100 if locked else 90, "live_api", final_locked, ts,
                ),
            )
            uid = cur.lastrowid

        for id_type, val in (("tmdb", tid), ("imdb", iid), ("douban", did), ("tvdb", tvid)):
            if val:
                s_no = int(season_no) if (id_type == "douban" and season_no and season_no > 0) else 0
                if self._id_map_has_season:
                    conn.execute(
                        "INSERT OR IGNORE INTO media_id_map VALUES (?,?,?,?,?,1,100,'live_api')",
                        (id_type, str(val), media_type, uid, s_no),
                    )
                else:
                    conn.execute(
                        "INSERT OR IGNORE INTO media_id_map VALUES (?,?,?,?,1,100,'live_api')",
                        (id_type, str(val), media_type, uid),
                    )

        cand_aliases = [(t_tmdb_zh, "tmdb_zh"), (t_db_zh, "douban_zh"), (t_en, "en"), (t_orig, "original")]
        for a in (aliases or []):
            cand_aliases.append((a, "aka"))
        existing_nks = {
            r[0] for r in conn.execute("SELECT norm_key FROM media_aliases WHERE media_uid=?", (uid,))
        }
        for txt, atype in cand_aliases:
            if not _is_safe_alias(txt):
                continue
            nk = _norm_key(txt)
            if nk and nk not in existing_nks:
                existing_nks.add(nk)
                conn.execute(
                    "INSERT INTO media_aliases (media_uid, media_type, year, alias, norm_key, alias_type) VALUES (?,?,?,?,?,?)",
                    (uid, media_type, yr, txt, nk, atype),
                )
                conn.execute(
                    "INSERT INTO media_aliases_fts (alias, norm_key, media_uid, media_type, year) VALUES (?,?,?,?,?)",
                    (txt, nk, uid, media_type, yr or 0),
                )
        conn.commit()
        self.inc_stat("writebacks")
        return uid
