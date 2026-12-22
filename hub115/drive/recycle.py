# -*- coding: utf-8 -*-
"""
115 回收站服务混入类（RecycleMixin，由 DriveService 继承，主账号与全部已添加 115 账号共享）。

安全边界：
  - recycle_delete / recycle_clear 入口强制消费一次性 PinGrant（绑定 action 与 provider），
    未经 RecyclePinStore.verify() 签发凭据无法进入 115 删除/清空接口；
  - 写操作走 _write_lane + OpenAPI 通道；纯 Cookie 账号仅允许只读浏览，不提供 Cookie 清空以防混淆官方密码；
  - 还原操作不要求安全密码，完成后通过 notify_cloud_changed 刷新受影响父目录缓存。
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Iterable
from typing import Any, Optional

from api115 import (
    PartialBatchError,
    RB_MAX_LIMIT,
    RB_OP_MAX,
    RecycleOpenRequiredError,
    validate_tids,
)

from ..vault.pin import PinGrant, RecyclePinError

_RB_META_MAX = 5000


class RecycleMixin:
    """为 DriveService 提供 115 回收站浏览、还原、定点彻底删除与清空能力。"""

    @property
    def provider(self) -> str:
        return str(self._provider)

    def _init_recycle_state(self) -> None:
        self._rb_meta_lock = threading.Lock()
        # tid -> (parent_cid, is_dir, name)
        self._rb_meta: OrderedDict[str, tuple[str, bool, str]] = OrderedDict()

    def _ensure_rb_meta(self) -> tuple[threading.Lock, OrderedDict[str, tuple[str, bool, str]]]:
        if not hasattr(self, "_rb_meta_lock") or not hasattr(self, "_rb_meta"):
            self._init_recycle_state()
        return self._rb_meta_lock, self._rb_meta

    def _remember_rb_items(self, items: Iterable[dict[str, Any]]) -> None:
        lk, meta = self._ensure_rb_meta()
        with lk:
            for it in items:
                tid = str(it.get("id") or "").strip()
                if not tid:
                    continue
                meta[tid] = (
                    str(it.get("cid") or "").strip(),
                    bool(it.get("is_dir")),
                    str(it.get("name") or ""),
                )
                meta.move_to_end(tid)
                while len(meta) > _RB_META_MAX:
                    meta.popitem(last=False)

    def _forget_rb_items(self, tids: Iterable[str]) -> list[tuple[str, Optional[tuple[str, bool, str]]]]:
        lk, meta = self._ensure_rb_meta()
        out: list[tuple[str, Optional[tuple[str, bool, str]]]] = []
        with lk:
            for tid in tids:
                out.append((tid, meta.pop(str(tid), None)))
        return out

    def _clear_rb_meta(self) -> None:
        lk, meta = self._ensure_rb_meta()
        with lk:
            meta.clear()

    def recycle_assert_writable(self) -> None:
        """在消耗安全密码尝试次数前，预检当前 115 账号 OpenAPI 是否可用（避免不可写时白扣尝试次数）。"""
        from .service import DriveError

        self._raise_if_cooldown()
        acfg = self._account_cfg()
        if bool(acfg.get("cookie_only")):
            raise DriveError(
                "当前账号已开启纯 Cookie 模式（cookie_only=true），不支持回收站写操作；请关闭 cookie_only 后重试",
                status=409,
                extra={"code": "RB_OPEN_REQUIRED"},
            )
        with self._write_lane.acquire():
            self._raise_if_cooldown()
            try:
                api, _ = self._ensure_client("write")
                has_open = bool(api.has_open or api.ensure_open_client())
            except DriveError:
                raise
            except Exception as exc:
                raise self._wrap_api_exc(exc) from exc
        if not has_open:
            raise DriveError(
                "当前账号 OpenAPI 未就绪，回收站还原/彻底删除/清空需重新验证账号以签发 OpenAPI 授权",
                status=409,
                extra={"code": "RB_OPEN_REQUIRED"},
            )

    def recycle_list(self, *, offset: int = 0, limit: int = 50) -> dict[str, Any]:
        """分页获取当前 115 账号回收站列表（OpenAPI 优先，自动降级 Cookie 只读浏览）。"""
        self._raise_if_cooldown()
        off = max(0, int(offset or 0))
        lim = max(1, min(int(limit or 50), RB_MAX_LIMIT))
        acfg = self._account_cfg()
        with self._read_lane.acquire():
            self._raise_if_cooldown()
            try:
                api, _ = self._ensure_client("read")
                res = api.recycle_list(offset=off, limit=lim)
            except Exception as exc:
                raise self._wrap_api_exc(exc) from exc

        items = list(res.get("items") or [])
        self._remember_rb_items(items)
        channel = str(res.get("channel") or "open")
        return {
            "items": items,
            "total": int(res.get("total") or 0),
            "offset": int(res.get("offset") or off),
            "limit": int(res.get("limit") or lim),
            "channel": channel,
            "can_write": channel == "open" and not bool(acfg.get("cookie_only")),
            "cookie_only": bool(acfg.get("cookie_only")),
            "rb_pass": bool(res.get("rb_pass")),
            "account_label": self._account_label,
            "provider": self._provider,
            "cooldown": self._cooldown_seconds(),
        }

    def recycle_revert(self, tids: Iterable[Any]) -> dict[str, Any]:
        """还原回收站选定条目至原位置（免密码；还原后通过 notify_cloud_changed 刷新父目录缓存）。"""
        from .service import DriveError

        try:
            ids = validate_tids(tids)
        except ValueError as exc:
            raise DriveError(str(exc), status=400, extra={"code": "RB_BAD_TIDS"}) from exc
        if len(ids) > RB_OP_MAX:
            raise DriveError(f"单次最多还原 {RB_OP_MAX} 项", status=400, extra={"code": "RB_TOO_MANY"})

        self._raise_if_cooldown()
        if self._is_master and self._is_external_busy():
            raise DriveError(
                "当前有整理或合并入库作业正在写入云盘，为防止目录冲突，请等待作业结束后再还原回收站文件",
                status=409,
                extra={"code": "RB_BUSY"},
            )

        done_ids: list[str] = []
        failed_ids: list[str] = []
        err_msg = ""
        with self._write_lane.acquire():
            self._raise_if_cooldown()
            try:
                api, _ = self._ensure_client("write")
                res = api.recycle_revert(ids)
                done_ids = list(res.get("done") or ids)
            except RecycleOpenRequiredError as exc:
                raise DriveError(str(exc), status=409, extra={"code": "RB_OPEN_REQUIRED"}) from exc
            except PartialBatchError as exc:
                pr = exc.partial_result or {}
                done_ids = [str(x) for x in (pr.get("done") or [])]
                failed_ids = [str(x) for x in (pr.get("failed") or [x for x in ids if x not in set(done_ids)])]
                err_msg = str(exc)
            except Exception as exc:
                raise self._wrap_api_exc(exc) from exc

        popped = self._forget_rb_items(done_ids)
        parents: list[str] = []
        seen_p: set[str] = set()
        unknown_parent = False
        for _tid, info in popped:
            pcid = str(info[0]).strip() if info else ""
            if pcid:
                if pcid not in seen_p:
                    seen_p.add(pcid)
                    parents.append(pcid)
            else:
                unknown_parent = True
        if (unknown_parent or failed_ids) and "0" not in seen_p:
            parents.append("0")

        if parents:
            try:
                self.notify_cloud_changed(
                    parents,
                    source="rb-revert-partial" if failed_ids else "rb-revert",
                )
            except Exception as exc_n:
                self._log(f"[hub115-drive] 回收站还原后缓存通知失败 ({self._provider}): {exc_n}")

        return {
            "ok": True,
            "requested": len(ids),
            "reverted": len(done_ids),
            "done": done_ids,
            "failed": failed_ids,
            "error": err_msg,
            "parents": parents,
            "emby_hint": bool(self._is_master),
        }

    def recycle_delete(self, tids: Iterable[Any], *, grant: PinGrant) -> dict[str, Any]:
        """定点彻底删除回收站条目（入口强制消费一次性 PinGrant；绝不触碰目录树缓存与本地 STRM）。"""
        from .service import DriveError

        if type(grant) is not PinGrant:
            raise RecyclePinError("缺少有效的安全验证授权凭据", status=403, code="PIN_GRANT_INVALID")
        grant.consume("rb_delete", self._provider)

        try:
            ids = validate_tids(tids)
        except ValueError as exc:
            raise DriveError(str(exc), status=400, extra={"code": "RB_BAD_TIDS"}) from exc
        if len(ids) > RB_OP_MAX:
            raise DriveError(f"单次最多彻底删除 {RB_OP_MAX} 项", status=400, extra={"code": "RB_TOO_MANY"})

        self._raise_if_cooldown()
        done_ids: list[str] = []
        failed_ids: list[str] = []
        err_msg = ""
        with self._write_lane.acquire():
            self._raise_if_cooldown()
            try:
                api, _ = self._ensure_client("write")
                res = api.recycle_delete(ids)
                done_ids = list(res.get("done") or ids)
            except RecycleOpenRequiredError as exc:
                raise DriveError(str(exc), status=409, extra={"code": "RB_OPEN_REQUIRED"}) from exc
            except PartialBatchError as exc:
                pr = exc.partial_result or {}
                done_ids = [str(x) for x in (pr.get("done") or [])]
                failed_ids = [str(x) for x in (pr.get("failed") or [x for x in ids if x not in set(done_ids)])]
                err_msg = str(exc)
            except Exception as exc:
                raise self._wrap_api_exc(exc) from exc

        self._forget_rb_items(done_ids)
        self._log(
            f"[hub115-recycle] 定点彻底删除 ({self._provider}): requested={len(ids)} deleted={len(done_ids)} failed={len(failed_ids)}"
        )
        return {
            "ok": True,
            "requested": len(ids),
            "deleted": len(done_ids),
            "done": done_ids,
            "failed": failed_ids,
            "error": err_msg,
        }

    def recycle_clear(self, *, grant: PinGrant) -> dict[str, Any]:
        """清空整个 115 回收站（入口强制消费一次性 PinGrant；绝不触碰目录树缓存与本地 STRM）。"""
        from .service import DriveError

        if type(grant) is not PinGrant:
            raise RecyclePinError("缺少有效的安全验证授权凭据", status=403, code="PIN_GRANT_INVALID")
        grant.consume("rb_clear", self._provider)

        self._raise_if_cooldown()
        with self._write_lane.acquire():
            self._raise_if_cooldown()
            try:
                api, _ = self._ensure_client("write")
                api.recycle_clear()
            except RecycleOpenRequiredError as exc:
                raise DriveError(str(exc), status=409, extra={"code": "RB_OPEN_REQUIRED"}) from exc
            except Exception as exc:
                raise self._wrap_api_exc(exc) from exc

        self._clear_rb_meta()
        self._log(f"[hub115-recycle] 已触发清空回收站 ({self._provider})")
        return {
            "ok": True,
            "cleared": True,
            "message": "已提交清空回收站请求，115 云端可能需要几秒到几分钟完成异步清理",
        }


__all__ = ["RecycleMixin"]
