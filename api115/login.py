# -*- coding: utf-8 -*-
"""
115 扫码登录工具：新开一个登录端，cookie 原子写入本地文件（权限 0600）。

115 每种登录端（app）同一时间只保留一个会话，用已在使用的端扫码会把原端挤下线。
建议：
  - 工作 cookie：wechatmini / os_linux
  - 续登母 cookie：qipad / harmony（专供无人值守自动签发新工作 cookie，绝不与工作端选同一个 app）

用法：
  python -m api115 login                          # 默认工作端 wechatmini -> ~/.config/115_api/cookies-115.txt
  python -m api115 login --auth --app qipad       # 签发续登母 cookie -> ~/.config/115_api/cookies-115-auth.txt
  python -m api115 login --app os_linux --out /path/to/cookies.txt
"""

from __future__ import annotations

import argparse
import os
import sys
import time
import warnings
from pathlib import Path
from typing import Any, Callable, Optional

from .auth import (
    DEFAULT_CRED_DIR,
    default_cookie_path,
    write_cookie_atomic,
)
from .transport import NativeCookieClient

# 支持的扫码登录端（app 名 -> 说明）
APPS: dict[str, str] = {
    "web": "115生活_网页端",
    "desktop": "115浏览器",
    "ios": "115生活_苹果端",
    "115ios": "115_苹果端",
    "android": "115生活_安卓端",
    "115android": "115_安卓端",
    "ipad": "115生活_苹果平板端",
    "115ipad": "115_苹果平板端",
    "tv": "115生活_安卓电视端",
    "apple_tv": "115生活_苹果电视端",
    "qandroid": "115管理_安卓端",
    "qios": "115管理_苹果端",
    "qipad": "115管理_苹果平板端",
    "os_windows": "115生活_Windows端",
    "os_mac": "115生活_macOS端",
    "os_linux": "115生活_Linux端",
    "wechatmini": "115生活_微信小程序端",
    "alipaymini": "115生活_支付宝小程序",
    "harmony": "115_鸿蒙端",
}


def print_qr(text: str) -> None:
    try:
        from qrcode import QRCode  # type: ignore[import-not-found]
    except ImportError:
        return
    qr = QRCode(border=1)
    qr.add_data(text)
    qr.print_ascii(tty=sys.stdout.isatty(), invert=True)


def qrcode_login(
    *,
    app: str = "wechatmini",
    out_path: str | Path | None = None,
    timeout: int = 300,
    logger: Optional[Callable[[str], Any]] = print,
) -> tuple[str, Path]:
    """执行交互式扫码登录并原子写入 Cookie（0600 权限），返回 (user_id, 保存路径)。"""
    warnings.filterwarnings("ignore")
    if app not in APPS:
        raise ValueError(f"不支持的登录端 app={app!r}，可选: {', '.join(sorted(APPS))}")

    target = Path(out_path).expanduser() if out_path else default_cookie_path()

    def _log(msg: str) -> None:
        if logger:
            logger(msg)

    token = NativeCookieClient.login_qrcode_token()["data"]
    uid = token["uid"]
    qr_text = token.get("qrcode") or f"https://115.com/scan/dg-{uid}"
    _log(f"登录端：{app}（{APPS[app]}）")
    _log("用 115 App 扫描下面的二维码并确认登录；终端显示不全时，用浏览器打开这个二维码图片：")
    _log(f"  https://qrcodeapi.115.com/api/1.0/web/1.0/qrcode?uid={uid}\n")
    print_qr(qr_text)

    deadline = time.time() + int(timeout)
    scanned = False
    while time.time() < deadline:
        try:
            st = NativeCookieClient.login_qrcode_scan_status(token)["data"].get("status")
        except Exception:  # noqa: BLE001
            time.sleep(1)
            continue
        if st == 1 and not scanned:
            scanned = True
            _log("已扫码，请在手机上确认…")
        elif st == 2:
            break
        elif st in (-1, -2):
            raise RuntimeError("二维码已过期或已取消，请重新运行")
        time.sleep(1)
    else:
        raise TimeoutError("等待扫码超时")

    resp = NativeCookieClient.login_qrcode_scan_result(uid, app=app)
    cookies = (resp.get("data") or {}).get("cookie")
    if not cookies:
        raise RuntimeError(
            f"登录失败 state={resp.get('state')} errno={resp.get('errno')} error={resp.get('error')}"
        )
    cookie_str = "; ".join(f"{k}={v}" for k, v in cookies.items())
    write_cookie_atomic(target, cookie_str)
    user_id = str(NativeCookieClient(cookie_str).user_id)
    _log(f"登录成功 user_id={user_id}，cookie 已安全保存至 {target} (0600)")
    return user_id, target


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--app", default="", choices=[""] + sorted(APPS),
                    help="绑定的登录端（工作端默认 wechatmini，--auth 母端默认 qipad）")
    ap.add_argument("--auth", action="store_true",
                    help="签发续登母 cookie（默认保存至 cookies-115-auth.txt，默认端 qipad）")
    ap.add_argument("--out", type=Path, default=None, help="cookie 保存路径（留空走默认位置或环境变量）")
    ap.add_argument("--force", action="store_true", help="目标 cookie 文件已存在时跳过覆盖确认")
    ap.add_argument("--timeout", type=int, default=300, help="等待扫码的秒数（默认 300）")
    args = ap.parse_args(argv)

    eff_app = args.app or ("qipad" if args.auth else "wechatmini")
    if args.out is not None:
        eff_out = args.out.expanduser()
    elif args.auth:
        env_auth = os.environ.get("P115_AUTH_COOKIE", "").strip()
        eff_out = Path(env_auth).expanduser() if env_auth else (DEFAULT_CRED_DIR / "cookies-115-auth.txt")
    else:
        eff_out = default_cookie_path()

    if eff_out.is_file() and not args.force:
        if sys.stdin.isatty():
            ans = input(f"目标 Cookie 文件已存在：{eff_out}，确认覆盖？[y/N]: ").strip().lower()
            if ans not in ("y", "yes"):
                print("已取消。")
                return 0
        else:
            print(f"[错误] 目标 Cookie 文件已存在：{eff_out}，非交互模式请加 --force 确认覆盖。", file=sys.stderr)
            return 2

    try:
        qrcode_login(app=eff_app, out_path=eff_out, timeout=args.timeout)
        return 0
    except Exception as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
