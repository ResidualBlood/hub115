# -*- coding: utf-8 -*-
"""
备份计划定时调度器（BackupScheduler）：
  - 每 10 秒扫描一次已启用的 backup_rules（支持 Cron 与固定分钟间隔）；
  - 单规则同一时刻最多 1 个未完成任务（若上次任务仍在运行或等待 24h 配额释放，跳过本次触发并推进下次时间）；
  - 触发后统一通过 rapid_create_job 入队交由 RapidRunner 串行执行，不阻塞 STRM 全量同步。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any, Optional

from ..core.config import HubConfig
from ..core.db import connect
from .rules import (
    backup_rule_has_active_job,
    backup_rule_list,
    backup_rule_mark_triggered,
    compute_next_run,
    gc_orphan_upload_sessions,
)

LogFn = Callable[[str], None]
_GC_INTERVAL_SEC = 6 * 3600  # 每 6 小时自动回收孤儿 OSS 分片与僵尸预占


class BackupScheduler:
    def __init__(
        self,
        cfg_getter: Callable[[], HubConfig],
        trigger_rule_fn: Callable[[int], dict[str, Any]],
        *,
        logger: Optional[LogFn] = None,
    ):
        self._cfg_getter = cfg_getter
        self._trigger_rule = trigger_rule_fn
        self._logger = logger
        self._stop = threading.Event()
        self._last_gc_at = 0.0
        self._thread = threading.Thread(target=self._loop, name="hub115-backup-sched", daemon=True)

    def _log(self, msg: str) -> None:
        if self._logger:
            self._logger(msg)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        if self._stop.wait(6.0):
            return
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception as exc:
                self._log(f"[hub115-backup-sched] 调度异常: {type(exc).__name__}: {exc}")
            if self._stop.wait(10.0):
                break

    def _tick(self) -> None:
        from ..core.locks import is_maintenance

        if is_maintenance():
            return
        cfg = self._cfg_getter()
        if not cfg.db_path.is_file():
            return
        # P1-7: 定期自动回收已终止/超期任务的 OSS 孤儿分片会话与失效配额预占
        now_m = time.monotonic()
        if (now_m - self._last_gc_at) >= _GC_INTERVAL_SEC:
            self._last_gc_at = now_m
            try:
                n_oss = gc_orphan_upload_sessions(cfg, max_age_hours=48, logger=self._logger)
                if n_oss > 0:
                    self._log(f"[hub115-backup-sched] 定期 GC 已清理 {n_oss} 个孤儿 OSS 分片会话")
            except Exception as exc_gc:
                self._log(f"[hub115-backup-sched] 定期 OSS GC 告警: {exc_gc}")
        now = int(time.time())
        conn = connect(cfg.db_path, readonly=True)
        try:
            rules = backup_rule_list(conn)
        finally:
            conn.close()

        for rule in rules:
            if not rule.get("enabled"):
                continue
            sk = str(rule.get("schedule_kind") or "manual")
            if sk == "manual":
                continue
            nxt = int(rule.get("next_run_at") or 0)
            if nxt <= 0 or nxt > now:
                continue

            rid = int(rule["id"])
            new_next = compute_next_run(sk, str(rule.get("cron") or ""), int(rule.get("interval_min") or 60), now=now)
            conn_w = connect(cfg.db_path, readonly=False)
            try:
                active_jid = backup_rule_has_active_job(conn_w, rid)
                if active_jid is not None:
                    self._log(
                        f"[hub115-backup-sched] 规则「{rule['name']}」上一任务 #{active_jid} 尚未结束，跳过本次定时触发"
                    )
                    backup_rule_mark_triggered(conn_w, rid, active_jid, new_next)
                    continue
            finally:
                conn_w.close()

            try:
                res = self._trigger_rule(rid)
                jid = int(res.get("job_id") or 0)
                if jid > 0:
                    conn_u = connect(cfg.db_path, readonly=False)
                    try:
                        backup_rule_mark_triggered(conn_u, rid, jid, new_next)
                    finally:
                        conn_u.close()
                    self._log(f"[hub115-backup-sched] 定时触发备份计划「{rule['name']}」-> 任务 #{jid}")
            except Exception as exc:
                self._log(f"[hub115-backup-sched] 触发备份计划「{rule['name']}」失败: {exc}")
                conn_e = connect(cfg.db_path, readonly=False)
                try:
                    # 推迟 5 分钟重试，防报错死循环
                    backup_rule_mark_triggered(conn_e, rid, int(rule.get("last_job_id") or 0), now + 300)
                finally:
                    conn_e.close()


__all__ = ["BackupScheduler"]
