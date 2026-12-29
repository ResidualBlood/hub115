# -*- coding: utf-8 -*-
"""
Web 管理面板内置生活事件后台调度器（LifeRunner）：
  - 独立轻量守护线程，按 `cfg.life.interval` 与 `life_state.next_poll_at` 拉起短生命周期子进程
    `python3 -m hub115 -c CONFIG life once --json-report ...`；
  - 子进程退出即释放全部 38w 目录树内存，空轮次耗时 <0.3s、常驻零内存占用；
  - 同一时刻最多运行一个子进程；全量同步运行时自动避让，全量结束时通过 kick() 立即追平积压事件；
  - 仅在发生事件洪峰（status='flood'）且 `cfg.life.auto_full` 为开、TaskManager 空闲时自动发起全量对账，
    绝不在首次启用锚定（anchor now）时意外发起全库重拉。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional

from ..core.config import HubConfig
from ..core.db import connect, life_get_state
from ..sync.remote import _peek_cookie_uid
from .tasks import TaskBusyError, TaskManager, TaskSpec

_RING_MAX = 200
_AUTO_FULL_COOLDOWN = 1800.0  # 30 分钟内最多自动触发一次洪峰全量对账


class LifeRunner:
    def __init__(
        self,
        cfg_getter: Callable[[], HubConfig],
        tasks: TaskManager,
        repo_root: Path,
        *,
        logger: Optional[Callable[[str], None]] = None,
        on_applied: Optional[Callable[[], None]] = None,
        extra_busy_fn: Optional[Callable[[], bool]] = None,
    ):
        self._cfg_getter = cfg_getter
        self._tasks = tasks
        self._repo_root = Path(repo_root)
        self._logger = logger
        self._on_applied = on_applied
        self._extra_busy_fn = extra_busy_fn

        self._stop = threading.Event()
        self._wakeup = threading.Event()
        self._lock = threading.Lock()
        self._force_next = False
        self._running = False
        self._proc: Optional[subprocess.Popen] = None
        self._last_run_at: float = 0.0
        self._last_auto_full_at: float = 0.0
        self._last_report: Optional[dict[str, Any]] = None
        self._ring: deque[str] = deque(maxlen=_RING_MAX)
        self._thread = threading.Thread(target=self._loop, name="hub115-life-runner", daemon=True)

    def _log(self, msg: str) -> None:
        if self._logger:
            self._logger(msg)

    def start(self) -> None:
        self._thread.start()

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

    def kick(self, *, force: bool = False) -> bool:
        """立即唤醒下一轮检查；force=True 时绕过 interval 与退避倒计时立即拉取一次。"""
        with self._lock:
            if force:
                self._force_next = True
            running = self._running
        self._wakeup.set()
        return not running

    def status_view(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "last_run_at": int(self._last_run_at) if self._last_run_at > 0 else 0,
                "last_report": dict(self._last_report) if self._last_report else None,
                "recent_logs": list(self._ring)[-50:],
            }

    def _read_db_state(self, cfg: HubConfig) -> dict[str, Any]:
        if not cfg.db_path.is_file():
            return {}
        try:
            conn = connect(cfg.db_path, readonly=True)
            try:
                return life_get_state(conn)
            finally:
                conn.close()
        except Exception:
            return {}

    def _wait(self, seconds: float) -> None:
        self._wakeup.wait(timeout=max(0.5, float(seconds)))
        self._wakeup.clear()

    def _loop(self) -> None:
        # 启动稍作延迟，避开面板初始化峰值
        self._wait(3.0)
        while not self._stop.is_set():
            try:
                from ..core.locks import is_maintenance

                if is_maintenance():
                    self._wait(2.0)
                    continue
                cfg = self._cfg_getter()
                with self._lock:
                    forced = self._force_next

                if not cfg.life.enabled and not forced:
                    self._wait(15.0)
                    continue

                if not any(m.enabled for m in cfg.mappings):
                    with self._lock:
                        self._force_next = False
                    self._wait(30.0)
                    continue

                st = self._read_db_state(cfg)
                same_uid = not st.get("uid") or str(st.get("uid")) == _peek_cookie_uid(cfg.account.cookie_path)
                if (
                    int(st.get("paused") or 0) == 1
                    or str(st.get("status") or "") == "tripped"
                    or (not forced and same_uid and str(st.get("status") or "") == "flood" and not cfg.life.auto_full)
                ):
                    with self._lock:
                        self._force_next = False
                    self._wait(15.0)
                    continue

                if self._tasks.busy or (self._extra_busy_fn is not None and self._extra_busy_fn()):
                    # 已有全量/手动同步或媒体整理写入任务运行时主动让行
                    self._wait(5.0)
                    continue

                now = time.time()
                next_poll_at = float(st.get("next_poll_at") or 0)
                interval = max(30, int(cfg.life.interval or 60))
                if not forced:
                    due_by_interval = (self._last_run_at == 0.0) or ((now - self._last_run_at) >= interval)
                    due_by_backoff = (not same_uid) or (now >= next_poll_at)
                    if not (due_by_interval and due_by_backoff):
                        wait_s = 5.0
                        if not due_by_interval:
                            wait_s = max(wait_s, interval - (now - self._last_run_at))
                        if not due_by_backoff:
                            wait_s = max(wait_s, next_poll_at - now)
                        self._wait(min(wait_s, 15.0))
                        continue

                with self._lock:
                    self._force_next = False
                self._run_once(cfg, force=forced)
            except Exception as exc:
                self._log(f"[hub115-life-runner] 调度异常: {type(exc).__name__}: {exc}")
                self._wait(15.0)

    def _run_once(self, cfg: HubConfig, *, force: bool) -> None:
        report_dir = cfg.db_path.parent / "task_reports"
        report_dir.mkdir(parents=True, exist_ok=True)
        report_path = report_dir / f"life_once_{os.getpid()}.json"
        cmd = [
            sys.executable,
            "-m",
            "hub115",
            "-c",
            str(cfg.config_path),
            "life",
            "once",
            "--json-report",
            str(report_path),
        ]
        if force:
            cmd.append("--force")

        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        prev_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(self._repo_root) + (os.pathsep + prev_pp if prev_pp else "")

        with self._lock:
            self._running = True
        proc: Optional[subprocess.Popen] = None
        report: dict[str, Any] = {}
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
                    with self._lock:
                        self._ring.append(ln)
            proc.wait()
            if report_path.is_file():
                try:
                    report = json.loads(report_path.read_text(encoding="utf-8"))
                except Exception:
                    report = {}
        except Exception as exc:
            report = {"status": "error", "error": f"子进程运行失败: {exc}"}
            self._log(f"[hub115-life-runner] 启动子进程失败: {exc}")
        finally:
            if proc is not None and proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            try:
                report_path.unlink(missing_ok=True)
            except OSError:
                pass
            with self._lock:
                self._proc = None
                self._running = False
                self._last_run_at = time.time()
                if report:
                    self._last_report = report

        if report.get("applied_events", 0) or report.get("pulls_merged", 0):
            if self._on_applied is not None:
                try:
                    self._on_applied()
                except Exception:
                    pass

        # 仅在发生事件洪峰降级且配置允许 auto_full 时自动提交全量强刷任务（防反复触发加 30m 冷却）
        if (
            report.get("status") == "flood"
            and cfg.life.auto_full
            and not self._tasks.busy
            and (time.time() - self._last_auto_full_at) >= _AUTO_FULL_COOLDOWN
        ):
            self._last_auto_full_at = time.time()
            spec = TaskSpec(
                label="生活事件洪峰自动全量对账",
                trigger="life:auto_full",
                mappings=[],
                apply=True,
                subs=cfg.subtitles.enabled,
                emby=cfg.emby.enabled,
                force_refresh=True,
            )
            try:
                self._tasks.start(spec)
                self._log("[hub115-life-runner] 事件洪峰已自动触发全量强刷对账任务")
            except TaskBusyError:
                pass
            except Exception as exc:
                self._log(f"[hub115-life-runner] 洪峰自动全量触发失败: {exc}")


__all__ = ["LifeRunner"]
