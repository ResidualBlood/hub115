# -*- coding: utf-8 -*-
"""通用多存储持久化备份计划、完整文件筛选、本机安全浏览与全组合传输引擎。"""

from __future__ import annotations

from .endpoints import (
    ENDPOINT_KINDS,
    ENDPOINT_LABELS,
    LocalBrowseError,
    LocalBrowseService,
    extract_job_endpoints,
    extract_rule_endpoints,
    normalize_endpoint,
    validate_endpoint_pair,
)
from .filters import BackupFileFilter, normalize_filter_spec
from .p115_stream import P115DownloadError, P115StreamReader, scan_115_tree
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
    "ENDPOINT_KINDS",
    "ENDPOINT_LABELS",
    "LocalBrowseError",
    "LocalBrowseService",
    "normalize_endpoint",
    "extract_rule_endpoints",
    "extract_job_endpoints",
    "validate_endpoint_pair",
    "normalize_filter_spec",
    "BackupFileFilter",
    "P115DownloadError",
    "P115StreamReader",
    "scan_115_tree",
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
    "abort_job_upload_sessions",
    "gc_orphan_upload_sessions",
    "count_open_upload_sessions",
    "BackupScheduler",
]
