# -*- coding: utf-8 -*-
"""hub115 配置迁移（Vault 嵌套事务 / 加密编解码 / 导出脱敏 / 预演重映射 / 单事务导入 / 崩溃恢复 / 快照）测试套件。"""

from __future__ import annotations

import gzip
import json
import os
import sqlite3
import struct
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hub115.backup.rules import backup_rule_create, backup_rule_list
from hub115.clouds.registry import CloudRegistry
from hub115.cli import main as cli_main
from hub115.configpack import applier, snapshots
from hub115.configpack import (
    MAGIC,
    ImportOptions,
    PackageCorruptError,
    PackageError,
    PackageTooLargeError,
    PassphraseError,
    PathRule,
    StateChangedError,
    UnsupportedFormatError,
    apply_plan,
    build_payload,
    build_plan,
    create_snapshot,
    decode_package,
    delete_snapshot,
    encode_package,
    get_inventory,
    list_snapshots,
    load_snapshot_payload,
    map_path,
    recover_pending,
    remap_provider,
    resume_paused_automation,
)
from hub115.configpack.codec import DEFAULT_SCRYPT_R, _pack_container
from hub115.configpack.remap import IdMaps
from hub115.core.config import load_config
from hub115.core.db import connect, transaction
from hub115.core.locks import hub_write_lock
from hub115.drive.policy import DirCachePolicyStore
from hub115.storages.registry import StorageMountRegistry
from hub115.sync.remote import tree_cache_path
from hub115.vault import Vault
from hub115.web.config_store import ConfigStore
from hub115.web.config_transfer_api import _hot_reload_after_import


def _make_env(root: Path, *, uid: str = "111111", strm_dir: Path | None = None) -> tuple[Path, Vault]:
    cfg_p = root / "config.json"
    ck_p = root / "cookies-115.txt"
    ck_p.write_text(f"UID={uid}_A1_1700000000; CID=cid_{uid}; SEID=seid_{uid}; KID=kid_{uid}\n", encoding="utf-8")
    ot_p = root / "open-token-115.json"
    ot_p.write_text(json.dumps({"access_token": f"at_{uid}", "refresh_token": f"rt_{uid}"}), encoding="utf-8")
    sd = strm_dir or (root / "strm_movies")
    sd.mkdir(parents=True, exist_ok=True)
    raw = {
        "db_path": str(root / "data" / "hub115.db"),
        "log_dir": str(root / "logs"),
        "base_url": "http://127.0.0.1:8098",
        "account": {
            "cookie_path": str(ck_p),
            "open_token_path": str(ot_p),
            "open_app_id": "100197291",
            "rate": 2.5,
        },
        "emby": {"enabled": True, "url": "http://emby:8096", "api_key": "SECRET_EMBY_KEY_999"},
        "life": {"enabled": True, "interval": 60},
        "metadata": {"enabled": True, "upload_enabled": True},
        "webhook": {"enabled": True, "url": "https://hook.example.com/secret-hook-path", "header_name": "X-Auth", "header_value": "SECRET_HOOK_VAL"},
        "telegram": {"enabled": True, "bot_token": "123456:SECRET_TG_BOT_TOKEN", "targets": ["-1001"], "commands": True, "proxy": "http://user:SECRET_PROXY_PASS@127.0.0.1:7890"},
        "emby_delete": {"enabled": True, "token": "SECRET_DEL_TOKEN"},
        "tidy": {"enabled": True, "tmdb_api_key": "SECRET_TMDB_KEY", "douban_api_key": "SECRET_DOUBAN_KEY"},
        "web": {
            "host": "0.0.0.0",
            "port": 8115,
            "schedules": [{"name": "每日同步", "cron": "0 3 * * *", "enabled": True}],
        },
        "proxy": {"host": "0.0.0.0", "port": 8097, "vault_key_path": str(root / "secrets" / "vault.key"), "emby_api_key": "SECRET_PROXY_EMBY"},
        "mappings": [{"name": "movies", "cloud": "123456789", "local_root": str(sd)}],
    }
    cfg_p.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    cfg = load_config(cfg_p)
    cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(cfg.db_path, readonly=False)
    conn.close()
    vault = Vault(cfg.proxy.vault_key_path)
    return cfg_p, vault


class VaultNestedTxTests(unittest.TestCase):
    def test_seal_and_shred_inside_outer_transaction_and_smb_mount(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_p, vault = _make_env(root)
            cfg = load_config(cfg_p)
            conn = connect(cfg.db_path, readonly=False)
            try:
                # 嵌套在外层事务内加密 -> 回滚后密文表无残留
                with self.assertRaises(RuntimeError):
                    with transaction(conn):
                        sid = vault.seal_server(conn, "secret-value", aad="test:1")
                        self.assertEqual(vault.unseal_server(conn, sid, expected_aad="test:1"), "secret-value")
                        raise RuntimeError("abort outer")
                cnt = conn.execute("SELECT COUNT(*) FROM vault_secrets").fetchone()[0]
                self.assertEqual(cnt, 0)

                # 嵌套提交成功后再嵌套 shred
                with transaction(conn):
                    sid2 = vault.seal_server(conn, "secret-ok", aad="test:2")
                self.assertEqual(vault.unseal_server(conn, sid2, expected_aad="test:2"), "secret-ok")
                with transaction(conn):
                    vault.shred(conn, sid2)
                cnt2 = conn.execute("SELECT COUNT(*) FROM vault_secrets").fetchone()[0]
                self.assertEqual(cnt2, 0)
            finally:
                conn.close()

            # 实测新建带密码的 SMB 挂载不再触发 cannot start a transaction within a transaction
            reg = StorageMountRegistry(lambda: cfg, vault)
            created = reg.create_mount({
                "kind": "smb",
                "name": "nas-smb",
                "host": "192.168.1.99",
                "port": 445,
                "share": "media",
                "root_path": "/video",
                "auth_kind": "password",
                "auth": {"user": "admin", "password": "smb-secret-password"},
            })
            self.assertEqual(created["name"], "nas-smb")
            self.assertTrue(created.get("auth_summary", {}).get("has_password") or created.get("has_cred", True))
            rt = reg.get_mount_runtime(int(created["id"]))
            self.assertEqual(rt.password, "smb-secret-password")


class ConfigPackCodecTests(unittest.TestCase):
    def test_roundtrip_wrong_passphrase_tamper_and_kdf_whitelist(self) -> None:
        sample = {"manifest": {"payload_version": 1}, "config": {"a": 1}}
        with self.assertRaises(PassphraseError):
            encode_package(sample, "short")

        blob = encode_package(sample, "StrongPassphrase!2026", scrypt_n=1 << 14)
        self.assertTrue(blob.startswith(MAGIC))
        dec = decode_package(blob, "StrongPassphrase!2026")
        self.assertEqual(dec, sample)

        with self.assertRaises(PassphraseError):
            decode_package(blob, "WrongPassphrase!2026")

        # 篡改头部与密文均必须失败
        tampered_ct = bytearray(blob)
        tampered_ct[-1] ^= 0xFF
        with self.assertRaises(PackageCorruptError):
            decode_package(bytes(tampered_ct), "StrongPassphrase!2026")

        tampered_hdr = bytearray(blob)
        tampered_hdr[15] ^= 0x01
        with self.assertRaises(PackageError):
            decode_package(bytes(tampered_hdr), "StrongPassphrase!2026")

        # 恶意超大 KDF 参数被白名单拦截
        hdr_len = struct.unpack(">I", blob[len(MAGIC) : len(MAGIC) + 4])[0]
        hdr = json.loads(blob[len(MAGIC) + 4 : len(MAGIC) + 4 + hdr_len].decode("utf-8"))
        hdr["kdf"]["n"] = 1 << 24
        bad_hdr = json.dumps(hdr, separators=(",", ":")).encode("utf-8")
        bad_blob = MAGIC + struct.pack(">I", len(bad_hdr)) + bad_hdr + blob[len(MAGIC) + 4 + hdr_len :]
        with self.assertRaises(UnsupportedFormatError):
            decode_package(bad_blob, "StrongPassphrase!2026")

        # 解压长度声称超限触发 PackageTooLargeError
        hdr2 = json.loads(blob[len(MAGIC) + 4 : len(MAGIC) + 4 + hdr_len].decode("utf-8"))
        hdr2["plain_len"] = 32 * 1024 * 1024
        bad_hdr2 = json.dumps(hdr2, separators=(",", ":")).encode("utf-8")
        bad_blob2 = MAGIC + struct.pack(">I", len(bad_hdr2)) + bad_hdr2 + blob[len(MAGIC) + 4 + hdr_len :]
        with self.assertRaises(PackageTooLargeError):
            decode_package(bad_blob2, "StrongPassphrase!2026")


class ConfigPackMigrationTests(unittest.TestCase):
    def test_redacted_export_strips_all_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_p, vault = _make_env(root)
            cfg = load_config(cfg_p)
            payload = build_payload(cfg, vault, redact=True)
            dumped = json.dumps(payload, ensure_ascii=False)
            for secret in (
                "SECRET_EMBY_KEY_999",
                "SECRET_HOOK_VAL",
                "secret-hook-path",
                "SECRET_TG_BOT_TOKEN",
                "SECRET_PROXY_PASS",
                "SECRET_DEL_TOKEN",
                "SECRET_TMDB_KEY",
                "SECRET_DOUBAN_KEY",
                "SECRET_PROXY_EMBY",
                "seid_111111",
                "at_111111",
            ):
                self.assertNotIn(secret, dumped)
            self.assertTrue(payload["manifest"]["redacted"])

    def test_cross_machine_migrate_remap_user_wrap_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as td1, tempfile.TemporaryDirectory() as td2:
            src_root = Path(td1)
            dst_root = Path(td2)
            src_cfg_p, src_vault = _make_env(src_root, uid="111111")
            dst_cfg_p, dst_vault = _make_env(dst_root, uid="222222")
            src_cfg = load_config(src_cfg_p)
            dst_cfg = load_config(dst_cfg_p)

            # 在旧机写入 GD、SMB 挂载、备份规则、目录缓存策略、快捷入口和用户自备账号
            c_reg = CloudRegistry(lambda: src_cfg, src_vault)
            conn_s = connect(src_cfg.db_path, readonly=False)
            try:
                with transaction(conn_s):
                    cur = conn_s.execute(
                        "INSERT INTO cloud_drives(kind,name,auth_kind,cred_secret_id,proxy_type,proxy_host,proxy_port,proxy_secret_id,"
                        "root_kind,root_id,account_email,quota_json,status,last_error,rate,enabled,created_at,updated_at) "
                        "VALUES ('gdrive','GD-Main','oauth','','direct','',0,'','my_drive','root','u@example.com','{}','ok','',5.0,1,1,1)"
                    )
                    gd_id = int(cur.lastrowid)
                    csid = src_vault.seal_server(conn_s, json.dumps({"client_id": "cid1", "client_secret": "csec1", "refresh_token": "rt1"}), aad=f"cloud:{gd_id}:cred")
                    conn_s.execute("UPDATE cloud_drives SET cred_secret_id=? WHERE id=?", (csid, gd_id))

                s_reg = StorageMountRegistry(lambda: src_cfg, src_vault)
                mt = s_reg.create_mount({
                    "kind": "smb", "name": "NAS-SMB", "host": "10.0.0.2", "port": 445,
                    "share": "share", "root_path": "/sub", "auth_kind": "password",
                    "auth": {"user": "nasu", "password": "nasp"},
                })
                mt_id = int(mt["id"])

                backup_rule_create(conn_s, {
                    "name": "GD到115",
                    "enabled": True,
                    "src_endpoint": {"kind": "gdrive", "drive_id": gd_id, "drive_name": "GD-Main", "id": "root", "path": "/"},
                    "dst_endpoint": {"kind": "115", "account_id": 0, "id": "998877", "path": "/#Backup"},
                    "schedule_kind": "interval",
                    "interval_min": 60,
                })

                # 写入目录缓存策略 & 快捷入口 & 用户自备账号
                with transaction(conn_s):
                    conn_s.execute("INSERT INTO dir_cache_policies(provider,folder_id,ttl_sec,updated_at) VALUES (?,?,0,1)", (f"gd:{gd_id}", "folderA"))
                    conn_s.execute(
                        "INSERT INTO drive_pins(provider,drive_id,corpus,shared_drive_id,folder_id,name,path_json,sort_order,created_at) "
                        "VALUES (?,?, '', '', 'folderA', 'PinGD', '[]', 10, 1)",
                        (f"gd:{gd_id}", gd_id),
                    )
                    user_sid = src_vault.seal_user(conn_s, "UID=888888_A1_1; CID=c; SEID=s; KID=k", aad="user:emby-u1", password="EmbyUserPass#1")
                    conn_s.execute(
                        "INSERT INTO accounts(kind,name,owner_emby_user_id,uid_masked,uid_hash,secret_id,enabled,state,created_at,updated_at) "
                        "VALUES ('user','自备1号','emby-u1','88***8888','oldhash',?,1,'active','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')",
                        (user_sid,),
                    )
            finally:
                conn_s.close()

            # 在新机预埋一条高 ID 的已删云盘历史目录策略，验证新 ID 严格大于历史最大值且不复用
            conn_d = connect(dst_cfg.db_path, readonly=False)
            try:
                with transaction(conn_d):
                    conn_d.execute(
                        "INSERT INTO dir_cache_policies(provider,folder_id,ttl_sec,updated_at) VALUES ('gd:5','old_folder',0,1)"
                    )
            finally:
                conn_d.close()

            # 导出 -> 加密 -> 在新机解密 -> 预演 -> 执行导入
            payload = build_payload(src_cfg, src_vault)
            blob = encode_package(payload, "MigratePass#2026", scrypt_n=1 << 14)
            decoded = decode_package(blob, "MigratePass#2026")

            new_strm_dir = dst_root / "new_strm"
            new_strm_dir.mkdir(parents=True, exist_ok=True)
            opts = ImportOptions.from_dict(
                {
                    "list_strategy": "overwrite",
                    "param_strategy": "apply",
                    "path_rules": [{"from": str(src_root / "strm_movies"), "to": str(new_strm_dir)}],
                    "pause_automation": True,
                },
                decoded["manifest"]["modules"],
            )
            plan = build_plan(dst_cfg, dst_vault, decoded, opts)
            self.assertTrue(plan.preview["can_apply"], plan.preview["blocking_errors"])
            self.assertTrue(plan.preview["has_paused_automation"])

            dst_store = ConfigStore(dst_cfg_p)
            rep = apply_plan(dst_cfg, dst_vault, dst_store, plan)
            self.assertTrue(rep["ok"])
            self.assertIsNotNone(rep["snapshot"])

            # 验证：1) 本机 db_path 与 port 保留；2) 映射路径已替换；3) 自动任务已默认暂停；4) GD ID > 5 且规则/策略/快捷入口同步重映射；5) 用户自备号新机可用原 Emby 密码解锁！
            reloaded = load_config(dst_cfg_p)
            self.assertEqual(reloaded.db_path, dst_cfg.db_path)
            self.assertEqual(str(reloaded.mappings[0].local_root), str(new_strm_dir))
            self.assertFalse(reloaded.life.enabled)
            self.assertFalse(reloaded.web.schedules[0].enabled)

            conn_d2 = connect(dst_cfg.db_path, readonly=True)
            try:
                gd_row = conn_d2.execute("SELECT id, cred_secret_id FROM cloud_drives WHERE name='GD-Main'").fetchone()
                self.assertIsNotNone(gd_row)
                new_gd_id = int(gd_row["id"])
                self.assertGreater(new_gd_id, 5)
                cred_d = json.loads(dst_vault.unseal_server(conn_d2, str(gd_row["cred_secret_id"]), expected_aad=f"cloud:{new_gd_id}:cred"))
                self.assertEqual(cred_d["refresh_token"], "rt1")

                rules = backup_rule_list(conn_d2)
                self.assertEqual(len(rules), 1)
                self.assertEqual(rules[0]["drive_id"], new_gd_id)
                self.assertFalse(rules[0]["enabled"])

                pol_row = conn_d2.execute("SELECT provider FROM dir_cache_policies WHERE folder_id='folderA'").fetchone()
                self.assertEqual(pol_row["provider"], f"gd:{new_gd_id}")

                acc_row = conn_d2.execute("SELECT secret_id FROM accounts WHERE owner_emby_user_id='emby-u1'").fetchone()
                self.assertIsNotNone(acc_row)
                unsealed_user_ck = dst_vault.unseal_user(conn_d2, str(acc_row["secret_id"]), password="EmbyUserPass#1", auto_wrap_token=False, expected_aad="user:emby-u1")
                self.assertIn("UID=888888", unsealed_user_ck)
            finally:
                conn_d2.close()

            # 一键恢复暂停的自动任务
            res_auto = resume_paused_automation(reloaded, dst_store, rep["paused_automation"])
            self.assertTrue(res_auto["ok"])
            reloaded2 = load_config(dst_cfg_p)
            self.assertTrue(reloaded2.life.enabled)
            self.assertTrue(reloaded2.web.schedules[0].enabled)

            # 快照列表与本机快照解密验证
            snaps = list_snapshots(reloaded2)
            self.assertGreaterEqual(len(snaps), 1)
            snap_payload = load_snapshot_payload(reloaded2, dst_vault, snaps[0]["id"])
            self.assertEqual(snap_payload["manifest"]["master_uid"], "222222")
            self.assertTrue(delete_snapshot(reloaded2, snaps[0]["id"]))

    def test_path_and_provider_remap_helpers(self) -> None:
        rules = [PathRule("/mnt", "/data"), PathRule("/mnt/strm", "/strm")]
        self.assertEqual(map_path("/mnt/strm/movies", rules, target_os="posix"), "/strm/movies")
        self.assertEqual(map_path("/mnt/other/a", rules, target_os="posix"), "/data/other/a")
        maps = IdMaps(gd={1: 10}, p115={2: 20}, mount={3: 30}, mount_kinds={30: "smb"})
        self.assertEqual(remap_provider("115", maps), "115")
        self.assertEqual(remap_provider("gd:1", maps), "gd:10")
        self.assertEqual(remap_provider("p115:2_page", maps), "p115:20_page")
        self.assertEqual(remap_provider("smb:3", maps), "smb:30")
        self.assertIsNone(remap_provider("gd:99", maps))


class ConfigPackRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg_path, self.vault = _make_env(self.root)
        self.cfg = load_config(self.cfg_path)
        self.journal = applier._journal_path(self.cfg.db_path)

    def _leave_pending_import(self, *, committed: bool = False) -> Path:
        path = self.root / "sample.txt"
        path.write_bytes(b"before")
        files = applier._snapshot_files_for_journal([path])
        path.write_bytes(b"after")
        self.journal.write_text(json.dumps({"import_id": "sample", "state": "applying", "files": files}), encoding="utf-8")
        if committed:
            conn = connect(self.cfg.db_path)
            try:
                conn.execute(applier._CREATE_IMPORTS_TABLE_SQL)
                conn.execute("INSERT INTO config_imports VALUES ('sample', 'now', '{}')")
            finally:
                conn.close()
        return path

    def test_failed_apply_rollback_keeps_journal_and_blocks_next_apply(self) -> None:
        cookie = Path(self.cfg.account.cookie_path)
        before = cookie.read_bytes()
        store = Mock(spec=ConfigStore)
        store.replace_raw.side_effect = OSError("disk full")
        plan = SimpleNamespace(
            ops={"master_cred": {"cookie": "UID=222222_A1_1700000000; CID=new; SEID=new"}, "candidate_config_raw": {}},
            state_fingerprint="",
            preview={},
        )
        write = applier._write_bytes_atomic_0600

        def fail_cookie_restore(path: Path, data: bytes) -> None:
            if path == cookie:
                raise OSError("disk full")
            write(path, data)

        with patch.object(applier, "_write_bytes_atomic_0600", side_effect=fail_cookie_restore):
            with self.assertRaisesRegex(RuntimeError, "恢复未完成"):
                apply_plan(self.cfg, self.vault, store, plan, create_auto_snapshot=False)
            self.assertNotEqual(cookie.read_bytes(), before)
            pending = self.journal.read_bytes()
            with self.assertRaisesRegex(RuntimeError, "恢复未完成"):
                apply_plan(self.cfg, self.vault, store, plan, create_auto_snapshot=False)
            self.assertEqual(self.journal.read_bytes(), pending)
            store.replace_raw.assert_called_once()

        self.assertEqual(recover_pending(self.cfg_path), "rolled_back")
        self.assertEqual(cookie.read_bytes(), before)
        self.assertFalse(self.journal.exists())

    def test_startup_rollback_failure_blocks_cli_until_retry_succeeds(self) -> None:
        path = self._leave_pending_import()
        with patch.object(applier, "_write_bytes_atomic_0600", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(RuntimeError, "恢复未完成"):
                recover_pending(self.cfg_path)
            cases = [(["-c", str(self.cfg_path)], {}), ([], {"HUB115_CONFIG": str(self.cfg_path)})]
            with patch("hub115.cli._cmd_config") as command:
                for args, env in cases:
                    with self.subTest(args=args), patch.dict(os.environ, env), redirect_stderr(StringIO()) as stderr:
                        self.assertEqual(cli_main([*args, "config", "snapshots", "list"]), 1)
                        self.assertIn("恢复未完成", stderr.getvalue())
                        self.assertNotIn("已自动回滚", stderr.getvalue())
                command.assert_not_called()
        self.assertEqual(path.read_bytes(), b"after")
        self.assertTrue(self.journal.exists())

        with patch("hub115.cli._cmd_config", return_value=0) as command, redirect_stderr(StringIO()) as stderr:
            self.assertEqual(cli_main(["-c", str(self.cfg_path), "config", "snapshots", "list"]), 0)
            self.assertIn("已自动回滚", stderr.getvalue())
            command.assert_called_once()
        self.assertEqual(path.read_bytes(), b"before")
        self.assertFalse(self.journal.exists())

    def test_locked_database_leaves_committed_files_and_journal_unchanged(self) -> None:
        path = self._leave_pending_import(committed=True)
        pending = self.journal.read_bytes()
        conn = Mock()
        conn.execute.side_effect = sqlite3.OperationalError("database is locked")
        for options in ({"return_value": conn}, {"side_effect": sqlite3.OperationalError("database is locked")}):
            with self.subTest(options=options), patch.object(applier, "connect", **options):
                with self.assertRaisesRegex(RuntimeError, "无法判断.*重试"):
                    recover_pending(self.cfg_path)
                self.assertEqual(path.read_bytes(), b"after")
                self.assertEqual(self.journal.read_bytes(), pending)
        conn.close.assert_called_once()
        self.assertEqual(recover_pending(self.cfg_path), "committed")
        self.assertEqual(path.read_bytes(), b"after")
        self.assertFalse(self.journal.exists())

    def test_corrupt_journal_is_reported_and_preserved(self) -> None:
        path = self._leave_pending_import()
        job = json.loads(self.journal.read_bytes())
        job["files"][0]["content_b64"] = "!"
        for pending in (b'{"state":"applying",', b'{"state":"applying","import_id":"sample"}', json.dumps(job).encode()):
            with self.subTest(pending=pending):
                self.journal.write_bytes(pending)
                with self.assertRaisesRegex(RuntimeError, "恢复日志.*损坏"):
                    recover_pending(self.cfg_path)
                self.assertEqual(self.journal.read_bytes(), pending)
                self.assertEqual(path.read_bytes(), b"after")

    def test_active_import_blocks_startup_recovery_until_write_lock_is_released(self) -> None:
        path = self._leave_pending_import()
        pending = self.journal.read_bytes()
        with hub_write_lock(self.cfg):
            with self.assertRaisesRegex(RuntimeError, "恢复未完成.*本地写锁"):
                recover_pending(self.cfg_path)
            self.assertEqual(path.read_bytes(), b"after")
            self.assertEqual(self.journal.read_bytes(), pending)
        self.assertEqual(recover_pending(self.cfg_path), "rolled_back")
        self.assertEqual(path.read_bytes(), b"before")

    def test_atomic_writers_complete_short_writes_and_preserve_original_on_error(self) -> None:
        original_write = os.write
        data = b"a" * 4096 + b"b" * 4096

        def short_write(fd: int, remaining: bytes) -> int:
            return original_write(fd, remaining[:4096])

        def stalled_write(fd: int, remaining: bytes) -> int:
            return short_write(fd, remaining) if len(remaining) == 8192 else 0

        for name, writer in (("journal", applier._write_bytes_atomic_0600), ("snapshot", snapshots._write_atomic_0600)):
            with self.subTest(name=name):
                path = self.root / name
                with patch.object(os, "write", side_effect=short_write) as write:
                    writer(path, data)
                    self.assertEqual(path.read_bytes(), data)
                    self.assertEqual(write.call_count, 2)
                with patch.object(os, "write", side_effect=stalled_write):
                    with self.assertRaises(OSError):
                        writer(path, b"c" * 8192)
                self.assertEqual(path.read_bytes(), data)
                self.assertEqual(list(self.root.glob(f".{name}.*.tmp")), [])

    def test_hot_reload_removes_only_changed_mapping_caches(self) -> None:
        app = Mock(cfg=self.cfg)
        cache_paths = [tree_cache_path(self.cfg, name) for name in ("电影", "TV", "TV.Kids")]
        cache_paths[0].parent.mkdir()
        for path in cache_paths:
            path.write_bytes(b"cache")
        _hot_reload_after_import(app, {"reload_hints": {"new_cfg": self.cfg, "changed_mapping_names": ["电影", "TV"]}})
        self.assertEqual([path.exists() for path in cache_paths], [False, False, True])


if __name__ == "__main__":
    unittest.main()
