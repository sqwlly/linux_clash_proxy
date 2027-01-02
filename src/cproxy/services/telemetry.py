"""跨平台调度遥测与 AI 出口深度状态采集。

同时兼容 Linux `systemd --user` 定时器、独立 `ai-watch` / `h2-keepalive` 以及
Windows `verge daemon`，供 `cproxy status` / `cproxy doctor` / `cproxy ops` / `cproxy verge status` 共用。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from ..ai_registry import (
    AI_EGRESS_GROUPS,
    AI_GEMINI_KEEPALIVE_GROUP,
    AI_GROUP_LABELS,
    AI_KEEPALIVE_GROUP_BY_EGRESS,
)
from ..backend.api import APIBackend
from ..config import (
    AppPaths,
    ai_claude_order_file,
    ai_gemini_order_file,
    ai_manual_order_file,
    ai_watch_state_file,
    default_paths,
    is_pid_alive,
    load_yaml_file,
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
            env={**os.environ, "LC_ALL": "C"},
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
                env={**os.environ, "LC_ALL": "C"},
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


def _format_compact_count(value: int) -> str:
    n = max(0, int(value))
    if n < 1_000:
        return str(n)
    if n < 100_000:
        return f"{n / 1_000:.1f}k"
    if n < 1_000_000:
        return f"{round(n / 1_000)}k"
    return f"{n / 1_000_000:.1f}M"


def format_h2_keepalive_compact_summary(
    port: int,
    stats: dict[str, int | float],
    *,
    routed_channels: int | None = None,
    total_channels: int | None = None,
    bypassed: bool = False,
) -> str:
    """供调度系统表格使用的紧凑保活摘要，避免在常规终端宽度下超宽折行。"""
    h2_s = int(stats.get("h2_sessions") or 0)
    ws_s = int(stats.get("ws_sessions") or 0)
    h1_s = int(stats.get("http1_sessions") or 0)
    tls_total = h2_s + ws_s + h1_s
    pings = int(stats.get("pings_sent") or 0)
    act_s = int(stats.get("active_sessions") or 0)

    if bypassed:
        ch_part = (
            f" ({routed_channels}/{total_channels} 接管)"
            if routed_channels is not None and total_channels
            else ""
        )
        return f":{port} · 已被旁路{ch_part}"

    parts = [f":{port}", f"{act_s}活跃"]
    if routed_channels is not None and total_channels:
        parts.append(f"{routed_channels}/{total_channels}接管")
    if tls_total > 0:
        parts.append(f"累计{_format_compact_count(tls_total)}")
    elif pings > 0:
        parts.append(f"PING {_format_compact_count(pings)}")
    return " · ".join(parts)


def _summarize_keepalive_channels(
    groups_map: dict[str, Any] | None,
    *,
    h2_running: bool,
) -> dict[str, Any]:
    configured: list[str] = []
    routed: list[str] = []
    bypassed: dict[str, str] = {}
    per_egress: dict[str, dict[str, str]] = {}
    gmap = groups_map or {}

    for egress_group in AI_EGRESS_GROUPS:
        ka_name = AI_KEEPALIVE_GROUP_BY_EGRESS.get(egress_group, "")
        ka_obj = gmap.get(ka_name) if ka_name else None
        if ka_obj is None:
            per_egress[egress_group] = {
                "group": ka_name,
                "state": "unconfigured",
                "target": "",
            }
            continue
        configured.append(egress_group)
        ka_current = str(getattr(ka_obj, "current", "") or "").strip()
        if not h2_running:
            state = "stopped"
        elif ka_current and ka_current != "H2-KEEPALIVE":
            state = "bypassed"
            bypassed[ka_name] = ka_current
        else:
            state = "active"
            routed.append(egress_group)
        per_egress[egress_group] = {
            "group": ka_name,
            "state": state,
            "target": ka_current or ("H2-KEEPALIVE" if h2_running else ""),
        }

    return {
        "configured": configured,
        "routed": routed,
        "bypassed": bypassed,
        "per_egress": per_egress,
    }


def _is_h2_keepalive_unit_installed(paths: AppPaths) -> bool:
    return (paths.config_dir.parent / "systemd" / "user" / "cproxy-h2-keepalive.service").is_file()


def collect_scheduler_telemetry(
    paths: AppPaths,
    *,
    max_heartbeat_age_sec: float = 90.0,
    now: float | None = None,
    groups_map: dict[str, Any] | None = None,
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
        and (
            pid_alive
            or timers_ok
            or (daemon_pid is None and not installed_timers and heartbeat_age_sec is not None and heartbeat_age_sec <= 60.0)
        )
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

    v_items = [(AI_GROUP_LABELS[g], last_verdicts[g]) for g in AI_EGRESS_GROUPS if g in last_verdicts]
    if v_items and len(v_items) >= 2 and all(val == "ok" for _, val in v_items):
        watch_summary = "全组 ok"
    elif v_items:
        watch_summary = ", ".join(f"{lbl}={val}" for lbl, val in v_items)
    else:
        watch_summary = "就绪"
    if total_switches or total_reaped:
        watch_summary += f" · 切{_format_compact_count(total_switches)}/收{_format_compact_count(total_reaped)}"

    if manual_order_count or gemini_order_count or claude_order_count:
        reb_parts = [f"通用{manual_order_count}", f"Gemini {gemini_order_count}"]
        if claude_order_count:
            reb_parts.append(f"Claude {claude_order_count}")
        rebalance_summary = " · ".join(reb_parts) + " 节点"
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
                    "每日04:00",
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
    h2_unit_installed = _is_h2_keepalive_unit_installed(paths)
    ka_info = _summarize_keepalive_channels(groups_map, h2_running=h2_alive)
    show_h2_row = (h2_alive or h2_unit_installed or bool(ka_info["configured"])) and not any(
        t.get("name") == "keepalive-gw" for t in tasks
    )
    if show_h2_row:
        h2_stats = load_h2_keepalive_stats(paths.state_dir)
        h2_updated = float(h2_stats.get("updated_at") or 0.0)
        h2_age = max(0.0, ts - h2_updated) if h2_updated > 0 else None
        any_bypassed = h2_alive and bool(ka_info["bypassed"])
        total_ch = len(ka_info["configured"])
        routed_ch = len(ka_info["routed"])
        if h2_alive:
            h2_summary = format_h2_keepalive_compact_summary(
                DEFAULT_KEEPALIVE_PORT,
                h2_stats,
                routed_channels=routed_ch if total_ch > 0 else None,
                total_channels=total_ch if total_ch > 0 else None,
                bypassed=any_bypassed,
            )
        else:
            h2_summary = f":{DEFAULT_KEEPALIVE_PORT} · 未运行（长思考无防断流保护）"
        tasks.append(
            {
                "name": "h2-keepalive",
                "unit": "cproxy-h2-keepalive.service",
                "interval": "常驻",
                "active": h2_alive,
                "degraded": any_bypassed,
                "last_ago_sec": round(h2_age, 1) if h2_age is not None else None,
                "next_in_sec": None,
                "summary": h2_summary,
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


def collect_default_egress_status(
    paths: AppPaths,
    groups_map: dict[str, Any] | None = None,
    *,
    raw_connections: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """解析 runtime.yaml 中 MATCH 默认出口的实际链路、存活状态、延迟与活跃连接数。"""
    if not groups_map:
        return None
    try:
        data = load_yaml_file(runtime_file(paths))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    rules = data.get("rules")
    if not isinstance(rules, list):
        return None

    match_group: str | None = None
    for rule in reversed(rules):
        text = str(rule).strip()
        if text.upper().startswith(("MATCH,", "FINAL,")):
            target = text.split(",", 1)[1].strip()
            if target:
                match_group = target
            break
    if not match_group or match_group.upper() in {"DIRECT", "REJECT"} or match_group in AI_EGRESS_GROUPS:
        return None

    root_obj = groups_map.get(match_group)
    if root_obj is None:
        return None

    chain: list[str] = [match_group]
    seen = {match_group}
    cur_name = match_group
    switch_group = match_group
    while True:
        cur_obj = groups_map.get(cur_name)
        if cur_obj is None:
            break
        if str(getattr(cur_obj, "type", "") or "").lower() in {"select", "selector"}:
            switch_group = cur_name
        nxt = str(getattr(cur_obj, "current", "") or "").strip()
        if not nxt or nxt == "-" or nxt in seen:
            break
        chain.append(nxt)
        seen.add(nxt)
        cur_name = nxt

    leaf = chain[-1]
    leaf_obj = groups_map.get(leaf)
    leaf_alive = getattr(leaf_obj, "alive", None) if leaf_obj is not None else getattr(root_obj, "alive", None)
    leaf_delay = getattr(leaf_obj, "delay", None) if leaf_obj is not None else getattr(root_obj, "delay", None)
    leaf_protocol = str(getattr(leaf_obj, "type", "") or "").strip() if leaf_obj is not None else ""

    active_conns = 0
    for c in raw_connections or []:
        if not isinstance(c, dict):
            continue
        chains = [str(x) for x in (c.get("chains") or [])]
        if match_group in chains:
            active_conns += 1

    return {
        "group": match_group,
        "chain": chain,
        "leaf": leaf,
        "switch_group": switch_group,
        "alive": leaf_alive,
        "delay": leaf_delay,
        "protocol": leaf_protocol,
        "is_iepl": is_iepl_node(leaf, paths) if leaf and leaf != "-" else False,
        "active_connections": active_conns,
    }


def collect_ai_egress_deep_status(
    paths: AppPaths,
    groups_map: dict[str, Any] | None = None,
    scheduler: dict[str, Any] | None = None,
    now: float | None = None,
    *,
    raw_connections: list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """收集 AI-MANUAL / AI-GEMINI / AI-CLAUDE 的深度状态：看护判定、线路安全性、真实存活池、保活与连接数。"""
    from .ai_watch import COOLDOWN_SECONDS
    from .ban import is_node_banned, load_active_bans
    from .h2_keepalive import (
        DEFAULT_KEEPALIVE_PORT,
        H2_PING_INTERVAL_SEC,
        PING_INTERVAL_SEC,
        is_h2_keepalive_running,
        load_h2_keepalive_stats,
    )

    ts = time.time() if now is None else now
    sched = scheduler if scheduler is not None else collect_scheduler_telemetry(paths, now=ts, groups_map=groups_map)
    last_verdicts = dict(sched.get("last_verdicts") or {})
    watch_state, _ = _load_watch_telemetry_state(paths)

    conn_counts: dict[str, int] = {g: 0 for g in AI_EGRESS_GROUPS}
    conns_list = raw_connections
    if conns_list is None:
        try:
            conns_payload = APIBackend(paths).get_connections()
            raw_list = conns_payload.get("connections") if isinstance(conns_payload, dict) else []
            conns_list = [c for c in raw_list if isinstance(c, dict)] if isinstance(raw_list, list) else []
        except Exception:
            conns_list = []
    for c in conns_list:
        if not isinstance(c, dict):
            continue
        chains = [str(x) for x in (c.get("chains") or [])]
        for gname in AI_EGRESS_GROUPS:
            if gname in chains:
                conn_counts[gname] = conn_counts.get(gname, 0) + 1

    h2_running = is_h2_keepalive_running(paths.state_dir)
    h2_unit_installed = _is_h2_keepalive_unit_installed(paths)
    ka_info = _summarize_keepalive_channels(groups_map, h2_running=h2_running)

    active_bans = load_active_bans(paths, now=ts)
    details: dict[str, dict[str, Any]] = {}
    gmap = groups_map or {}
    for gname in AI_EGRESS_GROUPS:
        gobj = gmap.get(gname)
        if gobj is None:
            continue
        leaf = resolve_current_leaf(gmap, gname) or str(getattr(gobj, "current", "") or "-")
        leaf_obj = gmap.get(leaf)
        leaf_alive = getattr(leaf_obj, "alive", None) if leaf_obj is not None else getattr(gobj, "alive", None)
        leaf_delay = getattr(leaf_obj, "delay", None) if leaf_obj is not None else None
        if leaf_delay is None:
            # 沿策略组链向下查找最近的实测延迟（兼容 AI-MANUAL -> AI-AUTO -> AI-US 嵌套结构）
            cur_walk = gname
            seen_walk = {cur_walk}
            while cur_walk in gmap:
                w_obj = gmap[cur_walk]
                w_delay = getattr(w_obj, "delay", None)
                if w_delay is not None:
                    leaf_delay = w_delay
                nxt_walk = str(getattr(w_obj, "current", "") or "").strip()
                if not nxt_walk or nxt_walk == "-" or nxt_walk in seen_walk:
                    break
                seen_walk.add(nxt_walk)
                cur_walk = nxt_walk
        leaf_protocol = str(getattr(leaf_obj, "type", "") or "").strip() if leaf_obj is not None else ""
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
            and not (str(c) in gmap and getattr(gmap[str(c)], "candidates", None))
        ]
        dead_cands = {
            c
            for c in leaf_cands
            if c in gmap and getattr(gmap[c], "alive", None) is False
        }
        dead_count = len(dead_cands)
        alive_count = max(0, len(leaf_cands) - dead_count)
        healthy_count = sum(1 for c in leaf_cands if c not in dead_cands and c not in cooled_set)

        next_standby = [
            cand
            for cand in leaf_cands
            if cand != leaf
            and cand not in cooled_set
            and cand not in dead_cands
            and not is_iepl_node(cand, paths)
            and not (active_bans and is_node_banned(cand, active_bans))
            and not (gname == "AI-GEMINI" and is_gemini_geo_blocked(cand, paths, now=ts))
            and not (gname == "AI-CLAUDE" and is_claude_blocked(cand, paths, now=ts))
        ]
        if len(next_standby) < 2:
            for cand in leaf_cands:
                if (
                    cand != leaf
                    and cand not in next_standby
                    and cand not in dead_cands
                    and not (active_bans and is_node_banned(cand, active_bans))
                ):
                    next_standby.append(cand)
                if len(next_standby) >= 2:
                    break
        if len(next_standby) < 2:
            for cand in leaf_cands:
                if (
                    cand != leaf
                    and cand not in next_standby
                    and not (active_bans and is_node_banned(cand, active_bans))
                ):
                    next_standby.append(cand)
                if len(next_standby) >= 2:
                    break

        ch_ka = ka_info["per_egress"].get(gname, {})
        entry: dict[str, Any] = {
            "group": gname,
            "leaf": leaf,
            "delay": leaf_delay,
            "alive": leaf_alive,
            "protocol": leaf_protocol,
            "verdict": str(last_verdicts.get(gname) or "-"),
            "is_iepl": iepl,
            "line_label": "专线/IEPL [风险]" if iepl else "非专线 [安全]",
            "active_connections": conn_counts.get(gname, 0),
            "next_candidates": next_standby[:2],
            "pool_size": len(leaf_cands),
            "alive_count": alive_count,
            "dead_count": dead_count,
            "healthy_count": healthy_count,
            "cooldown_count": active_cooldowns,
            "keepalive_group": str(ch_ka.get("group") or ""),
            "keepalive_state": str(ch_ka.get("state") or "unconfigured"),
            "keepalive_target": str(ch_ka.get("target") or ""),
        }
        if gname == "AI-GEMINI" and (h2_running or bool(ka_info["configured"]) or h2_unit_installed):
            h2_stats = load_h2_keepalive_stats(paths.state_dir)
            h2_s = int(h2_stats.get("h2_sessions") or 0)
            ws_s = int(h2_stats.get("ws_sessions") or 0)
            h1_s = int(h2_stats.get("http1_sessions") or 0)
            ka_group = gmap.get(AI_GEMINI_KEEPALIVE_GROUP)
            ka_current = str(getattr(ka_group, "current", "") or "") if ka_group is not None else ""
            bypassed = bool(h2_running and ka_group is not None and ka_current and ka_current != "H2-KEEPALIVE")
            entry["h2_keepalive"] = {
                "active": h2_running,
                "stopped": not h2_running,
                "routed": h2_running and not bypassed,
                "bypassed": bypassed,
                "any_bypassed": h2_running and bool(ka_info["bypassed"]),
                "bypassed_groups": dict(ka_info["bypassed"]),
                "routed_target": ka_current or ("H2-KEEPALIVE" if h2_running else ""),
                "channels_routed": len(ka_info["routed"]),
                "channels_total": len(ka_info["configured"]),
                "h2_ping_interval_sec": H2_PING_INTERVAL_SEC,
                "ws_ping_interval_sec": PING_INTERVAL_SEC,
                "leaf_protocol": leaf_protocol,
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
