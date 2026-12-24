# -*- coding: utf-8 -*-
"""api115 统一异常类型（明确区分不可重试业务错误、可重试网络/风控错误与部分成功批量错误）。"""

from __future__ import annotations

from typing import Any, Optional


class BatchError(RuntimeError):
    """115 API 不可自动重试的业务错误（如参数非法、目标不存在、重试耗尽等）。"""

    errno: str = ""  # 115 以 HTTP 2xx 正常返回的业务错误码；其他来源的错误一律留空


class BatchFatalError(BatchError):
    """需要立即停止任务的致命错误（如 Cookie 失效且无法自动续登）。"""


COOKIE_UNCONFIRMED = "暂时无法向 115 确认 Cookie 状态（网络、代理或 115 服务异常，不代表 Cookie 失效）"


class CookieUnconfirmedError(BatchFatalError):
    """没能从 115 得到关于登录状态的答复；任务照样中止，但不按登录失效处理。"""


class BatchConflictError(BatchError):
    """移动前检测到目标目录存在同名冲突，且冲突策略为 abort。"""

    def __init__(self, message: str, conflict_fids: set[str] | None = None, conflict_items: list[dict] | None = None):
        super().__init__(message)
        self.conflict_fids = set(conflict_fids or ())
        self.conflict_items = list(conflict_items or ())


class PartialBatchError(BatchError):
    """分块批量操作在中途失败时抛出，保留前面已成功分块的完整明细，防止丢失已变更记录。"""

    def __init__(
        self,
        message: str,
        *,
        partial_result: dict[str, Any],
        cause: Optional[Exception] = None,
    ):
        super().__init__(message)
        self.partial_result = dict(partial_result)
        self.cause = cause


class RetryableApiError(RuntimeError):
    """可进入风控暂停 / 退避重试流程的传输或协议层异常（不继承 BatchError）。"""


class HttpApiError(RetryableApiError):
    """HTTP 状态码异常（如 405/429 风控、5xx 服务端故障）或非 JSON 200 响应（如 HTML 验证码页）。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 0,
        url: str = "",
        body_snippet: str = "",
        non_json: bool = False,
    ):
        super().__init__(message)
        self.status_code = int(status_code or 0)
        self.url = str(url or "")
        self.body_snippet = str(body_snippet or "")
        self.non_json = bool(non_json)

    @property
    def is_rate_limited(self) -> bool:
        return self.status_code in (405, 429)

    @property
    def is_server_error(self) -> bool:
        return self.status_code >= 500


class BudgetExceededError(RuntimeError):
    """达到 P115Gate(max_calls=...) 调用预算上限，应在安全边界停机并提示续跑。"""


class CallAbortedError(BudgetExceededError):
    """调用方要求停下（暂停/终止），本次请求未发出。"""


class RecycleOpenRequiredError(BatchError):
    """回收站写操作（还原 / 彻底删除 / 清空）需要官方 OpenAPI 授权，当前账号未就绪。"""


__all__ = [
    "BatchError",
    "BatchFatalError",
    "COOKIE_UNCONFIRMED",
    "CookieUnconfirmedError",
    "BatchConflictError",
    "PartialBatchError",
    "RetryableApiError",
    "HttpApiError",
    "BudgetExceededError",
    "CallAbortedError",
    "RecycleOpenRequiredError",
]
