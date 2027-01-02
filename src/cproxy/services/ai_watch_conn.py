"""AI 连接活跃时序追踪、闲置 HTTP/2 连接回收与在途请求保护。"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable
from typing import Any

from ..backend.runtime import AI_CLAUDE_GROUP, AI_GEMINI_GROUP, AI_MANUAL_GROUP
from ..config import AppPaths, conn_activity_state_file, read_config
from .ai_watch_proc import _unpack_socket_timings, get_local_proxy_socket_idle_ms
from .probe import _advisory_file_lock, _atomic_write_text, is_static_iepl_node
from .query import QueryService

_SS_LASTSND_RE = re.compile(r"\blastsnd:(\d+)\b")
_SS_LASTRCV_RE = re.compile(r"\blastrcv:(\d+)\b")

GEMINI_STREAM_HOSTS = frozenset(
    {
        "daily-cloudcode-pa.googleapis.com",
        "aicode.googleapis.com",
    }
)

AI_STREAM_HOSTS = frozenset(
    {
        "daily-cloudcode-pa.googleapis.com",
        "aicode.googleapis.com",
        "antigravity-unleash.goog",
        "chatgpt.com",
        "ws.chatgpt.com",
        "api.openai.com",
        "api.anthropic.com",
        "claude.ai",
        "claude.com",
        "platform.claude.com",
    }
)


def _resolve_socket_idle_map(
    paths: AppPaths,
    connections: list[dict],
    mixed_port: int,
    candidate_ports: set[str],
    *,
    idle_lookup: Callable[[int], dict[str, tuple[int, ...]]] | None = None,
) -> dict[str, tuple[int, ...]]:
    """优先使用本地代理端口的内核 TCP 时序；若任意候选端口缺失（如 TUN 模式入站），
    自动合并 `track_connections_idle_ms()` 的字节差分时序以防漏保护。"""
    lookup: Any = get_local_proxy_socket_idle_ms if idle_lookup is None else idle_lookup
    raw_idle = lookup(mixed_port)
    idle_map: dict[str, tuple[int, ...]] = dict(raw_idle) if isinstance(raw_idle, dict) else {}
    if not idle_map or any(port not in idle_map for port in candidate_ports):
        tracked = track_connections_idle_ms(paths, connections)
        for port, timings in tracked.items():
            if port not in idle_map:
                idle_map[port] = timings
    return idle_map


_MEM_CONN_ACTIVITY_LOCK = threading.Lock()
_MEM_CONN_ACTIVITY_BY_STATE: dict[str, dict[str, dict[str, float | int | str]]] = {}


def _mem_conn_key(paths: AppPaths | None) -> str:
    return str(paths.state_dir) if paths is not None else "__memory__"


def _load_conn_activity(paths: AppPaths | None) -> dict[str, dict[str, float | int | str]]:
    if paths is None:
        with _MEM_CONN_ACTIVITY_LOCK:
            return {k: dict(v) for k, v in _MEM_CONN_ACTIVITY_BY_STATE.get(_mem_conn_key(None), {}).items()}
    path = conn_activity_state_file(paths)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
    except (OSError, ValueError):
        pass
    return {}


def _save_conn_activity(
    paths: AppPaths | None,
    data: dict[str, dict[str, float | int | str]],
    *,
    prev: dict[str, dict[str, float | int | str]] | None = None,
) -> None:
    key = _mem_conn_key(paths)
    with _MEM_CONN_ACTIVITY_LOCK:
        _MEM_CONN_ACTIVITY_BY_STATE[key] = {k: dict(v) for k, v in data.items()}
    if paths is None:
        return
    if prev is not None and data == prev:
        return
    path = conn_activity_state_file(paths)
    try:
        _atomic_write_text(path, json.dumps(data, ensure_ascii=False), mode=0o600)
    except OSError:
        pass


def track_connections_idle_ms(
    paths: AppPaths | None,
    connections: list[dict],
    *,
    now: float | None = None,
) -> dict[str, tuple[int, int]]:
    """跨平台连接活跃时序跟踪器（Windows / Clash Verge 无 `ss` 环境下的平替实现）。

    基于 `/connections` 快照的 `(upload, download)` 字节差分计算本地代理视角下的
    `(lastsnd_ms, lastrcv_ms)`：
    - 客户端上行 (`upload` 增长) 对应本地代理服务端 socket 的 `lastrcv` 刷新；
    - 远端下行 (`download` 增长) 对应本地代理服务端 socket 的 `lastsnd` 刷新；
    - 同一采样周期内若请求与响应均完成（`download >= 6000` 且下行增量 `>= 1KB`），
      保持 `lastrcv` 早于 `lastsnd` 600ms，与内核 TCP 时序不变量完全对齐。
    """
    ts_now = time.time() if now is None else float(now)
    if paths is not None:
        lock_path = conn_activity_state_file(paths).with_name("conn-activity.json.lock")
        with _advisory_file_lock(lock_path):
            return _track_connections_idle_ms_locked(paths, connections, ts_now)
    return _track_connections_idle_ms_locked(None, connections, ts_now)


def _track_connections_idle_ms_locked(
    paths: AppPaths | None,
    connections: list[dict],
    ts_now: float,
) -> dict[str, tuple[int, int]]:
    prev_map = _load_conn_activity(paths)
    next_map: dict[str, dict[str, float | int | str]] = {}
    idle_by_port: dict[str, tuple[int, int]] = {}

    for item in connections:
        if not isinstance(item, dict):
            continue
        conn_id = str(item.get("id") or "")
        if not conn_id:
            continue
        raw_meta = item.get("metadata")
        meta = raw_meta if isinstance(raw_meta, dict) else {}
        src_port = str(meta.get("sourcePort") or "")
        if not src_port.isdigit():
            continue
        try:
            upload = max(0, int(item.get("upload") or 0))
            download = max(0, int(item.get("download") or 0))
        except (TypeError, ValueError):
            continue

        prev = prev_map.get(conn_id)
        if isinstance(prev, dict):
            prev_up = int(prev.get("up") or 0)
            prev_down = int(prev.get("down") or 0)
            snd_ts = float(prev.get("snd_ts") or ts_now)
            rcv_ts = float(prev.get("rcv_ts") or ts_now)
            turn_ts = float(prev.get("turn_ts") or 0.0)
            raw_turn_down = prev.get("turn_down")
            try:
                turn_down = int(raw_turn_down) if raw_turn_down is not None else prev_down
            except (TypeError, ValueError):
                turn_down = prev_down
            delta_up = upload - prev_up
            delta_down = download - prev_down
            if delta_up >= 2_000:
                turn_ts = ts_now
                turn_down = max(0, delta_down)
            elif delta_down > 0:
                turn_down += delta_down

            in_active_turn = (
                upload >= 18_000
                and turn_ts > 0.0
                and (ts_now - turn_ts) <= 180.0
                and (turn_down < 16_000 or (ts_now - max(snd_ts, rcv_ts)) < 90.0)
            )
            # WebSocket 轮次间 35s 空闲 Ping/Pong 保活帧（单帧密文 ~32-40B）仅用于防止上游 80s connIdle 断连，
            # 连接已静默 >= 20s 时不应将其误判为新一轮业务传输，以免永久锁住 has_active_ai_transfer。
            is_idle_keepalive_heartbeat = (
                not in_active_turn
                and download >= 6_000
                and 0 <= delta_up <= 128
                and 0 <= delta_down <= 128
                and (delta_up > 0 or delta_down > 0)
                and (ts_now - max(snd_ts, rcv_ts)) >= 20.0
            )
            if is_idle_keepalive_heartbeat:
                pass
            elif delta_up > 0 and delta_down > 0:
                if not in_active_turn and download >= 6_000 and delta_down >= 1_024:
                    snd_ts = ts_now
                    rcv_ts = ts_now - 0.6
                else:
                    rcv_ts = ts_now
                    snd_ts = ts_now - 0.2
            elif delta_up > 0:
                rcv_ts = ts_now
                if in_active_turn or snd_ts > rcv_ts:
                    snd_ts = ts_now - 0.2
            elif delta_down > 0:
                if in_active_turn:
                    rcv_ts = ts_now
                    snd_ts = ts_now - 0.2
                else:
                    snd_ts = ts_now
                    if rcv_ts >= snd_ts - 0.5:
                        rcv_ts = snd_ts - 0.6
        else:
            turn_down = download
            if prev_map and upload >= 18_000:
                turn_ts = ts_now
                rcv_ts = ts_now
                snd_ts = ts_now - 0.2
            elif download >= 4_000:
                turn_ts = 0.0
                snd_ts = ts_now
                rcv_ts = ts_now - 0.6
            else:
                turn_ts = ts_now if upload > 0 else 0.0
                rcv_ts = ts_now
                snd_ts = ts_now - 0.2

        next_map[conn_id] = {
            "up": upload,
            "down": download,
            "snd_ts": snd_ts,
            "rcv_ts": rcv_ts,
            "turn_ts": turn_ts,
            "turn_down": turn_down,
            "port": src_port,
        }
        lastsnd_ms = max(0, round((ts_now - snd_ts) * 1000))
        lastrcv_ms = max(0, round((ts_now - rcv_ts) * 1000))
        if 0 < upload < 18_000 and min(lastsnd_ms, lastrcv_ms) < 75_000:
            lastsnd_ms = min(lastsnd_ms, 5_000)
            lastrcv_ms = min(lastrcv_ms, 5_000)
        elif (
            upload >= 18_000
            and turn_ts > 0.0
            and (ts_now - turn_ts) <= 180.0
            and (turn_down < 16_000 or min(lastsnd_ms, lastrcv_ms) < 90_000)
        ):
            if (lastrcv_ms - lastsnd_ms) >= 400 or abs(lastsnd_ms - lastrcv_ms) < 50:
                lastsnd_ms = max(200, lastsnd_ms)
                lastrcv_ms = max(0, lastsnd_ms - 200)
        idle_by_port[src_port] = (lastsnd_ms, lastrcv_ms)

    _save_conn_activity(paths, next_map, prev=prev_map)
    return idle_by_port


def sample_connections_activity(
    paths: AppPaths,
    api=None,
    *,
    now: float | None = None,
    query_cls: type[Any] | None = None,
) -> dict[str, tuple[int, int]]:
    """采样一次 `/connections` 并更新跨平台字节差分时序状态（供守护进程高频调用）。"""
    if api is None:
        try:
            from ..backend.api import APIBackend

            api = APIBackend(paths)
        except Exception:
            return {}
    get_conns = getattr(api, "get_connections", None)
    if not callable(get_conns):
        return {}
    try:
        payload = get_conns()
    except Exception:
        return {}
    connections = payload.get("connections") if isinstance(payload, dict) else []
    if not isinstance(connections, list):
        return {}
    return track_connections_idle_ms(paths, connections, now=now)


def classify_ai_connection_lifecycle(
    upload: int,
    download: int,
    lastsnd_ms: int,
    lastrcv_ms: int,
    *,
    on_stale_leaf: bool = False,
    recv_q: int = 0,
    send_q: int = 0,
) -> str:
    """基于内核 TCP 队列深度 (Recv-Q/Send-Q)、双方向字节数与收发时序的确定性 AI 连接生命周期状态机。

    返回值：
    - `"uploading"`: 客户端已将请求写入本地代理但内核 Recv-Q 尚未排空，或正在持续发送请求体；
    - `"thinking"`: 已上传完整上下文 (`upload >= 18KB`)，正在等待远端模型返回本轮 HTTP 200 响应体；
    - `"streaming"`: 正在流式接收 SSE / WebSocket 响应（`Send-Q > 0` 或近期有下行数据包）；
    - `"idle_completed"`: 请求响应已完整结束且双方向静默达到连接池老化回收阈值；
    - `"idle_other"`: 其它未承载活跃大包轮次的轻量化/初建连接。
    """
    idle_ms = min(lastsnd_ms, lastrcv_ms)
    if recv_q > 0:
        return "uploading" if idle_ms <= 120_000 else "idle_completed"
    if send_q > 0:
        return "streaming" if idle_ms <= 60_000 else "idle_completed"
    if 0 < upload < 18_000:
        if download >= 4_000 and idle_ms >= 6_000:
            return "idle_completed"
        return "idle_other"
    if upload >= 18_000:
        if download < 30_000:
            threshold_ms = 120_000
        elif on_stale_leaf:
            threshold_ms = 10_000
        elif (
            (lastrcv_ms - lastsnd_ms) >= 15_000
            or (upload >= 350_000 and (download < 60_000 or (lastrcv_ms - lastsnd_ms) >= 4_000))
        ):
            threshold_ms = 120_000
        else:
            threshold_ms = 35_000
        if (
            download < 6_000
            or lastrcv_ms < lastsnd_ms
            or (abs(lastsnd_ms - lastrcv_ms) >= 50 and (lastrcv_ms - lastsnd_ms) < 400)
        ):
            if min(lastsnd_ms, lastrcv_ms) <= 5_000 and download < 6_000:
                return "uploading"
            if download >= 6_000 and idle_ms > 120_000:
                return "idle_completed"
            if idle_ms <= 300_000:
                return "thinking"
            return "stalled_thinking"
        if (
            abs(lastsnd_ms - lastrcv_ms) < 50
            and idle_ms >= 10_000
            and download >= 30_000
            and (on_stale_leaf or upload < 500_000)
        ):
            return "idle_completed"
        if idle_ms < threshold_ms:
            return "streaming"
        return "idle_completed"
    return "idle_other"


def is_inflight_ai_connection(
    upload: int,
    download: int,
    lastsnd_ms: int,
    lastrcv_ms: int,
    *,
    on_stale_leaf: bool = False,
    recv_q: int = 0,
    send_q: int = 0,
) -> bool:
    """判定连接是否正处于上传、模型思考或流式输出阶段（严禁在切流或回收时关闭）。"""
    return classify_ai_connection_lifecycle(
        upload,
        download,
        lastsnd_ms,
        lastrcv_ms,
        on_stale_leaf=on_stale_leaf,
        recv_q=recv_q,
        send_q=send_q,
    ) in ("uploading", "thinking", "streaming")


def is_idle_completed_gemini_connection(
    upload: int,
    download: int,
    lastsnd_ms: int,
    lastrcv_ms: int,
    *,
    on_stale_leaf: bool = False,
    recv_q: int = 0,
    send_q: int = 0,
) -> bool:
    """判定 AI HTTP/2 连接是否已完成请求响应并处于连接池闲置状态。"""
    return (
        classify_ai_connection_lifecycle(
            upload,
            download,
            lastsnd_ms,
            lastrcv_ms,
            on_stale_leaf=on_stale_leaf,
            recv_q=recv_q,
            send_q=send_q,
        )
        == "idle_completed"
    )


def reap_idle_gemini_connections(
    paths: AppPaths,
    api,
    *,
    current_leaf: str | None = None,
    manual_leaf: str | None = None,
    claude_leaf: str | None = None,
    dry_run: bool = False,
    idle_lookup: Callable[[int], dict[str, tuple[int, ...]]] | None = None,
) -> list[str]:
    """主动清理 agy / codex / claude 连接池中闲置的 AI HTTP/2 连接，
    防止下一轮长思考或流式请求复用半衰期连接撞上 Cloudflare 94s 空闲超时。"""
    get_conns = getattr(api, "get_connections", None)
    close_conn = getattr(api, "close_connection", None)
    if not callable(get_conns) or not callable(close_conn):
        return []
    try:
        payload = get_conns()
    except Exception:
        return []
    connections = payload.get("connections") if isinstance(payload, dict) else []
    if not isinstance(connections, list) or not connections:
        return []

    from .h2_keepalive import is_h2_keepalive_running

    keepalive_active = is_h2_keepalive_running(paths.state_dir)
    candidates: list[tuple[str, int, int, str, bool]] = []
    for item in connections:
        if not isinstance(item, dict):
            continue
        conn_id = str(item.get("id") or "")
        if not conn_id:
            continue
        raw_meta = item.get("metadata")
        meta = raw_meta if isinstance(raw_meta, dict) else {}
        host = str(meta.get("host") or "").lower()
        if host not in AI_STREAM_HOSTS:
            continue
        src_port = str(meta.get("sourcePort") or "")
        if not src_port.isdigit():
            continue
        try:
            upload = int(item.get("upload") or 0)
            download = int(item.get("download") or 0)
        except (TypeError, ValueError):
            continue
        chains = item.get("chains") or []
        chain_set = {str(part) for part in chains} if isinstance(chains, list) else set()
        if "H2-KEEPALIVE" in chain_set:
            continue
        leaf = str(chains[0]) if isinstance(chains, list) and chains else ""
        active_leaf: str | None
        if AI_CLAUDE_GROUP in chain_set and claude_leaf:
            active_leaf = claude_leaf
        elif AI_MANUAL_GROUP in chain_set and manual_leaf:
            active_leaf = manual_leaf
        else:
            active_leaf = current_leaf
        on_stale_leaf = bool(active_leaf and leaf and leaf != active_leaf)
        # 当本地 :7895 保活网关在线时，其出站腿以 SOCKS5 协议接入 mihomo（chains 不含 H2-KEEPALIVE），
        # 由网关自身通过 4.5s/35s H2·WS PING 维护连接池健康；严禁在当前活跃叶子上误杀其底层 Socks5 长连接。
        if keepalive_active and not on_stale_leaf and str(meta.get("type") or "").lower().startswith("socks5"):
            continue
        # 在当前活跃叶子上，仅主动回收 Gemini HTTP/2 连接池与轻量化轮询（upload < 18KB），
        # 绝不主动强杀活跃叶子上 codex / claude 的大包长连接（防止多步推理/工具调用间隙断流）
        if not on_stale_leaf and host not in GEMINI_STREAM_HOSTS and upload >= 18_000:
            continue
        candidates.append((conn_id, upload, download, src_port, on_stale_leaf))

    if not candidates:
        return []

    mixed_port = 7890
    try:
        cfg = read_config(paths)
        if isinstance(cfg, dict) and cfg.get("mixed-port"):
            mixed_port = int(cfg["mixed-port"])
    except Exception:
        mixed_port = 7890

    idle_map = _resolve_socket_idle_map(
        paths,
        connections,
        mixed_port,
        {src_port for _cid, _up, _down, src_port, _stale in candidates},
        idle_lookup=idle_lookup,
    )
    if not idle_map:
        return []

    reaped: list[str] = []
    for conn_id, upload, download, src_port, on_stale_leaf in candidates:
        unpacked = _unpack_socket_timings(idle_map.get(src_port), src_port)
        if unpacked is None:
            continue
        lastsnd_ms, lastrcv_ms, recv_q, send_q = unpacked
        if is_idle_completed_gemini_connection(
            upload,
            download,
            lastsnd_ms,
            lastrcv_ms,
            on_stale_leaf=on_stale_leaf,
            recv_q=recv_q,
            send_q=send_q,
        ):
            if not dry_run:
                try:
                    close_conn(conn_id)
                except Exception:
                    continue
            reaped.append(conn_id)
    return reaped


def has_active_ai_transfer(
    paths: AppPaths,
    api,
    group: str,
    current_leaf: str | None = None,
    *,
    idle_lookup: Callable[[int], dict[str, tuple[int, ...]]] | None = None,
) -> bool:
    """检测指定 AI 出口组当前是否正有大包上下文上传或活跃流式响应在进行中。

    当 codex 多线程并发上传 3~9MB 上下文或 agy 上传 1~4MB 轨迹时，5Mbps 公网上行会被持续打满
    20~45s（内核 Send-Q 堆积 1.5MB+），新发起的 5s 看门狗探针会排队超时而误判 `PROBE_DEAD`。
    若当前叶子上的 AI 连接已上传 `>= 50KB` 且内核 TCP 套接字在最近 `15s` 内仍有真实数据收发
    （`min(lastsnd_ms, lastrcv_ms) <= 15_000`），说明链路正在全力传输数据而非死节点，暂缓切流。
    """
    get_conns = getattr(api, "get_connections", None)
    if not callable(get_conns):
        return False
    try:
        payload = get_conns()
    except Exception:
        return False
    connections = payload.get("connections") if isinstance(payload, dict) else []
    if not isinstance(connections, list) or not connections:
        return False

    ports_to_check: list[tuple[str, int, int]] = []
    for item in connections:
        if not isinstance(item, dict) or not QueryService._connection_follows_ai_switch(item, group):
            continue
        chains = item.get("chains") or []
        leaf = str(chains[0]) if isinstance(chains, list) and chains else ""
        if (
            current_leaf
            and leaf
            and leaf != current_leaf
            and (is_static_iepl_node(current_leaf, paths) or is_static_iepl_node(leaf, paths))
        ):
            continue
        raw_meta = item.get("metadata")
        meta = raw_meta if isinstance(raw_meta, dict) else {}
        host = str(meta.get("host") or "").lower()
        if host not in AI_STREAM_HOSTS:
            continue
        src_port = str(meta.get("sourcePort") or "")
        if not src_port.isdigit():
            continue
        try:
            upload = int(item.get("upload") or 0)
            download = int(item.get("download") or 0)
        except (TypeError, ValueError):
            continue
        if upload >= 50_000:
            ports_to_check.append((src_port, upload, download))

    if not ports_to_check:
        return False

    mixed_port = 7890
    try:
        cfg = read_config(paths)
        if isinstance(cfg, dict) and cfg.get("mixed-port"):
            mixed_port = int(cfg["mixed-port"])
    except Exception:
        mixed_port = 7890

    idle_map = _resolve_socket_idle_map(
        paths,
        connections,
        mixed_port,
        {src_port for src_port, _up, _down in ports_to_check},
        idle_lookup=idle_lookup,
    )
    if not idle_map:
        return False

    for src_port, upload, download in ports_to_check:
        unpacked = _unpack_socket_timings(idle_map.get(src_port), src_port)
        if unpacked is None:
            continue
        lastsnd_ms, lastrcv_ms, recv_q, send_q = unpacked
        if is_inflight_ai_connection(
            upload,
            download,
            lastsnd_ms,
            lastrcv_ms,
            recv_q=recv_q,
            send_q=send_q,
        ):
            return True
    return False


def has_any_inflight_ai_connection(
    paths: AppPaths,
    api=None,
    *,
    idle_lookup: Callable[[int], dict[str, tuple[int, ...]]] | None = None,
    query_cls: type[Any] | None = None,
) -> bool:
    """检测任意 AI 策略组（AI-MANUAL / AI-GEMINI / AI-CLAUDE）是否存在正在上传、模型思考或流式输出中的活跃连接。
    用于拦截周期性 `cproxy render --apply` 与 `rebalance` 的破坏性 `PUT /configs?force=true` 热重载。
    """
    _ = query_cls
    if api is None:
        try:
            from ..backend.api import APIBackend

            api = APIBackend(paths)
        except Exception:
            return False
    return (
        has_active_ai_transfer(paths, api, AI_MANUAL_GROUP, idle_lookup=idle_lookup)
        or has_active_ai_transfer(paths, api, AI_GEMINI_GROUP, idle_lookup=idle_lookup)
        or has_active_ai_transfer(paths, api, AI_CLAUDE_GROUP, idle_lookup=idle_lookup)
    )
