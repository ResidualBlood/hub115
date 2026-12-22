# -*- coding: utf-8 -*-
"""
离线元数据源客户端（Schema v2.0 公共库 + 可选指纹包 + 本机叠加层，同时只读兼容 v1.x 遗留单文件库）。

架构特性：
  - v2 模式：
      * ctmdb.sqlite（公共只读元数据）与 ctmdb_fp.sqlite（可选公共只读指纹包）均以 mode=ro&immutable=1 打开
      * ctmdb_local.sqlite（本机叠加层，journal_mode=DELETE 兼容 SMB）通过 ATTACH 挂载；所有查询遵循「本机层优先于公共层」
      * 所有实时沉淀、人工修正、负缓存与撤销日志均只写入 ctmdb_local.sqlite（永不改写公共库）
      * 支持 SMB 只读端（local_readonly=True + outbox_dir）：零直写本机库，原子投递 JSONL 事件至 outbox/
  - v1 兼容模式（D4A 过渡期）：
      * 自动识别旧版 emby_meta.sqlite 并强制以只读模式加载（writeback=False），提示转换为 v2
  - 每线程独立只读连接（threading.local）+ 单写连接全局互斥锁 + PRAGMA trusted_schema=OFF 安全防御
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from .metadb_schema_v2 import (
    EMPTY_FILE_SHA1,
    LOCAL_OVERLAY_DDL,
    LOCAL_OVERLAY_FTS_DDL,
    ROLE_LOCAL_OVERLAY,
    SCHEMA_VERSION_V2,
    VALID_SERIES_CATS,
    derive_quality_dir,
    extract_quality_fields,
    iso_to_date,
    path_to_sqlite_uri,
    resolve_metadb_layout,
    sanitize_single_segment,
)
from .parser import INTERNAL_DIR_RE, build_queries, safe_name, strip_season_title, title_sim
from .release_alias import derive_alias_keys
from .sha1_schema import SQL_UPSERT_LOCAL_FP, SRC_MASK_115, SRC_MASK_TIDY
from .textnorm import RE_CJK, RE_HANGUL, RE_KANA, db_norm_key, norm

RE_WIN_BAD = re.compile(r'[\\/:*?"<>|]')

# 发布别名键映射到 >= 该数量的不同作品时视为泛化键，不参与候选召回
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


def _is_safe_alias(txt: Optional[str]) -> bool:
    if not txt or len(txt) > 200:
        return False
    nk = norm(txt)
    if not nk:
        return False
    if RE_CJK.search(nk) or RE_KANA.search(nk) or RE_HANGUL.search(nk):
        return len(nk) >= 2
    return len(nk) >= 3


def _build_folder_name_inline(title_best: str, year: Optional[int], tmdb_id: int, is_tv: bool) -> str:
    clean_t = strip_season_title(title_best) if is_tv else title_best
    clean_t = (clean_t or title_best or f"TMDB-{tmdb_id}").strip()
    raw = f"{clean_t} ({year}) {{tmdb-{tmdb_id}}}" if year else f"{clean_t} {{tmdb-{tmdb_id}}}"
    return safe_name(raw)


def _path_to_uri(path: str) -> str:
    return path_to_sqlite_uri(path)


def _emit_outbox_events(outbox_dir: str, events: list[dict[str, Any]]) -> bool:
    """纯标准库原子写 outbox/*.jsonl（SMB 跨机安全，免外部依赖）。"""
    if not outbox_dir or not events:
        return False
    ob = Path(outbox_dir)
    ob.mkdir(parents=True, exist_ok=True)
    host = socket.gethostname()[:32] or "client"
    safe_host = "".join(c if (c.isalnum() or c in "-_") else "_" for c in host)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    fname = f"{ts}_{safe_host}_{os.getpid()}_{uuid.uuid4().hex[:6]}.jsonl"
    tmp = ob / (fname + ".tmp")
    dst = ob / fname
    lines: list[str] = []
    for ev in events:
        rec = dict(ev)
        rec.setdefault("schema_version", SCHEMA_VERSION_V2)
        rec.setdefault("host", host)
        rec.setdefault("created_at", _now_iso())
        if not rec.get("event_id"):
            raw = json.dumps(
                {"kind": rec.get("kind"), "payload": rec.get("payload")},
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            h = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
            rec["event_id"] = f"{rec.get('kind')}:{h}:{uuid.uuid4().hex[:8]}"
        lines.append(json.dumps(rec, ensure_ascii=False, separators=(",", ":")))
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fp:
            fp.write("\n".join(lines) + "\n")
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp, dst)
        return True
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


class MetaStore:
    """线程安全的离线元数据客户端（支持 v2 公共元数据包 + 可选指纹包 + 本机叠加层 / Outbox，以及 v1 只读兼容）。"""

    def __init__(
        self,
        db_path: str = "",
        writeback: bool = True,
        trust_live_aliases: bool = True,
        cache_size_kb: int = 65536,
        *,
        fp_db_path: str = "",
        local_db_path: str = "",
        outbox_dir: str = "",
        local_readonly: bool = False,
    ):
        self.db_path = db_path or ""
        self._cache_size_kb = max(4096, int(cache_size_kb or 65536))
        self.trust_live_aliases = bool(trust_live_aliases)
        self._local = threading.local()
        self._write_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._write_conn: Optional[sqlite3.Connection] = None
        self._all_read_conns: list[sqlite3.Connection] = []
        self._conn_list_lock = threading.Lock()

        layout = resolve_metadb_layout(
            self.db_path,
            fp_db_path=fp_db_path,
            local_db_path=local_db_path,
            outbox_dir=outbox_dir,
            local_readonly=local_readonly,
        )
        self.layout = layout
        self.schema_version = layout.schema_family  # "v2" | "v1" | "none"
        self.meta_path = layout.meta_path
        self.fp_path = layout.fp_path
        self.local_path = layout.local_path
        self.outbox_dir = layout.outbox_dir
        self._local_readonly = bool(layout.local_readonly)
        self._immutable = False
        self.write_mode = "ro"  # "local" | "outbox" | "ro" | "ro_v1_legacy"

        # 能力探针标记
        self._has_public_meta = False
        self._has_public_fts = False
        self._has_public_rel_aliases = False
        self._has_public_fp = False
        self._has_public_file_names = False
        self._has_local = False
        self._has_local_fts = False
        self._has_local_layout = False
        # v1 遗留探针标记
        self._id_map_has_season = False
        self._has_sha1_table = False
        self._has_file_names_table = False
        self._has_release_aliases_table = False
        self._has_live_aliases_table = False
        self._has_sink_journal_table = False
        self._has_raw_emby_gd = False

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

        if self.schema_version == "v1":
            self.enabled = bool(self.meta_path and os.path.isfile(self.meta_path))
            self._immutable = True
            self.writeback = False
            self.write_mode = "ro_v1_legacy"
            if self.enabled:
                self._ensure_schema_compatible()
        elif self.schema_version == "v2":
            # 判断本机层是否可直写或走 outbox
            can_direct_write = False
            if self.local_path and not self._local_readonly:
                lp = Path(self.local_path)
                if lp.is_file():
                    can_direct_write = os.access(str(lp), os.W_OK) and os.access(str(lp.parent), os.W_OK)
                elif lp.parent.is_dir():
                    can_direct_write = os.access(str(lp.parent), os.W_OK)

            can_outbox = False
            if self.outbox_dir:
                obp = Path(self.outbox_dir)
                if obp.is_dir():
                    can_outbox = os.access(str(obp), os.W_OK)
                elif obp.parent.is_dir():
                    can_outbox = os.access(str(obp.parent), os.W_OK)

            if writeback and can_direct_write:
                self.writeback = True
                self.write_mode = "local"
                self._init_local_overlay_if_needed()
            elif writeback and can_outbox:
                self.writeback = True
                self.write_mode = "outbox"
            else:
                self.writeback = False
                self.write_mode = "ro"

            self.enabled = bool(
                (self.meta_path and os.path.isfile(self.meta_path))
                or (self.fp_path and os.path.isfile(self.fp_path))
                or (self.local_path and os.path.isfile(self.local_path))
            )
            if self.enabled:
                self._ensure_schema_compatible()
        else:
            self.enabled = False
            self.writeback = False

    def inc_stat(self, key: str, delta: int = 1) -> None:
        with self._stats_lock:
            self.stats[key] = self.stats.get(key, 0) + delta

    @staticmethod
    def _harden_conn(conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA trusted_schema=OFF;")
        if hasattr(conn, "setconfig") and hasattr(sqlite3, "SQLITE_DBCONFIG_DEFENSIVE"):
            try:
                conn.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
            except Exception:
                pass

    @staticmethod
    def _check_no_bad_objects(conn: sqlite3.Connection, db_alias: str = "main") -> set[str]:
        objs = conn.execute(f"SELECT type, name FROM {db_alias}.sqlite_master").fetchall()
        bad = [f"{r[0]}:{r[1]}" for r in objs if r[0] in ("trigger", "view")]
        if bad:
            raise RuntimeError(f"安全拦截：离线元数据库 ({db_alias}) 包含非法触发器或视图 ({bad[:3]})")
        return {str(r[1]) for r in objs if r[0] == "table"}

    def _init_local_overlay_if_needed(self) -> None:
        if not self.local_path:
            return
        lp = Path(self.local_path)
        lp.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(lp), timeout=30)
        try:
            self._harden_conn(conn)
            conn.execute("PRAGMA journal_mode=DELETE;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=30000;")
            conn.executescript(LOCAL_OVERLAY_DDL)
            try:
                conn.executescript(LOCAL_OVERLAY_FTS_DDL)
            except sqlite3.Error:
                pass
            ts = _now_iso()
            conn.execute(
                "INSERT OR IGNORE INTO local_info (key, value, updated_at) VALUES ('schema_version', ?, ?)",
                (SCHEMA_VERSION_V2, ts),
            )
            conn.execute(
                "INSERT OR IGNORE INTO local_info (key, value, updated_at) VALUES ('dataset_role', ?, ?)",
                (ROLE_LOCAL_OVERLAY, ts),
            )
            conn.execute(
                "INSERT OR IGNORE INTO local_info (key, value, updated_at) VALUES ('created_at', ?, ?)",
                (ts, ts),
            )
            conn.commit()
        finally:
            conn.close()

    def _ensure_schema_compatible(self) -> None:
        conn = self._get_read_conn()
        if self.schema_version == "v1":
            tables = self._check_no_bad_objects(conn, "main")
            cols = {r[1] for r in conn.execute("PRAGMA table_info(media_id_map)")}
            self._id_map_has_season = "season_no" in cols
            self._has_sha1_table = "media_file_sha1" in tables
            self._has_file_names_table = "media_file_names" in tables
            self._has_release_aliases_table = "media_release_aliases" in tables
            self._has_live_aliases_table = "media_release_aliases_live" in tables
            self._has_sink_journal_table = "sink_journal" in tables
            self._has_raw_emby_gd = "raw_emby_gd" in tables
            return

        # v2 探针
        attached = {str(r[1]) for r in conn.execute("PRAGMA database_list").fetchall()}
        if self.meta_path and os.path.isfile(self.meta_path):
            m_tables = self._check_no_bad_objects(conn, "main")
            self._has_public_meta = "media_master" in m_tables
            self._has_public_fts = "media_aliases_fts" in m_tables
            self._has_public_rel_aliases = "media_release_aliases" in m_tables
            self._has_release_aliases_table = self._has_public_rel_aliases
        if "fp" in attached:
            fp_tables = self._check_no_bad_objects(conn, "fp")
            self._has_public_fp = "file_fingerprint" in fp_tables
            self._has_public_file_names = "file_name_index" in fp_tables
        if "loc" in attached:
            l_tables = self._check_no_bad_objects(conn, "loc")
            self._has_local = "local_overrides" in l_tables or "local_fingerprint" in l_tables
            self._has_local_fts = "local_aliases_fts" in l_tables
            self._has_local_layout = "local_layout_overrides" in l_tables
            self._has_live_aliases_table = "local_release_aliases" in l_tables
            self._has_sink_journal_table = "sink_journal" in l_tables
        self._has_sha1_table = self._has_public_fp or self._has_local
        self._has_file_names_table = self._has_public_file_names or self._has_local

    def _get_read_conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            return conn

        if self.schema_version == "v1":
            base_uri = _path_to_uri(self.meta_path)
            conn = sqlite3.connect(base_uri + "?mode=ro&immutable=1", uri=True, timeout=30)
            self._harden_conn(conn)
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA cache_size=-{self._cache_size_kb};")
            self._local.conn = conn
            with self._conn_list_lock:
                self._all_read_conns.append(conn)
            return conn

        # v2 连接：公共元数据库始终 immutable 只读，缺省时以 file::memory: (uri=True) 为 main 以确保 ATTACH 支持 URI 参数
        if self.meta_path and os.path.isfile(self.meta_path):
            conn = sqlite3.connect(_path_to_uri(self.meta_path) + "?mode=ro&immutable=1", uri=True, timeout=30)
        else:
            conn = sqlite3.connect("file::memory:", uri=True, timeout=30)
        self._harden_conn(conn)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA cache_size=-{self._cache_size_kb};")

        if self.fp_path and os.path.isfile(self.fp_path):
            conn.execute("ATTACH DATABASE ? AS fp", (_path_to_uri(self.fp_path) + "?mode=ro&immutable=1",))

        if self.local_path and os.path.isfile(self.local_path):
            loc_uri = _path_to_uri(self.local_path)
            try:
                conn.execute("ATTACH DATABASE ? AS loc", (loc_uri + "?mode=ro",))
                conn.execute("SELECT 1 FROM loc.sqlite_master LIMIT 1").fetchone()
            except sqlite3.OperationalError:
                try:
                    conn.execute("DETACH DATABASE loc")
                except sqlite3.Error:
                    pass
                conn.execute("ATTACH DATABASE ? AS loc", (loc_uri + "?mode=ro&immutable=1",))

        self._local.conn = conn
        with self._conn_list_lock:
            self._all_read_conns.append(conn)
        return conn

    def _get_write_conn(self) -> sqlite3.Connection:
        if self.schema_version != "v2" or self.write_mode != "local" or not self.local_path:
            raise RuntimeError("当前离线库为只读或 Outbox 模式，不可直接写入 SQLite")
        if self._write_conn is None:
            conn = sqlite3.connect(self.local_path, timeout=60, check_same_thread=False)
            self._harden_conn(conn)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=DELETE;")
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

    # ------------------------------------------------------------------
    # 内部读取辅助
    # ------------------------------------------------------------------
    def _local_override_to_dict(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        d = _row_to_dict(row)
        ov_key = str(d.get("override_key") or "")
        extra: dict[str, Any] = {}
        raw_ex = d.pop("extra_json", None)
        if raw_ex:
            try:
                extra = json.loads(raw_ex) or {}
            except Exception:
                extra = {}
        # 补齐 extra 中的可选统计字段
        for ek in (
            "release_date", "runtime", "number_of_seasons", "number_of_episodes",
            "tmdb_rating", "tmdb_votes", "douban_rating", "douban_votes",
            "poster_tmdb", "backdrop_tmdb", "poster_douban",
        ):
            if ek in extra and d.get(ek) is None:
                d[ek] = extra[ek]
        if not d.get("original_language") and extra.get("original_language"):
            d["original_language"] = extra["original_language"]
        for lk in ("countries", "genres", "languages"):
            if not d.get(lk) and extra.get(lk):
                d[lk] = list(extra[lk])
        aliases: list[str] = []
        raw_al = d.pop("aliases_json", None)
        if raw_al:
            try:
                aliases.extend(str(x) for x in (json.loads(raw_al) or []) if x)
            except Exception:
                pass
        if self._has_local:
            try:
                for ar in conn.execute("SELECT alias FROM loc.local_aliases WHERE override_key=?", (ov_key,)):
                    if ar[0] and ar[0] not in aliases:
                        aliases.append(ar[0])
            except sqlite3.Error:
                pass
        d["aliases"] = aliases
        if not d.get("title_best_zh"):
            d["title_best_zh"] = (
                d.get("title_tmdb_zh") or d.get("title_douban_zh")
                or d.get("title_en") or d.get("title_original") or ov_key
            )
        d["cat_hint"] = str(d.get("series_category") or "").strip().upper()
        d["_matched_source"] = "local_override"
        d.setdefault("media_uid", -abs(int(d.get("tmdb_id") or hash(ov_key) & 0x7FFFFFFF)))
        return d

    def _merge_local_over_public(self, local_rec: dict[str, Any], pub_rec: Optional[dict[str, Any]]) -> dict[str, Any]:
        if not pub_rec:
            return local_rec
        merged = dict(pub_rec)
        # 本机层字段优先覆盖（仅非空覆盖，保留公共层评分/票数/完整别名）
        for k, v in local_rec.items():
            if k == "aliases":
                cur = list(merged.get("aliases") or [])
                for a in (v or []):
                    if a and a not in cur:
                        cur.append(a)
                merged["aliases"] = cur
            elif k in ("countries", "genres", "languages"):
                if v:
                    merged[k] = v
            elif v not in (None, ""):
                merged[k] = v
        merged["cat_hint"] = str(merged.get("series_category") or merged.get("cat_hint") or "").strip().upper()
        merged["_matched_source"] = "local_override"
        return merged

    def _get_layout_override(
        self,
        conn: sqlite3.Connection,
        media_type: str,
        tmdb_id: int,
        sha1: str = "",
    ) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.schema_version != "v2" or not self._has_local_layout:
            return out
        try:
            wrow = conn.execute(
                "SELECT series_category, title_override, year_override FROM loc.local_layout_overrides "
                "WHERE override_id=? LIMIT 1",
                (f"work:{media_type}:{tmdb_id}",),
            ).fetchone()
            if wrow:
                if wrow[0]:
                    out["series_category"] = str(wrow[0]).strip().upper()
                if wrow[1]:
                    out["title_override"] = str(wrow[1]).strip()
                if wrow[2] is not None:
                    out["year_override"] = int(wrow[2])
            if sha1:
                srow = conn.execute(
                    "SELECT quality_tag FROM loc.local_layout_overrides WHERE override_id=? LIMIT 1",
                    (f"sha1:{sha1}",),
                ).fetchone()
                if srow and srow[0]:
                    out["quality_tag"] = str(srow[0]).strip().lower()
        except sqlite3.Error:
            pass
        return out

    def _fetch_by_uid(self, uid: int) -> Optional[dict[str, Any]]:
        conn = self._get_read_conn()
        row = conn.execute("SELECT * FROM media_master WHERE media_uid=?", (uid,)).fetchone()
        if not row:
            return None
        rec = _row_to_dict(row)
        aliases = [r[0] for r in conn.execute("SELECT alias FROM media_aliases WHERE media_uid=?", (uid,))]
        rec["aliases"] = aliases
        if self.schema_version == "v2":
            sc = str(rec.get("series_category") or "").strip().upper()
            if rec.get("media_type") == "tv" and rec.get("tmdb_id"):
                lov = self._get_layout_override(conn, "tv", int(rec["tmdb_id"]))
                if lov.get("series_category") in VALID_SERIES_CATS:
                    sc = lov["series_category"]
                    rec["series_category"] = sc
            if sc in VALID_SERIES_CATS:
                rec["cat_hint"] = sc
        elif (
            self._has_raw_emby_gd
            and rec.get("media_type") == "tv"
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

    def _enrich_fp_row(self, conn: sqlite3.Connection, row_d: dict[str, Any], fp_layer: str) -> dict[str, Any]:
        """将 v2 file_fingerprint/local_fingerprint 行标准化为上游通用字典，并按需现算 folder_name / quality_dir。"""
        rec = dict(row_d)
        rec["fp_layer"] = fp_layer
        mt = str(rec.get("media_type") or "")
        tid = _pos_int(rec.get("tmdb_id"))
        sha = str(rec.get("sha1") or "").upper()
        rel_name = str(rec.get("release_name") or rec.get("std_filename") or "")

        rec["std_filename"] = rel_name
        rec["release_name"] = rel_name
        if "season" in rec and "season_num" not in rec:
            rec["season_num"] = rec["season"]
        elif "season_num" in rec and "season" not in rec:
            rec["season"] = rec["season_num"]
        if "episode" in rec and "ep_num" not in rec:
            rec["ep_num"] = rec["episode"]
        elif "ep_num" in rec and "episode" not in rec:
            rec["episode"] = rec["ep_num"]

        if self.schema_version == "v1":
            rec.setdefault("n_confirm", 1)
            return rec

        # v2 运行时现算 title_best / year / series_category / folder_name / quality_dir
        mrec = self.get_by_tmdb(tid, mt) if (tid and mt in ("movie", "tv")) else None
        title_best = (
            (mrec.get("title_best_zh") if mrec else None)
            or rec.get("title_best")
            or (f"TMDB-{tid}" if tid else "")
        )
        yr = (mrec.get("year") if (mrec and mrec.get("year") is not None) else rec.get("year"))
        scat = str(rec.get("series_category") or "").strip().upper()
        if mt == "tv" and scat not in VALID_SERIES_CATS and mrec:
            scat = str(mrec.get("series_category") or mrec.get("cat_hint") or "").strip().upper()

        lov = self._get_layout_override(conn, mt, tid, sha) if (tid and mt in ("movie", "tv")) else {}
        if lov.get("series_category") in VALID_SERIES_CATS:
            scat = lov["series_category"]
        eff_title = lov.get("title_override") or title_best
        eff_yr = lov.get("year_override") if lov.get("year_override") is not None else yr

        rec["title_best"] = str(title_best or "")
        rec["year"] = eff_yr
        rec["series_category"] = scat if mt == "tv" else ""
        if tid and mt in ("movie", "tv"):
            rec["folder_name"] = _build_folder_name_inline(str(eff_title), eff_yr, tid, is_tv=(mt == "tv"))
        else:
            rec["folder_name"] = sanitize_single_segment(str(eff_title))

        qdir = lov.get("quality_tag") or ""
        if not qdir and mt == "tv":
            qdir = derive_quality_dir(
                str(rec.get("resolution") or ""),
                str(rec.get("hdr") or ""),
                int(rec.get("dv") or 0),
                rel_name,
            )
        rec["quality_dir"] = qdir
        return rec

    # ------------------------------------------------------------------
    # 公共查询 API（本机层始终优先于公共层）
    # ------------------------------------------------------------------
    def get_by_id(
        self, id_type: str, id_value: Any, media_type: Optional[str] = None
    ) -> Optional[dict[str, Any]]:
        if not self.enabled or id_value in (None, ""):
            return None
        if id_type == "imdb":
            val: Any = _clean_imdb(id_value)
        else:
            pv = _pos_int(id_value)
            val = str(pv) if pv else None
        if not val:
            return None

        conn = self._get_read_conn()

        # v2 本机叠加层优先查询
        local_rec: Optional[dict[str, Any]] = None
        if self.schema_version == "v2" and self._has_local:
            col_map = {"tmdb": "tmdb_id", "imdb": "imdb_id", "douban": "douban_id", "tvdb": "tvdb_id"}
            lcol = col_map.get(id_type)
            if lcol:
                qval: Any = val if id_type == "imdb" else int(val)
                try:
                    if media_type:
                        lrow = conn.execute(
                            f"SELECT * FROM loc.local_overrides WHERE {lcol}=? AND media_type=? "
                            "ORDER BY locked DESC, updated_at DESC LIMIT 1",
                            (qval, media_type),
                        ).fetchone()
                    else:
                        lrow = conn.execute(
                            f"SELECT * FROM loc.local_overrides WHERE {lcol}=? "
                            "ORDER BY locked DESC, updated_at DESC LIMIT 1",
                            (qval,),
                        ).fetchone()
                    if lrow:
                        local_rec = self._local_override_to_dict(conn, lrow)
                except sqlite3.Error:
                    local_rec = None

        pub_rec: Optional[dict[str, Any]] = None
        if self.schema_version == "v1" or self._has_public_meta:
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
            if row:
                pub_rec = self._fetch_by_uid(row["media_uid"])
                if pub_rec:
                    pub_rec["_matched_source"] = row["source"]

        if local_rec is not None:
            if pub_rec is None and self._has_public_meta and local_rec.get("tmdb_id"):
                prow = conn.execute(
                    "SELECT media_uid FROM media_master WHERE media_type=? AND tmdb_id=? LIMIT 1",
                    (local_rec["media_type"], int(local_rec["tmdb_id"])),
                ).fetchone()
                if prow:
                    pub_rec = self._fetch_by_uid(prow[0])
            return self._merge_local_over_public(local_rec, pub_rec)
        return pub_rec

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
        conn = self._get_read_conn()
        try:
            if self.schema_version == "v1":
                row = conn.execute("SELECT COUNT(*) FROM media_file_sha1").fetchone()
                return int(row[0]) if row else 0
            total = 0
            if self._has_public_fp:
                r1 = conn.execute("SELECT COUNT(*) FROM fp.file_fingerprint").fetchone()
                total += int(r1[0]) if r1 else 0
            if self._has_local:
                r2 = conn.execute("SELECT COUNT(*) FROM loc.local_fingerprint WHERE deleted=0").fetchone()
                total += int(r2[0]) if r2 else 0
            return total
        except sqlite3.Error:
            return 0

    def get_by_sha1(self, sha1: Optional[str], file_size: int = 0) -> Optional[dict[str, Any]]:
        """L0 毫秒级视频文件 SHA-1 精确反查（本机层优先，支持 tombstone 屏蔽，带文件字节大小防碰撞校验）。"""
        if not self.enabled or not self._has_sha1_table or not sha1:
            return None
        s = str(sha1).strip().upper()
        if len(s) != 40 or s == EMPTY_FILE_SHA1:
            return None
        conn = self._get_read_conn()

        if self.schema_version == "v1":
            row = conn.execute("SELECT * FROM media_file_sha1 WHERE sha1=? LIMIT 1", (s,)).fetchone()
            if not row:
                return None
            rec = dict(row)
            if (rec.get("file_size") or 0) <= 0:
                return None
            if file_size > 0 and int(rec["file_size"]) != int(file_size):
                return None
            return self._enrich_fp_row(conn, rec, "v1")

        # v2：先查本机叠加层（含 deleted=1 墓碑屏蔽）
        if self._has_local:
            lrow = conn.execute("SELECT * FROM loc.local_fingerprint WHERE sha1=? LIMIT 1", (s,)).fetchone()
            if lrow is not None:
                if int(lrow["deleted"] or 0) == 1:
                    return None
                rec = dict(lrow)
                if rec.get("media_type") not in ("movie", "tv") or not rec.get("tmdb_id"):
                    return None
                if (rec.get("file_size") or 0) <= 0:
                    return None
                if file_size > 0 and int(rec["file_size"]) != int(file_size):
                    return None
                return self._enrich_fp_row(conn, rec, "local")

        if self._has_public_fp:
            prow = conn.execute("SELECT * FROM fp.file_fingerprint WHERE sha1=? LIMIT 1", (s,)).fetchone()
            if prow is not None:
                rec = dict(prow)
                if rec.get("media_type") not in ("movie", "tv") or not rec.get("tmdb_id"):
                    return None
                if (rec.get("file_size") or 0) <= 0:
                    return None
                if file_size > 0 and int(rec["file_size"]) != int(file_size):
                    return None
                return self._enrich_fp_row(conn, rec, "public")
        return None

    def get_iso_by_sha1(self, sha1: Optional[str], file_size: int = 0) -> Optional[dict[str, Any]]:
        """原盘 ISO SHA-1 反查（覆盖 6 类 iso_role，不限 tmdb_id）。"""
        if not self.enabled or not sha1:
            return None
        s = str(sha1).strip().upper()
        if len(s) != 40 or s == EMPTY_FILE_SHA1:
            return None
        conn = self._get_read_conn()
        if self.schema_version == "v1":
            try:
                row = conn.execute("SELECT * FROM iso_file_sha1 WHERE sha1=? LIMIT 1", (s,)).fetchone()
            except sqlite3.Error:
                return None
            if not row:
                return None
            rec = dict(row)
            if file_size > 0 and (rec.get("file_size") or 0) > 0 and int(rec["file_size"]) != int(file_size):
                return None
            return rec
        if self._has_local:
            lrow = conn.execute("SELECT * FROM loc.local_fingerprint WHERE sha1=? AND kind='iso' LIMIT 1", (s,)).fetchone()
            if lrow is not None:
                if int(lrow["deleted"] or 0) == 1:
                    return None
                rec = dict(lrow)
                if file_size > 0 and (rec.get("file_size") or 0) > 0 and int(rec["file_size"]) != int(file_size):
                    return None
                return self._enrich_fp_row(conn, rec, "local")
        if self._has_public_fp:
            prow = conn.execute("SELECT * FROM fp.file_fingerprint WHERE sha1=? AND kind='iso' LIMIT 1", (s,)).fetchone()
            if prow is not None:
                rec = dict(prow)
                if file_size > 0 and (rec.get("file_size") or 0) > 0 and int(rec["file_size"]) != int(file_size):
                    return None
                return self._enrich_fp_row(conn, rec, "public")
        return None

    def _collect_v2_fp_by_size(
        self,
        conn: sqlite3.Connection,
        file_size: int,
        fn_low: str = "",
        limit: int = 16,
    ) -> list[tuple[dict[str, Any], str]]:
        """合并查询本机层 + 公开指纹包，按 sha1 去重（本机覆盖公开、自动过滤 deleted=1 墓碑）。"""
        by_sha: dict[str, tuple[dict[str, Any], str]] = {}
        tombstones: set[str] = set()

        if self._has_local:
            if fn_low:
                rows = conn.execute(
                    "SELECT s.* FROM loc.local_file_names n "
                    "JOIN loc.local_fingerprint s ON s.sha1 = n.sha1 "
                    "WHERE n.file_size=? AND n.name_lower=? LIMIT ?",
                    (int(file_size), fn_low, limit),
                ).fetchall()
                if not rows:
                    rows = [
                        r for r in conn.execute(
                            "SELECT * FROM loc.local_fingerprint WHERE file_size=? LIMIT ?",
                            (int(file_size), limit),
                        ).fetchall()
                        if (r["release_name"] or "").strip().lower() == fn_low
                    ]
            else:
                rows = conn.execute(
                    "SELECT * FROM loc.local_fingerprint WHERE file_size=? LIMIT ?",
                    (int(file_size), limit),
                ).fetchall()
            for r in rows:
                su = str(r["sha1"]).upper()
                if int(r["deleted"] or 0) == 1:
                    tombstones.add(su)
                    continue
                if r["media_type"] in ("movie", "tv") and r["tmdb_id"]:
                    by_sha[su] = (dict(r), "local")

        if self._has_public_fp:
            if fn_low and self._has_public_file_names:
                prows = conn.execute(
                    "SELECT s.* FROM fp.file_name_index n "
                    "JOIN fp.file_fingerprint s ON s.sha1 = n.sha1 "
                    "WHERE n.file_size=? AND n.name_lower=? LIMIT ?",
                    (int(file_size), fn_low, limit),
                ).fetchall()
                if not prows:
                    prows = [
                        r for r in conn.execute(
                            "SELECT * FROM fp.file_fingerprint WHERE file_size=? LIMIT ?",
                            (int(file_size), limit),
                        ).fetchall()
                        if (r["release_name"] or "").strip().lower() == fn_low
                    ]
            else:
                prows = conn.execute(
                    "SELECT * FROM fp.file_fingerprint WHERE file_size=? LIMIT ?",
                    (int(file_size), limit),
                ).fetchall()
            for r in prows:
                su = str(r["sha1"]).upper()
                if su in by_sha or su in tombstones:
                    continue
                # 检查该公开 sha1 是否在本机层存在覆盖或墓碑
                if self._has_local:
                    ov = conn.execute("SELECT deleted FROM loc.local_fingerprint WHERE sha1=? LIMIT 1", (su,)).fetchone()
                    if ov is not None:
                        continue
                if r["media_type"] in ("movie", "tv") and r["tmdb_id"]:
                    by_sha[su] = (dict(r), "public")

        items = list(by_sha.values())
        items.sort(
            key=lambda x: (1 if x[1] == "local" else 0, int(x[0].get("n_confirm") or 1)),
            reverse=True,
        )
        return items

    def get_by_filename_size(self, filename: str, file_size: int) -> Optional[dict[str, Any]]:
        """L0.5 零哈希精确反查：按 (file_size, LOWER(filename)) 命中唯一作品时放行，按本机优先与 n_confirm 排序。"""
        if not self.enabled or not self._has_sha1_table or not filename or not file_size or file_size <= 0:
            return None
        fn_low = os.path.basename(filename).strip().lower()
        if not fn_low:
            return None
        conn = self._get_read_conn()

        if self.schema_version == "v1":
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
            if len({(r["media_type"], int(r["tmdb_id"])) for r in matched}) != 1:
                return None
            return self._enrich_fp_row(conn, matched[0], "v1")

        items = self._collect_v2_fp_by_size(conn, int(file_size), fn_low=fn_low, limit=16)
        if not items:
            return None
        distinct_works = {(r["media_type"], int(r["tmdb_id"])) for r, _ in items}
        if len(distinct_works) != 1:
            return None
        best_row, best_layer = items[0]
        return self._enrich_fp_row(conn, best_row, best_layer)

    def get_by_size_weak(
        self, filename: str, file_size: int, min_size: int = 100 * 1024 * 1024
    ) -> Optional[dict[str, Any]]:
        """L0.5 放宽通道：仅文件大小 >= 100MB 且唯一指向一部作品 + 标题相似度 >= 0.50 校验。"""
        if not self.enabled or not self._has_sha1_table or not file_size or file_size < min_size:
            return None
        conn = self._get_read_conn()

        if self.schema_version == "v1":
            rows = conn.execute(
                "SELECT * FROM media_file_sha1 WHERE file_size=? LIMIT 8",
                (int(file_size),),
            ).fetchall()
            if not rows:
                return None
            matched = [dict(r) for r in rows]
            if len({(r["media_type"], int(r["tmdb_id"])) for r in matched}) != 1:
                return None
            rec = self._enrich_fp_row(conn, matched[0], "v1")
        else:
            items = self._collect_v2_fp_by_size(conn, int(file_size), fn_low="", limit=8)
            if not items:
                return None
            if len({(r["media_type"], int(r["tmdb_id"])) for r, _ in items}) != 1:
                return None
            best_row, best_layer = items[0]
            rec = self._enrich_fp_row(conn, best_row, best_layer)

        qs = build_queries([filename])
        if not qs:
            return None
        is_tv = (rec["media_type"] == "tv")
        ref_titles = [t for t in (rec.get("title_best"), rec.get("folder_name"), rec.get("std_filename")) if t]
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
        conn = self._get_read_conn()
        uids: list[int] = []
        seen_uids: set[int] = set()
        local_keys: list[str] = []
        seen_local_keys: set[str] = set()
        extra_aliases_by_work: dict[tuple[str, int], list[str]] = {}
        ra_only_works: set[tuple[str, int]] = set()
        fallback_fp_recs: list[dict[str, Any]] = []
        placeholders = ",".join("?" for _ in nks)

        def _add_uids(rows) -> None:
            for r in rows:
                u = r[0]
                if u not in seen_uids:
                    seen_uids.add(u)
                    uids.append(u)

        def _add_lkeys(rows) -> None:
            for r in rows:
                k = str(r[0])
                if k not in seen_local_keys:
                    seen_local_keys.add(k)
                    local_keys.append(k)

        # 0. v2 本机层精确别名查询（优先召回）
        if self.schema_version == "v2" and self._has_local:
            try:
                lsql = f"SELECT DISTINCT override_key FROM loc.local_aliases WHERE norm_key IN ({placeholders})"
                lp: list[Any] = list(nks)
                if media_type:
                    lsql += " AND media_type=?"
                    lp.append(media_type)
                if year:
                    lsql += " AND (year BETWEEN ? AND ?)"
                    lp.extend([year - 1, year + 1])
                lsql += " LIMIT ?"
                lp.append(max(limit * 4, 30))
                _add_lkeys(conn.execute(lsql, lp))
                if year and (media_type == "tv" or len(local_keys) < limit):
                    lsql2 = f"SELECT DISTINCT override_key FROM loc.local_aliases WHERE norm_key IN ({placeholders})"
                    lp2: list[Any] = list(nks)
                    if media_type:
                        lsql2 += " AND media_type=?"
                        lp2.append(media_type)
                    lsql2 += " LIMIT ?"
                    lp2.append(max(limit * 4, 30))
                    _add_lkeys(conn.execute(lsql2, lp2))
            except sqlite3.Error:
                pass

        # 1. 公共层精确 norm_key 命中
        if self.schema_version == "v1" or self._has_public_meta:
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
            _add_uids(conn.execute(sql, params))

            if year and (media_type == "tv" or len(uids) < limit):
                sql2 = f"SELECT DISTINCT media_uid FROM media_aliases WHERE norm_key IN ({placeholders})"
                p2: list[Any] = list(nks)
                if media_type:
                    sql2 += " AND media_type=?"
                    p2.append(media_type)
                sql2 += " LIMIT ?"
                p2.append(max(limit * 4, 30))
                _add_uids(conn.execute(sql2, p2))

        # 2.5 发布别名表 + 本机活别名表
        if self._has_release_aliases_table or self._has_live_aliases_table:
            combined_ra: list[tuple[str, str, int, str, int, int]] = []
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
                lv_tbl = "media_release_aliases_live" if self.schema_version == "v1" else "loc.local_release_aliases"
                lv_sql = (
                    f"SELECT norm_key, media_type, tmdb_id, sample_alias, n_confirm, trust "
                    f"FROM {lv_tbl} WHERE norm_key IN ({placeholders})"
                )
                lv_p: list[Any] = list(nks)
                if media_type:
                    lv_sql += " AND media_type=?"
                    lv_p.append(media_type)
                lv_sql += " ORDER BY trust DESC, n_confirm DESC LIMIT 60"
                for r in conn.execute(lv_sql, lv_p).fetchall():
                    combined_ra.append((r[0], r[1], int(r[2]), r[3] or "", int(r[4] or 1), int(r[5] or 0)))

            works_per_key: dict[tuple[str, str], set[int]] = {}
            trusted_live_by_work: set[tuple[str, int]] = set()
            for ra_nk, ra_mt, ra_t, _a, _n, _lv_tr in combined_ra:
                works_per_key.setdefault((ra_nk, ra_mt), set()).add(ra_t)
            if self.trust_live_aliases:
                for ra_nk, ra_mt, ra_t, _a, _n, lv_tr in combined_ra:
                    if lv_tr == 1 and len(works_per_key[(ra_nk, ra_mt)]) == 1:
                        trusted_live_by_work.add((ra_mt, ra_t))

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
                if ra_alias:
                    extra_aliases_by_work.setdefault(wk, []).append(ra_alias)

                found_master = False
                # 先找本机覆盖层
                if self.schema_version == "v2" and self._has_local:
                    lrow = conn.execute(
                        "SELECT override_key FROM loc.local_overrides WHERE media_type=? AND tmdb_id=? LIMIT 1",
                        (ra_mtype, ra_tid),
                    ).fetchone()
                    if lrow:
                        lk = str(lrow[0])
                        if lk not in seen_local_keys:
                            seen_local_keys.add(lk)
                            local_keys.append(lk)
                            if not is_trusted_live:
                                ra_only_works.add(wk)
                        found_master = True

                if not found_master and (self.schema_version == "v1" or self._has_public_meta):
                    mrow = conn.execute(
                        "SELECT media_uid FROM media_master WHERE media_type=? AND tmdb_id=? LIMIT 1",
                        (ra_mtype, ra_tid),
                    ).fetchone()
                    if mrow:
                        u = mrow[0]
                        if u not in seen_uids:
                            seen_uids.add(u)
                            uids.append(u)
                            if not is_trusted_live:
                                ra_only_works.add(wk)
                        found_master = True

                if not found_master and self._has_sha1_table:
                    srow = None
                    if self.schema_version == "v1":
                        srow = conn.execute(
                            "SELECT media_type, tmdb_id, title_best, year, series_category "
                            "FROM media_file_sha1 WHERE media_type=? AND tmdb_id=? LIMIT 1",
                            (ra_mtype, ra_tid),
                        ).fetchone()
                    else:
                        if self._has_local:
                            srow = conn.execute(
                                "SELECT media_type, tmdb_id, title_best, year, series_category "
                                "FROM loc.local_fingerprint WHERE media_type=? AND tmdb_id=? AND deleted=0 LIMIT 1",
                                (ra_mtype, ra_tid),
                            ).fetchone()
                        if srow is None and self._has_public_fp:
                            srow = conn.execute(
                                "SELECT media_type, tmdb_id, title_best, year, series_category "
                                "FROM fp.file_fingerprint WHERE media_type=? AND tmdb_id=? LIMIT 1",
                                (ra_mtype, ra_tid),
                            ).fetchone()
                    if srow:
                        frec: dict[str, Any] = {
                            "media_uid": -ra_tid,
                            "media_type": srow["media_type"],
                            "tmdb_id": int(srow["tmdb_id"]),
                            "title_best_zh": srow["title_best"] or f"TMDB-{ra_tid}",
                            "year": srow["year"],
                            "series_category": srow["series_category"] or "",
                            "cat_hint": srow["series_category"] or "",
                            "original_language": "",
                            "countries": [],
                            "genres": [],
                            "aliases": [x for x in (srow["title_best"], ra_alias) if x],
                            "tmdb_votes": 0,
                            "douban_votes": 0,
                        }
                        if not is_trusted_live:
                            frec["_via_release_alias"] = True
                        fallback_fp_recs.append(frec)

        # 3. FTS5 trigram 子串检索（本机层 + 公共层）
        if (len(uids) + len(local_keys)) < limit:
            fts_keys = [k for k in nks if len(k) >= 3]
            fts_modes = [True, False] if year else [False]
            for fk in fts_keys:
                safe_nk = fk.replace('"', "")
                if self.schema_version == "v2" and self._has_local_fts:
                    for use_year in fts_modes:
                        fsql = "SELECT override_key FROM loc.local_aliases_fts WHERE local_aliases_fts MATCH ?"
                        fp_args: list[Any] = [f'norm_key : "{safe_nk}"']
                        if media_type:
                            fsql += " AND media_type=?"
                            fp_args.append(media_type)
                        if use_year and year:
                            fsql += " AND year BETWEEN ? AND ?"
                            fp_args.extend([year - 1, year + 1])
                        fsql += " ORDER BY ABS(LENGTH(norm_key) - ?) ASC LIMIT ?"
                        fp_args.extend([len(fk), 30])
                        try:
                            _add_lkeys(conn.execute(fsql, fp_args))
                        except sqlite3.OperationalError:
                            pass
                if (self.schema_version == "v1" or self._has_public_fts) and (len(uids) + len(local_keys)) < limit:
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
                            _add_uids(conn.execute(fts_sql, fts_params))
                        except sqlite3.OperationalError:
                            pass
                        if len(uids) > before and (media_type != "tv" or len(uids) >= limit):
                            break
                if (len(uids) + len(local_keys)) >= limit:
                    break

        if not uids and not local_keys and not fallback_fp_recs:
            return []

        # 合并结果：本机层覆盖同 (media_type, tmdb_id) 的公共层条目
        results_by_work: dict[Any, dict[str, Any]] = {}
        ordered_keys: list[Any] = []

        def _attach_result(rec: dict[str, Any], is_local: bool = False) -> None:
            mt_r = rec.get("media_type")
            tid_r = rec.get("tmdb_id")
            wk = (mt_r, int(tid_r)) if (mt_r and tid_r) else ("uid", rec.get("media_uid"), rec.get("override_key"))
            if mt_r and tid_r:
                ex_a = extra_aliases_by_work.get((mt_r, int(tid_r)))
                if ex_a:
                    cur_a = list(rec.get("aliases") or [])
                    for a in ex_a:
                        if a and a not in cur_a:
                            cur_a.append(a)
                    rec["aliases"] = cur_a
                if (mt_r, int(tid_r)) in ra_only_works:
                    rec["_via_release_alias"] = True
            if wk in results_by_work:
                if is_local:
                    results_by_work[wk] = self._merge_local_over_public(rec, results_by_work[wk])
            else:
                results_by_work[wk] = rec
                ordered_keys.append(wk)

        for uid in uids[: max(limit * 5, 40)]:
            rec = self._fetch_by_uid(uid)
            if rec:
                _attach_result(rec, is_local=False)

        if self.schema_version == "v2" and self._has_local:
            for lk in local_keys[: max(limit * 5, 40)]:
                lrow = conn.execute("SELECT * FROM loc.local_overrides WHERE override_key=? LIMIT 1", (lk,)).fetchone()
                if lrow:
                    lrec = self._local_override_to_dict(conn, lrow)
                    _attach_result(lrec, is_local=True)

        for frec in fallback_fp_recs:
            _attach_result(frec, is_local=False)

        results = [results_by_work[k] for k in ordered_keys]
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

    # ------------------------------------------------------------------
    # 负缓存
    # ------------------------------------------------------------------
    def is_negative_cached(self, cache_key: str) -> bool:
        if not self.enabled or not cache_key:
            return False
        conn = self._get_read_conn()
        try:
            tbl = "api_miss_cache" if self.schema_version == "v1" else "loc.api_miss_cache"
            if self.schema_version == "v2" and not self._has_local:
                return False
            row = conn.execute(f"SELECT expires_at FROM {tbl} WHERE cache_key=?", (cache_key,)).fetchone()
            hit = bool(row and row[0] > _now_iso())
            if hit:
                self.inc_stat("neg_hits")
            return hit
        except sqlite3.Error:
            return False

    def mark_negative_cache(self, cache_key: str, reason: str = "not_found", ttl_days: int = 3) -> None:
        if not self.writeback or not cache_key:
            return
        exp = (datetime.now(timezone.utc) + timedelta(days=ttl_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        if self.write_mode == "outbox":
            try:
                _emit_outbox_events(
                    self.outbox_dir,
                    [{"kind": "negative_cache", "payload": {"cache_key": cache_key, "reason": reason, "expires_at": exp}}],
                )
            except Exception as exc:
                print(f"[警告] Outbox 写入负缓存失败 ({cache_key}): {exc}")
            return
        with self._write_lock:
            conn = self._get_write_conn()
            try:
                conn.execute("INSERT OR REPLACE INTO api_miss_cache (cache_key, reason, expires_at) VALUES (?,?,?)", (cache_key, reason, exp))
                conn.commit()
            except sqlite3.Error as exc:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                print(f"[警告] 写入负缓存失败 ({cache_key}): {exc}")

    # ------------------------------------------------------------------
    # 人工修正删除 / 墓碑屏蔽指定 SHA-1（替代直接 DELETE SQL）
    # ------------------------------------------------------------------
    def delete_fingerprint(self, sha1: str, *, run_id: str = "") -> bool:
        """在本机叠加层对指定 SHA-1 写入墓碑并清理本机文件名索引（屏蔽公开指纹包中的错误条目）。"""
        if not self.writeback or not sha1:
            return False
        su = str(sha1).strip().upper()
        if len(su) != 40:
            return False
        if self.write_mode == "outbox":
            return _emit_outbox_events(
                self.outbox_dir,
                [{"kind": "delete_fp", "run_id": run_id, "payload": {"sha1": su}}],
            )
        ts = _now_iso()
        with self._write_lock:
            conn = self._get_write_conn()
            try:
                conn.execute(
                    "INSERT INTO local_fingerprint ("
                    "sha1, file_size, kind, media_type, tmdb_id, title_best, release_name, "
                    "deleted, origin, run_id, updated_on, updated_at"
                    ") VALUES (?,0,'video','other',NULL,'','',1,'reidentify',?,?,?) "
                    "ON CONFLICT(sha1) DO UPDATE SET deleted=1, origin='reidentify', run_id=excluded.run_id, updated_at=excluded.updated_at",
                    (su, run_id, iso_to_date(ts), ts),
                )
                conn.execute("DELETE FROM local_file_names WHERE sha1=?", (su,))
                conn.commit()
                return True
            except sqlite3.Error:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                return False

    # ------------------------------------------------------------------
    # 四层沉淀写入（v2 全部落本机叠加层 / Outbox，不改公共库、不写路径/掩码）
    # ------------------------------------------------------------------
    def sink_organized_unit(
        self,
        unit_payload: dict[str, Any],
        run_id: str,
        *,
        source_bit: int = SRC_MASK_115 | SRC_MASK_TIDY,
        conflict_log_path: str = "",
        force_override: bool = False,
    ) -> dict[str, int]:
        """
        单单元事务沉淀：将视频 SHA-1、双文件名、高置信活别名（local_release_aliases）
        及回滚账本（sink_journal）原子写入本机叠加层 ctmdb_local.sqlite（或 Outbox）。
        """
        _ = source_bit  # v2 中性设计保留形参以兼容调用方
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
        series_cat = str(smeta.get("series_category") or "").strip().upper() if mtype == "tv" else ""
        if series_cat not in VALID_SERIES_CATS:
            series_cat = ""
        src_layer = str(smeta.get("source_layer") or "")
        score = float(smeta.get("score") or 0.0)
        has_anchor = bool(smeta.get("has_id_anchor", False))
        all_titles = [str(t) for t in (smeta.get("all_titles") or [title_best]) if t]
        dir_label = str(smeta.get("dir_label") or "").strip()
        parent_label = str(smeta.get("parent_label") or "").strip()
        ts = _now_iso()
        upd_on = iso_to_date(ts)
        origin_tag = "reidentify" if force_override or src_layer == "manual_reidentify" else (
            "merge" if src_layer == "merge_verified" else "tidy"
        )

        conflicts_to_log: list[dict[str, Any]] = []

        # Outbox 模式：将沉淀打包为 JSONL 事件原子投递
        if self.write_mode == "outbox":
            events: list[dict[str, Any]] = []
            orig_names_for_live: list[str] = []
            for v in videos:
                sha = str(v.get("sha1") or "").strip().upper()
                fsize = int(v.get("size") or 0)
                orig_fn = str(v.get("orig_name") or "").strip()
                final_fn = str(v.get("final_name") or v.get("std_name") or orig_fn).strip()
                s_num = v.get("season_num")
                e_num = v.get("ep_num")
                qdir = str(v.get("quality_dir") or "").strip() if mtype == "tv" else ""
                if len(sha) == 40 and sha != EMPTY_FILE_SHA1 and fsize > 0 and final_fn:
                    if not force_override:
                        existing_fp = self.get_by_sha1(sha)
                        if existing_fp and (existing_fp["media_type"] != mtype or int(existing_fp["tmdb_id"]) != tid):
                            counts["conflicts"] += 1
                            conflicts_to_log.append({
                                "run_id": run_id, "ts": ts, "sha1": sha,
                                "existing": {"media_type": existing_fp["media_type"], "tmdb_id": existing_fp["tmdb_id"]},
                                "incoming": {"media_type": mtype, "tmdb_id": tid, "orig_name": orig_fn},
                            })
                            continue
                    qf = extract_quality_fields(final_fn, qdir)
                    names = list(dict.fromkeys(x for x in (orig_fn, final_fn) if x))
                    events.append({
                        "kind": "sink_fp",
                        "run_id": run_id,
                        "payload": {
                            "sha1": sha, "file_size": fsize, "kind": "video",
                            "media_type": mtype, "tmdb_id": tid,
                            "title_best": title_best, "year": yr,
                            "series_category": series_cat,
                            "season": s_num, "episode": e_num,
                            "release_name": final_fn,
                            "resolution": qf["resolution"], "hdr": qf["hdr"], "dv": qf["dv"],
                            "is_3d": qf["is_3d"], "is_diy": qf["is_diy"], "release_group": qf["release_group"],
                            "names": names,
                        },
                    })
                    counts["sha1"] += 1
                    counts["file_names"] += len(names) if fsize > 0 else 0
                    if orig_fn:
                        orig_names_for_live.append(orig_fn)
                elif orig_fn:
                    orig_names_for_live.append(orig_fn)

            if counts["conflicts"] == 0:
                live_cands: list[tuple[str, str, str]] = []
                for nk, sample in derive_alias_keys(orig_names_for_live):
                    live_cands.append((nk, sample, "file"))
                dir_sources = [d for d in (dir_label, parent_label) if d and not INTERNAL_DIR_RE.match(d)]
                for nk, sample in derive_alias_keys(dir_sources):
                    live_cands.append((nk, sample, "dir"))
                strong_ev = bool(has_anchor or src_layer.startswith(("L0_sha1", "L0_override")) or (src_layer.startswith("L3") and score >= 0.85))
                seen_nk: set[str] = set()
                for nk, sample, origin in live_cands:
                    if nk in seen_nk:
                        continue
                    seen_nk.add(nk)
                    sim_ok = title_sim(sample, all_titles, is_tv=(mtype == "tv")) >= 0.80
                    want_trust = 1 if (sim_ok if origin == "dir" else (sim_ok or strong_ev)) else 0
                    events.append({
                        "kind": "sink_live_alias",
                        "run_id": run_id,
                        "payload": {
                            "norm_key": nk, "media_type": mtype, "tmdb_id": tid,
                            "sample_alias": sample, "origin": origin, "trust": want_trust,
                        },
                    })
                    counts["live_aliases"] += 1
            if events:
                try:
                    _emit_outbox_events(self.outbox_dir, events)
                except Exception as exc:
                    print(f"[警告] Outbox 投递四层沉淀失败 ({mtype}/tmdb-{tid}): {exc}")
            self.inc_stat("sink_sha1", counts["sha1"])
            self.inc_stat("sink_file_names", counts["file_names"])
            self.inc_stat("sink_live_aliases", counts["live_aliases"])
            return counts

        # 本地直写 ctmdb_local.sqlite 模式
        with self._write_lock:
            conn = self._get_write_conn()
            try:
                def _log_j(tbl: str, pk_obj: dict[str, Any], op: str, prev_obj: Optional[dict[str, Any]] = None, delta: int = 0, w_ts: str = "") -> None:
                    if not run_id:
                        return
                    conn.execute(
                        "INSERT INTO sink_journal (run_id, tbl, pk_json, op, prev_json, delta, written_updated_at, created_at) "
                        "VALUES (?,?,?,?,?,?,?,?)",
                        (
                            run_id, tbl,
                            json.dumps(pk_obj, ensure_ascii=False, separators=(",", ":")),
                            op,
                            json.dumps(prev_obj, ensure_ascii=False, separators=(",", ":")) if prev_obj is not None else None,
                            int(delta), w_ts, ts,
                        ),
                    )

                orig_names_for_live = []
                for v in videos:
                    sha = str(v.get("sha1") or "").strip().upper()
                    fsize = int(v.get("size") or 0)
                    orig_fn = str(v.get("orig_name") or "").strip()
                    final_fn = str(v.get("final_name") or v.get("std_name") or orig_fn).strip()
                    s_num = v.get("season_num")
                    e_num = v.get("ep_num")
                    qdir = str(v.get("quality_dir") or "").strip() if mtype == "tv" else ""
                    if len(sha) == 40 and sha != EMPTY_FILE_SHA1 and fsize > 0 and final_fn:
                        prev_loc = conn.execute("SELECT * FROM local_fingerprint WHERE sha1=?", (sha,)).fetchone()
                        if not force_override:
                            # 跨作品冲突检查（本机未删记录 + 公开指纹包）
                            clash_rec = None
                            if prev_loc is not None and int(prev_loc["deleted"] or 0) == 0:
                                if prev_loc["media_type"] != mtype or int(prev_loc["tmdb_id"] or 0) != tid:
                                    clash_rec = dict(prev_loc)
                            elif prev_loc is None:
                                pub_fp = self.get_by_sha1(sha)
                                if pub_fp and (pub_fp["media_type"] != mtype or int(pub_fp["tmdb_id"]) != tid):
                                    clash_rec = pub_fp
                            if clash_rec is not None:
                                counts["conflicts"] += 1
                                conflicts_to_log.append({
                                    "run_id": run_id, "ts": ts, "sha1": sha,
                                    "existing": {"media_type": clash_rec["media_type"], "tmdb_id": clash_rec["tmdb_id"], "title_best": clash_rec.get("title_best", "")},
                                    "incoming": {"media_type": mtype, "tmdb_id": tid, "title_best": title_best, "orig_name": orig_fn},
                                })
                                continue

                        if prev_loc is not None:
                            _log_j("local_fingerprint", {"sha1": sha}, "update", dict(prev_loc), w_ts=ts)
                        else:
                            _log_j("local_fingerprint", {"sha1": sha}, "insert", None, w_ts=ts)

                        qf = extract_quality_fields(final_fn, qdir)
                        conn.execute(
                            SQL_UPSERT_LOCAL_FP,
                            (
                                sha, fsize, "video", mtype, tid, None, None,
                                title_best, yr, series_cat, s_num, e_num, "",
                                final_fn, qf["resolution"], qf["hdr"], qf["dv"],
                                qf["is_3d"], qf["is_diy"], qf["release_group"],
                                1, origin_tag, run_id, upd_on, ts,
                            ),
                        )
                        counts["sha1"] += 1
                        if orig_fn:
                            orig_names_for_live.append(orig_fn)

                        if fsize > 0:
                            for nm in dict.fromkeys(x for x in (orig_fn, final_fn) if x):
                                nm_low = nm.lower()
                                cur_n = conn.execute(
                                    "INSERT OR IGNORE INTO local_file_names (file_size, name_lower, sha1) VALUES (?,?,?)",
                                    (fsize, nm_low, sha),
                                )
                                if cur_n.rowcount == 1:
                                    counts["file_names"] += 1
                                    _log_j("local_file_names", {"file_size": fsize, "name_lower": nm_low, "sha1": sha}, "insert")
                    elif orig_fn:
                        orig_names_for_live.append(orig_fn)

                live_candidates: list[tuple[str, str, str]] = []
                if counts["conflicts"] == 0:
                    for nk, sample in derive_alias_keys(orig_names_for_live):
                        live_candidates.append((nk, sample, "file"))
                    dir_sources = [d for d in (dir_label, parent_label) if d and not INTERNAL_DIR_RE.match(d)]
                    for nk, sample in derive_alias_keys(dir_sources):
                        live_candidates.append((nk, sample, "dir"))

                seen_live_nk: set[str] = set()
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
                    want_trust = 1 if (sim_ok if origin == "dir" else (sim_ok or strong_evidence)) else 0

                    other_rows = conn.execute(
                        "SELECT * FROM local_release_aliases WHERE norm_key=? AND media_type=? AND tmdb_id!=?",
                        (nk, mtype, tid),
                    ).fetchall()
                    if other_rows:
                        want_trust = 0
                        for orow in other_rows:
                            if int(orow["trust"]) != 0:
                                _log_j(
                                    "local_release_aliases",
                                    {"norm_key": nk, "media_type": mtype, "tmdb_id": int(orow["tmdb_id"])},
                                    "update", dict(orow), w_ts=ts,
                                )
                                conn.execute(
                                    "UPDATE local_release_aliases SET trust=0, updated_at=? WHERE norm_key=? AND media_type=? AND tmdb_id=?",
                                    (ts, nk, mtype, int(orow["tmdb_id"])),
                                )

                    cur_lv = conn.execute(
                        "SELECT * FROM local_release_aliases WHERE norm_key=? AND media_type=? AND tmdb_id=?",
                        (nk, mtype, tid),
                    ).fetchone()
                    if cur_lv is not None:
                        _log_j("local_release_aliases", {"norm_key": nk, "media_type": mtype, "tmdb_id": tid}, "update", dict(cur_lv), w_ts=ts)
                        new_trust = 0 if other_rows else max(int(cur_lv["trust"]), want_trust)
                        conn.execute(
                            "UPDATE local_release_aliases SET n_confirm = n_confirm + 1, trust=?, last_run_id=?, updated_at=? "
                            "WHERE norm_key=? AND media_type=? AND tmdb_id=?",
                            (new_trust, run_id, ts, nk, mtype, tid),
                        )
                    else:
                        conn.execute(
                            "INSERT INTO local_release_aliases ("
                            "norm_key, media_type, tmdb_id, sample_alias, origin, n_confirm, trust, first_run_id, last_run_id, updated_at"
                            ") VALUES (?,?,?,?,?,1,?,?,?,?)",
                            (nk, mtype, tid, sample, origin, want_trust, run_id, run_id, ts),
                        )
                        _log_j("local_release_aliases", {"norm_key": nk, "media_type": mtype, "tmdb_id": tid}, "insert", w_ts=ts)
                        counts["live_aliases"] += 1

                conn.commit()
            except Exception as exc:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                print(f"[警告] 本机叠加层四层沉淀失败 ({mtype}/tmdb-{tid}): {exc}")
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
        """按 run_id 倒序撤销本机叠加层 sink_journal 记录的全部四层沉淀。"""
        stats = {"reverted": 0, "deleted_new": 0, "decremented": 0, "skipped": 0}
        if not self.enabled or not run_id or self.write_mode != "local":
            return stats
        with self._write_lock:
            conn = self._get_write_conn()
            rows = conn.execute("SELECT * FROM sink_journal WHERE run_id=? ORDER BY id DESC", (run_id,)).fetchall()
            if not rows:
                return stats
            try:
                for row in rows:
                    tbl = row["tbl"]
                    pk = json.loads(row["pk_json"])
                    op = row["op"]
                    prev = json.loads(row["prev_json"]) if row["prev_json"] else None
                    w_ts = str(row["written_updated_at"] or "")

                    if tbl not in ("local_fingerprint", "local_file_names", "local_release_aliases"):
                        stats["skipped"] += 1
                        continue
                    where_cols = list(pk.keys())
                    if not where_cols or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(c)) for c in where_cols):
                        stats["skipped"] += 1
                        continue
                    where_sql = " AND ".join(f"{c}=?" for c in where_cols)
                    where_vals = [pk[c] for c in where_cols]

                    if op == "insert":
                        if tbl == "local_fingerprint":
                            cur_r = conn.execute(f"SELECT updated_at FROM {tbl} WHERE {where_sql}", where_vals).fetchone()
                            if cur_r and (not w_ts or str(cur_r[0] or "") == w_ts):
                                conn.execute(f"DELETE FROM {tbl} WHERE {where_sql}", where_vals)
                                stats["deleted_new"] += 1
                            else:
                                stats["skipped"] += 1
                        elif tbl == "local_release_aliases":
                            cur_r = conn.execute(f"SELECT n_confirm, last_run_id FROM {tbl} WHERE {where_sql}", where_vals).fetchone()
                            if not cur_r:
                                stats["skipped"] += 1
                            elif int(cur_r[0] or 0) <= 1 and str(cur_r[1] or "") == run_id:
                                conn.execute(f"DELETE FROM {tbl} WHERE {where_sql}", where_vals)
                                stats["deleted_new"] += 1
                            elif int(cur_r[0] or 0) > 1:
                                conn.execute(f"UPDATE {tbl} SET n_confirm = n_confirm - 1 WHERE {where_sql}", where_vals)
                                stats["decremented"] += 1
                            else:
                                stats["skipped"] += 1
                        else:
                            cur = conn.execute(f"DELETE FROM {tbl} WHERE {where_sql}", where_vals)
                            stats["deleted_new" if cur.rowcount > 0 else "skipped"] += 1
                    elif op == "update" and prev:
                        cur_r = conn.execute(f"SELECT updated_at FROM {tbl} WHERE {where_sql}", where_vals).fetchone()
                        if cur_r and (not w_ts or str(cur_r[0] or "") == w_ts):
                            cols = [c for c in prev.keys() if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(c))]
                            if cols:
                                ph = ",".join("?" for _ in cols)
                                conn.execute(f"INSERT OR REPLACE INTO {tbl} ({','.join(cols)}) VALUES ({ph})", [prev[k] for k in cols])
                                stats["reverted"] += 1
                            else:
                                stats["skipped"] += 1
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
        """读取 115 执行产出的 result_115_<run_id>.json，将主库回写与四层沉淀补写进本机叠加层。"""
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

    def _rebuild_local_aliases_for_key(
        self,
        conn: sqlite3.Connection,
        ov_key: str,
        media_type: str,
        year: Optional[int],
        cand_aliases: list[tuple[Optional[str], str]],
    ) -> None:
        conn.execute("DELETE FROM local_aliases WHERE override_key=?", (ov_key,))
        if self._has_local_fts:
            try:
                conn.execute("DELETE FROM local_aliases_fts WHERE override_key=?", (ov_key,))
            except sqlite3.Error:
                pass
        seen: set[str] = set()
        for txt, atype in cand_aliases:
            if not _is_safe_alias(txt):
                continue
            assert txt is not None
            nk = _norm_key(txt)
            if nk and nk not in seen:
                seen.add(nk)
                conn.execute(
                    "INSERT INTO local_aliases (override_key, media_type, year, alias, norm_key, alias_type) VALUES (?,?,?,?,?,?)",
                    (ov_key, media_type, year, txt, nk, atype),
                )
                if self._has_local_fts:
                    try:
                        conn.execute(
                            "INSERT INTO local_aliases_fts (alias, norm_key, override_key, media_type, year) VALUES (?,?,?,?,?)",
                            (txt, nk, ov_key, media_type, year or 0),
                        )
                    except sqlite3.Error:
                        pass

    def undo_writeback(self, run_id: str) -> dict[str, int]:
        """按 run_id 同时撤销该轮对本机叠加层 local_overrides 及四层沉淀表的全部变更。"""
        stats = {"reverted": 0, "deleted_new": 0, "skipped": 0, "sink_reverted": 0, "sink_deleted": 0, "sink_decremented": 0}
        if not self.enabled or not run_id or self.write_mode != "local":
            return stats
        with self._write_lock:
            conn = self._get_write_conn()
            rows = conn.execute("SELECT * FROM writeback_journal WHERE run_id=? ORDER BY id DESC", (run_id,)).fetchall()
            if rows:
                try:
                    for row in rows:
                        ov_key = row["override_key"]
                        prev_ov = json.loads(row["prev_override_json"]) if row["prev_override_json"] else None
                        if prev_ov:
                            cols = [c for c in prev_ov.keys() if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(c))]
                            if cols:
                                ph = ",".join("?" for _ in cols)
                                conn.execute(
                                    f"INSERT OR REPLACE INTO local_overrides ({','.join(cols)}) VALUES ({ph})",
                                    [prev_ov[k] for k in cols],
                                )
                                al_list: list[tuple[Optional[str], str]] = [
                                    (prev_ov.get("title_tmdb_zh"), "tmdb_zh"),
                                    (prev_ov.get("title_douban_zh"), "douban_zh"),
                                    (prev_ov.get("title_en"), "en"),
                                    (prev_ov.get("title_original"), "original"),
                                ]
                                if prev_ov.get("aliases_json"):
                                    try:
                                        for a in json.loads(prev_ov["aliases_json"]) or []:
                                            al_list.append((str(a), "aka"))
                                    except Exception:
                                        pass
                                self._rebuild_local_aliases_for_key(
                                    conn, ov_key, str(prev_ov.get("media_type") or row["media_type"]), prev_ov.get("year"), al_list
                                )
                                stats["reverted"] += 1
                            else:
                                stats["skipped"] += 1
                        else:
                            cur = conn.execute("DELETE FROM local_overrides WHERE override_key=?", (ov_key,))
                            conn.execute("DELETE FROM local_aliases WHERE override_key=?", (ov_key,))
                            if self._has_local_fts:
                                try:
                                    conn.execute("DELETE FROM local_aliases_fts WHERE override_key=?", (ov_key,))
                                except sqlite3.Error:
                                    pass
                            stats["deleted_new" if cur.rowcount > 0 else "skipped"] += 1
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
        series_category: str = "",
        **extra_kw: Any,
    ) -> Optional[int]:
        """线程安全 Write-Through 回写：全部写入本机叠加层 local_overrides（或 Outbox），不修改公共库。"""
        _ = season_no
        if not self.writeback:
            return None
        tid = _pos_int(tmdb_id)
        did = _pos_int(douban_id)
        tvid = _pos_int(tvdb_id)
        iid = _clean_imdb(imdb_id)
        if not (tid or iid or did):
            return None

        extra_d = dict(extra or {})
        for k, v in extra_kw.items():
            if v is not None:
                extra_d.setdefault(k, v)
        if original_language:
            extra_d.setdefault("original_language", original_language)
        if countries:
            extra_d.setdefault("countries", countries)
        if genres:
            extra_d.setdefault("genres", genres)
        if languages:
            extra_d.setdefault("languages", languages)

        ts = _now_iso()
        ov_key = f"{media_type}:tmdb:{tid}" if tid else (f"{media_type}:imdb:{iid}" if iid else f"{media_type}:douban:{did}")
        existing = self.get_by_tmdb(tid, media_type) if tid else (self.get_by_imdb(iid, media_type) if iid else None)
        is_protected_locked = bool(
            existing and existing.get("locked") == 1 and existing.get("link_method") not in (None, "", "live_api")
            and not locked
        )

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

        orig_lang = original_language or (existing.get("original_language") if existing else None)
        c_list = countries or (existing.get("countries") if existing else None)
        g_list = genres or (existing.get("genres") if existing else None)
        l_list = languages or (existing.get("languages") if existing else None)
        scat = str(series_category or (existing.get("series_category") if existing else "") or "").strip().upper()
        if scat not in VALID_SERIES_CATS:
            scat = ""

        final_locked = 1 if (locked or is_protected_locked or (existing and existing.get("locked") == 1)) else 0
        safe_aliases = [a for a in (aliases or []) if _is_safe_alias(a)]
        c_json = json.dumps(c_list, ensure_ascii=False) if c_list else None
        g_json = json.dumps(g_list, ensure_ascii=False) if g_list else None
        l_json = json.dumps(l_list, ensure_ascii=False) if l_list else None
        a_json = json.dumps(safe_aliases, ensure_ascii=False)
        e_json = json.dumps(extra_d, ensure_ascii=False)

        if self.write_mode == "outbox":
            try:
                _emit_outbox_events(
                    self.outbox_dir,
                    [{
                        "kind": "upsert_override",
                        "run_id": run_id,
                        "payload": {
                            "override_key": ov_key, "media_type": media_type,
                            "tmdb_id": tid, "imdb_id": iid, "douban_id": did, "tvdb_id": tvid,
                            "title_tmdb_zh": t_tmdb_zh, "title_douban_zh": t_db_zh,
                            "title_en": t_en, "title_original": t_orig,
                            "title_best_zh": t_best, "title_source": t_src,
                            "year": yr, "series_category": scat,
                            "overview_zh": overview_zh, "original_language": orig_lang,
                            "countries_json": c_json, "genres_json": g_json, "languages_json": l_json,
                            "aliases_json": a_json, "extra_json": e_json, "locked": final_locked,
                        },
                    }],
                )
                self.inc_stat("writebacks")
                return tid or 1
            except Exception as exc:
                print(f"[警告] Outbox 写入本地覆盖失败 ({media_type}/tmdb-{tid}): {exc}")
                return None

        with self._write_lock:
            conn = self._get_write_conn()
            try:
                if run_id:
                    prev_ov_row = conn.execute("SELECT * FROM local_overrides WHERE override_key=?", (ov_key,)).fetchone()
                    prev_ov_json = json.dumps(dict(prev_ov_row), ensure_ascii=False) if prev_ov_row else None
                    conn.execute(
                        "INSERT INTO writeback_journal ("
                        "run_id, override_key, media_type, tmdb_id, was_new_master, prev_master_json, prev_override_json, created_at"
                        ") VALUES (?,?,?,?,?,?,?,?)",
                        (run_id, ov_key, media_type, tid, 0 if prev_ov_row else 1, None, prev_ov_json, ts),
                    )

                conn.execute(
                    "INSERT OR REPLACE INTO local_overrides ("
                    "override_key, media_type, tmdb_id, imdb_id, douban_id, tvdb_id, "
                    "title_tmdb_zh, title_douban_zh, title_en, title_original, title_best_zh, title_source, "
                    "year, series_category, overview_zh, original_language, "
                    "countries_json, genres_json, languages_json, aliases_json, extra_json, locked, updated_at"
                    ") VALUES (" + ",".join("?" for _ in range(23)) + ")",
                    (
                        ov_key, media_type, tid, iid, did, tvid,
                        t_tmdb_zh, t_db_zh, t_en, t_orig, t_best, t_src,
                        yr, scat, overview_zh, orig_lang,
                        c_json, g_json, l_json, a_json, e_json, final_locked, ts,
                    ),
                )
                cand_aliases: list[tuple[Optional[str], str]] = [
                    (t_tmdb_zh, "tmdb_zh"), (t_db_zh, "douban_zh"), (t_en, "en"), (t_orig, "original"),
                ]
                for a in safe_aliases:
                    cand_aliases.append((a, "aka"))
                self._rebuild_local_aliases_for_key(conn, ov_key, media_type, yr, cand_aliases)
                conn.commit()
                self.inc_stat("writebacks")
                return tid or 1
            except sqlite3.Error as exc:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                print(f"[警告] 回写本机叠加层失败 ({media_type}/tmdb-{tid}): {exc}")
                return None
