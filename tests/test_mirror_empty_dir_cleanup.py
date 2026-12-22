# -*- coding: utf-8 -*-
"""快速引擎清理本任务新建的空目录：同名子目录要按 ID 区分。"""

from __future__ import annotations

import unittest
from types import SimpleNamespace

import hub115.rapid.engine as re_mod
import test_backup_mirror_prune as base


class EmptyDirCleanupTests(base._Base):
    def _deleted(self, listing: dict) -> list[str]:
        """本任务新建 old/（cid 100）与 old/sub/（cid 101）；listing: cid -> 子项。"""
        engine = re_mod.RapidEngine(self.cfg, 1)
        engine._clean_empty = True
        deleted: list[str] = []
        engine._api = SimpleNamespace(
            list_dir_page=lambda cid, limit=200: {"items": listing.get(cid, []), "count": len(listing.get(cid, []))},
            batch_delete=lambda ids, chunk_size=200: deleted.extend(ids) or {"deleted_fids": ids},
        )
        for rel, parent, cid in (("old", "", "100"), ("old/sub", "old", "101")):
            engine._rel_to_dir[rel] = re_mod._DirMeta(
                rel_dir=rel, parent_rel=parent, name=rel.rsplit("/", 1)[-1], cid=cid, parent_cid="50",
                created_by_job=True, fresh_in_proc=False,
            )
        engine._cleanup_empty_dirs()
        return deleted

    def test_other_dir_with_same_name_keeps_the_parent(self) -> None:
        listing = {
            "100": [{"id": "101", "name": "sub", "is_dir": True}, {"id": "900", "name": "sub", "is_dir": True}],
            "900": [{"id": "f", "name": "movie.mkv", "is_dir": False}],
        }
        self.assertEqual(self._deleted(listing), ["101"])

    def test_tree_of_empty_job_dirs_is_still_removed_from_the_top(self) -> None:
        listing = {"100": [{"id": "101", "name": "sub", "is_dir": True}]}
        self.assertEqual(self._deleted(listing), ["100"])


if __name__ == "__main__":
    unittest.main()
