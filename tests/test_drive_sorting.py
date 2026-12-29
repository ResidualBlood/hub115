# -*- coding: utf-8 -*-
"""自然排序与 GB2312 中文拼音序（hub115.drive.sorting）单元测试。"""

from __future__ import annotations

import unittest

from hub115.drive.sorting import natural_name_sort_key
from hub115.drive.subtree import P115SubtreeSnapshot


class DriveNaturalSortingTests(unittest.TestCase):
    def test_numeric_natural_order(self) -> None:
        names = ["ep10.mkv", "ep2.mkv", "ep1.mkv", "ep20.mkv", "ep3.mkv"]
        self.assertEqual(
            sorted(names, key=natural_name_sort_key),
            ["ep1.mkv", "ep2.mkv", "ep3.mkv", "ep10.mkv", "ep20.mkv"],
        )

    def test_chinese_pinyin_interleaved_with_ascii(self) -> None:
        names = [
            "最近接收",
            "tmp",
            "BluRay_ISO_Done_V2_Fin",
            "个人备份",
            "#Best_Media",
            "10.《Music》",
            "2.《DVD》",
            "云下载",
            "DVD_ISO_Done",
            "手机相册",
            "萌新群_ISO",
            "mediaNewToMerge",
        ]
        got = sorted(names, key=natural_name_sort_key)
        self.assertEqual(
            got,
            [
                "#Best_Media",
                "2.《DVD》",
                "10.《Music》",
                "BluRay_ISO_Done_V2_Fin",
                "DVD_ISO_Done",
                "个人备份",
                "萌新群_ISO",
                "mediaNewToMerge",
                "手机相册",
                "tmp",
                "云下载",
                "最近接收",
            ],
        )

    def test_subtree_uses_natural_name_order(self) -> None:
        snap = P115SubtreeSnapshot(
            root_cid="10",
            root_path=[{"cid": "10", "name": "Root"}],
            dirs=[
                {"id": "10", "parent_id": "0", "name": "Root", "is_dir": True},
                {"id": "11", "parent_id": "10", "name": "10.十", "is_dir": True},
                {"id": "12", "parent_id": "10", "name": "2.二", "is_dir": True},
                {"id": "13", "parent_id": "10", "name": "个人备份", "is_dir": True},
                {"id": "14", "parent_id": "10", "name": "Alpha", "is_dir": True},
            ],
            files=[],
            ttl=900.0,
        )
        res = snap.list_folder("10", order="file_name", asc=True)
        self.assertEqual([x["name"] for x in res["items"]], ["2.二", "10.十", "Alpha", "个人备份"])


if __name__ == "__main__":
    unittest.main()
