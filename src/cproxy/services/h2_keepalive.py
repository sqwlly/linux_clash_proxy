from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..ai_registry import (
    ALL_KEEPALIVE_HOSTS as ALL_KEEPALIVE_HOSTS,
)
from ..ai_registry import (
    CLAUDE_KEEPALIVE_HOSTS as CLAUDE_KEEPALIVE_HOSTS,
)
from ..ai_registry import (
    CLOUDCODE_KEEPALIVE_HOSTS as CLOUDCODE_KEEPALIVE_HOSTS,
)
from ..config import advisory_file_lock as _config_advisory_file_lock
from ..config import atomic_write_bytes as _config_atomic_write_bytes
from ..config import atomic_write_text as _config_atomic_write_text
from . import h2_certs as _h2_certs
from .h2_bridge import (
    _H1_HOP_BY_HOP_HEADERS as _H1_HOP_BY_HOP_HEADERS,
)
from .h2_bridge import (
    _H2_GOAWAY_HTTP_1_1_REQUIRED as _H2_GOAWAY_HTTP_1_1_REQUIRED,
)
from .h2_bridge import (
    _MAX_H1_TRAILER_BYTES as _MAX_H1_TRAILER_BYTES,
)
from .h2_bridge import (
    H2_IDLE_SESSION_TIMEOUT_SEC as H2_IDLE_SESSION_TIMEOUT_SEC,
)
from .h2_bridge import (
    H2_MAX_FRAME_PAYLOAD_BYTES as H2_MAX_FRAME_PAYLOAD_BYTES,
)
from .h2_bridge import (
    H2_MAX_IDLE_PINGS as H2_MAX_IDLE_PINGS,
)
from .h2_bridge import (
    H2_MAX_PINGS_WITHOUT_DATA as H2_MAX_PINGS_WITHOUT_DATA,
)
from .h2_bridge import (
    H2_PING_INTERVAL_SEC as H2_PING_INTERVAL_SEC,
)
from .h2_bridge import (
    H2_PREFACE as H2_PREFACE,
)
from .h2_bridge import (
    SSE_DOWNSTREAM_KEEPALIVE_SEC as SSE_DOWNSTREAM_KEEPALIVE_SEC,
)
from .h2_bridge import (
    _bridge_http1_client_to_h2_upstream as _bridge_http1_client_to_h2_upstream_impl,
)
from .h2_bridge import (
    _forward_h2_frames_with_ping as _forward_h2_frames_with_ping_impl,
)
from .h2_bridge import (
    _H1H2StreamContext as _H1H2StreamContext,
)
from .h2_bridge import (
    _has_hyper_h2 as _has_hyper_h2,
)
from .h2_bridge import (
    _http_status_phrase as _http_status_phrase,
)
from .h2_bridge import (
    _read_http1_header_block as _read_http1_header_block,
)
from .h2_certs import (
    ANTHROPIC_API_HOST as ANTHROPIC_API_HOST,
)
from .h2_certs import (
    CA_COMMON_NAME as CA_COMMON_NAME,
)
from .h2_certs import (
    CA_PERMITTED_DNS_SUBTREES as CA_PERMITTED_DNS_SUBTREES,
)
from .h2_certs import (
    CLOUDCODE_HOST as CLOUDCODE_HOST,
)
from .h2_certs import (
    LEAF_CERT_SANS as LEAF_CERT_SANS,
)
from .h2_certs import (
    LEAF_SAN_VERSION as LEAF_SAN_VERSION,
)
from .h2_certs import (
    _generate_certs_with_cryptography as _generate_certs_with_cryptography,
)
from .h2_certs import (
    _is_posix_root as _is_posix_root,
)
from .h2_certs import (
    _make_temp_file as _make_temp_file,
)
from .h2_certs import (
    is_windows_admin as is_windows_admin,
)
from .h2_ws import (
    _WS_TERMINAL_EVENT_MARKERS as _WS_TERMINAL_EVENT_MARKERS,
)
from .h2_ws import (
    PING_INTERVAL_SEC as PING_INTERVAL_SEC,
)
from .h2_ws import (
    RAW_PIPE_IDLE_TIMEOUT_SEC as RAW_PIPE_IDLE_TIMEOUT_SEC,
)
from .h2_ws import (
    WS_IDLE_PING_INTERVAL_SEC as WS_IDLE_PING_INTERVAL_SEC,
)
from .h2_ws import (
    WS_POST_REPLY_TURN_TIMEOUT_SEC as WS_POST_REPLY_TURN_TIMEOUT_SEC,
)
from .h2_ws import (
    WS_PRE_REPLY_TURN_TIMEOUT_SEC as WS_PRE_REPLY_TURN_TIMEOUT_SEC,
)
from .h2_ws import (
    _forward_http1_or_ws_with_ping as _forward_http1_or_ws_with_ping_impl,
)
from .h2_ws import (
    _forward_ws_frames_with_ping as _forward_ws_frames_with_ping_impl,
)
from .h2_ws import (
    _is_http_101_response as _is_http_101_response,
)
from .h2_ws import (
    _is_websocket_upgrade_request as _is_websocket_upgrade_request,
)
from .h2_ws import (
    build_ws_masked_ping as build_ws_masked_ping,
)

DEFAULT_KEEPALIVE_HOST = "127.0.0.1"
DEFAULT_KEEPALIVE_PORT = 7895
DEFAULT_UPSTREAM_PROXY_HOST = "127.0.0.1"
DEFAULT_UPSTREAM_PROXY_PORT = 7890
H1_TO_H2_HOSTS = CLOUDCODE_KEEPALIVE_HOSTS | CLAUDE_KEEPALIVE_HOSTS
KEEPALIVE_HOSTS = ALL_KEEPALIVE_HOSTS
HEALTHCHECK_PROBE_HOSTS = frozenset(
    {
        "cp.cloudflare.com",
        "www.gstatic.com",
        "gstatic.com",
        "connectivitycheck.gstatic.com",
    }
)
_MAX_HEALTHCHECK_TUNNEL_REQUESTS = 8
_HEALTHCHECK_TUNNEL_IDLE_TIMEOUT_SEC = 5.0
# mihomo 以整数毫秒记录探活延迟，且在 REST /delay 接口与部分面板中将 delay == 0 视为失败 (503)；
# 本地直答 204 若低于 1ms 会被截断为 0ms，这里保底延迟 2ms 以稳定上报 >= 1ms 的健康延迟。
_LOCAL_HEALTHCHECK_MIN_DELAY_SEC = 0.002
# 上游 Cloudflare 按 TLS 指纹挑战。stdlib OpenSSL 会得到 Cf-Mitigated，
# 同一出口上完整 Chrome 指纹可以到达源站（401，缺登录态）。
_UPSTREAM_CHROME_FINGERPRINT = "chrome:stable"

STATS_FLUSH_INTERVAL_SEC = 0.25
TLS_HANDSHAKE_TIMEOUT_SEC = 15.0
MAX_CONCURRENT_SESSIONS = 256
# RFC 9113 §7 GOAWAY(last_stream_id=0, error_code=0x0d HTTP_1_1_REQUIRED)

_SYSTEM_CA_ANCHOR_PATHS = (
    Path("/etc/pki/ca-trust/source/anchors/cproxy-h2-ca.crt"),
    Path("/usr/local/share/ca-certificates/cproxy-h2-ca.crt"),
)


_SS_AGY_RE = re.compile(r'users:\(\("agy[^"]*",pid=(\d+),')
_SS_LASTSND_RE = re.compile(r"\blastsnd:(\d+)\b")
_SS_BYTES_RCV_RE = re.compile(r"\bbytes_received:(\d+)\b")
_SS_BYTES_SENT_RE = re.compile(r"\bbytes_sent:(\d+)\b")


def _atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    _config_atomic_write_bytes(path, data, mode=mode)


def _atomic_write_text(path: Path, text: str, *, mode: int = 0o600) -> None:
    _config_atomic_write_text(path, text, mode=mode)


def _is_pid_alive(pid: int) -> bool:
    from ..config import is_pid_alive

    return is_pid_alive(pid)


def _win_no_window_kwargs() -> dict[str, Any]:
    return _h2_certs._win_no_window_kwargs(subprocess_mod=subprocess)


def is_local_ca_trusted(ca_crt: Path) -> bool:
    return _h2_certs.is_local_ca_trusted(ca_crt, anchor_paths=_SYSTEM_CA_ANCHOR_PATHS)


def _leaf_cert_needs_renewal(leaf_crt: Path, san_marker: Path) -> bool:
    return _h2_certs._leaf_cert_needs_renewal(leaf_crt, san_marker, subprocess_mod=subprocess)


def _generate_certs_with_openssl(
    tls_dir: Path,
    ca_key_path: Path,
    ca_crt_path: Path,
    leaf_key_path: Path,
    leaf_crt_path: Path,
    *,
    need_ca: bool,
    need_leaf: bool,
) -> None:
    _h2_certs._generate_certs_with_openssl(
        tls_dir,
        ca_key_path,
        ca_crt_path,
        leaf_key_path,
        leaf_crt_path,
        need_ca=need_ca,
        need_leaf=need_leaf,
        subprocess_mod=subprocess,
    )


def _install_system_ca_trust(
    ca_crt: Path,
    trust_marker: Path,
    *,
    allow_user_prompt: bool = False,
) -> None:
    _h2_certs._install_system_ca_trust(
        ca_crt,
        trust_marker,
        allow_user_prompt=allow_user_prompt,
        anchor_paths=_SYSTEM_CA_ANCHOR_PATHS,
        subprocess_mod=subprocess,
    )


def ensure_local_ca_and_leaf_cert(
    tls_dir: Path,
    *,
    install_system_trust: bool = True,
    allow_user_prompt: bool = False,
) -> tuple[Path, Path, Path, float]:
    return _h2_certs.ensure_local_ca_and_leaf_cert(
        tls_dir,
        install_system_trust=install_system_trust,
        allow_user_prompt=allow_user_prompt,
        anchor_paths=_SYSTEM_CA_ANCHOR_PATHS,
        subprocess_mod=subprocess,
    )


def _proc_start_time(pid: int) -> float:
    if sys.platform == "win32":
        return 0.0
    try:
        stat_fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace").rsplit(")", 1)[1].split()
        starttime_ticks = int(stat_fields[19])
        sysconf_fn = getattr(os, "sysconf", None)
        sysconf_names = getattr(os, "sysconf_names", {})
        clk_tck = int(sysconf_fn(sysconf_names["SC_CLK_TCK"])) if callable(sysconf_fn) else 100
        for line in Path("/proc/stat").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("btime "):
                return int(line.split()[1]) + (starttime_ticks / clk_tck)
    except Exception:
        pass
    try:
        return os.stat(f"/proc/{pid}").st_mtime
    except OSError:
        return 0.0


def _load_utls():
    import utls

    return utls


def _upstream_client_context(alpn: list[str]) -> ssl.SSLContext:
    """建一条朝向源站的 TLS。

    保活网关要插入 HTTP/2 PING，所以必须终结桌面端的 TLS。第二跳如果仍用
    Python 自带的 OpenSSL，Cloudflare 会返回人机验证页，ChatGPT 的账号设置
    请求因此失败。这里换成 Chrome 的 ClientHello；客户端自己的 HTTP/2 帧
    仍原样转发，PING 注入逻辑不变。`utls` 缺失时退回 stdlib，行为与旧版相同。
    """
    ctx: Any = None
    try:
        utls_mod = _load_utls()
    except ImportError:
        utls_mod = None
    if utls_mod is not None:
        try:
            candidate = utls_mod.create_default_context()
            candidate.set_fingerprint(_UPSTREAM_CHROME_FINGERPRINT)
            candidate.set_alpn_protocols(alpn)
            ctx = candidate
        except Exception:
            ctx = None
    if ctx is None:
        ctx = ssl.create_default_context()
        ctx.set_alpn_protocols(alpn)
    return ctx


def client_prefers_passthrough(
    trust_installed_mtime: float,
    mixed_port: int = DEFAULT_UPSTREAM_PROXY_PORT,
) -> bool:
    """检查当前刚向 mihomo 发起连接的 agy 进程是否启动于 CA 信任安装之前。

    Go 标准库 `crypto/x509.systemRootsPool()`（Linux）使用 `sync.Once` 在进程首次 TLS 握手时缓存
    系统根证书池；对于 CA 安装前已启动的旧 `agy` 进程，自动走透明 TCP 直通避免报证书未知错误，
    而新启动的 `agy` 进程（或显式配置了 `SSL_CERT_FILE` 的进程）自动启用 TLS 终结与 H2 PING 保活。
    """
    if sys.platform == "win32":
        return False
    try:
        proc = subprocess.run(
            ["ss", "-tnpi", f"dport = :{mixed_port}"],
            capture_output=True,
            text=True,
            timeout=1.0,
            check=False,
        )
    except Exception:
        return False

    best_pid: int | None = None
    best_key: tuple[int, int, int] = (1 << 60, 1 << 60, 1 << 60)
    lines = proc.stdout.splitlines()
    for idx, line in enumerate(lines):
        m_pid = _SS_AGY_RE.search(line)
        if not m_pid:
            continue
        pid = int(m_pid.group(1))
        detail = lines[idx + 1] if idx + 1 < len(lines) else ""
        m_rcv = _SS_BYTES_RCV_RE.search(detail)
        m_snt = _SS_BYTES_SENT_RE.search(detail)
        m_snd = _SS_LASTSND_RE.search(detail)
        bytes_rcv = int(m_rcv.group(1)) if m_rcv else 0
        bytes_snt = int(m_snt.group(1)) if m_snt else 0
        lastsnd = int(m_snd.group(1)) if m_snd else 0
        # 刚发送 CONNECT 尚未收到 200 响应的新建连接 bytes_received == 0 且 bytes_sent 极小
        cand_key = (bytes_rcv, lastsnd, bytes_snt)
        if cand_key < best_key and lastsnd <= 1000:
            best_key = cand_key
            best_pid = pid

    if best_pid is None:
        return False
    try:
        environ_bytes = Path(f"/proc/{best_pid}/environ").read_bytes()
        if b"SSL_CERT_FILE=" in environ_bytes:
            return False
        return _proc_start_time(best_pid) < trust_installed_mtime
    except OSError:
        return False


async def _pipe_raw(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    idle_timeout: float = RAW_PIPE_IDLE_TIMEOUT_SEC,
) -> None:
    eof_reached = False
    try:
        while True:
            if idle_timeout > 0:
                chunk = await asyncio.wait_for(reader.read(65536), timeout=idle_timeout)
            else:
                chunk = await reader.read(65536)
            if not chunk:
                eof_reached = True
                break
            writer.write(chunk)
            await writer.drain()
    except Exception:
        pass
    finally:
        try:
            if eof_reached and writer.can_write_eof():
                writer.write_eof()
            else:
                writer.close()
        except Exception:
            pass


_KEEPALIVE_STAT_INT_FIELDS = (
    "h2_sessions",
    "ws_sessions",
    "http1_sessions",
    "pings_sent",
    "ws_pings_sent",
    "passthrough_sessions",
    "active_sessions",
    "active_passthrough",
)
_KEEPALIVE_GAUGE_FIELDS = frozenset({"active_sessions", "active_passthrough"})

_STATS_LOCK = threading.Lock()
_STATS_PENDING_DELTAS: dict[Path, dict[str, int]] = {}
_STATS_PENDING_OVERRIDES: dict[Path, dict[str, int]] = {}
_STATS_LAST_FLUSH: dict[Path, float] = {}
_STATS_FLUSH_TASKS: dict[Path, asyncio.Task[None]] = {}


def h2_keepalive_stats_file(state_dir: Path) -> Path:
    return state_dir / "h2-keepalive-stats.json"


def _default_keepalive_stats() -> dict[str, int | float]:
    base: dict[str, int | float] = {k: 0 for k in _KEEPALIVE_STAT_INT_FIELDS}
    base["updated_at"] = 0.0
    return base


def load_h2_keepalive_stats(state_dir: Path) -> dict[str, int | float]:
    path = h2_keepalive_stats_file(state_dir)
    if not path.exists():
        return _default_keepalive_stats()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            res: dict[str, int | float] = {
                k: int(data.get(k) or 0) for k in _KEEPALIVE_STAT_INT_FIELDS
            }
            for gk in _KEEPALIVE_GAUGE_FIELDS:
                res[gk] = max(0, int(res[gk]))
            res["updated_at"] = float(data.get("updated_at") or 0.0)
            return res
    except Exception:
        pass
    return _default_keepalive_stats()


def _queue_h2_keepalive_stats(
    stats_path: Path,
    *,
    deltas: dict[str, int] | None = None,
    overrides: dict[str, int] | None = None,
) -> None:
    resolved = stats_path.resolve()
    with _STATS_LOCK:
        if overrides:
            ov_map = _STATS_PENDING_OVERRIDES.setdefault(resolved, {})
            d_map = _STATS_PENDING_DELTAS.get(resolved)
            for field_name, val in overrides.items():
                ov_map[field_name] = max(0, int(val)) if field_name in _KEEPALIVE_GAUGE_FIELDS else int(val)
                if d_map is not None:
                    d_map.pop(field_name, None)
        if deltas:
            cur_ov = _STATS_PENDING_OVERRIDES.get(resolved)
            d_map = _STATS_PENDING_DELTAS.setdefault(resolved, {})
            for field_name, delta in deltas.items():
                if cur_ov is not None and field_name in cur_ov:
                    nxt = cur_ov[field_name] + int(delta)
                    cur_ov[field_name] = max(0, nxt) if field_name in _KEEPALIVE_GAUGE_FIELDS else nxt
                else:
                    d_map[field_name] = d_map.get(field_name, 0) + int(delta)


def _flush_h2_keepalive_stats_sync(stats_path: Path) -> None:
    resolved = stats_path.resolve()
    with _STATS_LOCK:
        deltas = _STATS_PENDING_DELTAS.pop(resolved, None)
        overrides = _STATS_PENDING_OVERRIDES.pop(resolved, None)
    if not deltas and not overrides:
        return

    def _requeue() -> None:
        with _STATS_LOCK:
            if overrides:
                ov_map = _STATS_PENDING_OVERRIDES.setdefault(resolved, {})
                for field_name, val in overrides.items():
                    ov_map.setdefault(field_name, val)
            if deltas:
                d_map = _STATS_PENDING_DELTAS.setdefault(resolved, {})
                for field_name, delta in deltas.items():
                    d_map[field_name] = d_map.get(field_name, 0) + int(delta)

    lock_path = stats_path.with_name(f"{stats_path.name}.lock")
    try:
        with _config_advisory_file_lock(lock_path, timeout=5.0):
            if stats_path.exists():
                try:
                    raw = json.loads(stats_path.read_text(encoding="utf-8"))
                except OSError:
                    _requeue()
                    return
                except ValueError:
                    cur = _default_keepalive_stats()
                else:
                    if isinstance(raw, dict):
                        cur = {k: int(raw.get(k) or 0) for k in _KEEPALIVE_STAT_INT_FIELDS}
                        for gk in _KEEPALIVE_GAUGE_FIELDS:
                            cur[gk] = max(0, int(cur[gk]))
                        cur["updated_at"] = float(raw.get("updated_at") or 0.0)
                    else:
                        cur = _default_keepalive_stats()
            else:
                cur = _default_keepalive_stats()
            if overrides:
                for field_name, val in overrides.items():
                    cur[field_name] = max(0, int(val)) if field_name in _KEEPALIVE_GAUGE_FIELDS else int(val)
            if deltas:
                for field_name, delta in deltas.items():
                    val = int(cur.get(field_name) or 0) + int(delta)
                    cur[field_name] = max(0, val) if field_name in _KEEPALIVE_GAUGE_FIELDS else val
            cur["updated_at"] = time.time()
            _atomic_write_text(stats_path, json.dumps(cur, ensure_ascii=False), mode=0o600)
        with _STATS_LOCK:
            _STATS_LAST_FLUSH[resolved] = time.monotonic()
    except Exception:
        # 落盘失败时回滚未提交的 deltas/overrides，防止 active_sessions 永久漂移
        _requeue()


def _update_h2_keepalive_stats(
    stats_path: Path | None,
    *,
    deltas: dict[str, int] | None = None,
    overrides: dict[str, int] | None = None,
) -> None:
    if stats_path is None:
        return
    try:
        _queue_h2_keepalive_stats(stats_path, deltas=deltas, overrides=overrides)
        _flush_h2_keepalive_stats_sync(stats_path)
    except Exception:
        pass


def _record_h2_keepalive_stat(stats_path: Path | None, field: str, delta: int = 1) -> None:
    _update_h2_keepalive_stats(stats_path, deltas={field: delta})


async def _update_h2_keepalive_stats_async(
    stats_path: Path | None,
    *,
    deltas: dict[str, int] | None = None,
    overrides: dict[str, int] | None = None,
) -> None:
    if stats_path is None:
        return
    _queue_h2_keepalive_stats(stats_path, deltas=deltas, overrides=overrides)
    try:
        await asyncio.to_thread(_flush_h2_keepalive_stats_sync, stats_path)
    except Exception:
        pass


def _schedule_h2_keepalive_stats_flush(
    stats_path: Path | None,
    *,
    deltas: dict[str, int] | None = None,
    overrides: dict[str, int] | None = None,
) -> None:
    if stats_path is None:
        return
    _queue_h2_keepalive_stats(stats_path, deltas=deltas, overrides=overrides)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _flush_h2_keepalive_stats_sync(stats_path)
        return
    resolved = stats_path.resolve()
    existing = _STATS_FLUSH_TASKS.get(resolved)
    if existing is not None and not existing.done() and existing.get_loop() is loop:
        return

    async def _deferred_flush() -> None:
        try:
            with _STATS_LOCK:
                last_ts = _STATS_LAST_FLUSH.get(resolved, 0.0)
            wait_sec = max(0.0, STATS_FLUSH_INTERVAL_SEC - (time.monotonic() - last_ts))
            if wait_sec > 0:
                await asyncio.sleep(wait_sec)
            await asyncio.to_thread(_flush_h2_keepalive_stats_sync, stats_path)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            if _STATS_FLUSH_TASKS.get(resolved) is asyncio.current_task():
                _STATS_FLUSH_TASKS.pop(resolved, None)

    _STATS_FLUSH_TASKS[resolved] = loop.create_task(_deferred_flush())


async def _flush_pending_stats_on_exit(stats_path: Path | None) -> None:
    if stats_path is None:
        return
    resolved = stats_path.resolve()
    task = _STATS_FLUSH_TASKS.pop(resolved, None)
    if task is not None and not task.done():
        try:
            if task.get_loop() is asyncio.get_running_loop():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        except Exception:
            pass
    try:
        await asyncio.to_thread(_flush_h2_keepalive_stats_sync, stats_path)
    except Exception:
        pass






















async def _forward_h2_frames_with_ping(
    client_r: asyncio.StreamReader,
    client_w: asyncio.StreamWriter,
    upstream_r: asyncio.StreamReader,
    upstream_w: asyncio.StreamWriter,
    *,
    ping_interval: float = H2_PING_INTERVAL_SEC,
    stats_path: Path | None = None,
) -> None:
    await _forward_h2_frames_with_ping_impl(
        client_r,
        client_w,
        upstream_r,
        upstream_w,
        ping_interval=ping_interval,
        stats_path=stats_path,
        update_stats_async=_update_h2_keepalive_stats_async,
        schedule_stats_flush=_schedule_h2_keepalive_stats_flush,
        flush_pending_stats_on_exit=_flush_pending_stats_on_exit,
    )


async def _forward_ws_frames_with_ping(
    client_r: asyncio.StreamReader,
    client_w: asyncio.StreamWriter,
    upstream_r: asyncio.StreamReader,
    upstream_w: asyncio.StreamWriter,
    *,
    ping_interval: float = PING_INTERVAL_SEC,
    idle_ping_interval: float = WS_IDLE_PING_INTERVAL_SEC,
    stats_path: Path | None = None,
) -> None:
    await _forward_ws_frames_with_ping_impl(
        client_r,
        client_w,
        upstream_r,
        upstream_w,
        ping_interval=ping_interval,
        idle_ping_interval=idle_ping_interval,
        stats_path=stats_path,
        update_stats_async=_update_h2_keepalive_stats_async,
        schedule_stats_flush=_schedule_h2_keepalive_stats_flush,
        flush_pending_stats_on_exit=_flush_pending_stats_on_exit,
    )


async def _forward_http1_or_ws_with_ping(
    client_r: asyncio.StreamReader,
    client_w: asyncio.StreamWriter,
    upstream_r: asyncio.StreamReader,
    upstream_w: asyncio.StreamWriter,
    *,
    ping_interval: float = PING_INTERVAL_SEC,
    idle_ping_interval: float = WS_IDLE_PING_INTERVAL_SEC,
    stats_path: Path | None = None,
) -> None:
    await _forward_http1_or_ws_with_ping_impl(
        client_r,
        client_w,
        upstream_r,
        upstream_w,
        ping_interval=ping_interval,
        idle_ping_interval=idle_ping_interval,
        stats_path=stats_path,
        pipe_raw=_pipe_raw,
        update_stats_async=_update_h2_keepalive_stats_async,
        schedule_stats_flush=_schedule_h2_keepalive_stats_flush,
        flush_pending_stats_on_exit=_flush_pending_stats_on_exit,
    )


async def _bridge_http1_client_to_h2_upstream(
    client_r: asyncio.StreamReader,
    client_w: asyncio.StreamWriter,
    upstream_r: asyncio.StreamReader,
    upstream_w: asyncio.StreamWriter,
    *,
    target_host: str,
    ping_interval: float = H2_PING_INTERVAL_SEC,
    idle_ping_interval: float = WS_IDLE_PING_INTERVAL_SEC,
    sse_keepalive_interval: float = SSE_DOWNSTREAM_KEEPALIVE_SEC,
    stats_path: Path | None = None,
) -> None:
    await _bridge_http1_client_to_h2_upstream_impl(
        client_r,
        client_w,
        upstream_r,
        upstream_w,
        target_host=target_host,
        ping_interval=ping_interval,
        idle_ping_interval=idle_ping_interval,
        sse_keepalive_interval=sse_keepalive_interval,
        stats_path=stats_path,
        update_stats_async=_update_h2_keepalive_stats_async,
        schedule_stats_flush=_schedule_h2_keepalive_stats_flush,
        flush_pending_stats_on_exit=_flush_pending_stats_on_exit,
    )


def _is_generate_204_target(target: str) -> bool:
    raw = target.strip()
    if not raw:
        return False
    path = urlsplit(raw).path
    return path == "/generate_204" or path.endswith("/generate_204")


async def _serve_local_healthcheck_tunnel(
    client_r: asyncio.StreamReader,
    client_w: asyncio.StreamWriter,
) -> None:
    """本地应答 mihomo `type: http` 出站的 `CONNECT <probe_host>:80` 探活隧道。

    mihomo 对 `type: http` 出站做 url-test / fallback 探活（如 `http://cp.cloudflare.com/generate_204`）时，
    会先发送 `CONNECT cp.cloudflare.com:80 HTTP/1.1`，建隧后再发送 1~2 次 `HEAD /generate_204`
    （开启 `unified-delay` 时会连续发两次以剔除握手 RTT）。
    直接在本地返回 204 而不拨号上游：既彻底杜绝 SSRF，又避免外部节点/DNS 故障导致本地保活网关被误判离线。
    """
    client_w.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
    await client_w.drain()
    for _ in range(_MAX_HEALTHCHECK_TUNNEL_REQUESTS):
        try:
            req_head = await asyncio.wait_for(
                client_r.readuntil(b"\r\n\r\n"),
                timeout=_HEALTHCHECK_TUNNEL_IDLE_TIMEOUT_SEC,
            )
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, ConnectionError, OSError):
            return
        lines = req_head.split(b"\r\n")
        first_line = lines[0].decode("latin1", errors="replace")
        parts = first_line.split()
        if len(parts) < 2 or parts[0].upper() not in ("GET", "HEAD") or not _is_generate_204_target(parts[1]):
            client_w.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await client_w.drain()
            return
        want_close = False
        for hdr_line in lines[1:]:
            if b":" not in hdr_line:
                continue
            hk, hv = hdr_line.split(b":", 1)
            if hk.strip().lower() == b"connection" and b"close" in hv.lower():
                want_close = True
                break
        conn_hdr = b"close" if want_close else b"keep-alive"
        if _LOCAL_HEALTHCHECK_MIN_DELAY_SEC > 0:
            await asyncio.sleep(_LOCAL_HEALTHCHECK_MIN_DELAY_SEC)
        client_w.write(
            b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: "
            + conn_hdr
            + b"\r\n\r\n"
        )
        await client_w.drain()
        if want_close:
            return


def _parse_connect_authority(authority: str) -> tuple[str, int]:
    """解析并校验 HTTP CONNECT authority（支持域名、IPv4 与 `[IPv6]:port`）。"""
    raw = authority.strip()
    if not raw or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ValueError("Invalid CONNECT authority")
    if raw.startswith("["):
        bracket_end = raw.find("]")
        if bracket_end <= 1:
            raise ValueError("Malformed IPv6 CONNECT authority")
        host_part = raw[1:bracket_end]
        rest = raw[bracket_end + 1 :]
        if not rest:
            port_str = ""
        elif rest.startswith(":"):
            port_str = rest[1:]
        else:
            raise ValueError("Malformed IPv6 CONNECT port separator")
        try:
            ip_obj = ipaddress.IPv6Address(host_part)
        except ValueError as exc:
            raise ValueError("Invalid IPv6 address in CONNECT") from exc
        host = str(ip_obj)
    else:
        if ":" in raw:
            host_part, port_str = raw.rsplit(":", 1)
            if ":" in host_part:
                raise ValueError("Unbracketed IPv6 address in CONNECT")
        else:
            host_part, port_str = raw, ""
        host = host_part.strip().lower()
        if not host or any(ch in host for ch in ("/", "\\", "@", "?", "#")):
            raise ValueError("Invalid host in CONNECT")
        try:
            encoded_host = host.encode("idna")
        except UnicodeError as exc:
            raise ValueError("Invalid IDNA host in CONNECT") from exc
        if not encoded_host or len(encoded_host) > 255:
            raise ValueError("CONNECT host exceeds 255 bytes")

    if not port_str:
        port = 443
    else:
        if not port_str.isascii() or not port_str.isdigit():
            raise ValueError("Invalid port in CONNECT")
        port = int(port_str)
    if not (1 <= port <= 65535):
        raise ValueError("CONNECT port out of range 1..65535")
    return host, port


async def _connect_upstream_socks5(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    target_host: str,
    target_port: int,
) -> bool:
    """通过 SOCKS5 协议向上游 mihomo mixed-port 发起建连（以区分于客户端 HTTP CONNECT / TUN 入站）。"""
    if not (1 <= target_port <= 65535):
        return False
    writer.write(b"\x05\x01\x00")
    await writer.drain()
    auth_resp = await asyncio.wait_for(reader.readexactly(2), timeout=10.0)
    if auth_resp != b"\x05\x00":
        return False
    addr_part: bytes
    try:
        ip_obj = ipaddress.ip_address(target_host)
    except ValueError:
        try:
            host_bytes = target_host.encode("idna")
        except UnicodeError:
            return False
        if not host_bytes or len(host_bytes) > 255:
            return False
        addr_part = b"\x03" + bytes([len(host_bytes)]) + host_bytes
    else:
        if isinstance(ip_obj, ipaddress.IPv4Address):
            addr_part = b"\x01" + ip_obj.packed
        else:
            addr_part = b"\x04" + ip_obj.packed
    req = b"\x05\x01\x00" + addr_part + target_port.to_bytes(2, "big")
    writer.write(req)
    await writer.drain()
    hdr = await asyncio.wait_for(reader.readexactly(4), timeout=15.0)
    if hdr[1] != 0x00:
        return False
    atyp = hdr[3]
    if atyp == 0x01:
        await asyncio.wait_for(reader.readexactly(6), timeout=5.0)
    elif atyp == 0x03:
        dlen = (await asyncio.wait_for(reader.readexactly(1), timeout=5.0))[0]
        await asyncio.wait_for(reader.readexactly(dlen + 2), timeout=5.0)
    elif atyp == 0x04:
        await asyncio.wait_for(reader.readexactly(18), timeout=5.0)
    else:
        return False
    return True


class H2KeepaliveProxy:
    def __init__(
        self,
        tls_dir: Path,
        *,
        listen_host: str = DEFAULT_KEEPALIVE_HOST,
        listen_port: int = DEFAULT_KEEPALIVE_PORT,
        upstream_host: str = DEFAULT_UPSTREAM_PROXY_HOST,
        upstream_port: int = DEFAULT_UPSTREAM_PROXY_PORT,
        upstream_protocol: str = "socks5",
        ping_interval: float | None = None,
        h2_ping_interval: float | None = None,
        idle_ping_interval: float = WS_IDLE_PING_INTERVAL_SEC,
        sse_keepalive_interval: float = SSE_DOWNSTREAM_KEEPALIVE_SEC,
        install_system_trust: bool = True,
        allow_user_prompt: bool = False,
        require_system_trust: bool = False,
        stats_path: Path | None = None,
    ) -> None:
        self.tls_dir = tls_dir
        self.listen_host = listen_host
        self.listen_port = listen_port
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        self.upstream_protocol = upstream_protocol
        self.ping_interval = PING_INTERVAL_SEC if ping_interval is None else ping_interval
        self.h2_ping_interval = (
            h2_ping_interval
            if h2_ping_interval is not None
            else (H2_PING_INTERVAL_SEC if ping_interval is None else ping_interval)
        )
        self.idle_ping_interval = idle_ping_interval
        self.sse_keepalive_interval = sse_keepalive_interval
        self.require_system_trust = require_system_trust
        self.stats_path = stats_path
        ca_crt, leaf_crt, leaf_key, trust_mtime = ensure_local_ca_and_leaf_cert(
            tls_dir,
            install_system_trust=install_system_trust,
            allow_user_prompt=allow_user_prompt,
        )
        self.ca_cert_path = ca_crt
        self.trust_installed_mtime = trust_mtime
        self._ca_trusted_cached = is_local_ca_trusted(ca_crt)
        self._ca_trust_checked_at = time.monotonic()
        self._passthrough_until: dict[str, float] = {}
        self._active_tasks: set[asyncio.Task[object]] = set()
        self._leaf_crt_path = leaf_crt
        self._leaf_key_path = leaf_key
        try:
            self._leaf_mtime_ns = leaf_crt.stat().st_mtime_ns
        except OSError:
            self._leaf_mtime_ns = -1
        self._leaf_checked_at = time.monotonic()
        self.server_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.server_ssl.load_cert_chain(certfile=str(leaf_crt), keyfile=str(leaf_key))
        self.server_ssl.set_alpn_protocols(["h2", "http/1.1"])
        self.client_ssl = _upstream_client_context(["h2", "http/1.1"])
        self.client_ssl_h1 = _upstream_client_context(["http/1.1"])

    def _maybe_reload_leaf_cert(self) -> None:
        now = time.monotonic()
        if (now - self._leaf_checked_at) < 15.0:
            return
        self._leaf_checked_at = now
        try:
            cur_mtime = self._leaf_crt_path.stat().st_mtime_ns
        except OSError:
            return
        if cur_mtime == self._leaf_mtime_ns:
            return
        try:
            new_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            new_ctx.load_cert_chain(certfile=str(self._leaf_crt_path), keyfile=str(self._leaf_key_path))
            new_ctx.set_alpn_protocols(["h2", "http/1.1"])
        except (OSError, ssl.SSLError):
            return
        self.server_ssl = new_ctx
        self._leaf_mtime_ns = cur_mtime

    def is_ca_trusted(self) -> bool:
        if self._ca_trusted_cached:
            return True
        now = time.monotonic()
        if (now - self._ca_trust_checked_at) >= 15.0:
            self._ca_trust_checked_at = now
            self._ca_trusted_cached = is_local_ca_trusted(self.ca_cert_path)
            if self._ca_trusted_cached:
                self.trust_installed_mtime = time.time()
        return self._ca_trusted_cached

    async def handle_client(
        self,
        client_r: asyncio.StreamReader,
        client_w: asyncio.StreamWriter,
    ) -> None:
        cur_task = asyncio.current_task()
        if len(self._active_tasks) >= MAX_CONCURRENT_SESSIONS:
            try:
                client_w.write(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n")
                await client_w.drain()
            except Exception:
                pass
            try:
                client_w.close()
            except Exception:
                pass
            return
        if cur_task is not None:
            self._active_tasks.add(cur_task)
        upstream_w: asyncio.StreamWriter | None = None
        counted_active_tls = False
        counted_active_pass = False
        try:
            req_head = await asyncio.wait_for(client_r.readuntil(b"\r\n\r\n"), timeout=10.0)
            first_line = req_head.split(b"\r\n", 1)[0].decode("latin1", errors="replace")
            parts = first_line.split()
            if len(parts) >= 2 and parts[0].upper() in ("GET", "HEAD") and _is_generate_204_target(parts[1]):
                if _LOCAL_HEALTHCHECK_MIN_DELAY_SEC > 0:
                    await asyncio.sleep(_LOCAL_HEALTHCHECK_MIN_DELAY_SEC)
                client_w.write(b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\n\r\n")
                await client_w.drain()
                return
            if len(parts) < 2 or parts[0].upper() != "CONNECT":
                client_w.write(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
                await client_w.drain()
                return
            try:
                target_host, target_port = _parse_connect_authority(parts[1])
            except ValueError:
                client_w.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
                await client_w.drain()
                return

            # mihomo 对 type: http 出站执行 http://.../generate_204 探活时会先发 CONNECT <probe_host>:80，
            # 本地直接终止并应答 204（绝不拨号上游，零 SSRF 且与外部节点/DNS 解耦）
            if target_host in HEALTHCHECK_PROBE_HOSTS and target_port == 80:
                await _serve_local_healthcheck_tunnel(client_r, client_w)
                return

            # 仅允许白名单 AI 主机的 443 端口通过本地保活网关，拒绝充当无认证通用代理 / SSRF 中继
            if target_host not in KEEPALIVE_HOSTS or target_port != 443:
                client_w.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                await client_w.drain()
                return

            now_mono = time.monotonic()
            host_cooldown = self._passthrough_until.get(target_host, 0.0) > now_mono
            ca_blocked = self.require_system_trust and not (
                self._ca_trusted_cached or await asyncio.to_thread(self.is_ca_trusted)
            )
            passthrough = ca_blocked or host_cooldown
            if not passthrough and target_host in (CLOUDCODE_HOST, "aicode.googleapis.com"):
                passthrough = await asyncio.to_thread(
                    client_prefers_passthrough,
                    self.trust_installed_mtime,
                    self.upstream_port,
                )

            upstream_r, up_w = await asyncio.wait_for(
                asyncio.open_connection(self.upstream_host, self.upstream_port),
                timeout=10.0,
            )
            upstream_w = up_w
            if self.upstream_protocol == "socks5":
                ok = await _connect_upstream_socks5(upstream_r, up_w, target_host, target_port)
                if not ok:
                    client_w.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                    await client_w.drain()
                    return
            else:
                formatted_host = f"[{target_host}]" if ":" in target_host else target_host
                connect_req = (
                    f"CONNECT {formatted_host}:{target_port} HTTP/1.1\r\n"
                    f"Host: {formatted_host}:{target_port}\r\n\r\n"
                ).encode("ascii")
                up_w.write(connect_req)
                await up_w.drain()
                up_resp = await asyncio.wait_for(upstream_r.readuntil(b"\r\n\r\n"), timeout=15.0)
                if b" 200 " not in up_resp.split(b"\r\n", 1)[0]:
                    client_w.write(up_resp)
                    await client_w.drain()
                    return

            client_w.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await client_w.drain()

            if passthrough:
                if target_host in KEEPALIVE_HOSTS:
                    counted_active_pass = True
                    await _update_h2_keepalive_stats_async(
                        self.stats_path,
                        deltas={"passthrough_sessions": 1, "active_passthrough": 1},
                    )
                await asyncio.gather(
                    _pipe_raw(client_r, up_w),
                    _pipe_raw(upstream_r, client_w),
                )
                return

            self._maybe_reload_leaf_cert()
            try:
                await asyncio.wait_for(
                    client_w.start_tls(self.server_ssl),
                    timeout=TLS_HANDSHAKE_TIMEOUT_SEC,
                )
            except ssl.SSLError as exc:
                # 若客户端（如未信任本机 CA 的独立运行态/Node/Electron）拒绝本地叶子证书，
                # 短期降级该主机为透明 TCP 直通，确保客户端重试立即成功而非锁死。
                err_text = str(exc).lower()
                if target_host in KEEPALIVE_HOSTS and any(
                    tok in err_text for tok in ("unknown ca", "unknown_ca", "certificate unknown", "bad certificate")
                ):
                    self._passthrough_until[target_host] = time.monotonic() + 300.0
                return

            cli_ssl_obj = client_w.get_extra_info("ssl_object")
            cli_alpn = cli_ssl_obj.selected_alpn_protocol() if cli_ssl_obj else None
            want_h2 = cli_alpn == "h2" or (target_host in H1_TO_H2_HOSTS and _has_hyper_h2())
            up_ssl_ctx = self.client_ssl if want_h2 else self.client_ssl_h1

            await asyncio.wait_for(
                up_w.start_tls(up_ssl_ctx, server_hostname=target_host),
                timeout=TLS_HANDSHAKE_TIMEOUT_SEC,
            )

            counted_active_tls = True
            await _update_h2_keepalive_stats_async(self.stats_path, deltas={"active_sessions": 1})

            ssl_obj = up_w.get_extra_info("ssl_object")
            alpn = ssl_obj.selected_alpn_protocol() if ssl_obj else None
            if cli_alpn == "h2" and alpn == "h2":
                await _forward_h2_frames_with_ping(
                    client_r,
                    client_w,
                    upstream_r,
                    up_w,
                    ping_interval=self.h2_ping_interval,
                    stats_path=self.stats_path,
                )
            elif cli_alpn == "h2" and alpn != "h2":
                # 客户端已协商 H2 但上游回落 HTTP/1.1：绝不能把 H2 二进制帧送进 HTTP/1.1 转发器；
                # 发送 RFC 9113 GOAWAY(HTTP_1_1_REQUIRED) 提示客户端降级重试。
                try:
                    client_w.write(_H2_GOAWAY_HTTP_1_1_REQUIRED)
                    await client_w.drain()
                except Exception:
                    pass
                return
            elif cli_alpn != "h2" and alpn == "h2" and target_host in H1_TO_H2_HOSTS:
                await _bridge_http1_client_to_h2_upstream(
                    client_r,
                    client_w,
                    upstream_r,
                    up_w,
                    target_host=target_host,
                    ping_interval=self.h2_ping_interval,
                    idle_ping_interval=self.idle_ping_interval,
                    sse_keepalive_interval=self.sse_keepalive_interval,
                    stats_path=self.stats_path,
                )
            else:
                await _forward_http1_or_ws_with_ping(
                    client_r,
                    client_w,
                    upstream_r,
                    up_w,
                    ping_interval=self.ping_interval,
                    idle_ping_interval=self.idle_ping_interval,
                    stats_path=self.stats_path,
                )
        except Exception:
            pass
        finally:
            dec_deltas: dict[str, int] = {}
            if counted_active_tls:
                dec_deltas["active_sessions"] = -1
            if counted_active_pass:
                dec_deltas["active_passthrough"] = -1
            if dec_deltas and self.stats_path is not None:
                _queue_h2_keepalive_stats(self.stats_path, deltas=dec_deltas)
                try:
                    await asyncio.to_thread(_flush_h2_keepalive_stats_sync, self.stats_path)
                except Exception:
                    pass
            for w in (client_w, upstream_w):
                if w is not None:
                    try:
                        w.close()
                    except Exception:
                        pass
            for w in (client_w, upstream_w):
                if w is not None:
                    try:
                        await asyncio.wait_for(w.wait_closed(), timeout=1.0)
                    except Exception:
                        pass
            if cur_task is not None:
                self._active_tasks.discard(cur_task)


async def run_h2_keepalive_server(
    tls_dir: Path,
    *,
    listen_host: str = DEFAULT_KEEPALIVE_HOST,
    listen_port: int = DEFAULT_KEEPALIVE_PORT,
    upstream_host: str = DEFAULT_UPSTREAM_PROXY_HOST,
    upstream_port: int = DEFAULT_UPSTREAM_PROXY_PORT,
    ping_interval: float | None = None,
    h2_ping_interval: float | None = None,
    idle_ping_interval: float = WS_IDLE_PING_INTERVAL_SEC,
    sse_keepalive_interval: float = SSE_DOWNSTREAM_KEEPALIVE_SEC,
    pid_path: Path | None = None,
    install_system_trust: bool = True,
    allow_user_prompt: bool = False,
    require_system_trust: bool = True,
    stop_event: threading.Event | None = None,
) -> None:
    stats_path = h2_keepalive_stats_file(pid_path.parent) if pid_path is not None else None
    proxy = H2KeepaliveProxy(
        tls_dir,
        listen_host=listen_host,
        listen_port=listen_port,
        upstream_host=upstream_host,
        upstream_port=upstream_port,
        ping_interval=ping_interval,
        h2_ping_interval=h2_ping_interval,
        idle_ping_interval=idle_ping_interval,
        sse_keepalive_interval=sse_keepalive_interval,
        install_system_trust=install_system_trust,
        allow_user_prompt=allow_user_prompt,
        require_system_trust=require_system_trust,
        stats_path=stats_path,
    )
    server = await asyncio.start_server(proxy.handle_client, listen_host, listen_port, limit=262144)
    my_pid = str(os.getpid())
    if pid_path is not None:
        try:
            _atomic_write_text(pid_path, f"{my_pid}\n", mode=0o600)
            await _update_h2_keepalive_stats_async(
                stats_path,
                overrides={"active_sessions": 0, "active_passthrough": 0},
            )
        except OSError:
            pass
    try:
        async with server:
            if stop_event is None:
                await server.serve_forever()
            else:
                serve_task = asyncio.create_task(server.serve_forever())
                try:
                    while not stop_event.is_set() and not serve_task.done():
                        await asyncio.sleep(0.2)
                finally:
                    server.close()
                    serve_task.cancel()
                    await asyncio.gather(serve_task, return_exceptions=True)
    finally:
        active = list(proxy._active_tasks)
        for task in active:
            task.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)
        await _flush_pending_stats_on_exit(stats_path)
        if pid_path is not None:
            try:
                if pid_path.exists() and pid_path.read_text(encoding="utf-8").strip() == my_pid:
                    pid_path.unlink(missing_ok=True)
            except OSError:
                pass


def h2_keepalive_pid_file(state_dir: Path) -> Path:
    return state_dir / "h2-keepalive.pid"


def is_h2_keepalive_running(
    state_dir: Path,
    *,
    host: str = DEFAULT_KEEPALIVE_HOST,
    port: int = DEFAULT_KEEPALIVE_PORT,
) -> bool:
    import socket

    pid_path = h2_keepalive_pid_file(state_dir)
    if not pid_path.exists():
        return False
    try:
        pid = int(pid_path.read_text(encoding="utf-8").strip())
        if not _is_pid_alive(pid):
            return False
    except (OSError, ValueError):
        return False
    try:
        with socket.create_connection((host, port), timeout=0.25):
            return True
    except OSError:
        return False


def ensure_h2_keepalive_daemon(
    data_dir: Path,
    state_dir: Path,
    *,
    listen_port: int = DEFAULT_KEEPALIVE_PORT,
    upstream_port: int = DEFAULT_UPSTREAM_PROXY_PORT,
) -> bool:
    """确保本地 H2/WebSocket PING 保活网关守护进程已在后台监听。"""
    try:
        listen_port_int = int(listen_port)
        upstream_port_int = int(upstream_port)
    except (TypeError, ValueError):
        return False
    if not (1 <= listen_port_int <= 65535) or not (1 <= upstream_port_int <= 65535):
        return False

    state_dir.mkdir(parents=True, exist_ok=True)
    log_path = state_dir / "h2-keepalive.log"
    pid_path = h2_keepalive_pid_file(state_dir)
    start_lock = state_dir / "h2-keepalive-start.lock"
    tls_dir = data_dir / "tls"

    exe_path = Path(sys.executable)
    if sys.platform == "win32":
        daemon_candidate = exe_path.parent / "cproxy-daemon.exe"
        if daemon_candidate.is_file():
            exe_path = daemon_candidate

    code = (
        "import asyncio; from pathlib import Path; "
        "from cproxy.services.h2_keepalive import run_h2_keepalive_server; "
        f"asyncio.run(run_h2_keepalive_server(Path({str(tls_dir)!r}), "
        f"listen_port={listen_port_int}, upstream_port={upstream_port_int}, "
        f"pid_path=Path({str(pid_path)!r})))"
    )

    def _rotate_log_if_large(path: Path, max_bytes: int = 5 * 1024 * 1024) -> None:
        try:
            if path.is_file() and path.stat().st_size > max_bytes:
                rotated = path.with_suffix(".log.1")
                try:
                    os.replace(path, rotated)
                except OSError:
                    path.write_text("", encoding="utf-8")
        except OSError:
            pass

    def _open_private_log(path: Path):
        if sys.platform != "win32":
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            return os.fdopen(fd, "a", encoding="utf-8")
        return path.open("a", encoding="utf-8")

    try:
        with _config_advisory_file_lock(start_lock, timeout=15.0):
            if is_h2_keepalive_running(state_dir, port=listen_port_int):
                return True
            _rotate_log_if_large(log_path)
            with _open_private_log(log_path) as log_handle:
                if sys.platform == "win32":
                    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
                        subprocess, "DETACHED_PROCESS", 0
                    )
                    subprocess.Popen(
                        [str(exe_path), "-c", code],
                        stdin=subprocess.DEVNULL,
                        stdout=log_handle,
                        stderr=log_handle,
                        creationflags=creationflags,
                    )
                else:
                    subprocess.Popen(
                        [str(exe_path), "-c", code],
                        stdin=subprocess.DEVNULL,
                        stdout=log_handle,
                        stderr=log_handle,
                        start_new_session=True,
                    )
            for _ in range(25):
                time.sleep(0.1)
                if is_h2_keepalive_running(state_dir, port=listen_port_int):
                    return True
    except Exception:
        return False
    return False
