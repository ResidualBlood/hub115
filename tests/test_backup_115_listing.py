# -*- coding: utf-8 -*-
"""本机 → 115 增量备份：只列要写入的目录、沿用以前的记录，且不把 115 已有的文件再传一份。"""

from __future__ import annotations

import os
import unittest
from unittest import mock

from fake115 import ROOT, Base, base, te

from hub115.backup.rules import backup_rule_create, backup_rule_delete
from hub115.core.db import connect


class _Listing(Base):
    def _rule(self) -> int:
        conn = connect(self.cfg.db_path)
        rid = backup_rule_create(conn, {
            "name": f"r{id(self)}",
            "src_endpoint": {"kind": "local", "path": str(self.src)},
            "dst_endpoint": {"kind": "115", "id": ROOT, "path": "/backup"},
        })["id"]
        conn.close()
        self._sql("UPDATE backup_rules SET created_at=created_at-10 WHERE id=?", rid)
        return rid

    def _assert_no_second_copy(self) -> None:
        files = self.drive.files()
        self.assertEqual(files, sorted(set(files)))


class TargetedListingTests(_Listing):
    def test_mostly_new_folders_list_only_what_exists(self) -> None:
        for i in range(30):
            self.drive.add(f"old{i}/x.mkv")
        self.drive.add("kept/a.mkv")
        base._write(self.src, "kept/a.mkv", "kept/b.mkv", *(f"new{i}/sub/f.mkv" for i in range(20)))
        with mock.patch.object(te, "_FLAT_MAX_DIRS", 5):
            job = self._exec(self._make())
        self.assertEqual(sorted(a for a in self._apis() if a != "mkdir"), ["info", "list", "list"])
        self.assertEqual(self._apis().count("mkdir"), 40)
        self.assertEqual(sorted(self.drive.uploaded), ["b.mkv"] + ["f.mkv"] * 20)
        self.assertEqual(job["items"]["kept/a.mkv"], "exists")

    def test_small_target_with_many_folders_is_listed_flat(self) -> None:
        base._write(self.src, "a/1.mkv", "b/1.mkv", "c/1.mkv")
        self.drive.add("a/1.mkv")
        self._exec(self._make())
        self.assertEqual(self._apis()[:3], ["info", "flat_dirs", "flat_files"])
        self.assertNotIn("list", self._apis())

    def test_missing_folder_stats_do_not_mean_empty(self) -> None:
        base._write(self.src, "a/1.mkv", "b/1.mkv", "c/1.mkv")
        self.drive.add("a/1.mkv")
        self.drive.fs_info_open = lambda payload: {"state": True, "data": {"file_id": ROOT}}
        job = self._exec(self._make())
        self.assertEqual((job["items"]["a/1.mkv"], len(self.drive.uploaded)), ("exists", 2))

    def test_folder_that_turns_out_to_exist_is_listed_first(self) -> None:
        base._write(self.src, "Show/s1/a.mkv", "Show/s1/b.mkv")
        show = self.drive.add("Show/s1/a.mkv")
        hidden = self.drive.nodes[show][0]
        real, seen = self.drive._children, []

        def children(cid: str) -> list[str]:
            first = cid not in seen
            seen.append(cid)
            return [k for k in real(cid) if not (first and k == hidden)]  # 首次列父目录时没看到它

        self.drive._children = children
        job = self._exec(self._make())
        self.assertEqual(job["items"], {"Show/s1/a.mkv": "exists", "Show/s1/b.mkv": "ok"})
        self.assertEqual(self.drive.uploaded, ["b.mkv"])

    def test_cached_snapshot_is_not_trusted_for_writing(self) -> None:
        base._write(self.src, "a/1.mkv", "b/1.mkv", "c/1.mkv")
        self.drive.add("a/1.mkv")
        self._exec(self._make())
        base._write(self.src, "Show/s1/a.mkv")
        for _ in range(2):
            self._exec(self._make())
        self._assert_no_second_copy()
        self.assertEqual(self.drive.uploaded, [])

    def test_subfolder_of_a_folder_that_turns_out_to_exist_is_listed(self) -> None:
        base._write(self.src, "Show/s1/a.mkv", "Show/s1/b.mkv")
        self.drive.add("Show/s1/a.mkv")
        real, seen = self.drive._children, []

        def children(cid: str) -> list[str]:
            first = cid not in seen
            seen.append(cid)
            return [] if first and cid == ROOT else real(cid)

        self.drive._children = children
        job = self._exec(self._make())
        self.assertEqual(job["items"], {"Show/s1/a.mkv": "exists", "Show/s1/b.mkv": "ok"})
        self._assert_no_second_copy()

    def test_deferred_item_falling_due_mid_run_lists_its_folder(self) -> None:
        for sub_dir in ("b/", ""):
            with self.subTest(folder=sub_dir):
                self.drive = type(self.drive)()
                names = ("a/1.mkv", f"{sub_dir}2.mkv")
                base._write(self.src, *names)
                for name in names:
                    self.drive.add(name)
                jid = self._make()
                self.drive.hook = lambda api, cid: self._sql("UPDATE rapid_jobs SET control='pause' WHERE id=?", jid)
                self._exec(jid)
                self._sql(
                    "UPDATE rapid_job_items SET state='quota_deferred', defer_until=? WHERE job_id=? AND name='2.mkv'",
                    2**31, jid,
                )
                self._sql("UPDATE rapid_jobs SET state='queued' WHERE id=?", jid)
                self.drive.hook = lambda api, cid: self._sql(
                    "UPDATE rapid_job_items SET defer_until=1 WHERE job_id=? AND state='quota_deferred'", jid
                )
                job = self._exec(jid)
                self.assertEqual((set(job["items"].values()), self.drive.uploaded), ({"exists"}, []))
                (self.src / names[1]).unlink()

    def test_case_variant_and_duplicate_folders_are_all_listed(self) -> None:
        base._write(self.src, "movies/a.mkv", "movies/b.mkv", "movies/c.mkv")
        self.drive.add("Movies/a.mkv")
        twin = self.drive._new(ROOT, "Movies", True, 0)
        self.drive._new(twin, "b.mkv", False, 10)
        job = self._exec(self._make())
        self.assertEqual(self.drive.uploaded, ["c.mkv"])
        self.assertEqual([job["items"][f"movies/{n}.mkv"] for n in "abc"], ["exists", "exists", "ok"])
        self.assertNotIn("mkdir", self._apis())

    def test_conflict_results_are_unchanged(self) -> None:
        def batch_rename(pairs, **_k):
            for fid, name in pairs:
                parent, _, is_dir, size = self.drive.nodes[fid]
                self.drive.nodes[fid] = (parent, name, is_dir, size)

        real = self._client

        def client(account_id):
            api, gate, uid = real(account_id)
            api.batch_rename = batch_rename
            api.batch_delete = lambda ids, **_k: [self.drive.nodes.pop(i) for i in ids]
            return api, gate, uid

        self._client = client
        (self.src / "d").mkdir()
        (self.src / "d" / "a.mkv").write_bytes(b"x" * 20)
        for conflict, expect in (("replace", ["d/a.mkv"]), ("rename", ["d/a (1).mkv", "d/a.mkv"])):
            with self.subTest(conflict=conflict):
                self.drive = type(self.drive)()
                self.drive.add("d/a.mkv", size=10)
                self._exec(self._make(conflict=conflict))
                self.assertEqual(self.drive.files(), expect)


class BackupHistoryTests(_Listing):
    def setUp(self) -> None:
        super().setUp()
        base._write(self.src, "a/1.mkv", "b/2.mkv")
        self.drive.add("a/1.mkv")
        self.rid = self._rule()
        self._again()

    def _again(self, **opts) -> dict:
        return self._exec(self._make(rule_id=self.rid, **{"scheduled": True, **opts}))

    def test_unchanged_files_cost_no_request(self) -> None:
        for _ in range(12):  # 历史清理只留最近几次，记录须能一路传下去
            job = self._again()
            self.assertEqual((self.drive.calls, self.drive.uploaded, job["state"]), ([], [], "done"))
        self.assertEqual(set(job["items"].values()), {"exists"})

    def _delete_on_115(self, name: str) -> None:
        del self.drive.nodes[next(k for k, v in self.drive.nodes.items() if v[1] == name)]

    def test_manual_run_checks_115_again(self) -> None:
        self._delete_on_115("1.mkv")
        self._again()
        self.assertEqual(self.drive.uploaded, [])
        self._again(scheduled=False)
        self.assertEqual(self.drive.uploaded, ["1.mkv"])

    def test_recreated_plan_ignores_records_of_the_deleted_one(self) -> None:
        self._sql("UPDATE rapid_jobs SET created_at=created_at-20")
        conn = connect(self.cfg.db_path)
        backup_rule_delete(conn, self.rid)
        conn.close()
        self.drive = type(self.drive)()
        old_id, self.rid = self.rid, self._rule()
        self.assertEqual(self.rid, old_id)
        self._again()
        self.assertEqual(sorted(self.drive.uploaded), ["1.mkv", "2.mkv"])

    def test_changed_target_folder_drops_old_records(self) -> None:
        self.drive.nodes["60"] = ("0", "other", True, 0)
        self._again(dst_id="60")
        self.assertEqual(sorted(self.drive.uploaded), ["1.mkv", "2.mkv"])

    def test_only_folders_with_new_files_are_listed(self) -> None:
        base._write(self.src, "b/3.mkv")
        self._again()
        b_dir = next(k for k, v in self.drive.nodes.items() if v[1] == "b")
        self.assertEqual(self.drive.calls, [("list", ROOT), ("list", b_dir)])
        self.assertEqual(self.drive.uploaded, ["3.mkv"])

    def test_changed_source_file_is_checked_again(self) -> None:
        os.utime(self.src / "a" / "1.mkv", (1_000_000, 1_000_000))
        job = self._again()
        self.assertEqual([a for a, _ in self.drive.calls], ["list", "list"])
        self.assertEqual(job["items"], {"a/1.mkv": "exists", "b/2.mkv": "exists"})

    def test_changed_plan_drops_old_records(self) -> None:
        for opts in ({"conflict": "rename"}, {"dir_mode": "keep_root"}, {"sync_mode": "sync"}):
            with self.subTest(**opts):
                self._again(**opts)
                self.assertTrue(self.drive.calls)

    def test_unsuccessful_record_is_not_reused(self) -> None:
        self._sql("UPDATE rapid_job_items SET state='uncertain'")
        self._again()
        self.assertTrue(self.drive.calls)
        self.assertEqual(self.drive.uploaded, [])


if __name__ == "__main__":
    unittest.main()
