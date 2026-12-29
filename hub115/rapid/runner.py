# -*- coding: utf-8 -*-
"""
跨云秒传子进程调度器（RapidRunner）：
  - 独立于 TaskManager 运行，绝不阻塞夜间全量同步与面板请求；
  - 同一时刻最多运行 1 个 `python -m hub115 -c CFG gd-rapid run --job N` 子进程（后续提交的任务自动排队）；
  - 子进程内部支持 3–5 并发线程，同时 RapidRunner 监听 rapid_jobs.fs_ops_seq 增长实时转发 drive_applier.kick()（对应 F5）；
  - 服务启动自动将上次异常中断遗留的 running/scanning 任务安全恢复为 paused；终止指令超时兜底 SIGTERM。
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
from ..core.db import connect, transaction
from .dao import rapid_job_get, rapid_job_next_queued, rapid_job_recover_crashed, rapid_job_set_control


class RapidRunner:
    def __init__(
        self,
        cfg_getter: Callable[[], HubConfig],
        repo_root: Path,
        *,
        logger: Optional[Callable[[str], None]] = None,
        on_fs_ops: Optional[Callable[[], None]] = None,
        on_target_changed: Optional[Callable[[str], None]] = None,
        on_mount_changed: Optional[Callable[[int], None]] = None,
    ):
        self._cfg_getter = cfg_getter
        self._repo_root = Path(repo_root)
        self._logger = logger
        self._on_fs_ops = on_fs_ops
        self._on_target_changed = on_target_changed
        self._on_mount_changed = on_mount_changed

        self._stop = threading.Event()
        self._wakeup = threading.Event()
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._active_job_id: Optional[int] = None
        self._thread = threading.Thread(target=self._loop, name="hub115-rapid-runner", daemon=True)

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
                        rapid_job_set_control(conn, jid, "pause")
                    finally:
                        conn.close()
            except Exception:
                pass
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=3.5)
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
                n = rapid_job_recover_crashed(conn)
                if n > 0:
                    self._log(f"[hub115-rapid] 检测到 {n} 个服务重启前中断的秒传任务，已置为暂停态待续跑")
            finally:
                conn.close()
        except Exception as exc:
            self._log(f"[hub115-rapid] 启动恢复检查异常: {exc}")

    def _next_job(self, cfg: HubConfig) -> Optional[dict]:
        if not cfg.db_path.is_file():
            return None
        try:
            conn = connect(cfg.db_path, readonly=True)
            try:
                return rapid_job_next_queued(conn)
            finally:
                conn.close()
        except Exception:
            return None

    def _loop(self) -> None:
        if self._stop.wait(2.5):
            return
        self._recover_on_boot()
        while not self._stop.is_set():
            try:
                from ..core.locks import is_maintenance

                if is_maintenance():
                    self._wakeup.wait(timeout=2.0)
                    self._wakeup.clear()
                    continue
                cfg = self._cfg_getter()
                job = self._next_job(cfg)
                if job is None:
                    self._wakeup.wait(timeout=5.0)
                    self._wakeup.clear()
                    continue
                self._run_job(cfg, int(job["id"]))
            except Exception as exc:
                self._log(f"[hub115-rapid-runner] 调度异常: {type(exc).__name__}: {exc}")
                self._wakeup.wait(timeout=5.0)
                self._wakeup.clear()

    def _watch_job(self, cfg: HubConfig, job_id: int, proc: subprocess.Popen, done_ev: threading.Event) -> None:
        last_seq = -1
        cancel_seen_at: Optional[float] = None
        sigterm_sent = False
        sigkill_sent = False
        while not done_ev.is_set() and proc.poll() is None:
            try:
                conn = connect(cfg.db_path, readonly=True)
                try:
                    j = rapid_job_get(conn, job_id)
                finally:
                    conn.close()
                if j is not None:
                    seq = int(j.get("fs_ops_seq") or 0)
                    if last_seq < 0:
                        last_seq = seq
                    elif seq > last_seq:
                        last_seq = seq
                        if self._on_fs_ops is not None:
                            try:
                                self._on_fs_ops()
                            except Exception:
                                pass
                        if (
                            self._on_target_changed is not None
                            and j.get("dst_cid")
                            and str(j.get("dst_kind") or "115") == "115"
                        ):
                            aid_w = int((j.get("dst_endpoint") or {}).get("account_id") or 0)
                            try:
                                self._on_target_changed(str(j["dst_cid"]), aid_w)
                            except TypeError:
                                try:
                                    self._on_target_changed(str(j["dst_cid"]))
                                except Exception:
                                    pass
                            except Exception:
                                pass
                    if str(j.get("control") or "") == "cancel":
                        if cancel_seen_at is None:
                            cancel_seen_at = time.monotonic()
                        else:
                            el_c = time.monotonic() - cancel_seen_at
                            if el_c >= 8.0 and not sigterm_sent:
                                sigterm_sent = True
                                self._log(f"[hub115-rapid-runner] 任务 #{job_id} 终止超时 8s，发送 SIGTERM 加速退出")
                                try:
                                    proc.terminate()
                                except OSError:
                                    pass
                            elif el_c >= 20.0 and not sigkill_sent:
                                sigkill_sent = True
                                self._log(f"[hub115-rapid-runner] 任务 #{job_id} 终止超时 20s 仍未退出，升级 SIGKILL 强制结束并兜底清理 OSS 会话")
                                try:
                                    proc.kill()
                                except OSError:
                                    pass
            except Exception:
                pass
            done_ev.wait(timeout=0.5)

    def _reconcile_after_exit(self, cfg: HubConfig, job_id: int, rc: int) -> None:
        """子进程退出后兜底收敛任务状态，杜绝 OOM/SIGKILL/启动即崩导致的卡死或热循环重启（P1-5）。"""
        if not cfg.db_path.is_file():
            return
        try:
            conn = connect(cfg.db_path, readonly=False)
            try:
                j = rapid_job_get(conn, job_id)
                if j is None:
                    return
                st = str(j.get("state") or "")
                now = int(time.time())
                if st == "cancelling":
                    with transaction(conn):
                        conn.execute(
                            "UPDATE rapid_jobs SET state = 'cancelled', control = '', pid = NULL, finished_at = ? WHERE id = ?",
                            (now, job_id),
                        )
                    # P1-5: 强制终止/异常退出收敛为 cancelled 时，补做一次 OSS 活跃分片会话清理
                    try:
                        from ..backup.rules import abort_job_upload_sessions

                        abort_job_upload_sessions(cfg, job_id, logger=self._logger)
                    except Exception as exc_ab:
                        self._log(f"[hub115-rapid-runner] 收敛终止任务 #{job_id} 清理 OSS 会话告警: {exc_ab}")
                elif st in ("scanning", "running", "waiting_sync"):
                    with transaction(conn):
                        conn.execute(
                            "UPDATE rapid_jobs SET state = 'paused', control = '', pid = NULL, "
                            "error = CASE WHEN error='' THEN ? ELSE error END WHERE id = ?",
                            (f"任务子进程异常退出 (exit={rc})，点击「继续」可断点续跑", job_id),
                        )
                elif st == "queued":
                    wait_reason = str(j.get("wait_reason") or "").strip()
                    cooldown_until = int(j.get("cooldown_until") or 0)
                    if rc == 0 and (wait_reason in ("quota", "gd_quota") or cooldown_until > now):
                        # 正常进入 24h 配额冷却排队：保留 queued + cooldown_until，等待配额释放后自动续跑
                        with transaction(conn):
                            conn.execute(
                                "UPDATE rapid_jobs SET control = '', pid = NULL WHERE id = ? AND state = 'queued'",
                                (job_id,),
                            )
                    elif rc == 75:
                        # 进程锁忙（例如 CLI 手动跑了另一个任务），冷却 15 秒避免热循环
                        with transaction(conn):
                            conn.execute(
                                "UPDATE rapid_jobs SET cooldown_until = ?, pid = NULL WHERE id = ? AND state = 'queued'",
                                (now + 15, job_id),
                            )
                    else:
                        with transaction(conn):
                            conn.execute(
                                "UPDATE rapid_jobs SET state = 'failed', control = '', pid = NULL, finished_at = ?, "
                                "error = CASE WHEN error='' THEN ? ELSE error END WHERE id = ?",
                                (now, f"秒传子进程启动失败 (exit={rc})", job_id),
                            )
            finally:
                conn.close()
        except Exception as exc:
            self._log(f"[hub115-rapid-runner] 收敛任务 #{job_id} 状态失败: {exc}")

    def _run_job(self, cfg: HubConfig, job_id: int) -> int:
        cmd = [sys.executable, "-m", "hub115", "-c", str(cfg.config_path), "gd-rapid", "run", "--job", str(job_id)]
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        prev_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(self._repo_root) + (os.pathsep + prev_pp if prev_pp else "")

        proc: Optional[subprocess.Popen] = None
        done_ev = threading.Event()
        watcher: Optional[threading.Thread] = None
        rc = 1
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
                self._active_job_id = job_id

            watcher = threading.Thread(
                target=self._watch_job,
                args=(cfg, job_id, proc, done_ev),
                name=f"hub115-rapid-watch-{job_id}",
                daemon=True,
            )
            watcher.start()

            assert proc.stdout is not None
            for raw in iter(proc.stdout.readline, b""):
                ln = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if ln:
                    self._log(ln)
            rc = int(proc.wait())
            return rc
        except Exception as exc:
            self._log(f"[hub115-rapid-runner] 运行任务 #{job_id} 子进程异常: {exc}")
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=4.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass
            return 1
        finally:
            done_ev.set()
            if watcher is not None:
                watcher.join(timeout=2.0)
            if proc is not None and proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            # 先收敛任务终态，再唤醒 drive-apply 统一推送 Emby（杜绝异常退出时仍被判定为运行中而延迟推送）
            self._reconcile_after_exit(cfg, job_id, rc)
            if self._on_fs_ops is not None:
                try:
                    self._on_fs_ops()
                except Exception:
                    pass
            if (self._on_target_changed is not None or self._on_mount_changed is not None) and cfg.db_path.is_file():
                try:
                    conn_d = connect(cfg.db_path, readonly=True)
                    try:
                        jd = rapid_job_get(conn_d, job_id)
                    finally:
                        conn_d.close()
                    if jd is not None:
                        opts_d = jd.get("options") if isinstance(jd.get("options"), dict) else {}
                        src_ep = jd.get("src_endpoint") if isinstance(jd.get("src_endpoint"), dict) else (opts_d.get("src_endpoint") or {})
                        dst_ep = jd.get("dst_endpoint") if isinstance(jd.get("dst_endpoint"), dict) else (opts_d.get("dst_endpoint") or {})
                        ss = jd.get("sync_stats") or {}
                        changed = (
                            int(jd.get("n_ok") or 0) > 0
                            or int(jd.get("n_uploaded") or 0) > 0
                            or int(ss.get("moved") or 0) > 0
                            or int(ss.get("renamed") or 0) > 0
                            or int(ss.get("pruned_files") or 0) > 0
                            or int(ss.get("pruned_dirs") or 0) > 0
                        )
                        is_move_done = (
                            str(jd.get("state") or "") == "done"
                            and (
                                bool(opts_d.get("move_delete_source"))
                                or bool(opts_d.get("delete_source_after_copy"))
                                or str(opts_d.get("drive_transfer_mode") or "") == "move"
                            )
                        )
                        mount_kinds = ("local", "smb", "sftp", "mount")

                        def _notify_115(cid_s: str, aid_n: int) -> None:
                            if self._on_target_changed is None or not cid_s:
                                return
                            try:
                                self._on_target_changed(str(cid_s), int(aid_n))
                            except TypeError:
                                try:
                                    self._on_target_changed(str(cid_s))
                                except Exception:
                                    pass
                            except Exception:
                                pass

                        def _notify_mount(mid_n: int) -> None:
                            if self._on_mount_changed is None or mid_n <= 0:
                                return
                            try:
                                self._on_mount_changed(int(mid_n))
                            except Exception:
                                pass

                        dst_k = str(jd.get("dst_kind") or dst_ep.get("kind") or "115")
                        if changed:
                            if dst_k == "115" and jd.get("dst_cid"):
                                _notify_115(str(jd["dst_cid"]), int(dst_ep.get("account_id") or 0))
                            elif dst_k in mount_kinds:
                                _notify_mount(int(dst_ep.get("mount_id") or 0))
                        if is_move_done:
                            src_k = str(src_ep.get("kind") or "")
                            if src_k == "115":
                                _notify_115(str(src_ep.get("id") or src_ep.get("cid") or ""), int(src_ep.get("account_id") or 0))
                            elif src_k in mount_kinds:
                                _notify_mount(int(src_ep.get("mount_id") or 0))
                except Exception:
                    pass
            with self._lock:
                self._proc = None
                self._active_job_id = None


__all__ = ["RapidRunner"]
