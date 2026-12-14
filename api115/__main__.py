# -*- coding: utf-8 -*-
"""
api115 内置命令行工具（python -m api115 <子命令>）。

子命令：
  login   扫码登录获取工作 Cookie / 续登母 Cookie
  whoami  只读核验工作 Cookie、母 Cookie 与本地 OpenAPI 令牌状态（加 --mint-open 可顺带签发/续期）
  ls      列举指定 115 目录直接子项（支持 CID / 115 网页链接 / 115:///路径 / /路径）
  tree    平铺导出整棵 115 目录树，可选保存为 .json.gz 快照
  mkdir   幂等创建多级 115 目录并打印叶子 CID
  undo    根据 ops_115_<run_id>.jsonl 逆向无损回滚
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Optional

from . import __version__, create_client
from .auth import (
    DEFAULT_OPEN_APP_ID,
    OPEN_TOKEN_SAFE_TTL,
    default_auth_cookie_path,
    default_cookie_path,
    default_open_token_path,
    parse_cookie_meta,
    read_open_token_file,
)
from .life import IGNORE_BEHAVIOR_TYPES
from .login import main as login_main
from .ratelimit import HARD_MAX_RATE, P115AccountLock
from .tree import P115TreeLoader
from .undo import undo_115_ops_log
from .utils import parse_115_target


def _add_conn_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--cookie", default="", help="工作 Cookie 路径（默认读取 $P115_COOKIE 或 ~/.config/115_api/cookies-115.txt）")
    p.add_argument("--auth-cookie", default=None, help="可选：续登母 Cookie 路径（传空串 '' 可显式禁用续登）")
    p.add_argument("--open-token", default="", help="可选：OpenAPI 持久化 token 路径")
    p.add_argument("--open-app-id", type=int, default=DEFAULT_OPEN_APP_ID, help=f"OpenAPI app_id（默认 {DEFAULT_OPEN_APP_ID}）")
    p.add_argument("--rate", type=float, default=HARD_MAX_RATE, help=f"全局限速次/秒（硬上限 {HARD_MAX_RATE}）")
    p.add_argument("--cookie-only", action="store_true", help="排障用：禁用 OpenAPI，仅走 Cookie 通道")
    p.add_argument("--call-log", default="", help="可选：API 调用审计 JSONL 日志路径")
    p.add_argument("--no-lock", action="store_true", help="跳过同账号进程锁（并发只读排障时使用）")


def _resolve_target_cid(api, raw_target: str) -> str:
    s = str(raw_target or "").strip()
    if s.startswith("/"):
        return api.resolve_path_to_cid(s)
    cid, cpath = parse_115_target(s, min_cid_digits=1, allow_slash_path=True)
    if cid:
        return cid
    if cpath:
        return api.resolve_path_to_cid(cpath)
    return api.resolve_path_to_cid("/" + s.lstrip("/"))


def _fmt_size(n: int) -> str:
    v = float(max(0, int(n)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if v < 1024.0 or unit == "TB":
            return f"{v:.1f}{unit}" if unit != "B" else f"{int(v)}B"
        v /= 1024.0
    return f"{n}B"


def _peek_cookie_uid(cookie_arg: str) -> str:
    p = Path(cookie_arg).expanduser() if cookie_arg else default_cookie_path()
    if p.is_file():
        uid, _, _ = parse_cookie_meta(p.read_text(encoding="utf-8").strip())
        if uid:
            return uid
    return "default"


def _cmd_whoami(args) -> int:
    # 默认纯只读检查（不产生签发/续登写副作用）；显式传 --mint-open 才连网签发或续期 OpenAPI token
    if not args.mint_open:
        cpath = Path(args.cookie).expanduser() if args.cookie else default_cookie_path()
        if args.auth_cookie is None:
            apath = default_auth_cookie_path()
        elif str(args.auth_cookie).strip():
            apath = Path(args.auth_cookie).expanduser()
        else:
            apath = None
        tpath = default_open_token_path(cpath, args.open_token)
        uid, sso, app = (None, None, None)
        if cpath.is_file():
            uid, sso, app = parse_cookie_meta(cpath.read_text(encoding="utf-8").strip())
        auid, asso, aapp = (None, None, None)
        if apath and apath.is_file():
            auid, asso, aapp = parse_cookie_meta(apath.read_text(encoding="utf-8").strip())
        tok = read_open_token_file(tpath)
        tok_age = int(time.time() - float(tok.get("updated_at") or 0)) if tok else None
        info = {
            "version": __version__,
            "mode": "offline_inspect (加 --mint-open 可联网校验并签发/续期 OpenAPI)",
            "cookie_path": str(cpath),
            "cookie_exists": cpath.is_file(),
            "user_id": uid,
            "cookie_app": app or sso,
            "auth_cookie_path": str(apath) if apath else None,
            "auth_cookie_exists": bool(apath and apath.is_file()),
            "auth_cookie_app": aapp or asso,
            "open_token_path": str(tpath),
            "open_token_exists": tok is not None,
            "open_token_age_sec": tok_age,
            "open_token_fresh": bool(tok and tok_age is not None and tok_age < OPEN_TOKEN_SAFE_TTL),
        }
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    uid_hint = _peek_cookie_uid(args.cookie)
    with P115AccountLock(uid_hint, enabled=not args.no_lock):
        api, gate = create_client(
            cookie_path=args.cookie,
            auth_cookie_path=args.auth_cookie,
            open_token_path=args.open_token,
            open_app_id=args.open_app_id,
            cookie_only=args.cookie_only,
            rate=args.rate,
            call_log_path=args.call_log,
            logger=print,
        )
        try:
            _, sso, app = parse_cookie_meta(api.cookie_path.read_text(encoding="utf-8").strip()) if api.cookie_path.is_file() else (None, None, None)
            info = {
                "version": __version__,
                "mode": "live_verified",
                "user_id": api.user_id,
                "cookie_path": str(api.cookie_path),
                "cookie_app": app or sso or "unknown",
                "auth_cookie_path": str(api.auth_cookie_path) if api.auth_cookie_path else None,
                "open_token_path": str(api.open_token_path),
                "has_open": api.has_open,
                "open_auth_status": api.open_auth_status,
                "rate_limit": gate.rate,
                "api_summary": gate.summary_line(),
            }
            print(json.dumps(info, ensure_ascii=False, indent=2))
            return 0
        finally:
            gate.close()


def _cmd_ls(args) -> int:
    uid_hint = _peek_cookie_uid(args.cookie)
    with P115AccountLock(uid_hint, enabled=not args.no_lock):
        api, gate = create_client(
            cookie_path=args.cookie,
            auth_cookie_path=args.auth_cookie,
            open_token_path=args.open_token,
            open_app_id=args.open_app_id,
            cookie_only=args.cookie_only,
            rate=args.rate,
            call_log_path=args.call_log,
            logger=print,
        )
        try:
            cid = _resolve_target_cid(api, args.target)
            items = api.list_dir_children(cid, dirs_only=args.dirs_only)
            if args.json:
                print(json.dumps(items, ensure_ascii=False, indent=2))
            else:
                print(f"[cid={cid}] 共 {len(items)} 项 ({gate.summary_line()})")
                for it in items:
                    tag = "DIR " if it["is_dir"] else "FILE"
                    sz = "-" if it["is_dir"] else _fmt_size(it["size"])
                    sha = it["sha1"][:8] if it["sha1"] else "-"
                    print(f"  {tag}  id={it['id']:<20}  {sz:>9}  sha1={sha:<8}  {it['name']}")
            return 0
        finally:
            gate.close()


def _cmd_tree(args) -> int:
    uid_hint = _peek_cookie_uid(args.cookie)
    with P115AccountLock(uid_hint, enabled=not args.no_lock):
        api, gate = create_client(
            cookie_path=args.cookie,
            auth_cookie_path=args.auth_cookie,
            open_token_path=args.open_token,
            open_app_id=args.open_app_id,
            cookie_only=args.cookie_only,
            rate=args.rate,
            call_log_path=args.call_log,
            logger=print,
        )
        try:
            cid = _resolve_target_cid(api, args.target)
            loader = P115TreeLoader(api, logger=print)
            snap = loader.load_snapshot(scan_cid=cid, out_cid=cid, load_out_index=False)
            total_bytes = sum(int(f.get("size") or 0) for f in snap.files)
            print(
                f"[完成] /{snap.scan_path or '(根目录)'} (cid={snap.scan_cid}) | "
                f"目录 {len(snap.dirs):,} | 文件 {len(snap.files):,} | 总大小 {_fmt_size(total_bytes)}"
            )
            if args.out:
                saved = snap.save(args.out)
                print(f"[已保存快照] {saved}")
            print(f"[统计] {gate.summary_line()}")
            return 0
        finally:
            gate.close()


def _cmd_mkdir(args) -> int:
    pid_s = str(args.pid or "0").strip()
    if pid_s != "0" and str(args.path or "").startswith("/"):
        raise ValueError(f"--pid={pid_s} 不为根目录 0 时，路径请传相对路径（不要以 '/' 开头）：{args.path!r}")
    uid_hint = _peek_cookie_uid(args.cookie)
    with P115AccountLock(uid_hint, enabled=not args.no_lock):
        api, gate = create_client(
            cookie_path=args.cookie,
            auth_cookie_path=args.auth_cookie,
            open_token_path=args.open_token,
            open_app_id=args.open_app_id,
            cookie_only=args.cookie_only,
            rate=args.rate,
            call_log_path=args.call_log,
            logger=print,
        )
        try:
            cid = api.ensure_dir(args.path, pid=pid_s)
            print(f"cid={cid}  path={args.path}  ({gate.summary_line()})")
            return 0
        finally:
            gate.close()


def _cmd_undo(args) -> int:
    ops_path = Path(args.ops_log)
    if not ops_path.is_file():
        raise FileNotFoundError(f"找不到操作日志: {ops_path}")
    uid_hint = _peek_cookie_uid(args.cookie)
    with P115AccountLock(uid_hint, enabled=not args.no_lock):
        api, gate = create_client(
            cookie_path=args.cookie,
            auth_cookie_path=args.auth_cookie,
            open_token_path=args.open_token,
            open_app_id=args.open_app_id,
            cookie_only=args.cookie_only,
            rate=args.rate,
            call_log_path=args.call_log,
            logger=print,
        )
        try:
            stats = undo_115_ops_log(str(ops_path), api)
            print(f"[回滚结果] {json.dumps(stats, ensure_ascii=False)} | {gate.summary_line()}")
            return 0
        finally:
            gate.close()


def _cmd_life(args) -> int:
    uid_hint = _peek_cookie_uid(args.cookie)
    with P115AccountLock(uid_hint, enabled=not args.no_lock):
        api, gate = create_client(
            cookie_path=args.cookie,
            auth_cookie_path=args.auth_cookie,
            open_token_path=args.open_token,
            open_app_id=args.open_app_id,
            cookie_only=True,
            rate=args.rate,
            call_log_path=args.call_log,
            logger=print,
        )
        try:
            res = api.iter_life_events(
                from_id=int(args.from_id or 0),
                channel=args.channel,
                app=args.app,
                max_pages=1,
                first_limit=max(1, min(1000, int(args.limit or 20))),
                ignore_types=None if args.all else IGNORE_BEHAVIOR_TYPES,
            )
            if args.json:
                out = [
                    {
                        "id": e.id,
                        "type": e.type,
                        "type_name": e.type_name,
                        "file_id": e.file_id,
                        "parent_id": e.parent_id,
                        "name": e.name,
                        "sha1": e.sha1,
                        "size": e.size,
                        "pickcode": e.pickcode,
                        "update_time": e.update_time,
                    }
                    for e in res.events[-int(args.limit or 20) :]
                ]
                print(json.dumps({"channel": res.channel, "max_id": res.max_id, "events": out}, ensure_ascii=False, indent=2))
            else:
                print(f"[life] channel={res.channel} raw={res.raw_count} shown={len(res.events)} max_id={res.max_id}")
                for e in res.events[-int(args.limit or 20) :]:
                    print(f"  #{e.id} [{e.type:2d}:{e.type_name:<17}] fid={e.file_id} pid={e.parent_id} sha1={e.sha1[:8] or '-':8} {e.name}")
            return 0
        finally:
            gate.close()


def main(argv: Optional[list[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "login":
        return login_main(raw_argv[1:])

    ap = argparse.ArgumentParser(
        prog="python -m api115",
        description=f"api115 v{__version__} — 通用 115 网盘 API 命令行工具（OpenAPI 优先 + 严格 <=3 次/秒）",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("login", help="扫码登录获取工作 Cookie / 续登母 Cookie（--help 查看详情）")

    p_who = sub.add_parser("whoami", help="检查本地 Cookie、续登配置与 OpenAPI 令牌状态")
    p_who.add_argument("--mint-open", action="store_true", help="联网校验 Cookie 并按需签发/续期 OpenAPI 令牌")
    _add_conn_args(p_who)
    p_who.set_defaults(func=_cmd_whoami)

    p_ls = sub.add_parser("ls", help="列举指定目录直接子项")
    p_ls.add_argument("target", nargs="?", default="0", help="CID / 115 链接 / 115:///路径 / /路径（以 / 开头强制按路径解析，默认根目录 0）")
    p_ls.add_argument("--dirs-only", action="store_true", help="仅列子目录")
    p_ls.add_argument("--json", action="store_true", help="以 JSON 输出")
    _add_conn_args(p_ls)
    p_ls.set_defaults(func=_cmd_ls)

    p_tree = sub.add_parser("tree", help="平铺导出整棵目录树（可选保存 .json.gz 快照）")
    p_tree.add_argument("target", help="CID / 115 链接 / 115:///路径 / /路径")
    p_tree.add_argument("--out", default="", help="快照输出路径（如 /tmp/snap.json.gz）")
    _add_conn_args(p_tree)
    p_tree.set_defaults(func=_cmd_tree)

    p_mk = sub.add_parser("mkdir", help="幂等创建多级目录（深度>=2 一跳建完）")
    p_mk.add_argument("path", help="要创建的目录路径（当 --pid 非 0 时请传相对路径）")
    p_mk.add_argument("--pid", default="0", help="父目录 CID（默认根目录 0）")
    _add_conn_args(p_mk)
    p_mk.set_defaults(func=_cmd_mkdir)

    p_undo = sub.add_parser("undo", help="根据 ops_115_<run_id>.jsonl 逆向无损回滚")
    p_undo.add_argument("ops_log", help="操作日志 JSONL 路径")
    _add_conn_args(p_undo)
    p_undo.set_defaults(func=_cmd_undo)

    p_life = sub.add_parser("life", help="只读查看最近 115 生活操作事件（排障用）")
    p_life.add_argument("--limit", type=int, default=20, help="查看条数（默认 20）")
    p_life.add_argument("--from-id", type=int, default=0, help="仅看大于该事件 ID 的记录")
    p_life.add_argument("--channel", default="app", choices=["app", "web", "auto"], help="拉取通道（默认 app）")
    p_life.add_argument("--app", default="android", help="app 通道设备标识（默认 android）")
    p_life.add_argument("--all", action="store_true", help="包含浏览/星标等忽略事件")
    p_life.add_argument("--json", action="store_true", help="JSON 格式输出")
    _add_conn_args(p_life)
    p_life.set_defaults(func=_cmd_life)

    args = ap.parse_args(raw_argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("\n[已中断]", file=sys.stderr)
        return 130
    except (RuntimeError, ValueError, FileNotFoundError, TimeoutError, OSError) as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
