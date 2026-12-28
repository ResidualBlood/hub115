# -*- coding: utf-8 -*-
"""P115TreeLoader 祖先链按需回补容错（扫描期间子目录被删除返回 code=20018 或被移出扫描根）离线测试。"""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from api115.errors import BatchError, BatchFatalError
from api115.tree import P115TreeLoader


class TestTreeAncestorBackfillResilience(unittest.TestCase):
    def _make_api(self) -> MagicMock:
        api = MagicMock()
        api.user_id = "900001"
        api.list_files_flat.return_value = (
            [
                {"id": "f1", "parent_id": "101", "name": "keep.mkv", "size": 1000, "sha1": "A" * 40, "pickcode": "pc1", "mtime": 100},
                {"id": "f_gone", "parent_id": "999", "name": "deleted_dir_file.mkv", "size": 2000, "sha1": "B" * 40, "pickcode": "pc2", "mtime": 100},
                {"id": "f_moved", "parent_id": "888", "name": "moved_out_file.mkv", "size": 3000, "sha1": "C" * 40, "pickcode": "pc3", "mtime": 100},
            ],
            [("100", "Movies")],
            3,
        )
        api.list_dirs_flat.return_value = [
            {"id": "101", "parent_id": "100", "name": "SubKeep"},
        ]
        return api

    def test_skip_deleted_20018_and_moved_out_missing_dirs(self) -> None:
        api = self._make_api()

        def _anc(cid: str):
            if cid == "999":
                err = BatchError("OpenAPI fs_files_open_anc 失败: code=20018 msg=文件不存在或已删除。")
                err.errno = "20018"
                raise err
            if cid == "888":
                # 已移出当前扫描根 100，归属外部目录 700
                return [("700", "Outside"), ("888", "MovedFolder")]
            return [("100", "Movies"), (cid, f"Dir_{cid}")]

        api.get_dir_ancestors.side_effect = _anc
        loader = P115TreeLoader(api)
        snap = loader.load_snapshot(scan_cid="100")

        # 仅保留正常子目录下的文件，已删/移出子目录的孤儿文件不得落入根目录
        self.assertEqual([f["fid"] for f in snap.files], ["f1"])
        self.assertEqual(snap.files[0]["path"], "Movies/SubKeep/keep.mkv")
        self.assertEqual(snap.files_reported_count, 1)

    def test_fatal_auth_error_still_propagates(self) -> None:
        api = self._make_api()
        api.get_dir_ancestors.side_effect = BatchFatalError("Cookie 已失效")
        loader = P115TreeLoader(api)
        with self.assertRaises(BatchFatalError):
            loader.load_snapshot(scan_cid="100")


if __name__ == "__main__":
    unittest.main()
