from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

import yaml

from .. import __version__
from ..backend.api import APIBackend, APIRequestError, APIUnavailableError
from ..backend.models import GroupCheckReport
from ..backend.process import ProcessBackend
from ..backend.runtime import TEST_URL, RuntimeBackend
from ..config import AppPaths, advisory_file_lock, atomic_write_text, config_file, read_config, runtime_file
from ..redaction import redact_text
from ..security import is_private_or_loopback_host
from ..snapshots import list_snapshots, restore_snapshot, snapshot_file
from .diagnostics import DiagnosticsService
from .nodelist import (
    REGION_LABELS,
    SUBSCRIPTION_REGION_ORDER,
    is_panel_info_node,
    match_region,
    parse_subscription_payload,
)
from .query import QueryService
from .subscription_info import MAIN_SUBSCRIPTION_KEY, record_subscription_info

SUBSCRIPTION_MAX_BYTES = 4 * 1024 * 1024
SUBSCRIPTION_TIMEOUT = 20
# 直连回退的重试次数与间隔：到订阅站的直连 TLS 握手可能被间歇重置
# （实测同一 URL 连续请求会出现 200/EOF 交替），重试可把成功率拉回来
SUBSCRIPTION_DIRECT_ATTEMPTS = 3
SUBSCRIPTION_RETRY_INTERVAL = 2.0
API_READY_TIMEOUT = 5.0
API_READY_INTERVAL = 0.2

# 安全相关键：订阅内容一律剔除，防止恶意/被劫持订阅注入
# （例如 program-path 会让下次 cproxy start 执行攻击者指定的二进制，
# notify-webhook / ai-*-url / listeners 等会造成凭证外泄或监听劫持）
SUBSCRIPTION_STRIP_KEYS = {
    "program-path",
    "api-timeout",
    "external-controller",
    "external-controller-tls",
    "external-controller-unix",
    "external-controller-pipe",
    "external-controller-cors",
    "external-ui",
    "external-ui-name",
    "external-ui-url",
    "external-doh-server",
    "hosts",
    "tun",
    "socks-port",
    "http-port",
    "redir-port",
    "tproxy-port",
    "interface-name",
    "routing-mark",
    "ebpf",
    "sniffer",
    "experimental",
    "tls",
    "secret",
    "secret-file",
    "secret-systemd-credential",
    "secret-keyring-service",
    "secret-keyring-username",
    "audit-journald",
    "allow-lan",
    "bind-address",
    "authentication",
    "tunnels",
    "listeners",
    "geox-url",
    "notify-webhook",
    "notify-desktop",
    "subscriptions",
    "verge-mode",
    "verge-dir",
    "connectivity-test-urls",
    "ip-check-urls",
    "ai-chatgpt-url",
    "ai-openai-api-url",
    "ai-gemini-api-url",
    "ai-gemini-web-url",
    "ai-claude-api-url",
    "ai-cloudcode-url",
    "ai-google-geo-url",
    "ai-gemini-prefer",
    "ai-manual-prefer",
    "ai-claude-prefer",
}

# 本地优先键：本地配置已存在时保留本地值；本地缺失时接受订阅提供的值
LOCAL_PREFERRED_KEYS = {
    "dns",
    "mixed-port",
    "port",
    "mode",
    "log-level",
    "output-color",
    "output-icons",
    "test-url",
    "test-timeout",
    "connectivity-timeout",
    "ai-probe-timeout",
    "max-ai-multiplier",
    "refresh-groups",
    "profile",
}


@dataclass
class GroupSwitchResult:
    group: str
    current: str | None
    action: str
    target: str | None = None
    detail: str = ""


@dataclass
class RefreshReport:
    subscription: str
    subscription_detail: str = ""
    extra_subscriptions: list[ExtraSubscriptionResult] = field(default_factory=list)
    runtime_path: Path | None = None
    was_running: bool = False
    restarted: bool = False
    hot_reloaded: bool = False
    groups: list[GroupSwitchResult] = field(default_factory=list)


@dataclass(frozen=True)
class SubscriptionPreview:
    bytes: int
    proxy_count: int
    group_count: int
    source: str


def _dedupe_proxy_names(config: dict) -> list[tuple[str, str]]:
    """把重名的节点改成唯一名，并同步 proxy-groups 内的引用。

    机场订阅偶尔会给出同名不同 server 的节点（实测 CyberGuard 的
    「🇯🇵日本 01 | 1X | 推荐」就是两条），而 mihomo 遇到重名会以
    "duplicate name" 直接 fatal 退出——刷新因此把代理搞挂。这里对第 k(k>=2)
    次出现的名字追加 " #k" 后缀，组内引用按出现顺序一一对应改写，既不丢节点
    也不动其余配置。返回 [(原名, 新名)]，无重名时返回空列表。
    """
    proxies = config.get("proxies")
    if not isinstance(proxies, list):
        return []

    reserved = {str(proxy.get("name")) for proxy in proxies if isinstance(proxy, dict)}
    seen: dict[str, int] = {}
    renames: list[tuple[str, str]] = []
    suffix_map: dict[str, list[str]] = {}
    for proxy in proxies:
        if not isinstance(proxy, dict):
            continue
        name = proxy.get("name")
        if not isinstance(name, str) or not name:
            continue
        count = seen.get(name, 0) + 1
        seen[name] = count
        if count == 1:
            continue
        # 新名还需避开订阅里本就存在的同名节点，否则制造出新的重名
        new_name = f"{name} #{count}"
        while new_name in reserved:
            new_name += "_"
        reserved.add(new_name)
        suffix_map.setdefault(name, []).append(new_name)
        proxy["name"] = new_name
        renames.append((name, new_name))
    if not renames:
        return []

    for group in config.get("proxy-groups") or []:
        if not isinstance(group, dict):
            continue
        members = group.get("proxies")
        if not isinstance(members, list):
            continue
        counter: dict[str, int] = {}
        for index, member in enumerate(members):
            if not isinstance(member, str):
                continue
            count = counter.get(member, 0) + 1
            counter[member] = count
            if count < 2:
                continue
            renamed = suffix_map.get(member) or []
            if count - 2 < len(renamed):
                members[index] = renamed[count - 2]
    return renames


def _rebuild_groups_with_new_nodes(local_groups: list, old_node_names: list[str], new_node_names: list[str]) -> list:
    """nodelist 型订阅只提供 proxies：沿用本地分组结构，把组内旧节点成员
    整体替换为新节点名序列（在首个旧节点出现的位置展开），组引用与
    DIRECT/REJECT 等内置策略成员原位保留。组内没有旧节点时保持原样。"""
    old_set = set(old_node_names)
    rebuilt: list = []
    for group in local_groups:
        if not isinstance(group, dict) or not isinstance(group.get("proxies"), list):
            rebuilt.append(group)
            continue
        members: list = []
        inserted = False
        for member in group["proxies"]:
            if str(member) in old_set:
                if not inserted:
                    members.extend(new_node_names)
                    inserted = True
                continue
            members.append(member)
        rebuilt.append({**group, "proxies": members})
    return rebuilt


_DEDUPE_SUFFIX_RE = re.compile(r"^(.+) #\d+_*$")


def _is_dedupe_artifact(name: str, merged_names: set[str]) -> bool:
    """判断本地节点名是否为历史 `_dedupe_proxy_names` 派生的 `#2`/`#2_` 副本。

    当上游订阅本身含重名节点时，上一轮刷新落盘的 `config.yaml` 会带有 `Foo #2`；
    若在去重前对比，或历史已产生 `Foo #2_` 僵尸副本，直接把所有不在 `merged_names`
    里的节点当成“用户手写自建节点”保留下来，会让下一轮去重把后缀继续垫成 `#2_`、`#2__`。
    """
    match = _DEDUPE_SUFFIX_RE.match(name)
    return bool(match and match.group(1) in merged_names)


def _proxy_credential(proxy: dict) -> str:
    for key in ("uuid", "password", "private-key", "auth-str", "psk"):
        val = proxy.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _subscription_account_credentials(proxies: list) -> set[str]:
    """识别主订阅共享的账户凭证（uuid/password）。

    机场订阅中所有节点（及面板信息节点）共享同一账户 uuid/password；当某凭证在订阅节点中
    出现 >=2 次或出现在面板信息节点上时，本地旧配置里持同一凭证却已不在新订阅中的节点
    必为机场下架/改名的退役节点，而非用户手写的自建节点。
    """
    counts: dict[str, int] = {}
    panel_creds: set[str] = set()
    for proxy in proxies:
        if not isinstance(proxy, dict):
            continue
        cred = _proxy_credential(proxy)
        if not cred:
            continue
        counts[cred] = counts.get(cred, 0) + 1
        name = str(proxy.get("name") or "")
        if name and is_panel_info_node(name):
            panel_creds.add(cred)
    return {cred for cred, count in counts.items() if count >= 2} | panel_creds


def _primary_select_group(config: dict) -> str | None:
    """识别配置的主入口 select 组（优先取 MATCH 规则指向的 select 组）。"""
    groups = [g for g in config.get("proxy-groups") or [] if isinstance(g, dict) and isinstance(g.get("name"), str)]
    select_names = {
        str(g["name"])
        for g in groups
        if str(g.get("type") or "").lower() in {"select", "selector"}
    }
    for rule in reversed(config.get("rules") or []):
        text = str(rule).strip()
        if text.upper().startswith(("MATCH,", "FINAL,")):
            target = text.split(",", 1)[1].strip()
            if target in select_names:
                return target
    for g in groups:
        name = str(g["name"])
        if name in select_names:
            return name
    return None


def _detect_extra_sub_prefixes(existing: dict, merged_group_names: set[str], local_names: set[str]) -> set[str]:
    """识别本地附加订阅前缀（含显式 `subscriptions:` 配置与满足 `{prefix}-{region}` / `{prefix} <node>` 约定的附加机场组）。"""
    prefixes = {name for name, _, _ in _extra_subscriptions_from_config(existing)}
    for group in existing.get("proxy-groups") or []:
        if not isinstance(group, dict) or not isinstance(group.get("name"), str):
            continue
        gname = group["name"]
        if gname in merged_group_names or "-" not in gname:
            continue
        root = gname.split("-", 1)[0].strip()
        if not root:
            continue
        leaf_members = [str(m) for m in (group.get("proxies") or []) if isinstance(m, str) and str(m) in local_names]
        if leaf_members and all(m.startswith(f"{root} ") for m in leaf_members):
            prefixes.add(root)
    return prefixes


def _preserve_local_extra_proxies(merged: dict, existing: dict) -> None:
    """完整型订阅覆盖 proxies/proxy-groups 时，保留本地手工添加的附加内容：
    - 附加节点：追加进 merged["proxies"]，并在同名组（或换机场后的新主入口组）中插回，
      防止每日订阅更新或更换主力机场冲掉自建节点与多订阅机场节点。
    - 附加分组：本地存在而订阅未提供的真实附加分组（自建分组、多订阅机场分组）
      整体追加到组列表末尾，其名称同样按本地位置插回主入口组，保证主订阅
      组里挂的附加机场入口（如 "Mitce"）不随订阅更新或换机场丢失。
    面板信息节点、历史重名去重副本（`#2`/`#2_`）、持主订阅共享账户凭证但已下架的僵尸节点、
    以及换机场后旧主力机场遗留的分组均不视为自建内容，随订阅更替自动清理。"""
    local_proxies = [proxy for proxy in existing.get("proxies") or [] if isinstance(proxy, dict) and proxy.get("name")]
    merged_proxies = [proxy for proxy in merged.get("proxies") or [] if isinstance(proxy, dict) and proxy.get("name")]
    local_names = {str(proxy["name"]) for proxy in local_proxies}
    merged_names = {str(proxy["name"]) for proxy in merged_proxies}

    merged_group_names = {
        str(group.get("name"))
        for group in merged.get("proxy-groups") or []
        if isinstance(group, dict) and isinstance(group.get("name"), str)
    }
    extra_sub_prefixes = _detect_extra_sub_prefixes(existing, merged_group_names, local_names)
    local_main_proxies = [
        proxy
        for proxy in local_proxies
        if not any(str(proxy["name"]) == pfx or str(proxy["name"]).startswith(f"{pfx} ") for pfx in extra_sub_prefixes)
    ]
    merged_creds = {cred for proxy in merged_proxies if (cred := _proxy_credential(proxy))}
    local_main_creds = {cred for proxy in local_main_proxies if (cred := _proxy_credential(proxy))}
    merged_non_panel_names = {
        str(proxy["name"]) for proxy in merged_proxies if not is_panel_info_node(str(proxy["name"]))
    }
    local_main_non_panel_names = {
        str(proxy["name"]) for proxy in local_main_proxies if not is_panel_info_node(str(proxy["name"]))
    }
    same_provider = bool(
        (merged_creds & local_main_creds) or (merged_non_panel_names & local_main_non_panel_names)
    )
    if same_provider:
        # 同一主订阅常规刷新：仅以新订阅凭证判定退役节点，避免把共享同一 UUID/密码的多节点自建代理误删
        sub_credentials = _subscription_account_credentials(merged_proxies) | (
            merged_creds & _subscription_account_credentials(local_main_proxies)
        )
    else:
        sub_credentials = _subscription_account_credentials(merged_proxies) | _subscription_account_credentials(
            local_main_proxies
        )

    extra_names: set[str] = set()
    extra_proxies: list = []
    retired_main_names: set[str] = set()
    for proxy in local_proxies:
        name = str(proxy["name"])
        if name in merged_names:
            continue
        if is_panel_info_node(name) or _is_dedupe_artifact(name, merged_names):
            retired_main_names.add(name)
            continue
        is_extra_sub_node = any(name == pfx or name.startswith(f"{pfx} ") for pfx in extra_sub_prefixes)
        cred = _proxy_credential(proxy)
        if not is_extra_sub_node and cred and cred in sub_credentials:
            retired_main_names.add(name)
            continue
        extra_proxies.append(proxy)
        extra_names.add(name)

    old_primary = _primary_select_group(existing)
    new_primary = _primary_select_group(merged)

    extra_group_names: set[str] = set()
    extra_groups: list = []
    for group in existing.get("proxy-groups") or []:
        if not isinstance(group, dict) or not isinstance(group.get("name"), str):
            continue
        gname = group["name"]
        if gname in merged_group_names:
            continue
        is_extra_sub_group = any(gname == pfx or gname.startswith(f"{pfx}-") for pfx in extra_sub_prefixes)
        if not is_extra_sub_group:
            if old_primary and new_primary and old_primary != new_primary and gname == old_primary:
                continue
            members = [str(m) for m in (group.get("proxies") or []) if isinstance(m, str) and m]
            has_retired = any(m in retired_main_names for m in members)
            has_custom = any(m in extra_names for m in members)
            if has_retired and not has_custom:
                continue
        extra_groups.append(group)
        extra_group_names.add(gname)

    if not extra_proxies and not extra_groups:
        return

    if extra_proxies:
        proxies: list = merged.get("proxies") or []
        proxies.extend(extra_proxies)
        merged["proxies"] = proxies
    if extra_groups:
        groups: list = merged.get("proxy-groups") or []
        groups.extend(extra_groups)
        merged["proxy-groups"] = groups

    member_extras = extra_names | extra_group_names
    local_group_members: dict[str, list] = {}
    for group in existing.get("proxy-groups") or []:
        if isinstance(group, dict) and isinstance(group.get("name"), str):
            local_group_members[group["name"]] = group.get("proxies") or []
    if (
        old_primary
        and new_primary
        and old_primary != new_primary
        and old_primary in local_group_members
        and new_primary not in local_group_members
    ):
        local_group_members[new_primary] = local_group_members[old_primary]
        if isinstance(merged.get("subscriptions"), list):
            for sub_item in merged["subscriptions"]:
                if isinstance(sub_item, dict) and sub_item.get("attach-to") == old_primary:
                    sub_item["attach-to"] = new_primary

    for group in merged.get("proxy-groups") or []:
        if not isinstance(group, dict) or not isinstance(group.get("name"), str):
            continue
        local_members = local_group_members.get(group["name"])
        if not isinstance(local_members, list):
            continue
        group_members: list = group.get("proxies") or []
        for index, member in enumerate(local_members):
            name = str(member)
            if name in member_extras and name not in group_members:
                group_members.insert(min(index, len(group_members)), name)
        group["proxies"] = group_members


def _is_private_or_loopback_host(host: str, *, resolve_dns: bool = False) -> bool:
    return is_private_or_loopback_host(host, resolve_dns=resolve_dns)


def _is_safe_provider_path(raw_path: str, allowed_prefixes: tuple[str, ...]) -> bool:
    cleaned = str(raw_path or "").strip()
    if not cleaned or "\\" in cleaned or "\x00" in cleaned:
        return False
    if cleaned.startswith("/") or re.match(r"^[A-Za-z]:", cleaned):
        return False
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    parts = [p for p in cleaned.split("/") if p]
    if not parts or any(p in {".", ".."} for p in parts):
        return False
    normalized = "/".join(parts)
    return any(normalized.startswith(f"{pfx}/") for pfx in allowed_prefixes)


def _sanitize_subscription_providers(merged: dict, existing: dict) -> None:
    """剔除订阅中可能覆写 data_dir 敏感文件（如 tls/ 或 runtime.yaml）或触发 SSRF 的 provider。"""
    for section, allowed_prefixes in (
        ("rule-providers", ("ruleset",)),
        ("proxy-providers", ("providers", "ruleset")),
    ):
        incoming_map = merged.get(section)
        if not isinstance(incoming_map, dict):
            continue
        raw_existing = existing.get(section)
        existing_map: dict[Any, Any] = raw_existing if isinstance(raw_existing, dict) else {}
        safe_map: dict[str, Any] = {}
        for name, cfg in incoming_map.items():
            if not isinstance(cfg, dict):
                continue
            # 保留本地既有定义不被远程覆盖
            if name in existing_map:
                safe_map[name] = existing_map[name]
                continue
            raw_path = cfg.get("path")
            if raw_path is not None and str(raw_path).strip():
                if not _is_safe_provider_path(str(raw_path), allowed_prefixes):
                    continue
            ptype = str(cfg.get("type") or "").strip().lower()
            if ptype == "http":
                purl = str(cfg.get("url") or "").strip()
                parsed = urlparse(purl)
                if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
                    continue
                if is_private_or_loopback_host(parsed.hostname, resolve_dns=True):
                    continue
            safe_map[name] = cfg
        merged[section] = safe_map


class _SafeSubscriptionRedirectHandler(HTTPRedirectHandler):
    """限制订阅 HTTP 重定向仅允许 http/https，且禁止公网订阅跳转到本机/内网 SSRF 地址。"""

    def __init__(self, *, allow_local: bool) -> None:
        super().__init__()
        self._allow_local = allow_local

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlparse(newurl)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            raise ValueError(f"错误: 订阅重定向目标协议非法: {redact_text(newurl)}")
        if not self._allow_local and _is_private_or_loopback_host(parsed.hostname, resolve_dns=True):
            raise ValueError(f"错误: 拒绝订阅重定向至本机/内网地址: {redact_text(newurl)}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _direct_opener(*, allow_local_redirect: bool = False) -> Any:
    """禁用环境变量代理的 opener。

    回退直连时若 shell 里 export 了指向本机代理的 ``http_proxy``/``https_proxy``
    （默认 ``urlopen`` 会自动拾取），请求会绕回可能已死的本机代理，回退形同虚设。
    """
    return build_opener(ProxyHandler({}), _SafeSubscriptionRedirectHandler(allow_local=allow_local_redirect))


def _download_subscription(paths: AppPaths, url: str, timeout: int) -> tuple[bytes, str | None]:
    """下载订阅内容：优先显式走本机代理（订阅域名常被墙且 timer 环境无代理
    环境变量）；代理链路失败（未运行/节点全挂/TLS 被重置）时回退直连并重试
    ``SUBSCRIPTION_DIRECT_ATTEMPTS`` 次（到订阅站的直连 TLS 握手可能被间歇重置）。
    任一路径收到订阅站 HTTP 错误（4xx/5xx，含 token 失效的 401/403）时直接抛出，
    因为此时站点可达，重试无意义。两条路都失败时抛出带双侧错误的 RuntimeError。
    返回 (订阅内容, subscription-userinfo 头)；头缺失时为 None。

    注意：每次尝试都必须新建 Request——urllib 经代理发送时会原地改写
    req.host/req.selector 为代理地址（绝对 URI 形式），复用同一对象会让
    "直连回退"实际又连回代理，回退形同虚设（2026-09-25 生产事故根因）。
    """
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"错误: 不支持的订阅地址（仅支持 http/https）: {redact_text(url)}")
    host = parsed.hostname.strip("[]").lower()
    loopback = host in ("127.0.0.1", "localhost", "::1")
    allow_local_redirect = _is_private_or_loopback_host(host)
    try:
        port = int(read_config(paths).get("mixed-port") or 7890)
    except Exception:
        port = 7890
    proxy_url = f"http://127.0.0.1:{port}"

    def _make_request() -> Request:
        return Request(url, headers={"User-Agent": f"cproxy/{__version__}"})

    def _direct_attempt() -> tuple[bytes, str | None]:
        with _direct_opener(allow_local_redirect=allow_local_redirect).open(_make_request(), timeout=timeout) as response:
            return _read_subscription_response(response)

    if loopback:
        # 本机地址（本地测试/镜像）无需经代理，直接请求
        return _direct_attempt()

    try:
        opener = build_opener(
            ProxyHandler({"http": proxy_url, "https": proxy_url}),
            _SafeSubscriptionRedirectHandler(allow_local=allow_local_redirect),
        )
        with opener.open(_make_request(), timeout=timeout) as response:
            return _read_subscription_response(response)
    except HTTPError as proxied_http_exc:
        if proxied_http_exc.code in {502, 503, 504}:
            # 本机代理上游不可达时对明文 http:// 会返 502/503/504，视同代理故障回退直连
            try:
                proxied_http_exc.close()
            except Exception:
                pass
            last_exc: Exception = proxied_http_exc
        else:
            # 代理链路已连通且站点返回明确 HTTP 错误（如 token 失效 401/403），不做直连重试
            raise
    except OSError as proxied_exc:
        last_exc = proxied_exc

    for attempt in range(SUBSCRIPTION_DIRECT_ATTEMPTS):
        if attempt:
            time.sleep(SUBSCRIPTION_RETRY_INTERVAL)
        try:
            return _direct_attempt()
        except HTTPError:
            raise
        except OSError as direct_exc:
            last_exc = direct_exc
    raise RuntimeError(
        f"订阅经本机代理({proxy_url})与直连均失败"
        f"（重试 {SUBSCRIPTION_DIRECT_ATTEMPTS} 次）: {redact_text(str(last_exc))}"
    ) from last_exc


def _read_subscription_response(response: Any) -> tuple[bytes, str | None]:
    """读出订阅响应体与 ``subscription-userinfo`` 头（机场账户用量，可缺省）。"""
    body = response.read(SUBSCRIPTION_MAX_BYTES + 1)
    try:
        userinfo = response.headers.get("subscription-userinfo")
    except Exception:
        userinfo = None
    return body, userinfo


def _prune_stale_ai_state(paths: AppPaths, merged: dict) -> None:
    """订阅更新后在建议文件锁下清理 ai-*-order.json / ai-watch.json 中已不存在的旧节点名。"""
    import json

    from ..config import (
        advisory_file_lock,
        ai_claude_order_file,
        ai_gemini_order_file,
        ai_manual_order_file,
        ai_watch_state_file,
    )
    from .probe import update_ai_watch_state

    valid_names = {
        str(proxy["name"])
        for proxy in (merged.get("proxies") or [])
        if isinstance(proxy, dict) and proxy.get("name")
    }
    if not valid_names:
        return
    for order_fn in (ai_manual_order_file, ai_gemini_order_file, ai_claude_order_file):
        order_path = order_fn(paths)
        if not order_path.exists():
            continue
        try:
            with advisory_file_lock(order_path.with_name(f"{order_path.name}.lock")):
                items = json.loads(order_path.read_text(encoding="utf-8"))
                if isinstance(items, list):
                    filtered = [str(item) for item in items if item and str(item) in valid_names]
                    if filtered != items:
                        atomic_write_text(order_path, json.dumps(filtered, ensure_ascii=False), mode=0o600)
        except (OSError, ValueError, TimeoutError):
            pass

    watch_path = ai_watch_state_file(paths)
    if watch_path.exists():
        def _prune_watch(state: dict[str, Any]) -> bool:
            changed = False
            for gs in state.values():
                if not isinstance(gs, dict):
                    continue
                if gs.get("last_active") and str(gs["last_active"]) not in valid_names:
                    gs["last_active"] = None
                    changed = True
                if gs.get("fail_node") and str(gs["fail_node"]) not in valid_names:
                    gs["fail_node"] = None
                    gs["fail_count"] = 0
                    changed = True
                cooldown = gs.get("cooldown")
                if isinstance(cooldown, dict):
                    stale_keys = [k for k in cooldown if str(k) not in valid_names]
                    for k in stale_keys:
                        cooldown.pop(k, None)
                        changed = True
            return changed

        try:
            update_ai_watch_state(paths, _prune_watch)
        except (OSError, ValueError, TimeoutError):
            pass


def update_source_from_subscription(paths: AppPaths, url: str, timeout: int = SUBSCRIPTION_TIMEOUT) -> Path:
    """下载订阅并合并进原始配置；订阅内容覆盖节点/规则，本地环境键保留。"""
    raw, userinfo = _download_subscription(paths, url, timeout)
    # 用量头独立于订阅体有效性：即使后续大小检查/合并失败，新用量也值得记录
    record_subscription_info(paths, MAIN_SUBSCRIPTION_KEY, userinfo)
    if len(raw) > SUBSCRIPTION_MAX_BYTES:
        raise RuntimeError("错误: 订阅内容超过大小限制")

    try:
        data = parse_subscription_payload(raw)
    except ValueError as exc:
        hint = ""
        if "flag=meta" not in url:
            hint = "；如果订阅提供商支持 Clash 格式，尝试在 URL 末尾追加 &flag=meta"
        raise RuntimeError(f"{exc}{hint}") from exc
    if not isinstance(data, dict) or not data.get("proxies"):
        raise RuntimeError("错误: 订阅未返回任何节点")
    record_subscription_info(paths, MAIN_SUBSCRIPTION_KEY, userinfo, data.get("proxies"))

    cfg_path = config_file(paths)
    with advisory_file_lock(cfg_path.with_name(f"{cfg_path.name}.lock"), timeout=15.0):
        existing = read_config(paths)
        if isinstance(data.get("proxy-groups"), list):
            # 完整配置订阅：订阅数据先剔除安全相关键；本地已存在的值（含安全键与
            # 本地优先键）一律保留。区别仅在于本地缺失时：安全键保持缺失，本地优先键接受订阅值。
            merged = {key: value for key, value in data.items() if key not in SUBSCRIPTION_STRIP_KEYS}
            for key in SUBSCRIPTION_STRIP_KEYS | LOCAL_PREFERRED_KEYS:
                if key in existing:
                    merged[key] = existing[key]
            _sanitize_subscription_providers(merged, existing)
            # 先对新订阅自身去重（生成 `#2`），再比对本地附加节点，避免上一轮落盘的 `#2`
            # 被误判成用户自建节点保留下来，进而滚雪球产生 `#2_`、`#2__`
            _dedupe_proxy_names(merged)
            _preserve_local_extra_proxies(merged, existing)
        else:
            # nodelist 型订阅只提供 proxies：以本地配置为基础，仅替换主订阅旧节点并沿用
            # 本地分组模板重建成员，保留附加订阅节点/自建节点与 dns/mode/rules 等其余本地键，
            # 避免 config.yaml 丢失 proxy-groups/rules/dns 导致 render/校验失败。
            local_proxies = [
                proxy for proxy in existing.get("proxies") or [] if isinstance(proxy, dict) and proxy.get("name")
            ]
            local_names = {str(proxy["name"]) for proxy in local_proxies}
            extra_sub_prefixes = _detect_extra_sub_prefixes(existing, set(), local_names)
            local_main_proxies = [
                proxy
                for proxy in local_proxies
                if not any(str(proxy["name"]) == pfx or str(proxy["name"]).startswith(f"{pfx} ") for pfx in extra_sub_prefixes)
            ]
            new_proxies = [
                proxy for proxy in data.get("proxies") or [] if isinstance(proxy, dict) and proxy.get("name")
            ]
            new_node_names = [str(proxy["name"]) for proxy in new_proxies]
            if not new_node_names:
                # 订阅未返回任何节点：直接落盘会把 url-test/fallback 组重建成
                # 空成员（非法配置），宁可失败交给上层回滚，也不产出坏 config。
                raise ValueError("nodelist 订阅未返回任何节点，已跳过合并")
            new_creds = {cred for proxy in new_proxies if (cred := _proxy_credential(proxy))}
            local_main_creds = {cred for proxy in local_main_proxies if (cred := _proxy_credential(proxy))}
            new_non_panel_names = {
                str(proxy["name"]) for proxy in new_proxies if not is_panel_info_node(str(proxy["name"]))
            }
            local_main_non_panel_names = {
                str(proxy["name"]) for proxy in local_main_proxies if not is_panel_info_node(str(proxy["name"]))
            }
            same_provider = bool(
                (new_creds & local_main_creds) or (new_non_panel_names & local_main_non_panel_names)
            )
            if same_provider:
                local_sub_creds = _subscription_account_credentials(new_proxies) | (
                    new_creds & _subscription_account_credentials(local_main_proxies)
                )
            else:
                local_sub_creds = _subscription_account_credentials(new_proxies) | _subscription_account_credentials(
                    local_main_proxies
                )
            new_name_set = set(new_node_names)
            old_node_names: list[str] = []
            preserved_local_proxies: list[dict] = []
            for proxy in local_proxies:
                pname = str(proxy["name"])
                if pname in new_name_set:
                    old_node_names.append(pname)
                    continue
                if is_panel_info_node(pname) or _is_dedupe_artifact(pname, new_name_set):
                    old_node_names.append(pname)
                    continue
                is_extra_sub = any(pname == pfx or pname.startswith(f"{pfx} ") for pfx in extra_sub_prefixes)
                if is_extra_sub:
                    preserved_local_proxies.append(proxy)
                    continue
                cred = _proxy_credential(proxy)
                if local_sub_creds and (not cred or cred not in local_sub_creds):
                    preserved_local_proxies.append(proxy)
                    continue
                old_node_names.append(pname)
            merged = dict(existing)
            merged["proxies"] = list(new_proxies) + preserved_local_proxies
            existing_groups = existing.get("proxy-groups") or []
            if existing_groups:
                merged["proxy-groups"] = _rebuild_groups_with_new_nodes(
                    existing_groups, old_node_names, new_node_names
                )
            else:
                merged["proxy-groups"] = [
                    {"name": "Proxy", "type": "select", "proxies": ["Auto", *new_node_names, "DIRECT"]},
                    {"name": "Auto", "type": "url-test", "proxies": list(new_node_names), "url": TEST_URL, "interval": 300},
                ]
                if not merged.get("rules"):
                    merged["rules"] = ["GEOIP,CN,DIRECT,no-resolve", "MATCH,Proxy"]
        merged["subscription-url"] = url
        # 订阅可能自带重名节点；不处理会生成 mihomo 拒绝加载的配置
        _dedupe_proxy_names(merged)

        snapshot_file(paths, cfg_path, "config")
        atomic_write_text(
            cfg_path,
            yaml.safe_dump(merged, allow_unicode=True, sort_keys=False),
            mode=0o600,
        )
    _prune_stale_ai_state(paths, merged)
    return cfg_path


def preview_subscription(paths: AppPaths, url: str, timeout: int = SUBSCRIPTION_TIMEOUT) -> SubscriptionPreview:
    """只下载并解析订阅，不写配置、用量或快照。"""
    raw, _userinfo = _download_subscription(paths, url, timeout)
    if len(raw) > SUBSCRIPTION_MAX_BYTES:
        raise RuntimeError("错误: 订阅内容超过大小限制")
    data = parse_subscription_payload(raw)
    proxies = [item for item in data.get("proxies") or [] if isinstance(item, dict) and item.get("name")]
    if not proxies:
        raise RuntimeError("错误: 订阅未返回任何节点")
    groups = [item for item in data.get("proxy-groups") or [] if isinstance(item, dict)]
    return SubscriptionPreview(
        bytes=len(raw),
        proxy_count=len(proxies),
        group_count=len(groups),
        source="yaml" if groups else "nodelist",
    )


def _config_groups(value: object) -> list[str]:
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, list):
        return [str(item) for item in value]
    return []


@dataclass
class ExtraSubscriptionResult:
    name: str
    status: str
    detail: str = ""


def _extra_subscriptions_from_config(config: dict) -> list[tuple[str, str, str]]:
    """读取 subscriptions 列表，返回 (名称, URL, 挂载分组) 列表。"""
    subs = config.get("subscriptions")
    if not isinstance(subs, list):
        return []
    entries: list[tuple[str, str, str]] = []
    for item in subs:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        url = str(item.get("url") or "").strip()
        attach_to = str(item.get("attach-to") or "").strip()
        if name and url:
            entries.append((name, url, attach_to))
    return entries


def upsert_extra_subscription(paths: AppPaths, name: str, url: str, attach_to: str = "") -> Path:
    """新增或更新附加订阅定义；写入前校验挂载分组并保留配置快照。"""
    name = name.strip()
    url = url.strip()
    attach_to = attach_to.strip()
    if not name:
        raise ValueError("附加订阅分组名不能为空")
    if not url:
        raise ValueError("订阅 URL 不能为空")
    parsed_url = urlparse(url)
    if parsed_url.scheme.lower() not in {"http", "https"} or not parsed_url.hostname:
        raise ValueError("订阅 URL 必须是有效的 http/https 地址")

    path = config_file(paths)
    with advisory_file_lock(path.with_name(f"{path.name}.lock"), timeout=15.0):
        config = read_config(paths)
        group_names = {
            str(group.get("name"))
            for group in config.get("proxy-groups") or []
            if isinstance(group, dict) and group.get("name")
        }
        if attach_to and attach_to not in group_names:
            raise ValueError(f"挂载目标分组不存在: {attach_to}")

        subscriptions = [item for item in config.get("subscriptions") or [] if isinstance(item, dict)]
        existing_subscription_names = {
            str(item.get("name") or "").strip()
            for item in subscriptions
            if str(item.get("name") or "").strip()
        }
        if name in group_names and name not in existing_subscription_names:
            raise ValueError(f"附加订阅名与现有分组冲突: {name}")
        if attach_to == name:
            raise ValueError("附加订阅不能挂载到自身")
        entry = {"name": name, "url": url}
        if attach_to:
            entry["attach-to"] = attach_to
        replaced = False
        updated: list[dict] = []
        for item in subscriptions:
            if str(item.get("name") or "").strip() == name:
                if not replaced:
                    updated.append(entry)
                    replaced = True
                continue
            updated.append(item)
        if not replaced:
            updated.append(entry)
        config["subscriptions"] = updated

        snapshot_file(paths, path, "config")
        atomic_write_text(
            path,
            yaml.safe_dump(config, allow_unicode=True, sort_keys=False),
            mode=0o600,
        )
    return path


def _subscription_region_groups(sub_name: str, proxies: list) -> list:
    """为一家附加订阅生成分组：每个地区一个 url-test 组，外加一个以订阅名
    命名的 select 入口组。订阅名保留 `{name}` / `{name}-*` 分组命名空间。"""
    buckets: dict[str, list[str]] = {}
    for proxy in proxies:
        if isinstance(proxy, dict) and proxy.get("name"):
            buckets.setdefault(match_region(str(proxy["name"])), []).append(str(proxy["name"]))
    groups: list = []
    entry_members: list[str] = []
    for region in SUBSCRIPTION_REGION_ORDER:
        members = buckets.get(region)
        if not members:
            continue
        label = REGION_LABELS.get(region, region)
        entry_members.append(f"{sub_name}-{label}")
        groups.append(
            {
                "name": f"{sub_name}-{label}",
                "type": "url-test",
                "proxies": members,
                "url": TEST_URL,
                "interval": 300,
            }
        )
    if entry_members:
        groups.append({"name": sub_name, "type": "select", "proxies": entry_members})
    return groups


def apply_extra_subscriptions(
    paths: AppPaths,
    on_item: Callable[[str, int, int], None] | None = None,
) -> list[ExtraSubscriptionResult]:
    """更新 subscriptions 列表中的附加机场订阅：下载并解析（Clash YAML 或
    base64 分享链接 nodelist 均可），节点按 `{订阅名} ` 前缀重命名后并入
    config，并重建该订阅的地区分组。先全部下载成功再落盘，单项下载失败时
    保留该订阅原有节点与分组，不阻断其它订阅。

    on_item 若提供，在每份订阅开始下载前回调 (名称, 序号, 总数)——供 CLI
    进度反馈，不影响任何返回内容。"""
    config = read_config(paths)
    subs = _extra_subscriptions_from_config(config)
    if not subs:
        return []

    results: list[ExtraSubscriptionResult] = []
    downloaded: list[tuple[str, list, str]] = []
    for index, (name, url, attach_to) in enumerate(subs, start=1):
        if on_item is not None:
            on_item(name, index, len(subs))
        try:
            raw, userinfo = _download_subscription(paths, url, SUBSCRIPTION_TIMEOUT)
            record_subscription_info(paths, name, userinfo)
            if len(raw) > SUBSCRIPTION_MAX_BYTES:
                raise RuntimeError("错误: 订阅内容超过大小限制")
            data = parse_subscription_payload(raw)
            record_subscription_info(paths, name, userinfo, data.get("proxies"))
            valid_proxies = [
                proxy
                for proxy in data.get("proxies") or []
                if isinstance(proxy, dict) and proxy.get("name") and not is_panel_info_node(str(proxy["name"]))
            ]
            if not valid_proxies:
                raise ValueError("错误: 订阅未返回任何节点")
            downloaded.append((name, valid_proxies, attach_to))
            results.append(ExtraSubscriptionResult(name, "已更新", f"{len(valid_proxies)} 个节点"))
        except Exception as exc:
            results.append(ExtraSubscriptionResult(name, "失败", redact_text(str(exc))))
    if not downloaded:
        return results

    path = config_file(paths)
    with advisory_file_lock(path.with_name(f"{path.name}.lock"), timeout=15.0):
        config = read_config(paths)
        sub_names = {name for name, _, _ in downloaded}
        proxies: list = [
            proxy
            for proxy in config.get("proxies") or []
            if not (
                isinstance(proxy, dict)
                and isinstance(proxy.get("name"), str)
                and any(proxy["name"] == n or proxy["name"].startswith(f"{n} ") for n in sub_names)
            )
        ]
        groups: list = [
            group
            for group in config.get("proxy-groups") or []
            if not (
                isinstance(group, dict)
                and isinstance(group.get("name"), str)
                and any(group["name"] == n or group["name"].startswith(f"{n}-") for n in sub_names)
            )
        ]
        managed_attachments = {name: attach_to for name, _, attach_to in downloaded if attach_to}
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("proxies"), list):
                continue
            group["proxies"] = [
                member
                for member in group["proxies"]
                if str(member) not in managed_attachments
            ]

        for name, sub_proxies, attach_to in downloaded:
            prefixed: list = []
            for proxy in sub_proxies:
                renamed = dict(proxy)
                renamed["name"] = f"{name} {str(proxy['name'])}"
                prefixed.append(renamed)
            proxies.extend(prefixed)
            groups.extend(_subscription_region_groups(name, prefixed))
            if attach_to:
                parent = next(
                    (group for group in groups if isinstance(group, dict) and str(group.get("name")) == attach_to),
                    None,
                )
                if parent is not None:
                    members = parent.setdefault("proxies", [])
                    if name not in members:
                        members.append(name)
        config["proxies"] = proxies
        config["proxy-groups"] = groups
        # 附加订阅同样可能引入重名节点（见 _dedupe_proxy_names）
        _dedupe_proxy_names(config)

        snapshot_file(paths, path, "config")
        atomic_write_text(
            path,
            yaml.safe_dump(config, allow_unicode=True, sort_keys=False),
            mode=0o600,
        )
    return results


class RefreshService:
    def __init__(self, paths: AppPaths):
        self.paths = paths
        self.process = ProcessBackend(paths)
        self.query = QueryService(paths)
        self.diagnostics = DiagnosticsService(paths)
        # 测试可注入假的 API 工厂以隔离热重载行为
        self._api_factory = APIBackend

    def refresh(
        self,
        subscription_url: str | None = None,
        groups: list[str] | None = None,
        on_stage: Callable[[str], None] | None = None,
    ) -> RefreshReport:
        # on_stage 供 CLI/TUI 做阶段化进度反馈（Spinner.update 之类）；纯回调，
        # 不改变任何流程与返回内容
        def stage(text: str) -> None:
            if on_stage is not None:
                on_stage(text)

        config = read_config(self.paths)
        url = (subscription_url or str(config.get("subscription-url") or "")).strip()
        if groups:
            target_groups = list(groups)
        else:
            target_groups = _config_groups(config.get("refresh-groups"))

        report = RefreshReport(subscription="跳过", subscription_detail="未配置订阅地址")
        # 订阅域名通常需经代理访问：代理未运行且存在旧 runtime 时先拉起，
        # 避免"代理挂了 → 拉不到订阅 → 无法自愈"的 bootstrap 死锁
        if url and not self.process.is_running() and runtime_file(self.paths).exists():
            try:
                stage("正在启动本地代理（沿用旧配置）…")
                self.process.start()
                # 等待 mihomo 就绪（监听 mixed-port/controller）再拉订阅，
                # 避免启动竞态导致订阅下载 Connection refused
                try:
                    stage("正在等待 Mihomo API 就绪…")
                    self._wait_for_api()
                except Exception:
                    pass  # 等不到 API 时维持原行为（订阅走直连回退）
            except Exception:
                pass  # 旧 runtime 也起不来时维持原行为（订阅走直连回退）
        # 附加机场订阅（subscriptions 列表）先于主订阅应用：先落地各机场
        # 分组，主订阅合并时才能把这些分组与其入口引用（如 CyberGuard 组里
        # 挂的 "Mitce"）作为本地附加内容保留；单项失败保留旧节点不阻断
        report.extra_subscriptions = apply_extra_subscriptions(
            self.paths,
            on_item=lambda name, index, total: stage(f"正在下载附加订阅 {name} ({index}/{total})…"),
        )

        if url:
            try:
                stage("正在更新主订阅…")
                update_source_from_subscription(self.paths, url)
                report.subscription = "已更新"
                report.subscription_detail = redact_text(url)
            except Exception as exc:
                # 订阅失败不阻断后续 render/探测，避免定时任务因订阅站波动整体失效
                report.subscription = "失败"
                report.subscription_detail = redact_text(str(exc))

        stage("正在渲染运行配置…")
        report.runtime_path = RuntimeBackend(self.paths).render_runtime()

        report.was_running = self.process.is_running()
        if report.was_running:
            self._apply_runtime(report, stage)

        config_applied = report.restarted or report.hot_reloaded
        if target_groups and config_applied:
            stage("正在等待 Mihomo API 就绪…")
            self._wait_for_api()
        for index, name in enumerate(target_groups, start=1):
            if config_applied:
                stage(f"正在探测分组 {name} ({index}/{len(target_groups)})…")
                report.groups.append(self._probe_and_switch(name))
            else:
                report.groups.append(GroupSwitchResult(group=name, current=None, action="跳过", detail="代理未运行"))
        return report

    def _apply_runtime(
        self,
        report: RefreshReport,
        stage: Callable[[str], None] | None = None,
    ) -> None:
        """热重载运行配置；遇到 4xx 配置拒绝时原地回滚而不杀死健康进程，遇到传输异常时回退重启并验证回滚。"""
        def _notify(text: str) -> None:
            if stage is not None:
                stage(text)

        try:
            _notify("正在热重载代理配置…")
            self._api_factory(self.paths).reload_config(str(report.runtime_path))
            report.hot_reloaded = True
        except APIRequestError as exc:
            if 400 <= exc.status < 500 and exc.status not in {401, 403}:
                # Mihomo 运行正常且明确拒绝了新配置（4xx 非鉴权错误）：直接回滚磁盘上的 runtime.yaml
                # 以及本次 refresh 改动过的 config.yaml，绝不重启杀死正在服务的健康内核。
                _notify("新配置被 Mihomo 拒绝，正在回滚上一版运行配置…")
                rolled_back = self._rollback_runtime()
                if report.subscription == "已更新" or any(
                    item.status == "已更新" for item in report.extra_subscriptions
                ):
                    self._rollback_config()
                if rolled_back is None:
                    raise RuntimeError(
                        f"错误: 新配置被 Mihomo 拒绝 (HTTP {exc.status})，且没有可回滚的运行配置: {exc}"
                    ) from exc
                report.runtime_path = rolled_back
                raise RuntimeError(
                    f"错误: 新配置被 Mihomo 拒绝 (HTTP {exc.status})，已回滚到上一版运行配置（保留运行中代理）: {exc}"
                ) from exc
            self._restart_and_verify(report, _notify)
        except Exception:
            self._restart_and_verify(report, _notify)

        if report.hot_reloaded:
            # 热重载不经过 start()，须手动同步“已加载”指纹；否则 status/doctor
            # 会一直误报“配置时效: 失败”（内核其实已加载新配置）
            self.process.mark_runtime_applied(report.runtime_path)

    def _restart_and_verify(
        self,
        report: RefreshReport,
        notify: Callable[[str], None],
    ) -> None:
        notify("热重载不可用，正在重启代理…")
        self.process.restart()
        report.restarted = True

        # 重启后确认内核真的起来了，失败则回滚上一版 runtime 并重启：
        # 宁可退回旧配置，也不留下挂掉的代理。
        try:
            self._wait_for_api()
        except Exception as exc:
            notify("新配置未能加载，正在回滚上一版运行配置…")
            rolled_back = self._rollback_runtime()
            if rolled_back is None:
                raise RuntimeError(f"错误: 新配置加载失败，且没有可回滚的运行配置: {exc}") from exc
            report.runtime_path = rolled_back
            self.process.restart()
            try:
                self._wait_for_api()
            except Exception as retry_exc:
                raise RuntimeError(
                    f"错误: 新配置加载失败，回滚后代理仍未就绪: {retry_exc}"
                ) from retry_exc
            raise RuntimeError(
                f"错误: 新配置加载失败，已回滚到上一版运行配置并重启代理: {exc}"
            ) from exc

    def refresh_extra_subscription(self, name: str, url: str, attach_to: str = "") -> RefreshReport:
        """保存并刷新一项附加订阅，不隐式刷新主订阅。"""
        upsert_extra_subscription(self.paths, name, url, attach_to)
        report = RefreshReport(subscription="跳过", subscription_detail="仅刷新附加订阅")
        report.extra_subscriptions = apply_extra_subscriptions(self.paths)
        selected = next((item for item in report.extra_subscriptions if item.name == name), None)
        if selected is None or selected.status == "失败":
            detail = selected.detail if selected is not None else "未找到订阅刷新结果"
            raise RuntimeError(f"附加订阅刷新失败: {detail}")

        report.runtime_path = RuntimeBackend(self.paths).render_runtime()
        report.was_running = self.process.is_running()
        if report.was_running:
            self._apply_runtime(report)
        return report

    def _rollback_runtime(self) -> Path | None:
        """把 runtime.yaml 回滚到最近一份快照，返回目标路径。

        render 覆盖 runtime.yaml 前会自动快照上一版（见 RuntimeBackend.render_runtime），
        所以最新快照即"最近一次加载成功过的配置"。没有任何快照时返回 None。
        """
        snapshots = list_snapshots(self.paths, "runtime")
        if not snapshots:
            return None
        return restore_snapshot(self.paths, snapshots[0])

    def _rollback_config(self) -> Path | None:
        """把 config.yaml 回滚到最近一份快照，防止下次定时 render 把已回滚的坏订阅重新渲染。"""
        snapshots = list_snapshots(self.paths, "config")
        if not snapshots:
            return None
        try:
            return restore_snapshot(self.paths, snapshots[0])
        except Exception:
            return None

    def _wait_for_api(self) -> None:
        deadline = time.monotonic() + API_READY_TIMEOUT
        while True:
            try:
                self.query.api.get_groups()
                return
            except APIUnavailableError as exc:
                if time.monotonic() >= deadline:
                    raise RuntimeError("错误: 代理重启后 Mihomo API 在预期时间内未就绪") from exc
                time.sleep(API_READY_INTERVAL)

    def _probe_and_switch(self, group_name: str) -> GroupSwitchResult:
        try:
            group = self.query.get_group(group_name, require_api=True)
        except SystemExit as exc:
            # QueryService 对未知组抛 SystemExit；逐组容错，不中断后续组的探测
            return GroupSwitchResult(group=group_name, current=None, action="失败", detail=str(exc))
        group_type = str(group.type or "").lower()
        if group_type not in {"select", "selector"}:
            return GroupSwitchResult(
                group=group_name,
                current=group.current,
                action="保持不变",
                detail=f"{group.type} 类型自动选路",
            )

        check: GroupCheckReport = self.diagnostics.test_group(group_name)
        ok_items = [item for item in check.results if item.ok and item.delay is not None]
        if not ok_items:
            return GroupSwitchResult(group=group_name, current=group.current, action="保持不变", detail="无可用节点")

        current_check = next((item for item in check.results if item.name == group.current), None)
        if current_check is not None and current_check.ok:
            return GroupSwitchResult(
                group=group_name,
                current=group.current,
                action="保持不变",
                detail=f"{current_check.delay}ms",
            )

        best = min(ok_items, key=lambda item: item.delay or 0)
        self.query.switch_group(group_name, best.name)
        return GroupSwitchResult(
            group=group_name,
            current=group.current,
            action="已切换",
            target=best.name,
            detail=f"{best.delay}ms",
        )
