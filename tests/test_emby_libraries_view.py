# -*- coding: utf-8 -*-
"""媒体库页：Emby 库与映射按目录包含关系关联（真实 WebApp + SQLite，Emby 库列表用桩）。"""

from __future__ import annotations

import json
import logging
import tempfile
import unittest
from pathlib import Path

from hub115.core.config import load_config
from hub115.core.db import connect, ensure_mapping_row
from hub115.web.server import WebApp


def _lib(lid: str, *locations: str, ctype: str = "movies") -> dict:
    return {"id": lid, "image_id": lid, "name": lid, "collection_type": ctype, "locations": list(locations), "refresh_status": ""}


class LibrariesViewTest(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        maps = [
            # 映射名, hub115 侧目录, Emby 侧目录
            ("a", str(self.tmp / "a"), "/media/A"),
            ("b", str(self.tmp / "b"), "/media/B"),
            ("c", str(self.tmp / "c"), "/media/C"),
        ]
        cfg = self.tmp / "config.json"
        cfg.write_text(json.dumps({
            "base_url": "http://127.0.0.1:8098",
            "db_path": str(self.tmp / "data" / "hub115.db"),
            "log_dir": str(self.tmp / "logs"),
            "life": {"enabled": False},
            "emby": {"enabled": False},
            "proxy": {"vault_key_path": str(self.tmp / "vault.key")},
            "mappings": [{"name": n, "cloud": f"/{n}", "local_root": lr, "emby_root": er} for n, lr, er in maps],
        }), encoding="utf-8")
        self.app = WebApp(load_config(cfg), logging.getLogger("test_emby_libraries_view"))
        conn = connect(self.app.cfg.db_path)
        self.addCleanup(conn.close)
        self.ids = {
            n: ensure_mapping_row(conn, name=n, cloud_cid=n, cloud_path=f"/{n}", local_root=lr, emby_root=er).id
            for n, lr, er in maps
        }
        self.conn = conn
        self.seq = 0
        self.add("a", "x/1.strm", size=10)
        self.add("a", "x/deep/2.strm", size=20, state="legacy")
        self.add("a", "x/1.srt", size=1, kind="subtitle")
        self.add("a", "y/3.strm", size=40)
        self.add("a", "xx/4.strm", size=80)  # 与 x 同前缀的兄弟目录
        self.add("a", None, cloud_rel="x/5.mkv", size=160, state="pending")  # 未落盘时按云端相对路径归属
        self.add("b", "6.strm", size=320)

    def add(self, mapping, local_rel, *, size, state="synced", kind="video", cloud_rel=None) -> None:
        self.seq += 1
        self.conn.execute(
            "INSERT INTO master_files(fid, mapping_id, parent_cid, pickcode, size, name, ext, rel_path, file_type,"
            " local_rel, state, first_seen_run, last_seen_run, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,1,1,'')",
            (str(self.seq), self.ids[mapping], "0", f"pc{self.seq}", size, "n", "mkv",
             cloud_rel or local_rel, kind, local_rel, state),
        )

    def view(self, *libs: dict) -> tuple[dict, list[str]]:
        self.app.emby.list_libraries = lambda: list(libs)
        out = self.app.list_emby_libraries_view(force=True)
        return {lb["id"]: lb for lb in out["libraries"]}, [m["name"] for m in out["unmatched_mappings"]]

    def stats(self, lb: dict) -> tuple[int, int, int, int]:
        st = lb["stats"]
        return st["videos"], st["bytes"], st["synced"], st["subtitles"]

    def test_parent_mapping_belongs_to_every_library_under_it(self) -> None:
        libs, unmatched = self.view(_lib("x", "/media/A/x"), _lib("y", "/media/A/y/"), _lib("all", "/media/A"))
        for lid in ("x", "y", "all"):
            self.assertEqual((libs[lid]["kind"], libs[lid]["mapping_names"]), ("hub115", ["a"]), lid)
        self.assertEqual(self.stats(libs["x"]), (3, 190, 1, 1))
        self.assertEqual(libs["x"]["stats"]["legacy"], 1)
        self.assertEqual(libs["x"]["stats"]["sha1_pct"], 33)
        self.assertEqual(self.stats(libs["y"]), (1, 40, 1, 0))
        self.assertEqual(self.stats(libs["all"]), (5, 310, 3, 1))
        # 详情弹窗逐映射展示的数字同样只算本库；覆盖整个映射的库不受影响
        self.assertTrue(libs["x"]["mappings"][0]["partial"])
        self.assertEqual(libs["x"]["mappings"][0]["db"]["videos"]["total"], 3)
        self.assertFalse(libs["all"]["mappings"][0].get("partial"))
        self.assertEqual(libs["all"]["mappings"][0]["db"]["videos"]["total"], 5)
        self.assertEqual(unmatched, ["b", "c"])

    def test_multiple_dirs_and_mappings_without_double_counting(self) -> None:
        libs, unmatched = self.view(
            _lib("m", "/media/A/x", "/media/A/x/deep", "/media/A/y", "/media/B"),
            _lib("up", "/media"),
        )
        self.assertEqual(libs["m"]["mapping_names"], ["a", "b"])
        self.assertEqual(self.stats(libs["m"]), (5, 550, 3, 1))
        self.assertEqual(libs["up"]["mapping_names"], ["a", "b", "c"])
        self.assertEqual(self.stats(libs["up"]), (6, 630, 4, 1))
        self.assertEqual(unmatched, [])

    def test_directory_boundary_system_and_local_libraries(self) -> None:
        libs, unmatched = self.view(
            _lib("ab", "/media/AB"),
            _lib("sets", ctype="boxsets"),
            _lib("lists", "/config/data/playlists", ctype="playlists"),
        )
        self.assertEqual({k: v["kind"] for k, v in libs.items()}, {"ab": "local", "sets": "system", "lists": "system"})
        self.assertEqual(unmatched, ["a", "b", "c"])

    def test_emby_root_wins_over_hub115_local_root(self) -> None:
        # hub115 容器内路径与 Emby 里某个真实本地库恰好同名时，不能把该本地库认成 115 库
        libs, _ = self.view(_lib("a", "/media/A"), _lib("own", str(self.tmp / "a" / "x")))
        self.assertEqual((libs["a"]["kind"], libs["own"]["kind"]), ("hub115", "local"))
        # Emby 侧目录谁都对不上时，仍按 local_root 关联
        libs, _ = self.view(_lib("own", str(self.tmp / "a" / "x")))
        self.assertEqual(self.stats(libs["own"]), (3, 190, 1, 1))


if __name__ == "__main__":
    unittest.main()
