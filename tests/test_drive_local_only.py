# -*- coding: utf-8 -*-
"""连续滚动后端支持（local_only=1 零回源硬守卫、2000 块上限、B2 cache_rev 指纹、B3 大目录不截断、HTTP 路由解析）离线测试。"""

from __future__ import annotations

import http.client
import json
import logging
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from api115.transport import _POOL as _P115_POOL
from hub115.clouds.gdrive.service import GDriveBrowseService, GDriveServiceError
from hub115.clouds.gdrive.tree_cache import SubtreeSnapshot
from hub115.core.config import load_config
from hub115.core.db import connect, ensure_mapping_row, transaction
from hub115.drive.service import DriveError, DriveService
from hub115.drive.subtree import P115SubtreeSnapshot
from hub115.storages.base import StorageEntry
from hub115.storages.service import StorageBrowseService
from hub115.web.server import COOKIE_NAME, WebApp, _make_handler, _Server


class TestDriveLocalOnly(unittest.TestCase):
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
                conn.execute("UPDATE mappings SET last_run_id = 1, updated_at = '2026-12-28T00:00:00Z' WHERE id = ?", (m.id,))
                for i in range(520):
                    cid = str(20000 + i)
                    nm = f"Movie_{i:04d}"
                    conn.execute(
                        "INSERT INTO master_dirs(cid, mapping_id, parent_cid, name, rel_path, local_rel, local_key, last_seen_run) "
                        "VALUES (?, ?, '1001', ?, ?, ?, ?, 1)",
                        (cid, m.id, nm, nm, nm, nm.lower()),
                    )
        finally:
            conn.close()

    def test_p115_local_only_zero_api_and_409_on_miss(self) -> None:
        def _forbid(*_a, **_k):
            raise AssertionError("local_only=1 严禁构建 115 客户端或发起任何 API 请求")

        with (
            patch.object(_P115_POOL, "send", side_effect=_forbid),
            patch.object(self.drive, "_ensure_client", side_effect=_forbid),
        ):
            # 1) SQLite 索引命中，local_only=1 允许一次拉取 >200（上限 2000）
            res = self.drive.list_dir("1001", offset=0, limit=2000, local_only=True)
            self.assertTrue(res["sqlite_index"])
            self.assertEqual(res["count"], 520)
            self.assertEqual(len(res["items"]), 520)
            rev1 = res["cache_rev"]
            self.assertNotEqual(rev1, "s:0")

            # 2) B2：SQLite 变更后 cache_rev 必须随之变化
            conn = connect(self.cfg.db_path, readonly=False)
            try:
                with transaction(conn):
                    conn.execute("UPDATE mappings SET last_run_id = 2, updated_at = '2026-12-28T01:00:00Z' WHERE name = 'movies'")
            finally:
                conn.close()
            res2 = self.drive.list_dir("1001", offset=0, limit=2000, local_only=True)
            self.assertNotEqual(res2["cache_rev"], rev1)

            # 3) 未命中本地缓存/索引的目录，local_only=1 直接返回 409 local_miss，不打 115
            with self.assertRaises(DriveError) as ctx:
                self.drive.list_dir("999999", offset=0, limit=2000, local_only=True)
            self.assertEqual(ctx.exception.status, 409)
            self.assertTrue(ctx.exception.extra.get("local_miss"))

            # 4) local_only + force 冲突返回 400
            with self.assertRaises(DriveError) as ctx400:
                self.drive.list_dir("1001", force=True, local_only=True)
            self.assertEqual(ctx400.exception.status, 400)

            # 5) search local_only 未命中子树直接返回 409
            with self.assertRaises(DriveError) as ctx_s:
                self.drive.search("999999", "abc", local_only=True)
            self.assertEqual(ctx_s.exception.status, 409)
            self.assertTrue(ctx_s.exception.extra.get("local_miss"))

    def test_subtree_b3_no_200_truncation(self) -> None:
        dirs = [{"id": str(50000 + i), "parent_id": "8888", "name": f"D_{i:04d}", "is_dir": True} for i in range(600)]
        snap = P115SubtreeSnapshot(
            root_cid="8888",
            root_path=[{"cid": "8888", "name": "Big"}],
            dirs=dirs,
            files=[],
            ttl=900.0,
        )
        pg = snap.list_folder("8888", offset=0, limit=2000)
        self.assertEqual(pg["count"], 600)
        self.assertEqual(len(pg["items"]), 600)

    def test_web_route_parses_local_only_query_param(self) -> None:
        log = logging.getLogger(f"test_local_only_http_{id(self)}")
        log.handlers.clear()
        log.addHandler(logging.NullHandler())
        app = WebApp(self.cfg, log)
        self.addCleanup(app.close)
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

        with patch.object(app.drive, "_ensure_client", side_effect=AssertionError("禁止回源")):
            st1, d1 = get_json("/api/drive/list?cid=1001&offset=0&limit=2000&local_only=1")
            self.assertEqual(st1, 200)
            self.assertEqual(len(d1["items"]), 520)

            st2, d2 = get_json("/api/drive/list?cid=999999&offset=0&limit=2000&local_only=1")
            self.assertEqual(st2, 409)
            self.assertTrue(d2.get("local_miss"))

            st3, d3 = get_json("/api/drive/search?cid=999999&q=abc&local_only=1")
            self.assertEqual(st3, 409)
            self.assertTrue(d3.get("local_miss"))


class TestGDriveAndMountLocalOnly(unittest.TestCase):
    def test_gd_local_only_and_mem_cursor_409(self) -> None:
        svc = GDriveBrowseService(MagicMock())
        self.addCleanup(svc.close)
        cli = MagicMock()
        rt = MagicMock()
        rt.name = "GD"
        items = [
            {"id": f"f{i}", "name": f"File_{i:04d}.mkv", "is_dir": False, "size": 100, "mtime": 1700000000, "parents": ["folderA"], "parent_id": "folderA"}
            for i in range(450)
        ]
        snap = SubtreeSnapshot(
            drive_id=1,
            root_folder_id="folderA",
            root_name="A",
            root_path=[{"id": "root", "name": "我的云端硬盘"}, {"id": "folderA", "name": "A"}],
            shared_drive_id="",
            items=items,
            ttl=900.0,
        )
        svc.tree_cache.put_loaded_snapshot(1, "folderA", snap)

        with patch.object(svc, "_get_client", return_value=(cli, rt)):
            res = svc.list_dir(1, folder_id="folderA", limit=2000, local_only=True)
            self.assertEqual(len(res["items"]), 450)
            self.assertFalse(cli.list_folder.called)

            svc.tree_cache.invalidate(1)
            for kw in ({"local_only": True}, {"page_token": "mem:200"}):
                with self.assertRaises(GDriveServiceError) as ctx:
                    svc.list_dir(1, folder_id="folderA", **kw)
                self.assertEqual(ctx.exception.status, 409)
                self.assertTrue(ctx.exception.extra.get("local_miss"))
            self.assertFalse(cli.list_folder.called)

    def test_mount_list_limit_up_to_2000(self) -> None:
        reg = MagicMock()
        rt = MagicMock()
        rt.id = 1
        rt.kind = "local"
        rt.name = "M"
        reg.get_mount_runtime.return_value = rt
        svc = StorageBrowseService(reg, MagicMock())
        self.addCleanup(svc.close)

        drv = MagicMock()
        drv.read_only = False
        drv.backend = "stdlib"
        drv.list_dir.return_value = [
            StorageEntry(name=f"a_{i:04d}.mkv", rel_path=f"a_{i:04d}.mkv", is_dir=False, size=10, mtime=1, ext=".mkv")
            for i in range(1200)
        ]
        with patch.object(svc, "get_driver", return_value=drv):
            res = svc.list_dir(1, "", offset=0, limit=2000)
        self.assertEqual(res["count"], 1200)
        self.assertEqual(len(res["items"]), 1200)


if __name__ == "__main__":
    unittest.main()
