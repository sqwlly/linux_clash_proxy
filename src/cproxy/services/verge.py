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
import re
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
    advisory_file_lock,
    atomic_write_bytes,
    atomic_write_text,
    config_file,
    load_yaml_file,
    read_config,
    verge_daemon_state_file,
)
from .ai_prefer import (
    MANAGED_AI_PREFER_CONFIG_KEYS as MANAGED_AI_PREFER_CONFIG_KEYS,
)
from .ai_prefer import (
    _clean_prefer_list as _clean_prefer_list,
)
from .ai_prefer import (
    _load_prefer_sync_state as _load_prefer_sync_state,
)
from .ai_prefer import (
    _merge_prefer_sync_updates as _merge_prefer_sync_updates,
)
from .ai_prefer import (
    _save_prefer_sync_state as _save_prefer_sync_state,
)
from .ai_prefer import (
    persist_manual_ai_prefer as persist_manual_ai_prefer,
)
from .ai_prefer import (
    record_cproxy_fixed_selection as record_cproxy_fixed_selection,
)
from .ai_prefer import (
    sync_manual_verge_preferences as sync_manual_verge_preferences,
)
from .ai_watch import AIWatchService, WatchReport, sample_connections_activity
from .probe import is_claude_blocked, is_gemini_geo_blocked, is_iepl_node, resolve_current_leaf
from .rebalance import RebalanceReport, RebalanceService
from .telemetry import (
    USER_SYSTEMD_TIMERS as USER_SYSTEMD_TIMERS,
)
from .telemetry import (
    _load_watch_telemetry_state as _load_watch_telemetry_state,
)
from .telemetry import (
    _parse_list_timers_output as _parse_list_timers_output,
)
from .telemetry import (
    _probe_systemd_timer_schedule as _probe_systemd_timer_schedule,
)
from .telemetry import (
    _probe_user_systemd_timers as _probe_user_systemd_timers,
)
from .telemetry import (
    collect_ai_egress_deep_status as collect_ai_egress_deep_status,
)
from .telemetry import (
    collect_scheduler_telemetry as collect_scheduler_telemetry,
)
from .telemetry import (
    format_h2_keepalive_summary as format_h2_keepalive_summary,
)

logger = logging.getLogger(__name__)

DEFAULT_VERGE_CONTROLLER = "127.0.0.1:9097"
DEFAULT_VERGE_MIXED_PORT = 7897
REQUIRED_VERGE_GROUPS = ("AI-MANUAL", "AI-GEMINI", "AI-AUTO")
AI_WATCH_GROUPS = ("AI-MANUAL", "AI-GEMINI")
SWITCH_STORM_WINDOW_SEC = 600.0
SWITCH_STORM_THRESHOLD = 6
SWITCH_HISTORY_LIMIT = 120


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
        pkg_fallback = Path(__file__).resolve().parents[1] / "data" / "verge" / "clash-verge-script.js"
        return pkg_fallback.read_text(encoding="utf-8")


_VERGE_PREFER_DECL_RE = re.compile(
    r"^const (AI_CLAUDE_PREFER|AI_GEMINI_PREFER|AI_MANUAL_PREFER) = \[\];$",
    re.MULTILINE,
)


def _js_json_array(items: list[str]) -> str:
    """编码为安全的 JS 数组字面量，转义行分隔符 U+2028/U+2029。"""
    return (
        json.dumps(items, ensure_ascii=False)
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _safe_profile_subpath(profiles_dir: Path, raw_filename: str, fallback: str | None = None) -> Path | None:
    """将 profiles.yaml 中的脚本文件名限制在 profiles_dir 目录树内，拒绝绝对路径与 ../ 穿越。"""
    candidate = str(raw_filename or "").strip()
    if not candidate:
        return (profiles_dir / fallback) if fallback else None
    raw_path = Path(candidate)
    base_resolved = profiles_dir.resolve()
    if raw_path.is_absolute() or ".." in raw_path.parts:
        logger.warning("verge ignored unsafe profile script path outside profiles dir: %r", candidate)
        return (profiles_dir / fallback) if fallback else None
    resolved = (profiles_dir / raw_path).resolve()
    try:
        resolved.relative_to(base_resolved)
    except ValueError:
        logger.warning("verge ignored unsafe profile script path escaping profiles dir: %r", candidate)
        return (profiles_dir / fallback) if fallback else None
    return resolved


def render_verge_preprocess_script(paths: AppPaths | None = None) -> str:
    """渲染内置 Clash Verge 全局扩展脚本，并单次按行锚定注入 config.yaml 中的 ai-*-prefer 偏好顺序。"""
    content = load_verge_preprocess_script()
    if paths is None:
        return content
    try:
        cfg = read_config(paths)
    except Exception:
        cfg = {}
    if not isinstance(cfg, dict):
        return content
    pref_map: dict[str, list[str]] = {}
    for cfg_key, js_const in (
        ("ai-claude-prefer", "AI_CLAUDE_PREFER"),
        ("ai-gemini-prefer", "AI_GEMINI_PREFER"),
        ("ai-manual-prefer", "AI_MANUAL_PREFER"),
    ):
        prefs = _clean_prefer_list(cfg.get(cfg_key))
        if prefs:
            pref_map[js_const] = prefs
    if not pref_map:
        return content

    replaced: set[str] = set()

    def _replace_once(match: re.Match[str]) -> str:
        js_const = match.group(1)
        if js_const in replaced or js_const not in pref_map:
            return match.group(0)
        replaced.add(js_const)
        return f"const {js_const} = {_js_json_array(pref_map[js_const])};"

    return _VERGE_PREFER_DECL_RE.sub(_replace_once, content)


def export_verge_script(output_path: Path | None = None, *, paths: AppPaths | None = None) -> str:
    """导出 Clash Verge 全局扩展脚本内容；若给定 output_path 则原子写入文件。"""
    content = render_verge_preprocess_script(paths)
    if output_path is not None:
        atomic_write_text(output_path, content, mode=0o644)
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
    target_js = _safe_profile_subpath(profiles_dir, script_filename, fallback="Script.js")
    assert target_js is not None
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
                    cand_js = _safe_profile_subpath(target_dir / "profiles", str(prof_script_item["file"]))
                    if cand_js is not None and cand_js.is_file():
                        prof_script_path = cand_js
            global_script_filename = _resolve_verge_global_script_filename(
                raw_profiles,
                exclude_uid=prof_script_uid,
            )

    global_script_js = _safe_profile_subpath(target_dir / "profiles", global_script_filename, fallback="Script.js")
    if global_script_js is None or not global_script_js.is_file():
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
        and "AUTO-BEST" in groups_map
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
    from .nodelist import apply_prefer_order, normalize_prefer_region_code
    from .probe import is_static_iepl_node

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

    def _keep_non_iepl_ahead(items: list[str], prefer: list[str]) -> list[str]:
        pinned = {p for p in prefer if p and normalize_prefer_region_code(p) is None}
        clean = [x for x in items if x in pinned or not is_static_iepl_node(x, paths)]
        fragile = [x for x in items if x not in pinned and is_static_iepl_node(x, paths)]
        return clean + fragile

    def _can_keep_cur_at_head(cur: str | None, leaves: list[str], prefer: list[str]) -> bool:
        if not cur or cur not in leaves:
            return False
        if active_bans and is_node_banned(cur, active_bans):
            return False
        pinned = {p for p in prefer if p and normalize_prefer_region_code(p) is None}
        if is_static_iepl_node(cur, paths) and cur not in pinned:
            if any(not is_static_iepl_node(x, paths) for x in leaves):
                return False
        return True

    prefer_by_group = {
        "AI-MANUAL": manual_prefer,
        "AI-GEMINI": gemini_prefer,
        "AI-CLAUDE": claude_prefer,
    }
    leaves_by_group: dict[str, list[str]] = {}

    for grp in new_cfg.get("proxy-groups") or []:
        if not isinstance(grp, dict) or not isinstance(grp.get("proxies"), list):
            continue
        gname = str(grp.get("name") or "")
        if gname in ("AI-US", "AI-SG", "AUTO-BEST") and active_bans:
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
            leaves = _keep_non_iepl_ahead(leaves, manual_prefer)
            leaves_by_group["AI-MANUAL"] = list(leaves)
            if _can_keep_cur_at_head(cur_manual, leaves, manual_prefer):
                leaves = [cur_manual] + [x for x in leaves if x != cur_manual]
            grp["proxies"] = leaves + (["AI-AUTO"] if has_auto else [])
        elif gname == "AI-GEMINI":
            leaves = [str(x) for x in grp["proxies"]]
            if active_bans:
                leaves = filter_unbanned_nodes(leaves, active_bans, keep_fallback=True)
            leaves = _apply_learned_order(leaves, gemini_order)
            if gemini_prefer:
                leaves = apply_prefer_order(leaves, gemini_prefer)
            leaves = _keep_non_iepl_ahead(leaves, gemini_prefer)
            clean_leaves = [x for x in leaves if not is_gemini_geo_blocked(x, paths)]
            if clean_leaves and len(clean_leaves) < len(leaves):
                leaves = clean_leaves + [x for x in leaves if is_gemini_geo_blocked(x, paths)]
            leaves_by_group["AI-GEMINI"] = list(leaves)
            if _can_keep_cur_at_head(cur_gemini, leaves, gemini_prefer) and not is_gemini_geo_blocked(cur_gemini, paths):
                leaves = [cur_gemini] + [x for x in leaves if x != cur_gemini]
            grp["proxies"] = leaves
        elif gname == "AI-CLAUDE":
            leaves = [str(x) for x in grp["proxies"]]
            if active_bans:
                leaves = filter_unbanned_nodes(leaves, active_bans, keep_fallback=True)
            leaves = _apply_learned_order(leaves, claude_order)
            if claude_prefer:
                leaves = apply_prefer_order(leaves, claude_prefer)
            leaves = _keep_non_iepl_ahead(leaves, claude_prefer)
            clean_leaves = [x for x in leaves if not is_claude_blocked(x, paths)]
            if clean_leaves and len(clean_leaves) < len(leaves):
                leaves = clean_leaves + [x for x in leaves if is_claude_blocked(x, paths)]
            leaves_by_group["AI-CLAUDE"] = list(leaves)
            if _can_keep_cur_at_head(cur_claude, leaves, claude_prefer) and not is_claude_blocked(cur_claude, paths):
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
            and not (
                g in ("AI-MANUAL", "AI-GEMINI", "AI-CLAUDE")
                and not _can_keep_cur_at_head(str(t), leaves_by_group.get(g, []), prefer_by_group.get(g, []))
            )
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
                try_hot_reload_verge_runtime(paths, target_dir, force=True)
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
    from ..config import is_pid_alive

    return is_pid_alive(pid)


def _record_daemon_heartbeat(
    paths: AppPaths,
    *,
    now: float,
    sampled_connections: int,
    tick_report: VergeTickReport | None = None,
    update_pid: bool = True,
    keepalive_error: str | None = None,
) -> None:
    path = verge_daemon_state_file(paths)
    lock_path = path.with_name(f"{path.name}.lock")
    try:
        with _DAEMON_STATE_LOCK, advisory_file_lock(lock_path):
            _record_daemon_heartbeat_locked(
                paths,
                now=now,
                sampled_connections=sampled_connections,
                tick_report=tick_report,
                update_pid=update_pid,
                keepalive_error=keepalive_error,
            )
    except (OSError, TimeoutError):
        pass


def _record_daemon_heartbeat_locked(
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


_NON_LEAF_GROUP_TYPES = frozenset(
    {
        "direct",
        "reject",
        "rejectdrop",
        "pass",
        "compatible",
        "selector",
        "select",
        "urltest",
        "url-test",
        "fallback",
        "loadbalance",
        "load-balance",
    }
)
_NON_LEAF_PROXY_NAMES = frozenset({"DIRECT", "REJECT", "GLOBAL", "H2-KEEPALIVE", "MITM-ADBLOCK"})
_GENERAL_PROBE_URL = "https://cp.cloudflare.com/generate_204"


def _detect_match_group_name(raw_rules: Any) -> str | None:
    """从 `/rules` 响应（字典列表）或字符串规则列表中提取 MATCH/FINAL 指向的主策略组名。"""
    if not isinstance(raw_rules, list):
        return None
    for rule in raw_rules:
        if isinstance(rule, dict):
            rtype = str(rule.get("type") or "").strip().lower()
            if rtype in ("match", "final"):
                proxy = str(rule.get("proxy") or "").strip()
                if proxy and proxy.upper() not in ("DIRECT", "REJECT", "REJECT-DROP"):
                    return proxy
        elif isinstance(rule, str):
            m = re.match(r"^(?:MATCH|FINAL),\s*(.+)$", rule.strip(), flags=re.IGNORECASE)
            if m:
                proxy = m.group(1).strip()
                if proxy and proxy.upper() not in ("DIRECT", "REJECT", "REJECT-DROP"):
                    return proxy
    return None


def _leaf_fingerprint(groups_map: dict[str, Any]) -> frozenset[str]:
    """生成当前订阅叶子节点集合指纹，用于无感检测 Clash Verge 切换机场订阅。"""
    leaves: set[str] = set()
    for name, grp in groups_map.items():
        if not name or name in _NON_LEAF_PROXY_NAMES:
            continue
        if getattr(grp, "candidates", None):
            continue
        gtype = str(getattr(grp, "type", "") or "").strip().lower()
        if gtype in _NON_LEAF_GROUP_TYPES:
            continue
        leaves.add(str(name))
    return frozenset(leaves)


def _read_current_profile_uid(profiles_yaml: Path | None) -> str:
    if profiles_yaml is None or not profiles_yaml.is_file():
        return ""
    data = _safe_load_yaml_dict(profiles_yaml)
    return str(data.get("current") or "").strip()


def heal_verge_general_egress(
    paths: AppPaths,
    api: APIBackend,
    groups_map: dict[str, Any] | None = None,
    *,
    force_auto_best: bool = False,
    fail_counts: dict[str, int] | None = None,
) -> str | None:
    """为 MATCH 指向的日常海外主组提供跨机场自愈：切订阅时自动切入 AUTO-BEST，平时尊重健康手动选择并在连续死节点时兜底回切。"""
    _ = paths
    if not callable(getattr(api, "get_rules", None)) or not callable(getattr(api, "switch_group", None)):
        return None
    from .nodelist import is_panel_info_node

    if groups_map is None:
        groups_map = api.get_groups()
    if not isinstance(groups_map, dict):
        return None
    rules_payload = api.get_rules()
    raw_rules = rules_payload.get("rules") if isinstance(rules_payload, dict) else None
    match_group = _detect_match_group_name(raw_rules)
    if not match_group or match_group not in groups_map:
        return None
    mgrp = groups_map[match_group]
    if str(getattr(mgrp, "type", "") or "").strip().lower() not in {"select", "selector"}:
        return None
    candidates = [str(c) for c in (getattr(mgrp, "candidates", None) or ()) if c]
    if "AUTO-BEST" in candidates:
        auto_target: str | None = "AUTO-BEST"
    else:
        auto_target = next(
            (
                c
                for c in candidates
                if c in groups_map
                and str(getattr(groups_map[c], "type", "") or "").strip().lower() in {"urltest", "url-test", "fallback"}
            ),
            None,
        )
    if auto_target is None:
        return None

    def _probe_auto_group() -> None:
        gdelay_fn = getattr(api, "group_delay_test", None)
        if callable(gdelay_fn):
            try:
                gdelay_fn(auto_target, _GENERAL_PROBE_URL, 3000)
            except Exception:
                pass

    auto_grp = groups_map.get(auto_target)
    if (
        auto_grp is not None
        and bool(getattr(auto_grp, "fixed", None))
        and callable(getattr(api, "unfix_group", None))
    ):
        try:
            api.unfix_group(auto_target)
        except Exception:
            pass

    cur = str(getattr(mgrp, "current", "") or "")
    if force_auto_best or is_panel_info_node(cur):
        _probe_auto_group()
        if cur != auto_target:
            api.switch_group(match_group, auto_target)
        if fail_counts is not None:
            fail_counts[match_group] = 0
        return auto_target

    if cur == auto_target:
        leaf = resolve_current_leaf(groups_map, auto_target)
        leaf_obj = groups_map.get(leaf) if leaf else None
        if leaf_obj is not None and (leaf_obj.alive is False or leaf_obj.delay == 0):
            _probe_auto_group()
        if fail_counts is not None:
            fail_counts[match_group] = 0
        return None

    leaf = resolve_current_leaf(groups_map, match_group)
    leaf_obj = groups_map.get(leaf) if leaf else None
    if leaf_obj is None or (leaf_obj.alive is not False and (leaf_obj.delay is None or leaf_obj.delay > 0)):
        if fail_counts is not None:
            fail_counts[match_group] = 0
        return None

    delay_fn = getattr(api, "delay_test", None)
    if callable(delay_fn) and leaf:
        try:
            probe_res = delay_fn(leaf, _GENERAL_PROBE_URL, 3000)
            probe_delay = int((probe_res or {}).get("delay") or 0)
            if probe_delay > 0:
                if fail_counts is not None:
                    fail_counts[match_group] = 0
                return None
        except Exception:
            pass

    cnt = (fail_counts.get(match_group, 0) + 1) if fail_counts is not None else 2
    if fail_counts is not None:
        fail_counts[match_group] = cnt
    if cnt >= 2:
        _probe_auto_group()
        api.switch_group(match_group, auto_target)
        if fail_counts is not None:
            fail_counts[match_group] = 0
        return auto_target
    return None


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

        if not dry_run:
            try:
                heal_verge_general_egress(self.paths, api)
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
        stop_event: threading.Event | None = None,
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
                        stop_event=stop_event,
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

        def _spawn_keepalive(stop_evt: threading.Event) -> Any:
            try:
                return self._start_embedded_keepalive_thread(on_error=_record_ka_error, stop_event=stop_evt)
            except TypeError:
                return self._start_embedded_keepalive_thread(on_error=_record_ka_error)

        daemon_lock_path = self.paths.state_dir / "verge-daemon.lock"
        from contextlib import nullcontext

        lock_ctx = (
            advisory_file_lock(daemon_lock_path, nonblocking=True)
            if max_ticks is None
            else nullcontext()
        )
        try:
            lock_cm = lock_ctx.__enter__()
        except BlockingIOError:
            logger.warning("another cproxy verge daemon instance is already running (lock: %s)", daemon_lock_path)
            return 0

        keepalive_stop = threading.Event()
        keepalive_thread: Any = None
        try:
            if eff_keepalive:
                keepalive_started_ts = time.time()
                last_keepalive_error[0] = ""
                try:
                    keepalive_thread = _spawn_keepalive(keepalive_stop)
                except Exception as exc:
                    last_keepalive_error[0] = str(exc)
                    keepalive_thread = None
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
            last_profile_sig: tuple[str, frozenset[str]] | None = None
            last_verge_yaml_mtime: float | None = None
            last_profiles_yaml_mtime: float | None = None
            general_fail_counts: dict[str, int] = {}
            verge_source_dir = discover_clash_verge_config().source_dir
            verge_yaml_path = (verge_source_dir / "clash-verge.yaml") if verge_source_dir else None
            profiles_yaml_path = (verge_source_dir / "profiles.yaml") if verge_source_dir else None
            current_profile_uid = _read_current_profile_uid(profiles_yaml_path)

            def _refresh_watched_mtimes() -> None:
                nonlocal last_verge_yaml_mtime, last_profiles_yaml_mtime
                if verge_yaml_path is not None:
                    try:
                        last_verge_yaml_mtime = verge_yaml_path.stat().st_mtime
                    except OSError:
                        pass
                if profiles_yaml_path is not None:
                    try:
                        last_profiles_yaml_mtime = profiles_yaml_path.stat().st_mtime
                    except OSError:
                        pass

            ticks = 0
            api = APIBackend(self.paths)

            while max_ticks is None or ticks < max_ticks:
                try:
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
                            last_keepalive_error[0] = ""
                            keepalive_stop = threading.Event()
                            try:
                                keepalive_thread = _spawn_keepalive(keepalive_stop)
                            except Exception as exc:
                                last_keepalive_error[0] = str(exc)
                                keepalive_thread = None
                            if keepalive_thread is None:
                                # 已有独立保活进程在运行（或启动报错）：降低探测频次
                                if not last_keepalive_error[0]:
                                    keepalive_backoff = 15.0
                                next_keepalive_attempt_ts = now + external_keepalive_recheck_sec
                    idle_map = sample_connections_activity(self.paths, api, now=now)
                    yaml_changed = False
                    if verge_yaml_path is not None:
                        try:
                            cur_mtime: float | None = verge_yaml_path.stat().st_mtime
                        except OSError:
                            cur_mtime = None
                        if (
                            cur_mtime is not None
                            and last_verge_yaml_mtime is not None
                            and cur_mtime != last_verge_yaml_mtime
                        ):
                            yaml_changed = True
                        if cur_mtime is not None:
                            last_verge_yaml_mtime = cur_mtime
                    profiles_changed = False
                    if profiles_yaml_path is not None:
                        try:
                            cur_p_mtime: float | None = profiles_yaml_path.stat().st_mtime
                        except OSError:
                            cur_p_mtime = None
                        if (
                            cur_p_mtime is not None
                            and last_profiles_yaml_mtime is not None
                            and cur_p_mtime != last_profiles_yaml_mtime
                        ):
                            profiles_changed = True
                            current_profile_uid = _read_current_profile_uid(profiles_yaml_path)
                        if cur_p_mtime is not None:
                            last_profiles_yaml_mtime = cur_p_mtime
                    if (
                        yaml_changed
                        or profiles_changed
                        or last_profile_sig is None
                        or (eff_keepalive and (now - last_keepalive_mount_check_ts) >= 60.0)
                    ):
                        last_keepalive_mount_check_ts = now
                        try:
                            from .ai_watch import has_any_inflight_ai_connection, reset_watch_circuits_for_profile_switch
                            from .ban import is_node_banned, load_active_bans

                            gmap = api.get_groups()
                            cur_fp = _leaf_fingerprint(gmap)
                            cur_sig = (current_profile_uid, cur_fp)
                            profile_switched = bool(
                                cur_fp and last_profile_sig is not None and cur_sig != last_profile_sig
                            )
                            if cur_fp:
                                last_profile_sig = cur_sig
                            need_keepalive_mount = "AI-MANUAL" in gmap and (
                                "AUTO-BEST" not in gmap
                                or "AI-MANUAL-KEEPALIVE" not in gmap
                                or "AI-CLAUDE" not in gmap
                                or "AI-CLAUDE-KEEPALIVE" not in gmap
                            )
                            need_rule_heal = False
                            if "AI-MANUAL" in gmap and callable(getattr(api, "get_rules", None)):
                                try:
                                    rules_payload = api.get_rules()
                                    need_rule_heal = _rules_have_python_direct_preempting_ai(
                                        rules_payload.get("rules") if isinstance(rules_payload, dict) else None
                                    )
                                except Exception:
                                    need_rule_heal = False
                            if profile_switched and not dry_run:
                                try:
                                    sync_manual_verge_preferences(
                                        self.paths,
                                        api,
                                        dry_run=False,
                                        force_rebaseline=True,
                                    )
                                    last_prefer_sync_ts = now
                                except Exception:
                                    pass
                                try:
                                    reset_watch_circuits_for_profile_switch(self.paths)
                                except Exception:
                                    pass
                                if eff_keepalive and (need_keepalive_mount or need_rule_heal):
                                    if try_hot_reload_verge_runtime(self.paths, force=True):
                                        _refresh_watched_mtimes()
                                        gmap = api.get_groups()
                                        need_keepalive_mount = False
                                        need_rule_heal = False
                                try:
                                    heal_verge_general_egress(
                                        self.paths,
                                        api,
                                        gmap,
                                        force_auto_best=True,
                                        fail_counts=general_fail_counts,
                                    )
                                except Exception:
                                    pass
                                last_watch_ts = 0.0
                                last_rebalance_ts = 0.0
                            if eff_keepalive:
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
                                if (
                                    (active_bans or geo_blocked_cands or claude_blocked_cands)
                                    and bans_sig != last_synced_bans_sig
                                ):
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
                                if (
                                    (need_keepalive_mount or need_ban_evict or need_rule_heal)
                                    and not has_any_inflight_ai_connection(self.paths, api)
                                ):
                                    if try_hot_reload_verge_runtime(self.paths, force=(need_ban_evict or need_rule_heal)):
                                        _refresh_watched_mtimes()
                                        last_synced_bans_sig = bans_sig
                        except Exception:
                            pass
                    if (now - last_prefer_sync_ts) >= 5.0:
                        last_prefer_sync_ts = now
                        try:
                            sync_manual_verge_preferences(self.paths, api, dry_run=dry_run)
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
                            if not dry_run:
                                try:
                                    heal_verge_general_egress(
                                        self.paths,
                                        api,
                                        force_auto_best=False,
                                        fail_counts=general_fail_counts,
                                    )
                                except Exception:
                                    pass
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
                except Exception as tick_exc:
                    logger.warning("verge daemon tick error (recovered): %s", tick_exc)

                ticks += 1
                if max_ticks is not None and ticks >= max_ticks:
                    break
                sleep_fn(sample_sec)
        except KeyboardInterrupt:
            return 0
        finally:
            keepalive_stop.set()
            if keepalive_thread is not None and hasattr(keepalive_thread, "join"):
                try:
                    keepalive_thread.join(timeout=3.0)
                except Exception:
                    pass
            _ = lock_cm
            lock_ctx.__exit__(None, None, None)
        return 0


_AI_RULE_TARGETS = (
    "AI-MANUAL",
    "AI-MANUAL-KEEPALIVE",
    "AI-GEMINI",
    "AI-GEMINI-KEEPALIVE",
    "AI-CLAUDE",
    "AI-CLAUDE-KEEPALIVE",
)


def _rules_have_python_direct_preempting_ai(raw_rules: Any) -> bool:
    """检查内核规则列表中是否存在排在首条 AI 规则之前的 `PROCESS-NAME,python(.exe),DIRECT`。"""
    if not isinstance(raw_rules, list):
        return False
    for r in raw_rules:
        if not isinstance(r, dict):
            continue
        proxy_target = str(r.get("proxy") or "")
        if proxy_target in _AI_RULE_TARGETS:
            return False
        rtype = str(r.get("type") or "").lower().replace("-", "")
        payload = str(r.get("payload") or "").strip().lower()
        if (
            proxy_target.upper() == "DIRECT"
            and rtype == "processname"
            and payload in ("python.exe", "python", "python3")
        ):
            return True
    return False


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
            for r in raw_rules if isinstance(raw_rules, list) else []:
                if not isinstance(r, dict):
                    continue
                proxy_target = str(r.get("proxy") or "")
                if proxy_target in ("AI-MANUAL", "AI-MANUAL-KEEPALIVE"):
                    ai_manual_rules_count += 1
                elif proxy_target in ("AI-GEMINI", "AI-GEMINI-KEEPALIVE"):
                    ai_gemini_rules_count += 1
                elif proxy_target in ("AI-CLAUDE", "AI-CLAUDE-KEEPALIVE"):
                    ai_claude_rules_count += 1
            python_direct_preempts_ai = _rules_have_python_direct_preempting_ai(raw_rules)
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
