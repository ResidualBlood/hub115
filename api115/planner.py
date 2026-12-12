# -*- coding: utf-8 -*-
"""
115 无碰撞批量操作调度编译器（api115/planner.py，纯标准库，可离线使用）。

核心不变式：
  115 网盘允许同目录存在同名文件，fs_rename 遇到重名不会报错而会悄悄制造重复名；
  本编译器在执行前为每个文件分配三态调度策略（MR / RM / TMP），确保任意时刻任意目录都不产生同名节点：
    - SKIP        : 同目录且文件名已一致（0 次 API 调用）
    - INPLACE     : 同目录改名且目标名不与目录内其他文件冲突（P1 一步完成）
    - TMP_INPLACE : 同目录改名存在互换/链式冲突（P1 改临时名 -> P3 改最终名）
    - MR (首选)    : 原名在目标目录无冲突 -> P2 带原名移动 -> P3 在目标目录改最终名
    - RM          : 原名在目标冲突，但最终名在源目录无冲突 -> P1 在源目录改最终名 -> P2 移动
    - TMP         : 两端均有冲突 -> P1 改唯一临时名 {stem}.mt{fid}{ext} -> P2 移动 -> P3 改最终名
"""

from __future__ import annotations

import os
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional


def make_temp_filename(orig_name: str, fid: str) -> str:
    """生成全局唯一且严格保持扩展名语义不变的中转文件名（有扩展名保留原扩展名；无扩展名不引入点号）。"""
    safe_fid = "".join(c for c in str(fid) if c.isalnum()) or "tmp"
    stem, ext = os.path.splitext(orig_name)
    if stem and ext:
        max_stem = max(1, 200 - len(ext) - len(safe_fid) - 4)
        if len(stem) > max_stem:
            stem = stem[:max_stem]
        return f"{stem}.mt{safe_fid}{ext}"
    # 无扩展名（如 README 或 .gitignore）使用 __mt 后缀，绝不凭空添加点号导致扩展名变化
    max_base = max(1, 200 - len(safe_fid) - 5)
    base = orig_name[:max_base] if len(orig_name) > max_base else orig_name
    return f"{base}__mt{safe_fid}"


def prune_leaf_dirs(rel_dirs: Iterable[str]) -> list[str]:
    """
    从相对目录集合中仅保留最深叶子目录（剔除已有更深子路径的祖先目录），
    让 fs_makedirs_app 一次创建整条路径链，大幅减少 mkdir 调用次数。
    """
    cleaned = sorted(
        {"/".join(p for p in str(d).replace("\\", "/").strip("/").split("/") if p) for d in rel_dirs if str(d or "").strip("/")},
        key=lambda s: (-s.count("/"), s),
    )
    kept: list[str] = []
    covered_prefixes: set[str] = set()
    for d in cleaned:
        if d in covered_prefixes:
            continue
        kept.append(d)
        parts = d.split("/")
        for i in range(1, len(parts) + 1):
            covered_prefixes.add("/".join(parts[:i]))
    kept.sort()
    return kept


@dataclass
class FileMoveTask:
    """单个 115 文件迁移/改名任务的规范化输入。"""

    fid: str
    src_pid: str
    src_dir_key: str           # 源目录唯一键（如 cid 或标准化相对路径）
    src_rel_dir: str           # 源目录相对扫描根路径（供日志与回滚重建）
    dst_dir_key: str           # 目标目录唯一键（同目录判定依据）
    dst_rel_dir: str           # 目标目录相对输出根路径（供 mkdirs）
    old_name: str
    final_name: str
    act: str = "move"          # move / review / park / undo
    is_video: bool = False
    size: int = 0
    sha1: str = ""
    unit_idx: int = -1
    unit_label: str = ""
    tmdb_id: Optional[int] = None
    source_layer: str = ""
    reason: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class ScheduledTask:
    task: FileMoveTask
    mode: str                  # SKIP | INPLACE | TMP_INPLACE | MR | RM | TMP
    pre_name: str = ""         # P1 阶段改成的名字（为空表示 P1 不改名）
    move_name: str = ""        # P2 阶段移动时携带的名字
    post_name: str = ""        # P3 阶段改成的最终名（为空表示 P3 不改名）


@dataclass
class CompiledSchedule:
    mkdirs: list[str]
    items: list[ScheduledTask]
    pre_renames: list[ScheduledTask]
    moves_by_dst: dict[str, list[ScheduledTask]]   # dst_rel_dir -> [ScheduledTask]
    post_renames: list[ScheduledTask]
    skipped_noop: list[ScheduledTask]
    conflicts: list[ScheduledTask] = field(default_factory=list)


def compile_collision_free_schedule(
    tasks: list[FileMoveTask],
    *,
    existing_names_by_dir: Optional[Mapping[str, set[str]]] = None,
) -> CompiledSchedule:
    """
    为一批文件移动/改名任务编译无碰撞三态执行计划。
    existing_names_by_dir: dir_key -> 该目录执行前全部现存文件/目录名小写集合。
    """
    existing_map: dict[str, set[str]] = defaultdict(set)
    for dk, names in (existing_names_by_dir or {}).items():
        existing_map[dk] = {str(n).lower() for n in names if n}

    # 把源任务自身原名也补入源目录现存名集合（防止调用方未传全量源目录列表）
    for t in tasks:
        if t.old_name:
            existing_map[t.src_dir_key].add(t.old_name.lower())

    # 预先统计每个目标目录中所有任务最终名、同目录改名组、跨目录移出源名以及源目录内重名计数
    finals_by_dst: dict[str, set[str]] = defaultdict(set)
    same_dir_tasks: dict[str, list[FileMoveTask]] = defaultdict(list)
    moving_out_olds: dict[str, set[str]] = defaultdict(set)
    src_old_counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for t in tasks:
        finals_by_dst[t.dst_dir_key].add(t.final_name.lower())
        src_old_counts[t.src_dir_key][t.old_name.lower()] += 1
        if t.src_dir_key == t.dst_dir_key:
            if t.old_name != t.final_name:
                same_dir_tasks[t.src_dir_key].append(t)
        else:
            moving_out_olds[t.src_dir_key].add(t.old_name.lower())

    # 跟踪动态占用集合，保证不同任务之间在 P1 / P2 中转时也不互撞
    interim_in_dst: dict[str, set[str]] = defaultdict(set)
    pre_targets_in_src: dict[str, set[str]] = defaultdict(set)

    # 预判同目录改名是否存在互换/链式/跨目录移出占位冲突
    same_dir_conflict_fids: set[str] = set()
    for dk, group in same_dir_tasks.items():
        all_existing = existing_map.get(dk, set())
        group_olds = {t.old_name.lower() for t in group}
        group_finals_cnt: dict[str, int] = defaultdict(int)
        for t in group:
            group_finals_cnt[t.final_name.lower()] += 1
        out_olds = moving_out_olds.get(dk, set())
        for t in group:
            fl = t.final_name.lower()
            ol = t.old_name.lower()
            # 大小写互改、目标名等于现存名/同组其他原名/本批P2才移走的源名，或源目录原本就有同名重复件 -> 全部走 TMP_INPLACE
            if (
                (fl != ol and (fl in all_existing or fl in group_olds or fl in out_olds or group_finals_cnt[fl] > 1))
                or src_old_counts[dk][ol] > 1
            ):
                same_dir_conflict_fids.add(t.fid)

    scheduled: list[ScheduledTask] = []
    pre_renames: list[ScheduledTask] = []
    moves_by_dst: dict[str, list[ScheduledTask]] = defaultdict(list)
    post_renames: list[ScheduledTask] = []
    skipped_noop: list[ScheduledTask] = []
    conflicts: list[ScheduledTask] = []
    dst_dirs_needed: set[str] = set()
    claimed_finals_in_dst: dict[str, set[str]] = defaultdict(set)

    for t in tasks:
        old_l = t.old_name.lower()
        fin_l = t.final_name.lower()

        # 0. 同目录且无需改名：同时占住 claimed_finals_in_dst，防后续任务改名或移入同目标名制造重名
        if t.src_dir_key == t.dst_dir_key and t.old_name == t.final_name:
            claimed_finals_in_dst[t.dst_dir_key].add(fin_l)
            st = ScheduledTask(task=t, mode="SKIP", move_name=t.old_name)
            scheduled.append(st)
            skipped_noop.append(st)
            continue

        # 1. 同目录原地改名
        if t.src_dir_key == t.dst_dir_key:
            # 检查最终名是否撞到同目录中既不改名也不移出的现有文件，或与已分配最终名重复
            other_same_dir_olds = {x.old_name.lower() for x in same_dir_tasks.get(t.src_dir_key, [])}
            untouched_existing = (
                existing_map.get(t.src_dir_key, set())
                - other_same_dir_olds
                - moving_out_olds.get(t.src_dir_key, set())
            )
            if (fin_l != old_l and fin_l in untouched_existing) or fin_l in claimed_finals_in_dst[t.dst_dir_key]:
                st = ScheduledTask(task=t, mode="CONFLICT", move_name=t.old_name)
                scheduled.append(st)
                conflicts.append(st)
                continue
            claimed_finals_in_dst[t.dst_dir_key].add(fin_l)
            if t.fid in same_dir_conflict_fids:
                tmp_nm = make_temp_filename(t.old_name, t.fid)
                st = ScheduledTask(
                    task=t,
                    mode="TMP_INPLACE",
                    pre_name=tmp_nm,
                    move_name=tmp_nm,
                    post_name=t.final_name,
                )
                pre_targets_in_src[t.src_dir_key].add(tmp_nm.lower())
                pre_renames.append(st)
                post_renames.append(st)
            else:
                st = ScheduledTask(
                    task=t,
                    mode="INPLACE",
                    pre_name=t.final_name,
                    move_name=t.final_name,
                )
                pre_targets_in_src[t.src_dir_key].add(fin_l)
                pre_renames.append(st)
            scheduled.append(st)
            continue

        # 2. 跨目录移动：严格检查最终名是否与目标目录现存文件或同批已认领最终名冲突（防 115 静默造重名）
        if fin_l in existing_map.get(t.dst_dir_key, set()) or fin_l in claimed_finals_in_dst[t.dst_dir_key]:
            st = ScheduledTask(task=t, mode="CONFLICT", move_name=t.old_name)
            scheduled.append(st)
            conflicts.append(st)
            continue
        claimed_finals_in_dst[t.dst_dir_key].add(fin_l)

        if t.dst_rel_dir:
            dst_dirs_needed.add(t.dst_rel_dir)

        dst_busy = (
            existing_map.get(t.dst_dir_key, set())
            | interim_in_dst[t.dst_dir_key]
            | (finals_by_dst.get(t.dst_dir_key, set()) - {fin_l})
        )
        src_busy = existing_map.get(t.src_dir_key, set()) | pre_targets_in_src[t.src_dir_key]

        # 2.1 首选 MR（先带原名移动，移动成功后再在目标目录改名）
        if old_l not in dst_busy:
            interim_in_dst[t.dst_dir_key].add(old_l)
            need_post = (t.old_name != t.final_name)
            st = ScheduledTask(
                task=t,
                mode="MR",
                pre_name="",
                move_name=t.old_name,
                post_name=t.final_name if need_post else "",
            )
            moves_by_dst[t.dst_rel_dir].append(st)
            if need_post:
                post_renames.append(st)
            scheduled.append(st)
            continue

        # 2.2 次选 RM（在源目录先改成最终名，再移动）
        if (
            t.old_name != t.final_name
            and fin_l not in src_busy
            and fin_l not in existing_map.get(t.dst_dir_key, set())
            and fin_l not in interim_in_dst[t.dst_dir_key]
        ):
            pre_targets_in_src[t.src_dir_key].add(fin_l)
            interim_in_dst[t.dst_dir_key].add(fin_l)
            st = ScheduledTask(
                task=t,
                mode="RM",
                pre_name=t.final_name,
                move_name=t.final_name,
                post_name="",
            )
            pre_renames.append(st)
            moves_by_dst[t.dst_rel_dir].append(st)
            scheduled.append(st)
            continue

        # 2.3 兜底 TMP（源目录先改全局唯一临时名 -> 移动 -> 目标目录改最终名）
        tmp_nm = make_temp_filename(t.old_name, t.fid)
        pre_targets_in_src[t.src_dir_key].add(tmp_nm.lower())
        interim_in_dst[t.dst_dir_key].add(tmp_nm.lower())
        st = ScheduledTask(
            task=t,
            mode="TMP",
            pre_name=tmp_nm,
            move_name=tmp_nm,
            post_name=t.final_name,
        )
        pre_renames.append(st)
        moves_by_dst[t.dst_rel_dir].append(st)
        post_renames.append(st)
        scheduled.append(st)

    return CompiledSchedule(
        mkdirs=prune_leaf_dirs(dst_dirs_needed),
        items=scheduled,
        pre_renames=pre_renames,
        moves_by_dst=dict(moves_by_dst),
        post_renames=post_renames,
        skipped_noop=skipped_noop,
        conflicts=conflicts,
    )
