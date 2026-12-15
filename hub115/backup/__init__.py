# -*- coding: utf-8 -*-
"""GD -> 115 持久化备份计划（秒传优先 + OSS 流式兜底 + 24h 非秒传实体上传配额熔断 + Cron/间隔定时调度）。"""

from __future__ import annotations

from .rules import (
    BackupRuleError,
    abort_job_upload_sessions,
    backup_rule_create,
    backup_rule_delete,
    backup_rule_get,
    backup_rule_has_active_job,
    backup_rule_list,
    backup_rule_mark_triggered,
    backup_rule_record_result,
    backup_rule_toggle,
    backup_rule_update,
    compute_next_run,
    count_open_upload_sessions,
    gc_orphan_upload_sessions,
)
from .scheduler import BackupScheduler

__all__ = [
    "BackupRuleError",
    "compute_next_run",
    "backup_rule_list",
    "backup_rule_get",
    "backup_rule_create",
    "backup_rule_update",
    "backup_rule_toggle",
    "backup_rule_delete",
    "backup_rule_has_active_job",
    "backup_rule_mark_triggered",
    "backup_rule_record_result",
    "count_open_upload_sessions",
    "abort_job_upload_sessions",
    "gc_orphan_upload_sessions",
    "BackupScheduler",
]
