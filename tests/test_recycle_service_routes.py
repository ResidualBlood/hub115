# -*- coding: utf-8 -*-
"""115 回收站 DriveService (RecycleMixin) 与 Web API 路由处理器离线单元测试。"""

from __future__ import annotations

import contextlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from api115 import PartialBatchError
from hub115 import cli as cli_mod
from hub115.core.config import AccountCfg, EmbyCfg, FilterCfg, HubConfig, ProxyCfg, SafetyCfg, SubtitleCfg
from hub115.drive.recycle import RecycleMixin
from hub115.drive.service import DriveError
from hub115.vault.pin import PinGrant, RecyclePinError, RecyclePinStore
from hub115.web.recycle_api import (
    handle_pin_get,
    handle_pin_post,
    handle_recycle_get,
    handle_recycle_post,
)


class _DummyLane:
    @contextlib.contextmanager
    def acquire(self):
        yield


class _FakeApi:
    def __init__(self, *, has_open: bool = True, revert_partial: bool = False, delete_partial: bool = False):
        self.has_open = has_open
        self.revert_partial = revert_partial
        self.delete_partial = delete_partial
        self.deleted_tids: list[list[str]] = []
        self.cleared = 0
        self.reverted_tids: list[list[str]] = []

    def ensure_open_client(self) -> bool:
        return self.has_open

    def recycle_list(self, offset: int = 0, limit: int = 50):
        return {
            "items": [
                {"id": "1001", "name": "a.mkv", "is_dir": False, "size": 100, "ext": "mkv", "cid": "501", "parent_name": "DirA", "dtime": 1766000001},
                {"id": "1002", "name": "b.mkv", "is_dir": False, "size": 200, "ext": "mkv", "cid": "502", "parent_name": "DirB", "dtime": 1766000002},
                {"id": "1003", "name": "c.mkv", "is_dir": False, "size": 300, "ext": "mkv", "cid": "", "parent_name": "", "dtime": 1766000003},
            ],
            "total": 3,
            "offset": offset,
            "limit": limit,
            "channel": "open" if self.has_open else "cookie",
            "rb_pass": True,
        }

    def recycle_revert(self, tids):
        ids = [str(x) for x in tids]
        self.reverted_tids.append(ids)
        if self.revert_partial:
            raise PartialBatchError(
                "部分失败",
                partial_result={"requested": len(ids), "done": ids[:1], "failed": ids[1:]},
            )
        return {"requested": len(ids), "reverted": len(ids), "done": ids, "failed": []}

    def recycle_delete(self, tids):
        ids = [str(x) for x in tids]
        self.deleted_tids.append(ids)
        if self.delete_partial:
            raise PartialBatchError(
                "删除部分失败",
                partial_result={"requested": len(ids), "done": ids[:1], "failed": ids[1:]},
            )
        return {"requested": len(ids), "deleted": len(ids), "done": ids, "failed": []}

    def recycle_clear(self):
        self.cleared += 1
        return {"cleared": True}


class _FakeDrive(RecycleMixin):
    def __init__(
        self,
        *,
        provider: str = "115",
        is_master: bool = True,
        cookie_only: bool = False,
        has_open: bool = True,
        external_busy: bool = False,
        revert_partial: bool = False,
        delete_partial: bool = False,
    ):
        self._provider = provider
        self._is_master = is_master
        self._account_label = "115 主账号" if is_master else "henry"
        self._cookie_only = cookie_only
        self._external_busy = external_busy
        self._read_lane = _DummyLane()
        self._write_lane = _DummyLane()
        self._api = _FakeApi(has_open=has_open, revert_partial=revert_partial, delete_partial=delete_partial)
        self.notified: list[tuple[list[str], str]] = []
        self._init_recycle_state()

    def _raise_if_cooldown(self) -> None:
        return None

    def _cooldown_seconds(self) -> int:
        return 0

    def _account_cfg(self) -> dict:
        return {"cookie_only": self._cookie_only}

    def _ensure_client(self, lane: str = "read"):
        return self._api, None

    def _wrap_api_exc(self, exc: Exception) -> Exception:
        return DriveError(str(exc), status=500)

    def _is_external_busy(self) -> bool:
        return self._external_busy

    def _log(self, msg: str) -> None:
        return None

    def notify_cloud_changed(self, cids, *, source: str = "") -> None:
        self.notified.append((list(cids), source))


class _FakeExtra:
    def __init__(self):
        self.invalidated: list[int] = []

    def invalidate_listing(self, aid: int) -> None:
        self.invalidated.append(aid)


class TestRecycleServiceAndRoutes(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.pin_store = RecyclePinStore(
            self.tmp / "recycle_pin.json",
            pepper_fn=lambda: b"test-pepper-routes-32-bytes-abcd",
        )
        self.extra = _FakeExtra()
        self.app = SimpleNamespace(recycle_pin=self.pin_store, p115_extra=self.extra)

    def tearDown(self):
        self._td.cleanup()

    def test_drive_delete_and_clear_reject_missing_forged_and_cross_scope_grant(self):
        class _FakeSubGrant(PinGrant):
            def __init__(self):
                pass

            def consume(self, expected_action: str, expected_scope: str) -> None:
                return None

        drv = _FakeDrive(provider="115")
        with self.assertRaises(RecyclePinError):
            drv.recycle_delete(["1001"], grant=None)  # type: ignore[arg-type]
        with self.assertRaises(RecyclePinError):
            drv.recycle_clear(grant=object())  # type: ignore[arg-type]
        # 子类伪造 PinGrant 同样被 type(grant) is PinGrant 拦截
        with self.assertRaises(RecyclePinError) as e_sub:
            drv.recycle_delete(["1001"], grant=_FakeSubGrant())
        self.assertEqual(e_sub.exception.code, "PIN_GRANT_INVALID")

        # 跨账号 scope 越权拦截（p115:3 的凭据不可用于主账号 115）
        self.pin_store.setup("739284", "739284")
        g_other = self.pin_store.verify("739284", action="rb_delete", scope="p115:3")
        with self.assertRaises(RecyclePinError) as e_scope:
            drv.recycle_delete(["1001"], grant=g_other)
        self.assertEqual(e_scope.exception.code, "PIN_GRANT_SCOPE_MISMATCH")

        self.assertEqual(drv._api.deleted_tids, [])
        self.assertEqual(drv._api.cleared, 0)

    def test_revert_cache_notification_known_unknown_partial_and_busy(self):
        drv = _FakeDrive()
        drv.recycle_list(offset=0, limit=50)

        # 已知父目录：仅通知对应父 cid
        res = drv.recycle_revert(["1001", "1002"])
        self.assertEqual(res["reverted"], 2)
        self.assertEqual(drv.notified[-1], (["501", "502"], "rb-revert"))

        # 父目录未知：额外通知根目录 "0"
        drv.recycle_revert(["1003"])
        self.assertEqual(drv.notified[-1], (["0"], "rb-revert"))

        # 部分失败：使用 rb-revert-partial 并包含 "0"
        drv_part = _FakeDrive(revert_partial=True)
        drv_part.recycle_list()
        res_p = drv_part.recycle_revert(["1001", "1002"])
        self.assertEqual(res_p["reverted"], 1)
        self.assertEqual(res_p["failed"], ["1002"])
        self.assertEqual(drv_part.notified[-1], (["501", "0"], "rb-revert-partial"))

        # 主账号整理/合并写云盘时拒绝还原（RB_BUSY）
        drv_busy = _FakeDrive(external_busy=True)
        with self.assertRaises(DriveError) as e:
            drv_busy.recycle_revert(["1001"])
        self.assertEqual(e.exception.status, 409)
        self.assertEqual(e.exception.extra.get("code"), "RB_BUSY")

    def test_route_validation_order_does_not_burn_pin_attempts(self):
        self.pin_store.setup("739284", "739284")
        drv = _FakeDrive()

        # 1) 非法/空 tids 不消耗密码尝试次数
        for bad_body in ({"tids": [], "pin": "000001"}, {"tids": ["abc"], "pin": "000001"}):
            with self.assertRaises(DriveError) as e:
                handle_recycle_post(self.app, drv, "delete", bad_body)
            self.assertEqual(e.exception.status, 400)
        self.assertEqual(self.pin_store.status()["remaining_attempts"], 5)

        # 2) clear 缺少 CLEAR_ALL 返回 400 且不消耗尝试次数
        with self.assertRaises(DriveError) as e:
            handle_recycle_post(self.app, drv, "clear", {"pin": "000001", "confirm": "YES"})
        self.assertEqual(e.exception.status, 400)
        self.assertEqual(e.exception.extra.get("code"), "RB_CONFIRM_REQUIRED")
        self.assertEqual(self.pin_store.status()["remaining_attempts"], 5)

        # 3) 纯 Cookie 账号写操作返回 409 RB_OPEN_REQUIRED 且不消耗尝试次数
        drv_ro = _FakeDrive(has_open=False)
        with self.assertRaises(DriveError) as e:
            handle_recycle_post(self.app, drv_ro, "delete", {"tids": ["1001"], "pin": "000001"})
        self.assertEqual(e.exception.status, 409)
        self.assertEqual(e.exception.extra.get("code"), "RB_OPEN_REQUIRED")
        self.assertEqual(self.pin_store.status()["remaining_attempts"], 5)

        # 4) pin 放在 URL query 里直接拒绝
        with self.assertRaises(RecyclePinError) as e:
            handle_recycle_post(self.app, drv, "delete", {"tids": ["1001"]}, qs={"pin": ["739284"]})
        self.assertEqual(e.exception.status, 400)
        self.assertEqual(e.exception.code, "PIN_IN_QUERY")

        # 5) 正确密码执行 delete 与 clear，并验证 pin 被从 body 弹出
        body_del = {"tids": ["1001"], "pin": "739284"}
        r_del = handle_recycle_post(self.app, drv, "delete", body_del)
        self.assertNotIn("pin", body_del)
        self.assertEqual(r_del["deleted"], 1)

        r_clr = handle_recycle_post(self.app, drv, "clear", {"pin": "739284", "confirm": "CLEAR_ALL"})
        self.assertTrue(r_clr["cleared"])
        self.assertEqual(drv._api.cleared, 1)

    def test_pin_routes_and_extra_p115_account_invalidate(self):
        # 未设置安全密码时 delete 返回 428 PIN_NOT_SET
        drv = _FakeDrive()
        with self.assertRaises(RecyclePinError) as e:
            handle_recycle_post(self.app, drv, "delete", {"tids": ["1001"], "pin": "739284"})
        self.assertEqual(e.exception.status, 428)
        self.assertEqual(e.exception.code, "PIN_NOT_SET")

        # list 顺带返回 pin 状态
        lst = handle_recycle_get(self.app, drv, "list", {"offset": ["0"], "limit": ["50"]})
        self.assertTrue(lst["ok"])
        self.assertFalse(lst["pin"]["set"])

        # setup（无需管理密码）+ status + change
        r_set = handle_pin_post(self.app, "setup", {"pin": "739284", "pin2": "739284"})
        self.assertTrue(r_set["pin"]["set"])
        self.assertTrue(handle_pin_get(self.app, "status")["pin"]["set"])
        r_chg = handle_pin_post(self.app, "change", {"old_pin": "739284", "pin": "846291", "pin2": "846291"})
        self.assertTrue(r_chg["pin"]["set"])

        # 已添加的 115 账号还原触发 p115_extra.invalidate_listing
        drv_p = _FakeDrive(provider="p115:3", is_master=False)
        drv_p.recycle_list()
        r_rev = handle_recycle_post(self.app, drv_p, "revert", {"tids": ["1001"]}, p115_aid=3)
        self.assertEqual(r_rev["reverted"], 1)
        self.assertEqual(self.extra.invalidated, [3])

    def test_delete_partial_too_many_and_cookie_only_branch(self):
        self.pin_store.setup("739284", "739284")
        # 1001 项超上限返回 400 RB_TOO_MANY 且不消耗密码次数
        drv = _FakeDrive()
        with self.assertRaises(DriveError) as e_many:
            handle_recycle_post(self.app, drv, "delete", {"tids": [str(i) for i in range(1, 1002)], "pin": "000001"})
        self.assertEqual(e_many.exception.status, 400)
        self.assertEqual(e_many.exception.extra.get("code"), "RB_TOO_MANY")
        self.assertEqual(self.pin_store.status()["remaining_attempts"], 5)

        # recycle_delete 部分失败明细返回
        drv_dp = _FakeDrive(delete_partial=True)
        r_dp = handle_recycle_post(self.app, drv_dp, "delete", {"tids": ["1001", "1002"], "pin": "739284"})
        self.assertEqual(r_dp["deleted"], 1)
        self.assertEqual(r_dp["failed"], ["1002"])
        self.assertIn("部分失败", r_dp["error"])

        # cookie_only=True 仅只读浏览，写操作返回 409 RB_OPEN_REQUIRED
        drv_co = _FakeDrive(cookie_only=True, has_open=False)
        lst = handle_recycle_get(self.app, drv_co, "list", {"offset": ["0"], "limit": ["50"]})
        self.assertFalse(lst["can_write"])
        self.assertTrue(lst["cookie_only"])
        with self.assertRaises(DriveError) as e_co:
            handle_recycle_post(self.app, drv_co, "delete", {"tids": ["1001"], "pin": "739284"})
        self.assertEqual(e_co.exception.status, 409)
        self.assertEqual(e_co.exception.extra.get("code"), "RB_OPEN_REQUIRED")

    def test_cli_recycle_pin_offline_commands_no_vault_side_effect(self):
        vault_key = self.tmp / "vault.key"
        cfg = HubConfig(
            config_path=self.tmp / "config.json",
            base_url="http://127.0.0.1:8098",
            db_path=self.tmp / "data" / "hub115.db",
            log_dir=self.tmp / "logs",
            account=AccountCfg(cookie_path=str(self.tmp / "cookie.txt")),
            subtitles=SubtitleCfg(),
            safety=SafetyCfg(),
            emby=EmbyCfg(enabled=False),
            filters=FilterCfg(video_exts=frozenset({".mkv"})),
            proxy=ProxyCfg(vault_key_path=vault_key),
            mappings=(),
        )
        cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
        pin_file = cfg.db_path.parent / "recycle_pin.json"

        with mock.patch.object(cli_mod, "load_config", return_value=cfg):
            # 1) vault.key 不存在时执行 status 不应创建 vault.key 也不应建 pin 文件
            rc = cli_mod.main(["recycle-pin", "status", "--json"])
            self.assertEqual(rc, 0)
            self.assertFalse(vault_key.exists())
            self.assertFalse(pin_file.exists())

            # 2) 非交互终端未传 --yes 执行 reset 返回 2
            with mock.patch("sys.stdin.isatty", return_value=False):
                rc_no_yes = cli_mod.main(["recycle-pin", "reset"])
            self.assertEqual(rc_no_yes, 2)

            # 3) 未设置时 reset --yes 不创建文件
            rc_rs0 = cli_mod.main(["recycle-pin", "reset", "--yes"])
            self.assertEqual(rc_rs0, 0)
            self.assertFalse(pin_file.exists())

            # 4) 锁定后通过 CLI unlock 解除锁定，再通过 reset --yes 清空
            store = RecyclePinStore(pin_file, pepper_fn=lambda: b"cli-test-pepper-32-bytes-012345")
            store.setup("739284", "739284")
            for _ in range(5):
                with self.assertRaises(RecyclePinError):
                    store.verify("102938", action="rb_delete", scope="115")
            self.assertTrue(store.status()["locked"])

            self.assertEqual(cli_mod.main(["recycle-pin", "unlock"]), 0)
            self.assertFalse(store.status()["locked"])
            self.assertTrue(store.status()["set"])

            self.assertEqual(cli_mod.main(["recycle-pin", "reset", "--yes"]), 0)
            self.assertFalse(store.status()["set"])
            self.assertFalse(vault_key.exists())


if __name__ == "__main__":
    unittest.main()
