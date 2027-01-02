"""RFC 6455 WebSocket 帧边界透明转发与 Ping/Pong 保活模块。"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any

PING_INTERVAL_SEC = 4.5
WS_IDLE_PING_INTERVAL_SEC = 35.0
WS_PRE_REPLY_TURN_TIMEOUT_SEC = 600.0
WS_POST_REPLY_TURN_TIMEOUT_SEC = 180.0
RAW_PIPE_IDLE_TIMEOUT_SEC = 600.0

_WS_TERMINAL_EVENT_MARKERS = (
    b'"response.completed"',
    b'"response.failed"',
    b'"response.incomplete"',
    b'"response.cancelled"',
    b'"type":"error"',
    b'"type": "error"',
)

def build_ws_masked_ping(payload: bytes, mask_key: bytes | None = None) -> bytes:
    """构造符合 RFC 6455 §5.3 / §5.5.2 的客户端到服务端掩码 Ping 控制帧 (opcode=0x9)。"""
    if len(payload) > 125:
        raise ValueError("WebSocket Ping payload must not exceed 125 bytes")
    mkey = mask_key if mask_key is not None and len(mask_key) == 4 else os.urandom(4)
    masked_payload = bytes(b ^ mkey[i & 3] for i, b in enumerate(payload))
    return bytes([0x89, 0x80 | len(payload)]) + mkey + masked_payload

def _is_websocket_upgrade_request(raw_headers: bytes) -> bool:
    has_upgrade_ws = False
    for line in raw_headers.split(b"\r\n")[1:]:
        if not line or b":" not in line:
            continue
        k, v = line.split(b":", 1)
        if k.strip().lower() == b"upgrade" and b"websocket" in v.lower():
            has_upgrade_ws = True
            break
    return has_upgrade_ws

def _is_http_101_response(raw_headers: bytes) -> bool:
    first_line = raw_headers.split(b"\r\n", 1)[0].strip()
    parts = first_line.split()
    return len(parts) >= 2 and parts[0].upper().startswith(b"HTTP/1.") and parts[1] == b"101"

async def _forward_ws_frames_with_ping(
    client_r: asyncio.StreamReader,
    client_w: asyncio.StreamWriter,
    upstream_r: asyncio.StreamReader,
    upstream_w: asyncio.StreamWriter,
    *,
    ping_interval: float = PING_INTERVAL_SEC,
    idle_ping_interval: float = WS_IDLE_PING_INTERVAL_SEC,
    stats_path: Path | None = None,
    update_stats_async: Any = None,
    schedule_stats_flush: Any = None,
    flush_pending_stats_on_exit: Any = None,
) -> None:
    """在 RFC 6455 WebSocket 帧边界上流式透明转发双向帧（支持 20MB+ 超大上下文帧零缓冲直传），
    并在模型长思考/上下文压缩静默期按 `ping_interval` (4.5s) 注入掩码 Ping 控制帧，在轮次间空闲期按
    `idle_ping_interval` (35s) 维持长连接存活，同时吸收对应的 `cproxy*` Pong 帧，彻底消除 80s connIdle 10054 断流。
    """
    if update_stats_async is not None:
        await update_stats_async(stats_path, deltas={"ws_sessions": 1})
    upstream_lock = asyncio.Lock()
    client_lock = asyncio.Lock()
    idle_close_evt = asyncio.Event()
    now0 = time.monotonic()
    state: dict[str, float | bool] = {
        "last_io": now0,
        "last_app_or_pong_io": now0,
        "active_turn_until": 0.0,
        "server_replied": False,
        "closing": False,
        "closed": False,
    }

    async def _read_ws_frame_header(reader: asyncio.StreamReader) -> tuple[int, bool, int, bytes]:
        hdr2 = await reader.readexactly(2)
        b0, b1 = hdr2[0], hdr2[1]
        masked = bool(b1 & 0x80)
        len7 = b1 & 0x7F
        if len7 == 126:
            ext = await reader.readexactly(2)
            plen = int.from_bytes(ext, "big")
        elif len7 == 127:
            ext = await reader.readexactly(8)
            plen = int.from_bytes(ext, "big")
        else:
            ext = b""
            plen = len7
        mkey = await reader.readexactly(4) if masked else b""
        return b0, masked, plen, hdr2 + ext + mkey

    async def c2u() -> None:
        try:
            while True:
                b0, _masked, payload_len, wire_hdr = await _read_ws_frame_header(client_r)
                opcode = b0 & 0x0F
                if opcode == 0x08:  # Close
                    state["closing"] = True
                elif opcode in (0x01, 0x02):  # Text / Binary turn request
                    state["server_replied"] = False
                    state["active_turn_until"] = time.monotonic() + WS_PRE_REPLY_TURN_TIMEOUT_SEC

                async with upstream_lock:
                    upstream_w.write(wire_hdr)
                    remaining = payload_len
                    while remaining > 0:
                        chunk = await client_r.read(min(65536, remaining))
                        if not chunk:
                            raise EOFError("Unexpected EOF inside client WebSocket frame")
                        upstream_w.write(chunk)
                        remaining -= len(chunk)
                        now_chunk = time.monotonic()
                        state["last_io"] = now_chunk
                        state["last_app_or_pong_io"] = now_chunk
                        if remaining > 0:
                            await upstream_w.drain()
                    await upstream_w.drain()
                now_c = time.monotonic()
                state["last_io"] = now_c
                state["last_app_or_pong_io"] = now_c
                if opcode in (0x00, 0x01, 0x02) and float(state["active_turn_until"]) > 0.0:
                    state["active_turn_until"] = now_c + WS_PRE_REPLY_TURN_TIMEOUT_SEC
        finally:
            state["closed"] = True

    async def u2c() -> None:
        try:
            while True:
                b0, masked, payload_len, wire_hdr = await _read_ws_frame_header(upstream_r)
                opcode = b0 & 0x0F
                uncompressed_text = opcode == 0x01 and (b0 & 0x40) == 0

                if opcode == 0x0A and payload_len <= 125:  # Pong
                    payload = await upstream_r.readexactly(payload_len) if payload_len else b""
                    if masked:
                        mkey = wire_hdr[-4:]
                        unmasked = bytes(b ^ mkey[i & 3] for i, b in enumerate(payload))
                    else:
                        unmasked = payload
                    if unmasked.startswith(b"cproxy"):
                        now_pong = time.monotonic()
                        state["last_io"] = now_pong
                        state["last_app_or_pong_io"] = now_pong
                        continue
                    async with client_lock:
                        client_w.write(wire_hdr + payload)
                        await client_w.drain()
                    now_pong = time.monotonic()
                    state["last_io"] = now_pong
                    state["last_app_or_pong_io"] = now_pong
                    continue

                if opcode == 0x08:  # Close
                    state["closing"] = True

                head_sample = b""
                async with client_lock:
                    client_w.write(wire_hdr)
                    remaining = payload_len
                    while remaining > 0:
                        chunk = await upstream_r.read(min(65536, remaining))
                        if not chunk:
                            raise EOFError("Unexpected EOF inside upstream WebSocket frame")
                        if uncompressed_text and len(head_sample) < 256:
                            need = 256 - len(head_sample)
                            head_sample += chunk[:need]
                        client_w.write(chunk)
                        remaining -= len(chunk)
                        now_chunk = time.monotonic()
                        state["last_io"] = now_chunk
                        state["last_app_or_pong_io"] = now_chunk
                        if remaining > 0:
                            await client_w.drain()
                    await client_w.drain()

                now_u = time.monotonic()
                state["last_io"] = now_u
                state["last_app_or_pong_io"] = now_u
                if opcode in (0x00, 0x01, 0x02):
                    if uncompressed_text and any(m in head_sample for m in _WS_TERMINAL_EVENT_MARKERS):
                        state["active_turn_until"] = 0.0
                        state["server_replied"] = False
                    elif float(state["active_turn_until"]) > 0.0:
                        state["server_replied"] = True
                        state["active_turn_until"] = now_u + WS_POST_REPLY_TURN_TIMEOUT_SEC
        finally:
            state["closed"] = True

    async def pinger() -> None:
        seq = 0
        eff_idle = idle_ping_interval if idle_ping_interval > 0 else ping_interval
        min_iv = min(ping_interval, eff_idle) if eff_idle > 0 else ping_interval
        tick = min(1.0, max(0.05, min_iv / 4.0))
        try:
            while not state["closed"] and not state["closing"]:
                await asyncio.sleep(tick)
                if state["closed"] or state["closing"]:
                    break
                now_p = time.monotonic()
                idle_timeout = max(RAW_PIPE_IDLE_TIMEOUT_SEC, 3.0 * eff_idle)
                if (now_p - float(state["last_app_or_pong_io"])) >= idle_timeout:
                    state["closed"] = True
                    idle_close_evt.set()
                    break
                in_turn = now_p < float(state["active_turn_until"])
                threshold = ping_interval if in_turn else eff_idle
                if threshold <= 0:
                    continue
                if (now_p - float(state["last_io"])) >= threshold:
                    seq = (seq + 1) % 100
                    ping_frame = build_ws_masked_ping(f"cproxy{seq:02d}".encode("ascii"))
                    async with upstream_lock:
                        if state["closed"] or state["closing"]:
                            break
                        upstream_w.write(ping_frame)
                        await upstream_w.drain()
                    state["last_io"] = time.monotonic()
                    if schedule_stats_flush is not None:
                        schedule_stats_flush(
                            stats_path, deltas={"pings_sent": 1, "ws_pings_sent": 1}
                        )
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

async def _forward_http1_or_ws_with_ping(
    client_r: asyncio.StreamReader,
    client_w: asyncio.StreamWriter,
    upstream_r: asyncio.StreamReader,
    upstream_w: asyncio.StreamWriter,
    *,
    ping_interval: float = PING_INTERVAL_SEC,
    idle_ping_interval: float = WS_IDLE_PING_INTERVAL_SEC,
    stats_path: Path | None = None,
    pipe_raw: Any = None,
    update_stats_async: Any = None,
    schedule_stats_flush: Any = None,
    flush_pending_stats_on_exit: Any = None,
) -> None:
    """识别 HTTP/1.1 `Upgrade: websocket` -> `101 Switching Protocols` 握手并切入 RFC 6455 帧级 Ping 保活；
    非 WebSocket 升级的普通 HTTP/1.1 请求保持零改动双向流直通。
    """
    try:
        req_hdr = await asyncio.wait_for(client_r.readuntil(b"\r\n\r\n"), timeout=30.0)
    except asyncio.IncompleteReadError as exc:
        if exc.partial:
            if update_stats_async is not None:
                await update_stats_async(stats_path, deltas={"http1_sessions": 1})
            upstream_w.write(exc.partial)
            await upstream_w.drain()
        return
    except asyncio.LimitOverrunError:
        if update_stats_async is not None:
            await update_stats_async(stats_path, deltas={"http1_sessions": 1})
        if pipe_raw is not None:
            await asyncio.gather(
                pipe_raw(client_r, upstream_w),
                pipe_raw(upstream_r, client_w),
            )
        return
    except TimeoutError:
        if pipe_raw is not None:
            await asyncio.gather(
                pipe_raw(client_r, upstream_w),
                pipe_raw(upstream_r, client_w),
            )
        return

    upstream_w.write(req_hdr)
    await upstream_w.drain()

    if not _is_websocket_upgrade_request(req_hdr):
        if update_stats_async is not None:
            await update_stats_async(stats_path, deltas={"http1_sessions": 1})
        if pipe_raw is not None:
            await asyncio.gather(
                pipe_raw(client_r, upstream_w),
                pipe_raw(upstream_r, client_w),
            )
        return

    try:
        resp_hdr = await asyncio.wait_for(upstream_r.readuntil(b"\r\n\r\n"), timeout=60.0)
    except asyncio.IncompleteReadError as exc:
        if exc.partial:
            if update_stats_async is not None:
                await update_stats_async(stats_path, deltas={"http1_sessions": 1})
            client_w.write(exc.partial)
            await client_w.drain()
        return
    except (asyncio.LimitOverrunError, TimeoutError):
        if update_stats_async is not None:
            await update_stats_async(stats_path, deltas={"http1_sessions": 1})
        if pipe_raw is not None:
            await asyncio.gather(
                pipe_raw(client_r, upstream_w),
                pipe_raw(upstream_r, client_w),
            )
        return

    client_w.write(resp_hdr)
    await client_w.drain()

    if _is_http_101_response(resp_hdr):
        await _forward_ws_frames_with_ping(
            client_r,
            client_w,
            upstream_r,
            upstream_w,
            ping_interval=ping_interval,
            idle_ping_interval=idle_ping_interval,
            stats_path=stats_path,
            update_stats_async=update_stats_async,
            schedule_stats_flush=schedule_stats_flush,
            flush_pending_stats_on_exit=flush_pending_stats_on_exit,
        )
    else:
        if update_stats_async is not None:
            await update_stats_async(stats_path, deltas={"http1_sessions": 1})
        if pipe_raw is not None:
            await asyncio.gather(
                pipe_raw(client_r, upstream_w),
                pipe_raw(upstream_r, client_w),
            )
