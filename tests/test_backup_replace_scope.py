# -*- coding: utf-8 -*-
"""覆盖写入范围：目标端只差大小写的重名、指向范围外的目录链接。"""

from __future__ import annotations

import os
import posixpath
import shutil
import stat
import unittest
from dataclasses import replace
from types import SimpleNamespace
from typing import Optional
from unittest import mock

import hub115.backup.transfer_engine as te
import test_backup_mirror_prune as base
from hub115.core.db import connect
from hub115.storages.sftp_driver import SftpStorageDriver

_OLD = b"x" * 10


class _Scope(base._Base):
    def setUp(self) -> None:
        super().setUp()
        probe = self.tmp / "CaseProbe"
        probe.touch()
        if (self.tmp / "caseprobe").exists():
            self.skipTest("需要区分大小写的文件系统")

    def _go(self, src_name: str, rels, *, mount: bool = True, dst_id: str = "", data: bytes = b"new",
            driver=base.LocalStorageDriver, **opts) -> dict:
        self.src = self.tmp / "in" / src_name
        self.src.mkdir(parents=True, exist_ok=True)
        for rel in rels:
            (self.src / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.src / rel).write_bytes(data)
        m = SimpleNamespace(options={}, root_path=str(self.dst), name="nas")

        def init(engine) -> None:
            engine._mount_dst = driver(m, base.LocalBrowseService(lambda: self.cfg))

        dst = {"kind": "local", "mount_id": 1, "path": "/" + dst_id} if mount else {"kind": "local", "path": str(self.dst)}
        with mock.patch.object(te.UniversalTransferEngine, "_init_clients", init if mount else (lambda e: None)):
            jid = self._job({"kind": "local", "path": str(self.src)}, dst, **opts)
            job = self._run(jid)
        conn = connect(self.cfg.db_path)
        self.failed = {
            (f"{r['rel_dir']}/{r['name']}" if r["rel_dir"] else r["name"]): r["reason"]
            for r in conn.execute("SELECT rel_dir, name, reason FROM rapid_job_items WHERE job_id=? AND state='failed'", (jid,))
        }
        conn.close()
        return job

    def _read(self, rel: str) -> bytes:
        return (self.dst / rel).read_bytes()


class CaseCollisionTests(_Scope):
    def test_exact_spelling_wins(self) -> None:
        for mount in (False, True):
            for mode in ("sync", "copy"):
                for name, other in (("Movies", "movies"), ("movies", "Movies")):
                    with self.subTest(mount=mount, mode=mode, name=name):
                        base._write(self.dst, "Movies/a.mkv", "movies/a.mkv")
                        job = self._go(name, ["a.mkv"], mount=mount, sync_mode=mode, dir_mode="keep_root")
                        self.assertEqual((self._read(f"{name}/a.mkv"), self._read(f"{other}/a.mkv")), (b"new", _OLD))
                        self.assertEqual((job["state"], self.failed), ("done", {}))

    def test_ambiguous_folder_is_reported_not_guessed(self) -> None:
        for mount in (False, True):
            # 同名同大小也不能当作“已存在”静默跳过
            for data in (b"new", b"y" * 10):
                with self.subTest(mount=mount, data=data):
                    base._write(self.dst, "Show/a.mkv", "show/a.mkv", "stale.mkv")
                    job = self._go("src", ["SHOW/a.mkv", "SHOW/b.mkv", "ok.mkv"], mount=mount, data=data)
                    self.assertEqual((self._read("Show/a.mkv"), self._read("show/a.mkv")), (_OLD, _OLD))
                    self.assertEqual(sorted(self.failed), ["SHOW/a.mkv", "SHOW/b.mkv"])
                    self.assertIn("只差大小写", self.failed["SHOW/a.mkv"])
                    self.assertFalse((self.dst / "SHOW").exists())
                    self.assertEqual(job["n_failed"], 2)
                    self.assertTrue((self.dst / "stale.mkv").exists())
                    self.assertIn("暂缓清理", job["sync_stats"]["prune_held"])

    def test_file_spellings(self) -> None:
        for mount in (False, True):
            with self.subTest(mount=mount):
                shutil.rmtree(self.tmp / "in", ignore_errors=True)
                base._write(self.dst, "d/a.mkv", "d/A.mkv")
                self._go("src", ["d/A.mkv"], mount=mount)
                self.assertEqual((self._read("d/A.mkv"), self._read("d/a.mkv"), self.failed), (b"new", _OLD, {}))
                (self.src / "d/A.mkv").unlink()
                self._go("src", ["d/A.MKV"], mount=mount, sync_mode="copy")
                self.assertEqual(list(self.failed), ["d/A.MKV"])
                self.assertFalse((self.dst / "d/A.MKV").exists())

    def test_single_spelling_is_still_reused(self) -> None:
        for mount in (False, True):
            with self.subTest(mount=mount):
                base._write(self.dst, "Movies/a.mkv")
                job = self._go("movies", ["a.mkv"], mount=mount, dir_mode="keep_root")
                self.assertEqual((self._read("Movies/a.mkv"), self.failed), (b"new", {}))
                self.assertEqual(job["state"], "done")
                self.assertFalse((self.dst / "movies").exists())

    def test_new_folder_under_colliding_parent(self) -> None:
        for mount in (False, True):
            with self.subTest(mount=mount):
                base._write(self.dst, "Show/k.mkv", "show/k.mkv")
                self._go("src", ["show/s1/a.mkv", "show/s1/b.mkv"], mount=mount, sync_mode="copy")
                self.assertEqual((self._read("show/s1/a.mkv"), self._read("show/s1/b.mkv"), self.failed), (b"new", b"new", {}))
                self.assertFalse((self.dst / "Show/s1").exists())


class DirLinkTests(_Scope):
    def _link(self, rel: str, target: str) -> None:
        (self.dst / rel).parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, self.dst / rel)

    def test_link_leaving_outer_folder_is_not_written_through(self) -> None:
        base._write(self.dst, "Movies/a.mkv", "other/a.mkv")
        self._link("Movies/link", "../other")
        for mount in (False, True):
            for mode in ("sync", "copy"):
                for seg in ("link", "Link", "link "):
                    with self.subTest(mount=mount, mode=mode, seg=seg):
                        for made in ("Movies/Link", "Movies/link "):  # 本机目标把它们当新目录建出来
                            shutil.rmtree(self.dst / made, ignore_errors=True)
                        shutil.rmtree(self.tmp / "in", ignore_errors=True)
                        if not (self.dst / "Movies/link").is_symlink():  # 上一轮镜像可能把多余的链接条目本身清掉
                            self._link("Movies/link", "../other")
                        base._write(self.dst, "other/a.mkv")
                        job = self._go("Movies", ["a.mkv", f"{seg}/a.mkv"], mount=mount, sync_mode=mode, dir_mode="keep_root")
                        self.assertEqual(self._read("other/a.mkv"), _OLD)
                        self.assertEqual(self._read("Movies/a.mkv"), b"new")
                        if mount or seg == "link":
                            self.assertEqual(list(self.failed), [f"Movies/{seg}/a.mkv"])
                            self.assertIn("链接", self.failed[f"Movies/{seg}/a.mkv"])
                            self.assertEqual(job["n_failed"], 1)

    def test_link_leaving_destination_root_inside_mount(self) -> None:
        base._write(self.dst, "other/a.mkv")
        self._link("backup/link", "../other")
        self._go("src", ["link/a.mkv"], dst_id="backup")
        self.assertEqual((self._read("other/a.mkv"), list(self.failed)), (_OLD, ["link/a.mkv"]))

    def test_mirror_does_not_delete_through_link(self) -> None:
        base._write(self.dst, "Movies/a.mkv", "Movies/stale.mkv", "other/keep.mkv")
        self._link("Movies/link", "../other")
        job = self._go("Movies", ["a.mkv"], dir_mode="keep_root")
        self.assertTrue((self.dst / "other/keep.mkv").exists())
        self.assertFalse((self.dst / "Movies/stale.mkv").exists())
        self.assertTrue((self.dst / "Movies/link").is_symlink())
        self.assertEqual((job["sync_stats"]["pruned_files"], self.failed), (1, {}))

    def test_link_staying_inside_scope_is_still_followed(self) -> None:
        base._write(self.dst, "Movies/real/a.mkv")
        self._link("Movies/link", "real")
        self._go("Movies", ["link/a.mkv"], sync_mode="copy", dir_mode="keep_root")
        self.assertEqual((self._read("Movies/real/a.mkv"), self.failed), (b"new", {}))

    def test_destination_root_may_be_a_link(self) -> None:
        base._write(self.dst, "real/sub/a.mkv")
        self._link("alias", "real")
        self._go("src", ["sub/a.mkv"], dst_id="alias", sync_mode="copy")
        self.assertEqual((self._read("real/sub/a.mkv"), self.failed), (b"new", {}))
        self.dst, root = self.tmp / "rootlink", self.dst
        os.symlink(root / "real", self.dst)
        self._go("src", ["sub/c.mkv"], mount=False, sync_mode="copy")
        self.assertEqual(((root / "real/sub/c.mkv").read_bytes(), self.failed), (b"new", {}))

    def test_outer_folder_link_is_not_written_or_pruned_through(self) -> None:
        base._write(self.dst, "backup/other/a.mkv", "backup/other/keep.mkv")
        self._link("backup/Movies", "other")
        job = self._go("Movies", ["a.mkv"], dst_id="backup", dir_mode="keep_root")
        self.assertEqual((self._read("backup/other/a.mkv"), list(self.failed)), (_OLD, ["Movies/a.mkv"]))
        self.assertTrue((self.dst / "backup/other/keep.mkv").exists())
        self.assertIn("暂缓", job["sync_stats"]["prune_held"])

    def test_outer_folder_link_still_counts_as_a_duplicate_name(self) -> None:
        base._write(self.dst, "other/a.mkv", "backup/movies/private.mkv")
        self._link("backup/Movies", "../other")
        job = self._go("Movies", [], dst_id="backup", dir_mode="keep_root")
        self.assertTrue((self.dst / "backup/movies/private.mkv").exists())
        self.assertIn("暂缓", job["sync_stats"]["prune_held"])

    def test_unlisted_folder_is_not_written_into(self) -> None:
        class Unlisted(base.LocalStorageDriver):
            def list_dir(self, rel_path: str = ""):
                if rel_path == "Movies":
                    raise OSError("listing failed")
                return super().list_dir(rel_path)

        base._write(self.dst, "Movies/a.mkv", "other/a.mkv")
        self._link("Movies/link", "../other")
        self._go("Movies", ["a.mkv", "link/a.mkv"], driver=Unlisted, sync_mode="copy", dir_mode="keep_root")
        self.assertEqual((self._read("other/a.mkv"), self._read("Movies/a.mkv")), (_OLD, _OLD))
        self.assertEqual(sorted(self.failed), ["Movies/a.mkv", "Movies/link/a.mkv"])

    def test_unlisted_destination_root_is_not_written_into(self) -> None:
        class Unlisted(base.LocalStorageDriver):
            def list_dir(self, rel_path: str = ""):
                if not rel_path:
                    raise OSError("listing failed")
                return super().list_dir(rel_path)

        base._write(self.dst, "Movies/a.mkv", "other/a.mkv")
        self._link("Movies/link", "../other")
        self._go("Movies", ["link/a.mkv"], driver=Unlisted, sync_mode="copy", dir_mode="keep_root")
        self.assertEqual((self._read("other/a.mkv"), list(self.failed)), (_OLD, ["Movies/link/a.mkv"]))

    def test_sftp_delete_removes_a_link_without_following_it(self) -> None:
        removed: list[str] = []
        sftp = SimpleNamespace(
            lstat=lambda p: SimpleNamespace(st_mode=stat.S_IFLNK),
            stat=lambda p: SimpleNamespace(st_mode=stat.S_IFDIR),
            listdir_attr=lambda p: [SimpleNamespace(filename="keep.mkv", st_mode=stat.S_IFREG)],
            remove=removed.append,
            rmdir=removed.append,
        )
        drv = SftpStorageDriver.__new__(SftpStorageDriver)
        drv.backend, drv.read_only, drv._root_posix, drv._get_sftp = "paramiko", False, "/r", lambda: (None, sftp)
        drv.delete("Movies/link")
        self.assertEqual(removed, ["/r/Movies/link"])

    def test_mirror_does_not_delete_an_unresolvable_link(self) -> None:
        class Smb(base.LocalStorageDriver):  # 真实 SMB 删除会跟随链接递归进去，所以链接条目本身不能删
            real_path = None

            def list_dir(self, rel_path: str = ""):
                return [replace(e, is_dir=False) if e.is_link else e for e in super().list_dir(rel_path)]

        base._write(self.dst, "Movies/a.mkv", "other/keep.mkv")
        self._link("Movies/link", "../other")
        self._go("Movies", ["a.mkv"], driver=Smb, dir_mode="keep_root")
        self.assertTrue((self.dst / "Movies/link").is_symlink())

    def test_link_that_cannot_be_resolved_is_refused(self) -> None:
        class Smb(base.LocalStorageDriver):  # SMB：链接列为非目录，且客户端取不到真实指向
            real_path = None

            def list_dir(self, rel_path: str = ""):
                return [replace(e, is_dir=False) if e.is_link else e for e in super().list_dir(rel_path)]

        class Lexical(base.LocalStorageDriver):  # 服务端的 realpath 不解析链接
            def real_path(self, rel_path: str) -> str:
                return posixpath.join("/srv", rel_path).rstrip("/")

        base._write(self.dst, "real/a.mkv")
        self._link("link", "real")
        for driver in (Smb, Lexical):
            with self.subTest(driver=driver.__name__):
                self._go("src", ["link/a.mkv"], driver=driver, sync_mode="copy")
                self.assertEqual((self._read("real/a.mkv"), list(self.failed)), (_OLD, ["link/a.mkv"]))


class GDriveCaseCollisionTests(base._Base):
    def _uploads(self, src_dir: str, tree: Optional[dict] = None) -> list[tuple[str, str, str]]:
        (self.tmp / "in" / src_dir).mkdir(parents=True)
        (self.tmp / "in" / src_dir / "a.mkv").write_bytes(b"new")
        tree = tree or {"root": [("U", "Movies", None), ("L", "movies", None)], "U": [("u", "a.mkv", 10)], "L": [("l", "a.mkv", 10)]}
        sent: list[tuple[str, str, str]] = []

        def list_folder(fid, **k):
            items = [{"id": i, "name": n, "is_dir": s is None, "size": s or 0, "sha1": ""} for i, n, s in tree.get(fid, [])]
            return {"items": items, "next_page_token": ""}

        def upload_stream(*, parent_id, filename, existing_file_id, **k):
            sent.append((parent_id, filename, existing_file_id))
            return {"id": existing_file_id or "new"}

        def clients(engine) -> None:
            engine._gd_dst = SimpleNamespace(list_folder=list_folder, close=lambda: None)
            engine._gd_writer = SimpleNamespace(upload_stream=upload_stream)

        with mock.patch.object(te.UniversalTransferEngine, "_init_clients", clients):
            self._run(self._job({"kind": "local", "path": str(self.tmp / "in")},
                                {"kind": "gdrive", "id": "root", "path": "/b", "drive_id": 1}, sync_mode="copy"))
        return sent

    def test_exact_folder_receives_the_replace(self) -> None:
        self.assertEqual(self._uploads("Movies"), [("U", "a.mkv", "u")])

    def test_slash_in_a_name_is_not_a_path(self) -> None:
        tree = {"root": [("x", "Movies/a.mkv", 10), ("U", "Movies", None)], "U": [("u", "A.mkv", 10)]}
        self.assertEqual(self._uploads("Movies", tree), [("U", "a.mkv", "u")])

    def test_slash_in_a_source_name_is_not_a_path_either(self) -> None:
        engine = te.UniversalTransferEngine(self.cfg, 1)
        engine._dst_ep = {"kind": "gdrive"}
        engine._index_dst_dir("Movies", "U")
        for fid, name in (("u", "a.mkv"), ("v", "A.mkv")):
            engine._index_dst_file("Movies", {"id": fid, "name": name, "size": 10})
        self.assertIsNone(engine._resolve_conflict("", "Movies/a.mkv", 3, "")[2])
        self.assertFalse(engine._dst_needs_resolve("", "Movies/a.mkv"))

    def test_ambiguous_folder_uploads_nothing(self) -> None:
        self.assertEqual(self._uploads("MOVIES"), [])


if __name__ == "__main__":
    unittest.main()
