# -*- coding: utf-8 -*-
"""
管理面板同步任务执行器：
  - 每个任务以独立子进程运行 `python3 -m hub115 sync ...`（与 CLI / cron 完全同一代码路径，共享 api115 账号锁）；
  - 实时逐行捕获输出到内存环形缓冲（供 SSE 推送）与 logs/tasks/task_{id}.log；
  - 任务结束读取 --json-report 摘要写入 data/web_tasks.json 历史（保留最近 300 条）；
  - 同一时刻仅允许一个任务运行；终止时先发 SIGINT 让 run_sync 优雅标记失败，10 秒后仍未退出再强杀。
"""

from __future__ import annotations

import copy
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

from ..sync.progress import PROGRESS_ENV, PROGRESS_MARKER, parse_progress_line

_HISTORY_MAX = 300
_RING_MAX = 6000

_EXIT_STATUS = {0: "ok", 3: "tripped", 4: "partial", 5: "failed", 75: "lock_busy", 2: "config_error", 130: "stopped"}


class TaskBusyError(RuntimeError):
    pass


@dataclass
class TaskSpec:
    label: str
    trigger: str = "manual"
    mappings: list[str] = field(default_factory=list)
    apply: bool = False
    subs: bool = True
    emby: bool = True
    adopt: bool = False
    force_delete: bool = False
    force_refresh: bool = False
    verbose: bool = False


@dataclass
class TaskRecord:
    id: int
    label: str
    trigger: str
    mappings: list[str]
    apply: bool
    subs: bool
    emby: bool
    adopt: bool
    force_delete: bool
    force_refresh: bool = False
    status: str = "running"
    exit_code: Optional[int] = None
    started_at: float = 0.0
    finished_at: Optional[float] = None
    duration: Optional[float] = None
    api_calls: int = 0
    run_id: Optional[int] = None
    totals: dict[str, int] = field(default_factory=dict)
    results: list[dict[str, Any]] = field(default_factory=list)
    fatal_error: str = ""
    emby_status: str = ""
    log_lines: int = 0

    def brief(self) -> dict[str, Any]:
        d = asdict(self)
        if self.status == "running":
            d["elapsed"] = round(time.time() - self.started_at, 1)
        return d


class TaskManager:
    def __init__(
        self,
        *,
        config_path: Path,
        data_dir: Path,
        log_dir: Path,
        repo_root: Path,
        logger: Optional[Callable[[str], None]] = None,
        on_finish: Optional[Callable[[TaskRecord], None]] = None,
    ):
        self.config_path = config_path
        self.data_dir = data_dir
        self.log_dir = log_dir / "tasks"
        self.repo_root = repo_root
        self.logger = logger
        self.on_finish = on_finish
        self.history_path = data_dir / "web_tasks.json"
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._ring: deque[tuple[int, str]] = deque(maxlen=_RING_MAX)
        self._seq = 0
        self._current: Optional[TaskRecord] = None
        self._proc: Optional[subprocess.Popen] = None
        self._stop_requested = False
        self._progress: Optional[dict[str, Any]] = None
        self._progress_rev: int = 0
        self._history: list[dict[str, Any]] = self._load_history()
        self._next_id = max([int(h.get("id", 0)) for h in self._history] + [0]) + 1

    # ------------------------------------------------------------ 历史
    def _load_history(self) -> list[dict[str, Any]]:
        try:
            data = json.loads(self.history_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                for h in data:
                    if isinstance(h, dict) and h.get("status") == "running":
                        h["status"] = "failed"
                        h["fatal_error"] = h.get("fatal_error") or "面板进程重启，任务状态未知"
                return [h for h in data if isinstance(h, dict)]
        except Exception:
            pass
        return []

    def _save_history_locked(self) -> None:
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.history_path.with_name(f".{self.history_path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(self._history[:_HISTORY_MAX], ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.history_path)
        except OSError as exc:
            if self.logger:
                self.logger(f"[hub115-web] 保存任务历史失败: {exc}")

    def _prune_logs(self) -> None:
        with self._cond:
            keep = {int(h.get("id", 0)) for h in self._history[:_HISTORY_MAX]}
            if self._current is not None:
                keep.add(int(self._current.id))
            keep.add(max(1, int(self._next_id) - 1))
        try:
            for p in self.log_dir.glob("task_*.log"):
                try:
                    tid = int(p.stem.split("_", 1)[1])
                except (ValueError, IndexError):
                    continue
                if tid not in keep:
                    p.unlink(missing_ok=True)
        except OSError:
            pass

    # ------------------------------------------------------------ 缓冲
    def _push_locked(self, text: str) -> None:
        self._seq += 1
        self._ring.append((self._seq, text))
        if self._current is not None:
            self._current.log_lines += 1
        self._cond.notify_all()

    def push_line(self, text: str) -> None:
        with self._cond:
            self._push_locked(text)

    def wait_lines(self, since: int, timeout: float = 15.0) -> tuple[list[tuple[int, str]], int]:
        with self._cond:
            if since > self._seq:
                since = 0  # 面板重启后序号归零
            if self._seq <= since:
                self._cond.wait(timeout=timeout)
            lines = [it for it in self._ring if it[0] > since]
            return lines, self._seq

    def progress_rev(self) -> int:
        with self._lock:
            return self._progress_rev

    def wait_update(self, since: int, last_prog_rev: int, timeout: float = 15.0) -> tuple[list[tuple[int, str]], int, int]:
        """同时监听日志新行与结构化进度修订号变化，避免无新日志时 SSE 只发 ping。"""
        with self._cond:
            if since > self._seq:
                since = 0
            if self._seq <= since and self._progress_rev == last_prog_rev:
                self._cond.wait(timeout=timeout)
            lines = [it for it in self._ring if it[0] > since]
            return lines, self._seq, self._progress_rev

    # ------------------------------------------------------------ 状态
    @property
    def busy(self) -> bool:
        with self._lock:
            return self._current is not None

    @property
    def busy_nowait(self) -> bool:
        """无锁快照，供 /health 使用（不能等历史写盘的锁）。"""
        return self._current is not None

    def current(self) -> Optional[dict[str, Any]]:
        with self._lock:
            if self._current is None:
                return None
            d = self._current.brief()
            if self._progress is not None:
                d["progress"] = copy.deepcopy(self._progress)
            return d

    def history(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(h) for h in self._history[: max(1, limit)]]

    def log_path(self, task_id: int) -> Path:
        return self.log_dir / f"task_{int(task_id)}.log"

    # ------------------------------------------------------------ 执行
    def _build_cmd(self, spec: TaskSpec, report_path: Path) -> list[str]:
        cmd = [sys.executable, "-m", "hub115", "-c", str(self.config_path), "sync"]
        if spec.apply:
            cmd.append("--apply")
        for n in spec.mappings:
            cmd += ["-m", n]
        if not spec.subs:
            cmd.append("--no-subs")
        if not spec.emby:
            cmd.append("--no-emby")
        if spec.adopt:
            cmd.append("--adopt-strm")
        if spec.force_delete:
            cmd.append("--force-delete")
        if spec.force_refresh:
            cmd.append("--force-refresh")
        if spec.verbose:
            cmd.append("-v")
        cmd += ["--json-report", str(report_path)]
        return cmd

    def start(self, spec: TaskSpec) -> dict[str, Any]:
        from ..core.locks import is_maintenance

        if is_maintenance():
            raise TaskBusyError("系统正在执行配置迁移维护，请稍后再启动同步任务")
        with self._cond:
            if self._current is not None:
                raise TaskBusyError(f"已有任务 #{self._current.id}（{self._current.label}）正在运行")
            tid = self._next_id
            self._next_id += 1
            rec = TaskRecord(
                id=tid,
                label=spec.label,
                trigger=spec.trigger,
                mappings=list(spec.mappings),
                apply=spec.apply,
                subs=spec.subs,
                emby=spec.emby,
                adopt=spec.adopt,
                force_delete=spec.force_delete,
                force_refresh=spec.force_refresh,
                started_at=time.time(),
            )
            self._current = rec
            self._stop_requested = False
            self._progress = None
            self._progress_rev += 1

        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            report_path = self.data_dir / "task_reports" / f"task_{tid}.json"
            report_path.parent.mkdir(parents=True, exist_ok=True)
            cmd = self._build_cmd(spec, report_path)

            env = dict(os.environ)
            env["PYTHONUNBUFFERED"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            env["HUB115_TASK_ID"] = str(tid)
            env[PROGRESS_ENV] = "1"
            prev_pp = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = str(self.repo_root) + (os.pathsep + prev_pp if prev_pp else "")

            mode = "APPLY 落盘" if spec.apply else "DRY-RUN 只读预览"
            scope = ",".join(spec.mappings) if spec.mappings else "全部启用映射"
            # 结合 config.json 展示最终真实生效规则，避免命令行临时标志与全局配置打印不一致
            eff_subs, eff_emby, eff_adopt = spec.subs, spec.emby, spec.adopt
            try:
                from ..core.config import load_config

                cfg_now = load_config(self.config_path)
                eff_subs = bool(spec.subs and cfg_now.subtitles.enabled)
                eff_emby = bool(spec.emby and cfg_now.emby.enabled)
                eff_adopt = bool(spec.adopt or cfg_now.safety.adopt_existing_strm)
            except Exception:
                pass
            header = (
                f"[面板] 任务 #{tid} 启动 | {spec.label} | {mode} | 范围: {scope} | 触发: {spec.trigger} | "
                f"拉树={'强刷云端' if spec.force_refresh else '缓存加速'} "
                f"字幕={'开' if eff_subs else '关'} Emby={'开' if eff_emby else '关'} "
                f"接管旧STRM={'是' if eff_adopt else '否'} 突破熔断={'是' if spec.force_delete else '否'}"
            )
            kwargs: dict[str, Any] = {}
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            proc = subprocess.Popen(
                cmd,
                cwd=str(self.repo_root),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                **kwargs,
            )
        except Exception as exc:
            with self._cond:
                rec.status = "failed"
                rec.fatal_error = f"子进程启动失败: {exc}"
                rec.finished_at = time.time()
                rec.duration = 0.0
                self._history.insert(0, asdict(rec))
                self._save_history_locked()
                if self._current is rec:
                    self._current = None
                    self._proc = None
                self._progress = None
                self._progress_rev += 1
                self._push_locked(f"[面板] 任务 #{tid} 启动失败: {exc}")
            raise

        with self._cond:
            self._proc = proc
            self._push_locked(header)
        if self.logger:
            self.logger(header)

        threading.Thread(
            target=self._reader, args=(rec, proc, report_path), name=f"hub115-task-{tid}", daemon=True
        ).start()
        return rec.brief()

    def _reader(self, rec: TaskRecord, proc: subprocess.Popen, report_path: Path) -> None:
        log_p = self.log_path(rec.id)
        log_err = ""
        lf = None
        try:
            try:
                lf = open(log_p, "w", encoding="utf-8", errors="replace")
            except OSError as exc:
                log_err = f"无法打开任务日志: {exc}"
            assert proc.stdout is not None
            for raw in iter(proc.stdout.readline, b""):
                text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if text.startswith(PROGRESS_MARKER):
                    parsed = parse_progress_line(text)
                    if parsed is not None:
                        with self._cond:
                            if self._current is rec:
                                self._progress = parsed
                                self._progress_rev += 1
                                self._cond.notify_all()
                    continue
                if lf is not None:
                    try:
                        lf.write(text + "\n")
                        lf.flush()
                    except OSError as exc:
                        log_err = log_err or f"写入任务日志失败: {exc}"
                        try:
                            lf.close()
                        except Exception:
                            pass
                        lf = None
                self.push_line(text)
            rc = proc.wait()
            summary = self._finalize(rec, rc, report_path, extra_error=log_err)
            if lf is not None:
                try:
                    lf.write(summary + "\n")
                    lf.flush()
                except OSError:
                    pass
        except Exception as exc:  # pragma: no cover - 防御
            # 异常时先排空 stdout 防止子进程卡死在写管道上
            try:
                if proc.stdout is not None:
                    while proc.stdout.read(65536):
                        pass
            except Exception:
                pass
            try:
                rc = proc.wait(timeout=30)
            except Exception:
                rc = -1
            self._finalize(rec, rc, report_path, extra_error=f"读取任务输出异常: {exc}")
        finally:
            if lf is not None:
                try:
                    lf.close()
                except Exception:
                    pass
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except Exception:
                pass

    def _finalize(self, rec: TaskRecord, rc: int, report_path: Path, *, extra_error: str = "") -> str:
        report: dict[str, Any] = {}
        try:
            if report_path.is_file():
                report = json.loads(report_path.read_text(encoding="utf-8"))
        except Exception:
            report = {}
        with self._cond:
            if getattr(rec, "_finalized", False):
                return ""
            setattr(rec, "_finalized", True)
            stopped = self._stop_requested
            rec.exit_code = int(rc)
            if stopped:
                rec.status = "stopped"
            else:
                rec.status = _EXIT_STATUS.get(int(rc), "failed")
            rec.finished_at = time.time()
            rec.duration = round(rec.finished_at - rec.started_at, 2)
            rec.api_calls = int(report.get("api_calls") or 0)
            rec.run_id = report.get("run_id")
            rec.totals = {k: int(v) for k, v in (report.get("totals") or {}).items() if isinstance(v, (int, float))}
            rec.results = list(report.get("mappings") or [])
            rec.fatal_error = str(report.get("fatal_error") or extra_error or "")
            rec.emby_status = str(report.get("emby_status") or "")
            last_prog = self._progress
            self._progress = None
            self._progress_rev += 1
            fallback_line = ""
            if isinstance(last_prog, dict):
                p_state = str(last_prog.get("state") or "")
                p_phase = str(last_prog.get("phase") or "")
                # L7：强杀或字幕阶段中断（字幕进度器 log=False 不打汇总）均由面板补一条停驻记录
                need_fallback = p_state in ("running", "paused") or (p_phase == "subtitles" and p_state == "stopped")
                if need_fallback:
                    def _pint(k: str) -> int:
                        try:
                            return int(last_prog.get(k) or 0)
                        except (TypeError, ValueError):
                            return 0

                    ph_lbl = "元数据" if p_phase == "metadata" else "外挂字幕"
                    fallback_line = (
                        f"[面板] {ph_lbl}下载停在 {_pint('done')}/{_pint('planned')}"
                        f"（成功 {_pint('ok')} 未成功 {_pint('failed')}）"
                    )
                    self._push_locked(fallback_line)
            summary = (
                f"[面板] 任务 #{rec.id} 结束 | 状态={rec.status} exit={rc} | 耗时 {rec.duration:.1f}s | "
                f"API {rec.api_calls} 次 | 新建 {rec.totals.get('create', 0)} 改写 {rec.totals.get('rewrite', 0)} "
                f"移动 {rec.totals.get('move', 0) + rec.totals.get('move_dir', 0)} 删除 {rec.totals.get('delete', 0)}"
            )
            self._push_locked(summary)
            self._history.insert(0, asdict(rec))
            del self._history[_HISTORY_MAX:]
            self._save_history_locked()
            if self._current is rec:
                self._current = None
                self._proc = None
        try:
            report_path.unlink(missing_ok=True)
        except OSError:
            pass
        self._prune_logs()
        if self.logger:
            if fallback_line:
                self.logger(fallback_line)
            self.logger(summary)
        if self.on_finish is not None:
            try:
                self.on_finish(rec)
            except Exception:
                pass
        return f"{fallback_line}\n{summary}" if fallback_line else summary

    def stop(self) -> bool:
        with self._cond:
            proc = self._proc
            if proc is None or self._current is None:
                return False
            self._stop_requested = True
            self._push_locked(f"[面板] 正在终止任务 #{self._current.id}（发送中断信号，等待安全收尾）...")
        try:
            if os.name == "nt":
                proc.send_signal(getattr(signal, "CTRL_BREAK_EVENT", signal.SIGTERM))
            else:
                proc.send_signal(signal.SIGINT)
        except Exception:
            pass

        def _killer() -> None:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except Exception:
                    pass

        threading.Thread(target=_killer, daemon=True).start()
        return True

    def shutdown(self) -> None:
        with self._cond:
            proc = self._proc
        if proc is not None and self.busy:
            self.stop()
            try:
                proc.wait(timeout=8.0)
            except Exception:
                pass


__all__ = ["TaskBusyError", "TaskManager", "TaskRecord", "TaskSpec"]
