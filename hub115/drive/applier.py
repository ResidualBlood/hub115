# -*- coding: utf-8 -*-
"""
云盘面板写操作本地联动子进程调度器（DriveApplier）：
  - 与 LifeRunner / TaskManager 一致的进程隔离设计：按需拉起短生命周期子进程
    `python3 -m hub115 -c CONFIG drive-apply --once`，执行完毕立即释放 38w 目录树内存；
  - 同一时刻最多运行 1 个子进程；写操作完成后由 kick() 瞬时唤醒；
  - 面板启动时自动检查 fs_ops 是否存在上次异常中断残留的 queued/applying 记录并自动恢复重试。
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Optional

from ..core.config import HubConfig
from ..core.db import connect, fs_ops_has_pending
from .linkage import flush_pending_prune_dirs


class DriveApplier:
    def __init__(
        self,
        cfg_getter: Callable[[], HubConfig],
        repo_root: Path,
        *,
        logger: Optional[Callable[[str], None]] = None,
        on_applied: Optional[Callable[[], None]] = None,
    ):
        self._cfg_getter = cfg_getter
        self._repo_root = Path(repo_root)
        self._logger = logger
        self._on_applied = on_applied

        self._stop = threading.Event()
        self._wakeup = threading.Event()
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._running = False
        self._thread = threading.Thread(target=self._loop, name="hub115-drive-applier", daemon=True)

    def _log(self, msg: str) -> None:
        if self._logger:
            self._logger(msg)

    def start(self) -> None:
        self._thread.start()
        self._wakeup.set()

    def stop(self) -> None:
        self._stop.set()
        self._wakeup.set()
        with self._lock:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=6.0)
            except Exception:
                try:
                    proc.kill()
                except OSError:
                    pass

    def kick(self) -> None:
        self._wakeup.set()

    def _has_pending(self, cfg: HubConfig) -> bool:
        if not cfg.db_path.is_file():
            return False
        try:
            conn = connect(cfg.db_path, readonly=True)
            try:
                return fs_ops_has_pending(conn)
            finally:
                conn.close()
        except Exception:
            return False

    def _loop(self) -> None:
        # 启动稍等 2 秒后检查是否有上次崩溃残留的待联动记录
        if self._stop.wait(2.0):
            return
        fail_streak = 0
        while not self._stop.is_set():
            try:
                from ..core.locks import is_maintenance

                if is_maintenance():
                    self._wakeup.wait(timeout=2.0)
                    self._wakeup.clear()
                    continue
                cfg = self._cfg_getter()
                try:
                    flush_pending_prune_dirs(cfg, logger=self._log)
                except Exception:
                    pass
                if not self._has_pending(cfg):
                    fail_streak = 0
                    self._wakeup.wait(timeout=30.0)
                    self._wakeup.clear()
                    continue
                rc = self._run_once(cfg)
                if rc == 0:
                    fail_streak = 0
                    if self._on_applied is not None:
                        try:
                            self._on_applied()
                        except Exception:
                            pass
                else:
                    # 无论锁忙 (75) 还是进程异常/OOM，一律退避 5~30s 绝不空转自旋
                    fail_streak += 1
                    backoff = min(30.0, 5.0 * (2 ** min(fail_streak - 1, 3)))
                    self._wakeup.wait(timeout=backoff)
                    self._wakeup.clear()
            except Exception as exc:
                fail_streak += 1
                self._log(f"[hub115-drive-applier] 调度异常: {type(exc).__name__}: {exc}")
                self._wakeup.wait(timeout=min(30.0, 5.0 * fail_streak))
                self._wakeup.clear()

    def _run_once(self, cfg: HubConfig) -> int:
        cmd = [sys.executable, "-m", "hub115", "-c", str(cfg.config_path), "drive-apply", "--once"]
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        prev_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(self._repo_root) + (os.pathsep + prev_pp if prev_pp else "")

        with self._lock:
            self._running = True
        proc: Optional[subprocess.Popen] = None
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(self._repo_root),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            with self._lock:
                self._proc = proc
            assert proc.stdout is not None
            for raw in iter(proc.stdout.readline, b""):
                ln = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if ln:
                    self._log(ln)
            return int(proc.wait())
        except Exception as exc:
            self._log(f"[hub115-drive-applier] 启动子进程失败: {exc}")
            return 1
        finally:
            if proc is not None and proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            with self._lock:
                self._proc = None
                self._running = False


__all__ = ["DriveApplier"]
