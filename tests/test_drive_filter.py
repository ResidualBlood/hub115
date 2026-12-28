# -*- coding: utf-8 -*-
"""云盘「文件筛选」与跨子目录写操作安全（W1–W6）全量离线单元测试。"""

from __future__ import annotations

import http.client
import json
import logging
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from api115.client import P115ApiClient
from api115.errors import HttpApiError
from api115.transport import _POOL as _P115_POOL
from hub115.backup.rules import BackupRuleError
from hub115.clouds.gdrive.service import GDriveBrowseService, GDriveServiceError
from hub115.clouds.gdrive.tree_cache import SubtreeSnapshot
from hub115.core.config import load_config
from hub115.core.db import connect, ensure_mapping_row, transaction
from hub115.drive.filetypes import (
    CATEGORIES,
    CATEGORY_BY_ID,
    GD_FOLDER_MIME,
    GD_SHORTCUT_MIME,
    FileFilter,
    normalize_suffix,
    parse_file_filter,
)
from hub115.drive.service import DriveConflictError, DriveError, DriveService
from hub115.drive.subtree import P115SubtreeSnapshot
from hub115.storages.base import StorageEntry, StorageError
from hub115.storages.filter_scan import MountFilterScanner
from hub115.storages.registry import MountRuntimeConfig
from hub115.storages.service import StorageBrowseService
from hub115.storages.sftp_driver import SftpStorageDriver
from hub115.web.server import COOKIE_NAME, WebApp, _make_handler, _Server


# ============================================================ 1. 分类口径与后缀规范
class TestFileTypesSpec(unittest.TestCase):
    def test_categories_mutually_exclusive_and_iso_calibrated_as_video(self) -> None:
        seen: dict[str, str] = {}
        for cat in CATEGORIES:
            for ext in cat.extensions:
                self.assertNotIn(ext, seen, f"扩展名 {ext} 重复出现")
                seen[ext] = cat.id
        # 115 真机实测口径：iso 归属 video (type=4)，不在 archive (type=5)
        self.assertIn("iso", CATEGORY_BY_ID["video"].extensions)
        self.assertNotIn("iso", CATEGORY_BY_ID["archive"].extensions)
        self.assertEqual(CATEGORY_BY_ID["video"].type_id, 4)
        self.assertEqual(CATEGORY_BY_ID["archive"].type_id, 5)
        # srt / ass / nfo / strm 不预归类，走「其他」后缀筛选
        for uncat in ("srt", "ass", "nfo", "strm"):
            self.assertNotIn(uncat, seen)

    def test_normalize_suffix_and_parse_filter(self) -> None:
        self.assertEqual(normalize_suffix("mkv"), "mkv")
        self.assertEqual(normalize_suffix(".MKV"), "mkv")
        self.assertEqual(normalize_suffix("  ．SRT "), "srt")  # NFKC 全角点 + 大小写
        self.assertEqual(normalize_suffix(""), "")
        for bad in ("tar.gz", "*.mkv", "mkv,mp4", "mkv;mp4", "a b", "..mkv", "a/b", "x" * 21):
            with self.assertRaises(ValueError, msg=f"应拒绝非法后缀: {bad!r}"):
                normalize_suffix(bad)

        self.assertIsNone(parse_file_filter("", ""))
        self.assertIsNone(parse_file_filter("all", ""))
        f_vid = parse_file_filter("video", "")
        assert f_vid is not None
        self.assertEqual(f_vid.type_id, 4)
        self.assertEqual(f_vid.label, "视频")
        f_suf = parse_file_filter("", ".SRT")
        assert f_suf is not None
        self.assertEqual(f_suf.suffix, "srt")
        self.assertEqual(f_suf.label, ".srt")

        with self.assertRaises(ValueError):
            parse_file_filter("video", "mkv")
        with self.assertRaises(ValueError):
            parse_file_filter("unknown_cat", "")

    def test_gd_native_docs_and_folder_shortcuts(self) -> None:
        f_doc = FileFilter(file_type="doc")
        self.assertTrue(f_doc.matches("预算表", mime="application/vnd.google-apps.spreadsheet"))
        self.assertTrue(
            f_doc.matches(
                "方案快捷方式",
                mime=GD_SHORTCUT_MIME,
                shortcut_target_mime="application/vnd.google-apps.document",
            )
        )
        self.assertFalse(
            f_doc.matches(
                "目录快捷方式.pdf",
                mime=GD_SHORTCUT_MIME,
                shortcut_target_mime=GD_FOLDER_MIME,
            )
        )
        self.assertFalse(f_doc.matches("Folder.pdf", is_dir=True))
        self.assertFalse(f_doc.matches("Folder.pdf", mime=GD_FOLDER_MIME))


# ============================================================ 2. 115 原生分页参数、502 防御与根目录拦截
class TestP115FilterClient(unittest.TestCase):
    def _make_client(self, *, has_open: bool) -> P115ApiClient:
        cli = P115ApiClient.__new__(P115ApiClient)
        cli.open_client = MagicMock() if has_open else None
        cli.cookie_client = MagicMock()
        cli.cookie_client._stable_point = "ok"
        cli._normalize_attr = lambda raw: raw
        return cli

    def test_root_cid_zero_rejected(self) -> None:
        cli = self._make_client(has_open=True)
        with self.assertRaises(ValueError):
            cli.list_filter_page("0", file_type=4)

    def test_open_and_cookie_params_and_raw_next_offset(self) -> None:
        for has_open in (True, False):
            cli = self._make_client(has_open=has_open)
            captured: list[dict] = []

            def _fake_call(op, fn_sel, payload, **_kw):
                captured.append(dict(payload))
                return {
                    "state": True,
                    "cid": "1001",
                    "count": 10,
                    "type": 4,
                    "path": [{"cid": "1001", "name": "Movies"}],
                    "data": [
                        {"fid": "d1", "cid": "1001", "n": "SubDir", "fc": "0"},  # 异常夹带文件夹应跳过但计入 raw_count
                        {"fid": "f1", "cid": "1001", "n": "a.mkv", "s": 100, "pc": "pc1", "sha": "A" * 40},
                        {"fid": "f2", "cid": "1002", "n": "b.iso", "s": 200, "pc": "pc2", "sha": "B" * 40},
                    ],
                }

            target_method = "_call_open" if has_open else "_call_cookie"
            with patch.object(cli, target_method, side_effect=_fake_call):
                res = cli.list_filter_page("1001", file_type=4, offset=0, limit=200, order="file_size", asc=False)
            self.assertEqual(len(captured), 1)
            p = captured[0]
            self.assertEqual(p["cur"], 0)
            self.assertEqual(p["show_dir"], 0)
            self.assertEqual(p["stdir"], 0)
            self.assertEqual(p["record_open_time"], 0)
            self.assertEqual(p["type"], 4)
            self.assertNotIn("suffix", p)
            self.assertEqual(p["o"], "file_size")
            self.assertEqual(p["asc"], 0)
            self.assertEqual(len(res["items"]), 2)
            # next_offset 按服务端原始返回条数（3）推进，而非过滤后条数（2）
            self.assertEqual(res["raw_count"], 3)
            self.assertEqual(res["next_offset"], 3)
            self.assertTrue(res["has_more"])

    def test_502_guard_when_server_ignores_filter_params(self) -> None:
        cli = self._make_client(has_open=True)

        # 1) type 回显不一致 -> 502
        with patch.object(
            cli,
            "_call_open",
            return_value={"state": True, "cid": "1001", "count": 1, "type": 0, "data": []},
        ):
            with self.assertRaises(HttpApiError) as ctx:
                cli.list_filter_page("1001", file_type=4)
            self.assertEqual(ctx.exception.status_code, 502)

        # 2) suffix 模式返回不匹配后缀文件 -> 502
        with patch.object(
            cli,
            "_call_open",
            return_value={
                "state": True,
                "cid": "1001",
                "count": 1,
                "suffix": "mkv",
                "data": [{"fid": "f1", "cid": "1001", "n": "cover.jpg", "s": 10, "pc": "p1", "sha": "C" * 40}],
            },
        ):
            with self.assertRaises(HttpApiError) as ctx2:
                cli.list_filter_page("1001", suffix="mkv")
            self.assertEqual(ctx2.exception.status_code, 502)

        # 4) L4：名为 .nfo 的前导点文件不应触发后缀护栏 502
        with patch.object(
            cli,
            "_call_open",
            return_value={
                "state": True,
                "cid": "1001",
                "count": 1,
                "suffix": "nfo",
                "data": [{"fid": "f9", "cid": "1001", "n": ".nfo", "s": 10, "pc": "p9", "sha": "9" * 40}],
            },
        ):
            r_dot = cli.list_filter_page("1001", suffix="nfo")
            self.assertEqual(len(r_dot["items"]), 1)

        # 3) 无 type 回显但返回超半数其他分类文件 -> 502
        spec_vid = FileFilter(file_type="video")
        with patch.object(
            cli,
            "_call_open",
            return_value={
                "state": True,
                "cid": "1001",
                "count": 3,
                "data": [
                    {"fid": "f1", "cid": "1001", "n": "1.jpg", "s": 10, "pc": "p1", "sha": "1" * 40},
                    {"fid": "f2", "cid": "1001", "n": "2.mp3", "s": 10, "pc": "p2", "sha": "2" * 40},
                    {"fid": "f3", "cid": "1001", "n": "3.mkv", "s": 10, "pc": "p3", "sha": "3" * 40},
                ],
            },
        ):
            with self.assertRaises(HttpApiError) as ctx3:
                cli.list_filter_page("1001", file_type=4, other_category_exts=spec_vid.other_category_exts)
            self.assertEqual(ctx3.exception.status_code, 502)


# ============================================================ 3. DriveService 子树筛选、SQLite 陷阱、缓存与 W1–W4
class TestDriveServiceFilterAndWrites(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(self._td.name)
        cookie = self.tmp / "cookie.txt"
        cookie.write_text("UID=900000001_A1_1; CID=c; SEID=s", encoding="utf-8")
        movies_root = self.tmp / "strm" / "movies"
        movies_root.mkdir(parents=True, exist_ok=True)
        cfg_path = self.tmp / "config.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "base_url": "http://127.0.0.1:8098",
                    "db_path": str(self.tmp / "data" / "hub115.db"),
                    "log_dir": str(self.tmp / "logs"),
                    "account": {"cookie_path": str(cookie), "cookie_only": True},
                    "life": {"enabled": False},
                    "emby": {"enabled": False},
                    "proxy": {"vault_key_path": str(self.tmp / "vault.key")},
                    "mappings": [
                        {
                            "name": "movies",
                            "cloud": "/Media/Movies",
                            "local_root": str(movies_root),
                            "enabled": True,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.cfg = load_config(cfg_path)
        self.drive = DriveService(lambda: self.cfg)
        self.addCleanup(self.drive.close)

        conn = connect(self.cfg.db_path, readonly=False)
        try:
            m = ensure_mapping_row(
                conn,
                name="movies",
                cloud_cid="1001",
                cloud_path="/Media/Movies",
                local_root=str(movies_root),
                emby_root="",
            )
            with transaction(conn):
                conn.execute("UPDATE mappings SET last_run_id = 1 WHERE id = ?", (m.id,))
                conn.execute(
                    "INSERT INTO master_dirs(cid, mapping_id, parent_cid, name, rel_path, local_rel, local_key, last_seen_run) "
                    "VALUES ('1010', ?, '1001', 'SubA', 'SubA', 'SubA', 'suba', 1)",
                    (m.id,),
                )
                conn.execute(
                    "INSERT INTO master_files(fid, mapping_id, parent_cid, name, rel_path, local_rel, local_key, size, mtime, pickcode, sha1, ext, file_type, state, first_seen_run, last_seen_run, updated_at) "
                    "VALUES ('5001', ?, '1010', 'only_synced.mkv', 'SubA/only_synced.mkv', 'SubA/only_synced.strm', 'suba/only_synced.mkv', 1000, 1700000001, 'pc5001', ?, '.mkv', 'video', 'synced', 1, 1, '2026-12-28T00:00:00Z')",
                    (m.id, "A" * 40),
                )
        finally:
            conn.close()

    def _seed_subtree(self) -> P115SubtreeSnapshot:
        snap = P115SubtreeSnapshot(
            root_cid="2000",
            root_path=[{"cid": "2000", "name": "Archive"}],
            dirs=[
                {"id": "2001", "parent_id": "2000", "name": "DirA", "is_dir": True},
                {"id": "2002", "parent_id": "2001", "name": "DeepB", "is_dir": True},
                {"id": "2003", "parent_id": "2000", "name": "DirC", "is_dir": True},
            ],
            files=[
                {"id": "3001", "parent_id": "2000", "name": "root.mkv", "size": 500, "mtime": 100, "pickcode": "p1", "sha1": "1" * 40},
                {"id": "3002", "parent_id": "2001", "name": "poster.jpg", "size": 50, "mtime": 300, "pickcode": "p2", "sha1": "2" * 40},
                {"id": "3003", "parent_id": "2002", "name": "movie.iso", "size": 9000, "mtime": 200, "pickcode": "p3", "sha1": "3" * 40},
                {"id": "3004", "parent_id": "2003", "name": "poster.jpg", "size": 60, "mtime": 400, "pickcode": "p4", "sha1": "4" * 40},
                {"id": "3005", "parent_id": "2002", "name": "sub.SRT", "size": 10, "mtime": 50, "pickcode": "p5", "sha1": "5" * 40},
            ],
            ttl=900.0,
        )
        self.drive.subtree_cache.put_loaded_snapshot("2000", snap)
        return snap

    def test_subtree_filter_sort_rel_nodes_rev_dirty_and_cooldown(self) -> None:
        snap = self._seed_subtree()
        with patch.object(_P115_POOL, "send", side_effect=AssertionError("子树命中严禁发网")), \
             patch.object(self.drive, "_ensure_client", side_effect=AssertionError("子树命中严禁建客户端")):
            # 1) 递归筛选视频（含 iso），按大小降序
            res = self.drive.list_filtered("2000", FileFilter(file_type="video"), order="file_size", asc=False, local_only=True)
            self.assertEqual(res["filter_source"], "tree")
            self.assertTrue(res["recursive"])
            self.assertEqual([x["id"] for x in res["items"]], ["3003", "3001"])
            # rel_nodes 准确反映相对路径
            self.assertEqual(res["items"][0]["rel_nodes"], [{"cid": "2001", "name": "DirA"}, {"cid": "2002", "name": "DeepB"}])
            self.assertEqual(res["items"][1]["rel_nodes"], [])

            # 2) 按后缀筛选（大小写不敏感）
            res_srt = self.drive.list_filtered("2000", FileFilter(suffix="srt"), local_only=True)
            self.assertEqual([x["id"] for x in res_srt["items"]], ["3005"])

            # 3) 冷却期间干净子树依然可用（0 API）
            self.drive._cooldown_until = time.monotonic() + 300.0
            res_cd = self.drive.list_filtered("2000", FileFilter(file_type="image"))
            self.assertEqual(res_cd["count"], 2)
            self.drive._cooldown_until = 0.0

            # 4) rev 变化后筛选排序缓存必须失效
            snap.apply_rename("3005", "renamed.ass")
            res_srt2 = self.drive.list_filtered("2000", FileFilter(suffix="srt"), local_only=True)
            self.assertEqual(res_srt2["count"], 0)

            # 5) 子树标脏后不得再使用树结果，local_only 返回 409
            snap.mark_dirty(["2002"])
            with self.assertRaises(DriveError) as ctx_d:
                self.drive.list_filtered("2000", FileFilter(file_type="video"), local_only=True)
            self.assertEqual(ctx_d.exception.status, 409)
            self.assertTrue(ctx_d.exception.extra.get("local_miss"))

    def test_root_cid_zero_rejected_in_drive_service(self) -> None:
        with self.assertRaises(DriveError) as ctx:
            self.drive.list_filtered("0", FileFilter(file_type="video"))
        self.assertEqual(ctx.exception.status, 400)

    def test_sqlite_not_used_as_filter_source_and_cache_evicted_on_write(self) -> None:
        # 映射目录 1001 在 SQLite 有 master_files，但无子树缓存 -> 必须走 live，不能从 SQLite 漏文件返回
        fake_api = MagicMock()
        fake_api.list_filter_page.return_value = {
            "cid": "1001",
            "count": 2,
            "raw_count": 2,
            "path": [{"cid": "1001", "name": "Movies"}],
            "items": [
                {"id": "5001", "parent_id": "1010", "name": "only_synced.mkv", "is_dir": False, "size": 1000, "mtime": 1, "pickcode": "p1", "sha1": "A" * 40},
                {"id": "5002", "parent_id": "1010", "name": "unsynced.mkv", "is_dir": False, "size": 2000, "mtime": 2, "pickcode": "p2", "sha1": "B" * 40},
            ],
            "offset": 0,
            "limit": 200,
            "next_offset": 2,
            "has_more": False,
        }
        with patch.object(self.drive, "_ensure_client", return_value=(fake_api, None)):
            r1 = self.drive.list_filtered("1001", FileFilter(file_type="video"))
            self.assertEqual(r1["filter_source"], "live")
            self.assertEqual(len(r1["items"]), 2)
            self.assertEqual(fake_api.list_filter_page.call_count, 1)

            # 同参数二次命中缓存（不增 API）
            r2 = self.drive.list_filtered("1001", FileFilter(file_type="video"))
            self.assertTrue(r2["from_cache"])
            self.assertEqual(fake_api.list_filter_page.call_count, 1)

            # 深层无关子目录写操作失效 -> "f" 前缀筛选缓存必须无条件淘汰
            self.drive.cache.invalidate_cids(["999999"])
            r3 = self.drive.list_filtered("1001", FileFilter(file_type="video"))
            self.assertFalse(r3["from_cache"])
            self.assertEqual(fake_api.list_filter_page.call_count, 2)

    def test_w1_w2_rehydrate_deep_items_and_search_register(self) -> None:
        self._seed_subtree()
        # W2: 子树搜索必须把命中项登记到 ItemRegistry
        self.drive.registry._items.clear()
        sres = self.drive.search("2000", "movie.iso", local_only=True)
        self.assertEqual(len(sres["items"]), 1)
        self.assertIsNotNone(self.drive.registry.get("3003"))

        # W1: 清空 registry 后，跨 3 个深层目录条目的 _get_items_or_rehydrate 仍可 0-API 找回（含 SQLite 5001）
        self.drive.registry._items.clear()
        with patch.object(self.drive, "_ensure_client", side_effect=AssertionError("W1 应 0-API 回填")):
            items, missing = self.drive._get_items_or_rehydrate(["3001", "3003", "3004", "5001"], "2000")
        self.assertEqual(missing, [])
        self.assertEqual({x["id"] for x in items}, {"3001", "3003", "3004", "5001"})

    def test_w3_parent_path_live_cap_20_rejects_with_409(self) -> None:
        # 21 个完全未缓存的父目录 -> 预检直接 409，0 次 get_dir_ancestors 调用
        items = [{"id": f"f{i}", "parent_id": str(80000 + i), "name": f"v{i}.mkv"} for i in range(21)]
        with patch.object(self.drive, "_fetch_dir_path_live", side_effect=AssertionError("超 20 严禁发任何 live 请求")):
            with self.assertRaises(DriveConflictError) as ctx:
                self.drive._resolve_item_parent_paths(items, "79999")
            self.assertEqual(ctx.exception.status, 409)
            self.assertIn("分批", str(ctx.exception))

    def test_w4_move_and_copy_deduplicate_same_batch_names(self) -> None:
        self._seed_subtree()
        self.drive.registry.remember_dir_path("9000", [{"cid": "9000", "name": "Dst"}])
        # 选中两个不同目录下的同名 poster.jpg（3002 在 2001，3004 在 2003）
        self.drive.list_filtered("2000", FileFilter(file_type="image"), local_only=True)

        fake_api = MagicMock()
        fake_api.has_open = True
        fake_api.list_dir_page.return_value = {"items": []}
        fake_api.batch_copy.return_value = {"copied_fids": ["3002"]}
        fake_api.batch_move.return_value = {"moved_fids": ["3002"], "skipped_conflicts": []}

        with patch.object(self.drive, "_ensure_client", return_value=(fake_api, None)):
            rc = self.drive.copy(fids=["3002", "3004"], from_cid="2000", dst_cid="9000")
            # 仅发送首个 poster.jpg，第二个计入 skipped_conflicts
            fake_api.batch_copy.assert_called_once_with(["3002"], "9000", nodupli=1)
            self.assertEqual(rc["cloud"]["skipped_conflicts"], ["poster.jpg"])

            rm = self.drive.move(fids=["3002", "3004"], from_cid="2000", dst_cid="9000")
            fake_api.batch_move.assert_called_once_with(["3002"], "9000", check_conflict=True)
            self.assertEqual(rm["cloud"]["skipped_conflicts"], ["poster.jpg"])

    def test_s2_move_dedup_confirmation_uses_pre_dedup_count(self) -> None:
        # 选两个不同父目录下的同名文件移出受控目录触发确认阈值 -> 前端提示输入 DELETE，服务端也必须认可 DELETE
        self.drive.registry.remember_dir_path("1001", [{"cid": "1001", "name": "Movies"}])
        self.drive.registry.remember_dir_path("1010", [{"cid": "1001", "name": "Movies"}, {"cid": "1010", "name": "SubA"}])
        self.drive.registry.remember_dir_path("1011", [{"cid": "1001", "name": "Movies"}, {"cid": "1011", "name": "SubB"}])
        self.drive.registry.remember_dir_path("9000", [{"cid": "9000", "name": "Outside"}])
        self.drive.registry.remember_items(
            [
                {"id": "5001", "parent_id": "1010", "name": "same.mkv", "is_dir": False, "size": 1000, "sha1": "A" * 40, "pickcode": "p1"},
                {"id": "5002", "parent_id": "1011", "name": "same.mkv", "is_dir": False, "size": 1000, "sha1": "B" * 40, "pickcode": "p2"},
            ],
            fallback_pid="1001",
        )
        fake_api = MagicMock()
        fake_api.batch_move.return_value = {"moved_fids": ["5001"], "skipped_conflicts": []}
        with patch.object(self.drive, "_ensure_client", return_value=(fake_api, None)), \
             patch("hub115.drive.service.preview_delete_impact", return_value={"local": {"strm": 999}, "need_typed": True, "blocked": []}):
            res = self.drive.move(
                fids=["5001", "5002"],
                from_cid="1001",
                dst_cid="9000",
                confirm_local=999,
                confirm_text="DELETE",
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["cloud"]["done"], ["5001"])
            self.assertEqual(res["cloud"]["skipped_conflicts"], ["same.mkv"])


# ============================================================ 4. W5 SFTP 防覆盖 & W6 跨存储重名拦截
class TestSftpAndTransferSafety(unittest.TestCase):
    def test_w5_sftp_paramiko_and_cli_refuse_overwrite_with_409(self) -> None:
        rt = MountRuntimeConfig(
            id=1,
            kind="sftp",
            name="sftp1",
            host="127.0.0.1",
            port=22,
            share="",
            root_path="/data",
            auth_kind="password",
            user="u",
            password="p",
            private_key="",
            passphrase="",
            options={"read_only": False},
            status="ok",
            last_error="",
            quota={},
            enabled=True,
        )
        # Paramiko 后端：lstat 命中目标 -> 409，绝不调 posix_rename / rename
        drv = SftpStorageDriver(rt)
        drv.backend = "paramiko"
        fake_sftp = MagicMock()
        fake_sftp.lstat.return_value = MagicMock()
        with patch.object(drv, "_get_sftp", return_value=(MagicMock(), fake_sftp)):
            with self.assertRaises(StorageError) as ctx1:
                drv.rename("a/1.mkv", "2.mkv")
            self.assertEqual(ctx1.exception.status, 409)
            with self.assertRaises(StorageError) as ctx2:
                drv.move("a/1.mkv", "b")
            self.assertEqual(ctx2.exception.status, 409)
        fake_sftp.posix_rename.assert_not_called()
        fake_sftp.rename.assert_not_called()

        # Paramiko 目标不存在 -> 调用标准 sftp.rename（不调 posix_rename）
        fake_sftp.lstat.side_effect = FileNotFoundError()
        with patch.object(drv, "_get_sftp", return_value=(MagicMock(), fake_sftp)):
            out = drv.move("a/1.mkv", "b")
        self.assertEqual(out, "b/1.mkv")
        fake_sftp.posix_rename.assert_not_called()
        fake_sftp.rename.assert_called_once()

        # CLI 后端（SSH 存在）：目标存在 -> 409
        drv_cli = SftpStorageDriver(rt)
        drv_cli.backend = "cli"
        drv_cli._ssh_bin = "/usr/bin/ssh"
        with patch.object(drv_cli, "_ssh_exec_bytes", return_value=b"EXISTS\n"):
            with self.assertRaises(StorageError) as ctx3:
                drv_cli.move("a/1.mkv", "b")
            self.assertEqual(ctx3.exception.status, 409)

        # M11：internal-sftp 禁 shell 账号导致 SSH 预检失败 -> 回退至 list_dir 检查；存在报 409，不存在允许改名，list_dir 也失败才报 502
        with patch.object(drv_cli, "_ssh_exec_bytes", side_effect=RuntimeError("shell disabled")), \
             patch.object(drv_cli, "list_dir", return_value=[StorageEntry(name="2.mkv", rel_path="a/2.mkv", is_dir=False)]):
            with self.assertRaises(StorageError) as ctx4:
                drv_cli.rename("a/1.mkv", "2.mkv")
            self.assertEqual(ctx4.exception.status, 409)

        with patch.object(drv_cli, "_ssh_exec_bytes", side_effect=RuntimeError("shell disabled")), \
             patch.object(drv_cli, "list_dir", return_value=[]), \
             patch.object(drv_cli, "_sftp_batch") as mock_batch:
            self.assertEqual(drv_cli.rename("a/1.mkv", "2.mkv"), "a/2.mkv")
            mock_batch.assert_called_once()

        with patch.object(drv_cli, "_ssh_exec_bytes", side_effect=RuntimeError("shell disabled")), \
             patch.object(drv_cli, "list_dir", side_effect=RuntimeError("sftp down")):
            with self.assertRaises(StorageError) as ctx5:
                drv_cli.rename("a/1.mkv", "2.mkv")
            self.assertEqual(ctx5.exception.status, 502)

        # 无 ssh 二进制（纯 sftp 后端）预检同样生效
        drv_pure = SftpStorageDriver(rt)
        drv_pure.backend = "cli"
        drv_pure._ssh_bin = ""
        with patch.object(drv_pure, "list_dir", return_value=[StorageEntry(name="1.mkv", rel_path="b/1.mkv", is_dir=False)]):
            with self.assertRaises(StorageError) as ctx6:
                drv_pure.move("a/1.mkv", "b")
            self.assertEqual(ctx6.exception.status, 409)

    def test_w6_drive_create_transfer_rejects_duplicate_top_names_409(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        tmp = Path(td.name)
        cookie = tmp / "cookie.txt"
        cookie.write_text("UID=900000001_A1_1; CID=c; SEID=s", encoding="utf-8")
        cfg_path = tmp / "config.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "base_url": "http://127.0.0.1:8098",
                    "db_path": str(tmp / "data" / "hub115.db"),
                    "log_dir": str(tmp / "logs"),
                    "account": {"cookie_path": str(cookie), "cookie_only": True},
                    "life": {"enabled": False},
                    "emby": {"enabled": False},
                    "proxy": {"vault_key_path": str(tmp / "vault.key")},
                }
            ),
            encoding="utf-8",
        )
        cfg = load_config(cfg_path)
        log = logging.getLogger(f"test_w6_{id(self)}")
        log.handlers.clear()
        log.addHandler(logging.NullHandler())
        app = WebApp(cfg, log)
        self.addCleanup(app.close)

        with self.assertRaises(BackupRuleError) as ctx:
            app.drive_create_transfer(
                {
                    "mode": "move",
                    "conflict": "replace",
                    "src": {"kind": "115", "cid": "2000", "path": "/Archive"},
                    "dst": {"kind": "115", "cid": "9000", "path": "/Dst"},
                    "items": [
                        {"id": "3002", "fid": "3002", "name": "poster.jpg", "is_dir": False, "size": 50},
                        {"id": "3004", "fid": "3004", "name": "POSTER.JPG", "is_dir": False, "size": 60},
                    ],
                }
            )
        self.assertEqual(ctx.exception.status, 409)
        self.assertIn("poster.jpg", str(ctx.exception).lower())

    def test_w6_transfer_engine_distinguishes_same_dir_vs_cross_selection(self) -> None:
        from hub115.backup.transfer_engine import UniversalTransferEngine

        eng = UniversalTransferEngine.__new__(UniversalTransferEngine)
        eng._src_ep = {"kind": "115", "id": "2000"}
        eng._dst_ep = {"kind": "local", "id": ""}
        eng._dir_mode = "keep_root"
        eng._read_control = lambda: ""
        eng._filter = MagicMock()
        eng._filter.evaluate_file.return_value = (True, "")
        eng._api115_src = MagicMock()
        eng._api115 = eng._api115_src

        # 1) 单个选中目录内部含大小写同名文件 -> 不误杀
        eng._selected_items = [{"id": "d1", "fid": "d1", "name": "Show", "is_dir": True}]
        eng._scan_115_source_fast = lambda _api, _fid, _nm: (
            "done",
            [
                {"src_id": "1", "rel_dir": "Show", "name": "Readme.txt", "size": 10, "sha1": "", "mtime": 1, "state": "pending", "reason": ""},
                {"src_id": "2", "rel_dir": "Show", "name": "readme.txt", "size": 12, "sha1": "", "mtime": 1, "state": "pending", "reason": ""},
            ],
        )
        st_ok, fl_ok = eng._scan_selected_source()
        self.assertEqual(st_ok, "done")
        self.assertEqual(len(fl_ok), 2)

        # 2) 两个不同顶层选中文件落入同一目标名 -> 必须拦截防覆盖
        eng._selected_items = [
            {"id": "1", "fid": "1", "pickcode": "p1", "name": "poster.jpg", "is_dir": False, "size": 10},
            {"id": "2", "fid": "2", "pickcode": "p2", "name": "POSTER.JPG", "is_dir": False, "size": 20},
        ]
        with self.assertRaises(RuntimeError) as ctx_dup:
            eng._scan_selected_source()
        self.assertIn("重名", str(ctx_dup.exception))


# ============================================================ 5. GD 树递归 / 当前目录 / 空页翻页
class TestGDriveFilter(unittest.TestCase):
    def test_gd_tree_recursive_and_dir_empty_page_token(self) -> None:
        svc = GDriveBrowseService(MagicMock())
        self.addCleanup(svc.close)
        cli = MagicMock()
        rt = MagicMock()
        rt.name = "MyGD"

        # 1) 树命中：递归筛选 + mem:N 游标 + rel_nodes
        snap = SubtreeSnapshot(
            drive_id=1,
            root_folder_id="rootA",
            root_name="RootA",
            root_path=[{"id": "root", "name": "我的云端硬盘"}, {"id": "rootA", "name": "RootA"}],
            shared_drive_id="",
            items=[
                {"id": "sub1", "name": "Sub1", "is_dir": True, "mime": GD_FOLDER_MIME, "parents": ["rootA"]},
                {"id": "v1", "name": "a.mkv", "is_dir": False, "size": 100, "mtime": 1, "parents": ["rootA"]},
                {"id": "v2", "name": "b.iso", "is_dir": False, "size": 200, "mtime": 2, "parents": ["sub1"]},
                {"id": "d1", "name": "Sheet", "is_dir": False, "mime": "application/vnd.google-apps.spreadsheet", "parents": ["sub1"]},
            ],
            ttl=900.0,
        )
        svc.tree_cache.put_loaded_snapshot(1, "rootA", snap)
        with patch.object(svc, "_get_client", return_value=(cli, rt)):
            r_tree = svc.list_dir(1, folder_id="rootA", limit=1, local_only=True, file_filter=FileFilter(file_type="video"))
            self.assertEqual(r_tree["filter_source"], "tree")
            self.assertTrue(r_tree["recursive"])
            self.assertEqual(r_tree["count"], 2)
            self.assertEqual(r_tree["next_page_token"], "mem:1")
            r_tree2 = svc.list_dir(
                1,
                folder_id="rootA",
                page_token="mem:1",
                limit=10,
                local_only=True,
                file_filter=FileFilter(file_type="video"),
            )
            self.assertEqual(r_tree2["items"][0]["id"], "v2")
            self.assertEqual(r_tree2["items"][0]["rel_nodes"][0]["name"], "Sub1")
            self.assertFalse(cli.list_folder.called)

            # 2) 未建树：最多消费 5 个上游页；即便 5 页均 0 匹配但仍有 token，has_more 仍为 True
            svc.tree_cache.invalidate(1)
            cli.list_folder.side_effect = [
                {"items": [{"id": f"j{i}", "name": f"img{i}.jpg", "is_dir": False, "parents": ["rootA"]}], "next_page_token": f"tok{i + 1}", "thumbs": {}}
                for i in range(6)
            ]
            cli.get_file.return_value = {"id": "rootA", "name": "RootA", "parents": ["root"]}
            r_dir = svc.list_dir(1, folder_id="rootA", limit=20, file_filter=FileFilter(file_type="video"))
            self.assertEqual(cli.list_folder.call_count, 5)
            self.assertEqual(r_dir["filter_source"], "dir")
            self.assertFalse(r_dir["recursive"])
            self.assertIsNone(r_dir["count"])
            self.assertEqual(r_dir["items"], [])
            self.assertEqual(r_dir["next_page_token"], "tok5")
            self.assertTrue(r_dir["has_more"])


# ============================================================ 6. 挂载存储后台有界扫描器
class TestMountFilterScanner(unittest.TestCase):
    def test_limits_symlink_loop_subdir_error_and_ls_gen_invalidation(self) -> None:
        scanner = MountFilterScanner(
            wait_sec=2.0,
            local_limits={"max_time": 5.0, "max_entries": 100, "max_dirs": 10, "max_depth": 2},
        )
        self.addCleanup(scanner.close)

        tree = {
            "": [
                StorageEntry(name="a.mkv", rel_path="a.mkv", is_dir=False, size=10, mtime=1, ext=".mkv"),
                StorageEntry(name="tmp.mkv.hub115.part", rel_path="tmp.mkv.hub115.part", is_dir=False, size=5, mtime=1, ext=".part"),
                StorageEntry(name="sym_loop", rel_path="sym_loop", is_dir=True, is_link=True),
                StorageEntry(name="broken", rel_path="broken", is_dir=True),
                StorageEntry(name="d1", rel_path="d1", is_dir=True),
            ],
            "d1": [
                StorageEntry(name="b.mkv", rel_path="d1/b.mkv", is_dir=False, size=20, mtime=2, ext=".mkv"),
                StorageEntry(name="d2", rel_path="d1/d2", is_dir=True),
            ],
            "d1/d2": [
                StorageEntry(name="c.mkv", rel_path="d1/d2/c.mkv", is_dir=False, size=30, mtime=3, ext=".mkv"),
                StorageEntry(name="d3_too_deep", rel_path="d1/d2/d3_too_deep", is_dir=True),
            ],
        }
        calls: list[str] = []
        drv = MagicMock()
        drv.kind = "local"
        drv.read_only = False
        drv.backend = "stdlib"

        def _ls(rel: str):
            calls.append(rel)
            if rel == "broken":
                raise PermissionError("denied")
            return list(tree.get(rel, []))

        drv.list_dir.side_effect = _ls
        gen = [1]

        res = scanner.list_filtered(
            mount_id=1,
            mount_kind="local",
            mount_name="Local",
            drv=drv,
            root_rel="",
            spec=FileFilter(file_type="video"),
            get_gen=lambda _m: gen[0],
        )
        self.assertFalse(res["scanning"])
        self.assertTrue(res["partial"])  # broken 子目录失败 + d3 超深度
        self.assertNotIn("sym_loop", calls)
        self.assertNotIn("d1/d2/d3_too_deep", calls)
        self.assertEqual([x["name"] for x in res["items"]], ["a.mkv", "b.mkv", "c.mkv"])
        self.assertEqual(res["items"][2]["rel_nodes"], [{"cid": "d1", "name": "d1"}, {"cid": "d1/d2", "name": "d2"}])

        # 切换分类复用全量文件快照（0 次新 list_dir），且支持叠加 q
        prev_calls = len(calls)
        res_q = scanner.list_filtered(
            mount_id=1,
            mount_kind="local",
            mount_name="Local",
            drv=drv,
            root_rel="",
            spec=FileFilter(suffix="mkv"),
            get_gen=lambda _m: gen[0],
            q="b",
            local_only=True,
        )
        self.assertEqual(len(calls), prev_calls)
        self.assertEqual([x["name"] for x in res_q["items"]], ["b.mkv"])

        # 写操作递增 ls_gen -> 快照立即失效，local_only 报 409
        gen[0] = 2
        with self.assertRaises(StorageError) as ctx409:
            scanner.list_filtered(
                mount_id=1,
                mount_kind="local",
                mount_name="Local",
                drv=drv,
                root_rel="",
                spec=FileFilter(file_type="video"),
                get_gen=lambda _m: gen[0],
                local_only=True,
            )
        self.assertEqual(ctx409.exception.status, 409)
        self.assertTrue(ctx409.exception.extra.get("local_miss"))

    def test_slow_driver_returns_scanning_singleflight_and_429_when_full(self) -> None:
        scanner = MountFilterScanner(max_workers=2, wait_sec=0.15)
        self.addCleanup(scanner.close)
        gate = threading.Event()

        def _slow_drv():
            d = MagicMock()
            d.kind = "sftp"
            d.read_only = False
            d.backend = "paramiko"
            d.list_dir.side_effect = lambda _rel: (gate.wait(5.0), [StorageEntry(name="x.mkv", rel_path="x.mkv", is_dir=False, size=1, mtime=1, ext=".mkv")])[1]
            return d

        d1, d2, d3 = _slow_drv(), _slow_drv(), _slow_drv()
        t0 = time.monotonic()
        r1 = scanner.list_filtered(mount_id=1, mount_kind="sftp", mount_name="S1", drv=d1, root_rel="", spec=FileFilter(file_type="video"), get_gen=lambda _: 0, offset=200)
        elapsed = time.monotonic() - t0
        self.assertTrue(r1["scanning"])
        # M8：扫描中响应保留当前 offset 且 has_more=True，防止翻页途中快照过期被误判结束
        self.assertEqual(r1["next_offset"], 200)
        self.assertTrue(r1["has_more"])
        self.assertLess(elapsed, 1.0)

        # 同目录单飞复用，不占第二个槽
        r1_dup = scanner.list_filtered(mount_id=1, mount_kind="sftp", mount_name="S1", drv=d1, root_rel="", spec=FileFilter(file_type="video"), get_gen=lambda _: 0)
        self.assertTrue(r1_dup["scanning"])

        # 第二个槽被 mount 2 占用
        r2 = scanner.list_filtered(mount_id=2, mount_kind="sftp", mount_name="S2", drv=d2, root_rel="", spec=FileFilter(file_type="video"), get_gen=lambda _: 0)
        self.assertTrue(r2["scanning"])

        # 第三个并发扫描 -> 立即 429
        with self.assertRaises(StorageError) as ctx429:
            scanner.list_filtered(mount_id=3, mount_kind="sftp", mount_name="S3", drv=d3, root_rel="", spec=FileFilter(file_type="video"), get_gen=lambda _: 0)
        self.assertEqual(ctx429.exception.status, 429)

        gate.set()
        # 等待释放后再次轮询应直接拿到最终快照
        time.sleep(0.1)
        r1_done = scanner.list_filtered(mount_id=1, mount_kind="sftp", mount_name="S1", drv=d1, root_rel="", spec=FileFilter(file_type="video"), get_gen=lambda _: 0)
        self.assertFalse(r1_done["scanning"])
        self.assertEqual(r1_done["count"], 1)


# ============================================================ 7. Web 路由契约与 400 非法组合
class TestWebFilterRoutes(unittest.TestCase):
    def test_four_list_routes_validation_and_contract(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        tmp = Path(td.name)
        cookie = tmp / "cookie.txt"
        cookie.write_text("UID=900000001_A1_1; CID=c; SEID=s", encoding="utf-8")
        cfg_path = tmp / "config.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "base_url": "http://127.0.0.1:8098",
                    "db_path": str(tmp / "data" / "hub115.db"),
                    "log_dir": str(tmp / "logs"),
                    "account": {"cookie_path": str(cookie), "cookie_only": True},
                    "life": {"enabled": False},
                    "emby": {"enabled": False},
                    "proxy": {"vault_key_path": str(tmp / "vault.key")},
                }
            ),
            encoding="utf-8",
        )
        cfg = load_config(cfg_path)
        log = logging.getLogger(f"test_web_flt_{id(self)}")
        log.handlers.clear()
        log.addHandler(logging.NullHandler())
        app = WebApp(cfg, log)
        self.addCleanup(app.close)

        snap = P115SubtreeSnapshot(
            root_cid="2000",
            root_path=[{"cid": "2000", "name": "Movies"}],
            dirs=[],
            files=[{"id": "3001", "parent_id": "2000", "name": "clip.mkv", "size": 100, "mtime": 1, "pickcode": "p1", "sha1": "1" * 40}],
            ttl=900.0,
        )
        app.drive.subtree_cache.put_loaded_snapshot("2000", snap)

        srv = _Server(("127.0.0.1", 0), _make_handler(app, verbose=False))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        port = srv.server_address[1]
        cookie_hdr = f"{COOKIE_NAME}={app.auth.issue_token(1)}"

        def get_json(path: str) -> tuple[int, dict]:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                c.request("GET", path, headers={"Cookie": cookie_hdr})
                r = c.getresponse()
                return r.status, json.loads(r.read().decode("utf-8"))
            finally:
                c.close()

        # 正常 115 子树筛选
        st, d = get_json("/api/drive/list?cid=2000&file_type=video&local_only=1")
        self.assertEqual(st, 200)
        self.assertEqual(d["filter_source"], "tree")
        self.assertEqual(d["filter"]["file_type"], "video")
        self.assertEqual(len(d["items"]), 1)

        # 115 根目录不允许全盘递归筛选 -> 400
        st0, _ = get_json("/api/drive/list?cid=0&file_type=video")
        self.assertEqual(st0, 400)

        # file_type + suffix 同时传 -> 400
        st1, _ = get_json("/api/drive/list?cid=2000&file_type=video&suffix=mkv")
        self.assertEqual(st1, 400)

        # filter + dirs_only -> 400
        st2, _ = get_json("/api/drive/list?cid=2000&file_type=video&dirs_only=1")
        self.assertEqual(st2, 400)

        # local_only + force -> 400
        st3, _ = get_json("/api/drive/list?cid=2000&file_type=video&local_only=1&force=1")
        self.assertEqual(st3, 400)

        # 非法后缀 -> 400
        st4, _ = get_json("/api/drive/list?cid=2000&suffix=mkv,mp4")
        self.assertEqual(st4, 400)


if __name__ == "__main__":
    unittest.main()
