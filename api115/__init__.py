# -*- coding: utf-8 -*-
"""
api115 — 通用 115 网盘 Python API 封装总库（100% 纯 Python 标准库，零第三方依赖，零挂载直连）。

架构原则：
  - 零外部依赖：所有 HTTP 传输、PKCE/扫码登录、M115 RSA+XOR 编解码与 pickcode 换算全部由标准库原生实现，Python 3.10+ 直接运行；
  - 默认以官方 OpenAPI (NativeOpenClient) 优先（由账号 Cookie 调 login_another_open 免扫码签发并本地持久化续期）；
  - 仅在 3 处效率高出量级的接口上自动借道 Cookie 批量接口：
      1) 跨目录全局批量改名 fs_rename（1,000/批 vs OpenAPI 1/次）
      2) 全量平铺拉子目录树 download_folders_app（5,000 目录/页）
      3) 多级目录一跳创建 fs_makedirs_app（最多 25 级/次）
  - 所有 API 调用统一经过全局 P115Gate（硬钳制 <= 3.0 次/秒，单线程可重入串行，风控自动暂停，可选预算闸门与 JSONL 审计）。
"""

from __future__ import annotations

from typing import Any, Optional

from .auth import (
    APP_TO_SSOENT,
    DEFAULT_CRED_DIR,
    DEFAULT_OPEN_APP_ID,
    OPEN_TOKEN_SAFE_TTL,
    P115CLIENT_PIN,
    SSOENT_TO_APP,
    CookieReloginManager,
    build_relogin_manager,
    default_auth_cookie_path,
    default_cookie_path,
    default_open_token_path,
    extract_cookie_str,
    extract_open_tokens,
    load_cookie_client,
    load_or_mint_open_client,
    parse_cookie_meta,
    read_open_token_file,
    require_p115client,
    save_open_token,
    write_cookie_atomic,
    write_open_token_atomic,
    write_secret_atomic,
)
from .batch import (
    DEFAULT_CONFLICT_BATCH,
    DEFAULT_DELETE_BATCH,
    DEFAULT_MOVE_BATCH,
    DEFAULT_RENAME_BATCH,
    MAX_MKDIR_DEPTH,
    MAX_MOVE_BATCH,
    MAX_RENAME_BATCH,
    NATIVE_CONFLICT_POLICIES,
    VALID_CONFLICT_ACTIONS,
    P115BatchOps,
)
from .cipher import (
    ecdh_aes_decrypt,
    ecdh_aes_encrypt,
    ecdh_encode_token,
    make_upload_payload,
    rsa_decrypt,
    rsa_encrypt,
)
from .client import (
    COOKIE_BATCH_RENAME_THRESHOLD,
    DEFAULT_FILES_PAGE_SIZE,
    DEFAULT_FOLDERS_PAGE_SIZE,
    OPEN_DELETE_CHUNK,
    OPEN_MOVE_CHUNK,
    P115ApiClient,
)
from .errors import (
    BatchConflictError,
    BatchError,
    BatchFatalError,
    BudgetExceededError,
    CallAbortedError,
    HttpApiError,
    PartialBatchError,
    RecycleOpenRequiredError,
    RetryableApiError,
)
from .recycle import (
    RB_CHUNK,
    RB_MAX_LIMIT,
    RB_OP_MAX,
    TID_JOINED_RE,
    TID_RE,
    normalize_rb_item,
    parse_rb_list,
    validate_tids,
)
from .life import (
    BEHAVIOR_NAME_TO_TYPE,
    BEHAVIOR_TYPE_TO_NAME,
    DELETE_BEHAVIOR_TYPE,
    DIR_ONLY_TYPES,
    IGNORE_BEHAVIOR_TYPES,
    LIFE_COOLDOWN_MIN,
    MOVE_TYPES,
    SUBTREE_TYPES,
    WEB_COOLDOWN_MIN,
    WEB_OFFSET_CAP,
    LifeEvent,
    LifeFetchResult,
    fetch_life_events,
    normalize_life_event,
)
from .oss import (
    DEFAULT_OSS_ENDPOINT,
    MIN_PART_SIZE,
    SIMPLE_PUT_THRESHOLD,
    OssCancelledError,
    OssError,
    OssMultipartClient,
    OssToken,
    compute_part_size,
)
from .pickcode import (
    get_stable_point,
    id_to_pickcode,
    is_valid_pickcode,
    pickcode_to_id,
    to_id,
    to_pickcode,
)
from .planner import (
    CompiledSchedule,
    FileMoveTask,
    ScheduledTask,
    compile_collision_free_schedule,
    make_temp_filename,
    prune_leaf_dirs,
)
from .ratelimit import (
    HARD_MAX_RATE,
    NoopLimiter,
    NoopPause,
    P115AccountLock,
    P115Gate,
    PacedLimiter,
    Pause,
    RateLimiter,
    default_lock_dir,
)
from .transport import (
    NativeCookieClient,
    NativeOpenClient,
    P115URL,
    download_range_bytes,
    fetch_qrcode_image,
)
from .tree import (
    VROOT,
    DirNode,
    P115TreeLoader,
    P115TreeSnapshot,
    build_paths_from_nodes,
    escape_seg,
    make_vpath,
)
from .undo import undo_115_ops_log
from .utils import (
    chunked,
    dedupe_ids,
    extract_dir_cid,
    extract_file_ext,
    load_ids_from_file,
    normalize_115_item,
    normalize_115_path,
    parse_115_target,
    parse_conflict_response,
    parse_int_safe,
    parse_rename_entries,
    resp_error_text,
)

__version__ = "2.0.0"

# 便捷别名（与原生底层类一一对应）
P115Client = NativeCookieClient
P115OpenClient = NativeOpenClient


def create_client(
    *,
    cookie_path: str = "",
    auth_cookie_path: str | None | bool = None,
    open_token_path: str = "",
    open_app_id: int = DEFAULT_OPEN_APP_ID,
    relogin_app: str = "",
    cookie_only: bool = False,
    rate: float = HARD_MAX_RATE,
    interval: float = 0.0,
    gap_mode: str = "start",
    risk_pause_seconds: float = 60.0,
    max_calls: int = 0,
    call_log_path: str = "",
    retries: int = 3,
    timeout: Optional[float] = None,
    shared_rate_key: str = "",
    logger: Any = None,
) -> tuple[P115ApiClient, P115Gate]:
    """一步创建 (P115ApiClient, P115Gate) 便捷工厂（自动读取默认凭证路径与 <=3 次/秒限速）。"""
    eff_shared_key = str(shared_rate_key or "").strip()
    if not eff_shared_key:
        # 自动从 cookie_path 提取 UID 作为跨进程共享限速键，防止 sync/gateway/proxy 三进程叠加突破 <=3/s
        try:
            cp = default_cookie_path() if not str(cookie_path or "").strip() else __import__("pathlib").Path(cookie_path).expanduser()
            if cp.is_file():
                uid_m = parse_cookie_meta(cp.read_text(encoding="utf-8").strip())[0]
                if uid_m:
                    eff_shared_key = f"uid_{uid_m}"
        except Exception:
            pass
    gate = P115Gate(
        rate=rate,
        interval=interval,
        gap_mode=gap_mode,
        risk_pause_seconds=risk_pause_seconds,
        max_calls=max_calls,
        call_log_path=call_log_path,
        shared_rate_key=eff_shared_key,
    )
    api = P115ApiClient(
        cookie_path=cookie_path,
        auth_cookie_path=auth_cookie_path,
        open_token_path=open_token_path,
        open_app_id=open_app_id,
        relogin_app=relogin_app,
        cookie_only=cookie_only,
        gate=gate,
        retries=retries,
        timeout=timeout,
        logger=logger,
    )
    return api, gate


def create_cookie_client(
    cookie_str: str,
    *,
    rate: float = HARD_MAX_RATE,
    risk_pause_seconds: float = 60.0,
    max_calls: int = 0,
    call_log_path: str = "",
    retries: int = 2,
    timeout: Optional[float] = None,
    shared_rate_key: str = "",
    logger: Any = None,
) -> tuple[P115ApiClient, P115Gate]:
    """从内存 Cookie 字符串直接创建 (P115ApiClient, P115Gate)，全程不落明文文件到磁盘。"""
    eff_shared_key = str(shared_rate_key or "").strip()
    if not eff_shared_key:
        uid_m = parse_cookie_meta(str(cookie_str or "").strip())[0]
        if uid_m:
            eff_shared_key = f"uid_{uid_m}"
    gate = P115Gate(
        rate=rate,
        risk_pause_seconds=risk_pause_seconds,
        max_calls=max_calls,
        call_log_path=call_log_path,
        shared_rate_key=eff_shared_key,
    )
    api = P115ApiClient(
        cookie_str=cookie_str,
        cookie_only=True,
        gate=gate,
        retries=retries,
        timeout=timeout,
        logger=logger,
    )
    return api, gate


__all__ = [
    "__version__",
    "create_client",
    "create_cookie_client",
    # client & batch & native transport
    "P115ApiClient",
    "P115BatchOps",
    "NativeCookieClient",
    "NativeOpenClient",
    "P115Client",
    "P115OpenClient",
    "P115URL",
    "download_range_bytes",
    "fetch_qrcode_image",
    # cipher & pickcode
    "rsa_encrypt",
    "rsa_decrypt",
    "ecdh_aes_encrypt",
    "ecdh_aes_decrypt",
    "ecdh_encode_token",
    "make_upload_payload",
    "get_stable_point",
    "is_valid_pickcode",
    "pickcode_to_id",
    "id_to_pickcode",
    "to_id",
    "to_pickcode",
    "COOKIE_BATCH_RENAME_THRESHOLD",
    "DEFAULT_FILES_PAGE_SIZE",
    "DEFAULT_FOLDERS_PAGE_SIZE",
    "OPEN_MOVE_CHUNK",
    "OPEN_DELETE_CHUNK",
    "MAX_MKDIR_DEPTH",
    "MAX_MOVE_BATCH",
    "DEFAULT_MOVE_BATCH",
    "DEFAULT_CONFLICT_BATCH",
    "DEFAULT_RENAME_BATCH",
    "MAX_RENAME_BATCH",
    "DEFAULT_DELETE_BATCH",
    "VALID_CONFLICT_ACTIONS",
    "NATIVE_CONFLICT_POLICIES",
    # ratelimit & lock
    "HARD_MAX_RATE",
    "P115Gate",
    "P115AccountLock",
    "RateLimiter",
    "PacedLimiter",
    "Pause",
    "NoopLimiter",
    "NoopPause",
    "default_lock_dir",
    # auth
    "P115CLIENT_PIN",
    "DEFAULT_OPEN_APP_ID",
    "OPEN_TOKEN_SAFE_TTL",
    "DEFAULT_CRED_DIR",
    "SSOENT_TO_APP",
    "APP_TO_SSOENT",
    "default_cookie_path",
    "default_auth_cookie_path",
    "default_open_token_path",
    "require_p115client",
    "parse_cookie_meta",
    "write_secret_atomic",
    "write_cookie_atomic",
    "extract_cookie_str",
    "CookieReloginManager",
    "build_relogin_manager",
    "load_cookie_client",
    "read_open_token_file",
    "write_open_token_atomic",
    "save_open_token",
    "extract_open_tokens",
    "load_or_mint_open_client",
    # tree & snapshot
    "VROOT",
    "DirNode",
    "P115TreeSnapshot",
    "P115TreeLoader",
    "build_paths_from_nodes",
    "escape_seg",
    "make_vpath",
    # planner & undo
    "FileMoveTask",
    "ScheduledTask",
    "CompiledSchedule",
    "compile_collision_free_schedule",
    "make_temp_filename",
    "prune_leaf_dirs",
    "undo_115_ops_log",
    # errors
    "BatchError",
    "BatchFatalError",
    "BatchConflictError",
    "PartialBatchError",
    "RetryableApiError",
    "HttpApiError",
    "BudgetExceededError",
    "CallAbortedError",
    "RecycleOpenRequiredError",
    # recycle bin
    "RB_MAX_LIMIT",
    "RB_CHUNK",
    "RB_OP_MAX",
    "TID_RE",
    "TID_JOINED_RE",
    "validate_tids",
    "normalize_rb_item",
    "parse_rb_list",
    # life events
    "BEHAVIOR_TYPE_TO_NAME",
    "BEHAVIOR_NAME_TO_TYPE",
    "IGNORE_BEHAVIOR_TYPES",
    "DIR_ONLY_TYPES",
    "SUBTREE_TYPES",
    "MOVE_TYPES",
    "DELETE_BEHAVIOR_TYPE",
    "LIFE_COOLDOWN_MIN",
    "WEB_COOLDOWN_MIN",
    "WEB_OFFSET_CAP",
    "LifeEvent",
    "LifeFetchResult",
    "normalize_life_event",
    "fetch_life_events",
    # utils
    "normalize_115_path",
    "dedupe_ids",
    "chunked",
    "parse_int_safe",
    "extract_file_ext",
    "extract_dir_cid",
    "resp_error_text",
    "parse_conflict_response",
    "normalize_115_item",
    "load_ids_from_file",
    "parse_rename_entries",
    "parse_115_target",
]
