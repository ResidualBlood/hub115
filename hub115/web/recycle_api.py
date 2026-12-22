# -*- coding: utf-8 -*-
"""
115 回收站与本地 6 位安全密码 Web API 路由处理器（纯函数模块，主账号与已添加 115 账号同构复用）。

安全约定：
  - 严禁从 URL query 参数读取 pin，仅接受 POST JSON body 并在校验前立即从 body pop；
  - 校验顺序（参数不合法或 OpenAPI 不可用时不消耗密码尝试次数）：
      1) 校验 tids / confirm="CLEAR_ALL"；
      2) 校验 OpenAPI 可写（recycle_assert_writable）；
      3) RecyclePinStore.verify() 签发一次性 PinGrant；
      4) 调用 DriveService.recycle_delete / recycle_clear(grant=...)；
  - 所有安全密码错误严禁返回 HTTP 401（统一 400 / 403 / 409 / 428 / 429）。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Optional

from api115 import RB_MAX_LIMIT, RB_OP_MAX, validate_tids

from ..drive.service import DriveError, DriveService
from ..vault.pin import RecyclePinError


def _reject_pin_in_query(qs: Optional[Mapping[str, Any]]) -> None:
    if not qs:
        return
    for k in qs:
        if str(k).lower() in ("pin", "pin2", "old_pin"):
            raise RecyclePinError("安全密码不允许放在 URL 查询参数中", status=400, code="PIN_IN_QUERY")


def parse_tids(body: Mapping[str, Any]) -> list[str]:
    """严格解析并校验请求体中的 tids 列表，返回非空纯数字字符串列表（<= RB_OP_MAX）。"""
    raw = body.get("tids")
    if not isinstance(raw, list) or len(raw) == 0:
        raise DriveError("请至少选择 1 个回收站条目", status=400, extra={"code": "RB_EMPTY_TIDS"})
    try:
        ids = validate_tids(raw)
    except ValueError as exc:
        raise DriveError(str(exc), status=400, extra={"code": "RB_BAD_TIDS"}) from exc
    if len(ids) > RB_OP_MAX:
        raise DriveError(f"单次最多操作 {RB_OP_MAX} 项", status=400, extra={"code": "RB_TOO_MANY"})
    return ids


def handle_recycle_get(
    app: Any,
    drv: DriveService,
    sub: str,
    qs: Mapping[str, list[str]],
) -> dict[str, Any]:
    _reject_pin_in_query(qs)
    if sub != "list":
        raise DriveError("未知回收站查询接口", status=404, extra={"code": "RB_NOT_FOUND"})
    try:
        off = max(0, int((qs.get("offset") or ["0"])[0] or 0))
    except ValueError:
        off = 0
    try:
        lim = max(1, min(int((qs.get("limit") or ["50"])[0] or 50), RB_MAX_LIMIT))
    except ValueError:
        lim = 50
    res = drv.recycle_list(offset=off, limit=lim)
    return {"ok": True, **res, "pin": app.recycle_pin.status()}


def handle_recycle_post(
    app: Any,
    drv: DriveService,
    sub: str,
    body: dict[str, Any],
    *,
    qs: Optional[Mapping[str, Any]] = None,
    p115_aid: int = 0,
) -> dict[str, Any]:
    _reject_pin_in_query(qs)
    if not isinstance(body, dict):
        raise DriveError("请求体必须为 JSON 对象", status=400, extra={"code": "RB_BAD_BODY"})

    if sub == "revert":
        tids = parse_tids(body)
        res = drv.recycle_revert(tids)
        if int(p115_aid or 0) > 0 and hasattr(app, "p115_extra"):
            try:
                app.p115_extra.invalidate_listing(int(p115_aid))
            except Exception:
                pass
        return res

    if sub == "delete":
        pin = body.pop("pin", None)
        tids = parse_tids(body)
        drv.recycle_assert_writable()
        grant = app.recycle_pin.verify(pin, action="rb_delete", scope=drv.provider)
        return drv.recycle_delete(tids, grant=grant)

    if sub == "clear":
        pin = body.pop("pin", None)
        if str(body.get("confirm") or "") != "CLEAR_ALL":
            raise DriveError("清空回收站缺少确认标识 confirm=CLEAR_ALL", status=400, extra={"code": "RB_CONFIRM_REQUIRED"})
        drv.recycle_assert_writable()
        grant = app.recycle_pin.verify(pin, action="rb_clear", scope=drv.provider)
        return drv.recycle_clear(grant=grant)

    raise DriveError("未知回收站操作接口", status=404, extra={"code": "RB_NOT_FOUND"})


def handle_pin_get(app: Any, sub: str, *, qs: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    _reject_pin_in_query(qs)
    if sub != "status":
        raise RecyclePinError("未知安全密码接口", status=404, code="PIN_NOT_FOUND")
    return {"ok": True, "pin": app.recycle_pin.status()}


def handle_pin_post(
    app: Any,
    sub: str,
    body: dict[str, Any],
    *,
    qs: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    _reject_pin_in_query(qs)
    if not isinstance(body, dict):
        raise RecyclePinError("请求体必须为 JSON 对象", status=400, code="PIN_BAD_BODY")

    if sub == "setup":
        pin = body.pop("pin", None)
        pin2 = body.pop("pin2", None)
        st = app.recycle_pin.setup(pin, pin2)
        return {"ok": True, "pin": st}

    if sub == "change":
        old_pin = body.pop("old_pin", None)
        pin = body.pop("pin", None)
        pin2 = body.pop("pin2", None)
        st = app.recycle_pin.change(old_pin, pin, pin2)
        return {"ok": True, "pin": st}

    raise RecyclePinError("未知安全密码操作接口", status=404, code="PIN_NOT_FOUND")


__all__ = [
    "parse_tids",
    "handle_recycle_get",
    "handle_recycle_post",
    "handle_pin_get",
    "handle_pin_post",
]
