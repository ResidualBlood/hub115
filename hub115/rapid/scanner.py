# -*- coding: utf-8 -*-
"""
阶段一：Google Drive 极速可续跑扫描器（RapidScanner）。

提速架构（与 rclone --fast-list 同款原理，零外部二进制依赖）：
  1. 共享盘根直走 fast-list 平铺拉取（corpora=drive&driveId=...，1,000 条/页 + Gzip 压缩），
     数百到数千文件的团队盘仅需 1~3 次请求即可在 1 秒内全量扫完并在内存裁剪出目标子树；
  2. 普通子目录默认走 6 线程并发 BFS；若发现同一共享盘内待扫子目录超过 25 个，自动升级为 fast-list 平铺扫完剩余子树；
  3. 绝不信任浏览器传来的元数据：所有选中的源 ID 均由服务端调用 gd.get_file() 复核；
  4. 文件名清洗（替换斜杠/控制字符、截断 <=255B 保留扩展名）与 64 层防循环保护保持不变。
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Optional

from api115.utils import extract_file_ext

from ..backup.filters import BackupFileFilter
from ..clouds.gdrive.api import GDriveClient
from ..core.config import HubConfig
from ..core.db import transaction
from .dao import rapid_job_recount

LogFn = Callable[[str], None]
MAX_SCAN_DEPTH = 64
_BFS_WORKERS = 6
_FAST_LIST_AUTO_THRESHOLD = 25

_BAD_CHAR_TABLE = str.maketrans(
    {
        "/": "／",
        "\\": "＼",
        "\x00": "",
        "\r": "",
        "\n": "",
        "\t": " ",
    }
)


def sanitize_115_name(raw: str, *, fallback: str = "unnamed") -> str:
    """将 Google Drive 文件/目录名清洗为 115 安全名称（替换斜杠、剔除控制字符、截断至 <=255 字节并保留扩展名）。"""
    s = str(raw or "").translate(_BAD_CHAR_TABLE)
    s = "".join(ch for ch in s if ord(ch) >= 32).strip()
    if not s or s in (".", ".."):
        s = fallback
    encoded = s.encode("utf-8")
    if len(encoded) <= 255:
        return s
    stem, ext = os.path.splitext(s)
    ext_b = ext.encode("utf-8")
    if len(ext_b) > 40:
        ext = ""
        ext_b = b""
        stem = s
    budget = max(1, 255 - len(ext_b))
    out_chars: list[str] = []
    used = 0
    for ch in stem:
        cb = len(ch.encode("utf-8"))
        if used + cb > budget:
            break
        out_chars.append(ch)
        used += cb
    res = "".join(out_chars).rstrip() + ext
    return res or fallback


class RapidScanner:
    """Google Drive 源目录极速扫描器（自适应 fast-list 平铺 + 6 线程并发 BFS，仅访问 GD）。"""

    def __init__(
        self,
        conn: sqlite3.Connection,
        db_lock: threading.Lock,
        cfg: HubConfig,
        gd: GDriveClient,
        job_id: int,
        *,
        options: Mapping[str, Any],
        check_control: Callable[[], str],
        logger: Optional[LogFn] = None,
    ):
        self._conn = conn
        self._db_lock = db_lock
        self._cfg = cfg
        self._gd = gd
        self._job_id = int(job_id)
        self._options = dict(options or {})
        self._check_control = check_control
        self._logger = logger

        raw_dm = str(self._options.get("dir_mode") or "").strip().lower()
        if raw_dm in ("contents", "keep_root", "flatten"):
            self._dir_mode = raw_dm
        else:
            self._dir_mode = "keep_root" if bool(self._options.get("preserve_structure", True)) else "flatten"
        self._file_filter = str(self._options.get("file_filter") or "all").strip().lower()
        self._media_exts = self._cfg.filters.video_exts | self._cfg.subtitles.exts
        filt_raw = self._options.get("filters") if isinstance(self._options.get("filters"), Mapping) else {}
        if not filt_raw and self._file_filter != "all":
            filt_raw = {"preset": self._file_filter}
        self._filter = BackupFileFilter(
            filt_raw,
            video_exts=self._cfg.filters.video_exts,
            sub_exts=self._cfg.subtitles.exts,
        )
        self._folder_drive_id: dict[str, str] = {}
        self._fast_listed_drives: set[str] = set()

    def _log(self, msg: str) -> None:
        if self._logger:
            self._logger(msg)

    def _classify_file(self, item: Mapping[str, Any], *, rel_dir: str = "") -> tuple[str, str]:
        if item.get("is_native_doc"):
            return "no_sha1", "Google 原生文档（不支持秒传）"
        if item.get("is_shortcut"):
            return "skipped", "快捷方式（已跳过）"
        size = int(item.get("size") or 0)
        sha1 = str(item.get("sha1") or "").strip().upper()
        if size <= 0:
            return "no_sha1", "空文件 (0 B)"
        if len(sha1) != 40:
            return "no_sha1", "GD 未提供 SHA-1 校验和"
        keep, why = self._filter.evaluate_file(
            str(item.get("name") or ""),
            rel_dir=rel_dir,
            size=size,
            mtime=float(item.get("mtime") or 0),
        )
        if not keep:
            return "filtered", why or "按文件筛选规则跳过"
        return "pending", ""

    def _fast_list_shared_drive(
        self,
        drive_id: str,
        roots: list[tuple[str, str, int]],
    ) -> str:
        """
        rclone --fast-list 同款平铺拉取：单次请求拉 1,000 条（Gzip 压缩），
        在内存按 parents 重建目录树并精准裁剪出 roots 指定的目标子树批量入库。
        """
        t0 = time.monotonic()
        self._fast_listed_drives.add(drive_id)
        children_by_parent: dict[str, list[dict[str, Any]]] = {}
        pages = 0
        raw_total = 0
        page_token = ""

        while True:
            ctrl = self._check_control()
            if ctrl in ("pause", "cancel"):
                return "cancelled" if ctrl == "cancel" else "paused"
            page = self._gd.list_drive_flat_page(drive_id, page_token=page_token, page_size=1000)
            pages += 1
            for it in page["items"]:
                if it.get("trashed"):
                    continue
                raw_total += 1
                parents = it.get("parents") or []
                for p in parents:
                    children_by_parent.setdefault(str(p), []).append(it)
            with self._db_lock, transaction(self._conn):
                self._conn.execute(
                    "UPDATE rapid_jobs SET current_name = ?, heartbeat_at = ? WHERE id = ?",
                    (f"fast-list 平铺拉取第 {pages} 页 ({raw_total} 项)…", int(time.time()), self._job_id),
                )
            page_token = str(page.get("next_page_token") or "")
            if not page_token:
                break

        # 内存 BFS 仅保留 roots 子树下的目录与文件
        now = int(time.time())
        visited_dirs: set[str] = set()
        dir_rows: list[tuple[int, str, str, str, int]] = []
        item_rows: list[tuple[Any, ...]] = []
        q: deque[tuple[str, str, int]] = deque()
        scanned_dir_cnt = 0

        for rfid, rrel, rdepth in roots:
            if rfid in visited_dirs:
                continue
            visited_dirs.add(rfid)
            q.append((rfid, rrel, rdepth))
            dir_rows.append((self._job_id, rfid, "", rrel, rdepth))

        while q:
            cur_fid, cur_rel, depth = q.popleft()
            scanned_dir_cnt += 1
            for it in children_by_parent.get(cur_fid, ()):
                safe_name = sanitize_115_name(it.get("name") or it.get("id") or "unnamed")
                if it.get("is_dir"):
                    did = str(it["id"])
                    if depth + 1 <= MAX_SCAN_DEPTH and did not in visited_dirs:
                        next_rel = (f"{cur_rel}/{safe_name}" if cur_rel else safe_name) if self._dir_mode != "flatten" else ""
                        skip_d, _ = self._filter.should_skip_dir(safe_name, next_rel)
                        if skip_d:
                            continue
                        visited_dirs.add(did)
                        dir_rows.append((self._job_id, did, cur_fid, next_rel, depth + 1))
                        q.append((did, next_rel, depth + 1))
                else:
                    st, reason = self._classify_file(it, rel_dir=cur_rel)
                    item_rows.append(
                        (
                            self._job_id,
                            it["id"],
                            cur_rel,
                            safe_name,
                            int(it.get("size") or 0),
                            str(it.get("sha1") or ""),
                            str(it.get("mime") or ""),
                            st,
                            reason,
                            now,
                        )
                    )

        # 分块写入 SQLite（每批 2,000 条）并把本批目标目录标记为 scan_state='done'
        root_ids = [r[0] for r in roots]
        with self._db_lock, transaction(self._conn):
            for i in range(0, len(dir_rows), 2000):
                self._conn.executemany(
                    "INSERT INTO rapid_job_dirs(job_id, gd_folder_id, parent_gd_id, rel_dir, depth, scan_state, page_token) "
                    "VALUES (?, ?, ?, ?, ?, 'done', '') "
                    "ON CONFLICT(job_id, gd_folder_id) DO UPDATE SET scan_state='done', page_token=''",
                    dir_rows[i : i + 2000],
                )
            for i in range(0, len(item_rows), 2000):
                self._conn.executemany(
                    "INSERT OR IGNORE INTO rapid_job_items("
                    "job_id, gd_id, rel_dir, name, size, sha1, mime, state, reason, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    item_rows[i : i + 2000],
                )
            if root_ids:
                ph = ",".join("?" for _ in root_ids)
                self._conn.execute(
                    f"UPDATE rapid_job_dirs SET scan_state='done', page_token='' WHERE job_id=? AND gd_folder_id IN ({ph})",
                    (self._job_id, *root_ids),
                )
            self._conn.execute(
                "UPDATE rapid_jobs SET scanned_dirs = scanned_dirs + ?, current_name = '', heartbeat_at = ? WHERE id = ?",
                (scanned_dir_cnt, int(time.time()), self._job_id),
            )
            rapid_job_recount(self._conn, self._job_id, in_tx=True)

        dt = time.monotonic() - t0
        self._log(
            f"[hub115-rapid] 任务 #{self._job_id} GD fast-list 极速平铺完成 ({dt:.2f}s): "
            f"拉取 {pages} 页 / {raw_total} 项 -> 目标子树 {scanned_dir_cnt} 目录 / {len(item_rows)} 文件"
        )
        return "done"

    def _list_one_folder_all_pages(
        self,
        folder_id: str,
        cur_rel: str,
        depth: int,
        start_token: str,
        cur_drive_id: str,
    ) -> dict[str, Any]:
        """单个目录完整翻页拉取（运行在并发 BFS 线程池内，无 DB 写锁竞争）。"""
        did = cur_drive_id
        if not did and folder_id not in ("root",):
            try:
                fmeta = self._gd.get_file(folder_id)
                did = str(fmeta.get("drive_id") or "")
            except Exception:
                did = ""

        page_token = start_token
        child_dirs: list[tuple[int, str, str, str, int, str]] = []
        child_items: list[tuple[Any, ...]] = []
        now = int(time.time())
        aborted = ""

        while True:
            ctrl = self._check_control()
            if ctrl in ("pause", "cancel"):
                aborted = "cancelled" if ctrl == "cancel" else "paused"
                break
            page = self._gd.list_folder(
                folder_id,
                drive_id=did,
                corpus_kind="shared_drive" if did else "my_drive",
                page_token=page_token,
                page_size=1000,
                order_by="",  # 省去服务端排序开销提速
            )
            for it in page["items"]:
                if it.get("trashed"):
                    continue
                safe_name = sanitize_115_name(it.get("name") or it.get("id") or "unnamed")
                if it.get("is_dir"):
                    if depth + 1 <= MAX_SCAN_DEPTH:
                        next_rel = (f"{cur_rel}/{safe_name}" if cur_rel else safe_name) if self._dir_mode != "flatten" else ""
                        skip_d, _ = self._filter.should_skip_dir(safe_name, next_rel)
                        if skip_d:
                            continue
                        cdid = str(it.get("drive_id") or did or "")
                        child_dirs.append((self._job_id, it["id"], folder_id, next_rel, depth + 1, cdid))
                else:
                    st, reason = self._classify_file(it, rel_dir=cur_rel)
                    child_items.append(
                        (
                            self._job_id,
                            it["id"],
                            cur_rel,
                            safe_name,
                            int(it.get("size") or 0),
                            str(it.get("sha1") or ""),
                            str(it.get("mime") or ""),
                            st,
                            reason,
                            now,
                        )
                    )
            next_tok = str(page.get("next_page_token") or "")
            if not next_tok:
                page_token = ""
                break
            page_token = next_tok

        return {
            "folder_id": folder_id,
            "cur_rel": cur_rel,
            "drive_id": did,
            "next_token": page_token,
            "done": not aborted and not page_token,
            "aborted": aborted,
            "child_dirs": child_dirs,
            "child_items": child_items,
        }

    def run(self, src_entries: list[dict[str, Any]]) -> str:
        """
        执行或续跑扫描阶段（共享盘根直走 fast-list，子目录 6 线程并发 BFS + 超过 25 个子目录自动升级 fast-list）。
        返回 'done' | 'paused' | 'cancelled'。
        """
        t_scan0 = time.monotonic()
        with self._db_lock:
            has_dirs = bool(
                self._conn.execute(
                    "SELECT 1 FROM rapid_job_dirs WHERE job_id = ? LIMIT 1", (self._job_id,)
                ).fetchone()
            )
            has_items = bool(
                self._conn.execute(
                    "SELECT 1 FROM rapid_job_items WHERE job_id = ? LIMIT 1", (self._job_id,)
                ).fetchone()
            )

        immediate_fast_roots: dict[str, list[tuple[str, str, int]]] = {}

        # 首次启动：服务端并发拉取所有源条目真实元数据（不信任前端传入 SHA-1/大小）
        if not has_dirs and not has_items:
            now = int(time.time())
            seed_dirs: list[tuple[int, str, str, str, int]] = []
            seed_items: list[tuple[Any, ...]] = []
            valid_ids = [str(e.get("id") or "").strip() for e in src_entries if str(e.get("id") or "").strip()]

            metas: list[dict[str, Any]] = []
            if len(valid_ids) <= 1:
                for gid in valid_ids:
                    ctrl = self._check_control()
                    if ctrl in ("pause", "cancel"):
                        return "cancelled" if ctrl == "cancel" else "paused"
                    metas.append(self._gd.get_file(gid))
            else:
                with ThreadPoolExecutor(max_workers=min(_BFS_WORKERS, len(valid_ids))) as pool:
                    futs = {pool.submit(self._gd.get_file, gid): gid for gid in valid_ids}
                    for fut in as_completed(futs):
                        metas.append(fut.result())

            for meta in metas:
                if meta.get("trashed"):
                    continue
                safe_name = sanitize_115_name(meta.get("name") or meta.get("id") or "unnamed")
                if meta.get("is_dir"):
                    rel = safe_name if self._dir_mode == "keep_root" else ""
                    did = str(meta.get("drive_id") or "")
                    # 团队盘根目录（id == drive_id 或属于团队盘且无 parents）直接走 fast-list 极速拉平
                    is_shared_root = bool(did and (meta["id"] == did or not meta.get("parents")))
                    if did:
                        self._folder_drive_id[meta["id"]] = did
                    if is_shared_root:
                        immediate_fast_roots.setdefault(did, []).append((meta["id"], rel, 0))
                    else:
                        seed_dirs.append((self._job_id, meta["id"], "", rel, 0))
                else:
                    st, reason = self._classify_file(meta)
                    seed_items.append(
                        (
                            self._job_id,
                            meta["id"],
                            "",
                            safe_name,
                            int(meta.get("size") or 0),
                            str(meta.get("sha1") or ""),
                            str(meta.get("mime") or ""),
                            st,
                            reason,
                            now,
                        )
                    )

            with self._db_lock, transaction(self._conn):
                if seed_dirs:
                    self._conn.executemany(
                        "INSERT OR IGNORE INTO rapid_job_dirs(job_id, gd_folder_id, parent_gd_id, rel_dir, depth, scan_state) "
                        "VALUES (?, ?, ?, ?, ?, 'pending')",
                        seed_dirs,
                    )
                if seed_items:
                    self._conn.executemany(
                        "INSERT OR IGNORE INTO rapid_job_items("
                        "job_id, gd_id, rel_dir, name, size, sha1, mime, state, reason, updated_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        seed_items,
                    )
                rapid_job_recount(self._conn, self._job_id, in_tx=True)

        # 对命中的共享盘根直接执行 fast-list（1,000 条/页，通常 1 秒内完成）
        for did, roots in immediate_fast_roots.items():
            st_fl = self._fast_list_shared_drive(did, roots)
            if st_fl != "done":
                return st_fl

        # 其余普通子目录走 6 线程并发 BFS；若发现某共享盘待扫子目录超过 25 个，自动升级为 fast-list
        with ThreadPoolExecutor(max_workers=_BFS_WORKERS, thread_name_prefix="hub115-gdscan") as pool:
            while True:
                ctrl = self._check_control()
                if ctrl in ("pause", "cancel"):
                    return "cancelled" if ctrl == "cancel" else "paused"

                with self._db_lock:
                    pending_rows = self._conn.execute(
                        "SELECT gd_folder_id, rel_dir, depth, page_token FROM rapid_job_dirs "
                        "WHERE job_id = ? AND scan_state = 'pending' ORDER BY depth ASC, rel_dir ASC LIMIT ?",
                        (self._job_id, _FAST_LIST_AUTO_THRESHOLD + 5),
                    ).fetchall()
                if not pending_rows:
                    break

                # 自动升级判定：如果同一共享盘下已有 > 25 个待扫目录且尚未 fast-list，直接一跳平铺扫完！
                if len(pending_rows) >= _FAST_LIST_AUTO_THRESHOLD:
                    by_drive: dict[str, list[tuple[str, str, int]]] = {}
                    for r in pending_rows:
                        fid_r = str(r["gd_folder_id"])
                        did_r = self._folder_drive_id.get(fid_r, "")
                        if did_r and did_r not in self._fast_listed_drives:
                            by_drive.setdefault(did_r, []).append((fid_r, str(r["rel_dir"] or ""), int(r["depth"] or 0)))
                    upgraded = False
                    for did_u, _ in by_drive.items():
                        # 取出该任务下所有尚未扫完且属于同一共享盘的目录，一次性 fast-list 扫干净
                        with self._db_lock:
                            all_pend = self._conn.execute(
                                "SELECT gd_folder_id, rel_dir, depth FROM rapid_job_dirs "
                                "WHERE job_id = ? AND scan_state = 'pending'",
                                (self._job_id,),
                            ).fetchall()
                        roots_u = [
                            (str(r["gd_folder_id"]), str(r["rel_dir"] or ""), int(r["depth"] or 0))
                            for r in all_pend
                            if self._folder_drive_id.get(str(r["gd_folder_id"]), "") == did_u
                        ]
                        if len(roots_u) >= _FAST_LIST_AUTO_THRESHOLD:
                            self._log(
                                f"[hub115-rapid] 检测到共享盘子目录数 ({len(roots_u)}) 超过阈值，自动升级为 fast-list 极速平铺扫描"
                            )
                            st_u = self._fast_list_shared_drive(did_u, roots_u)
                            if st_u != "done":
                                return st_u
                            upgraded = True
                    if upgraded:
                        continue

                wave = pending_rows[:_BFS_WORKERS]
                futs = [
                    pool.submit(
                        self._list_one_folder_all_pages,
                        str(r["gd_folder_id"]),
                        str(r["rel_dir"] or ""),
                        int(r["depth"] or 0),
                        str(r["page_token"] or ""),
                        self._folder_drive_id.get(str(r["gd_folder_id"]), ""),
                    )
                    for r in wave
                ]
                wave_results = [f.result() for f in futs]

                all_cdirs: list[tuple[int, str, str, str, int]] = []
                all_citems: list[tuple[Any, ...]] = []
                done_fids: list[str] = []
                partial_toks: list[tuple[str, str]] = []
                aborted_state = ""
                last_rel = ""

                for res in wave_results:
                    if res["drive_id"]:
                        self._folder_drive_id[res["folder_id"]] = res["drive_id"]
                    for jid_c, cid_c, pid_c, rel_c, d_c, cdid_c in res["child_dirs"]:
                        if cdid_c:
                            self._folder_drive_id[cid_c] = cdid_c
                        all_cdirs.append((jid_c, cid_c, pid_c, rel_c, d_c))
                    all_citems.extend(res["child_items"])
                    if res["done"]:
                        done_fids.append(res["folder_id"])
                        last_rel = res["cur_rel"] or "/"
                    elif res["next_token"]:
                        partial_toks.append((res["next_token"], res["folder_id"]))
                    if res["aborted"] and not aborted_state:
                        aborted_state = res["aborted"]

                with self._db_lock, transaction(self._conn):
                    if all_cdirs:
                        self._conn.executemany(
                            "INSERT OR IGNORE INTO rapid_job_dirs(job_id, gd_folder_id, parent_gd_id, rel_dir, depth, scan_state) "
                            "VALUES (?, ?, ?, ?, ?, 'pending')",
                            all_cdirs,
                        )
                    if all_citems:
                        self._conn.executemany(
                            "INSERT OR IGNORE INTO rapid_job_items("
                            "job_id, gd_id, rel_dir, name, size, sha1, mime, state, reason, updated_at"
                            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            all_citems,
                        )
                    if done_fids:
                        ph = ",".join("?" for _ in done_fids)
                        self._conn.execute(
                            f"UPDATE rapid_job_dirs SET scan_state = 'done', page_token = '' "
                            f"WHERE job_id = ? AND gd_folder_id IN ({ph})",
                            (self._job_id, *done_fids),
                        )
                        self._conn.execute(
                            "UPDATE rapid_jobs SET scanned_dirs = scanned_dirs + ?, current_name = ?, heartbeat_at = ? WHERE id = ?",
                            (len(done_fids), last_rel, int(time.time()), self._job_id),
                        )
                    for tok_p, fid_p in partial_toks:
                        self._conn.execute(
                            "UPDATE rapid_job_dirs SET page_token = ? WHERE job_id = ? AND gd_folder_id = ?",
                            (tok_p, self._job_id, fid_p),
                        )
                    rapid_job_recount(self._conn, self._job_id, in_tx=True)

                if aborted_state:
                    return aborted_state

        self._log(f"[hub115-rapid] 任务 #{self._job_id} 扫描阶段完成 ({time.monotonic() - t_scan0:.2f}s)")
        return "done"


__all__ = ["MAX_SCAN_DEPTH", "sanitize_115_name", "RapidScanner"]
