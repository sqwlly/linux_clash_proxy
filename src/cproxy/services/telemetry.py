"""跨平台调度遥测与 AI 出口深度状态采集。

同时兼容 Linux `systemd --user` 定时器、独立 `ai-watch` / `h2-keepalive` 以及
Windows `verge daemon`，供 `cproxy status` / `cproxy doctor` / `cproxy ops` / `cproxy verge status` 共用。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from ..ai_registry import AI_EGRESS_GROUPS, AI_GEMINI_KEEPALIVE_GROUP, AI_GROUP_LABELS
from ..backend.api import APIBackend
from ..config import (
    AppPaths,
    ai_claude_order_file,
    ai_gemini_order_file,
    ai_manual_order_file,
    ai_watch_state_file,
    default_paths,
    is_pid_alive,
    read_config,
    runtime_file,
    subscription_info_file,
    traffic_db_file,
    verge_daemon_state_file,
)
from .probe import (
    is_claude_blocked,
    is_gemini_geo_blocked,
    is_iepl_node,
    resolve_current_leaf,
)

USER_SYSTEMD_TIMERS = (
    "cproxy-ai-watch.timer",
    "cproxy-ai-rebalance.timer",
    "cproxy-refresh.timer",
    "cproxy-subscription.timer",
)


def _read_daemon_state_snapshot(paths: AppPaths) -> dict[str, Any]:
    path = verge_daemon_state_file(paths)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _load_watch_telemetry_state(paths: AppPaths) -> tuple[dict[str, Any], float | None]:
    path = ai_watch_state_file(paths)
    if not path.exists():
        return {}, None
    try:
        mtime = path.stat().st_mtime
        data = json.loads(path.read_text(encoding="utf-8"))
        return (data if isinstance(data, dict) else {}), mtime
    except Exception:
        return {}, None


def _parse_list_timers_output(stdout: str, now: float) -> dict[str, dict[str, Any]]:
    ts_re = re.compile(r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})")
    known_units = set(USER_SYSTEMD_TIMERS) | {"clash-proxy-traffic-collector.timer"}
    parsed: dict[str, dict[str, Any]] = {}
    for raw_line in (stdout or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        matched_unit = next((u for u in known_units if u in line), None)
        if not matched_unit:
            continue
        timestamps = ts_re.findall(line)
        next_in_sec: float | None = None
        last_ago_sec: float | None = None
        if len(timestamps) >= 2:
            try:
                next_dt = datetime.strptime(timestamps[0], "%Y-%m-%d %H:%M:%S")
                next_in_sec = max(0.0, next_dt.timestamp() - now)
            except ValueError:
                pass
            try:
                last_dt = datetime.strptime(timestamps[1], "%Y-%m-%d %H:%M:%S")
                last_ago_sec = max(0.0, now - last_dt.timestamp())
            except ValueError:
                pass
        elif len(timestamps) == 1:
            try:
                dt = datetime.strptime(timestamps[0], "%Y-%m-%d %H:%M:%S")
                if "left" in line and not line.startswith("n/a"):
                    next_in_sec = max(0.0, dt.timestamp() - now)
                else:
                    last_ago_sec = max(0.0, now - dt.timestamp())
            except ValueError:
                pass
        parsed[matched_unit] = {
            "active": next_in_sec is not None or ("left" in line and not line.startswith("n/a")),
            "next_in_sec": round(next_in_sec, 1) if next_in_sec is not None else None,
            "last_ago_sec": round(last_ago_sec, 1) if last_ago_sec is not None else None,
        }
    return parsed


def _probe_user_systemd_timers(paths: AppPaths) -> tuple[list[str], list[str]]:
    """检查当前 paths 所属用户的 systemd user 目录下是否安装了 cproxy 定时器及其 active 状态。"""
    user_systemd_dir = paths.config_dir.parent / "systemd" / "user"
    installed = [t for t in USER_SYSTEMD_TIMERS if (user_systemd_dir / t).is_file()]
    if not installed:
        return [], []
    if paths.config_dir != default_paths().config_dir:
        return installed, []
    if sys.platform == "win32":
        return installed, []
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "is-active", *installed],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        lines = [ln.strip() for ln in (proc.stdout or "").splitlines()]
        active = [
            unit
            for idx, unit in enumerate(installed)
            if idx < len(lines) and lines[idx] == "active"
        ]
        return installed, active
    except Exception:
        return installed, []


def _probe_systemd_timer_schedule(paths: AppPaths, now: float) -> dict[str, dict[str, Any]]:
    """查询用户级与系统级 systemd timer 的上次触发与下次倒计时。"""
    user_systemd_dir = paths.config_dir.parent / "systemd" / "user"
    if not any((user_systemd_dir / t).is_file() for t in USER_SYSTEMD_TIMERS):
        return {}
    if paths.config_dir != default_paths().config_dir:
        return {}
    if sys.platform == "win32":
        return {}
    schedule: dict[str, dict[str, Any]] = {}
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "list-timers", "--all", "--no-pager"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            schedule.update(_parse_list_timers_output(proc.stdout, now))
    except Exception:
        pass
    sys_timer = Path("/etc/systemd/system/clash-proxy-traffic-collector.timer")
    if sys_timer.is_file():
        try:
            proc_sys = subprocess.run(
                ["systemctl", "list-timers", "clash-proxy-traffic-collector.timer", "--all", "--no-pager"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if proc_sys.returncode == 0 and proc_sys.stdout:
                schedule.update(_parse_list_timers_output(proc_sys.stdout, now))
        except Exception:
            pass
    return schedule


def _file_age(path: Path, now: float) -> float | None:
    try:
        if path.exists():
            return max(0.0, now - path.stat().st_mtime)
    except OSError:
        pass
    return None


def _order_list_count(path: Path) -> int:
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return len(data)
    except Exception:
        pass
    return 0


def format_h2_keepalive_summary(port: int, stats: dict[str, int | float]) -> str:
    """将保活网关多协议接管与旧进程直通统计格式化为清晰的活跃/累计摘要。"""
    h2_s = int(stats.get("h2_sessions") or 0)
    ws_s = int(stats.get("ws_sessions") or 0)
    h1_s = int(stats.get("http1_sessions") or 0)
    tls_total = h2_s + ws_s + h1_s
    pings = int(stats.get("pings_sent") or 0)
    act_s = int(stats.get("active_sessions") or 0)
    act_p = int(stats.get("active_passthrough") or 0)
    tot_p = int(stats.get("passthrough_sessions") or 0)

    proto_parts = [
        *([f"H2:{h2_s}"] if h2_s > 0 else []),
        *([f"WS:{ws_s}"] if ws_s > 0 else []),
        *([f"H1:{h1_s}"] if h1_s > 0 else []),
    ]
    if proto_parts:
        act_prefix = f"{act_s}活跃/" if act_s > 0 else ""
        tls_part = f"TLS接管 {act_prefix}累计{tls_total} ({'/'.join(proto_parts)})"
    elif act_s > 0:
        tls_part = f"TLS接管 {act_s}活跃"
    else:
        tls_part = "TLS接管 0"

    if act_p > 0:
        pass_tag = f" · 旧进程直通 当前{act_p}/累计{tot_p}"
    elif tot_p > 0:
        pass_tag = f" · 旧进程历史直通 {tot_p}"
    else:
        pass_tag = ""

    return f"127.0.0.1:{port} · {tls_part} · 已发 PING {pings}{pass_tag}"


def collect_scheduler_telemetry(
    paths: AppPaths,
    *,
    max_heartbeat_age_sec: float = 90.0,
    now: float | None = None,
) -> dict[str, Any]:
    """汇总调度与看护遥测：同时兼容 Windows `verge daemon` 与 Linux `systemd --user` 定时器 / `ai-watch`。"""
    ts = time.time() if now is None else now
    daemon_state = _read_daemon_state_snapshot(paths)
    watch_state, watch_mtime = _load_watch_telemetry_state(paths)
    installed_timers, active_timers = _probe_user_systemd_timers(paths)

    raw_pid = daemon_state.get("pid")
    daemon_pid = int(raw_pid) if isinstance(raw_pid, int) and raw_pid > 0 else None
    pid_alive = is_pid_alive(daemon_pid)

    daemon_updated = daemon_state.get("updated_at")
    daemon_ts = float(daemon_updated) if isinstance(daemon_updated, (int, float)) and daemon_updated > 0 else None

    watch_updated = watch_state.get("updated_at")
    if isinstance(watch_updated, (int, float)) and watch_updated > 0:
        watch_ts: float | None = float(watch_updated)
    elif watch_mtime is not None and any(isinstance(watch_state.get(g), dict) for g in AI_EGRESS_GROUPS):
        watch_ts = float(watch_mtime)
    else:
        watch_ts = None

    ts_candidates = [x for x in (daemon_ts, watch_ts) if x is not None]
    updated_at = max(ts_candidates) if ts_candidates else None
    heartbeat_age_sec: float | None = None
    if updated_at is not None and updated_at > 0:
        heartbeat_age_sec = max(0.0, ts - updated_at)

    # 汇总各出口最近判定
    last_verdicts: dict[str, str] = {}
    for gname in AI_EGRESS_GROUPS:
        gs = watch_state.get(gname)
        if isinstance(gs, dict):
            gv = gs.get("last_verdict")
            if isinstance(gv, str) and gv:
                last_verdicts[gname] = gv
            elif gs.get("last_active"):
                last_verdicts[gname] = "ok" if int(gs.get("fail_count") or 0) == 0 else "dead"
    w_verdicts = watch_state.get("last_verdicts")
    if isinstance(w_verdicts, dict):
        for k, v in w_verdicts.items():
            if isinstance(v, str) and v:
                last_verdicts[str(k)] = v
    d_verdicts = daemon_state.get("last_verdicts")
    if isinstance(d_verdicts, dict) and (watch_ts is None or (daemon_ts is not None and daemon_ts >= watch_ts)):
        for k, v in d_verdicts.items():
            if isinstance(v, str) and v:
                last_verdicts[str(k)] = v
    elif isinstance(d_verdicts, dict):
        for k, v in d_verdicts.items():
            if isinstance(v, str) and v and str(k) not in last_verdicts:
                last_verdicts[str(k)] = v

    # 汇总最近重排时间
    reb_candidates: list[float] = []
    for raw_reb in (daemon_state.get("last_rebalance_ts"), watch_state.get("last_rebalance_ts")):
        if isinstance(raw_reb, (int, float)) and raw_reb > 0:
            reb_candidates.append(float(raw_reb))
    for order_fn in (ai_manual_order_file, ai_gemini_order_file, ai_claude_order_file):
        p = order_fn(paths)
        if p.exists():
            try:
                reb_candidates.append(float(p.stat().st_mtime))
            except OSError:
                pass
    last_rebalance_ts = max(reb_candidates) if reb_candidates else None
    rebalance_age_sec = max(0.0, ts - last_rebalance_ts) if last_rebalance_ts is not None else None

    watch_runs = max(
        int(daemon_state.get("watch_runs") or 0),
        int(watch_state.get("watch_runs") or 0),
        1 if watch_ts is not None else 0,
    )
    rebalance_runs = max(
        int(daemon_state.get("rebalance_runs") or 0),
        int(watch_state.get("rebalance_runs") or 0),
        1 if reb_candidates else 0,
    )
    total_switches = max(
        int(daemon_state.get("total_switches") or 0),
        int(watch_state.get("total_switches") or 0),
    )
    total_reaped = max(
        int(daemon_state.get("total_reaped_connections") or 0),
        int(watch_state.get("total_reaped_connections") or 0),
    )

    if pid_alive or (daemon_ts is not None and not installed_timers):
        scheduler_mode = "verge-daemon"
    elif installed_timers:
        scheduler_mode = "systemd-timer"
    elif watch_ts is not None:
        scheduler_mode = "ai-watch"
    else:
        scheduler_mode = "none"

    timers_ok = bool(installed_timers and "cproxy-ai-watch.timer" in active_timers)
    heartbeat_fresh = heartbeat_age_sec is not None and heartbeat_age_sec <= max_heartbeat_age_sec
    daemon_ok = bool(
        heartbeat_fresh
        and (pid_alive or timers_ok or (heartbeat_age_sec is not None and heartbeat_age_sec <= 60.0))
    )
    configured = bool(
        scheduler_mode != "none"
        or bool(read_config(paths).get("verge-mode"))
        or bool(reb_candidates)
    )

    timer_schedule = _probe_systemd_timer_schedule(paths, ts) if configured else {}
    manual_order_count = _order_list_count(ai_manual_order_file(paths))
    gemini_order_count = _order_list_count(ai_gemini_order_file(paths))
    claude_order_count = _order_list_count(ai_claude_order_file(paths))

    v_parts = [
        f"{AI_GROUP_LABELS[g]}={last_verdicts[g]}"
        for g in AI_EGRESS_GROUPS
        if g in last_verdicts
    ]
    watch_summary = ", ".join(v_parts) if v_parts else "就绪"
    if total_switches or total_reaped:
        watch_summary += f" · 切流 {total_switches} / 回收 {total_reaped}"

    if manual_order_count or gemini_order_count or claude_order_count:
        reb_parts = [f"通用 {manual_order_count} 节点", f"Gemini {gemini_order_count} 节点"]
        if claude_order_count:
            reb_parts.append(f"Claude {claude_order_count} 节点")
        rebalance_summary = " · ".join(reb_parts)
    else:
        rebalance_summary = "等待首轮测速"

    def _task_entry(
        name: str,
        unit: str,
        interval: str,
        fallback_active: bool,
        fallback_last_sec: float | None,
        fallback_period_sec: float | None,
        summary_text: str,
    ) -> dict[str, Any]:
        sched_item = timer_schedule.get(unit, {})
        is_act = bool(sched_item.get("active") or (unit in active_timers) or fallback_active)
        last_sec = sched_item.get("last_ago_sec")
        if last_sec is None or (
            fallback_last_sec is not None and fallback_last_sec < float(last_sec)
        ):
            last_sec = round(fallback_last_sec, 1) if fallback_last_sec is not None else None
        next_sec = sched_item.get("next_in_sec")
        if next_sec is None and is_act and last_sec is not None and fallback_period_sec is not None:
            next_sec = round(max(0.0, fallback_period_sec - float(last_sec)), 1)
        return {
            "name": name,
            "unit": unit,
            "interval": interval,
            "active": is_act,
            "last_ago_sec": last_sec,
            "next_in_sec": next_sec,
            "summary": summary_text,
        }

    rt_age = _file_age(runtime_file(paths), ts)
    sub_age = _file_age(subscription_info_file(paths), ts)
    traffic_age = _file_age(traffic_db_file(paths), ts)

    sys_collector_installed = Path("/etc/systemd/system/clash-proxy-traffic-collector.timer").is_file()
    sys_collector_active = bool(
        timer_schedule.get("clash-proxy-traffic-collector.timer", {}).get("active")
        or (scheduler_mode == "verge-daemon" and daemon_ok)
    )

    tasks: list[dict[str, Any]] = [
        _task_entry(
            "ai-watch",
            "cproxy-ai-watch.timer",
            "20s",
            daemon_ok,
            heartbeat_age_sec,
            20.0,
            watch_summary,
        ),
        _task_entry(
            "ai-rebalance",
            "cproxy-ai-rebalance.timer",
            "30m",
            scheduler_mode == "verge-daemon" and daemon_ok,
            rebalance_age_sec,
            1800.0,
            rebalance_summary,
        ),
    ]
    if installed_timers or scheduler_mode == "systemd-timer":
        tasks.extend(
            [
                _task_entry(
                    "refresh",
                    "cproxy-refresh.timer",
                    "15m",
                    False,
                    rt_age,
                    900.0,
                    "运行配置定时同步",
                ),
                _task_entry(
                    "subscription",
                    "cproxy-subscription.timer",
                    "每日 04:00",
                    False,
                    sub_age,
                    None,
                    "订阅与套餐余量更新",
                ),
            ]
        )
        if sys_collector_installed or "clash-proxy-traffic-collector.timer" in timer_schedule:
            tasks.append(
                _task_entry(
                    "traffic-collector",
                    "clash-proxy-traffic-collector.timer",
                    "30s",
                    sys_collector_active,
                    traffic_age,
                    30.0,
                    "进程与域名流量入库",
                )
            )
    elif scheduler_mode == "verge-daemon":
        tasks.append(
            _task_entry(
                "conn-sampler",
                "verge-daemon-sampler",
                "3s",
                daemon_ok,
                heartbeat_age_sec,
                3.0,
                f"跟踪活跃连接 {int(daemon_state.get('sampled_connections') or 0)} 条",
            )
        )
        try:
            from .h2_keepalive import (
                DEFAULT_KEEPALIVE_PORT,
                is_h2_keepalive_running,
                is_local_ca_trusted,
                load_h2_keepalive_stats,
            )

            if is_h2_keepalive_running(paths.state_dir, port=DEFAULT_KEEPALIVE_PORT):
                ca_ok = is_local_ca_trusted(paths.data_dir / "tls" / "cproxy-h2-ca.crt")
                gw_stats = load_h2_keepalive_stats(paths.state_dir)
                gw_summary = (
                    format_h2_keepalive_summary(DEFAULT_KEEPALIVE_PORT, gw_stats)
                    if ca_ok
                    else f"127.0.0.1:{DEFAULT_KEEPALIVE_PORT} · TCP 直通 (待信任 CA)"
                )
                tasks.append(
                    _task_entry(
                        "keepalive-gw",
                        "verge-keepalive-gateway",
                        "4.5s/35s",
                        True,
                        heartbeat_age_sec,
                        4.5,
                        gw_summary,
                    )
                )
        except Exception:
            pass

    from .h2_keepalive import DEFAULT_KEEPALIVE_PORT, is_h2_keepalive_running, load_h2_keepalive_stats

    h2_alive = is_h2_keepalive_running(paths.state_dir)
    if h2_alive and not any(t.get("name") == "keepalive-gw" for t in tasks):
        h2_stats = load_h2_keepalive_stats(paths.state_dir)
        h2_updated = float(h2_stats.get("updated_at") or 0.0)
        h2_age = max(0.0, ts - h2_updated) if h2_updated > 0 else None
        tasks.append(
            {
                "name": "h2-keepalive",
                "unit": "cproxy-h2-keepalive.service",
                "interval": "4.5s",
                "active": True,
                "last_ago_sec": round(h2_age, 1) if h2_age is not None else None,
                "next_in_sec": 4.5,
                "summary": format_h2_keepalive_summary(DEFAULT_KEEPALIVE_PORT, h2_stats),
            }
        )

    return {
        "configured": configured,
        "scheduler_mode": scheduler_mode,
        "daemon_ok": daemon_ok,
        "daemon_pid": daemon_pid,
        "daemon_pid_alive": pid_alive,
        "installed_timers": installed_timers,
        "active_timers": active_timers,
        "updated_at": updated_at,
        "heartbeat_age_sec": round(heartbeat_age_sec, 1) if heartbeat_age_sec is not None else None,
        "rebalance_age_sec": round(rebalance_age_sec, 1) if rebalance_age_sec is not None else None,
        "watch_runs": watch_runs,
        "rebalance_runs": rebalance_runs,
        "total_switches": total_switches,
        "total_reaped_connections": total_reaped,
        "last_verdicts": last_verdicts,
        "tasks": tasks,
    }


def collect_ai_egress_deep_status(
    paths: AppPaths,
    groups_map: dict[str, Any] | None = None,
    scheduler: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, dict[str, Any]]:
    """收集 AI-MANUAL / AI-GEMINI / AI-CLAUDE 的深度状态：看护判定、线路安全性、活跃连接数、顺位备选与冷却数。"""
    from .ai_watch import COOLDOWN_SECONDS
    from .ban import is_node_banned, load_active_bans
    from .h2_keepalive import DEFAULT_KEEPALIVE_PORT, is_h2_keepalive_running, load_h2_keepalive_stats

    ts = time.time() if now is None else now
    sched = scheduler if scheduler is not None else collect_scheduler_telemetry(paths, now=ts)
    last_verdicts = dict(sched.get("last_verdicts") or {})
    watch_state, _ = _load_watch_telemetry_state(paths)

    conn_counts: dict[str, int] = {g: 0 for g in AI_EGRESS_GROUPS}
    try:
        conns_payload = APIBackend(paths).get_connections()
        raw_conns = conns_payload.get("connections") if isinstance(conns_payload, dict) else []
        for c in raw_conns if isinstance(raw_conns, list) else []:
            if not isinstance(c, dict):
                continue
            chains = [str(x) for x in (c.get("chains") or [])]
            for gname in AI_EGRESS_GROUPS:
                if gname in chains:
                    conn_counts[gname] = conn_counts.get(gname, 0) + 1
    except Exception:
        pass

    active_bans = load_active_bans(paths, now=ts)
    details: dict[str, dict[str, Any]] = {}
    for gname in AI_EGRESS_GROUPS:
        gobj = (groups_map or {}).get(gname)
        if gobj is None:
            continue
        leaf = resolve_current_leaf(groups_map or {}, gname) or str(getattr(gobj, "current", "") or "-")
        iepl = is_iepl_node(leaf, paths) if leaf and leaf != "-" else False
        raw_gs = watch_state.get(gname)
        gs: dict[str, Any] = raw_gs if isinstance(raw_gs, dict) else {}
        raw_cd = gs.get("cooldown")
        cooldown_map: dict[str, Any] = raw_cd if isinstance(raw_cd, dict) else {}
        active_cooldowns = sum(
            1
            for _k, v in cooldown_map.items()
            if isinstance(v, (int, float)) and (ts - float(v)) < COOLDOWN_SECONDS
        )
        cooled_set = {
            str(k)
            for k, v in cooldown_map.items()
            if isinstance(v, (int, float)) and (ts - float(v)) < COOLDOWN_SECONDS
        }
        raw_cands = list(getattr(gobj, "candidates", None) or [])
        leaf_cands = [
            str(c)
            for c in raw_cands
            if c
            and str(c) != "AI-AUTO"
            and not (groups_map and str(c) in groups_map and getattr(groups_map[str(c)], "candidates", None))
        ]
        next_standby = [
            c
            for c in leaf_cands
            if c != leaf
            and c not in cooled_set
            and not is_iepl_node(c, paths)
            and not (active_bans and is_node_banned(c, active_bans))
            and not (gname == "AI-GEMINI" and is_gemini_geo_blocked(c, paths, now=ts))
            and not (gname == "AI-CLAUDE" and is_claude_blocked(c, paths, now=ts))
        ]
        if len(next_standby) < 2:
            for c in leaf_cands:
                if (
                    c != leaf
                    and c not in next_standby
                    and not (active_bans and is_node_banned(c, active_bans))
                ):
                    next_standby.append(c)
                if len(next_standby) >= 2:
                    break

        entry: dict[str, Any] = {
            "group": gname,
            "leaf": leaf,
            "verdict": str(last_verdicts.get(gname) or "ok" if sched.get("configured") else "-"),
            "is_iepl": iepl,
            "line_label": "专线/IEPL [风险]" if iepl else "1X 独立 IP [安全]",
            "active_connections": conn_counts.get(gname, 0),
            "next_candidates": next_standby[:2],
            "pool_size": len(leaf_cands),
            "cooldown_count": active_cooldowns,
        }
        if gname == "AI-GEMINI" and is_h2_keepalive_running(paths.state_dir):
            h2_stats = load_h2_keepalive_stats(paths.state_dir)
            h2_s = int(h2_stats.get("h2_sessions") or 0)
            ws_s = int(h2_stats.get("ws_sessions") or 0)
            h1_s = int(h2_stats.get("http1_sessions") or 0)
            ka_group = (groups_map or {}).get(AI_GEMINI_KEEPALIVE_GROUP)
            ka_current = str(getattr(ka_group, "current", "") or "") if ka_group is not None else ""
            bypassed = bool(ka_group is not None and ka_current and ka_current != "H2-KEEPALIVE")
            entry["h2_keepalive"] = {
                "active": True,
                "routed": not bypassed,
                "bypassed": bypassed,
                "routed_target": ka_current or "H2-KEEPALIVE",
                "port": DEFAULT_KEEPALIVE_PORT,
                "pings_sent": int(h2_stats.get("pings_sent") or 0),
                "ws_pings_sent": int(h2_stats.get("ws_pings_sent") or 0),
                "h2_sessions": h2_s,
                "ws_sessions": ws_s,
                "http1_sessions": h1_s,
                "tls_sessions": h2_s + ws_s + h1_s,
                "active_sessions": int(h2_stats.get("active_sessions") or 0),
                "active_passthrough": int(h2_stats.get("active_passthrough") or 0),
                "passthrough_sessions": int(h2_stats.get("passthrough_sessions") or 0),
            }
        details[gname] = entry
    return details
