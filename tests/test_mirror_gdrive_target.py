# -*- coding: utf-8 -*-
"""镜像模式清理 Google Drive 目标：同目录同名文件、名称带 "/" 的目录、超过列举层级的目录。"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

import hub115.backup.transfer_engine as te
import test_backup_mirror_prune as base

_MB = 1024 * 1024


class GDriveTargetPruneTests(base._Base):
    def _trashed(self, tree: dict, *, src_name: str = "src", **opts) -> list[str]:
        """tree: 文件夹 ID -> [(ID, 名称, 大小；None 表示目录)]；源目录里只有 keep.mkv。返回移入回收站的 ID。"""
        (self.tmp / src_name).mkdir(exist_ok=True)
        (self.tmp / src_name / "keep.mkv").write_bytes(b"x" * (2 * _MB))
        trashed: list[str] = []

        def list_folder(fid, **k):
            items = [{"id": i, "name": n, "is_dir": s is None, "size": s or 0, "sha1": ""} for i, n, s in tree.get(fid, [])]
            return {"items": items, "next_page_token": ""}

        def clients(engine) -> None:
            engine._gd_dst = SimpleNamespace(list_folder=list_folder, close=lambda: None)
            engine._gd_writer = SimpleNamespace(trash_file=trashed.append, create_folder=lambda p, n: {"id": "new-" + n})

        cls = te.UniversalTransferEngine
        with mock.patch.object(cls, "_init_clients", clients), \
             mock.patch.object(cls, "_process_one_item",
                               lambda e, i: e._save_item_state(int(i["id"]), state="exists")):
            self._run(self._job({"kind": "local", "path": str(self.tmp / src_name)},
                                {"kind": "gdrive", "id": "root", "path": "/b", "drive_id": 1}, **opts))
        return trashed

    def test_filtered_file_hidden_by_same_name_keeps_its_dir(self) -> None:
        tree = {"root": [("k", "keep.mkv", 2 * _MB), ("d", "old", None)],
                "d": [("small", "a.mkv", 10), ("big", "a.mkv", 2 * _MB)]}
        self.assertEqual(self._trashed(tree, filters={"min_size_mb": 1}), ["big"])

    def test_dir_name_with_slash_is_not_taken_for_a_path_inside_outer_folder(self) -> None:
        tree = {"root": [("m", "Movies", None), ("p", "Movies/private", None)],
                "m": [("k", "keep.mkv", 2 * _MB)], "p": [("x", "x.mkv", 2 * _MB)]}
        self.assertEqual(self._trashed(tree, src_name="Movies", dir_mode="keep_root"), [])

    def test_folder_under_slash_name_is_not_trashed_either(self) -> None:
        tree = {"root": [("k", "keep.mkv", 2 * _MB), ("p", "A/B", None)], "p": [("s", "sub", None)],
                "s": [("x", "x.mkv", 2 * _MB)]}
        self.assertEqual(self._trashed(tree), [])

    def test_same_path_in_two_same_name_folders_keeps_the_parent(self) -> None:
        tree = {"root": [("k", "keep.mkv", 2 * _MB), ("p", "old", None)], "p": [("a", "s", None), ("b", "s", None)],
                "a": [("small", "a.mkv", 10)], "b": [("big", "a.mkv", 2 * _MB)]}
        self.assertEqual(self._trashed(tree, filters={"min_size_mb": 1}), ["big"])

    def test_folder_name_with_outer_slash_is_not_trashed(self) -> None:
        for name in ("A/", "/B", "/"):
            with self.subTest(name=name):
                tree = {"root": [("k", "keep.mkv", 2 * _MB), ("p", name, None)], "p": [("x", "x.mkv", 2 * _MB)]}
                self.assertEqual(self._trashed(tree), [])

    def test_slash_name_does_not_keep_the_real_folder_next_to_it(self) -> None:
        for inside in ([], [("y", "y.mkv", 2 * _MB)], [("y", "x.mkv", 2 * _MB)]):
            with self.subTest(inside=inside):
                tree = {"root": [("k", "keep.mkv", 2 * _MB), ("a", "A", None), ("ab", "A/B", None)],
                        "a": [("x", "x.mkv", 2 * _MB)], "ab": inside}
                self.assertEqual(self._trashed(tree), ["x", "a"])

    def test_files_that_are_not_deleted_still_count_for_the_ratio_breaker(self) -> None:
        # 共 10 个文件、待删超过一半：保留某些目录或同名文件不能让总数掉到熔断门槛以下
        root = [("k", "keep.mkv", 2 * _MB)] + [(f"f{i}", f"{i}.mkv", 2 * _MB) for i in range(8)]
        tree = {"root": root + [("p", "A/B", None)], "p": [("e", "excluded.jpg", 10)]}
        self.assertEqual(self._trashed(tree, filters={"min_size_mb": 1}), [])

    def test_unlisted_deep_dirs_are_not_trashed(self) -> None:
        tree = {"root": [("k", "keep.mkv", 2 * _MB), ("d0", "d0", None), ("x", "extra.mkv", 2 * _MB)]}
        for i in range(27):
            tree[f"d{i}"] = [(f"d{i + 1}", f"d{i + 1}", None)]
        tree["d27"] = [("small", "n.mkv", 10)]
        self.assertEqual(self._trashed(tree, filters={"min_size_mb": 1}), ["x"])  # 列举到的多余文件仍清理

    def test_complete_listing_still_trashes_surplus_file_and_dir(self) -> None:
        tree = {"root": [("k", "keep.mkv", 2 * _MB), ("d", "old", None)], "d": [("x", "gone.mkv", 2 * _MB)]}
        self.assertEqual(self._trashed(tree), ["x", "d"])


if __name__ == "__main__":
    unittest.main()
