# -*- coding: utf-8 -*-
"""
115 Cookie 端原生批量接口安全封装（P115BatchOps，纯 Python 标准库零依赖，独立直连）。

- fs_makedirs_app：一次调用建好整条多级路径（<=25 级），已存在时幂等返回原 cid
- fs_move_check_conflict + fs_move：移动前批量查重防覆盖，单批最多 50,000 个，强制串行 + 目标 cid 校验防悬空节点
- fs_rename：跨目录全局攒批改名（默认每批 1,000 个），带扩展名防截断校验
- fs_delete：强制串行批量删除（默认每批 200 个，实测最稳）

显式不使用：
- tool.batch_mkdir（并发调单目录创建，会突破 115 每秒 3 次限速）
- fs_rename_set_names / fs_rename_reset_names（网页模拟接口，fs_rename 已足够）

注意：一般业务请直接使用 api115.client.P115ApiClient（OpenAPI 优先 + 仅 3 处借道本类），
本类适合需要 Cookie 原生批量语义（如 conflict_policy=merge/replace）的场景。
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Iterable, Mapping
from typing import Any

from .auth import CookieReloginManager
from .errors import (
    BatchConflictError,
    BatchError,
    BatchFatalError,
    BudgetExceededError,
    HttpApiError,
    PartialBatchError,
)
from .ratelimit import NoopLimiter, NoopPause
from .utils import (
    COOKIE_EXPIRED_PAT,
    RISK_PAT,
    chunked,
    dedupe_ids,
    extract_dir_cid,
    extract_file_ext,
    is_timeout_error,
    normalize_115_path,
    parse_conflict_response,
    parse_rename_entries,
    verify_resp_cid,
)

BATCH_RISK_PAT = RISK_PAT
BATCH_LOGIN_PAT = COOKIE_EXPIRED_PAT

MAX_MKDIR_DEPTH = 25
MAX_MOVE_BATCH = 50_000
DEFAULT_MOVE_BATCH = 50_000
DEFAULT_CONFLICT_BATCH = 5_000
DEFAULT_RENAME_BATCH = 1_000
MAX_RENAME_BATCH = 1_000
# 实测 115 跨目录批量删除每批 200 个约 5~6s 最稳（1000 个容易触发 30s 超时）
DEFAULT_DELETE_BATCH = 200

VALID_CONFLICT_ACTIONS = ("skip", "abort", "keep_both", "merge", "replace")
NATIVE_CONFLICT_POLICIES = ("keep_both", "merge", "replace")


class P115BatchOps:
    """115 Cookie 批量 API 安全封装器。

    - 所有 API 调用均过 limiter（建议传 P115Gate.limiter）与 pause（遇风控自动暂停）
    - fs_move / fs_delete 共用 serial_lock 强制串行（115 严禁并发移动或并发删除）
    - fs_makedirs_app 带线程安全内存缓存，同目录仅调一次 115，幂等返回 cid
    - 可选绑定 CookieReloginManager：遇登录失效时用母 cookie 自动无感重登并重试
    """

    def __init__(
        self,
        client,
        limiter=None,
        pause=None,
        *,
        serial_lock: threading.Lock | None = None,
        fatal_cls: type[Exception] = BatchFatalError,
        relogin_mgr: CookieReloginManager | None = None,
        retries: int = 3,
        sleep=time.sleep,
        risk_pause_seconds: float = 60.0,
        logger=None,
        budget_fn=None,
        audit_fn=None,
    ):
        self.client = client
        self.limiter = limiter if limiter is not None else NoopLimiter()
        self.pause = pause if pause is not None else NoopPause()
        self.serial_lock = serial_lock if serial_lock is not None else threading.Lock()
        self.fatal_cls = fatal_cls
        self.relogin_mgr = relogin_mgr
        self.retries = max(1, int(retries))
        self.sleep = sleep
        self.risk_pause_seconds = risk_pause_seconds
        self.logger = logger
        self.budget_fn = budget_fn
        self.audit_fn = audit_fn

        self._dir_lock = threading.Lock()
        self.dir_cache: dict[tuple[int, str], int] = {}
        self._known_cids: set[int] = {0}

    def clear_dir_cache(self) -> None:
        """清空本地目录 cid 缓存（例如删除测试目录后调用，防止命中过期 cid）。"""
        with self._dir_lock:
            self.dir_cache.clear()
            self._known_cids = {0}

    def _try_relogin(self, seen_gen: int, reason: str) -> bool:
        if self.relogin_mgr is None:
            return False
        new_client, _ = self.relogin_mgr.relogin(self.client, seen_generation=seen_gen, reason=reason)
        if new_client is not None:
            self.client = new_client
        return True

    def _call(self, op_name: str, fn, *args, idempotent: bool = True, **kwargs) -> dict:
        last_err: Exception | None = None
        fn_name = getattr(fn, "__name__", "")
        relogged = False
        for attempt in range(self.retries):
            seen_gen = self.relogin_mgr.generation if self.relogin_mgr is not None else 0
            cur_fn = getattr(self.client, fn_name, fn) if (relogged and fn_name and self.client is not None) else fn
            if self.budget_fn is not None:
                self.budget_fn(1)
            self.pause.wait()
            self.limiter.wait()
            t0 = time.monotonic()
            call_ok = False
            call_detail = ""
            try:
                resp = cur_fn(*args, **kwargs)
                call_ok = True
            except BudgetExceededError:
                raise
            except HttpApiError as e:
                last_err = e
                call_detail = f"HTTP {e.status_code}: {e}"
                if BATCH_LOGIN_PAT.search(str(e)) or e.status_code == 401:
                    if not relogged and self._try_relogin(seen_gen, f"{op_name}: {e}"):
                        relogged = True
                        continue
                    if BATCH_LOGIN_PAT.search(str(e)):
                        raise self.fatal_cls(f"115 登录失效 ({op_name}): {e}") from e
                    raise BatchError(f"115 HTTP 异常 ({op_name}): {e}") from e
                if e.is_rate_limited or BATCH_RISK_PAT.search(str(e)):
                    self.pause.hit(self.risk_pause_seconds)
                    if attempt + 1 < self.retries:
                        continue
                    raise BatchError(f"115 触发风控/限流 ({op_name}): {e}") from e
                if (e.is_server_error or e.non_json) and idempotent and attempt + 1 < self.retries:
                    self.sleep(min(2.0 * (attempt + 1), 6.0))
                    continue
                raise BatchError(f"115 HTTP 异常 ({op_name}): {e}") from e
            except Exception as e:  # noqa: BLE001
                last_err = e
                msg = str(e)
                call_detail = f"{type(e).__name__}: {msg}"
                if BATCH_LOGIN_PAT.search(msg):
                    if not relogged and self._try_relogin(seen_gen, f"{op_name}: {msg}"):
                        relogged = True
                        continue
                    raise self.fatal_cls(f"115 登录失效 ({op_name}): {e}") from e
                if BATCH_RISK_PAT.search(msg):
                    self.pause.hit(self.risk_pause_seconds)
                    if attempt + 1 < self.retries:
                        continue
                    raise BatchError(f"115 触发风控/限流 ({op_name}): {e}") from e
                # 非幂等写操作遇超时或送达后断连/解包异常绝不盲目重发（可能服务端已执行成功，应交由上层对账）
                if not idempotent and not isinstance(e, (ConnectionRefusedError, BrokenPipeError)):
                    raise BatchError(f"115 写操作异常，已停止盲目重试以防状态歧义 ({op_name}): {type(e).__name__}: {e}") from e
                if attempt + 1 >= self.retries:
                    raise BatchError(f"115 调用失败 ({op_name}): {type(e).__name__}: {e}") from e
                self.sleep(min(2.0 * (attempt + 1), 6.0))
                continue
            finally:
                if self.audit_fn is not None:
                    self.audit_fn("cookie", op_name, int((time.monotonic() - t0) * 1000), call_ok, call_detail)

            if not isinstance(resp, dict):
                return {"state": True, "raw": resp}

            err_txt = str(resp.get("error") or resp.get("message") or resp.get("msg") or resp.get("statusmsg") or "")
            errno = resp.get("errno")
            if errno in (None, "", 0, "0"):
                errno = resp.get("errNo")
            if errno in (None, "", 0, "0"):
                errno = resp.get("statuscode")
            if errno in (None, "", 0, "0"):
                errno = resp.get("code")
            state = resp.get("state")
            is_false_state = (state is False) or (state == 0) or (state == "0")
            has_err_code = errno not in (None, "", 0, "0")

            is_login = bool(BATCH_LOGIN_PAT.search(err_txt) or str(errno) in ("99", "990001", "990002"))
            if resp.get("_http_status") == 401 or ((is_false_state or has_err_code) and (is_login or str(errno) == "401")):
                if not relogged and self._try_relogin(seen_gen, f"{op_name}: errno={errno} {err_txt}"):
                    relogged = True
                    continue
                if is_login:
                    raise self.fatal_cls(f"115 登录失效 ({op_name}): errno={errno} {err_txt}".strip())
                raise BatchError(f"115 接口返回失败 ({op_name}): errno={errno} {err_txt}".strip())

            is_risk = bool(BATCH_RISK_PAT.search(err_txt) or str(errno) in ("405", "429", "911"))
            if is_risk:
                self.pause.hit(self.risk_pause_seconds)
                if attempt + 1 < self.retries:
                    continue
                raise BatchError(f"115 触发风控/限流 ({op_name}): errno={errno} {err_txt}".strip())

            if is_false_state or (state not in (True, 1) and has_err_code):
                raise BatchError(f"115 接口返回失败 ({op_name}): errno={errno} {err_txt}".strip())

            return resp

        raise BatchError(f"115 调用失败 ({op_name}): {last_err}")

    # ---------------------------------------------------------------- 1. 建多级目录 / 查目录 ID

    def ensure_dir(self, path: str, pid: int | str = 0, *, app: str = "chrome") -> int:
        """通过 fs_makedirs_app 一次创建整条多级目录（已存在时幂等返回原 cid），结果缓存。"""
        base_pid = int(pid)
        norm = normalize_115_path(path)
        if not norm:
            return base_pid
        parts = norm.split("/")
        if len(parts) > MAX_MKDIR_DEPTH:
            raise ValueError(f"115 目录层级超过上限 {MAX_MKDIR_DEPTH} 级：{norm!r}")

        cache_key = (base_pid, norm)
        with self._dir_lock:
            cached = self.dir_cache.get(cache_key)
            if cached is not None:
                return cached

            if not hasattr(self.client, "fs_makedirs_app"):
                raise BatchError("当前客户端实例不支持 fs_makedirs_app")

            resp = self._call("fs_makedirs_app", self.client.fs_makedirs_app, norm, pid=base_pid, app=app)
            cid = extract_dir_cid(resp)
            if cid is None:
                raise BatchError(f"fs_makedirs_app 未返回有效 cid (path={norm!r}, pid={base_pid}): {resp}")
            self.dir_cache[cache_key] = cid
            self._known_cids.add(cid)
            return cid

    def ensure_dirs(
        self,
        paths: Iterable[str],
        pid: int | str = 0,
        *,
        app: str = "chrome",
        dry_run: bool = False,
    ) -> dict[str, int | None]:
        """串行、受限速地批量确保多条目录路径存在（严禁使用并发 tool.batch_mkdir）。"""
        base_pid = int(pid)
        ordered: list[str] = []
        seen: set[str] = set()
        for raw in paths:
            norm = normalize_115_path(raw)
            if norm and norm not in seen:
                seen.add(norm)
                ordered.append(norm)

        result: dict[str, int | None] = {}
        for norm in ordered:
            if dry_run:
                result[norm] = self.dir_cache.get((base_pid, norm))
            else:
                result[norm] = self.ensure_dir(norm, pid=base_pid, app=app)
        return result

    def verify_dir_exists(self, cid: int | str) -> int:
        """校验目标目录 cid 真实存在，防止 fs_move 产生悬空节点。"""
        target_cid = int(cid)
        if target_cid < 0:
            raise ValueError(f"非法目录 ID：{cid}")
        if target_cid in self._known_cids:
            return target_cid
        if not hasattr(self.client, "fs_files"):
            return target_cid
        resp = self._call("fs_files(verify_dst)", self.client.fs_files, {"cid": target_cid, "limit": 1})
        if resp.get("state") in (False, 0, "0"):
            raise BatchError(f"目标目录 cid={target_cid} 不存在或不可访问，拒绝移动以防产生悬空节点")
        try:
            verify_resp_cid(resp, target_cid, "fs_files(verify_dst)")
        except FileNotFoundError as exc:
            raise BatchError(str(exc)) from exc
        self._known_cids.add(target_cid)
        return target_cid

    # ---------------------------------------------------------------- 2. 移动前查冲突 + 批量移动

    def check_move_conflicts(
        self,
        fids: Iterable[int | str],
        dst_cid: int | str,
        *,
        chunk_size: int = DEFAULT_CONFLICT_BATCH,
    ) -> dict[str, Any]:
        """调用 fs_move_check_conflict 检查目标目录是否存在同名冲突。"""
        ids = dedupe_ids(fids)
        target_cid = int(dst_cid)
        if not ids:
            return {"has_conflict": False, "conflict_fids": set(), "conflict_items": [], "chunks": 0}
        if not hasattr(self.client, "fs_move_check_conflict"):
            raise BatchError("当前客户端实例不支持 fs_move_check_conflict")

        all_fids: set[str] = set()
        all_items: list[dict] = []
        has_any = False
        n_chunks = 0
        for part in chunked(ids, min(max(1, int(chunk_size)), MAX_MOVE_BATCH)):
            n_chunks += 1
            resp = self._call("fs_move_check_conflict", self.client.fs_move_check_conflict, part, pid=target_cid)
            has_c, c_fids, c_items = parse_conflict_response(resp)
            if has_c:
                has_any = True
            all_fids.update(c_fids)
            all_items.extend(c_items)

        return {
            "has_conflict": has_any,
            "conflict_fids": all_fids,
            "conflict_items": all_items,
            "chunks": n_chunks,
        }

    def batch_move(
        self,
        fids: Iterable[int | str],
        *,
        dst_cid: int | str | None = None,
        dst_path: str | None = None,
        base_pid: int | str = 0,
        check_conflict: bool = True,
        on_conflict: str = "skip",
        verify_dst: bool = True,
        chunk_size: int = DEFAULT_MOVE_BATCH,
        dry_run: bool = False,
        on_chunk_done=None,
    ) -> dict[str, Any]:
        """批量移动文件/目录到同一个目标目录（单批最多 50,000 个，严格串行，默认冲突跳过）。"""
        if on_conflict not in VALID_CONFLICT_ACTIONS:
            raise ValueError(f"on_conflict 必须是 {VALID_CONFLICT_ACTIONS} 之一，收到: {on_conflict!r}")
        if dst_cid is None and not normalize_115_path(dst_path or ""):
            raise ValueError("batch_move 必须指定 dst_cid 或 dst_path")

        ids = dedupe_ids(fids)
        step = min(max(1, int(chunk_size)), MAX_MOVE_BATCH)
        norm_dst = normalize_115_path(dst_path or "")

        if dry_run:
            return {
                "dry_run": True,
                "dst_cid": int(dst_cid) if dst_cid is not None else self.dir_cache.get((int(base_pid), norm_dst)),
                "dst_path": norm_dst,
                "requested": len(ids),
                "moved": 0,
                "skipped_conflicts": [],
                "conflict_items": [],
                "chunks": (len(ids) + step - 1) // step if ids else 0,
            }

        if not ids:
            target_cid = self.ensure_dir(norm_dst, pid=base_pid) if norm_dst else int(dst_cid)  # type: ignore[arg-type]
            return {
                "dry_run": False,
                "dst_cid": target_cid,
                "dst_path": norm_dst,
                "requested": 0,
                "moved": 0,
                "skipped_conflicts": [],
                "conflict_items": [],
                "chunks": 0,
            }

        with self.serial_lock:
            if norm_dst:
                target_cid = self.ensure_dir(norm_dst, pid=base_pid)
            else:
                target_cid = int(dst_cid)  # type: ignore[arg-type]
                if verify_dst:
                    target_cid = self.verify_dir_exists(target_cid)

            moved_fids: list[str] = []
            skipped_conflicts: list[str] = []
            conflict_items: list[dict] = []
            executed_chunks = 0

            for part in chunked(ids, step):
                to_move = list(part)
                policy_json: str | None = None

                try:
                    if check_conflict:
                        chk = self.check_move_conflicts(part, target_cid)
                        if chk["has_conflict"]:
                            conflict_items.extend(chk["conflict_items"])
                            c_fids: set[str] = chk["conflict_fids"]
                            if on_conflict == "abort":
                                raise BatchConflictError(
                                    f"移动目标 cid={target_cid} 存在同名冲突 ({len(c_fids) or len(chk['conflict_items'])} 项)，已中止",
                                    conflict_fids=c_fids,
                                    conflict_items=chk["conflict_items"],
                                )
                            if on_conflict == "skip":
                                if c_fids:
                                    skipped_conflicts.extend([fid for fid in part if fid in c_fids])
                                    to_move = [fid for fid in part if fid not in c_fids]
                                else:
                                    # 115 返回了有冲突但未返回逐项 fid：宁可跳过整批也不盲目覆盖
                                    skipped_conflicts.extend(part)
                                    to_move = []
                            elif on_conflict in NATIVE_CONFLICT_POLICIES:
                                targets = sorted(c_fids) if c_fids else part
                                policy_json = json.dumps(
                                    {fid: {"action": on_conflict} for fid in targets},
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                )

                    if not to_move:
                        continue

                    if policy_json is not None:
                        payload: dict[str, Any] = {f"fid[{i}]": fid for i, fid in enumerate(to_move)}
                        payload["pid"] = target_cid
                        payload["conflict_policy"] = policy_json
                        self._call("fs_move", self.client.fs_move, payload, idempotent=False)
                    else:
                        self._call("fs_move", self.client.fs_move, to_move, pid=target_cid, idempotent=False)
                    executed_chunks += 1
                    moved_fids.extend(to_move)
                    if on_chunk_done is not None:
                        on_chunk_done(list(to_move))
                except BudgetExceededError:
                    raise
                except Exception as exc:
                    if moved_fids or skipped_conflicts:
                        raise PartialBatchError(
                            f"batch_move 第 {executed_chunks + 1} 批失败（前 {len(moved_fids)} 项已移动）: {exc}",
                            partial_result={
                                "dry_run": False,
                                "dst_cid": target_cid,
                                "dst_path": norm_dst,
                                "requested": len(ids),
                                "moved": len(moved_fids),
                                "moved_fids": moved_fids,
                                "skipped_conflicts": skipped_conflicts,
                                "conflict_items": conflict_items,
                                "chunks": executed_chunks,
                            },
                            cause=exc,
                        ) from exc
                    raise

        return {
            "dry_run": False,
            "dst_cid": target_cid,
            "dst_path": norm_dst,
            "requested": len(ids),
            "moved": len(moved_fids),
            "moved_fids": moved_fids,
            "skipped_conflicts": skipped_conflicts,
            "conflict_items": conflict_items,
            "chunks": executed_chunks,
        }

    def batch_move_groups(
        self,
        groups: Mapping[str | int, Iterable[int | str]],
        *,
        base_pid: int | str = 0,
        check_conflict: bool = True,
        on_conflict: str = "skip",
        chunk_size: int = DEFAULT_MOVE_BATCH,
        dry_run: bool = False,
    ) -> list[dict[str, Any]]:
        """按目标目录分组串行批量移动（目标可以是目录路径 str 或目录 cid int）。"""
        results: list[dict[str, Any]] = []
        for dst, fids in groups.items():
            if isinstance(dst, int):
                res = self.batch_move(
                    fids, dst_cid=dst, check_conflict=check_conflict, on_conflict=on_conflict,
                    chunk_size=chunk_size, dry_run=dry_run,
                )
            else:
                res = self.batch_move(
                    fids, dst_path=str(dst), base_pid=base_pid, check_conflict=check_conflict,
                    on_conflict=on_conflict, chunk_size=chunk_size, dry_run=dry_run,
                )
            results.append(res)
        return results

    # ---------------------------------------------------------------- 3. 跨目录全局攒批改名

    def batch_rename(
        self,
        pairs: Mapping[int | str, str] | Iterable[tuple[int | str, str]],
        *,
        chunk_size: int = DEFAULT_RENAME_BATCH,
        old_names: Mapping[int | str, str] | None = None,
        allow_ext_change: bool = False,
        dry_run: bool = False,
        on_chunk_done=None,
    ) -> dict[str, Any]:
        """通过 fs_rename 跨目录全局攒批重命名（默认每批 1,000 个），带扩展名防截断校验。"""
        raw_items = list(pairs.items()) if isinstance(pairs, Mapping) else list(pairs)
        old_map = {str(k).strip(): str(v) for k, v in (old_names or {}).items()}

        dedup_map: dict[str, str] = {}
        unchanged = 0
        for raw_fid, raw_name in raw_items:
            fid = str(raw_fid).strip()
            new_name = str(raw_name)
            if not fid:
                raise ValueError("批量改名存在空 fid")
            if not new_name or not new_name.strip():
                raise ValueError(f"批量改名新名称不能为空: fid={fid}")
            if "/" in new_name or "\\" in new_name:
                raise ValueError(f"批量改名只接受文件名（不能含路径斜杠）: fid={fid} new_name={new_name!r}")

            if fid in old_map:
                old_name = old_map[fid]
                if old_name == new_name:
                    unchanged += 1
                    continue
                old_ext = extract_file_ext(old_name)
                new_ext = extract_file_ext(new_name)
                if old_ext and not allow_ext_change:
                    if not new_ext:
                        raise ValueError(
                            f"115 批量改名必须带上扩展名，否则会截断最后一个点号后的内容："
                            f"fid={fid} {old_name!r} -> {new_name!r}"
                        )
                    if new_ext.lower() != old_ext.lower():
                        raise ValueError(
                            f"115 批量改名不支持变更扩展名 ({old_ext} -> {new_ext})："
                            f"fid={fid} {old_name!r} -> {new_name!r}"
                        )

            dedup_map[fid] = new_name

        clean_pairs = list(dedup_map.items())
        step = min(max(1, int(chunk_size)), MAX_RENAME_BATCH)
        if dry_run:
            return {
                "dry_run": True,
                "requested": len(clean_pairs),
                "renamed": 0,
                "unchanged": unchanged,
                "chunks": (len(clean_pairs) + step - 1) // step if clean_pairs else 0,
            }

        renamed_fids: list[str] = []
        executed_chunks = 0
        total_chunks = (len(clean_pairs) + step - 1) // step if clean_pairs else 0
        t0 = time.monotonic()
        for part in chunked(clean_pairs, step):
            t1 = time.monotonic()
            try:
                self._call("fs_rename", self.client.fs_rename, part, idempotent=True)
            except BudgetExceededError:
                raise
            except Exception as exc:
                if renamed_fids:
                    raise PartialBatchError(
                        f"batch_rename 第 {executed_chunks + 1}/{total_chunks} 批失败（前 {len(renamed_fids)} 项已改名）: {exc}",
                        partial_result={
                            "dry_run": False,
                            "requested": len(clean_pairs),
                            "renamed": len(renamed_fids),
                            "renamed_fids": renamed_fids,
                            "unchanged": unchanged,
                            "chunks": executed_chunks,
                        },
                        cause=exc,
                    ) from exc
                raise
            executed_chunks += 1
            renamed_fids.extend(fid for fid, _ in part)
            if on_chunk_done is not None:
                on_chunk_done(list(part))
            if self.logger and total_chunks > 1:
                self.logger(
                    f"[batch rename] chunk {executed_chunks}/{total_chunks} "
                    f"renamed={len(renamed_fids)}/{len(clean_pairs)} ({time.monotonic() - t1:.1f}s / total {time.monotonic() - t0:.1f}s)"
                )

        return {
            "dry_run": False,
            "requested": len(clean_pairs),
            "renamed": len(renamed_fids),
            "renamed_fids": renamed_fids,
            "unchanged": unchanged,
            "chunks": executed_chunks,
        }

    # ---------------------------------------------------------------- 4. 串行批量删除

    def batch_delete(
        self,
        fids: Iterable[int | str],
        *,
        chunk_size: int = DEFAULT_DELETE_BATCH,
        dry_run: bool = False,
        on_chunk_done=None,
    ) -> dict[str, Any]:
        """通过 fs_delete 批量删除文件/目录（严格串行，与移动操作互斥）。"""
        ids = dedupe_ids(fids)
        step = max(1, int(chunk_size))
        if dry_run:
            return {
                "dry_run": True,
                "requested": len(ids),
                "deleted": 0,
                "deleted_fids": [],
                "chunks": (len(ids) + step - 1) // step if ids else 0,
            }
        if not ids:
            return {"dry_run": False, "requested": 0, "deleted": 0, "deleted_fids": [], "chunks": 0}

        deleted_fids: list[str] = []
        executed_chunks = 0
        total_chunks = (len(ids) + step - 1) // step
        t0 = time.monotonic()
        with self.serial_lock:
            for part in chunked(ids, step):
                t1 = time.monotonic()
                try:
                    self._call("fs_delete", self.client.fs_delete, part, idempotent=False)
                except BudgetExceededError:
                    raise
                except Exception as exc:
                    if deleted_fids:
                        raise PartialBatchError(
                            f"batch_delete 第 {executed_chunks + 1}/{total_chunks} 批失败（前 {len(deleted_fids)} 项已删除）: {exc}",
                            partial_result={
                                "dry_run": False,
                                "requested": len(ids),
                                "deleted": len(deleted_fids),
                                "deleted_fids": deleted_fids,
                                "chunks": executed_chunks,
                            },
                            cause=exc,
                        ) from exc
                    raise
                executed_chunks += 1
                deleted_fids.extend(part)
                if on_chunk_done is not None:
                    on_chunk_done(list(part))
                if self.logger and total_chunks > 1:
                    self.logger(
                        f"[batch delete] chunk {executed_chunks}/{total_chunks} "
                        f"deleted={len(deleted_fids)}/{len(ids)} ({time.monotonic() - t1:.1f}s / total {time.monotonic() - t0:.1f}s)"
                    )

        return {
            "dry_run": False,
            "requested": len(ids),
            "deleted": len(deleted_fids),
            "deleted_fids": deleted_fids,
            "chunks": executed_chunks,
        }

    # ---------------------------------------------------------------- 5. 批量计划执行

    def execute_plan(self, plan: Mapping[str, Any], *, dry_run: bool = True) -> dict[str, Any]:
        """按安全顺序执行结构化批量计划：mkdirs -> renames -> moves -> deletes（默认 dry_run）。

        {
          "base_pid": 0,
          "mkdirs": ["电影/2026", "剧集/新番"],
          "renames": [{"fid": "123", "old_name": "a.mkv", "new_name": "b.mkv"}],
          "moves": [{"dst_path": "待删除/洗版", "fids": ["456", "789"], "on_conflict": "skip"}],
          "deletes": ["111", "222"]
        }
        """
        base_pid = int(plan.get("base_pid") or 0)
        summary: dict[str, Any] = {"dry_run": dry_run, "mkdirs": {}, "renames": None, "moves": [], "deletes": None}

        mkdirs = plan.get("mkdirs") or []
        if mkdirs:
            summary["mkdirs"] = self.ensure_dirs(mkdirs, pid=base_pid, dry_run=dry_run)

        renames = plan.get("renames") or []
        if renames:
            pairs, old_names = parse_rename_entries(renames)
            summary["renames"] = self.batch_rename(pairs, old_names=old_names, dry_run=dry_run)

        for mv in plan.get("moves") or []:
            if not isinstance(mv, Mapping):
                raise ValueError(f"moves 条目必须是对象：{mv!r}")
            summary["moves"].append(
                self.batch_move(
                    mv.get("fids") or [],
                    dst_cid=mv.get("dst_cid"),
                    dst_path=mv.get("dst_path"),
                    base_pid=int(mv.get("base_pid", base_pid)),
                    check_conflict=bool(mv.get("check_conflict", True)),
                    on_conflict=str(mv.get("on_conflict") or "skip"),
                    chunk_size=int(mv.get("chunk_size") or DEFAULT_MOVE_BATCH),
                    dry_run=dry_run,
                )
            )

        deletes = plan.get("deletes") or []
        if deletes:
            summary["deletes"] = self.batch_delete(deletes, dry_run=dry_run)

        return summary


__all__ = [
    "P115BatchOps",
    "MAX_MKDIR_DEPTH",
    "MAX_MOVE_BATCH",
    "DEFAULT_MOVE_BATCH",
    "DEFAULT_CONFLICT_BATCH",
    "DEFAULT_RENAME_BATCH",
    "MAX_RENAME_BATCH",
    "DEFAULT_DELETE_BATCH",
    "VALID_CONFLICT_ACTIONS",
    "NATIVE_CONFLICT_POLICIES",
]
