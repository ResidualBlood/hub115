# -*- coding: utf-8 -*-
"""
SFTP 双后端存储驱动（paramiko 原生连接池优先 + 未安装时自动回退系统 OpenSSH sftp/ssh CLI）。
支持：密码、私钥（Ed25519 / RSA / ECDSA / DSS）、密码+私钥、私钥口令、自定义端口与 accept_new 主机指纹。
"""

from __future__ import annotations

import io
import os
import posixpath
import shlex
import shutil
import stat as stat_mod
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from typing import Any, Optional

from .base import (
    StorageEntry,
    StorageError,
    join_rel_path,
    normalize_rel_path,
    validate_entry_name,
)
from .registry import MountRuntimeConfig, host_key_fingerprint

_CHUNK = 1024 * 1024
_MAX_SHARED_CHANNELS = 6


class _LockedSftp:
    """共享 SFTPClient 的串行化代理：多线程浏览时对同一个 SFTP 通道的请求加锁，避免并发乱序。"""

    def __init__(self, sftp: Any, lock: threading.Lock):
        self._sftp = sftp
        self._lock = lock

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._sftp, name)
        if not callable(attr):
            return attr

        def _call(*args: Any, **kwargs: Any) -> Any:
            with self._lock:
                return attr(*args, **kwargs)

        return _call


def _load_paramiko() -> Any:
    try:
        import paramiko  # type: ignore

        return paramiko
    except ImportError:
        return None


def _parse_pkey(paramiko: Any, key_text: str, passphrase: str) -> Any:
    pw = passphrase or None
    errors: list[str] = []
    for cls_name in ("Ed25519Key", "ECDSAKey", "RSAKey", "DSSKey"):
        cls = getattr(paramiko, cls_name, None)
        if cls is None:
            continue
        try:
            return cls.from_private_key(io.StringIO(key_text), password=pw)
        except Exception as exc:
            errors.append(f"{cls_name}: {exc}")
    raise StorageError(f"无法解析 SSH 私钥（请检查格式或口令是否正确）: {'; '.join(errors[:2])}", status=400)


class _ParamikoReadHandle:
    def __init__(self, sftp: Any, remote_path: str, lock: threading.Lock, closer: Optional[Callable[[], None]] = None):
        self._sftp = sftp
        self._lock = lock
        self._closer = closer
        self._closed = False
        self._fp = sftp.open(remote_path, "rb")
        self._pos = 0

    def read_at(self, offset: int, length: int) -> bytes:
        off = max(0, int(offset))
        with self._lock:
            if self._pos != off:
                self._fp.seek(off)
                self._pos = off
            data = self._fp.read(max(0, int(length)))
            self._pos += len(data)
            return data

    def readinto_at(self, offset: int, length: int, buf: bytearray) -> int:
        want = min(max(0, int(length)), len(buf))
        data = self.read_at(offset, want)
        n = len(data)
        if n > 0:
            buf[:n] = data
        return n

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._fp.close()
        except Exception:
            pass
        if self._closer is not None:
            try:
                self._closer()
            except Exception:
                pass


class _CliReadHandle:
    """OpenSSH CLI 兜底只读句柄：同一个 ssh 进程持续流式读取（tail -c +N），仅在发生 Seek 时重启进程。"""

    def __init__(self, driver: "SftpStorageDriver", remote_path: str):
        self._driver = driver
        self._remote_path = remote_path
        self._proc: Optional[subprocess.Popen] = None
        self._temps: list[str] = []
        self._pos = -1
        self._lock = threading.Lock()

    def _stop(self) -> None:
        p = self._proc
        self._proc = None
        self._pos = -1
        if p is not None:
            try:
                p.kill()
            except Exception:
                pass
            try:
                p.wait(timeout=5)
            except Exception:
                pass
            try:
                if p.stdout is not None:
                    p.stdout.close()
            except Exception:
                pass
        if self._temps:
            self._driver._cleanup_temps(self._temps)
            self._temps = []

    def _start(self, off: int) -> None:
        qpath = shlex.quote(self._remote_path)
        self._proc, self._temps = self._driver._ssh_popen(f"tail -c +{off + 1} -- {qpath}")
        self._pos = off

    def read_at(self, offset: int, length: int) -> bytes:
        off = max(0, int(offset))
        cnt = max(0, int(length))
        if cnt == 0:
            return b""
        with self._lock:
            if self._proc is None or self._pos != off:
                self._stop()
                self._start(off)
            assert self._proc is not None and self._proc.stdout is not None
            out = bytearray()
            while len(out) < cnt:
                chunk = self._proc.stdout.read(cnt - len(out))
                if not chunk:
                    break
                out.extend(chunk)
            self._pos += len(out)
            if len(out) < cnt:
                self._stop()
            return bytes(out)

    def readinto_at(self, offset: int, length: int, buf: bytearray) -> int:
        want = min(max(0, int(length)), len(buf))
        data = self.read_at(offset, want)
        n = len(data)
        if n > 0:
            buf[:n] = data
        return n

    def close(self) -> None:
        with self._lock:
            self._stop()


class SftpStorageDriver:
    kind = "sftp"
    skipped_entries = 0

    def __init__(
        self,
        mount: MountRuntimeConfig,
        *,
        known_hosts_path: str = "",
        host_key_saver: Optional[Callable[[str], None]] = None,
    ):
        self._mount = mount
        self.read_only = bool((mount.options or {}).get("read_only", False))
        self._host = mount.host.strip()
        self._port = int(mount.port or 22)
        self._root_posix = mount.root_path.replace("\\", "/").rstrip("/") or "/"
        self._user = mount.user
        self._password = mount.password
        self._private_key = mount.private_key
        self._passphrase = mount.passphrase
        self._auth_kind = mount.auth_kind
        self._hkp = str((mount.options or {}).get("host_key_policy") or "accept_new").strip().lower()
        self._stored_host_key = str((mount.options or {}).get("host_key") or "").strip()
        self._known_hosts_path = str(known_hosts_path or "")
        self._host_key_saver = host_key_saver
        self.last_fingerprint = host_key_fingerprint(self._stored_host_key) if self._stored_host_key else ""

        self._pmk = _load_paramiko()
        self._sftp_bin = shutil.which("sftp") or ""
        self._ssh_bin = shutil.which("ssh") or ""
        if self._pmk is not None:
            self.backend = "paramiko"
        elif self._sftp_bin:
            self.backend = "sftp_cli"
        else:
            self.backend = "missing"

        self._lock = threading.Lock()
        self._op_lock = threading.Lock()
        self._chan_sem = threading.BoundedSemaphore(_MAX_SHARED_CHANNELS)
        self._ssh_client: Any = None
        self._sftp_client: Any = None

    def _remote_path(self, rel_path: str = "") -> str:
        rel = normalize_rel_path(rel_path)
        base = self._root_posix
        if not rel:
            return base
        return ("/" + rel) if base == "/" else (base + "/" + rel)

    def _assert_writable(self) -> None:
        if self.read_only:
            raise StorageError(f"SFTP 存储「{self._mount.name}」已设为只读模式", status=403)

    # ---------- paramiko 原生连接 ----------
    def _host_id(self) -> str:
        return self._host if self._port == 22 else f"[{self._host}]:{self._port}"

    def _remember_server_key(self, key: Any) -> None:
        try:
            entry = f"{key.get_name()} {key.get_base64()}"
        except Exception:
            return
        self.last_fingerprint = host_key_fingerprint(entry)
        if self._hkp == "accept_new" and not self._stored_host_key:
            self._stored_host_key = entry
            if self._host_key_saver is not None:
                try:
                    self._host_key_saver(entry)
                except Exception:
                    pass

    def _connect_paramiko(self) -> tuple[Any, Any]:
        assert self._pmk is not None
        pmk = self._pmk
        ssh = pmk.SSHClient()
        verify = False
        if self._hkp != "ignore" and self._stored_host_key:
            try:
                ent = pmk.hostkeys.HostKeyEntry.from_line(f"{self._host_id()} {self._stored_host_key}")
            except Exception:
                ent = None
            if ent is not None and getattr(ent, "key", None) is not None:
                ssh.get_host_keys().add(self._host_id(), ent.key.get_name(), ent.key)
                ssh.set_missing_host_key_policy(pmk.RejectPolicy())
                verify = True
        if not verify:
            # 首次连接（accept_new）或显式「忽略指纹」：接受当前公钥；accept_new 连接成功后会持久化信任
            ssh.set_missing_host_key_policy(pmk.AutoAddPolicy())
        kw: dict[str, Any] = {
            "hostname": self._host,
            "port": self._port,
            "username": self._user,
            "timeout": 15,
            "banner_timeout": 20,
            "auth_timeout": 20,
            "allow_agent": False,
            "look_for_keys": False,
        }
        if self._auth_kind in ("key", "password_key") and self._private_key:
            kw["pkey"] = _parse_pkey(pmk, self._private_key, self._passphrase)
        if self._auth_kind in ("password", "password_key") and self._password:
            kw["password"] = self._password
        try:
            ssh.connect(**kw)
            tr = ssh.get_transport()
            if tr is not None:
                tr.set_keepalive(30)
                try:
                    self._remember_server_key(tr.get_remote_server_key())
                except Exception:
                    pass
            sftp = ssh.open_sftp()
            return ssh, sftp
        except StorageError:
            try:
                ssh.close()
            except Exception:
                pass
            raise
        except Exception as exc:
            try:
                ssh.close()
            except Exception:
                pass
            bad_cls = getattr(pmk, "BadHostKeyException", None)
            is_bad_key = bool(bad_cls is not None and isinstance(exc, bad_cls)) or (
                verify and "known_hosts" in str(exc)
            )
            if is_bad_key:
                raise StorageError(
                    "SFTP 主机指纹与首次信任的不一致（服务器可能重装过，也可能存在中间人攻击）。"
                    "如确认服务器公钥已变更，请在存储配置中勾选「重置已信任的主机指纹」后保存",
                    status=502,
                ) from exc
            raise StorageError(f"SFTP 连接或认证失败 ({self._host}:{self._port}): {exc}", status=502) from exc

    def _get_sftp(self) -> tuple[Any, Any]:
        with self._lock:
            if self._ssh_client is not None and self._sftp_client is not None:
                tr = self._ssh_client.get_transport()
                if tr is not None and tr.is_active():
                    return self._ssh_client, _LockedSftp(self._sftp_client, self._op_lock)
                try:
                    self._ssh_client.close()
                except Exception:
                    pass
                self._ssh_client = None
                self._sftp_client = None
            ssh, sftp = self._connect_paramiko()
            self._ssh_client = ssh
            self._sftp_client = sftp
            return ssh, _LockedSftp(sftp, self._op_lock)

    def _open_channel(self) -> tuple[Any, Callable[[], None]]:
        """在共享 SSH 连接上开独立 SFTP 通道（免重复握手）；通道数达上限或开通道失败时回退独立连接。"""
        if self._chan_sem.acquire(blocking=False):
            try:
                ssh, _ = self._get_sftp()
                chan_sftp = ssh.open_sftp()
                released = [False]

                def _close_chan() -> None:
                    if released[0]:
                        return
                    released[0] = True
                    try:
                        chan_sftp.close()
                    except Exception:
                        pass
                    self._chan_sem.release()

                return chan_sftp, _close_chan
            except Exception:
                self._chan_sem.release()
        ssh2, sftp2 = self._connect_paramiko()
        closed = [False]

        def _close_conn() -> None:
            if closed[0]:
                return
            closed[0] = True
            for obj in (sftp2, ssh2):
                try:
                    obj.close()
                except Exception:
                    pass

        return sftp2, _close_conn

    # ---------- OpenSSH CLI 兜底辅助（无 paramiko 时自动启用） ----------
    def _cli_auth_ctx(self) -> tuple[list[str], dict[str, str], list[str]]:
        """生成临时私钥与 askpass 脚本（调用方必须在 finally 中删除 temp_files）。"""
        env = dict(os.environ)
        env["LC_ALL"] = "C"
        temp_files: list[str] = []
        pw = self._password if self._auth_kind in ("password", "password_key") else ""
        pp = self._passphrase if self._auth_kind in ("key", "password_key") else ""
        use_askpass = bool((pw or pp) and os.name != "nt")
        opts: list[str] = []
        if use_askpass:
            # 必须放在最前：sftp -b 会自动追加 BatchMode yes，而 ssh 选项“先到先得”，否则密码/口令提示会被禁用
            opts.extend(["-o", "BatchMode=no", "-o", "NumberOfPasswordPrompts=1"])
        if self._hkp == "ignore":
            opts.extend(["-o", "StrictHostKeyChecking=no", "-o", f"UserKnownHostsFile={os.devnull}"])
        else:
            opts.extend(["-o", "StrictHostKeyChecking=accept-new"])
            if self._known_hosts_path:
                try:
                    os.makedirs(os.path.dirname(self._known_hosts_path), exist_ok=True)
                except OSError:
                    pass
                opts.extend(["-o", f"UserKnownHostsFile={self._known_hosts_path}"])
        opts.extend(["-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=20", "-o", "ServerAliveCountMax=3"])
        if self._auth_kind in ("key", "password_key") and self._private_key:
            fd, kf = tempfile.mkstemp(prefix="hub115_key_")
            os.write(fd, (self._private_key.strip() + "\n").encode("utf-8"))
            os.close(fd)
            try:
                os.chmod(kf, 0o600)
            except OSError:
                pass
            temp_files.append(kf)
            opts.extend(["-i", kf, "-o", "IdentitiesOnly=yes"])
        if use_askpass:
            fd, ap = tempfile.mkstemp(prefix="hub115_ap_", suffix=".sh")
            # 按 ssh 提示语区分：私钥口令提示含 "passphrase"，其余视为登录密码
            body = (
                "#!/bin/sh\n"
                'case "$1" in\n'
                "  *assphrase*) printf '%s\\n' " + shlex.quote(pp) + " ;;\n"
                "  *) printf '%s\\n' " + shlex.quote(pw) + " ;;\n"
                "esac\n"
            )
            os.write(fd, body.encode("utf-8"))
            os.close(fd)
            try:
                os.chmod(ap, 0o700)
            except OSError:
                pass
            temp_files.append(ap)
            env["SSH_ASKPASS"] = ap
            env["SSH_ASKPASS_REQUIRE"] = "force"
            env["DISPLAY"] = "none"
        else:
            opts.extend(["-o", "BatchMode=yes"])
        return opts, env, temp_files

    @staticmethod
    def _cleanup_temps(paths: list[str]) -> None:
        for p in paths:
            try:
                os.unlink(p)
            except OSError:
                pass

    def _sftp_batch(self, batch_lines: list[str], *, timeout: float = 30.0) -> str:
        if not self._sftp_bin:
            raise StorageError("未安装 paramiko 且系统缺少 sftp 命令，请执行 `pip install paramiko`", status=501)
        opts, env, temps = self._cli_auth_ctx()
        try:
            argv = [self._sftp_bin, *opts, "-P", str(self._port), "-b", "-", f"{self._user}@{self._host}"]
            inp = "\n".join(batch_lines) + "\n"
            proc = subprocess.run(
                argv,
                input=inp.encode("utf-8"),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                timeout=timeout,
            )
            out = proc.stdout.decode("utf-8", errors="replace")
            if proc.returncode != 0:
                err = proc.stderr.decode("utf-8", errors="replace").strip()
                raise StorageError(f"SFTP CLI 执行失败: {err or out[:300]}", status=502)
            return out
        except subprocess.TimeoutExpired as exc:
            raise StorageError("SFTP 操作超时", status=504) from exc
        finally:
            self._cleanup_temps(temps)

    def _ssh_exec_bytes(self, remote_cmd: str, *, stdin_data: Optional[bytes] = None, timeout: float = 60.0) -> bytes:
        if not self._ssh_bin:
            raise StorageError("未安装 paramiko 且系统缺少 ssh 命令，请执行 `pip install paramiko`", status=501)
        opts, env, temps = self._cli_auth_ctx()
        try:
            argv = [self._ssh_bin, *opts, "-p", str(self._port), f"{self._user}@{self._host}", remote_cmd]
            proc = subprocess.run(
                argv,
                input=stdin_data,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                timeout=timeout,
            )
            if proc.returncode != 0:
                err = proc.stderr.decode("utf-8", errors="replace").strip()
                raise StorageError(f"SSH 远端执行失败: {err[:300]}", status=502)
            return proc.stdout
        except subprocess.TimeoutExpired as exc:
            raise StorageError("SFTP 读取超时", status=504) from exc
        finally:
            self._cleanup_temps(temps)

    def _ssh_popen(self, remote_cmd: str) -> tuple[subprocess.Popen, list[str]]:
        """启动一个持续输出的 ssh 远程命令（调用方负责在结束时 kill 并清理返回的临时认证文件）。"""
        if not self._ssh_bin:
            raise StorageError("未安装 paramiko 且系统缺少 ssh 命令，请执行 `pip install paramiko`", status=501)
        opts, env, temps = self._cli_auth_ctx()
        argv = [self._ssh_bin, *opts, "-p", str(self._port), f"{self._user}@{self._host}", remote_cmd]
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
            )
        except Exception:
            self._cleanup_temps(temps)
            raise
        return proc, temps

    @staticmethod
    def _sftp_quote(path: str) -> str:
        return '"' + str(path).replace("\\", "\\\\").replace('"', '\\"') + '"'

    # ---------- 对外统一驱动接口 ----------
    def disk_usage(self, rel_path: str = "") -> dict[str, int]:
        rp = self._remote_path(rel_path)
        if self.backend == "paramiko":
            try:
                ssh, _ = self._get_sftp()
                _in, out, _err = ssh.exec_command(f"df -B1 -- {shlex.quote(rp)} 2>/dev/null | tail -n 1", timeout=8)
                line = out.read().decode("utf-8", errors="ignore").strip()
                parts = line.split()
                if len(parts) >= 4 and parts[1].isdigit() and parts[2].isdigit() and parts[3].isdigit():
                    return {"total": int(parts[1]), "used": int(parts[2]), "free": int(parts[3])}
            except Exception:
                pass
        elif self._ssh_bin:
            try:
                line = self._ssh_exec_bytes(f"df -B1 -- {shlex.quote(rp)} 2>/dev/null | tail -n 1", timeout=8).decode("utf-8", errors="ignore").strip()
                parts = line.split()
                if len(parts) >= 4 and parts[1].isdigit() and parts[2].isdigit() and parts[3].isdigit():
                    return {"total": int(parts[1]), "used": int(parts[2]), "free": int(parts[3])}
            except Exception:
                pass
        return {}

    def test(self) -> dict[str, Any]:
        if self.backend == "missing":
            return {
                "ok": False,
                "error_stage": "driver",
                "backend": "missing",
                "error": "当前环境未安装 paramiko 且缺少系统 sftp 命令，请执行 `pip install paramiko`",
            }
        t0 = time.monotonic()
        try:
            entries = self.list_dir("")
            du = self.disk_usage("")
            ms = round((time.monotonic() - t0) * 1000.0, 1)
            return {
                "ok": True,
                "backend": self.backend,
                "item_count": len(entries),
                "quota": du,
                "writable": not self.read_only,
                "fingerprint": self.last_fingerprint,
                "stages": {"connect_ms": ms},
            }
        except StorageError as exc:
            return {"ok": False, "error_stage": "connect", "error": str(exc), "backend": self.backend}
        except Exception as exc:
            return {"ok": False, "error_stage": "connect", "error": str(exc), "backend": self.backend}

    def list_dir(self, rel_path: str = "") -> list[StorageEntry]:
        rel = normalize_rel_path(rel_path)
        rp = self._remote_path(rel)
        if self.backend == "paramiko":
            _, sftp = self._get_sftp()
            out: list[StorageEntry] = []
            try:
                attrs = sftp.listdir_attr(rp)
            except FileNotFoundError as exc:
                raise StorageError(f"SFTP 目录不存在: /{rel}", status=404) from exc
            except PermissionError as exc:
                raise StorageError(f"SFTP 无权限访问 /{rel}", status=403) from exc
            except Exception as exc:
                raise StorageError(f"SFTP 读取目录失败 /{rel}: {exc}", status=502) from exc
            for at in attrs:
                nm = str(at.filename or "")
                if not nm or nm in (".", "..") or nm.endswith(".hub115.part"):
                    continue
                is_d = stat_mod.S_ISDIR(at.st_mode or 0)
                is_l = stat_mod.S_ISLNK(at.st_mode or 0)
                if is_l:
                    try:
                        st_l = sftp.stat(posixpath.join(rp, nm))
                        is_d = stat_mod.S_ISDIR(st_l.st_mode or 0)
                        at = st_l
                    except Exception:
                        self.skipped_entries += 1
                child_rel = f"{rel}/{nm}" if rel else nm
                out.append(
                    StorageEntry(
                        name=nm,
                        rel_path=child_rel,
                        is_dir=is_d,
                        size=0 if is_d else int(at.st_size or 0),
                        mtime=int(at.st_mtime or 0),
                        ext="" if is_d else os.path.splitext(nm)[1].lower(),
                        is_link=is_l,
                    )
                )
            return out

        # OpenSSH CLI 兜底：优先使用 Python/find 精准解析，退回 sftp ls -la
        if self._ssh_bin:
            py_one = (
                "import os,json,sys;"
                "p=sys.argv[1];out=[];"
                "\nfor e in os.scandir(p):"
                "\n try: d=e.is_dir(follow_symlinks=True); st=e.stat(follow_symlinks=True); out.append([e.name,1 if d else 0,0 if d else st.st_size,int(st.st_mtime),e.is_symlink()])"
                "\n except OSError: out.append([e.name,-1,0,0,False])"
                "\nprint(json.dumps(out,ensure_ascii=False))"
            )
            try:
                import json

                raw = self._ssh_exec_bytes(
                    f"python3 -c {shlex.quote(py_one)} {shlex.quote(rp)}", timeout=20
                )
                arr = json.loads(raw.decode("utf-8", errors="replace") or "[]")
                out = []
                for nm, is_d_i, sz, mt, is_l in arr:
                    if not nm or nm.endswith(".hub115.part"):
                        continue
                    if is_d_i < 0:
                        self.skipped_entries += 1
                        continue
                    is_d = bool(is_d_i)
                    child_rel = f"{rel}/{nm}" if rel else nm
                    out.append(
                        StorageEntry(
                            name=str(nm),
                            rel_path=child_rel,
                            is_dir=is_d,
                            size=0 if is_d else int(sz),
                            mtime=int(mt),
                            ext="" if is_d else os.path.splitext(str(nm))[1].lower(),
                            is_link=bool(is_l),
                        )
                    )
                return out
            except Exception:
                pass
        raw_ls = self._sftp_batch([f"ls -la {self._sftp_quote(rp)}"])
        out = []
        for ln in raw_ls.splitlines():
            s = ln.strip()
            if not s or s.startswith(("sftp>", "total ")):
                continue
            parts = s.split(None, 8)
            if len(parts) < 9 or len(parts[0]) < 10:
                continue
            nm = parts[8].strip()
            if nm in (".", "..") or nm.endswith(".hub115.part"):
                continue
            is_d = parts[0].startswith("d")
            sz = 0 if is_d else (int(parts[4]) if parts[4].isdigit() else 0)
            child_rel = f"{rel}/{nm}" if rel else nm
            out.append(StorageEntry(name=nm, rel_path=child_rel, is_dir=is_d, size=sz, mtime=0, ext="" if is_d else os.path.splitext(nm)[1].lower(), is_link=parts[0].startswith("l")))
        return out

    def real_path(self, rel_path: str) -> str:
        """服务端解析链接后的真实路径。"""
        rp = self._remote_path(rel_path)
        if self.backend == "paramiko":
            return self._get_sftp()[1].normalize(rp)
        return self._ssh_exec_bytes(f"readlink -f -- {shlex.quote(rp)}", timeout=15).decode("utf-8").rstrip("\n")

    def stat(self, rel_path: str) -> StorageEntry:
        rel = normalize_rel_path(rel_path)
        rp = self._remote_path(rel)
        if self.backend == "paramiko":
            _, sftp = self._get_sftp()
            try:
                at = sftp.stat(rp)
            except FileNotFoundError as exc:
                raise StorageError(f"SFTP 路径不存在: /{rel}", status=404) from exc
            except Exception as exc:
                raise StorageError(f"SFTP 属性读取失败: {exc}", status=502) from exc
            is_d = stat_mod.S_ISDIR(at.st_mode or 0)
            nm = posixpath.basename(rel) if rel else (posixpath.basename(rp) or self._mount.name)
            return StorageEntry(name=nm, rel_path=rel, is_dir=is_d, size=0 if is_d else int(at.st_size or 0), mtime=int(at.st_mtime or 0), ext="" if is_d else os.path.splitext(nm)[1].lower())
        parent_rel = posixpath.dirname(rel) if "/" in rel else ""
        target_nm = posixpath.basename(rel)
        if not rel:
            return StorageEntry(name=self._mount.name, rel_path="", is_dir=True)
        for e in self.list_dir(parent_rel):
            if e.name == target_nm:
                return e
        raise StorageError(f"SFTP 路径不存在: /{rel}", status=404)

    def _mkdir_p_paramiko(self, sftp: Any, rp: str) -> None:
        parts = [p for p in rp.split("/") if p]
        cur = ""
        for p in parts:
            cur += "/" + p
            try:
                sftp.stat(cur)
            except FileNotFoundError:
                sftp.mkdir(cur)

    def mkdir(self, rel_path: str) -> None:
        self._assert_writable()
        rel = normalize_rel_path(rel_path)
        if not rel:
            return
        rp = self._remote_path(rel)
        if self.backend == "paramiko":
            _, sftp = self._get_sftp()
            try:
                self._mkdir_p_paramiko(sftp, rp)
            except Exception as exc:
                raise StorageError(f"SFTP 创建目录失败 /{rel}: {exc}", status=502) from exc
            return
        if self._ssh_bin:
            self._ssh_exec_bytes(f"mkdir -p -- {shlex.quote(rp)}", timeout=15)
        else:
            self._sftp_batch([f"-mkdir {self._sftp_quote(rp)}"])

    def _assert_target_absent(self, dst_rel: str, dst_rp: str, *, sftp: Any = None) -> None:
        """移动/重命名前预检目标是否存在（W5 防静默覆盖）；存在报 409，无法确认时拒绝执行报 502。"""
        if self.backend == "paramiko":
            if sftp is None:
                _, sftp = self._get_sftp()
            try:
                sftp.lstat(dst_rp)
            except FileNotFoundError:
                return
            except Exception as exc:
                raise StorageError(f"无法确认 SFTP 目标路径状态 /{dst_rel}，已中止防覆盖: {exc}", status=502) from exc
            raise StorageError(f"目标路径已存在同名条目: /{dst_rel}", status=409)

        if self._ssh_bin:
            try:
                out = self._ssh_exec_bytes(
                    f"if [ -e {shlex.quote(dst_rp)} ] || [ -L {shlex.quote(dst_rp)} ]; then echo EXISTS; else echo FREE; fi",
                    timeout=15,
                ).decode("utf-8", errors="replace").strip()
            except Exception:
                out = ""
            if out == "EXISTS":
                raise StorageError(f"目标路径已存在同名条目: /{dst_rel}", status=409)
            if out == "FREE":
                return
            # 远端为 internal-sftp 禁 shell 账号时 SSH 检测会失败，优雅回退至下方 SFTP list_dir 预检

        dst_parent = posixpath.dirname(dst_rel) if "/" in dst_rel else ""
        dst_leaf = posixpath.basename(dst_rel)
        try:
            entries = self.list_dir(dst_parent)
        except StorageError:
            raise
        except Exception as exc:
            raise StorageError(f"无法列举 SFTP 目标目录确认重名 /{dst_parent}，已中止防覆盖: {exc}", status=502) from exc
        if any(e.name == dst_leaf for e in entries):
            raise StorageError(f"目标路径已存在同名条目: /{dst_rel}", status=409)

    def rename(self, rel_path: str, new_name: str) -> str:
        self._assert_writable()
        rel = normalize_rel_path(rel_path)
        if not rel:
            raise StorageError("禁止重命名 SFTP 挂载根目录", status=403)
        clean_nm = validate_entry_name(new_name)
        parent_rel = posixpath.dirname(rel) if "/" in rel else ""
        dst_rel = join_rel_path(parent_rel, clean_nm)
        if dst_rel == rel:
            return rel
        src_rp = self._remote_path(rel)
        dst_rp = self._remote_path(dst_rel)
        if self.backend == "paramiko":
            _, sftp = self._get_sftp()
            self._assert_target_absent(dst_rel, dst_rp, sftp=sftp)
            try:
                sftp.rename(src_rp, dst_rp)
            except StorageError:
                raise
            except Exception as exc:
                raise StorageError(f"SFTP 重命名失败 /{rel} -> /{dst_rel}: {exc}", status=502) from exc
            return dst_rel
        self._assert_target_absent(dst_rel, dst_rp)
        self._sftp_batch([f"rename {self._sftp_quote(src_rp)} {self._sftp_quote(dst_rp)}"])
        return dst_rel

    def move(self, src_rel: str, dst_dir_rel: str) -> str:
        self._assert_writable()
        srel = normalize_rel_path(src_rel)
        drel = normalize_rel_path(dst_dir_rel)
        if not srel:
            raise StorageError("禁止移动 SFTP 挂载根目录", status=403)
        leaf = posixpath.basename(srel)
        new_rel = join_rel_path(drel, leaf)
        if new_rel == srel:
            return srel
        if new_rel.startswith(srel + "/"):
            raise StorageError("不能将文件夹移动到自身子目录中", status=400)
        src_rp = self._remote_path(srel)
        dst_rp = self._remote_path(new_rel)
        if self.backend == "paramiko":
            _, sftp = self._get_sftp()
            self._assert_target_absent(new_rel, dst_rp, sftp=sftp)
            try:
                sftp.rename(src_rp, dst_rp)
            except StorageError:
                raise
            except Exception as exc:
                raise StorageError(f"SFTP 移动失败 /{srel} -> /{new_rel}: {exc}", status=502) from exc
            return new_rel
        self._assert_target_absent(new_rel, dst_rp)
        self._sftp_batch([f"rename {self._sftp_quote(src_rp)} {self._sftp_quote(dst_rp)}"])
        return new_rel

    def _rmdir_recursive_paramiko(self, sftp: Any, rp: str) -> None:
        for at in sftp.listdir_attr(rp):
            nm = str(at.filename or "")
            if nm in (".", ".."):
                continue
            child = posixpath.join(rp, nm)
            if stat_mod.S_ISDIR(at.st_mode or 0):
                self._rmdir_recursive_paramiko(sftp, child)
            else:
                sftp.remove(child)
        sftp.rmdir(rp)

    def delete(self, rel_path: str) -> None:
        self._assert_writable()
        rel = normalize_rel_path(rel_path)
        if not rel:
            raise StorageError("安全拦截：禁止删除 SFTP 挂载根目录本身", status=403)
        rp = self._remote_path(rel)
        if self.backend == "paramiko":
            _, sftp = self._get_sftp()
            try:
                at = sftp.lstat(rp)  # 链接只删链接本身，不跟进去递归删除
                if stat_mod.S_ISDIR(at.st_mode or 0):
                    self._rmdir_recursive_paramiko(sftp, rp)
                else:
                    sftp.remove(rp)
            except FileNotFoundError:
                return
            except Exception as exc:
                raise StorageError(f"SFTP 删除失败 /{rel}: {exc}", status=502) from exc
            return
        if self._ssh_bin:
            self._ssh_exec_bytes(f"rm -rf -- {shlex.quote(rp)}", timeout=30)
        else:
            self._sftp_batch([f"-rm {self._sftp_quote(rp)}"])

    def unlink(self, rel_path: str) -> None:
        self._assert_writable()
        rp = self._remote_path(normalize_rel_path(rel_path))
        if self.backend == "paramiko":
            self._get_sftp()[1].remove(rp)
        elif self._ssh_bin:
            self._ssh_exec_bytes(f"rm -- {shlex.quote(rp)}", timeout=30)
        else:
            raise StorageError("SFTP 缺少可安全删除单文件的后端", status=501)

    def rmdir(self, rel_path: str) -> None:
        """只删空目录，非空时抛错。"""
        self._assert_writable()
        rp = self._remote_path(normalize_rel_path(rel_path))
        if self.backend == "paramiko":
            self._get_sftp()[1].rmdir(rp)
        elif self._ssh_bin:
            self._ssh_exec_bytes(f"rmdir -- {shlex.quote(rp)}", timeout=30)
        else:
            self._sftp_batch([f"rmdir {self._sftp_quote(rp)}"])

    def open_read(self, rel_path: str, size: int = 0) -> Any:
        rel = normalize_rel_path(rel_path)
        rp = self._remote_path(rel)
        if self.backend == "paramiko":
            sftp, closer = self._open_channel()
            try:
                return _ParamikoReadHandle(sftp, rp, threading.Lock(), closer=closer)
            except Exception as exc:
                closer()
                if isinstance(exc, FileNotFoundError):
                    raise StorageError(f"SFTP 文件不存在: /{rel}", status=404) from exc
                raise StorageError(f"SFTP 打开文件失败 /{rel}: {exc}", status=502) from exc
        return _CliReadHandle(self, rp)

    def write_stream(
        self,
        dst_rel: str,
        read_chunk: Callable[[int], bytes],
        *,
        expected_size: int = -1,
        mtime: int = 0,
        atomic: bool = True,
        check_stop: Optional[Callable[[], str]] = None,
        on_progress: Optional[Callable[[int], None]] = None,
    ) -> dict[str, Any]:
        self._assert_writable()
        rel = normalize_rel_path(dst_rel)
        if not rel:
            raise StorageError("目标文件路径不能为空", status=400)
        parent_rel = posixpath.dirname(rel) if "/" in rel else ""
        final_rp = self._remote_path(rel)
        tmp_rp = (final_rp + ".hub115.part") if atomic else final_rp
        written = 0

        if self.backend == "paramiko":
            sftp, closer = self._open_channel()
            try:
                if parent_rel:
                    self._mkdir_p_paramiko(sftp, self._remote_path(parent_rel))
                with sftp.open(tmp_rp, "wb") as fp:
                    fp.set_pipelined(True)
                    while True:
                        if check_stop is not None:
                            ctrl = check_stop()
                            if ctrl in ("pause", "cancel"):
                                raise InterruptedError(ctrl)
                        chunk = read_chunk(_CHUNK)
                        if not chunk:
                            break
                        fp.write(chunk)
                        written += len(chunk)
                        if on_progress is not None:
                            on_progress(len(chunk))
                if expected_size >= 0 and written != expected_size:
                    raise StorageError(f"SFTP 写入长度不完整 ({written}/{expected_size})", status=500)
                if atomic:
                    try:
                        sftp.posix_rename(tmp_rp, final_rp)
                    except Exception:
                        try:
                            sftp.remove(final_rp)
                        except Exception:
                            pass
                        sftp.rename(tmp_rp, final_rp)
                if mtime > 0:
                    try:
                        sftp.utime(final_rp, (mtime, mtime))
                    except Exception:
                        pass
                return {"rel_path": rel, "size": written}
            except Exception:
                if atomic:
                    try:
                        sftp.remove(tmp_rp)
                    except Exception:
                        pass
                raise
            finally:
                closer()

        # CLI 兜底：通过临时本地文件 + sftp put 原子上传
        fd, local_tmp = tempfile.mkstemp(prefix="hub115_sftp_up_")
        try:
            with os.fdopen(fd, "wb") as lf:
                while True:
                    if check_stop is not None:
                        ctrl = check_stop()
                        if ctrl in ("pause", "cancel"):
                            raise InterruptedError(ctrl)
                    chunk = read_chunk(_CHUNK)
                    if not chunk:
                        break
                    lf.write(chunk)
                    written += len(chunk)
                    if on_progress is not None:
                        on_progress(len(chunk))
            if expected_size >= 0 and written != expected_size:
                raise StorageError(f"SFTP 写入长度不完整 ({written}/{expected_size})", status=500)
            if parent_rel:
                self.mkdir(parent_rel)
            cmds = [f"put {self._sftp_quote(local_tmp)} {self._sftp_quote(tmp_rp)}"]
            if atomic:
                cmds.append(f"-rm {self._sftp_quote(final_rp)}")
                cmds.append(f"rename {self._sftp_quote(tmp_rp)} {self._sftp_quote(final_rp)}")
            self._sftp_batch(cmds, timeout=max(60.0, written / (1024 * 1024) * 2.0 + 30.0))
            return {"rel_path": rel, "size": written}
        finally:
            try:
                os.unlink(local_tmp)
            except OSError:
                pass

    def close(self) -> None:
        with self._lock:
            if self._sftp_client is not None:
                try:
                    self._sftp_client.close()
                except Exception:
                    pass
                self._sftp_client = None
            if self._ssh_client is not None:
                try:
                    self._ssh_client.close()
                except Exception:
                    pass
                self._ssh_client = None
