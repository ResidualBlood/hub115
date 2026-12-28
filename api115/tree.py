# -*- coding: utf-8 -*-
"""
115 低频全量目录树导出器（P115TreeLoader）与可持久化快照（P115TreeSnapshot）。

设计特点：
  - 文件全量平铺：走官方 OpenAPI fs_files_open (show_dir=0, cur=0, 1,150/页，自带 40 位 SHA-1 / 大小 / pickcode)
  - 子目录全量平铺：走 Cookie 高倍效 download_folders_app (5,000 目录/页)
  - 偶发父目录缺失：按去重 parent_id 调 OpenAPI get_dir_ancestors 自动回补祖先链
  - 快照支持 .json / .json.gz 序列化，纯标准库，可在 Python 3.10+ 离线加载
"""

from __future__ import annotations

import gzip
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from .errors import BatchError, BatchFatalError

_NOT_FOUND_ERRNOS: frozenset[str] = frozenset({"20018", "50003", "50028", "50038"})


def _is_not_found_err(exc: Exception) -> bool:
    if isinstance(exc, FileNotFoundError):
        return True
    if isinstance(exc, BatchFatalError):
        return False
    if isinstance(exc, BatchError):
        errno = str(getattr(exc, "errno", "") or "").strip()
        if errno in _NOT_FOUND_ERRNOS:
            return True
        msg = str(exc)
        if "20018" in msg or "文件不存在" in msg or "已删除" in msg:
            return True
    return False

VROOT = os.path.join(os.path.abspath(os.sep), "__p115__")


def escape_seg(name: str) -> str:
    """防止极少数 115 文件/目录名包含路径分隔符导致虚拟路径错层（原名保留在节点属性中）。"""
    return str(name or "").replace("\\", "＼").replace("/", "／")


# 兼容旧内部命名
_escape_seg = escape_seg


def make_vpath(cloud_rel_parts: Iterable[str]) -> str:
    clean = [escape_seg(p) for p in cloud_rel_parts if p]
    return os.path.join(VROOT, *clean) if clean else VROOT


@dataclass(frozen=True, slots=True)
class DirNode:
    cid: str
    parent_cid: str
    name: str
    cloud_path: str  # 不含前导斜杠的完整 115 路径，如 "云下载/Show.S01"
    vpath: str


@dataclass
class P115TreeSnapshot:
    """可序列化为 .json / .json.gz 的 115 目录树快照（供离线分析、缓存、两阶段执行复用）。"""

    user_id: str
    scan_cid: str
    scan_path: str
    out_cid: str
    out_path: str
    dirs: list[dict[str, str]] = field(default_factory=list)                     # [{cid, pid, name, path}]
    files: list[dict[str, Any]] = field(default_factory=list)                    # [{fid, pid, name, size, sha1, pickcode, mtime, path}]
    out_dirs: list[dict[str, str]] = field(default_factory=list)                 # 可选输出库目录索引 [{cid, pid, name, path}]
    dst_listings: dict[str, list[dict[str, Any]]] = field(default_factory=dict)  # dst_cid -> files[]
    created_at: str = ""
    files_reported_count: int = 0
    schema_version: int = 1

    def save(self, out_path: str | Path) -> str:
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": self.schema_version,
            "created_at": self.created_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "user_id": self.user_id,
            "scan_cid": self.scan_cid,
            "scan_path": self.scan_path,
            "out_cid": self.out_cid,
            "out_path": self.out_path,
            "dirs": self.dirs,
            "files": self.files,
            "out_dirs": self.out_dirs,
            "dst_listings": self.dst_listings,
            "files_reported_count": int(self.files_reported_count or 0),
        }
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        tmp = p.with_name(f".{p.name}.tmp.{os.getpid()}")
        try:
            if str(p).endswith(".gz"):
                with gzip.open(tmp, "wb", compresslevel=6) as fp:
                    fp.write(raw)
            else:
                tmp.write_bytes(raw)
            os.replace(tmp, p)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return str(p)

    @classmethod
    def load(cls, path: str | Path) -> "P115TreeSnapshot":
        p = Path(path)
        if str(p).endswith(".gz"):
            with gzip.open(p, "rb") as fp:
                raw = json.loads(fp.read().decode("utf-8"))
        else:
            raw = json.loads(p.read_text(encoding="utf-8"))
        return cls(
            user_id=str(raw.get("user_id") or ""),
            scan_cid=str(raw.get("scan_cid") or "0"),
            scan_path=str(raw.get("scan_path") or ""),
            out_cid=str(raw.get("out_cid") or raw.get("scan_cid") or "0"),
            out_path=str(raw.get("out_path") or raw.get("scan_path") or ""),
            dirs=list(raw.get("dirs") or []),
            files=list(raw.get("files") or []),
            out_dirs=list(raw.get("out_dirs") or []),
            dst_listings=dict(raw.get("dst_listings") or {}),
            created_at=str(raw.get("created_at") or ""),
            files_reported_count=int(raw.get("files_reported_count") or 0),
            schema_version=int(raw.get("schema_version") or 1),
        )


def build_paths_from_nodes(
    root_cid: str,
    root_path: str,
    raw_dirs: list[dict[str, str]],
    extra_ancestors: Optional[dict[str, tuple[str, str]]] = None,
) -> dict[str, tuple[str, str, str]]:
    """
    从平铺目录列表重建 cid -> (parent_cid, name, cloud_path) 映射。
    cloud_path 统一为不含首尾斜杠的 115 完整路径。
    """
    parent_map: dict[str, tuple[str, str]] = {}
    for d in raw_dirs:
        did = str(d.get("id") or d.get("cid") or "").strip()
        pid = str(d.get("parent_id") or d.get("pid") or "").strip()
        nm = str(d.get("name") or "")
        if did and nm:
            parent_map[did] = (pid, nm)
    if extra_ancestors:
        for did, val in extra_ancestors.items():
            parent_map.setdefault(did, val)

    root_s = str(root_cid or "0").strip()
    root_clean = root_path.strip("/")
    resolved: dict[str, str] = {root_s: root_clean}

    def _resolve(cid: str, depth: int = 0) -> Optional[str]:
        if cid in resolved:
            return resolved[cid]
        if cid == "0":
            resolved["0"] = ""
            return ""
        if depth > 64 or cid not in parent_map:
            return None
        pid, nm = parent_map[cid]
        p_path = _resolve(pid, depth + 1)
        if p_path is None:
            return None
        full = f"{p_path}/{nm}" if p_path else nm
        resolved[cid] = full
        return full

    out: dict[str, tuple[str, str, str]] = {}
    if root_s != "0":
        r_name = root_clean.split("/")[-1] if root_clean else root_s
        r_pid = parent_map.get(root_s, ("0", r_name))[0]
        out[root_s] = (r_pid, r_name, root_clean)

    for did, (pid, nm) in parent_map.items():
        fp = _resolve(did)
        if fp is not None:
            out[did] = (pid, nm, fp)
    return out


# 兼容旧内部命名
_build_paths_from_nodes = build_paths_from_nodes


class P115TreeLoader:
    """
    基于 P115ApiClient 的低频目录树导出器：
      - 文件全量平铺：OpenAPI fs_files_open (show_dir=0, cur=0, 1,150/页，自带 SHA-1)
      - 子目录全量平铺：Cookie 高倍效 download_folders_app (5,000 目录/页)
      - 偶发父目录缺失：按去重 parent_id 调 OpenAPI get_dir_ancestors 自动补齐
    """

    def __init__(self, api_client: Any, logger: Any = None):
        self.api = api_client
        self.logger = logger

    def _log(self, msg: str) -> None:
        if self.logger:
            self.logger(msg)

    def _export_dir_index(self, root_cid: str, root_path: str) -> list[dict[str, str]]:
        raw_dirs = self.api.list_dirs_flat(root_cid)
        dir_map = build_paths_from_nodes(root_cid, root_path, raw_dirs)
        return [
            {"cid": cid, "pid": pid, "name": nm, "path": cpath}
            for cid, (pid, nm, cpath) in dir_map.items()
        ]

    def load_snapshot(
        self,
        *,
        scan_cid: str,
        out_cid: Optional[str] = None,
        load_out_index: bool = True,
        type_filter: int = 0,
    ) -> P115TreeSnapshot:
        t0 = time.time()
        scan_s = str(scan_cid or "0").strip()
        out_s = str(out_cid or scan_s).strip()

        # 1. 平铺拉扫描目录全部文件（同时从首页 resp["path"] 免费拿扫描根完整路径）
        files_raw, scan_anc, reported_cnt = self.api.list_files_flat(scan_s, type_filter=type_filter)
        if not scan_anc and scan_s != "0":
            scan_anc = self.api.get_dir_ancestors(scan_s)
        scan_path = "/".join(nm for _, nm in scan_anc if nm)

        if reported_cnt > 0 and len(files_raw) != reported_cnt:
            self._log(
                f"[p115-tree] 首次平铺文件数 ({len(files_raw)}) 与接口 count ({reported_cnt}) 不一致，重试确认一次..."
            )
            files_retry, _, rep_retry = self.api.list_files_flat(scan_s, type_filter=type_filter)
            if len(files_retry) >= len(files_raw):
                files_raw, reported_cnt = files_retry, rep_retry
            if reported_cnt > 0 and len(files_raw) != reported_cnt:
                self._log(
                    f"[p115-tree] 警告：最终列举文件数 {len(files_raw)} != count {reported_cnt}（可能目录正在变动）"
                )

        # 2. 平铺拉扫描目录下全部子目录（5,000 目录/页）
        dirs_raw = self.api.list_dirs_flat(scan_s)
        extra_anc: dict[str, tuple[str, str]] = {}
        prev_cid = "0"
        for acid, aname in scan_anc:
            extra_anc[acid] = (prev_cid, aname)
            prev_cid = acid

        dir_map = build_paths_from_nodes(scan_s, scan_path, dirs_raw, extra_ancestors=extra_anc)

        # 3. 检查是否有文件的 parent_id 缺失在目录树中，去重后按需补齐祖先链
        missing_pids = sorted({
            str(f["parent_id"])
            for f in files_raw
            if f.get("parent_id") and str(f["parent_id"]) not in dir_map and str(f["parent_id"]) != "0"
        })
        skipped_pids: set[str] = set()
        if missing_pids:
            self._log(f"[p115-tree] 发现 {len(missing_pids)} 个未命中子目录，按需回补祖先链...")
            for mpid in missing_pids:
                if mpid in dir_map:
                    continue
                try:
                    anc = self.api.get_dir_ancestors(mpid)
                except Exception as exc:
                    if _is_not_found_err(exc):
                        skipped_pids.add(mpid)
                        self._log(f"[p115-tree] 警告：未命中子目录 cid={mpid} 在云端已不存在或被删除，跳过其归属文件 ({exc})")
                        continue
                    raise
                if not anc:
                    skipped_pids.add(mpid)
                    self._log(f"[p115-tree] 警告：未命中子目录 cid={mpid} 祖先链为空（可能已删除），跳过其归属文件")
                    continue
                if scan_s != "0" and scan_s not in {acid for acid, _ in anc}:
                    skipped_pids.add(mpid)
                    self._log(f"[p115-tree] 警告：未命中子目录 cid={mpid} 已移出当前扫描根目录 (cid={scan_s})，跳过其归属文件")
                    continue
                p_prev = "0"
                for acid, aname in anc:
                    extra_anc.setdefault(acid, (p_prev, aname))
                    p_prev = acid
            dir_map = build_paths_from_nodes(scan_s, scan_path, dirs_raw, extra_ancestors=extra_anc)

        dirs_out = [
            {"cid": cid, "pid": pid, "name": nm, "path": cpath}
            for cid, (pid, nm, cpath) in dir_map.items()
        ]

        files_out: list[dict[str, Any]] = []
        skipped_orphan_files = 0
        for f in files_raw:
            fpid = str(f.get("parent_id") or scan_s)
            if fpid in skipped_pids:
                skipped_orphan_files += 1
                continue
            p_info = dir_map.get(fpid)
            parent_cloud = p_info[2] if p_info else scan_path
            fname = f["name"]
            full_cloud = f"{parent_cloud}/{fname}" if parent_cloud else fname
            files_out.append({
                "fid": f["id"],
                "pid": fpid,
                "name": fname,
                "size": int(f["size"]),
                "sha1": f["sha1"],
                "pickcode": f["pickcode"],
                "mtime": int(f["mtime"]),
                "path": full_cloud,
            })

        # 4. 输出库目录索引（仅当 out_cid != scan_cid 时拉取；只拉目录不拉文件）
        if out_s == scan_s:
            out_path = scan_path
            out_dirs = list(dirs_out)
        else:
            out_anc = self.api.get_dir_ancestors(out_s) if out_s != "0" else []
            out_path = "/".join(nm for _, nm in out_anc if nm)
            out_dirs = self._export_dir_index(out_s, out_path) if load_out_index else []

        adj_reported = max(len(files_out), int(reported_cnt or 0) - skipped_orphan_files) if reported_cnt else 0
        self._log(
            f"[p115-tree] 目录树导出完成 ({time.time() - t0:.1f}s): "
            f"扫描根 /{scan_path or '(根目录)'} (cid={scan_s}) | 目录 {len(dirs_out)} | 文件 {len(files_out)}"
            + (f" | 跳过已删/移出目录 {len(skipped_pids)} ({skipped_orphan_files} 文件)" if skipped_pids else "")
            + (f" | 输出库目录索引 {len(out_dirs)}" if out_s != scan_s else "")
        )
        return P115TreeSnapshot(
            user_id=self.api.user_id,
            scan_cid=scan_s,
            scan_path=scan_path,
            out_cid=out_s,
            out_path=out_path,
            dirs=dirs_out,
            files=files_out,
            out_dirs=out_dirs,
            created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            files_reported_count=adj_reported,
        )


__all__ = [
    "VROOT",
    "escape_seg",
    "_escape_seg",
    "make_vpath",
    "DirNode",
    "P115TreeSnapshot",
    "build_paths_from_nodes",
    "_build_paths_from_nodes",
    "P115TreeLoader",
]
