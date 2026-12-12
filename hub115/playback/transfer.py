# -*- coding: utf-8 -*-
"""
Phase 2 纯 115 4.0 秒传引擎（不含分享兜底，支持可选中转护盾小号 Relay Shield）：
  - 若存在健康的 relay 中转小号：
      1) 先查 relay 的 account_files；未命中则 大号 -> 中转小号 秒传 1 次（pct 100 单 IP 读几 KB Range）；
      2) 再由 中转小号 -> 目标小号 秒传（大号 0 请求）；
  - 若未配置中转小号且 require_relay=false：
      直接 大号 -> 目标小号 秒传（pct 100 单 IP 读几 KB Range）；
  - 单飞去重：同 (account_id, sha1) 并发到达仅执行 1 次秒传。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional

from api115 import (
    BatchError,
    BatchFatalError,
    P115ApiClient,
    P115Gate,
    create_client,
    download_range_bytes,
)

from ..core.config import HubConfig
from ..core.contracts import DirectLink, MasterFileRef
from ..core.db import connect, transaction, utc_now_iso
from .accounts import AccountInfo, AccountManager
from .links import NegativeCache, SlidingLinkCache

LogFn = Callable[[str], None]
_MISSING_MSG_HINTS = ("不存在", "已删除", "未找到", "not found", "404")
_DIR_MISSING_HINTS = ("目录不存在", "目标目录", "cid不存在", "parent")


class TransferError(RuntimeError):
    """秒传失败（云端缺失、目标账号不可用、未满足强制中转或秒传协议返回非 2 状态）。"""


class SourceMissingError(TransferError):
    """源账号（大号或中转号）对应文件已缺失，无法读取 sign_check 校验区间。"""


class TransferQuotaError(TransferError):
    """触发单日/每分钟秒传配额限流（HTTP 429）。"""


class _XferFlight:
    __slots__ = ("event", "result", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Optional[tuple[str, str, str]] = None
        self.error: Optional[BaseException] = None


class RapidTransferEngine:
    def __init__(
        self,
        cfg: HubConfig,
        accounts: AccountManager,
        neg_cache: NegativeCache,
        *,
        logger: Optional[LogFn] = None,
    ):
        self.cfg = cfg
        self.accounts = accounts
        self.neg_cache = neg_cache
        self.logger = logger
        self._master_lock = threading.Lock()
        self._master_api: Optional[P115ApiClient] = None
        self._master_gate: Optional[P115Gate] = None
        self._flight_lock = threading.Lock()
        self._flights: dict[tuple[int, str], _XferFlight] = {}
        # 缓存大号/中转号用于 sign_check 的直链，同一部片秒传到多个小号时大号仅需 1 次 download_url
        self._range_link_cache = SlidingLinkCache(max_entries=1024, ttl_seconds=1200.0)
        # (account_id, sha1) -> 60s 未命中负缓存，避免 L3 重试期反复打 shasearch
        self._miss_lock = threading.Lock()
        self._shasearch_miss: dict[tuple[int, str], float] = {}
        # 异步合并 touch_account_file 写入，彻底移出播放热路径防止被 STRM 同步锁阻塞
        self._touch_lock = threading.Lock()
        self._pending_touches: dict[tuple[int, str], tuple[int, str]] = {}
        self._stop_evt = threading.Event()
        self._touch_thread = threading.Thread(target=self._touch_flush_loop, name="hub115-touch-flush", daemon=True)
        self._touch_thread.start()

    def _log(self, msg: str) -> None:
        if self.logger:
            self.logger(msg)

    def _touch_flush_loop(self) -> None:
        while not self._stop_evt.wait(8.0):
            self.flush_touches()

    def flush_touches(self) -> None:
        with self._touch_lock:
            if not self._pending_touches:
                return
            batch = list(self._pending_touches.items())
            self._pending_touches.clear()
        try:
            conn = connect(self.cfg.db_path, readonly=False)
            try:
                conn.execute("PRAGMA busy_timeout = 500")
                with transaction(conn):
                    conn.executemany(
                        "UPDATE account_files SET hit_count = hit_count + ?, last_used_at = ? "
                        "WHERE account_id = ? AND sha1 = ?",
                        [(cnt, ts, aid, sha1) for (aid, sha1), (cnt, ts) in batch],
                    )
            finally:
                conn.close()
        except Exception:
            # 尽力而为：遇写锁丢弃本次计数，绝不阻塞播放或堆积内存
            pass

    def get_master_client(self) -> P115ApiClient:
        with self._master_lock:
            if self._master_api is not None:
                return self._master_api
            api, gate = create_client(
                cookie_path=self.cfg.account.cookie_path,
                auth_cookie_path=self.cfg.account.auth_cookie_path,
                open_token_path=self.cfg.account.open_token_path,
                open_app_id=self.cfg.account.open_app_id,
                cookie_only=self.cfg.account.cookie_only,
                rate=self.cfg.proxy.rate,
                max_calls=0,
                timeout=12.0,
                call_log_path=str(self.cfg.log_dir / "proxy_master_calls.jsonl"),
                logger=self._log,
            )
            self._master_api = api
            self._master_gate = gate
            return api

    def reset_master_client(self) -> None:
        """主账号 Cookie 更换后释放旧客户端缓存，下次按需重新加载最新 Cookie 与 OpenAPI 令牌。"""
        with self._master_lock:
            if self._master_gate is not None:
                try:
                    self._master_gate.close()
                except Exception:
                    pass
                self._master_gate = None
            self._master_api = None
        self._range_link_cache.invalidate()

    def close(self) -> None:
        self._stop_evt.set()
        self.flush_touches()
        self.reset_master_client()

    # ---------------------------------------------------------------- 副本表读写
    def lookup_account_file(self, account_id: int, sha1: str) -> Optional[tuple[str, str]]:
        if not self.cfg.db_path.is_file():
            return None
        conn = connect(self.cfg.db_path, readonly=True)
        try:
            row = conn.execute(
                "SELECT pickcode, file_id FROM account_files WHERE account_id = ? AND sha1 = ? AND state = 'ready' LIMIT 1",
                (int(account_id), str(sha1).upper()),
            ).fetchone()
            if row is None:
                return None
            return str(row["pickcode"]), str(row["file_id"])
        finally:
            conn.close()

    def touch_account_file(self, account_id: int, sha1: str) -> None:
        key = (int(account_id), str(sha1).upper())
        now = utc_now_iso()
        with self._touch_lock:
            prev = self._pending_touches.get(key)
            self._pending_touches[key] = ((prev[0] + 1) if prev else 1, now)

    def remove_account_file(self, account_id: int, sha1: str) -> None:
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            with transaction(conn):
                conn.execute(
                    "DELETE FROM account_files WHERE account_id = ? AND sha1 = ?",
                    (int(account_id), str(sha1).upper()),
                )
        finally:
            conn.close()

    def _save_account_file(
        self,
        account_id: int,
        ref: MasterFileRef,
        *,
        file_id: str,
        pickcode: str,
        source_kind: str,
    ) -> None:
        now = utc_now_iso()
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            with transaction(conn):
                conn.execute(
                    "INSERT INTO account_files("
                    "account_id, sha1, file_id, pickcode, size, name, source_kind, state, created_at, last_used_at, hit_count"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, 'ready', ?, ?, 1) "
                    "ON CONFLICT(account_id, sha1) DO UPDATE SET "
                    "file_id=excluded.file_id, pickcode=excluded.pickcode, size=excluded.size, "
                    "name=excluded.name, source_kind=excluded.source_kind, state='ready', "
                    "last_used_at=excluded.last_used_at",
                    (int(account_id), ref.sha1.upper(), str(file_id), str(pickcode), int(ref.size), ref.name, source_kind, now, now),
                )
        finally:
            conn.close()

    # ---------------------------------------------------------------- 挑选健康中转护盾小号
    def _pick_relay(self, sha1: str, exclude_id: int) -> Optional[AccountInfo]:
        now_iso = utc_now_iso()
        all_relays = [
            a
            for a in self.accounts.list_accounts(kinds=("relay",))
            if a.enabled and a.state == "active" and a.id != exclude_id
        ]
        if not all_relays:
            return None
        healthy = [
            a for a in all_relays
            if a.fail_streak < 3 and (not a.cooldown_until or a.cooldown_until <= now_iso)
        ]
        not_cooling = [a for a in all_relays if not a.cooldown_until or a.cooldown_until <= now_iso]
        relays = healthy or not_cooling or all_relays
        # 优先已有该 sha1 副本的中转小号（0 大号请求）
        for r in relays:
            if self.lookup_account_file(r.id, sha1) is not None:
                return r
        relays.sort(key=lambda a: (a.cooldown_until or "", a.fail_streak, a.total_dispatches, a.id))
        return relays[0]

    def _is_shasearch_miss_cached(self, account_id: int, sha1_u: str) -> bool:
        now = time.monotonic()
        with self._miss_lock:
            exp = self._shasearch_miss.get((int(account_id), sha1_u))
            if exp is None:
                return False
            if exp <= now:
                self._shasearch_miss.pop((int(account_id), sha1_u), None)
                return False
            return True

    def _mark_shasearch_miss(self, account_id: int, sha1_u: str, ttl: float = 60.0) -> None:
        now = time.monotonic()
        with self._miss_lock:
            if len(self._shasearch_miss) > 4096:
                self._shasearch_miss = {k: v for k, v in self._shasearch_miss.items() if v > now}
            self._shasearch_miss[(int(account_id), sha1_u)] = now + ttl

    def _ensure_dst_cache_dir(self, dst_acc: AccountInfo, dst_api: P115ApiClient) -> str:
        rel = dst_acc.cache_dir_path.lstrip("/")
        dst_cid = dst_api.ensure_dir(rel, pid="0") if rel else "0"
        conn = connect(self.cfg.db_path, readonly=False)
        try:
            with transaction(conn):
                conn.execute(
                    "UPDATE accounts SET cache_dir_cid=?, updated_at=? WHERE id=?",
                    (str(dst_cid), utc_now_iso(), dst_acc.id),
                )
        finally:
            conn.close()
        self.accounts.invalidate_account_cache()
        return str(dst_cid)

    # ---------------------------------------------------------------- 核心单步秒传
    def _do_single_rapid(
        self,
        *,
        src_api: P115ApiClient,
        src_pickcode: str,
        src_label: str,
        dst_acc: AccountInfo,
        dst_api: P115ApiClient,
        ref: MasterFileRef,
        source_kind: str,
    ) -> tuple[str, str]:
        if not ref.sha1 or len(ref.sha1) != 40 or ref.size <= 0:
            raise TransferError(f"主索引缺少有效 SHA-1 或文件大小，无法秒传: {ref.name}")

        dst_cid = dst_acc.cache_dir_cid or self._ensure_dst_cache_dir(dst_acc, dst_api)
        range_acc_key = f"range:{source_kind}:{src_label}"

        def _fetch_src_link() -> DirectLink:
            url_obj = src_api.get_download_url(src_pickcode, user_agent="Mozilla/5.0", strict=True)
            url_str = str(url_obj or "").strip()
            if not url_str or not url_str.startswith(("http://", "https://")):
                raise RuntimeError(f"源账号未返回有效直链 (pickcode={src_pickcode})")
            return DirectLink(
                url=url_str,
                headers=dict(getattr(url_obj, "headers", None) or {"user-agent": "Mozilla/5.0"}),
                expires_at=time.monotonic() + 1200.0,
            )

        def _read_range(sign_check: str) -> bytes:
            try:
                link, _hit = self._range_link_cache.get_or_fetch(
                    account_key=range_acc_key,
                    account_name=src_label,
                    pickcode=src_pickcode,
                    sha1=ref.sha1.upper(),
                    file_name=ref.name,
                    user_agent="Mozilla/5.0",
                    client_type="range",
                    fetcher=_fetch_src_link,
                )
                try:
                    return download_range_bytes(link.url, sign_check, headers=link.headers, timeout=10.0)
                except Exception as dl_exc:
                    # 缓存直链偶发 403/过期时自动失效并重新取链一次
                    if "403" in str(dl_exc) or "410" in str(dl_exc):
                        self._range_link_cache.invalidate(account_key=range_acc_key, pickcode=src_pickcode)
                        link2, _ = self._range_link_cache.get_or_fetch(
                            account_key=range_acc_key,
                            account_name=src_label,
                            pickcode=src_pickcode,
                            sha1=ref.sha1.upper(),
                            file_name=ref.name,
                            user_agent="Mozilla/5.0",
                            client_type="range",
                            fetcher=_fetch_src_link,
                        )
                        return download_range_bytes(link2.url, sign_check, headers=link2.headers, timeout=10.0)
                    raise
            except FileNotFoundError as exc:
                self._range_link_cache.invalidate(account_key=range_acc_key, pickcode=src_pickcode)
                if source_kind == "master":
                    self.neg_cache.put(ref.sha1.upper(), f"源盘文件不存在: {exc}", file_name=ref.name)
                raise SourceMissingError(f"源账号({src_label}) 文件不存在，无法完成秒传校验: {exc}") from exc
            except Exception as exc:
                msg_l = str(exc).lower()
                if any(k in msg_l for k in _MISSING_MSG_HINTS):
                    self._range_link_cache.invalidate(account_key=range_acc_key, pickcode=src_pickcode)
                    if source_kind == "master":
                        self.neg_cache.put(ref.sha1.upper(), f"源盘文件不存在: {exc}", file_name=ref.name)
                    raise SourceMissingError(f"源账号({src_label}) 文件不存在，无法完成秒传校验: {exc}") from exc
                raise

        def _invoke_rapid(pid_val: str) -> dict[str, Any]:
            return dst_api.rapid_upload(
                filename=ref.name,
                sha1=ref.sha1.upper(),
                filesize=ref.size,
                pid=pid_val,
                read_range_fn=_read_range,
            )

        try:
            res = _invoke_rapid(dst_cid)
        except BatchFatalError as exc:
            self.accounts.mark_auth_failed(dst_acc.id, str(exc))
            raise TransferError(f"目标账号 {dst_acc.name}({dst_acc.uid_masked}) 鉴权失效: {exc}") from exc
        except SourceMissingError:
            raise
        except BatchError as exc:
            msg_s = str(exc)
            # 若目标小号秒存目录被手工删除，自动重建一次目录再试
            if any(k in msg_s.lower() for k in _DIR_MISSING_HINTS):
                try:
                    dst_cid = self._ensure_dst_cache_dir(dst_acc, dst_api)
                    res = _invoke_rapid(dst_cid)
                except Exception as exc2:
                    self.accounts.mark_failure(dst_acc.id, str(exc2))
                    raise TransferError(f"秒传至 {dst_acc.name} 失败 ({src_label} -> {dst_acc.name}): {exc2}") from exc2
            elif "status=1" in msg_s or "未命中" in msg_s:
                self.neg_cache.put(ref.sha1.upper(), f"115 服务端未命中秒传 ({msg_s})", file_name=ref.name)
                raise TransferError(f"115 秒传未命中（不做分享兜底）: {msg_s}") from exc
            else:
                self.accounts.mark_failure(dst_acc.id, msg_s)
                raise TransferError(f"秒传至 {dst_acc.name} 失败 ({src_label} -> {dst_acc.name}): {exc}") from exc
        except Exception as exc:
            self.accounts.mark_failure(dst_acc.id, str(exc))
            raise TransferError(f"秒传至 {dst_acc.name} 失败 ({src_label} -> {dst_acc.name}): {exc}") from exc

        if not res.get("reuse") or not res.get("pickcode"):
            msg = res.get("statusmsg") or f"status={res.get('status')} code={res.get('statuscode')}"
            if int(res.get("status") or 0) == 1:
                self.neg_cache.put(ref.sha1.upper(), f"115 服务端未命中秒传 ({msg})", file_name=ref.name)
            raise TransferError(f"115 秒传未命中（不做分享兜底）: {msg}")

        pc = str(res["pickcode"])
        fid = str(res.get("file_id") or "")
        self._save_account_file(dst_acc.id, ref, file_id=fid, pickcode=pc, source_kind=source_kind)
        self._log(f"[transfer] 秒传成功 {src_label} -> {dst_acc.name}({dst_acc.uid_masked}) pc={pc} file={ref.name}")
        # 后台异步检查配额 LRU 清理，不阻塞起播
        threading.Thread(
            target=self.accounts.evict_quota_if_needed,
            args=(dst_acc.id, dst_api),
            daemon=True,
        ).start()
        return pc, fid

    # ---------------------------------------------------------------- 全域 SHA-1 探测（0 秒传、0 大号请求）
    def _probe_account_sha1(
        self,
        acc: AccountInfo,
        api: P115ApiClient,
        ref: MasterFileRef,
        *,
        penalize_on_error: bool = True,
    ) -> Optional[tuple[str, str]]:
        """调用 GET /files/shasearch 探测目标账号全盘任意目录是否已有该 SHA-1 文件。"""
        sha1_u = ref.sha1.upper()
        if len(sha1_u) != 40:
            return None
        if self._is_shasearch_miss_cached(acc.id, sha1_u):
            return None
        t0 = time.monotonic()
        try:
            hit = api.find_by_sha1(sha1_u)
        except BatchFatalError as exc:
            self.accounts.mark_auth_failed(acc.id, str(exc))
            raise TransferError(f"账号 {acc.name}({acc.uid_masked}) 鉴权失效: {exc}") from exc
        except Exception as exc:
            # 探测报错（如风控/网络异常）绝不静默降级为“未命中”去盲目打大号秒传；后台预热不累计账号失败冷却
            if penalize_on_error:
                self.accounts.mark_failure(acc.id, f"shasearch 异常: {exc}")
            raise TransferError(f"账号 {acc.name}({acc.uid_masked}) 全域 SHA-1 探测失败: {exc}") from exc
        ms = int((time.monotonic() - t0) * 1000)
        if not hit:
            self._mark_shasearch_miss(acc.id, sha1_u, ttl=60.0)
            self._log(f"[probe] 全域 SHA1 探测未命中 acc={acc.name}({acc.uid_masked}) sha1={sha1_u[:8]}.. ms={ms}")
            return None
        pc = str(hit.get("pickcode") or "").strip()
        fid = str(hit.get("file_id") or "").strip()
        if not pc or not fid:
            return None
        # source_kind='scan' 表示小号原有存量文件（满足表约束且永不被 LRU 配额清理删除）
        self._save_account_file(acc.id, ref, file_id=fid, pickcode=pc, source_kind="scan")
        self._log(
            f"[probe] 全域 SHA1 探测命中（0 秒传）acc={acc.name}({acc.uid_masked}) "
            f"pc={pc} ms={ms} file={hit.get('name') or ref.name}"
        )
        return pc, fid

    def _singleflight(
        self,
        fkey: tuple[int, str],
        fn: Callable[[], tuple[str, str, str]],
    ) -> tuple[tuple[str, str, str], bool]:
        """按 (account_id, sha1) 单飞去重，返回 ((pc, fid, tier), was_follower)。"""
        leader = False
        flight: Optional[_XferFlight] = None
        with self._flight_lock:
            existing = self._flights.get(fkey)
            if existing is not None:
                flight = existing
            else:
                flight = _XferFlight()
                self._flights[fkey] = flight
                leader = True

        if not leader:
            assert flight is not None
            flight.event.wait(timeout=45.0)
            if flight.error is not None:
                raise flight.error
            if flight.result is not None:
                return (flight.result[0], flight.result[1], "HIT"), True
            raise TransferError("等待并发探测/秒传超时")

        assert flight is not None
        try:
            res_tuple = fn()
            flight.result = res_tuple
            return res_tuple, False
        except BaseException as exc:
            flight.error = exc
            raise
        finally:
            with self._flight_lock:
                self._flights.pop(fkey, None)
            flight.event.set()

    def _ensure_on_relay(
        self,
        ref: MasterFileRef,
        relay: AccountInfo,
        relay_api: P115ApiClient,
        *,
        preprobed: Optional[tuple[str, str]] = None,
    ) -> tuple[str, str, bool]:
        """单飞确保文件存在于中转护盾号上，防止多目标号并发触发重复 O2R 造成大号多调与副本孤儿。"""
        sha1_u = ref.sha1.upper()
        if preprobed is not None:
            return preprobed[0], preprobed[1], False
        hit = self.lookup_account_file(relay.id, sha1_u)
        if hit is not None:
            self.touch_account_file(relay.id, sha1_u)
            return hit[0], hit[1], False

        def _work() -> tuple[str, str, str]:
            hit2 = self.lookup_account_file(relay.id, sha1_u)
            if hit2 is not None:
                return hit2[0], hit2[1], "HIT"
            probed = self._probe_account_sha1(relay, relay_api, ref)
            if probed is not None:
                return probed[0], probed[1], "PROBE"
            master_api = self.get_master_client()
            r_pc, r_fid = self._do_single_rapid(
                src_api=master_api,
                src_pickcode=ref.pickcode,
                src_label="大号",
                dst_acc=relay,
                dst_api=relay_api,
                ref=ref,
                source_kind="master",
            )
            self.accounts.mark_ok(relay.id, dispatched=True)
            return r_pc, r_fid, "O2R"

        (r_pc, r_fid, r_tier), _ = self._singleflight((relay.id, sha1_u), _work)
        return r_pc, r_fid, (r_tier == "O2R")

    # ---------------------------------------------------------------- 对外入口（带单飞、全域探测与可选 Relay 中转）
    def ensure_on_account(
        self,
        ref: MasterFileRef,
        target_acc: AccountInfo,
        target_api: P115ApiClient,
        *,
        require_relay: bool = False,
        before_transfer_fn: Optional[Callable[[], None]] = None,
    ) -> tuple[str, str, str]:
        """
        确保 ref 存在于 target_acc 中，返回 (worker_pickcode, worker_fid, tier)。
        三层漏斗：
          1. 本地 account_files 缓存命中 -> 'HIT'（0 请求）
          2. 目标账号全域 /files/shasearch 探测 -> 'PROBE'（~50ms，0 秒传，0 大号请求；有中转号时双号并行探测省 1 RTT）
          3. 确认全盘不存在后再走纯 115 4.0 秒传 -> 'O2T' / 'R2T' / 'O2R+R2T'
        """
        sha1_u = ref.sha1.upper()
        hit = self.lookup_account_file(target_acc.id, sha1_u)
        if hit is not None:
            self.touch_account_file(target_acc.id, sha1_u)
            return hit[0], hit[1], "HIT"

        def _work() -> tuple[str, str, str]:
            hit2 = self.lookup_account_file(target_acc.id, sha1_u)
            if hit2 is not None:
                return hit2[0], hit2[1], "HIT"

            relay = self._pick_relay(sha1_u, exclude_id=target_acc.id)
            relay_api: Optional[P115ApiClient] = None
            relay_preprobed: Optional[tuple[str, str]] = None

            # 若配置了中转护盾号且中转号本地无记录，并发探测目标号与中转号（独立闸门），节省 1 次往返
            if relay is not None and self.lookup_account_file(relay.id, sha1_u) is None:
                try:
                    relay_api = self.accounts.get_client(relay.id)
                except Exception:
                    relay_api = None
                if relay_api is not None:
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        f_tgt = pool.submit(self._probe_account_sha1, target_acc, target_api, ref)
                        f_rel = pool.submit(self._probe_account_sha1, relay, relay_api, ref)
                        probed = f_tgt.result()
                        try:
                            relay_preprobed = f_rel.result()
                        except Exception:
                            relay_preprobed = None
                else:
                    probed = self._probe_account_sha1(target_acc, target_api, ref)
            else:
                probed = self._probe_account_sha1(target_acc, target_api, ref)

            if probed is not None:
                return probed[0], probed[1], "PROBE"

            # 3) 确认目标账号全盘确实没有该文件，才检查防穿透负缓存与秒传限流配额
            neg_reason = self.neg_cache.get(sha1_u)
            if neg_reason is not None:
                raise TransferError(f"防穿透保护锁定中（{neg_reason}），请在修复后于面板清除负缓存")
            if before_transfer_fn is not None:
                before_transfer_fn()

            if relay is not None:
                if relay_api is None:
                    relay_api = self.accounts.get_client(relay.id)
                r_pc, _r_fid, used_master = self._ensure_on_relay(
                    ref, relay, relay_api, preprobed=relay_preprobed
                )
                try:
                    t_pc, t_fid = self._do_single_rapid(
                        src_api=relay_api,
                        src_pickcode=r_pc,
                        src_label=f"中转:{relay.name}",
                        dst_acc=target_acc,
                        dst_api=target_api,
                        ref=ref,
                        source_kind="relay",
                    )
                except SourceMissingError:
                    # 仅确认是中转源副本确实丢失时才核实并重补 O2R（目标号异常绝不误删中转副本）
                    if not used_master:
                        still_there = None
                        try:
                            still_there = relay_api.find_by_sha1(sha1_u)
                        except Exception:
                            still_there = None
                        if still_there and still_there.get("pickcode"):
                            r_pc = str(still_there["pickcode"])
                            self._save_account_file(
                                relay.id, ref, file_id=str(still_there.get("file_id") or ""), pickcode=r_pc, source_kind="scan"
                            )
                        else:
                            self.remove_account_file(relay.id, sha1_u)
                            r_pc, _r_fid, used_master = self._ensure_on_relay(ref, relay, relay_api)
                        t_pc, t_fid = self._do_single_rapid(
                            src_api=relay_api,
                            src_pickcode=r_pc,
                            src_label=f"中转:{relay.name}",
                            dst_acc=target_acc,
                            dst_api=target_api,
                            ref=ref,
                            source_kind="relay",
                        )
                    else:
                        raise
                tier = "O2R+R2T" if used_master else "R2T"
                return t_pc, t_fid, tier

            if require_relay:
                raise TransferError("已开启强制中转护盾模式，但当前没有可用的中转小号（请在账号池添加 relay 角色小号）")
            master_api = self.get_master_client()
            t_pc, t_fid = self._do_single_rapid(
                src_api=master_api,
                src_pickcode=ref.pickcode,
                src_label="大号",
                dst_acc=target_acc,
                dst_api=target_api,
                ref=ref,
                source_kind="master",
            )
            return t_pc, t_fid, "O2T"

        try:
            res_tuple, _ = self._singleflight((target_acc.id, sha1_u), _work)
            return res_tuple
        except TransferQuotaError:
            # 若作为 follower 收到 leader 用户的配额超限，以自身配额再独立尝试一次（不连坐无辜用户）
            res_tuple2, was_follower = self._singleflight((target_acc.id, sha1_u), _work)
            if was_follower:
                raise
            return res_tuple2


__all__ = ["TransferError", "SourceMissingError", "TransferQuotaError", "RapidTransferEngine"]
