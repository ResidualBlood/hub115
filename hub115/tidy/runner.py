# -*- coding: utf-8 -*-
"""
115 媒体整理单槽子进程调度器（TidyRunner，仿 RapidRunner）：
  - 同一时刻仅执行 1 个 `python -m hub115 -c CFG tidy run --job N` 子进程（后续提交自动排队）；
  - 子进程 stdout/stderr 直接落盘 runs/<id>/job.log，Web 进程零内存泄漏、零 SQLite 句柄残留；
  - 1 秒 watcher 监听取消指令（60s 优雅宽限期后强杀）、监听 cloud_seq 增长：作业运行中只把新增受影响目录标脏
    （DriveService 期间暂停新建树与对账），作业结束时携带 ops_115_*.jsonl 调用一次 notify_cloud_changed 0-API 回放修补、
    并在 metadb_import / metadb_adopt 切换指针后触发 WebApp 配置热重载；
  - 服务启动自动恢复异常中断作业。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional

from ..core.config import HubConfig
from ..core.db import connect, fs_ops_has_pending, transaction
from .dao import (
    tidy_job_get,
    tidy_job_next_queued,
    tidy_job_recover_crashed,
    tidy_job_request_cancel,
)
from .metadb import ingest_metadb_outbox, invalidate_metadb_status_cache
from .settings import get_job_dir


class TidyRunner:
    def __init__(
        self,
        cfg_getter: Callable[[], HubConfig],
        repo_root: Path,
        *,
        logger: Optional[Callable[[str], None]] = None,
        # on_cloud_changed(cids, *, final: bool, ops_log: list[str], job_key: str, kind: str)
        on_cloud_changed: Optional[Callable[..., Any]] = None,
        on_config_reloaded: Optional[Callable[[], None]] = None,
        on_fs_ops: Optional[Callable[[], None]] = None,
    ):
        self._cfg_getter = cfg_getter
        self._repo_root = Path(repo_root)
        self._logger = logger
        self._on_cloud_changed = on_cloud_changed
        self._on_config_reloaded = on_config_reloaded
        self._on_fs_ops = on_fs_ops

        self._stop = threading.Event()
        self._wakeup = threading.Event()
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._active_job_id: Optional[int] = None
        self._active_kind: str = ""
        self._thread = threading.Thread(target=self._loop, name="hub115-tidy-runner", daemon=True)

    def _log(self, msg: str) -> None:
        if self._logger:
            self._logger(msg)

    def start(self) -> None:
        self._thread.start()
        self._wakeup.set()

    def kick(self) -> None:
        self._wakeup.set()

    def active_job_id(self) -> Optional[int]:
        with self._lock:
            return self._active_job_id

    def is_cloud_writing(self) -> bool:
        with self._lock:
            return self._active_job_id is not None and self._active_kind in ("apply", "undo_cloud")

    def stop(self) -> None:
        self._stop.set()
        self._wakeup.set()
        with self._lock:
            proc = self._proc
            jid = self._active_job_id
        if jid is not None:
            try:
                cfg = self._cfg_getter()
                if cfg.db_path.is_file():
                    conn = connect(cfg.db_path, readonly=False)
                    try:
                        with transaction(conn):
                            tidy_job_request_cancel(conn, jid)
                    finally:
                        conn.close()
            except Exception:
                pass
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=4.0)
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=4.0)
                except Exception:
                    try:
                        proc.kill()
                    except OSError:
                        pass

    def _recover_on_boot(self) -> None:
        try:
            cfg = self._cfg_getter()
            if not cfg.db_path.is_file():
                return
            conn = connect(cfg.db_path, readonly=False)
            try:
                with transaction(conn):
                    n = tidy_job_recover_crashed(conn)
                if n > 0:
                    self._log(f"[hub115-tidy] 检测到 {n} 个服务重启前中断的整理作业，已标记为可续跑/失败态")
            finally:
                conn.close()
        except Exception as exc:
            self._log(f"[hub115-tidy] 启动恢复检查异常: {exc}")

    def _next_job(self, cfg: HubConfig) -> Optional[dict]:
        if not cfg.db_path.is_file():
            return None
        try:
            conn = connect(cfg.db_path, readonly=True)
            try:
                return tidy_job_next_queued(conn)
            finally:
                conn.close()
        except Exception:
            return None

    def _read_touched_cids(self, job_dir: Path) -> list[str]:
        p = job_dir / "touched_cids.json"
        if not p.is_file():
            return []
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return [str(c) for c in (data.get("cids") or []) if c]
        except Exception:
            return []

    def _flush_touched_cids(
        self,
        job_dir: Path,
        *,
        jid: int,
        kind: str,
        final: bool,
        flushed: Optional[set[str]] = None,
    ) -> None:
        """
        缓存根治：
          - 作业运行中（final=False）：只把「新增」的真实受影响目录通知 DriveService 标脏（作业期间预热/对账自动暂停）；
          - 作业结束（final=True）：携带本作业 ops_115_*.jsonl 调用一次，0-API 原地回放修补内存/磁盘树，回放不了的再定点对账。
        """
        if self._on_cloud_changed is None:
            return
        cids = self._read_touched_cids(job_dir)
        if not final and flushed is not None:
            new_cids = [c for c in cids if c not in flushed]
            flushed.update(new_cids)
            cids = new_cids
        ops_logs: list[str] = []
        if final and kind == "apply":
            try:
                ops_logs = [str(x) for x in sorted(job_dir.glob("ops_115_*.jsonl"), key=lambda q: q.stat().st_mtime)]
            except OSError:
                ops_logs = []
        if not cids and not ops_logs:
            return
        try:
            self._on_cloud_changed(
                cids,
                final=final,
                ops_log=ops_logs,
                job_key=f"tidy-job-{jid}",
                kind=kind,
            )
        except Exception as exc:
            self._log(f"[hub115-tidy] 作业 #{jid} 云盘缓存联动通知失败（忽略）: {exc}")

    def _run_one(self, cfg: HubConfig, job: dict) -> None:
        jid = int(job["id"])
        kind = str(job["kind"])
        job_dir = get_job_dir(cfg, jid, ensure=True)
        log_path = job_dir / "job.log"

        env = os.environ.copy()
        prev_pp = env.get("PYTHONPATH", "")
        root_s = str(self._repo_root)
        env["PYTHONPATH"] = f"{root_s}{os.pathsep}{prev_pp}" if prev_pp else root_s
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        cmd = [sys.executable, "-m", "hub115", "-c", str(cfg.config_path), "tidy", "run", "--job", str(jid)]
        self._log(f"[hub115-tidy] 启动作业 #{jid} ({kind})")

        last_cloud_seq = int(job.get("cloud_seq") or 0)
        cancel_seen_at: Optional[float] = None
        flushed_cids: set[str] = set()

        with open(log_path, "ab") as log_fp:
            proc = subprocess.Popen(
                cmd,
                cwd=str(self._repo_root),
                stdout=log_fp,
                stderr=subprocess.STDOUT,
                env=env,
            )
            with self._lock:
                self._proc = proc
                self._active_job_id = jid
                self._active_kind = kind

            try:
                while proc.poll() is None:
                    if self._stop.is_set():
                        break
                    time.sleep(1.0)
                    try:
                        conn = connect(cfg.db_path, readonly=True)
                        try:
                            cur = tidy_job_get(conn, jid, include_summary=False)
                        finally:
                            conn.close()
                        if cur:
                            cseq = int(cur.get("cloud_seq") or 0)
                            if cseq > last_cloud_seq:
                                last_cloud_seq = cseq
                                self._flush_touched_cids(
                                    job_dir, jid=jid, kind=kind, final=False, flushed=flushed_cids
                                )
                            if cur.get("control") == "cancel":
                                if cancel_seen_at is None:
                                    cancel_seen_at = time.monotonic()
                                elif (time.monotonic() - cancel_seen_at) > 60.0:
                                    self._log(f"[hub115-tidy] 作业 #{jid} 取消宽限超 60s，发送 SIGTERM")
                                    try:
                                        proc.terminate()
                                    except OSError:
                                        pass
                    except Exception:
                        pass

                if proc.poll() is None:
                    try:
                        rc = proc.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        try:
                            proc.kill()
                        except OSError:
                            pass
                        rc = -9
                else:
                    rc = int(proc.returncode or 0)
            finally:
                # 先通知云盘缓存（作业结束：ops 回放 + 定点对账，仅此一次），再清除活动作业状态，
                # 消除子进程刚结束时新预览读到旧树的 1 秒竞态窗
                self._flush_touched_cids(job_dir, jid=jid, kind=kind, final=True)
                with self._lock:
                    self._proc = None
                    self._active_job_id = None
                    self._active_kind = ""

        # 兜底：若子进程异常崩溃未更新终态，由 runner 补标失败/中断/取消
        try:
            conn = connect(cfg.db_path, readonly=False)
            try:
                final_job = tidy_job_get(conn, jid, include_summary=False)
                if final_job and final_job["state"] in ("queued", "running", "cancelling"):
                    has_ops = any(job_dir.glob("ops_115_*.jsonl"))
                    if final_job.get("control") == "cancel" and not has_ops:
                        new_st = "cancelled"
                    elif kind in ("apply", "undo_cloud") and has_ops:
                        new_st = "interrupted"
                    else:
                        new_st = "failed"
                    with transaction(conn):
                        from .dao import tidy_job_finish

                        tidy_job_finish(
                            conn,
                            jid,
                            state=new_st,
                            error=f"整理子进程异常退出 (exit={rc})",
                            phase="failed",
                        )
                    final_job = tidy_job_get(conn, jid, include_summary=False)
            finally:
                conn.close()
        except Exception:
            final_job = None

        # 结束后的 fs_ops 联动唤醒与配置热重载（云盘缓存已在上方 finally 中统一通知一次，不再重复）
        if kind in ("apply", "undo_cloud") and self._on_fs_ops is not None:
            try:
                conn_chk = connect(cfg.db_path, readonly=True)
                try:
                    has_pend = fs_ops_has_pending(conn_chk)
                finally:
                    conn_chk.close()
                if has_pend:
                    self._on_fs_ops()
            except Exception as exc:
                self._log(f"[hub115-tidy] 唤醒 STRM/Emby 联动失败: {exc}")
        if kind in ("metadb_import", "metadb_adopt", "metadb_verify", "apply", "undo_writeback"):
            invalidate_metadb_status_cache()
        if kind in ("metadb_import", "metadb_adopt") and final_job and final_job.get("state") == "done":
            if self._on_config_reloaded is not None:
                try:
                    self._on_config_reloaded()
                except Exception as exc:
                    self._log(f"[hub115-tidy] 热重载配置失败: {exc}")

        self._log(f"[hub115-tidy] 作业 #{jid} ({kind}) 结束 (rc={rc}, state={final_job['state'] if final_job else '?'})")

    def _loop(self) -> None:
        self._recover_on_boot()
        last_outbox_check = 0.0
        while not self._stop.is_set():
            self._wakeup.wait(timeout=5.0)
            self._wakeup.clear()
            if self._stop.is_set():
                break
            while not self._stop.is_set():
                from ..core.locks import is_maintenance

                if is_maintenance():
                    break
                try:
                    cfg = self._cfg_getter()
                except Exception:
                    break
                job = self._next_job(cfg)
                if job is None:
                    now_m = time.monotonic()
                    if (now_m - last_outbox_check) >= 60.0:
                        last_outbox_check = now_m
                        try:
                            ingest_metadb_outbox(cfg, log=self._log)
                        except Exception as exc:
                            self._log(f"[metadb-outbox] 自动吸收异常: {exc}")
                    break
                try:
                    self._run_one(cfg, job)
                except Exception as exc:
                    self._log(f"[hub115-tidy] 调度异常: {exc}")
                    time.sleep(2.0)
