"""Clash Verge 全局扩展脚本渲染、注入、路径校验与内存热重载。"""

from __future__ import annotations

import json
import logging
import re
import sys
from importlib.resources import files
from pathlib import Path
from typing import Any, TypeGuard

import yaml

from ..backend.api import APIBackend
from ..config import AppPaths, atomic_write_bytes, atomic_write_text, load_yaml_file, read_config
from .ai_prefer import _clean_prefer_list
from .probe import is_claude_blocked, is_gemini_geo_blocked

logger = logging.getLogger(__name__)


def _safe_load_yaml_dict(path: Path) -> dict[str, Any]:
    """容错读取 YAML 字典；遇到文件损坏、半写截断或非字典顶层时返回空字典。"""
    try:
        data = load_yaml_file(path)
    except (yaml.YAMLError, UnicodeDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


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
_VERGE_CONST_DECL_RE = re.compile(
    r"^const (AI_CLAUDE_PREFER|AI_GEMINI_PREFER|AI_MANUAL_PREFER|MAX_AI_MULTIPLIER|CUSTOM_RULES|"
    r"ENABLE_GAME_DIRECT_RULES|BLOCK_GOOGLE_CLEARCUT) = (?:\[\]|false|true|DEFAULT_MAX_AI_MULTIPLIER|\d+(?:\.\d+)?);$",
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
    """渲染内置 Clash Verge 全局扩展脚本，并单次按行锚定注入 config.yaml 中的偏好、倍率、自定义规则与开关。"""
    content = load_verge_preprocess_script()
    if paths is None:
        return content
    try:
        cfg = read_config(paths)
    except Exception:
        cfg = {}
    if not isinstance(cfg, dict):
        return content

    replacements: dict[str, str] = {}
    for cfg_key, js_const in (
        ("ai-claude-prefer", "AI_CLAUDE_PREFER"),
        ("ai-gemini-prefer", "AI_GEMINI_PREFER"),
        ("ai-manual-prefer", "AI_MANUAL_PREFER"),
    ):
        prefs = _clean_prefer_list(cfg.get(cfg_key))
        if prefs:
            replacements[js_const] = _js_json_array(prefs)

    raw_max_mult = cfg.get("max-ai-multiplier")
    if raw_max_mult is not None:
        try:
            mult_val = float(raw_max_mult)
            if mult_val >= 0.0:
                replacements["MAX_AI_MULTIPLIER"] = str(mult_val)
        except (TypeError, ValueError):
            pass

    if "verge-game-direct" in cfg:
        replacements["ENABLE_GAME_DIRECT_RULES"] = "true" if bool(cfg.get("verge-game-direct")) else "false"
    if "block-google-clearcut" in cfg:
        replacements["BLOCK_GOOGLE_CLEARCUT"] = "true" if bool(cfg.get("block-google-clearcut")) else "false"

    try:
        from .rules import load_custom_rules

        custom_entries = [entry.format_mihomo_rule() for entry in load_custom_rules(paths)]
        if custom_entries:
            replacements["CUSTOM_RULES"] = _js_json_array(custom_entries)
    except Exception:
        pass

    if not replacements:
        return content

    replaced: set[str] = set()

    def _replace_once(match: re.Match[str]) -> str:
        js_const = match.group(1)
        if js_const in replaced or js_const not in replacements:
            return match.group(0)
        replaced.add(js_const)
        return f"const {js_const} = {replacements[js_const]};"

    return _VERGE_CONST_DECL_RE.sub(_replace_once, content)


def export_verge_script(output_path: Path | None = None, *, paths: AppPaths | None = None) -> str:
    """导出 Clash Verge 全局扩展脚本内容；若给定 output_path 则原子写入文件。"""
    content = render_verge_preprocess_script(paths)
    if output_path is not None:
        atomic_write_text(output_path, content, mode=0o644)
    return content


def _per_profile_script_uids(items: list[dict[str, Any]]) -> set[str]:
    uids: set[str] = set()
    for item in items:
        opt = item.get("option")
        if isinstance(opt, dict):
            suid = str(opt.get("script") or "").strip()
            if suid:
                uids.add(suid)
    return uids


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
            dict_items = [it for it in items_list if isinstance(it, dict)]
            uid_map = {str(it.get("uid") or ""): it for it in dict_items if it.get("uid")}
            per_profile_uids = _per_profile_script_uids(dict_items)
            chain = profiles_data.get("chain")
            chain_list = list(chain) if isinstance(chain, list) else []

            found_item = None
            for uid in chain_list:
                suid = str(uid or "")
                if not suid or suid in per_profile_uids:
                    continue
                item = uid_map.get(suid)
                if not isinstance(item, dict):
                    continue
                itype = str(item.get("type") or "").lower()
                ifile = str(item.get("file") or "")
                if itype == "script" or suid == "Script" or ifile.lower().endswith(".js"):
                    found_item = item
                    break
            if found_item is None:
                for item in dict_items:
                    itype = str(item.get("type") or "").lower()
                    iuid = str(item.get("uid") or "")
                    ifile = str(item.get("file") or "")
                    if iuid and iuid in per_profile_uids:
                        continue
                    if itype == "script" or iuid == "Script" or ifile == "Script.js":
                        found_item = item
                        break
            modified = False
            if found_item is not None:
                script_uid = str(found_item.get("uid") or "Script")
                script_filename = str(found_item.get("file") or "Script.js")
            else:
                if "Script" in per_profile_uids or "Script" in uid_map:
                    script_uid = "cproxy-global-script"
                    script_filename = "cproxy-global-script.js"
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
    excluded = _per_profile_script_uids(items)
    if exclude_uid:
        excluded.add(exclude_uid)
    chain = profiles_data.get("chain")
    if isinstance(chain, list):
        for uid in chain:
            suid = str(uid or "")
            if not suid or suid in excluded:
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
        if iuid and iuid in excluded:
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
    api_cls: type[Any] | None = None,
    discover_fn: Any = None,
    configured_dir_fn: Any = None,
    safe_load_yaml_fn: Any = None,
    sys_mod: Any = None,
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
        from . import verge as _verge

        _cfg_dir = _verge.configured_verge_dir if configured_dir_fn is None else configured_dir_fn
        _disc = _verge.discover_clash_verge_config if discover_fn is None else discover_fn
        target_dir = _cfg_dir(paths) or _disc().source_dir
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

    api_factory: Any = APIBackend if api_cls is None else api_cls
    api = api_factory(paths)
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
            eff_sys = sys if sys_mod is None else sys_mod
            if eff_sys.platform == "win32":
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

    from ..backend.runtime import (
        DEFAULT_MAX_AI_MULTIPLIER,
        _deprioritize_high_multiplier,
        _load_ai_claude_order,
        _load_ai_gemini_order,
        _load_ai_manual_order,
    )
    from .ban import filter_unbanned_nodes, is_node_banned, load_active_bans
    from .nodelist import apply_prefer_order, normalize_prefer_region_code
    from .probe import is_static_iepl_node

    cfg_local = read_config(paths)
    manual_prefer = _clean_prefer_list(cfg_local.get("ai-manual-prefer")) if isinstance(cfg_local, dict) else []
    gemini_prefer = _clean_prefer_list(cfg_local.get("ai-gemini-prefer")) if isinstance(cfg_local, dict) else []
    claude_prefer = _clean_prefer_list(cfg_local.get("ai-claude-prefer")) if isinstance(cfg_local, dict) else []
    raw_max_mult = cfg_local.get("max-ai-multiplier") if isinstance(cfg_local, dict) else None
    try:
        max_ai_mult = float(raw_max_mult) if raw_max_mult is not None else DEFAULT_MAX_AI_MULTIPLIER
    except (TypeError, ValueError):
        max_ai_mult = DEFAULT_MAX_AI_MULTIPLIER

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

    def _can_keep_cur_at_head(cur: str | None, leaves: list[str], prefer: list[str]) -> TypeGuard[str]:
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
            leaves = _deprioritize_high_multiplier(leaves, max_mult=max_ai_mult, prefer=manual_prefer)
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
            leaves = _deprioritize_high_multiplier(leaves, max_mult=max_ai_mult, prefer=gemini_prefer)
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
            leaves = _deprioritize_high_multiplier(leaves, max_mult=max_ai_mult, prefer=claude_prefer)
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
                and not (g == "AI-MANUAL" and str(t) == "AI-AUTO")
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
