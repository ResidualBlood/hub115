# -*- coding: utf-8 -*-
"""备份测试用的假 115：只替换 P115ApiClient 底层传输，限速闸门、重试与风控识别走真实代码。"""

from __future__ import annotations

import io
from types import SimpleNamespace
from unittest import mock

import hub115.backup.transfer_engine as te
import test_backup_mirror_prune as base
from api115 import P115ApiClient, P115Gate
from api115.errors import HttpApiError
from api115.ratelimit import Pause
from hub115.core.db import connect
from hub115.rapid.dao import rapid_job_create, rapid_job_get

ROOT = "50"


def _ok(**data):
    return {"state": True, **data}


class Drive:
    """nodes: id -> (parent_id, name, is_dir, size)"""

    def __init__(self) -> None:
        self.nodes = {ROOT: ("0", "backup", True, 0)}
        self.calls: list[tuple[str, str]] = []
        self.uploaded: list[str] = []
        self.hook = lambda api, cid: None
        self._next = 1000
        self._stable_point = "x"

    def add(self, rel: str, *, size: int = 10) -> str:
        parent = ROOT
        parts = rel.rstrip("/").split("/")
        for i, name in enumerate(parts):
            is_dir = i < len(parts) - 1 or rel.endswith("/")
            found = next((k for k, v in self.nodes.items() if v[:3] == (parent, name, is_dir)), "")
            parent = found if is_dir and found else self._new(parent, name, is_dir, 0 if is_dir else size)
        return parent

    def _new(self, parent: str, name: str, is_dir: bool, size: int) -> str:
        self._next += 1
        self.nodes[str(self._next)] = (parent, name, is_dir, size)
        return str(self._next)

    def path(self, nid: str) -> str:
        parent, name, _, _ = self.nodes[nid]
        return name if parent == ROOT else f"{self.path(parent)}/{name}"

    def files(self) -> list[str]:
        return sorted(self.path(k) for k, v in self.nodes.items() if not v[2])

    def _record(self, api: str, cid: str) -> None:
        self.calls.append((api, cid))
        self.hook(api, cid)

    def _children(self, cid: str) -> list[str]:
        return sorted(
            (k for k, v in self.nodes.items() if v[0] == cid),
            key=lambda k: (not self.nodes[k][2], self.nodes[k][1]),
        )

    def _subtree(self, cid: str) -> list[str]:
        out: list[str] = []
        for kid in self._children(cid):
            out += [kid, *self._subtree(kid)]
        return out

    def _raw(self, nid: str) -> dict:
        parent, name, is_dir, size = self.nodes[nid]
        if is_dir:
            return {"fid": nid, "pid": parent, "fc": "0", "fn": name}
        return {"fid": nid, "pid": parent, "fc": "1", "fn": name, "fs": size, "sha1": "B" * 40, "pc": "pc" + nid, "upt": 2**31}

    def fs_files_open(self, payload):
        cid, off, lim = str(payload["cid"]), payload["offset"], payload["limit"]
        flat = not payload["cur"]
        self._record("flat_files" if flat else "list", cid)
        ids = [k for k in self._subtree(cid) if not self.nodes[k][2]] if flat else self._children(cid)
        return _ok(count=len(ids), path=[{"cid": "0"}, {"cid": cid}], data=[self._raw(k) for k in ids[off : off + lim]])

    def download_folders_app(self, payload, app=""):
        cid = payload["pickcode"]
        self._record("flat_dirs", cid)
        rows = [{"fid": k, "fn": self.nodes[k][1], "pid": self.nodes[k][0]} for k in self._subtree(cid) if self.nodes[k][2]]
        return _ok(data={"list": rows, "has_next_page": False})

    def to_pickcode(self, cid):
        return str(cid)

    def seed_stable_point(self, _pickcode):
        return None

    def fs_info_open(self, payload):
        cid = str(payload["file_id"])
        self._record("info", cid)
        kids = self._subtree(cid)
        n_dirs = sum(1 for k in kids if self.nodes[k][2])
        return _ok(data={"file_id": cid, "file_name": self.nodes[cid][1], "file_category": "0", "count": len(kids) - n_dirs, "folder_count": n_dirs})

    export_reply = {"state": True, "data": {"export_id": "e1"}}

    def export_dir(self, cid):
        self._record("export", str(cid))
        self._exported = str(cid)
        return self.export_reply

    def export_dir_status(self, export_id):
        self._record("export_status", export_id)
        return _ok(data={"export_id": export_id, "file_id": "txt1", "pick_code": "pctxt"})

    def download_url(self, pickcode, app=""):
        self._record("export_url", pickcode)
        return "export://" + pickcode

    def fs_delete(self, fid):
        self._record("delete", fid)
        return _ok()

    def export_text(self) -> str:
        parent, name, _, _ = self.nodes[self._exported]
        lines = ["|——" + (self.nodes[parent][1] if parent in self.nodes else "根目录"), "| |-" + name]

        def walk(cid: str, depth: int) -> None:
            for kid in self._children(cid):
                _, name, is_dir, _ = self.nodes[kid]
                lines.append("| " * depth + "|-" + name)
                walk(kid, depth + 1)

        walk(self._exported, 2)
        return "\n".join(lines) + "\n"

    def fs_mkdir_open(self, payload):
        name, pid = payload["file_name"], str(payload["pid"])
        self._record("mkdir", pid)
        if any(v[:3] == (pid, name, True) for v in self.nodes.values()):
            return {"state": False, "code": 20004, "message": "目录名称已存在"}
        return _ok(data={"file_id": self._new(pid, name, True, 0)})

    def fs_rename_open(self, payload):
        fid = str(payload["file_id"])
        self._record("rename", fid)
        parent, _, is_dir, size = self.nodes[fid]
        self.nodes[fid] = (parent, payload["file_name"], is_dir, size)
        return _ok()

    def fs_delete_open(self, payload):
        self._record("delete", str(payload["file_ids"]))
        for fid in str(payload["file_ids"]).split(","):
            self.nodes.pop(fid)
        return _ok()

    def download_url_open(self, pickcode, **_kwargs):
        self._record("url", str(pickcode))
        return _ok(data={"url": "https://cdn.invalid/f"})


def risk_405() -> None:
    raise HttpApiError("HTTP 405 (GET proapi): blocked", status_code=405)


class Base(base._Base):
    risk_pause = 0.01
    export_poll = 0.0

    def setUp(self) -> None:
        super().setUp()
        self.drive = Drive()

    def _client(self, account_id: int):
        gate = P115Gate(rate=3.0, pause_obj=Pause(record_global=False))
        gate.limiter = SimpleNamespace(wait=lambda: None, mark_finished=lambda: None)
        gate.risk_pause_seconds = self.risk_pause
        api = P115ApiClient(cookie_str="UID=1_A1_1; CID=c; SEID=s", gate=gate, retries=2)
        api.cookie_client = api.open_client = self.drive

        def upload_init_full(*, filename, filesize, pid, **_k):
            self.drive.uploaded.append(filename)
            fid = self.drive._new(str(pid), filename, False, filesize)
            return {"status": 2, "file_id": fid, "pickcode": "pc" + fid}

        api.upload_init_full = upload_init_full
        self.gate = gate
        api.export_poll_sec = self.export_poll
        api._read_export = lambda url: io.StringIO(self.drive.export_text())
        return api, gate, "1"

    def _make(self, *, rule_id=None, dst_id: str = ROOT, src_ep=None, dst_ep=None, **opts) -> int:
        opts = {"sync_mode": "copy", "conflict": "skip", **opts}
        conn = connect(self.cfg.db_path)
        jid = rapid_job_create(
            conn, drive_id=None, drive_name="x", src_items=[], dst_cid=dst_id, dst_path="/backup", rule_id=rule_id,
            options={
                "src_endpoint": src_ep or {"kind": "local", "path": str(self.src)},
                "dst_endpoint": dst_ep or {"kind": "115", "id": dst_id, "path": "/backup"},
                **opts,
            },
        )
        conn.close()
        return jid

    def _exec(self, jid: int) -> dict:
        self.logs = []
        self.drive.calls.clear()
        self.drive.uploaded.clear()
        with mock.patch.object(te.UniversalTransferEngine, "_make_115_client", lambda s, a: self._client(a)):
            self.assertEqual(te.UniversalTransferEngine(self.cfg, jid, logger=self.logs.append).run(), 0)
        return self._load(jid)

    def _load(self, jid: int) -> dict:
        conn = connect(self.cfg.db_path)
        job = rapid_job_get(conn, jid)
        job["items"] = {
            "/".join(filter(None, (r["rel_dir"], r["name"]))): r["state"]
            for r in conn.execute("SELECT rel_dir, name, state FROM rapid_job_items WHERE job_id=?", (jid,))
        }
        conn.close()
        return job

    def _sql(self, sql: str, *args) -> None:
        conn = connect(self.cfg.db_path)
        conn.execute(sql, args)
        conn.commit()
        conn.close()

    def _apis(self) -> list[str]:
        return [a for a, _ in self.drive.calls]


__all__ = ["Base", "Drive", "ROOT", "SimpleNamespace", "base", "risk_405", "te"]
