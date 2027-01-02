"""AI 看门狗的操作系统进程与 socket 底层探测工具（Linux `ss` / `/proc`）。"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

STALE_AGY_IDLE_SECONDS = 30 * 60
_STALE_AGY_EXE_RE = re.compile(r"(?:^|[\\/])agy(?:\.exe)?\.\d+\.old(?:\s+\(deleted\))?$", re.IGNORECASE)
_SS_LASTSND_RE = re.compile(r"\blastsnd:(\d+)\b")
_SS_LASTRCV_RE = re.compile(r"\blastrcv:(\d+)\b")


def get_local_proxy_socket_idle_ms(mixed_port: int = 7890) -> dict[str, Any]:
    """通过 `ss -tnpi` 获取本地代理端口（默认 :7890）各客户端源端口的
    `(lastsnd_ms, lastrcv_ms, recv_q_bytes, send_q_bytes)` 4-tuple。"""
    if sys.platform == "win32":
        return {}
    try:
        proc = subprocess.run(
            ["ss", "-tnpi", f"( sport = :{int(mixed_port)} )"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            return {}
    except Exception:
        return {}

    idle_map: dict[str, tuple[int, int, int, int]] = {}
    pending_port: str | None = None
    pending_queues: tuple[int, int] = (0, 0)
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("ESTAB"):
            parts = line.split()
            pending_port = None
            pending_queues = (0, 0)
            if len(parts) >= 5:
                peer_port = parts[4].rsplit(":", 1)[-1]
                if peer_port.isdigit():
                    pending_port = peer_port
                    try:
                        pending_queues = (max(0, int(parts[1])), max(0, int(parts[2])))
                    except ValueError:
                        pending_queues = (0, 0)
        elif pending_port is not None:
            m_snd = _SS_LASTSND_RE.search(line)
            m_rcv = _SS_LASTRCV_RE.search(line)
            # Linux iproute2 `ss` 在 tcpi_last_data_sent/recv == 0ms 时会省略 lastsnd/lastrcv 字段，
            # 不能因此丢弃最活跃上传/推流 socket 的内核 Recv-Q / Send-Q 保护。
            has_tcp_info = (
                m_snd is not None
                or m_rcv is not None
                or pending_queues != (0, 0)
                or "bytes_sent:" in line
                or "bytes_received:" in line
            )
            if has_tcp_info:
                idle_map[pending_port] = (
                    int(m_snd.group(1)) if m_snd is not None else 0,
                    int(m_rcv.group(1)) if m_rcv is not None else 0,
                    pending_queues[0],
                    pending_queues[1],
                )
            pending_port = None
    return idle_map


def _unpack_socket_timings(
    timings: tuple[int, ...] | None,
    src_port: str = "",
) -> tuple[int, int, int, int] | None:
    _ = src_port
    if timings is None or len(timings) < 2:
        return None
    lastsnd_ms = int(timings[0])
    lastrcv_ms = int(timings[1])
    if len(timings) >= 4:
        return lastsnd_ms, lastrcv_ms, max(0, int(timings[2])), max(0, int(timings[3]))
    return lastsnd_ms, lastrcv_ms, 0, 0


def _read_ppid_and_uid(proc_dir: Path) -> tuple[int | None, int | None]:
    ppid: int | None = None
    uid: int | None = None
    try:
        text = (proc_dir / "status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, None
    for line in text.splitlines():
        if line.startswith("PPid:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                ppid = int(parts[1])
        elif line.startswith("Uid:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                uid = int(parts[1])
        if ppid is not None and uid is not None:
            break
    return ppid, uid


def _ancestor_pids(proc_root: Path, start_pid: int | None = None) -> set[int]:
    pid = os.getpid() if start_pid is None else start_pid
    ancestors: set[int] = set()
    while pid and pid > 1 and pid not in ancestors:
        ancestors.add(pid)
        ppid, _ = _read_ppid_and_uid(proc_root / str(pid))
        if ppid is None:
            break
        pid = ppid
    return ancestors


def reap_stale_agy_processes(
    proc_root: Path = Path("/proc"),
    *,
    now: float | None = None,
    idle_seconds: int = STALE_AGY_IDLE_SECONDS,
    dry_run: bool = False,
    kill_fn: Callable[[int, int], None] = os.kill,
    current_uid: int | None = None,
    self_pid: int | None = None,
) -> list[int]:
    """清理已被热更新替换且终端长期闲置的 `agy.<timestamp>.old` 残留进程。

    三重安全保护（防止误杀正在使用的会话）：
    1. 绝不触碰当前进程及任何祖先进程；
    2. 若存在非 `statusline` 的活跃子进程（正在跑命令/子任务），跳过；
    3. 若控制终端（`fd/0`）存在且最近输入时间距今不足 `idle_seconds`（默认 30 分钟），跳过。
    """
    if not proc_root.is_dir():
        return []
    ts_now = time.time() if now is None else now
    if current_uid is None:
        getuid_fn = getattr(os, "getuid", None)
        if not callable(getuid_fn):
            return []
        uid_target = int(getuid_fn())
    else:
        uid_target = current_uid
    protected = _ancestor_pids(proc_root, start_pid=self_pid)

    children_by_ppid: dict[int, list[tuple[int, str]]] = {}
    candidates: list[tuple[int, Path]] = []

    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return []

    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        ppid, uid = _read_ppid_and_uid(entry)
        try:
            cmdline = (entry / "cmdline").read_text(encoding="utf-8", errors="replace").replace("\x00", " ").strip()
        except OSError:
            cmdline = ""
        if ppid is not None:
            children_by_ppid.setdefault(ppid, []).append((pid, cmdline))

        if uid != uid_target:
            continue
        try:
            exe_target = os.readlink(entry / "exe")
        except OSError:
            continue
        if _STALE_AGY_EXE_RE.search(exe_target):
            candidates.append((pid, entry))

    reaped: list[int] = []
    for pid, entry in sorted(candidates, key=lambda item: item[0]):
        if pid in protected:
            continue
        active_children = [
            child_pid
            for child_pid, child_cmd in children_by_ppid.get(pid, [])
            if "statusline" not in child_cmd
        ]
        if active_children:
            continue
        fd0_path = entry / "fd" / "0"
        try:
            fd0_target = os.readlink(fd0_path)
        except OSError:
            continue
        if fd0_target == "/dev/null" or fd0_target.startswith(("pipe:", "socket:", "anon_inode:")):
            continue
        try:
            if os.path.realpath(fd0_path) == "/dev/null":
                continue
            tty_stat = os.stat(fd0_path)
        except OSError:
            continue
        if tty_stat is None or (ts_now - float(tty_stat.st_atime)) < idle_seconds:
            continue
        if not dry_run:
            try:
                kill_fn(pid, signal.SIGTERM)
            except OSError:
                continue
        reaped.append(pid)
    return reaped
