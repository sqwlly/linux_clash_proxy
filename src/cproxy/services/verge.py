"""Clash Verge (Rev) 旁路调度服务（Windows / 跨平台 Sidecar 模式）。

由 Clash Verge 负责内核生命周期、订阅拉取、TUN/系统代理与 GUI；
本模块通过 External Controller REST API 接管运行时动态调度：
1. 自动发现 Clash Verge 的 `external-controller`、`secret` 与 `mixed-port` 并生成旁路配置；
2. 导出 Clash Verge 全局扩展预处理脚本（`clash-verge-script.js`）；
3. 常驻守护循环（`cproxy verge daemon`）：高频采样 `/connections` 字节增量（Windows 免 `ss` 精确感知连接空闲时长）、
   每 20s 执行 `ai-watch` 语义看门狗与闲置 HTTP/2 连接池回收、每 30m 执行纯 API `ai-rebalance` 多轮测速与优选切流。
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path
from typing import Any

import yaml

from ..backend.api import APIBackend, APIUnavailableError, normalize_controller_endpoint
from ..config import (
    AppPaths,
    ai_claude_order_file,
    ai_gemini_order_file,
    ai_manual_order_file,
    ai_prefer_sync_file,
    ai_watch_state_file,
    atomic_write_bytes,
    atomic_write_text,
    config_file,
    default_paths,
    load_yaml_file,
    read_config,
    verge_daemon_state_file,
)
from .ai_watch import AIWatchService, WatchReport, sample_connections_activity
from .probe import is_claude_blocked, is_gemini_geo_blocked, is_iepl_node, resolve_current_leaf
from .rebalance import RebalanceReport, RebalanceService

logger = logging.getLogger(__name__)

DEFAULT_VERGE_CONTROLLER = "127.0.0.1:9097"
DEFAULT_VERGE_MIXED_PORT = 7897
REQUIRED_VERGE_GROUPS = ("AI-MANUAL", "AI-GEMINI", "AI-AUTO")
AI_WATCH_GROUPS = ("AI-MANUAL", "AI-GEMINI")
SWITCH_STORM_WINDOW_SEC = 600.0
SWITCH_STORM_THRESHOLD = 6
SWITCH_HISTORY_LIMIT = 120
USER_SYSTEMD_TIMERS = (
    "cproxy-ai-watch.timer",
    "cproxy-ai-rebalance.timer",
    "cproxy-refresh.timer",
    "cproxy-subscription.timer",
)


@dataclass(frozen=True)
class VergeDetectedConfig:
    controller: str
    secret: str
    mixed_port: int
    source_dir: Path | None = None


@dataclass
class VergeTickReport:
    timestamp: float
    sampled_connections: int = 0
    watch_report: WatchReport | None = None
    rebalance_report: RebalanceReport | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass
class VergeInstallReport:
    config_path: Path
    controller: str
    mixed_port: int
    secret_configured: bool
    verge_dir: Path | None = None
    injected_script_path: Path | None = None
    fallback_script_path: Path | None = None
    chain_enabled: bool = False


@dataclass
class VergeEgressStatus:
    group: str
    present: bool
    current_group: str = "-"
    leaf_node: str = "-"
    delay_ms: int | None = None
    alive: bool | None = None
    is_iepl: bool = False
    active_connections: int = 0
    last_verdict: str = "-"


@dataclass
class VergeStatusReport:
    overall_effective: bool
    controller: str
    mixed_port: int
    controller_ok: bool
    kernel_version: str = "-"
    topology_ok: bool = False
    groups_present: list[str] = field(default_factory=list)
    missing_groups: list[str] = field(default_factory=list)
    rules_ok: bool = False
    ai_manual_rules_count: int = 0
    ai_gemini_rules_count: int = 0
    ai_claude_rules_count: int = 0
    daemon_ok: bool = False
    daemon_pid: int | None = None
    daemon_pid_alive: bool = False
    heartbeat_age_sec: float | None = None
    watch_ok: bool = False
    last_watch_age_sec: float | None = None
    watch_runs: int = 0
    rebalance_runs: int = 0
    total_switches: int = 0
    switches_last_10m: int = 0
    switch_storm: bool = False
    total_reaped_connections: int = 0
    scheduler_mode: str = "none"
    active_timers: list[str] = field(default_factory=list)
    installed_timers: list[str] = field(default_factory=list)
    rebalance_age_sec: float | None = None
    egress: list[VergeEgressStatus] = field(default_factory=list)
    remedies: list[str] = field(default_factory=list)


def candidate_clash_verge_dirs(home: Path | None = None) -> list[Path]:
    """返回 Windows / macOS / Linux 下 Clash Verge (Rev) 的标准配置目录候选。"""
    base_home = home or Path.home()
    candidates: list[Path] = []
    appdata = os.environ.get("APPDATA")
    localappdata = os.environ.get("LOCALAPPDATA")
    if appdata:
        candidates.append(Path(appdata) / "io.github.clash-verge-rev.clash-verge-rev")
        candidates.append(Path(appdata) / "clash-verge")
    if localappdata:
        candidates.append(Path(localappdata) / "io.github.clash-verge-rev.clash-verge-rev")
    candidates.extend(
        [
            base_home / "AppData" / "Roaming" / "io.github.clash-verge-rev.clash-verge-rev",
            base_home / ".config" / "io.github.clash-verge-rev.clash-verge-rev",
            base_home / ".local" / "share" / "io.github.clash-verge-rev.clash-verge-rev",
            base_home / "Library" / "Application Support" / "io.github.clash-verge-rev.clash-verge-rev",
            base_home / ".config" / "clash-verge",
        ]
    )
    deduped: list[Path] = []
    seen: set[str] = set()
    for path in candidates:
        key = str(path)
        if key not in seen:
            seen.add(key)
            deduped.append(path)
    return deduped


def _safe_load_yaml_dict(path: Path) -> dict[str, Any]:
    """容错读取 YAML 字典；遇到文件损坏、半写截断或非字典顶层时返回空字典。"""
    try:
        data = load_yaml_file(path)
    except (yaml.YAMLError, UnicodeDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def discover_clash_verge_config(
    verge_dir: Path | None = None,
    *,
    home: Path | None = None,
) -> VergeDetectedConfig:
    """从 Clash Verge 目录的 `clash-verge.yaml` / `verge.yaml` / `config.yaml` 自动读取控制器与端口配置。"""
    dirs = [verge_dir] if verge_dir is not None else candidate_clash_verge_dirs(home=home)
    for d in dirs:
        if d is None or not d.is_dir():
            continue
        runtime_cfg = _safe_load_yaml_dict(d / "clash-verge.yaml") or _safe_load_yaml_dict(d / "config.yaml")
        verge_cfg = _safe_load_yaml_dict(d / "verge.yaml")
        if not runtime_cfg and not verge_cfg:
            continue

        raw_controller = str(
            runtime_cfg.get("external-controller")
            or verge_cfg.get("clash_core_external_controller")
            or DEFAULT_VERGE_CONTROLLER
        ).strip()
        controller = normalize_controller_endpoint(raw_controller) or DEFAULT_VERGE_CONTROLLER
        secret = str(
            runtime_cfg.get("secret")
            or verge_cfg.get("clash_core_secret")
            or ""
        ).strip()
        raw_port = (
            runtime_cfg.get("mixed-port")
            or verge_cfg.get("verge_mixed_port")
            or runtime_cfg.get("port")
            or DEFAULT_VERGE_MIXED_PORT
        )
        try:
            mixed_port = int(raw_port)
        except (TypeError, ValueError):
            mixed_port = DEFAULT_VERGE_MIXED_PORT
        return VergeDetectedConfig(
            controller=controller,
            secret=secret,
            mixed_port=mixed_port,
            source_dir=d,
        )

    return VergeDetectedConfig(
        controller=DEFAULT_VERGE_CONTROLLER,
        secret="",
        mixed_port=DEFAULT_VERGE_MIXED_PORT,
        source_dir=None,
    )


def init_verge_config(
    paths: AppPaths,
    *,
    controller: str | None = None,
    secret: str | None = None,
    mixed_port: int | None = None,
    verge_dir: Path | None = None,
) -> tuple[Path, VergeDetectedConfig]:
    """初始化或更新供 Clash Verge 旁路模式使用的 `config.yaml`。"""
    detected = discover_clash_verge_config(verge_dir)
    raw_controller = (controller or detected.controller or DEFAULT_VERGE_CONTROLLER).strip()
    eff_controller = normalize_controller_endpoint(raw_controller) or DEFAULT_VERGE_CONTROLLER
    eff_secret = secret if secret is not None else detected.secret
    eff_port = int(mixed_port) if mixed_port is not None else detected.mixed_port

    cfg_path = config_file(paths)
    existing = read_config(paths) if cfg_path.exists() else {}
    merged = dict(existing) if isinstance(existing, dict) else {}
    merged["verge-mode"] = True
    merged["external-controller"] = eff_controller
    merged["secret"] = eff_secret
    merged["mixed-port"] = eff_port

    rendered = yaml.safe_dump(merged, allow_unicode=True, sort_keys=False, default_flow_style=False)
    atomic_write_text(cfg_path, rendered, mode=0o600)

    final_detected = VergeDetectedConfig(
        controller=eff_controller,
        secret=eff_secret,
        mixed_port=eff_port,
        source_dir=detected.source_dir,
    )
    return cfg_path, final_detected


def load_verge_preprocess_script() -> str:
    """读取内置的 Clash Verge 全局扩展脚本 `clash-verge-script.js`。"""
    try:
        res = files("cproxy").joinpath("data/verge/clash-verge-script.js")
        return res.read_text(encoding="utf-8")
    except Exception:
        repo_fallback = Path(__file__).resolve().parents[3] / "scripts" / "clash-verge-script.js"
        return repo_fallback.read_text(encoding="utf-8")


def _clean_prefer_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [str(item).strip() for item in raw if item is not None and str(item).strip()]


def render_verge_preprocess_script(paths: AppPaths | None = None) -> str:
    """渲染内置 Clash Verge 全局扩展脚本，并注入 config.yaml 中的 ai-*-prefer 偏好顺序。"""
    content = load_verge_preprocess_script()
    if paths is None:
        return content
    try:
        cfg = read_config(paths)
    except Exception:
        cfg = {}
    if not isinstance(cfg, dict):
        return content
    for cfg_key, js_const in (
        ("ai-claude-prefer", "AI_CLAUDE_PREFER"),
        ("ai-gemini-prefer", "AI_GEMINI_PREFER"),
        ("ai-manual-prefer", "AI_MANUAL_PREFER"),
    ):
        prefs = _clean_prefer_list(cfg.get(cfg_key))
        if prefs:
            placeholder = f"const {js_const} = [];"
            replacement = f"const {js_const} = {json.dumps(prefs, ensure_ascii=False)};"
            content = content.replace(placeholder, replacement, 1)
    return content


def export_verge_script(output_path: Path | None = None, *, paths: AppPaths | None = None) -> str:
    """导出 Clash Verge 全局扩展脚本内容；若给定 output_path 则写入文件。"""
    content = render_verge_preprocess_script(paths)
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(content, encoding="utf-8")
    return content


def inject_verge_global_script(verge_dir: Path, *, paths: AppPaths | None = None) -> tuple[Path, bool]:
    """将全局扩展脚本直接注入 Clash Verge 的 `profiles/Script.js`，并在 `profiles.yaml` 的 `chain` 中自动启用。

    返回 `(写入的 JS 路径, 是否自动启用了 chain)`。
    """
    content = render_verge_preprocess_script(paths)
    profiles_yaml = verge_dir / "profiles.yaml"
    script_uid = "Script"
    script_filename = "Script.js"
    chain_enabled = False

    if profiles_yaml.exists():
        raw_profiles = _safe_load_yaml_dict(profiles_yaml)
        if raw_profiles:
            profiles_data = dict(raw_profiles)
            items = profiles_data.get("items")
            items_list = list(items) if isinstance(items, list) else []
            found_item = None
            for item in items_list:
                if not isinstance(item, dict):
                    continue
                itype = str(item.get("type") or "").lower()
                iuid = str(item.get("uid") or "")
                ifile = str(item.get("file") or "")
                if itype == "script" or iuid == "Script" or ifile == "Script.js":
                    found_item = item
                    break
            modified = False
            if found_item is not None:
                script_uid = str(found_item.get("uid") or "Script")
                script_filename = str(found_item.get("file") or "Script.js")
            else:
                items_list.append(
                    {
                        "uid": script_uid,
                        "type": "script",
                        "name": "cproxy AI Global Script",
                        "file": script_filename,
                    }
                )
                profiles_data["items"] = items_list
                modified = True

            chain = profiles_data.get("chain")
            chain_list = list(chain) if isinstance(chain, list) else []
            if script_uid not in chain_list:
                chain_list.append(script_uid)
                profiles_data["chain"] = chain_list
                modified = True
            chain_enabled = True

            if modified:
                bak_yaml = profiles_yaml.with_suffix(".yaml.bak")
                if not bak_yaml.exists():
                    try:
                        atomic_write_bytes(bak_yaml, profiles_yaml.read_bytes(), mode=0o600)
                    except OSError:
                        pass
                rendered = yaml.safe_dump(profiles_data, allow_unicode=True, sort_keys=False, default_flow_style=False)
                atomic_write_text(profiles_yaml, rendered, mode=0o600)

    profiles_dir = verge_dir / "profiles"
    profiles_dir.mkdir(parents=True, exist_ok=True)
    target_js = profiles_dir / script_filename
    if target_js.exists():
        try:
            old_js = target_js.read_text(encoding="utf-8", errors="replace")
            if old_js.strip() and old_js != content:
                bak_js = target_js.with_suffix(".js.bak")
                if not bak_js.exists():
                    atomic_write_text(bak_js, old_js, mode=0o600)
        except OSError:
            pass
    atomic_write_text(target_js, content, mode=0o600)
    return target_js, chain_enabled


def _resolve_verge_global_script_filename(profiles_data: dict[str, Any], *, exclude_uid: str = "") -> str:
    """从 profiles.yaml 中解析全局扩展脚本文件名（与 inject_verge_global_script 一致）。"""
    items = [it for it in (profiles_data.get("items") or []) if isinstance(it, dict)]
    uid_map = {str(it.get("uid") or ""): it for it in items if it.get("uid")}
    chain = profiles_data.get("chain")
    if isinstance(chain, list):
        for uid in chain:
            suid = str(uid or "")
            if not suid or suid == exclude_uid:
                continue
            item = uid_map.get(suid)
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "").lower()
            ifile = str(item.get("file") or "")
            if itype == "script" or suid == "Script" or ifile.lower().endswith(".js"):
                return ifile or "Script.js"
    for item in items:
        iuid = str(item.get("uid") or "")
        if exclude_uid and iuid == exclude_uid:
            continue
        itype = str(item.get("type") or "").lower()
        ifile = str(item.get("file") or "")
        if itype == "script" or iuid == "Script" or ifile == "Script.js":
            return ifile or "Script.js"
    return "Script.js"


def try_hot_reload_verge_runtime(
    paths: AppPaths,
    verge_dir: Path | None = None,
    *,
    force: bool = False,
) -> bool:
    """将 Clash Verge 当前生效配置重新应用订阅局部 `option.script` 与全局扩展脚本并通过
    `PUT /configs?force=true` 内存热加载到运行中的 `verge-mihomo`，无需等待用户手工点「订阅 -> 刷新」。
    """
    import shutil
    import subprocess
    import tempfile

    node_bin = shutil.which("node")
    if not node_bin:
        logger.warning("verge hot-reload skipped: node binary not found in PATH")
        return False

    target_dir = verge_dir
    if target_dir is None:
        target_dir = discover_clash_verge_config().source_dir
    if target_dir is None or not target_dir.is_dir():
        logger.warning("verge hot-reload skipped: Clash Verge directory not found")
        return False

    verge_runtime_yaml = target_dir / "clash-verge.yaml"
    if not verge_runtime_yaml.is_file():
        logger.warning("verge hot-reload skipped: missing %s", verge_runtime_yaml)
        return False

    profile_name = "VergeProfile"
    prof_script_uid = ""
    prof_script_path: Path | None = None
    global_script_filename = "Script.js"
    profiles_yaml = target_dir / "profiles.yaml"
    if profiles_yaml.is_file():
        raw_profiles = _safe_load_yaml_dict(profiles_yaml)
        if raw_profiles:
            current_uid = str(raw_profiles.get("current") or "")
            items = [it for it in (raw_profiles.get("items") or []) if isinstance(it, dict)]
            uid_map = {str(it.get("uid") or ""): it for it in items if it.get("uid")}
            cur_item = uid_map.get(current_uid)
            if isinstance(cur_item, dict):
                profile_name = str(cur_item.get("name") or cur_item.get("file") or profile_name)
                opt = cur_item.get("option")
                prof_script_uid = str(opt.get("script") or "") if isinstance(opt, dict) else ""
                prof_script_item = uid_map.get(prof_script_uid)
                if isinstance(prof_script_item, dict) and prof_script_item.get("file"):
                    cand_js = (target_dir / "profiles" / str(prof_script_item["file"])).resolve()
                    if cand_js.is_file():
                        prof_script_path = cand_js
            global_script_filename = _resolve_verge_global_script_filename(
                raw_profiles,
                exclude_uid=prof_script_uid,
            )

    global_script_js = target_dir / "profiles" / global_script_filename
    if not global_script_js.is_file():
        logger.warning("verge hot-reload skipped: missing global script %s", global_script_js)
        return False

    api = APIBackend(paths)
    try:
        groups_map = api.get_groups()
    except Exception as exc:
        logger.warning("verge hot-reload skipped: failed to query controller groups: %s", exc)
        return False

    if (
        not force
        and "AI-MANUAL-KEEPALIVE" in groups_map
        and "AI-GEMINI-KEEPALIVE" in groups_map
        and "AI-CLAUDE" in groups_map
        and "AI-CLAUDE-KEEPALIVE" in groups_map
    ):
        return True

    raw_base = _safe_load_yaml_dict(verge_runtime_yaml)
    if not raw_base or not raw_base.get("proxies"):
        logger.warning("verge hot-reload skipped: empty or unreadable %s", verge_runtime_yaml)
        return False

    # 订阅局部脚本先于全局脚本执行，确保全局 AI 规则不被局部脚本抢占、代理重名被全局脚本统一去重
    script_paths: list[Path] = []
    if prof_script_path is not None:
        script_paths.append(prof_script_path)
    resolved_global = global_script_js.resolve()
    if resolved_global not in script_paths:
        script_paths.append(resolved_global)

    try:
        selectors = api.selector_now()
    except Exception:
        selectors = {}
    cur_manual = groups_map["AI-MANUAL"].current if "AI-MANUAL" in groups_map else None
    cur_gemini = groups_map["AI-GEMINI"].current if "AI-GEMINI" in groups_map else None
    cur_claude = groups_map["AI-CLAUDE"].current if "AI-CLAUDE" in groups_map else None

    try:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            in_json = td_path / "in.json"
            out_json = td_path / "out.json"
            runner_js = td_path / "run.js"
            in_json.write_text(json.dumps(raw_base, ensure_ascii=False), encoding="utf-8")
            js_list_literal = json.dumps([str(p) for p in script_paths])
            runner_js.write_text(
                "const fs = require('fs');\n"
                "const vm = require('vm');\n"
                f"let cfg = JSON.parse(fs.readFileSync({json.dumps(str(in_json))}, 'utf8'));\n"
                f"for (const p of {js_list_literal}) {{\n"
                "  const code = fs.readFileSync(p, 'utf8') + '\\n;globalThis.__main = main;';\n"
                "  const ctx = { console, globalThis: {} };\n"
                "  ctx.globalThis = ctx;\n"
                "  vm.createContext(ctx);\n"
                "  vm.runInContext(code, ctx);\n"
                f"  cfg = ctx.__main(cfg, {json.dumps(profile_name)});\n"
                "}\n"
                f"fs.writeFileSync({json.dumps(str(out_json))}, JSON.stringify(cfg));\n",
                encoding="utf-8",
            )
            node_run_kwargs: dict[str, Any] = {}
            if sys.platform == "win32":
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                if flags:
                    node_run_kwargs["creationflags"] = flags
            subprocess.run(
                [node_bin, str(runner_js)],
                check=True,
                capture_output=True,
                timeout=15.0,
                **node_run_kwargs,
            )
            new_cfg = json.loads(out_json.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("verge hot-reload failed while executing preprocess scripts: %s", exc)
        return False

    if not isinstance(new_cfg, dict):
        logger.warning("verge hot-reload failed: preprocess scripts returned non-dict config")
        return False

    # 兜底按名称去重 proxies，避免重复热重载时局部脚本追加的同名回环代理导致 mihomo PUT /configs 拒绝
    raw_new_proxies = new_cfg.get("proxies")
    if isinstance(raw_new_proxies, list):
        deduped_proxies: list[Any] = []
        seen_proxy_names: set[str] = set()
        for proxy in raw_new_proxies:
            if isinstance(proxy, dict) and proxy.get("name"):
                pname = str(proxy["name"])
                if pname in seen_proxy_names:
                    continue
                seen_proxy_names.add(pname)
            deduped_proxies.append(proxy)
        new_cfg["proxies"] = deduped_proxies

    rp_map = new_cfg.get("rule-providers")
    if isinstance(rp_map, dict):
        for rp in rp_map.values():
            if isinstance(rp, dict) and isinstance(rp.get("path"), str):
                if rp["path"].startswith("./"):
                    rp["path"] = rp["path"][2:]

    from ..backend.runtime import _load_ai_claude_order, _load_ai_gemini_order, _load_ai_manual_order
    from .ban import filter_unbanned_nodes, is_node_banned, load_active_bans
    from .nodelist import apply_prefer_order

    cfg_local = read_config(paths)
    manual_prefer = _clean_prefer_list(cfg_local.get("ai-manual-prefer")) if isinstance(cfg_local, dict) else []
    gemini_prefer = _clean_prefer_list(cfg_local.get("ai-gemini-prefer")) if isinstance(cfg_local, dict) else []
    claude_prefer = _clean_prefer_list(cfg_local.get("ai-claude-prefer")) if isinstance(cfg_local, dict) else []

    active_bans = load_active_bans(paths)
    manual_order = _load_ai_manual_order(paths)
    gemini_order = _load_ai_gemini_order(paths)
    claude_order = _load_ai_claude_order(paths)

    def _apply_learned_order(leaves: list[str], order: list[str]) -> list[str]:
        if not order or not leaves:
            return list(leaves)
        leaf_set = set(leaves)
        front: list[str] = []
        seen: set[str] = set()
        for item in order:
            if item in leaf_set and item not in seen:
                seen.add(item)
                front.append(item)
        return front + [x for x in leaves if x not in seen]

    for grp in new_cfg.get("proxy-groups") or []:
        if not isinstance(grp, dict) or not isinstance(grp.get("proxies"), list):
            continue
        gname = str(grp.get("name") or "")
        if gname in ("AI-US", "AI-SG") and active_bans:
            grp["proxies"] = filter_unbanned_nodes([str(x) for x in grp["proxies"]], active_bans, keep_fallback=True)
        elif gname == "AI-MANUAL":
            raw_members = [str(x) for x in grp["proxies"]]
            has_auto = "AI-AUTO" in raw_members
            leaves = [x for x in raw_members if x != "AI-AUTO"]
            if active_bans:
                leaves = filter_unbanned_nodes(leaves, active_bans, keep_fallback=True)
            leaves = _apply_learned_order(leaves, manual_order)
            if manual_prefer:
                leaves = apply_prefer_order(leaves, manual_prefer)
            if cur_manual and cur_manual in leaves and not (active_bans and is_node_banned(cur_manual, active_bans)):
                leaves = [cur_manual] + [x for x in leaves if x != cur_manual]
            grp["proxies"] = leaves + (["AI-AUTO"] if has_auto else [])
        elif gname == "AI-GEMINI":
            leaves = [str(x) for x in grp["proxies"]]
            if active_bans:
                leaves = filter_unbanned_nodes(leaves, active_bans, keep_fallback=True)
            leaves = _apply_learned_order(leaves, gemini_order)
            if gemini_prefer:
                leaves = apply_prefer_order(leaves, gemini_prefer)
            clean_leaves = [x for x in leaves if not is_gemini_geo_blocked(x, paths)]
            if clean_leaves and len(clean_leaves) < len(leaves):
                leaves = clean_leaves + [x for x in leaves if is_gemini_geo_blocked(x, paths)]
            if (
                cur_gemini
                and cur_gemini in leaves
                and not (active_bans and is_node_banned(cur_gemini, active_bans))
                and not is_gemini_geo_blocked(cur_gemini, paths)
            ):
                leaves = [cur_gemini] + [x for x in leaves if x != cur_gemini]
            grp["proxies"] = leaves
        elif gname == "AI-CLAUDE":
            leaves = [str(x) for x in grp["proxies"]]
            if active_bans:
                leaves = filter_unbanned_nodes(leaves, active_bans, keep_fallback=True)
            leaves = _apply_learned_order(leaves, claude_order)
            if claude_prefer:
                leaves = apply_prefer_order(leaves, claude_prefer)
            clean_leaves = [x for x in leaves if not is_claude_blocked(x, paths)]
            if clean_leaves and len(clean_leaves) < len(leaves):
                leaves = clean_leaves + [x for x in leaves if is_claude_blocked(x, paths)]
            if (
                cur_claude
                and cur_claude in leaves
                and not (active_bans and is_node_banned(cur_claude, active_bans))
                and not is_claude_blocked(cur_claude, paths)
            ):
                leaves = [cur_claude] + [x for x in leaves if x != cur_claude]
            grp["proxies"] = leaves

    try:
        payload_yaml = yaml.safe_dump(new_cfg, allow_unicode=True, sort_keys=False)
        api.request("PUT", "/configs?force=true", {"path": "", "payload": payload_yaml})
    except Exception as exc:
        logger.warning("verge hot-reload PUT /configs failed: %s", exc)
        return False
    try:
        atomic_write_text(verge_runtime_yaml, payload_yaml, mode=0o600)
    except OSError:
        pass

    if selectors:
        selectors = {
            g: t
            for g, t in selectors.items()
            if not (active_bans and g in ("AI-MANUAL", "AI-GEMINI", "AI-CLAUDE") and is_node_banned(str(t), active_bans))
            and not (g == "AI-GEMINI" and is_gemini_geo_blocked(str(t), paths))
            and not (g == "AI-CLAUDE" and is_claude_blocked(str(t), paths))
        }
        try:
            if selectors:
                api.restore_selectors(selectors)
        except (Exception, SystemExit) as exc:
            logger.warning("verge hot-reload restore_selectors warning: %s", exc)
    try:
        api.delay_test("H2-KEEPALIVE", "http://cp.cloudflare.com/generate_204", 2000)
    except Exception:
        pass
    return True


def install_verge_oneclick(
    paths: AppPaths,
    *,
    controller: str | None = None,
    secret: str | None = None,
    mixed_port: int | None = None,
    verge_dir: Path | None = None,
    install_ca_trust: bool | None = None,
) -> VergeInstallReport:
    """一键完成 Clash Verge 旁路配置初始化 + 全局扩展脚本自动注入 + 本地 H2/WS 保活证书初始化。"""
    detected = discover_clash_verge_config(verge_dir)
    target_dir = verge_dir or detected.source_dir
    if target_dir is None or not target_dir.is_dir():
        raise RuntimeError("未检测到 Clash Verge 配置目录，请先启动 Clash Verge，或通过 --verge-dir 显式指定目录")

    cfg_path, detected = init_verge_config(
        paths,
        controller=controller,
        secret=secret,
        mixed_port=mixed_port,
        verge_dir=verge_dir,
    )
    fallback_js = paths.config_dir / "clash-verge-script.js"
    export_verge_script(fallback_js, paths=paths)

    eff_ca_trust = (verge_dir is None) if install_ca_trust is None else bool(install_ca_trust)
    if eff_ca_trust:
        try:
            from .h2_keepalive import ensure_local_ca_and_leaf_cert

            ensure_local_ca_and_leaf_cert(
                paths.data_dir / "tls",
                install_system_trust=True,
                allow_user_prompt=True,
            )
        except Exception:
            pass

    try:
        injected_js, chain_enabled = inject_verge_global_script(target_dir, paths=paths)
    except OSError as exc:
        raise RuntimeError(f"无法注入 Clash Verge 全局扩展脚本: {target_dir}: {exc}") from exc

    if verge_dir is None:
        try:
            from .ai_watch import has_any_inflight_ai_connection

            if not has_any_inflight_ai_connection(paths, APIBackend(paths)):
                try_hot_reload_verge_runtime(paths, target_dir)
        except Exception:
            pass

    return VergeInstallReport(
        config_path=cfg_path,
        controller=detected.controller,
        mixed_port=detected.mixed_port,
        secret_configured=bool(detected.secret),
        verge_dir=target_dir,
        injected_script_path=injected_js,
        fallback_script_path=fallback_js,
        chain_enabled=chain_enabled,
    )


_DAEMON_STATE_LOCK = threading.RLock()
_PREFER_SYNC_LOCK = threading.RLock()

MANAGED_AI_PREFER_CONFIG_KEYS: dict[str, str] = {
    "AI-CLAUDE": "ai-claude-prefer",
    "AI-MANUAL": "ai-manual-prefer",
    "AI-GEMINI": "ai-gemini-prefer",
}
_NON_LEAF_AI_TARGETS = frozenset(
    {
        "AI-AUTO",
        "AI-US",
        "AI-SG",
        "AI-MANUAL",
        "AI-GEMINI",
        "AI-CLAUDE",
        "AI-MANUAL-KEEPALIVE",
        "AI-GEMINI-KEEPALIVE",
        "AI-CLAUDE-KEEPALIVE",
        "H2-KEEPALIVE",
        "DIRECT",
        "REJECT",
    }
)


def _load_prefer_sync_state(paths: AppPaths) -> dict[str, Any]:
    path = ai_prefer_sync_file(paths)
    with _PREFER_SYNC_LOCK:
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}


def _save_prefer_sync_state(paths: AppPaths, state: dict[str, Any]) -> None:
    path = ai_prefer_sync_file(paths)
    with _PREFER_SYNC_LOCK:
        try:
            atomic_write_text(
                path,
                json.dumps(state, ensure_ascii=False, indent=2) + "\n",
                mode=0o600,
            )
        except OSError:
            pass


def record_cproxy_fixed_selection(paths: AppPaths, group_name: str, target_name: str) -> None:
    """记录由 cproxy 自身写入的 AI 策略组 fixed 目标，防止守护进程误把自动切流当成用户手动点选。"""
    if group_name not in MANAGED_AI_PREFER_CONFIG_KEYS or not target_name:
        return
    with _PREFER_SYNC_LOCK:
        state = _load_prefer_sync_state(paths)
        synced = dict(state.get("synced_fixed") or {})
        synced[group_name] = str(target_name).strip()
        state["synced_fixed"] = synced
        state["updated_at"] = time.time()
        _save_prefer_sync_state(paths, state)


def persist_manual_ai_prefer(
    paths: AppPaths,
    group_name: str,
    selected_node: str,
    *,
    verge_dir: Path | None = None,
) -> list[str] | None:
    """将用户手动选中的 AI 出口节点持久化到 config.yaml、order 文件与 Clash Verge Script.js。"""
    from ..audit import write_audit_event
    from .nodelist import apply_prefer_order, is_panel_info_node, merge_manual_prefer

    cfg_key = MANAGED_AI_PREFER_CONFIG_KEYS.get(group_name)
    node = str(selected_node or "").strip()
    if not cfg_key or not node or node in _NON_LEAF_AI_TARGETS or is_panel_info_node(node):
        return None

    cfg_path = config_file(paths)
    if not cfg_path.exists():
        return None
    existing_cfg = read_config(paths)
    if not isinstance(existing_cfg, dict):
        return None

    old_prefer = _clean_prefer_list(existing_cfg.get(cfg_key))
    new_prefer = merge_manual_prefer(old_prefer, node)
    if not new_prefer:
        return None

    changed = new_prefer != old_prefer
    if changed:
        merged = dict(existing_cfg)
        merged[cfg_key] = new_prefer
        rendered = yaml.safe_dump(merged, allow_unicode=True, sort_keys=False, default_flow_style=False)
        atomic_write_text(cfg_path, rendered, mode=0o600)

    order_path = (
        ai_claude_order_file(paths)
        if group_name == "AI-CLAUDE"
        else (ai_gemini_order_file(paths) if group_name == "AI-GEMINI" else ai_manual_order_file(paths))
    )
    if order_path.exists():
        try:
            raw_ord = json.loads(order_path.read_text(encoding="utf-8"))
            if isinstance(raw_ord, list) and raw_ord:
                reordered = apply_prefer_order([str(x) for x in raw_ord if x], new_prefer)
                if reordered != raw_ord:
                    atomic_write_text(
                        order_path,
                        json.dumps(reordered, ensure_ascii=False) + "\n",
                        mode=0o600,
                    )
        except Exception:
            pass

    if verge_dir is not None or bool(existing_cfg.get("verge-mode")):
        try:
            target_dir = verge_dir or discover_clash_verge_config().source_dir
            if target_dir is not None and target_dir.is_dir():
                inject_verge_global_script(target_dir, paths=paths)
            export_verge_script(paths.config_dir / "clash-verge-script.js", paths=paths)
        except Exception as exc:
            logger.warning("sync manual prefer to Verge Script.js failed: %s", exc)

    record_cproxy_fixed_selection(paths, group_name, node)
    if changed:
        try:
            write_audit_event(
                paths,
                action="sync_manual_prefer",
                target=group_name,
                result="ok",
                detail={"selected": node, "prefer": new_prefer},
            )
        except Exception:
            pass
    return new_prefer


def sync_manual_verge_preferences(
    paths: AppPaths,
    api: APIBackend,
    *,
    verge_dir: Path | None = None,
    dry_run: bool = False,
) -> dict[str, list[str]]:
    """检测用户在 Clash Verge GUI 手动点选的 AI 节点（mihomo `fixed` 变化），自动持久化到偏好与 Script.js。

    严格区分：
    - 首次观测：只建立基线，不改写 config.yaml；
    - cproxy 自动切流（ai-watch / rebalance / 热重载恢复）：已由 `APIBackend.switch_group` 写入基线，不覆盖偏好；
    - mihomo 被动 fallback：`fixed` 不变或为空，不覆盖偏好；
    - 用户在 Verge GUI 手动点击新叶子：`fixed` 变化且不等于基线，自动写入 `ai-*-prefer` 并同步 `Script.js`。
    """
    from .ban import is_node_banned, load_active_bans
    from .nodelist import is_panel_info_node

    if not config_file(paths).exists():
        return {}
    try:
        groups = api.get_groups()
    except Exception:
        return {}
    if not isinstance(groups, dict):
        return {}

    state = _load_prefer_sync_state(paths)
    synced_fixed: dict[str, str] = {
        str(k): str(v) for k, v in (state.get("synced_fixed") or {}).items() if k and v
    }
    active_bans = load_active_bans(paths)
    updated: dict[str, list[str]] = {}
    state_dirty = False

    for group_name in MANAGED_AI_PREFER_CONFIG_KEYS:
        gobj = groups.get(group_name)
        if gobj is None:
            continue
        live_fixed = str(getattr(gobj, "fixed", None) or "").strip()
        live_current = str(getattr(gobj, "current", None) or "").strip()
        known = synced_fixed.get(group_name)

        if known is None:
            baseline = live_fixed or (live_current if live_current and live_current != "-" else "")
            if baseline:
                synced_fixed[group_name] = baseline
                state_dirty = True
            continue

        if not live_fixed or live_fixed == known:
            continue

        cand_entry = groups.get(live_fixed)
        is_nested = bool(cand_entry is not None and getattr(cand_entry, "candidates", None))
        is_valid_leaf = (
            live_fixed in (gobj.candidates or ())
            and live_fixed not in _NON_LEAF_AI_TARGETS
            and not is_nested
            and not is_panel_info_node(live_fixed)
            and not (active_bans and is_node_banned(live_fixed, active_bans))
            and not (group_name == "AI-CLAUDE" and is_claude_blocked(live_fixed, paths))
            and not (group_name == "AI-GEMINI" and is_gemini_geo_blocked(live_fixed, paths))
        )
        if not is_valid_leaf:
            synced_fixed[group_name] = live_fixed
            state_dirty = True
            continue

        if dry_run:
            from .nodelist import merge_manual_prefer

            cfg = read_config(paths)
            old_pref = _clean_prefer_list(cfg.get(MANAGED_AI_PREFER_CONFIG_KEYS[group_name])) if isinstance(cfg, dict) else []
            updated[group_name] = merge_manual_prefer(old_pref, live_fixed)
            continue

        new_prefer = persist_manual_ai_prefer(paths, group_name, live_fixed, verge_dir=verge_dir)
        synced_fixed[group_name] = live_fixed
        state_dirty = True
        if new_prefer:
            updated[group_name] = new_prefer

    if state_dirty and not dry_run:
        state["synced_fixed"] = synced_fixed
        state["updated_at"] = time.time()
        _save_prefer_sync_state(paths, state)
    return updated


def _load_daemon_state(paths: AppPaths) -> dict[str, Any]:
    path = verge_daemon_state_file(paths)
    with _DAEMON_STATE_LOCK:
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}


def _save_daemon_state(paths: AppPaths, state: dict[str, Any]) -> None:
    path = verge_daemon_state_file(paths)
    with _DAEMON_STATE_LOCK:
        try:
            atomic_write_text(
                path,
                json.dumps(state, ensure_ascii=False, indent=2) + "\n",
                mode=0o600,
            )
        except OSError:
            pass


def _is_pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            # ERROR_ACCESS_DENIED (5): 进程存在但当前非提权终端无权打开句柄（如高权限计划任务）
            return ctypes.get_last_error() == 5
        try:
            exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _record_daemon_heartbeat(
    paths: AppPaths,
    *,
    now: float,
    sampled_connections: int,
    tick_report: VergeTickReport | None = None,
    update_pid: bool = True,
    keepalive_error: str | None = None,
) -> None:
    state = _load_daemon_state(paths)
    if update_pid:
        state["pid"] = os.getpid()
    state["updated_at"] = now
    state["last_sample_ts"] = now
    state["sampled_connections"] = sampled_connections
    if keepalive_error is not None:
        if keepalive_error:
            state["last_keepalive_error"] = keepalive_error
            state["last_keepalive_error_ts"] = now
        else:
            state.pop("last_keepalive_error", None)
            state.pop("last_keepalive_error_ts", None)

    watch_runs = int(state.get("watch_runs") or 0)
    rebalance_runs = int(state.get("rebalance_runs") or 0)
    total_switches = int(state.get("total_switches") or 0)
    total_reaped = int(state.get("total_reaped_connections") or 0)
    verdicts = dict(state.get("last_verdicts") or {})
    switch_history = [
        float(value)
        for value in state.get("switch_timestamps", [])
        if isinstance(value, (int, float)) and now - float(value) <= 86400.0
    ]

    if tick_report is not None:
        if tick_report.watch_report is not None:
            watch_runs += 1
            state["last_watch_ts"] = now
            total_reaped += len(tick_report.watch_report.reaped_connections or [])
            for gr in tick_report.watch_report.results:
                verdicts[gr.group] = gr.verdict
                if gr.switched:
                    total_switches += 1
                    switch_history.append(now)
        if tick_report.rebalance_report is not None:
            rebalance_runs += 1
            state["last_rebalance_ts"] = now

    state["watch_runs"] = watch_runs
    state["rebalance_runs"] = rebalance_runs
    state["total_switches"] = total_switches
    state["switch_timestamps"] = switch_history[-SWITCH_HISTORY_LIMIT:]
    state["total_reaped_connections"] = total_reaped
    state["last_verdicts"] = verdicts
    _save_daemon_state(paths, state)


class VergeDaemonService:
    """Clash Verge 旁路守护进程：周期采样连接时序、执行语义看门狗与稳定度重排。"""

    def __init__(self, paths: AppPaths):
        self.paths = paths

    def run_once(
        self,
        *,
        run_rebalance: bool = True,
        dry_run: bool = False,
    ) -> VergeTickReport:
        now = time.time()
        report = VergeTickReport(timestamp=now)
        api = APIBackend(self.paths)
        idle_map = sample_connections_activity(self.paths, api, now=now)
        report.sampled_connections = len(idle_map)
        try:
            sync_manual_verge_preferences(self.paths, api, dry_run=dry_run)
        except Exception:
            pass

        watch_svc = AIWatchService(self.paths)
        try:
            report.watch_report = watch_svc.watch(dry_run=dry_run)
        except (Exception, SystemExit) as exc:
            report.warnings.append(f"ai-watch 异常: {exc}")

        if run_rebalance:
            try:
                report.rebalance_report = RebalanceService(self.paths).rebalance(
                    dry_run=dry_run,
                    external_only=True,
                )
            except APIUnavailableError as exc:
                report.warnings.append(str(exc))
            except (Exception, SystemExit) as exc:
                report.warnings.append(f"rebalance 跳过: {exc}")
        _record_daemon_heartbeat(
            self.paths,
            now=time.time(),
            sampled_connections=report.sampled_connections,
            tick_report=report,
            update_pid=False,
        )
        return report

    def _start_embedded_keepalive_thread(
        self,
        *,
        on_error: Callable[[str], None] | None = None,
    ) -> Any:
        import asyncio
        import threading

        from .h2_keepalive import (
            DEFAULT_KEEPALIVE_PORT,
            h2_keepalive_pid_file,
            is_h2_keepalive_running,
            is_windows_admin,
            run_h2_keepalive_server,
        )

        if is_h2_keepalive_running(self.paths.state_dir, port=DEFAULT_KEEPALIVE_PORT):
            return None

        cfg = read_config(self.paths)
        try:
            mixed_port = int(cfg.get("mixed-port") or DEFAULT_VERGE_MIXED_PORT)
        except (TypeError, ValueError):
            mixed_port = DEFAULT_VERGE_MIXED_PORT

        tls_dir = self.paths.data_dir / "tls"
        pid_path = h2_keepalive_pid_file(self.paths.state_dir)

        def _worker() -> None:
            try:
                asyncio.run(
                    run_h2_keepalive_server(
                        tls_dir,
                        listen_port=DEFAULT_KEEPALIVE_PORT,
                        upstream_port=mixed_port,
                        pid_path=pid_path,
                        install_system_trust=is_windows_admin(),
                        allow_user_prompt=False,
                        require_system_trust=True,
                    )
                )
            except Exception as exc:
                logger.warning("embedded keepalive thread exited with error: %s", exc)
                if on_error is not None:
                    try:
                        on_error(str(exc))
                    except Exception:
                        pass

        thread = threading.Thread(target=_worker, name="cproxy-keepalive-gw", daemon=True)
        thread.start()
        return thread

    def run_daemon(
        self,
        *,
        watch_interval: float = 20.0,
        rebalance_interval: float = 1800.0,
        sample_interval: float = 3.0,
        dry_run: bool = False,
        max_ticks: int | None = None,
        enable_keepalive: bool | None = None,
        async_rebalance: bool | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        on_tick: Callable[[VergeTickReport], None] | None = None,
    ) -> int:
        watch_sec = max(5.0, float(watch_interval))
        rebalance_sec = max(60.0, float(rebalance_interval))
        sample_sec = max(1.0, min(float(sample_interval), watch_sec))

        eff_keepalive = (max_ticks is None and not dry_run) if enable_keepalive is None else bool(enable_keepalive)
        eff_async_rebalance = (max_ticks is None) if async_rebalance is None else bool(async_rebalance)
        keepalive_backoff = 15.0
        keepalive_max_backoff = 300.0
        external_keepalive_recheck_sec = 30.0
        keepalive_started_ts = 0.0
        next_keepalive_attempt_ts = 0.0
        last_keepalive_error: list[str | None] = [None]

        def _record_ka_error(msg: str) -> None:
            last_keepalive_error[0] = msg

        keepalive_thread: Any = None
        if eff_keepalive:
            keepalive_started_ts = time.time()
            keepalive_thread = self._start_embedded_keepalive_thread(on_error=_record_ka_error)
            if keepalive_thread is None:
                next_keepalive_attempt_ts = keepalive_started_ts + external_keepalive_recheck_sec

        rebalance_thread: threading.Thread | None = None
        rebalance_lock = threading.Lock()
        pending_rebalance_result: list[tuple[RebalanceReport | None, str | None]] = []
        last_synced_bans_sig: object = None

        last_watch_ts = 0.0
        last_rebalance_ts = 0.0
        last_keepalive_mount_check_ts = 0.0
        last_prefer_sync_ts = 0.0
        ticks = 0
        api = APIBackend(self.paths)

        try:
            while max_ticks is None or ticks < max_ticks:
                now = time.time()
                if eff_keepalive:
                    if keepalive_thread is not None and not keepalive_thread.is_alive():
                        # 线程异常退出：记录错误并执行指数退避，避免 3s 高频重启死循环
                        if (now - keepalive_started_ts) >= 60.0:
                            keepalive_backoff = 15.0
                        if not last_keepalive_error[0]:
                            last_keepalive_error[0] = "keepalive thread exited unexpectedly"
                        next_keepalive_attempt_ts = now + keepalive_backoff
                        keepalive_backoff = min(keepalive_max_backoff, keepalive_backoff * 2.0)
                        keepalive_thread = None
                    if keepalive_thread is None and now >= next_keepalive_attempt_ts:
                        keepalive_started_ts = now
                        keepalive_thread = self._start_embedded_keepalive_thread(on_error=_record_ka_error)
                        if keepalive_thread is None:
                            # 已有独立保活进程在运行：降低探测频次，避免每 3s 建连探活
                            last_keepalive_error[0] = ""
                            keepalive_backoff = 15.0
                            next_keepalive_attempt_ts = now + external_keepalive_recheck_sec
                        else:
                            last_keepalive_error[0] = ""
                idle_map = sample_connections_activity(self.paths, api, now=now)
                if (now - last_prefer_sync_ts) >= 5.0:
                    last_prefer_sync_ts = now
                    try:
                        sync_manual_verge_preferences(self.paths, api, dry_run=dry_run)
                    except Exception:
                        pass
                if eff_keepalive and (now - last_keepalive_mount_check_ts) >= 60.0:
                    last_keepalive_mount_check_ts = now
                    try:
                        from .ai_watch import has_any_inflight_ai_connection
                        from .ban import is_node_banned, load_active_bans

                        gmap = api.get_groups()
                        need_keepalive_mount = "AI-MANUAL" in gmap and (
                            "AI-MANUAL-KEEPALIVE" not in gmap
                            or "AI-CLAUDE" not in gmap
                            or "AI-CLAUDE-KEEPALIVE" not in gmap
                        )
                        active_bans = load_active_bans(self.paths, now=now)
                        gem_obj = gmap.get("AI-GEMINI")
                        gem_cands = [c for c in (gem_obj.candidates if gem_obj else []) if c and c != "AI-AUTO"]
                        geo_blocked_cands = tuple(
                            sorted(c for c in gem_cands if is_gemini_geo_blocked(c, self.paths, now=now))
                        )
                        claude_obj = gmap.get("AI-CLAUDE")
                        claude_cands = [c for c in (claude_obj.candidates if claude_obj else []) if c and c != "AI-AUTO"]
                        claude_blocked_cands = tuple(
                            sorted(c for c in claude_cands if is_claude_blocked(c, self.paths, now=now))
                        )
                        bans_sig = (
                            tuple((b.pattern, b.expires_at) for b in active_bans),
                            geo_blocked_cands,
                            claude_blocked_cands,
                        )
                        need_ban_evict = False
                        if (active_bans or geo_blocked_cands or claude_blocked_cands) and bans_sig != last_synced_bans_sig:
                            for gname in ("AI-MANUAL", "AI-GEMINI", "AI-CLAUDE"):
                                gobj = gmap.get(gname)
                                cands = [c for c in (gobj.candidates if gobj else []) if c and c != "AI-AUTO"]
                                if len(cands) > 1 and active_bans and any(
                                    is_node_banned(c, active_bans) for c in cands
                                ):
                                    need_ban_evict = True
                                    break
                            if (
                                not need_ban_evict
                                and len(gem_cands) > len(geo_blocked_cands)
                                and gem_cands
                                and gem_cands[0] in geo_blocked_cands
                            ):
                                need_ban_evict = True
                            if (
                                not need_ban_evict
                                and len(claude_cands) > len(claude_blocked_cands)
                                and claude_cands
                                and claude_cands[0] in claude_blocked_cands
                            ):
                                need_ban_evict = True
                            if not need_ban_evict:
                                last_synced_bans_sig = bans_sig
                        if (need_keepalive_mount or need_ban_evict) and not has_any_inflight_ai_connection(
                            self.paths, api
                        ):
                            if try_hot_reload_verge_runtime(self.paths, force=need_ban_evict):
                                last_synced_bans_sig = bans_sig
                    except Exception:
                        pass

                finished_reb: tuple[RebalanceReport | None, str | None] | None = None
                with rebalance_lock:
                    if pending_rebalance_result:
                        finished_reb = pending_rebalance_result.pop(0)

                rebalance_running = rebalance_thread is not None and rebalance_thread.is_alive()
                due_watch = (now - last_watch_ts) >= watch_sec
                due_rebalance = (not rebalance_running) and ((now - last_rebalance_ts) >= rebalance_sec)
                tick_report: VergeTickReport | None = None
                if due_watch or due_rebalance or finished_reb is not None:
                    tick_report = VergeTickReport(timestamp=now, sampled_connections=len(idle_map))
                    if finished_reb is not None:
                        reb_rep, reb_err = finished_reb
                        if reb_rep is not None:
                            tick_report.rebalance_report = reb_rep
                        if reb_err:
                            tick_report.warnings.append(reb_err)
                    if due_watch:
                        try:
                            tick_report.watch_report = AIWatchService(self.paths).watch(dry_run=dry_run)
                        except (Exception, SystemExit) as exc:
                            tick_report.warnings.append(f"ai-watch 异常: {exc}")
                        last_watch_ts = time.time()
                    if due_rebalance:
                        if eff_async_rebalance:
                            last_rebalance_ts = time.time()

                            def _rebalance_worker() -> None:
                                rep: RebalanceReport | None = None
                                err: str | None = None
                                try:
                                    rep = RebalanceService(self.paths).rebalance(
                                        dry_run=dry_run,
                                        external_only=True,
                                    )
                                except (Exception, SystemExit) as exc:
                                    err = str(exc)
                                with rebalance_lock:
                                    pending_rebalance_result.append((rep, err))

                            rebalance_thread = threading.Thread(
                                target=_rebalance_worker,
                                name="cproxy-verge-rebalance",
                                daemon=True,
                            )
                            rebalance_thread.start()
                        else:
                            _record_daemon_heartbeat(
                                self.paths,
                                now=time.time(),
                                sampled_connections=len(idle_map),
                                keepalive_error=last_keepalive_error[0],
                            )
                            try:
                                tick_report.rebalance_report = RebalanceService(self.paths).rebalance(
                                    dry_run=dry_run,
                                    external_only=True,
                                )
                            except (Exception, SystemExit) as exc:
                                tick_report.warnings.append(str(exc))
                            last_rebalance_ts = time.time()
                _record_daemon_heartbeat(
                    self.paths,
                    now=time.time(),
                    sampled_connections=len(idle_map),
                    tick_report=tick_report,
                    keepalive_error=last_keepalive_error[0],
                )
                if tick_report is not None and on_tick is not None:
                    try:
                        on_tick(tick_report)
                    except Exception:
                        pass

                ticks += 1
                if max_ticks is not None and ticks >= max_ticks:
                    break
                sleep_fn(sample_sec)
        except KeyboardInterrupt:
            return 0
        return 0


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
    import re
    from datetime import datetime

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
    import subprocess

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
    import subprocess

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


def collect_scheduler_telemetry(
    paths: AppPaths,
    *,
    max_heartbeat_age_sec: float = 90.0,
    now: float | None = None,
) -> dict[str, Any]:
    """汇总调度与看护遥测：同时兼容 Windows `verge daemon` 与 Linux `systemd --user` 定时器 / `ai-watch`。"""
    ts = time.time() if now is None else now
    daemon_state = _load_daemon_state(paths)
    watch_state, watch_mtime = _load_watch_telemetry_state(paths)
    installed_timers, active_timers = _probe_user_systemd_timers(paths)

    raw_pid = daemon_state.get("pid")
    daemon_pid = int(raw_pid) if isinstance(raw_pid, int) and raw_pid > 0 else None
    pid_alive = _is_pid_alive(daemon_pid)

    daemon_updated = daemon_state.get("updated_at")
    daemon_ts = float(daemon_updated) if isinstance(daemon_updated, (int, float)) and daemon_updated > 0 else None

    watch_updated = watch_state.get("updated_at")
    if isinstance(watch_updated, (int, float)) and watch_updated > 0:
        watch_ts: float | None = float(watch_updated)
    elif watch_mtime is not None and any(
        isinstance(watch_state.get(g), dict) for g in ("AI-MANUAL", "AI-GEMINI", "AI-CLAUDE")
    ):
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
    for gname in ("AI-MANUAL", "AI-GEMINI", "AI-CLAUDE"):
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
    manual_order_count = 0
    gemini_order_count = 0
    claude_order_count = 0
    try:
        m_path = ai_manual_order_file(paths)
        if m_path.exists():
            m_list = json.loads(m_path.read_text(encoding="utf-8"))
            if isinstance(m_list, list):
                manual_order_count = len(m_list)
        g_path = ai_gemini_order_file(paths)
        if g_path.exists():
            g_list = json.loads(g_path.read_text(encoding="utf-8"))
            if isinstance(g_list, list):
                gemini_order_count = len(g_list)
        c_path = ai_claude_order_file(paths)
        if c_path.exists():
            c_list = json.loads(c_path.read_text(encoding="utf-8"))
            if isinstance(c_list, list):
                claude_order_count = len(c_list)
    except Exception:
        pass

    v_label_map = {"AI-MANUAL": "通用", "AI-GEMINI": "Gemini", "AI-CLAUDE": "Claude"}
    v_parts = [
        f"{v_label_map[g]}={last_verdicts[g]}"
        for g in ("AI-MANUAL", "AI-GEMINI", "AI-CLAUDE")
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

    rt_age: float | None = None
    try:
        from ..config import runtime_file as _rt_f

        rt_p = _rt_f(paths)
        if rt_p.exists():
            rt_age = max(0.0, ts - rt_p.stat().st_mtime)
    except Exception:
        pass

    sub_age: float | None = None
    try:
        from ..config import subscription_info_file as _sub_f

        sub_p = _sub_f(paths)
        if sub_p.exists():
            sub_age = max(0.0, ts - sub_p.stat().st_mtime)
    except Exception:
        pass

    traffic_age: float | None = None
    try:
        from ..config import traffic_db_file as _tdb_f

        tdb_p = _tdb_f(paths)
        if tdb_p.exists():
            traffic_age = max(0.0, ts - tdb_p.stat().st_mtime)
    except Exception:
        pass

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


def collect_ai_egress_deep_status(
    paths: AppPaths,
    groups_map: dict[str, Any] | None = None,
    scheduler: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, dict[str, Any]]:
    """收集 AI-MANUAL 与 AI-GEMINI 的深度状态：看护判定、线路安全性、活跃连接数、顺位备选与冷却数。"""
    from .ai_watch import COOLDOWN_SECONDS
    from .h2_keepalive import DEFAULT_KEEPALIVE_PORT, is_h2_keepalive_running, load_h2_keepalive_stats

    ts = time.time() if now is None else now
    sched = scheduler if scheduler is not None else collect_scheduler_telemetry(paths, now=ts)
    last_verdicts = dict(sched.get("last_verdicts") or {})
    watch_state, _ = _load_watch_telemetry_state(paths)

    conn_counts: dict[str, int] = {"AI-MANUAL": 0, "AI-GEMINI": 0, "AI-CLAUDE": 0}
    try:
        conns_payload = APIBackend(paths).get_connections()
        raw_conns = conns_payload.get("connections") if isinstance(conns_payload, dict) else []
        for c in raw_conns if isinstance(raw_conns, list) else []:
            if not isinstance(c, dict):
                continue
            chains = [str(x) for x in (c.get("chains") or [])]
            for gname in ("AI-MANUAL", "AI-GEMINI", "AI-CLAUDE"):
                if gname in chains:
                    conn_counts[gname] = conn_counts.get(gname, 0) + 1
    except Exception:
        pass

    from .ban import is_node_banned, load_active_bans

    active_bans = load_active_bans(paths, now=ts)
    details: dict[str, dict[str, Any]] = {}
    for gname in ("AI-MANUAL", "AI-GEMINI", "AI-CLAUDE"):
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
            entry["h2_keepalive"] = {
                "active": True,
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


def check_verge_effectiveness(
    paths: AppPaths,
    *,
    max_heartbeat_age_sec: float = 90.0,
    now: float | None = None,
) -> VergeStatusReport:
    """核验 Clash Verge 控制面配置、守护状态、AI 探测健康与近期切流情况。"""
    ts = time.time() if now is None else now
    cfg = read_config(paths)
    controller = str(cfg.get("external-controller") or DEFAULT_VERGE_CONTROLLER)
    try:
        mixed_port = int(cfg.get("mixed-port") or DEFAULT_VERGE_MIXED_PORT)
    except (TypeError, ValueError):
        mixed_port = DEFAULT_VERGE_MIXED_PORT

    api = APIBackend(paths)
    controller_ok = False
    kernel_version = "-"
    try:
        ver_payload = api.version()
        if isinstance(ver_payload, dict):
            controller_ok = True
            kernel_version = str(ver_payload.get("version") or ver_payload.get("meta") or "mihomo")
    except Exception:
        controller_ok = False

    groups_present: list[str] = []
    missing_groups: list[str] = list(REQUIRED_VERGE_GROUPS)
    topology_ok = False
    keepalive_groups_mounted = False
    rules_ok = False
    python_direct_preempts_ai = False
    ai_manual_rules_count = 0
    ai_gemini_rules_count = 0
    ai_claude_rules_count = 0
    claude_mounted = False
    egress_list: list[VergeEgressStatus] = []

    telemetry = collect_scheduler_telemetry(
        paths,
        max_heartbeat_age_sec=max_heartbeat_age_sec,
        now=ts,
    )
    last_verdicts = dict(telemetry.get("last_verdicts") or {})

    if controller_ok:
        try:
            groups_map = api.get_groups()
            groups_present = [g for g in REQUIRED_VERGE_GROUPS if g in groups_map]
            missing_groups = [g for g in REQUIRED_VERGE_GROUPS if g not in groups_map]
            topology_ok = len(missing_groups) == 0
            claude_mounted = "AI-CLAUDE" in groups_map
            keepalive_groups_mounted = (
                "AI-MANUAL-KEEPALIVE" in groups_map
                and "AI-GEMINI-KEEPALIVE" in groups_map
                and (not claude_mounted or "AI-CLAUDE-KEEPALIVE" in groups_map)
            )

            # 统计当前活跃连接数
            egress_groups = ("AI-MANUAL", "AI-GEMINI", "AI-CLAUDE") if claude_mounted else ("AI-MANUAL", "AI-GEMINI")
            conn_counts: dict[str, int] = {g: 0 for g in egress_groups}
            try:
                conns_payload = api.get_connections()
                raw_conns = conns_payload.get("connections") if isinstance(conns_payload, dict) else []
                for c in raw_conns if isinstance(raw_conns, list) else []:
                    if not isinstance(c, dict):
                        continue
                    chains = [str(x) for x in (c.get("chains") or [])]
                    for gname in egress_groups:
                        if gname in chains:
                            conn_counts[gname] = conn_counts.get(gname, 0) + 1
            except Exception:
                pass

            for gname in egress_groups:
                gobj = groups_map.get(gname)
                if gobj is None:
                    egress_list.append(
                        VergeEgressStatus(
                            group=gname,
                            present=False,
                            last_verdict=str(last_verdicts.get(gname) or "missing_group"),
                        )
                    )
                    continue
                cur = gobj.current or "-"
                leaf = resolve_current_leaf(groups_map, gname) or cur
                leaf_obj = groups_map.get(leaf)
                delay_ms = leaf_obj.delay if leaf_obj is not None else gobj.delay
                alive = leaf_obj.alive if leaf_obj is not None else gobj.alive
                egress_list.append(
                    VergeEgressStatus(
                        group=gname,
                        present=True,
                        current_group=cur,
                        leaf_node=leaf,
                        delay_ms=delay_ms,
                        alive=alive,
                        is_iepl=is_iepl_node(leaf, paths) if leaf and leaf != "-" else False,
                        active_connections=conn_counts.get(gname, 0),
                        last_verdict=str(last_verdicts.get(gname) or "-"),
                    )
                )
        except Exception:
            pass

        try:
            rules_payload = api.get_rules()
            raw_rules = rules_payload.get("rules") if isinstance(rules_payload, dict) else []
            seen_ai_rule = False
            for r in raw_rules if isinstance(raw_rules, list) else []:
                if not isinstance(r, dict):
                    continue
                proxy_target = str(r.get("proxy") or "")
                rtype = str(r.get("type") or "").lower().replace("-", "")
                payload = str(r.get("payload") or "").strip().lower()
                if proxy_target in ("AI-MANUAL", "AI-MANUAL-KEEPALIVE"):
                    ai_manual_rules_count += 1
                    seen_ai_rule = True
                elif proxy_target in ("AI-GEMINI", "AI-GEMINI-KEEPALIVE"):
                    ai_gemini_rules_count += 1
                    seen_ai_rule = True
                elif proxy_target in ("AI-CLAUDE", "AI-CLAUDE-KEEPALIVE"):
                    ai_claude_rules_count += 1
                    seen_ai_rule = True
                elif (
                    not seen_ai_rule
                    and proxy_target.upper() == "DIRECT"
                    and rtype == "processname"
                    and payload in ("python.exe", "python", "python3")
                ):
                    python_direct_preempts_ai = True
            rules_ok = ai_manual_rules_count > 0 and ai_gemini_rules_count > 0
        except Exception:
            rules_ok = False

    daemon_state = _load_daemon_state(paths)
    daemon_ok = bool(telemetry["daemon_ok"])
    daemon_pid = telemetry["daemon_pid"]
    pid_alive = bool(telemetry["daemon_pid_alive"])
    heartbeat_age_sec = telemetry["heartbeat_age_sec"]
    scheduler_mode = str(telemetry["scheduler_mode"])
    installed_timers = list(telemetry["installed_timers"])
    active_timers = list(telemetry["active_timers"])
    rebalance_age_sec = telemetry["rebalance_age_sec"]

    last_watch_at = daemon_state.get("last_watch_ts") or telemetry.get("updated_at")
    last_watch_age_sec: float | None = None
    if isinstance(last_watch_at, (int, float)) and last_watch_at > 0:
        last_watch_age_sec = max(0.0, ts - float(last_watch_at))
    required_watch_groups = (
        (*AI_WATCH_GROUPS, "AI-CLAUDE") if claude_mounted and "AI-CLAUDE" in last_verdicts else AI_WATCH_GROUPS
    )
    watch_ok = bool(
        last_watch_age_sec is not None
        and last_watch_age_sec <= max_heartbeat_age_sec
        and all(last_verdicts.get(group) == "ok" for group in required_watch_groups)
    )
    switches_last_10m = sum(
        1
        for value in daemon_state.get("switch_timestamps", [])
        if isinstance(value, (int, float)) and ts - SWITCH_STORM_WINDOW_SEC <= float(value) <= ts + 5.0
    )
    switch_storm = switches_last_10m >= SWITCH_STORM_THRESHOLD

    remedies: list[str] = []
    if not controller_ok:
        remedies.append(
            f"无法连接 Clash Verge 控制器 ({controller})：请确认 Clash Verge 已启动，"
            "且 External Controller 地址/密钥一致（可运行 `cproxy verge install` 重新同步）。"
        )
    else:
        if not topology_ok or not rules_ok:
            remedies.append(
                "内核内存中尚未挂载 AI-MANUAL / AI-GEMINI 策略组或分流规则："
                "请在 Clash Verge 界面点击一次「订阅 (Profiles) -> 刷新」，或确认「脚本 (Script)」已启用。"
            )
        else:
            keepalive_gw_active = any(
                isinstance(t, dict) and t.get("name") == "keepalive-gw"
                for t in (telemetry.get("tasks") or [])
            )
            if keepalive_gw_active and not keepalive_groups_mounted:
                remedies.append(
                    "本地 H2+WebSocket 保活网关 (127.0.0.1:7895) 已就绪，但内核尚未加载新版保活策略组 "
                    "(AI-MANUAL-KEEPALIVE)：请在 Clash Verge 界面点击一次「订阅 -> 刷新」以激活防 10054 保活链路。"
                )
            if python_direct_preempts_ai:
                remedies.append(
                    "检测到订阅局部脚本在 AI 规则前注入了 `PROCESS-NAME,python.exe,DIRECT`："
                    "后台 `cproxy-daemon.exe` 不受影响，但终端直接执行 `cproxy verge once` / `ai-watch` 探测会被强制直连超时。"
                )
        for eg in egress_list:
            if eg.present and eg.is_iepl:
                remedies.append(
                    f"{eg.group} 当前叶子节点 ({eg.leaf_node}) 为专线/IEPL，可执行 `cproxy verge once` 切换至非专线独立 IP。"
                )
    if not daemon_ok:
        if installed_timers:
            remedies.append(
                "调度定时器未运行或看护心跳超时：请执行 "
                "`systemctl --user enable --now cproxy-ai-watch.timer cproxy-ai-rebalance.timer`。"
            )
        else:
            remedies.append(
                "旁路守护进程未运行或心跳超时：Windows 下可双击 `setup-windows-verge.bat` "
                "或运行 `cproxy verge daemon` 启动后台看护。"
            )
    elif not watch_ok:
        remedies.append(
            "AI 看护未通过或结果已过期：请运行 `cproxy verge once --no-rebalance --dry-run` 检查探测链路；"
            "若所有节点同时失败，优先排查本机探测流量是否被 DIRECT 规则绕过代理。"
        )
    if switch_storm:
        remedies.append(
            f"近 10 分钟已切流 {switches_last_10m} 次，疑似切流风暴：请暂停自动调度并检查探测链路与节点健康，"
            "避免持续中断现有 AI 会话。"
        )

    overall_effective = bool(
        controller_ok and topology_ok and rules_ok and daemon_ok and watch_ok and not switch_storm
    )
    return VergeStatusReport(
        overall_effective=overall_effective,
        controller=controller,
        mixed_port=mixed_port,
        controller_ok=controller_ok,
        kernel_version=kernel_version,
        topology_ok=topology_ok,
        groups_present=groups_present,
        missing_groups=missing_groups,
        rules_ok=rules_ok,
        ai_manual_rules_count=ai_manual_rules_count,
        ai_gemini_rules_count=ai_gemini_rules_count,
        ai_claude_rules_count=ai_claude_rules_count,
        daemon_ok=daemon_ok,
        daemon_pid=daemon_pid,
        daemon_pid_alive=pid_alive,
        heartbeat_age_sec=heartbeat_age_sec,
        watch_ok=watch_ok,
        last_watch_age_sec=round(last_watch_age_sec, 1) if last_watch_age_sec is not None else None,
        watch_runs=int(telemetry["watch_runs"]),
        rebalance_runs=int(telemetry["rebalance_runs"]),
        total_switches=int(telemetry["total_switches"]),
        switches_last_10m=switches_last_10m,
        switch_storm=switch_storm,
        total_reaped_connections=int(telemetry["total_reaped_connections"]),
        scheduler_mode=scheduler_mode,
        active_timers=active_timers,
        installed_timers=installed_timers,
        rebalance_age_sec=rebalance_age_sec,
        egress=egress_list,
        remedies=remedies,
    )
