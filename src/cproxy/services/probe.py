from __future__ import annotations

import json
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from math import ceil
from pathlib import Path
from typing import Any

from ..backend.api import APIBackend, APIUnavailableError
from ..backend.models import ProxyGroup
from ..config import AppPaths
from ..feedback import ProgressLine
from ..names import normalize_name
from .probe_history import load_history_penalties, probe_history_file, record_probe_history

DEFAULT_GROUP = "AI-MANUAL"
DEFAULT_TIMEOUT_MS = 8000
GEMINI_HOLD_HOST = "daily-cloudcode-pa.googleapis.com"
GEMINI_HOLD_PORT = 443
GEMINI_HOLD_PATH = "/v1internal:streamGenerateContent?alt=sse"
GEMINI_HOLD_SECONDS = 15.5


@dataclass(frozen=True)
class ProbeStrategy:
    min_rounds: int
    default_rounds: int
    max_delay_ms: int
    max_avg_ms: int
    min_improvement_ms: int
    min_improvement_ratio: float


STRATEGIES = {
    "conservative": ProbeStrategy(5, 5, 3000, 1500, 100, 0.20),
    "balanced": ProbeStrategy(3, 3, 3500, 1800, 75, 0.15),
    "aggressive": ProbeStrategy(3, 3, 4500, 2200, 50, 0.10),
}

PROFILES = {
    "codex": {"url": "https://chatgpt.com/backend-api/codex/responses/compact", "strategy": "conservative"},
    "chatgpt": {"url": "https://chatgpt.com", "strategy": "balanced"},
    "github": {"url": "https://github.com", "strategy": "balanced"},
    "claude": {"url": "https://api.anthropic.com/v1/messages", "strategy": "conservative"},
    "gemini": {"url": "https://generativelanguage.googleapis.com/v1beta/models", "strategy": "conservative"},
}


def default_group_for_profile(profile: str) -> str:
    if profile == "gemini":
        return "AI-GEMINI"
    if profile == "claude":
        return "AI-CLAUDE"
    return DEFAULT_GROUP


@dataclass(frozen=True)
class ProbeSummary:
    name: str
    delays: tuple[int, ...]
    failures: int
    history_penalty_ms: int = 0

    @property
    def success_count(self) -> int:
        return len(self.delays)

    @property
    def avg_delay(self) -> int | None:
        return round(sum(self.delays) / len(self.delays)) if self.delays else None

    @property
    def max_delay(self) -> int | None:
        return max(self.delays) if self.delays else None

    @property
    def min_delay(self) -> int | None:
        return min(self.delays) if self.delays else None

    def rank_key(self) -> tuple[int, int, int, int, int, str]:
        _penalty = 1_000_000
        max_d = self.max_delay if self.max_delay is not None else _penalty
        avg_d = self.avg_delay if self.avg_delay is not None else _penalty
        penalty = max(0, self.history_penalty_ms)
        return (-self.success_count, self.failures, max_d + penalty, avg_d + penalty, penalty, self.name)


@dataclass(frozen=True)
class StabilityVerdict:
    stable: bool
    reason: str


@dataclass(frozen=True)
class ProbeReport:
    group: str
    profile: str
    strategy_name: str
    strategy: ProbeStrategy
    rounds: int
    url: str
    current: str | None
    current_verdict: StabilityVerdict
    best: ProbeSummary | None
    verdict: StabilityVerdict
    summaries: tuple[ProbeSummary, ...]
    switch_requested: bool
    switched: bool
    skip_reason: str
    preview_reason: str


def format_delay(value: int | None) -> str:
    return f"{value}ms" if value is not None else "-"


def _children(groups: dict[str, ProxyGroup], name: str) -> list[str]:
    group = groups.get(name)
    return list(group.candidates) if group else []


def collect_leaf_candidates(
    groups: dict[str, ProxyGroup], group_name: str
) -> tuple[list[str], dict[str, list[tuple[str, str]]]]:
    candidates: list[str] = []
    switch_paths: dict[str, list[tuple[str, str]]] = {}

    def visit(name: str, path: list[tuple[str, str]], seen: set[str]) -> None:
        children = _children(groups, name)
        if not children:
            if name not in switch_paths:
                candidates.append(name)
                switch_paths[name] = path
            return
        if name in seen:
            return
        for child in children:
            visit(child, [*path, (name, child)], seen | {name})

    visit(group_name, [], set())
    if not candidates:
        return [group_name], {group_name: []}
    from .nodelist import is_panel_info_node

    non_panel = [c for c in candidates if not is_panel_info_node(c)]
    if non_panel:
        candidates = non_panel
    return candidates, switch_paths


def resolve_current_leaf(groups: dict[str, ProxyGroup], group_name: str) -> str | None:
    name = group_name
    seen: set[str] = set()
    while True:
        if name in seen:
            return name
        seen.add(name)
        group = groups.get(name)
        if group is None:
            return name if name != group_name else None
        current = group.current
        if not current or current == "-":
            return None
        if _children(groups, current):
            name = current
            continue
        return current


_IEPL_KEYWORDS = ("IEPL", "IPLC", "内网专线")
STREAM_FRAGILE_TTL_SECONDS = 1800.0
GEMINI_GEO_BLOCKED_TTL_SECONDS = 12 * 3600.0
CLAUDE_BLOCKED_TTL_SECONDS = 12 * 3600.0
_ACTIVE_PATHS_VAR: ContextVar[AppPaths | None] = ContextVar("cproxy_probe_active_paths", default=None)
_ACTIVE_PATHS = _ACTIVE_PATHS_VAR
_FRAGILE_STATE_LOCK = threading.RLock()
_CONFIG_FRAGILE_CACHE: tuple[str, tuple[int, int, int, int], frozenset[str]] = (
    "",
    (-1, -1, -1, -1),
    frozenset(),
)
_WATCH_TTL_CACHES: dict[str, tuple[str, int, int, dict[str, float]]] = {}


def _atomic_write_text(path: Path, text: str, *, mode: int = 0o600) -> None:
    from ..config import atomic_write_text

    atomic_write_text(path, text, mode=mode)


@contextmanager
def _advisory_file_lock(lock_path: Path, *, timeout: float = 5.0) -> Iterator[None]:
    from ..config import advisory_file_lock

    with advisory_file_lock(lock_path, timeout=timeout):
        yield


def update_ai_watch_state(
    paths: AppPaths,
    mutator: Callable[[dict[str, Any]], bool],
) -> dict[str, Any]:
    """在跨进程建议锁下重载、合并并原子写回 `ai-watch.json`。"""
    from ..config import ai_watch_state_file

    state_path = ai_watch_state_file(paths)
    lock_path = state_path.with_name(f"{state_path.name}.lock")
    with _FRAGILE_STATE_LOCK, _advisory_file_lock(lock_path):
        data: dict[str, Any] = {}
        if state_path.exists():
            try:
                loaded = json.loads(state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, ValueError):
                data = {}
        changed = mutator(data)
        if changed:
            _atomic_write_text(state_path, json.dumps(data, ensure_ascii=False), mode=0o600)
            invalidate_probe_state_cache()
        return data


def invalidate_probe_state_cache() -> None:
    with _FRAGILE_STATE_LOCK:
        _WATCH_TTL_CACHES.clear()


@contextmanager
def probe_paths_context(paths: AppPaths | None) -> Iterator[None]:
    token = _ACTIVE_PATHS_VAR.set(paths)
    try:
        yield
    finally:
        _ACTIVE_PATHS_VAR.reset(token)


def _load_config_fragile_nodes(paths: AppPaths) -> frozenset[str]:
    global _CONFIG_FRAGILE_CACHE
    try:
        from ..backend.runtime import is_stream_fragile_proxy
        from ..config import config_file, load_yaml_file, read_config

        cfg_path = config_file(paths)
        cfg_exists = cfg_path.exists()
        proxies: list[Any] = []
        verge_sig: tuple[str, int, int] = ("", -1, -1)
        cfg_sig: tuple[str, int, int] = ("", -1, -1)
        if cfg_exists:
            st = cfg_path.stat()
            cfg_sig = (str(cfg_path), st.st_mtime_ns, st.st_size)
            cfg = read_config(paths)
            raw_proxies = cfg.get("proxies") if isinstance(cfg, dict) else None
            if isinstance(raw_proxies, list):
                proxies = list(raw_proxies)
            verge_mode = isinstance(cfg, dict) and bool(cfg.get("verge-mode"))
        else:
            verge_mode = False

        verge_runtime_path: Path | None = None
        if verge_mode and not proxies:
            try:
                from .verge import configured_verge_dir, discover_clash_verge_config

                v_dir = configured_verge_dir(paths) or discover_clash_verge_config().source_dir
                if v_dir is not None and (v_dir / "clash-verge.yaml").is_file():
                    verge_runtime_path = v_dir / "clash-verge.yaml"
                    vst = verge_runtime_path.stat()
                    verge_sig = (str(verge_runtime_path), vst.st_mtime_ns, vst.st_size)
            except Exception:
                verge_runtime_path = None

        if not cfg_exists and verge_runtime_path is None:
            return frozenset()
        cache_key = f"{cfg_sig[0]}|{verge_sig[0]}"
        cache_stamp = (cfg_sig[1], cfg_sig[2], verge_sig[1], verge_sig[2])
        with _FRAGILE_STATE_LOCK:
            if _CONFIG_FRAGILE_CACHE[0] == cache_key and _CONFIG_FRAGILE_CACHE[1] == cache_stamp:
                return _CONFIG_FRAGILE_CACHE[2]
        if verge_runtime_path is not None:
            v_data = load_yaml_file(verge_runtime_path)
            v_proxies = v_data.get("proxies") if isinstance(v_data, dict) else None
            if isinstance(v_proxies, list):
                proxies = list(v_proxies)
        fragile = frozenset(
            str(p.get("name") or "")
            for p in proxies
            if isinstance(p, dict) and p.get("name") and is_stream_fragile_proxy(p, str(p.get("name") or ""))
        )
        with _FRAGILE_STATE_LOCK:
            _CONFIG_FRAGILE_CACHE = (cache_key, cache_stamp, fragile)
        return fragile
    except Exception:
        return frozenset()


def _load_watch_ttl_map(paths: AppPaths, field_name: str) -> dict[str, float]:
    try:
        from ..config import ai_watch_state_file

        state_path = ai_watch_state_file(paths)
        if not state_path.exists():
            return {}
        st = state_path.stat()
        key = str(state_path)
        with _FRAGILE_STATE_LOCK:
            cached = _WATCH_TTL_CACHES.get(field_name)
            if cached is not None and cached[0] == key and cached[1] == st.st_mtime_ns and cached[2] == st.st_size:
                return dict(cached[3])
        data = json.loads(state_path.read_text(encoding="utf-8"))
        raw = data.get(field_name) if isinstance(data, dict) else None
        parsed = (
            {str(k): float(v) for k, v in raw.items() if k and isinstance(v, (int, float))}
            if isinstance(raw, dict)
            else {}
        )
        with _FRAGILE_STATE_LOCK:
            _WATCH_TTL_CACHES[field_name] = (key, st.st_mtime_ns, st.st_size, parsed)
        return dict(parsed)
    except Exception:
        return {}


def _is_watch_ttl_active(
    field_name: str,
    ttl_seconds: float,
    name: str | None,
    paths: AppPaths | None = None,
    *,
    now: float | None = None,
) -> bool:
    if not name:
        return False
    eff_paths = paths or _ACTIVE_PATHS_VAR.get()
    if eff_paths is None:
        return False
    ts = _load_watch_ttl_map(eff_paths, field_name).get(str(name))
    if ts is None:
        return False
    ts_now = time.time() if now is None else now
    return (ts_now - float(ts)) < ttl_seconds


def _record_watch_ttl_node(
    paths: AppPaths,
    field_name: str,
    ttl_seconds: float,
    name: str | None,
    *,
    now: float | None = None,
) -> None:
    if not name:
        return
    try:
        ts_now = time.time() if now is None else now
        node = str(name)

        def _mutate(data: dict[str, Any]) -> bool:
            raw = data.get(field_name)
            if not isinstance(raw, dict):
                raw = {}
            pruned = {
                str(k): float(v)
                for k, v in raw.items()
                if k and isinstance(v, (int, float)) and (ts_now - float(v)) < ttl_seconds
            }
            pruned[node] = ts_now
            data[field_name] = pruned
            return True

        update_ai_watch_state(paths, _mutate)
    except Exception:
        pass


def _clear_watch_ttl_node(paths: AppPaths, field_name: str, name: str | None) -> None:
    if not name:
        return
    try:
        from ..config import ai_watch_state_file

        if not ai_watch_state_file(paths).exists():
            return
        node = str(name)

        def _mutate(data: dict[str, Any]) -> bool:
            raw = data.get(field_name)
            if not isinstance(raw, dict) or node not in raw:
                return False
            raw.pop(node, None)
            data[field_name] = raw
            return True

        update_ai_watch_state(paths, _mutate)
    except Exception:
        pass


def _load_dynamic_fragile_map(paths: AppPaths) -> dict[str, float]:
    return _load_watch_ttl_map(paths, "stream_fragile")


def is_dynamic_stream_fragile(name: str | None, paths: AppPaths | None = None, *, now: float | None = None) -> bool:
    return _is_watch_ttl_active("stream_fragile", STREAM_FRAGILE_TTL_SECONDS, name, paths, now=now)


def record_stream_fragile_node(paths: AppPaths, name: str | None, *, now: float | None = None) -> None:
    _record_watch_ttl_node(paths, "stream_fragile", STREAM_FRAGILE_TTL_SECONDS, name, now=now)


def clear_stream_fragile_node(paths: AppPaths, name: str | None) -> None:
    _clear_watch_ttl_node(paths, "stream_fragile", name)


def _load_gemini_geo_blocked_map(paths: AppPaths) -> dict[str, float]:
    return _load_watch_ttl_map(paths, "gemini_geo_blocked")


def is_gemini_geo_blocked(name: str | None, paths: AppPaths | None = None, *, now: float | None = None) -> bool:
    """判断节点是否近期被 Google/Gemini 判定为地区受限（CN 送中 / HK / RU 等）。"""
    return _is_watch_ttl_active("gemini_geo_blocked", GEMINI_GEO_BLOCKED_TTL_SECONDS, name, paths, now=now)


def record_gemini_geo_blocked_node(paths: AppPaths, name: str | None, *, now: float | None = None) -> None:
    """持久化记录节点在 AI-GEMINI 上触发地区门禁（TTL 12 小时，防止 fallback / rebalance 反复切回送中节点）。"""
    _record_watch_ttl_node(paths, "gemini_geo_blocked", GEMINI_GEO_BLOCKED_TTL_SECONDS, name, now=now)


def clear_gemini_geo_blocked_node(paths: AppPaths, name: str | None) -> None:
    _clear_watch_ttl_node(paths, "gemini_geo_blocked", name)


def _load_claude_blocked_map(paths: AppPaths) -> dict[str, float]:
    return _load_watch_ttl_map(paths, "claude_blocked")


def is_claude_blocked(name: str | None, paths: AppPaths | None = None, *, now: float | None = None) -> bool:
    """判断节点是否近期被 Anthropic / Claude 判定为 403/地区风控隔离。"""
    return _is_watch_ttl_active("claude_blocked", CLAUDE_BLOCKED_TTL_SECONDS, name, paths, now=now)


def record_claude_blocked_node(paths: AppPaths, name: str | None, *, now: float | None = None) -> None:
    """持久化记录节点在 AI-CLAUDE 上触发 403/地区风控（TTL 12 小时）。"""
    _record_watch_ttl_node(paths, "claude_blocked", CLAUDE_BLOCKED_TTL_SECONDS, name, now=now)


def clear_claude_blocked_node(paths: AppPaths, name: str | None) -> None:
    _clear_watch_ttl_node(paths, "claude_blocked", name)


def is_static_iepl_node(name: str | None, paths: AppPaths | None = None) -> bool:
    """判定节点是否为静态专线/裸 vision 易断流节点（名称含 IEPL/IPLC/内网专线，或底层协议为裸 TCP xtls-rprx-vision）。"""
    if not name:
        return False
    upper = str(name).upper()
    if any(kw in upper for kw in _IEPL_KEYWORDS):
        return True
    eff_paths = paths or _ACTIVE_PATHS_VAR.get()
    if eff_paths is not None and str(name) in _load_config_fragile_nodes(eff_paths):
        return True
    return False


def is_iepl_node(name: str | None, paths: AppPaths | None = None) -> bool:
    """判定节点是否为长连接易断流节点（兼容任意机场命名与无 IEPL 节点场景）：
    1. 名称含 IEPL / IPLC / 内网专线；
    2. 协议指纹为裸 TCP + xtls-rprx-vision（如不带 IEPL 标签的 `TE` / `推荐` / 专线节点）；
    3. 动态实测断流记忆（近期在 Hold Probe 或真实 AI 长流中发生过断流 EOF / bad record MAC 的任意节点）。
    """
    if not name:
        return False
    if is_static_iepl_node(name, paths):
        return True
    eff_paths = paths or _ACTIVE_PATHS_VAR.get()
    if eff_paths is not None and is_dynamic_stream_fragile(name, eff_paths):
        return True
    return False


is_stream_fragile_node = is_iepl_node


def simulate_gemini_stream_hold(
    proxy_host: str = "127.0.0.1",
    proxy_port: int = 7890,
    hold_seconds: float = GEMINI_HOLD_SECONDS,
    timeout: float = 10.0,
) -> tuple[bool, str]:
    """模拟 agy 的 Gemini 真实长连接：HTTP CONNECT → TLS 握手 → 保持连接越过 15s 空闲掐流阈值 →
    发送 streamGenerateContent POST 并校验 HTTP 响应状态行。

    用于捕获「短包 delay_test 看似正常，但 15s 空闲 / 50s 长思考必被中转机 EOF 掐断
    或触发 xtls-rprx-vision `tls: bad record MAC`」的节点。
    """
    raw_sock: socket.socket | None = None
    tls_sock: ssl.SSLSocket | None = None
    try:
        raw_sock = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
        auth_header = ""
        eff_paths = _ACTIVE_PATHS_VAR.get()
        if eff_paths is not None:
            try:
                import base64

                from ..config import read_config

                auth_list = read_config(eff_paths).get("authentication")
                if isinstance(auth_list, list) and auth_list:
                    cred = str(auth_list[0]).strip()
                    if cred:
                        token = base64.b64encode(cred.encode("utf-8")).decode("ascii")
                        auth_header = f"Proxy-Authorization: Basic {token}\r\n"
            except Exception:
                auth_header = ""
        connect_req = (
            f"CONNECT {GEMINI_HOLD_HOST}:{GEMINI_HOLD_PORT} HTTP/1.1\r\n"
            f"Host: {GEMINI_HOLD_HOST}:{GEMINI_HOLD_PORT}\r\n"
            f"{auth_header}\r\n"
        ).encode("ascii")
        raw_sock.sendall(connect_req)
        banner = bytearray()
        while b"\r\n\r\n" not in banner and len(banner) < 16384:
            chunk = raw_sock.recv(4096)
            if not chunk:
                break
            banner.extend(chunk)
        first_line = bytes(banner).splitlines()[0].decode("latin-1", "replace") if banner else ""
        if b"\r\n\r\n" not in banner or " 200 " not in first_line:
            return False, f"CONNECT 失败: {first_line or 'EOF'}"

        ctx = ssl.create_default_context()
        tls_sock = ctx.wrap_socket(raw_sock, server_hostname=GEMINI_HOLD_HOST)
        tls_sock.settimeout(timeout)
        if hold_seconds > 0:
            time.sleep(hold_seconds)
        post_req = (
            f"POST {GEMINI_HOLD_PATH} HTTP/1.1\r\n"
            f"Host: {GEMINI_HOLD_HOST}\r\n"
            "Content-Type: application/json\r\n"
            "Content-Length: 2\r\n\r\n{}"
        ).encode("ascii")
        tls_sock.sendall(post_req)
        resp = bytearray()
        while b"\r\n" not in resp and len(resp) < 4096:
            chunk = tls_sock.recv(1024)
            if not chunk:
                break
            resp.extend(chunk)
        if not resp:
            return False, "保持连接后读取 EOF"
        status_line = bytes(resp).splitlines()[0].decode("latin-1", "replace").strip()
        if not status_line.startswith("HTTP/1."):
            return False, f"非预期响应: {status_line}"
        status_parts = status_line.split()
        try:
            status_code = int(status_parts[1]) if len(status_parts) >= 2 else 0
        except ValueError:
            status_code = 0
        if status_code >= 500 or status_code == 0:
            return False, f"上游错误响应: {status_line}"
        return True, status_line
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        if tls_sock is not None:
            try:
                tls_sock.close()
            except OSError:
                pass
        elif raw_sock is not None:
            try:
                raw_sock.close()
            except OSError:
                pass


NON_IEPL_HEALTHY_AVG_MS = 1350
NON_IEPL_HEALTHY_MAX_MS = 1800
GEMINI_FAST_REGIONS = frozenset({"US", "KR", "TW", "JP", "SG", "GB"})


def is_healthy_non_iepl_summary(
    summary: ProbeSummary | None, *, ignore_dynamic_fragile: bool = False
) -> bool:
    if summary is None:
        return False
    if ignore_dynamic_fragile:
        if is_static_iepl_node(summary.name):
            return False
    elif is_iepl_node(summary.name):
        return False
    if summary.success_count <= 0 or summary.failures > 0:
        return False
    if summary.history_penalty_ms >= 200:
        return False
    if summary.avg_delay is None or summary.max_delay is None:
        return False
    return summary.avg_delay <= NON_IEPL_HEALTHY_AVG_MS and summary.max_delay <= NON_IEPL_HEALTHY_MAX_MS


def probe_rank_key(
    summary: ProbeSummary,
    *,
    prefer_non_iepl: bool = False,
    penalize_gemini_geo_blocked: bool = False,
    penalize_claude_blocked: bool = False,
    prefer: list[str] | tuple[str, ...] | None = None,
) -> tuple[int, int, int, int, int, int, int, int, int, str]:
    neg_success, failures, max_plus_p, avg_plus_p, penalty, name = summary.rank_key()
    geo_tier = (
        1
        if (
            (penalize_gemini_geo_blocked and is_gemini_geo_blocked(summary.name))
            or (penalize_claude_blocked and is_claude_blocked(summary.name))
        )
        else 0
    )
    healthy_non_iepl = is_healthy_non_iepl_summary(summary)
    if prefer_non_iepl:
        if healthy_non_iepl and not geo_tier:
            iepl_tier = 0
        elif is_healthy_non_iepl_summary(summary, ignore_dynamic_fragile=True) and not geo_tier:
            iepl_tier = 1
        else:
            iepl_tier = 2
    else:
        iepl_tier = 0
    if prefer:
        from .nodelist import prefer_rank_for_node

        prefer_tier = (
            prefer_rank_for_node(summary.name, prefer)
            if (not geo_tier and iepl_tier < 2 and summary.success_count > 0 and failures == 0)
            else len(prefer) + 1
        )
    else:
        prefer_tier = 0
    if prefer_non_iepl and iepl_tier < 2:
        from .nodelist import match_region

        reg = match_region(summary.name)
        region_tier = 0 if (reg in GEMINI_FAST_REGIONS or reg in ("OTHER", None)) else 1
    else:
        region_tier = 0
    return (geo_tier, neg_success, failures, iepl_tier, prefer_tier, region_tier, max_plus_p, avg_plus_p, penalty, name)


def active_candidates_after_round(
    results: dict[str, dict],
    current: str | None,
    history_penalties: dict[str, int] | None = None,
    *,
    prefer_non_iepl: bool = False,
    penalize_gemini_geo_blocked: bool = False,
    penalize_claude_blocked: bool = False,
    prefer: list[str] | tuple[str, ...] | None = None,
) -> set[str]:
    penalties = history_penalties or {}
    summaries = [
        ProbeSummary(
            name=n,
            delays=tuple(d["delays"]),
            failures=d["failures"],
            history_penalty_ms=penalties.get(n, 0),
        )
        for n, d in results.items()
    ]
    keep = max(1, ceil(len(summaries) / 2))
    if prefer_non_iepl:
        healthy_non_iepl_count = sum(
            1
            for s in summaries
            if is_healthy_non_iepl_summary(s)
            and not (penalize_gemini_geo_blocked and is_gemini_geo_blocked(s.name))
            and not (penalize_claude_blocked and is_claude_blocked(s.name))
        )
        keep = max(keep, healthy_non_iepl_count)
    active = {
        s.name
        for s in sorted(
            summaries,
            key=lambda s: probe_rank_key(
                s,
                prefer_non_iepl=prefer_non_iepl,
                penalize_gemini_geo_blocked=penalize_gemini_geo_blocked,
                penalize_claude_blocked=penalize_claude_blocked,
                prefer=prefer,
            ),
        )[:keep]
    }
    if prefer_non_iepl:
        for s in summaries:
            if (
                not is_static_iepl_node(s.name)
                and not (penalize_gemini_geo_blocked and is_gemini_geo_blocked(s.name))
                and not (penalize_claude_blocked and is_claude_blocked(s.name))
                and (s.success_count > 0 or (s.failures <= 1 and s.history_penalty_ms < 200))
            ):
                active.add(s.name)
    if current and current in results:
        active.add(current)
    return active


def stability_verdict(summary: ProbeSummary | None, rounds: int, strategy: ProbeStrategy) -> StabilityVerdict:
    if summary is None:
        return StabilityVerdict(False, "没有成功节点")
    if rounds < strategy.min_rounds:
        return StabilityVerdict(False, f"切换要求至少 {strategy.min_rounds} 轮探测，当前 {rounds} 轮")
    if summary.success_count != rounds:
        return StabilityVerdict(False, f"成功 {summary.success_count}/{rounds}，要求全成功")
    if summary.failures:
        return StabilityVerdict(False, f"失败 {summary.failures} 次，要求 0 失败")
    if summary.max_delay is None or summary.avg_delay is None:
        return StabilityVerdict(False, "缺少有效延迟数据")
    if summary.max_delay > strategy.max_delay_ms:
        return StabilityVerdict(False, f"最大延迟 {summary.max_delay}ms 超过 {strategy.max_delay_ms}ms")
    if summary.avg_delay > strategy.max_avg_ms:
        return StabilityVerdict(False, f"平均延迟 {summary.avg_delay}ms 超过 {strategy.max_avg_ms}ms")
    return StabilityVerdict(True, "满足稳定门槛")


def stable_score(summary: ProbeSummary, rounds: int, strategy: ProbeStrategy) -> int:
    if rounds < 1:
        return 0
    score = min(summary.success_count, rounds) / rounds * 100
    score -= summary.failures * 20
    if summary.avg_delay is not None:
        score -= min(25, (summary.avg_delay / strategy.max_avg_ms) * 20)
    if summary.max_delay is not None:
        score -= min(20, (summary.max_delay / strategy.max_delay_ms) * 15)
    if summary.max_delay is not None and summary.min_delay is not None:
        score -= min(15, ((summary.max_delay - summary.min_delay) / strategy.max_delay_ms) * 30)
    score -= min(10, max(0, summary.history_penalty_ms) / 30)
    return max(0, min(100, round(score)))


def switch_skip_reason(
    best: ProbeSummary | None,
    current: str | None,
    current_verdict: StabilityVerdict,
    current_summary: ProbeSummary | None,
    strategy: ProbeStrategy,
    *,
    prefer_non_iepl: bool = False,
    penalize_gemini_geo_blocked: bool = False,
    penalize_claude_blocked: bool = False,
) -> str:
    if best is None:
        return "没有可切换的成功节点"
    if current == best.name:
        return "当前已是推荐稳定节点"
    if (
        penalize_gemini_geo_blocked
        and is_gemini_geo_blocked(current)
        and not is_gemini_geo_blocked(best.name)
    ):
        return ""
    if (
        penalize_claude_blocked
        and is_claude_blocked(current)
        and not is_claude_blocked(best.name)
    ):
        return ""
    if prefer_non_iepl and is_iepl_node(current) and is_healthy_non_iepl_summary(best):
        return ""
    if not current_verdict.stable or current_summary is None:
        return ""
    if best.avg_delay is None or current_summary.avg_delay is None:
        return ""
    improvement = current_summary.avg_delay - best.avg_delay
    required = max(strategy.min_improvement_ms, round(current_summary.avg_delay * strategy.min_improvement_ratio))
    if improvement < required:
        return f"当前节点也稳定，平均延迟改善 {improvement}ms 未达到 {required}ms 防抖门槛"
    return ""


def _preview_reason(
    best: ProbeSummary | None,
    verdict: StabilityVerdict,
    current: str | None,
    current_verdict: StabilityVerdict,
    current_summary: ProbeSummary | None,
    strategy: ProbeStrategy,
    *,
    prefer_non_iepl: bool = False,
    penalize_gemini_geo_blocked: bool = False,
    penalize_claude_blocked: bool = False,
) -> str:
    if not verdict.stable:
        if (
            (penalize_gemini_geo_blocked and is_gemini_geo_blocked(current))
            or (penalize_claude_blocked and is_claude_blocked(current))
        ) and best is not None and best.success_count > 0:
            return ""
        if not current_verdict.stable:
            return switch_skip_reason(
                best,
                current,
                current_verdict,
                current_summary,
                strategy,
                prefer_non_iepl=prefer_non_iepl,
                penalize_gemini_geo_blocked=penalize_gemini_geo_blocked,
                penalize_claude_blocked=penalize_claude_blocked,
            )
        return verdict.reason
    return switch_skip_reason(
        best,
        current,
        current_verdict,
        current_summary,
        strategy,
        prefer_non_iepl=prefer_non_iepl,
        penalize_gemini_geo_blocked=penalize_gemini_geo_blocked,
        penalize_claude_blocked=penalize_claude_blocked,
    )


def _summary_payload(summary: ProbeSummary, rounds: int, strategy: ProbeStrategy) -> dict:
    return {
        "name": summary.name,
        "success": summary.success_count,
        "total": summary.success_count + summary.failures,
        "failures": summary.failures,
        "avg_ms": summary.avg_delay,
        "max_ms": summary.max_delay,
        "min_ms": summary.min_delay,
        "history_penalty_ms": summary.history_penalty_ms,
        "score": stable_score(summary, rounds, strategy),
    }


class ProbeService:
    def __init__(self, paths: AppPaths):
        self.paths = paths
        self.api = APIBackend(paths)

    def probe(
        self,
        group: str = DEFAULT_GROUP,
        profile: str = "codex",
        strategy_name: str | None = None,
        url: str | None = None,
        rounds: int | None = None,
        timeout: int = DEFAULT_TIMEOUT_MS,
        switch: bool = False,
        record_history: bool = False,
        show_progress: bool = False,
    ) -> ProbeReport:
        with probe_paths_context(self.paths):
            return self._probe_impl(
                group=group,
                profile=profile,
                strategy_name=strategy_name,
                url=url,
                rounds=rounds,
                timeout=timeout,
                switch=switch,
                record_history=record_history,
                show_progress=show_progress,
            )

    def _probe_impl(
        self,
        group: str = DEFAULT_GROUP,
        profile: str = "codex",
        strategy_name: str | None = None,
        url: str | None = None,
        rounds: int | None = None,
        timeout: int = DEFAULT_TIMEOUT_MS,
        switch: bool = False,
        record_history: bool = False,
        show_progress: bool = False,
    ) -> ProbeReport:
        prof = PROFILES[profile]
        strat_name = strategy_name or str(prof["strategy"])
        strategy = STRATEGIES[strat_name]
        probe_url = url or str(prof["url"])
        probe_rounds = rounds if rounds is not None else strategy.default_rounds
        if probe_rounds < 1:
            raise ValueError(f"错误: rounds 必须大于 0，当前值 {probe_rounds}")
        if timeout < 1:
            raise ValueError(f"错误: timeout 必须大于 0，当前值 {timeout}")
        req_timeout = max(10, timeout // 1000 + 2)

        groups = self.api.get_groups()
        if group not in groups:
            from ..names import resolve_group_alias

            aliased = resolve_group_alias(group, groups.keys())
            if aliased:
                group = aliased
        if group not in groups:
            from .switch_tree import suggest_groups_from_names

            hint = suggest_groups_from_names(group, list(groups.keys()))
            raise RuntimeError(f"错误: 未找到代理组或节点: {group}\n{hint}")

        history_path = probe_history_file(self.paths)
        penalties = load_history_penalties(history_path, group, profile, probe_url, strategy.default_rounds)

        from .ban import filter_unbanned_nodes, load_active_bans

        candidates, switch_paths = collect_leaf_candidates(groups, group)
        candidates = filter_unbanned_nodes(candidates, load_active_bans(self.paths), keep_fallback=True)
        current = resolve_current_leaf(groups, group)

        prefer_list: list[str] = []
        try:
            from ..config import read_config

            cfg_data = read_config(self.paths)
            if isinstance(cfg_data, dict):
                pref_key = (
                    "ai-claude-prefer"
                    if (group == "AI-CLAUDE" or profile == "claude")
                    else (
                        "ai-gemini-prefer"
                        if (group == "AI-GEMINI" or profile == "gemini")
                        else ("ai-manual-prefer" if group == "AI-MANUAL" else "")
                    )
                )
                raw_pref = cfg_data.get(pref_key) if pref_key else None
                if isinstance(raw_pref, list):
                    prefer_list = [str(item).strip() for item in raw_pref if item is not None and str(item).strip()]
        except Exception:
            prefer_list = []

        results: dict[str, dict] = {n: {"delays": [], "failures": 0} for n in candidates}
        active = set(candidates)

        progress = ProgressLine(enabled=show_progress)
        if show_progress:
            progress.commit(f"探测 | {group} | {len(candidates)} 节点 | {probe_rounds} 轮")

        for rnd in range(probe_rounds):
            round_candidates = [c for c in candidates if c in active]
            if show_progress:
                if progress.live:
                    progress.update(f"轮 {rnd + 1}/{probe_rounds} | {len(round_candidates)} 节点…")
                else:
                    progress.commit(f"轮 {rnd + 1}/{probe_rounds} | {len(round_candidates)} 节点...")
            for index, name in enumerate(round_candidates, start=1):
                try:
                    payload = self.api.delay_test(name, probe_url, timeout, request_timeout=req_timeout)
                    raw_delay = payload["delay"]
                    if isinstance(raw_delay, bool):
                        delay = None
                    else:
                        parsed_delay = int(raw_delay)
                        delay = parsed_delay if parsed_delay > 0 else None
                except (APIUnavailableError, KeyError, TypeError, ValueError):
                    delay = None
                if delay is None:
                    results[name]["failures"] += 1
                else:
                    results[name]["delays"].append(delay)
                if show_progress:
                    outcome = f"{delay}ms" if delay is not None else "超时"
                    progress.update(
                        f"轮 {rnd + 1}/{probe_rounds} | 节点 {index}/{len(round_candidates)}"
                        f" · {normalize_name(name)} {outcome}"
                    )

            if rnd < probe_rounds - 1 and len(active) > 1:
                before = len(active)
                active = active_candidates_after_round(
                    {n: results[n] for n in active},
                    current,
                    penalties,
                    prefer_non_iepl=(
                        group in ("AI-GEMINI", "AI-MANUAL", "AI-CLAUDE")
                        or profile in ("gemini", "codex", "claude")
                    ),
                    penalize_gemini_geo_blocked=(group == "AI-GEMINI" or profile == "gemini"),
                    penalize_claude_blocked=(group == "AI-CLAUDE" or profile == "claude"),
                    prefer=prefer_list,
                )
                if show_progress:
                    progress.commit(f"筛选 | 保留 {len(active)} | 淘汰 {before - len(active)}")

        if show_progress:
            progress.commit("完成")

        prefer_non_iepl = (
            group in ("AI-GEMINI", "AI-MANUAL", "AI-CLAUDE")
            or profile in ("gemini", "codex", "claude")
        )
        penalize_gemini_geo = group == "AI-GEMINI" or profile == "gemini"
        penalize_claude_geo = group == "AI-CLAUDE" or profile == "claude"
        summaries = tuple(
            ProbeSummary(
                name=n,
                delays=tuple(d["delays"]),
                failures=d["failures"],
                history_penalty_ms=penalties.get(n, 0),
            )
            for n, d in results.items()
        )
        successful = [s for s in summaries if s.success_count > 0]
        best = (
            min(
                successful,
                key=lambda s: probe_rank_key(
                    s,
                    prefer_non_iepl=prefer_non_iepl,
                    penalize_gemini_geo_blocked=penalize_gemini_geo,
                    penalize_claude_blocked=penalize_claude_geo,
                    prefer=prefer_list,
                ),
            )
            if successful
            else None
        )
        verdict = stability_verdict(best, probe_rounds, strategy)
        current_summary = next((s for s in summaries if s.name == current), None)
        current_verdict = stability_verdict(current_summary, probe_rounds, strategy)
        preview = _preview_reason(
            best,
            verdict,
            current,
            current_verdict,
            current_summary,
            strategy,
            prefer_non_iepl=prefer_non_iepl,
            penalize_gemini_geo_blocked=penalize_gemini_geo,
            penalize_claude_blocked=penalize_claude_geo,
        )

        switched = False
        skip_reason = ""
        if switch:
            skip_reason = preview
            if not skip_reason:
                if best is None:
                    raise RuntimeError("错误: 没有可切换的成功节点")
                path = switch_paths.get(best.name)
                if path is None:
                    raise RuntimeError(f"错误: 未找到推荐节点的切换路径: {best.name}")
                for grp, target in reversed(path):
                    self.api.switch_group(grp, target)
                try:
                    from .query import QueryService

                    query = QueryService(self.paths)
                    query.api = self.api
                    for grp, _target in reversed(path):
                        was_geo_blocked = (
                            (grp == "AI-GEMINI" and is_gemini_geo_blocked(current))
                            or (grp == "AI-CLAUDE" and is_claude_blocked(current))
                        )
                        if grp not in ("AI-GEMINI", "AI-CLAUDE") or is_iepl_node(current) or was_geo_blocked:
                            query._drop_stale_ai_connections(grp, keep_leaf=best.name)
                except Exception:
                    pass
                switched = True

        if record_history or switch:
            try:
                record_probe_history(
                    history_path,
                    profile=profile,
                    strategy_name=strat_name,
                    group=group,
                    url=probe_url,
                    rounds=probe_rounds,
                    timeout_ms=timeout,
                    current=current,
                    current_stable=current_verdict.stable,
                    current_reason=current_verdict.reason,
                    best=best.name if best else None,
                    stable=verdict.stable,
                    reason=verdict.reason,
                    switch_requested=switch,
                    switched=switched,
                    skip_reason=skip_reason,
                    nodes=[_summary_payload(s, probe_rounds, strategy) for s in summaries],
                )
            except OSError:
                pass

        return ProbeReport(
            group=group, profile=profile, strategy_name=strat_name, strategy=strategy,
            rounds=probe_rounds, url=probe_url, current=current,
            current_verdict=current_verdict, best=best, verdict=verdict,
            summaries=summaries, switch_requested=switch, switched=switched,
            skip_reason=skip_reason, preview_reason=preview,
        )
