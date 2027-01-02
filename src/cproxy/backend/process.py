from __future__ import annotations

import hashlib
import json
import os
import signal
import socket
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlparse

from ..config import (
    AppPaths,
    advisory_file_lock,
    atomic_write_text,
    config_file,
    log_file,
    pid_file,
    process_meta_file,
    read_config,
    runtime_file,
)
from .models import ProcessOwner, StatusSnapshot

#: 生产代理的 systemd 单元名（用户级 `systemd-user/cproxy.service`），供端口冲突提示与
#: `incident` 报告引用。注意：`start()` 刻意不查 `systemctl --user is-active cproxy.service`
#: 来拒启动——当年（1eb4304）守卫拦的是使用独立 PID 文件的系统级 legacy `clash-proxy.service`；
#: 而 `cproxy.service` 就是 cproxy 自身（共用同一个 `cproxy.pid`），同目录幂等由 `is_running()`
#: 短路，异实例抢端口由 `_ensure_no_foreign_instance()` 拦截。若在 `start()` 里对 `cproxy.service`
#: 的 active/reloading 状态抛错，`cproxy restart` 与 `ExecReload` 在 `stop()` 杀掉旧进程后会
#: 被自己拦死。
SYSTEMD_SERVICE_NAME = "cproxy.service"
LOCK_STALE_SECONDS = 30


class ProcessOwnershipError(RuntimeError):
    pass


class ForeignInstanceError(RuntimeError):
    pass


class ProcessBackend:
    def __init__(self, paths: AppPaths):
        self.paths = paths

    def _program_path(self) -> str:
        config = read_config(self.paths)
        return str(config.get("program-path", "mihomo"))

    def _lock_path(self) -> Path:
        return self.paths.state_dir / ".lock"

    def _acquire_lock(self) -> bool:
        lock = self._lock_path()
        lock.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                try:
                    age = time.time() - lock.stat().st_mtime
                except OSError:
                    continue
                if age < LOCK_STALE_SECONDS:
                    return False
                try:
                    lock.unlink(missing_ok=True)
                except OSError:
                    return False
                continue
            except OSError:
                return False
            try:
                os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            finally:
                os.close(fd)
            return True
        return False

    def _release_lock(self) -> None:
        self._lock_path().unlink(missing_ok=True)

    def _read_pid(self) -> int | None:
        path = pid_file(self.paths)
        if not path.exists():
            return None
        try:
            return int(path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None

    def _is_pid_running(self, pid: int | None) -> bool:
        from ..config import is_pid_alive

        return is_pid_alive(pid)

    def _read_process_owner(self) -> ProcessOwner | None:
        path = process_meta_file(self.paths)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return None
            return ProcessOwner(
                pid=int(data["pid"]),
                program=str(data["program"]),
                runtime=str(data["runtime"]),
                runtime_hash=str(data.get("runtime_hash") or ""),
            )
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
            return None

    def _write_process_owner(self, owner: ProcessOwner) -> None:
        atomic_write_text(
            process_meta_file(self.paths),
            json.dumps(
                {
                    "pid": owner.pid,
                    "program": owner.program,
                    "runtime": owner.runtime,
                    "runtime_hash": owner.runtime_hash,
                },
                ensure_ascii=True,
            )
            + "\n",
            mode=0o600,
        )

    @staticmethod
    def _file_fingerprint(path: Path) -> str:
        """runtime 文件的内容指纹；读不到时返回空串（调用方按“不可判定”处理）。"""
        try:
            return hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            return ""

    @staticmethod
    def _runtime_is_stale(owner: ProcessOwner | None, current_hash: str) -> bool:
        """运行实例加载的 runtime 是否落后于磁盘当前版本。

        任一侧指纹缺失（旧版 process_meta_file 未记 runtime_hash、或文件读不到）时
        一律判为 False —— 宁可不提示，也不能凭不可判定的信息误报"未跟随"。
        """
        if not owner or not owner.runtime_hash or not current_hash:
            return False
        return owner.runtime_hash != current_hash

    def is_runtime_stale(self, runtime_path: Path | str | None = None) -> bool:
        """当前运行实例记录的 runtime 指纹是否落后于磁盘文件。"""
        owner = self._read_process_owner()
        if owner is None:
            return False
        path = Path(runtime_path) if runtime_path is not None else Path(owner.runtime)
        return self._runtime_is_stale(owner, self._file_fingerprint(path))

    def mark_runtime_applied(self, runtime_path: Path | str | None = None) -> bool:
        """把“运行实例已加载该 runtime 内容”同步进进程元数据。

        热重载（PUT /configs）在既有进程内替换配置，不经过 start()，因此不会像
        启动那样重写进程元数据指纹。不同步的话 _runtime_is_stale 会把刚热重载过
        的实例一直判为落后于最近一次 render，status/doctor 遂误报“配置时效: 失败”
        ——而内核其实早已加载新配置。**每一处热重载成功后都必须调用本方法。**
        返回是否真的写入了指纹；未运行时（无进程元数据）或指纹不可得时返回 False。
        """
        owner = self._read_process_owner()
        if owner is None:
            return False
        path = Path(runtime_path) if runtime_path is not None else Path(owner.runtime)
        fingerprint = self._file_fingerprint(path)
        if not fingerprint:
            return False
        try:
            self._write_process_owner(replace(owner, runtime_hash=fingerprint))
        except OSError:
            # 纯记账失败不该反过来影响已经生效的热重载
            return False
        return True

    def reload_if_running(self, runtime_path: Path | str | None = None) -> bool:
        """若代理正在运行，热重载最新 runtime.yaml 并同步更新进程元数据指纹。"""
        if not self.is_running():
            return False
        path = Path(runtime_path) if runtime_path is not None else runtime_file(self.paths)
        if not path.exists():
            return False
        from .api import APIBackend

        APIBackend(self.paths).reload_config(str(path))
        self.mark_runtime_applied(path)
        return True

    def _cleanup_process_state(self) -> None:
        pid_file(self.paths).unlink(missing_ok=True)
        process_meta_file(self.paths).unlink(missing_ok=True)

    def _is_owned_process(self, pid: int | None) -> bool:
        if not pid or not self._is_pid_running(pid):
            return False

        owner = self._read_process_owner()
        if not owner or owner.pid != pid:
            return False

        if os.name == "nt":
            try:
                import ctypes
                from ctypes import wintypes

                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
                kernel32.OpenProcess.restype = wintypes.HANDLE
                kernel32.QueryFullProcessImageNameW.argtypes = [
                    wintypes.HANDLE,
                    wintypes.DWORD,
                    wintypes.LPWSTR,
                    ctypes.POINTER(wintypes.DWORD),
                ]
                kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
                kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
                kernel32.CloseHandle.restype = wintypes.BOOL
                handle = kernel32.OpenProcess(0x1000, False, pid)
                if not handle:
                    return ctypes.get_last_error() == 5
                try:
                    size = wintypes.DWORD(32768)
                    buf = ctypes.create_unicode_buffer(size.value)
                    if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                        actual_name = Path(buf.value).name.lower().removesuffix(".exe")
                        expected_name = Path(owner.program).name.lower().removesuffix(".exe")
                        return bool(expected_name) and (expected_name in actual_name or actual_name == expected_name)
                finally:
                    kernel32.CloseHandle(handle)
            except Exception:
                return False
            return True

        cmdline_path = Path(f"/proc/{pid}/cmdline")
        try:
            cmdline = cmdline_path.read_text(encoding="utf-8", errors="replace").replace("\x00", " ")
        except OSError:
            if Path("/proc").is_dir():
                return False
            try:
                proc = subprocess.run(
                    ["ps", "-p", str(pid), "-o", "command="],
                    capture_output=True,
                    text=True,
                    timeout=2.0,
                    check=False,
                )
                cmdline = (proc.stdout or "").strip() if proc.returncode == 0 else ""
            except Exception:
                return False
            if not cmdline:
                return False

        return Path(owner.program).name in cmdline and owner.runtime in cmdline

    def is_running(self) -> bool:
        pid = self._read_pid()
        running = self._is_owned_process(pid)
        if not running and pid_file(self.paths).exists() and not self._is_pid_running(pid):
            self._cleanup_process_state()
        return running

    @staticmethod
    def _parse_listen_address(value: object) -> tuple[str, int] | None:
        text = str(value or "").strip()
        if not text:
            return None
        if text.isdigit():
            port = int(text)
            if not 0 < port < 65536:
                return None
            return "127.0.0.1", port
        if "://" in text:
            parsed = urlparse(text)
            try:
                parsed_port = parsed.port
            except ValueError:
                return None
            if parsed_port is None or not 0 < parsed_port < 65536:
                return None
            host = (parsed.hostname or "").strip("[]") or "127.0.0.1"
            if host in ("0.0.0.0", "::", "*"):
                host = "127.0.0.1"
            return host, parsed_port
        host, sep, port_text = text.rpartition(":")
        if not sep:
            return None
        host = host.strip().strip("[]") or "127.0.0.1"
        if host in ("0.0.0.0", "::", "*"):
            host = "127.0.0.1"
        try:
            port = int(port_text)
        except ValueError:
            return None
        if not 0 < port < 65536:
            return None
        return host, port

    @staticmethod
    def _port_accepts_connection(address: tuple[str, int]) -> bool:
        try:
            with socket.create_connection(address, timeout=0.3):
                return True
        except OSError:
            return False

    def _ensure_no_foreign_instance(self) -> None:
        config = read_config(self.paths)
        listen_values: list[tuple[str, object]] = []
        for key in ("external-controller", "external-controller-tls", "mixed-port", "port"):
            if config.get(key):
                listen_values.append((key, config[key]))
        for label, value in listen_values:
            address = self._parse_listen_address(value)
            if address and self._port_accepts_connection(address):
                raise ForeignInstanceError(
                    f"错误: {label} 地址 {value} 已有服务在监听，可能是非 cproxy 管理的 mihomo 实例\n"
                    f"提示: 若是 {SYSTEMD_SERVICE_NAME} 管理的实例，用 systemctl --user stop "
                    f"{SYSTEMD_SERVICE_NAME}；若是其它 mihomo，手工停掉后再启动"
                )

    def _open_log_handle(self):
        target = log_file(self.paths)
        target.parent.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            return os.fdopen(fd, "a", encoding="utf-8")
        return target.open("a", encoding="utf-8")

    def start(self) -> int:
        self.paths.state_dir.mkdir(parents=True, exist_ok=True)
        self.paths.data_dir.mkdir(parents=True, exist_ok=True)

        if self.is_running():
            pid = self._read_pid()
            if pid is not None:
                return pid

        runtime = runtime_file(self.paths)
        if not runtime.exists():
            raise FileNotFoundError(f"runtime config not found: {runtime}")

        try:
            lock_cm = advisory_file_lock(self._lock_path(), nonblocking=True)
            lock_cm.__enter__()
        except BlockingIOError:
            raise RuntimeError("错误: 另一个启动进程正在进行中，请稍候...") from None

        try:
            self._ensure_no_foreign_instance()

            with self._open_log_handle() as log_handle:
                program = self._program_path()
                cmd = [program, "-f", str(runtime), "-d", str(self.paths.data_dir)]
                if os.name == "nt":
                    cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
                        subprocess, "DETACHED_PROCESS", 0
                    )
                    process = subprocess.Popen(
                        cmd,
                        stdin=subprocess.DEVNULL,
                        stdout=log_handle,
                        stderr=log_handle,
                        creationflags=cflags,
                    )
                else:
                    process = subprocess.Popen(
                        cmd,
                        stdin=subprocess.DEVNULL,
                        stdout=log_handle,
                        stderr=log_handle,
                        start_new_session=True,
                    )

            atomic_write_text(pid_file(self.paths), f"{process.pid}\n", mode=0o600)
            # 记下启动时加载的 runtime 内容指纹，供 status 判断运行实例是否已落后
            self._write_process_owner(
                ProcessOwner(
                    pid=process.pid,
                    program=program,
                    runtime=str(runtime),
                    runtime_hash=self._file_fingerprint(runtime),
                )
            )
            time.sleep(0.1)
            # 先 poll() 回收直接子进程，避免 Linux 上闪退的僵尸进程仍让 os.kill(pid, 0) 返回存活
            if process.poll() is not None or not self._is_pid_running(process.pid):
                self._cleanup_process_state()
                raise RuntimeError("process exited immediately")
            return process.pid
        finally:
            lock_cm.__exit__(None, None, None)

    def stop(self) -> bool:
        with advisory_file_lock(self._lock_path(), timeout=5.0):
            pid = self._read_pid()
            if not self._is_pid_running(pid):
                self._cleanup_process_state()
                return False

            if not self._is_owned_process(pid):
                raise ProcessOwnershipError("错误: 当前 PID 文件指向的进程不属于 cproxy 管理的进程")

            assert pid is not None
            try:
                os.kill(pid, signal.SIGTERM)
            except (ProcessLookupError, OSError):
                if not self._is_pid_running(pid):
                    self._cleanup_process_state()
                    return True
                raise
            for _ in range(20):
                if not self._is_pid_running(pid):
                    self._cleanup_process_state()
                    return True
                time.sleep(0.1)
            try:
                kill_sig = getattr(signal, "SIGKILL", signal.SIGTERM)
                os.kill(pid, kill_sig)
            except (ProcessLookupError, OSError):
                if not self._is_pid_running(pid):
                    self._cleanup_process_state()
                    return True
                raise
            for _ in range(10):
                if not self._is_pid_running(pid):
                    self._cleanup_process_state()
                    return True
                time.sleep(0.05)
            raise RuntimeError(f"错误: 无法在超时内终止进程 PID {pid}，请检查权限或手动结束")

    def restart(self) -> int:
        """重启代理进程。

        刻意**不**走 `systemctl --user restart cproxy.service`：本方法就是那个单元的
        `ExecReload`（`systemctl --user reload cproxy.service` → `cproxy restart`），
        再回头调 systemd 会自我递归。要整单元重启请直接用
        `systemctl --user restart cproxy.service`。
        """
        self.stop()
        return self.start()

    def status(self) -> StatusSnapshot:
        config = read_config(self.paths)
        pid = self._read_pid()
        running = self._is_owned_process(pid)
        if not running and pid_file(self.paths).exists() and not self._is_pid_running(pid):
            self._cleanup_process_state()
            pid = None
        if not running:
            pid = None
        owner = self._read_process_owner() if running else None
        runtime_path = runtime_file(self.paths)
        # 路径恒同，只有内容指纹能说明运行实例是否落后于最近一次 render
        stale = self._runtime_is_stale(owner, self._file_fingerprint(runtime_path))
        return StatusSnapshot(
            source_config=str(config_file(self.paths)),
            runtime_config=str(runtime_path),
            controller=str(config.get("external-controller-tls") or config.get("external-controller", "127.0.0.1:9090")),
            port=str(config.get("mixed-port", 7890)),
            runtime_ready=runtime_path.exists(),
            running=running,
            pid=pid,
            runtime_stale=stale,
        )
