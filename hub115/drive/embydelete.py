# -*- coding: utf-8 -*-
"""
Emby 删片联动 115：用户在 Emby 删除影片 / 单集 / 季 / 剧后，把对应的受管文件移入 115 回收站（默认关闭）。

  - 只有插件的 deep.delete 会自动执行；Emby 原生 library.deleted 在扫库、改名、掉盘时同样会发，只进待确认；
  - 目标只从索引库取，提交前核对事件里的 STRM 内容、索引库、本地磁盘与 115 当前状态，任一不符都不删；
  - 台账 emby_delete.json 先落盘再动作；请求结果不明时只核对云端与回收站，绝不自动重发。
"""

from __future__ import annotations

import contextlib
import copy
import email
import json
import os
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator
from contextlib import closing
from logging import Logger
from pathlib import Path
from typing import Any, Optional

from api115.utils import normalize_115_path, parse_115_target

from ..core.config import HubConfig, MappingCfg
from ..core.db import connect, load_mapping_row
from ..core.fsutil import FilePerms, atomic_write_bytes
from ..core.locks import WriteLockBusyError, hub_write_lock
from ..core.naming import split_stem_ext
from ..sync.emby import map_rel_dir_to_emby
from ..sync.planner import _parse_hub115_strm_bytes
from ..sync.remote import _sub_matches_video_stems
from .scope import load_mapping_scopes
from .service import DriveConflictError, DriveNotFoundError, DriveService

DEEP = "deep.delete"
_EVENTS = (DEEP, "library.deleted")
_KINDS = ("Series", "Season", "Episode", "Movie")  # 兼作同批重叠时的认领顺序
_ACTIVE = ("queued", "running", "held")
_LOCAL_STATES = ("failed", "held", "needs_sync", "applying", "queued", "applied")  # 多次联动取最该注意的
_QUIET, _MAX_WAIT, _RETRY, _DAY = 15, 600, 60, 86400
_MAX_ACTIVE, _KEEP_DONE, _MAX_SUBMIT = 500, 300, 5000


class _Refuse(RuntimeError):
    """不满足删除条件；hold=True 表示转人工确认，否则直接跳过。"""

    def __init__(self, msg: str, *, hold: bool = False):
        super().__init__(msg)
        self.hold = hold


def parse_payload(ctype: str, raw: bytes) -> dict[str, Any]:
    """Emby Webhook 正文：JSON，或表单里的 data 字段。"""
    kind = ctype.split(";")[0].strip().lower()
    if kind == "multipart/form-data":
        msg = email.message_from_bytes(b"Content-Type: " + ctype.encode("latin-1", "replace") + b"\r\n\r\n" + raw)
        parts = msg.get_payload() if msg.is_multipart() else []
        raw = next((p.get_payload(decode=True) for p in parts if p.get_param("name", header="content-disposition") == "data"), b"")
    elif kind == "application/x-www-form-urlencoded":
        raw = (urllib.parse.parse_qs(raw.decode("utf-8")).get("data") or [""])[0].encode("utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("正文须为 JSON 对象")
    return data


def _evidence(description: str) -> list[list[str]]:
    """取 Description 里 Mount Paths 逐行列出的 STRM 内容 → [[pickcode, sha1]]；一行都认不出返回空。"""
    out: list[list[str]] = []
    for line in description.rpartition("Mount Paths:")[2].strip().split("\n\n")[0].splitlines():
        if line.strip():
            p = _parse_hub115_strm_bytes(line.strip().encode("ascii", "replace"))
            out.append([p.pickcode, p.sha1] if p else ["", ""])
    return out if any(pc for pc, _ in out) and "Mount Paths:" in description else []


def _locate(cfg: HubConfig, path: str) -> Optional[tuple[MappingCfg, str]]:
    """Emby 路径 → (映射, 相对路径)；路径非法、不在映射内或同时落在多个映射返回 None。"""
    hits = []
    for m in cfg.mappings:
        _, root, sep = map_rel_dir_to_emby("", m.local_root, m.emby_root)
        base = root if root.endswith(sep) else root + sep
        if path.startswith(base):
            hits.append((m, path[len(base):].split(sep)))
    if len(hits) != 1 or any(p in ("", ".", "..") or set(p) & set("/\\\0") for p in hits[0][1]):
        return None
    return hits[0][0], "/".join(hits[0][1])


def _stem(cfg: HubConfig, name: str) -> str:
    """与同步器匹配字幕时一致的主名。"""
    return split_stem_ext(name, preserve_leading=cfg.safety.naming_mode == "posix")[0].casefold()


def _pending(rec: dict[str, Any]) -> list[dict[str, Any]]:
    return [f for f in rec["files"] if f["status"] == "pending"]


class EmbyDeleteService:
    def __init__(self, cfg_getter: Callable[[], HubConfig], drive: DriveService, busy_fn: Callable[[], bool], logger: Logger):
        self._cfg = cfg_getter
        self._drive = drive
        self._busy = busy_fn
        self._log = logger
        self._path = cfg_getter().db_path.parent / "emby_delete.json"
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._st: Optional[dict[str, Any]] = None

    # ------------------------------------------------------------ 台账
    def _state(self) -> dict[str, Any]:
        with self._lock:
            if self._st is None:
                try:
                    st = json.loads(self._path.read_text(encoding="utf-8"))
                    if not isinstance(st.get("records"), list):
                        raise ValueError("缺少 records")
                    self._st = st
                except FileNotFoundError:
                    self._st = {"seq": 0, "records": [], "quota": [], "rejected": 0}
            return self._st

    @contextlib.contextmanager
    def _edit(self) -> Iterator[dict[str, Any]]:
        """在副本上修改，落盘成功才生效；写盘失败时内存与磁盘都保持原样。"""
        with self._lock:
            st = copy.deepcopy(self._state())
            yield st
            done = sorted((r for r in st["records"] if r["state"] not in _ACTIVE), key=lambda r: r["updated"])
            drop = {r["id"] for r in done[:-_KEEP_DONE]}
            st["records"] = [r for r in st["records"] if r["id"] not in drop]
            st["quota"] = [q for q in st["quota"] if q[0] > time.time() - _DAY]
            data = json.dumps(st, ensure_ascii=False).encode("utf-8")
            atomic_write_bytes(self._path, data, tag="embydel", fsync=True, perms=FilePerms(file_mode=0o600))
            self._st = st

    def _put(self, recs: Any, state: str, reason: str = "", *, delay: float = 0, **kw: Any) -> None:
        """更新一条或一组记录；一组在同一次落盘里生效。"""
        now, recs = time.time(), recs if isinstance(recs, list) else [recs]
        kw = {**kw, "state": state, "reason": reason, "not_before": now + delay, "updated": now}
        with self._edit() as st:
            self._replace(st, [{**copy.deepcopy(r), **kw} for r in recs])
        for r in recs:
            self._log.info("[hub115-embydel] #%s %s → %s %s", r["id"], r["type"], state, reason)

    @staticmethod
    def _replace(st: dict[str, Any], recs: list[dict[str, Any]], *, drop: bool = False) -> None:
        """按 id 写回；处理期间原生事件已被插件事件升级的，旧快照作废，留给下一轮。"""
        new = {(r["id"], r["event"]): r for r in recs}
        st["records"] = [
            new.get((r["id"], r["event"]), r) for r in st["records"] if not (drop and (r["id"], r["event"]) in new)
        ]

    # ------------------------------------------------------------ 接收与面板
    def receive(self, data: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        event, item = data.get("Event"), data.get("Item")
        if event not in _EVENTS:
            return 200, {"ok": True, "result": "ignored"}
        if not isinstance(item, dict):
            raise ValueError("缺少 Item")
        cfg, kind, path = self._cfg(), item.get("Type"), str(item.get("Path") or "")
        hit = _locate(cfg, path) if kind in _KINDS else None
        if hit is None or not (hit[0].enabled and hit[0].emby_delete) or (
            kind in ("Movie", "Episode") and not hit[1].lower().endswith(".strm")
        ):
            self._log.info("[hub115-embydel] 忽略 %s：类型、路径或映射开关不符（Type=%.20r）", event, kind)
            return 200, {"ok": True, "result": "ignored"}
        now, item_id = time.time(), str(item.get("Id") or "")
        hashes = _evidence(str(data.get("Description") or "")) if event == DEEP else []
        with self._edit() as st:
            for r in reversed(st["records"]):
                if (r["path"], r["item_id"]) != (path, item_id):
                    continue
                if r["state"] in _ACTIVE:
                    if event == DEEP and r["event"] != DEEP and r["state"] != "running" and not r["confirmed"]:
                        r.update(event=event, hashes=hashes, files=[], state="queued", reason="", at=now, updated=now)
                        return 200, {"ok": True, "result": "upgraded", "id": r["id"]}
                    return 200, {"ok": True, "result": "duplicate", "id": r["id"]}
                if r["state"] == "done" and now - r["updated"] < 600:
                    return 200, {"ok": True, "result": "duplicate", "id": r["id"]}
            if sum(r["state"] in _ACTIVE for r in st["records"]) >= _MAX_ACTIVE:
                st["rejected"] += 1
                return 429, {"ok": False, "error": "待处理的删除事件过多，已拒收"}
            st["seq"] += 1
            title = " · ".join(str(item[k]) for k in ("SeriesName", "Name") if item.get(k))[:200]
            st["records"].append({
                "id": st["seq"], "event": event, "type": kind, "item_id": item_id, "title": title, "path": path,
                "mapping": hit[0].name, "rel": hit[1], "hashes": hashes, "files": [], "at": now, "updated": now,
                "state": "queued", "reason": "", "not_before": 0, "confirmed": False, "limited": False,
            })
            rid = st["seq"]
        self.sync()
        return 200, {"ok": True, "result": "queued", "id": rid}

    def decide(self, ids: list[Any], action: str) -> int:
        if action not in ("confirm", "dismiss"):
            raise ValueError("action 仅支持 confirm 或 dismiss")
        if action == "confirm" and not self._cfg().emby_delete.enabled:
            raise DriveConflictError("Emby 删片联动未开启")
        n = 0
        with self._edit() as st:
            for r in st["records"]:
                if r["id"] in ids and r["state"] == "held":
                    n += 1
                    r.update(state="dismissed", updated=time.time())
                    if action == "confirm":
                        r.update(state="queued", reason="", not_before=0, confirmed=True, limited=False)
                        for f in r["files"]:
                            if f["status"] == "sent":
                                f["status"] = "pending"
        self.sync()
        return n

    def status(self) -> dict[str, Any]:
        st = self._state()
        recs = sorted(st["records"], key=lambda r: (r["state"] not in _ACTIVE, -r["updated"]))[: _MAX_ACTIVE + 50]
        out = []
        for i, r in enumerate(recs):
            ops = {f["op_id"] for f in r["files"] if f.get("op_id")} if i < 50 or r["state"] in _ACTIVE else set()
            local = {(self._drive.get_op_status(op) or {}).get("local_state", "") for op in ops}
            shown = r["files"] if r["state"] == "held" else r["files"][:50]
            out.append({
                **{k: r[k] for k in ("id", "event", "type", "title", "mapping", "rel", "at", "updated", "state", "reason")},
                "files": [{"name": f["name"], "status": f["status"]} for f in shown],
                "file_count": len(r["files"]), "todo": sum(f["status"] != "deleted" for f in r["files"]),
                "local_state": next((x for x in _LOCAL_STATES if x in local), ""),
            })
        used = sum(n for ts, n in st["quota"] if ts > time.time() - _DAY)
        return {"enabled": self._cfg().emby_delete.enabled, "records": out, "used_today": used, "rejected": st["rejected"]}

    # ------------------------------------------------------------ 后台线程
    def sync(self) -> None:
        """启用时、或台账里还有未完结的删除时确保线程在跑；面板启动与配置热更新时调用。"""
        with self._lock:
            if self._thread is None and not self._stop.is_set() and self._wanted():
                self._thread = threading.Thread(target=self._loop, name="hub115-embydel", daemon=True)
                self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _wanted(self) -> bool:
        if self._cfg().emby_delete.enabled:
            return True
        try:
            return any(r["state"] in ("queued", "running") for r in self._state()["records"])
        except (OSError, ValueError) as exc:
            self._log.warning("[hub115-embydel] 台账无法读取: %s", type(exc).__name__)
            return False

    def _loop(self) -> None:
        while not self._stop.wait(3):
            with self._lock:
                if not self._wanted():
                    self._thread = None
                    return
            try:
                self.tick()
            except Exception as exc:
                self._log.warning("[hub115-embydel] 处理异常，稍后重试: %s: %s", type(exc).__name__, exc)
                self._stop.wait(30)

    def tick(self) -> None:
        cfg, now = self._cfg(), time.time()
        recs = copy.deepcopy(self._state()["records"])
        for rec in recs:
            if rec["state"] == "running" and rec["not_before"] <= now:
                self._verify(cfg, rec)
        queued = [r for r in recs if r["state"] == "queued"]
        if not cfg.emby_delete.enabled:
            for rec in queued:
                self._put(rec, "skipped", "功能已关闭")
            return
        queued = [r for r in queued if r["not_before"] <= now]
        # 静默一段时间再整批处理：先把风暴收齐，也等 Emby 删完本地文件
        fresh = [r["at"] for r in queued if not r["confirmed"]]
        if fresh and now - max(fresh) < _QUIET and now - min(fresh) < _MAX_WAIT:
            queued = [r for r in queued if r["confirmed"]]
        if queued and not self._busy():
            try:
                queued = self._plan(cfg, queued)
            except WriteLockBusyError:
                return
            self._execute(cfg, queued)

    # ------------------------------------------------------------ 本地核对
    def _plan(self, cfg: HubConfig, batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """确定每条事件的目标文件并固化，应用数量上限；返回可以继续的记录。"""
        ed, ready, claimed = cfg.emby_delete, [], set()
        batch = sorted(batch, key=lambda r: (not r["confirmed"], r["event"] != DEEP, _KINDS.index(r["type"])))
        with hub_write_lock(cfg, wait_seconds=1.0), closing(connect(cfg.db_path, readonly=True)) as conn:
            errors: dict[int, _Refuse] = {}
            unsure = [(r["state"], f["fid"]) for r in self._state()["records"] for f in r["files"] if f["status"] == "sent"]
            for rec in batch:
                try:
                    if not rec["files"]:
                        rec["files"] = [f for f in self._resolve(conn, cfg, rec) if f["fid"] not in claimed]
                        if not rec["files"]:
                            raise _Refuse("与同批另一条删除事件重复")
                    claimed |= {f["fid"] for f in rec["files"]}
                except _Refuse as exc:
                    errors[rec["id"]] = exc
            for rec in batch:
                try:
                    if rec["id"] in errors:
                        raise errors[rec["id"]]
                    self._check_local(conn, cfg, rec, _pending(rec), claimed)
                    if {f["fid"] for f in _pending(rec)} & {fid for st, fid in unsure if st == "running" or not rec["confirmed"]}:
                        raise _Refuse("其中有文件上次删除的结果还不明确，请人工确认", hold=True)
                    if not rec["confirmed"]:
                        if rec["event"] != DEEP:
                            raise _Refuse("Emby 原生事件无法区分用户删除与文件变动，请人工确认", hold=True)
                        if not rec["hashes"]:
                            raise _Refuse("事件未附带可识别的 STRM 内容，请人工确认", hold=True)
                        if time.time() - rec["at"] > _DAY:
                            raise _Refuse("事件已超过 24 小时，请人工确认", hold=True)
                    ready.append(rec)
                except _Refuse as exc:
                    if rec["event"] != DEEP and not rec["confirmed"] and not (exc.hold and rec["files"]):
                        with self._edit() as st:  # 多半是 Hub115 自己改动引起的原生事件，不留记录
                            self._replace(st, [rec], drop=True)
                        self._log.info("[hub115-embydel] #%s 原生事件不处理: %s", rec["id"], exc)
                    else:
                        self._put(rec, "held" if exc.hold else "skipped", str(exc))
        auto = [r for r in ready if not r["confirmed"]]
        st, since = self._state(), time.time() - _DAY
        used = sum(n for ts, n in st["quota"] if ts > since)
        used += sum(len(r["files"]) for r in st["records"] if r["state"] == "held" and r["limited"] and r["at"] > since)
        total = used + sum(len(_pending(r)) for r in auto)
        largest = max((len(r["files"]) for r in auto), default=0)
        why = f"24 小时累计 {total} 个文件，超过上限 {ed.max_files_per_day}" if total > ed.max_files_per_day else ""
        if largest > ed.max_files_per_event:
            why = f"同批有事件一次删除 {largest} 个文件，超过上限 {ed.max_files_per_event}"
        if why:
            self._put(auto, "held", f"{why}，整批暂停", limited=True)
            ready = [r for r in ready if r["confirmed"]]
        return ready

    @staticmethod
    def _mapping(conn: Any, cfg: HubConfig, rec: dict[str, Any]) -> tuple[Path, int]:
        m = next((x for x in cfg.mappings if x.name == rec["mapping"] and x.enabled and x.emby_delete), None)
        row = load_mapping_row(conn, rec["mapping"])
        if m is None or row is None:
            raise _Refuse("映射已停用或未开启删片联动")
        # 收到事件后映射目录可能改过：同一 Emby 路径须仍换算到原位置，索引库也须是按当前目录建的
        if _locate(cfg, rec["path"]) != (m, rec["rel"]) or row.local_root != str(m.local_root):
            raise _Refuse("映射目录与收到事件时或索引库登记的不一致")
        return Path(m.local_root), row.id

    def _resolve(self, conn: Any, cfg: HubConfig, rec: dict[str, Any]) -> list[dict[str, Any]]:
        root, mid = self._mapping(conn, cfg, rec)
        single, rel = rec["type"] in ("Movie", "Episode"), rec["rel"]
        base = rel.rpartition("/")[0] if single else rel
        prefix = base + "/" if base else ""
        rows = conn.execute(
            "SELECT fid, pickcode, sha1, name, parent_cid AS pid, rel_path AS rel, local_rel AS local, size, state, "
            "file_type = 'video' AS video FROM master_files WHERE mapping_id = ? AND substr(local_rel, 1, ?) = ?",
            (mid, len(prefix), prefix),
        ).fetchall()
        videos = [dict(r) for r in rows if r["video"]]
        if single:
            targets = [v for v in videos if v["local"] == rel]
            if targets and rec["hashes"] and [targets[0]["pickcode"], targets[0]["sha1"]] not in rec["hashes"]:
                raise _Refuse("事件里的文件与索引库当前记录不是同一个")
        elif rec["hashes"]:
            by_hash = {(v["pickcode"], v["sha1"]): v for v in videos}
            if any(tuple(h) not in by_hash for h in rec["hashes"]):
                raise _Refuse("事件列出的文件有一部分在该目录的索引库记录中找不到")
            targets = list({h: by_hash[h] for h in map(tuple, rec["hashes"])}.values())
        else:
            targets = videos
        if not targets:
            raise _Refuse("索引库中没有对应的受管文件")
        chosen = {v["fid"] for v in targets}
        mine: dict[str, set[str]] = {v["pid"]: set() for v in targets}
        others: dict[str, set[str]] = {pid: set() for pid in mine}
        for v in videos:
            if v["pid"] in mine:
                (mine if v["fid"] in chosen else others)[v["pid"]].add(_stem(cfg, v["name"]))
        for r in rows:
            # 字幕只认本次视频独有的（与同步器同一套匹配规则）：能对上其他版本、或本地副本还在，都不动
            if r["video"] or r["pid"] not in mine or r["state"] != "synced":
                continue
            sub = _stem(cfg, r["name"])
            if _sub_matches_video_stems(sub, mine[r["pid"]]) and not _sub_matches_video_stems(sub, others[r["pid"]]):
                if r["fid"].isdigit() and r["pickcode"] and r["sha1"] and not os.path.lexists(root / r["local"]):
                    targets.append(dict(r))
        return [{**t, "video": t["fid"] in chosen, "status": "pending"} for t in targets]

    def _check_local(self, conn: Any, cfg: HubConfig, rec: dict[str, Any], files: list[dict[str, Any]], gone: set[str]) -> None:
        """索引库记录与固化的目标一致，且本地文件确实已被删掉。gone 为同批全部目标，不计入掉盘抽样。"""
        root, mid = self._mapping(conn, cfg, rec)
        sample = conn.execute(
            "SELECT fid, local_rel FROM master_files WHERE mapping_id = ? AND file_type = 'video' AND state = 'synced' "
            "ORDER BY random() LIMIT ?",
            (mid, 50 + len(gone)),
        ).fetchall()
        others = [r["local_rel"] for r in sample if r["fid"] not in gone][:50]
        if not root.is_dir() or sum(os.path.lexists(root / p) for p in others) * 2 < len(others):
            raise _Refuse("本地 STRM 大量缺失，疑似媒体盘掉线，请检查后人工确认", hold=True)
        for f in files:
            cur = conn.execute(
                "SELECT pickcode, sha1, name, parent_cid AS pid, rel_path AS rel, local_rel AS local, state, state_detail, local_mtime_ns "
                "FROM master_files WHERE fid = ? AND mapping_id = ?",
                (f["fid"], mid),
            ).fetchone()
            if cur is None or any(cur[k] != f[k] for k in cur.keys() if k not in ("state_detail", "local_mtime_ns")):
                raise _Refuse(f"索引库记录已变化: {f['name']}")
            if cur["state"] != "synced" or not (f["fid"].isdigit() and f["pickcode"] and f["sha1"]):
                raise _Refuse(f"不是已同步的受管文件: {f['name']}")
            if not self._gone(root / f["local"], rec, f, cur["local_mtime_ns"] if cur["state_detail"] == "recreated" else None):
                raise _Refuse(f"本地文件仍然存在: {f['name']}")
        if not rec["hashes"] and rec["type"] in ("Series", "Season") and any(root.joinpath(rec["rel"]).rglob("*.strm")):
            raise _Refuse("目录内仍有 STRM")

    @staticmethod
    def _gone(path: Path, rec: dict[str, Any], f: dict[str, Any], hub_mtime_ns: Optional[int]) -> bool:
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return True
        # 连着删同一季的几集时，前一次联动会把后一集的 STRM 补回来。事件附带内容证据、且该 STRM 是
        # Hub115 在事件之后亲手补回（索引库有标记且修改时间一致）、仍指向同一文件，才当作已删除
        if not (f["video"] and rec["hashes"] and st.st_mtime > rec["at"] and st.st_mtime_ns == hub_mtime_ns):
            return False
        p = _parse_hub115_strm_bytes(path.read_bytes())
        return p is not None and (p.pickcode, p.sha1) == (f["pickcode"], f["sha1"])

    # ------------------------------------------------------------ 云端核对与提交
    def _check_cloud(self, cfg: HubConfig, rec: dict[str, Any], files: list[dict[str, Any]], seen: dict[str, Any]) -> None:
        with closing(connect(cfg.db_path, readonly=True)) as conn:
            scopes = load_mapping_scopes(conn, cfg)
        own = next((s for s in scopes if s.name == rec["mapping"]), None)
        # 配置里的根与索引库登记的根都算：尚未同步过、或刚改过云端目录的映射也不能漏
        targets = {}
        for m in cfg.mappings:
            cid, path = parse_115_target(m.cloud)
            targets[m.name] = cid, "/" + normalize_115_path(path) if path else ""
        if own is None or not all(any(t) for t in targets.values()):
            raise _Refuse("有映射的云端目录无法识别，不能确认文件归属")
        own_fids, versions = {f["fid"] for f in rec["files"]}, {}
        for f in files:
            pid = f["pid"]
            try:
                if pid not in seen:
                    live = {it["id"]: it for it in self._drive.list_children_live(pid, cap=10**9)}
                    seen[pid] = live, self._drive.get_ancestors_pairs(pid, live=True)
            except DriveNotFoundError:
                raise _Refuse(f"云端目录已不存在: {f['name']}") from None
            live, chain = seen[pid]
            it = live.get(f["fid"])
            if it is None or it["is_dir"] or any(str(it[k]) != f[k] for k in ("pickcode", "sha1", "name")):
                raise _Refuse(f"云端文件已不在原目录或已被替换: {f['name']}")
            cids, names = [c for c, _ in chain], [n for _, n in chain]
            if (cids[-1] if cids else "0") != pid or own.cloud_cid not in ("0", *cids):
                raise _Refuse(f"云端目录已不在映射范围内: {f['name']}")
            cids, names = ["0", *cids], ["", *names]
            paths = ["/" + "/".join(names[1 : i + 1]) for i in range(len(names))]
            at = cids.index(own.cloud_cid)
            if targets[own.name] not in ((cids[at], ""), ("", paths[at])):
                raise _Refuse("映射配置的云端目录与索引库登记的不一致")
            if any(
                s.name != own.name and (s.cloud_cid in cids or s.cloud_path in paths
                                        or targets[s.name][0] in cids or targets[s.name][1] in paths)
                for s in scopes
            ):
                raise _Refuse(f"云端文件同时属于多个映射: {f['name']}")
            if "/".join([*names[at + 1:], f["name"]]) != f["rel"]:
                raise _Refuse(f"云端路径与索引库不一致: {f['name']}")
            if f["video"]:
                continue
            if pid not in versions:
                versions[pid] = {
                    _stem(cfg, x["name"]) for x in live.values() if not x["is_dir"] and x["id"] not in own_fids
                    and split_stem_ext(x["name"])[1] in cfg.filters.video_exts
                }
            if _sub_matches_video_stems(_stem(cfg, f["name"]), versions[pid]):
                raise _Refuse(f"字幕同时属于云端的另一个版本: {f['name']}")

    def _execute(self, cfg: HubConfig, batch: list[dict[str, Any]]) -> None:
        ok, seen = [], {}
        for rec in batch:
            try:
                self._check_cloud(cfg, rec, _pending(rec), seen)
                ok.append(rec)
            except _Refuse as exc:
                self._put(rec, "skipped", str(exc))
            except Exception as exc:
                self._put(rec, "queued", f"暂时无法核对云端，稍后重试: {exc}", delay=_RETRY)
        # 整批合成一次删除：逐条提交的话，前一条的本地联动会先把后一条的 STRM 补回来
        todo = {f["fid"]: (r, f) for r in ok for f in _pending(r)}
        if todo:
            self._submit(cfg, dict(list(todo.items())[:_MAX_SUBMIT]), set(todo))

    def _submit(self, cfg: HubConfig, part: dict[str, tuple[dict[str, Any], dict[str, Any]]], gone: set[str]) -> None:
        recs = list({r["id"]: r for r, _ in part.values()}.values())
        files = [f for _, f in part.values()]
        sent = False

        def precheck() -> None:
            nonlocal sent
            if self._busy():
                raise DriveConflictError("有本地联动或整理任务尚未完成")
            mine = [(rec, [f for r, f in part.values() if r is rec]) for rec in recs]
            seen: dict[str, Any] = {}
            for rec, own in mine:  # 已持有账号锁，此后面板与整理任务都不能再移动文件
                self._check_cloud(cfg, rec, own, seen)
            with hub_write_lock(cfg, wait_seconds=5.0), closing(connect(cfg.db_path, readonly=True)) as conn:
                for rec, own in mine:
                    self._check_local(conn, cfg, rec, own, gone)
            if self._cfg() is not cfg:
                raise DriveConflictError("计划之后配置有变化，将按新配置重新计划")
            now = time.time()
            new = copy.deepcopy(recs)
            for rec in new:
                rec.update(state="running", reason="", not_before=now + _RETRY, updated=now)
                for f in rec["files"]:
                    if f["fid"] in part:
                        f.update(status="sent", sent_at=now)
            with self._edit() as st:
                self._replace(st, new)
                st["quota"].append([now, sum(not r["confirmed"] for r, _ in part.values())])
            for f in files:
                f.update(status="sent", sent_at=now)
            sent = True

        try:
            res = self._drive.delete(
                fids=list(part), from_cid=files[0]["pid"], confirm_local=sum(f["video"] for f in files),
                confirm_text=files[0]["name"] if len(files) == 1 else "DELETE", precheck=precheck,
            )
        except Exception as exc:
            for rec in recs:
                if sent:
                    self._put(rec, "running", f"请求结果不明，等待核对: {exc}", delay=_RETRY)
                else:
                    self._put(rec, "queued", f"未执行，稍后重试: {exc}", delay=_RETRY)
            return
        done = set(res["cloud"]["done"])
        for f in files:
            if f["fid"] in done:
                f.update(status="deleted", op_id=res["op_id"])
        for rec in recs:
            self._settle(rec, res["cloud"]["error"])

    def _settle(self, rec: dict[str, Any], error: str = "") -> None:
        left = {f["status"] for f in rec["files"]}
        if "sent" in left:
            self._put(rec, "running", f"部分文件结果不明，等待核对: {error}", delay=_RETRY)
        else:
            self._put(rec, "queued" if "pending" in left else "done")

    # ------------------------------------------------------------ 结果不明时的核对（不重发）
    def _verify(self, cfg: HubConfig, rec: dict[str, Any]) -> None:
        sent = [f for f in rec["files"] if f["status"] == "sent"]
        try:
            still: set[str] = set()
            for pid in {f["pid"] for f in sent}:
                with contextlib.suppress(DriveNotFoundError):
                    still |= {it["id"] for it in self._drive.list_children_live(pid, cap=10**9)}
            trash = self._trash(min(f["sent_at"] for f in sent)) if sent else []
            gone = [f for f in sent if f["fid"] not in still and any(self._same_in_trash(f, t) for t in trash)]
            self._relink(cfg, rec, gone)
            for f in gone:  # 联动补记成功才算完成，否则下次重来
                f["status"] = "deleted"
        except Exception as exc:
            self._put(rec, "running", f"暂时无法核对结果，稍后重试: {exc}", delay=_RETRY)
            return
        if any(f["status"] == "sent" for f in sent):
            where = "仍在云端" if still & {f["fid"] for f in sent} else "不在原目录，回收站也没有找到"
            self._put(rec, "held", f"上次删除结果不明，文件{where}，请人工确认")
        else:
            self._settle(rec)

    def _trash(self, since: float) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for page in range(10):
            items = self._drive.recycle_list(offset=page * 200, limit=200)["items"]
            out += items
            if len(items) < 200 or items[-1]["dtime"] < int(since):
                break
        return out

    @staticmethod
    def _same_in_trash(f: dict[str, Any], t: dict[str, Any]) -> bool:
        return (
            not t["is_dir"] and t["dtime"] >= int(f["sent_at"])
            and (t["name"], int(t["size"]), str(t["cid"])) == (f["name"], int(f["size"]), f["pid"])
            and all(not t[k] or t[k] == f[k] for k in ("pickcode", "sha1"))
        )

    def _relink(self, cfg: HubConfig, rec: dict[str, Any], files: list[dict[str, Any]]) -> None:
        """删除已生效但本地联动可能没记上：索引库还有记录就补一条（重复执行无副作用）。"""
        with closing(connect(cfg.db_path, readonly=True)) as conn:
            files = [f for f in files if conn.execute("SELECT 1 FROM master_files WHERE fid = ?", (f["fid"],)).fetchone()]
        if not files:
            return
        payload = {
            "items": [
                {"fid": f["fid"], "is_dir": False, "pid": f["pid"], "new_pid": f["pid"], "name": f["name"],
                 "new_name": f["name"], "sha1": f["sha1"], "size": f["size"], "pickcode": f["pickcode"]}
                for f in files
            ],
            "target_mappings": [rec["mapping"]],
            "confirm_local": sum(f["video"] for f in files),
        }
        op_id, _ = self._drive._record_and_kick(op="delete", payload=payload, controlled=True, cloud_detail="emby-delete")
        for f in files:
            f["op_id"] = op_id


__all__ = ["EmbyDeleteService", "parse_payload"]
