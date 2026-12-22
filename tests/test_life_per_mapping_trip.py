# -*- coding: utf-8 -*-
"""Life tests: a delete_held mapping is frozen on its own; a single-mapping full sync is the only way to thaw it."""

from __future__ import annotations

import contextlib
import gzip
import io
import json
import shlex
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from api115 import BatchFatalError, BudgetExceededError
from api115.life import LifeFetchResult
import hub115.sync.life as life_mod
from hub115 import cli
from hub115.core.config import MappingCfg
from hub115.core.db import (
    connect, fs_ops_add, life_cleanup, life_commit_applied, life_get_state, life_set_state, load_mapping_row, pull_enqueue, pull_store_payload,
)
from hub115.core.locks import (
    AccountLockBusyError, LifeSingletonBusyError, WriteLockBusyError, hub_write_lock, life_singleton_lock,
)
from hub115.drive.linkage import apply_pending_fs_ops
from hub115.sync import run_sync
from hub115.sync.life import LifeEngine, get_life_status_snapshot
from hub115.sync.remote import MappingAbortError, RemoteTree, tree_cache_path
from test_pr7_life_consistency_guards import _ev, _make_cfg, _rf, _seed

CIDS = {"a": "1000", "b": "2000"}
A_ALL = ["A1.strm", "A2.strm", "A3.strm"]


class _Env:
    """两个映射 a / b；事件经真实 tick() 消费，全量对账走真实 run_sync，只替换 115 会话与拉树。"""

    def __init__(self, tmp: Path):
        maps = tuple(MappingCfg(name=n, cloud=c, local_root=tmp / n, enabled=True) for n, c in CIDS.items())
        for m in maps:
            m.local_root.mkdir(parents=True)
        self.tmp = tmp
        self.cfg = _make_cfg(tmp, mappings=maps)
        self.safety(max_delete_count=0, fsync=True)
        for m in maps:
            _seed(self.cfg, m, {}, cid=m.cloud, cur=100)
        self.eid = 100
        self.queue: list = []
        self.cloud: dict[str, dict[str, str]] = {"a": {}, "b": {}}  # 映射 -> {fid: 根目录下的文件名}
        self.fetched: list[str] = []
        self.ancestors: dict[str, list] = {}
        self.logs: list[str] = []
        self.fetch_hook = None
        self.sub_download = None
        self.latest = lambda **_k: (self.eid, 1_700_000_000 + self.eid)

    def safety(self, **kw) -> None:
        self.cfg = replace(self.cfg, safety=replace(self.cfg.safety, **kw))

    def _session(self, *_a, **_k):
        events, self.queue = self.queue, []
        api = SimpleNamespace(
            iter_life_events=lambda **k: LifeFetchResult(
                events=events, max_id=self.eid, max_time=1_700_000_000 + self.eid,
                channel="app", raw_count=len(events), truncated=False,
            ),
            ensure_life_recording=lambda: None,
            get_dir_ancestors=lambda pid: self.ancestors[pid],
        )
        return contextlib.nullcontext(SimpleNamespace(api=api, gate=SimpleNamespace(call_count=0)))

    def _full_session(self, *_a, **_k):
        api = SimpleNamespace(
            latest_life_event=lambda **k: self.latest(**k),
            read_small_file=lambda *a, **k: self.sub_download(*a, **k),
        )
        return contextlib.nullcontext(SimpleNamespace(api=api, gate=SimpleNamespace(call_count=1, summary_line=lambda: "")))

    def _load_tree(self, _api, mcfg, _cfg, **kw):
        self.fetched.append(mcfg.name)
        files = {
            fid: _rf(fid, mcfg.cloud, nm, "subtitle" if nm.endswith(".srt") else "video")
            for fid, nm in self.cloud[mcfg.name].items()
        }
        tree = RemoteTree(
            mapping=mcfg, scan_cid=mcfg.cloud, scan_path=f"/{mcfg.name}", dirs={}, all_descendant_cids=set(),
            files=files, unresolved_fids=set(), reported_count=len(files), listed_count=len(files), complete=True,
            snapshot_at=int(time.time()), life_cursor=kw["life_cursor"], subs_complete=True,
        )
        if self.fetch_hook:
            self.fetch_hook(tree)
        return tree

    def ev(self, etype: int, fid: str, name: str, m: str = "a", pid: str = "") -> None:
        """发一条事件，并同步更新模拟云端。"""
        self.eid += 1
        self.queue.append(_ev(self.eid, etype, fid, pid or CIDS[m], name))
        for files in self.cloud.values():
            files.pop(fid, None)
        if etype != 22 and not pid:
            self.cloud[m][fid] = name

    def dir_ev(self, etype: int, pid: str, name: str = "D") -> None:
        """目录 D (9001) 的事件。"""
        self.eid += 1
        self.queue.append(replace(_ev(self.eid, etype, "9001", pid, name), sha1="", pickcode="fabc", is_dir_hint=True))

    def tick(self):
        with patch("hub115.sync.life.SyncSession", self._session):
            return LifeEngine(self.cfg, self.logs.append).tick(force=True)

    @contextlib.contextmanager
    def full(self):
        with patch("hub115.sync.SyncSession", self._full_session), patch("hub115.sync.load_remote_tree", self._load_tree):
            yield

    def sync(self, *names: str, max_del: int | None = None, **kw) -> int:
        if max_del is not None:
            self.safety(max_delete_count=max_del)
        with self.full():
            return run_sync(
                self.cfg, apply=True, force_refresh=True, mapping_names=names or ("a",), logger=self.logs.append, **kw
            ).exit_code

    def cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with self.full(), patch("hub115.cli.load_config", return_value=self.cfg), patch("hub115.cli._setup_logger"), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return cli.main(list(argv)), out.getvalue(), err.getvalue()

    def strm(self, name: str) -> list[str]:
        root = self.tmp / name
        return sorted(p.relative_to(root).as_posix() for p in root.rglob("*.strm"))

    def query(self, fn):
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            return fn(conn)
        finally:
            conn.close()

    def flag(self, name: str) -> str:
        return self.query(lambda c: load_mapping_row(c, name)).life_flag

    def state(self) -> dict:
        return self.query(life_get_state)

    def pulls(self) -> list[tuple]:
        return self.query(lambda c: [tuple(r) for r in c.execute("SELECT cid, state, attempts FROM life_pending_pull ORDER BY cid")])

    def reason(self, name: str = "a") -> str:
        return get_life_status_snapshot(self.cfg)["held_reasons"].get(name, "")

    def seed_files(self) -> None:
        for n in (1, 2, 3):
            self.ev(2, f"fa{n}", f"A{n}.mkv")
        self.ev(2, "fb1", "B1.mkv", "b")
        self.tick()

    def freeze_a(self) -> None:
        self.seed_files()
        self.ev(22, "fa1", "A1.mkv")
        self.tick()

    def ready_pull(self, cid: str, mapping: str, **kw) -> None:
        payload = {"kind": "relist", "root_cid": cid, "pulled_at": 1, "dirs": [], "files": []}

        def put(c):
            pull_enqueue(c, cid, kind="relist", mapping_name=mapping, **kw)
            pull_store_payload(c, cid, gzip.compress(json.dumps(payload).encode()), pulled_at=1)
        self.query(put)

    def panel_delete(self, fid: str, name: str, *, confirm: int = 1, age_days: int = 0) -> None:
        """面板删除：云端已完成，再跑一次本地联动。"""
        self.cloud["a"].pop(fid, None)
        self.query(lambda c: (
            fs_ops_add(c, op="delete", uid="11111", payload={
                "confirm_local": confirm, "items": [{"fid": fid, "pid": CIDS["a"], "name": name, "is_dir": False}],
            }),
            c.execute("UPDATE fs_ops SET created_at = created_at - ?", (age_days * 86400,)),
        ))
        apply_pending_fs_ops(self.cfg)


class TestLifePerMappingTrip(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.env = _Env(Path(td.name))

    # ---- 冻结
    def test_only_tripped_mapping_freezes_and_reason_is_visible(self) -> None:
        env = self.env
        env.freeze_a()
        self.assertEqual((env.state()["status"], env.flag("a"), env.flag("b")), ("idle", "held", ""))
        env.tick()
        self.assertEqual(env.state()["applied_id"], env.eid)  # 触发熔断的事件下一轮即清除，不阻塞全局游标
        env.ev(2, "fb2", "B2.mkv", "b")
        self.assertEqual((env.tick().status, env.strm("a"), env.strm("b")), ("applied", A_ALL, ["B1.strm", "B2.strm"]))
        self.assertIn("超过上限 0", env.reason())
        for action in ("status", "resume"):
            _, out, _ = env.cli("life", action)
            self.assertIn("已冻结映射: a（待删数 1 超过上限 0", out)
            self.assertIn("sync --apply --force-refresh --mapping=a", out)
        self.assertEqual(env.flag("a"), "held")  # resume 只管全局状态，不解冻

    def test_frozen_mapping_is_not_planned_pulled_or_modified(self) -> None:
        env = self.env
        env.dir_ev(17, CIDS["a"])
        env.freeze_a()
        runs = lambda c: (c.execute("SELECT COUNT(*) FROM sync_runs").fetchone()[0], load_mapping_row(c, "a").tree_life_id)
        before = env.query(runs)
        for cid in (CIDS["a"], "9001"):  # 未写映射名的旧补拉，按库内归属识别
            env.query(lambda c, cid=cid: pull_enqueue(c, cid, kind="relist"))
        env.ev(2, "fa4", "A4.mkv")
        env.ev(22, "fa2", "A2.mkv")
        env.ancestors["9101"] = [(CIDS["a"], "a"), ("9101", "Old")]
        env.ev(2, "fx", "X.mkv", pid="9101")  # 冻结映射下的未知目录
        with patch("hub115.sync.life.apply_trees_locked") as plan, patch("hub115.sync.life.load_subtree_payload") as sub, \
                patch("hub115.sync.life.relist_dir_payload") as relist:
            env.tick()
            env.tick()
        self.assertEqual((plan.call_count, sub.call_count, relist.call_count, env.pulls()), (0, 0, 0, []))
        self.assertEqual((env.strm("a"), env.query(runs), env.state()["applied_id"]), (A_ALL, before, env.eid))

    def test_frozen_mapping_without_cache_does_not_block_others(self) -> None:
        env = self.env
        env.safety(naming_mode="posix")
        for m in env.cfg.mappings:
            _seed(env.cfg, m, {}, cid=m.cloud, cur=100)
        env.freeze_a()
        tree_cache_path(env.cfg, "a").unlink()
        env.ev(2, "fa4", "A4.mkv")
        env.ev(2, "fb2", "B2.mkv", "b")
        env.tick()
        self.assertEqual((env.strm("b"), env.state()["needs_full"]), (["B1.strm", "B2.strm"], 0))

    def test_frozen_root_deletion_still_trips_globally(self) -> None:
        env = self.env
        env.freeze_a()
        env.ev(22, CIDS["a"], "a", pid="0")
        self.assertEqual((env.tick().status, env.state()["status"], env.strm("a")), ("tripped", "tripped", A_ALL))

    def test_root_deletion_already_covered_by_full_sync_does_not_trip(self) -> None:
        env = self.env
        env.seed_files()
        root_deleted = replace(_ev(env.eid + 1, 22, CIDS["a"], "0", "a"))
        env.eid += 1
        self.assertEqual(env.sync(), 0)  # 根目录已恢复，全量快照覆盖了删除事件
        env.panel_delete("fa1", "A1.mkv", confirm=0)
        self.assertEqual(env.flag("a"), "held")
        env.queue.append(root_deleted)
        env.tick()
        self.assertEqual(env.state()["status"], "idle")

    def test_freeze_reason_and_cursor_cannot_diverge(self) -> None:
        env = self.env
        env.seed_files()
        env.ev(22, "fa1", "A1.mkv")
        with patch("hub115.sync.life.mapping_set_held", side_effect=OSError("db write")), self.assertRaises(OSError):
            env.tick()
        self.assertEqual((env.flag("a"), env.state()["applied_id"]), ("", env.eid - 1))  # 整轮未提交，下一轮重来
        env.tick()
        self.assertEqual(env.flag("a"), "held")
        self.assertIn("超过上限 0", env.reason())

    def test_panel_linkage_does_not_replay_partial_history_onto_frozen_mapping(self) -> None:
        env = self.env
        env.freeze_a()
        env.safety(max_delete_count=1)
        env.ev(6, "fb1", "B1.mkv")  # b 的文件移入 a：b 应用过，留有记录
        env.tick()
        env.ev(22, "fb1", "B1.mkv")  # 随后在 a 中删除：按监控外清除，没有记录
        env.tick()
        env.panel_delete("fa2", "A2.mkv")
        self.assertEqual((env.strm("a"), env.strm("b"), env.flag("a")), (["A1.strm", "A3.strm"], [], "held"))

    def test_account_switch_keeps_mapping_frozen(self) -> None:
        env = self.env
        env.freeze_a()
        Path(env.cfg.account.cookie_path).write_text("UID=22222_A1_1700000000; CID=abc; SEID=def\n", encoding="utf-8")
        with patch("hub115.sync.life.SyncSession", env._full_session):
            LifeEngine(env.cfg).anchor(mode="now")
        self.assertEqual((env.state()["uid"], env.flag("a"), env.flag("b")), ("22222", "held", ""))

    def test_thaw_command_is_copy_pasteable(self) -> None:
        env = self.env
        env.seed_files()
        for name in ("My Movies", "冬季 电影", "-Drama", "it's"):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cli._print_held({"held_reasons": {name: "x"}})
            argv = shlex.split(out.getvalue().split("运行 hub115 ")[1])
            self.assertEqual(cli.build_parser().parse_args(argv).mapping, [name])

    # ---- 解冻
    def test_full_sync_reconciles_everything_missed_while_frozen(self) -> None:
        env = self.env
        env.freeze_a()
        env.ev(2, "fa4", "A4.mkv")
        env.ev(24, "fa2", "A2new.mkv")
        env.ev(22, "fa3", "A3.mkv")
        env.ancestors["9101"] = [(CIDS["a"], "a"), ("9101", "Old")]
        env.ev(6, "fa5", "A5.mkv", pid="9101")  # 移进冻结前就存在的未知目录
        env.cloud["a"]["fa5"] = "A5.mkv"
        env.tick()
        env.query(lambda c: life_cleanup(c, max_rows=0))  # 事件日志被清理也不影响解冻
        self.assertEqual(env.strm("a"), A_ALL)
        self.assertEqual((env.sync(max_del=10), env.flag("a"), env.fetched), (0, "", ["a"]))
        self.assertEqual((env.strm("a"), env.reason()), (["A2new.strm", "A4.strm", "A5.strm"], ""))
        env.ev(2, "fa6", "A6.mkv")
        env.tick()
        self.assertEqual((env.strm("a"), env.fetched), (["A2new.strm", "A4.strm", "A5.strm", "A6.strm"], ["a"]))

    def test_thaw_flags_full_sync_until_every_mapping_is_reconciled(self) -> None:
        env = self.env
        env.freeze_a()
        env.sync(max_del=10)
        self.assertEqual(env.state()["needs_full"], 1)
        self.assertEqual((env.sync("a", "b"), env.state()["needs_full"]), (0, 0))

    def test_interrupted_thaw_still_flags_full_sync(self) -> None:
        env = self.env
        env.freeze_a()
        real = life_set_state

        def broken(conn, **kw):
            if kw == {"needs_full": 1}:
                raise OSError("db write")
            return real(conn, **kw)

        with patch("hub115.sync.life_set_state", broken), self.assertRaises(OSError):
            env.sync(max_del=10)
        self.assertEqual((env.flag("a"), env.state()["needs_full"]), ("held", 0))
        self.assertEqual((env.sync(), env.flag("a"), env.state()["needs_full"]), (0, "", 1))

    def test_write_lock_timeout_at_settlement_is_explained(self) -> None:
        env = self.env
        env.freeze_a()
        real, n = hub_write_lock, []

        def busy_after_apply(cfg, **kw):
            n.append(1)
            if len(n) > 1:
                raise WriteLockBusyError("本地写锁被占用，等待 300s 超时")
            return real(cfg, **kw)

        with patch("hub115.sync.hub_write_lock", busy_after_apply), self.assertRaises(WriteLockBusyError):
            env.sync(max_del=10)
        self.assertEqual((env.flag("a"), env.strm("a")), ("held", ["A2.strm", "A3.strm"]))  # 已落盘但未收尾
        self.assertIn("未收尾", env.reason())
        self.assertEqual((env.sync(), env.flag("a")), (0, ""))

    def test_still_over_limit_stays_frozen(self) -> None:
        env = self.env
        env.freeze_a()
        self.assertEqual((env.sync(), env.flag("a"), env.strm("a")), (3, "held", A_ALL))
        self.assertIn("待删数 1 超过上限 0", env.reason())
        self.assertEqual((env.sync(max_del=1), env.flag("a"), env.strm("a")), (0, "", ["A2.strm", "A3.strm"]))

    def test_thaw_honours_delete_ratio(self) -> None:
        env = self.env
        for n in range(20):
            env.ev(2, f"fr{n:02d}", f"R{n:02d}.mkv")
        env.tick()
        for n in range(10):
            env.ev(22, f"fr{n:02d}", f"R{n:02d}.mkv")
        env.tick()
        env.safety(max_delete_ratio=0.1)
        self.assertEqual((env.sync(max_del=100), env.flag("a"), len(env.strm("a"))), (3, "held", 20))
        self.assertIn("待删比例", env.reason())

    def test_failed_reconcile_keeps_mapping_frozen_and_deletes_nothing(self) -> None:
        env = self.env
        env.freeze_a()

        def incomplete(tree):
            tree.complete, tree.incomplete_reasons = False, ["列举不完整"]

        def raising(exc):
            def hook(_tree):
                raise exc
            return hook

        for i, (hook, why, code) in enumerate((
            (incomplete, "列举不完整", 3),
            (raising(BudgetExceededError("budget")), "budget", 5),
            (raising(BatchFatalError("risk control")), "risk control", 5),
            (raising(MappingAbortError("root gone")), "root gone", 3),
            (raising(OSError("network down")), "network down", OSError),
            (raising(AccountLockBusyError("lock busy")), "lock busy", AccountLockBusyError),
        )):
            with self.subTest(why=why):
                env.fetch_hook = hook
                if isinstance(code, int):
                    self.assertEqual(env.sync(max_del=10), code)
                else:
                    with self.assertRaises(code):
                        env.sync(max_del=10)
                self.assertEqual((env.flag("a"), env.strm("a")), ("held", A_ALL))
                self.assertIn(why, env.reason())
                env.ev(2, f"fb{i + 2}", f"B{i + 2}.mkv", "b")
                env.tick()
                self.assertIn(f"B{i + 2}.strm", env.strm("b"))

    def test_incomplete_apply_keeps_mapping_frozen(self) -> None:
        env = self.env
        env.freeze_a()
        env.ev(2, "fa4", "A4.mkv")
        env.tick()
        env.safety(max_delete_count=10)
        boom = OSError("disk full")
        with patch("hub115.sync.executor.atomic_write_bytes", side_effect=boom), \
                patch("hub115.sync.executor.fast_rewrite_bytes", side_effect=boom):
            self.assertNotEqual(env.sync(), 0)
        self.assertEqual(env.flag("a"), "held")
        self.assertIn("disk full", env.reason())
        with patch("hub115.sync.save_tree_cache", return_value=False):
            self.assertNotEqual(env.sync(), 0)
        self.assertEqual(env.flag("a"), "held")
        self.assertIn("缓存未更新", env.reason())
        with patch("hub115.sync.save_tree_cache", return_value=False), \
                patch("hub115.sync._settle_held", side_effect=SystemExit), self.assertRaises(SystemExit):
            env.sync()
        self.assertEqual(env.flag("a"), "held")  # 进程在收尾前被终止
        env.cfg = replace(env.cfg, subtitles=replace(env.cfg.subtitles, enabled=True))
        self.assertEqual((env.sync(no_subs=True), env.flag("a")), (3, "held"))
        self.assertIn("--no-subs", env.reason())

    def test_unreliable_watermark_keeps_mapping_frozen(self) -> None:
        env = self.env
        env.freeze_a()

        def failing(**_k):
            raise OSError("life api down")

        for latest in (failing, lambda **_k: (env.eid - 1, 1)):
            env.latest = latest
            self.assertEqual((env.sync(max_del=10), env.flag("a"), env.strm("a"), env.fetched), (3, "held", A_ALL, []))
            self.assertIn("水位", env.reason())

    def test_subtitle_failure_is_judged_per_mapping(self) -> None:
        env = self.env
        env.freeze_a()
        env.ev(22, "fb1", "B1.mkv", "b")
        env.tick()
        self.assertEqual((env.flag("a"), env.flag("b")), ("held", "held"))
        env.cloud["a"]["sa2"] = "A2.srt"
        env.cloud["b"] = {"fb2": "B2.mkv", "sb2": "B2.srt"}
        env.cfg = replace(env.cfg, subtitles=replace(env.cfg.subtitles, enabled=True))
        env.safety(max_delete_count=10)
        a_sub, during = _rf("sa2", CIDS["a"], "A2.srt").pickcode, []

        def download(a_ok: bool):
            def read(pickcode, **_):
                during.append(env.flag("a"))  # 下载中进程被杀也不能算对账成功
                if pickcode != a_sub:
                    raise BudgetExceededError("budget")
                if not a_ok:
                    raise OSError("link down")
                return b"x" * 1024
            return read

        with patch("hub115.sync.subtitles.hashlib.sha1") as sha1:
            sha1.return_value.hexdigest.return_value = "A" * 40
            env.sub_download = download(a_ok=False)
            self.assertEqual((env.sync("a", "b"), env.flag("a"), env.flag("b")), (5, "held", "held"))
            self.assertIn("link down", env.reason("a"))  # 各记各的原因，不互相覆盖
            self.assertIn("budget", env.reason("b"))
            env.sub_download = download(a_ok=True)
            self.assertEqual((env.sync("a", "b"), env.flag("a"), env.flag("b")), (5, "", "held"))
        self.assertEqual(set(during), {"held"})
        self.assertTrue((env.tmp / "a" / "A2.srt").is_file())

    # ---- 与 tick、补拉、面板联动的交错
    def test_tick_is_busy_during_full_sync_and_catches_up_afterwards(self) -> None:
        env = self.env
        env.freeze_a()
        during: list[str] = []

        def in_fetch(_tree):  # 目录树已拉完、尚未写盘
            env.ev(2, "fb2", "B2.mkv", "b")
            env.ev(2, "fa9", "A9.mkv")
            during.append(env.tick().status)

        env.fetch_hook = in_fetch
        self.assertEqual((env.sync(max_del=10), during), (0, ["busy"]))
        self.assertEqual((env.strm("a"), env.strm("b")), (["A2.strm", "A3.strm"], ["B1.strm"]))
        env.tick()
        self.assertEqual((env.strm("a"), env.strm("b")), (["A2.strm", "A3.strm", "A9.strm"], ["B1.strm", "B2.strm"]))

    def test_life_lock_timeout_changes_nothing_and_is_explained(self) -> None:
        env = self.env
        env.freeze_a()
        before, waits = (env.flag("a"), env.reason(), env.state(), env.strm("a")), []

        def short_wait(cfg, *, wait_seconds=0.0, logger=None):
            waits.append(wait_seconds)
            return life_singleton_lock(cfg, wait_seconds=0.05, logger=logger)

        env.safety(max_delete_count=10)
        with life_singleton_lock(env.cfg), patch("hub115.sync.life_singleton_lock", short_wait):
            with self.assertRaises(LifeSingletonBusyError):
                env.sync()
            code, _, err = env.cli("sync", "--apply", "--force-refresh", "--mapping", "a")
        self.assertEqual((code, waits, env.fetched), (75, [300.0, 300.0], []))
        self.assertIn("超时，请稍后重试", err)
        self.assertEqual((env.flag("a"), env.reason(), env.state(), env.strm("a")), before)
        self.assertEqual((env.sync(), env.flag("a")), (0, ""))

    def test_stale_pull_payload_cannot_overwrite_reconciled_tree(self) -> None:
        env = self.env
        env.freeze_a()
        env.ready_pull(CIDS["a"], "a")  # 冻结前拉到的空目录载荷
        self.assertEqual((env.sync(max_del=10), env.pulls()), (0, []))  # 不依赖中间先跑一轮 tick
        env.tick()
        self.assertEqual((env.flag("a"), env.strm("a")), ("", ["A2.strm", "A3.strm"]))

    def test_requeued_pulls_of_other_mappings_are_never_lost_silently(self) -> None:
        env = self.env
        env.freeze_a()
        env.ready_pull(CIDS["b"], "b")
        env.query(lambda c: c.execute("UPDATE life_pending_pull SET attempts = 7"))

        def fail(_tree):
            raise BudgetExceededError("budget")

        env.fetch_hook = fail
        self.assertEqual((env.sync(max_del=10), env.flag("a")), (5, "held"))
        self.assertEqual((env.pulls(), env.state()["needs_full"]), ([(CIDS["b"], "queued", 0)], 1))

    def test_panel_linkage_during_reconcile_keeps_mapping_frozen(self) -> None:
        env = self.env
        env.freeze_a()
        env.safety(max_delete_count=10)
        for age_days, fid, name in ((0, "fa2", "A2.mkv"), (40, "fa3", "A3.mkv")):  # 40：排队超过台账保留期才执行
            with self.subTest(age_days=age_days):
                env.fetch_hook = lambda _tree: env.panel_delete(fid, name, age_days=age_days)
                self.assertEqual((env.sync(), env.flag("a")), (3, "held"))
                self.assertIn("面板操作", env.reason())
                env.query(lambda c: c.execute("DELETE FROM fs_ops"))
        env.fetch_hook = None
        env.cloud["a"]["fa7"] = "A7.mkv"
        self.assertEqual((env.sync(), env.flag("a"), env.strm("a")), (0, "", ["A7.strm"]))

    # ---- 跨映射
    def test_cross_mapping_moves_while_frozen(self) -> None:
        env = self.env
        env.freeze_a()
        env.safety(max_delete_count=1)
        env.ev(2, "fb2", "B2.mkv", "b")
        env.tick()
        env.ev(6, "fa2", "A2.mkv", "b")  # 冻结 a -> 正常 b
        env.ev(6, "fb2", "B2.mkv", "a")  # 正常 b -> 冻结 a
        env.tick()
        self.assertEqual((env.strm("a"), env.strm("b")), (A_ALL, ["A2.strm", "B1.strm"]))
        self.assertEqual(env.sync(max_del=10), 0)
        self.assertEqual((env.strm("a"), env.strm("b")), (["A3.strm", "B2.strm"], ["A2.strm", "B1.strm"]))

    def test_expired_round_trip_move_does_not_delete_from_reconciled_mapping(self) -> None:
        env = self.env
        env.safety(max_delete_count=50)
        for pid in (CIDS["b"], CIDS["a"]):  # 目录 D：a -> b -> a，两条事件都早于快照、尚未被 Life 应用
            env.dir_ev(6, pid)

        def with_dir(tree):
            tree.dirs, tree.all_descendant_cids = {"9001": (CIDS["a"], "D", ("D",))}, {"9001"}
            tree.files = {"fx": replace(_rf("fx", "9001", "X.mkv"), dir_parts=("D",)), "fk": _rf("fk", CIDS["a"], "K.mkv")}

        env.fetch_hook = with_dir
        self.assertEqual((env.sync(), env.strm("a")), (0, ["D/X.strm", "K.strm"]))
        env.tick()
        self.assertEqual((env.strm("a"), env.strm("b")), (["D/X.strm", "K.strm"], []))


    def test_nameless_round_trip_through_frozen_mapping_keeps_strm(self) -> None:
        env = self.env
        env.freeze_a()
        env.safety(max_delete_count=10)
        env.ev(6, "fb1", "B1.mkv")
        env.ev(6, "fb1", "", "b")  # 同批移回，事件缺文件名
        env.tick()
        self.assertEqual((env.strm("a"), env.strm("b")), (A_ALL, ["B1.strm"]))
        env.ev(6, "fb1", "B1.mkv")
        env.ev(6, "fb1", "", "b")
        env.queue[-1] = replace(env.queue[-1], sha1="", pickcode="", size=0)  # 连类型都看不出
        env.tick()
        self.assertEqual((env.strm("a"), env.strm("b")), (A_ALL, ["B1.strm"]))

    def test_nameless_round_trip_outside_the_library_keeps_strm(self) -> None:
        env = self.env  # 与冻结无关：main 上同样误删
        env.safety(max_delete_count=10)
        env.seed_files()
        env.ancestors["7777"] = [("7777", "Elsewhere")]
        env.ev(6, "fb1", "B1.mkv", pid="7777")
        env.ev(6, "fb1", "", "b")
        env.tick()
        self.assertEqual(env.strm("b"), ["B1.strm"])
        self.assertEqual([p[:2] for p in env.pulls()], [(CIDS["b"], "queued")])  # 名字可能已变，仍要核实

    def test_nameless_directory_from_frozen_mapping_is_relisted(self) -> None:
        env = self.env
        env.dir_ev(17, CIDS["a"])
        env.freeze_a()
        env.dir_ev(6, CIDS["b"], name="")  # 缺目录名：不得以空名挂到 b 的根目录
        env.tick()
        self.assertEqual([p[:2] for p in env.pulls()], [(CIDS["b"], "queued")])

    def test_nameless_directory_round_trip_keeps_strm(self) -> None:
        env = self.env
        env.freeze_a()
        env.safety(max_delete_count=10)
        env.dir_ev(17, CIDS["b"])
        env.ev(2, "fz", "D1.mkv", pid="9001")
        env.tick()
        for touched in (False, True):  # touched：移出期间目录里又有变动，不能直接还原
            env.dir_ev(6, CIDS["a"])
            if touched:
                env.ev(2, "fy", "D2.mkv", pid="9001")
            env.dir_ev(6, CIDS["b"], name="")
            env.tick()
            self.assertEqual(env.strm("b"), ["B1.strm", "D/D1.strm"])
        self.assertEqual([p[:2] for p in env.pulls()], [("9001", "queued")])
        listing = [{"fid": f, "pid": "9001", "name": n, "size": 1024, "sha1": _rf(f, "", n).sha1, "pickcode": _rf(f, "", n).pickcode}
                   for f, n in (("fz", "D1.mkv"), ("fy", "D2.mkv"))]
        payload = {"kind": "subtree", "root_cid": "9001", "pulled_at": 1, "dirs": [], "files": listing}
        env.query(lambda c: pull_store_payload(c, "9001", gzip.compress(json.dumps(payload).encode()), pulled_at=1))
        env.tick()
        self.assertEqual(env.strm("b"), ["B1.strm", "D/D1.strm", "D/D2.strm"])  # 目录名沿用移出前的

    def test_nameless_return_after_directory_rename_uses_latest_name(self) -> None:
        env = self.env
        env.freeze_a()
        env.safety(max_delete_count=10)
        env.dir_ev(17, CIDS["b"])
        env.ev(2, "fz", "X.mkv", pid="9001")
        env.tick()
        env.dir_ev(6, CIDS["a"])
        env.dir_ev(20, CIDS["a"], name="E")  # 在冻结映射里改名
        env.dir_ev(6, CIDS["b"], name="")
        env.tick()
        self.assertEqual(([p[:2] for p in env.pulls()], env.strm("b")), ([("9001", "queued")], ["B1.strm", "D/X.strm"]))
        rf = _rf("fz", "", "X.mkv")
        payload = {"kind": "subtree", "root_cid": "9001", "pulled_at": 1, "dirs": [], "files": [
            {"fid": "fz", "pid": "9001", "name": "X.mkv", "size": 1024, "sha1": rf.sha1, "pickcode": rf.pickcode}]}
        env.query(lambda c: pull_store_payload(c, "9001", gzip.compress(json.dumps(payload).encode()), pulled_at=1))
        env.tick()
        self.assertEqual(env.strm("b"), ["B1.strm", "E/X.strm"])

    def test_nameless_return_of_subtitle_is_relisted(self) -> None:
        for new_name in ("B1.en.srt", "Y.mkv"):
            with self.subTest(new_name=new_name), tempfile.TemporaryDirectory() as td:
                env = _Env(Path(td))
                env.cfg = replace(env.cfg, subtitles=replace(env.cfg.subtitles, enabled=True))
                with patch.object(LifeEngine, "_run_subtitle_stage"):  # 字幕下载不在此验证，避免它自己登记重列
                    env.freeze_a()
                    env.safety(max_delete_count=10)
                    env.ev(2, "fs", "B1.srt", "b")
                    env.tick()
                    self.assertEqual(env.pulls(), [])
                    env.ev(6, "fs", "B1.srt")
                    env.ev(24, "fs", new_name)
                    env.ev(6, "fs", "", "b")
                    env.tick()
                self.assertEqual([p[:2] for p in env.pulls()], [(CIDS["b"], "queued")])

    def test_interrupted_tick_never_loses_a_pull(self) -> None:
        for step in ("save_tree_cache", "life_commit_applied"):
            with self.subTest(step=step), tempfile.TemporaryDirectory() as td:
                env = _Env(Path(td))
                env.dir_ev(17, CIDS["a"])
                env.freeze_a()
                env.dir_ev(6, CIDS["b"])
                real = getattr(life_mod, step)

                def then_die(*a, _real=real, **k):
                    _real(*a, **k)
                    raise OSError("killed")

                with patch(f"hub115.sync.life.{step}", then_die), self.assertRaises(OSError):
                    env.tick()
                env.tick()
                self.assertEqual([p[:2] for p in env.pulls()], [("9001", "queued")])

    def test_followup_pull_of_a_merged_directory_survives_commit(self) -> None:
        env = self.env
        env.seed_files()
        env.ready_pull(CIDS["b"], "b")
        env.cloud["b"].clear()
        env.ev(6, "fnew", "", "b")  # 同一轮：合并 b 根目录的重列结果，又因缺名事件再次请求重列
        env.safety(max_delete_count=10)
        env.tick()
        self.assertEqual([p[:2] for p in env.pulls()], [(CIDS["b"], "queued")])

    def test_interrupted_root_deletion_still_trips(self) -> None:
        env = self.env
        env.freeze_a()
        env.ev(22, CIDS["a"], "a", pid="0")
        real = life_commit_applied

        def then_die(*a, **k):
            real(*a, **k)
            raise OSError("killed")

        with patch("hub115.sync.life.life_commit_applied", then_die), self.assertRaises(OSError):
            env.tick()
        self.assertEqual(env.state()["status"], "tripped")

    def test_nameless_move_out_of_frozen_mapping_is_relisted(self) -> None:
        env = self.env
        env.freeze_a()
        env.ev(6, "fa2", "", "b")
        env.tick()
        self.assertEqual([p[:2] for p in env.pulls()], [(CIDS["b"], "queued")])

    def test_exhausted_pull_flags_full_sync(self) -> None:
        env = self.env
        env.dir_ev(17, CIDS["a"])
        env.freeze_a()
        env.dir_ev(6, CIDS["b"])  # 冻结映射的目录移到 b，只能靠补拉
        env.tick()
        self.assertEqual(env.state()["needs_full"], 0)
        with patch("hub115.sync.life.load_subtree_payload", side_effect=OSError("timeout")):
            for _ in range(8):
                env.query(lambda c: c.execute("UPDATE life_pending_pull SET next_try_at = 0"))
                env.tick()
        self.assertEqual((env.pulls(), env.state()["needs_full"]), ([("9001", "dead", 8)], 1))


if __name__ == "__main__":
    unittest.main()
