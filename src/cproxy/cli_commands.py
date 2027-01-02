"""CLI 状态变更命令执行器（从 cli_render.py 拆出以分离渲染与业务编排）。"""

from __future__ import annotations

import json as _json
import os
import sys
from pathlib import Path

import yaml as _yaml

from .backend.api import APIBackend
from .cli_render import (
    ANSI_CYAN,
    ANSI_DIM,
    ANSI_GREEN,
    ANSI_YELLOW,
    TableCell,
    _accent,
    _print_section,
    _render_colored_diff,
    _render_kv,
    _render_kv_colon,
    _render_table,
    _status_label,
    _truthy,
    print_error,
)
from .config import AppPaths, atomic_write_text, default_paths
from .feedback import Spinner
from .geodata import check_country_mmdb
from .install import auto_migrate_from_default_legacy, init_user_layout, is_placeholder_config
from .output import normalize_name
from .process import ProcessBackend, get_status, restart_process, start_process
from .runtime import render_runtime
from .services.refresh import update_source_from_subscription
from .snapshots import (
    compact_snapshots,
    format_relative_time,
    list_snapshots,
    parse_snapshot_time,
    restore_snapshot,
    snapshot_diff,
    snapshot_kind,
    snapshot_tier_label,
    snapshots_dir,
)
from .structured_output import emit_json


def _apply_runtime_reload_if_needed(paths: AppPaths) -> bool:
    try:
        from .config import read_config

        cfg = read_config(paths)
    except Exception:
        cfg = {}
    if isinstance(cfg, dict) and cfg.get("verge-mode") is True:
        try:
            from .services.verge import (
                configured_verge_dir,
                discover_clash_verge_config,
                export_verge_script,
                inject_verge_global_script,
                try_hot_reload_verge_runtime,
            )

            target_dir = configured_verge_dir(paths) or discover_clash_verge_config().source_dir
            if target_dir is not None and target_dir.is_dir():
                inject_verge_global_script(target_dir, paths=paths)
            export_verge_script(paths.config_dir / "clash-verge-script.js", paths=paths)
            return try_hot_reload_verge_runtime(paths, verge_dir=target_dir, force=True)
        except Exception:
            return False
    runtime_path = render_runtime(paths)
    return ProcessBackend(paths).reload_if_running(runtime_path)


def _run_bootstrap(subscription_url: str | None = None) -> int:
    paths = default_paths()
    config_path = init_user_layout(paths)
    migrated_from: Path | None = None
    initialized_from_subscription = False

    if is_placeholder_config(paths):
        migrated_path = auto_migrate_from_default_legacy(paths)
        if migrated_path is not None:
            migrated_from = Path(os.environ.get("CPROXY_LEGACY_ROOT", "/root/clash_proxy")) / "config.yaml"
            config_path = migrated_path
        else:
            if not subscription_url and sys.stdin.isatty() and not _truthy(os.environ.get("CPROXY_NONINTERACTIVE", "")):
                print("未找到可迁移配置。可输入订阅 URL 初始化；直接回车则退出。", file=sys.stderr)
                try:
                    subscription_url = input("订阅 URL: ").strip()
                except (EOFError, KeyboardInterrupt):
                    subscription_url = ""
            if not subscription_url:
                legacy_root = Path(os.environ.get("CPROXY_LEGACY_ROOT", "/root/clash_proxy"))
                legacy_config = legacy_root / "config.yaml"
                raise RuntimeError(
                    "错误: 当前配置为空，且未找到可迁移配置: "
                    f"{legacy_config}\n"
                    "下一步: cproxy bootstrap --subscription-url '<订阅地址>'\n"
                    f"或编辑 {config_path} 后重新执行 cproxy bootstrap"
                )
            with Spinner("正在下载订阅…"):
                config_path = update_source_from_subscription(paths, subscription_url)
            initialized_from_subscription = True

    with Spinner("正在渲染运行配置…") as bootstrap_spinner:
        runtime_path = render_runtime(paths)
        bootstrap_spinner.update("正在启动代理进程…")
        pid = start_process(paths)
        process = ProcessBackend(paths)
        if process.is_runtime_stale(runtime_path):
            APIBackend(paths).reload_config(str(runtime_path))
            process.mark_runtime_applied(runtime_path)
        bootstrap_spinner.update("正在校验运行状态…")
        snapshot = get_status(paths)
    if not snapshot.running:
        raise RuntimeError("错误: 代理启动后状态异常，请执行 cproxy logs --lines 100 排查")

    geodata_check = check_country_mmdb(paths)

    print("一键部署完成")
    print(f"配置文件: {config_path}")
    if migrated_from is not None:
        print(f"已自动迁移旧配置: {migrated_from}")
    if initialized_from_subscription:
        print("已从订阅初始化配置（订阅地址已隐藏）")
    print(f"运行配置: {runtime_path}")
    print(f"代理进程: 运行中 (PID: {pid})")
    print(f"GeoIP: {geodata_check.detail}")
    return 0


def _run_compact_snapshots(
    paths,
    kind: str | None = None,
    dry_run: bool = False,
    raw: bool = False,
    as_json: bool = False,
) -> int:
    report = compact_snapshots(paths, kind=kind, dry_run=dry_run)
    if as_json:
        emit_json(
            "snapshots_compact",
            {
                "dry_run": report.dry_run,
                "total_before": report.total_before,
                "total_after": report.total_after,
                "kept_count": len(report.kept),
                "pruned_count": len(report.pruned),
                "bytes_reclaimed": report.bytes_reclaimed,
                "kept": report.kept,
                "pruned": report.pruned,
            },
        )
        return 0
    if raw:
        for name in report.pruned:
            print(name)
        return 0

    mode_label = "演练（Dry Run）" if report.dry_run else "已完成"
    _print_section(f"快照压缩 - {mode_label}")
    _render_kv_colon(
        [
            ("压缩前总数", str(report.total_before)),
            ("保留快照数", str(report.total_after)),
            ("清理快照数", str(len(report.pruned))),
            ("释放空间", f"{report.bytes_reclaimed} 字节"),
            ("模式", "演练（未实际删除文件）" if report.dry_run else "已实际删除"),
        ]
    )
    if report.pruned:
        print()
        _print_section("已清理快照" if not report.dry_run else "拟清理快照")
        for name in report.pruned:
            print(f"- {name}")
    return 0


def _run_rollback(paths, name: str | None) -> int:
    from .interactive import interactive_supported, select_one

    if name:
        candidate = snapshots_dir(paths) / Path(name).name
        if not candidate.is_file():
            raise RuntimeError(f"错误: 快照不存在: {name}")
        snapshot = candidate
    else:
        if interactive_supported():
            all_snapshots = list_snapshots(paths)
            if not all_snapshots:
                raise RuntimeError("错误: 没有可用的快照")

            items = [s.name for s in all_snapshots]
            annotations = {
                s.name: f"{format_relative_time(parse_snapshot_time(s))} [{snapshot_tier_label(s, i)}]"
                for i, s in enumerate(all_snapshots)
            }
            chosen = select_one("选择要回滚的快照（Esc / q 取消）", items, annotations=annotations)
            if chosen is None:
                print("已取消回滚。")
                return 0
            snapshot = snapshots_dir(paths) / chosen

            diff_lines = snapshot_diff(paths, snapshot)
            print()
            _print_section("差异预览")
            if diff_lines:
                _render_colored_diff(diff_lines, max_lines=30)
            else:
                print("提示: 快照内容与当前目标文件完全一致")

            try:
                reply = input("\n是否确认回滚到此快照？[Y/n]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print("\n已取消回滚。")
                return 0
            if reply not in ("", "y", "yes"):
                print("已取消回滚。")
                return 0
        else:
            runtime_snapshots = list_snapshots(paths, "runtime")
            if not runtime_snapshots:
                raise RuntimeError("错误: 没有可用的运行配置快照")
            snapshot = runtime_snapshots[0]

    target = restore_snapshot(paths, snapshot)
    kind = snapshot_kind(snapshot)
    _print_section("结果")
    print(f"已恢复快照: {snapshot.name}")
    print(f"目标文件: {target}")
    if kind == "runtime":
        if get_status(paths).running:
            with Spinner("正在重启代理以应用回滚…", delay=0.3):
                restart_process(paths)
            print("代理已重启以应用回滚")
        else:
            print("提示: 代理未运行，配置将在下次启动时生效")
    else:
        print("提示: 原始配置已恢复，执行 cproxy render 使其生效")
    return 0


def _run_ban(
    paths: AppPaths,
    pattern: str | None,
    *,
    hours: float | None = None,
    reason: str = "",
    apply: bool = False,
    raw: bool = False,
    as_json: bool = False,
) -> int:
    from .services.ban import add_ban, load_active_bans

    if pattern:
        entry = add_ban(paths, pattern, hours=hours, reason=reason)
        reloaded = _apply_runtime_reload_if_needed(paths) if apply else False
        if as_json:
            emit_json("ban", {"added": entry.to_dict(), "applied": apply, "hot_reloaded": reloaded})
            return 0
        if raw:
            rem = entry.remaining_seconds()
            rem_str = f"{rem / 3600:.1f}h" if rem is not None else "permanent"
            print(f"BANNED\t{entry.pattern}\texpires={rem_str}\treason={entry.reason or '-'}")
            return 0
        ttl_text = f"{hours:g} 小时" if (hours is not None and hours > 0) else "长期有效（直至 unban）"
        print(f"已屏蔽节点模式: {_accent(entry.pattern)}（{ttl_text}）")
        if entry.reason:
            print(f"原因: {entry.reason}")
        if apply:
            print("运行配置: " + ("已重渲染并热重载生效" if reloaded else "已重渲染（代理未运行）"))
        else:
            print("提示: 下次 render / refresh / probe 自动生效，或加 --apply 立即热重载")
        return 0

    bans = load_active_bans(paths)
    if as_json:
        emit_json("ban", {"bans": [item.to_dict() for item in bans]})
        return 0
    if raw:
        for item in bans:
            rem = item.remaining_seconds()
            rem_str = f"{rem / 3600:.1f}h" if rem is not None else "permanent"
            print(f"BAN\t{item.pattern}\texpires={rem_str}\treason={item.reason or '-'}\tcreated={item.created_at}")
        return 0
    _print_section("节点屏蔽列表")
    if not bans:
        print("当前没有生效的节点屏蔽规则（使用 cproxy ban <节点关键词> 添加）")
        return 0
    table_rows: list[list[TableCell]] = []
    for item in bans:
        rem = item.remaining_seconds()
        ttl = f"剩 {rem / 3600:.1f} 小时" if rem is not None else "长期"
        table_rows.append(
            [
                (item.pattern, (ANSI_YELLOW,)),
                (ttl, ()),
                (item.reason or "-", (ANSI_DIM,)),
                (item.created_at or "-", (ANSI_DIM,)),
            ]
        )
    _render_table(["屏蔽模式", "有效期", "原因", "创建时间"], table_rows)
    return 0


def _run_unban(
    paths: AppPaths,
    pattern: str | None,
    *,
    clear_all: bool = False,
    apply: bool = False,
    as_json: bool = False,
) -> int:
    from .services.ban import remove_ban

    if not clear_all and not (pattern and pattern.strip()):
        print_error("错误: 请指定要解除屏蔽的节点模式，或使用 --all 清空全部")
        return 2
    removed = remove_ban(paths, pattern, clear_all=clear_all)
    if not removed:
        if as_json:
            emit_json("unban", {"removed": [], "applied": False, "hot_reloaded": False})
            return 0
        target_desc = "全部规则" if clear_all else f"[{pattern}]"
        print(f"未找到匹配的节点屏蔽规则: {target_desc}")
        return 0
    reloaded = _apply_runtime_reload_if_needed(paths) if apply else False
    if as_json:
        emit_json(
            "unban",
            {
                "removed": [item.pattern for item in removed],
                "applied": apply,
                "hot_reloaded": reloaded,
            },
        )
        return 0
    names = "、".join(item.pattern for item in removed)
    print(f"已解除屏蔽 ({len(removed)} 条): {names}")
    if apply:
        print("运行配置: " + ("已重渲染并热重载生效" if reloaded else "已重渲染（代理未运行）"))
    return 0


def _run_notify(
    paths: AppPaths,
    action: str,
    *,
    webhook: str | None = None,
    desktop: bool = False,
    title: str = "cproxy 测试通知",
    message: str = "这是一条来自 cproxy 的连通性测试消息。",
    as_json: bool = False,
) -> int:
    from .services.notify import (
        clear_notify_config,
        load_notify_config,
        save_notify_config,
        send_notification,
    )

    if action == "clear":
        clear_notify_config(paths)
        if as_json:
            emit_json("notify", {"cleared": True})
        else:
            print("已清除主动告警通知配置")
        return 0

    if action == "set":
        if webhook is None and not desktop:
            print_error("错误: cproxy notify set 需要指定 --webhook <URL> 或 --desktop")
            return 2
        cfg = save_notify_config(paths, webhook_url=webhook, desktop=True if desktop else None)
        if as_json:
            emit_json("notify", cfg.to_dict())
        else:
            print(f"已保存通知配置: 渠道={cfg.channel_kind}，桌面通知={'开启' if cfg.desktop else '关闭'}")
        return 0

    if action == "test":
        send_notification(paths, title, message, event="test", raise_on_error=True)
        cfg = load_notify_config(paths)
        if as_json:
            emit_json("notify", {"tested": True, **cfg.to_dict()})
        else:
            print(f"测试通知已发送（渠道: {cfg.channel_kind}）")
        return 0

    cfg = load_notify_config(paths)
    if as_json:
        emit_json("notify", cfg.to_dict())
        return 0
    _print_section("主动告警通知")
    _render_kv(
        [
            ("状态", _status_label("已启用") if cfg.enabled else "未配置"),
            ("渠道类型", cfg.channel_kind),
            ("Webhook", cfg.to_dict()["webhook_url"] or "-"),
            ("桌面通知", "开启" if cfg.desktop else "关闭"),
            ("配置来源", cfg.source),
        ]
    )
    return 0


def _run_prompt(paths: AppPaths, *, fmt: str = "compact", raw: bool = False, as_json: bool = False) -> int:
    from .services.prompt import collect_prompt_snapshot, format_prompt

    snapshot = collect_prompt_snapshot(paths)
    if as_json:
        emit_json(
            "prompt",
            {
                "format": fmt,
                "text": format_prompt(snapshot, fmt=fmt, raw=raw),
                "snapshot": snapshot,
            },
        )
        return 0
    print(format_prompt(snapshot, fmt=fmt, raw=raw))
    return 0


def _run_rule(
    paths: AppPaths,
    action: str,
    target: str | None = None,
    policy: str | None = None,
    *,
    rule_type: str | None = None,
    comment: str = "",
    clear_all: bool = False,
    apply: bool = False,
    raw: bool = False,
    as_json: bool = False,
) -> int:
    from .services.rules import add_custom_rule, load_custom_rules, remove_custom_rule

    if action == "add":
        if not (target and target.strip()):
            print_error("错误: cproxy rule add 需要指定目标域名/IP/进程（如 cproxy rule add perplexity.ai ai）")
            return 2
        entry = add_custom_rule(paths, target, policy, rule_type=rule_type, comment=comment)
        reloaded = _apply_runtime_reload_if_needed(paths) if apply else False
        if as_json:
            emit_json("rule", {"added": entry.to_dict(), "applied": apply, "hot_reloaded": reloaded})
            return 0
        if raw:
            print(f"RULE_ADDED\t{entry.format_mihomo_rule()}\tcomment={entry.comment or '-'}")
            return 0
        print(f"已添加置顶规则: {_accent(entry.format_mihomo_rule())}")
        if entry.comment:
            print(f"备注: {entry.comment}")
        if apply:
            print("运行配置: " + ("已重渲染并热重载生效" if reloaded else "已重渲染（代理未运行）"))
        else:
            print("提示: 下次 render / refresh 自动注入，或加 --apply 立即热重载")
        return 0

    if action == "remove":
        if not clear_all and not (target and target.strip()):
            print_error("错误: 请指定要移除的规则目标/序号，或使用 --all 清空")
            return 2
        removed = remove_custom_rule(paths, target, clear_all=clear_all)
        reloaded = _apply_runtime_reload_if_needed(paths) if (removed and apply) else False
        if as_json:
            emit_json(
                "rule",
                {
                    "removed": [item.to_dict() for item in removed],
                    "applied": apply,
                    "hot_reloaded": reloaded,
                },
            )
            return 0
        if raw:
            for item in removed:
                print(f"RULE_REMOVED\t{item.format_mihomo_rule()}\tcomment={item.comment or '-'}")
            return 0
        if not removed:
            print(f"未找到匹配的自定义规则: {target or '全部'}")
            return 0
        print(f"已移除自定义规则 ({len(removed)} 条): " + "、".join(r.format_mihomo_rule() for r in removed))
        if apply:
            print("运行配置: " + ("已重渲染并热重载生效" if reloaded else "已重渲染（代理未运行）"))
        return 0

    rules = load_custom_rules(paths)
    if as_json:
        emit_json("rule", {"rules": [item.to_dict() for item in rules]})
        return 0
    if raw:
        for idx, item in enumerate(rules, start=1):
            print(f"RULE\t{idx}\t{item.format_mihomo_rule()}\tcomment={item.comment or '-'}")
        return 0
    _print_section("自定义置顶分流规则")
    if not rules:
        print("当前没有自定义分流规则（示例: cproxy rule add perplexity.ai ai --apply）")
        return 0
    rows: list[list[TableCell]] = []
    for idx, item in enumerate(rules, start=1):
        rows.append(
            [
                (str(idx), (ANSI_DIM,)),
                (item.rule_type, ()),
                (item.value, (ANSI_CYAN,)),
                (item.policy, (ANSI_GREEN,)),
                (item.comment or "-", (ANSI_DIM,)),
            ]
        )
    _render_table(["#", "类型", "匹配目标", "策略出口", "备注"], rows, aligns=["r", "l", "l", "l", "l"])
    return 0


def _run_flush(
    paths: AppPaths,
    target: str | None = None,
    *,
    stale: bool = False,
    raw: bool = False,
    as_json: bool = False,
) -> int:
    from .services.flush import flush_connections

    report = flush_connections(paths, target, stale_only=stale)
    if as_json:
        emit_json("flush", report.to_dict())
        return 0
    if raw:
        print(f"FLUSH\tmode={report.mode}\ttarget={report.target}\tscanned={report.scanned}\tclosed={len(report.closed)}")
        for item in report.closed:
            print(f"CLOSED\t{item.conn_id}\t{item.process}\t{item.host}\t{item.group}\t{item.old_leaf}->{item.active_leaf}")
        return 0

    _print_section("连接清理")
    print(f"扫描连接: {report.scanned} 条  ·  模式: {report.target}")
    if not report.closed:
        print("没有需要断开的连接（当前无分裂或匹配的陈旧长连接）")
        return 0
    print(f"已断开连接: {_accent(len(report.closed))} 条")
    rows: list[list[TableCell]] = []
    for item in report.closed[:15]:
        rows.append(
            [
                (item.process, (ANSI_CYAN,)),
                (item.host, ()),
                (item.group, ()),
                (normalize_name(item.old_leaf), (ANSI_YELLOW,)),
                (normalize_name(item.active_leaf), (ANSI_GREEN,)),
            ]
        )
    _render_table(["进程", "目标主机", "策略组", "原滞留节点", "当前组出口"], rows)
    return 0


def _run_export(
    paths: AppPaths,
    *,
    output: str | None = None,
    redact: bool = False,
    as_json: bool = False,
) -> int:
    from .services.bundle import export_bundle

    bundle = export_bundle(paths, redact=redact)
    if as_json and not output:
        emit_json("export", bundle)
        return 0
    if output:
        out_path = Path(output)
        if out_path.suffix.lower() == ".json":
            text = _json.dumps(bundle, ensure_ascii=False, indent=2) + "\n"
        else:
            text = _yaml.safe_dump(bundle, allow_unicode=True, sort_keys=False, default_flow_style=False)
        atomic_write_text(out_path, text, mode=0o600)
        if as_json:
            emit_json("export", {"output": str(out_path), "redacted": redact})
        else:
            print(f"已导出配置 Bundle: {_accent(out_path)}" + ("（已脱敏）" if redact else ""))
        return 0

    print(_yaml.safe_dump(bundle, allow_unicode=True, sort_keys=False, default_flow_style=False), end="")
    return 0


def _run_import(
    paths: AppPaths,
    file_path: str,
    *,
    replace: bool = False,
    apply: bool = False,
    as_json: bool = False,
) -> int:
    from .services.bundle import import_bundle

    stats = import_bundle(paths, Path(file_path), merge=not replace)
    reloaded = _apply_runtime_reload_if_needed(paths) if apply else False
    stats["applied"] = apply
    stats["hot_reloaded"] = reloaded
    if as_json:
        emit_json("import", stats)
        return 0
    runtime_status = (
        ("已重渲染并热重载生效" if reloaded else "已重渲染（代理未运行）")
        if apply
        else "未自动重渲染（加 --apply 立即生效）"
    )
    _print_section("Bundle 导入结果")
    _render_kv(
        [
            ("配置项更新", f"{stats['config_keys_updated']} 项"),
            ("自定义规则", f"{stats['custom_rules_imported']} 条"),
            ("节点屏蔽项", f"{stats['bans_imported']} 条"),
            ("稳定度排序", "已恢复" if stats["orders_restored"] else "未变更"),
            ("运行配置", runtime_status),
        ]
    )
    return 0
