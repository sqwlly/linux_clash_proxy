"""CLI 状态面板、订阅用量、出口徽标与 Verge 旁路状态渲染。"""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta
from typing import Any

from .backend.runtime import delay_state
from .cli_tables import (
    ANSI_DIM,
    ANSI_GREEN,
    ANSI_RED,
    ANSI_YELLOW,
    TableCell,
    _print_section,
    _render_kv,
    _section_heading,
    _style,
)
from .services.ai_watch import VERDICT_LABELS
from .services.subscription_info import SubscriptionUsage
from .services.traffic import format_bytes

_SUBSCRIPTION_LOW_RATIO = 0.2
_SUBSCRIPTION_EXPIRE_SOON_DAYS = 7
_SUBSCRIPTION_EXPIRE_NOTICE_DAYS = 30
_SUBSCRIPTION_STALE_HOURS = 48

def _format_subscription_usage(usage: SubscriptionUsage) -> str:
    """单条订阅用量一行：剩余/总量（含已用占比）与到期日。

    按余量与到期紧迫度着色（正常绿 / 偏低黄 / 耗尽或过期红）；
    total 缺失时退化为展示已用上下行。
    """
    parts: list[str] = []
    if usage.total:
        remaining = usage.remaining or 0
        pct_used = min(100.0, usage.used / usage.total * 100)
        bar_w = 16
        rem_cells = max(0, min(bar_w, round((remaining / usage.total) * bar_w)))
        quota_bar = "█" * rem_cells + "░" * (bar_w - rem_cells)
        text = f"[{quota_bar}]  剩余 {format_bytes(remaining)} / {format_bytes(usage.total)}（已用 {pct_used:.1f}%）"
        if remaining <= 0:
            color = ANSI_RED
        elif remaining < usage.total * _SUBSCRIPTION_LOW_RATIO:
            color = ANSI_YELLOW
        else:
            color = ANSI_GREEN
        parts.append(_style(text, color))
    else:
        parts.append(f"已用 ↓{format_bytes(usage.download or 0)} ↑{format_bytes(usage.upload or 0)}")
    if usage.expire:
        expire_day = _safe_timestamp_date(usage.expire)
        if expire_day is not None:
            days = (expire_day - date.today()).days
            text = f"到期 {expire_day:%Y-%m-%d}"
            if days < 0:
                parts.append(_style(f"{text}（已过期 {-days} 天）", ANSI_RED))
            elif days <= _SUBSCRIPTION_EXPIRE_SOON_DAYS:
                parts.append(_style(f"{text}（剩 {days} 天）", ANSI_YELLOW))
            elif days <= _SUBSCRIPTION_EXPIRE_NOTICE_DAYS:
                parts.append(f"{text}（剩 {days} 天）")
            else:
                parts.append(text)
    stale = _subscription_stale_suffix(usage)
    if stale:
        parts.append(stale)
    return " · ".join(parts)

def _safe_timestamp_date(timestamp: int) -> date | None:
    """Unix 秒 → 本地日期；越界/畸形值返回 None（跳过到期行，不崩面板）。"""
    try:
        return datetime.fromtimestamp(timestamp).date()
    except (ValueError, OSError, OverflowError):
        return None

def _subscription_stale_suffix(usage: SubscriptionUsage) -> str:
    """记录超 48h 未更新时标注数据截至时间，提示订阅刷新可能已失败。"""
    try:
        updated = datetime.fromisoformat(usage.updated_at)
        age = datetime.now() - updated
    except (ValueError, TypeError):
        # 畸形时间串，或带时区的 aware 时间与本地 naive 相减
        return ""
    if age < timedelta(hours=_SUBSCRIPTION_STALE_HOURS):
        return ""
    return f"数据截至 {updated:%m-%d %H:%M}"

def _render_subscription_info(entries: list[tuple[str, SubscriptionUsage]]) -> None:
    """「订阅」区块：主订阅在前、附加机场按配置顺序，各自一行用量。"""
    if not entries:
        return
    print()
    _print_section("订阅")
    _render_kv([(label, _format_subscription_usage(usage)) for label, usage in entries])

def _format_sched_duration(seconds: object, *, suffix: str) -> str:
    if not isinstance(seconds, (int, float)):
        return "-"
    sec = max(0, int(round(float(seconds))))
    if sec < 60:
        return f"{sec}s {suffix}"
    if sec < 3600:
        m, s = divmod(sec, 60)
        return f"{m}m {s:02d}s {suffix}" if m < 10 and s else f"{m}m {suffix}"
    h, rem = divmod(sec, 3600)
    m = rem // 60
    return f"{h}h {m:02d}m {suffix}" if m else f"{h}h {suffix}"

def _egress_delay_cell(delay: object, *, alive: object = None) -> TableCell:
    if alive is False:
        return ("离线", (ANSI_RED,))
    if isinstance(delay, int):
        state = delay_state(delay)
        if state == "ok":
            if delay >= 1500:
                return (f"{delay}ms", (ANSI_RED,))
            if delay >= 500:
                return (f"{delay}ms", (ANSI_YELLOW,))
            return (f"{delay}ms", (ANSI_GREEN,))
        if state == "timeout":
            return ("超时", (ANSI_YELLOW,))
    return ("-", (ANSI_DIM,))

def _egress_keepalive_cell(state: str, port: int = 7895) -> TableCell:
    if state == "active":
        return (f"● :{port}", (ANSI_GREEN,))
    if state == "bypassed":
        return ("⚠ 旁路", (ANSI_RED,))
    if state == "stopped":
        return ("○ 未启", (ANSI_RED,))
    return ("-", (ANSI_DIM,))

def _find_h2_keepalive_info(
    egress_details: dict | None,
) -> tuple[str, dict[str, Any], dict[str, Any]] | tuple[None, None, None]:
    if not isinstance(egress_details, dict):
        return None, None, None
    for gname in ("AI-GEMINI", "AI-MANUAL", "AI-CLAUDE"):
        ginfo = egress_details.get(gname)
        if not isinstance(ginfo, dict):
            continue
        h2_info = ginfo.get("h2_keepalive")
        if isinstance(h2_info, dict) and (h2_info.get("active") or h2_info.get("stopped")):
            return gname, ginfo, h2_info
    return None, None, None

def _print_verge_tick(tick_report, *, raw: bool = False) -> None:
    watch_rep = tick_report.watch_report
    reb_rep = tick_report.rebalance_report
    if raw:
        if watch_rep:
            for item in watch_rep.results:
                verdict = VERDICT_LABELS.get(item.verdict, item.verdict)
                print(f"WATCH\t{item.group}\t{verdict}\t{item.current or '-'}\t{item.target or '-'}", flush=True)
        if reb_rep:
            claude_part = (
                f"\tAI-CLAUDE\t{reb_rep.claude_switched_to or '-'}"
                if getattr(reb_rep, "claude_ordered", ())
                else ""
            )
            print(
                f"REBALANCE\tAI-MANUAL\t{reb_rep.switched_to or '-'}\t"
                f"AI-GEMINI\t{reb_rep.gemini_switched_to or '-'}{claude_part}",
                flush=True,
            )
        return

    ts_label = time.strftime("%H:%M:%S", time.localtime(tick_report.timestamp))
    if watch_rep and watch_rep.results:
        parts: list[str] = []
        for item in watch_rep.results:
            verdict = VERDICT_LABELS.get(item.verdict, item.verdict)
            seg = f"{item.group}={verdict}({item.current or '-'})"
            if item.switched and item.target:
                seg += f"->{item.target}"
            parts.append(seg)
        reaped_n = len(watch_rep.reaped_connections)
        reap_suffix = f" · 回收闲置连接 {reaped_n}" if reaped_n else ""
        print(f"[{ts_label}] 看护: {' | '.join(parts)}{reap_suffix}", flush=True)
    if reb_rep:
        sw_manual = f" -> {reb_rep.switched_to}" if reb_rep.switched_to else ""
        sw_gemini = f" -> {reb_rep.gemini_switched_to}" if reb_rep.gemini_switched_to else ""
        claude_ord = getattr(reb_rep, "claude_ordered", ())
        claude_sw = getattr(reb_rep, "claude_switched_to", None)
        claude_seg = f" | AI-CLAUDE({len(claude_ord)}){f' -> {claude_sw}' if claude_sw else ''}" if claude_ord else ""
        print(
            f"[{ts_label}] 重排: AI-MANUAL({len(reb_rep.ordered)}){sw_manual} | "
            f"AI-GEMINI({len(reb_rep.gemini_ordered)}){sw_gemini}{claude_seg}",
            flush=True,
        )
    for warn in tick_report.warnings:
        print(f"[{ts_label}] 提示: {warn}", flush=True)

def _print_verge_status(rep, *, raw: bool = False) -> None:
    if raw:
        print(
            f"EFFECTIVE\t{'true' if rep.overall_effective else 'false'}\t"
            f"controller={'ok' if rep.controller_ok else 'fail'}\t"
            f"topology={'ok' if rep.topology_ok else 'fail'}\t"
            f"rules={'ok' if rep.rules_ok else 'fail'}\t"
            f"daemon={'ok' if rep.daemon_ok else 'fail'}"
        )
        for eg in rep.egress:
            iepl_tag = "iepl" if eg.is_iepl else "non_iepl"
            print(
                f"EGRESS\t{eg.group}\t{eg.current_group}\t{eg.leaf_node}\t"
                f"{eg.delay_ms if eg.delay_ms is not None else '-'}\t{iepl_tag}\tconns={eg.active_connections}"
            )
        return

    configured = rep.controller_ok and rep.topology_ok and rep.rules_ok and rep.daemon_ok
    status = "正常" if rep.overall_effective else ("降级" if configured else "未就绪")
    print(_section_heading(f"Clash Verge 旁路控制面 · {status}"))
    print("运行模式    Windows Sidecar（由 Clash Verge 管理内核与 TUN）")
    print(f"控制器      {rep.controller} · mihomo {rep.kernel_version}")
    print(f"混合端口    {rep.mixed_port}")

    _print_section("AI 出口")
    verdict_labels = {"ok": "健康", "dead": "异常", "geo_blocked": "地区受限", "missing_group": "未挂载"}
    for eg in rep.egress:
        if not eg.present:
            print(f"{eg.group:<12} 未挂载")
            continue
        d_state = delay_state(eg.delay_ms)
        if d_state == "ok":
            delay_str = f"{eg.delay_ms} ms"
        elif d_state == "timeout":
            delay_str = "超时"
        else:
            delay_str = "未测速"
        line_tag = "专线/IEPL 风险" if eg.is_iepl else "非专线独立 IP"
        verdict_label = verdict_labels.get(eg.last_verdict, eg.last_verdict)
        print(f"{eg.group:<12} {eg.leaf_node}")
        print(f"{'':<12} {verdict_label} · 延迟 {delay_str} · 活跃连接 {eg.active_connections} · {line_tag}")
        if eg.current_group != eg.leaf_node:
            print(f"{'':<12} 路由路径 {eg.current_group} -> {eg.leaf_node}")

    _print_section("调度运行")
    daemon_status = "运行中" if rep.daemon_ok else "未运行或心跳超时"
    pid_str = f" · PID {rep.daemon_pid}" if rep.daemon_pid else ""
    heartbeat_str = f"{rep.heartbeat_age_sec:.1f} 秒前" if rep.heartbeat_age_sec is not None else "无记录"
    watch_age_str = f"{rep.last_watch_age_sec:.1f} 秒前" if rep.last_watch_age_sec is not None else "无记录"
    watch_str = "正常" if rep.watch_ok else "异常或结果过期"
    storm_str = " · 切流风暴" if rep.switch_storm else ""
    print(f"守护进程    {daemon_status}{pid_str} · 心跳 {heartbeat_str}")
    print(f"最近看护    {watch_age_str} · 结果 {watch_str} · 累计 {rep.watch_runs} 次")
    print(f"稳定度重排  累计 {rep.rebalance_runs} 次")
    print(f"节点切流    近 10 分钟 {rep.switches_last_10m} 次 · 累计 {rep.total_switches} 次{storm_str}")
    print(f"连接回收    累计 {rep.total_reaped_connections} 条")

    _print_section("配置检查")
    topology_str = f"已挂载 {len(rep.groups_present)}/3" if rep.topology_ok else "缺失 " + ", ".join(rep.missing_groups)
    rules_str = "正常" if rep.rules_ok else "未挂载"
    print(f"策略组      {topology_str}")
    claude_rules_suffix = (
        f" · AI-CLAUDE {rep.ai_claude_rules_count} 条" if getattr(rep, "ai_claude_rules_count", 0) > 0 else ""
    )
    print(
        f"分流规则    {rules_str} · AI-MANUAL {rep.ai_manual_rules_count} 条"
        f" · AI-GEMINI {rep.ai_gemini_rules_count} 条{claude_rules_suffix}"
    )

    if rep.remedies:
        _print_section("建议操作")
        for idx, item in enumerate(rep.remedies, start=1):
            print(f"{idx}. {item}")
