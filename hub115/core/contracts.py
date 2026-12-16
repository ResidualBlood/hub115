# -*- coding: utf-8 -*-
"""
Phase 2 扩展契约定义（仅类型与 Protocol 预留，Phase 1 不含实现）。

设计边界：
  - 大号仅用于冷库目录树同步、外挂字幕小文件读取、Phase 2 分享转存（share_send/share_cancel），
    以及面板手动触发的按需 MediaInfo 媒体探测（显式例外：受限于并发 <=2、每小时 <=30 次、单次上游 <=64 MiB，
    仅限用户在 Web 面板主动发起）；严禁大号承担任何 Emby 播放或自动化 Emby ffprobe 批量直链请求；
  - 小号池通过独立凭证、独立 P115Gate 与 P115AccountLock 提供 302 播放服务；
  - 按 (account_id, worker_pickcode, ua_fp) 在进程内存 LRU 缓存直链，原样透传请求方 User-Agent。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from api115.client import P115ApiClient


@dataclass(frozen=True, slots=True)
class ParsedStrmPath:
    """无 `?` 路径式 STRM 请求 `/d/{pickcode}/{sha1}/{encoded_filename}` 的解析结果。"""

    pickcode: str
    sha1: str               # 已归一化为 40 位大写十六进制
    raw_filename: str       # 未解码的原始文件名段
    decoded_filename: str   # URL 解码后的展示文件名


@dataclass(frozen=True, slots=True)
class MasterFileRef:
    """大号主索引文件引用（用于 Phase 2 鉴权与按需转存）。"""

    fid: str
    pickcode: str
    sha1: str
    size: int
    name: str


@dataclass(frozen=True, slots=True)
class WorkerFileRef:
    """小号池已就绪文件引用（用于直接申请 302 直链）。"""

    account_id: int
    sha1: str
    worker_fid: str
    worker_pickcode: str
    size: int


@dataclass(frozen=True, slots=True)
class DirectLink:
    """与来访 User-Agent 绑定的 115 下载直链缓存条目。"""

    url: str
    headers: Mapping[str, str]
    expires_at: float


class WorkerPoolProtocol(Protocol):
    """小号池调度与健康状态管理契约。"""

    def find_ready(self, sha1: str) -> WorkerFileRef | None:
        """按 40 位大写 SHA-1 查找任一健康小号中已就绪的副本。"""
        ...

    def pick_for_transfer(self, size: int) -> int | None:
        """按权重、并发转存数与空间水位选出最闲健康小号，返回 account_id；无可用小号返回 None。"""
        ...

    def client_for(self, account_id: int) -> "P115ApiClient":
        """返回指定小号独占的 P115ApiClient 实例（独立凭证与独立 P115Gate）。"""
        ...

    def mark_unhealthy(self, account_id: int, reason: str, cooldown_s: float) -> None:
        """将异常小号置入冷却或失效状态并记录原因。"""
        ...

    def record_hit(self, ref: WorkerFileRef) -> None:
        """更新小号文件命中计数与最近访问时间（支撑空间水位 LRU 淘汰）。"""
        ...


class TransferStrategyProtocol(Protocol):
    """大号 -> 小号（或小号 -> 小号）按需转存策略契约。"""

    name: str  # 'share' | 'rapid'

    def transfer(self, src: MasterFileRef, account_id: int) -> WorkerFileRef:
        """将大号冷库文件按需转存至目标小号并登记 worker_files。"""
        ...

    def cleanup_pending(self) -> int:
        """启动或定期扫描 transfer_jobs 中 cleanup_pending 任务，补做取消分享善后。"""
        ...


class DirectLinkResolverProtocol(Protocol):
    """按来访 User-Agent 申请并缓存直链的解析器契约。"""

    def resolve(self, ref: WorkerFileRef, user_agent: str) -> DirectLink:
        """命中内存 LRU 直接返回；未命中则由对应小号透传 user_agent 调用 get_download_url。"""
        ...

    def invalidate(self, account_id: int, worker_pickcode: str | None = None) -> None:
        """摘除指定小号单文件或整号的全部直链缓存。"""
        ...


__all__ = [
    "ParsedStrmPath",
    "MasterFileRef",
    "WorkerFileRef",
    "DirectLink",
    "WorkerPoolProtocol",
    "TransferStrategyProtocol",
    "DirectLinkResolverProtocol",
]
