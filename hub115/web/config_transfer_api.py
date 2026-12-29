# -*- coding: utf-8 -*-
"""
配置迁移 REST API 与内存解密会话编排器（config_transfer_api.py）：
  - 全部 /api/config-transfer/* 接口独立兜底错误，绝不把内部异常原文或密钥泄漏给前端；
  - 强制同源 Origin 校验 + 敏感写操作二次管理员密码校验（verify_login 限流，失败返 403 而非 401）；
  - 解密载荷仅存进程内存（绑定登录会话指纹、15 分钟过期、同时最多 1 份）；
  - 维护态原子保护：阻止并发任务启动 -> 复查活跃/排队/暂停任务与未关闭分片会话 -> 单事务执行 -> 全组件热重载。
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import sqlite3
import threading
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from ..configpack import (
    ApplyFailedError,
    ExportDecryptError,
    ImportOptions,
    ImportPlan,
    MAX_PACKAGE_BYTES,
    MIN_PASSPHRASE_LEN,
    MODULE_ORDER,
    PackageCorruptError,
    PackageError,
    PackageTooLargeError,
    PassphraseError,
    StateChangedError,
    UnsupportedFormatError,
    apply_plan,
    build_payload,
    build_plan,
    decode_package,
    delete_snapshot,
    encode_package,
    get_inventory,
    list_snapshots,
    load_snapshot_payload,
    resume_paused_automation,
    validate_payload,
)
from ..configpack.remap import extract_local_paths
from ..core.db import connect, transaction
from ..core.locks import AccountLockBusyError, LifeSingletonBusyError, WriteLockBusyError

SESSION_TTL_SEC = 900.0         # 解密会话 15 分钟过期
INSPECT_MAX_JSON_BYTES = 6 * 1024 * 1024  # 6 MiB Base64 上传上限（覆盖 4 MiB 二进制包）


@dataclass(slots=True)
class _DecryptedSession:
    session_id: str
    owner_hash: str
    created_at: float
    expires_at: float
    payload: dict[str, Any]
    plan: Optional[ImportPlan] = None
    filename: str = ""


class ConfigTransferController:
    """挂在 HubWebApp 上的配置迁移控制器（管理单会话内存态与活跃任务检查）。"""

    def __init__(self, app: Any):
        self.app = app
        self._lock = threading.Lock()
        self._session: Optional[_DecryptedSession] = None

    @staticmethod
    def _owner_hash(cookie_token: str) -> str:
        return hashlib.sha256(str(cookie_token or "").encode("utf-8")).hexdigest()[:32]

    def _clear_expired_locked(self) -> None:
        if self._session is not None and time.monotonic() >= self._session.expires_at:
            self._session = None

    def store_session(self, owner_token: str, payload: dict[str, Any], *, filename: str = "") -> str:
        now = time.monotonic()
        sid = secrets.token_hex(16)
        with self._lock:
            self._session = _DecryptedSession(
                session_id=sid,
                owner_hash=self._owner_hash(owner_token),
                created_at=now,
                expires_at=now + SESSION_TTL_SEC,
                payload=payload,
                plan=None,
                filename=str(filename or "")[:120],
            )
        return sid

    def get_session(self, owner_token: str, session_id: str) -> Optional[_DecryptedSession]:
        oh = self._owner_hash(owner_token)
        with self._lock:
            self._clear_expired_locked()
            s = self._session
            if s is None or s.session_id != session_id or s.owner_hash != oh:
                return None
            return s

    def set_session_plan(self, owner_token: str, session_id: str, plan: ImportPlan) -> bool:
        oh = self._owner_hash(owner_token)
        with self._lock:
            self._clear_expired_locked()
            s = self._session
            if s is None or s.session_id != session_id or s.owner_hash != oh:
                return False
            s.plan = plan
            return True

    def clear_session(self) -> None:
        with self._lock:
            self._session = None

    def list_blocking_tasks(self) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
        """
        返回 (blocking_tasks, non_blocking_warnings)：
          - 复用 _list_active_tasks_for_restart()（正在播放会话仅作提示，不拦截）；
          - 补查 SQLite 中 queued/paused/running/scanning/cancelling 的 rapid_jobs、
            queued/running/cancelling 的 tidy_jobs 及 active/completing 的 upload_sessions。
        """
        blocking: list[dict[str, str]] = []
        notes: list[dict[str, str]] = []
        seen_labels: set[str] = set()

        for it in self.app._list_active_tasks_for_restart():
            k = str(it.get("kind") or "")
            lbl = str(it.get("label") or "")
            if k == "playback":
                notes.append(it)
            else:
                blocking.append(it)
                seen_labels.add(lbl)

        cfg = self.app.cfg
        if cfg.db_path.is_file():
            try:
                conn = connect(cfg.db_path, readonly=True)
                try:
                    r_rows = conn.execute(
                        "SELECT id, state FROM rapid_jobs "
                        "WHERE state IN ('queued','scanning','running','waiting_sync','paused','cancelling') "
                        "ORDER BY id DESC LIMIT 10"
                    ).fetchall()
                    for r in r_rows:
                        lbl = f"备份/秒传/跨存储任务 #{r['id']}（状态: {r['state']}）"
                        if lbl not in seen_labels:
                            blocking.append({"kind": "rapid_db", "label": lbl})
                            seen_labels.add(lbl)
                    t_rows = conn.execute(
                        "SELECT id, state FROM tidy_jobs "
                        "WHERE state IN ('queued','running','cancelling') ORDER BY id DESC LIMIT 10"
                    ).fetchall()
                    for r in t_rows:
                        lbl = f"媒体整理任务 #{r['id']}（状态: {r['state']}）"
                        if lbl not in seen_labels:
                            blocking.append({"kind": "tidy_db", "label": lbl})
                            seen_labels.add(lbl)
                    u_cnt = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM upload_sessions WHERE state IN ('active','completing')"
                        ).fetchone()[0]
                        or 0
                    )
                    if u_cnt > 0:
                        blocking.append({"kind": "upload_sessions", "label": f"存在 {u_cnt} 个未关闭的 OSS 分片上传断点会话"})
                finally:
                    conn.close()
            except Exception as exc:
                self.app.log.warning("[hub115-cfgtransfer] 检查数据库活跃任务失败: %s", type(exc).__name__)
                blocking.append({"kind": "probe_error", "label": "数据库任务状态探测失败，无法确认是否空闲"})

        return blocking, notes


def _check_same_origin(handler: Any) -> bool:
    """对 /api/config-transfer/* 写接口附加同源 Origin 校验，防御跨站请求伪造。"""
    origin = str(handler.headers.get("Origin") or "").strip()
    if not origin:
        return True
    try:
        o_u = urllib.parse.urlsplit(origin)
        o_netloc = (o_u.netloc or "").lower()
    except Exception:
        return False
    host = str(handler.headers.get("X-Forwarded-Host") or handler.headers.get("Host") or "").split(",")[0].strip().lower()
    if not host or not o_netloc:
        return False
    return o_netloc == host


def _verify_admin_password(app: Any, ip: str, password: str) -> tuple[bool, int, str]:
    """
    通过带 IP 限流的 auth.verify_login 复核管理员密码。
    限流锁定返回 429，密码错误返回 403，绝不返回 401（防止前端误当会话失效跳登录页）。
    """
    pw = str(password or "")
    if not pw:
        return False, 403, "请输入当前面板管理员密码进行二次验证"
    # 检查该来源 IP 是否已被限流锁定
    fails = getattr(app.auth, "_fails", None)
    if isinstance(fails, dict):
        rec = fails.get(ip)
        if rec and float(rec[1] or 0) > time.time():
            rem = max(1, int(float(rec[1]) - time.time()))
            return False, 429, f"管理员密码尝试次数过多，请 {rem} 秒后再试"
    try:
        ok = app.auth.verify_login(ip, pw)
    except RuntimeError as exc:
        return False, 429, str(exc) or "管理员密码尝试次数过多，请稍后再试"
    if not ok:
        if isinstance(fails, dict):
            rec2 = fails.get(ip)
            if rec2 and float(rec2[1] or 0) > time.time():
                rem2 = max(1, int(float(rec2[1]) - time.time()))
                return False, 429, f"管理员密码连续错误过多，请 {rem2} 秒后再试"
        return False, 403, "管理员密码错误"
    return True, 200, ""


def _hot_reload_after_import(app: Any, report: dict[str, Any]) -> None:
    """导入/回滚提交成功后按模块热重载内存组件与缓存。"""
    hints = report.get("reload_hints") or {}
    new_cfg = hints.get("new_cfg")
    try:
        app.reload_cfg(new_cfg)
    except Exception as exc:
        app.log.warning("[hub115-cfgtransfer] reload_cfg 告警: %s", type(exc).__name__)
    try:
        if hasattr(app.telegram_bot, "retry"):
            app.telegram_bot.retry()
    except Exception:
        pass
    try:
        app.dir_policies.reload()
    except Exception as exc:
        app.log.warning("[hub115-cfgtransfer] dir_policies.reload 告警: %s", type(exc).__name__)

    if hints.get("master_changed"):
        try:
            app.drive.reset(uid=hints.get("new_master_uid") or None, keep_cache_if_same_uid=not bool(hints.get("master_uid_changed")))
        except Exception as exc:
            app.log.warning("[hub115-cfgtransfer] drive.reset 告警: %s", type(exc).__name__)
        try:
            app.notify_proxy_reload(reset_master=True)
        except Exception:
            pass

    for did in hints.get("gd_deleted_ids") or []:
        try:
            app.gdrive.purge_drive(int(did))
        except Exception:
            pass
    for did in hints.get("gd_ids") or []:
        try:
            app.gdrive.invalidate_drive(int(did))
        except Exception:
            pass

    for aid in hints.get("p115_deleted_ids") or []:
        try:
            app.p115_extra.invalidate_account(int(aid))
            app.invalidate_p115_drive(int(aid), clear_policies=True)
        except Exception:
            pass
    for aid in hints.get("p115_ids") or []:
        try:
            app.p115_extra.invalidate_account(int(aid))
            app.invalidate_p115_drive(int(aid), clear_policies=False)
        except Exception:
            pass

    for mid in hints.get("mount_ids") or []:
        try:
            app.storage.invalidate_mount(int(mid))
        except Exception:
            pass

    for acc_id in hints.get("account_ids") or []:
        try:
            app.accounts.evict_client(int(acc_id))
            app.notify_proxy_reload(evict_account_id=int(acc_id))
        except Exception:
            pass

    # 变更的映射清理对应 tree_cache，若 life 开启则标记 needs_full
    changed_maps = hints.get("changed_mapping_names") or []
    if changed_maps:
        tc_dir = app.cfg.db_path.parent / "tree_cache"
        if tc_dir.is_dir():
            for mn in changed_maps:
                for p in tc_dir.glob(f"{mn}.*"):
                    try:
                        p.unlink(missing_ok=True)
                    except OSError:
                        pass
        if app.cfg.life.enabled and app.cfg.db_path.is_file():
            try:
                conn = connect(app.cfg.db_path, readonly=False)
                try:
                    with transaction(conn):
                        conn.execute("UPDATE life_state SET needs_full = 1 WHERE id = 1")
                finally:
                    conn.close()
            except Exception:
                pass

    try:
        app.drive.invalidate_browse_caches()
    except Exception:
        pass


def handle_config_transfer_get(app: Any, handler: Any, sub_path: str) -> None:
    try:
        if sub_path == "inventory":
            inv = get_inventory(app.cfg, app.vault)
            blocking, notes = app.config_transfer.list_blocking_tasks()
            inv["blocking_tasks"] = blocking
            inv["playback_notes"] = notes
            inv["maintenance"] = app.is_maintenance()
            handler._json(200, {"ok": True, **inv})
            return
        if sub_path == "snapshots":
            handler._json(200, {"ok": True, "snapshots": list_snapshots(app.cfg)})
            return
        handler._json(404, {"ok": False, "code": "not_found", "error": "未知配置迁移接口"})
    except Exception as exc:
        app.log.warning("[hub115-cfgtransfer] GET %s 异常: %s", sub_path, type(exc).__name__)
        handler._json(500, {"ok": False, "code": "internal_error", "error": "读取配置迁移状态失败"})


def handle_config_transfer_post(app: Any, handler: Any, sub_path: str) -> None:
    if not _check_same_origin(handler):
        handler._json(403, {"ok": False, "code": "origin_forbidden", "error": "跨源请求被拒绝"})
        return

    max_b = INSPECT_MAX_JSON_BYTES if sub_path == "inspect" else (2 * 1024 * 1024)
    try:
        body = handler._read_json(max_bytes=max_b)
    except ValueError as exc:
        msg = str(exc)
        code = 413 if "过大" in msg else 400
        handler._json(code, {"ok": False, "code": "too_large" if code == 413 else "bad_request", "error": msg})
        return
    except Exception:
        handler._json(400, {"ok": False, "code": "bad_request", "error": "请求体 JSON 格式非法"})
        return

    client_ip = handler._client_ip()
    cookie_tok = handler._cookie_token()

    try:
        # 1) 导出（完整加密包 / 脱敏 JSON）
        if sub_path == "export":
            redact = bool(body.get("redact", False))
            modules = body.get("modules")
            include_open_token = bool(body.get("include_open_token", False))

            if not redact:
                ok_pw, st_pw, err_pw = _verify_admin_password(app, client_ip, str(body.get("admin_password") or ""))
                if not ok_pw:
                    handler._json(st_pw, {"ok": False, "code": "admin_password_invalid", "error": err_pw})
                    return
                passphrase = str(body.get("passphrase") or "")
                if len(passphrase) < MIN_PASSPHRASE_LEN:
                    handler._json(422, {"ok": False, "code": "passphrase_invalid", "error": f"加密口令至少需要 {MIN_PASSPHRASE_LEN} 位"})
                    return
                payload = build_payload(app.cfg, app.vault, modules, redact=False, include_open_token=include_open_token)
                blob = encode_package(payload, passphrase)
                ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                fname = f"hub115-config-{ts}.h115cfg"
                handler._send_bytes(
                    200,
                    blob,
                    "application/octet-stream",
                    cache="no-store",
                    extra={"Content-Disposition": f'attachment; filename="{fname}"'},
                )
                return

            payload = build_payload(app.cfg, app.vault, modules, redact=True, include_open_token=False)
            raw_json = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            fname = f"hub115-config-redacted-{ts}.json"
            handler._send_bytes(
                200,
                raw_json,
                "application/json; charset=utf-8",
                cache="no-store",
                extra={"Content-Disposition": f'attachment; filename="{fname}"'},
            )
            return

        # 2) 上传解密并校验（纯内存会话，零磁盘写入）
        if sub_path == "inspect":
            b64 = str(body.get("file_b64") or "").strip()
            passphrase = str(body.get("passphrase") or "")
            filename = str(body.get("filename") or "backup.h115cfg").strip()
            if not b64:
                handler._json(400, {"ok": False, "code": "missing_file", "error": "请先选择要导入的 .h115cfg 迁移包"})
                return
            try:
                blob = base64.b64decode(b64.encode("ascii"), validate=True)
            except Exception:
                handler._json(400, {"ok": False, "code": "bad_base64", "error": "上传文件编码损坏"})
                return
            if len(blob) > MAX_PACKAGE_BYTES:
                handler._json(413, {"ok": False, "code": "too_large", "error": f"迁移包文件过大（上限 {MAX_PACKAGE_BYTES // (1024 * 1024)} MiB）"})
                return
            raw_payload = decode_package(blob, passphrase)
            payload = validate_payload(raw_payload)
            sid = app.config_transfer.store_session(cookie_tok, payload, filename=filename)

            inv = get_inventory(app.cfg, app.vault)
            manifest = payload["manifest"]
            avail_mods = list(manifest.get("modules") or [])
            default_opts = ImportOptions.from_dict(
                {"list_strategy": "overwrite" if inv.get("is_fresh_machine") else "merge"},
                avail_mods,
            )
            init_plan = build_plan(app.cfg, app.vault, payload, default_opts)
            app.config_transfer.set_session_plan(cookie_tok, sid, init_plan)

            handler._json(
                200,
                {
                    "ok": True,
                    "session_id": sid,
                    "filename": filename,
                    "manifest": {
                        "app_version": manifest.get("app_version") or "",
                        "schema_version": manifest.get("schema_version") or 0,
                        "exported_at": manifest.get("exported_at") or "",
                        "source_os": manifest.get("source_os") or "",
                        "modules": avail_mods,
                        "master_uid_masked": manifest.get("master_uid_masked") or "",
                        "counts": manifest.get("counts") or {},
                    },
                    "local": {
                        "is_fresh_machine": inv.get("is_fresh_machine"),
                        "recommended_strategy": "overwrite" if inv.get("is_fresh_machine") else "merge",
                        "os_family": inv.get("os_family"),
                        "master_uid_masked": inv.get("master_uid_masked") or "",
                    },
                    "local_paths": extract_local_paths(payload, avail_mods),
                    "default_plan": init_plan.preview,
                },
            )
            return

        # 3) 按用户选择生成精确预演（纯只读）
        if sub_path == "plan":
            sid = str(body.get("session_id") or "").strip()
            sess = app.config_transfer.get_session(cookie_tok, sid)
            if sess is None:
                handler._json(410, {"ok": False, "code": "session_expired", "error": "导入会话已过期或不存在，请重新上传并解密迁移包"})
                return
            avail_mods = list((sess.payload.get("manifest") or {}).get("modules") or [])
            opts = ImportOptions.from_dict(body, avail_mods)
            plan = build_plan(app.cfg, app.vault, sess.payload, opts)
            app.config_transfer.set_session_plan(cookie_tok, sid, plan)
            handler._json(200, {"ok": True, "plan": plan.preview})
            return

        # 4) 执行导入（二次密码 + 维护态 + 活跃任务拦截 + 单事务执行 + 热重载）
        if sub_path == "apply":
            ok_pw, st_pw, err_pw = _verify_admin_password(app, client_ip, str(body.get("admin_password") or ""))
            if not ok_pw:
                handler._json(st_pw, {"ok": False, "code": "admin_password_invalid", "error": err_pw})
                return
            sid = str(body.get("session_id") or "").strip()
            digest = str(body.get("plan_digest") or "").strip()
            sess = app.config_transfer.get_session(cookie_tok, sid)
            if sess is None or sess.plan is None:
                handler._json(410, {"ok": False, "code": "session_expired", "error": "预演会话已过期，请重新上传并生成预演"})
                return
            plan = sess.plan
            if not digest or plan.plan_digest != digest:
                handler._json(409, {"ok": False, "code": "plan_mismatch", "error": "导入选项已变化，请先重新生成预演"})
                return
            if not plan.preview.get("can_apply"):
                handler._json(400, {"ok": False, "code": "plan_blocked", "error": "预演存在阻断项，请修正后再执行", "blocking_errors": plan.preview.get("blocking_errors") or []})
                return

            if not app.enter_maintenance():
                handler._json(503, {"ok": False, "code": "maintenance", "error": "已有配置迁移正在执行中，请勿重复提交"})
                return
            try:
                blocking, notes = app.config_transfer.list_blocking_tasks()
                if blocking:
                    handler._json(
                        409,
                        {
                            "ok": False,
                            "code": "tasks_busy",
                            "error": "检测到有运行中、排队中或未关闭的任务，请先全部终止/完成后再执行配置导入",
                            "blocking_tasks": blocking,
                        },
                    )
                    return
                report = apply_plan(app.cfg, app.vault, app.store, plan, create_auto_snapshot=True, snapshot_reason="before_import")
                _hot_reload_after_import(app, report)
                app.config_transfer.clear_session()
                out = {k: v for k, v in report.items() if k != "reload_hints"}
                out["playback_notes"] = notes
                handler._json(200, out)
                return
            finally:
                app.leave_maintenance()

        # 5) 一键恢复导入时默认暂停的自动任务
        if sub_path == "resume-automation":
            paused = body.get("paused_automation")
            if not isinstance(paused, dict):
                handler._json(400, {"ok": False, "code": "bad_request", "error": "缺少待恢复任务清单"})
                return
            res = resume_paused_automation(app.cfg, app.store, paused)
            try:
                app.reload_cfg(res.get("new_cfg"))
                if hasattr(app.telegram_bot, "retry"):
                    app.telegram_bot.retry()
            except Exception:
                pass
            handler._json(
                200,
                {
                    "ok": True,
                    "resumed_config": res.get("resumed_config") or [],
                    "resumed_rules": res.get("resumed_rules") or [],
                },
            )
            return

        # 6) 从本机加密快照一键回滚
        if sub_path == "snapshots/restore":
            ok_pw, st_pw, err_pw = _verify_admin_password(app, client_ip, str(body.get("admin_password") or ""))
            if not ok_pw:
                handler._json(st_pw, {"ok": False, "code": "admin_password_invalid", "error": err_pw})
                return
            snap_id = str(body.get("snapshot_id") or "").strip()
            if not snap_id:
                handler._json(400, {"ok": False, "code": "bad_request", "error": "缺少快照 ID"})
                return
            if not app.enter_maintenance():
                handler._json(503, {"ok": False, "code": "maintenance", "error": "已有配置迁移正在执行中"})
                return
            try:
                blocking, notes = app.config_transfer.list_blocking_tasks()
                if blocking:
                    handler._json(
                        409,
                        {
                            "ok": False,
                            "code": "tasks_busy",
                            "error": "检测到有运行中、排队中或未关闭的任务，请先停止后再恢复快照",
                            "blocking_tasks": blocking,
                        },
                    )
                    return
                payload = load_snapshot_payload(app.cfg, app.vault, snap_id)
                avail_mods = list((payload.get("manifest") or {}).get("modules") or MODULE_ORDER)
                opts = ImportOptions(
                    modules=avail_mods,
                    list_strategy="overwrite",
                    param_strategy="apply",
                    pause_automation=False,
                    import_open_token=True,
                    allow_uid_mismatch=True,
                    is_snapshot_restore=True,
                )
                plan = build_plan(app.cfg, app.vault, payload, opts)
                report = apply_plan(app.cfg, app.vault, app.store, plan, create_auto_snapshot=True, snapshot_reason=f"before_restore_{snap_id[:15]}")
                _hot_reload_after_import(app, report)
                app.config_transfer.clear_session()
                out = {k: v for k, v in report.items() if k != "reload_hints"}
                out["playback_notes"] = notes
                handler._json(200, out)
                return
            finally:
                app.leave_maintenance()

        # 7) 删除指定回滚快照
        if sub_path == "snapshots/delete":
            snap_id = str(body.get("snapshot_id") or "").strip()
            ok_d = delete_snapshot(app.cfg, snap_id)
            handler._json(200, {"ok": True, "deleted": ok_d})
            return

        handler._json(404, {"ok": False, "code": "not_found", "error": "未知配置迁移接口"})
    except PassphraseError as exc:
        handler._json(422, {"ok": False, "code": "passphrase_invalid", "error": str(exc)})
    except PackageTooLargeError as exc:
        handler._json(413, {"ok": False, "code": "too_large", "error": str(exc)})
    except (PackageCorruptError, UnsupportedFormatError, PackageError) as exc:
        handler._json(400, {"ok": False, "code": "package_invalid", "error": str(exc)})
    except ExportDecryptError as exc:
        handler._json(422, {"ok": False, "code": "decrypt_failed", "error": str(exc), "decrypt_errors": exc.items})
    except StateChangedError as exc:
        handler._json(409, {"ok": False, "code": "state_changed", "error": str(exc)})
    except (AccountLockBusyError, WriteLockBusyError, LifeSingletonBusyError) as exc:
        handler._json(409, {"ok": False, "code": "lock_busy", "error": f"系统进程锁正忙，请稍候重试：{exc}"})
    except ApplyFailedError as exc:
        handler._json(400, {"ok": False, "code": "apply_failed", "error": str(exc)})
    except FileNotFoundError as exc:
        handler._json(404, {"ok": False, "code": "not_found", "error": str(exc)})
    except ValueError as exc:
        handler._json(400, {"ok": False, "code": "bad_request", "error": str(exc)})
    except Exception as exc:
        app.log.warning("[hub115-cfgtransfer] POST %s 异常: %s", sub_path, type(exc).__name__)
        handler._json(500, {"ok": False, "code": "internal_error", "error": "配置迁移操作执行异常，未做任何写入，请查看服务端日志"})


__all__ = [
    "ConfigTransferController",
    "handle_config_transfer_get",
    "handle_config_transfer_post",
]
