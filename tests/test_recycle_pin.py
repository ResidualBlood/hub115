# -*- coding: utf-8 -*-
"""hub115 回收站本地 6 位安全密码（RecyclePinStore / PinGrant）离线单元测试。"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from hub115.vault import pin as pin_mod
from hub115.vault.pin import (
    BASE_LOCK_SECONDS,
    GRANT_TTL_SECONDS,
    LOCK_LEVEL_DECAY_SECONDS,
    MAX_LOCK_SECONDS,
    PinGrant,
    RecyclePinError,
    RecyclePinStore,
)


class _Clock:
    def __init__(self, t: float = 1_700_000_000.0):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += float(sec)


class TestRecyclePinStore(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.pin_path = self.tmp / "recycle_pin.json"
        self.clock = _Clock()
        self.pepper = b"test-vault-pepper-32-bytes-01234"

    def tearDown(self):
        self._td.cleanup()

    def _store(self, *, pepper: bytes | None = None) -> RecyclePinStore:
        p = self.pepper if pepper is None else pepper
        return RecyclePinStore(self.pin_path, pepper_fn=lambda: p, now_fn=self.clock)

    def test_setup_storage_format_permissions_and_validations(self):
        st = self._store()
        # 未设置状态
        info0 = st.status()
        self.assertFalse(info0["set"])
        with self.assertRaises(RecyclePinError) as ctx:
            st.verify("739284", action="rb_delete", scope="115")
        self.assertEqual(ctx.exception.status, 428)
        self.assertEqual(ctx.exception.code, "PIN_NOT_SET")

        # 格式错误（含 Unicode 数字与空白包裹）、弱密码、不一致
        for bad in ("12345", "1234567", "abcdef", "", None, "١٢٣٤٥٦", "１２３４５６", " 739284", "739284 "):
            with self.assertRaises(RecyclePinError) as e:
                st.setup(bad, bad)
            self.assertEqual(e.exception.code, "PIN_FORMAT")

        for weak in ("000000", "111111", "123456", "654321", "987654"):
            with self.assertRaises(RecyclePinError) as e:
                st.setup(weak, weak)
            self.assertEqual(e.exception.code, "PIN_WEAK")

        with self.assertRaises(RecyclePinError) as e:
            st.setup("739284", "739285")
        self.assertEqual(e.exception.code, "PIN_MISMATCH")

        # 正常设置
        info1 = st.setup("739284", "739284")
        self.assertTrue(info1["set"])
        raw_txt = self.pin_path.read_text(encoding="utf-8")
        self.assertNotIn("739284", raw_txt)
        doc = json.loads(raw_txt)
        self.assertTrue(str(doc["hash"]).startswith("pbkdf2_sha256$"))

        if os.name != "nt":
            mode = stat.S_IMODE(self.pin_path.stat().st_mode)
            self.assertEqual(mode, 0o600)

        # 重复 setup 拒绝
        with self.assertRaises(RecyclePinError) as e:
            st.setup("846291", "846291")
        self.assertEqual(e.exception.status, 409)
        self.assertEqual(e.exception.code, "PIN_ALREADY_SET")

    def test_bruteforce_lockout_escalation_persistence_and_decay(self):
        st = self._store()
        st.setup("739284", "739284")

        # 前 4 次失败返回 403 PIN_INVALID，剩余次数递减
        for idx in range(1, 5):
            with self.assertRaises(RecyclePinError) as e:
                st.verify("102938", action="rb_delete", scope="115")
            self.assertEqual(e.exception.status, 403)
            self.assertEqual(e.exception.code, "PIN_INVALID")
            self.assertEqual(e.exception.extra["remaining_attempts"], 5 - idx)

        # 第 5 次失败触发 300s 锁定
        with self.assertRaises(RecyclePinError) as e:
            st.verify("102938", action="rb_delete", scope="115")
        self.assertEqual(e.exception.status, 429)
        self.assertEqual(e.exception.code, "PIN_LOCKED")
        self.assertEqual(e.exception.extra["retry_after"], BASE_LOCK_SECONDS)

        # 锁定期间即使输入正确密码也返回 PIN_LOCKED
        with self.assertRaises(RecyclePinError) as e:
            st.verify("739284", action="rb_delete", scope="115")
        self.assertEqual(e.exception.code, "PIN_LOCKED")

        # 重建实例后锁定状态依然持久保留
        st2 = self._store()
        self.assertTrue(st2.status()["locked"])

        # 5 分钟后自动解锁，再连续错 5 次锁定升级为 600s
        self.clock.advance(BASE_LOCK_SECONDS + 1)
        self.assertFalse(st2.status()["locked"])
        for _ in range(4):
            with self.assertRaises(RecyclePinError) as e:
                st2.verify("102938", action="rb_delete", scope="115")
            self.assertEqual(e.exception.code, "PIN_INVALID")
        with self.assertRaises(RecyclePinError) as e:
            st2.verify("102938", action="rb_delete", scope="115")
        self.assertEqual(e.exception.code, "PIN_LOCKED")
        self.assertEqual(e.exception.extra["retry_after"], BASE_LOCK_SECONDS * 2)

        # 超过 24 小时后 lock_level 自动衰减归零
        self.clock.advance(LOCK_LEVEL_DECAY_SECONDS + 10)
        self.assertFalse(st2.status()["locked"])
        for _ in range(4):
            with self.assertRaises(RecyclePinError):
                st2.verify("102938", action="rb_delete", scope="115")
        with self.assertRaises(RecyclePinError) as e:
            st2.verify("102938", action="rb_delete", scope="115")
        self.assertEqual(e.exception.extra["retry_after"], BASE_LOCK_SECONDS)

    def test_clock_rollback_clamps_lock_duration(self):
        st = self._store()
        st.setup("739284", "739284")
        for _ in range(5):
            with self.assertRaises(RecyclePinError):
                st.verify("102938", action="rb_delete", scope="115")
        # 模拟系统时钟大幅回拨 10 天
        self.clock.advance(-10 * 86400)
        info = st.status()
        self.assertTrue(info["locked"])
        self.assertLessEqual(info["retry_after"], MAX_LOCK_SECONDS)

    def test_concurrent_wrong_attempts_bounded_to_five_kdf_runs(self):
        st = self._store()
        st.setup("739284", "739284")
        kdf_runs = 0
        kdf_lock = threading.Lock()
        orig_verify = pin_mod._verify_pin_hash

        def _counting_verify(p, h, pep):
            nonlocal kdf_runs
            with kdf_lock:
                kdf_runs += 1
            return orig_verify(p, h, pep)

        barrier = threading.Barrier(10)
        codes: list[str] = []
        codes_lock = threading.Lock()

        def _worker():
            barrier.wait()
            try:
                st.verify("102938", action="rb_delete", scope="115")
            except RecyclePinError as exc:
                with codes_lock:
                    codes.append(exc.code)

        with mock.patch.object(pin_mod, "_verify_pin_hash", side_effect=_counting_verify):
            threads = [threading.Thread(target=_worker) for _ in range(10)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)

        self.assertEqual(len(codes), 10)
        self.assertLessEqual(kdf_runs, 5)
        self.assertIn("PIN_LOCKED", codes)

    def test_pepper_change_returns_reset_required_without_counting(self):
        st = self._store()
        st.setup("739284", "739284")

        st_diff = self._store(pepper=b"another-vault-pepper-32-bytes-99")
        self.assertTrue(st_diff.status()["needs_reset"])
        for _ in range(7):
            with self.assertRaises(RecyclePinError) as e:
                st_diff.verify("739284", action="rb_delete", scope="115")
            self.assertEqual(e.exception.status, 409)
            self.assertEqual(e.exception.code, "PIN_RESET_REQUIRED")
        # 切回原 pepper 验证失败次数未被累加
        self.assertEqual(st.status()["remaining_attempts"], 5)

    def test_pin_grant_single_use_scope_expiry_and_no_direct_init(self):
        with self.assertRaises(RecyclePinError) as e:
            PinGrant(action="rb_delete", scope="115", expires_at=self.clock() + 30)
        self.assertEqual(e.exception.code, "PIN_GRANT_INVALID")

        st = self._store()
        st.setup("739284", "739284")
        g1 = st.verify("739284", action="rb_delete", scope="115")
        # action / scope 不匹配被拒绝，且未消耗凭据
        with self.assertRaises(RecyclePinError) as e:
            g1.consume("rb_clear", "115")
        self.assertEqual(e.exception.code, "PIN_GRANT_SCOPE_MISMATCH")
        with self.assertRaises(RecyclePinError) as e:
            g1.consume("rb_delete", "p115:3")
        self.assertEqual(e.exception.code, "PIN_GRANT_SCOPE_MISMATCH")

        # 正常消费一次后，第二次消费被拒绝
        g1.consume("rb_delete", "115")
        with self.assertRaises(RecyclePinError) as e:
            g1.consume("rb_delete", "115")
        self.assertEqual(e.exception.code, "PIN_GRANT_USED")

        # 超时过期拒绝
        g2 = st.verify("739284", action="rb_clear", scope="p115:3")
        self.clock.advance(GRANT_TTL_SECONDS + 1.0)
        with self.assertRaises(RecyclePinError) as e:
            g2.consume("rb_clear", "p115:3")
        self.assertEqual(e.exception.code, "PIN_GRANT_EXPIRED")

    def test_cli_unlock_reset_hot_reloads_and_change_pin(self):
        web_store = self._store()
        web_store.setup("739284", "739284")
        for _ in range(5):
            with self.assertRaises(RecyclePinError):
                web_store.verify("102938", action="rb_delete", scope="115")
        self.assertTrue(web_store.status()["locked"])

        # CLI 离线 unlock（不传 pepper）
        cli_store = RecyclePinStore(self.pin_path, pepper_fn=None, now_fn=self.clock)
        cli_store.unlock()
        self.assertFalse(web_store.status()["locked"])

        # 修改密码
        web_store.change("739284", "846291", "846291")
        g = web_store.verify("846291", action="rb_delete", scope="115")
        g.consume("rb_delete", "115")

        # CLI 离线 reset（不传 pepper），Web 端通过文件签名热重载立即感知
        cli_store.reset()
        self.assertFalse(web_store.status()["set"])

    def test_success_on_fifth_attempt_resets_fails_and_unicode_does_not_burn_attempts(self):
        st = self._store()
        st.setup("739284", "739284")

        # Unicode 数字与空白包裹返回 400 PIN_FORMAT 且不消耗尝试次数
        for bad in ("١٢٣٤٥٦", "１２３４５６", " 739284"):
            with self.assertRaises(RecyclePinError) as e:
                st.verify(bad, action="rb_delete", scope="115")
            self.assertEqual(e.exception.status, 400)
            self.assertEqual(e.exception.code, "PIN_FORMAT")
        self.assertEqual(st.status()["remaining_attempts"], 5)

        # 连续输错 4 次后，第 5 次输对仍通过并清零计数与锁定档位
        for _ in range(4):
            with self.assertRaises(RecyclePinError) as e:
                st.verify("102938", action="rb_delete", scope="115")
            self.assertEqual(e.exception.code, "PIN_INVALID")
        self.assertEqual(st.status()["remaining_attempts"], 1)

        g = st.verify("739284", action="rb_delete", scope="115")
        g.consume("rb_delete", "115")
        info = st.status()
        self.assertFalse(info["locked"])
        self.assertEqual(info["remaining_attempts"], 5)

    def test_corrupt_file_fail_closed_and_reset_missing_file_is_noop(self):
        # 文件不存在时 reset 不产生写盘副作用
        st0 = self._store()
        st0.reset()
        self.assertFalse(self.pin_path.exists())

        # 文件损坏时 fail-closed：status 返回 needs_reset=True，setup 拒绝覆盖（409 PIN_STATE_CORRUPT）
        self.pin_path.write_text("{corrupt-json", encoding="utf-8")
        st_bad = self._store()
        info = st_bad.status()
        self.assertTrue(info["needs_reset"])
        self.assertTrue(info.get("corrupt"))
        with self.assertRaises(RecyclePinError) as e:
            st_bad.setup("739284", "739284")
        self.assertEqual(e.exception.status, 409)
        self.assertEqual(e.exception.code, "PIN_STATE_CORRUPT")

        # CLI reset 可从损坏状态恢复
        st_bad.reset()
        self.assertFalse(st_bad.status()["set"])
        self.assertFalse(st_bad.status()["needs_reset"])


if __name__ == "__main__":
    unittest.main()
