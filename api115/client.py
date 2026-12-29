# -*- coding: utf-8 -*-
"""
115 统一 API 客户端 P115ApiClient（纯 Python 标准库零依赖；默认官方 OpenAPI 优先 + 仅 3 处高倍效接口借道 Cookie，独立直连）。

默认走官方 NativeOpenClient（由账号 Cookie 调 login_another_open 免扫码签发并本地持久化续期）：
  * 路径查 CID / 目录详情：fs_info_open
  * 平铺拉取全部文件（自带 40 位 SHA-1 / 大小 / fid / parent_id / pickcode）：fs_files_open
  * 单目录列举 / 冲突预检 / 执行后复核：fs_files_open
  * 批量移动（50,000/批）：fs_move_open；批量复制：fs_copy_open；文件搜索：fs_search_open
  * 批量删除（200/批）：fs_delete_open
  * 单级建目录：fs_mkdir_open；少量改名(<5)：fs_rename_open
  * 直链获取 & 小文件读取（NFO/302 播放）：download_url_open
仅 3 处效率明显高出 OpenAPI 的操作，自动走 Cookie 高倍效批量接口（P115BatchOps / NativeCookieClient）：
  1) 批量改名（>= 5 个）：fs_rename（1,000/批 vs OpenAPI 1/次）
  2) 全量平铺拉子目录树：download_folders_app（5,000 目录/页 vs OpenAPI 逐层查）
  3) 多级目录创建（深度 >= 2）：fs_makedirs_app（1 次建最多 25 级 vs OpenAPI 1 级/次）
全部调用统一受同一个 P115Gate 严格限速（<= 3 次/秒）。
"""

from __future__ import annotations

import hashlib
import io
import threading
import time
import urllib.request
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from .auth import (
    DEFAULT_OPEN_APP_ID,
    CookieReloginManager,
    default_auth_cookie_path,
    default_cookie_path,
    default_open_token_path,
    extract_open_tokens,
    load_cookie_client,
    load_or_mint_open_client,
    open_token_file_lock,
    parse_cookie_meta,
    save_open_token,
)
from .batch import P115BatchOps
from .errors import (
    BatchError,
    BatchFatalError,
    BudgetExceededError,
    CallAbortedError,
    HttpApiError,
    PartialBatchError,
    RecycleOpenRequiredError,
    RetryableApiError,
)
from .recycle import RB_CHUNK, RB_MAX_LIMIT, parse_rb_list, validate_tids
from .life import (
    IGNORE_BEHAVIOR_TYPES,
    LIFE_COOLDOWN_MIN,
    WEB_COOLDOWN_MIN,
    WEB_OFFSET_CAP,
    LifeFetchResult,
    fetch_life_events,
    normalize_life_event,
)
from .oss import DEFAULT_OSS_ENDPOINT, OssError, OssToken, normalize_oss_endpoint, parse_oss_expiration
from .ratelimit import P115Gate
from .transport import NativeCookieClient, NativeOpenClient, P115URL, download_range_bytes
from .utils import (
    COOKIE_EXPIRED_PAT,
    DIR_EXISTS_PAT,
    OPEN_TOKEN_EXPIRED_PAT,
    RISK_PAT,
    chunked,
    dedupe_ids,
    extract_file_ext,
    is_timeout_error,
    normalize_115_item,
    normalize_115_path,
    parse_int_safe,
    resp_error_text,
    verify_resp_cid,
)

COOKIE_BATCH_RENAME_THRESHOLD = 5
OPEN_MOVE_CHUNK = 50_000
OPEN_DELETE_CHUNK = 200
DEFAULT_FILES_PAGE_SIZE = 1150
DEFAULT_FOLDERS_PAGE_SIZE = 5000


def _business_error(message: str, resp: Mapping[str, Any]) -> BatchError:
    """接口返回业务失败时附带结构化错误码；transport 给非 2xx 的 JSON 响应打了 _http_status，这类不带。"""
    err = BatchError(message)
    if "_http_status" not in resp:
        codes = (resp.get(k) for k in ("errno", "errNo", "code", "statuscode"))
        err.errno = next((str(c) for c in codes if c not in (None, "", 0, "0")), "")
    return err


class P115ApiClient:
    """
    115 统一 API 客户端（所有 115 脚本的推荐入口）：
      - 官方 OpenAPI 优先，仅 3 处高倍效批量接口自动借道 Cookie (P115BatchOps / download_folders_app)；
      - OpenAPI 鉴权不可用时自动无缝退化为 Cookie 通道（cookie_only=True 仅供排障）；
      - 全程严格经由 P115Gate 限速、风控暂停与串行互斥，零外部挂载依赖。

    最简用法：
        from api115 import P115ApiClient
        api = P115ApiClient()                # 默认读取 ~/.config/115_api/cookies-115.txt
        files, anc, cnt = api.list_files_flat("1234567890123456789")
    """

    def __init__(
        self,
        *,
        cookie_path: str | Path = "",
        cookie_str: str = "",
        auth_cookie_path: str | Path | None | bool = None,
        open_token_path: str = "",
        open_app_id: int = DEFAULT_OPEN_APP_ID,
        relogin_app: str = "",
        cookie_only: bool = False,
        gate: Optional[P115Gate] = None,
        retries: int = 3,
        timeout: Optional[float] = None,
        logger: Any = None,
        rapid_path: str = "",  # 已废弃：仅保留以防旧调用方报 TypeError
    ):
        del rapid_path
        self.logger = logger
        self.retries = max(1, int(retries))
        self.timeout: Optional[float] = float(timeout) if (timeout is not None and float(timeout) > 0) else None
        in_memory_cookie = str(cookie_str or "").strip()
        self.cookie_only = bool(cookie_only or in_memory_cookie)
        self.open_app_id = int(open_app_id or DEFAULT_OPEN_APP_ID)

        self._P115Client = NativeCookieClient
        self._P115OpenClient = NativeOpenClient
        self._normalize_attr = None

        self.cookie_path = Path(cookie_path).expanduser() if str(cookie_path or "").strip() else default_cookie_path()
        self.auth_cookie_path: Optional[Path] = None
        if not in_memory_cookie:
            if auth_cookie_path is None:
                detected = default_auth_cookie_path()
                if detected is not None and detected.is_file():
                    try:
                        same_file = detected.resolve() == self.cookie_path.resolve()
                    except OSError:
                        same_file = False
                    if not same_file:
                        self.auth_cookie_path = detected
            elif auth_cookie_path is not False and str(auth_cookie_path).strip():
                cand = Path(str(auth_cookie_path)).expanduser()
                if cand.is_file():
                    self.auth_cookie_path = cand
                else:
                    self._log(f"[p115] 提示：指定的母 Cookie 文件不存在（{cand}），本次不启用自动续登")
        self.open_token_path = default_open_token_path(self.cookie_path, open_token_path)

        self.gate = gate or P115Gate(rate=3.0)
        self.relogin_mgr: Optional[CookieReloginManager] = None
        if self.auth_cookie_path is not None:
            self.relogin_mgr = CookieReloginManager(
                work_cookie_path=self.cookie_path,
                auth_cookie_path=self.auth_cookie_path,
                target_app=relogin_app,
                limiter=self.gate.limiter,
                pause=self.gate.pause,
                fatal_cls=BatchFatalError,
                logger=self._log,
            )

        # 1. 加载工作 Cookie 客户端（注入 gate 控频 + 预算钩子，确保复合操作内部多步 HTTP 也严格受限速与预算约束）
        def _pacing_hook() -> None:
            with self.gate.lock:
                self.gate.check_budget(1)
                self.gate.pause.wait()
                self.gate.limiter.wait()
                self.gate.record_call("cookie", "internal_step", 0, True)

        if in_memory_cookie:
            kw_cc: dict[str, Any] = {"pacing_hook": _pacing_hook}
            if self.timeout is not None:
                kw_cc["timeout"] = self.timeout
            self.cookie_client = NativeCookieClient(in_memory_cookie, **kw_cc)
            self.user_id = parse_cookie_meta(in_memory_cookie)[0] or ""
        else:
            self.cookie_client = load_cookie_client(
                self.cookie_path,
                relogin_mgr=self.relogin_mgr,
                pacing_hook=_pacing_hook,
            )
            if self.timeout is not None:
                self.cookie_client.timeout = self.timeout
            self.user_id = parse_cookie_meta(self.cookie_client.cookies_str)[0] or ""
            if not self.user_id and self.cookie_path.is_file():
                self.user_id = parse_cookie_meta(self.cookie_path.read_text(encoding="utf-8").strip())[0] or ""

        # Cookie 批量接口封装（统一共享 gate 的 limiter/pause/lock/budget/audit，内部重试也精确计费与审计）
        self.batch_ops = P115BatchOps(
            self.cookie_client,
            self.gate.limiter,
            self.gate.pause,
            serial_lock=self.gate.lock,
            relogin_mgr=self.relogin_mgr,
            retries=self.retries,
            risk_pause_seconds=self.gate.risk_pause_seconds,
            logger=self._log,
            budget_fn=self.gate.check_budget,
            audit_fn=self.gate.record_call,
        )

        # 2. 初始化官方 OpenAPI 客户端（默认开启：优先复用/续期本地 token，否则用 Cookie 免扫码自动签发）
        self.open_client: Any = None
        self.open_auth_status = "disabled_cookie_only"
        self._open_init_attempted = False
        self._open_token_updated_at: float = 0.0
        if not self.cookie_only:
            self._open_init_attempted = True
            self.open_client, self.open_auth_status = load_or_mint_open_client(
                self.cookie_client,
                self.open_token_path,
                app_id=self.open_app_id,
                gate=self.gate,
                logger=self._log,
            )
            if self.open_client is not None:
                if self.timeout is not None:
                    self.open_client.timeout = self.timeout
                self._sync_open_token_ts()

        # 目录路径缓存: (parent_cid, norm_rel_path) -> cid
        self.dir_cache: dict[tuple[str, str], str] = {}
        self._oss_tok_lock = threading.Lock()
        self._oss_token: Optional[OssToken] = None

    @property
    def has_open(self) -> bool:
        return self.open_client is not None

    def ensure_open_client(self) -> bool:
        """按需延迟初始化官方 OpenAPI 客户端（同一会话内若初始化失败仅尝试一次，随后平稳降级为 Cookie）。"""
        if self.open_client is not None:
            return True
        if self._open_init_attempted:
            return False
        if not self.cookie_path or not self.cookie_path.is_file():
            return False
        self._open_init_attempted = True
        self.cookie_only = False
        try:
            self.open_client, self.open_auth_status = load_or_mint_open_client(
                self.cookie_client,
                self.open_token_path,
                app_id=self.open_app_id,
                gate=self.gate,
                logger=self._log,
            )
        except BudgetExceededError:
            return False
        if self.open_client is not None:
            if self.timeout is not None:
                self.open_client.timeout = self.timeout
            self._sync_open_token_ts()
        return self.open_client is not None

    def _sync_open_token_ts(self) -> None:
        from .auth import read_open_token_file
        saved = read_open_token_file(self.open_token_path)
        ts = int((saved or {}).get("updated_at") or 0)
        self._open_token_updated_at = float(ts) if ts > 0 else time.time()

    def _log(self, msg: str) -> None:
        if self.logger:
            self.logger(msg)

    def _refresh_open_client_locked(self) -> bool:
        """OpenAPI access_token 过期时，在跨进程 token 锁内先检查磁盘是否已被其他进程续期，否则续期或用 Cookie 重签。"""
        if self.open_client is None:
            return False
        cur_at, cur_rt = extract_open_tokens(self.open_client)
        with open_token_file_lock(self.open_token_path):
            # 若已有其他进程刚刚完成刷新并落盘，且磁盘 token 仍在安全有效期内才直接复用；
            # 若磁盘 token 也已超期（例如隔夜重启前其他进程更新过），则取磁盘最新 refresh_token 立即续期！
            from .auth import OPEN_TOKEN_SAFE_TTL, read_open_token_file
            saved = read_open_token_file(self.open_token_path)
            if saved:
                disk_at = str(saved.get("access_token") or "").strip()
                disk_rt = str(saved.get("refresh_token") or "").strip()
                disk_ts = int(saved.get("updated_at") or 0)
                disk_fresh = bool(disk_ts > 0 and (time.time() - disk_ts) < OPEN_TOKEN_SAFE_TTL)
                if disk_at and disk_at != cur_at and disk_fresh:
                    self.open_client = self._P115OpenClient(disk_at, disk_rt or cur_rt, app_id=self.open_app_id)
                    if self.timeout is not None:
                        self.open_client.timeout = self.timeout
                    self._open_token_updated_at = float(disk_ts)
                    self._log("[p115-open] 检测到磁盘 token 已由其他实例更新，直接复用")
                    return True
                if disk_rt and disk_rt != cur_rt:
                    cur_rt = disk_rt
            if cur_rt:
                fresh_oc = None
                new_at = new_rt = ""
                try:
                    resp = self.gate.call(
                        "open_refresh_token",
                        self._P115OpenClient.login_refresh_token_open,
                        cur_rt,
                        channel="open",
                    )
                    data = (resp or {}).get("data") if isinstance(resp, dict) else None
                    if isinstance(data, dict) and data.get("access_token"):
                        new_at = str(data["access_token"]).strip()
                        new_rt = str(data.get("refresh_token") or cur_rt).strip()
                        fresh_oc = self._P115OpenClient(new_at, new_rt, app_id=self.open_app_id)
                except BudgetExceededError:
                    raise
                except Exception as exc:
                    self._log(f"[p115-open] refresh_token 续期失败，尝试用 Cookie 重签: {exc}")

                # 网络刷新已成功时，写盘独立捕获异常：绝不因落盘失败而丢弃已轮换的新 refresh_token
                if fresh_oc is not None:
                    self.open_client = fresh_oc
                    if self.timeout is not None:
                        self.open_client.timeout = self.timeout
                    self._open_token_updated_at = time.time()
                    try:
                        save_open_token(self.open_token_path, self.open_app_id, new_at, new_rt)
                        self._log("[p115-open] access_token 已自动续期")
                    except OSError as exc:
                        self._log(f"[p115-open] 警告：access_token 已续期（内存中生效），但写盘失败: {exc}")
                    return True

            # 退回用 Cookie 重签
            minted_oc = None
            new_at = new_rt = ""
            try:
                oc = self.gate.call(
                    "login_another_open",
                    self.cookie_client.login_another_open,
                    app_id=self.open_app_id,
                    replace=False,
                    show_warning=False,
                    channel="cookie",
                )
                new_at, new_rt = extract_open_tokens(oc)
                if new_at:
                    minted_oc = oc
            except BudgetExceededError:
                raise
            except Exception as exc:
                self._log(f"[p115-open] 重签 OpenAPI 失败，后续降级为 Cookie 通道: {exc}")

            if minted_oc is not None:
                self.open_client = minted_oc
                if self.timeout is not None:
                    self.open_client.timeout = self.timeout
                self._open_token_updated_at = time.time()
                try:
                    save_open_token(self.open_token_path, self.open_app_id, new_at, new_rt)
                    self._log("[p115-open] 已通过 Cookie 重新签发 OpenAPI token")
                except OSError as exc:
                    self._log(f"[p115-open] 警告：Cookie 重签 OpenAPI 成功（内存中生效），但写盘失败: {exc}")
                return True

        # 明确降级为 Cookie 通道，避免后续调用重复命中已失效的 OpenAPI 客户端
        self.open_client = None
        self.open_auth_status = "degraded_to_cookie"
        return False

    def _call_open(self, api_name: str, fn_getter, *args, idempotent: bool = True, **kwargs) -> dict[str, Any]:
        """受限速、风控暂停/重试与自动 token 续期保护的 OpenAPI 调用（续期不消耗业务重试次数，支持临期主动预刷新）。"""
        from .auth import OPEN_TOKEN_SAFE_TTL

        last_err: Optional[Exception] = None
        refreshed_once = False
        # 隔夜或长驻实例临期主动静默续期，避免次日首次打开网盘必先撞一次 token 过期
        if (
            self.open_client is not None
            and self._open_token_updated_at > 0.0
            and (time.time() - self._open_token_updated_at) >= OPEN_TOKEN_SAFE_TTL
        ):
            refreshed_once = True
            self._refresh_open_client_locked()

        max_attempts = max(1, int(self.retries or 1))
        attempt = 0
        while attempt < max_attempts:
            if self.open_client is None:
                raise BatchError(f"OpenAPI 已降级不可用: {api_name}")
            try:
                fn = fn_getter(self.open_client)
                resp = self.gate.call(api_name, fn, *args, channel="open", **kwargs)
                err_txt = resp_error_text(resp)
                if not err_txt:
                    return resp if isinstance(resp, dict) else {"state": True, "data": resp}
                is_401_resp = isinstance(resp, Mapping) and (resp.get("_http_status") == 401 or str(resp.get("code") or "") == "401")
                if OPEN_TOKEN_EXPIRED_PAT.search(err_txt) or is_401_resp:
                    if not refreshed_once:
                        refreshed_once = True
                        if self._refresh_open_client_locked():
                            # 续期成功不消耗 attempt，立即用新 token 重放当前请求（retries=1 也能一次成功）
                            continue
                    tag = " (HTTP 401)" if is_401_resp else ""
                    raise BatchError(f"OpenAPI {api_name} 失败{tag}: {err_txt}")
                if RISK_PAT.search(err_txt):
                    self.gate.pause.hit(self.gate.risk_pause_seconds)
                    last_err = RuntimeError(f"OpenAPI {api_name} 触发频控: {err_txt}")
                    attempt += 1
                    continue
                raise _business_error(f"OpenAPI {api_name} 失败: {err_txt}", resp)
            except BatchError as exc:
                err_s = str(exc)
                if OPEN_TOKEN_EXPIRED_PAT.search(err_s) or "HTTP 401" in err_s or "code=401" in err_s:
                    if not refreshed_once:
                        refreshed_once = True
                        if self._refresh_open_client_locked():
                            continue
                    raise
                if RISK_PAT.search(err_s):
                    self.gate.pause.hit(self.gate.risk_pause_seconds)
                    last_err = exc
                    attempt += 1
                    continue
                raise
            except (BudgetExceededError, BatchFatalError, FileNotFoundError, IsADirectoryError, TypeError, AttributeError, ValueError):
                raise
            except HttpApiError as exc:
                last_err = exc
                msg = str(exc)
                if exc.status_code == 401 or OPEN_TOKEN_EXPIRED_PAT.search(msg):
                    if not refreshed_once:
                        refreshed_once = True
                        if self._refresh_open_client_locked():
                            continue
                    raise BatchError(f"OpenAPI {api_name} HTTP 异常: {exc}") from exc
                if exc.is_rate_limited or RISK_PAT.search(msg) or (exc.status_code == 403 and exc.non_json):
                    self.gate.pause.hit(self.gate.risk_pause_seconds)
                    attempt += 1
                    if attempt < max_attempts:
                        continue
                    raise BatchError(f"OpenAPI {api_name} 触发风控/限流: {exc}") from exc
                if (exc.is_server_error or exc.non_json) and idempotent and attempt + 1 < max_attempts:
                    time.sleep(min(2.0 * (attempt + 1), 6.0))
                    attempt += 1
                    continue
                raise BatchError(f"OpenAPI {api_name} HTTP 异常: {exc}") from exc
            except Exception as exc:
                msg = str(exc)
                if OPEN_TOKEN_EXPIRED_PAT.search(msg) and not refreshed_once:
                    refreshed_once = True
                    if self._refresh_open_client_locked():
                        continue
                if RISK_PAT.search(msg):
                    self.gate.pause.hit(self.gate.risk_pause_seconds)
                    last_err = exc
                    attempt += 1
                    if attempt < max_attempts:
                        continue
                    raise BatchError(f"OpenAPI {api_name} 触发风控: {exc}") from exc
                # 非幂等写操作：仅发送前明确未送达（ConnectionRefused/BrokenPipe）允许重试，其余一律停止盲目重发
                if not idempotent and not isinstance(exc, (ConnectionRefusedError, BrokenPipeError)):
                    raise BatchError(f"OpenAPI {api_name} 写操作异常，已停止盲目重试: {type(exc).__name__}: {exc}") from exc
                last_err = exc
                attempt += 1
                if attempt < max_attempts:
                    time.sleep(min(2.0 * attempt, 6.0))
        raise BatchError(f"OpenAPI {api_name} 重试耗尽: {last_err}")

    def _call_cookie(self, api_name: str, fn_getter, *args, idempotent: bool = True, **kwargs) -> dict[str, Any]:
        """受限速、风控暂停与双 Cookie 自动续登保护的 Cookie 接口调用（续登不消耗业务重试次数）。"""
        last_err: Optional[Exception] = None
        relogged_once = False
        max_attempts = max(1, int(self.retries or 1))
        attempt = 0
        while attempt < max_attempts:
            seen_gen = self.relogin_mgr.generation if self.relogin_mgr is not None else 0
            try:
                fn = fn_getter(self.cookie_client)
                resp = self.gate.call(api_name, fn, *args, channel="cookie", **kwargs)
                err_txt = resp_error_text(resp)
                if not err_txt:
                    return resp if isinstance(resp, dict) else {"state": True, "data": resp}
                is_401_resp = isinstance(resp, Mapping) and (
                    resp.get("_http_status") == 401 or str(resp.get("code") or "") == "401"
                )
                if COOKIE_EXPIRED_PAT.search(err_txt) or is_401_resp:
                    if self.relogin_mgr is not None and not relogged_once:
                        relogged_once = True
                        new_cli, _ = self.relogin_mgr.relogin(
                            self.cookie_client, seen_generation=seen_gen, reason=err_txt
                        )
                        self.cookie_client = new_cli
                        self.batch_ops.client = new_cli
                        continue
                    if COOKIE_EXPIRED_PAT.search(err_txt):
                        raise BatchFatalError(f"Cookie {api_name} 登录已失效: {err_txt}")
                    raise BatchError(f"Cookie {api_name} 失败 (HTTP 401): {err_txt}")
                if RISK_PAT.search(err_txt):
                    self.gate.pause.hit(self.gate.risk_pause_seconds)
                    last_err = RuntimeError(f"Cookie {api_name} 触发风控: {err_txt}")
                    attempt += 1
                    continue
                raise _business_error(f"Cookie {api_name} 失败: {err_txt}", resp)
            except (BudgetExceededError, BatchFatalError, FileNotFoundError, IsADirectoryError, TypeError, AttributeError, ValueError):
                raise
            except BatchError as exc:
                msg = str(exc)
                is_401_msg = "code=401" in msg or "HTTP 401" in msg
                if COOKIE_EXPIRED_PAT.search(msg) or is_401_msg:
                    if self.relogin_mgr is not None and not relogged_once:
                        relogged_once = True
                        new_cli, _ = self.relogin_mgr.relogin(
                            self.cookie_client, seen_generation=seen_gen, reason=msg
                        )
                        self.cookie_client = new_cli
                        self.batch_ops.client = new_cli
                        continue
                    if COOKIE_EXPIRED_PAT.search(msg):
                        raise BatchFatalError(f"Cookie {api_name} 登录已失效: {msg}") from exc
                    raise
                if RISK_PAT.search(msg):
                    self.gate.pause.hit(self.gate.risk_pause_seconds)
                    last_err = exc
                    attempt += 1
                    if attempt < max_attempts:
                        continue
                    raise BatchError(f"Cookie {api_name} 触发风控/限流: {exc}") from exc
                raise
            except HttpApiError as exc:
                last_err = exc
                msg = str(exc)
                if COOKIE_EXPIRED_PAT.search(msg) or exc.status_code == 401:
                    if self.relogin_mgr is not None and not relogged_once:
                        relogged_once = True
                        new_cli, _ = self.relogin_mgr.relogin(
                            self.cookie_client, seen_generation=seen_gen, reason=msg
                        )
                        self.cookie_client = new_cli
                        self.batch_ops.client = new_cli
                        continue
                    if COOKIE_EXPIRED_PAT.search(msg):
                        raise BatchFatalError(f"Cookie {api_name} 登录已失效: {exc}") from exc
                    raise BatchError(f"Cookie {api_name} HTTP 异常: {exc}") from exc
                if exc.is_rate_limited or RISK_PAT.search(msg) or (exc.status_code == 403 and exc.non_json):
                    self.gate.pause.hit(self.gate.risk_pause_seconds)
                    attempt += 1
                    if attempt < max_attempts:
                        continue
                    raise BatchError(f"Cookie {api_name} 触发风控/限流: {exc}") from exc
                if (exc.is_server_error or exc.non_json) and idempotent and attempt + 1 < max_attempts:
                    time.sleep(min(2.0 * (attempt + 1), 6.0))
                    attempt += 1
                    continue
                raise BatchError(f"Cookie {api_name} HTTP 异常: {exc}") from exc
            except Exception as exc:
                msg = str(exc)
                if COOKIE_EXPIRED_PAT.search(msg):
                    if self.relogin_mgr is not None and not relogged_once:
                        relogged_once = True
                        new_cli, _ = self.relogin_mgr.relogin(
                            self.cookie_client, seen_generation=seen_gen, reason=msg
                        )
                        self.cookie_client = new_cli
                        self.batch_ops.client = new_cli
                        continue
                    raise BatchFatalError(f"Cookie {api_name} 登录已失效: {exc}") from exc
                if RISK_PAT.search(msg):
                    self.gate.pause.hit(self.gate.risk_pause_seconds)
                    last_err = exc
                    attempt += 1
                    if attempt < max_attempts:
                        continue
                    raise BatchError(f"Cookie {api_name} 触发风控: {exc}") from exc
                if not idempotent and not isinstance(exc, (ConnectionRefusedError, BrokenPipeError)):
                    raise BatchError(f"Cookie {api_name} 写操作异常，已停止盲目重试: {type(exc).__name__}: {exc}") from exc
                last_err = exc
                attempt += 1
                if attempt < max_attempts:
                    time.sleep(min(2.0 * attempt, 6.0))
        raise BatchError(f"Cookie {api_name} 重试耗尽: {last_err}")

    def seed_dir_cache(self, base_pid: str, rel_to_cid: Mapping[str, str]) -> None:
        """将已拉取到的 out_index 目录映射预填充进本地 dir_cache 与 batch_ops.dir_cache，使已存在目录 0 次 mkdir。"""
        bp_int = parse_int_safe(base_pid, 0)
        bp_str = str(bp_int)
        for rel, cid in rel_to_cid.items():
            norm_rel = normalize_115_path(rel)
            if not norm_rel or not cid:
                continue
            self.dir_cache[(bp_str, norm_rel)] = str(cid)
            try:
                self.batch_ops.dir_cache[(bp_int, norm_rel)] = int(cid)
            except ValueError:
                pass

    # ---------------------------------------------------------------- 1. 读接口（OpenAPI 优先）

    def resolve_path_to_cid(self, cloud_path: str) -> str:
        """按 115 完整路径查目录 cid（绝不自动创建目录）：优先 OpenAPI fs_info_open，回退逐级列举。"""
        norm_p = normalize_115_path(cloud_path)
        if not norm_p:
            return "0"
        if self.has_open:
            try:
                resp = self._call_open(
                    "fs_info_open",
                    lambda c: c.fs_info_open,
                    {"path": "/" + norm_p},
                )
                data = resp.get("data") or {}
                cid = str(data.get("file_id") or data.get("cid") or data.get("id") or "").strip()
                if cid:
                    return cid
            except BudgetExceededError:
                raise
            except Exception as exc:
                self._log(f"[p115] fs_info_open({norm_p}) 查路径未果，改走逐级定位: {exc}")

        cur_cid = "0"
        for seg in norm_p.split("/"):
            children = self.list_dir_children(cur_cid, dirs_only=True)
            hit = next((it["id"] for it in children if it["is_dir"] and it["name"] == seg), "")
            if not hit:
                raise FileNotFoundError(f"115 路径不存在: /{norm_p}（缺失层级: {seg}）")
            cur_cid = hit
        return cur_cid

    def get_dir_ancestors(self, cid: str) -> list[tuple[str, str]]:
        """获取 cid 对应的完整祖先链 [(cid, name), ...]（不含根目录 0）。"""
        cid_s = str(cid or "0").strip()
        if cid_s == "0":
            return []
        payload = {"cid": cid_s, "limit": 1, "offset": 0, "show_dir": 1, "cur": 1}
        if self.has_open:
            resp = self._call_open("fs_files_open_anc", lambda c: c.fs_files_open, payload)
        else:
            resp = self._call_cookie("fs_files_app_anc", lambda c: c.fs_files_app, payload)
        raw_path = resp.get("path") or []
        out: list[tuple[str, str]] = []
        for node in raw_path:
            if not isinstance(node, Mapping):
                continue
            ncid = str(node.get("cid") or node.get("id") or node.get("file_id") or "").strip()
            nname = str(node.get("name") or node.get("n") or "")
            if ncid and ncid != "0":
                out.append((ncid, nname))
        if not out and self.has_open:
            # 兜底尝试 fs_info_open
            info = self._call_open("fs_info_open", lambda c: c.fs_info_open, {"file_id": cid_s})
            data = info.get("data") or {}
            paths = data.get("paths") or []
            for node in paths:
                if isinstance(node, Mapping):
                    ncid = str(node.get("file_id") or node.get("cid") or "").strip()
                    nname = str(node.get("file_name") or node.get("name") or "")
                    if ncid and ncid != "0":
                        out.append((ncid, nname))
            fn = str(data.get("file_name") or "")
            if fn and (not out or out[-1][0] != cid_s):
                out.append((cid_s, fn))
        return out

    def list_dir_children(
        self,
        cid: str,
        *,
        dirs_only: bool = False,
        page_size: int = DEFAULT_FILES_PAGE_SIZE,
        require_complete: bool = False,
    ) -> list[dict[str, Any]]:
        """列举单个目录的直接子项（cur=1），优先走官方 OpenAPI fs_files_open。"""
        cid_s = str(cid or "0").strip()
        items: list[dict[str, Any]] = []
        offset = 0
        total = 0
        while True:
            payload: dict[str, Any] = {
                "cid": cid_s,
                "limit": page_size,
                "offset": offset,
                "show_dir": 1,
                "cur": 1,
            }
            if dirs_only and not require_complete:
                payload["nf"] = 1
            if self.has_open:
                resp = self._call_open("fs_files_open_cur", lambda c: c.fs_files_open, payload)
            else:
                resp = self._call_cookie("fs_files_app_cur", lambda c: c.fs_files_app, payload)
            if offset == 0:
                verify_resp_cid(resp, cid_s, "list_dir_children")
            batch = resp.get("data") or []
            if not require_complete:
                total = parse_int_safe(resp.get("count"), 0)
            elif offset == 0:
                total = parse_int_safe(resp.get("count"), -1)
            if require_complete and (total < 0 or (total == 0 and batch) or (not batch and offset < total)):
                raise BatchError(f"list_dir_children 列表不完整 (cid={cid_s}, 实得 {offset + len(batch)} / count {total})")
            if not batch:
                break
            for raw in batch:
                it = normalize_115_item(raw, self._normalize_attr)
                if dirs_only and not it["is_dir"]:
                    continue
                if it["id"] and it["name"]:
                    if it["pickcode"] and not self.cookie_client._stable_point:
                        self.cookie_client.seed_stable_point(it["pickcode"])
                    items.append(it)
            offset += len(batch)
            if (total > 0 and offset >= total) or (total == 0 and len(batch) < page_size):
                break
        return items

    def list_dir_page(
        self,
        cid: str,
        *,
        offset: int = 0,
        limit: int = 100,
        order: str = "file_name",
        asc: bool = True,
        folders_first: bool = True,
        dirs_only: bool = False,
        strict_count: bool = False,
        page_cap: int = 200,
    ) -> dict[str, Any]:
        """
        单页按需列举目录直接子项（严格只发 1 次 API 请求，绝不循环翻页，专供大目录前端分页浏览）：
          - 优先走官方 OpenAPI fs_files_open，回退 App Cookie 通道；
          - 自动传 record_open_time=0 避免污染 115「最近打开」；
          - 校验 verify_resp_cid 防止已删目录静默回退到根目录。
        返回 {cid, count, path: [{cid, name}], items, offset, limit}。
        """
        cid_s = str(cid or "0").strip() or "0"
        lim = max(1, min(int(limit or 100), page_cap))
        off = max(0, int(offset or 0))
        eff_order = str(order or "file_name").strip()
        if eff_order not in ("file_name", "file_size", "user_utime", "file_type"):
            eff_order = "file_name"
        payload: dict[str, Any] = {
            "cid": cid_s,
            "limit": lim,
            "offset": off,
            "show_dir": 1,
            "cur": 1,
            "o": eff_order,
            "asc": 1 if asc else 0,
            "fc_mix": 0 if folders_first else 1,
            "record_open_time": 0,
        }
        if dirs_only:
            payload["nf"] = 1
        if self.has_open:
            resp = self._call_open("fs_files_open_page", lambda c: c.fs_files_open, payload)
        else:
            resp = self._call_cookie("fs_files_app_page", lambda c: c.fs_files_app, payload)
        verify_resp_cid(resp, cid_s, "list_dir_page")
        if strict_count and parse_int_safe(resp.get("count"), -1) < 0:
            raise BatchError(f"list_dir_page 响应缺少 count，无法确认列表完整 (cid={cid_s})")

        path_out: list[dict[str, str]] = []
        for node in (resp.get("path") or []):
            if not isinstance(node, Mapping):
                continue
            ncid = str(node.get("cid") or node.get("id") or node.get("file_id") or "").strip()
            nname = str(node.get("name") or node.get("n") or "").strip()
            if ncid and ncid != "0":
                path_out.append({"cid": ncid, "name": nname})

        items: list[dict[str, Any]] = []
        for raw in (resp.get("data") or []):
            if not isinstance(raw, Mapping):
                continue
            it = normalize_115_item(raw, self._normalize_attr)
            if dirs_only and not it["is_dir"]:
                continue
            if it["id"] and it["name"]:
                if it["pickcode"] and not self.cookie_client._stable_point:
                    self.cookie_client.seed_stable_point(it["pickcode"])
                items.append(it)

        total = parse_int_safe(resp.get("count"), len(items))
        return {
            "cid": cid_s,
            "count": total,
            "path": path_out,
            "items": items,
            "offset": off,
            "limit": lim,
        }

    def list_filter_page(
        self,
        cid: str,
        *,
        file_type: int = 0,
        suffix: str = "",
        offset: int = 0,
        limit: int = 200,
        order: str = "file_name",
        asc: bool = True,
        page_cap: int = 200,
        other_category_exts: Optional[frozenset[str]] = None,
    ) -> dict[str, Any]:
        """
        单页按需递归筛选指定非根目录下的全部目标文件（严格 1 次 API 请求，cur=0, show_dir=0, stdir=0）：
          - 优先走官方 OpenAPI fs_files_open，无 OpenAPI 时回退 Cookie fs_files_app；
          - 禁止 cid="0" 全盘递归筛选；
          - 校验 verify_resp_cid 与服务端筛选回显/返回扩展名，防止接口忽略参数返回未筛选结果（违例抛 502）；
          - next_offset 严格按服务端原始返回条数推进。
        """
        cid_s = str(cid or "0").strip() or "0"
        if cid_s == "0":
            raise ValueError("115 根目录不允许全盘递归筛选，请先进入子目录")
        ft = int(file_type or 0)
        sf = str(suffix or "").strip().lower().lstrip(".")
        if bool(ft) == bool(sf):
            raise ValueError("list_filter_page 必须在 file_type (1..7) 与 suffix 中二选一")
        if ft and not (1 <= ft <= 7):
            raise ValueError(f"无效的 115 文件分类编号: {ft}")

        lim = max(1, min(int(limit or 200), page_cap))
        off = max(0, int(offset or 0))
        eff_order = str(order or "file_name").strip()
        if eff_order not in ("file_name", "file_size", "user_utime", "file_type"):
            eff_order = "file_name"

        payload: dict[str, Any] = {
            "cid": cid_s,
            "limit": lim,
            "offset": off,
            "cur": 0,
            "show_dir": 0,
            "stdir": 0,
            "o": eff_order,
            "asc": 1 if asc else 0,
            "record_open_time": 0,
        }
        if ft:
            payload["type"] = ft
        else:
            payload["suffix"] = sf

        if self.has_open:
            resp = self._call_open("fs_files_open_filter", lambda c: c.fs_files_open, payload)
        else:
            resp = self._call_cookie("fs_files_app_filter", lambda c: c.fs_files_app, payload)
        verify_resp_cid(resp, cid_s, "list_filter_page")

        # 防止服务端忽略筛选参数静默返回未筛选列表
        echo_type_present = "type" in resp and resp.get("type") not in (None, "")
        if ft and echo_type_present:
            if parse_int_safe(resp.get("type"), -1) != ft:
                raise HttpApiError(
                    f"115 筛选接口未按请求分类返回结果（期望 type={ft}，实际 {resp.get('type')!r}）",
                    status_code=502,
                )
        if sf and "suffix" in resp and resp.get("suffix") is not None:
            echo_sf = str(resp.get("suffix") or "").strip().lower().lstrip(".")
            if echo_sf != sf:
                raise HttpApiError(
                    f"115 筛选接口未按请求后缀返回结果（期望 suffix={sf!r}，实际 {echo_sf!r}）",
                    status_code=502,
                )

        path_out: list[dict[str, str]] = []
        for node in (resp.get("path") or []):
            if not isinstance(node, Mapping):
                continue
            ncid = str(node.get("cid") or node.get("id") or node.get("file_id") or "").strip()
            nname = str(node.get("name") or node.get("n") or "").strip()
            if ncid and ncid != "0":
                path_out.append({"cid": ncid, "name": nname})

        raw_batch = resp.get("data") or []
        raw_count = len(raw_batch)
        items: list[dict[str, Any]] = []
        for raw in raw_batch:
            if not isinstance(raw, Mapping):
                continue
            it = normalize_115_item(raw, self._normalize_attr)
            if it["is_dir"] or not it["id"] or not it["name"]:
                continue
            if it["pickcode"] and not self.cookie_client._stable_point:
                self.cookie_client.seed_stable_point(it["pickcode"])
            items.append(it)

        if sf:
            for it in items:
                ext_i = extract_file_ext(it["name"]).lstrip(".").lower()
                is_dot_exact = str(it["name"] or "").strip().lower() == f".{sf}"
                if ext_i != sf and not is_dot_exact:
                    raise HttpApiError(
                        f"115 后缀筛选返回了不匹配文件「{it['name']}」（期望 .{sf}），疑似接口忽略参数",
                        status_code=502,
                    )
        elif ft and not echo_type_present and other_category_exts and len(items) >= 2:
            wrong = sum(
                1 for it in items if extract_file_ext(it["name"]).lstrip(".").lower() in other_category_exts
            )
            if wrong * 2 > len(items):
                raise HttpApiError(
                    f"115 分类筛选疑似未生效（{wrong}/{len(items)} 条属于其他分类）",
                    status_code=502,
                )

        total = parse_int_safe(resp.get("count"), len(items))
        next_off = off + raw_count
        has_more = raw_count > 0 and ((next_off < total) if total > 0 else (raw_count >= lim))
        return {
            "cid": cid_s,
            "count": total,
            "raw_count": raw_count,
            "path": path_out,
            "items": items,
            "offset": off,
            "limit": lim,
            "next_offset": next_off,
            "has_more": has_more,
        }

    def list_starred_page(
        self,
        *,
        offset: int = 0,
        limit: int = 1150,
    ) -> dict[str, Any]:
        """
        分页拉取当前 115 账号全部星标文件与文件夹（star=1, cid=0, cur=0, show_dir=1）：
          - 优先走官方 OpenAPI fs_files_open，无 OpenAPI 或 cookie_only 时降级 Cookie fs_files_app；
          - 严格防护：若返回项中出现明确 is_star==0 的条目（说明服务端忽略了 star=1 参数），立刻抛 502 防止把全盘当星标。
        """
        lim = max(1, min(int(limit or 1150), 1150))
        off = max(0, int(offset or 0))
        payload: dict[str, Any] = {
            "cid": 0,
            "star": 1,
            "cur": 0,
            "show_dir": 1,
            "limit": lim,
            "offset": off,
            "record_open_time": 0,
        }
        if self.has_open:
            resp = self._call_open("fs_files_open_starred", lambda c: c.fs_files_open, payload)
        else:
            resp = self._call_cookie("fs_files_app_starred", lambda c: c.fs_files_app, payload)

        raw_batch = resp.get("data") or []
        if not isinstance(raw_batch, list):
            raw_batch = []
        items: list[dict[str, Any]] = []
        for raw in raw_batch:
            if not isinstance(raw, Mapping):
                continue
            it = normalize_115_item(raw, self._normalize_attr)
            if not it.get("id") or not it.get("name"):
                continue
            if "is_star" in it and int(it["is_star"]) == 0:
                raise HttpApiError(
                    "115 星标查询接口返回了未星标条目（疑似忽略 star=1 参数），已中止以防误显全盘文件",
                    status_code=502,
                )
            if it["pickcode"] and getattr(self, "cookie_client", None) is not None and not self.cookie_client._stable_point:
                self.cookie_client.seed_stable_point(it["pickcode"])
            it["is_star"] = 1
            items.append(it)
        raw_count = len(raw_batch)
        total = parse_int_safe(resp.get("count"), off + len(items))
        has_more = raw_count > 0 and ((off + raw_count < total) if total > 0 else (raw_count >= lim))
        return {
            "items": items,
            "total": total,
            "offset": off,
            "limit": lim,
            "raw_count": raw_count,
            "has_more": has_more,
        }

    def set_star(
        self,
        file_ids: Sequence[str],
        *,
        star: bool = True,
        batch_size: int = 1000,
    ) -> dict[str, Any]:
        """
        设置或取消 115 文件/文件夹星标：
          - 1 项且可用 OpenAPI 时走 fs_update_open(file_id, star='1'|'0')；
          - >=2 项或 cookie_only/无 OpenAPI 时走 Cookie /files/star（每批 <=1000，经 _call_cookie 具备自动续登与风控保护）；
          - 命中风控立即停止绝不拆成 N 次单条请求；超时或整批异常返回 uncertain 交由上层拉星标列表对账。
        """
        fids = dedupe_ids(file_ids)
        if not fids:
            return {"channel": "none", "done": [], "uncertain": [], "failed": []}

        star_str = "1" if star else "0"
        if len(fids) == 1 and self.has_open:
            fid = fids[0]
            try:
                self._call_open(
                    "fs_update_open_star",
                    lambda c: c.fs_update_open,
                    {"file_id": fid, "star": star_str},
                )
                return {"channel": "open", "done": [fid], "uncertain": [], "failed": []}
            except (BatchFatalError, BudgetExceededError, CallAbortedError):
                raise
            except RetryableApiError as exc:
                if getattr(exc, "is_rate_limited", False) or RISK_PAT.search(str(exc)):
                    raise
                return {"channel": "open", "done": [], "uncertain": [fid], "failed": []}
            except Exception as exc:
                if RISK_PAT.search(str(exc)):
                    raise
                return {"channel": "open", "done": [], "uncertain": [fid], "failed": []}

        if getattr(self, "cookie_client", None) is None:
            raise BatchFatalError("批量设置星标需要已配置的 115 Cookie（当前仅有 OpenAPI 凭据，请逐项操作或补充 Cookie）")

        step = max(1, min(int(batch_size or 1000), 1000))
        done_ids: list[str] = []
        uncertain_ids: list[str] = []
        for batch in chunked(fids, step):
            try:
                self._call_cookie(
                    "fs_star",
                    lambda c: c.fs_star,
                    batch,
                    star=bool(star),
                )
                done_ids.extend(batch)
            except (BatchFatalError, BudgetExceededError, CallAbortedError) as exc:
                if done_ids:
                    setattr(exc, "star_done", list(done_ids))
                raise
            except RetryableApiError as exc:
                if getattr(exc, "is_rate_limited", False) or RISK_PAT.search(str(exc)):
                    if done_ids:
                        setattr(exc, "star_done", list(done_ids))
                    raise
                uncertain_ids.extend(batch)
            except Exception as exc:
                if RISK_PAT.search(str(exc)):
                    if done_ids:
                        setattr(exc, "star_done", list(done_ids))
                    raise
                uncertain_ids.extend(batch)
        return {"channel": "cookie", "done": done_ids, "uncertain": uncertain_ids, "failed": []}

    export_poll_sec = 10.0
    export_timeout_sec = 1800.0  # 实测 63 万文件约 3 分钟、55 万文件约 13 分钟

    def export_tree(self, cid: str) -> Iterator[str]:
        """走 115 原生导出，逐行产出整棵目录树文本（只有层级和名称，空目录可能缺失），用完删除本次生成的文件。"""
        resp = self._call_cookie("export_dir", lambda c: c.export_dir, str(cid), idempotent=False)
        export_id = (resp.get("data") or {}).get("export_id")
        if not export_id:
            raise BatchError(f"导出目录树未返回任务 ID: {resp}")
        deadline = time.monotonic() + self.export_timeout_sec
        data: Mapping[str, Any] = {}
        try:
            while not data.get("pick_code"):
                if time.monotonic() >= deadline:
                    raise BatchError("导出目录树超时")
                wake = time.monotonic() + self.export_poll_sec
                while True:
                    self._check_abort()
                    if time.monotonic() >= wake:
                        break
                    time.sleep(min(1.0, max(0.0, wake - time.monotonic())))
                data = self._call_cookie("export_dir_status", lambda c: c.export_dir_status, export_id).get("data") or {}
        except Exception:
            self._log(f"[p115] 导出任务 {export_id} 无法中止，完成后根目录可能留下导出的 txt")
            raise
        try:
            url = self._call_cookie("download_url_web", lambda c: c.download_url, data["pick_code"], app="web")["data"]
            yield from self._read_export(url)
        finally:
            try:
                self._call_cookie("export_dir_delete", lambda c: c.fs_delete, data["file_id"], idempotent=False)
            except Exception as exc:
                self._log(f"[p115] 导出文件未删除 (file_id={data.get('file_id')}): {exc}")

    def _check_abort(self) -> None:
        abort = getattr(self.gate.pause, "should_abort", None)
        if abort is not None and abort():
            raise CallAbortedError("已按暂停/终止指令停下")

    def _read_export(self, url: str) -> Iterator[str]:
        req = urllib.request.Request(str(url), headers=dict(getattr(url, "headers", None) or {}))
        with urllib.request.urlopen(req, timeout=60) as resp:  # 大目录几十万行，边下边解析
            for n, line in enumerate(io.TextIOWrapper(resp, encoding="utf-16", newline="\n")):
                if not n % 4096:
                    self._check_abort()
                yield line
            if getattr(resp, "length", None):  # 提前断开时 read 不报错，半截文件名会对错
                raise BatchError("导出文件下载不完整")

    def get_item_info(self, fid: str) -> dict[str, Any]:
        """
        单次请求获取单个文件夹或文件的详细统计信息（总大小、文件数、文件夹数、创建/修改/上次打开时间、路径链）。
        优先走官方 OpenAPI fs_info_open（连 PB 级大目录也瞬时返回），无 OpenAPI 时回退 Cookie category/get。
        """
        fid_s = str(fid or "").strip()
        if not fid_s or fid_s == "0":
            raise ValueError("get_item_info 需要有效的文件或目录 ID")

        if self.has_open:
            resp = self._call_open("fs_info_open", lambda c: c.fs_info_open, {"file_id": fid_s})
            d = resp.get("data") if isinstance(resp.get("data"), Mapping) else {}
            if not d:
                raise FileNotFoundError(f"云端未找到 ID={fid_s} 对应的文件或文件夹")
            fc = str(d.get("file_category") if d.get("file_category") is not None else "0").strip()
            is_dir = fc == "0"
            paths_out: list[dict[str, str]] = []
            for nd in (d.get("paths") or []):
                if not isinstance(nd, Mapping):
                    continue
                ncid = str(nd.get("file_id") or nd.get("cid") or "").strip()
                nname = str(nd.get("file_name") or nd.get("name") or "").strip()
                if ncid and ncid != "0":
                    paths_out.append({"cid": ncid, "name": nname})
            return {
                "id": str(d.get("file_id") or fid_s),
                "name": str(d.get("file_name") or ""),
                "is_dir": is_dir,
                "size": max(0, parse_int_safe(d.get("size_byte"), 0)),
                "size_text": str(d.get("size") or ""),
                "file_count": max(0, parse_int_safe(d.get("count"), 0)),
                "folder_count": max(0, parse_int_safe(d.get("folder_count"), 0)),
                "ctime": max(0, parse_int_safe(d.get("ptime"), 0)),
                "mtime": max(0, parse_int_safe(d.get("utime"), 0)),
                "open_time": max(0, parse_int_safe(d.get("open_time"), 0)),
                "play_long": max(0, parse_int_safe(d.get("play_long"), 0)),
                "pickcode": str(d.get("pick_code") or "").strip(),
                "sha1": str(d.get("sha1") or "").strip().upper(),
                "paths": paths_out,
            }

        resp = self._call_cookie("fs_category_get", lambda c: c.fs_category_get, fid_s)
        paths_out = []
        for nd in (resp.get("paths") or []):
            if not isinstance(nd, Mapping):
                continue
            ncid = str(nd.get("file_id") or nd.get("cid") or "").strip()
            nname = str(nd.get("file_name") or nd.get("name") or "").strip()
            if ncid and ncid != "0":
                paths_out.append({"cid": ncid, "name": nname})
        return {
            "id": str(resp.get("file_id") or fid_s),
            "name": str(resp.get("file_name") or ""),
            "is_dir": str(resp.get("sha1") or "") == "",
            "size": max(0, parse_int_safe(resp.get("size_byte") or resp.get("size"), 0)),
            "size_text": str(resp.get("size") or ""),
            "file_count": max(0, parse_int_safe(resp.get("count"), 0)),
            "folder_count": max(0, parse_int_safe(resp.get("folder_count"), 0)),
            "ctime": max(0, parse_int_safe(resp.get("ptime"), 0)),
            "mtime": max(0, parse_int_safe(resp.get("utime"), 0)),
            "open_time": max(0, parse_int_safe(resp.get("open_time"), 0)),
            "play_long": max(0, parse_int_safe(resp.get("play_long"), 0)),
            "pickcode": str(resp.get("pick_code") or "").strip(),
            "sha1": str(resp.get("sha1") or "").strip().upper(),
            "paths": paths_out,
        }

    def list_files_flat(
        self,
        cid: str,
        *,
        page_size: int = DEFAULT_FILES_PAGE_SIZE,
        type_filter: int = 0,
        page_sleep: float = 0.0,
        should_abort: Optional[Callable[[], bool]] = None,
        max_items: int = 0,
    ) -> tuple[list[dict[str, Any]], list[tuple[str, str]], int]:
        """
        平铺递归拉取 cid 子树下全部文件（show_dir=0, cur=0，默认 1,150 条/页，自带 SHA-1）。
        优先走官方 OpenAPI fs_files_open；支持 page_sleep 温和节流、should_abort 随时中断与 max_items 硬上限。
        返回 (files, root_ancestors, reported_count)。
        """
        cid_s = str(cid or "0").strip()
        files: list[dict[str, Any]] = []
        seen_fids: set[str] = set()
        ancestors: list[tuple[str, str]] = []
        reported_count = 0
        offset = 0
        sleep_s = max(0.0, float(page_sleep or 0.0))
        cap = max(0, int(max_items or 0))

        while True:
            if should_abort is not None and should_abort():
                break
            payload: dict[str, Any] = {
                "cid": cid_s,
                "limit": page_size,
                "offset": offset,
                "show_dir": 0,
                "cur": 0,
            }
            if type_filter and int(type_filter) > 0:
                payload["type"] = int(type_filter)

            if self.has_open:
                resp = self._call_open("fs_files_open_flat", lambda c: c.fs_files_open, payload)
            else:
                resp = self._call_cookie("fs_files_app_flat", lambda c: c.fs_files_app, payload)

            if offset == 0:
                verify_resp_cid(resp, cid_s, "list_files_flat")
                reported_count = parse_int_safe(resp.get("count"), 0)
                for node in (resp.get("path") or []):
                    if isinstance(node, Mapping):
                        ncid = str(node.get("cid") or node.get("id") or node.get("file_id") or "").strip()
                        nname = str(node.get("name") or node.get("n") or "")
                        if ncid and ncid != "0":
                            ancestors.append((ncid, nname))
                if cap > 0 and reported_count > cap:
                    return [], ancestors, reported_count

            batch = resp.get("data") or []
            if not batch:
                break
            for raw in batch:
                it = normalize_115_item(raw, self._normalize_attr)
                if it["is_dir"] or not it["id"]:
                    continue
                if it["id"] not in seen_fids:
                    seen_fids.add(it["id"])
                    if it["pickcode"] and not self.cookie_client._stable_point:
                        self.cookie_client.seed_stable_point(it["pickcode"])
                    files.append(it)
            offset += len(batch)
            if cap > 0 and len(files) > cap:
                break
            if (reported_count > 0 and offset >= reported_count) or (reported_count == 0 and len(batch) < page_size):
                break
            if sleep_s > 0.0:
                time.sleep(sleep_s)

        return files, ancestors, reported_count

    # ---------------------------------------------------------------- 2. 高倍效接口 #1：平铺拉子目录树（Cookie 5,000 目录/页）

    def list_dirs_flat(
        self,
        root_cid: str,
        *,
        page_size: int = DEFAULT_FOLDERS_PAGE_SIZE,
        page_sleep: float = 0.0,
        should_abort: Optional[Callable[[], bool]] = None,
        max_items: int = 0,
    ) -> list[dict[str, Any]]:
        """
        全量平铺拉取 root_cid 下全部子目录（返回 [{id, name, parent_id}, ...]）。
        使用 Cookie 高倍效接口 download_folders_app（单页 5,000 目录）；
        若 root_cid == '0'，先通过 OpenAPI 取根下顶层子目录再逐棵子树调用 download_folders_app。
        """
        cid_s = str(root_cid or "0").strip()
        if cid_s == "0":
            top_dirs = self.list_dir_children("0", dirs_only=True)
            out: list[dict[str, Any]] = [
                {"id": d["id"], "name": d["name"], "parent_id": "0"} for d in top_dirs
            ]
            for d in top_dirs:
                if should_abort is not None and should_abort():
                    break
                out.extend(
                    self.list_dirs_flat(
                        d["id"],
                        page_size=page_size,
                        page_sleep=page_sleep,
                        should_abort=should_abort,
                        max_items=max_items,
                    )
                )
            return out

        pickcode = self.cookie_client.to_pickcode(int(cid_s))
        out_dirs: list[dict[str, Any]] = []
        seen: set[str] = set()
        page = 1
        sleep_s = max(0.0, float(page_sleep or 0.0))
        cap = max(0, int(max_items or 0))
        while True:
            if should_abort is not None and should_abort():
                break
            payload = {"pickcode": pickcode, "page": page, "per_page": page_size}
            resp = self._call_cookie(
                "download_folders_app",
                lambda c: c.download_folders_app,
                payload,
                app="chrome",
            )
            data = resp.get("data") or {}
            lst = data.get("list") if isinstance(data, Mapping) else (data if isinstance(data, list) else [])
            if not lst:
                break
            for raw in lst:
                if not isinstance(raw, Mapping):
                    continue
                did = str(raw.get("fid") or raw.get("cid") or raw.get("id") or "").strip()
                dname = str(raw.get("fn") or raw.get("n") or raw.get("name") or "")
                dpid = str(raw.get("pid") or raw.get("parent_id") or "").strip()
                if did and dname and did not in seen:
                    seen.add(did)
                    d_mt = parse_int_safe(raw.get("te") or raw.get("utime") or raw.get("mtime") or raw.get("t"), 0)
                    d_ct = parse_int_safe(raw.get("tp") or raw.get("ptime") or raw.get("ctime"), 0)
                    rec_d: dict[str, Any] = {"id": did, "name": dname, "parent_id": dpid}
                    if d_mt > 0:
                        rec_d["mtime"] = d_mt
                    if d_ct > 0:
                        rec_d["ctime"] = d_ct
                    out_dirs.append(rec_d)
            if cap > 0 and len(out_dirs) > cap:
                break
            has_next = bool(data.get("has_next_page")) if isinstance(data, Mapping) else False
            page_cnt = parse_int_safe(data.get("page_count"), 0) if isinstance(data, Mapping) else 0
            if page_cnt > 0:
                if page >= page_cnt:
                    break
            elif not has_next and len(lst) < page_size:
                break
            page += 1
            if sleep_s > 0.0:
                time.sleep(sleep_s)
        return out_dirs

    # ---------------------------------------------------------------- 3. 高倍效接口 #2：多级建目录（深度>=2走 Cookie fs_makedirs_app，单级走 OpenAPI）

    def ensure_dir(self, rel_path: str, *, pid: str = "0") -> str:
        """幂等创建相对目录路径并返回叶子 cid；已缓存直接 0 次请求返回。"""
        norm_p = normalize_115_path(rel_path)
        pid_s = str(pid or "0").strip()
        if not norm_p:
            return pid_s
        key = (pid_s, norm_p)
        if key in self.dir_cache:
            return self.dir_cache[key]

        parts = norm_p.split("/")
        # 若前缀目录已在缓存，缩短需创建的相对路径以减少深度
        cur_pid = pid_s
        start_idx = 0
        for idx in range(len(parts), 0, -1):
            pref = "/".join(parts[:idx])
            cached = self.dir_cache.get((pid_s, pref))
            if cached:
                cur_pid = cached
                start_idx = idx
                break

        rem_parts = parts[start_idx:]
        if not rem_parts:
            return cur_pid

        # 单级目录优先走官方 OpenAPI fs_mkdir_open
        if len(rem_parts) == 1 and self.has_open:
            seg = rem_parts[0]
            cid, _created = self._mkdir_single_open(seg, cur_pid)
            self.dir_cache[key] = cid
            return cid

        # 多级目录（深度 >= 2）借道 Cookie 高倍效 fs_makedirs_app（batch_ops 内部已绑定 gate 的预算与审计）
        rem_rel = "/".join(rem_parts)
        with self.gate.lock:
            cid_int = self.batch_ops.ensure_dir(rem_rel, pid=parse_int_safe(cur_pid, 0))
            cid_s = str(cid_int)
        self.dir_cache[key] = cid_s
        return cid_s

    def create_dir(self, name: str, pid: str = "0") -> tuple[str, bool]:
        """确保单级目录存在，返回 (cid, created)；只有 115 明确应答本次新建成功时 created 才为 True。"""
        seg = normalize_115_path(name)
        if seg and "/" not in seg and self.has_open:
            return self._mkdir_single_open(seg, str(pid))
        return self.ensure_dir(name, pid=pid), False

    def mkdir(self, name: str, pid: str = "0", *, exist_ok: bool = False) -> str:
        """
        在指定父目录 pid 下创建单级目录并返回新 cid。
        - exist_ok=False（UI「新建文件夹」默认）：遇同名目录时抛出 FileExistsError，避免静默复用；
        - OpenAPI 可用时优先走 fs_mkdir_open；仅 Cookie 可用时先列目录查重再走 fs_makedirs_app。
        """
        seg = str(name or "").strip()
        if not seg or "/" in seg or "\\" in seg or seg in (".", ".."):
            raise ValueError(f"非法文件夹名称: {name!r}")
        pid_s = str(pid or "0").strip() or "0"

        if self.has_open:
            already_exists_err = False
            try:
                resp = self._call_open(
                    "fs_mkdir_open",
                    lambda c: c.fs_mkdir_open,
                    {"file_name": seg, "pid": pid_s},
                    idempotent=False,
                )
                data = resp.get("data") or {}
                cid = str(data.get("file_id") or data.get("cid") or data.get("id") or "").strip()
                if cid:
                    self.dir_cache[(pid_s, seg)] = cid
                    return cid
            except BudgetExceededError:
                raise
            except Exception as exc:
                if DIR_EXISTS_PAT.search(str(exc)):
                    if not exist_ok:
                        raise FileExistsError(f"同名文件夹已存在: {seg}") from exc
                    already_exists_err = True
                elif not is_timeout_error(exc):
                    raise
            # 仅当 115 明确报已存在且 exist_ok=False 时已在上方抛出；
            # 若是超时或响应缺 cid 后复核目录命中，说明本次创建已在云端成功，直接返回 cid
            for it in self.list_dir_children(pid_s, dirs_only=True):
                if it["is_dir"] and it["name"] == seg:
                    if already_exists_err and not exist_ok:
                        raise FileExistsError(f"同名文件夹已存在: {seg}")
                    self.dir_cache[(pid_s, seg)] = it["id"]
                    return it["id"]
            raise BatchError(f"fs_mkdir_open 创建/查找目录失败: pid={pid_s} name={seg!r}")

        # Cookie-only 模式：exist_ok=False 时先列出目录核验重名
        if not exist_ok:
            for it in self.list_dir_children(pid_s, dirs_only=True):
                if it["is_dir"] and it["name"] == seg:
                    raise FileExistsError(f"同名文件夹已存在: {seg}")
        with self.gate.lock:
            cid_int = self.batch_ops.ensure_dir(seg, pid=parse_int_safe(pid_s, 0))
            cid_s = str(cid_int)
        self.dir_cache[(pid_s, seg)] = cid_s
        return cid_s

    def _mkdir_single_open(self, name: str, pid: str) -> tuple[str, bool]:
        try:
            resp = self._call_open(
                "fs_mkdir_open",
                lambda c: c.fs_mkdir_open,
                {"file_name": name, "pid": str(pid)},
                idempotent=False,
            )
            data = resp.get("data") or {}
            cid = str(data.get("file_id") or data.get("cid") or data.get("id") or "").strip()
            if cid:
                return cid, True
        except BudgetExceededError:
            raise
        except Exception as exc:
            # 目录已存在或写超时（服务端可能已建好）均查一次子目录确认
            if not (DIR_EXISTS_PAT.search(str(exc)) or is_timeout_error(exc)):
                raise
        # 目录已存在或超时后查一次子目录拿现存 cid
        for it in self.list_dir_children(pid, dirs_only=True):
            if it["is_dir"] and it["name"] == name:
                return it["id"], False
        raise BatchError(f"fs_mkdir_open 创建/查找目录失败: pid={pid} name={name!r}")

    # ---------------------------------------------------------------- 4. 高倍效接口 #3：批量改名（>=5走 Cookie 1,000/批，小批量走 OpenAPI）

    def batch_rename(
        self,
        pairs: Iterable[tuple[str, str]],
        *,
        old_names: Optional[Mapping[str, str]] = None,
        allow_ext_change: bool = False,
        on_chunk_done=None,
    ) -> dict[str, Any]:
        """
        安全批量改名（统一扩展名防截断校验 + 串行锁 + 分块实时回调/部分失败保留）：
          - 实际需改名数 >= 5：走 Cookie 高倍效 P115BatchOps.batch_rename（1,000 个/批，比 OpenAPI 快 1,000 倍）；
          - 实际需改名数 < 5：直接走官方 OpenAPI fs_rename_open（1~4 次请求）。
        """
        old_map = {str(k).strip(): str(v) for k, v in (old_names or {}).items()}
        ext_fn = extract_file_ext
        clean_pairs: list[tuple[str, str]] = []
        seen: dict[str, str] = {}
        unchanged = 0
        for raw_fid, raw_name in pairs:
            fid = str(raw_fid).strip()
            new_name = str(raw_name)
            if not fid or not new_name.strip() or "/" in new_name or "\\" in new_name:
                raise ValueError(f"非法改名参数: fid={fid!r} new_name={new_name!r}")
            if fid in old_map:
                old_name = old_map[fid]
                if old_name == new_name:
                    unchanged += 1
                    continue
                if not allow_ext_change:
                    oe = ext_fn(old_name)
                    ne = ext_fn(new_name)
                    if oe and (not ne or oe.lower() != ne.lower()):
                        raise ValueError(f"115 改名必须保留扩展名: fid={fid} {old_name!r} -> {new_name!r}")
            seen[fid] = new_name
        clean_pairs = list(seen.items())
        if not clean_pairs:
            return {"requested": 0, "renamed": 0, "renamed_fids": [], "unchanged": unchanged, "chunks": 0, "channel": "none"}

        # 少量改名优先走官方 OpenAPI
        if self.has_open and len(clean_pairs) < COOKIE_BATCH_RENAME_THRESHOLD:
            renamed_fids: list[str] = []
            with self.gate.lock:
                for fid, new_name in clean_pairs:
                    try:
                        self._call_open(
                            "fs_rename_open",
                            lambda c: c.fs_rename_open,
                            {"file_id": fid, "file_name": new_name},
                            idempotent=True,
                        )
                    except BudgetExceededError:
                        raise
                    except Exception as exc:
                        if renamed_fids:
                            raise PartialBatchError(
                                f"batch_rename(open) 在第 {len(renamed_fids) + 1}/{len(clean_pairs)} 项失败: {exc}",
                                partial_result={
                                    "requested": len(clean_pairs),
                                    "renamed": len(renamed_fids),
                                    "renamed_fids": renamed_fids,
                                    "unchanged": unchanged,
                                    "chunks": len(renamed_fids),
                                    "channel": "open",
                                },
                                cause=exc,
                            ) from exc
                        raise
                    renamed_fids.append(fid)
                    if on_chunk_done is not None:
                        on_chunk_done([(fid, new_name)])
            return {
                "requested": len(clean_pairs),
                "renamed": len(renamed_fids),
                "renamed_fids": renamed_fids,
                "unchanged": unchanged,
                "chunks": len(renamed_fids),
                "channel": "open",
            }

        # 批量改名（>= 5 个）走 Cookie 高倍效 fs_rename（每批 1,000 个，batch_ops 内含 gate 预算与审计）
        with self.gate.lock:
            res = self.batch_ops.batch_rename(
                clean_pairs,
                old_names=old_map or None,
                allow_ext_change=allow_ext_change,
                dry_run=False,
                on_chunk_done=on_chunk_done,
            )
        res["channel"] = "cookie"
        return res

    # ---------------------------------------------------------------- 5. 批量移动与删除（OpenAPI 优先，与 Cookie 同量级）

    def batch_move(
        self,
        fids: Iterable[int | str],
        dst_cid: str,
        *,
        fid_to_name: Optional[Mapping[str, str]] = None,
        known_dst_names: Optional[set[str]] = None,
        check_conflict: bool = True,
        chunk_size: int = OPEN_MOVE_CHUNK,
        on_chunk_done=None,
    ) -> dict[str, Any]:
        """
        串行批量移动至 dst_cid（优先官方 OpenAPI fs_move_open，单批最多 50,000）：
          - check_conflict=True 时：先比对目标目录现有文件名（或对未给名字的项调 fs_move_check_conflict），
            冲突项精准跳过并返回 skipped_conflicts，绝不静默覆盖或制造同目录重名；
          - 支持 on_chunk_done 分块回调；中途失败时抛出 PartialBatchError 保留已移动列表。
        """
        ids = dedupe_ids(fids)
        dst_s = str(dst_cid or "0").strip()
        if not ids:
            return {"dst_cid": dst_s, "requested": 0, "moved_fids": [], "skipped_conflicts": [], "chunks": 0}

        if not self.has_open:
            # 纯 Cookie 降级路径（batch_ops 内含 gate 预算、审计与 PartialBatchError）
            with self.gate.lock:
                res = self.batch_ops.batch_move(
                    ids,
                    dst_cid=parse_int_safe(dst_s, 0),
                    check_conflict=check_conflict,
                    on_conflict="skip",
                    verify_dst=False,
                    chunk_size=chunk_size,
                    dry_run=False,
                    on_chunk_done=on_chunk_done,
                )
            skipped = list(res.get("skipped_conflicts") or [])
            moved = list(res.get("moved_fids") or [fid for fid in ids if fid not in set(skipped)])
            return {
                "dst_cid": dst_s,
                "requested": len(ids),
                "moved_fids": moved,
                "skipped_conflicts": skipped,
                "chunks": int(res.get("chunks", 0)),
            }

        # 官方 OpenAPI 路径：前置目录冲突精确过滤 + fs_move_open
        moved_fids: list[str] = []
        skipped_conflicts: list[str] = []
        chunks = 0
        name_map = {str(k).strip(): str(v) for k, v in (fid_to_name or {}).items() if v}
        with self.gate.lock:
            existing_names: set[str] = set()
            unnamed_conflicts: set[str] = set()
            skip_all_unnamed = False

            if check_conflict:
                has_named = any(fid in name_map for fid in ids)
                unnamed_fids = [fid for fid in ids if fid not in name_map]

                if has_named:
                    if known_dst_names is not None:
                        existing_names = {n.lower() for n in known_dst_names}
                    else:
                        children = self.list_dir_children(dst_s, dirs_only=False)
                        existing_names = {it["name"].lower() for it in children}

                # 未提供 fid_to_name 的项改用 Cookie 原生 fs_move_check_conflict（5,000/批，内含预算与审计）
                if unnamed_fids:
                    chk = self.batch_ops.check_move_conflicts(unnamed_fids, parse_int_safe(dst_s, 0))
                    if chk.get("has_conflict"):
                        c_fids = set(chk.get("conflict_fids") or ())
                        if c_fids:
                            unnamed_conflicts = c_fids
                        else:
                            skip_all_unnamed = True

            to_move_all: list[str] = []
            for fid in ids:
                nm = name_map.get(fid, "")
                if check_conflict:
                    if nm:
                        if nm.lower() in existing_names:
                            skipped_conflicts.append(fid)
                            continue
                        existing_names.add(nm.lower())
                    else:
                        if skip_all_unnamed or fid in unnamed_conflicts:
                            skipped_conflicts.append(fid)
                            continue
                to_move_all.append(fid)

            for part in chunked(to_move_all, min(max(1, int(chunk_size)), OPEN_MOVE_CHUNK)):
                last_mv_exc: Optional[Exception] = None
                for mv_try in range(4):
                    try:
                        self._call_open(
                            "fs_move_open",
                            lambda c: c.fs_move_open,
                            {"file_ids": ",".join(part), "to_cid": dst_s},
                            idempotent=False,
                        )
                        last_mv_exc = None
                        break
                    except BudgetExceededError:
                        raise
                    except Exception as exc:
                        # 115 OpenAPI 移动队列并发互斥码 990019（上一移动尚未执行完成）：短退避重试
                        if ("990019" in str(exc) or "尚未执行完成" in str(exc)) and mv_try < 3:
                            last_mv_exc = exc
                            time.sleep(1.8 * (mv_try + 1))
                            continue
                        if moved_fids or skipped_conflicts:
                            raise PartialBatchError(
                                f"batch_move(open) 第 {chunks + 1} 批失败（前 {len(moved_fids)} 项已移动）: {exc}",
                                partial_result={
                                    "dst_cid": dst_s,
                                    "requested": len(ids),
                                    "moved_fids": moved_fids,
                                    "skipped_conflicts": skipped_conflicts,
                                    "chunks": chunks,
                                },
                                cause=exc,
                            ) from exc
                        raise
                if last_mv_exc is not None:
                    raise last_mv_exc
                moved_fids.extend(part)
                chunks += 1
                if on_chunk_done is not None:
                    on_chunk_done(list(part))

        return {
            "dst_cid": dst_s,
            "requested": len(ids),
            "moved_fids": moved_fids,
            "skipped_conflicts": skipped_conflicts,
            "chunks": chunks,
        }

    def batch_delete(
        self,
        fids: Iterable[int | str],
        *,
        chunk_size: int = OPEN_DELETE_CHUNK,
        on_chunk_done=None,
    ) -> dict[str, Any]:
        """串行批量删除（默认每批 200 防超时），优先走官方 OpenAPI fs_delete_open；支持分块回调与部分失败保留。"""
        ids = dedupe_ids(fids)
        if not ids:
            return {"requested": 0, "deleted": 0, "deleted_fids": [], "chunks": 0}
        step = max(1, min(int(chunk_size), 500))

        if not self.has_open:
            with self.gate.lock:
                return self.batch_ops.batch_delete(ids, chunk_size=step, dry_run=False, on_chunk_done=on_chunk_done)

        deleted_fids: list[str] = []
        chunks = 0
        with self.gate.lock:
            for part in chunked(ids, step):
                last_exc: Optional[Exception] = None
                for del_try in range(4):
                    try:
                        self._call_open(
                            "fs_delete_open",
                            lambda c: c.fs_delete_open,
                            {"file_ids": ",".join(part)},
                            idempotent=False,
                        )
                        last_exc = None
                        break
                    except BudgetExceededError:
                        raise
                    except Exception as exc:
                        # 115 OpenAPI 删除队列并发互斥码 990019（上一删除尚未完成）：短退避重试，避免残留空目录
                        if ("990019" in str(exc) or "尚未执行完成" in str(exc)) and del_try < 3:
                            last_exc = exc
                            time.sleep(1.8 * (del_try + 1))
                            continue
                        if deleted_fids:
                            raise PartialBatchError(
                                f"batch_delete(open) 第 {chunks + 1} 批失败（前 {len(deleted_fids)} 项已删除）: {exc}",
                                partial_result={
                                    "requested": len(ids),
                                    "deleted": len(deleted_fids),
                                    "deleted_fids": deleted_fids,
                                    "chunks": chunks,
                                },
                                cause=exc,
                            ) from exc
                        raise
                if last_exc is not None:
                    raise last_exc
                deleted_fids.extend(part)
                chunks += 1
                if on_chunk_done is not None:
                    on_chunk_done(list(part))
        return {"requested": len(ids), "deleted": len(deleted_fids), "deleted_fids": deleted_fids, "chunks": chunks}

    # ---------------------------------------------------------------- 5.5 回收站（OpenAPI 优先；写操作严格限于 OpenAPI）

    def _ensure_recycle_open(self) -> None:
        if self.has_open:
            return
        if not self.cookie_only and self.ensure_open_client():
            return
        msg = (
            "当前账号已开启纯 Cookie 模式（cookie_only=true），不支持回收站写操作；请关闭 cookie_only 并签发 OpenAPI 后重试"
            if self.cookie_only
            else "当前账号 OpenAPI 未就绪，回收站还原/彻底删除/清空需重新验证账号以签发 OpenAPI 授权"
        )
        raise RecycleOpenRequiredError(msg)

    def recycle_list(self, offset: int = 0, limit: int = 50) -> dict[str, Any]:
        """分页获取 115 回收站列表（OpenAPI 优先，自动降级 Cookie 只读浏览）。"""
        off = max(0, int(offset))
        lim = max(1, min(int(limit), RB_MAX_LIMIT))
        if self.has_open or (not self.cookie_only and self.ensure_open_client()):
            resp = self._call_open(
                "recycle_list_open",
                lambda c: c.recycle_list_open,
                off,
                lim,
                idempotent=True,
            )
            channel = "open"
        else:
            resp = self._call_cookie(
                "recycle_list_web",
                lambda c: c.recycle_list_web,
                off,
                lim,
                idempotent=True,
            )
            channel = "cookie"
        items, total, meta = parse_rb_list(resp, req_offset=off, req_limit=lim)
        return {
            "items": items,
            "total": total,
            "offset": meta["offset"],
            "limit": meta["limit"],
            "channel": channel,
            "rb_pass": bool(meta.get("rb_pass")),
        }

    def _call_recycle_open_retry(self, api_name: str, fn_getter, *args) -> None:
        """执行非幂等回收站 OpenAPI 写操作，仅对 115 异步任务未完成（990019）做短退避重试。"""
        last_exc: Optional[Exception] = None
        for attempt in range(4):
            try:
                self._call_open(api_name, fn_getter, *args, idempotent=False)
                return
            except (BudgetExceededError, ValueError):
                raise
            except Exception as exc:
                if ("990019" in str(exc) or "尚未执行完成" in str(exc)) and attempt < 3:
                    last_exc = exc
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise
        if last_exc is not None:
            raise last_exc

    def recycle_revert(self, tids: Iterable[Any], *, chunk_size: int = RB_CHUNK) -> dict[str, Any]:
        """串行分片还原回收站条目（仅 OpenAPI；空/非法 tid 立即抛 ValueError）。"""
        ids = validate_tids(tids)
        self._ensure_recycle_open()
        step = max(1, min(int(chunk_size), RB_CHUNK))
        done_ids: list[str] = []
        chunks = 0
        with self.gate.lock:
            for part in chunked(ids, step):
                try:
                    self._call_recycle_open_retry("recycle_revert_open", lambda c: c.recycle_revert_open, part)
                except (BudgetExceededError, ValueError):
                    raise
                except Exception as exc:
                    if done_ids:
                        rem = [x for x in ids if x not in set(done_ids)]
                        raise PartialBatchError(
                            f"回收站还原第 {chunks + 1} 批失败（前 {len(done_ids)} 项已还原）: {exc}",
                            partial_result={"requested": len(ids), "done": list(done_ids), "failed": rem, "chunks": chunks},
                            cause=exc,
                        ) from exc
                    raise
                done_ids.extend(part)
                chunks += 1
        return {"requested": len(ids), "reverted": len(done_ids), "done": done_ids, "failed": [], "chunks": chunks}

    def recycle_delete(self, tids: Iterable[Any], *, chunk_size: int = RB_CHUNK) -> dict[str, Any]:
        """串行分片彻底删除指定回收站条目（仅 OpenAPI；空/非法 tid 立即抛 ValueError，绝不静默返回或清空）。"""
        ids = validate_tids(tids)
        self._ensure_recycle_open()
        step = max(1, min(int(chunk_size), RB_CHUNK))
        done_ids: list[str] = []
        chunks = 0
        with self.gate.lock:
            for part in chunked(ids, step):
                try:
                    self._call_recycle_open_retry("recycle_delete_open", lambda c: c.recycle_delete_open, part)
                except (BudgetExceededError, ValueError):
                    raise
                except Exception as exc:
                    if done_ids:
                        rem = [x for x in ids if x not in set(done_ids)]
                        raise PartialBatchError(
                            f"回收站彻底删除第 {chunks + 1} 批失败（前 {len(done_ids)} 项已彻底删除）: {exc}",
                            partial_result={"requested": len(ids), "done": list(done_ids), "failed": rem, "chunks": chunks},
                            cause=exc,
                        ) from exc
                    raise
                done_ids.extend(part)
                chunks += 1
        return {"requested": len(ids), "deleted": len(done_ids), "done": done_ids, "failed": [], "chunks": chunks}

    def recycle_clear(self) -> dict[str, Any]:
        """清空整个 115 回收站（仅 OpenAPI；独立无参方法，与定点删除完全物理隔离）。"""
        self._ensure_recycle_open()
        with self.gate.lock:
            self._call_recycle_open_retry("recycle_clear_open", lambda c: c.recycle_clear_open)
        return {"cleared": True}

    # ---------------------------------------------------------------- 6. 下载直链 / 小文件读取 / 扩展通用能力（直连底座）

    def get_download_url(
        self,
        pickcode: str,
        *,
        user_agent: Optional[str] = None,
        strict: bool = True,
    ) -> P115URL:
        """获取文件下载直链（含 302 所需请求头），优先官方 OpenAPI download_url_open，自动回退 Cookie 端。"""
        pc = str(pickcode or "").strip()
        if not pc:
            raise ValueError("get_download_url 需要非空 pickcode")
        if self.has_open:
            try:
                resp = self._call_open(
                    "download_url_open",
                    lambda c: c.download_url_open,
                    pc,
                    strict=strict,
                    user_agent=user_agent,
                )
            except BatchError:
                if self.has_open:
                    raise
                resp = self._call_cookie(
                    "download_url",
                    lambda c: c.download_url,
                    pc,
                    strict=strict,
                    user_agent=user_agent,
                )
        else:
            resp = self._call_cookie(
                "download_url",
                lambda c: c.download_url,
                pc,
                strict=strict,
                user_agent=user_agent,
            )
        url_obj = resp.get("data") if isinstance(resp, dict) else resp
        if isinstance(url_obj, P115URL):
            return url_obj
        if isinstance(url_obj, Mapping):
            raw_u = url_obj.get("url")
            if isinstance(raw_u, Mapping) and raw_u.get("url"):
                return P115URL(str(raw_u["url"]).strip(), pickcode=pc)
            if isinstance(raw_u, str) and raw_u.strip():
                return P115URL(raw_u.strip(), pickcode=pc)
            for v in url_obj.values():
                if isinstance(v, Mapping) and isinstance(v.get("url"), Mapping) and v["url"].get("url"):
                    return P115URL(str(v["url"]["url"]).strip(), pickcode=pc)
        return P115URL(str(url_obj or "").strip(), pickcode=pc)

    def read_small_file(self, pickcode: str, max_bytes: int = 65536) -> bytes:
        """按需获取直链并 Range GET 读取小文件（如 NFO/字幕），优先官方 OpenAPI download_url_open。"""
        pc = str(pickcode or "").strip()
        if not pc:
            return b""
        url_obj = self.get_download_url(pc, strict=True)
        url_str = str(url_obj or "").strip()
        if not url_str or not url_str.startswith(("http://", "https://")):
            return b""
        headers = {"Range": f"bytes=0-{max(1, int(max_bytes)) - 1}"}
        extra_h = getattr(url_obj, "headers", None)
        if isinstance(extra_h, Mapping):
            for k, v in extra_h.items():
                headers.setdefault(str(k), str(v))
        req = urllib.request.Request(url_str, headers=headers)
        with urllib.request.urlopen(req, timeout=20) as http_resp:
            return http_resp.read(max_bytes)

    def get_user_info(self) -> dict[str, Any]:
        """获取账号空间与会员信息（优先官方 OpenAPI user_info_open）。"""
        if self.has_open:
            return self._call_open("user_info_open", lambda c: c.user_info_open)
        return self._call_cookie("upload_info", lambda c: c.upload_info)

    def get_space_info(self) -> dict[str, Any]:
        """查询网盘总空间与已用空间（字节），兼容 OpenAPI 与纯 Cookie 客户端。"""
        total = 0
        used = 0
        raw: dict[str, Any] = {}
        if self.has_open:
            raw = self._call_open("user_info_open", lambda c: c.user_info_open)
            data = raw.get("data") if isinstance(raw.get("data"), Mapping) else {}
            sp = data.get("rt_space_info") if isinstance(data.get("rt_space_info"), Mapping) else {}
            if isinstance(sp.get("all_total"), Mapping):
                total = parse_int_safe(sp["all_total"].get("size"))
            if isinstance(sp.get("all_use"), Mapping):
                used = parse_int_safe(sp["all_use"].get("size"))
        else:
            raw = self._call_cookie("fs_index_info", lambda c: c.fs_index_info, 0)
            data = raw.get("data") if isinstance(raw.get("data"), Mapping) else {}
            sp = data.get("space_info") if isinstance(data.get("space_info"), Mapping) else {}
            if isinstance(sp.get("all_total"), Mapping):
                total = parse_int_safe(sp["all_total"].get("size"))
            elif "all_total" in sp:
                total = parse_int_safe(sp.get("all_total"))
            if isinstance(sp.get("all_use"), Mapping):
                used = parse_int_safe(sp["all_use"].get("size"))
            elif "all_use" in sp:
                used = parse_int_safe(sp.get("all_use"))
        return {"total": total, "used": used, "remain": max(0, total - used), "raw": raw}

    def download_range(
        self,
        pickcode: str,
        byte_range: str,
        *,
        user_agent: Optional[str] = None,
        timeout: float = 30.0,
    ) -> bytes:
        """获取直链后仅按 Range 读取极小区间字节（专用于 115 秒传 sign_check 二次校验）。"""
        url_obj = self.get_download_url(pickcode, user_agent=user_agent, strict=True)
        url_str = str(url_obj or "").strip()
        if not url_str or not url_str.startswith(("http://", "https://")):
            raise BatchError(f"download_range 未获取到有效直链 (pickcode={pickcode!r})")
        hdrs = dict(getattr(url_obj, "headers", None) or {})
        return download_range_bytes(url_str, byte_range, headers=hdrs, timeout=timeout)

    def find_by_sha1(self, sha1: str) -> Optional[dict[str, Any]]:
        """
        全域按 40 位 SHA-1 实时探测当前 115 账号任意目录是否已存在该文件（GET /files/shasearch，约 50ms）。
        命中返回 {"file_id", "pickcode", "name", "size", "cid", "sha1"}，不存在返回 None。
        """
        resp = self._call_cookie(
            "fs_shasearch",
            lambda c: c.fs_shasearch,
            sha1,
            idempotent=True,
        )
        if isinstance(resp, Mapping) and resp.get("found") and isinstance(resp.get("data"), Mapping):
            return dict(resp["data"])
        return None

    def rapid_upload(
        self,
        *,
        filename: str,
        sha1: str,
        filesize: int,
        pid: int | str = 0,
        read_range_fn=None,
        preid: str = "",
        round_context_fn=None,
        before_send=None,
    ) -> dict[str, Any]:
        """
        经 P115Gate 分两段控频执行 115 4.0 秒传（纯标准库，不做 OSS 上传、不做分享兜底）：
          - 第一段：gate.call 保护下发 initupload#1 后立即释放目标号锁；
          - 若返回 status == 7：完全在目标号 gate.lock 与 round_context_fn 之外调用 read_range_fn(sign_check)
            读取源号/外网云盘校验字节（彻底消除持账号锁跨慢速外部 I/O 导致的阻塞与死锁）；
          - 第二段：gate.call 保护下发 initupload#2；均设 idempotent=False 防止网络异常重发制造重复文件。
        before_send 在限速与风控等待结束、请求发出前调用，抛异常即放弃本次请求。
        """
        ctx_factory = round_context_fn if callable(round_context_fn) else nullcontext

        def _round_fn(c):
            def _send(**kwargs):
                before_send()
                return c.rapid_upload_round(**kwargs)

            return c.rapid_upload_round if before_send is None else _send

        with ctx_factory():
            res = self._call_cookie(
                "rapid_upload_r1",
                _round_fn,
                filename=filename,
                sha1=sha1,
                filesize=int(filesize),
                pid=pid,
                preid=preid,
                idempotent=False,
            )
        if int(res.get("status") or 0) == 7:
            sign_key = str(res.get("sign_key") or "").strip()
            sign_check = str(res.get("sign_check") or "").strip()
            if not sign_key or not sign_check:
                raise BatchError(f"upload_init status=7 但缺少 sign_key/sign_check: {res.get('raw')}")
            if read_range_fn is None:
                raise ValueError(f"文件 >= 1MB 需要二次区间校验 (sign_check={sign_check})，但未提供 read_range_fn")
            val = read_range_fn(sign_check)
            sign_val = val.strip().upper() if isinstance(val, str) else hashlib.sha1(bytes(val)).hexdigest().upper()
            with ctx_factory():
                res = self._call_cookie(
                    "rapid_upload_r2",
                    _round_fn,
                    filename=filename,
                    sha1=sha1,
                    filesize=int(filesize),
                    pid=pid,
                    preid=preid,
                    sign_key=sign_key,
                    sign_val=sign_val,
                    idempotent=False,
                )
        return res

    def upload_init_full(
        self,
        *,
        filename: str,
        sha1: str,
        filesize: int,
        pid: int | str = 0,
        read_range_fn=None,
        preid: str = "",
        round_context_fn=None,
        before_send=None,
    ) -> dict[str, Any]:
        """执行 115 4.0 初始化（status=2 秒传命中；status=1 返回完整 bucket/object/callback 供 OSS 实体分片上传）。"""
        return self.rapid_upload(
            filename=filename,
            sha1=sha1,
            filesize=filesize,
            pid=pid,
            read_range_fn=read_range_fn,
            preid=preid,
            round_context_fn=round_context_fn,
            before_send=before_send,
        )

    def get_upload_token(self, *, force_refresh: bool = False) -> OssToken:
        """
        获取 115 阿里云 OSS STS 临时上传凭据（进程内缓存，到期前 5 分钟自动续期）：
          - 主通道：Cookie uplb.115.com/3.0/gettoken.php；
          - 备用通道：OpenAPI /open/upload/get_token（自带 endpoint）。
        """
        if not force_refresh and self._oss_token is not None and not self._oss_token.is_expiring(300.0):
            return self._oss_token
        with self._oss_tok_lock:
            if not force_refresh and self._oss_token is not None and not self._oss_token.is_expiring(300.0):
                return self._oss_token

            last_err: Optional[Exception] = None
            data: dict[str, Any] = {}

            # 1) Cookie 主通道
            try:
                raw = self._call_cookie("upload_get_token", lambda c: c.upload_get_token, idempotent=True)
                if isinstance(raw, Mapping) and raw.get("AccessKeyId") and raw.get("AccessKeySecret") and raw.get("SecurityToken"):
                    data = dict(raw)
            except Exception as exc:
                last_err = exc

            # 2) OpenAPI 备用通道
            if not data and self.has_open:
                try:
                    resp = self._call_open("upload_get_token_open", lambda c: c.upload_get_token_open, idempotent=True)
                    d = resp.get("data") if isinstance(resp, Mapping) and isinstance(resp.get("data"), Mapping) else {}
                    if d.get("AccessKeyId") and d.get("AccessKeySecret") and d.get("SecurityToken"):
                        data = dict(d)
                except Exception as exc:
                    last_err = exc

            if not data:
                raise OssError(f"获取 115 OSS 上传临时凭据失败: {last_err or '响应缺少 STS 字段'}", status_code=403)

            ep = normalize_oss_endpoint(str(data.get("endpoint") or DEFAULT_OSS_ENDPOINT))
            tok = OssToken(
                access_key_id=str(data["AccessKeyId"]).strip(),
                access_key_secret=str(data["AccessKeySecret"]).strip(),
                security_token=str(data["SecurityToken"]).strip(),
                endpoint=ep,
                expires_at=parse_oss_expiration(str(data.get("Expiration") or "")),
            )
            self._oss_token = tok
            return tok

    def search_page(
        self,
        keyword: str,
        *,
        cid: str = "0",
        limit: int = 100,
        offset: int = 0,
        file_type: int = 0,
    ) -> dict[str, Any]:
        """在指定目录子树内按关键词分页搜索文件（官方 OpenAPI fs_search_open，返回总数与单页条目）。"""
        kw = str(keyword or "").strip()
        cid_s = str(cid or "0").strip() or "0"
        lim = max(1, min(int(limit or 100), 200))
        off = max(0, int(offset or 0))
        if not kw:
            return {"cid": cid_s, "keyword": "", "count": 0, "items": [], "offset": off, "limit": lim}
        payload: dict[str, Any] = {
            "search_value": kw,
            "cid": cid_s,
            "limit": lim,
            "offset": off,
        }
        if file_type and int(file_type) > 0:
            payload["type"] = int(file_type)
        if not self.has_open:
            raise BatchError("云端搜索需要 OpenAPI 可用状态（请先在「账号与缓存」点击验证主账号以签发 OpenAPI）")
        resp = self._call_open("fs_search_open", lambda c: c.fs_search_open, payload)
        items = [
            normalize_115_item(raw, self._normalize_attr)
            for raw in (resp.get("data") or [])
            if isinstance(raw, Mapping)
        ]
        items = [it for it in items if it["id"] and it["name"]]
        total = parse_int_safe(resp.get("count"), len(items))
        return {
            "cid": cid_s,
            "keyword": kw,
            "count": total,
            "items": items,
            "offset": off,
            "limit": lim,
        }

    def search_files(
        self,
        keyword: str,
        *,
        cid: str = "0",
        limit: int = 100,
        offset: int = 0,
        file_type: int = 0,
    ) -> list[dict[str, Any]]:
        """在指定目录子树内按关键词搜索文件（官方 OpenAPI fs_search_open）。"""
        return self.search_page(keyword, cid=cid, limit=limit, offset=offset, file_type=file_type)["items"]

    def batch_copy(
        self,
        fids: Iterable[int | str],
        dst_cid: str,
        *,
        nodupli: int = 1,
        chunk_size: int = OPEN_MOVE_CHUNK,
        on_chunk_done=None,
    ) -> dict[str, Any]:
        """批量复制文件/目录到目标目录（官方 OpenAPI fs_copy_open，默认 nodupli=1 不重复复制）。"""
        ids = dedupe_ids(fids)
        dst_s = str(dst_cid or "0").strip()
        if not ids:
            return {"dst_cid": dst_s, "requested": 0, "copied": 0, "copied_fids": [], "chunks": 0}
        if not self.has_open:
            raise BatchError("batch_copy 需要 OpenAPI 可用状态")
        copied_fids: list[str] = []
        chunks = 0
        with self.gate.lock:
            for part in chunked(ids, min(max(1, int(chunk_size)), OPEN_MOVE_CHUNK)):
                try:
                    self._call_open(
                        "fs_copy_open",
                        lambda c: c.fs_copy_open,
                        {"file_id": ",".join(part), "pid": dst_s, "nodupli": int(nodupli)},
                        idempotent=False,
                    )
                except BudgetExceededError:
                    raise
                except Exception as exc:
                    if copied_fids:
                        raise PartialBatchError(
                            f"batch_copy 第 {chunks + 1} 批失败（前 {len(copied_fids)} 项已复制）: {exc}",
                            partial_result={
                                "dst_cid": dst_s,
                                "requested": len(ids),
                                "copied": len(copied_fids),
                                "copied_fids": copied_fids,
                                "chunks": chunks,
                            },
                            cause=exc,
                        ) from exc
                    raise
                copied_fids.extend(part)
                chunks += 1
                if on_chunk_done is not None:
                    on_chunk_done(list(part))
        return {"dst_cid": dst_s, "requested": len(ids), "copied": len(copied_fids), "copied_fids": copied_fids, "chunks": chunks}

    # ---------------------------------------------------------------- 7. 115 生活事件增量拉取（纯 Cookie 通道）

    def iter_life_events(
        self,
        *,
        from_id: int = 0,
        from_time: int = 0,
        channel: str = "app",
        app: str = "android",
        cooldown: float = LIFE_COOLDOWN_MIN,
        max_pages: int = 20,
        first_limit: int = 64,
        page_limit: int = 1000,
        date: str = "",
        event_type: str = "",
        ignore_types=IGNORE_BEHAVIOR_TYPES,
        sleep=time.sleep,
    ) -> LifeFetchResult:
        """
        拉取 115 生活事件明细（默认按 id 升序输出，翻页冷却在 Gate 锁外执行，不阻塞同机 302 播放）：
          - channel='app' : 主用 proapi/{app}/behavior/detail（cooldown >= 5.0s）；
          - channel='web' : 轻风控 webapi/behavior/detail（cooldown >= 2.0s，offset 上限 10,000）；
          - channel='auto': 优先 app，遇非鉴权/非预算错误时自动回退 web 通道重试一次。
        """
        ch = str(channel or "app").strip().lower()
        if ch not in ("app", "web", "auto"):
            ch = "app"
        eff_app = str(app or "android").strip().lower() or "android"

        def _run_channel(use_ch: str) -> LifeFetchResult:
            if use_ch == "web":
                eff_cd = max(WEB_COOLDOWN_MIN, float(cooldown or 0.0))
                off_cap = WEB_OFFSET_CAP

                def _fetch(off: int, lim: int) -> dict[str, Any]:
                    return self._call_cookie(
                        "life_behavior_detail",
                        lambda c: c.life_behavior_detail,
                        {"type": event_type, "date": date, "limit": lim, "offset": off},
                        idempotent=True,
                    )
            else:
                eff_cd = max(LIFE_COOLDOWN_MIN, float(cooldown or 0.0))
                off_cap = 0

                def _fetch(off: int, lim: int) -> dict[str, Any]:
                    return self._call_cookie(
                        "life_behavior_detail_app",
                        lambda c: c.life_behavior_detail_app,
                        {"type": event_type, "date": date, "limit": lim, "offset": off},
                        app=eff_app,
                        idempotent=True,
                    )

            return fetch_life_events(
                _fetch,
                from_id=from_id,
                from_time=from_time,
                first_limit=first_limit,
                page_limit=page_limit,
                cooldown=eff_cd,
                max_pages=max_pages,
                offset_cap=off_cap,
                ignore_types=ignore_types,
                channel=use_ch,
                sleep=sleep,
            )

        if ch == "auto":
            try:
                return _run_channel("app")
            except (BatchFatalError, BudgetExceededError):
                raise
            except Exception as exc:
                self._log(f"[p115-life] app 通道拉取失败，本次降级为 web 通道: {exc}")
                return _run_channel("web")
        return _run_channel(ch)

    def latest_life_event(self, *, channel: str = "app", app: str = "android") -> tuple[int, int]:
        """单次 limit=1 请求读取最新一条生活事件（含被忽略类型）的 (id, update_time)，用于零成本锚定游标。"""
        ch = str(channel or "app").strip().lower()
        eff_app = str(app or "android").strip().lower() or "android"

        def _fetch_one(use_ch: str) -> dict[str, Any]:
            if use_ch == "web":
                return self._call_cookie(
                    "life_behavior_detail",
                    lambda c: c.life_behavior_detail,
                    {"type": "", "date": "", "limit": 1, "offset": 0},
                    idempotent=True,
                )
            return self._call_cookie(
                "life_behavior_detail_app",
                lambda c: c.life_behavior_detail_app,
                {"type": "", "date": "", "limit": 1, "offset": 0},
                app=eff_app,
                idempotent=True,
            )

        if ch == "auto":
            try:
                resp = _fetch_one("app")
            except (BatchFatalError, BudgetExceededError):
                raise
            except Exception:
                resp = _fetch_one("web")
        else:
            resp = _fetch_one("web" if ch == "web" else "app")

        data = resp.get("data") if isinstance(resp, Mapping) else None
        lst = data.get("list") if isinstance(data, Mapping) else None
        if isinstance(lst, list) and lst:
            ev = normalize_life_event(lst[0])
            if ev is not None:
                return ev.id, ev.update_time
        return 0, int(time.time())

    def ensure_life_recording(self) -> bool:
        """幂等开启 115 生活事件操作记录（locus=1, open_life=1）。"""
        self._call_cookie(
            "life_calendar_setoption",
            lambda c: c.life_calendar_setoption,
            {"locus": 1, "open_life": 1},
            idempotent=True,
        )
        return True
