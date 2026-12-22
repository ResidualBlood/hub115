# -*- coding: utf-8 -*-
"""镜像清理与复用：分不清外层目录，或 GD 源超过层级上限时，整单暂缓，只保留不删。"""

from __future__ import annotations

import os
import random
import shutil
import unittest
from types import SimpleNamespace as NS
from typing import Any, Optional
from unittest import mock

import hub115.backup.transfer_engine as te
import hub115.rapid.engine as re_mod
import test_backup_mirror_prune as base
from hub115.backup.filters import BackupFileFilter
from hub115.backup.endpoints import LocalBrowseService
from hub115.core.db import connect
from hub115.rapid.dao import rapid_job_create
from hub115.storages.local_driver import LocalStorageDriver

_UNIV = te.UniversalTransferEngine
_GATE = NS(close=lambda: None)
_A, _B = "A" * 40, "B" * 40
_quiet = lambda *a, **k: None


def _done(engine, item) -> None:
    engine._save_item_state(int(item["id"]), state="exists")


class _Fake115:
    """115 目标端：nodes 为 {id: (父 id, 名称, sha1；None 表示目录)}，根为 50。删除目录会连同整棵子树。"""

    def __init__(self, nodes: dict[str, tuple[str, str, Optional[str]]], *, flat: bool = True) -> None:
        self.nodes, self.flat = dict(nodes), flat
        self.deleted: list[str] = []
        self.touched: list[str] = []

    def _row(self, i: str) -> dict[str, Any]:
        pid, name, sha = self.nodes[i]
        return {"id": i, "parent_id": pid, "name": name, "is_dir": sha is None, "size": 0 if sha is None else 10,
                "sha1": sha or "", "mtime": 1, "pickcode": i}

    def _under(self, cid: str) -> list[str]:
        out = [i for i, n in self.nodes.items() if n[0] == cid]
        return out + [x for i in out if self.nodes[i][2] is None for x in self._under(i)]

    def get_item_info(self, cid: str) -> dict[str, int]:
        sub = self._under(cid)
        dirs = sum(self.nodes[i][2] is None for i in sub)
        return {"file_count": len(sub) - dirs, "folder_count": dirs}

    def list_dirs_flat(self, cid: str) -> list[dict[str, Any]]:
        if not self.flat:
            raise RuntimeError("flat unavailable")
        return [self._row(i) for i, n in self.nodes.items() if n[2] is None]

    def list_files_flat(self, cid: str):
        rows = [self._row(i) for i, n in self.nodes.items() if n[2] is not None]
        return rows, [], len(rows)

    def list_dir_page(self, cid: str, offset: int = 0, limit: int = 200, **k) -> dict[str, Any]:
        rows = [self._row(i) for i, n in self.nodes.items() if n[0] == cid]
        return {"items": rows[offset : offset + limit], "count": len(rows)}

    def batch_delete(self, ids, chunk_size: int = 200) -> dict[str, Any]:
        for i in ids:
            self.deleted += [x for x in [i, *self._under(i)] if x not in self.deleted]
        return {"deleted_fids": list(ids)}

    def batch_move(self, ids, cid, check_conflict: bool = True) -> dict[str, Any]:
        self.touched += list(ids)
        return {"moved_fids": list(ids)}

    def batch_rename(self, pairs, **k) -> dict[str, Any]:
        self.touched += [p[0] for p in pairs]
        return {"renamed_fids": [p[0] for p in pairs]}

    def ensure_dir(self, name: str, pid: str = "0") -> str:
        return f"new-{pid}-{name}"


class _Case(base._Base):
    def to_mount(self, driver=None, **opts) -> dict:
        def init(engine) -> None:
            engine._mount_dst = driver or LocalStorageDriver(
                NS(options={}, root_path=str(self.dst), name="nas"), LocalBrowseService(lambda: self.cfg))

        with mock.patch.object(_UNIV, "_init_clients", init), mock.patch.object(_UNIV, "_process_one_item", _done):
            return self._run(self._job({"kind": "local", "path": str(self.src)},
                                       {"kind": "local", "mount_id": 1, "id": "", "path": "/"}, **opts))

    def to_local(self, **opts) -> dict:
        with mock.patch.object(_UNIV, "_process_one_item", _done):
            return self._run_local(**opts)

    def to_115(self, api: _Fake115, src_ep: Optional[dict] = None, **opts) -> dict:
        with mock.patch.multiple(_UNIV, _make_115_client=lambda s, a: (api, _GATE, "1"), _process_one_item=_done,
                                 _save_115_disk_snapshot=_quiet, _try_load_115_disk_snapshot=_quiet):
            return self._run(self._job(src_ep or {"kind": "local", "path": str(self.src)},
                                       {"kind": "115", "id": "50", "path": "/backup"}, **opts))

    def rapid(self, api: _Fake115, gd_tree: dict[str, list[tuple]], *, root: str = "lib", **opts) -> str:
        """gd_tree: 文件夹 id -> [(id, 名称, sha1；None 表示目录)]，根为 g0。返回 prune_held。"""
        item = lambda i, n, s: {"id": i, "name": n, "is_dir": s is None, "size": 10 if s else 0, "sha1": s or ""}
        gd = NS(get_file=lambda i: item("g0", root, None), close=_quiet,
                list_folder=lambda f, **k: {"items": [item(*x) for x in gd_tree.get(f, [])], "next_page_token": ""})
        runtime = NS(client_id="", client_secret="", refresh_token="", proxy="", rate=1.0, name="gd")
        conn = connect(self.cfg.db_path)
        jid = rapid_job_create(conn, drive_id=None, drive_name="gd", src_items=[{"id": "g0"}], dst_cid="50",
                               dst_path="/backup", options={"sync_mode": "sync", "dir_mode": "contents", **opts})
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("UPDATE rapid_jobs SET drive_id=1 WHERE id=?", (jid,))
        conn.commit()
        conn.close()

        def done(engine, it) -> None:
            with engine._db_lock:
                engine._conn.execute("UPDATE rapid_job_items SET state='exists' WHERE id=?", (it["id"],))
                engine._conn.commit()

        with mock.patch.object(re_mod, "CloudRegistry", lambda f: NS(get_drive_runtime=lambda d: runtime)), \
             mock.patch.object(re_mod, "GDriveClient", lambda **k: gd), \
             mock.patch.object(re_mod, "create_client", lambda **k: (api, _GATE)), \
             mock.patch.object(re_mod, "resolve_master_uid", lambda c: "1"), \
             mock.patch.object(re_mod.RapidEngine, "_process_one_item", done):
            engine = re_mod.RapidEngine(self.cfg, jid)
            self.assertEqual(engine.run(), 0)
        return str(engine._sync_stats["prune_held"])

    def assertUntouched(self, api: _Fake115) -> None:
        self.assertEqual((api.deleted, api.touched), ([], []))


class OuterFolderTests(_Case):
    """#15：目标根下有多个只差大小写的外层目录时，分不清哪个是自己的。"""

    def setUp(self) -> None:
        super().setUp()
        self.src = self.tmp / "Movies"
        base._write(self.src, "a.mkv")

    def test_local_and_mount_targets(self) -> None:
        for run in (self.to_local, self.to_mount):
            base._write(self.dst, "Movies/a.mkv", "Movies/old.mkv", "movies/private.mkv")
            job = run(dir_mode="keep_root")
            self.assertEqual(base._files(self.dst), {"Movies/a.mkv", "Movies/old.mkv", "movies/private.mkv"})
            self.assertTrue(job["sync_stats"]["prune_held"])

    def test_115_target(self) -> None:
        nodes = {"100": ("50", "Movies", None), "200": ("50", "movies", None), "a": ("100", "a.mkv", _A),
                 "p": ("200", "private.mkv", _B)}
        for flat in (True, False):
            api = _Fake115(nodes, flat=flat)
            self.to_115(api, dir_mode="keep_root")
            self.assertUntouched(api)

    def test_rapid_engine_neither_deletes_nor_reuses(self) -> None:
        api = _Fake115({"100": ("50", "Movies", None), "200": ("50", "movies", None),
                        "p": ("200", "private.nfo", _A), "q": ("200", "other.nfo", _B)})
        self.rapid(api, {"g0": [("g1", "movie.nfo", _A)]}, root="Movies", dir_mode="keep_root")
        self.assertUntouched(api)

    def test_single_outer_folder_is_still_pruned(self) -> None:
        base._write(self.dst, "Movies/a.mkv", "Movies/old/x.mkv", "Photos/p.jpg")
        self.to_mount(dir_mode="keep_root")
        self.assertEqual(base._files(self.dst), {"Movies/a.mkv", "Photos/p.jpg"})
        self.assertFalse((self.dst / "Movies/old").exists())


class DepthLimitTests(_Case):
    """#16-8：GD 源超过层级上限时既不清理也不复用。"""

    def test_complete_listing_is_still_reused_and_pruned(self) -> None:
        api = _Fake115({"f1": ("50", "old.nfo", _A), "1": ("50", "gone", None), "f2": ("1", "x.nfo", _B)})
        self.assertEqual(self.rapid(api, {"g0": [("g1", "movie.nfo", _A)]}), "")
        self.assertEqual((api.touched, api.deleted), (["f1"], ["f2", "1"]))

    def _deep_gd(self, levels: int) -> dict[str, list[tuple]]:
        tree: dict[str, list[tuple]] = {f"g{i}": [(f"g{i + 1}", "d", None)] for i in range(levels)}
        tree[f"g{levels}"] = [("deep", "deep.mkv", _B)]
        tree["g0"].append(("a", "a.mkv", _A))
        return tree

    def _from_gd(self, tree: dict[str, list[tuple]]) -> None:
        rows = lambda f: [{"id": i, "name": n, "is_dir": s is None, "size": 10, "sha1": s or ""} for i, n, s in tree[f]]

        def init(engine) -> None:
            engine._gd_src = NS(list_folder=lambda f, **k: {"items": rows(f), "next_page_token": ""}, close=_quiet)

        with mock.patch.object(_UNIV, "_init_clients", init), mock.patch.object(_UNIV, "_process_one_item", _done):
            self._run(self._job({"kind": "gdrive", "drive_id": 1, "id": "g0", "path": "/s"},
                                {"kind": "local", "path": str(self.dst)}, dir_mode="flatten"))

    def test_gdrive_source_beyond_depth_limit(self) -> None:
        base._write(self.dst, "a.mkv", "deep.mkv", "old.mkv")
        self._from_gd(self._deep_gd(41))
        self.assertEqual(base._files(self.dst), {"a.mkv", "deep.mkv", "old.mkv"})
        self._from_gd(self._deep_gd(40))  # 没超过上限：照常清理
        self.assertEqual(base._files(self.dst), {"a.mkv", "deep.mkv"})

    def test_rapid_engine_source_beyond_depth_limit(self) -> None:
        nodes = {"a": ("50", "a.mkv", _A), "deep": ("50", "deep.mkv", _B), "old": ("50", "old.mkv", "C" * 40)}
        api = _Fake115(nodes)
        held = self.rapid(api, self._deep_gd(65), dir_mode="flatten")
        self.assertUntouched(api)
        self.assertTrue(held)
        api = _Fake115(nodes)
        self.rapid(api, self._deep_gd(40), dir_mode="flatten")
        self.assertEqual(api.deleted, ["old"])


_DIRS = ("Movies", "movies", "Sub", "sub", "Neu")
_FILES = ("a.mkv", "A.mkv", "b.mkv", "c.nfo", "d.mkv")
_RULES = ("Sub", "*.nfo", "re:^Movies/Neu/")


class RandomTreeTests(_Case):
    """随机目录结构：范围外、被排除、源端仍有的文件从不被删；外层目录分不清时一个都不删；其余多余文件照常清理。"""

    RUNS = 30

    def _tree(self, rng: random.Random, dirs: tuple, files: tuple, n: int) -> set[str]:
        return {"/".join([*rng.choices(dirs, k=rng.randint(0, 2)), rng.choice(files)]) for _ in range(n)}

    def _scenario(self, seed: int, *, plain: bool = False):
        rng = random.Random(seed)
        dirs, files = (("Movies", "Sub", "Neu"), ("a.mkv", "b.mkv", "c.nfo", "d.mkv")) if plain else (_DIRS, _FILES)
        src, dst = self._tree(rng, dirs, files, 4), self._tree(rng, dirs, files, 7)
        keep_root = rng.random() < 0.5
        if keep_root:
            dst |= {f"Movies/{p}" for p in rng.sample(sorted(src), len(src) // 2)}
        rules = [] if plain else rng.sample(_RULES, rng.randint(0, 2))
        opts = {"dir_mode": "keep_root" if keep_root else "contents", "filters": {"exclude_patterns": rules}}
        return rng, src, dst, keep_root, opts

    def _protected(self, src: set[str], dst: set[str], keep_root: bool, opts: dict) -> set[str]:
        """不看引擎实现，只按源端扫描的规则和原始路径判断哪些目标文件必须保留。"""
        def scoped(p: str) -> bool:
            return not keep_root or p.startswith("Movies/")

        # 整单暂缓：外层目录分不清
        if keep_root and {"Movies", "movies"} <= {p.split("/")[0] for p in dst if "/" in p}:
            return set(dst)
        filt = BackupFileFilter(opts["filters"])
        expected = {(f"Movies/{p}" if keep_root else p).casefold() for p in src}
        out = set()
        for p in dst:
            *dirs, name = p.split("/")
            excluded = any(filt.should_skip_dir(d, "/".join(dirs[: i + 1]))[0] for i, d in enumerate(dirs)) \
                or not filt.evaluate_file(name, rel_dir="/".join(dirs), size=10)[0]
            if excluded or not scoped(p) or p.casefold() in expected:
                out.add(p)
        return out

    def _check(self, seed: int, src, dst, left: set[str], keep_root: bool, opts: dict, plain: bool) -> int:
        must = self._protected(src, dst, keep_root, opts)
        ctx = f"seed={seed} src={sorted(src)} dst={sorted(dst)} opts={opts}"
        self.assertLessEqual(must, left, ctx)
        if plain:
            self.assertEqual(left & dst, must, ctx)
        return len(dst - left)

    def _reset(self, src: set[str], dst: set[str]) -> None:
        for i, root in enumerate((self.tmp / "Movies", self.dst)):
            shutil.rmtree(root, ignore_errors=True)
            root.mkdir()
            base._write(root, *(src if i == 0 else dst))
        self.src = self.tmp / "Movies"

    def _run_fs(self, run, *, plain: bool) -> None:
        pruned = 0
        for seed in range(self.RUNS):
            _, src, dst, keep_root, opts = self._scenario(seed, plain=plain)
            if keep_root and not any(p.startswith("Movies/") for p in dst):
                dst.add("Movies/old.mkv")  # 只有折叠同名的目录时，引擎把它当外层目录，不属于「范围外」
            self._reset(src, dst)
            run(**opts)
            pruned += self._check(seed, src, dst, base._files(self.dst), keep_root, opts, plain)
        self.assertGreater(pruned, 0)

    def test_local_target(self) -> None:
        self._run_fs(self.to_local, plain=False)

    def test_local_target_plain_names(self) -> None:
        self._run_fs(self.to_local, plain=True)

    def test_mount_target(self) -> None:
        self._run_fs(self.to_mount, plain=False)

    def test_mount_target_plain_names(self) -> None:
        self._run_fs(self.to_mount, plain=True)

    def _nodes(self, rng: random.Random, dst: set[str]) -> dict:
        ids: dict[str, str] = {"": "50"}
        nodes = {}
        for p in rng.sample(sorted(dst), len(dst)):
            cur = ""
            for seg in p.split("/")[:-1]:
                nxt = f"{cur}/{seg}" if cur else seg
                if nxt not in ids:
                    ids[nxt] = str(100 + len(ids))
                    nodes[ids[nxt]] = (ids[cur], seg, None)
                cur = nxt
            nodes[f"f:{p}"] = (ids[cur], p.rsplit("/", 1)[-1], f"{rng.randint(0, 9)}" * 40)
        return nodes

    def _run_115(self, engine: str, *, plain: bool) -> None:
        pruned = 0
        for seed in range(self.RUNS):
            rng, src, dst, keep_root, opts = self._scenario(seed, plain=plain)
            if keep_root and not any(p.startswith("Movies/") for p in dst):
                dst.add("Movies/old.mkv")
            nodes = self._nodes(rng, dst)
            api = _Fake115(nodes, flat=engine != "bfs")
            if engine == "rapid":
                tree: dict[str, list[tuple]] = {"g0": []}
                for p in sorted(src):
                    cur = "g0"
                    for seg in p.split("/")[:-1]:
                        sub = f"{cur}/{seg}"
                        if sub not in tree:
                            tree[cur].append((sub, seg, None))
                            tree[sub] = []
                        cur = sub
                    tree[cur].append((f"s:{p}", p.rsplit("/", 1)[-1], f"{rng.randint(0, 9)}" * 40))
                self.rapid(api, tree, root="Movies", **opts)
            else:
                self._reset(src, set())
                self.to_115(api, **opts)
            gone = {i[2:] for i in (*api.deleted, *api.touched) if i.startswith("f:")}
            if plain and engine == "rapid":  # 复用会移走多余文件，只核对没碰该保留的
                self._check(seed, src, dst, dst - gone, keep_root, opts, False)
                pruned += len(gone)
            else:
                pruned += self._check(seed, src, dst, dst - gone, keep_root, opts, plain)
        self.assertGreater(pruned, 0)

    def test_115_flat_target(self) -> None:
        self._run_115("flat", plain=False)
        self._run_115("flat", plain=True)

    def test_115_page_by_page_target(self) -> None:
        self._run_115("bfs", plain=False)
        self._run_115("bfs", plain=True)

    def test_rapid_engine(self) -> None:
        self._run_115("rapid", plain=False)
        self._run_115("rapid", plain=True)


if __name__ == "__main__":
    unittest.main()
