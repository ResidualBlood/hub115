# -*- coding: utf-8 -*-
"""__relocated__ tombstones go away once the source file is really gone, and never before the source mapping checked it."""

from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import hub115.sync as sync_mod
import hub115.sync.executor as ex
import test_life_per_mapping_trip as harness
from api115.pickcode import id_to_pickcode
from hub115.sync.planner import RealDiskProbe
from test_life_per_mapping_trip import CIDS, _Env

ORDERS = (("a", "b"), ("b", "a"))  # (源库, 目标库)；目标库是 a 时它先提交，源库会留下墓碑
EDITED = "user edited\n"


class TestRelocatedTombstone(unittest.TestCase):
    def setUp(self) -> None:
        fids: list[str] = []  # 批量文件需要互不相同的 pickcode

        def pickcode(fid: str) -> str:
            if fid not in fids:
                fids.append(fid)
            return id_to_pickcode(10_000 + fids.index(fid), prefix="a")

        self._patch("test_pr7_life_consistency_guards._pc", pickcode)
        self.bodies: dict[str, bytes] = {}  # pickcode -> 内容，供字幕下载
        self.same_sha1: set[str] = set()  # 其中的 fid 内容相同，其余各不相同
        for name, pos in (("_ev", 2), ("_rf", 0)):
            self._patch(f"test_life_per_mapping_trip.{name}", self._with_content(getattr(harness, name), pos))

    def _with_content(self, make, pos: int):
        def wrapped(*args):
            item, fid = make(*args), args[pos]
            body = ("same" if fid in self.same_sha1 else fid).encode().ljust(1024)
            self.bodies[item.pickcode] = body
            return replace(item, sha1=hashlib.sha1(body).hexdigest().upper())
        return wrapped

    def _patch(self, target: str, new) -> None:
        p = patch(target, new)
        p.start()
        self.addCleanup(p.stop)

    def _env(self, src: str, dst: str, files: int = 2) -> _Env:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        env = _Env(Path(td.name))
        env.safety(max_delete_count=100, max_delete_ratio=0.1)
        env.cfg = replace(env.cfg, subtitles=replace(env.cfg.subtitles, enabled=True))
        env.sub_download = lambda pickcode, **_k: self.bodies[pickcode]
        self._patch("hub115.sync.SyncSession", env._full_session)
        for i in range(files):
            env.ev(2, f"f{i}", f"V{i:03d}.mkv", src)
        env.ev(2, "keep", "K.mkv", dst)
        self._tick(env)
        return env

    def _tick(self, env: _Env) -> None:
        env.logs.clear()
        env.tick()
        self.assertFalse([x for x in env.logs if "Error" in x], env.logs)

    def _move(self, env: _Env, to: str, *idx: int) -> None:
        for i in idx:
            env.ev(6, f"f{i}", f"V{i:03d}.mkv", to)

    def _delete(self, env: _Env, m: str, *idx: int) -> None:
        for i in idx:
            env.ev(22, f"f{i}", f"V{i:03d}.mkv", m)

    def _rows(self, env: _Env, m: str) -> dict[str, tuple]:
        sql = "SELECT f.fid, f.local_rel, f.state FROM master_files f JOIN mappings m ON m.id = f.mapping_id WHERE m.name = ?"
        return env.query(lambda c: {r[0]: (r[1], r[2]) for r in c.execute(sql, (m,))})

    def _tombs(self, env: _Env) -> int:
        return env.query(lambda c: c.execute("SELECT COUNT(*) FROM master_files WHERE fid LIKE '__relocated__:%'").fetchone()[0])

    # ---- 回归 1：源文件已删掉的墓碑不得在之后冤冻源库
    def test_small_delete_after_move_out_does_not_freeze(self) -> None:
        for src, dst in ORDERS:
            with self.subTest(src=src, dst=dst):
                env = self._env(src, dst, files=189)
                self._move(env, dst, *range(18))
                self._tick(env)
                self._delete(env, src, 188)
                self._tick(env)
                self.assertEqual((env.flag(src), env.reason(src)), ("", ""))
                self.assertEqual((len(env.strm(src)), len(env.strm(dst)), self._tombs(env)), (170, 19, 0))

    # ---- 回归 2：移出与原路径补入同名新文件落在同一轮
    def test_same_tick_refill_of_the_vacated_path(self) -> None:
        rels = {"new": "V000.strm", "news": "V000.srt"}
        for src, dst in ORDERS:
            for same in (False, True):  # 内容相同时按 sha1 配对，不产生 DELETE
                for missing in (False, True):
                    with self.subTest(src=src, dst=dst, same_sha1=same, missing=missing):
                        self.same_sha1 = {"f0", "new", "s0", "news"} if same else set()
                        env = self._env(src, dst)
                        env.ev(2, "s0", "V000.srt", src)
                        self._tick(env)
                        for rel in rels.values():
                            path = env.tmp / src / rel
                            self.assertTrue(path.is_file())
                            if missing:
                                path.unlink()
                        self._move(env, dst, 0)
                        env.ev(6, "s0", "V000.srt", dst)
                        env.ev(2, "new", "V000.mkv", src)
                        env.ev(2, "news", "V000.srt", src)
                        self._tick(env)
                        rows = self._rows(env, src)
                        self.assertEqual({f: rows.get(f) for f in rels}, {f: (rel, "synced") for f, rel in rels.items()})
                        self.assertEqual(self._tombs(env), 0)
                        env.ev(22, "news", "V000.srt", src)  # 新文件确实受管：云端删除后本地能清掉
                        env.ev(22, "new", "V000.mkv", src)
                        env.safety(max_delete_ratio=1.0)
                        self._tick(env)
                        self.assertEqual([p.name for p in (env.tmp / src).iterdir()], ["V001.strm"])

    def test_same_content_refill_under_another_name(self) -> None:
        self.same_sha1 = {"f0", "new"}
        for src, dst in ORDERS:
            with self.subTest(src=src, dst=dst):
                env = self._env(src, dst)
                self._move(env, dst, 0)
                env.ev(2, "new", "N.mkv", src)  # 配对后把 V000.strm 改名为 N.strm
                self._tick(env)
                self.assertEqual((env.strm(src), self._tombs(env)), (["N.strm", "V001.strm"], 0))

    def test_move_out_and_back(self) -> None:
        for src, dst in ORDERS:
            with self.subTest(src=src, dst=dst):
                env = self._env(src, dst)
                for to in (dst, src):
                    self._move(env, to, 0)
                    self._tick(env)
                self.assertEqual((env.strm(src), env.strm(dst), self._tombs(env)), (["V000.strm", "V001.strm"], ["K.strm"], 0))

    # ---- issue 21：用户改过的 STRM 保留
    def test_user_edited_strm_survives_in_both_orders(self) -> None:
        for src, dst in ORDERS:
            for refill in ("", "different", "same"):
                with self.subTest(src=src, dst=dst, refill=refill):
                    self.same_sha1 = {"f0", "new"} if refill == "same" else set()
                    env = self._env(src, dst)
                    edited = env.tmp / src / "V000.strm"
                    edited.write_text(EDITED, encoding="utf-8")
                    self._move(env, dst, 0)
                    if refill:
                        env.ev(2, "new", "V000.mkv", src)
                    self._tick(env)
                    if refill == "same":  # 新行接管路径并沿用旧指纹，删除时仍能认出用户改动
                        self.assertEqual(self._rows(env, src)["new"], ("V000.strm", "conflict"))
                        env.ev(22, "new", "V000.mkv", src)
                    elif dst == "a":
                        self.assertEqual(self._tombs(env), 1)
                    self._tick(env)
                    self.assertEqual(edited.read_text(encoding="utf-8"), EDITED)

    def test_unchecked_tombstone_survives_new_file_at_the_same_path(self) -> None:
        """整目录移走后原库新建同名目录并补入同名视频：旧墓碑不在本轮规划范围，不能被顺手清掉。"""
        foreign = "http://example.invalid/mine"
        for name, same_stat in (("X.mkv", False), ("X.mkv", True), ("x.mkv", False)):  # 大小写不同时，区分大小写的盘上是另一个文件
            with self.subTest(refill=name, same_stat=same_stat):
                env = self._env("b", "a")
                env.safety(adopt_existing_strm=False)

                def folder(etype: int, cid: str, parent: str) -> None:
                    env.dir_ev(etype, parent)
                    env.queue[-1] = replace(env.queue[-1], file_id=cid)

                folder(17, "9001", CIDS["b"])
                env.ev(2, "fx", "X.mkv", pid="9001")
                self._tick(env)
                edited = env.tmp / "b" / "D" / "X.strm"
                st = edited.stat()
                text = foreign.ljust(st.st_size, "x") if same_stat else EDITED
                edited.write_text(text, encoding="utf-8")
                if same_stat:  # 大小和时间都没变，只有内容能认出是用户的文件
                    os.utime(edited, ns=(st.st_atime_ns, st.st_mtime_ns))
                folder(6, "9001", CIDS["a"])
                self._tick(env)
                self.assertEqual((env.strm("a"), self._tombs(env)), (["D/X.strm", "K.strm"], 1))
                folder(17, "9002", CIDS["b"])
                env.ev(2, "new", name, pid="9002")
                env.tick()
                self.assertEqual(self._tombs(env), 1)
                env.ev(22, "new", name, pid="9002")
                env.tick()
                self.assertEqual(edited.read_text(encoding="utf-8"), text)
                if not same_stat:
                    env.sync("b", force_delete=True)
                    self.assertEqual(edited.read_text(encoding="utf-8"), text)

    # ---- 崩溃与失败：墓碑保留，下一轮处理完
    def test_crash_or_failure_keeps_tombstone_for_the_next_tick(self) -> None:
        run, commit = sync_mod.execute_plan, ex.apply_file_changes

        def crash_before(plan, **kw):  # 目标库已提交，源库尚未执行
            if plan.mapping.name == "b":
                raise KeyboardInterrupt
            return run(plan, **kw)

        def crash_after_delete(conn, **kw):  # 源库本地文件已删，尚未落库
            if kw["mapping_id"] == 2:
                raise KeyboardInterrupt
            return commit(conn, **kw)

        faults = {
            "crash_before_source": patch.object(sync_mod, "execute_plan", crash_before),
            "crash_before_commit": patch.object(ex, "apply_file_changes", crash_after_delete),
            "delete_fails": patch.object(ex, "delete_file_safe", side_effect=OSError("busy")),
        }
        for label, fault in faults.items():
            for refill in (False, True):
                if label == "crash_before_commit" and refill:
                    continue  # 新文件已写盘未落库：结果与库内删除加补入时崩溃相同，不属于墓碑
                with self.subTest(fault=label, refill=refill):
                    env = self._env("b", "a")
                    self._move(env, "a", 0)
                    if refill:
                        env.ev(2, "new", "V000.mkv", "b")
                    with fault:
                        try:
                            env.tick()
                        except KeyboardInterrupt:
                            pass
                    self.assertEqual(self._tombs(env), 1)
                    env.ev(2, "next", "N.mkv", "b")
                    self._tick(env)
                    self.assertEqual(env.strm("b"), ["N.strm", *(["V000.strm"] if refill else []), "V001.strm"])
                    self.assertEqual((self._tombs(env), "new" in self._rows(env, "b")), (0, refill))

    def test_failed_paired_rewrite_keeps_tombstone_for_the_next_tick(self) -> None:
        self.same_sha1 = {"f0", "new"}
        env = self._env("b", "a")
        self._move(env, "a", 0)
        env.ev(2, "new", "V000.mkv", "b")
        write = ex.atomic_write_bytes

        def full_disk(path, *args, **kw):
            if path.parent.name == "b":
                raise OSError("disk full")
            return write(path, *args, **kw)

        with patch.object(ex, "atomic_write_bytes", full_disk):
            env.tick()
        self.assertEqual(self._tombs(env), 1)
        env.ev(2, "next", "N.mkv", "b")
        self._tick(env)
        self.assertEqual((self._rows(env, "b").get("new"), self._tombs(env)), (("V000.strm", "synced"), 0))

    def test_failed_refill_write_keeps_tombstone_and_later_user_file(self) -> None:
        def broken(*_a, **_kw):
            raise OSError("disk full")

        write = ex.atomic_write_bytes
        for ext in ("strm", "srt"):
            with self.subTest(ext=ext):
                env = self._env("b", "a")
                env.ev(2, "s0", "V000.srt", "b")
                self._tick(env)
                self._move(env, "a", 0)
                env.ev(6, "s0", "V000.srt", "a")
                env.ev(2, "new", "V000.mkv", "b")
                env.ev(2, "news", "V000.srt", "b")
                mine = env.tmp / "b" / f"V000.{ext}"
                strm = patch.object(ex, "atomic_write_bytes", lambda p, *a, **kw: (broken if p == mine else write)(p, *a, **kw))
                sub = patch("hub115.sync.subtitles.atomic_write_bytes", lambda p, *a, **kw: (broken if p == mine else write)(p, *a, **kw))
                with strm, sub:
                    env.tick()
                self.assertFalse(mine.exists())
                self.assertEqual(self._tombs(env), 1 if ext == "strm" else 0)  # 字幕在目标库最后才落库，源库原行已删，本就不留墓碑
                mine.write_text(EDITED, encoding="utf-8")  # 重试前用户在原路径放了自己的文件
                env.ev(2, "next", "N.mkv", "b")
                env.tick()
                self.assertEqual(mine.read_text(encoding="utf-8"), EDITED)

    def test_repeated_write_failure_keeps_tombstone(self) -> None:
        env = self._env("b", "a")
        mine, write = env.tmp / "b" / "V000.strm", ex.atomic_write_bytes

        def broken(path, *a, **kw):
            if path == mine:
                raise OSError("disk full")
            return write(path, *a, **kw)

        self._move(env, "a", 0)
        env.ev(2, "new", "V000.mkv", "b")
        with patch.object(ex, "atomic_write_bytes", broken):
            for i in range(3):
                env.tick()
                self.assertEqual((mine.exists(), self._tombs(env)), (False, 1))
                env.ev(2, f"n{i}", f"N{i}.mkv", "b")
        mine.write_text(EDITED, encoding="utf-8")  # 恢复写入前用户在原路径放了自己的文件
        env.tick()
        self.assertEqual(mine.read_text(encoding="utf-8"), EDITED)

    def test_failed_subtitle_refill_keeps_tombstone_and_retry(self) -> None:
        """目标库已有同大小字幕时会先提交并留下墓碑；源库同内容字幕下载失败，不能让 error 行顶掉墓碑。"""
        self.same_sha1 = {"s0", "news"}
        env = self._env("b", "a")
        env.ev(2, "av", "V000.mkv", "a")
        env.ev(2, "s0", "V000.srt", "b")
        self._tick(env)
        (env.tmp / "b" / "V000.srt").rename(env.tmp / "a" / "V000.srt")
        env.ev(6, "s0", "V000.srt", "a")
        env.ev(2, "news", "V000.srt", "b")
        with patch("hub115.sync.subtitles.atomic_write_bytes", side_effect=OSError("disk full")):
            env.tick()
        self.assertEqual((self._tombs(env), env.pulls()), (1, [(CIDS["b"], "queued", 0)]))
        env.ev(2, "next", "N.mkv", "b")  # 恢复写入后补齐
        self._tick(env)
        self.assertEqual((self._rows(env, "b").get("news"), self._tombs(env)), (("V000.srt", "synced"), 0))

    # ---- 熔断对照：不得放过真实的大批删除
    def test_mass_move_and_mass_delete_still_freeze(self) -> None:
        for src, dst in ORDERS:
            with self.subTest(src=src, dst=dst, case="同批移出超限"):
                env = self._env(src, dst, files=189)
                self._move(env, dst, *range(101))
                self._tick(env)
                self.assertEqual((env.flag(src), len(env.strm(src))), ("held", 189))
            with self.subTest(src=src, dst=dst, case="移出后再大批删除"):
                env = self._env(src, dst, files=189)
                self._move(env, dst, *range(18))
                self._tick(env)
                self._delete(env, src, *range(18, 36))  # 18/171 超过 10%
                self._tick(env)
                self.assertEqual((env.flag(src), len(env.strm(src))), ("held", 171))

    def test_guard_counts_only_files_still_on_disk_in_both_orders(self) -> None:
        # (文件数, 移出, 再删, 比例上限, 是否冻结)，期望值与引入墓碑前的 v0.7.2 实测一致
        for files, moved, deleted, ratio, held in (
            (20, 1, 18, 0.1, False), (189, 18, 17, 0.1, False), (189, 18, 18, 0.1, True), (120, 18, 90, 1.0, False), (120, 18, 101, 1.0, True),
        ):
            for src, dst in ORDERS:
                with self.subTest(src=src, files=files, moved=moved, deleted=deleted):
                    env = self._env(src, dst, files=files)
                    env.safety(max_delete_ratio=ratio)
                    self._move(env, dst, *range(moved))
                    self._tick(env)
                    self._delete(env, src, *range(moved, moved + deleted))
                    self._tick(env)
                    left = files - moved - (0 if held else deleted)
                    self.assertEqual((env.flag(src), len(env.strm(src))), ("held" if held else "", left))

    def test_moved_file_already_missing_on_disk_is_not_counted_later(self) -> None:
        for src, dst in ORDERS:
            with self.subTest(src=src, dst=dst):
                env = self._env(src, dst, files=30)
                for i in range(3):
                    (env.tmp / src / f"V{i:03d}.strm").unlink()
                self._move(env, dst, 0, 1, 2)
                self._tick(env)
                self.assertEqual(self._tombs(env), 0)
                self._delete(env, src, 3)
                self._tick(env)
                self.assertEqual((env.flag(src), len(env.strm(src))), ("", 26))

    def test_kept_user_edited_file_still_counts(self) -> None:
        env = self._env("b", "a", files=30)
        (env.tmp / "b" / "V000.strm").write_text(EDITED, encoding="utf-8")
        self._move(env, "a", 0)
        self._tick(env)
        self._delete(env, "b", 1, 2, 3)  # 真实待删 3，加上仍在盘上的墓碑为 4/30
        self._tick(env)
        self.assertEqual((env.flag("b"), len(env.strm("b")), self._tombs(env)), ("held", 30, 1))

    def test_unreadable_file_is_treated_as_still_there(self) -> None:
        """墓碑本身进入规划时读不到文件：不能当成已删，读得到后仍由墓碑清掉。"""
        real_stat, real_lstat = RealDiskProbe.stat, ex.os.lstat

        def no_stat(probe, rel):
            return None if rel == "V000.strm" and probe.local_root.name == "b" else real_stat(probe, rel)

        def no_lstat(path, *a, **kw):
            if str(path).endswith("/b/V000.strm"):
                raise PermissionError(path)
            return real_lstat(path, *a, **kw)

        for still_failing in (False, True):  # 执行时已恢复 / 仍读不到
            with self.subTest(still_failing=still_failing):
                env = self._env("b", "a")
                self._move(env, "a", 0)
                with patch.object(ex, "delete_file_safe", side_effect=OSError("busy")):
                    env.tick()
                self.assertEqual(self._tombs(env), 1)
                env.ev(2, "n1", "N1.mkv", "b")
                with patch.object(RealDiskProbe, "stat", no_stat), patch.object(ex.os, "lstat", no_lstat if still_failing else real_lstat):
                    self._tick(env)
                self.assertEqual((self._tombs(env), (env.tmp / "b" / "V000.strm").exists()), (1, True))
                env.ev(2, "n2", "N2.mkv", "b")
                self._tick(env)
                self.assertEqual((self._tombs(env), env.strm("b")), (0, ["N1.strm", "N2.strm", "V001.strm"]))

    def test_transient_stat_error_cannot_disable_the_ratio_guard(self) -> None:
        env = self._env("b", "a", files=20)
        (env.tmp / "b" / "V000.strm").write_text(EDITED, encoding="utf-8")
        real, failed = RealDiskProbe.stat, []

        def flaky(probe, rel):
            if rel == "V000.strm" and probe.local_root.name == "b":
                failed.append(rel)
                return None
            return real(probe, rel)

        with patch.object(RealDiskProbe, "stat", flaky):  # 移出当轮和删除当轮都读不到
            self._move(env, "a", 0)
            self._tick(env)
            self.assertTrue(failed)
            self.assertEqual((len(env.strm("b")), self._tombs(env)), (20, 1))
            self._delete(env, "b", *range(1, 19))
            self._tick(env)
        self.assertEqual((env.flag("b"), len(env.strm("b")), self._tombs(env)), ("held", 20, 1))


if __name__ == "__main__":
    unittest.main()
