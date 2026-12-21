# -*- coding: utf-8 -*-
"""
多 115 账号独立浏览、CRUD、下载与 MediaInfo 支撑服务（P115ExtraBrowseService）。
每个额外 115 账号拥有完全独立的 P115ApiClient / P115Gate / 凭据目录，与主账号互不干扰。
"""

from __future__ import annotations

import os
import secrets
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional

from api115 import create_client, parse_cookie_meta, write_cookie_atomic

from .registry import P115AccountRuntime, P115ExtraAccountRegistry, P115ExtraError

LogFn = Callable[[str], None]
_LIST_CACHE_TTL = 15.0
_LIST_CACHE_MAX = 256
_DL_TOKEN_TTL = 1800.0


def _extract_profile(api: Any, cookie_str: str) -> dict[str, Any]:
    meta = parse_cookie_meta(str(cookie_str or "").strip())
    uid = str((meta[0] if isinstance(meta, (tuple, list)) and meta else (meta.get("uid") if isinstance(meta, dict) else "")) or "").strip()
    user_name = ""
    vip_label = ""
    sp_total = 0
    sp_remain = 0
    try:
        info = api.get_user_info() or {}
        d = info.get("data") if isinstance(info.get("data"), dict) else info
        uid = str(d.get("user_id") or d.get("uid") or uid).strip()
        user_name = str(d.get("user_name") or d.get("name") or "").strip()
        vi = d.get("vip_info") if isinstance(d.get("vip_info"), dict) else {}
        vip_label = str(vi.get("level_name") or vi.get("name") or d.get("vip_name") or "").strip()
        sp = d.get("rt_space_info") if isinstance(d.get("rt_space_info"), dict) else (d.get("space_info") if isinstance(d.get("space_info"), dict) else {})
        if isinstance(sp.get("all_total"), dict):
            sp_total = int(sp["all_total"].get("size") or 0)
        if isinstance(sp.get("all_remain"), dict):
            sp_remain = int(sp["all_remain"].get("size") or 0)
        elif isinstance(sp.get("all_use"), dict) and sp_total > 0:
            sp_remain = max(0, sp_total - int(sp["all_use"].get("size") or 0))
    except Exception:
        pass
    if sp_total <= 0:
        try:
            sp2 = api.get_space_info() or {}
            sp_total = int(sp2.get("total") or 0)
            sp_remain = int(sp2.get("remain") or 0)
        except Exception:
            pass
    return {
        "uid": uid,
        "user_name": user_name,
        "vip_label": vip_label,
        "space_total": sp_total,
        "space_remain": sp_remain,
        "open_ready": bool(getattr(api, "has_open", False)),
    }


def _norm_item(it: dict[str, Any]) -> dict[str, Any]:
    is_dir = bool(it.get("is_dir"))
    nm = str(it.get("name") or "")
    ext = "" if is_dir else os.path.splitext(nm)[1].lower()
    return {
        "id": str(it.get("id") or it.get("fid") or ""),
        "parent_id": str(it.get("parent_id") or it.get("pid") or "0"),
        "name": nm,
        "is_dir": is_dir,
        "size": 0 if is_dir else max(0, int(it.get("size") or 0)),
        "mtime": max(0, int(it.get("mtime") or 0)),
        "pickcode": str(it.get("pickcode") or ""),
        "sha1": str(it.get("sha1") or "").upper(),
        "ext": ext,
    }


class P115ExtraBrowseService:
    """挂载 115 副账号客户端连接池 + 浏览/写操作/下载令牌/MediaInfo 探测。"""

    def __init__(self, registry: P115ExtraAccountRegistry, *, logger: Optional[LogFn] = None):
        self._reg = registry
        self._logger = logger
        self._lock = threading.Lock()
        self._clients: dict[int, tuple[Any, Any, int]] = {}
        self._gen: dict[int, int] = {}
        self._ls_cache: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
        self._dl_tokens: dict[str, tuple[int, str, str, int, float]] = {}

    def verify_cookie(self, cookie_str: str, *, rate: float = 2.0) -> dict[str, Any]:
        ck = str(cookie_str or "").strip()
        if not ck:
            return {"ok": False, "error": "Cookie 不能为空"}
        t0 = time.monotonic()
        tmp_d = tempfile.mkdtemp(prefix="hub115_p115chk_")
        gate = None
        try:
            ck_p = Path(tmp_d) / "cookies-115.txt"
            auth_p = Path(tmp_d) / "cookies-115-auth.txt"
            tok_p = Path(tmp_d) / "open-token-115.json"
            write_cookie_atomic(ck_p, ck)
            api, gate = create_client(
                cookie_path=ck_p,
                auth_cookie_path=auth_p,
                open_token_path=tok_p,
                cookie_only=False,
                rate=max(0.5, min(3.0, float(rate or 2.0))),
                max_calls=0,
                retries=1,
                timeout=15.0,
                logger=self._logger,
            )
            prof = _extract_profile(api, ck)
            if not prof.get("uid"):
                return {"ok": False, "error": "无法识别该 Cookie 对应的 115 账号（可能已过期）"}
            ms = round((time.monotonic() - t0) * 1000.0, 1)
            return {"ok": True, "profile": prof, "stages": {"verify_ms": ms}}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            if gate is not None:
                try:
                    gate.close()
                except Exception:
                    pass
            try:
                import shutil
                shutil.rmtree(tmp_d, ignore_errors=True)
            except Exception:
                pass

    def get_client(self, account_id: int) -> tuple[Any, Any, P115AccountRuntime]:
        aid = int(account_id)
        with self._lock:
            pub = self._reg.get_account_public(aid)
            if pub is None:
                raise P115ExtraError(f"未找到挂载的 115 账号 (id={aid})", status=404)
            if not pub.get("enabled"):
                raise P115ExtraError(f"115 账号「{pub['name']}」已停用", status=403)
            hit = self._clients.get(aid)
            cur_gen = self._gen.get(aid, 0)
            if hit is not None and hit[2] == cur_gen:
                d = self._reg.cred_dir_for(aid)
                rt_fast = P115AccountRuntime(
                    id=aid,
                    name=str(pub["name"]),
                    uid="",
                    user_name=str(pub.get("user_name") or ""),
                    vip_label=str(pub.get("vip_label") or ""),
                    cookie="",
                    cred_dir=d,
                    cookie_path=d / "cookies-115.txt",
                    auth_cookie_path=d / "cookies-115-auth.txt",
                    open_token_path=d / "open-token-115.json",
                    rate=float(pub.get("rate") or 2.0),
                    space_total=int(pub.get("space_total") or 0),
                    space_remain=int(pub.get("space_remain") or 0),
                    status=str(pub.get("status") or "unknown"),
                    last_error=str(pub.get("last_error") or ""),
                    enabled=bool(pub.get("enabled")),
                )
                return hit[0], hit[1], rt_fast
        rt = self._reg.get_account_runtime(aid)
        if not rt.enabled:
            raise P115ExtraError(f"115 账号「{rt.name}」已停用", status=403)
        api, gate = create_client(
            cookie_path=rt.cookie_path,
            auth_cookie_path=rt.auth_cookie_path,
            open_token_path=rt.open_token_path,
            cookie_only=False,
            rate=max(0.5, min(3.0, float(rt.rate or 2.0))),
            max_calls=0,
            retries=2,
            timeout=20.0,
            logger=self._logger,
        )
        with self._lock:
            now_gen = self._gen.get(aid, 0)
            old = self._clients.get(aid)
            if now_gen != cur_gen:
                # 建连期间账号已更新/删除，丢弃过期客户端避免覆盖新凭据
                try:
                    gate.close()
                except Exception:
                    pass
                if old is not None and old[2] == now_gen:
                    return old[0], old[1], rt
                raise P115ExtraError("账号凭据已更新，请重试当前操作", status=409)
            if old is not None:
                try:
                    gate.close()
                except Exception:
                    pass
                return old[0], old[1], rt
            self._clients[aid] = (api, gate, now_gen)
        return api, gate, rt

    def invalidate_account(self, account_id: int) -> None:
        aid = int(account_id)
        with self._lock:
            self._gen[aid] = self._gen.get(aid, 0) + 1
            pair = self._clients.pop(aid, None)
            for k in [k for k in self._ls_cache if k[0] == aid]:
                self._ls_cache.pop(k, None)
        if pair is not None:
            try:
                pair[1].close()
            except Exception:
                pass

    def invalidate_listing(self, account_id: int) -> None:
        aid = int(account_id)
        with self._lock:
            for k in [k for k in self._ls_cache if k[0] == aid]:
                self._ls_cache.pop(k, None)

    def close(self) -> None:
        with self._lock:
            pairs = list(self._clients.values())
            self._clients.clear()
            self._ls_cache.clear()
        for pair in pairs:
            try:
                pair[1].close()
            except Exception:
                pass

    def test_account(self, account_id: int) -> dict[str, Any]:
        t0 = time.monotonic()
        try:
            rt = self._reg.get_account_runtime(account_id)
            api, _, _ = self.get_client(account_id)
            prof = _extract_profile(api, rt.cookie)
            self._reg.update_status(account_id, status="ok", last_error="", profile=prof)
            ms = round((time.monotonic() - t0) * 1000.0, 1)
            return {"ok": True, "profile": prof, "stages": {"verify_ms": ms}}
        except Exception as exc:
            self._reg.update_status(account_id, status="error", last_error=str(exc))
            return {"ok": False, "error": str(exc)}

    def list_dir(
        self,
        account_id: int,
        cid: str = "0",
        *,
        offset: int = 0,
        limit: int = 100,
        order: str = "file_name",
        asc: bool = True,
        dirs_only: bool = False,
        q: str = "",
        refresh: bool = False,
    ) -> dict[str, Any]:
        aid = int(account_id)
        cid_s = str(cid or "0").strip() or "0"
        if not cid_s.isdigit():
            raise P115ExtraError(f"非法目录 CID: {cid_s!r}", status=400)
        off = max(0, int(offset or 0))
        lim = max(1, min(int(limit or 100), 200))
        eff_order = order if order in ("file_name", "file_size", "user_utime", "file_type") else "file_name"
        kw = str(q or "").strip().casefold()
        cache_key = (aid, cid_s, off, lim, eff_order, bool(asc), bool(dirs_only))
        now = time.monotonic()
        if not refresh and not kw:
            with self._lock:
                hit = self._ls_cache.get(cache_key)
            if hit is not None and (now - hit[0]) < _LIST_CACHE_TTL:
                return dict(hit[1])

        api, _, rt = self.get_client(aid)
        try:
            page = api.list_dir_page(
                cid_s,
                offset=off,
                limit=lim,
                order=eff_order,
                asc=bool(asc),
                dirs_only=bool(dirs_only),
            )
        except FileNotFoundError as exc:
            raise P115ExtraError(f"目录不存在 (cid={cid_s})", status=404) from exc
        except Exception as exc:
            raise P115ExtraError(f"读取 115 目录失败: {exc}", status=502) from exc

        items = [_norm_item(x) for x in (page.get("items") or [])]
        total_cnt = int(page.get("count") or len(items))
        if kw:
            matched = [x for x in items if kw in x["name"].casefold()]
            # 当前页未覆盖全目录时，有界翻扫最多 5 页（1000 项）避免搜索漏掉后续页条目
            scanned = off + len(items)
            if total_cnt > scanned and off == 0:
                max_scan_pages = 4
                page_lim = 200
                cur_off = len(items)
                for _ in range(max_scan_pages):
                    if cur_off >= total_cnt:
                        break
                    try:
                        p_more = api.list_dir_page(
                            cid_s,
                            offset=cur_off,
                            limit=page_lim,
                            order=eff_order,
                            asc=bool(asc),
                            dirs_only=bool(dirs_only),
                        )
                    except Exception:
                        break
                    more_raw = p_more.get("items") or []
                    if not more_raw:
                        break
                    for x in more_raw:
                        ni = _norm_item(x)
                        if kw in ni["name"].casefold():
                            matched.append(ni)
                    cur_off += len(more_raw)
                    if len(more_raw) < page_lim:
                        break
            items = matched
            total_cnt = len(items)
        out = {
            "account_id": aid,
            "account_name": rt.name,
            "cid": cid_s,
            "path": list(page.get("path") or []),
            "count": total_cnt,
            "offset": off,
            "limit": lim,
            "items": items,
        }
        if not kw:
            with self._lock:
                self._ls_cache[cache_key] = (now, out)
                if len(self._ls_cache) > _LIST_CACHE_MAX:
                    for k in sorted(self._ls_cache, key=lambda kk: self._ls_cache[kk][0])[: len(self._ls_cache) - _LIST_CACHE_MAX]:
                        self._ls_cache.pop(k, None)
        return dict(out)

    def get_item_info(self, account_id: int, fid: str) -> dict[str, Any]:
        api, _, rt = self.get_client(account_id)
        try:
            info = api.get_item_info(str(fid))
        except FileNotFoundError as exc:
            raise P115ExtraError("目标不存在", status=404) from exc
        except Exception as exc:
            raise P115ExtraError(f"读取详情失败: {exc}", status=502) from exc
        info["account_id"] = int(account_id)
        info["account_name"] = rt.name
        return info

    def mkdir(self, account_id: int, parent_cid: str, name: str) -> dict[str, Any]:
        api, _, _ = self.get_client(account_id)
        try:
            new_cid = api.mkdir(str(name or "").strip(), str(parent_cid or "0").strip() or "0", exist_ok=False)
        except FileExistsError as exc:
            raise P115ExtraError(str(exc) or "文件夹已存在", status=409) from exc
        except ValueError as exc:
            raise P115ExtraError(str(exc), status=400) from exc
        except Exception as exc:
            raise P115ExtraError(f"新建文件夹失败: {exc}", status=502) from exc
        self.invalidate_listing(account_id)
        return {"ok": True, "cid": str(new_cid)}

    def rename(self, account_id: int, fid: str, new_name: str, *, allow_ext_change: bool = False) -> dict[str, Any]:
        api, _, _ = self.get_client(account_id)
        try:
            res = api.batch_rename([(str(fid), str(new_name).strip())], allow_ext_change=bool(allow_ext_change))
        except ValueError as exc:
            raise P115ExtraError(str(exc), status=400) from exc
        except Exception as exc:
            raise P115ExtraError(f"重命名失败: {exc}", status=502) from exc
        self.invalidate_listing(account_id)
        return {"ok": True, "result": res}

    def move(self, account_id: int, fids: list[str], dst_cid: str) -> dict[str, Any]:
        api, _, _ = self.get_client(account_id)
        try:
            res = api.batch_move([str(x) for x in fids], str(dst_cid or "0").strip() or "0", check_conflict=True)
        except Exception as exc:
            raise P115ExtraError(f"移动失败: {exc}", status=502) from exc
        self.invalidate_listing(account_id)
        return {"ok": True, "cloud": {"done": list(res.get("moved_fids") or []), "skipped_conflicts": list(res.get("skipped_conflicts") or [])}}

    def copy(self, account_id: int, fids: list[str], dst_cid: str) -> dict[str, Any]:
        api, _, _ = self.get_client(account_id)
        try:
            res = api.batch_copy([str(x) for x in fids], str(dst_cid or "0").strip() or "0")
        except Exception as exc:
            raise P115ExtraError(f"复制失败: {exc}", status=502) from exc
        self.invalidate_listing(account_id)
        return {"ok": True, "cloud": {"done": list(res.get("copied_fids") or [])}}

    def delete(self, account_id: int, fids: list[str]) -> dict[str, Any]:
        api, _, _ = self.get_client(account_id)
        try:
            res = api.batch_delete([str(x) for x in fids])
        except Exception as exc:
            raise P115ExtraError(f"删除失败: {exc}", status=502) from exc
        self.invalidate_listing(account_id)
        return {"ok": True, "cloud": {"done": list(res.get("deleted_fids") or [])}}

    def make_download_link(self, account_id: int, fid: str) -> dict[str, Any]:
        info = self.get_item_info(account_id, fid)
        if info.get("is_dir"):
            raise P115ExtraError("暂不支持直接下载整个文件夹", status=400)
        pc = str(info.get("pickcode") or "").strip()
        if not pc:
            raise P115ExtraError("该文件缺少 Pickcode，无法获取下载链接", status=400)
        tok = secrets.token_urlsafe(24)
        exp = time.monotonic() + _DL_TOKEN_TTL
        nm = str(info.get("name") or fid)
        sz = int(info.get("size") or 0)
        with self._lock:
            now = time.monotonic()
            for k in [k for k, v in self._dl_tokens.items() if now >= v[4]]:
                self._dl_tokens.pop(k, None)
            self._dl_tokens[tok] = (int(account_id), pc, nm, sz, exp)
        return {"url": f"/api/p115/{int(account_id)}/dl/{tok}", "name": nm, "size": sz}

    def consume_download_token(self, account_id: int, token: str) -> Optional[tuple[int, str, str, int]]:
        with self._lock:
            hit = self._dl_tokens.get(str(token))
            if hit is None or hit[0] != int(account_id) or time.monotonic() >= hit[4]:
                return None
            return hit[0], hit[1], hit[2], hit[3]


__all__ = ["P115ExtraBrowseService"]
