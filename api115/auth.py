# -*- coding: utf-8 -*-
"""
115 鉴权：Cookie 加载与原子写入、双 Cookie 无人值守自动续登、官方 OpenAPI 令牌免扫码签发/持久化/续期。

纯 Python 标准库实现（Python 3.10+，彻底脱离 p115client 与第三方依赖）：
- Cookie 客户端：load_cookie_client(cookie_path) -> NativeCookieClient
- 双 Cookie 续登：CookieReloginManager（母 cookie 调 login_another_app 为工作端重签）
- OpenAPI：load_or_mint_open_client(cookie_client, token_path) -> NativeOpenClient
    1) 本地 token 未过期 -> 0 次请求复用；
    2) 接近过期 -> login_refresh_token_open 无感续期；
    3) 无 token / 续期失败 -> cookie_client.login_another_open(app_id=100195125) 免扫码签发；
  全部在 POSIX 下以 0600 权限原子落盘。
"""

from __future__ import annotations

import http.client
import json
import os
import re
import threading
import time
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

from .errors import (
    COOKIE_UNCONFIRMED,
    BatchFatalError,
    BudgetExceededError,
    CookieUnconfirmedError,
    HttpApiError,
)
from .ratelimit import NoopLimiter, NoopPause
from .transport import NativeCookieClient, NativeOpenClient
from .utils import LOGIN_PAT, RISK_PAT

P115CLIENT_PIN = "native-stdlib"
DEFAULT_OPEN_APP_ID = 100195125
OPEN_TOKEN_SAFE_TTL = 6600  # access_token 有效期约 7200s，提前 10 分钟触发 refresh（避免频繁无效续期）

_XDG_CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
# api115 专属独立凭证目录（彻底脱离其他项目，默认 ~/.config/115_api）
DEFAULT_CRED_DIR = Path(os.environ.get("P115_CRED_DIR") or _XDG_CONFIG / "115_api")
_REPO_ROOT = Path(__file__).resolve().parent.parent


def _env_first(*keys: str) -> str:
    for k in keys:
        v = os.environ.get(k, "").strip()
        if v:
            return v
    return ""


def _pick_local_or_default(filename: str) -> Path:
    """若项目根目录下主动放置了本地凭证文件则优先使用，否则使用独立目录 ~/.config/115_api/。"""
    for cand in (_REPO_ROOT / "credentials" / filename, _REPO_ROOT / filename):
        if cand.is_file():
            return cand
    return DEFAULT_CRED_DIR / filename


def default_cookie_path() -> Path:
    """工作 Cookie 默认路径：$P115_COOKIE > 115_api 项目内本地文件 > ~/.config/115_api/cookies-115.txt"""
    v = _env_first("P115_COOKIE")
    return Path(v).expanduser() if v else _pick_local_or_default("cookies-115.txt")


def default_auth_cookie_path() -> Optional[Path]:
    """母 Cookie 默认路径：$P115_AUTH_COOKIE > 115_api 项目内或 ~/.config/115_api/cookies-115-auth.txt（存在才启用）"""
    v = _env_first("P115_AUTH_COOKIE")
    if v:
        return Path(v).expanduser()
    p = _pick_local_or_default("cookies-115-auth.txt")
    return p if p.is_file() else None


# ---------------------------------------------------------------- 原生底层客户端工厂（零第三方依赖）

def require_p115client() -> tuple[Any, Any, Any]:
    """兼容旧签名：返回纯标准库原生客户端 (NativeCookieClient, NativeOpenClient, None)。"""
    return NativeCookieClient, NativeOpenClient, None


# ---------------------------------------------------------------- Cookie 元信息与原子写入

# 与 p115client.const.SSOENT_TO_APP 对齐，用于从 UID=<uid>_<ssoent>_<ts> 自动识别设备端
SSOENT_TO_APP: dict[str, str] = {
    "S1": "harmony",
    "R2": "alipaymini",
    "R1": "wechatmini",
    "P3": "os_linux",
    "P2": "os_mac",
    "P1": "os_windows",
    "O1": "qipad",
    "N1": "qios",
    "M1": "qandroid",
    "I2": "apple_tv",
    "I1": "tv",
    "H3": "115ipad",
    "H2": "bipad",
    "H1": "ipad",
    "F3": "115android",
    "F2": "bandroid",
    "F1": "android",
    "D3": "115ios",
    "D2": "bios",
    "D1": "ios",
    "A1": "web",
}
APP_TO_SSOENT: dict[str, str] = {v: k for k, v in SSOENT_TO_APP.items()}
APP_TO_SSOENT["desktop"] = "A1"

UID_COOKIE_RE = re.compile(r"(?:^|;\s*)UID=([^;\s]+)", re.I)


def parse_cookie_meta(cookie_str: str) -> tuple[str | None, str | None, str | None]:
    """从 115 cookie 字符串的 UID=<uid>_<ssoent>_<ts> 解析 (user_id, ssoent, app)。"""
    m = UID_COOKIE_RE.search(cookie_str or "")
    if not m:
        return None, None, None
    parts = m.group(1).split("_")
    uid = parts[0] if parts and parts[0].isdigit() else None
    ssoent = parts[1].upper() if len(parts) >= 2 and parts[1] else None
    app = SSOENT_TO_APP.get(ssoent) if ssoent else None
    return uid, ssoent, app


def write_secret_atomic(path: Path, data: bytes) -> None:
    """以 0600 权限原子写入敏感文件（POSIX 下无先写后 chmod 的可读窗口）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def write_cookie_atomic(path: Path, cookie_str: str) -> None:
    write_secret_atomic(Path(path), cookie_str.strip().encode("utf-8"))


def extract_cookie_str(client_obj: Any) -> str:
    """从 P115Client 实例（或 dict/str）提取标准 '; ' 分隔 cookie 字符串。"""
    if isinstance(client_obj, str):
        return client_obj.strip()
    if isinstance(client_obj, Mapping):
        return "; ".join(f"{k}={v}" for k, v in client_obj.items() if v is not None)
    cs = getattr(client_obj, "cookies_str", None)
    if isinstance(cs, str) and cs.strip():
        return cs.strip()
    cookies = getattr(client_obj, "cookies", None)
    if isinstance(cookies, Mapping):
        return "; ".join(f"{k}={v}" for k, v in cookies.items() if v is not None)
    return ""


# ---------------------------------------------------------------- 双 Cookie 自动续登

class CookieReloginManager:
    """115 双 Cookie 无人值守自动重登管理器（基于 p115client.login_another_app）。

    - 母 cookie（auth_cookie_path）：绑定一个闲置设备端（如 qipad / harmony），几乎不发业务请求，极稳；
    - 工作 cookie（work_cookie_path）：绑定另一个设备端（如 wechatmini / os_linux），负责日常业务；
    - 工作 cookie 失效时，用母 cookie 调 login_another_app(app=工作端) 无感签发新工作 cookie，原子回写（0600）。

    安全铁律：
    1. 母 cookie 与目标工作端绝不能是同一个 ssoent 设备端（否则 115 会把母 cookie 挤下线）；
    2. 若两者均含 UID，必须属于同一个 115 账号；
    3. 冷却窗口（默认 60s）内重复失效立即报致命错误，杜绝死循环。
    """

    def __init__(
        self,
        work_cookie_path: Path,
        auth_cookie_path: Path,
        *,
        target_app: str = "",
        client_factory=None,
        limiter=None,
        pause=None,
        fatal_cls: type[Exception] = BatchFatalError,
        cooldown_seconds: float = 60.0,
        clock=time.monotonic,
        logger=None,
    ):
        self.work_cookie_path = Path(work_cookie_path)
        self.auth_cookie_path = Path(auth_cookie_path)
        self.explicit_target_app = (target_app or "").strip().lower()
        self.client_factory = client_factory
        self.limiter = limiter if limiter is not None else NoopLimiter()
        self.pause = pause if pause is not None else NoopPause()
        self.fatal_cls = fatal_cls
        self.cooldown_seconds = float(cooldown_seconds)
        self.clock = clock
        self.logger = logger

        self._lock = threading.Lock()
        self.generation: int = 0
        self._last_relogin_at: float = -1e9
        self.relogin_count: int = 0

    def _log(self, msg: str) -> None:
        if self.logger:
            self.logger(msg)

    def _make_client(self, cookie_str: str):
        if self.client_factory is not None:
            return self.client_factory(cookie_str)

        def _pace() -> None:
            self.pause.wait()
            self.limiter.wait()

        return NativeCookieClient(cookie_str, pacing_hook=_pace)

    def _resolve_and_validate(self, work_cookie_str: str, auth_cookie_str: str) -> tuple[str, str]:
        auth_uid, auth_sso, auth_app = parse_cookie_meta(auth_cookie_str)
        work_uid, work_sso, work_app = parse_cookie_meta(work_cookie_str)

        if auth_uid and work_uid and auth_uid != work_uid:
            raise self.fatal_cls(
                f"母 cookie (uid={auth_uid}) 与工作 cookie (uid={work_uid}) 不属于同一 115 账号，拒绝自动重登"
            )

        target_app = self.explicit_target_app or work_app or ""
        if not target_app:
            raise self.fatal_cls("无法从工作 cookie 自动识别设备端，请显式指定 target_app（如 wechatmini / os_linux）")

        target_sso = APP_TO_SSOENT.get(target_app)
        if (auth_app and target_app == auth_app) or (auth_sso and target_sso and auth_sso == target_sso):
            raise self.fatal_cls(
                f"母 cookie 设备端 ({auth_app or auth_sso}) 与目标工作端 ({target_app}) 相同！"
                f"同端签发会把母 cookie 挤下线，请用不同 app 分别扫码"
            )
        return target_app, (auth_app or auth_sso or "unknown")

    def relogin(self, work_client=None, *, seen_generation: int | None = None, reason: str = "") -> tuple[Any, str]:
        """线程安全地使用母 cookie 为工作端签发新 cookie 并原子写回磁盘，返回 (新 work_client, 新 cookie 字符串)。"""
        with self._lock:
            if seen_generation is not None and self.generation > seen_generation:
                fresh_str = self.work_cookie_path.read_text(encoding="utf-8").strip() if self.work_cookie_path.exists() else ""
                if work_client is not None and fresh_str and hasattr(work_client, "update_cookies"):
                    work_client.update_cookies(fresh_str)
                return work_client, fresh_str

            now = self.clock()
            if self.relogin_count > 0 and (now - self._last_relogin_at) < self.cooldown_seconds:
                raise self.fatal_cls(
                    f"115 自动重登触发过于频繁（距上次仅 {now - self._last_relogin_at:.1f}s < {self.cooldown_seconds:.0f}s），"
                    f"已立即停止以防死循环（原因：{reason}）"
                )

            if not self.auth_cookie_path.exists():
                raise self.fatal_cls(f"找不到母 cookie 文件：{self.auth_cookie_path}")
            auth_cookie_str = self.auth_cookie_path.read_text(encoding="utf-8").strip()
            if not auth_cookie_str:
                raise self.fatal_cls(f"母 cookie 文件为空：{self.auth_cookie_path}")

            work_cookie_str = ""
            if work_client is not None:
                work_cookie_str = extract_cookie_str(work_client)
            if not work_cookie_str and self.work_cookie_path.exists():
                work_cookie_str = self.work_cookie_path.read_text(encoding="utf-8").strip()

            target_app, auth_app_lbl = self._resolve_and_validate(work_cookie_str, auth_cookie_str)
            self._log(f"[relogin] 工作 cookie 失效（{reason or 'login expired'}），正通过母 cookie ({auth_app_lbl}) 自动签发 {target_app}…")

            auth_client = self._make_client(auth_cookie_str)
            if not hasattr(auth_client, "login_another_app"):
                raise self.fatal_cls("当前客户端实例不支持 login_another_app")

            self.pause.wait()
            self.limiter.wait()
            try:
                if work_client is not None:
                    new_client = auth_client.login_another_app(app=target_app, replace=work_client)
                else:
                    new_client = auth_client.login_another_app(app=target_app, replace=False)
            except Exception as e:  # noqa: BLE001
                if login_unconfirmed(e):
                    raise CookieUnconfirmedError(f"{COOKIE_UNCONFIRMED}，未能自动签发 {target_app}：{type(e).__name__}: {e}") from e
                raise self.fatal_cls(f"母 cookie 自动签发 {target_app} 失败（请检查母 cookie 是否过期）：{type(e).__name__}: {e}") from e

            new_cookie_str = extract_cookie_str(new_client)
            if not new_cookie_str:
                raise self.fatal_cls(f"login_another_app(app={target_app}) 未返回有效 cookie")

            try:
                if hasattr(new_client, "verify_cookie_live"):
                    self.pause.wait()
                    self.limiter.wait()
                    new_client.verify_cookie_live()
                else:
                    _ = new_client.user_id, new_client.user_key
            except Exception as e:  # noqa: BLE001
                if login_unconfirmed(e):
                    raise CookieUnconfirmedError(f"{COOKIE_UNCONFIRMED}，新签发的 {target_app} cookie 未完成校验：{type(e).__name__}: {e}") from e
                raise self.fatal_cls(f"新签发的 {target_app} cookie 校验失败：{type(e).__name__}: {e}") from e

            write_cookie_atomic(self.work_cookie_path, new_cookie_str)
            self.generation += 1
            self.relogin_count += 1
            self._last_relogin_at = self.clock()
            self._log(f"[relogin] 自动重登成功，新 {target_app} cookie 已原子保存至 {self.work_cookie_path} (gen={self.generation})")
            return new_client, new_cookie_str


def build_relogin_manager(
    work_cookie: str | Path,
    auth_cookie: str | Path | None,
    relogin_app: str = "",
    *,
    limiter=None,
    pause=None,
    logger=None,
) -> CookieReloginManager | None:
    """母 cookie 路径为空时返回 None（不启用自动续登）。"""
    auth_str = str(auth_cookie or "").strip()
    if not auth_str:
        return None
    return CookieReloginManager(
        work_cookie_path=Path(work_cookie),
        auth_cookie_path=Path(auth_str),
        target_app=relogin_app,
        limiter=limiter,
        pause=pause,
        logger=logger,
    )


# 115 明确拒绝登录的文字；须覆盖 hub115/web/health.py 认作登录失败的说法，否则真失效会漏报
_REJECTED_PAT = re.compile(LOGIN_PAT.pattern + r"|登录已失效|Cookie 可能已失效|(?:HTTP |code=)401\b", re.I)


def login_unconfirmed(exc: Exception) -> bool:
    """异常是否只说明“没问到 115”（断网、SSL、超时、代理、5xx、408、风控、验证页），而非登录被拒。"""
    if isinstance(exc, (OSError, http.client.HTTPException)):
        return True
    msg = str(exc)
    rejected = bool(_REJECTED_PAT.search(msg))  # 优先于验证页、风控字样
    if isinstance(exc, HttpApiError):
        if exc.is_server_error or exc.status_code == 408:
            return True
        if rejected:
            return False
        return exc.is_rate_limited or (exc.non_json and exc.status_code in (200, 403))
    return bool(RISK_PAT.search(msg)) and not rejected


def load_cookie_client(
    cookie_file: str | Path,
    *,
    relogin_mgr: CookieReloginManager | None = None,
    prefetch_user_key: bool = True,
    pacing_hook: Any = None,
) -> NativeCookieClient:
    """加载工作 Cookie 客户端（NativeCookieClient）。Cookie 缺失/为空/失效时，若配了母 cookie 则自动续登。"""
    cookie_file = Path(cookie_file).expanduser()

    if not cookie_file.exists():
        if relogin_mgr is not None:
            client, _ = relogin_mgr.relogin(None, reason=f"工作 cookie 文件不存在: {cookie_file}")
            return client
        raise BatchFatalError(f"找不到 cookie 文件 {cookie_file}，先运行 python -m api115 login 扫码登录")
    cookie_str = cookie_file.read_text(encoding="utf-8").strip()
    if not cookie_str:
        if relogin_mgr is not None:
            client, _ = relogin_mgr.relogin(None, reason=f"工作 cookie 文件为空: {cookie_file}")
            return client
        raise BatchFatalError(f"cookie 文件为空：{cookie_file}")
    client = NativeCookieClient(cookie_str, pacing_hook=pacing_hook)
    if prefetch_user_key:
        try:
            if pacing_hook is not None:
                pacing_hook()
            client.verify_cookie_live()  # 真实联网验活并预取 userid/userkey（绕过旧缓存）
        except Exception as e:  # noqa: BLE001
            if login_unconfirmed(e):  # Cookie 好坏未知：不续登、不多打 115
                raise CookieUnconfirmedError(f"{COOKIE_UNCONFIRMED}：{type(e).__name__}: {e}") from e
            if relogin_mgr is not None:
                client, _ = relogin_mgr.relogin(client, reason=f"启动校验失败: {type(e).__name__}: {e}")
                return client
            raise BatchFatalError(f"115 cookie 无效或已过期，请重新扫码登录：{type(e).__name__}: {e}") from e
    return client


# ---------------------------------------------------------------- 官方 OpenAPI 令牌

def default_open_token_path(cookie_path: str | Path, explicit_path: str = "") -> Path:
    if explicit_path and str(explicit_path).strip():
        return Path(explicit_path).expanduser()
    env_p = _env_first("P115_OPEN_TOKEN")
    if env_p:
        return Path(env_p).expanduser()
    return Path(cookie_path).expanduser().parent / "open-token-115.json"


def read_open_token_file(path: Path) -> Optional[dict[str, Any]]:
    path = Path(path)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and (raw.get("refresh_token") or raw.get("access_token")):
            return raw
    except Exception:
        return None
    return None


def write_open_token_atomic(path: Path, data: dict[str, Any]) -> None:
    write_secret_atomic(Path(path), json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))


def save_open_token(path: Path, app_id: int, access_token: str, refresh_token: str) -> None:
    write_open_token_atomic(
        path,
        {
            "app_id": int(app_id),
            "access_token": access_token,
            "refresh_token": refresh_token,
            "updated_at": int(time.time()),
        },
    )


def extract_open_tokens(open_client: Any) -> tuple[str, str]:
    at = str(getattr(open_client, "access_token", "") or "").strip()
    rt = str(getattr(open_client, "refresh_token", "") or "").strip()
    return at, rt


@contextmanager
def open_token_file_lock(token_path: Path) -> Iterator[None]:
    """跨进程互斥锁（POSIX flock / Windows msvcrt），防止多进程并发刷新 OpenAPI token 互踩作废 refresh_token。"""
    lock_path = Path(token_path).with_suffix(Path(token_path).suffix + ".lock")
    fp = None
    lock_kind = ""
    try:
        import fcntl  # type: ignore[import-not-found]
    except ImportError:
        fcntl = None  # type: ignore[assignment]
    if fcntl is not None:
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fp = open(lock_path, "a+", encoding="utf-8")
            fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
            lock_kind = "fcntl"
        except OSError:
            if fp is not None:
                try:
                    fp.close()
                except Exception:
                    pass
                fp = None
    else:
        try:
            import msvcrt  # type: ignore[import-not-found]
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fp = open(lock_path, "a+b")
            fp.seek(0, os.SEEK_END)
            if fp.tell() == 0:
                fp.write(b" ")
                fp.flush()
            fp.seek(0)
            msvcrt.locking(fp.fileno(), msvcrt.LK_LOCK, 1)
            lock_kind = "msvcrt"
        except Exception:
            if fp is not None:
                try:
                    fp.close()
                except Exception:
                    pass
                fp = None
    try:
        yield
    finally:
        if fp is not None:
            try:
                if lock_kind == "fcntl":
                    import fcntl as _f  # type: ignore[import-not-found]
                    _f.flock(fp.fileno(), _f.LOCK_UN)
                elif lock_kind == "msvcrt":
                    import msvcrt as _m  # type: ignore[import-not-found]
                    fp.seek(0)
                    _m.locking(fp.fileno(), _m.LK_UNLCK, 1)
            except Exception:
                pass
            try:
                fp.close()
            except Exception:
                pass


def load_or_mint_open_client(
    cookie_client: Any,
    open_token_path: Path,
    app_id: int = DEFAULT_OPEN_APP_ID,
    gate: Any = None,
    logger: Any = None,
) -> tuple[Optional[Any], str]:
    """获取可用的 NativeOpenClient，返回 (open_client | None, 状态说明)。失败时返回 None 供调用方降级为 Cookie 通道。"""
    eff_app_id = int(app_id or DEFAULT_OPEN_APP_ID)
    open_token_path = Path(open_token_path)

    def _log(msg: str) -> None:
        if logger:
            logger(msg)

    def _gated(name: str, fn, *args, channel: str = "open", **kwargs):
        if gate is not None:
            return gate.call(name, fn, *args, channel=channel, **kwargs)
        return fn(*args, **kwargs)

    with open_token_file_lock(open_token_path):
        saved = read_open_token_file(open_token_path)
        if saved:
            saved_at = str(saved.get("access_token") or "").strip()
            saved_rt = str(saved.get("refresh_token") or "").strip()
            saved_aid = int(saved.get("app_id") or eff_app_id)
            age = time.time() - float(saved.get("updated_at") or 0.0)

            if saved_at and saved_rt and age < OPEN_TOKEN_SAFE_TTL:
                oc = NativeOpenClient(saved_at, saved_rt, app_id=saved_aid)
                return oc, "reused_cached_open_token"

            if saved_rt:
                refreshed_oc = None
                new_at = new_rt = ""
                try:
                    resp = _gated("open_refresh_token", NativeOpenClient.login_refresh_token_open, saved_rt)
                    data = (resp or {}).get("data") if isinstance(resp, dict) else None
                    if isinstance(data, dict) and data.get("access_token"):
                        new_at = str(data["access_token"]).strip()
                        new_rt = str(data.get("refresh_token") or saved_rt).strip()
                        refreshed_oc = NativeOpenClient(new_at, new_rt, app_id=saved_aid)
                except BudgetExceededError:
                    raise
                except Exception as exc:
                    _log(f"[p115-open] refresh_token 续期失败，尝试用 Cookie 重新签发: {exc}")

                # 写盘异常单独捕获：115 刷新成功后旧 refresh_token 已作废，绝不能因为写盘失败而丢弃新 token
                if refreshed_oc is not None:
                    try:
                        save_open_token(open_token_path, saved_aid, new_at, new_rt)
                        _log(f"[p115-open] 已通过 refresh_token 无感续期并保存 -> {open_token_path}")
                    except OSError as exc:
                        _log(f"[p115-open] 警告：refresh_token 已续期（内存中生效），但写盘失败 ({open_token_path}): {exc}")
                    return refreshed_oc, "refreshed_open_token"

        if cookie_client is None:
            return None, "no_cookie_client_to_authorize_open"

        minted_oc = None
        new_at = new_rt = ""
        try:
            oc = _gated(
                "login_another_open",
                cookie_client.login_another_open,
                app_id=eff_app_id,
                replace=False,
                show_warning=False,
                channel="cookie",
            )
            new_at, new_rt = extract_open_tokens(oc)
            if not new_at:
                return None, "login_another_open_empty_token"
            minted_oc = oc
        except BudgetExceededError:
            raise
        except Exception as exc:
            _log(f"[p115-open] Cookie 自动签发 OpenAPI 失败，将自动降级为 Cookie 通道: {exc}")
            return None, f"mint_failed:{type(exc).__name__}"

        try:
            save_open_token(open_token_path, eff_app_id, new_at, new_rt)
            _log(f"[p115-open] 已通过账号 Cookie 自动签发官方 OpenAPI (app_id={eff_app_id}) -> {open_token_path}")
        except OSError as exc:
            _log(f"[p115-open] 警告：OpenAPI 已签发（内存中生效），但写盘失败 ({open_token_path}): {exc}")
        return minted_oc, "minted_from_cookie"


__all__ = [
    "P115CLIENT_PIN",
    "DEFAULT_OPEN_APP_ID",
    "OPEN_TOKEN_SAFE_TTL",
    "DEFAULT_CRED_DIR",
    "default_cookie_path",
    "default_auth_cookie_path",
    "require_p115client",
    "SSOENT_TO_APP",
    "APP_TO_SSOENT",
    "parse_cookie_meta",
    "write_secret_atomic",
    "write_cookie_atomic",
    "extract_cookie_str",
    "CookieReloginManager",
    "build_relogin_manager",
    "load_cookie_client",
    "default_open_token_path",
    "read_open_token_file",
    "write_open_token_atomic",
    "save_open_token",
    "extract_open_tokens",
    "load_or_mint_open_client",
]
