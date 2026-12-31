"""AI 出口看门狗：对当前活跃出口做语义探测，连续失败即切到下一个好节点。

与 mihomo 的 fallback（测通用连通性 generate_204）互补：fallback 兜「节点彻底挂」，
本看门狗兜「节点通但 AI 用不了」（Gemini 地区门禁等）。语义判定由
`diagnostics.ai_target_verdict` 提供；连续失败阈值 + 硬冷却/驻留/熔断抗抖，状态持久化到
`ai-watch.json`（oneshot timer 跨轮恢复）。
"""
from __future__ import annotations

import json
import os
import re
import sys as sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..backend.runtime import AI_AUTO_GROUP, AI_CLAUDE_GROUP, AI_GEMINI_GROUP, AI_MANUAL_GROUP, delay_state
from ..config import (
    AppPaths,
    ai_claude_order_file,
    ai_gemini_order_file,
    ai_manual_order_file,
    ai_watch_state_file,
    conn_activity_state_file,
    read_config,
)
from .ai_watch_proc import (
    _STALE_AGY_EXE_RE as _STALE_AGY_EXE_RE,
)
from .ai_watch_proc import (
    STALE_AGY_IDLE_SECONDS as STALE_AGY_IDLE_SECONDS,
)
from .ai_watch_proc import (
    _ancestor_pids as _ancestor_pids,
)
from .ai_watch_proc import (
    _read_ppid_and_uid as _read_ppid_and_uid,
)
from .ai_watch_proc import (
    _unpack_socket_timings as _unpack_socket_timings,
)
from .ai_watch_proc import (
    get_local_proxy_socket_idle_ms as get_local_proxy_socket_idle_ms,
)
from .ai_watch_proc import (
    reap_stale_agy_processes as reap_stale_agy_processes,
)
from .diagnostics import (
    DEFAULT_AI_PROBE_TARGETS,
    DEFAULT_GEMINI_WEB_URL,
    DEFAULT_GOOGLE_GEO_URL,
    PROBE_DEAD,
    PROBE_GEO_BLOCKED,
    PROBE_OK,
    ai_target_verdict,
)
from .probe import (
    CLAUDE_BLOCKED_TTL_SECONDS,
    GEMINI_GEO_BLOCKED_TTL_SECONDS,
    STREAM_FRAGILE_TTL_SECONDS,
    _advisory_file_lock,
    _atomic_write_text,
    clear_claude_blocked_node,
    clear_gemini_geo_blocked_node,
    invalidate_probe_state_cache,
    is_claude_blocked,
    is_gemini_geo_blocked,
    is_iepl_node,
    is_static_iepl_node,
    probe_paths_context,
    record_claude_blocked_node,
    record_gemini_geo_blocked_node,
    resolve_current_leaf,
)
from .query import QueryService

_DEFAULT_AI_TARGET_VERDICT = ai_target_verdict

CONSECUTIVE_FAILURE_THRESHOLD = 2
COOLDOWN_SECONDS = 10 * 60
MIN_SWITCH_DWELL_SECONDS = 3 * 60
SWITCH_CIRCUIT_WINDOW_SECONDS = 10 * 60
SWITCH_CIRCUIT_THRESHOLD = 3
SWITCH_CIRCUIT_COOLDOWN_SECONDS = 10 * 60
# agy 自更新会把旧二进制重命名为 `agy.<ns>.old`（或进一步 unlink 成 `(deleted)`）。
# 闲置超过 30 分钟的 `.old` 进程仍会每 ~15s 轮询 daily-cloudcode-pa.googleapis.com，
# 抢占同账号流式配额导致活跃会话报 "There was a network issue connecting to the server"。

VERDICT_LABELS = {
    PROBE_OK: "ok",
    PROBE_GEO_BLOCKED: "geo_blocked",
    PROBE_DEAD: "dead",
    "missing_group": "未挂载",
}


@dataclass
class WatchGroupResult:
    group: str
    current: str | None
    verdict: str
    detail: str = ""
    switched: bool = False
    target: str | None = None


@dataclass
class WatchReport:
    results: list[WatchGroupResult] = field(default_factory=list)
    reaped_pids: list[int] = field(default_factory=list)
    reaped_connections: list[str] = field(default_factory=list)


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
) -> dict[str, tuple[int, ...]]:
    """优先使用本地代理端口的内核 TCP 时序；若任意候选端口缺失（如 TUN 模式入站），
    自动合并 `track_connections_idle_ms()` 的字节差分时序以防漏保护。"""
    raw_idle = get_local_proxy_socket_idle_ms(mixed_port)
    idle_map: dict[str, tuple[int, ...]] = dict(raw_idle) if isinstance(raw_idle, dict) else {}
    if not idle_map or any(port not in idle_map for port in candidate_ports):
        tracked = track_connections_idle_ms(paths, connections)
        for port, timings in tracked.items():
            if port not in idle_map:
                idle_map[port] = timings
    return idle_map


_MEM_CONN_ACTIVITY_LOCK = threading.Lock()
_MEM_CONN_ACTIVITY: dict[str, dict[str, float | int | str]] = {}


def _load_conn_activity(paths: AppPaths | None) -> dict[str, dict[str, float | int | str]]:
    if paths is None:
        with _MEM_CONN_ACTIVITY_LOCK:
            return {k: dict(v) for k, v in _MEM_CONN_ACTIVITY.items()}
    path = conn_activity_state_file(paths)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
    except (OSError, ValueError):
        pass
    return {}


def _save_conn_activity(paths: AppPaths | None, data: dict[str, dict[str, float | int | str]]) -> None:
    with _MEM_CONN_ACTIVITY_LOCK:
        _MEM_CONN_ACTIVITY.clear()
        _MEM_CONN_ACTIVITY.update(data)
    if paths is None:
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

    _save_conn_activity(paths, next_map)
    return idle_by_port


def sample_connections_activity(
    paths: AppPaths,
    api=None,
    *,
    now: float | None = None,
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


def has_any_inflight_ai_connection(paths: AppPaths, api=None) -> bool:
    """检测任意 AI 策略组（AI-MANUAL / AI-GEMINI / AI-CLAUDE）是否存在正在上传、模型思考或流式输出中的活跃连接。
    用于拦截周期性 `cproxy render --apply` 与 `rebalance` 的破坏性 `PUT /configs?force=true` 热重载。
    """
    if api is None:
        try:
            from ..backend.api import APIBackend

            api = APIBackend(paths)
        except Exception:
            return False
    return (
        has_active_ai_transfer(paths, api, AI_MANUAL_GROUP)
        or has_active_ai_transfer(paths, api, AI_GEMINI_GROUP)
        or has_active_ai_transfer(paths, api, AI_CLAUDE_GROUP)
    )


DEFAULT_CLOUDCODE_URL = "https://daily-cloudcode-pa.googleapis.com"


def _watch_urls(paths: AppPaths, group: str) -> tuple[str, ...]:
    """AI-MANUAL 测 ChatGPT Web + OpenAI API，AI-GEMINI 测 Gemini API + Cloud Code + Google Geo + Gemini Web，
    AI-CLAUDE 测 Anthropic Messages API（区分正常 405/401 与 403/WAF/地区拦截）。
    """
    config = read_config(paths)
    if group == AI_GEMINI_GROUP:
        primary = str(config.get("ai-gemini-api-url") or DEFAULT_AI_PROBE_TARGETS[2][1])
        secondary = str(config.get("ai-cloudcode-url") or DEFAULT_CLOUDCODE_URL)
        geo_url = str(config.get("ai-google-geo-url") or DEFAULT_GOOGLE_GEO_URL)
        web_url = str(config.get("ai-gemini-web-url") or DEFAULT_GEMINI_WEB_URL)
        urls: list[str] = []
        for candidate in (primary, secondary, geo_url, web_url):
            if candidate and candidate not in urls:
                urls.append(candidate)
        return tuple(urls)
    if group == AI_CLAUDE_GROUP:
        claude_url = str(config.get("ai-claude-api-url") or DEFAULT_AI_PROBE_TARGETS[3][1])
        return (claude_url,)
    primary = str(config.get("ai-chatgpt-url") or DEFAULT_AI_PROBE_TARGETS[0][1])
    secondary = str(config.get("ai-openai-api-url") or DEFAULT_AI_PROBE_TARGETS[1][1])
    return (primary, secondary) if primary != secondary else (primary,)


def _watch_url(paths: AppPaths, group: str) -> str:
    return _watch_urls(paths, group)[0]


_WATCH_STATE_LOCK = threading.RLock()


def _load_state(paths: AppPaths) -> dict:
    with _WATCH_STATE_LOCK:
        try:
            data = json.loads(ai_watch_state_file(paths).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}


def _merge_timestamp_map(
    disk_raw: Any,
    state_raw: Any,
    cleared: dict[str, float] | None = None,
) -> dict[str, float]:
    merged: dict[str, float] = {}
    if isinstance(disk_raw, dict):
        for k, v in disk_raw.items():
            if k and isinstance(v, (int, float)):
                merged[str(k)] = float(v)
    if isinstance(state_raw, dict):
        for k, v in state_raw.items():
            if k and isinstance(v, (int, float)):
                key = str(k)
                merged[key] = max(merged.get(key, 0.0), float(v))
    if cleared:
        for k, cleared_at in cleared.items():
            existing_ts = merged.get(k)
            if existing_ts is not None and existing_ts <= cleared_at:
                merged.pop(k, None)
    return merged


def _save_state(
    paths: AppPaths,
    state: dict,
    *,
    cleared_geo_blocked: dict[str, float] | None = None,
    cleared_claude_blocked: dict[str, float] | None = None,
    cleared_stream_fragile: dict[str, float] | None = None,
    clear_shared_circuit: bool = False,
    now: float | None = None,
) -> None:
    path = ai_watch_state_file(paths)
    lock_path = path.with_name(f"{path.name}.lock")
    ts_now = time.time() if now is None else now
    with _WATCH_STATE_LOCK, _advisory_file_lock(lock_path):
        disk: dict[str, Any] = {}
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    disk = loaded
            except (OSError, ValueError):
                disk = {}

        merged: dict[str, Any] = dict(disk)
        for k, v in state.items():
            if k == "gemini_geo_blocked":
                merged[k] = _merge_timestamp_map(disk.get(k), v, cleared_geo_blocked)
            elif k == "gemini_geo_log_blocked":
                merged[k] = _merge_timestamp_map(disk.get(k), v, None)
            elif k == "claude_blocked":
                merged[k] = _merge_timestamp_map(disk.get(k), v, cleared_claude_blocked)
            elif k == "stream_fragile":
                merged[k] = _merge_timestamp_map(disk.get(k), v, cleared_stream_fragile)
            elif k == "last_rebalance_ts":
                merged[k] = max(float(disk.get(k) or 0.0), float(v or 0.0))
            elif k == "shared_circuit_open_until":
                merged[k] = max(float(disk.get(k) or 0.0), float(v or 0.0))
            elif k in ("rebalance_runs", "watch_runs", "total_switches", "total_reaped_connections"):
                merged[k] = max(int(disk.get(k) or 0), int(v or 0))
            elif k == "last_verdicts" and isinstance(v, dict) and isinstance(disk.get(k), dict):
                merged[k] = {**disk[k], **v}
            elif (
                k in (AI_MANUAL_GROUP, AI_GEMINI_GROUP, AI_CLAUDE_GROUP)
                and isinstance(v, dict)
                and isinstance(disk.get(k), dict)
            ):
                disk_gs = disk[k]
                merged_gs = dict(v)
                disk_switch = float(disk_gs.get("last_switch_ts") or 0.0)
                cur_switch = float(merged_gs.get("last_switch_ts") or 0.0)
                if disk_switch > cur_switch:
                    merged_gs["last_switch_ts"] = disk_switch
                    if disk_gs.get("last_active"):
                        merged_gs["last_active"] = disk_gs["last_active"]
                circuit_until = max(
                    float(merged_gs.get("circuit_open_until") or 0.0),
                    float(disk_gs.get("circuit_open_until") or 0.0),
                )
                if circuit_until > ts_now:
                    merged_gs["circuit_open_until"] = circuit_until
                else:
                    merged_gs.pop("circuit_open_until", None)
                history = set(_recent_switches(merged_gs, ts_now))
                history.update(_recent_switches(disk_gs, ts_now))
                if history or "switch_history" in merged_gs:
                    merged_gs["switch_history"] = sorted(history)
                merged[k] = merged_gs
            else:
                merged[k] = v

        if clear_shared_circuit and "shared_circuit_open_until" not in state:
            merged.pop("shared_circuit_open_until", None)
        if cleared_geo_blocked and "gemini_geo_blocked" not in state and "gemini_geo_blocked" in disk:
            merged["gemini_geo_blocked"] = _merge_timestamp_map(disk.get("gemini_geo_blocked"), None, cleared_geo_blocked)
        if cleared_claude_blocked and "claude_blocked" not in state and "claude_blocked" in disk:
            merged["claude_blocked"] = _merge_timestamp_map(disk.get("claude_blocked"), None, cleared_claude_blocked)
        if cleared_stream_fragile and "stream_fragile" not in state and "stream_fragile" in disk:
            merged["stream_fragile"] = _merge_timestamp_map(disk.get("stream_fragile"), None, cleared_stream_fragile)

        _atomic_write_text(path, json.dumps(merged, ensure_ascii=False), mode=0o600)
        invalidate_probe_state_cache()


def _prune_cooldown(gs: dict, now: float) -> dict[str, float]:
    raw = gs.get("cooldown")
    if not isinstance(raw, dict):
        gs["cooldown"] = {}
        return gs["cooldown"]
    pruned: dict[str, float] = {}
    for k, v in raw.items():
        if not k:
            continue
        try:
            ts = float(v)
        except (TypeError, ValueError):
            continue
        if (now - ts) < COOLDOWN_SECONDS:
            pruned[str(k)] = ts
    gs["cooldown"] = pruned
    return pruned


def _group_state(state: dict, group: str) -> dict:
    item = state.get(group)
    if not isinstance(item, dict):
        item = {}
        state[group] = item
    item.setdefault("fail_node", None)
    item.setdefault("fail_count", 0)
    item.setdefault("cooldown", {})
    return item


def _recent_switches(gs: dict, now: float) -> list[float]:
    return [
        float(ts)
        for ts in gs.get("switch_history", [])
        if isinstance(ts, (int, float)) and 0 <= now - float(ts) < SWITCH_CIRCUIT_WINDOW_SECONDS
    ]


def _record_group_switch(gs: dict, now: float) -> None:
    history = _recent_switches(gs, now)
    history.append(now)
    gs["switch_history"] = history
    gs["last_switch_ts"] = now
    if len(history) >= SWITCH_CIRCUIT_THRESHOLD:
        gs["circuit_open_until"] = now + SWITCH_CIRCUIT_COOLDOWN_SECONDS


def _shared_failure_active(state: dict, now: float) -> bool:
    if float(state.get("shared_circuit_open_until") or 0.0) > now:
        return True
    for group in (AI_MANUAL_GROUP, AI_GEMINI_GROUP):
        gs = state.get(group)
        if not isinstance(gs, dict) or gs.get("last_verdict") != PROBE_DEAD or int(gs.get("fail_count") or 0) < 1:
            return False
    return True


def _group_switch_block_reason(state: dict, group: str, now: float) -> str:
    gs = state.get(group)
    if not isinstance(gs, dict):
        return ""
    if float(gs.get("circuit_open_until") or 0.0) > now:
        return "switch_circuit"
    last_switch = float(gs.get("last_switch_ts") or 0.0)
    if last_switch > 0 and now - last_switch < MIN_SWITCH_DWELL_SECONDS:
        return "switch_dwell"
    return ""


def automatic_switch_block_reason(paths: AppPaths, group: str, *, now: float) -> str:
    state = _load_state(paths)
    if _shared_failure_active(state, now):
        return "shared_failure_circuit"
    return _group_switch_block_reason(state, group, now)


def record_external_automatic_switch(
    paths: AppPaths,
    group: str,
    target: str | None = None,
    *,
    now: float | None = None,
) -> None:
    ts_now = time.time() if now is None else now
    path = ai_watch_state_file(paths)
    lock_path = path.with_name(f"{path.name}.lock")
    with _WATCH_STATE_LOCK, _advisory_file_lock(lock_path):
        state: dict[str, Any] = {}
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    state = loaded
            except (OSError, ValueError):
                state = {}
        gs = _group_state(state, group)
        _record_group_switch(gs, ts_now)
        if target:
            gs["last_active"] = target
        _atomic_write_text(path, json.dumps(state, ensure_ascii=False), mode=0o600)
        invalidate_probe_state_cache()


def reset_watch_circuits_for_profile_switch(paths: AppPaths) -> None:
    """切换机场订阅后清空旧机场遗留的熔断、退避与失败计数，避免新订阅被旧状态拖住。"""
    path = ai_watch_state_file(paths)
    lock_path = path.with_name(f"{path.name}.lock")
    with _WATCH_STATE_LOCK, _advisory_file_lock(lock_path):
        if not path.exists():
            return
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(loaded, dict):
            return
        loaded.pop("shared_circuit_open_until", None)
        for grp in (AI_MANUAL_GROUP, AI_GEMINI_GROUP, AI_CLAUDE_GROUP):
            gs = loaded.get(grp)
            if not isinstance(gs, dict):
                continue
            for key in ("circuit_open_until", "last_switch_ts", "switch_history", "fail_node", "fail_count", "cooldown"):
                gs.pop(key, None)
        _atomic_write_text(path, json.dumps(loaded, ensure_ascii=False), mode=0o600)
        invalidate_probe_state_cache()


_AGY_GLOG_PREFIX = (
    r"^(?:(?:ERROR|WARNING):\s+logging\s+before\s+google\.Init:\s+)?[IWE](\d{2})(\d{2})\s+(\d{2}):(\d{2}):(\d{2})\.(\d+)\s+"
)
_AGY_WARN_ERR_PREFIX = (
    r"^(?:(?:ERROR|WARNING):\s+logging\s+before\s+google\.Init:\s+)?[WE](\d{2})(\d{2})\s+(\d{2}):(\d{2}):(\d{2})\.(\d+)\s+"
)
_AGY_RETRY_FAIL_RE = re.compile(
    _AGY_GLOG_PREFIX
    + r"\d+\s+run\.go:\d+\]\s+Run:\s+attempt\s+(\d+)\s+failed\s+\((.+?)\),\s+retrying\s+in\b"
)
_AGY_EXEC_TRANSPORT_FAIL_RE = re.compile(
    _AGY_WARN_ERR_PREFIX
    + r"\d+\s+errorreport\.go:\d+\]\s+agent\s+executor\s+error:\s+(?:generating\s+and\s+executing:\s+)?"
    + r'.*?(request\s+failed:\s+Post\s+"https://[^"]*googleapis\.com/[^"]*":\s+.+)$',
    re.IGNORECASE,
)
_AGY_EXEC_TRANSPORT_MARKERS = (
    "clientconn.close",
    "unexpected eof",
    ": eof",
    "bad record mac",
    "tls handshake",
    "connection reset",
    "forcibly closed",
    "wsarecv",
    "i/o timeout",
    "io timeout",
)
# 仅匹配 [WE] 级别且来自 RPC/执行器/状态轮询/AICode 源码
# （errorreport.go / code_assist_client.go / poll.go / run.go / aicode*.go）的真实地区报错，
# 严格排除 I 级别及 input_loop.go（避免用户在对话框粘贴报错文本被误判为真实门禁触发）。
_AGY_GEO_BLOCK_RE = re.compile(
    _AGY_WARN_ERR_PREFIX
    + r"\d+\s+(errorreport|code_assist_client|poll|run|aicode(?:_[a-z0-9]+)?)\.go:\d+\]\s+(.*(?:"
    + r"User location is not supported for the API use"
    + r"|LOCATION_NOT_ELIGIBLE"
    + r"|Your location is not eligible for this service"
    + r").*)$",
    re.IGNORECASE,
)
_AGY_DETECTED_LOC_RE = re.compile(
    r"(?:\bdetected_location:([A-Z]{2,3})\b|\bDetected\s+location:\s*([A-Z]{2,3})\b)"
)
AGY_LOG_WINDOW_SECONDS = 180.0


def _resolve_user_home_from_paths(paths: AppPaths) -> Path:
    if paths.state_dir.parent.name == "state" and paths.state_dir.parent.parent.name == ".local":
        return paths.state_dir.parent.parent.parent
    if (
        paths.state_dir.parent.name == "state"
        and paths.state_dir.parent.parent.name.lower() == "local"
        and paths.state_dir.parent.parent.parent.name.lower() == "appdata"
    ):
        return paths.state_dir.parent.parent.parent.parent
    return paths.state_dir.parent.parent


def default_agy_log_dir(paths: AppPaths) -> Path:
    return _resolve_user_home_from_paths(paths) / ".gemini" / "antigravity-cli" / "log"


def _discover_agy_log_files(log_dir: Path | None) -> list[Path]:
    if log_dir is None:
        return []
    search_dirs: list[Path] = []
    if log_dir.is_dir():
        search_dirs.append(log_dir)
    if (
        log_dir.name == "log"
        and log_dir.parent.name == "antigravity-cli"
        and not os.environ.get("PYTEST_CURRENT_TEST")
    ):
        home = log_dir.parent.parent.parent
        for extra in (
            home / "AppData" / "Roaming" / "Antigravity" / "logs",
            home / ".config" / "Antigravity" / "logs",
            home / "Library" / "Application Support" / "Antigravity" / "logs",
        ):
            if extra.is_dir() and extra not in search_dirs:
                search_dirs.append(extra)
    found: list[Path] = []
    for d in search_dirs:
        try:
            found.extend(d.glob("cli-*.log"))
            found.extend(d.glob("language_server*.log"))
        except OSError:
            continue
    with_mtime: list[tuple[float, str, Path]] = []
    for p in found:
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        with_mtime.append((mtime, p.name, p))
    with_mtime.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in with_mtime]


_AGY_GLOG_TS_RE = re.compile(_AGY_GLOG_PREFIX)


def _parse_glog_timestamp(line: str, local_now: time.struct_time) -> float | None:
    m = _AGY_GLOG_TS_RE.match(line)
    if not m:
        return None
    month, day, hour, minute, sec, usec = m.groups()
    year = local_now.tm_year
    if int(month) == 12 and local_now.tm_mon == 1:
        year -= 1
    try:
        struct_t = time.strptime(
            f"{year:04d}-{int(month):02d}-{int(day):02d} {int(hour):02d}:{int(minute):02d}:{int(sec):02d}",
            "%Y-%m-%d %H:%M:%S",
        )
        return time.mktime(struct_t) + int(usec[:6].ljust(6, "0")) / 1_000_000.0
    except ValueError:
        return None


def detect_recent_agy_retry_failure(
    log_dir: Path | None,
    *,
    now: float | None = None,
    window_seconds: float = AGY_LOG_WINDOW_SECONDS,
    since_ts: float = 0.0,
) -> tuple[bool, float, str]:
    """扫描所有近期活跃的 agy `cli-*.log` 与 Antigravity IDE `language_server*.log` 尾部，
    检测 `run.go` 是否刚出现流式重试失败。

    当同一台机器同时开启多个 agy 终端会话或桌面端 IDE 时，后台遥测（如 `listExperiments`）
    会不断刷新各日志文件的 mtime；若只看 `logs[-1]` 会漏掉另一会话里正在发生的连续 EOF 重试。
    这里扫描全部近期更新过的日志文件（最多取最近 10 个），返回最新的一次失败事件；
    同时记录任一会话收到 `streamGenerateContent` `ResponseID` 的最新成功时间戳——若在失败事件
    之后已有任一会话建连成功，说明当前出口节点本身存活，不因单会话滞后重试而切走全局节点。
    """
    ts_now = time.time() if now is None else now
    logs = _discover_agy_log_files(log_dir)
    if not logs:
        return False, since_ts, ""

    local_now = time.localtime(ts_now)
    newest_success_ts = 0.0
    candidates: list[tuple[float, int, str]] = []

    for log_path in reversed(logs[-10:]):
        try:
            with log_path.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 262144), os.SEEK_SET)
                tail = fh.read().decode("utf-8", errors="replace")
        except OSError:
            continue

        is_shared_ls_log = log_path.name.startswith("language_server")
        seen_fail_in_file = False
        latest_ok_ts_in_file: float | None = None
        stop_retry_scan = False
        file_candidate: tuple[float, int, str] | None = None
        fallback_candidate: tuple[float, int, str] | None = None
        lines = tail.splitlines()
        for idx in range(len(lines) - 1, -1, -1):
            stripped = lines[idx].strip()
            if "streamGenerateContent" in stripped and "ResponseID:" in stripped:
                if not seen_fail_in_file:
                    ok_ts = _parse_glog_timestamp(stripped, local_now)
                    if ok_ts is not None:
                        if ok_ts > newest_success_ts:
                            newest_success_ts = ok_ts
                        if latest_ok_ts_in_file is None or ok_ts > latest_ok_ts_in_file:
                            latest_ok_ts_in_file = ok_ts
                    if not is_shared_ls_log:
                        # 独立 cli-*.log 会话在更晚时间点已成功收到响应头，不因更早前的 attempt 失败切流
                        break
                    stop_retry_scan = True
                continue
            m_exec = _AGY_EXEC_TRANSPORT_FAIL_RE.match(stripped)
            if m_exec:
                month, day, hour, minute, sec, usec, exec_reason = m_exec.groups()
                exec_lower = exec_reason.lower()
                if "context canceled" not in exec_lower and any(
                    mk in exec_lower for mk in _AGY_EXEC_TRANSPORT_MARKERS
                ):
                    seen_fail_in_file = True
                    year = local_now.tm_year
                    if int(month) == 12 and local_now.tm_mon == 1:
                        year -= 1
                    try:
                        struct_t = time.strptime(
                            f"{year:04d}-{int(month):02d}-{int(day):02d} {int(hour):02d}:{int(minute):02d}:{int(sec):02d}",
                            "%Y-%m-%d %H:%M:%S",
                        )
                        event_ts = time.mktime(struct_t) + int(usec[:6].ljust(6, "0")) / 1_000_000.0
                    except ValueError:
                        continue
                    if (
                        stop_retry_scan
                        and latest_ok_ts_in_file is not None
                        and (latest_ok_ts_in_file - event_ts) >= 18.0
                    ):
                        break
                    prev_ok_ts_exec: float | None = None
                    for prev_idx in range(idx - 1, max(-1, idx - 80), -1):
                        prev_stripped = lines[prev_idx].strip()
                        if "streamGenerateContent" in prev_stripped and "ResponseID:" in prev_stripped:
                            prev_ok_ts_exec = _parse_glog_timestamp(prev_stripped, local_now)
                            break
                    if prev_ok_ts_exec is not None and 55.0 <= (event_ts - prev_ok_ts_exec) <= 180.0:
                        break
                    if event_ts <= since_ts:
                        break
                    age = ts_now - event_ts
                    if -5.0 <= age <= window_seconds:
                        file_candidate = (event_ts, 4, f"attempt 4: {exec_reason}")
                    break
                continue
            m = _AGY_RETRY_FAIL_RE.match(stripped)
            if not m:
                continue
            seen_fail_in_file = True
            month, day, hour, minute, sec, usec, attempt, reason = m.groups()
            reason_lower = reason.lower()
            attempt_num = int(attempt)
            if stop_retry_scan and attempt_num < 4 and "bad record mac" not in reason_lower:
                break
            # stream reading error: unexpected EOF 在低重试次数（attempt <= 3）说明节点已建连成功，
            # 仅单次长流中途断流，不切走以免打断其它活跃会话；但若连续达到 attempt >= 4 仍反复中途断流，必须自愈切流。
            if "stream reading error" in reason_lower and attempt_num < 4:
                break
            is_high_stream_eof = attempt_num == 6 and "stream reading error" in reason_lower
            if attempt_num not in (3, 4) and "bad record mac" not in reason_lower and not is_high_stream_eof:
                continue
            year = local_now.tm_year
            if int(month) == 12 and local_now.tm_mon == 1:
                year -= 1
            try:
                struct_t = time.strptime(
                    f"{year:04d}-{int(month):02d}-{int(day):02d} {int(hour):02d}:{int(minute):02d}:{int(sec):02d}",
                    "%Y-%m-%d %H:%M:%S",
                )
                event_ts = time.mktime(struct_t) + int(usec[:6].ljust(6, "0")) / 1_000_000.0
            except ValueError:
                continue
            if (
                stop_retry_scan
                and latest_ok_ts_in_file is not None
                and (latest_ok_ts_in_file - event_ts) >= 18.0
            ):
                break
            is_post_eof = "streamgeneratecontent" in reason_lower and reason_lower.endswith(": eof")
            if "stream reading error" in reason_lower or is_post_eof:
                prev_ok_ts: float | None = None
                prev_fail_ts: float | None = None
                for prev_idx in range(idx - 1, max(-1, idx - 80), -1):
                    prev_stripped = lines[prev_idx].strip()
                    if _AGY_RETRY_FAIL_RE.match(prev_stripped):
                        prev_fail_ts = _parse_glog_timestamp(prev_stripped, local_now)
                        break
                    if "streamGenerateContent" in prev_stripped and "ResponseID:" in prev_stripped:
                        prev_ok_ts = _parse_glog_timestamp(prev_stripped, local_now)
                        break
                # 若本轮重试在收到 HTTP 200 ResponseID 后已持续流式等待 >= 55s（或 Post EOF 距上一轮失败重试已持续 >= 65s），
                # 说明出口节点链路完全正常且已越过 50s IEPL 闲置阈值，系模型单次生成超大 write_file/edit_file
                # 工具调用参数触发上游 ~80s VLESS connIdle 静默读上限；切节点无法突破该上限且会误伤并发会话与污染 1X 节点池。
                if (prev_ok_ts is not None and 55.0 <= (event_ts - prev_ok_ts) <= 180.0) or (
                    is_post_eof and prev_fail_ts is not None and 65.0 <= (event_ts - prev_fail_ts) <= 180.0
                ):
                    break
            if event_ts <= since_ts:
                break
            age = ts_now - event_ts
            if -5.0 <= age <= window_seconds:
                if is_high_stream_eof and "bad record mac" not in reason_lower:
                    if fallback_candidate is None:
                        fallback_candidate = (event_ts, attempt_num, f"attempt {attempt_num}: {reason}")
                    continue
                file_candidate = (event_ts, attempt_num, f"attempt {attempt_num}: {reason}")
            break
        if file_candidate is not None:
            candidates.append(file_candidate)
        elif fallback_candidate is not None:
            candidates.append(fallback_candidate)

    max_seen_ts = max([since_ts] + [c[0] for c in candidates])
    triggered = [
        c
        for c in candidates
        if c[1] >= 4 or "bad record mac" in c[2].lower() or c[0] > newest_success_ts
    ]
    if triggered:
        best = max(
            triggered,
            key=lambda c: (1 if (c[1] >= 4 or "bad record mac" in c[2].lower()) else 0, c[0]),
        )
        return True, best[0], best[2]
    return False, max_seen_ts, ""


def detect_recent_agy_geo_block(
    log_dir: Path | None,
    *,
    now: float | None = None,
    window_seconds: float = AGY_LOG_WINDOW_SECONDS,
    since_ts: float = 0.0,
) -> tuple[bool, float, str]:
    """扫描近期活跃的 agy `cli-*.log` 与 IDE `language_server*.log` 尾部，检测 Google 地区限制报错。

    覆盖两类真实触发源（严格限定 `[WE]` 级别与 `errorreport.go` / `code_assist_client.go` / `poll.go` / `run.go` / `aicode*.go`，
    绝不匹配 `I` 级别或 `input_loop.go` 用户输入文本）：
    1. 用户请求报错：`FAILED_PRECONDITION (code 400): User location is not supported for the API use.`
    2. 后台每 ~60s 静默轮询：`AICode FetchConfig failed ... LOCATION_NOT_ELIGIBLE ... detected_location:CN`
       （含 Antigravity v2.42+ 拆分出的 `aicode_fallback.go` / `aicode_scope.go`；即便用户尚未发消息，
       也能在 1 分钟内捕获“送中”出口并提前切走）。
    若单会话 `cli-*.log` 在报错之后已有更新的 `streamGenerateContent` `ResponseID`，说明出口已恢复；
    而在共享 `language_server*.log` 中，多对话及非受限后台模型会持续写入 `ResponseID`，30s 窗口内不遮蔽真实地区报错。
    """
    ts_now = time.time() if now is None else now
    logs = _discover_agy_log_files(log_dir)
    if not logs:
        return False, since_ts, ""

    local_now = time.localtime(ts_now)
    newest_success_ts = 0.0
    candidates: list[tuple[float, str, bool]] = []

    for log_path in reversed(logs[-10:]):
        try:
            with log_path.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 262144), os.SEEK_SET)
                tail = fh.read().decode("utf-8", errors="replace")
        except OSError:
            continue

        is_shared_ls_log = log_path.name.startswith("language_server")
        seen_geo_in_file = False
        lines = tail.splitlines()
        for idx in range(len(lines) - 1, -1, -1):
            stripped = lines[idx].strip()
            if "streamGenerateContent" in stripped and "ResponseID:" in stripped:
                ok_ts = _parse_glog_timestamp(stripped, local_now)
                if ok_ts is not None and ok_ts > newest_success_ts:
                    newest_success_ts = ok_ts
                if not is_shared_ls_log and not seen_geo_in_file:
                    break
                continue
            m = _AGY_GEO_BLOCK_RE.match(stripped)
            if not m:
                continue
            seen_geo_in_file = True
            month, day, hour, minute, sec, usec, src_file, msg = m.groups()
            year = local_now.tm_year
            if int(month) == 12 and local_now.tm_mon == 1:
                year -= 1
            try:
                struct_t = time.strptime(
                    f"{year:04d}-{int(month):02d}-{int(day):02d} {int(hour):02d}:{int(minute):02d}:{int(sec):02d}",
                    "%Y-%m-%d %H:%M:%S",
                )
                event_ts = time.mktime(struct_t) + int(usec[:6].ljust(6, "0")) / 1_000_000.0
            except ValueError:
                continue
            if event_ts <= since_ts:
                break
            age = ts_now - event_ts
            if -5.0 <= age <= window_seconds:
                loc_m = _AGY_DETECTED_LOC_RE.search(msg)
                loc_code = (loc_m.group(1) or loc_m.group(2)) if loc_m else None
                msg_lc = msg.lower()
                if "location_not_eligible" in msg_lc or "not eligible for this service" in msg_lc:
                    reason = (
                        f"LOCATION_NOT_ELIGIBLE (detected_location={loc_code})"
                        if loc_code
                        else "LOCATION_NOT_ELIGIBLE"
                    )
                else:
                    reason = (
                        f"400 User location is not supported (detected_location={loc_code})"
                        if loc_code
                        else "400 User location is not supported"
                    )
                # 共享 language_server*.log 中并发会话与非受限模型（如 flash-lite/标题摘要）共用同一日志；
                # 30s 内的 ResponseID 不得遮蔽刚发生的真实地区封锁报错（errorreport / poll / aicode_fallback 等）。
                bypass_flash_lite_ok = is_shared_ls_log
                candidates.append((event_ts, reason, bypass_flash_lite_ok))
            break

    max_seen_ts = max([since_ts] + [c[0] for c in candidates])
    triggered = [
        c
        for c in candidates
        if c[0] > newest_success_ts or (c[2] and (newest_success_ts - c[0]) < 30.0)
    ]
    if triggered:
        best = max(triggered, key=lambda c: c[0])
        return True, best[0], best[1]
    return False, max_seen_ts, ""


_CODEX_RETRIES_RE = re.compile(r"\bretries=(\d+)\b")
_CODEX_SAMPLING_ERR_RE = re.compile(r"\bsampling_error=(.+)$")
_CODEX_CONN_ERR_RE = re.compile(r"\berror=(.+?)(?:\s+retry_delay=|$)")
_CODEX_RETRY_DELAY_RE = re.compile(r"\bretry_delay=(\d+(?:\.\d+)?)s\b")


def default_codex_log_dir(paths: AppPaths) -> Path:
    return _resolve_user_home_from_paths(paths) / ".codex"


def detect_recent_codex_retry_failure(
    codex_dir: Path | None,
    *,
    now: float | None = None,
    window_seconds: float = AGY_LOG_WINDOW_SECONDS,
    since_ts: float = 0.0,
) -> tuple[bool, float, str]:
    """扫描近期活跃的 `~/.codex/logs_*.sqlite` 尾部，检测 Codex 是否刚出现流式断连或发包重试失败。

    使用只读 URI 模式（`mode=ro`）与主键尾部窗口（`id > max(id) - 500`）做亚毫秒级查询，
    绝不阻塞或争用正在运行的 codex 进程写锁；若在失败事件之后已有新的 `stream_events_utils`
    成功事件，说明当前出口已恢复推流，不误切节点。
    """
    if codex_dir is None or not codex_dir.is_dir():
        return False, since_ts, ""
    import sqlite3

    ts_now = time.time() if now is None else now
    db_entries: list[tuple[float, str, Path]] = []
    try:
        raw_dbs = list(codex_dir.glob("logs_*.sqlite"))
    except OSError:
        return False, since_ts, ""
    for p in raw_dbs:
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        db_entries.append((mtime, p.name, p))
    db_entries.sort(key=lambda item: (item[0], item[1]))
    dbs = [item[2] for item in db_entries]
    if not dbs:
        return False, since_ts, ""

    newest_success_ts = 0.0
    candidates: list[tuple[float, int, str]] = []

    for db_path in reversed(dbs[-2:]):
        try:
            conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.5)
            try:
                cur = conn.cursor()
                cur.execute(
                    "SELECT ts, ts_nanos, target, feedback_log_body FROM logs "
                    "WHERE id > (SELECT coalesce(max(id), 0) - 3000 FROM logs) "
                    "AND target IN ("
                    "'codex_core::responses_retry', "
                    "'codex_core::stream_events_utils', "
                    "'codex_api::endpoint::responses_websocket', "
                    "'codex_code_mode::timing', "
                    "'codex_http_client::client'"
                    ") "
                    "ORDER BY id DESC"
                )
                rows = cur.fetchall()
            finally:
                conn.close()
        except Exception:
            continue

        ws_fail_events: list[tuple[float, str]] = []
        for idx, (raw_ts, raw_nanos, target, body) in enumerate(rows):
            try:
                event_ts = float(raw_ts) + float(raw_nanos or 0) / 1_000_000_000.0
            except (TypeError, ValueError):
                continue
            text = str(body or "")
            if (
                target in ("codex_core::stream_events_utils", "codex_code_mode::timing")
                or (
                    target == "codex_api::endpoint::responses_websocket"
                    and "successfully connected" in text
                )
                or (
                    target == "codex_http_client::client"
                    and "Request completed" in text
                    and "status=200 OK" in text
                    and "/backend-api/codex/responses" in text
                )
            ):
                if event_ts > newest_success_ts:
                    newest_success_ts = event_ts
                continue
            if target == "codex_http_client::client":
                continue
            if (
                target == "codex_api::endpoint::responses_websocket"
                and "failed to connect to websocket:" in text
            ):
                if event_ts <= since_ts:
                    continue
                age = ts_now - event_ts
                if -5.0 <= age <= window_seconds:
                    ws_err = text.split(", url:", 1)[0].strip()
                    ws_fail_events.append((event_ts, ws_err))
                continue
            if target != "codex_core::responses_retry":
                continue
            text_lower = text.lower()
            if (
                "stream disconnected before completion" in text_lower
                and "error sending request" not in text_lower
                and "tls handshake" not in text_lower
            ):
                prev_ws_ok_ts: float | None = None
                prev_retry_ts: float | None = None
                for older_idx in range(idx + 1, min(len(rows), idx + 50)):
                    o_ts, o_nanos, o_target, o_body = rows[older_idx]
                    try:
                        older_event_ts = float(o_ts) + float(o_nanos or 0) / 1_000_000_000.0
                    except (TypeError, ValueError):
                        continue
                    o_text = str(o_body or "")
                    if (
                        o_target == "codex_api::endpoint::responses_websocket"
                        and "successfully connected" in o_text
                    ):
                        prev_ws_ok_ts = older_event_ts
                        break
                    if o_target == "codex_core::responses_retry":
                        prev_retry_ts = older_event_ts
                        break
                # 若 WebSocket 握手 (status=101) 成功后已持续等待 55~180s 才发生断流（如 360k+ 超大上下文非增量上传后
                # 模型长思考 / remote compaction v2 触发上游 72~81s 静默读超时 / 10054），说明代理节点本身连通性完全正常；
                # 盲目切流并 drop_connections 只会误杀所有并发会话与污染 1X 节点池。
                if (prev_ws_ok_ts is not None and 55.0 <= (event_ts - prev_ws_ok_ts) <= 180.0) or (
                    prev_retry_ts is not None and 65.0 <= (event_ts - prev_retry_ts) <= 180.0
                ):
                    break
            if event_ts <= since_ts:
                break
            age = ts_now - event_ts
            if not (-5.0 <= age <= window_seconds):
                continue
            if "stream connection failed" in text:
                m_err = _CODEX_CONN_ERR_RE.search(text)
                err_msg = m_err.group(1).strip() if m_err else "stream connection failed"
                m_delay = _CODEX_RETRY_DELAY_RE.search(text)
                if m_delay:
                    delay_s = float(m_delay.group(1))
                    if delay_s < 8.0:
                        retries_num = 1
                    elif delay_s < 18.0:
                        retries_num = 2
                    elif delay_s < 35.0:
                        retries_num = 3
                    else:
                        retries_num = 4
                else:
                    retries_num = 3
                if retries_num >= 2:
                    candidates.append((event_ts, retries_num, f"retries {retries_num}: {err_msg}"))
                    break
                continue
            m_ret = _CODEX_RETRIES_RE.search(text)
            retries_num = int(m_ret.group(1)) if m_ret else 1
            if retries_num >= 2:
                m_serr = _CODEX_SAMPLING_ERR_RE.search(text) or _CODEX_CONN_ERR_RE.search(text)
                err_msg = m_serr.group(1).strip() if m_serr else "stream disconnected"
                candidates.append((event_ts, retries_num, f"retries {retries_num}: {err_msg}"))
                break

        valid_ws_fails = [item for item in ws_fail_events if item[0] > newest_success_ts]
        if len(valid_ws_fails) >= 2:
            latest_ws_ts, latest_ws_err = max(valid_ws_fails, key=lambda item: item[0])
            ws_retries_num = max(3, min(5, len(valid_ws_fails)))
            candidates.append((latest_ws_ts, ws_retries_num, f"retries {ws_retries_num}: {latest_ws_err}"))

    max_seen_ts = max([since_ts] + [c[0] for c in candidates])
    triggered = [c for c in candidates if c[0] > newest_success_ts]
    if triggered:
        best = max(triggered, key=lambda c: (c[1], c[0]))
        return True, best[0], best[2]
    return False, max_seen_ts, ""


def _promote_gemini_order_head(
    paths: AppPaths,
    target: str,
    group: str = AI_GEMINI_GROUP,
    *,
    demote: str | None = None,
    sink_tail: bool = False,
) -> None:
    """将刚切中的 AI 健康目标节点同步提升到对应 order.json 首位，
    防止 15 分钟周期的 `cproxy render --apply` 把 fallback 组重新刷回刚故障的旧节点；
    若提供 `demote`（刚故障/超时的旧节点），将其降级到非静态 IEPL 分区末尾（`sink_tail=True` 时沉底至整个列表末尾）。"""
    if not target or is_static_iepl_node(target, paths):
        return
    if group == AI_GEMINI_GROUP:
        order_path = ai_gemini_order_file(paths)
    elif group == AI_CLAUDE_GROUP:
        order_path = ai_claude_order_file(paths)
    else:
        order_path = ai_manual_order_file(paths)
    if not order_path.exists():
        return
    try:
        from .ban import filter_unbanned_nodes, load_active_bans

        lock_path = order_path.with_name(f"{order_path.name}.lock")
        with _advisory_file_lock(lock_path):
            data = json.loads(order_path.read_text(encoding="utf-8"))
            if not isinstance(data, list) or not data:
                return
            rest = [str(item) for item in data if item and str(item) != target]
            if sink_tail and demote and str(demote) != target:
                sink_node = str(demote)
                non_static = [x for x in rest if not is_static_iepl_node(x, paths) and x != sink_node]
                static_tail = [x for x in rest if is_static_iepl_node(x, paths) and x != sink_node]
                updated = [target] + non_static + static_tail + ([sink_node] if sink_node in rest else [])
            else:
                demote_node = (
                    str(demote)
                    if (demote and str(demote) != target and not is_static_iepl_node(str(demote), paths))
                    else None
                )
                non_static = [x for x in rest if not is_static_iepl_node(x, paths) and x != demote_node]
                if demote_node and demote_node in rest:
                    non_static.append(demote_node)
                static_tail = [x for x in rest if is_static_iepl_node(x, paths)]
                updated = [target] + non_static + static_tail
            active_bans = load_active_bans(paths)
            if active_bans:
                updated = filter_unbanned_nodes(updated, active_bans, keep_fallback=True)
            if updated == data:
                return
            _atomic_write_text(order_path, json.dumps(updated, ensure_ascii=False), mode=0o600)
    except (OSError, ValueError):
        pass


def _is_stream_safe_gemini_leaf(paths: AppPaths, node_name: str | None) -> bool:
    """判断 AI-GEMINI 当前叶子是否为抗断流安全节点（1X / WebSocket / Hysteria2 / TUIC / SS 等非 IEPL/裸vision 节点）。

    兼容不同机场命名（包括完全无 IEPL 节点、或全部为普通命名的机场）：
    1. 若名称含 `IEPL` / `IPLC` / `内网专线`、或协议为裸 TCP `xtls-rprx-vision`，直接判为非安全；
    2. 查阅本地 `config.yaml` 的 `proxies` 协议字典：若能查到该节点且
       `not is_stream_fragile_proxy(proxy_dict, node_name)`，视为安全节点；
    3. 若名称显式含 `1X`，判为安全。
    """
    if not node_name or is_static_iepl_node(node_name, paths):
        return False
    try:
        from ..backend.runtime import is_stream_fragile_proxy

        cfg = read_config(paths)
        for proxy in cfg.get("proxies") or []:
            if isinstance(proxy, dict) and str(proxy.get("name") or "") == node_name:
                return not is_stream_fragile_proxy(proxy, node_name)
    except Exception:
        pass
    if "1X" in str(node_name).upper():
        return True
    return False


def _record_gemini_geo_blocked_in_state(
    state: dict[str, Any],
    paths: AppPaths,
    node: str,
    *,
    now: float,
    log_backed: bool = False,
) -> None:
    """将送中/地区受限节点记入 `gemini_geo_blocked`（及可选 `gemini_geo_log_blocked`）12h 隔离池。"""
    if not node:
        return
    gb = state.get("gemini_geo_blocked")
    if not isinstance(gb, dict):
        gb = {}
    gb = {
        str(k): float(v)
        for k, v in gb.items()
        if k and isinstance(v, (int, float)) and (now - float(v)) < GEMINI_GEO_BLOCKED_TTL_SECONDS
    }
    gb[node] = now
    state["gemini_geo_blocked"] = gb
    if log_backed:
        lgb = state.get("gemini_geo_log_blocked")
        if not isinstance(lgb, dict):
            lgb = {}
        lgb = {
            str(k): float(v)
            for k, v in lgb.items()
            if k and isinstance(v, (int, float)) and (now - float(v)) < GEMINI_GEO_BLOCKED_TTL_SECONDS
        }
        lgb[node] = now
        state["gemini_geo_log_blocked"] = lgb
    record_gemini_geo_blocked_node(paths, node, now=now)


class AIWatchService:
    def __init__(
        self,
        paths: AppPaths,
        proc_root: Path = Path("/proc"),
        agy_log_dir: Path | None = None,
        codex_log_dir: Path | None = None,
    ):
        self.paths = paths
        self.query = QueryService(paths)
        self.proc_root = proc_root
        self.agy_log_dir = default_agy_log_dir(paths) if agy_log_dir is None else agy_log_dir
        self.codex_log_dir = default_codex_log_dir(paths) if codex_log_dir is None else codex_log_dir

    def watch(self, dry_run: bool = False) -> WatchReport:
        report = WatchReport()
        try:
            groups = self.query.api.get_groups()
        except Exception:
            # 代理未运行：不探测、不写状态，返回空报告
            return report

        with probe_paths_context(self.paths):
            state = _load_state(self.paths)
            now = time.time()
            cleared_geo_blocked: dict[str, float] = {}
            cleared_claude_blocked: dict[str, float] = {}
            shared_failure = _shared_failure_active(state, now)
            if shared_failure:
                state["shared_circuit_open_until"] = now + SWITCH_CIRCUIT_COOLDOWN_SECONDS
            watch_targets: tuple[str, ...] = (
                (AI_MANUAL_GROUP, AI_GEMINI_GROUP, AI_CLAUDE_GROUP)
                if AI_CLAUDE_GROUP in groups
                else (AI_MANUAL_GROUP, AI_GEMINI_GROUP)
            )
            for group in watch_targets:
                report.results.append(
                    self._watch_group(
                        groups,
                        group,
                        state,
                        now,
                        dry_run,
                        cleared_geo_blocked=cleared_geo_blocked,
                        cleared_claude_blocked=cleared_claude_blocked,
                        allow_automatic_switch=not shared_failure,
                    )
                )
            watched_groups = {r.group for r in report.results}
            clear_shared_circuit = False
            if {AI_MANUAL_GROUP, AI_GEMINI_GROUP}.issubset(watched_groups) and all(
                r.verdict == PROBE_DEAD for r in report.results
            ):
                state["shared_circuit_open_until"] = now + SWITCH_CIRCUIT_COOLDOWN_SECONDS
            else:
                state.pop("shared_circuit_open_until", None)
                clear_shared_circuit = True
            gemini_res = next((r for r in report.results if r.group == AI_GEMINI_GROUP), None)
            gemini_leaf = (gemini_res.target or gemini_res.current) if gemini_res else None
            manual_res = next((r for r in report.results if r.group == AI_MANUAL_GROUP), None)
            manual_leaf = (manual_res.target or manual_res.current) if manual_res else None
            claude_res = next((r for r in report.results if r.group == AI_CLAUDE_GROUP), None)
            claude_leaf = (claude_res.target or claude_res.current) if claude_res else None
            report.reaped_connections = reap_idle_gemini_connections(
                self.paths,
                getattr(self.query, "api", None),
                current_leaf=gemini_leaf,
                manual_leaf=manual_leaf,
                claude_leaf=claude_leaf,
                dry_run=dry_run,
            )
            report.reaped_pids = reap_stale_agy_processes(self.proc_root, now=now, dry_run=dry_run)
            if not dry_run:
                state["updated_at"] = now
                state["last_watch_ts"] = now
                state["watch_runs"] = int(state.get("watch_runs") or 0) + 1
                state["total_switches"] = int(state.get("total_switches") or 0) + sum(
                    1 for r in report.results if r.switched
                )
                state["total_reaped_connections"] = int(state.get("total_reaped_connections") or 0) + len(
                    report.reaped_connections or []
                )
                verdicts = dict(state.get("last_verdicts") or {})
                for r in report.results:
                    verdicts[r.group] = r.verdict
                state["last_verdicts"] = verdicts
                _save_state(
                    self.paths,
                    state,
                    cleared_geo_blocked=cleared_geo_blocked or None,
                    cleared_claude_blocked=cleared_claude_blocked or None,
                    clear_shared_circuit=clear_shared_circuit,
                    now=now,
                )
                try:
                    from ..backend.process import ProcessBackend
                    from ..config import runtime_file

                    proc = ProcessBackend(self.paths)
                    rt = runtime_file(self.paths)
                    if proc.is_runtime_stale(rt) and not has_any_inflight_ai_connection(
                        self.paths, getattr(self.query, "api", None)
                    ):
                        proc.reload_if_running(rt)
                except Exception:
                    pass
            return report

    def _probe_group_verdict(self, group: str) -> tuple[str, str]:
        for url in _watch_urls(self.paths, group):
            try:
                verdict = ai_target_verdict(self.paths, url)
            except Exception as exc:
                return PROBE_DEAD, str(exc)
            if verdict != PROBE_OK:
                return verdict, VERDICT_LABELS.get(verdict, verdict)
        return PROBE_OK, VERDICT_LABELS[PROBE_OK]

    def _watch_group(
        self,
        groups: dict,
        group: str,
        state: dict,
        now: float,
        dry_run: bool,
        *,
        cleared_geo_blocked: dict[str, float] | None = None,
        cleared_claude_blocked: dict[str, float] | None = None,
        allow_automatic_switch: bool = True,
    ) -> WatchGroupResult:
        group_obj = groups.get(group)
        if group_obj is None:
            return WatchGroupResult(
                group=group,
                current=None,
                verdict="missing_group",
                detail="策略组未挂载（请在 Clash Verge 刷新订阅或执行 cproxy render --apply）",
            )
        current = resolve_current_leaf(groups, group)
        gs = _group_state(state, group)
        _prune_cooldown(gs, now)
        if float(gs.get("circuit_open_until") or 0.0) <= now:
            gs.pop("circuit_open_until", None)
            if gs.get("switch_history"):
                gs["switch_history"] = _recent_switches(gs, now)
        previous_active = gs.get("last_active")
        if previous_active and current and previous_active != current:
            gs["busy_defer_count"] = 0
            if not dry_run:
                _record_group_switch(gs, now)

        group_busy = has_active_ai_transfer(
            self.paths, getattr(self.query, "api", None), group, current
        )
        must_probe_now = not group_busy and (
            bool(previous_active and current and previous_active != current)
            or int(gs.get("fail_count") or 0) > 0
        )
        pre_busy = group_busy or (
            not must_probe_now
            and ai_target_verdict is _DEFAULT_AI_TARGET_VERDICT
            and has_any_inflight_ai_connection(self.paths, getattr(self.query, "api", None))
        )
        active_busy = False
        if (
            pre_busy
            and current
            and not is_static_iepl_node(current, self.paths)
            and int(gs.get("busy_defer_count") or 0) < 20
            and ai_target_verdict is _DEFAULT_AI_TARGET_VERDICT
        ):
            gs["busy_defer_count"] = int(gs.get("busy_defer_count") or 0) + 1
            verdict = PROBE_OK
            detail = "active_transfer_busy"
            active_busy = True
        else:
            verdict, detail = self._probe_group_verdict(group)
            if (
                verdict == PROBE_DEAD
                and int(gs.get("busy_defer_count") or 0) < 20
                and (
                    pre_busy
                    or has_active_ai_transfer(
                        self.paths, getattr(self.query, "api", None), group, current
                    )
                )
            ):
                gs["busy_defer_count"] = int(gs.get("busy_defer_count") or 0) + 1
                verdict = PROBE_OK
                detail = "active_transfer_busy"
                active_busy = True
            elif verdict == PROBE_OK:
                gs["busy_defer_count"] = 0

        log_triggered = False
        geo_log_triggered = False
        if group == AI_GEMINI_GROUP:
            if previous_active and current and previous_active != current:
                prev_entry = groups.get(previous_active)
                prev_is_dead = (
                    prev_entry is not None
                    and not prev_entry.candidates
                    and (prev_entry.alive is False or delay_state(prev_entry.delay) == "timeout")
                )
                passive_fallback_off_prev = prev_is_dead or (
                    group_obj is not None
                    and bool(getattr(group_obj, "fixed", None))
                    and str(group_obj.fixed) == previous_active
                    and current != previous_active
                )
                if not dry_run and passive_fallback_off_prev:
                    prev_geo_since_ts = float(gs.get("last_geo_fail_ts") or 0.0)
                    prev_geo_failed, prev_geo_ts, _ = detect_recent_agy_geo_block(
                        self.agy_log_dir, now=now, since_ts=prev_geo_since_ts
                    )
                    if prev_geo_failed and prev_geo_ts <= now:
                        # 旧节点在 mihomo 被动 fallback 前已触发真实地区封锁：
                        # 不把报错归咎到新叶子 current，但必须把旧节点 previous_active 记入 12h 地区隔离并沉底，
                        # 防止旧节点健康检查恢复后被 mihomo fallback 立即回跳。
                        _record_gemini_geo_blocked_in_state(
                            state, self.paths, previous_active, now=now, log_backed=True
                        )
                        gs.setdefault("cooldown", {})[previous_active] = now
                        _promote_gemini_order_head(
                            self.paths,
                            current,
                            group=group,
                            demote=previous_active,
                            sink_tail=True,
                        )
                gs["last_geo_fail_ts"] = max(float(gs.get("last_geo_fail_ts") or 0.0), now + 3.0)
            geo_since_ts = float(gs.get("last_geo_fail_ts") or 0.0)
            geo_failed, geo_ts, geo_reason = detect_recent_agy_geo_block(
                self.agy_log_dir, now=now, since_ts=geo_since_ts
            )
            if geo_failed:
                # 地区门禁（400 User location not supported / LOCATION_NOT_ELIGIBLE）与节点是否 1X 无关，
                # 一旦捕获必须无视 safe_leaf / active_busy 立即触发强切与连接池冲洗。
                gs["last_geo_fail_ts"] = geo_ts
                verdict = PROBE_GEO_BLOCKED
                detail = f"agy_log_geo_block ({geo_reason})"
                log_triggered = True
                geo_log_triggered = True
                active_busy = False
            else:
                # 若节点已由外部切换或自动优选变更，设 30s 静默保护窗，旧节点上的滞后重试报错不归咎于新节点
                if previous_active and current and previous_active != current:
                    gs["last_log_fail_ts"] = max(float(gs.get("last_log_fail_ts") or 0.0), now + 30.0)
                since_ts = float(gs.get("last_log_fail_ts") or 0.0)
                log_failed, log_ts, log_reason = detect_recent_agy_retry_failure(
                    self.agy_log_dir, now=now, since_ts=since_ts
                )
                if log_failed:
                    safe_leaf = _is_stream_safe_gemini_leaf(self.paths, current)
                    on_healthy_safe_leaf = verdict == PROBE_OK and safe_leaf
                    has_inflight_now = group_busy or (
                        safe_leaf
                        and has_active_ai_transfer(self.paths, getattr(self.query, "api", None), group, current)
                    )
                    attempt_prefix = log_reason.split(":", 1)[0].strip()
                    severe_attempt = (
                        attempt_prefix.startswith("attempt ")
                        and attempt_prefix[8:].isdigit()
                        and int(attempt_prefix[8:]) >= 4
                        and (not has_inflight_now or "stream reading error" not in log_reason.lower())
                    )
                    is_severe_retry = "bad record mac" in log_reason.lower() or severe_attempt
                    if not on_healthy_safe_leaf or is_severe_retry:
                        gs["last_log_fail_ts"] = log_ts
                        verdict = PROBE_DEAD
                        detail = f"agy_log_retry ({log_reason})"
                        log_triggered = True
                    else:
                        gs["last_log_fail_ts"] = max(since_ts, log_ts)
        elif group == AI_MANUAL_GROUP:
            if previous_active and current and previous_active != current:
                gs["last_log_fail_ts"] = max(float(gs.get("last_log_fail_ts") or 0.0), now + 75.0)
            since_ts = float(gs.get("last_log_fail_ts") or 0.0)
            codex_failed, codex_ts, codex_reason = detect_recent_codex_retry_failure(
                self.codex_log_dir, now=now, since_ts=since_ts
            )
            if codex_failed:
                safe_leaf = _is_stream_safe_gemini_leaf(self.paths, current)
                on_healthy_safe_leaf = verdict == PROBE_OK and safe_leaf
                retry_prefix = codex_reason.split(":", 1)[0].strip()
                reason_lower = codex_reason.lower()
                is_ws_handshake_eof = (
                    "tls handshake eof" in reason_lower or "failed to connect to websocket" in reason_lower
                )
                has_inflight_now = group_busy or (
                    safe_leaf
                    and has_active_ai_transfer(self.paths, getattr(self.query, "api", None), group, current)
                )
                severe_codex_retry = (
                    (
                        retry_prefix.startswith("retries ")
                        and retry_prefix[8:].isdigit()
                        and int(retry_prefix[8:]) >= 3
                        and not has_inflight_now
                    )
                    or is_ws_handshake_eof
                )
                if not on_healthy_safe_leaf or severe_codex_retry:
                    gs["last_log_fail_ts"] = codex_ts
                    verdict = PROBE_DEAD
                    detail = f"codex_log_retry ({codex_reason})"
                    log_triggered = True
                else:
                    gs["last_log_fail_ts"] = max(since_ts, codex_ts)

        gs["last_verdict"] = verdict
        gs["last_check_ts"] = now
        result = WatchGroupResult(group=group, current=current, verdict=verdict, detail=detail)

        # 若 mihomo fallback 被动切换了出口叶子，清理仍滞留在旧叶子上的陈旧长连接，
        # 避免同一会话混用新旧出口 IP；若旧叶子已被健康检查标死/超时，同步写入冷却期并把
        # fallback 的 `fixed` 指针更新到新叶子，防止旧叶子短暂回包后 mihomo 瞬间跳回造成乒乓抖动。
        if current:
            if not dry_run and previous_active and previous_active != current:
                prev_entry = groups.get(previous_active)
                if (
                    prev_entry is not None
                    and not prev_entry.candidates
                    and (prev_entry.alive is False or delay_state(prev_entry.delay) == "timeout")
                ):
                    if not has_active_ai_transfer(
                        self.paths, getattr(self.query, "api", None), group, previous_active
                    ):
                        gs.setdefault("cooldown", {})[previous_active] = now
                    if group in (AI_GEMINI_GROUP, AI_MANUAL_GROUP, AI_CLAUDE_GROUP) and not is_static_iepl_node(
                        current, self.paths
                    ):
                        _promote_gemini_order_head(self.paths, current, group=group, demote=previous_active)
                if group not in (AI_GEMINI_GROUP, AI_CLAUDE_GROUP) or is_static_iepl_node(previous_active, self.paths):
                    drop_fn = getattr(self.query, "_drop_stale_ai_connections", None)
                    if callable(drop_fn):
                        try:
                            drop_fn(group, keep_leaf=current)
                        except TypeError:
                            drop_fn(group)
            gs["last_active"] = current

        # 自动模式（AI-MANUAL 当前是 AI-AUTO）由自动池自身 fallback 兜底，看门狗不手动切，
        # 否则会把用户手动选的自动模式静默踢成固定叶子且无返回路径
        if group == AI_MANUAL_GROUP and group_obj is not None and group_obj.current == AI_AUTO_GROUP:
            return result

        if verdict == PROBE_OK:
            if (
                not dry_run
                and not active_busy
                and group == AI_GEMINI_GROUP
                and current
                and ai_target_verdict is _DEFAULT_AI_TARGET_VERDICT
            ):
                log_gb_map = state.get("gemini_geo_log_blocked")
                has_log_geo_block = (
                    isinstance(log_gb_map, dict)
                    and current in log_gb_map
                    and isinstance(log_gb_map.get(current), (int, float))
                    and (now - float(log_gb_map[current])) < GEMINI_GEO_BLOCKED_TTL_SECONDS
                )
                if not has_log_geo_block:
                    gb_map = state.get("gemini_geo_blocked")
                    if isinstance(gb_map, dict) and current in gb_map:
                        gb_map.pop(current, None)
                        state["gemini_geo_blocked"] = gb_map
                    if cleared_geo_blocked is not None:
                        cleared_geo_blocked[current] = now
                    clear_gemini_geo_blocked_node(self.paths, current)
            if (
                not dry_run
                and not active_busy
                and group == AI_CLAUDE_GROUP
                and current
                and ai_target_verdict is _DEFAULT_AI_TARGET_VERDICT
            ):
                cb_map = state.get("claude_blocked")
                if isinstance(cb_map, dict) and current in cb_map:
                    cb_map.pop(current, None)
                    state["claude_blocked"] = cb_map
                if cleared_claude_blocked is not None:
                    cleared_claude_blocked[current] = now
                clear_claude_blocked_node(self.paths, current)
            cooldown_map = gs.get("cooldown", {})
            other_group_name = (
                AI_GEMINI_GROUP
                if group == AI_MANUAL_GROUP
                else (AI_MANUAL_GROUP if group == AI_GEMINI_GROUP else "")
            )
            other_active_leaf = (
                resolve_current_leaf(groups, other_group_name)
                if other_group_name and other_group_name in groups
                else None
            )
            from .ban import is_node_banned, load_active_bans
            from .nodelist import is_panel_info_node

            active_bans_now = load_active_bans(self.paths, now=now)
            on_banned = bool(current and active_bans_now and is_node_banned(current, active_bans_now))
            log_gb_map_now = state.get("gemini_geo_log_blocked")
            on_log_geo_blocked = (
                group == AI_GEMINI_GROUP
                and bool(current)
                and isinstance(log_gb_map_now, dict)
                and current in log_gb_map_now
                and isinstance(log_gb_map_now.get(current), (int, float))
                and (now - float(log_gb_map_now[current])) < GEMINI_GEO_BLOCKED_TTL_SECONDS
                and str(getattr(group_obj, "fixed", None) or "") != current
            )
            on_static_iepl = is_static_iepl_node(current, self.paths) or is_panel_info_node(str(current or ""))
            in_active_cooldown = (
                isinstance(cooldown_map, dict)
                and bool(current)
                and current in cooldown_map
                and (now - float(cooldown_map.get(current) or 0.0)) < COOLDOWN_SECONDS
            )
            on_soft_unhealthy = (
                ai_target_verdict is _DEFAULT_AI_TARGET_VERDICT
                and not active_busy
                and not group_busy
                and bool(current)
                and (
                    is_iepl_node(current, self.paths)
                    or in_active_cooldown
                    or (
                        group == AI_MANUAL_GROUP
                        and bool(other_active_leaf)
                        and current == other_active_leaf
                    )
                )
            )
            if (
                not dry_run
                and group_obj is not None
                and group in (AI_GEMINI_GROUP, AI_MANUAL_GROUP, AI_CLAUDE_GROUP)
                and (on_banned or on_log_geo_blocked or on_static_iepl or on_soft_unhealthy)
            ):
                cand_1x = self._pick_next(groups, group_obj, current, cooldown_map, now)
                cand_entry = groups.get(cand_1x) if cand_1x else None
                cand_ready = (
                    cand_1x is not None
                    and not is_static_iepl_node(cand_1x, self.paths)
                    and (
                        on_static_iepl
                        or on_banned
                        or on_log_geo_blocked
                        or (not is_iepl_node(cand_1x, self.paths) and cand_1x != other_active_leaf)
                    )
                    and cand_entry is not None
                    and cand_entry.alive is True
                    and delay_state(cand_entry.delay) != "timeout"
                )
                if not cand_ready and (on_static_iepl or on_banned or on_log_geo_blocked):
                    try:
                        from ..backend.runtime import TEST_URL, refresh_ws_cdn_ips_if_changed

                        refresh_ws_cdn_ips_if_changed(self.paths)
                    except Exception:
                        TEST_URL = "https://www.gstatic.com/generate_204"
                    delay_fn = getattr(getattr(self.query, "api", None), "delay_test", None)
                    if callable(delay_fn):
                        non_iepl_cands = [
                            str(c)
                            for c in group_obj.candidates
                            if c
                            and c != current
                            and not is_static_iepl_node(str(c), self.paths)
                            and not (
                                group == AI_GEMINI_GROUP
                                and is_gemini_geo_blocked(str(c), self.paths, now=now)
                            )
                            and not (
                                group == AI_CLAUDE_GROUP
                                and is_claude_blocked(str(c), self.paths, now=now)
                            )
                            and not (groups.get(c) is not None and groups[c].candidates)
                            and not (active_bans_now and is_node_banned(str(c), active_bans_now))
                        ]
                        non_iepl_cands.sort(key=lambda c: (1 if c in cooldown_map else 0, float(cooldown_map.get(c, 0.0))))
                        for probe_cand in non_iepl_cands[:2]:
                            try:
                                payload = delay_fn(probe_cand, TEST_URL, 5000, request_timeout=6)
                                probe_delay = int((payload or {}).get("delay") or 0)
                                if 0 < probe_delay < 5000:
                                    cand_1x = probe_cand
                                    cand_ready = True
                                    break
                            except Exception:
                                continue
                switch_block = "" if (on_banned or on_log_geo_blocked) else _group_switch_block_reason(state, group, now)
                if not allow_automatic_switch and not on_banned and not on_log_geo_blocked:
                    switch_block = "shared_failure_circuit"
                if cand_ready and switch_block:
                    result.detail = switch_block
                    cand_ready = False
                if cand_ready and cand_1x is not None:
                    try:
                        try:
                            if on_log_geo_blocked:
                                self.query.switch_group(
                                    group, cand_1x, drop_connections=True, force_drop=True
                                )
                            else:
                                self.query.switch_group(
                                    group, cand_1x, drop_connections=(on_static_iepl or on_banned)
                                )
                        except TypeError:
                            try:
                                self.query.switch_group(
                                    group, cand_1x, drop_connections=(on_static_iepl or on_banned or on_log_geo_blocked)
                                )
                            except TypeError:
                                self.query.switch_group(group, cand_1x)
                        if isinstance(cooldown_map, dict):
                            cooldown_map.pop(cand_1x, None)
                        _promote_gemini_order_head(
                            self.paths,
                            cand_1x,
                            group=group,
                            demote=current if (on_log_geo_blocked or current != other_active_leaf) else None,
                            sink_tail=on_log_geo_blocked,
                        )
                        if on_log_geo_blocked:
                            gs["last_geo_fail_ts"] = max(
                                float(gs.get("last_geo_fail_ts") or 0.0),
                                now + 15.0,
                                time.time() + 15.0,
                            )
                            gs["last_log_fail_ts"] = max(
                                float(gs.get("last_log_fail_ts") or 0.0),
                                now + 75.0,
                                time.time() + 75.0,
                            )
                        gs["fail_node"] = None
                        gs["fail_count"] = 0
                        gs["last_active"] = cand_1x
                        _record_group_switch(gs, now)
                        result.switched = True
                        result.target = cand_1x
                        result.detail = (
                            "migrated_off_banned"
                            if on_banned
                            else ("migrated_off_geo_blocked" if on_log_geo_blocked else "migrated_off_iepl")
                        )
                        return result
                    except (Exception, SystemExit):
                        pass
            if (
                previous_active
                and previous_active != current
                and not dry_run
                and group_obj is not None
                and current in group_obj.candidates
                and not is_static_iepl_node(current, self.paths)
            ):
                api_switch = getattr(self.query.api, "switch_group", None)
                if callable(api_switch):
                    try:
                        api_switch(group, current)
                    except (Exception, SystemExit):
                        pass
            gs["fail_node"] = None
            gs["fail_count"] = 0
            return result

        # 语义失败：记录连续失败计数；若由客户端真实重试日志触发，则直接达到切换阈值立即自愈
        if log_triggered:
            gs["fail_node"] = current
            gs["fail_count"] = max(int(gs.get("fail_count", 0)) + 1, CONSECUTIVE_FAILURE_THRESHOLD)
        elif gs.get("fail_node") == current:
            gs["fail_count"] = int(gs.get("fail_count", 0)) + 1
        else:
            gs["fail_node"] = current
            gs["fail_count"] = 1

        if gs["fail_count"] >= CONSECUTIVE_FAILURE_THRESHOLD and group_obj is not None and not dry_run:
            switch_block = _group_switch_block_reason(state, group, now)
            if not allow_automatic_switch:
                switch_block = "shared_failure_circuit"
            if verdict != PROBE_GEO_BLOCKED and switch_block:
                result.detail = switch_block
                return result
            cdn_reloaded = False
            try:
                from ..backend.runtime import refresh_ws_cdn_ips_if_changed

                cdn_reloaded = bool(refresh_ws_cdn_ips_if_changed(self.paths))
            except Exception:
                cdn_reloaded = False
            if cdn_reloaded:
                cooldown_map = gs.get("cooldown")
                if isinstance(cooldown_map, dict):
                    for k in list(cooldown_map.keys()):
                        if k != current and not is_static_iepl_node(str(k), self.paths):
                            cooldown_map.pop(k, None)
                try:
                    groups = self.query.api.get_groups()
                    group_obj = groups.get(group) or group_obj
                except Exception:
                    pass
            target = self._pick_next(groups, group_obj, current, gs.get("cooldown", {}), now)
            if target is None:
                result.detail = "no_healthy_candidate"
                return result
            if target is not None:
                # 仅在 AI-MANUAL、地区封锁、客户端真实重试报错或易断流节点切换时关闭旧连接；
                # 当 AI-GEMINI 已在健康节点上被动切换时，不强杀活跃 TCP 连接，防止掐断并发 agy 会话的流式输出。
                should_drop = (
                    group not in (AI_GEMINI_GROUP, AI_CLAUDE_GROUP)
                    or verdict == PROBE_GEO_BLOCKED
                    or log_triggered
                    or is_static_iepl_node(current, self.paths)
                )
                force_drop = verdict == PROBE_GEO_BLOCKED
                try:
                    try:
                        if force_drop:
                            self.query.switch_group(
                                group, target, drop_connections=should_drop, force_drop=True
                            )
                        else:
                            self.query.switch_group(group, target, drop_connections=should_drop)
                    except TypeError:
                        try:
                            self.query.switch_group(group, target, drop_connections=should_drop)
                        except TypeError:
                            self.query.switch_group(group, target)
                except (Exception, SystemExit):
                    # 切换失败（目标在 fallback 中 alive=False 或 API 抖动）：将目标记入冷却期避免下轮死循环重试同一节点
                    gs.setdefault("cooldown", {})[target] = now
                    return result
                cooldown = gs.setdefault("cooldown", {})
                other_grp = (
                    AI_GEMINI_GROUP
                    if group == AI_MANUAL_GROUP
                    else (AI_MANUAL_GROUP if group == AI_GEMINI_GROUP else "")
                )
                other_leaf = resolve_current_leaf(groups, other_grp) if other_grp and other_grp in groups else None
                is_geo_blocked_switch = verdict == PROBE_GEO_BLOCKED and group == AI_GEMINI_GROUP
                is_claude_blocked_switch = verdict == PROBE_GEO_BLOCKED and group == AI_CLAUDE_GROUP
                if current:
                    cooldown[current] = now
                    if is_geo_blocked_switch:
                        _record_gemini_geo_blocked_in_state(
                            state, self.paths, current, now=now, log_backed=geo_log_triggered
                        )
                    elif is_claude_blocked_switch:
                        cb = state.get("claude_blocked")
                        if not isinstance(cb, dict):
                            cb = {}
                        cb = {
                            str(k): float(v)
                            for k, v in cb.items()
                            if k
                            and isinstance(v, (int, float))
                            and (now - float(v)) < CLAUDE_BLOCKED_TTL_SECONDS
                        }
                        cb[current] = now
                        state["claude_blocked"] = cb
                        record_claude_blocked_node(self.paths, current, now=now)
                    elif log_triggered and (current != other_leaf or ai_target_verdict is not _DEFAULT_AI_TARGET_VERDICT):
                        sf = state.get("stream_fragile")
                        if not isinstance(sf, dict):
                            sf = {}
                        sf = {
                            str(k): float(v)
                            for k, v in sf.items()
                            if k and isinstance(v, (int, float)) and (now - float(v)) < STREAM_FRAGILE_TTL_SECONDS
                        }
                        sf[current] = now
                        state["stream_fragile"] = sf
                if group in (AI_GEMINI_GROUP, AI_MANUAL_GROUP, AI_CLAUDE_GROUP):
                    # 设切流静默保护窗（Codex / agy 单轮底层 HTTP 超时约 65-75s，设 75s 防止旧连接滞后报错误杀新健康节点）
                    silence_sec = 75.0
                    gs["last_log_fail_ts"] = max(
                        float(gs.get("last_log_fail_ts") or 0.0),
                        now + silence_sec,
                        time.time() + silence_sec,
                    )
                    if is_geo_blocked_switch:
                        gs["last_geo_fail_ts"] = max(
                            float(gs.get("last_geo_fail_ts") or 0.0),
                            now + 15.0,
                            time.time() + 15.0,
                        )
                    _promote_gemini_order_head(
                        self.paths,
                        target,
                        group=group,
                        demote=current
                        if (is_geo_blocked_switch or is_claude_blocked_switch or current != other_leaf)
                        else None,
                        sink_tail=(is_geo_blocked_switch or is_claude_blocked_switch),
                    )
                    if is_geo_blocked_switch or is_claude_blocked_switch:
                        try:
                            from ..backend.runtime import RuntimeBackend
                            from ..config import config_file

                            if config_file(self.paths).exists():
                                RuntimeBackend(self.paths).render_runtime()
                        except Exception:
                            pass
                gs["fail_node"] = None
                gs["fail_count"] = 0
                gs["busy_defer_count"] = 0
                gs["last_active"] = target
                _record_group_switch(gs, now)
                result.switched = True
                result.target = target
                try:
                    from .notify import send_notification

                    send_notification(
                        self.paths,
                        "cproxy AI 出口自动切换",
                        f"{group}: {current or '-'} → {target}（原因: {detail}）",
                        event="ai_watch_switch",
                    )
                except Exception:
                    pass
        return result

    def _pick_next(self, groups: dict, group, current: str | None, cooldown: dict, now: float) -> str | None:
        """从组候选里挑下一个可切叶子：跳过当前节点、屏蔽节点、冷却期节点与嵌套组（AI-AUTO 等）。

        mihomo `/proxies` 对每个叶子节点也返回一条 `candidates=[]` 的条目，因此必须用
        `bool(entry.candidates)` 判嵌套组（与 `resolve_ai_leaf` 一致），而不能用
        `cand in groups`。仅选择健康检查存活、未在冷却期且未被隔离的叶子；
        没有合格候选时返回 None，让看门狗保持当前节点，而不是在故障节点间轮换。
        对于 `AI-GEMINI` 与 `AI-MANUAL`，优先选择零动态断流且非静态 IEPL 的干净节点，
        其次是曾有动态断流记录但非静态 IEPL 的节点；静态 IEPL/裸 vision 不作为自动切换目标。
        """
        from .ban import is_node_banned, load_active_bans
        from .nodelist import is_panel_info_node, match_region, prefer_rank_for_node
        from .probe import GEMINI_FAST_REGIONS

        active_bans = load_active_bans(self.paths, now=now)
        candidates = [c for c in group.candidates if c and not is_panel_info_node(str(c))]
        group_name = getattr(group, "name", "")
        is_managed_ai = group_name in (AI_GEMINI_GROUP, AI_MANUAL_GROUP, AI_CLAUDE_GROUP)
        group_prefer: list[str] = []
        if is_managed_ai:
            try:
                cfg_data = read_config(self.paths)
                if isinstance(cfg_data, dict):
                    pref_key = (
                        "ai-claude-prefer"
                        if group_name == AI_CLAUDE_GROUP
                        else ("ai-gemini-prefer" if group_name == AI_GEMINI_GROUP else "ai-manual-prefer")
                    )
                    raw_pref = cfg_data.get(pref_key)
                    if isinstance(raw_pref, list):
                        group_prefer = [
                            str(item).strip() for item in raw_pref if item is not None and str(item).strip()
                        ]
            except Exception:
                group_prefer = []
            other_group = (
                AI_GEMINI_GROUP
                if group_name == AI_MANUAL_GROUP
                else (AI_MANUAL_GROUP if group_name == AI_GEMINI_GROUP else "")
            )
            other_active = (
                resolve_current_leaf(groups, other_group)
                if other_group and other_group in groups and ai_target_verdict is _DEFAULT_AI_TARGET_VERDICT
                else None
            )

            def _cand_sort_key(c: str) -> tuple[int, int, int, int]:
                collides = 1 if (other_active and str(c) == other_active) else 0
                pref_rank = prefer_rank_for_node(str(c), group_prefer) if group_prefer else 0
                entry = groups.get(c)
                d = int(entry.delay or 0) if entry is not None and entry.delay is not None else 0
                reg = match_region(str(c))
                in_fast_reg = reg in GEMINI_FAST_REGIONS or reg in ("OTHER", None)
                fast_tier = 0 if ((0 < d < 350) or (in_fast_reg and (d == 0 or d < 450))) else 1
                slow_penalty = 1 if d >= 450 else 0
                return (collides, pref_rank, fast_tier, slow_penalty)

            clean_non_iepl = [c for c in candidates if c and not is_iepl_node(str(c), self.paths)]
            clean_non_iepl.sort(key=lambda c: _cand_sort_key(str(c)))
            dynamic_non_static_iepl = [
                c
                for c in candidates
                if c and is_iepl_node(str(c), self.paths) and not is_static_iepl_node(str(c), self.paths)
            ]
            dynamic_non_static_iepl.sort(key=lambda c: _cand_sort_key(str(c)))
            static_iepl = [c for c in candidates if c and is_static_iepl_node(str(c), self.paths)]
            candidates = clean_non_iepl + dynamic_non_static_iepl + static_iepl
        if group_name == AI_GEMINI_GROUP:
            non_geo = [c for c in candidates if c and not is_gemini_geo_blocked(str(c), self.paths, now=now)]
            geo_tail = [c for c in candidates if c and is_gemini_geo_blocked(str(c), self.paths, now=now)]
            candidates = non_geo + geo_tail
        elif group_name == AI_CLAUDE_GROUP:
            non_blocked = [c for c in candidates if c and not is_claude_blocked(str(c), self.paths, now=now)]
            blocked_tail = [c for c in candidates if c and is_claude_blocked(str(c), self.paths, now=now)]
            candidates = non_blocked + blocked_tail
        for cand in candidates:
            if not cand or cand == current:
                continue
            if active_bans and is_node_banned(str(cand), active_bans):
                continue
            entry = groups.get(cand)
            if entry is not None and entry.candidates:
                continue
            if is_managed_ai and is_static_iepl_node(str(cand), self.paths):
                continue
            if entry is not None and (entry.alive is False or delay_state(entry.delay) == "timeout"):
                continue
            if group_name == AI_GEMINI_GROUP and is_gemini_geo_blocked(str(cand), self.paths, now=now):
                continue
            if group_name == AI_CLAUDE_GROUP and is_claude_blocked(str(cand), self.paths, now=now):
                continue
            ts = cooldown.get(cand)
            if ts is not None and now - float(ts) < COOLDOWN_SECONDS:
                continue
            return str(cand)
        return None
