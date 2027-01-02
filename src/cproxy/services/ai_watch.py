"""AI 出口看门狗：对当前活跃出口做语义探测，连续失败即切到下一个好节点。

与 mihomo 的 fallback（测通用连通性 generate_204）互补：fallback 兜「节点彻底挂」，
本看门狗兜「节点通但 AI 用不了」（Gemini 地区门禁等）。语义判定由
`diagnostics.ai_target_verdict` 提供；连续失败阈值 + 硬冷却/驻留/熔断抗抖，状态持久化到
`ai-watch.json`（oneshot timer 跨轮恢复）。
"""
from __future__ import annotations

import json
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
    read_config,
)
from .ai_watch_conn import (
    _MEM_CONN_ACTIVITY_BY_STATE as _MEM_CONN_ACTIVITY_BY_STATE,
)
from .ai_watch_conn import (
    _MEM_CONN_ACTIVITY_LOCK as _MEM_CONN_ACTIVITY_LOCK,
)
from .ai_watch_conn import (
    _SS_LASTRCV_RE as _SS_LASTRCV_RE,
)
from .ai_watch_conn import (
    _SS_LASTSND_RE as _SS_LASTSND_RE,
)
from .ai_watch_conn import (
    AI_STREAM_HOSTS as AI_STREAM_HOSTS,
)
from .ai_watch_conn import (
    GEMINI_STREAM_HOSTS as GEMINI_STREAM_HOSTS,
)
from .ai_watch_conn import (
    _load_conn_activity as _load_conn_activity,
)
from .ai_watch_conn import (
    _mem_conn_key as _mem_conn_key,
)
from .ai_watch_conn import (
    _resolve_socket_idle_map as _conn_resolve_socket_idle_map,
)
from .ai_watch_conn import (
    _save_conn_activity as _save_conn_activity,
)
from .ai_watch_conn import (
    _track_connections_idle_ms_locked as _track_connections_idle_ms_locked,
)
from .ai_watch_conn import (
    classify_ai_connection_lifecycle as classify_ai_connection_lifecycle,
)
from .ai_watch_conn import (
    has_active_ai_transfer as _conn_has_active_ai_transfer,
)
from .ai_watch_conn import (
    has_any_inflight_ai_connection as _conn_has_any_inflight_ai_connection,
)
from .ai_watch_conn import (
    is_idle_completed_gemini_connection as is_idle_completed_gemini_connection,
)
from .ai_watch_conn import (
    is_inflight_ai_connection as is_inflight_ai_connection,
)
from .ai_watch_conn import (
    reap_idle_gemini_connections as _conn_reap_idle_gemini_connections,
)
from .ai_watch_conn import (
    sample_connections_activity as _conn_sample_connections_activity,
)
from .ai_watch_conn import (
    track_connections_idle_ms as track_connections_idle_ms,
)
from .ai_watch_logs import (
    _AGY_DETECTED_LOC_RE as _AGY_DETECTED_LOC_RE,
)
from .ai_watch_logs import (
    _AGY_EXEC_TRANSPORT_FAIL_RE as _AGY_EXEC_TRANSPORT_FAIL_RE,
)
from .ai_watch_logs import (
    _AGY_EXEC_TRANSPORT_MARKERS as _AGY_EXEC_TRANSPORT_MARKERS,
)
from .ai_watch_logs import (
    _AGY_GEO_BLOCK_RE as _AGY_GEO_BLOCK_RE,
)
from .ai_watch_logs import (
    _AGY_GLOG_PREFIX as _AGY_GLOG_PREFIX,
)
from .ai_watch_logs import (
    _AGY_GLOG_TS_RE as _AGY_GLOG_TS_RE,
)
from .ai_watch_logs import (
    _AGY_RETRY_FAIL_RE as _AGY_RETRY_FAIL_RE,
)
from .ai_watch_logs import (
    _AGY_WARN_ERR_PREFIX as _AGY_WARN_ERR_PREFIX,
)
from .ai_watch_logs import (
    _CODEX_CONN_ERR_RE as _CODEX_CONN_ERR_RE,
)
from .ai_watch_logs import (
    _CODEX_RETRIES_RE as _CODEX_RETRIES_RE,
)
from .ai_watch_logs import (
    _CODEX_RETRY_DELAY_RE as _CODEX_RETRY_DELAY_RE,
)
from .ai_watch_logs import (
    _CODEX_SAMPLING_ERR_RE as _CODEX_SAMPLING_ERR_RE,
)
from .ai_watch_logs import (
    AGY_LOG_WINDOW_SECONDS as AGY_LOG_WINDOW_SECONDS,
)
from .ai_watch_logs import (
    _discover_agy_log_files as _discover_agy_log_files,
)
from .ai_watch_logs import (
    _parse_glog_timestamp as _parse_glog_timestamp,
)
from .ai_watch_logs import (
    _resolve_user_home_from_paths as _resolve_user_home_from_paths,
)
from .ai_watch_logs import (
    default_agy_log_dir as default_agy_log_dir,
)
from .ai_watch_logs import (
    default_codex_log_dir as default_codex_log_dir,
)
from .ai_watch_logs import (
    detect_recent_agy_geo_block as detect_recent_agy_geo_block,
)
from .ai_watch_logs import (
    detect_recent_agy_retry_failure as detect_recent_agy_retry_failure,
)
from .ai_watch_logs import (
    detect_recent_codex_retry_failure as detect_recent_codex_retry_failure,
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


def _resolve_socket_idle_map(
    paths: AppPaths,
    connections: list[dict],
    mixed_port: int,
    candidate_ports: set[str],
) -> dict[str, tuple[int, ...]]:
    return _conn_resolve_socket_idle_map(
        paths,
        connections,
        mixed_port,
        candidate_ports,
        idle_lookup=get_local_proxy_socket_idle_ms,
    )


def sample_connections_activity(
    paths: AppPaths,
    api=None,
    *,
    now: float | None = None,
) -> dict[str, tuple[int, int]]:
    return _conn_sample_connections_activity(paths, api, now=now, query_cls=QueryService)


def reap_idle_gemini_connections(
    paths: AppPaths,
    api: Any,
    *,
    current_leaf: str | None = None,
    manual_leaf: str | None = None,
    claude_leaf: str | None = None,
    dry_run: bool = False,
) -> list[str]:
    return _conn_reap_idle_gemini_connections(
        paths,
        api,
        current_leaf=current_leaf,
        manual_leaf=manual_leaf,
        claude_leaf=claude_leaf,
        dry_run=dry_run,
        idle_lookup=get_local_proxy_socket_idle_ms,
    )


def has_active_ai_transfer(
    paths: AppPaths,
    api: Any,
    group_name: str,
    current_node: str | None = None,
) -> bool:
    return _conn_has_active_ai_transfer(
        paths,
        api,
        group_name,
        current_node,
        idle_lookup=get_local_proxy_socket_idle_ms,
    )


def has_any_inflight_ai_connection(
    paths: AppPaths,
    api: Any | None = None,
) -> bool:
    return _conn_has_any_inflight_ai_connection(
        paths,
        api,
        idle_lookup=get_local_proxy_socket_idle_ms,
        query_cls=QueryService,
    )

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
    # 锁外失效缓存，消除与 probe.update_ai_watch_state 的 AB-BA 锁顺序反转死锁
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
    claude_gs = state.get(AI_CLAUDE_GROUP)
    if isinstance(claude_gs, dict) and claude_gs.get("last_verdict") == PROBE_OK:
        return False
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
        from ..config import load_yaml_file

        cfg = read_config(paths)
        proxies = cfg.get("proxies") if isinstance(cfg, dict) else None
        if not isinstance(proxies, list) or not proxies:
            if isinstance(cfg, dict) and bool(cfg.get("verge-mode")):
                from .verge import configured_verge_dir, discover_clash_verge_config

                v_dir = configured_verge_dir(paths) or discover_clash_verge_config().source_dir
                if v_dir is not None and (v_dir / "clash-verge.yaml").is_file():
                    v_data = load_yaml_file(v_dir / "clash-verge.yaml")
                    v_proxies = v_data.get("proxies") if isinstance(v_data, dict) else None
                    if isinstance(v_proxies, list):
                        proxies = v_proxies
        for proxy in proxies or []:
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
        except Exception as exc:
            import logging

            if type(exc).__name__ == "APIRequestError":
                logging.getLogger(__name__).warning("ai-watch API request failed: %s", exc)
            # 代理未运行或 API 不可达：不探测、不写状态，返回空报告
            return report

        with probe_paths_context(self.paths):
            state = _load_state(self.paths)
            now = time.time()
            cleared_geo_blocked: dict[str, float] = {}
            cleared_claude_blocked: dict[str, float] = {}
            shared_failure = _shared_failure_active(state, now)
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
            # 仅在本轮实际允许探测/切换时才新立熔断窗口；已处于熔断窗口时不再无限续期，避免永久锁死
            if {AI_MANUAL_GROUP, AI_GEMINI_GROUP}.issubset(watched_groups) and all(
                r.verdict == PROBE_DEAD for r in report.results
            ):
                if not shared_failure:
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
            gs["fail_node"] = None
            gs["fail_count"] = 0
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
                        if isinstance(cooldown_map, dict):
                            cooldown_map[cand_1x] = now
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
                        if isinstance(cooldown_map, dict):
                            cooldown_map[cand_1x] = now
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
