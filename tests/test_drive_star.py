# -*- coding: utf-8 -*-
"""115 星标文件全链路离线单元测试（归一化 / api115 查询与写入 / StarIndex / DriveService 叠加与联动 / 置顶回归 / HTTP 路由）。"""

from __future__ import annotations

import http.server
import json
import logging
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from api115 import (
    BatchFatalError,
    HttpApiError,
    P115ApiClient,
    RetryableApiError,
    normalize_115_item,
)
from api115.life import IGNORE_BEHAVIOR_TYPES
from hub115.core.config import load_config
from hub115.core.db import connect
from hub115.drive.filetypes import parse_file_filter
from hub115.drive.policy import DirCachePolicyStore
from hub115.drive.service import DriveConflictError, DriveError, DriveService
from hub115.drive.starindex import MAX_STAR_PAGES, StarIndex, star_index_path
from hub115.drive.subtree import P115SubtreeSnapshot
from hub115.web.server import _make_handler


def _make_cfg(root: Path):
    cfg_p = root / "config.json"
    ck_p = root / "cookies-115.txt"
    ck_p.write_text("UID=900001_A1_1700000000; CID=c; SEID=s; KID=k\n", encoding="utf-8")
    raw = {
        "db_path": str(root / "data" / "hub115.db"),
        "log_dir": str(root / "logs"),
        "base_url": "http://127.0.0.1:8098",
        "account": {"cookie_path": str(ck_p)},
        "mappings": [],
    }
    cfg_p.write_text(json.dumps(raw), encoding="utf-8")
    cfg = load_config(cfg_p)
    cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
    connect(cfg.db_path, readonly=False).close()
    return cfg


class NormalizeStarTests(unittest.TestCase):
    def test_normalize_tri_state_star_fields(self) -> None:
        # OpenAPI ism='1' / '0'
        it1 = normalize_115_item({"fid": "101", "pid": "0", "fn": "a.mkv", "fs": 100, "ism": "1"})
        self.assertEqual(it1["is_star"], 1)
        it0 = normalize_115_item({"fid": "102", "pid": "0", "fn": "b.mkv", "fs": 100, "ism": "0"})
        self.assertEqual(it0["is_star"], 0)
        # Web/App m=1 + star_time
        itw = normalize_115_item({"fid": "103", "cid": "10", "n": "c.mkv", "s": 200, "pc": "abc123", "m": 1, "star_time": 1750000000})
        self.assertEqual(itw["is_star"], 1)
        self.assertEqual(itw["star_time"], 1750000000)
        # 缺失星标字段时绝不伪造 is_star=0
        it_unk = normalize_115_item({"fid": "104", "pid": "0", "fn": "d.mkv", "fs": 100})
        self.assertNotIn("is_star", it_unk)
        # 无关字典中的 m 字段不误判
        it_unrel = normalize_115_item({"id": "105", "name": "e.mkv", "size": 50, "m": "unrelated"})
        self.assertNotIn("is_star", it_unrel)


class Api115StarClientTests(unittest.TestCase):
    def _dummy_api(self, *, has_open: bool = True, has_cookie: bool = True):
        api = object.__new__(P115ApiClient)
        api.open_client = mock.MagicMock() if has_open else None
        api.cookie_client = mock.MagicMock(_stable_point=True) if has_cookie else None
        api._normalize_attr = None
        api._call_open = mock.MagicMock()
        api._call_cookie = mock.MagicMock()
        return api

    def test_list_starred_page_open_and_502_guard(self) -> None:
        api = self._dummy_api(has_open=True)
        api._call_open.return_value = {
            "count": 2,
            "data": [
                {"fid": "11", "pid": "5", "fn": "movie.mkv", "fs": 1024, "ism": "1", "pc": "pc11"},
                {"fid": "12", "pid": "0", "fn": "folderA", "fc": "0", "ism": "1", "pc": "pc12"},
            ],
        }
        pg = api.list_starred_page(offset=0, limit=1150)
        self.assertEqual(len(pg["items"]), 2)
        self.assertEqual(pg["items"][0]["is_star"], 1)
        payload = api._call_open.call_args[0][2]
        self.assertEqual(payload["star"], 1)
        self.assertEqual(payload["cid"], 0)
        self.assertEqual(payload["cur"], 0)
        self.assertEqual(payload["show_dir"], 1)

        # 若服务端忽略 star=1 返回了 ism='0'，立即抛 502 防全盘误当星标
        api._call_open.return_value = {
            "count": 100,
            "data": [{"fid": "99", "pid": "0", "fn": "not_star.mkv", "fs": 10, "ism": "0"}],
        }
        with self.assertRaises(HttpApiError) as ctx:
            api.list_starred_page()
        self.assertEqual(ctx.exception.status_code, 502)

    def test_list_starred_cookie_only_fallback(self) -> None:
        api = self._dummy_api(has_open=False, has_cookie=True)
        api._call_cookie.return_value = {
            "count": 1,
            "data": [{"fid": "21", "cid": "9", "n": "vid.mp4", "s": 500, "pc": "pc21", "m": 1, "star_time": 1760000000}],
        }
        pg = api.list_starred_page()
        self.assertEqual(pg["items"][0]["id"], "21")
        self.assertEqual(pg["items"][0]["star_time"], 1760000000)
        api._call_cookie.assert_called_once()

    def test_set_star_routing_batching_timeout_and_risk_stop(self) -> None:
        # 1 项且有 OpenAPI -> 走 fs_update_open
        api = self._dummy_api(has_open=True, has_cookie=True)
        res1 = api.set_star(["1001"], star=True)
        self.assertEqual(res1["channel"], "open")
        self.assertEqual(res1["done"], ["1001"])
        api._call_open.assert_called_once()
        api._call_cookie.assert_not_called()

        # 1 项超时（RetryableApiError 非限流）-> 进入 uncertain 不崩 NameError
        api_to = self._dummy_api(has_open=True, has_cookie=True)
        api_to._call_open.side_effect = RetryableApiError("read timeout")
        res_to = api_to.set_star(["1001"], star=True)
        self.assertEqual(res_to["done"], [])
        self.assertEqual(res_to["uncertain"], ["1001"])

        # 1001 项 -> 走 Cookie 拆 2 批（1000 + 1）
        api2 = self._dummy_api(has_open=True, has_cookie=True)
        ids = [str(i) for i in range(1, 1002)]
        res2 = api2.set_star(ids, star=False)
        self.assertEqual(res2["channel"], "cookie")
        self.assertEqual(len(res2["done"]), 1001)
        self.assertEqual(api2._call_cookie.call_count, 2)

        # 风控异常（429）直接停止不拆单
        api3 = self._dummy_api(has_open=True, has_cookie=True)
        api3._call_cookie.side_effect = HttpApiError("请求过于频繁", status_code=429)
        with self.assertRaises(HttpApiError):
            api3.set_star(["1", "2", "3"], star=True)
        self.assertEqual(api3._call_cookie.call_count, 1)

        # 第 1 批成功、第 2 批触发风控 -> 异常附带 star_done 保留第 1 批成功结果
        api_mid = self._dummy_api(has_open=True, has_cookie=True)
        api_mid._call_cookie.side_effect = [
            {"state": True},
            HttpApiError("请求过于频繁", status_code=429),
        ]
        with self.assertRaises(HttpApiError) as ctx_mid:
            api_mid.set_star(["1", "2", "3", "4"], star=True, batch_size=2)
        self.assertEqual(getattr(ctx_mid.exception, "star_done", None), ["1", "2"])

        # 无 Cookie 批量星标明确报错
        api4 = self._dummy_api(has_open=True, has_cookie=False)
        with self.assertRaises(BatchFatalError):
            api4.set_star(["1", "2"], star=True)


class StarIndexAndServiceTests(unittest.TestCase):
    def test_star_index_persistence_overlay_singleflight_reset_and_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            idx = StarIndex(lambda: cfg, provider="115")

            # 未加载完整索引时：未携带 is_star 的条目叠加为 None（未知）
            ov0 = idx.overlay_items([{"id": "1", "name": "a.mkv"}])
            self.assertIsNone(ov0[0]["is_star"])

            # 刷新期间并发本地加星 + 第二个并发 refresh(force=False) 单飞共享结果
            gate = threading.Event()
            entered = threading.Event()
            fetch_calls = 0

            def _fetch(off: int, lim: int):
                nonlocal fetch_calls
                fetch_calls += 1
                entered.set()
                gate.wait(timeout=3.0)
                return {
                    "items": [{"id": "10", "parent_id": "2", "name": "old.mkv", "is_dir": False, "size": 100, "star_time": 1000}],
                    "raw_count": 1,
                    "has_more": False,
                }

            th1 = threading.Thread(target=lambda: idx.refresh(_fetch, force=True))
            th1.start()
            self.assertTrue(entered.wait(timeout=2.0))
            th2 = threading.Thread(target=lambda: idx.refresh(_fetch, force=False))
            th2.start()
            time.sleep(0.05)
            idx.apply_local_write(["20"], star=True, item_lookup=lambda fid: {"id": fid, "parent_id": "3", "name": "new.mkv", "is_dir": False, "size": 200})
            gate.set()
            th1.join(timeout=3.0)
            th2.join(timeout=3.0)

            self.assertEqual(fetch_calls, 1)
            self.assertTrue(idx.has_id("10"))
            self.assertTrue(idx.has_id("20"))
            idx.save_now()

            # P1-4 回归：60s 后 _recent 过期，缓存命中（from_live=False）中的旧 is_star=0 绝不覆盖 StarIndex 里的 1
            idx._recent.clear()
            ov_cached = idx.overlay_items([{"id": "20", "is_star": 0}, {"id": "999", "is_star": 1}], from_live=False)
            self.assertEqual([x["is_star"] for x in ov_cached], [1, 0])
            # 真实实时网络响应（from_live=True）优先采用服务端实时值
            ov_live = idx.overlay_items([{"id": "20", "is_star": 0}], from_live=True)
            self.assertEqual(ov_live[0]["is_star"], 0)

            # P2 回归：reset(delete_disk=False) 应清空内存并在下次访问时从磁盘重新加载
            idx.reset(delete_disk=False)
            self.assertTrue(idx.has_id("10"))
            self.assertTrue(idx.has_id("20"))

            # 切号期间并发刷新进行中发生 reset(delete_disk=True) -> 旧账号结果绝不写回
            gate_sw = threading.Event()
            entered_sw = threading.Event()

            def _fetch_old(off: int, lim: int):
                entered_sw.set()
                gate_sw.wait(timeout=3.0)
                return {"items": [{"id": "888", "parent_id": "0", "name": "old_acc.mkv", "is_dir": False, "size": 1}], "raw_count": 1, "has_more": False}

            th_sw = threading.Thread(target=lambda: idx.refresh(_fetch_old, force=True))
            th_sw.start()
            self.assertTrue(entered_sw.wait(timeout=2.0))
            idx.reset(delete_disk=True)
            gate_sw.set()
            th_sw.join(timeout=3.0)
            self.assertFalse(idx.has_id("888"))
            idx2_restore = StarIndex(lambda: cfg, provider="115")
            idx2_restore.refresh(lambda off, lim: {
                "items": [
                    {"id": "10", "parent_id": "2", "name": "old.mkv", "is_dir": False, "size": 100, "star_time": 1000},
                    {"id": "20", "parent_id": "3", "name": "new.mkv", "is_dir": False, "size": 200, "star_time": 2000},
                ],
                "raw_count": 2,
                "has_more": False,
            })
            idx2_restore.save_now()

            # 落盘往返恢复
            idx2 = StarIndex(lambda: cfg, provider="115")
            self.assertTrue(idx2.has_id("10"))
            self.assertTrue(idx2.has_id("20"))
            ov = idx2.overlay_items([{"id": "10"}, {"id": "999"}])
            self.assertEqual([x["is_star"] for x in ov], [1, 0])

            # 磁盘损坏自动忽略恢复
            p_disk = star_index_path(cfg.db_path, "115")
            p_disk.write_text("{corrupt json", encoding="utf-8")
            idx3 = StarIndex(lambda: cfg, provider="115")
            self.assertEqual(idx3.status()["count"], 0)

            # 超过 20 页标记 complete=False
            idx4 = StarIndex(lambda: cfg, provider="p115:2")
            idx4.refresh(lambda off, lim: {
                "items": [{"id": str(off + 1), "parent_id": "0", "name": f"f{off}.mkv", "is_dir": False, "size": 1}],
                "raw_count": lim,
                "has_more": True,
            })
            self.assertFalse(idx4.status()["complete"])
            self.assertEqual(idx4.status()["count"], MAX_STAR_PAGES)

            # 本地筛选、搜索与排序
            q_res = idx2.query(file_filter=parse_file_filter("video", ""), q="new", order="file_name", asc=True)
            self.assertEqual([x["id"] for x in q_res["items"]], ["20"])

            # 清理副号同时删除磁盘索引文件
            idx4.save_now()
            p4 = star_index_path(cfg.db_path, "p115:2")
            self.assertTrue(p4.is_file())
            pol = DirCachePolicyStore(lambda: cfg)
            pol.clear_provider("p115:2")
            self.assertFalse(p4.is_file())

    def test_set_top_cached_tree_regression_star_lookup_and_cooldown_stale(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            drv = DriveService(lambda: cfg)
            try:
                # 预埋一棵内存子树（dirs 传列表，使用 put_loaded_snapshot）
                tree = P115SubtreeSnapshot(
                    root_cid="50",
                    root_path=[{"cid": "50", "name": "Movies"}],
                    dirs=[{"id": "50", "parent_id": "0", "name": "Movies", "is_dir": True}],
                    files=[{"id": "501", "parent_id": "50", "name": "a.mkv", "is_dir": False, "size": 100, "mtime": 1, "pickcode": "p501", "sha1": "", "is_top": 0}],
                    ttl=900.0,
                )
                drv.subtree_cache.put_loaded_snapshot("50", tree)
                # 同步登记到注册表，覆盖真实 _lookup_item_for_star -> self.registry.get(fid) 路径
                drv.registry.remember_items(
                    [{"id": "501", "parent_id": "50", "name": "a.mkv", "is_dir": False, "size": 100, "mtime": 1, "pickcode": "p501", "sha1": ""}],
                    fallback_pid="50",
                )
                rev_before = drv._cache_rev_token(tree)

                fake_api = mock.MagicMock()
                fake_api._call_cookie.return_value = {"state": True}
                fake_api.set_star.return_value = {"channel": "open", "done": ["501"], "uncertain": [], "failed": []}

                with mock.patch.object(drv, "_ensure_client", return_value=(fake_api, mock.MagicMock())):
                    # 1) set_top 命中内存树应正常成功且更新树内 is_top
                    res_top = drv.set_top(fids=["501"], from_cid="50", top=True)
                    self.assertTrue(res_top["ok"])
                    # 2) set_star 走真实 _lookup_item_for_star，绝不改树 cache_rev、不写 fs_ops
                    rev_after_top = drv._cache_rev_token(tree)
                    self.assertNotEqual(rev_before, rev_after_top)
                    res_star = drv.set_star(fids=["501"], star=True)
                    self.assertTrue(res_star["ok"])
                    self.assertEqual(res_star["done"], ["501"])
                    self.assertEqual(drv._cache_rev_token(tree), rev_after_top)
                    self.assertTrue(drv.star_index.has_id("501"))
                    # 非法非布尔 star 抛 400
                    with self.assertRaises(DriveError) as ctx_b:
                        drv.set_star(fids=["501"], star="true")  # type: ignore[arg-type]
                    self.assertEqual(ctx_b.exception.status, 400)

                    # 3) 分批写入中第 2 批触发风控，第 1 批 star_done 应记入本地 StarIndex
                    drv.registry.remember_items(
                        [{"id": "502", "parent_id": "50", "name": "b.mkv", "is_dir": False, "size": 200}],
                        fallback_pid="50",
                    )
                    err_429 = HttpApiError("请求过于频繁", status_code=429)
                    setattr(err_429, "star_done", ["502"])
                    fake_api.set_star.side_effect = err_429
                    with self.assertRaises(DriveError):
                        drv.set_star(fids=["502", "503"], star=True)
                    self.assertTrue(drv.star_index.has_id("502"))

                # 4) 风控冷却期读取已有旧星标索引时，返回 stale=True
                drv.star_index._fetched_at = time.time() - 3600.0
                with mock.patch.object(drv, "_cooldown_seconds", return_value=30):
                    st_res = drv.list_starred()
                    self.assertTrue(st_res["stale"])
                    self.assertGreaterEqual(st_res["total_starred"], 1)

                # 5) 超过 20 个未缓存父目录批量移动/删除应直接返回 409 防护
                cross_items = [
                    {"id": str(9000 + i), "parent_id": str(8000 + i), "name": f"f{i}.mkv", "is_dir": False, "size": 10}
                    for i in range(25)
                ]
                with self.assertRaises(DriveConflictError):
                    drv._resolve_item_parent_paths(cross_items, "0")

                # 验证生活事件 3/4 仍在忽略集合
                self.assertIn(3, IGNORE_BEHAVIOR_TYPES)
                self.assertIn(4, IGNORE_BEHAVIOR_TYPES)
            finally:
                drv.close()

    def test_star_http_routes_master_and_p115(self) -> None:
        master_drv = mock.MagicMock()
        master_drv.list_starred.return_value = {"cid": "0", "star_mode": True, "count": 1, "items": [{"id": "11", "name": "m.mkv", "is_star": 1}]}
        master_drv.set_star.return_value = {"ok": True, "star": True, "done": ["11"], "failed": [], "star_rev": 2}
        p115_drv = mock.MagicMock()
        p115_drv.list_starred.return_value = {"cid": "0", "star_mode": True, "count": 1, "items": [{"id": "22", "name": "p.mkv", "is_star": 1}]}
        p115_drv.set_star.return_value = {"ok": True, "star": False, "done": ["22"], "failed": [], "star_rev": 3}

        fake_app = SimpleNamespace(
            auth=SimpleNamespace(verify_token=lambda _tok: True),
            is_maintenance=lambda: False,
            log=logging.getLogger("test_drive_star"),
            drive=master_drv,
            get_p115_drive=lambda aid: p115_drv if aid == 2 else None,
        )
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(fake_app, verbose=False))
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            base = f"http://127.0.0.1:{port}"

            # GET /api/drive/starred
            with urllib.request.urlopen(f"{base}/api/drive/starred?q=m&type=video") as resp:
                d = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(d["ok"])
                self.assertEqual(d["items"][0]["id"], "11")
            master_drv.list_starred.assert_called_once()

            post_hdrs = {"Content-Type": "application/json", "X-Hub115": "1"}
            # POST /api/drive/star 非法非布尔 star="true" -> 400
            req_bad = urllib.request.Request(
                f"{base}/api/drive/star",
                data=json.dumps({"fids": ["11"], "star": "true"}).encode("utf-8"),
                headers=post_hdrs,
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_400:
                urllib.request.urlopen(req_bad)
            self.assertEqual(ctx_400.exception.code, 400)

            # POST /api/drive/star 合法布尔 -> 200
            req_ok = urllib.request.Request(
                f"{base}/api/drive/star",
                data=json.dumps({"fids": ["11"], "star": True}).encode("utf-8"),
                headers=post_hdrs,
                method="POST",
            )
            with urllib.request.urlopen(req_ok) as resp:
                d = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(d["ok"])
                self.assertEqual(d["done"], ["11"])

            # GET /api/p115/2/starred
            with urllib.request.urlopen(f"{base}/api/p115/2/starred?o=file_name&asc=1") as resp:
                d = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(d["ok"])
                self.assertEqual(d["items"][0]["id"], "22")
            p115_drv.list_starred.assert_called_once()

            # POST /api/p115/2/star 非法非布尔 -> 400；合法布尔 -> 200
            req_p_bad = urllib.request.Request(
                f"{base}/api/p115/2/star",
                data=json.dumps({"fids": ["22"], "star": 1}).encode("utf-8"),
                headers=post_hdrs,
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_p400:
                urllib.request.urlopen(req_p_bad)
            self.assertEqual(ctx_p400.exception.code, 400)

            req_p_ok = urllib.request.Request(
                f"{base}/api/p115/2/star",
                data=json.dumps({"fids": ["22"], "star": False}).encode("utf-8"),
                headers=post_hdrs,
                method="POST",
            )
            with urllib.request.urlopen(req_p_ok) as resp:
                d = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(d["ok"])
                self.assertEqual(d["done"], ["22"])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
