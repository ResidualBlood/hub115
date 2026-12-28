# -*- coding: utf-8 -*-
"""在线更新器测试：事务回滚、白名单与清单式清理、重启互斥、版本校验、哨兵路径与重启命令行。"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import patch

from hub115.web import updater as upd
from hub115.web.updater import SystemUpdater, UpdaterError, _is_syncable_code_rel

ENTRYPOINT = Path(__file__).resolve().parent.parent / "docker" / "entrypoint.py"
RUNNING = "1.0.0"


def _code(ver: str, **extra: str) -> dict[str, str]:
    """一份最小可用的源码树（键为相对仓库根的路径）。"""
    files = {
        "api115/__init__.py": f"# api {ver}\n",
        "hub115/__init__.py": f'__version__ = "{ver}"\n',
        "hub115/web/server.py": f"# server {ver}\n",
        "hub115/web/static/app.js": f"// app {ver}\n",
        "hub115/config.example.json": json.dumps({"v": ver}),
    }
    files.update({k.replace("__", "/"): v for k, v in extra.items()})
    return files


def _tarball(files: dict[str, str], *, top: str = "hub115-src/") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel, txt in files.items():
            data = txt.encode("utf-8")
            info = tarfile.TarInfo(top + rel)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class UpdaterTestBase(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name) / "repo"
        self.data = self.root / "hub115" / "data"
        self.data.mkdir(parents=True)
        self.write(_code(RUNNING))
        self.active: list[dict[str, str]] = []
        self.logs: list[str] = []
        for p in (
            patch.object(upd, "__version__", RUNNING),
            patch.object(upd, "_detect_in_docker", return_value=False),
            patch.object(upd, "_detect_active_systemd_units", return_value=[]),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.up = self.make()

    def make(self) -> SystemUpdater:
        cfg = SimpleNamespace(
            db_path=self.data / "hub115.db",
            proxy=SimpleNamespace(proxy_url=""),
            tidy=SimpleNamespace(proxy=""),
        )
        return SystemUpdater(lambda: cfg, self.root, logger=self.logs.append, active_tasks_fn=lambda: self.active)

    def write(self, files: dict[str, str]) -> None:
        for rel, txt in files.items():
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(txt.encode("utf-8"))

    def read(self, rel: str) -> str:
        return (self.root / rel).read_bytes().decode("utf-8")

    def tree(self) -> dict[str, bytes]:
        """数据目录之外的全部文件内容。"""
        return {
            p.relative_to(self.root).as_posix(): p.read_bytes()
            for p in self.root.rglob("*")
            if p.is_file() and self.data not in p.parents
        }

    def update(self, files: dict[str, str], tag: str, up: Optional[SystemUpdater] = None, **kw: Any) -> dict[str, Any]:
        up = up or self.up
        with patch.object(up, "_open_url", return_value=(_tarball(files), "")):
            return up.apply_release(tag, **kw)

    def backup_names(self, bid: str) -> set[str]:
        with tarfile.open(self.data / "update_backups" / bid, "r:gz") as tf:
            return set(tf.getnames())

    def assertRaisesStatus(self, status: int, fn: Any, *args: Any, **kw: Any) -> UpdaterError:
        with self.assertRaises(UpdaterError) as cm:
            fn(*args, **kw)
        self.assertEqual(cm.exception.status, status, str(cm.exception))
        return cm.exception


class TestTransaction(UpdaterTestBase):
    def _fail_on(self, up: SystemUpdater, nth: int, *, forever: bool = False) -> Any:
        """让第 nth 次写盘抛出磁盘错误；forever=True 时其后也一直失败。"""
        real = up._install_file
        calls = {"n": 0}

        def _wrapped(src: Path, rel: str) -> None:
            calls["n"] += 1
            if calls["n"] == nth or (forever and calls["n"] > nth):
                raise OSError(28, "No space left on device")
            real(src, rel)

        return patch.object(up, "_install_file", side_effect=_wrapped)

    def test_success_writes_manifest_and_state(self) -> None:
        res = self.update(_code("1.1.0"), "v1.1.0")
        self.assertTrue(res["pending_restart"])
        st = self.up._read_state()
        self.assertNotIn("in_progress", st)
        self.assertEqual(st["previous_version"], RUNNING)
        self.assertEqual(set(st["managed_files"]), set(_code("1.1.0")))
        self.assertIn("1.1.0", self.read("hub115/__init__.py"))

    def test_write_failure_restores_snapshot(self) -> None:
        before = self.tree()
        new = _code("1.1.0", **{"hub115/aaa_new.py": "x = 1\n"})
        with self._fail_on(self.up, 4):
            exc = self.assertRaisesStatus(500, self.update, new, "v1.1.0")
        self.assertIn("已自动从快照", str(exc))
        self.assertEqual(self.tree(), before, "失败后源码必须与更新前逐字节一致，且不残留新增文件")
        self.assertNotIn("in_progress", self.up._read_state())
        self.assertFalse(list(self.data.glob("update_staging_*")))

    def test_transaction_state_is_persisted_before_first_write(self) -> None:
        seen: list[dict[str, Any]] = []
        real = self.up._install_file

        def _spy(src: Path, rel: str) -> None:
            if not seen:
                seen.append(self.up._read_state())
            real(src, rel)

        with patch.object(self.up, "_install_file", side_effect=_spy):
            res = self.update(_code("1.1.0"), "v1.1.0")
        self.assertTrue(seen[0]["in_progress"])
        self.assertEqual(seen[0]["backup_id"], res["backup_id"])
        self.assertEqual(seen[0]["target_version"], "1.1.0")
        self.assertEqual(set(seen[0]["manifest"]), set(_code("1.1.0")))

    def test_state_write_failure_after_sync_also_rolls_back(self) -> None:
        before = self.tree()
        real = self.up._write_state

        def _flaky(data: dict[str, Any]) -> None:
            if data.get("pending_restart"):
                raise OSError("state write failed")
            real(data)

        with patch.object(self.up, "_write_state", side_effect=_flaky):
            self.assertRaisesStatus(500, self.update, _code("1.1.0"), "v1.1.0")
        self.assertEqual(self.tree(), before)

    def test_failed_auto_rollback_is_reported_and_recoverable(self) -> None:
        before = self.tree()
        with self._fail_on(self.up, 3, forever=True):
            exc = self.assertRaisesStatus(500, self.update, _code("1.1.0"), "v1.1.0")
        self.assertIn("也失败", str(exc))
        info = self.up.get_status(local_only=True)["interrupted_update"]
        self.assertTrue(info["backup_id"])
        # 混合状态下不允许非强制重启
        self.assertRaisesStatus(409, self.up.trigger_restart)
        self.up.rollback(backup_id=info["backup_id"])
        self.assertEqual(self.tree(), before)
        self.assertIsNone(self.up.get_status(local_only=True)["interrupted_update"])

    def test_killed_update_is_detected_on_boot_and_restored(self) -> None:
        before = self.tree()
        new = _code("1.1.0", **{"hub115/aaa_new.py": "x = 1\n"})
        real = self.up._install_file
        calls = {"n": 0}

        def _killed(src: Path, rel: str) -> None:
            calls["n"] += 1
            if calls["n"] == 4:
                raise SystemExit("killed")  # 不属于 Exception：模拟进程被杀，自动恢复没有机会执行
            real(src, rel)

        with patch.object(self.up, "_install_file", side_effect=_killed), self.assertRaises(SystemExit):
            self.update(new, "v1.1.0")
        self.assertNotEqual(self.tree(), before)

        self.logs.clear()
        up2 = self.make()
        self.assertTrue(any("中途中断" in ln for ln in self.logs))
        info = up2.get_status(local_only=True)["interrupted_update"]
        self.assertEqual(info["target_version"], "1.1.0")
        res = up2.rollback(backup_id=info["backup_id"])
        self.assertTrue(res["pending_restart"])
        self.assertEqual(self.tree(), before)

    def test_undo_pending_update_from_status_list(self) -> None:
        before = self.tree()
        bid = self.update(_code("1.1.0"), "v1.1.0")["backup_id"]
        st = self.up.get_status(local_only=True)
        self.assertTrue(st["pending_restart"])
        undo = [r for r in st["rollback_releases"] if r["version"] == RUNNING]
        self.assertEqual([(r["is_undo"], r["backup_id"]) for r in undo], [(True, bid)])
        res = self.up.rollback(backup_id=bid)
        self.assertFalse(res["pending_restart"], "磁盘已回到运行中的版本，无需重启")
        self.assertEqual(self.tree(), before)

    def test_backup_named_after_disk_version(self) -> None:
        self.update(_code("1.1.0"), "v1.1.0")
        res = self.update(_code("1.2.0"), "v1.2.0")
        self.assertTrue(res["backup_id"].startswith("v1.1.0_"))
        self.assertEqual(res["previous_version"], "1.1.0")

    def test_pending_flag_cleared_only_by_new_process(self) -> None:
        self.update(_code("1.1.0"), "v1.1.0")
        self.assertTrue(self.up.get_status(local_only=True)["pending_restart"])
        with patch.object(upd, "__version__", "1.1.0"):
            self.assertFalse(self.make().get_status(local_only=True)["pending_restart"])


class TestProtectedFiles(UpdaterTestBase):
    def test_whitelist(self) -> None:
        allowed = (
            "api115/client.py", "hub115/web/static/app.js", "hub115/web/static/favicon.svg",
            "hub115/config.example.json", "docker/entrypoint.py",
        )
        denied = (
            "hub115/config.json", "hub115/config.json.bak", "hub115/x.sqlite3", "hub115/x.db-journal",
            "hub115/x.db.20261228", "hub115/cookies/main.py", "hub115/cookies-115.txt", "hub115/cookies.py",
            "hub115/data/a.py", "hub115/logs/a.js", "hub115/secrets/k.py", "hub115/__pycache__/a.py",
            "hub115/vault.key", "hub115/../evil.py", "../hub115/evil.py", "/hub115/a.py", "hub115//a.py",
            "tests/test_updater.py", "docker/other.py", "Dockerfile", "hub115/.hidden.py", "hub115.py",
        )
        for rel in allowed:
            self.assertTrue(_is_syncable_code_rel(rel), rel)
        for rel in denied:
            self.assertFalse(_is_syncable_code_rel(rel), rel)

    def test_runtime_and_user_files_survive_update_and_rollback(self) -> None:
        private = {
            "hub115/config.json": "{}",
            "hub115/meta.sqlite3": "db",
            "hub115/state.db-journal": "jr",
            "hub115/state.db.20261228": "old",
            "hub115/cookies/main.py": "secret",
            "hub115/my_plugin.py": "user = 1\n",
            "api115/my_helper.py": "user = 2\n",
        }
        self.write(private)
        # 归档里即使带有同名运行期文件也不得落盘
        evil = {"hub115/config.json": "HACK", "hub115/meta.sqlite3": "HACK", "hub115/cookies/main.py": "HACK"}
        res = self.update({**_code("1.1.0"), **evil}, "v1.1.0")
        for rel, txt in private.items():
            self.assertEqual(self.read(rel), txt, rel)
        self.assertFalse(self.backup_names(res["backup_id"]) & set(private))

        # 用户随后修改自建文件，回退不得还原旧内容
        self.write({"hub115/my_plugin.py": "user = 99\n"})
        self.up.rollback(backup_id=res["backup_id"])
        self.assertEqual(self.read("hub115/my_plugin.py"), "user = 99\n")
        self.assertEqual(self.read("hub115/config.json"), "{}")

    def test_only_managed_files_are_removed(self) -> None:
        self.write({"hub115/user_tool.py": "keep = 1\n"})
        self.update(_code("1.1.0", **{"hub115/legacy.py": "old = 1\n"}), "v1.1.0")
        self.assertTrue((self.root / "hub115/legacy.py").is_file())
        res = self.update(_code("1.2.0"), "v1.2.0")
        self.assertEqual(res["removed"], 1)
        self.assertFalse((self.root / "hub115/legacy.py").exists())
        self.assertTrue((self.root / "hub115/user_tool.py").is_file())
        # 被删除的旧文件必须在快照里，回退后要能还原
        self.assertIn("hub115/legacy.py", self.backup_names(res["backup_id"]))
        self.up.rollback(backup_id=res["backup_id"])
        self.assertTrue((self.root / "hub115/legacy.py").is_file())

    def test_first_update_without_manifest_removes_nothing(self) -> None:
        self.write({"hub115/unknown.py": "maybe = 1\n"})
        self.assertEqual(self.update(_code("1.1.0"), "v1.1.0")["removed"], 0)
        self.assertTrue((self.root / "hub115/unknown.py").is_file())

    def test_backup_retention_keeps_transaction_snapshot(self) -> None:
        first = self.update(_code("1.0.1"), "v1.0.1")["backup_id"]
        for i in range(2, 9):
            last = self.update(_code(f"1.0.{i}"), f"v1.0.{i}")["backup_id"]
        ids = [b["id"] for b in self.up.list_backups()]
        self.assertLessEqual(len(ids), upd.MAX_LOCAL_BACKUPS + 1)
        self.assertIn(last, ids)
        self.assertNotIn(first, ids)


class TestValidation(UpdaterTestBase):
    def _reject(self, tar: bytes, tag: str = "v1.1.0") -> str:
        before = self.tree()
        with patch.object(self.up, "_open_url", return_value=(tar, "")):
            exc = self.assertRaisesStatus(400, self.up.apply_release, tag)
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.up.list_backups(), [])
        return str(exc)

    def test_tag_mismatch_rejected(self) -> None:
        self.assertIn("不一致", self._reject(_tarball(_code("1.0.9"))))

    def test_syntax_error_rejected(self) -> None:
        self.assertIn("预编译", self._reject(_tarball(_code("1.1.0", **{"hub115/bad.py": "def (\n"}))))

    def test_path_traversal_rejected(self) -> None:
        for bad in ("../evil.py", "./../evil.py", "hub115/../../evil.py", "/etc/evil.py"):
            with self.subTest(bad):
                self.assertIn("非法路径", self._reject(_tarball({bad: "x"}, top="")))

    def test_archive_limits(self) -> None:
        tar = _tarball(_code("1.1.0"))
        with patch.object(upd, "MAX_ARCHIVE_MEMBERS", 3):
            self.assertIn("成员数", self._reject(tar))
        with patch.object(upd, "MAX_UNPACKED_BYTES", 10):
            self.assertIn("安全上限", self._reject(tar))

    def test_no_tag_and_check_failure_aborts(self) -> None:
        with patch.object(self.up, "_open_url", side_effect=UpdaterError("offline", status=502)) as m:
            self.assertRaisesStatus(502, self.up.apply_release)
        self.assertFalse(any(".tar.gz" in str(c) for c in m.call_args_list))

    def test_no_tag_and_already_latest_aborts(self) -> None:
        rel = {"latest_version": RUNNING, "latest_tag": f"v{RUNNING}", "checked_at": int(time.time()), "releases": []}
        with patch.object(self.up, "_fetch_github_releases", return_value=rel):
            self.assertRaisesStatus(400, self.up.apply_release)


class TestGuards(UpdaterTestBase):
    def test_restart_rejected_while_updating_even_with_force(self) -> None:
        entered, release = threading.Event(), threading.Event()
        errs: list[BaseException] = []

        def _slow(*_a: Any, **_k: Any) -> tuple[bytes, str]:
            entered.set()
            release.wait(10)
            return _tarball(_code("1.1.0")), ""

        def _run() -> None:
            try:
                self.up.apply_release("v1.1.0")
            except BaseException as exc:
                errs.append(exc)

        with patch.object(self.up, "_open_url", side_effect=_slow), patch.object(self.up, "_start_restart") as start:
            th = threading.Thread(target=_run)
            th.start()
            try:
                self.assertTrue(entered.wait(5))
                self.assertRaisesStatus(409, self.up.trigger_restart)
                self.assertRaisesStatus(409, self.up.trigger_restart, force=True)
                self.assertRaisesStatus(409, self.up.apply_release, "v1.1.0", force=True)
                start.assert_not_called()
            finally:
                release.set()
                th.join(10)
        self.assertEqual(errs, [])

    def test_update_rejected_right_after_restart_triggered(self) -> None:
        with patch.object(self.up, "_start_restart", return_value={"ok": True}):
            self.up.trigger_restart()
            self.assertRaisesStatus(409, self.up.trigger_restart, force=True)
        self.assertRaisesStatus(409, self.up.apply_release, "v1.1.0", force=True)

    def test_active_tasks_block_unless_forced(self) -> None:
        bid = self.update(_code("1.1.0"), "v1.1.0")["backup_id"]
        self.active = [{"kind": "sync", "label": "STRM 同步"}]
        self.assertRaisesStatus(409, self.update, _code("1.2.0"), "v1.2.0")
        self.assertRaisesStatus(409, self.up.rollback, backup_id=bid)
        self.assertRaisesStatus(409, self.up.trigger_restart)
        self.assertEqual(self.update(_code("1.2.0"), "v1.2.0", force=True)["staged_version"], "1.2.0")
        self.assertTrue(self.up.rollback(backup_id=bid, force=True)["ok"])

    def test_probe_failure_is_fail_closed(self) -> None:
        def _boom() -> list[dict[str, str]]:
            raise RuntimeError("probe down")

        self.up._active_tasks_fn = _boom
        self.assertEqual(self.up._get_active_tasks()[0]["kind"], "probe_error")
        with patch.object(self.up, "_start_restart", return_value={"ok": True}) as start:
            self.assertRaisesStatus(409, self.up.trigger_restart)
            start.assert_not_called()
            self.up.trigger_restart(force=True)
            start.assert_called_once()


class TestGithubCheck(UpdaterTestBase):
    def test_local_only_never_touches_network(self) -> None:
        with patch.object(self.up, "_open_url") as m:
            self.up.get_status(local_only=True)
            self.up.get_status(local_only=True, force=True)
        m.assert_not_called()

    def test_failure_is_throttled_unless_forced(self) -> None:
        with patch.object(self.up, "_fetch_github_releases", return_value={"latest_version": "", "error": "x"}) as m:
            for _ in range(3):
                self.assertEqual(self.up.get_status()["check_error"], "x")
            self.assertEqual(m.call_count, 1)
            self.up.get_status(force=True)
            self.assertEqual(m.call_count, 2)

    def test_concurrent_checks_are_merged(self) -> None:
        def _slow() -> dict[str, Any]:
            time.sleep(0.3)
            return {"latest_version": "1.1.0", "latest_tag": "v1.1.0", "checked_at": int(time.time()), "releases": []}

        with patch.object(self.up, "_fetch_github_releases", side_effect=_slow) as m:
            ths = [threading.Thread(target=self.up.get_status) for _ in range(5)]
            for t in ths:
                t.start()
            for t in ths:
                t.join(10)
        self.assertEqual(m.call_count, 1)


class TestRestart(UpdaterTestBase):
    @staticmethod
    def _load_entrypoint(cfg_dir: Path) -> Any:
        with patch.dict(os.environ, {"HUB115_CONFIG_DIR": str(cfg_dir)}):
            spec = importlib.util.spec_from_file_location("hub115_test_entrypoint", ENTRYPOINT)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        return mod

    def test_docker_sentinel_path_matches_entrypoint(self) -> None:
        # 自定义 db_path（位于 repo/hub115/data）时，两端仍须指向同一个哨兵
        cfg_dir = self.root / "custom_config"
        ep = self._load_entrypoint(cfg_dir)
        with patch.dict(os.environ, {"HUB115_CONFIG_DIR": str(cfg_dir)}), \
                patch.object(upd, "_detect_in_docker", return_value=True):
            self.assertEqual(self.up._restart_sentinel_path(), ep._restart_flag_path())
            self.assertEqual(self.up.trigger_restart()["mode"], "docker")
        flag = ep._restart_flag_path()
        self.assertTrue(flag.is_file())
        self.assertEqual(ep._consume_restart_flag(flag, None), (True, None))
        self.assertFalse(flag.exists())
        self.assertEqual(ep._consume_restart_flag(flag, None), (False, None))

    def test_undeletable_sentinel_is_handled_once(self) -> None:
        ep = self._load_entrypoint(self.root)
        flag = self.root / ".restart_all"
        flag.write_text("1", encoding="utf-8")
        with patch.object(Path, "unlink", side_effect=PermissionError("ro")):
            fire, sig = ep._consume_restart_flag(flag, None)
            self.assertTrue(fire)
            fire, sig = ep._consume_restart_flag(flag, sig)
            self.assertFalse(fire)
            os.utime(flag, ns=(1, 1))  # 新的重启请求会改变 mtime
            self.assertTrue(ep._consume_restart_flag(flag, sig)[0])

    def test_entrypoint_reaps_killed_child(self) -> None:
        ep = self._load_entrypoint(self.root)

        class _Stubborn:
            pid, returncode, killed = 1, None, False

            def poll(self) -> None:
                return None

            def terminate(self) -> None:
                pass

            def kill(self) -> None:
                self.killed = True

            def wait(self, timeout: float = 0) -> int:
                if not self.killed:
                    raise subprocess.TimeoutExpired("x", timeout)
                self.returncode = -9
                return -9

        p = _Stubborn()
        ep._stop_all({"web": p, "none": None}, 0.0)
        self.assertEqual(p.returncode, -9)

    def test_docker_detection_ignores_config_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = {k: v for k, v in os.environ.items() if k != "HUB115_IN_DOCKER"}
            env["HUB115_CONFIG_DIR"] = td
            patch.stopall()
            with patch.dict(os.environ, env, clear=True), patch.object(Path, "is_file", return_value=False):
                self.assertFalse(upd._detect_in_docker())
                os.environ["HUB115_IN_DOCKER"] = "1"
                self.assertTrue(upd._detect_in_docker())

    def test_exec_argv_always_uses_module_form(self) -> None:
        main_py = "/opt/x/hub115/__main__.py"
        cases = (
            (["python3", "-X", "utf8", "-m", "hub115", "-c", "a.json", "web"], ["-X", "utf8", "-m", "hub115", "-c", "a.json", "web"]),
            (["python3", main_py, "-c", "a.json", "web"], ["-m", "hub115", "-c", "a.json", "web"]),
            (None, ["-m", "hub115", "-c", "a.json", "web"]),
        )
        for orig, want in cases:
            with self.subTest(orig=orig), \
                    patch.object(upd.sys, "argv", [main_py, "-c", "a.json", "web"]), \
                    patch.object(upd.sys, "orig_argv", orig, create=True):
                self.assertEqual(upd._build_exec_argv(), [upd.sys.executable, *want])

    def test_exec_mode_invokes_execv_with_module_argv(self) -> None:
        done = threading.Event()
        got: list[Any] = []

        def _fake(path: str, argv: list[str]) -> None:
            got.append((path, argv))
            done.set()

        with patch.object(upd, "_is_posix", return_value=True), patch.object(upd.os, "execv", side_effect=_fake), \
                patch.dict(os.environ), patch.object(upd.sys, "argv", ["/x/hub115/__main__.py", "web"]), \
                patch.object(upd.sys, "orig_argv", ["python3", "-m", "hub115", "web"], create=True):
            self.assertEqual(self.up.trigger_restart()["mode"], "exec")
            self.assertTrue(done.wait(5))
        self.assertEqual(got, [(upd.sys.executable, [upd.sys.executable, "-m", "hub115", "web"])])

    def test_systemd_failure_is_reported(self) -> None:
        bad = subprocess.CompletedProcess([], 1, b"", b"Access denied")
        ok = subprocess.CompletedProcess([], 0, b"", b"")
        with patch.object(upd, "_detect_active_systemd_units", return_value=["hub115-web.service"]), \
                patch.object(upd.shutil, "which", return_value="/usr/bin/systemd-run"):
            with patch.object(upd.subprocess, "run", return_value=bad):
                self.assertIn("Access denied", str(self.assertRaisesStatus(500, self.up.trigger_restart)))
            with patch.object(upd.subprocess, "run", side_effect=subprocess.TimeoutExpired("x", 5)):
                self.assertRaisesStatus(500, self.up.trigger_restart)
            with patch.object(upd.subprocess, "run", return_value=ok) as run:
                self.assertEqual(self.up.trigger_restart()["mode"], "systemd")
            self.assertIn("--no-block", run.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
