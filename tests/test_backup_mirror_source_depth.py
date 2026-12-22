# -*- coding: utf-8 -*-
"""#16-6：115 源端逐目录回退扫描超过层级上限时，标记扫描不完整。"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

import hub115.backup.transfer_engine as te
import test_backup_mirror_prune as base


class Source115DepthTests(base._Base):
    def _flatten(self, leaf: str) -> dict:
        """根下有 a.mkv，往下 40 层 d，再下面是目录 leaf（内有 deep.mkv）。目标端已有两个文件。"""
        def flat(cid):
            raise RuntimeError("flat unavailable")

        def page(cid, offset=0, **k):
            level = int(cid) - 50
            item = lambda n: {"id": n, "name": n, "size": 10, "sha1": "A" * 40}
            if level < 41:
                items = [{"id": str(int(cid) + 1), "name": "d" if level < 40 else leaf, "is_dir": True}]
            else:
                items = [item("deep.mkv")]
            if level == 0:
                items.append(item("a.mkv"))
            return {"items": items, "count": len(items)}

        base._write(self.dst, "a.mkv", "deep.mkv")
        api = SimpleNamespace(list_dirs_flat=flat, list_dir_page=page)
        with mock.patch.object(te.UniversalTransferEngine, "_make_115_client",
                               lambda s, a: (api, SimpleNamespace(close=lambda: None), "1")):
            return self._run(self._job({"kind": "115", "id": "50", "path": "/src"},
                                       {"kind": "local", "path": str(self.dst)}, dir_mode="flatten", conflict="skip"))

    def test_too_deep_115_source_holds_prune(self) -> None:
        job = self._flatten("d")
        self.assertEqual(base._files(self.dst), {"a.mkv", "deep.mkv"})
        self._assert_held(job)

    def test_excluded_dir_beyond_depth_limit_still_prunes(self) -> None:
        job = self._flatten("@eaDir")
        self.assertEqual((base._files(self.dst), job["error"]), ({"a.mkv"}, ""))


if __name__ == "__main__":
    unittest.main()
