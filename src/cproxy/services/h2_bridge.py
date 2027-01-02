"""HTTP/2 帧级保活转发与 HTTP/1.1 → HTTP/2 协议桥接模块。"""

from __future__ import annotations

import asyncio
import http
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .h2_ws import WS_IDLE_PING_INTERVAL_SEC

H2_PREFACE = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"
H2_MAX_FRAME_PAYLOAD_BYTES = 1024 * 1024
_MAX_H1_TRAILER_BYTES = 65536
H2_PING_INTERVAL_SEC = 25.0
H2_MAX_PINGS_WITHOUT_DATA = 18
H2_MAX_IDLE_PINGS = 4
H2_IDLE_SESSION_TIMEOUT_SEC = 300.0
_H2_GOAWAY_HTTP_1_1_REQUIRED = b"\x00\x00\x08\x07\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x0d"
SSE_DOWNSTREAM_KEEPALIVE_SEC = 45.0

_H1_HOP_BY_HOP_HEADERS = frozenset(
    {
        b"connection",
        b"keep-alive",
        b"proxy-connection",
        b"transfer-encoding",
        b"upgrade",
        b"http2-settings",
        b"proxy-authenticate",
        b"proxy-authorization",
    }
)

async def _forward_h2_frames_with_ping(
    client_r: asyncio.StreamReader,
    client_w: asyncio.StreamWriter,
    upstream_r: asyncio.StreamReader,
    upstream_w: asyncio.StreamWriter,
    *,
    ping_interval: float = H2_PING_INTERVAL_SEC,
    stats_path: Path | None = None,
    update_stats_async: Any = None,
    schedule_stats_flush: Any = None,
    flush_pending_stats_on_exit: Any = None,
) -> None:
    """在 HTTP/2 帧边界上透明转发双向流量，并在存在未完结流 (active_streams > 0) 且静默达到阈值时
    自动向远端发送 17 字节 HTTP/2 PING 帧（遵守单次无数据 PING 上限以避免触发 Google GFE `too_many_pings`），
    彻底阻断上游 VLESS/anytls 80s connIdle 断流。
    """
    preface = await client_r.readexactly(len(H2_PREFACE))
    if preface != H2_PREFACE:
        raise ValueError("Invalid HTTP/2 client preface")
    upstream_w.write(preface)
    await upstream_w.drain()
    if update_stats_async is not None:
        await update_stats_async(stats_path, deltas={"h2_sessions": 1})

    upstream_lock = asyncio.Lock()
    client_lock = asyncio.Lock()
    idle_close_evt = asyncio.Event()
    active_streams: set[int] = set()
    server_closed_streams: set[int] = set()
    state: dict[str, float | int | bool] = {
        "last_io": time.monotonic(),
        "closed": False,
        "goaway": False,
        "pings_without_data": 0,
    }

    async def c2u() -> None:
        try:
            while True:
                if not active_streams:
                    hdr = await asyncio.wait_for(client_r.readexactly(9), timeout=H2_IDLE_SESSION_TIMEOUT_SEC)
                else:
                    hdr = await client_r.readexactly(9)
                length = int.from_bytes(hdr[0:3], "big")
                if length > H2_MAX_FRAME_PAYLOAD_BYTES:
                    raise ValueError(f"HTTP/2 client frame payload {length} exceeds limit")
                ftype = hdr[3]
                stream_id = int.from_bytes(hdr[5:9], "big") & 0x7FFFFFFF
                payload = await client_r.readexactly(length) if length else b""
                if stream_id > 0:
                    if ftype in (0x00, 0x01):  # DATA / HEADERS
                        state["pings_without_data"] = 0
                    if ftype == 0x01 and stream_id not in server_closed_streams:  # HEADERS
                        active_streams.add(stream_id)
                    elif ftype == 0x03:  # RST_STREAM
                        active_streams.discard(stream_id)
                        if len(server_closed_streams) > 4096:
                            server_closed_streams.clear()
                        server_closed_streams.add(stream_id)
                elif ftype == 0x07:  # GOAWAY
                    state["goaway"] = True
                async with upstream_lock:
                    upstream_w.write(hdr + payload)
                    await upstream_w.drain()
                state["last_io"] = time.monotonic()
        finally:
            state["closed"] = True

    async def u2c() -> None:
        try:
            while True:
                hdr = await upstream_r.readexactly(9)
                length = int.from_bytes(hdr[0:3], "big")
                if length > H2_MAX_FRAME_PAYLOAD_BYTES:
                    raise ValueError(f"HTTP/2 upstream frame payload {length} exceeds limit")
                ftype = hdr[3]
                flags = hdr[4]
                stream_id = int.from_bytes(hdr[5:9], "big") & 0x7FFFFFFF
                payload = await upstream_r.readexactly(length) if length else b""
                if stream_id > 0:
                    if ftype in (0x00, 0x01):  # DATA / HEADERS
                        state["pings_without_data"] = 0
                    if (ftype in (0x00, 0x01) and (flags & 0x01)) or ftype == 0x03:  # END_STREAM / RST_STREAM
                        active_streams.discard(stream_id)
                        if len(server_closed_streams) > 4096:
                            server_closed_streams.clear()
                        server_closed_streams.add(stream_id)
                elif ftype == 0x07:  # GOAWAY
                    state["goaway"] = True
                elif ftype == 0x06 and (flags & 0x01) and payload.startswith(b"cproxy"):
                    state["last_io"] = time.monotonic()
                    continue
                async with client_lock:
                    client_w.write(hdr + payload)
                    await client_w.drain()
                state["last_io"] = time.monotonic()
        finally:
            state["closed"] = True

    async def pinger() -> None:
        seq = 0
        tick = min(1.0, max(0.02, ping_interval / 4.0))
        try:
            while not state["closed"] and not state["goaway"]:
                await asyncio.sleep(tick)
                if state["closed"] or state["goaway"]:
                    continue
                idle_elapsed = time.monotonic() - float(state["last_io"])
                if not active_streams:
                    if idle_elapsed >= H2_IDLE_SESSION_TIMEOUT_SEC:
                        state["closed"] = True
                        idle_close_evt.set()
                        break
                    continue
                if int(state["pings_without_data"]) >= H2_MAX_PINGS_WITHOUT_DATA:
                    if idle_elapsed >= H2_IDLE_SESSION_TIMEOUT_SEC:
                        state["closed"] = True
                        idle_close_evt.set()
                        break
                    continue
                if idle_elapsed >= ping_interval:
                    sent_ping = False
                    async with upstream_lock:
                        if (
                            not state["closed"]
                            and not state["goaway"]
                            and active_streams
                            and int(state["pings_without_data"]) < H2_MAX_PINGS_WITHOUT_DATA
                            and (time.monotonic() - float(state["last_io"])) >= ping_interval
                        ):
                            seq = (seq + 1) % 100
                            ping_frame = b"\x00\x00\x08\x06\x00\x00\x00\x00\x00" + f"cproxy{seq:02d}".encode()
                            upstream_w.write(ping_frame)
                            await upstream_w.drain()
                            state["last_io"] = time.monotonic()
                            state["pings_without_data"] = int(state["pings_without_data"]) + 1
                            sent_ping = True
                    if sent_ping:
                        if schedule_stats_flush is not None:
                            schedule_stats_flush(stats_path, deltas={"pings_sent": 1})
        except Exception:
            pass

    c2u_task = asyncio.create_task(c2u())
    u2c_task = asyncio.create_task(u2c())
    pinger_task = asyncio.create_task(pinger())
    idle_task = asyncio.create_task(idle_close_evt.wait())
    all_tasks = (c2u_task, u2c_task, pinger_task, idle_task)
    try:
        done, _pending = await asyncio.wait(
            (c2u_task, u2c_task, idle_task),
            return_when=asyncio.FIRST_COMPLETED,
        )
        for t in done:
            if not t.cancelled():
                t.exception()
    finally:
        state["closed"] = True
        for t in all_tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*all_tasks, return_exceptions=True)
        if flush_pending_stats_on_exit is not None:
            await flush_pending_stats_on_exit(stats_path)

def _has_hyper_h2() -> bool:
    try:
        import h2.connection  # noqa: F401

        return True
    except Exception:
        return False

def _http_status_phrase(status_bytes: bytes) -> bytes:
    try:
        return http.HTTPStatus(int(status_bytes)).phrase.encode("ascii")
    except Exception:
        return b"OK"

async def _read_http1_header_block(reader: asyncio.StreamReader, *, max_bytes: int = 262144) -> bytes:
    """逐行读取单个 HTTP/1.1 请求头块直至空行 `\\r\\n`，避免预读污染后续请求体字节。"""
    lines: list[bytes] = []
    total = 0
    while True:
        line = await reader.readline()
        if not line:
            if not lines:
                return b""
            raise EOFError("Unexpected EOF while reading HTTP/1.1 request headers")
        if not lines and line in (b"\r\n", b"\n"):
            # RFC 9112 §2.2: keep-alive 请求前可能携带多余空行，安全跳过
            continue
        total += len(line)
        if total > max_bytes:
            raise ValueError("HTTP/1.1 request headers exceed size limit")
        if line in (b"\r\n", b"\n"):
            break
        lines.append(line.rstrip(b"\r\n"))
    return b"\r\n".join(lines) + b"\r\n\r\n"

@dataclass
class _H1H2StreamContext:
    stream_id: int
    method: bytes
    client_close: bool
    req_body_complete: bool
    done_fut: asyncio.Future[bool]
    headers_sent: bool = False
    bodyless: bool = False
    use_chunked: bool = False
    is_sse: bool = False
    chunk_terminated: bool = False
    expected_length: int | None = None
    bytes_sent: int = 0
    tail_bytes: bytes = b""
    last_client_io: float = 0.0
    trailers: list[tuple[bytes, bytes]] = field(default_factory=list)
    trailer_bytes: int = 0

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
    update_stats_async: Any = None,
    schedule_stats_flush: Any = None,
    flush_pending_stats_on_exit: Any = None,
) -> None:
    """将本地客户端的 HTTP/1.1 (如 Go `net/http` over `HTTPS_PROXY` CONNECT) 自动升级桥接至上游 HTTP/2 连接，
    支持多 MB 请求体流控分片上传、SSE `text/event-stream` 零缓冲 chunked 回传、长连接顺序复用，
    并在模型长思考静默期按 `ping_interval` (默认 25s，单次静默上限 18 次以规避 GFE `too_many_pings`) /
    轮次空闲期按 `idle_ping_interval` (35s) 注入 HTTP/2 PING 帧，在收到 `PING ACK` 且 SSE 处于事件边界时
    按 `sse_keepalive_interval` (45s) 向下游刷新空事件心跳以防超长思考客户端读超时。
    """
    from h2.config import H2Configuration
    from h2.connection import ConnectionState, H2Connection
    from h2.errors import ErrorCodes
    from h2.events import (
        ConnectionTerminated,
        DataReceived,
        InformationalResponseReceived,
        PingAckReceived,
        RemoteSettingsChanged,
        ResponseReceived,
        StreamEnded,
        StreamReset,
        TrailersReceived,
        WindowUpdated,
    )
    from h2.settings import SettingCodes

    class _GracefulClientH2Connection(H2Connection):
        def _receive_goaway_frame(self, frame):  # type: ignore[no-untyped-def]
            has_inflight = int(frame.error_code) == 0 and any(
                sid <= int(frame.last_stream_id) and not getattr(stream_obj, "closed", False)
                for sid, stream_obj in self.streams.items()
            )
            if not has_inflight or self.state_machine.state == ConnectionState.CLOSED:
                return super()._receive_goaway_frame(frame)
            ev = ConnectionTerminated()
            ev.error_code = ErrorCodes.NO_ERROR
            ev.last_stream_id = frame.last_stream_id
            ev.additional_data = frame.additional_data or None
            return [], [ev]

    loop = asyncio.get_running_loop()
    conn = _GracefulClientH2Connection(
        config=H2Configuration(
            client_side=True,
            header_encoding=None,
            validate_inbound_headers=False,
        )
    )
    conn.initiate_connection()
    conn.update_settings({SettingCodes.INITIAL_WINDOW_SIZE: 4 * 1024 * 1024})
    conn.increment_flow_control_window(16 * 1024 * 1024)
    init_bytes = conn.data_to_send()
    if init_bytes:
        upstream_w.write(init_bytes)
        await upstream_w.drain()
    if update_stats_async is not None:
        await update_stats_async(stats_path, deltas={"h2_sessions": 1})

    h2_lock = asyncio.Lock()
    upstream_write_lock = asyncio.Lock()
    client_lock = asyncio.Lock()
    flow_event = asyncio.Event()
    flow_event.set()
    active_streams: dict[int, _H1H2StreamContext] = {}
    state: dict[str, float | int | bool] = {
        "last_io": time.monotonic(),
        "closed": False,
        "goaway": False,
        "pings_without_data": 0,
    }

    def _safe_h1_header_pair(hk: bytes, hv: bytes) -> bool:
        return (
            bool(hk)
            and b"\r" not in hk
            and b"\n" not in hk
            and b":" not in hk
            and b"\r" not in hv
            and b"\n" not in hv
        )

    async def _drain_upstream_unlocked() -> None:
        # write() 在 h2_lock 内同步入队以保证 H2 帧顺序，drain() 串行化在独立锁内避免 Python 3.11 多 waiter AssertionError。
        async with upstream_write_lock:
            await upstream_w.drain()

    async def _send_h2_body_chunk(st: _H1H2StreamContext, buf: bytes, *, end_stream: bool) -> None:
        mv = memoryview(buf)
        offset = 0
        total = len(mv)
        while offset < total:
            if state["closed"] or st.done_fut.done():
                raise ConnectionError("H2 stream closed while uploading request body")
            sent_now = False
            need_drain = False
            async with h2_lock:
                if state["closed"] or st.done_fut.done():
                    raise ConnectionError("H2 stream closed while uploading request body")
                win = conn.local_flow_control_window(st.stream_id)
                if win > 0:
                    take = min(total - offset, win, conn.max_outbound_frame_size)
                    piece = bytes(mv[offset : offset + take])
                    offset += take
                    is_last = end_stream and (offset == total)
                    conn.send_data(st.stream_id, piece, end_stream=is_last)
                    out = conn.data_to_send()
                    if out:
                        upstream_w.write(out)
                        need_drain = True
                    state["last_io"] = time.monotonic()
                    state["pings_without_data"] = 0
                    sent_now = True
                else:
                    flow_event.clear()
            # 在释放 h2_lock 后执行 drain，避免背压期间阻塞 u2c() 处理上游 WindowUpdated/GOAWAY
            if need_drain:
                await _drain_upstream_unlocked()
            if not sent_now:
                await flow_event.wait()

        if total == 0 and end_stream:
            need_drain = False
            async with h2_lock:
                if not state["closed"] and not st.done_fut.done():
                    conn.end_stream(st.stream_id)
                    out = conn.data_to_send()
                    if out:
                        upstream_w.write(out)
                        need_drain = True
                    state["last_io"] = time.monotonic()
                    state["pings_without_data"] = 0
            if need_drain:
                await _drain_upstream_unlocked()

    async def c2u() -> None:
        try:
            while not state["closed"] and not state["goaway"]:
                hdr_block = await asyncio.wait_for(
                    _read_http1_header_block(client_r),
                    timeout=H2_IDLE_SESSION_TIMEOUT_SEC,
                )
                if not hdr_block:
                    break
                raw_lines = hdr_block.rstrip(b"\r\n").split(b"\r\n")
                req_line_parts = raw_lines[0].split(None, 2)
                if len(req_line_parts) < 3:
                    break
                method, req_target, http_ver = req_line_parts[0].upper(), req_line_parts[1], req_line_parts[2].upper()

                parsed_headers: list[tuple[bytes, bytes]] = []
                for line in raw_lines[1:]:
                    if not line:
                        continue
                    if line[0] in (0x20, 0x09) and parsed_headers:
                        prev_k, prev_v = parsed_headers[-1]
                        parsed_headers[-1] = (prev_k, prev_v + b" " + line.strip())
                        continue
                    if line.lstrip().startswith(b":"):
                        raise ValueError("Pseudo-header forbidden in HTTP/1.1 request")
                    if b":" not in line:
                        continue
                    k_raw, v_raw = line.split(b":", 1)
                    k_lc = k_raw.strip().lower()
                    if k_lc.startswith(b":"):
                        raise ValueError("Pseudo-header forbidden in HTTP/1.1 request")
                    if k_lc:
                        parsed_headers.append((k_lc, v_raw.strip()))

                conn_tokens: set[bytes] = set()
                host_hdr: bytes | None = None
                req_chunked = False
                req_content_length: int | None = None
                for k_lc, v_val in parsed_headers:
                    if k_lc == b"host" and host_hdr is None:
                        host_hdr = v_val
                    elif k_lc in (b"connection", b"proxy-connection"):
                        for tok in v_val.split(b","):
                            t_lc = tok.strip().lower()
                            if t_lc:
                                conn_tokens.add(t_lc)
                    elif k_lc == b"transfer-encoding":
                        if b"chunked" in v_val.lower():
                            req_chunked = True
                    elif k_lc == b"content-length":
                        cl_parts = [p.strip() for p in v_val.split(b",")]
                        if not cl_parts or any(not p or not p.isdigit() for p in cl_parts):
                            raise ValueError("Invalid Content-Length header")
                        for p in cl_parts:
                            parsed_cl = int(p)
                            if req_content_length is not None and req_content_length != parsed_cl:
                                raise ValueError("Conflicting duplicate Content-Length headers")
                            req_content_length = parsed_cl

                if req_chunked:
                    req_content_length = None

                client_close = (b"close" in conn_tokens) or (
                    http_ver == b"HTTP/1.0" and b"keep-alive" not in conn_tokens
                )
                extra_hop = conn_tokens - {b"te"}

                scheme = b"https"
                authority = host_hdr or target_host.encode("idna")
                if req_target.startswith((b"https://", b"http://")):
                    sp = urlsplit(req_target.decode("latin1"))
                    if sp.scheme:
                        scheme = sp.scheme.lower().encode("ascii")
                    if sp.netloc and host_hdr is None:
                        authority = sp.netloc.encode("latin1")
                    path_str = sp.path or "/"
                    if sp.query:
                        path_str = f"{path_str}?{sp.query}"
                    path = path_str.encode("latin1")
                elif method == b"OPTIONS" and req_target == b"*":
                    path = b"*"
                else:
                    path = req_target if req_target.startswith(b"/") else (b"/" + req_target)

                h2_headers: list[tuple[bytes, bytes]] = [
                    (b":method", method),
                    (b":authority", authority),
                    (b":scheme", scheme),
                    (b":path", path),
                ]
                te_trailers_added = False
                cl_added = False
                for k_lc, v_val in parsed_headers:
                    if k_lc == b"host" or k_lc.startswith(b":"):
                        continue
                    if k_lc in _H1_HOP_BY_HOP_HEADERS or k_lc in extra_hop:
                        continue
                    if k_lc == b"content-length":
                        if req_chunked:
                            continue
                        if not cl_added and req_content_length is not None:
                            h2_headers.append((b"content-length", str(req_content_length).encode("ascii")))
                            cl_added = True
                        continue
                    if k_lc == b"te":
                        te_parts = [p.strip().lower() for p in v_val.split(b",")]
                        if b"trailers" in te_parts and not te_trailers_added:
                            h2_headers.append((b"te", b"trailers"))
                            te_trailers_added = True
                        continue
                    h2_headers.append((k_lc, v_val))

                has_body = req_chunked or (req_content_length is not None and req_content_length > 0)
                need_hdr_drain = False
                async with h2_lock:
                    if state["closed"] or state["goaway"]:
                        break
                    stream_id = conn.get_next_available_stream_id()
                    st = _H1H2StreamContext(
                        stream_id=stream_id,
                        method=method,
                        client_close=client_close,
                        req_body_complete=not has_body,
                        done_fut=loop.create_future(),
                    )
                    active_streams[stream_id] = st
                    conn.send_headers(stream_id, h2_headers, end_stream=not has_body)
                    out = conn.data_to_send()
                    if out:
                        upstream_w.write(out)
                        need_hdr_drain = True
                    state["last_io"] = time.monotonic()
                    state["pings_without_data"] = 0
                if need_hdr_drain:
                    await _drain_upstream_unlocked()

                if req_chunked:
                    while True:
                        size_line = await client_r.readline()
                        if not size_line:
                            raise EOFError("Unexpected EOF in chunked request body")
                        size_hex = size_line.split(b";", 1)[0].strip()
                        if not size_hex or any(b not in b"0123456789abcdefABCDEF" for b in size_hex):
                            raise ValueError("Invalid chunk size in HTTP/1.1 request")
                        chunk_len = int(size_hex, 16)
                        if chunk_len < 0:
                            raise ValueError("Negative chunk size in HTTP/1.1 request")
                        if chunk_len == 0:
                            req_trailers: list[tuple[bytes, bytes]] = []
                            req_trailer_bytes = 0
                            while True:
                                tr_line = await client_r.readline()
                                if not tr_line or tr_line in (b"\r\n", b"\n"):
                                    break
                                req_trailer_bytes += len(tr_line)
                                if req_trailer_bytes > _MAX_H1_TRAILER_BYTES:
                                    raise ValueError("HTTP/1.1 chunked trailers exceed size limit")
                                if tr_line.lstrip().startswith(b":"):
                                    raise ValueError("Pseudo-header forbidden in HTTP/1.1 trailers")
                                if b":" in tr_line:
                                    tk, tv = tr_line.split(b":", 1)
                                    tk_lc = tk.strip().lower()
                                    if tk_lc.startswith(b":"):
                                        raise ValueError("Pseudo-header forbidden in HTTP/1.1 trailers")
                                    if tk_lc and tk_lc not in _H1_HOP_BY_HOP_HEADERS:
                                        req_trailers.append((tk_lc, tv.strip()))
                            st.req_body_complete = True
                            if req_trailers:
                                need_tr_drain = False
                                async with h2_lock:
                                    if not state["closed"] and not st.done_fut.done():
                                        conn.send_headers(stream_id, req_trailers, end_stream=True)
                                        out = conn.data_to_send()
                                        if out:
                                            upstream_w.write(out)
                                            need_tr_drain = True
                                        state["last_io"] = time.monotonic()
                                        state["pings_without_data"] = 0
                                if need_tr_drain:
                                    await _drain_upstream_unlocked()
                            else:
                                await _send_h2_body_chunk(st, b"", end_stream=True)
                            break
                        rem = chunk_len
                        while rem > 0:
                            piece = await client_r.readexactly(min(65536, rem))
                            rem -= len(piece)
                            await _send_h2_body_chunk(st, piece, end_stream=False)
                        crlf = await client_r.readexactly(2)
                        if crlf != b"\r\n":
                            raise ValueError("Malformed chunked request body CRLF")
                elif req_content_length is not None and req_content_length > 0:
                    rem = req_content_length
                    while rem > 0:
                        piece = await client_r.readexactly(min(65536, rem))
                        rem -= len(piece)
                        if rem == 0:
                            st.req_body_complete = True
                        await _send_h2_body_chunk(st, piece, end_stream=(rem == 0))

                stream_ok = await st.done_fut
                if not stream_ok or st.client_close or not st.req_body_complete or state["goaway"]:
                    break
        except Exception:
            pass
        finally:
            state["closed"] = True
            flow_event.set()

    async def u2c() -> None:
        try:
            while not state["closed"]:
                raw = await upstream_r.read(65536)
                if not raw:
                    break
                wake_flow = False
                need_ack_drain = False
                async with h2_lock:
                    events = conn.receive_data(raw)
                    for ev in events:
                        if isinstance(
                            ev,
                            (
                                InformationalResponseReceived,
                                ResponseReceived,
                                DataReceived,
                                TrailersReceived,
                            ),
                        ):
                            state["pings_without_data"] = 0
                        if isinstance(ev, DataReceived) and ev.flow_controlled_length > 0:
                            conn.acknowledge_received_data(ev.flow_controlled_length, ev.stream_id)
                        elif isinstance(ev, (WindowUpdated, RemoteSettingsChanged)):
                            wake_flow = True
                        elif isinstance(ev, ConnectionTerminated):
                            state["goaway"] = True
                            wake_flow = True
                    out = conn.data_to_send()
                    if out:
                        upstream_w.write(out)
                        need_ack_drain = True
                    state["last_io"] = time.monotonic()
                if need_ack_drain:
                    await _drain_upstream_unlocked()

                if wake_flow:
                    flow_event.set()

                for ev in events:
                    if isinstance(ev, InformationalResponseReceived):
                        st = active_streams.get(ev.stream_id)
                        if st is None:
                            continue
                        status_b = b"100"
                        info_hdrs: list[bytes] = []
                        for hk, hv in ev.headers:
                            if hk == b":status":
                                if b"\r" not in hv and b"\n" not in hv:
                                    status_b = hv
                            elif (
                                not hk.startswith(b":")
                                and hk.lower() not in _H1_HOP_BY_HOP_HEADERS
                                and _safe_h1_header_pair(hk, hv)
                            ):
                                info_hdrs.append(hk + b": " + hv)
                        phrase = _http_status_phrase(status_b)
                        block = b"HTTP/1.1 " + status_b + b" " + phrase + b"\r\n"
                        if info_hdrs:
                            block += b"\r\n".join(info_hdrs) + b"\r\n"
                        block += b"\r\n"
                        async with client_lock:
                            client_w.write(block)
                            await client_w.drain()
                        now_io = time.monotonic()
                        st.last_client_io = now_io
                        state["last_io"] = now_io

                    elif isinstance(ev, ResponseReceived):
                        st = active_streams.get(ev.stream_id)
                        if st is None:
                            continue
                        status_b = b"200"
                        resp_hdrs: list[bytes] = []
                        cl_val: int | None = None
                        is_event_stream = False
                        content_encodings: list[bytes] = []
                        for hk, hv in ev.headers:
                            hk_lc = hk.lower()
                            if hk == b":status":
                                if b"\r" not in hv and b"\n" not in hv:
                                    status_b = hv
                            elif hk.startswith(b":") or hk_lc in _H1_HOP_BY_HOP_HEADERS:
                                continue
                            elif not _safe_h1_header_pair(hk, hv):
                                continue
                            else:
                                if hk_lc == b"content-type" and b"text/event-stream" in hv.lower():
                                    is_event_stream = True
                                if hk_lc == b"content-encoding":
                                    for enc in hv.split(b","):
                                        enc_lc = enc.strip().lower()
                                        if enc_lc:
                                            content_encodings.append(enc_lc)
                                if hk_lc == b"content-length" and cl_val is None:
                                    try:
                                        cl_val = max(0, int(hv.strip()))
                                    except ValueError:
                                        continue
                                resp_hdrs.append(hk + b": " + hv)

                        try:
                            status_int = int(status_b)
                        except ValueError:
                            status_int = 200
                        st.bodyless = status_int in (204, 304) or st.method == b"HEAD"
                        if (not st.req_body_complete and status_int >= 400) or bool(state["goaway"]):
                            st.client_close = True
                        if st.bodyless:
                            st.use_chunked = False
                            st.expected_length = None
                        elif cl_val is not None:
                            st.use_chunked = False
                            st.expected_length = cl_val
                        else:
                            st.use_chunked = True
                            st.expected_length = None
                            resp_hdrs.append(b"Transfer-Encoding: chunked")

                        is_unencoded_sse = not content_encodings or all(enc == b"identity" for enc in content_encodings)
                        st.is_sse = status_int == 200 and is_event_stream and st.use_chunked and is_unencoded_sse
                        resp_hdrs.append(b"Connection: close" if st.client_close else b"Connection: keep-alive")
                        phrase = _http_status_phrase(status_b)
                        block = (
                            b"HTTP/1.1 "
                            + status_b
                            + b" "
                            + phrase
                            + b"\r\n"
                            + b"\r\n".join(resp_hdrs)
                            + b"\r\n\r\n"
                        )
                        st.headers_sent = True
                        async with client_lock:
                            client_w.write(block)
                            await client_w.drain()
                        now_io = time.monotonic()
                        st.last_client_io = now_io
                        state["last_io"] = now_io

                    elif isinstance(ev, DataReceived):
                        st = active_streams.get(ev.stream_id)
                        if st is None or not ev.data or st.bodyless:
                            continue
                        st.bytes_sent += len(ev.data)
                        st.tail_bytes = (st.tail_bytes + ev.data)[-4:]
                        if st.use_chunked:
                            payload = f"{len(ev.data):x}\r\n".encode("ascii") + ev.data + b"\r\n"
                        else:
                            payload = ev.data
                        async with client_lock:
                            client_w.write(payload)
                            await client_w.drain()
                        now_io = time.monotonic()
                        st.last_client_io = now_io
                        state["last_io"] = now_io

                    elif isinstance(ev, TrailersReceived):
                        st = active_streams.get(ev.stream_id)
                        if st is not None:
                            for hk, hv in ev.headers:
                                if (
                                    hk.startswith(b":")
                                    or hk.lower() in _H1_HOP_BY_HOP_HEADERS
                                    or not _safe_h1_header_pair(hk, hv)
                                ):
                                    continue
                                entry_size = len(hk) + len(hv) + 4
                                if st.trailer_bytes + entry_size > _MAX_H1_TRAILER_BYTES:
                                    break
                                st.trailer_bytes += entry_size
                                st.trailers.append((hk, hv))

                    elif isinstance(ev, PingAckReceived):
                        if sse_keepalive_interval > 0 and ev.ping_data.startswith(b"cproxy"):
                            now_ack = time.monotonic()
                            for st in list(active_streams.values()):
                                if (
                                    st.headers_sent
                                    and st.is_sse
                                    and st.use_chunked
                                    and not st.bodyless
                                    and not st.chunk_terminated
                                    and (st.bytes_sent == 0 or st.tail_bytes.endswith((b"\n\n", b"\r\n\r\n")))
                                    and (now_ack - st.last_client_io) >= sse_keepalive_interval
                                ):
                                    async with client_lock:
                                        if not st.chunk_terminated and not state["closed"]:
                                            client_w.write(b"2\r\n\n\n\r\n")
                                            await client_w.drain()
                                            st.tail_bytes = (st.tail_bytes + b"\n\n")[-4:]
                                            st.last_client_io = time.monotonic()

                    elif isinstance(ev, StreamEnded):
                        st = active_streams.pop(ev.stream_id, None)
                        if st is None:
                            continue
                        if (
                            not st.bodyless
                            and st.expected_length is not None
                            and st.bytes_sent != st.expected_length
                        ):
                            state["closed"] = True
                            flow_event.set()
                            if not st.done_fut.done():
                                st.done_fut.set_result(False)
                            return
                        if st.use_chunked and not st.chunk_terminated:
                            end_chunk = b"0\r\n"
                            for tk, tv in st.trailers:
                                end_chunk += tk + b": " + tv + b"\r\n"
                            end_chunk += b"\r\n"
                            st.chunk_terminated = True
                            async with client_lock:
                                client_w.write(end_chunk)
                                await client_w.drain()
                        now_io = time.monotonic()
                        st.last_client_io = now_io
                        state["last_io"] = now_io
                        flow_event.set()
                        if not st.done_fut.done():
                            st.done_fut.set_result(True)
                        if state["goaway"] and not active_streams:
                            state["closed"] = True
                            return

                    elif isinstance(ev, StreamReset):
                        st = active_streams.pop(ev.stream_id, None)
                        state["closed"] = True
                        flow_event.set()
                        if st is not None and not st.done_fut.done():
                            st.done_fut.set_result(False)
                        return

                    elif isinstance(ev, ConnectionTerminated):
                        async with h2_lock:
                            state["goaway"] = True
                        flow_event.set()
                        err_code = int(ev.error_code) if ev.error_code is not None else 0
                        if err_code != 0:
                            for sid in list(active_streams):
                                rst_st = active_streams.pop(sid, None)
                                if rst_st is not None and not rst_st.done_fut.done():
                                    rst_st.done_fut.set_result(False)
                            state["closed"] = True
                            return
                        last_sid = int(ev.last_stream_id) if ev.last_stream_id is not None else 0
                        rejected = [
                            sid for sid in list(active_streams) if sid > last_sid
                        ]
                        for sid in rejected:
                            rst_st = active_streams.pop(sid, None)
                            if rst_st is not None and not rst_st.done_fut.done():
                                rst_st.done_fut.set_result(False)
                        if not active_streams:
                            state["closed"] = True
                            return
        except Exception:
            pass
        finally:
            state["closed"] = True
            flow_event.set()
            for st in list(active_streams.values()):
                if not st.done_fut.done():
                    st.done_fut.set_result(False)

    async def pinger() -> None:
        seq = 0
        eff_idle = idle_ping_interval if idle_ping_interval > 0 else ping_interval
        min_iv = min(ping_interval, eff_idle) if eff_idle > 0 else ping_interval
        tick = min(1.0, max(0.02, min_iv / 4.0))
        try:
            while not state["closed"] and not state["goaway"]:
                await asyncio.sleep(tick)
                if state["closed"] or state["goaway"]:
                    break
                client_read_broken = client_r.exception() is not None or (
                    client_r.at_eof() and any(not st.req_body_complete for st in active_streams.values())
                )
                if active_streams and (client_read_broken or client_w.is_closing()):
                    state["closed"] = True
                    flow_event.set()
                    for st in list(active_streams.values()):
                        if not st.done_fut.done():
                            st.done_fut.set_result(False)
                    break
                if not active_streams and (time.monotonic() - float(state["last_io"])) >= H2_IDLE_SESSION_TIMEOUT_SEC:
                    state["closed"] = True
                    flow_event.set()
                    break
                threshold = ping_interval if active_streams else eff_idle
                if threshold <= 0:
                    continue
                max_strikes = H2_MAX_PINGS_WITHOUT_DATA if active_streams else H2_MAX_IDLE_PINGS
                if int(state["pings_without_data"]) >= max_strikes:
                    continue
                if (time.monotonic() - float(state["last_io"])) >= threshold:
                    sent_ping = False
                    need_ping_drain = False
                    async with h2_lock:
                        if state["closed"] or state["goaway"]:
                            break
                        max_strikes = H2_MAX_PINGS_WITHOUT_DATA if active_streams else H2_MAX_IDLE_PINGS
                        if (
                            int(state["pings_without_data"]) < max_strikes
                            and (time.monotonic() - float(state["last_io"])) >= threshold
                        ):
                            seq = (seq + 1) % 100
                            conn.ping(f"cproxy{seq:02d}".encode("ascii"))
                            out = conn.data_to_send()
                            if out:
                                upstream_w.write(out)
                                need_ping_drain = True
                            state["last_io"] = time.monotonic()
                            state["pings_without_data"] = int(state["pings_without_data"]) + 1
                            sent_ping = True
                    if need_ping_drain:
                        await _drain_upstream_unlocked()
                    if sent_ping:
                        if schedule_stats_flush is not None:
                            schedule_stats_flush(stats_path, deltas={"pings_sent": 1})
        except Exception:
            pass

    c2u_task = asyncio.create_task(c2u())
    u2c_task = asyncio.create_task(u2c())
    pinger_task = asyncio.create_task(pinger())
    all_tasks = (c2u_task, u2c_task, pinger_task)
    try:
        done, _pending = await asyncio.wait(
            (c2u_task, u2c_task),
            return_when=asyncio.FIRST_COMPLETED,
        )
        for t in done:
            if not t.cancelled():
                t.exception()
    finally:
        state["closed"] = True
        flow_event.set()
        for t in all_tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*all_tasks, return_exceptions=True)
        if flush_pending_stats_on_exit is not None:
            await flush_pending_stats_on_exit(stats_path)
