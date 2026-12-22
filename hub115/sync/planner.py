# -*- coding: utf-8 -*-
"""
hub115 差量同步规划器（纯函数，无任何写盘与写库副作用）。

输入：
  - mapping 配置、数据库现有目录/文件状态、远端 RemoteTree、只读 DiskProbe、安全与字幕配置
输出：
  - 确定性 SyncPlan（dry-run 与 --apply 共享完全同一份 SyncPlan）

核心机制：
  1. 完整性评估与防误删熔断（列举不完整 / 空树 / 删除比例或数量超阈值）
  2. unresolved 孤儿文件与关闭字幕场景下的既有字幕行冻结（不增、不移、不删）
  3. 完整列举下的同 mapping 唯一 1-to-1 sha1 二级配对（删后重传/同内容转移零冗余惊扰）
  4. 保留键（reserved_keys）自动避让：DB 中冻结/熔断暂缓/保留行所占槽位绝不被新文件覆盖或撞 UNIQUE
  5. 目录级 MOVE_DIR（由浅入深，保护用户手放的 .nfo / 海报随目录整体迁走；含冻结/暂缓文件时自动回退单文件 MOVE）
  6. 删除三重校验（DB 受管记录 + 磁盘 stat 匹配 + STRM 内容验证）
  7. 首次接管（adopt_existing_strm 可覆盖既有旧格式 STRM；字幕永不覆盖，仅同大小 0 请求接管）
"""

from __future__ import annotations

import os
import stat as stat_mod
import urllib.parse
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Optional, Protocol

from api115.utils import extract_file_ext

from ..core.config import HubConfig, MappingCfg
from ..core.contracts import ParsedStrmPath
from ..core.db import DirRow, FileRow
from ..core.fsutil import read_bytes_safe, stat_safe
from ..core.naming import (
    allocate_dir_paths,
    allocate_file_paths,
    build_strm_url,
    encode_strm_bytes,
    is_valid_file_pickcode,
    local_key,
    parse_strm_request_path,
    safe_segment,
    split_stem_ext,
)
from .remote import RemoteFile, RemoteTree


class OpKind(str, Enum):
    """兼容 Python 3.10 的字符串枚举。"""

    MOVE_DIR = "move_dir"
    MOVE = "move"
    REWRITE = "rewrite"
    CREATE = "create"
    DELETE = "delete"
    SUB_FETCH = "sub_fetch"
    SUB_ADOPT = "sub_adopt"
    META_FETCH = "meta_fetch"
    DEFER = "defer"
    CONFLICT = "conflict"
    SKIP = "skip"


@dataclass(frozen=True, slots=True)
class Op:
    kind: OpKind
    fid: Optional[str] = None
    cid: Optional[str] = None
    file_type: str = "video"
    src_rel: Optional[str] = None
    dst_rel: Optional[str] = None
    content: Optional[bytes] = None
    reason: str = ""
    replace_existing: bool = False
    delete_db_row: bool = True
    remote_file: Optional[RemoteFile] = None
    prev_row: Optional[FileRow] = None
    prev_stat: Optional[os.stat_result] = None


class DiskProbeProtocol(Protocol):
    def stat(self, rel_path: str) -> Optional[os.stat_result]: ...
    def read_bytes(self, rel_path: str, max_bytes: int = 8192) -> Optional[bytes]: ...
    def list_strm_rels(self) -> list[str]: ...
    def list_strm_and_empty_dirs(self) -> tuple[list[str], list[str]]: ...


class RealDiskProbe:
    """基于本地 mapping 根的只读磁盘探测器（带单次 scandir stat 缓存，消除十万级重复 stat）。"""

    def __init__(self, local_root: Path):
        self.local_root = Path(local_root)
        self._stat_cache: dict[str, os.stat_result] = {}
        self.known_dirs: set[str] = set()
        self._walked_strm: bool = False
        self._cached_walk: Optional[tuple[list[str], list[str]]] = None

    def _to_path(self, rel_path: str) -> Path:
        parts = [p for p in str(rel_path or "").replace("\\", "/").strip("/").split("/") if p]
        return self.local_root.joinpath(*parts) if parts else self.local_root

    def stat(self, rel_path: str) -> Optional[os.stat_result]:
        key = str(rel_path or "").replace("\\", "/").strip("/")
        if not key:
            return stat_safe(self.local_root)
        cached = self._stat_cache.get(key)
        if cached is not None:
            return cached
        if self._walked_strm and key.lower().endswith(".strm"):
            return None
        st = stat_safe(self._to_path(key))
        if st is not None:
            self._stat_cache[key] = st
        return st

    def read_bytes(self, rel_path: str, max_bytes: int = 8192) -> Optional[bytes]:
        return read_bytes_safe(self._to_path(rel_path), max_bytes=max_bytes)

    def lexists(self, rel_path: str) -> bool:
        return os.path.lexists(self._to_path(rel_path))

    def list_strm_rels(self) -> list[str]:
        strms, _ = self.list_strm_and_empty_dirs()
        return strms

    def list_strm_and_empty_dirs(self) -> tuple[list[str], list[str]]:
        """单次 os.scandir 同时收集所有本地 .strm 相对路径、缓存 stat、记录现存目录与收集叶空目录（幂等缓存）。"""
        if self._cached_walk is not None:
            return self._cached_walk
        root_s = str(self.local_root)
        if not os.path.isdir(root_s):
            self._cached_walk = ([], [])
            self._walked_strm = True
            return self._cached_walk
        strms: list[str] = []
        empty_dirs: list[str] = []
        stat_cache = self._stat_cache
        known_dirs = self.known_dirs
        stack: list[tuple[str, str]] = [(root_s, "")]
        while stack:
            dp, rel_dir = stack.pop()
            if rel_dir:
                known_dirs.add(rel_dir)
            has_any = False
            try:
                with os.scandir(dp) as it:
                    for ent in it:
                        has_any = True
                        name = ent.name
                        rel = f"{rel_dir}/{name}" if rel_dir else name
                        try:
                            is_d = ent.is_dir(follow_symlinks=False)
                        except OSError:
                            is_d = False
                        if is_d:
                            stack.append((ent.path, rel))
                        elif name.lower().endswith(".strm"):
                            strms.append(rel)
                            try:
                                stat_cache[rel] = ent.stat(follow_symlinks=True)
                            except OSError:
                                pass
            except OSError:
                continue
            if not has_any and rel_dir:
                empty_dirs.append(rel_dir)
        self._walked_strm = True
        self._cached_walk = (strms, empty_dirs)
        return self._cached_walk


class _PostMoveDirProbe:
    """将执行完计划中 MOVE_DIR 后的相对路径映射回当前真实磁盘路径，供只读探测使用。"""

    def __init__(self, base: DiskProbeProtocol, move_dirs: list[tuple[str, str]]):
        self.base = base
        self.move_dirs = list(move_dirs)

    def _map_back(self, rel_path: str) -> Optional[str]:
        cur = str(rel_path or "").replace("\\", "/").strip("/")
        if not cur:
            return cur
        for src, dst in reversed(self.move_dirs):
            src_k = local_key(src)
            dst_k = local_key(dst)
            cur_k = local_key(cur)
            if cur_k == dst_k:
                cur = src
                continue
            if cur_k.startswith(dst_k + "/"):
                cur = src + cur[len(dst) :]
                continue
            # 若目标路径落在已被移走的源目录内（且非仅大小写改名），MOVE_DIR 之后此处为空
            if src_k != dst_k and (cur_k == src_k or cur_k.startswith(src_k + "/")):
                return None
        return cur

    def stat(self, rel_path: str) -> Optional[os.stat_result]:
        mapped = self._map_back(rel_path)
        if mapped is None:
            return None
        return self.base.stat(mapped)

    def read_bytes(self, rel_path: str, max_bytes: int = 8192) -> Optional[bytes]:
        mapped = self._map_back(rel_path)
        if mapped is None:
            return None
        return self.base.read_bytes(mapped, max_bytes=max_bytes)

    def lexists(self, rel_path: str) -> bool:
        mapped = self._map_back(rel_path)
        return mapped is not None and self.base.lexists(mapped)


@dataclass
class SyncPlan:
    mapping: MappingCfg
    scan_cid: str
    scan_path: str
    listed_count: int
    reported_count: int
    complete: bool
    delete_held: bool
    ops: list[Op] = field(default_factory=list)
    dir_deletes: list[str] = field(default_factory=list)
    dir_upserts: list[dict[str, Any]] = field(default_factory=list)
    dir_moved_cids: list[str] = field(default_factory=list)
    known_disk_dirs: set[str] = field(default_factory=set)
    # 待从 DB 删除的普通 gone fid（不含 sha1 配对旧 fid）
    file_deletes: list[str] = field(default_factory=list)
    # sha1 二级配对映射 new_fid -> old_fid（仅当 new_fid 执行成功后才删除 old_fid）
    paired_fid_map: dict[str, str] = field(default_factory=dict)
    # 纯元数据同步行（NOOP 路径变更 / deferred / conflict / skipped / adopt）
    metadata_sync_rows: list[dict[str, Any]] = field(default_factory=list)
    # 完全未变仅刷新 last_seen_run 的 fid 集合
    noop_touch_fids: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    tripped: list[str] = field(default_factory=list)
    stats: Counter = field(default_factory=Counter)
    sub_budget_used: int = 0
    emby_preview_rel_dirs: list[tuple[str, str]] = field(default_factory=list)
    # 扫描时顺带发现的本地遗留纯空叶目录相对路径，由 executor 合并剪枝
    empty_dir_candidates: list[str] = field(default_factory=list)


def _parse_hub115_strm_bytes(raw: Optional[bytes]) -> Optional[ParsedStrmPath]:
    """解析单行 Hub115 STRM 中的 /d/{pickcode}/{sha1}/...；非 Hub115 格式返回 None。"""
    if not raw:
        return None
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        return None
    lines = text.splitlines()
    if len(lines) != 1:
        return None
    line = lines[0].strip()
    if not line.startswith(("http://", "https://")):
        return None
    try:
        path = urllib.parse.urlsplit(line).path
    except ValueError:
        return None
    idx = path.find("/d/")
    while idx >= 0:
        parsed = parse_strm_request_path(path[idx:])
        if parsed is not None:
            return parsed
        idx = path.find("/d/", idx + 1)
    return None


def _parent_rel_dir(rel_path: str) -> str:
    s = str(rel_path or "").replace("\\", "/").strip("/")
    return s.rsplit("/", 1)[0] if "/" in s else ""


def _is_under_dir(rel_path: str, dir_rel: str) -> bool:
    pk = local_key(rel_path)
    dk = local_key(dir_rel)
    return pk == dk or pk.startswith(dk + "/")


def _replace_dir_prefix(rel_path: str, old_dir: str, new_dir: str) -> str:
    pk = local_key(rel_path)
    ok = local_key(old_dir)
    if pk == ok:
        return new_dir
    if pk.startswith(ok + "/"):
        return new_dir + rel_path[len(old_dir) :]
    return rel_path


def _verify_managed_for_delete(
    row: FileRow,
    probe: DiskProbeProtocol,
    *,
    rel_override: Optional[str] = None,
    allow_delete_legacy: bool = False,
) -> tuple[bool, str]:
    """
    删除安全校验：
      - 普通受管文件：核对 DB local_rel + stat 指纹 + 视频单行 /d/{pickcode}/ 内容；
      - legacy 旧 STRM：仅在开启 prune_orphan_strm (allow_delete_legacy=True) 时允许清理云端已不存在的 .strm。
    """
    target_rel = rel_override if rel_override is not None else row.local_rel
    if not target_rel:
        return False, "no_local_rel"
    st = probe.stat(target_rel)
    if st is None:
        return False, "already_missing"
    if not stat_mod.S_ISREG(st.st_mode):
        return False, "not_regular_file"
    if row.state == "legacy":
        if allow_delete_legacy and row.file_type == "video" and target_rel.lower().endswith(".strm"):
            return True, "ok_legacy"
        return False, "legacy_unmanaged_skip_delete"
    if row.local_size is None or row.local_mtime_ns is None:
        return False, "missing_db_fingerprint"
    if st.st_size != row.local_size or st.st_mtime_ns != row.local_mtime_ns:
        return False, "stat_modified_by_user"
    if row.file_type == "video":
        raw = probe.read_bytes(target_rel, max_bytes=8192)
        if raw is None:
            return False, "read_failed"
        try:
            text = raw.decode("ascii")
        except UnicodeDecodeError:
            return False, "strm_non_ascii"
        lines = text.splitlines()
        if len(lines) != 1:
            return False, "strm_multiline"
        orig_pc = row.pickcode
        orig_sha1 = row.sha1
        if not orig_pc and str(row.state_detail or "").startswith("relocated:"):
            parts_r = str(row.state_detail).split(":", 2)
            if len(parts_r) >= 2:
                orig_pc = parts_r[1]
            if len(parts_r) >= 3:
                orig_sha1 = parts_r[2]
        marker = f"/d/{orig_pc}/{orig_sha1}/" if orig_sha1 else f"/d/{orig_pc}/"
        if marker not in lines[0]:
            return False, "strm_content_mismatch"
    return True, "ok"


def _has_companion_mediainfo(rel_path: str, probe: DiskProbeProtocol, cfg: HubConfig) -> bool:
    if not cfg.safety.prune_orphan_mediainfo or not rel_path.lower().endswith(".strm"):
        return False
    st = probe.stat(rel_path[:-5] + "-mediainfo.json")
    return st is not None and stat_mod.S_ISREG(st.st_mode)


def _is_disk_modified_by_user(row: FileRow, st: os.stat_result) -> bool:
    if row.local_size is None or row.local_mtime_ns is None:
        return False
    return st.st_size != row.local_size or st.st_mtime_ns != row.local_mtime_ns


@dataclass(frozen=True, slots=True)
class PlanScope:
    """局部增量规划范围：路径分配仍按全库保证一致，磁盘 stat 与 DB/文件系统操作严格限定在 scope 内。"""

    dirty_parents: frozenset[str] = frozenset()
    dirty_subtrees: frozenset[str] = frozenset()

    @property
    def is_empty(self) -> bool:
        return not self.dirty_parents and not self.dirty_subtrees


def _expand_cid_subtrees(
    roots: set[str],
    remote_dirs: Mapping[str, tuple[str, str, tuple[str, ...]]],
    db_dirs: Mapping[str, DirRow],
) -> set[str]:
    if not roots:
        return set()
    children_map: dict[str, list[str]] = {}
    for cid, (pid, _, _) in remote_dirs.items():
        children_map.setdefault(pid, []).append(cid)
    for cid, dr in db_dirs.items():
        children_map.setdefault(dr.parent_cid, []).append(cid)
    out = set(roots)
    stack = list(roots)
    while stack:
        cur = stack.pop()
        for ch in children_map.get(cur, ()):
            if ch not in out:
                out.add(ch)
                stack.append(ch)
    return out


def plan_mapping(
    mapping_cfg: MappingCfg,
    db_dirs: Mapping[str, DirRow],
    db_files: Mapping[str, FileRow],
    remote_tree: RemoteTree,
    disk_probe: DiskProbeProtocol,
    cfg: HubConfig,
    *,
    include_subtitles: bool = True,
    adopt_existing_strm: Optional[bool] = None,
    force_delete: bool = False,
    sub_download_budget: Optional[int] = None,
    scope: Optional[PlanScope] = None,
    _hold_deletes_reason: Optional[str] = None,
) -> SyncPlan:
    """纯函数生成单个 mapping 的完整或局部（scope）同步计划 SyncPlan。"""
    eff_adopt = cfg.safety.adopt_existing_strm if adopt_existing_strm is None else bool(adopt_existing_strm)
    naming_mode = cfg.safety.naming_mode
    plan = SyncPlan(
        mapping=mapping_cfg,
        scan_cid=remote_tree.scan_cid,
        scan_path=remote_tree.scan_path,
        listed_count=remote_tree.listed_count,
        reported_count=remote_tree.reported_count,
        complete=remote_tree.complete,
        delete_held=False,
    )

    unresolved_fids = set(remote_tree.unresolved_fids)
    remote_files = remote_tree.files

    # 若存在待补拉目录（pending_cids），冻结其子树下所有既有 DB 行，补拉失败最多延迟、绝不误删
    if remote_tree.pending_cids:
        pending_closure = _expand_cid_subtrees(set(remote_tree.pending_cids), remote_tree.dirs, db_dirs)
        for fid, r in db_files.items():
            if r.parent_cid in pending_closure:
                unresolved_fids.add(fid)

    # 局部规划目录闭包（None 表示全量规划）
    scope_cids: Optional[set[str]] = None
    if scope is not None:
        scope_cids = set(scope.dirty_parents) | _expand_cid_subtrees(set(scope.dirty_subtrees), remote_tree.dirs, db_dirs)

    # 1. 分类 frozen / new / gone
    # 关闭字幕（--no-subs 或 subtitles.enabled=false）时，冻结所有既有字幕 DB 行，绝不误删
    disabled_sub_fids = (
        {fid for fid, r in db_files.items() if r.file_type == "subtitle"} if not include_subtitles else set()
    )
    frozen_db_fids = {fid for fid in db_files if fid in unresolved_fids} | disabled_sub_fids
    if frozen_db_fids and scope_cids is None:
        plan.noop_touch_fids.extend(sorted(frozen_db_fids))
        plan.stats["frozen"] += len(frozen_db_fids)
    elif frozen_db_fids and scope_cids is not None:
        scoped_frozen = [fid for fid in frozen_db_fids if db_files[fid].parent_cid in scope_cids]
        plan.stats["frozen"] += len(scoped_frozen)

    if scope_cids is None:
        scoped_remote_fids = set(remote_files.keys())
        scoped_db_fids = set(db_files.keys())
    else:
        # 若某文件原在 scope 内或现落在 scope 内，均纳入本轮增量规划
        scoped_remote_fids = {
            fid
            for fid, rf in remote_files.items()
            if rf.pid in scope_cids or (fid in db_files and db_files[fid].parent_cid in scope_cids)
        }
        scoped_db_fids = {
            fid
            for fid, r in db_files.items()
            if r.parent_cid in scope_cids or (fid in remote_files and remote_files[fid].pid in scope_cids)
        }

    new_fids = [fid for fid in scoped_remote_fids if fid not in db_files]
    gone_fids = [fid for fid in scoped_db_fids if fid not in remote_files and fid not in frozen_db_fids]

    # 2. sha1 一对一二级配对（仅在 remote_tree.complete 时执行）
    sha1_pairs: dict[str, FileRow] = {}  # new_fid -> paired_gone_row
    paired_gone_fids: set[str] = set()
    if remote_tree.complete and new_fids and gone_fids:
        new_by_key: dict[tuple[str, str], list[str]] = {}
        for fid in new_fids:
            rf = remote_files[fid]
            if rf.sha1:
                new_by_key.setdefault((rf.kind, rf.sha1), []).append(fid)
        gone_by_key: dict[tuple[str, str], list[str]] = {}
        for fid in gone_fids:
            gf = db_files[fid]
            if gf.sha1 and gf.local_rel:
                gone_by_key.setdefault((gf.file_type, gf.sha1), []).append(fid)

        for key, n_list in new_by_key.items():
            g_list = gone_by_key.get(key)
            if not g_list or len(n_list) != 1 or len(g_list) != 1:
                continue
            nf = remote_files[n_list[0]]
            gf = db_files[g_list[0]]
            if nf.size == gf.size:
                sha1_pairs[nf.fid] = gf
                paired_gone_fids.add(gf.fid)
                plan.paired_fid_map[nf.fid] = gf.fid

    if paired_gone_fids:
        gone_fids = [fid for fid in gone_fids if fid not in paired_gone_fids]

    # 3. 预扫描磁盘上未入库的孤儿 .strm（仅全量规划执行；scoped 增量模式跳过全盘 walk 留给全量兜底）
    disk_strm_rels: list[str] = []
    disk_empty_dirs: list[str] = []
    unmanaged_orphan_strms: list[str] = []
    if scope_cids is None and cfg.safety.prune_orphan_strm and remote_tree.complete:
        if hasattr(disk_probe, "list_strm_and_empty_dirs"):
            disk_strm_rels, disk_empty_dirs = disk_probe.list_strm_and_empty_dirs()
        else:
            disk_strm_rels = disk_probe.list_strm_rels()
        if disk_strm_rels:
            pre_dir_map = allocate_dir_paths(remote_tree.dirs, remote_tree.scan_cid, db_dirs, naming_mode=naming_mode)
            pre_sticky: dict[str, FileRow] = dict(db_files)
            for new_fid, old_row in sha1_pairs.items():
                pre_sticky[new_fid] = old_row
            pre_file_map = allocate_file_paths(remote_files, pre_dir_map, pre_sticky, naming_mode=naming_mode)
            expected_strm_keys = {
                local_key(pre_file_map[fid])
                for fid, rf in remote_files.items()
                if rf.kind == "video" and fid in pre_file_map
            }
            db_video_keys = {
                local_key(r.local_rel)
                for r in db_files.values()
                if r.file_type == "video" and r.local_rel
            }
            for rel in sorted(disk_strm_rels):
                rk = local_key(rel)
                if rk not in expected_strm_keys and rk not in db_video_keys:
                    unmanaged_orphan_strms.append(rel)

    # 4. 熔断评估（统一计入 DB gone + 磁盘孤儿 .strm + 伴随 -mediainfo.json + 空目录剪枝；首次建库以本地已有 .strm 总数为分母防误删）
    active_managed_count = sum(
        1 for fid, r in db_files.items() if fid not in frozen_db_fids and r.local_rel
    )
    base_count = max(active_managed_count, len(disk_strm_rels))
    db_gone_delete_count = sum(1 for fid in gone_fids if db_files[fid].local_rel)
    gone_mediainfo_count = sum(
        1 for fid in gone_fids
        if db_files[fid].local_rel and db_files[fid].file_type == "video" and _has_companion_mediainfo(db_files[fid].local_rel, disk_probe, cfg)
    )
    orphan_mediainfo_count = sum(1 for rel in unmanaged_orphan_strms if _has_companion_mediainfo(rel, disk_probe, cfg))
    file_delete_candidates = db_gone_delete_count + len(unmanaged_orphan_strms)
    candidate_delete_count = file_delete_candidates + gone_mediainfo_count + orphan_mediainfo_count + len(disk_empty_dirs)

    if not remote_tree.complete:
        plan.tripped.extend(remote_tree.incomplete_reasons)
        plan.delete_held = True
    elif _hold_deletes_reason:
        plan.tripped.append(_hold_deletes_reason)
        plan.delete_held = True
    else:
        if remote_tree.listed_count == 0 and base_count > 0 and not force_delete:
            plan.tripped.append(
                f"远端返回 0 个文件但本地有 {base_count} 个文件，已抑制删除（加 --force-delete 可强制放行）"
            )
            plan.delete_held = True
        if candidate_delete_count > cfg.safety.max_delete_count and not force_delete:
            plan.tripped.append(
                f"待删数 {candidate_delete_count} 超过上限 {cfg.safety.max_delete_count}，已抑制删除（加 --force-delete 可强制放行）"
            )
            plan.delete_held = True
        if (
            base_count >= 20
            and (file_delete_candidates / base_count) > cfg.safety.max_delete_ratio
            and not force_delete
        ):
            ratio_pct = (file_delete_candidates / base_count) * 100.0
            plan.tripped.append(
                f"待删比例 {ratio_pct:.1f}% ({file_delete_candidates}/{base_count}) "
                f"超过阈值 {cfg.safety.max_delete_ratio * 100:.1f}%，已抑制删除（加 --force-delete 可强制放行）"
            )
            plan.delete_held = True

    if plan.delete_held and candidate_delete_count > 0:
        plan.stats["delete_held"] += candidate_delete_count

    # 5. 规划 DELETE 并收齐所有保留键（必须在路径分配前确定，彻底杜绝覆盖 held/frozen 与撞 DB UNIQUE）
    vacated_keys: set[str] = set()
    pinned_rels: list[str] = []
    reserved_file_keys: set[str] = set()  # 本轮仍保留在 DB 中的文件 local_key
    pinned_disk_keys: set[str] = set()    # 磁盘保留、严禁 adopt 覆盖的 key

    for fid in frozen_db_fids:
        row = db_files[fid]
        if row.local_rel:
            pinned_rels.append(row.local_rel)
            k = local_key(row.local_rel)
            reserved_file_keys.add(k)
            pinned_disk_keys.add(k)

    if plan.delete_held:
        for fid in gone_fids:
            row = db_files[fid]
            if row.local_rel:
                pinned_rels.append(row.local_rel)
                k = local_key(row.local_rel)
                reserved_file_keys.add(k)
                pinned_disk_keys.add(k)
    else:
        for fid in sorted(gone_fids):
            gf = db_files[fid]
            plan.file_deletes.append(fid)
            if gf.local_rel:
                ok_del, why = _verify_managed_for_delete(
                    gf,
                    disk_probe,
                    allow_delete_legacy=cfg.safety.prune_orphan_strm,
                )
                if ok_del:
                    plan.ops.append(
                        Op(
                            kind=OpKind.DELETE,
                            fid=gf.fid,
                            file_type=gf.file_type,
                            src_rel=gf.local_rel,
                            reason="removed_from_cloud",
                            delete_db_row=True,
                            prev_row=gf,
                        )
                    )
                    vacated_keys.add(local_key(gf.local_rel))
                    plan.stats["delete"] += 1
                    if gf.file_type == "subtitle":
                        plan.stats["sub_delete"] += 1
                    elif _has_companion_mediainfo(gf.local_rel, disk_probe, cfg):
                        plan.stats["delete"] += 1
                        plan.stats["mediainfo_delete"] += 1
                    plan.emby_preview_rel_dirs.append((_parent_rel_dir(gf.local_rel), "Modified"))
                elif why != "already_missing":
                    plan.warnings.append(
                        f"[{mapping_cfg.name}] 跳过删除疑似被外部修改的受管文件 ({why}): {gf.local_rel}"
                    )
                    pinned_rels.append(gf.local_rel)
                    pinned_disk_keys.add(local_key(gf.local_rel))

        # 清理本地多余孤儿 .strm（云端已不存在且未在 DB 登记的历史残留）
        for orphan_rel in unmanaged_orphan_strms:
            plan.ops.append(
                Op(
                    kind=OpKind.DELETE,
                    fid=None,
                    file_type="video",
                    src_rel=orphan_rel,
                    reason="orphan_strm_not_in_cloud",
                    delete_db_row=False,
                )
            )
            vacated_keys.add(local_key(orphan_rel))
            plan.stats["delete"] += 1
            plan.stats["orphan_delete"] += 1
            if _has_companion_mediainfo(orphan_rel, disk_probe, cfg):
                plan.stats["delete"] += 1
                plan.stats["mediainfo_delete"] += 1
            plan.emby_preview_rel_dirs.append((_parent_rel_dir(orphan_rel), "Modified"))

        # 顺带记录历史遗留的纯空叶目录，交给 executor 一并剪枝（永不误删非空目录）
        if disk_empty_dirs:
            plan.empty_dir_candidates.extend(disk_empty_dirs)
            plan.stats["delete"] += len(disk_empty_dirs)
            plan.stats["empty_dir_delete"] += len(disk_empty_dirs)

    # 预计算哪些 pinned 路径落在哪些祖先目录下，实现 O(1) 判定
    pinned_dir_keys: set[str] = set()
    for pr in pinned_rels:
        parts = pr.replace("\\", "/").strip("/").split("/")
        for idx in range(1, len(parts)):
            pinned_dir_keys.add(local_key("/".join(parts[:idx])))

    def _dir_has_pinned(dir_rel: str) -> bool:
        return local_key(dir_rel) in pinned_dir_keys

    # 计算本轮仍保留在 master_dirs 中的旧目录键（熔断暂缓或含 pinned 文件的 gone 目录）
    reserved_dir_keys: set[str] = set()
    for cid, dr in db_dirs.items():
        if cid not in remote_tree.dirs:
            if scope_cids is not None and cid not in scope_cids:
                reserved_dir_keys.add(dr.local_key)
                continue
            if plan.delete_held or _dir_has_pinned(dr.local_rel):
                reserved_dir_keys.add(dr.local_key)
            else:
                plan.dir_deletes.append(cid)

    # 5. 粘性分配期望目录路径与文件路径（全局计算确保与全量路径 100% 一致，避让所有 DB 保留键）
    desired_dir_local = allocate_dir_paths(
        remote_tree.dirs,
        remote_tree.scan_cid,
        db_dirs,
        reserved_keys=reserved_dir_keys,
        naming_mode=naming_mode,
    )

    sticky_db_files: dict[str, FileRow] = dict(db_files)
    for new_fid, old_row in sha1_pairs.items():
        sticky_db_files[new_fid] = old_row
    desired_file_local = allocate_file_paths(
        remote_files,
        desired_dir_local,
        sticky_db_files,
        reserved_keys=reserved_file_keys,
        naming_mode=naming_mode,
    )

    # 6. 规划目录级 MOVE_DIR（由浅入深）
    virtual_dir_rel: dict[str, str] = {cid: dr.local_rel for cid, dr in db_dirs.items()}
    virtual_file_rel: dict[str, str] = {}
    for fid in scoped_remote_fids:
        prev = db_files.get(fid) or sha1_pairs.get(fid)
        if prev is not None and prev.local_rel:
            virtual_file_rel[fid] = prev.local_rel

    planned_move_dirs: list[tuple[str, str]] = []
    dir_candidates = [
        cid
        for cid, dr in db_dirs.items()
        if (scope_cids is None or cid in scope_cids)
        and cid in desired_dir_local
        and dr.local_rel
        and desired_dir_local[cid]
        and dr.local_rel != desired_dir_local[cid]
    ]
    dir_candidates.sort(key=lambda c: (db_dirs[c].local_rel.count("/"), db_dirs[c].local_rel))

    for cid in dir_candidates:
        cur_rel = virtual_dir_rel[cid]
        new_rel = desired_dir_local[cid]
        if cur_rel == new_rel:
            continue
        if _is_under_dir(new_rel, cur_rel) and local_key(new_rel) != local_key(cur_rel):
            continue
        if _is_under_dir(cur_rel, new_rel) and local_key(new_rel) != local_key(cur_rel):
            continue
        if _dir_has_pinned(cur_rel):
            continue

        probe_now = _PostMoveDirProbe(disk_probe, planned_move_dirs)
        cur_st = probe_now.stat(cur_rel)
        if cur_st is None or not stat_mod.S_ISDIR(cur_st.st_mode):
            continue
        is_case_only = local_key(cur_rel) == local_key(new_rel)
        if not is_case_only and probe_now.stat(new_rel) is not None:
            continue

        plan.ops.append(
            Op(
                kind=OpKind.MOVE_DIR,
                cid=cid,
                src_rel=cur_rel,
                dst_rel=new_rel,
                reason="dir_renamed_or_moved",
            )
        )
        planned_move_dirs.append((cur_rel, new_rel))
        plan.stats["move_dir"] += 1
        plan.emby_preview_rel_dirs.append((_parent_rel_dir(cur_rel), "Deleted"))
        plan.emby_preview_rel_dirs.append((new_rel, "Created"))

        # 同步推进后代目录与活动文件的虚拟路径
        cur_k = local_key(cur_rel)
        cur_prefix = cur_k + "/"
        for dcid, drel in list(virtual_dir_rel.items()):
            dk = local_key(drel)
            if dk == cur_k or dk.startswith(cur_prefix):
                virtual_dir_rel[dcid] = _replace_dir_prefix(drel, cur_rel, new_rel)
        for ffid, frel in list(virtual_file_rel.items()):
            fk = local_key(frel)
            if fk == cur_k or fk.startswith(cur_prefix):
                virtual_file_rel[ffid] = _replace_dir_prefix(frel, cur_rel, new_rel)

    for cid, (pid, name, parts) in remote_tree.dirs.items():
        if cid == remote_tree.scan_cid:
            continue
        if scope_cids is not None and cid not in scope_cids:
            continue
        l_rel = desired_dir_local.get(cid)
        if not l_rel:
            continue
        r_path = "/".join(parts)
        l_key = local_key(l_rel)
        prev_d = db_dirs.get(cid)
        # 差量过滤：仅将新增或确实变更的目录纳入 dir_upserts，彻底消除 4.5 万未变目录的重复写盘
        if (
            prev_d is None
            or prev_d.parent_cid != pid
            or prev_d.name != name
            or prev_d.rel_path != r_path
            or prev_d.local_rel != l_rel
            or prev_d.local_key != l_key
        ):
            plan.dir_upserts.append(
                {
                    "cid": cid,
                    "parent_cid": pid,
                    "name": name,
                    "rel_path": r_path,
                    "local_rel": l_rel,
                    "local_key": l_key,
                }
            )
            if prev_d is not None and prev_d.local_key != l_key:
                plan.dir_moved_cids.append(cid)

    if isinstance(disk_probe, RealDiskProbe):
        plan.known_disk_dirs = set(disk_probe.known_dirs)

    post_probe = _PostMoveDirProbe(disk_probe, planned_move_dirs)

    # 预收集计划移动文件的源路径（仅包含真正能移动的文件，供目标占槽检测使用）
    all_target_keys = {local_key(rel) for rel in desired_file_local.values()}
    moving_src_keys: set[str] = set()
    for fid in scoped_remote_fids:
        cur_rel = virtual_file_rel.get(fid)
        dst_rel = desired_file_local[fid]
        if cur_rel and cur_rel != dst_rel and post_probe.stat(cur_rel) is not None:
            if local_key(cur_rel) != local_key(dst_rel):
                moving_src_keys.add(local_key(cur_rel))

    def _is_unmanaged_occupied(dst_rel: str) -> bool:
        dk = local_key(dst_rel)
        if dk in pinned_disk_keys:
            return True
        if dk in vacated_keys or dk in moving_src_keys:
            return False
        return post_probe.stat(dst_rel) is not None

    # 7. 逐文件规划视频与字幕操作
    rem_sub_budget: Optional[int] = sub_download_budget
    # None 表示不限；0 表示配额已耗尽（跨 mapping 严格生效）
    sub_limit_active = rem_sub_budget is not None
    max_sub_bytes = cfg.subtitles.max_size_bytes

    # 抽样校验 base_url 是否与磁盘现存 STRM 一致：命中后常规 NOOP 仅做 stat，无需逐文件读盘
    base_url_sample_ok: Optional[bool] = None
    was_held_before_step7 = plan.delete_held
    step7_trip_reason: Optional[str] = None

    def _allow_extra_delete(count: int) -> bool:
        nonlocal step7_trip_reason
        if plan.delete_held:
            plan.stats["delete_held"] += count
            return False
        if not force_delete and (plan.stats["delete"] + count) > cfg.safety.max_delete_count:
            step7_trip_reason = f"待删数 {plan.stats['delete'] + count} 超过上限 {cfg.safety.max_delete_count}，已抑制删除（加 --force-delete 可强制放行）"
            plan.delete_held = True
            plan.stats["delete_held"] += count
            return False
        return True

    def _base_meta(rf: RemoteFile, prev: Optional[FileRow]) -> dict[str, Any]:
        return {
            "fid": rf.fid,
            "parent_cid": rf.pid,
            "pickcode": rf.pickcode,
            "sha1": rf.sha1,
            "size": rf.size,
            "name": rf.name,
            "ext": rf.ext,
            "rel_path": rf.rel_path,
            "mtime": rf.mtime,
            "file_type": rf.kind,
            "prev_first_seen_run": prev.first_seen_run if prev is not None else None,
            "prev_attempts": prev.attempts if prev is not None else 0,
        }

    def _record_other_strm_conflict(rf: RemoteFile, prev: Optional[FileRow], dst_rel: str, parsed: ParsedStrmPath) -> None:
        plan.ops.append(
            Op(
                kind=OpKind.CONFLICT,
                fid=rf.fid,
                file_type="video",
                dst_rel=dst_rel,
                reason="strm_belongs_to_other_file",
                remote_file=rf,
                prev_row=prev,
            )
        )
        plan.stats["conflict"] += 1
        plan.warnings.append(
            f"[{mapping_cfg.name}] 目标 STRM 属于其他 115 文件 (pickcode={parsed.pickcode})，拒绝按文件名认领: {dst_rel}"
        )
        meta = _base_meta(rf, prev)
        meta.update(
            {
                "local_rel": None,
                "local_key": None,
                "local_size": None,
                "local_mtime_ns": None,
                "state": "conflict",
                "state_detail": "strm_belongs_to_other_file",
                "attempts": prev.attempts if prev else 0,
            }
        )
        plan.metadata_sync_rows.append(meta)

    for fid in sorted(scoped_remote_fids):
        rf = remote_files[fid]
        prev = db_files.get(fid) or sha1_pairs.get(fid)
        is_sha1_paired = fid in sha1_pairs
        desired_rel = desired_file_local[fid]
        cur_rel = virtual_file_rel.get(fid)

        # ---- A. 视频文件
        if rf.kind == "video":
            if not rf.sha1 or not is_valid_file_pickcode(rf.pickcode):
                detail = "no_sha1" if not rf.sha1 else "invalid_pickcode"
                plan.ops.append(
                    Op(
                        kind=OpKind.DEFER,
                        fid=rf.fid,
                        file_type="video",
                        dst_rel=desired_rel,
                        reason=detail,
                        remote_file=rf,
                        prev_row=prev,
                    )
                )
                plan.stats["defer"] += 1
                meta = _base_meta(rf, prev)
                keep_rel = cur_rel if (prev and cur_rel) else None
                meta.update(
                    {
                        "local_rel": keep_rel,
                        "local_key": local_key(keep_rel) if keep_rel else None,
                        "local_size": prev.local_size if (prev and keep_rel) else None,
                        "local_mtime_ns": prev.local_mtime_ns if (prev and keep_rel) else None,
                        "state": "deferred",
                        "state_detail": detail,
                        "attempts": prev.attempts if prev else 0,
                    }
                )
                plan.metadata_sync_rows.append(meta)
                continue

            try:
                desired_url = build_strm_url(cfg.base_url, rf.pickcode, rf.sha1, rf.name)
                desired_bytes = encode_strm_bytes(desired_url)
            except (ValueError, UnicodeEncodeError) as exc:
                plan.ops.append(
                    Op(
                        kind=OpKind.DEFER,
                        fid=rf.fid,
                        file_type="video",
                        dst_rel=desired_rel,
                        reason=f"url_encode_error:{exc}",
                        remote_file=rf,
                        prev_row=prev,
                    )
                )
                plan.stats["defer"] += 1
                plan.warnings.append(f"[{mapping_cfg.name}] 跳过无法编码 URL 的视频 ({exc}): {rf.rel_path}")
                meta = _base_meta(rf, prev)
                keep_rel = cur_rel if (prev and cur_rel) else None
                meta.update(
                    {
                        "local_rel": keep_rel,
                        "local_key": local_key(keep_rel) if keep_rel else None,
                        "local_size": prev.local_size if (prev and keep_rel) else None,
                        "local_mtime_ns": prev.local_mtime_ns if (prev and keep_rel) else None,
                        "state": "deferred",
                        "state_detail": f"url_encode_error:{exc}"[:200],
                        "attempts": prev.attempts if prev else 0,
                    }
                )
                plan.metadata_sync_rows.append(meta)
                continue

            cur_st = post_probe.stat(cur_rel) if cur_rel else None
            if prev is not None and cur_rel and cur_st is not None and stat_mod.S_ISREG(cur_st.st_mode):
                # 既有历史旧格式 STRM（state='legacy'）：
                #   - adopt_existing_strm=False：原样保留，0 写入、0 冲突刷屏，持续刷新元数据入库；
                #   - adopt_existing_strm=True ：自动升级重写为最新无 '?' SHA-1 URL 并转正为 synced。
                if prev.state == "legacy":
                    if not eff_adopt:
                        if cur_rel == desired_rel:
                            same_legacy_db = (
                                not is_sha1_paired
                                and prev.parent_cid == rf.pid
                                and prev.pickcode == rf.pickcode
                                and prev.sha1 == rf.sha1
                                and prev.size == rf.size
                                and prev.name == rf.name
                                and prev.rel_path == rf.rel_path
                                and prev.mtime == rf.mtime
                                and prev.local_rel == desired_rel
                                and prev.local_size == cur_st.st_size
                                and prev.local_mtime_ns == cur_st.st_mtime_ns
                            )
                            if same_legacy_db:
                                plan.stats["legacy"] += 1
                                plan.noop_touch_fids.append(rf.fid)
                            else:
                                cur_raw = post_probe.read_bytes(cur_rel, max_bytes=8192) if cur_st.st_size <= 8192 else None
                                parsed_hub = _parse_hub115_strm_bytes(cur_raw)
                                if parsed_hub is not None and (parsed_hub.pickcode != rf.pickcode or parsed_hub.sha1 != rf.sha1):
                                    _record_other_strm_conflict(rf, prev, desired_rel, parsed_hub)
                                    continue
                                plan.stats["legacy"] += 1
                                meta = _base_meta(rf, prev)
                                meta.update(
                                    {
                                        "local_rel": desired_rel,
                                        "local_key": local_key(desired_rel),
                                        "local_size": cur_st.st_size,
                                        "local_mtime_ns": cur_st.st_mtime_ns,
                                        "state": "legacy",
                                        "state_detail": "kept_existing_strm",
                                        "attempts": 0,
                                    }
                                )
                                plan.metadata_sync_rows.append(meta)
                            continue
                        # 若 legacy 文件在云端移动/改名：开启严格一致时清理旧路径遗留 STRM，再落到下方在新路径生成新 STRM
                        if cfg.safety.prune_orphan_strm and cur_rel != desired_rel:
                            mi_cnt = 1 if _has_companion_mediainfo(cur_rel, post_probe, cfg) else 0
                            if _allow_extra_delete(1 + mi_cnt):
                                plan.ops.append(Op(kind=OpKind.DELETE, fid=rf.fid, file_type="video", src_rel=cur_rel, reason="legacy_moved_cleanup_old", delete_db_row=False, prev_row=prev))
                                vacated_keys.add(local_key(cur_rel))
                                plan.stats["delete"] += 1 + mi_cnt
                                if mi_cnt:
                                    plan.stats["mediainfo_delete"] += mi_cnt
                                plan.emby_preview_rel_dirs.append((_parent_rel_dir(cur_rel), "Modified"))
                    else:
                        if cur_rel == desired_rel:
                            # 仅当磁盘字节长度恰好匹配新 SHA-1 URL 时才读盘核对，跳过数十万历史旧 STRM 的无效读盘
                            cur_bytes = (
                                post_probe.read_bytes(cur_rel, max_bytes=8192)
                                if cur_st.st_size == len(desired_bytes)
                                else None
                            )
                            if cur_bytes == desired_bytes:
                                plan.stats["noop"] += 1
                                meta = _base_meta(rf, prev)
                                meta.update(
                                    {
                                        "local_rel": desired_rel,
                                        "local_key": local_key(desired_rel),
                                        "local_size": cur_st.st_size,
                                        "local_mtime_ns": cur_st.st_mtime_ns,
                                        "state": "synced",
                                        "state_detail": None,
                                        "attempts": 0,
                                    }
                                )
                                plan.metadata_sync_rows.append(meta)
                            else:
                                plan.ops.append(
                                    Op(
                                        kind=OpKind.REWRITE,
                                        fid=rf.fid,
                                        file_type="video",
                                        dst_rel=desired_rel,
                                        content=desired_bytes,
                                        reason="upgrade_legacy_strm",
                                        remote_file=rf,
                                        prev_row=prev,
                                        prev_stat=cur_st,
                                    )
                                )
                                plan.stats["rewrite"] += 1
                                if not cfg.safety.preserve_mtime_on_rewrite:
                                    plan.emby_preview_rel_dirs.append((_parent_rel_dir(desired_rel), "Modified"))
                            continue

                if prev.state != "legacy" or eff_adopt:
                    # 快速 NOOP 判定：stat 指纹与元数据全一致且首条样本验证过 base_url 一致时免读盘
                    fast_same_meta = (
                        not is_sha1_paired
                        and prev.state == "synced"
                        and prev.pickcode == rf.pickcode
                        and prev.sha1 == rf.sha1
                        and prev.name == rf.name
                        and prev.local_size == cur_st.st_size == len(desired_bytes)
                        and prev.local_mtime_ns == cur_st.st_mtime_ns
                    )
                    if cur_rel == desired_rel and fast_same_meta:
                        if base_url_sample_ok is None:
                            sample_bytes = post_probe.read_bytes(cur_rel, max_bytes=8192)
                            base_url_sample_ok = sample_bytes == desired_bytes
                        if base_url_sample_ok:
                            plan.stats["noop"] += 1
                            same_db = (
                                prev.parent_cid == rf.pid
                                and prev.size == rf.size
                                and prev.rel_path == rf.rel_path
                                and prev.mtime == rf.mtime
                                and prev.local_rel == desired_rel
                            )
                            if same_db:
                                # 完全未变的行零 DB 写入（彻底消除 38.5 万行 noop_touch 写放大与写锁占用）
                                pass
                            else:
                                meta = _base_meta(rf, prev)
                                meta.update(
                                    {
                                        "local_rel": desired_rel,
                                        "local_key": local_key(desired_rel),
                                        "local_size": cur_st.st_size,
                                        "local_mtime_ns": cur_st.st_mtime_ns,
                                        "state": "synced",
                                        "state_detail": None,
                                        "attempts": 0,
                                    }
                                )
                                plan.metadata_sync_rows.append(meta)
                            continue

                    cur_bytes = post_probe.read_bytes(cur_rel, max_bytes=8192)
                    if cur_rel == desired_rel:
                        if cur_bytes == desired_bytes:
                            plan.stats["noop"] += 1
                            same_db = (
                                not is_sha1_paired
                                and prev.parent_cid == rf.pid
                                and prev.pickcode == rf.pickcode
                                and prev.sha1 == rf.sha1
                                and prev.size == rf.size
                                and prev.name == rf.name
                                and prev.rel_path == rf.rel_path
                                and prev.mtime == rf.mtime
                                and prev.local_rel == desired_rel
                                and prev.local_size == cur_st.st_size
                                and prev.local_mtime_ns == cur_st.st_mtime_ns
                                and prev.state == "synced"
                            )
                            if same_db:
                                pass
                            else:
                                meta = _base_meta(rf, prev)
                                meta.update(
                                    {
                                        "local_rel": desired_rel,
                                        "local_key": local_key(desired_rel),
                                        "local_size": cur_st.st_size,
                                        "local_mtime_ns": cur_st.st_mtime_ns,
                                        "state": "synced",
                                        "state_detail": None,
                                        "attempts": 0,
                                    }
                                )
                                plan.metadata_sync_rows.append(meta)
                        elif _is_disk_modified_by_user(prev, cur_st):
                            plan.ops.append(
                                Op(
                                    kind=OpKind.CONFLICT,
                                    fid=rf.fid,
                                    file_type="video",
                                    dst_rel=desired_rel,
                                    reason="strm_modified_by_user",
                                    remote_file=rf,
                                    prev_row=prev,
                                )
                            )
                            plan.stats["conflict"] += 1
                            plan.warnings.append(f"[{mapping_cfg.name}] 检测到手工修改过的 STRM，拒绝覆盖: {desired_rel}")
                            meta = _base_meta(rf, prev)
                            meta.update(
                                {
                                    "local_rel": cur_rel,
                                    "local_key": local_key(cur_rel),
                                    "local_size": prev.local_size,
                                    "local_mtime_ns": prev.local_mtime_ns,
                                    "state": "conflict",
                                    "state_detail": "strm_modified_by_user",
                                    "attempts": prev.attempts,
                                }
                            )
                            plan.metadata_sync_rows.append(meta)
                        else:
                            reason = "sha1_repaired_url" if is_sha1_paired else "url_changed"
                            plan.ops.append(
                                Op(
                                    kind=OpKind.REWRITE,
                                    fid=rf.fid,
                                    file_type="video",
                                    dst_rel=desired_rel,
                                    content=desired_bytes,
                                    reason=reason,
                                    remote_file=rf,
                                    prev_row=prev,
                                    prev_stat=cur_st,
                                )
                            )
                            plan.stats["rewrite"] += 1
                            same_media_inplace = (
                                cfg.safety.preserve_mtime_on_rewrite
                                and bool(prev.sha1)
                                and prev.sha1 == rf.sha1
                                and int(prev.size or 0) == int(rf.size or 0)
                            )
                            if not same_media_inplace:
                                plan.emby_preview_rel_dirs.append((_parent_rel_dir(desired_rel), "Modified"))
                    else:
                        # cur_rel != desired_rel -> 优先 os.rename 迁移
                        is_case_only = local_key(cur_rel) == local_key(desired_rel)
                        dst_pinned = local_key(desired_rel) in pinned_disk_keys
                        dst_occupied = (not is_case_only) and _is_unmanaged_occupied(desired_rel)
                        if dst_pinned or (dst_occupied and not eff_adopt):
                            reason_c = "target_pinned_by_protected_file" if dst_pinned else "move_target_exists_unmanaged"
                            plan.ops.append(
                                Op(
                                    kind=OpKind.CONFLICT,
                                    fid=rf.fid,
                                    file_type="video",
                                    src_rel=cur_rel,
                                    dst_rel=desired_rel,
                                    reason=reason_c,
                                    remote_file=rf,
                                    prev_row=prev,
                                )
                            )
                            plan.stats["conflict"] += 1
                            plan.warnings.append(f"[{mapping_cfg.name}] 迁移目标被受保护/不受管文件占用，跳过: {desired_rel}")
                            meta = _base_meta(rf, prev)
                            meta.update(
                                {
                                    "local_rel": cur_rel,
                                    "local_key": local_key(cur_rel),
                                    "local_size": prev.local_size,
                                    "local_mtime_ns": prev.local_mtime_ns,
                                    "state": "conflict",
                                    "state_detail": reason_c,
                                    "attempts": prev.attempts,
                                }
                            )
                            plan.metadata_sync_rows.append(meta)
                        else:
                            need_rewrite = cur_bytes != desired_bytes
                            if need_rewrite and prev.state != "legacy" and _is_disk_modified_by_user(prev, cur_st):
                                plan.ops.append(
                                    Op(
                                        kind=OpKind.CONFLICT,
                                        fid=rf.fid,
                                        file_type="video",
                                        src_rel=cur_rel,
                                        dst_rel=desired_rel,
                                        reason="strm_modified_by_user",
                                        remote_file=rf,
                                        prev_row=prev,
                                    )
                                )
                                plan.stats["conflict"] += 1
                                plan.warnings.append(f"[{mapping_cfg.name}] STRM 已被手工修改，跳过迁移与覆写: {cur_rel}")
                                meta = _base_meta(rf, prev)
                                meta.update(
                                    {
                                        "local_rel": cur_rel,
                                        "local_key": local_key(cur_rel),
                                        "local_size": prev.local_size,
                                        "local_mtime_ns": prev.local_mtime_ns,
                                        "state": "conflict",
                                        "state_detail": "strm_modified_by_user",
                                        "attempts": prev.attempts,
                                    }
                                )
                                plan.metadata_sync_rows.append(meta)
                                continue

                            move_reason = "sha1_paired_move" if is_sha1_paired else "renamed_or_moved"
                            plan.ops.append(
                                Op(
                                    kind=OpKind.MOVE,
                                    fid=rf.fid,
                                    file_type="video",
                                    src_rel=cur_rel,
                                    dst_rel=desired_rel,
                                    reason=move_reason,
                                    replace_existing=dst_occupied and eff_adopt,
                                    remote_file=rf,
                                    prev_row=prev,
                                )
                            )
                            plan.stats["move"] += 1
                            plan.emby_preview_rel_dirs.append((_parent_rel_dir(cur_rel), "Deleted"))
                            plan.emby_preview_rel_dirs.append((_parent_rel_dir(desired_rel), "Created"))
                            if need_rewrite:
                                plan.ops.append(
                                    Op(
                                        kind=OpKind.REWRITE,
                                        fid=rf.fid,
                                        file_type="video",
                                        dst_rel=desired_rel,
                                        content=desired_bytes,
                                        reason="url_changed_after_move",
                                        remote_file=rf,
                                        prev_row=prev,
                                    )
                                )
                                plan.stats["rewrite"] += 1
                    continue

            # 新增视频或本地丢失后的自愈/首次接管
            dst_pinned = local_key(desired_rel) in pinned_disk_keys
            dst_occupied = _is_unmanaged_occupied(desired_rel)
            if dst_pinned:
                plan.ops.append(
                    Op(
                        kind=OpKind.CONFLICT,
                        fid=rf.fid,
                        file_type="video",
                        dst_rel=desired_rel,
                        reason="target_pinned_by_protected_file",
                        remote_file=rf,
                        prev_row=prev,
                    )
                )
                plan.stats["conflict"] += 1
                plan.warnings.append(f"[{mapping_cfg.name}] 目标路径被受保护/暂缓文件占用，拒绝接管覆盖: {desired_rel}")
                meta = _base_meta(rf, prev)
                meta.update(
                    {
                        "local_rel": None,
                        "local_key": None,
                        "local_size": None,
                        "local_mtime_ns": None,
                        "state": "conflict",
                        "state_detail": "target_pinned_by_protected_file",
                        "attempts": prev.attempts if prev else 0,
                    }
                )
                plan.metadata_sync_rows.append(meta)
            elif dst_occupied:
                ext_st = post_probe.stat(desired_rel)
                ext_bytes: Optional[bytes] = None
                same_already = False
                if ext_st is not None and stat_mod.S_ISREG(ext_st.st_mode):
                    if (not eff_adopt and ext_st.st_size <= 8192) or ext_st.st_size == len(desired_bytes):
                        ext_bytes = post_probe.read_bytes(desired_rel, max_bytes=8192)
                        same_already = ext_bytes == desired_bytes
                if same_already and ext_st is not None:
                    plan.stats["noop"] += 1
                    meta = _base_meta(rf, prev)
                    meta.update(
                        {
                            "local_rel": desired_rel,
                            "local_key": local_key(desired_rel),
                            "local_size": ext_st.st_size,
                            "local_mtime_ns": ext_st.st_mtime_ns,
                            "state": "synced",
                            "state_detail": None,
                            "attempts": 0,
                        }
                    )
                    plan.metadata_sync_rows.append(meta)
                elif eff_adopt:
                    plan.ops.append(
                        Op(
                            kind=OpKind.REWRITE,
                            fid=rf.fid,
                            file_type="video",
                            dst_rel=desired_rel,
                            content=desired_bytes,
                            reason="adopt_existing_strm",
                            remote_file=rf,
                            prev_row=prev,
                            prev_stat=ext_st,
                        )
                    )
                    plan.stats["rewrite"] += 1
                    if not cfg.safety.preserve_mtime_on_rewrite:
                        plan.emby_preview_rel_dirs.append((_parent_rel_dir(desired_rel), "Modified"))
                elif ext_st is not None and stat_mod.S_ISREG(ext_st.st_mode):
                    parsed_hub = _parse_hub115_strm_bytes(ext_bytes)
                    if parsed_hub is not None and (parsed_hub.pickcode != rf.pickcode or parsed_hub.sha1 != rf.sha1):
                        _record_other_strm_conflict(rf, prev, desired_rel, parsed_hub)
                    else:
                        # adopt_existing_strm=False（补缺建库模式）：保留匹配的旧 base_url Hub115 STRM 或第三方旧格式 STRM，记为 state='legacy' 入库
                        plan.stats["legacy"] += 1
                        meta = _base_meta(rf, prev)
                        meta.update(
                            {
                                "local_rel": desired_rel,
                                "local_key": local_key(desired_rel),
                                "local_size": ext_st.st_size,
                                "local_mtime_ns": ext_st.st_mtime_ns,
                                "state": "legacy",
                                "state_detail": "kept_existing_strm",
                                "attempts": 0,
                            }
                        )
                        plan.metadata_sync_rows.append(meta)
                else:
                    plan.ops.append(
                        Op(
                            kind=OpKind.CONFLICT,
                            fid=rf.fid,
                            file_type="video",
                            dst_rel=desired_rel,
                            reason="target_occupied_non_regular",
                            remote_file=rf,
                            prev_row=prev,
                        )
                    )
                    plan.stats["conflict"] += 1
                    plan.warnings.append(f"[{mapping_cfg.name}] 目标路径被非普通文件占用: {desired_rel}")
                    meta = _base_meta(rf, prev)
                    meta.update(
                        {
                            "local_rel": None,
                            "local_key": None,
                            "local_size": None,
                            "local_mtime_ns": None,
                            "state": "conflict",
                            "state_detail": "target_occupied_non_regular",
                            "attempts": prev.attempts if prev else 0,
                        }
                    )
                    plan.metadata_sync_rows.append(meta)
            else:
                plan.ops.append(
                    Op(
                        kind=OpKind.CREATE,
                        fid=rf.fid,
                        file_type="video",
                        dst_rel=desired_rel,
                        content=desired_bytes,
                        reason="recreate_missing" if prev is not None else "new_video",
                        remote_file=rf,
                        prev_row=prev,
                    )
                )
                plan.stats["create"] += 1
                plan.emby_preview_rel_dirs.append((_parent_rel_dir(desired_rel), "Created"))
            continue

        # ---- B. 外挂字幕文件
        if max_sub_bytes > 0 and rf.size > max_sub_bytes:
            plan.ops.append(
                Op(
                    kind=OpKind.SKIP,
                    fid=rf.fid,
                    file_type="subtitle",
                    dst_rel=desired_rel,
                    reason="too_large",
                    remote_file=rf,
                    prev_row=prev,
                )
            )
            plan.stats["sub_skip"] += 1
            meta = _base_meta(rf, prev)
            keep_rel = cur_rel if (prev and cur_rel) else None
            meta.update(
                {
                    "local_rel": keep_rel,
                    "local_key": local_key(keep_rel) if keep_rel else None,
                    "local_size": prev.local_size if (prev and keep_rel) else None,
                    "local_mtime_ns": prev.local_mtime_ns if (prev and keep_rel) else None,
                    "state": "skipped",
                    "state_detail": "too_large",
                    "attempts": 0,
                }
            )
            plan.metadata_sync_rows.append(meta)
            continue

        if (
            prev is not None
            and prev.state == "skipped"
            and str(prev.state_detail or "").startswith("banned:")
            and prev.size == rf.size
            and (not rf.sha1 or not prev.sha1 or prev.sha1 == rf.sha1)
        ):
            plan.stats["sub_skip"] += 1
            meta = _base_meta(rf, prev)
            keep_rel = cur_rel if cur_rel else None
            meta.update(
                {
                    "local_rel": keep_rel,
                    "local_key": local_key(keep_rel) if keep_rel else None,
                    "local_size": prev.local_size if keep_rel else None,
                    "local_mtime_ns": prev.local_mtime_ns if keep_rel else None,
                    "state": "skipped",
                    "state_detail": prev.state_detail,
                    "attempts": 0,
                }
            )
            plan.metadata_sync_rows.append(meta)
            continue

        replace_old_sub_rel: Optional[str] = None
        cur_st = post_probe.stat(cur_rel) if cur_rel else None
        if prev is not None and prev.state == "synced" and cur_rel and cur_st is not None and stat_mod.S_ISREG(cur_st.st_mode):
            if rf.sha1 and prev.sha1:
                same_sub_content = (prev.size == rf.size) and (prev.sha1 == rf.sha1)
            else:
                same_sub_content = (prev.size == rf.size) and (prev.mtime == rf.mtime)

            if same_sub_content and cur_st.st_size == rf.size:
                if cur_rel == desired_rel:
                    plan.stats["sub_noop"] += 1
                    same_db = (
                        not is_sha1_paired
                        and prev.parent_cid == rf.pid
                        and prev.pickcode == rf.pickcode
                        and prev.sha1 == rf.sha1
                        and prev.name == rf.name
                        and prev.rel_path == rf.rel_path
                        and prev.mtime == rf.mtime
                        and prev.local_rel == desired_rel
                        and prev.local_size == cur_st.st_size
                        and prev.local_mtime_ns == cur_st.st_mtime_ns
                    )
                    if same_db:
                        pass
                    else:
                        meta = _base_meta(rf, prev)
                        meta.update(
                            {
                                "local_rel": desired_rel,
                                "local_key": local_key(desired_rel),
                                "local_size": cur_st.st_size,
                                "local_mtime_ns": cur_st.st_mtime_ns,
                                "state": "synced",
                                "state_detail": None,
                                "attempts": 0,
                            }
                        )
                        plan.metadata_sync_rows.append(meta)
                    continue

                # 字幕内容未变仅路径/改名变化 -> 0 请求本地 MOVE（永不覆盖不受管字幕）
                is_case_only = local_key(cur_rel) == local_key(desired_rel)
                if (not is_case_only) and _is_unmanaged_occupied(desired_rel):
                    plan.ops.append(
                        Op(
                            kind=OpKind.CONFLICT,
                            fid=rf.fid,
                            file_type="subtitle",
                            src_rel=cur_rel,
                            dst_rel=desired_rel,
                            reason="subtitle_target_exists_unmanaged",
                            remote_file=rf,
                            prev_row=prev,
                        )
                    )
                    plan.stats["sub_conflict"] += 1
                    plan.warnings.append(f"[{mapping_cfg.name}] 字幕迁移目标已存在不受管文件，拒绝覆盖: {desired_rel}")
                    meta = _base_meta(rf, prev)
                    meta.update(
                        {
                            "local_rel": cur_rel,
                            "local_key": local_key(cur_rel),
                            "local_size": prev.local_size,
                            "local_mtime_ns": prev.local_mtime_ns,
                            "state": "conflict",
                            "state_detail": "subtitle_target_exists_unmanaged",
                            "attempts": prev.attempts,
                        }
                    )
                    plan.metadata_sync_rows.append(meta)
                else:
                    plan.ops.append(
                        Op(
                            kind=OpKind.MOVE,
                            fid=rf.fid,
                            file_type="subtitle",
                            src_rel=cur_rel,
                            dst_rel=desired_rel,
                            reason="subtitle_moved",
                            replace_existing=False,
                            remote_file=rf,
                            prev_row=prev,
                        )
                    )
                    plan.stats["move"] += 1
                    plan.stats["sub_noop"] += 1
                    plan.emby_preview_rel_dirs.append((_parent_rel_dir(cur_rel), "Deleted"))
                    plan.emby_preview_rel_dirs.append((_parent_rel_dir(desired_rel), "Created"))
                continue

            # 若字幕既改了路径又改了内容：核验旧路径未被本轮其他目标占用且未被人改过，待新路径确认后再登记删旧
            if cur_rel != desired_rel and local_key(cur_rel) != local_key(desired_rel) and local_key(cur_rel) not in all_target_keys:
                ok_old, _ = _verify_managed_for_delete(prev, post_probe, rel_override=cur_rel)
                if ok_old:
                    replace_old_sub_rel = cur_rel
        elif (
            prev is not None and prev.state == "error" and cur_rel and cur_rel != desired_rel
            and local_key(cur_rel) != local_key(desired_rel) and local_key(cur_rel) not in all_target_keys
        ):
            ok_old, _ = _verify_managed_for_delete(prev, post_probe, rel_override=cur_rel)
            if ok_old:
                replace_old_sub_rel = cur_rel

        def _plan_old_sub_delete() -> None:
            if not replace_old_sub_rel or (cfg.safety.max_delete_count == 0 and not force_delete) or not _allow_extra_delete(1):
                return
            plan.ops.append(Op(kind=OpKind.DELETE, fid=rf.fid, file_type="subtitle", src_rel=replace_old_sub_rel, reason="subtitle_replaced_at_new_path", delete_db_row=False, prev_row=prev))
            plan.stats["delete"] += 1
            plan.stats["sub_delete"] += 1
            plan.emby_preview_rel_dirs.append((_parent_rel_dir(replace_old_sub_rel), "Modified"))

        # 新字幕 / 内容更新 / 磁盘缺失
        dst_pinned = local_key(desired_rel) in pinned_disk_keys
        dst_occupied = _is_unmanaged_occupied(desired_rel)
        is_managed_update = (
            prev is not None
            and cur_rel == desired_rel
            and cur_st is not None
            and not _is_disk_modified_by_user(prev, cur_st)
        )
        if dst_pinned or (dst_occupied and not is_managed_update):
            ext_st = None if dst_pinned else post_probe.stat(desired_rel)
            if (not dst_pinned) and ext_st is not None and stat_mod.S_ISREG(ext_st.st_mode) and ext_st.st_size == rf.size:
                plan.ops.append(
                    Op(
                        kind=OpKind.SUB_ADOPT,
                        fid=rf.fid,
                        file_type="subtitle",
                        dst_rel=desired_rel,
                        reason="adopt_same_size_subtitle",
                        remote_file=rf,
                        prev_row=prev,
                    )
                )
                plan.stats["sub_noop"] += 1
                meta = _base_meta(rf, prev)
                meta.update(
                    {
                        "local_rel": desired_rel,
                        "local_key": local_key(desired_rel),
                        "local_size": ext_st.st_size,
                        "local_mtime_ns": ext_st.st_mtime_ns,
                        "state": "synced",
                        "state_detail": None,
                        "attempts": 0,
                    }
                )
                plan.metadata_sync_rows.append(meta)
                _plan_old_sub_delete()
            else:
                reason_sc = "target_pinned_by_protected_file" if dst_pinned else "subtitle_exists_size_mismatch"
                plan.ops.append(
                    Op(
                        kind=OpKind.CONFLICT,
                        fid=rf.fid,
                        file_type="subtitle",
                        dst_rel=desired_rel,
                        reason=reason_sc,
                        remote_file=rf,
                        prev_row=prev,
                    )
                )
                plan.stats["sub_conflict"] += 1
                plan.warnings.append(f"[{mapping_cfg.name}] 本地已有受保护或不同大小字幕，永不覆盖: {desired_rel}")
                meta = _base_meta(rf, prev)
                meta.update(
                    {
                        "local_rel": None,
                        "local_key": None,
                        "local_size": None,
                        "local_mtime_ns": None,
                        "state": "conflict",
                        "state_detail": reason_sc,
                        "attempts": prev.attempts if prev else 0,
                    }
                )
                plan.metadata_sync_rows.append(meta)
            continue

        # 字幕下载配额检查（0 字节字幕不消耗 API 配额；rem_sub_budget == 0 表示已耗尽）
        if rf.size > 0 and sub_limit_active:
            assert rem_sub_budget is not None
            if rem_sub_budget <= 0:
                plan.ops.append(
                    Op(
                        kind=OpKind.DEFER,
                        fid=rf.fid,
                        file_type="subtitle",
                        dst_rel=desired_rel,
                        reason="sub_download_budget_deferred",
                        remote_file=rf,
                        prev_row=prev,
                    )
                )
                plan.stats["sub_defer"] += 1
                meta = _base_meta(rf, prev)
                keep_rel = cur_rel if (prev and cur_rel and cur_rel == desired_rel) else None
                meta.update(
                    {
                        "local_rel": keep_rel,
                        "local_key": local_key(keep_rel) if keep_rel else None,
                        "local_size": prev.local_size if (prev and keep_rel) else None,
                        "local_mtime_ns": prev.local_mtime_ns if (prev and keep_rel) else None,
                        "state": "pending",
                        "state_detail": "sub_download_budget_deferred",
                        "attempts": prev.attempts if prev else 0,
                    }
                )
                plan.metadata_sync_rows.append(meta)
                continue
            rem_sub_budget -= 1
            plan.sub_budget_used += 1

        plan.ops.append(
            Op(
                kind=OpKind.SUB_FETCH,
                fid=rf.fid,
                file_type="subtitle",
                dst_rel=desired_rel,
                reason="empty_subtitle" if rf.size == 0 else "fetch_subtitle",
                remote_file=rf,
                prev_row=prev,
            )
        )
        plan.stats["sub_fetch"] += 1
        plan.emby_preview_rel_dirs.append((_parent_rel_dir(desired_rel), "Modified" if is_managed_update else "Created"))
        _plan_old_sub_delete()

    if step7_trip_reason and not was_held_before_step7:
        return plan_mapping(
            mapping_cfg, db_dirs, db_files, remote_tree, disk_probe, cfg,
            include_subtitles=include_subtitles, adopt_existing_strm=adopt_existing_strm,
            force_delete=force_delete, sub_download_budget=sub_download_budget,
            scope=scope, _hold_deletes_reason=step7_trip_reason,
        )

    _plan_metadata(plan, remote_tree, cfg, desired_dir_local, post_probe, scope_cids)
    return plan


def metadata_leaf(name: str, fid: str, naming_mode: str) -> str:
    """云端元数据文件名 -> 下载到本地使用的文件名（回传侧用它判断云端是否已有同一文件）。"""
    stem, _ = split_stem_ext(name, preserve_leading=naming_mode == "posix")
    ext = extract_file_ext(name)  # 保留云端扩展名大小写
    return safe_segment(
        stem,
        max_bytes=235 - len(ext.encode("utf-8")),
        suffix_on_truncate=f"~{fid[-6:]}",
        naming_mode=naming_mode,
    ) + ext


def _plan_metadata(
    plan: SyncPlan,
    tree: RemoteTree,
    cfg: HubConfig,
    dir_local: Mapping[str, str],
    probe: _PostMoveDirProbe,
    scope_cids: Optional[set[str]],
) -> None:
    """元数据只补本地缺少的文件；不产生任何删除/移动操作。下载额度在下载阶段扣减。"""
    exts = cfg.metadata_exts(plan.mapping)
    if not exts:
        return
    if scope_cids is None and exts - tree.meta_exts:
        plan.warnings.append(
            f"[{plan.mapping.name}] 目录树缓存尚未覆盖元数据文件 ({', '.join(sorted(exts - tree.meta_exts))})，"
            "请勾选「强制拉取云端」（CLI: --force-refresh）同步一次"
        )
    max_bytes = cfg.metadata.max_size_bytes
    dir_keys = {local_key(rel) for rel in dir_local.values() if rel}
    claimed: set[str] = set()
    for fid, rf in sorted(tree.meta_files.items(), key=lambda kv: (len(kv[0]), kv[0])):
        if rf.ext not in exts or (scope_cids is not None and rf.pid not in scope_cids):
            continue
        parent = dir_local.get(rf.pid)
        if parent is None:
            continue
        leaf = metadata_leaf(rf.name, fid, cfg.safety.naming_mode)
        rel = f"{parent}/{leaf}" if parent else leaf
        key = local_key(rel)
        if key in claimed or key in dir_keys or leaf.casefold().endswith("-mediainfo.json"):
            continue
        claimed.add(key)
        if probe.lexists(rel):
            continue
        if rf.size <= 0 or (max_bytes and rf.size > max_bytes):
            plan.stats["meta_skip"] += 1
            continue
        plan.ops.append(
            Op(kind=OpKind.META_FETCH, fid=fid, file_type="metadata", dst_rel=rel, reason="fetch_metadata", remote_file=rf)
        )
        plan.stats["meta_fetch"] += 1


__all__ = [
    "OpKind",
    "Op",
    "PlanScope",
    "DiskProbeProtocol",
    "RealDiskProbe",
    "SyncPlan",
    "plan_mapping",
]
