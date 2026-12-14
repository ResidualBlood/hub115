# -*- coding: utf-8 -*-
"""
115 网盘生活事件（行为操作记录明细）纯标准库协议解析与分页迭代器。

协议说明（致敬 ChenyangGao/p115client 对 115 生活事件协议的开源探索）：
  - App 端接口（主用，无前 10,000 条 offset 上限）：GET https://proapi.115.com/{app}/behavior/detail
  - Web 端接口（备用/轻风控，offset+limit <= 10,000）：GET https://webapi.115.com/behavior/detail
  - 开启生活事件记录：POST https://life.115.com/api/1.0/web/1.0/calendar/recent_operations_setoption
  - 接口返回按时间倒序（新 -> 旧）；fetch_life_events 自动重叠去重、执行锁外翻页冷却，
    并按 int(id) 升序（旧 -> 新）输出，确保同批内“先建目录再传文件”“先移出再移回”语义正确。
"""

from __future__ import annotations

import html
import time
from collections.abc import Callable, Container, Mapping
from dataclasses import dataclass, field
from typing import Any, Optional

BEHAVIOR_TYPE_TO_NAME: dict[int, str] = {
    1: "upload_image_file",
    2: "upload_file",
    3: "star_image",
    4: "star_file",
    5: "move_image_file",
    6: "move_file",
    7: "browse_image",
    8: "browse_video",
    9: "browse_audio",
    10: "browse_document",
    11: "upload_media",
    14: "receive_files",
    17: "new_folder",
    18: "copy_folder",
    19: "folder_label",
    20: "folder_rename",
    22: "delete_file",
    23: "copy_file",
    24: "rename_file",
}
BEHAVIOR_NAME_TO_TYPE: dict[str, int] = {v: k for k, v in BEHAVIOR_TYPE_TO_NAME.items()}

# 浏览、星标、标签等非文件系统结构变更事件（跳过应用，但游标仍需越过其 id）
IGNORE_BEHAVIOR_TYPES: frozenset[int] = frozenset((3, 4, 7, 8, 9, 10, 19))
# 语义上必然为目录的事件类型
DIR_ONLY_TYPES: frozenset[int] = frozenset((17, 18, 20))
# 仅下发顶层目录事件、需要通过 pending_pull 补拉整棵子树的事件类型
SUBTREE_TYPES: frozenset[int] = frozenset((14, 18))
# 移动事件（若目录从监控根外移入，同样需要补拉整棵子树）
MOVE_TYPES: frozenset[int] = frozenset((5, 6))
DELETE_BEHAVIOR_TYPE: int = 22

LIFE_COOLDOWN_MIN: float = 5.0   # App 生活事件接口易风控，翻页冷却硬下限 >= 5 秒
WEB_COOLDOWN_MIN: float = 2.0    # Web 通道较宽松，翻页冷却 >= 2 秒
WEB_OFFSET_CAP: int = 10_000     # Web 通道最多翻前 10,000 条


@dataclass(frozen=True, slots=True)
class LifeEvent:
    id: int
    type: int
    file_id: str
    parent_id: str
    name: str
    sha1: str
    size: int
    pickcode: str
    update_time: int
    is_dir_hint: Optional[bool]  # True: 17/18/20；False: sha1 非空；None: 交由上层按树/后缀判型
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @property
    def type_name(self) -> str:
        return BEHAVIOR_TYPE_TO_NAME.get(self.type, f"type_{self.type}")


@dataclass
class LifeFetchResult:
    events: list[LifeEvent]      # 已去重、已剔除 IGNORE 类型，按 id 升序（旧 -> 新）
    max_id: int = 0              # 含 IGNORE 类型在内的最大事件 id（用于推进游标）
    max_time: int = 0            # 含 IGNORE 类型在内的最大事件时间
    pages: int = 0
    raw_count: int = 0
    truncated: bool = False      # 触及 max_pages 或 web offset 上限
    channel: str = "app"


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def normalize_life_event(raw: Mapping[str, Any]) -> Optional[LifeEvent]:
    """将 115 behavior/detail 单条原始记录规范化为 LifeEvent；缺少 id 或 file_id 时返回 None。"""
    if not isinstance(raw, Mapping):
        return None
    ev_id = _safe_int(raw.get("id"), 0)
    fid = str(raw.get("file_id") or raw.get("fid") or "").strip()
    if ev_id <= 0 or not fid:
        return None
    ev_type = _safe_int(raw.get("type"), 0)
    pid = str(raw.get("parent_id") or raw.get("pid") or "0").strip() or "0"
    raw_name = str(raw.get("file_name") or raw.get("name") or "")
    name = html.unescape(raw_name) if ("&" in raw_name and ";" in raw_name) else raw_name
    sha1 = str(raw.get("sha1") or "").strip().upper()
    if len(sha1) != 40:
        sha1 = ""
    size = max(0, _safe_int(raw.get("file_size") or raw.get("size"), 0))
    pc = str(raw.get("pick_code") or raw.get("pickcode") or "").strip()
    ut = max(0, _safe_int(raw.get("update_time") or raw.get("create_time"), 0))

    raw_cat = raw.get("file_category")
    if ev_type in DIR_ONLY_TYPES:
        is_dir_hint: Optional[bool] = True
    elif raw_cat is not None and str(raw_cat).strip() in ("0", "1"):
        is_dir_hint = str(raw_cat).strip() == "0"
    elif pc and pc[0] in ("f", "F"):
        is_dir_hint = True
    elif sha1 or ev_type in (1, 11, 23):
        is_dir_hint = False
    elif pc and pc[0].lower() in ("a", "b", "c", "d", "e"):
        is_dir_hint = False
    else:
        is_dir_hint = None

    return LifeEvent(
        id=ev_id,
        type=ev_type,
        file_id=fid,
        parent_id=pid,
        name=name,
        sha1=sha1,
        size=size,
        pickcode=pc,
        update_time=ut,
        is_dir_hint=is_dir_hint,
        raw=dict(raw),
    )


def fetch_life_events(
    fetch_page: Callable[[int, int], Mapping[str, Any]],
    *,
    from_id: int = 0,
    from_time: int = 0,
    first_limit: int = 64,
    page_limit: int = 1000,
    cooldown: float = LIFE_COOLDOWN_MIN,
    max_pages: int = 20,
    overlap: int = 8,
    offset_cap: int = 0,
    ignore_types: Optional[Container[int]] = IGNORE_BEHAVIOR_TYPES,
    channel: str = "app",
    sleep: Callable[[float], None] = time.sleep,
) -> LifeFetchResult:
    """
    分页拉取生活事件并去重排序（纯函数式翻页循环，cooldown 在 fetch_page 外部执行不占锁）：
      - 优先按 from_id（不含）中止；仅当 from_id <= 0 且 from_time > 0 时按 update_time < from_time 中止；
      - 翻页采用 overlap=8 回退策略：头部插入新事件按 id 去重，回收站还原导致列表左移也不漏页边界；
      - 返回 events 严格按 int(id) 升序排列（旧 -> 新）。
    """
    eff_first = max(1, min(1000, int(first_limit or 64)))
    eff_page = max(1, min(1000, int(page_limit or 1000)))
    eff_max_pages = max(1, int(max_pages or 20))
    eff_overlap = max(0, min(64, int(overlap or 0)))
    eff_cd = max(0.0, float(cooldown or 0.0))
    fid_stop = max(0, int(from_id or 0))
    ftime_stop = max(0, int(from_time or 0)) if fid_stop <= 0 else 0

    offset = 0
    limit = eff_first
    page = 0
    raw_count = 0
    max_id = 0
    max_time = 0
    truncated = False
    seen_ids: set[int] = set()
    collected: list[LifeEvent] = []

    while True:
        if offset_cap > 0 and offset >= offset_cap:
            truncated = True
            break
        req_limit = limit
        if offset_cap > 0 and offset + req_limit > offset_cap:
            req_limit = max(1, offset_cap - offset)

        resp = fetch_page(offset, req_limit)
        data = resp.get("data") if isinstance(resp, Mapping) else None
        lst = data.get("list") if isinstance(data, Mapping) else None
        if not isinstance(lst, list):
            lst = []

        page += 1
        raw_count += len(lst)
        stop = False
        for item in lst:
            ev = normalize_life_event(item)
            if ev is None:
                continue
            if fid_stop and ev.id <= fid_stop:
                stop = True
                break
            if ftime_stop and ev.update_time > 0 and ev.update_time < ftime_stop:
                stop = True
                break
            if ev.id in seen_ids:
                continue
            seen_ids.add(ev.id)
            if ev.id > max_id:
                max_id = ev.id
            if ev.update_time > max_time:
                max_time = ev.update_time
            if ignore_types is None or ev.type not in ignore_types:
                collected.append(ev)

        if stop or len(lst) < req_limit:
            break
        if page >= eff_max_pages:
            truncated = True
            break
        if offset_cap > 0 and offset + len(lst) >= offset_cap:
            truncated = True
            break

        step = max(1, len(lst) - eff_overlap)
        offset += step
        limit = eff_page
        if eff_cd > 0:
            sleep(eff_cd)

    collected.sort(key=lambda e: e.id)
    return LifeFetchResult(
        events=collected,
        max_id=max_id,
        max_time=max_time,
        pages=page,
        raw_count=raw_count,
        truncated=truncated,
        channel=channel,
    )


__all__ = [
    "BEHAVIOR_TYPE_TO_NAME",
    "BEHAVIOR_NAME_TO_TYPE",
    "IGNORE_BEHAVIOR_TYPES",
    "DIR_ONLY_TYPES",
    "SUBTREE_TYPES",
    "MOVE_TYPES",
    "DELETE_BEHAVIOR_TYPE",
    "LIFE_COOLDOWN_MIN",
    "WEB_COOLDOWN_MIN",
    "WEB_OFFSET_CAP",
    "LifeEvent",
    "LifeFetchResult",
    "normalize_life_event",
    "fetch_life_events",
]
