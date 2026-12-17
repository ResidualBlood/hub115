# -*- coding: utf-8 -*-
"""
115 媒体整理安全护栏（API 入口预检与子进程 worker 内双重执行）。

规则：
  - 严禁直接整理 115 根目录（cid=0）；
  - 严禁直接整理已启用的 Emby 映射根目录或其祖先目录（保护整体媒体库结构）；
  - 本期为原地整理模式（out_cid == scan_cid），仅在当前目录及子目录内洗版与整理，不跨库对比；
  - P4 删除与 P6 清理空目录阶段永不删除 scan_cid / out_cid / 受保护映射根及树外节点。
"""

from __future__ import annotations

import re
from typing import Any, Callable, Optional

from ..core.config import HubConfig
from ..core.db import connect
from ..drive.scope import MappingScopeInfo, check_protected_node, load_mapping_scopes, resolve_dir_scope
from ..drive.service import DriveError

_CID_RE = re.compile(r"^\d{1,20}$", re.ASCII)


class TidyError(DriveError):
    """媒体整理领域错误（继承 DriveError，由 Web 服务器自动映射 HTTP status 与 extra）。"""


def validate_tidy_cid(raw: Any, *, field: str = "scan_cid") -> str:
    s = str(raw if raw is not None else "").strip()
    if not s or not _CID_RE.match(s):
        raise TidyError(f"非法的目录 CID ({field}): {raw!r}", status=400)
    cid = str(int(s))
    if cid == "0":
        raise TidyError("禁止直接整理 115 根目录（cid=0），请进入具体子文件夹后再发起整理", status=403)
    return cid


def _load_scopes_safe(cfg: HubConfig) -> list[MappingScopeInfo]:
    if cfg.db_path.is_file():
        conn = connect(cfg.db_path, readonly=True)
        try:
            return load_mapping_scopes(conn, cfg)
        finally:
            conn.close()
    return load_mapping_scopes(None, cfg)


def inspect_tidy_scope(
    cfg: HubConfig,
    scan_cid: str,
    *,
    ancestors: list[tuple[str, str]],
) -> dict[str, Any]:
    """
    结合 115 目录祖先链与 hub115 映射列表做安全作用域预检。
    ancestors 格式：[(cid, name), ...]（自根到当前目录，不含根目录 0 或含均可）。
    """
    cid = validate_tidy_cid(scan_cid, field="scan_cid")
    path_nodes = [{"cid": str(c), "name": str(n)} for c, n in ancestors if str(c) != "0" and str(n)]
    cloud_path = "/" + "/".join(n["name"] for n in path_nodes) if path_nodes else f"cid:{cid}"

    scopes = _load_scopes_safe(cfg)
    dir_scope = resolve_dir_scope(scopes, cfg, cid, path_nodes)
    prot_reason = check_protected_node(
        scopes,
        cid=cid,
        full_path=cloud_path if cloud_path.startswith("/") else "",
        is_dir=True,
    )

    blockers: list[str] = []
    warnings: list[str] = []
    controlled = bool(dir_scope.get("controlled"))
    mp_name = str(dir_scope.get("mapping") or "")
    mp_label = str(dir_scope.get("label") or "")

    if prot_reason:
        blockers.append(f"{prot_reason}，请进入其具体子目录再执行媒体整理")
    elif controlled:
        warnings.append(
            f"当前目录位于 Emby 映射「{mp_label or mp_name}」内部："
            "本次仅原地整理当前目录及子目录内的云端文件（目录内相互洗版，不跨库对比、不自动联动 STRM / Emby）。"
        )

    return {
        "scan": {
            "cid": cid,
            "path": cloud_path,
            "mapping": mp_name,
            "label": mp_label,
            "controlled": controlled,
            "protected": bool(prot_reason),
            "protected_reason": prot_reason or "",
        },
        "mode": "inplace",
        "blockers": blockers,
        "warnings": warnings,
    }


def make_delete_guard(
    *,
    scan_cid: str,
    out_cid: str,
    protected_cids: set[str],
    allowed_file_fids: Optional[set[str]] = None,
    allowed_dir_cids: Optional[set[str]] = None,
) -> Callable[[str, str], bool]:
    """生成传入 P115Executor(guard_fn=...) 的删除/删空目录最后防线回调。"""
    forbidden = {str(scan_cid), str(out_cid), "0"} | {str(c) for c in protected_cids if c}

    def _guard(op_kind: str, target_id: str) -> bool:
        tid = str(target_id or "").strip()
        if not tid or tid in forbidden:
            return False
        if op_kind == "rmdir":
            if allowed_dir_cids is not None and tid not in allowed_dir_cids:
                return False
            return True
        if op_kind == "delete_file":
            if allowed_file_fids is not None and tid not in allowed_file_fids:
                return False
            return True
        return True

    return _guard


def collect_protected_cids(cfg: HubConfig) -> set[str]:
    """收集所有已启用映射根 CID，供删除守卫兜底排除。"""
    out: set[str] = set()
    for sc in _load_scopes_safe(cfg):
        if sc.enabled and sc.cloud_cid:
            out.add(str(sc.cloud_cid))
    return out
