# -*- coding: utf-8 -*-
"""
115 生活事件纯函数应用状态机（零磁盘 I/O、零网络请求、100% 确定性可单测）。

核心职责：
  - 仅监控已启用的 Emby 映射目录（trees 中包含的 mapping），任何不在受控目录树内的变化事件
    一律判定为 outside 并彻底剔除；
  - 按 int(id) 升序将生活事件作用于内存中的 RemoteTree 集合，批末产出各受影响 mapping 的 PlanScope；
  - 完整覆盖：上传/秒传、复制文件/目录、分享接收、新建目录、目录改名/移动（含过滤状态翻转）、
    跨 mapping 移动（内存直接移植 0 API）、根外移入（pending_pull 补拉子树）、移出监控根、
    删除文件/目录、批内先移出再移回暂存还原、字幕同目录零请求重匹配、根目录保护告警。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Optional

from api115.life import (
    DELETE_BEHAVIOR_TYPE,
    DIR_ONLY_TYPES,
    IGNORE_BEHAVIOR_TYPES,
    MOVE_TYPES,
    SUBTREE_TYPES,
    LifeEvent,
)
from api115.utils import extract_file_ext

from ..core.config import HubConfig
from ..core.naming import is_valid_file_pickcode, normalize_sha1
from .planner import PlanScope
from .remote import (
    RemoteFile,
    RemoteTree,
    classify_file,
    dir_parts_excluded,
    is_metadata_file,
    rematch_subtitles_in_dir,
)

SNAPSHOT_SKEW_SECONDS = 120

_KNOWN_MUTATION_TYPES = frozenset((1, 2, 5, 6, 11, 14, 17, 18, 20, 22, 23, 24))


@dataclass
class PullRequest:
    cid: str
    kind: Literal["subtree", "relist"]
    reason: str
    event_id: int = 0
    mapping_name: str = ""
    delay_sec: int = 0


@dataclass
class ApplyOutcome:
    event_id: int
    state: Literal["applied", "outside", "ignored"]
    action: str
    mapping_names: tuple[str, ...] = ()
    pulls: list[PullRequest] = field(default_factory=list)
    unknown_parent_cid: str = ""  # P1: 仅媒体/字幕事件且父目录未知时供外层做未知父探测
    root_flag: Optional[tuple[str, str]] = None  # (mapping_name, 'root_renamed' | 'root_deleted')


@dataclass
class _StashedSubtree:
    """批内移出暂存：若同批内又移回且中间未修改子树节点，直接内存无损还原（0 补拉请求）。"""

    cid: str
    name: str
    dirs: dict[str, tuple[str, str, tuple[str, ...]]]
    excluded_cids: set[str]
    files: dict[str, RemoteFile]
    aux_subs: dict[str, RemoteFile]
    pending_cids: set[str]
    meta_files: dict[str, RemoteFile]
    meta_exts: frozenset[str]
    tainted: bool = False


class TreeIndex:
    """跨所有已启用 mapping 的内存目录/文件反查索引与脏范围追踪器。"""

    def __init__(self, trees: Mapping[str, RemoteTree], cfg: HubConfig):
        self.trees: dict[str, RemoteTree] = dict(trees)
        self.cfg = cfg
        # cid -> (mapping_name, kind: 'root' | 'included' | 'excluded')
        self.dir_owner: dict[str, tuple[str, str]] = {}
        # fid -> mapping_name（涵盖 tree.files 与 tree.aux_subs）
        self.file_owner: dict[str, str] = {}
        # mapping_name -> (dirty_parents, dirty_subtrees)
        self._dirty_parents: dict[str, set[str]] = {nm: set() for nm in self.trees}
        self._dirty_subtrees: dict[str, set[str]] = {nm: set() for nm in self.trees}
        # mapping_name -> 根目录事件标记
        self.root_flags: dict[str, str] = {}
        # 批内移出的目录暂存（cid -> _StashedSubtree）
        self._stashed: dict[str, _StashedSubtree] = {}
        self._removed: dict[str, RemoteFile] = {}  # 批内移除的文件，移回且事件缺字段时补齐
        self._rebuild_index()

    def _rebuild_index(self) -> None:
        self.dir_owner.clear()
        self.file_owner.clear()
        for mname, t in self.trees.items():
            self.dir_owner[t.scan_cid] = (mname, "root")
            for cid in t.dirs:
                if cid != t.scan_cid:
                    self.dir_owner[cid] = (mname, "included")
            for cid in t.excluded_cids:
                if cid not in self.dir_owner:
                    self.dir_owner[cid] = (mname, "excluded")
            for fid in t.files:
                self.file_owner[fid] = mname
            for fid in t.aux_subs:
                self.file_owner[fid] = mname
            for fid in t.meta_files:
                self.file_owner[fid] = mname

    def mark_dirty_parent(self, mname: str, cid: str) -> None:
        if mname in self._dirty_parents and cid:
            self._dirty_parents[mname].add(cid)

    def mark_dirty_subtree(self, mname: str, cid: str) -> None:
        if mname in self._dirty_subtrees and cid:
            self._dirty_subtrees[mname].add(cid)

    def touched_mappings(self) -> set[str]:
        return {
            nm
            for nm in self.trees
            if self._dirty_parents.get(nm) or self._dirty_subtrees.get(nm)
        }

    def collect_scopes(self) -> dict[str, PlanScope]:
        out: dict[str, PlanScope] = {}
        for nm in self.trees:
            dp = self._dirty_parents.get(nm) or set()
            ds = self._dirty_subtrees.get(nm) or set()
            if dp or ds:
                out[nm] = PlanScope(dirty_parents=frozenset(dp), dirty_subtrees=frozenset(ds))
        return out

    def _mapping_subs_on(self, t: RemoteTree) -> bool:
        return self.cfg.subtitles.enabled if t.mapping.subtitles is None else bool(t.mapping.subtitles)

    def _dir_parts(self, t: RemoteTree, cid: str) -> tuple[str, ...]:
        if cid == t.scan_cid:
            return ()
        entry = t.dirs.get(cid)
        return entry[2] if entry is not None else ()

    def _collect_descendant_cids(self, t: RemoteTree, root_cid: str) -> set[str]:
        """收集 root_cid 本身及其在 tree.dirs 下的所有后代目录 cid。"""
        children: dict[str, list[str]] = {}
        for cid, (pid, _, _) in t.dirs.items():
            children.setdefault(pid, []).append(cid)
        out = {root_cid}
        stack = [root_cid]
        while stack:
            cur = stack.pop()
            for ch in children.get(cur, ()):
                if ch not in out:
                    out.add(ch)
                    stack.append(ch)
        return out

    def _detach_dir_subtree(self, mname: str, root_cid: str, *, stash: bool = False) -> tuple[str, int]:
        """从 mapping mname 摘除 root_cid 及其完整子树，更新索引与脏范围；返回 (old_pid, removed_files)。"""
        t = self.trees[mname]
        old_entry = t.dirs.get(root_cid)
        old_pid = old_entry[0] if old_entry is not None else t.scan_cid
        old_name = old_entry[1] if old_entry is not None else ""
        desc = self._collect_descendant_cids(t, root_cid)

        st_dirs: dict[str, tuple[str, str, tuple[str, ...]]] = {}
        st_excl: set[str] = set()
        st_files: dict[str, RemoteFile] = {}
        st_aux: dict[str, RemoteFile] = {}
        st_pend: set[str] = set()

        for cid in desc:
            if cid == t.scan_cid:
                continue
            d_val = t.dirs.pop(cid, None)
            if d_val is not None:
                st_dirs[cid] = d_val
            if cid in t.excluded_cids:
                t.excluded_cids.discard(cid)
                st_excl.add(cid)
            t.all_descendant_cids.discard(cid)
            if cid in t.pending_cids:
                t.pending_cids.discard(cid)
                st_pend.add(cid)
            if self.dir_owner.get(cid, ("", ""))[0] == mname:
                self.dir_owner.pop(cid, None)

        removed_files = 0
        for fid, rf in list(t.files.items()):
            if rf.pid in desc:
                t.files.pop(fid, None)
                st_files[fid] = rf
                if self.file_owner.get(fid) == mname:
                    self.file_owner.pop(fid, None)
                removed_files += 1
        for fid, rf in list(t.aux_subs.items()):
            if rf.pid in desc:
                t.aux_subs.pop(fid, None)
                st_aux[fid] = rf
                if self.file_owner.get(fid) == mname:
                    self.file_owner.pop(fid, None)

        st_meta = {fid: rf for fid, rf in t.meta_files.items() if rf.pid in desc}
        for fid in st_meta:
            del t.meta_files[fid]
            if self.file_owner.get(fid) == mname:
                self.file_owner.pop(fid, None)

        if stash and old_entry is not None:
            self._stashed[root_cid] = _StashedSubtree(
                cid=root_cid,
                name=old_name,
                dirs=st_dirs,
                excluded_cids=st_excl,
                files=st_files,
                aux_subs=st_aux,
                pending_cids=st_pend,
                meta_files=st_meta,
                meta_exts=t.meta_exts,
            )

        self.mark_dirty_subtree(mname, root_cid)
        self.mark_dirty_parent(mname, old_pid)
        return old_pid, removed_files

    def _recompute_subtree_parts(self, mname: str, root_cid: str) -> None:
        """目录改名或移动后，按父子拓扑顺序重算子树所有目录与文件的 dir_parts。"""
        t = self.trees[mname]
        if root_cid not in t.dirs:
            return
        children: dict[str, list[str]] = {}
        for cid, (pid, _, _) in t.dirs.items():
            children.setdefault(pid, []).append(cid)

        updated_cids: set[str] = {root_cid}
        stack = [root_cid]
        while stack:
            cur = stack.pop()
            cur_parts = t.dirs[cur][2]
            for ch in children.get(cur, ()):
                cpid, cname, _ = t.dirs[ch]
                t.dirs[ch] = (cpid, cname, (*cur_parts, cname))
                updated_cids.add(ch)
                stack.append(ch)

        for fid, rf in list(t.files.items()):
            if rf.pid in updated_cids:
                new_parts = t.dirs[rf.pid][2]
                if rf.dir_parts != new_parts:
                    t.files[fid] = RemoteFile(
                        fid=rf.fid, pid=rf.pid, name=rf.name, size=rf.size, sha1=rf.sha1,
                        pickcode=rf.pickcode, mtime=rf.mtime, dir_parts=new_parts, ext=rf.ext, kind=rf.kind,
                    )
        for fid, rf in list(t.aux_subs.items()):
            if rf.pid in updated_cids:
                new_parts = t.dirs[rf.pid][2]
                if rf.dir_parts != new_parts:
                    t.aux_subs[fid] = RemoteFile(
                        fid=rf.fid, pid=rf.pid, name=rf.name, size=rf.size, sha1=rf.sha1,
                        pickcode=rf.pickcode, mtime=rf.mtime, dir_parts=new_parts, ext=rf.ext, kind=rf.kind,
                    )

    def _remove_file(self, mname: str, fid: str) -> Optional[str]:
        t = self.trees[mname]
        rf = t.files.pop(fid, None)
        aux = t.aux_subs.pop(fid, None)
        meta = t.meta_files.pop(fid, None)
        if meta is not None:
            self._removed[fid] = meta
            self.mark_dirty_parent(mname, meta.pid)
        if self.file_owner.get(fid) == mname:
            self.file_owner.pop(fid, None)
        removed = rf or aux
        if removed is not None:
            self._removed[fid] = removed
            self.mark_dirty_parent(mname, removed.pid)
            if removed.kind == "video":
                rematch_subtitles_in_dir(t, removed.pid, self.cfg)
            return removed.pid
        return None

    def _upsert_file_into(
        self,
        mname: str,
        ev: LifeEvent,
        *,
        existing: Optional[RemoteFile] = None,
    ) -> tuple[str, list[PullRequest]]:
        """将单个文件事件写入指定 mapping 的受控父目录 pid；返回 (action, pulls)。"""
        t = self.trees[mname]
        subs_on = self._mapping_subs_on(t)
        name = ev.name or (existing.name if existing else "")
        size = ev.size if ev.size > 0 else (existing.size if existing else 0)
        sha1 = normalize_sha1(ev.sha1) or (existing.sha1 if existing else "")
        pc = ev.pickcode or (existing.pickcode if existing else "")
        mtime = ev.update_time or (existing.mtime if existing else 0)

        kind = classify_file(
            name,
            size,
            self.cfg,
            include_subs=subs_on,
            files_type_filter=t.mapping.files_type_filter,
        )
        pulls = [] if ev.name else [PullRequest(cid=ev.parent_id, kind="relist", reason="no_name", event_id=ev.id, mapping_name=mname, delay_sec=15)]
        if is_metadata_file(name, self.cfg, self.cfg.metadata_exts(t.mapping)):
            if ev.file_id in t.files or ev.file_id in t.aux_subs:
                self._remove_file(mname, ev.file_id)
            old = t.meta_files.get(ev.file_id)
            if old is not None and old.pid != ev.parent_id:
                self.mark_dirty_parent(mname, old.pid)
            t.meta_files[ev.file_id] = RemoteFile(
                ev.file_id, ev.parent_id, name, size, sha1, pc, mtime, (), extract_file_ext(name).lower(), "metadata"
            )
            self.file_owner[ev.file_id] = mname
            self.mark_dirty_parent(mname, ev.parent_id)
            # 事件缺大小/pickcode 时重列父目录取真实值
            if size <= 0 or not is_valid_file_pickcode(pc):
                pulls.append(
                    PullRequest(cid=ev.parent_id, kind="relist", reason="meta_incomplete", event_id=ev.id, mapping_name=mname, delay_sec=15)
                )
            return "upsert_metadata", pulls
        if (old_meta := t.meta_files.pop(ev.file_id, None)) is not None:
            self.mark_dirty_parent(mname, old_meta.pid)
        if kind is None:
            # 115 偶发新上传视频事件暂缺 file_size (size==0) 触发最小体积过滤：登记目录重列核实，不静默丢弃
            ext_chk = extract_file_ext(name).lower()
            if size == 0 and ext_chk in self.cfg.filters.video_exts and self.cfg.filters.min_video_size_bytes > 0:
                pulls.append(
                    PullRequest(
                        cid=ev.parent_id,
                        kind="relist",
                        reason="zero_size_video",
                        event_id=ev.id,
                        mapping_name=mname,
                        delay_sec=10,
                    )
                )
                return "relist_zero_size", pulls
            # 改名后由媒体变成非媒体（或被过滤）：从树移除
            if ev.file_id in t.files or ev.file_id in t.aux_subs:
                self._remove_file(mname, ev.file_id)
                return "delete_filtered", pulls
            return "ignored_ext", pulls

        dir_parts = self._dir_parts(t, ev.parent_id)
        ext = extract_file_ext(name).lower()
        rf = RemoteFile(
            fid=ev.file_id,
            pid=ev.parent_id,
            name=name,
            size=size,
            sha1=sha1,
            pickcode=pc,
            mtime=mtime,
            dir_parts=dir_parts,
            ext=ext,
            kind=kind,
        )

        # 若此前在其他父目录，标记旧父目录脏并重配旧目录字幕
        old_rf = t.files.get(ev.file_id) or t.aux_subs.get(ev.file_id)
        old_pid = old_rf.pid if old_rf is not None else ""
        if old_pid and old_pid != ev.parent_id:
            self.mark_dirty_parent(mname, old_pid)

        t.files.pop(ev.file_id, None)
        t.aux_subs.pop(ev.file_id, None)
        self.file_owner[ev.file_id] = mname
        self.mark_dirty_parent(mname, ev.parent_id)

        if kind == "video":
            t.files[ev.file_id] = rf
            rematch_subtitles_in_dir(t, ev.parent_id, self.cfg)
            if old_pid and old_pid != ev.parent_id:
                rematch_subtitles_in_dir(t, old_pid, self.cfg)
            if not sha1 or not is_valid_file_pickcode(pc):
                pulls.append(
                    PullRequest(
                        cid=ev.parent_id,
                        kind="relist",
                        reason="no_sha1" if not sha1 else "invalid_pickcode",
                        event_id=ev.id,
                        mapping_name=mname,
                        delay_sec=15,
                    )
                )
            elif subs_on and not t.subs_complete and t.mapping.files_type_filter != 4:
                pulls.append(
                    PullRequest(
                        cid=ev.parent_id,
                        kind="relist",
                        reason="subs_aux",
                        event_id=ev.id,
                        mapping_name=mname,
                    )
                )
            return "upsert_video", pulls

        # 外挂字幕：先放入 aux_subs 再由目录重匹配决定是否进入 tree.files
        t.aux_subs[ev.file_id] = rf
        rematch_subtitles_in_dir(t, ev.parent_id, self.cfg)
        if old_pid and old_pid != ev.parent_id:
            rematch_subtitles_in_dir(t, old_pid, self.cfg)
        return "upsert_subtitle", pulls

    def _infer_is_dir(self, ev: LifeEvent) -> Optional[bool]:
        """稳健判型：优先利用 115 file_category 与 pick_code 首字母（f=目录, a~e=文件），绝不简单以 not sha1 判目录。"""
        if ev.is_dir_hint is not None:
            return ev.is_dir_hint
        if ev.pickcode and ev.pickcode[0] in ("f", "F"):
            return True
        if is_valid_file_pickcode(ev.pickcode):
            return False
        if ev.file_id in self.dir_owner or ev.file_id in self._stashed:
            return True
        if ev.file_id in self.file_owner or ev.file_id in self._removed:
            return False
        ext = extract_file_ext(ev.name).lower()
        if ext and (ext in self.cfg.filters.video_exts or ext in self.cfg.subtitles.exts):
            return False
        parent_own = self.dir_owner.get(ev.parent_id)
        if parent_own is not None and is_metadata_file(
            ev.name, self.cfg, self.cfg.metadata_exts(self.trees[parent_own[0]].mapping)
        ):
            return False
        if ev.size > 0:
            return False
        return None

    def _is_media_or_sub_name(self, name: str) -> bool:
        ext = extract_file_ext(name).lower()
        return bool(ext and (ext in self.cfg.filters.video_exts or ext in self.cfg.subtitles.exts))

    def _mark_stashed_tainted_if_hit(self, cid: str) -> None:
        for st in self._stashed.values():
            if not st.tainted and (cid in st.dirs or cid in st.excluded_cids):
                st.tainted = True

    def _restore_stashed_into(self, dst_mname: str, st: _StashedSubtree, new_pid: str, new_name: str) -> None:
        """将批内暂存的干净子树无损挂回目标 mapping（0 补拉请求）。"""
        t = self.trees[dst_mname]
        parent_parts = self._dir_parts(t, new_pid)
        root_parts = (*parent_parts, new_name or st.name)
        t.dirs[st.cid] = (new_pid, new_name or st.name, root_parts)
        t.all_descendant_cids.add(st.cid)
        self.dir_owner[st.cid] = (dst_mname, "included")

        for cid, (pid, nm, parts) in st.dirs.items():
            if cid == st.cid:
                continue
            t.dirs[cid] = (pid, nm, parts)
            t.all_descendant_cids.add(cid)
            self.dir_owner[cid] = (dst_mname, "included")
        for cid in st.excluded_cids:
            t.excluded_cids.add(cid)
            t.all_descendant_cids.add(cid)
            self.dir_owner[cid] = (dst_mname, "excluded")
        for cid in st.pending_cids:
            t.pending_cids.add(cid)
        for fid, rf in st.files.items():
            t.files[fid] = rf
            self.file_owner[fid] = dst_mname
        for fid, rf in st.aux_subs.items():
            t.aux_subs[fid] = rf
            self.file_owner[fid] = dst_mname

        # 来源清单覆盖不全时，目标清单也不再完整（下次全量会提示强制拉取）
        t.meta_exts = t.meta_exts & st.meta_exts
        if self.cfg.metadata_exts(t.mapping):
            for fid, rf in st.meta_files.items():
                t.meta_files[fid] = rf
                self.file_owner[fid] = dst_mname

        self._recompute_subtree_parts(dst_mname, st.cid)
        self.mark_dirty_subtree(dst_mname, st.cid)
        self.mark_dirty_parent(dst_mname, new_pid)

    def _transplant_dir_between_mappings(self, src_m: str, dst_m: str, cid: str, new_pid: str, new_name: str) -> None:
        """跨 mapping 移动目录：内存直接移植整棵子树，零 API 请求。"""
        self._detach_dir_subtree(src_m, cid, stash=True)
        st = self._stashed.pop(cid, None)
        if st is not None:
            self._restore_stashed_into(dst_m, st, new_pid, new_name)

    def _skip_by_snapshot(self, mname: str, ev: LifeEvent) -> bool:
        t = self.trees[mname]
        if int(t.life_cursor or 0) > 0:
            return bool(ev.id > 0 and ev.id <= int(t.life_cursor))
        return bool(t.snapshot_at > 0 and ev.update_time > 0 and ev.update_time < (t.snapshot_at - SNAPSHOT_SKEW_SECONDS))

    def apply_event(self, ev: LifeEvent) -> ApplyOutcome:
        """将单条生活事件作用于内存树集合；严格剔除非监控目录事件。"""
        et = ev.type
        if et in IGNORE_BEHAVIOR_TYPES:
            return ApplyOutcome(event_id=ev.id, state="ignored", action="ignore_type")

        fid = ev.file_id
        pid = ev.parent_id
        self._mark_stashed_tainted_if_hit(pid)
        self._mark_stashed_tainted_if_hit(fid)
        if ev.name and fid in self._stashed:
            self._stashed[fid].name = ev.name  # 移出期间改名：移回事件缺名时沿用最新名字

        # ---- 0. 根目录自身事件保护（绝不删库，仅标记告警）
        dir_own = self.dir_owner.get(fid)
        if dir_own is not None and dir_own[1] == "root":
            mname = dir_own[0]
            if self._skip_by_snapshot(mname, ev):
                return ApplyOutcome(event_id=ev.id, state="ignored", action="skip_snapshot", mapping_names=(mname,))
            if et == DELETE_BEHAVIOR_TYPE:
                self.root_flags[mname] = "root_deleted"
                return ApplyOutcome(
                    event_id=ev.id, state="applied", action="root_deleted",
                    mapping_names=(mname,), root_flag=(mname, "root_deleted"),
                )
            if et in (5, 6, 20, 24):
                if ev.name:
                    t = self.trees[mname]
                    sp = t.scan_path.rstrip("/")
                    if "/" in sp:
                        t.scan_path = sp.rsplit("/", 1)[0] + "/" + ev.name
                    elif sp:
                        t.scan_path = "/" + ev.name
                self.root_flags[mname] = "root_renamed"
                return ApplyOutcome(
                    event_id=ev.id, state="applied", action="root_renamed",
                    mapping_names=(mname,), root_flag=(mname, "root_renamed"),
                )
            return ApplyOutcome(event_id=ev.id, state="ignored", action="root_noop", mapping_names=(mname,))

        parent_own = self.dir_owner.get(pid)
        file_own = self.file_owner.get(fid)

        # ---- 1. 未知事件类型：仅当父目录在受控树内时保守登记重列，否则彻底剔除
        if et not in _KNOWN_MUTATION_TYPES:
            if parent_own is not None and parent_own[1] in ("root", "included"):
                mname = parent_own[0]
                if self._skip_by_snapshot(mname, ev):
                    return ApplyOutcome(event_id=ev.id, state="ignored", action="skip_snapshot", mapping_names=(mname,))
                return ApplyOutcome(
                    event_id=ev.id,
                    state="applied",
                    action="unknown_type_relist",
                    mapping_names=(mname,),
                    pulls=[PullRequest(cid=pid, kind="relist", reason=f"unknown_type_{et}", event_id=ev.id, mapping_name=mname)],
                )
            return ApplyOutcome(event_id=ev.id, state="outside", action="outside_unknown")

        # ---- 2. 删除事件 (22)
        if et == DELETE_BEHAVIOR_TYPE:
            if dir_own is not None:
                mname, dkind = dir_own
                if self._skip_by_snapshot(mname, ev):
                    return ApplyOutcome(event_id=ev.id, state="ignored", action="skip_snapshot", mapping_names=(mname,))
                if dkind == "excluded":
                    t = self.trees[mname]
                    t.excluded_cids.discard(fid)
                    t.all_descendant_cids.discard(fid)
                    self.dir_owner.pop(fid, None)
                    return ApplyOutcome(event_id=ev.id, state="outside", action="delete_excluded")
                self._detach_dir_subtree(mname, fid, stash=False)
                return ApplyOutcome(event_id=ev.id, state="applied", action="delete_dir", mapping_names=(mname,))
            if file_own is not None:
                if self._skip_by_snapshot(file_own, ev):
                    return ApplyOutcome(event_id=ev.id, state="ignored", action="skip_snapshot", mapping_names=(file_own,))
                self._remove_file(file_own, fid)
                return ApplyOutcome(event_id=ev.id, state="applied", action="delete_file", mapping_names=(file_own,))
            return ApplyOutcome(event_id=ev.id, state="outside", action="outside_delete")

        # ---- 3. 判型：目录 vs 文件 vs 无法判型
        is_dir = self._infer_is_dir(ev)
        if is_dir is None or not (ev.name or dir_own or file_own or fid in self._stashed or fid in self._removed):
            if parent_own is not None and parent_own[1] in ("root", "included"):
                mname = parent_own[0]
                if self._skip_by_snapshot(mname, ev):
                    return ApplyOutcome(event_id=ev.id, state="ignored", action="skip_snapshot", mapping_names=(mname,))
                return ApplyOutcome(
                    event_id=ev.id,
                    state="applied",
                    action="ambiguous_relist",
                    mapping_names=(mname,),
                    pulls=[PullRequest(cid=pid, kind="relist", reason="ambiguous_kind", event_id=ev.id, mapping_name=mname)],
                )
            return ApplyOutcome(event_id=ev.id, state="outside", action="outside_ambiguous")

        # ---- 4. 目录事件分支（17 新建、14/18 接收/复制、20 改名、5/6 移动）
        if is_dir:
            # 4a. 移出到受控范围外或过滤目录
            if parent_own is None or parent_own[1] == "excluded":
                if dir_own is not None:
                    src_m, src_k = dir_own
                    if self._skip_by_snapshot(src_m, ev):
                        return ApplyOutcome(event_id=ev.id, state="ignored", action="skip_snapshot", mapping_names=(src_m,))
                    if src_k == "included":
                        self._detach_dir_subtree(src_m, fid, stash=(et in MOVE_TYPES))
                        return ApplyOutcome(event_id=ev.id, state="applied", action="dir_moved_out", mapping_names=(src_m,))
                    # 原先就是 excluded，移出仅清 excluded 记录
                    self.trees[src_m].excluded_cids.discard(fid)
                    self.trees[src_m].all_descendant_cids.discard(fid)
                    self.dir_owner.pop(fid, None)
                    return ApplyOutcome(event_id=ev.id, state="outside", action="excluded_moved_out")
                return ApplyOutcome(event_id=ev.id, state="outside", action="outside_dir")

            # 4b. 目标父目录在受控树内 (dst_m)
            dst_m = parent_own[0]
            dst_t = self.trees[dst_m]
            if self._skip_by_snapshot(dst_m, ev):
                return ApplyOutcome(event_id=ev.id, state="ignored", action="skip_snapshot", mapping_names=(dst_m,))
            if dir_own is not None and self._skip_by_snapshot(dir_own[0], ev):
                # 源映射快照已含该事件却仍持有此目录：目录后来已移回，事件过期，不得拆走
                return ApplyOutcome(event_id=ev.id, state="ignored", action="skip_snapshot", mapping_names=(dir_own[0],))

            parent_parts = self._dir_parts(dst_t, pid)
            new_name = ev.name or (dst_t.dirs[fid][1] if fid in dst_t.dirs else self._stashed[fid].name if fid in self._stashed else "")
            new_parts = (*parent_parts, new_name) if new_name else parent_parts
            will_exclude = dir_parts_excluded(new_parts, self.cfg)

            # 情况 A：已知受控目录（同 mapping 改名/移动，或跨 mapping 移动）
            if dir_own is not None:
                src_m, src_k = dir_own
                if will_exclude:
                    # included -> excluded：移除子树文件并标记为 excluded
                    if src_k == "included":
                        self._detach_dir_subtree(src_m, fid, stash=False)
                    else:
                        self.trees[src_m].excluded_cids.discard(fid)
                        self.dir_owner.pop(fid, None)
                    dst_t.excluded_cids.add(fid)
                    dst_t.all_descendant_cids.add(fid)
                    self.dir_owner[fid] = (dst_m, "excluded")
                    mnames = (src_m,) if src_m == dst_m else (src_m, dst_m)
                    return ApplyOutcome(event_id=ev.id, state="applied", action="dir_excluded", mapping_names=mnames)

                if src_k == "excluded":
                    # excluded -> included：原先子树未记录文件，必须补拉子树
                    self.trees[src_m].excluded_cids.discard(fid)
                    dst_t.dirs[fid] = (pid, new_name, new_parts)
                    dst_t.all_descendant_cids.add(fid)
                    dst_t.pending_cids.add(fid)
                    self.dir_owner[fid] = (dst_m, "included")
                    self.mark_dirty_subtree(dst_m, fid)
                    return ApplyOutcome(
                        event_id=ev.id,
                        state="applied",
                        action="dir_unexcluded_pull",
                        mapping_names=(dst_m,),
                        pulls=[PullRequest(cid=fid, kind="subtree", reason="unexcluded", event_id=ev.id, mapping_name=dst_m)],
                    )

                # included -> included
                if src_m == dst_m:
                    old_pid = dst_t.dirs[fid][0]
                    dst_t.dirs[fid] = (pid, new_name, new_parts)
                    self._recompute_subtree_parts(dst_m, fid)
                    self.mark_dirty_subtree(dst_m, fid)
                    if old_pid != pid:
                        self.mark_dirty_parent(dst_m, old_pid)
                        self.mark_dirty_parent(dst_m, pid)
                    # 全量拉树窗口内（list_files_flat 后、list_dirs_flat 前）复制/接收进来的目录
                    # 会以空目录进入快照，收到 14/18 事件时必须补拉其子树以补齐视频文件
                    if et in SUBTREE_TYPES:
                        dst_t.pending_cids.add(fid)
                        reason = "receive_files" if et == 14 else "copy_folder"
                        return ApplyOutcome(
                            event_id=ev.id,
                            state="applied",
                            action=f"dir_{reason}_pull",
                            mapping_names=(dst_m,),
                            pulls=[PullRequest(cid=fid, kind="subtree", reason=reason, event_id=ev.id, mapping_name=dst_m)],
                        )
                    act = "rename_dir" if et == 20 else "move_dir"
                    return ApplyOutcome(event_id=ev.id, state="applied", action=act, mapping_names=(dst_m,))

                # 跨 mapping 移动（零 API 内存移植）
                self._transplant_dir_between_mappings(src_m, dst_m, fid, pid, new_name)
                return ApplyOutcome(event_id=ev.id, state="applied", action="cross_move_dir", mapping_names=(src_m, dst_m))

            # 情况 B：未知目录落入受控树（新建 / 分享接收 / 复制 / 外部移入 / 批内移回）
            if will_exclude:
                dst_t.excluded_cids.add(fid)
                dst_t.all_descendant_cids.add(fid)
                self.dir_owner[fid] = (dst_m, "excluded")
                return ApplyOutcome(event_id=ev.id, state="outside", action="new_dir_excluded")

            stashed = self._stashed.pop(fid, None)
            if stashed is not None and not stashed.tainted and et in MOVE_TYPES:
                self._restore_stashed_into(dst_m, stashed, pid, new_name)
                return ApplyOutcome(event_id=ev.id, state="applied", action="dir_restored_in_batch", mapping_names=(dst_m,))

            dst_t.dirs[fid] = (pid, new_name, new_parts)
            dst_t.all_descendant_cids.add(fid)
            self.dir_owner[fid] = (dst_m, "included")
            self.mark_dirty_subtree(dst_m, fid)

            # 17 新建目录为空目录无需补拉；14 接收 / 18 复制 / 5,6 外部移入必须补拉整棵子树
            need_pull = (et in SUBTREE_TYPES) or (et in MOVE_TYPES) or (et not in (17,))
            if need_pull:
                dst_t.pending_cids.add(fid)
                reason = "receive_files" if et == 14 else ("copy_folder" if et == 18 else "move_in")
                return ApplyOutcome(
                    event_id=ev.id,
                    state="applied",
                    action=f"dir_{reason}_pull",
                    mapping_names=(dst_m,),
                    pulls=[PullRequest(cid=fid, kind="subtree", reason=reason, event_id=ev.id, mapping_name=dst_m)],
                )
            return ApplyOutcome(event_id=ev.id, state="applied", action="new_dir", mapping_names=(dst_m,))

        # ---- 5. 文件事件分支（1/2 上传、23 复制、14 单文件接收、24 改名、5/6 移动）
        if parent_own is None or parent_own[1] == "excluded":
            # 已知受控文件移出到监控根外或过滤目录 -> 删除
            if file_own is not None:
                if self._skip_by_snapshot(file_own, ev):
                    return ApplyOutcome(event_id=ev.id, state="ignored", action="skip_snapshot", mapping_names=(file_own,))
                self._remove_file(file_own, fid)
                return ApplyOutcome(event_id=ev.id, state="applied", action="file_moved_out", mapping_names=(file_own,))
            # 非监控目录的外部事件：彻底剔除；仅当是媒体/字幕扩展名且父目录完全未知（非 excluded）时附带 unknown_parent_cid 供 P1 探测
            unk_pid = pid if (parent_own is None and self._is_media_or_sub_name(ev.name)) else ""
            return ApplyOutcome(
                event_id=ev.id,
                state="outside",
                action="outside_excluded" if parent_own is not None else "outside_file",
                unknown_parent_cid=unk_pid,
            )

        dst_m = parent_own[0]
        if self._skip_by_snapshot(dst_m, ev):
            return ApplyOutcome(event_id=ev.id, state="ignored", action="skip_snapshot", mapping_names=(dst_m,))

        existing_rf: Optional[RemoteFile] = self._removed.get(fid)
        mnames: list[str] = [dst_m]
        if file_own is not None:
            src_t = self.trees[file_own]
            existing_rf = src_t.files.get(fid) or src_t.aux_subs.get(fid) or src_t.meta_files.get(fid)
            if file_own != dst_m:
                # 跨 mapping 移动文件
                if not self._skip_by_snapshot(file_own, ev):
                    self._remove_file(file_own, fid)
                    mnames.insert(0, file_own)

        act, pulls = self._upsert_file_into(dst_m, ev, existing=existing_rf)
        if act == "ignored_ext":
            return ApplyOutcome(event_id=ev.id, state="outside", action="ignored_ext")
        return ApplyOutcome(
            event_id=ev.id,
            state="applied",
            action=act,
            mapping_names=tuple(mnames),
            pulls=pulls,
        )

    def bootstrap_ancestors(self, mname: str, ancestors: Sequence[tuple[str, str]]) -> Optional[str]:
        """将未知父探测返回的祖先链 [(cid, name), ...]（自 scan_cid 下第一级起至目标目录）挂入受控树；命中过滤目录则返回 None。"""
        t = self.trees.get(mname)
        if t is None or not ancestors:
            return None
        cur_pid = t.scan_cid
        cur_parts: tuple[str, ...] = ()
        for item in ancestors:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            cid = str(item[0] or "").strip()
            name = str(item[1] or "")
            if not cid or cid == t.scan_cid:
                continue
            next_parts = (*cur_parts, name) if name else cur_parts
            if cid in t.excluded_cids or dir_parts_excluded(next_parts, self.cfg):
                t.excluded_cids.add(cid)
                t.all_descendant_cids.add(cid)
                self.dir_owner[cid] = (mname, "excluded")
                last_item = ancestors[-1]
                last_cid = str(last_item[0] or "").strip() if isinstance(last_item, (list, tuple)) and len(last_item) >= 2 else ""
                if last_cid and last_cid != t.scan_cid:
                    t.excluded_cids.add(last_cid)
                    t.all_descendant_cids.add(last_cid)
                    self.dir_owner[last_cid] = (mname, "excluded")
                return None
            if cid not in t.dirs:
                t.dirs[cid] = (cur_pid, name, next_parts)
                t.all_descendant_cids.add(cid)
                self.dir_owner[cid] = (mname, "included")
                self.mark_dirty_subtree(mname, cid)
            cur_pid = cid
            cur_parts = t.dirs[cid][2]
        return cur_pid if cur_pid != t.scan_cid else None

    def merge_pull_payload(self, root_cid: str, payload: Mapping[str, Any]) -> tuple[Optional[str], list[PullRequest]]:
        """将 N2 拉取就绪的子树或目录重列载荷合并到对应受控树中，解除 pending 冻结并标脏。返回 (mapping_name, followup_pulls)。"""
        own = self.dir_owner.get(root_cid)
        if own is None and payload.get("mapping_name") and payload.get("ancestors"):
            boot_m = str(payload.get("mapping_name"))
            if boot_m in self.trees:
                boot_cid = self.bootstrap_ancestors(boot_m, payload["ancestors"])
                if boot_cid:
                    own = self.dir_owner.get(root_cid)
        if own is None or own[1] not in ("root", "included"):
            return None, []
        mname = own[0]
        t = self.trees[mname]
        kind = str(payload.get("kind") or "subtree")
        base_parts = self._dir_parts(t, root_cid)
        subs_on = self._mapping_subs_on(t)
        meta_exts = self.cfg.metadata_exts(t.mapping)
        raw_dirs = payload.get("dirs") or []
        raw_files = payload.get("files") or []
        followup_pulls: list[PullRequest] = []

        def _add_meta(f: Mapping[str, Any], fid: str, pid: str, name: str) -> bool:
            if not is_metadata_file(name, self.cfg, meta_exts):
                return False
            t.meta_files[fid] = RemoteFile(
                fid,
                pid,
                name,
                max(0, int(f.get("size") or 0)),
                normalize_sha1(str(f.get("sha1") or "")),
                str(f.get("pickcode") or "").strip(),
                int(f.get("mtime") or 0),
                (),
                extract_file_ext(name).lower(),
                "metadata",
            )
            self.file_owner[fid] = mname
            return True

        def _drop_meta(pids: set[str]) -> None:
            for fid, rf in list(t.meta_files.items()):
                if rf.pid in pids:
                    del t.meta_files[fid]
                    if self.file_owner.get(fid) == mname:
                        self.file_owner.pop(fid, None)

        if kind == "relist":
            # 单层重列：先清理该目录直属的旧文件，再用最新列表覆盖；若发现新子目录自动追加 subtree 补拉
            _drop_meta({root_cid})
            for fid, rf in list(t.files.items()):
                if rf.pid == root_cid:
                    t.files.pop(fid, None)
                    if self.file_owner.get(fid) == mname:
                        self.file_owner.pop(fid, None)
            for fid, rf in list(t.aux_subs.items()):
                if rf.pid == root_cid:
                    t.aux_subs.pop(fid, None)
                    if self.file_owner.get(fid) == mname:
                        self.file_owner.pop(fid, None)
            for d in raw_dirs:
                dcid = str(d.get("cid") or "").strip()
                dname = str(d.get("name") or "")
                if not dcid or not dname or dcid == t.scan_cid or dcid in self.dir_owner:
                    continue
                dparts = (*base_parts, dname)
                if dir_parts_excluded(dparts, self.cfg):
                    t.excluded_cids.add(dcid)
                    t.all_descendant_cids.add(dcid)
                    self.dir_owner[dcid] = (mname, "excluded")
                else:
                    t.dirs[dcid] = (root_cid, dname, dparts)
                    t.all_descendant_cids.add(dcid)
                    t.pending_cids.add(dcid)
                    self.dir_owner[dcid] = (mname, "included")
                    self.mark_dirty_subtree(mname, dcid)
                    followup_pulls.append(
                        PullRequest(cid=dcid, kind="subtree", reason="relist_new_dir", mapping_name=mname)
                    )
            for f in raw_files:
                fid = str(f.get("fid") or "").strip()
                fname = str(f.get("name") or "")
                if not fid or not fname or _add_meta(f, fid, root_cid, fname):
                    continue
                fsize = max(0, int(f.get("size") or 0))
                fkind = classify_file(
                    fname, fsize, self.cfg, include_subs=subs_on, files_type_filter=t.mapping.files_type_filter
                )
                if fkind is None:
                    continue
                rf = RemoteFile(
                    fid=fid,
                    pid=root_cid,
                    name=fname,
                    size=fsize,
                    sha1=normalize_sha1(str(f.get("sha1") or "")),
                    pickcode=str(f.get("pickcode") or "").strip(),
                    mtime=int(f.get("mtime") or 0),
                    dir_parts=base_parts,
                    ext=extract_file_ext(fname).lower(),
                    kind=fkind,
                )
                if fkind == "video":
                    t.files[fid] = rf
                else:
                    t.aux_subs[fid] = rf
                self.file_owner[fid] = mname
            rematch_subtitles_in_dir(t, root_cid, self.cfg)
            t.pending_cids.discard(root_cid)
            self.mark_dirty_parent(mname, root_cid)
            return mname, followup_pulls

        # kind == "subtree"：先摘除 root_cid 下已有后代（保留 root_cid 自身）再整棵重建
        old_desc = self._collect_descendant_cids(t, root_cid)
        _drop_meta(old_desc)
        for cid in old_desc:
            if cid == root_cid or cid == t.scan_cid:
                continue
            t.dirs.pop(cid, None)
            t.excluded_cids.discard(cid)
            t.all_descendant_cids.discard(cid)
            t.pending_cids.discard(cid)
            if self.dir_owner.get(cid, ("", ""))[0] == mname:
                self.dir_owner.pop(cid, None)
        for fid, rf in list(t.files.items()):
            if rf.pid in old_desc:
                t.files.pop(fid, None)
                if self.file_owner.get(fid) == mname:
                    self.file_owner.pop(fid, None)
        for fid, rf in list(t.aux_subs.items()):
            if rf.pid in old_desc:
                t.aux_subs.pop(fid, None)
                if self.file_owner.get(fid) == mname:
                    self.file_owner.pop(fid, None)

        raw_dir_map: dict[str, tuple[str, str]] = {}
        for d in raw_dirs:
            dcid = str(d.get("cid") or "").strip()
            dpid = str(d.get("pid") or "").strip()
            dname = str(d.get("name") or "")
            if dcid and dname:
                raw_dir_map[dcid] = (dpid, dname)

        resolved: dict[str, Optional[tuple[str, ...]]] = {root_cid: base_parts}

        def _trace(cid: str) -> Optional[tuple[str, ...]]:
            if cid in resolved:
                return resolved[cid]
            chain: list[tuple[str, str]] = []
            visiting: set[str] = set()
            cur = cid
            while cur != root_cid:
                if cur in resolved:
                    base = resolved[cur]
                    if base is None:
                        for cn, _ in chain:
                            resolved[cn] = None
                        return None
                    acc = base
                    for cn, nm in reversed(chain):
                        acc = (*acc, nm)
                        resolved[cn] = acc
                    return resolved[cid]
                if cur == "0" or cur in visiting or len(chain) >= 128 or cur not in raw_dir_map:
                    for cn, _ in chain:
                        resolved[cn] = None
                    return None
                visiting.add(cur)
                pp, nm = raw_dir_map[cur]
                chain.append((cur, nm))
                cur = pp
            acc = base_parts
            for cn, nm in reversed(chain):
                acc = (*acc, nm)
                resolved[cn] = acc
            return resolved[cid]

        sub_included: set[str] = {root_cid}
        sub_excluded: set[str] = set()
        for dcid, (dpid, dname) in raw_dir_map.items():
            if dcid == root_cid or dcid == t.scan_cid:
                continue
            parts = _trace(dcid)
            if parts is None:
                continue
            t.all_descendant_cids.add(dcid)
            if dir_parts_excluded(parts, self.cfg):
                t.excluded_cids.add(dcid)
                sub_excluded.add(dcid)
                self.dir_owner[dcid] = (mname, "excluded")
            else:
                t.dirs[dcid] = (dpid, dname, parts)
                sub_included.add(dcid)
                self.dir_owner[dcid] = (mname, "included")

        touched_pids: set[str] = set()
        for f in raw_files:
            fid = str(f.get("fid") or "").strip()
            fpid = str(f.get("pid") or "").strip()
            fname = str(f.get("name") or "")
            if not fid or not fname or fpid in sub_excluded or fpid not in sub_included:
                continue
            if _add_meta(f, fid, fpid, fname):
                touched_pids.add(fpid)
                continue
            fsize = max(0, int(f.get("size") or 0))
            fkind = classify_file(
                fname, fsize, self.cfg, include_subs=subs_on, files_type_filter=t.mapping.files_type_filter
            )
            if fkind is None:
                continue
            dparts = self._dir_parts(t, fpid)
            rf = RemoteFile(
                fid=fid,
                pid=fpid,
                name=fname,
                size=fsize,
                sha1=normalize_sha1(str(f.get("sha1") or "")),
                pickcode=str(f.get("pickcode") or "").strip(),
                mtime=int(f.get("mtime") or 0),
                dir_parts=dparts,
                ext=extract_file_ext(fname).lower(),
                kind=fkind,
            )
            if fkind == "video":
                t.files[fid] = rf
            else:
                t.aux_subs[fid] = rf
            self.file_owner[fid] = mname
            touched_pids.add(fpid)

        for fpid in touched_pids:
            rematch_subtitles_in_dir(t, fpid, self.cfg)
        t.pending_cids.discard(root_cid)
        self.mark_dirty_subtree(mname, root_cid)
        return mname, followup_pulls


def row_to_life_event(row: Mapping[str, Any]) -> LifeEvent:
    """将 SQLite life_events 表行还原为 LifeEvent（利用 115 pickcode 前缀 f=目录, a~e=文件精确判型）。"""
    et = int(row["type"])
    sha1 = str(row.get("sha1") or "").strip().upper()
    pc = str(row.get("pickcode") or "").strip()
    if et in DIR_ONLY_TYPES:
        hint: Optional[bool] = True
    elif pc and pc[0] in ("f", "F"):
        hint = True
    elif sha1 or et in (1, 11, 23) or is_valid_file_pickcode(pc):
        hint = False
    else:
        hint = None
    return LifeEvent(
        id=int(row["id"]),
        type=et,
        file_id=str(row["file_id"]),
        parent_id=str(row["parent_id"]),
        name=str(row.get("name") or ""),
        sha1=sha1,
        size=int(row.get("size") or 0),
        pickcode=pc,
        update_time=int(row.get("update_time") or 0),
        is_dir_hint=hint,
    )


__all__ = [
    "SNAPSHOT_SKEW_SECONDS",
    "PullRequest",
    "ApplyOutcome",
    "TreeIndex",
    "row_to_life_event",
]
