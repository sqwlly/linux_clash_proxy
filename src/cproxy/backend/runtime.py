from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path
from typing import Any

import yaml

from ..ai_registry import (
    AI_AUTO_GROUP as AI_AUTO_GROUP,
)
from ..ai_registry import (
    AI_CLAUDE_GROUP as AI_CLAUDE_GROUP,
)
from ..ai_registry import (
    AI_CLAUDE_KEEPALIVE_GROUP as AI_CLAUDE_KEEPALIVE_GROUP,
)
from ..ai_registry import (
    AI_GEMINI_GROUP as AI_GEMINI_GROUP,
)
from ..ai_registry import (
    AI_GEMINI_KEEPALIVE_GROUP as AI_GEMINI_KEEPALIVE_GROUP,
)
from ..ai_registry import (
    AI_MANUAL_GROUP as AI_MANUAL_GROUP,
)
from ..ai_registry import (
    AI_MANUAL_KEEPALIVE_GROUP as AI_MANUAL_KEEPALIVE_GROUP,
)
from ..ai_registry import (
    AI_SG_GROUP as AI_SG_GROUP,
)
from ..ai_registry import (
    AI_US_GROUP as AI_US_GROUP,
)
from ..config import (
    AppPaths,
    _YamlLoader,
    ai_claude_order_file,
    ai_gemini_order_file,
    ai_manual_order_file,
    atomic_write_bytes,
    atomic_write_text,
    config_file,
    runtime_file,
)
from ..services.nodelist import (
    SUBSCRIPTION_REGION_ORDER,
    SWITCH_REGION_LABELS,
    apply_prefer_order,
    is_panel_info_node,
    match_region,
    normalize_prefer_region_code,
)
from ..snapshots import snapshot_file
from .api import APIBackend
from .models import ProxyGroup

AI_REGION_JP = "🇯🇵 Japan"
AI_REGION_US = "🇺🇸 United States"
AI_REGION_SG = "🇸🇬 Singapore"
TEST_URL = "https://cp.cloudflare.com/generate_204"
GEMINI_TEST_URL = "https://www.gstatic.com/generate_204"
KEEPALIVE_TEST_URL = "http://cp.cloudflare.com/generate_204"
# 实测 agy Gemini 可用的地区（美/日/新/港常被 Google 判 location not supported；台/韩/英低延迟区排欧陆/南美前）
AI_GEMINI_REGION_ORDER = ("TW", "KR", "GB", "DE", "FR", "BR", "AE", "AU")
# 实测 Anthropic / Claude Code 稳定合规地区（严格排除香港/大陆，美/日/新低延迟主力排欧亚前）
AI_CLAUDE_REGION_ORDER = ("US", "JP", "SG", "GB", "DE", "FR", "TW", "KR")
AI_POLICY_GROUPS = frozenset({AI_MANUAL_GROUP, AI_GEMINI_GROUP, AI_CLAUDE_GROUP, AI_AUTO_GROUP})
# AI 面板（`cproxy ai-status` / `cproxy incident`）要展示的组，及展示顺序。
# 单一来源：此前 cli_render 与 services.ops 各硬编码了一份同样的元组。
AI_STATUS_GROUPS = (
    AI_MANUAL_GROUP,
    AI_AUTO_GROUP,
    AI_US_GROUP,
    AI_SG_GROUP,
    AI_GEMINI_GROUP,
    AI_CLAUDE_GROUP,
)
CHINAMAX_RULE = "RULE-SET,ChinaMax,DIRECT,no-resolve"
CHINAMAX_PROVIDER = {
    "type": "file",
    "behavior": "classical",
    "path": "./ruleset/ChinaMax.yml",
}
SECRET_PROVIDER_KEYS = {
    "secret-file",
    "secret-systemd-credential",
    "secret-keyring-service",
    "secret-keyring-username",
}

# AI 域名全集（后缀与精确），用于识别任意订阅商的 AI 冲突规则
AI_DOMAINS = frozenset((
    "openai.com", "chatgpt.com", "oaistatic.com", "oaiusercontent.com",
    "chatgpt.livekit.cloud", "host.livekit.cloud", "turn.livekit.cloud",
    "openai-api.arkoselabs.com", "client-api.arkoselabs.com",
    "featuregates.org", "api.statsig.com", "events.statsigapi.net",
    "openaiapi-site.azureedge.net", "openaicom.imgix.net",
    "openaicomproductionae4b.blob.core.windows.net",
    "production-openaicom-storage.azureedge.net",
    "openaicom-api-bdcpf8c6d2e9atf6.z01.azurefd.net",
    "chat.openai.com.cdn.cloudflare.net",
    "sora.com", "anthropic.com", "claude.ai", "claude.com", "claudeusercontent.com",
    "x.ai", "grok.com", "openai.azure.com", "githubcopilot.com",
    "meta.ai", "llama.com", "meta.com",
    "google.com", "googleapis.com", "googleusercontent.com", "gstatic.com",
    "google.dev", "appspot.com", "goog", "gemini.google.com", "aistudio.google.com",
    "ai.google.dev", "generativelanguage.googleapis.com", "cdn.auth0.com",
))
AI_CONFLICT_KEYWORDS = frozenset((
    "openai", "chatgpt", "oaistatic", "oaiusercontent", "anthropic",
    "claude", "claudeusercontent", "gemini", "copilot", "grok",
    "google", "antigravity",
))
AI_PROCESS_NAMES = frozenset(("agy", "agy.exe", "codex", "codex.exe", "chatgpt.exe"))


def _is_ai_conflict_rule(rule: object, ai_group: str = AI_MANUAL_GROUP) -> bool:
    """订阅规则若把 AI 域名/关键字指向非 AI 策略组，则视为冲突需移除。

    合法目标为 AI-MANUAL / AI-GEMINI。不限定订阅商组名（SSRDOG/PROXY/其它均可），
    避免换订阅后失效。
    """
    if not isinstance(rule, str):
        return False
    parts = [item.strip() for item in rule.split(",")]
    if len(parts) < 3:
        return False
    rtype = parts[0].upper()
    domain = parts[1].lower()
    if rtype in ("DOMAIN", "DOMAIN-SUFFIX"):
        hit = domain in AI_DOMAINS
    elif rtype == "DOMAIN-KEYWORD":
        hit = domain in AI_CONFLICT_KEYWORDS
    elif rtype in ("PROCESS-NAME", "PROCESS-NAME-REGEX"):
        hit = domain in AI_PROCESS_NAMES or domain.startswith("^agy")
    else:
        return False
    # 目标组位于第 3 段（no-resolve 等修饰符位于目标组之后）
    keepalive_targets = frozenset(
        {"H2-KEEPALIVE", "AI-MANUAL-KEEPALIVE", "AI-GEMINI-KEEPALIVE", "AI-CLAUDE-KEEPALIVE"}
    )
    allowed = (AI_POLICY_GROUPS | keepalive_targets) if ai_group in AI_POLICY_GROUPS else frozenset({ai_group})
    return hit and parts[2] not in allowed

EMOJI_REGION_GROUPS = frozenset({AI_REGION_JP, AI_REGION_US, AI_REGION_SG})
AI_REGION_CODE_BY_GROUP = {
    AI_REGION_JP: "JP",
    AI_REGION_US: "US",
    AI_REGION_SG: "SG",
}


def is_stream_fragile_proxy(proxy: dict | None, name: str = "") -> bool:
    """判定节点在长连接 SSE 流（如 Gemini streamGenerateContent）下是否易断流。

    除名字显式标 IEPL / IPLC / 内网专线外，部分机场不写专线标签但底层用裸 TCP + xtls-rprx-vision，
    在 15~60s 工具执行空闲期极易被沿途专线网关静默掐断（EOF / bad record MAC）；
    而 ws / grpc 传输层或非 vision 节点在长连接保持上明显更稳。
    """
    node_name = str(name or (proxy or {}).get("name") or "")
    upper_name = node_name.upper()
    if any(kw in upper_name for kw in ("IEPL", "IPLC", "内网专线")):
        return True
    if not isinstance(proxy, dict):
        return False
    flow = str(proxy.get("flow") or "").strip().lower()
    network = str(proxy.get("network") or "tcp").strip().lower()
    return flow == "xtls-rprx-vision" and network not in {"ws", "grpc"}


def _prefer_non_iepl_nodes(
    proxies: list,
    proxy_map: dict[str, dict] | None = None,
    prefer: list | None = None,
) -> list:
    """区域组把非易断流节点（1X / ws / grpc 等）排在 IEPL 及裸 vision 节点前面。

    Antigravity Cloud Code 的 streamGenerateContent 既按出口 IP 校验地区，又对
    长连接保活敏感；把非 IEPL / 非裸 vision 节点排前面作为热重载/冷启动默认出口。
    用户在 `prefer` 中显式钉选的精确节点名保留原位，裸地区码仍优先非易断流节点。
    """
    names = [str(item) for item in proxies if item]
    pinned = {
        str(item).strip()
        for item in (prefer or [])
        if item and normalize_prefer_region_code(str(item)) is None
    }
    fragile = [
        name
        for name in names
        if name not in pinned and is_stream_fragile_proxy((proxy_map or {}).get(name), name)
    ]
    fragile_set = set(fragile)
    other = [name for name in names if name not in fragile_set]
    return other + fragile


AUTO_POLICY_NAMES = frozenset({AI_AUTO_GROUP, "自动选择", "Auto", "故障转移"})
SPECIAL_POLICY_LEAVES = frozenset({"DIRECT", "REJECT", "REJECT-DROP", "PASS", "COMPATIBLE"})
SELECTABLE_GROUP_TYPES = frozenset({"selector", "select"})
AUTO_GROUP_TYPES = frozenset({"url-test", "urltest", "fallback", "load-balance", "loadbalance"})
RESERVED_MATCH_NAMES = frozenset(
    {
        AI_MANUAL_GROUP,
        AI_AUTO_GROUP,
        AI_US_GROUP,
        AI_SG_GROUP,
        AI_GEMINI_GROUP,
        AI_CLAUDE_GROUP,
        AI_MANUAL_KEEPALIVE_GROUP,
        AI_GEMINI_KEEPALIVE_GROUP,
        AI_CLAUDE_KEEPALIVE_GROUP,
        AI_REGION_JP,
        AI_REGION_US,
        AI_REGION_SG,
        "GLOBAL",
        "DIRECT",
        "REJECT",
        "PASS",
    }
)


def ai_standby_peer(active_name: str) -> str:
    """与当前 AI 出口成对的备用组：自动池用 AI-US/AI-SG，手动按节点地区映射到另一侧 fallback。"""
    pairs = {
        AI_US_GROUP: AI_SG_GROUP,
        AI_SG_GROUP: AI_US_GROUP,
        AI_REGION_US: AI_SG_GROUP,
        AI_REGION_SG: AI_US_GROUP,
    }
    if active_name in pairs:
        return pairs[active_name]
    code = match_region(active_name)
    if code == "US":
        return AI_SG_GROUP
    if code == "SG":
        return AI_US_GROUP
    return AI_US_GROUP


# AI 组下钻的深度上限（AI-MANUAL → AI-AUTO → AI-US → 叶子，共 3 跳）。
# 上限只是防御性兜底；真正的环守卫是 resolve_ai_leaf 的 seen 集。
_AI_LEAF_MAX_DEPTH = 8


def resolve_ai_leaf(groups: dict[str, ProxyGroup], name: str, seen: frozenset[str] = frozenset()) -> str:
    """沿 `now` 逐层下钻，返回最终的真实节点名。

    兜底组的 `now` 既可能是**嵌套组**（AI-AUTO）也可能是**真实节点**（手动钉住的某个
    节点）。按「一定是组名」的假设去查表会拿到「节点条目」（无 `now`）从而打出空出口，
    这是本函数要消除的核心失真。

    判据：真实节点条目在 /proxies 里恒无候选（见 api._to_proxy_group），所以
    「候选非空 ⇒ 是组」可靠。`seen` 集防自指组（某组 `now` 指回祖先）无限下钻。
    """
    if not name or name == "-" or name in seen or len(seen) >= _AI_LEAF_MAX_DEPTH:
        return name
    group = groups.get(name)
    if group is None or not group.candidates:
        return name
    nxt = str(group.current or "")
    if not nxt or nxt == "-":
        return name
    return resolve_ai_leaf(groups, nxt, seen | {name})


def ai_exit_metrics(groups: dict[str, ProxyGroup], name: str) -> tuple[str, int | None, bool | None]:
    """某组的出口三要素 `(node, delay, alive)`。

    `node` 沿 `now` 下钻到真实节点（兜底组与自动池都适用）。延迟/健康优先取该组自身的
    history——AI-AUTO/AI-US/AI-SG/AI-GEMINI 这类会被 mihomo 健康检查的组有值；AI-MANUAL
    是 fixed fallback，mihomo 不检查它（`history` 恒空 ⇒ 组自身 delay 为 None），这时
    回退到出口节点自身的 history，避免展示成空。
    """
    group = groups.get(name)
    node = resolve_ai_leaf(groups, name)
    delay = group.delay if group is not None else None
    alive = group.alive if group is not None else None
    leaf = groups.get(node)
    if delay is None and leaf is not None:
        delay = leaf.delay
    if alive is None and leaf is not None:
        alive = leaf.alive
    return node, delay, alive


@dataclass(frozen=True)
class AIExit:
    """单个 AI 出口：承载它的组 + 下钻后的真实节点 + 延迟/健康。"""

    group: str
    node: str
    delay: int | None
    alive: bool | None


# mihomo 健康检查的超时哨兵值：探测未在 `timeout` 内返回时，`history` 里记的就是它。
# 本项目生成的组配置不设 `timeout`，故取 mihomo 默认的 5000ms；`0` 表示「未测得」。
# 两者都不是真实延迟——直接按毫秒展示会把「探测超时」渲染成「很快」。
HEALTH_CHECK_TIMEOUT_MS = 5000


def delay_state(delay: int | None) -> str:
    """延迟的三态：`ok` / `timeout` / `unknown`。

    后端只给状态，具体措辞由各前端（CLI 面板 / TUI）决定，避免 UI 文案下沉到运行时。
    """
    if delay is None or delay <= 0:
        return "unknown"
    if delay >= HEALTH_CHECK_TIMEOUT_MS:
        return "timeout"
    return "ok"


@dataclass(frozen=True)
class AIRoute:
    """AI 出口的统一解析结果——`ai-status` 面板、`--raw`/`--json` 与 TUI 共用同一份。

    `pool` 是直接承载通用出口候选的那一层：自动模式为 AI-AUTO 当前选中的区域组，
    手动模式为 AI-MANUAL。
    """

    present: bool
    auto_mode: bool
    pool: str
    active: AIExit
    standby: AIExit
    gemini: AIExit | None
    claude: AIExit | None = None


def resolve_ai_route(groups: dict[str, ProxyGroup]) -> AIRoute:
    """解析 AI 出口（备用/Gemini/Claude 一并），供 CLI 与 TUI 共用。

    这是「AI-MANUAL 的 now 可能是嵌套组、也可能是真实节点」这一不变式的单一定义点。
    备用组的映射分两种口径（见 `ai_standby_peer`）：自动模式按**池组**取显式成对
    （AI-US↔AI-SG）；手动模式按**出口节点的地区**映射到另一侧，否则钉在美国节点时
    会把「备用」算成它自己所在的 AI-US。
    """
    manual = groups.get(AI_MANUAL_GROUP)
    auto = groups.get(AI_AUTO_GROUP)
    target = str(manual.current) if manual is not None else "-"
    auto_mode = target == AI_AUTO_GROUP
    pool = str(auto.current) if auto_mode and auto is not None else AI_MANUAL_GROUP

    active_node, active_delay, active_alive = ai_exit_metrics(groups, pool)

    standby_group = ai_standby_peer(pool if auto_mode else active_node)
    standby_node, standby_delay, standby_alive = ai_exit_metrics(groups, standby_group)

    gemini: AIExit | None = None
    if AI_GEMINI_GROUP in groups:
        gemini_node, gemini_delay, gemini_alive = ai_exit_metrics(groups, AI_GEMINI_GROUP)
        gemini = AIExit(AI_GEMINI_GROUP, gemini_node, gemini_delay, gemini_alive)

    claude: AIExit | None = None
    if AI_CLAUDE_GROUP in groups:
        claude_node, claude_delay, claude_alive = ai_exit_metrics(groups, AI_CLAUDE_GROUP)
        claude = AIExit(AI_CLAUDE_GROUP, claude_node, claude_delay, claude_alive)

    return AIRoute(
        present=manual is not None and auto is not None,
        auto_mode=auto_mode,
        pool=pool,
        active=AIExit(pool, active_node, active_delay, active_alive),
        standby=AIExit(standby_group, standby_node, standby_delay, standby_alive),
        gemini=gemini,
        claude=claude,
    )


def ai_manual_toggle_target(candidates: list[str], active_name: str) -> str | None:
    """手动模式下在 AI-MANUAL 的美/新节点之间切换。"""
    want = "SG" if match_region(active_name) == "US" else "US"
    for name in candidates:
        if name in {AI_AUTO_GROUP, AI_US_GROUP, AI_SG_GROUP}:
            continue
        if match_region(name) == want:
            return name
    return None


def _match_group_name(rules: list | None) -> str | None:
    if not isinstance(rules, list):
        return None
    for rule in reversed(rules):
        text = str(rule).strip()
        if text.upper().startswith(("MATCH,", "FINAL,")):
            return text.split(",", 1)[1].strip() or None
    return None


def _extra_subscription_names(data: dict) -> list[str]:
    names: list[str] = []
    for item in data.get("subscriptions") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if name:
            names.append(name)
    return names


def _is_extra_node(name: str, extra_names: list[str] | set[str]) -> bool:
    for extra in extra_names:
        if name == extra or name.startswith(f"{extra} "):
            return True
    return False


def _drop_named_groups(groups: list, names: set[str]) -> list:
    kept: list = []
    for group in groups:
        if not isinstance(group, dict):
            kept.append(group)
            continue
        if str(group.get("name") or "") in names:
            continue
        members = group.get("proxies")
        if isinstance(members, list):
            group["proxies"] = [member for member in members if str(member) not in names]
        kept.append(group)
    return kept


def _proxy_map(proxies: list | None) -> dict[str, dict]:
    return {
        str(proxy["name"]): proxy
        for proxy in proxies or []
        if isinstance(proxy, dict) and proxy.get("name")
    }


def _collect_ai_region_nodes(
    proxies: list | None,
    group_map: dict[str, dict],
    extra_names: list[str],
) -> dict[str, list[str]]:
    """收集 AI 用的日/美/新 + 韩/英节点；不创建第二套国家 selector。

    韩/英仅进 AI-MANUAL 的 codex 候选池（实测 KR/GB 的 IEPL 对 codex 稳定），
    AI-US / AI-SG / AI-AUTO 仍只用美/新，避免污染自动池的地区语义。
    """
    extra_set = set(extra_names)
    proxy_by_name = _proxy_map(proxies)
    buckets: dict[str, list[str]] = {
        "JP": [],
        "US": [],
        "SG": [],
        "KR": [],
        "GB": [],
        "TW": [],
        "FR": [],
        "DE": [],
    }
    seen: dict[str, set[str]] = {code: set() for code in buckets}

    def add(code: str, name: str) -> None:
        if (
            not name
            or name in seen[code]
            or is_panel_info_node(name)
            or name in extra_set
            or _is_extra_node(name, extra_names)
            or name in group_map
        ):
            return
        seen[code].add(name)
        buckets[code].append(name)

    for proxy in proxies or []:
        if not isinstance(proxy, dict) or not proxy.get("name"):
            continue
        name = str(proxy["name"])
        code = match_region(name)
        if code in buckets:
            add(code, name)

    for group_name, code in AI_REGION_CODE_BY_GROUP.items():
        region = group_map.get(group_name)
        if not isinstance(region, dict):
            continue
        for member in region.get("proxies") or []:
            add(code, str(member))

    return {code: _prefer_non_iepl_nodes(names, proxy_by_name) for code, names in buckets.items()}


def _collect_non_iepl_ai_nodes(
    proxies: list | None,
    group_map: dict[str, dict],
    extra_names: list[str],
    region_order: tuple[str, ...],
    prefer: list | None = None,
) -> list[str]:
    """按指定地区优先级收集主订阅 AI 节点，1X/ws/grpc 排在 IEPL/裸 vision 之前并叠加用户偏好。"""
    extra_set = set(extra_names)
    proxy_by_name = _proxy_map(proxies)
    buckets: dict[str, list[str]] = {code: [] for code in region_order}
    seen: set[str] = set()

    for proxy in proxies or []:
        if not isinstance(proxy, dict) or not proxy.get("name"):
            continue
        name = str(proxy["name"])
        code = match_region(name)
        if (
            code not in buckets
            or name in seen
            or is_panel_info_node(name)
            or name in extra_set
            or _is_extra_node(name, extra_names)
            or name in group_map
        ):
            continue
        seen.add(name)
        buckets[code].append(name)

    ordered: list[str] = []
    for code in region_order:
        ordered.extend(_prefer_non_iepl_nodes(buckets[code], proxy_by_name))
    ordered = _prefer_non_iepl_nodes(ordered, proxy_by_name)
    return _prefer_non_iepl_nodes(apply_prefer_order(ordered, prefer), proxy_by_name, prefer)


def _collect_gemini_nodes(
    proxies: list | None,
    group_map: dict[str, dict],
    extra_names: list[str],
    prefer: list | None = None,
) -> list[str]:
    """收集 Gemini 专用出口：优先台/韩/欧/巴东等实测可用地区，1X/ws/grpc 排 IEPL/裸vision 前。"""
    return _collect_non_iepl_ai_nodes(proxies, group_map, extra_names, AI_GEMINI_REGION_ORDER, prefer)


def _collect_claude_nodes(
    proxies: list | None,
    group_map: dict[str, dict],
    extra_names: list[str],
    prefer: list | None = None,
) -> list[str]:
    """收集 Claude / Anthropic 专用出口：优先美/日/新/欧/台/韩合规地区，严格排除香港，1X/ws/grpc 排 IEPL/裸vision 前。"""
    return _collect_non_iepl_ai_nodes(proxies, group_map, extra_names, AI_CLAUDE_REGION_ORDER, prefer)


def _collect_extra_ai_nodes(
    proxies: list | None,
    group_map: dict[str, dict],
    extra_names: list[str],
    regions: tuple[str, ...],
) -> list[str]:
    """收集附加机场（subscriptions）中属于指定 AI 地区的真实节点，作为主机场全挂时的跨供应商热备。

    只从 proxies 列表收集以附加订阅名为前缀的真实节点，不碰主订阅节点与分组名。
    """
    if not extra_names:
        return []
    proxy_by_name = _proxy_map(proxies)
    buckets: dict[str, list[str]] = {code: [] for code in regions}
    seen: set[str] = set()
    for proxy in proxies or []:
        if not isinstance(proxy, dict) or not proxy.get("name"):
            continue
        name = str(proxy["name"])
        if (
            not name
            or name in seen
            or is_panel_info_node(name)
            or name in group_map
            or not _is_extra_node(name, extra_names)
        ):
            continue
        code = match_region(name)
        if code in buckets:
            seen.add(name)
            buckets[code].append(name)
    ordered: list[str] = []
    for code in regions:
        ordered.extend(_prefer_non_iepl_nodes(buckets[code], proxy_by_name))
    return _prefer_non_iepl_nodes(ordered, proxy_by_name)


def _load_order_file(path: Path) -> list[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [str(item) for item in data if item]


def _load_ai_manual_order(paths: AppPaths) -> list[str]:
    """读取 rebalance 持久化的 AI-MANUAL 稳定度排序；缺失/损坏时返回空列表（回退静态序）。"""
    return _load_order_file(ai_manual_order_file(paths))


def _load_ai_gemini_order(paths: AppPaths) -> list[str]:
    """读取 rebalance 持久化的 AI-GEMINI 稳定度排序；缺失/损坏时返回空列表（回退静态序）。"""
    return _load_order_file(ai_gemini_order_file(paths))


def _load_ai_claude_order(paths: AppPaths) -> list[str]:
    """读取 rebalance 持久化的 AI-CLAUDE 稳定度排序；缺失/损坏时返回空列表（回退静态序）。"""
    return _load_order_file(ai_claude_order_file(paths))


DEFAULT_MAX_AI_MULTIPLIER = 3.0
_STAGGERED_AUTO_INTERVALS = (317, 323, 331, 337, 347, 349, 353, 359)


def _deprioritize_high_multiplier(
    nodes: list[str],
    max_mult: float = DEFAULT_MAX_AI_MULTIPLIER,
    prefer: list | None = None,
) -> list[str]:
    """将高于阈值（默认 >= 3.0X）的『高倍率刺客』节点沉底，除非用户已在 prefer 中显式钉选。"""
    if max_mult <= 0:
        return list(nodes)
    from ..services.node_tags import parse_node_tag

    pinned = {
        str(item).strip()
        for item in (prefer or [])
        if item and normalize_prefer_region_code(str(item)) is None
    }
    normal: list[str] = []
    high: list[str] = []
    for name in nodes:
        if name in pinned or parse_node_tag(name).multiplier < max_mult:
            normal.append(name)
        else:
            high.append(name)
    return normal + high


def _order_manual_candidates(
    leaves: list[str],
    prefer: list | None,
    order: list | None,
    *,
    max_mult: float = DEFAULT_MAX_AI_MULTIPLIER,
    proxy_map: dict[str, dict] | None = None,
) -> list[str]:
    """按「用户钉选（节点名/地区码）→ 实测稳定度序 → 静态地区兜底」排 AI 叶子候选，并将高倍率节点沉底。

    AI-MANUAL / AI-GEMINI / AI-CLAUDE 均为 fallback：mihomo 按列表顺序找第一个存活节点，顺序即兜底优先级。
    prefer 是 config 的 ai-*-prefer（支持精确节点名与地区码如 JP/SG/US），order 是 cproxy ai-rebalance
    的实测稳定度序，同偏好等级内仍按实测稳定度与非 IEPL 排序。
    """
    leaves_set = {str(name) for name in leaves}
    base: list[str] = []
    seen: set[str] = set()

    def add(name: str) -> None:
        if not name or name in seen or name not in leaves_set:
            return
        seen.add(name)
        base.append(name)

    for name in [str(item) for item in order or []]:
        add(name)
    for name in leaves:
        add(name)
    ordered = _prefer_non_iepl_nodes(apply_prefer_order(base, prefer), proxy_map, prefer)
    return _deprioritize_high_multiplier(ordered, max_mult=max_mult, prefer=prefer)


def _strip_panel_members(group: dict) -> None:
    members = group.get("proxies") or []
    cleaned = [member for member in members if not is_panel_info_node(str(member))]
    if cleaned:
        group["proxies"] = cleaned


def _sanitize_auto_groups(groups: list) -> None:
    """清理自动测速/故障转移组：剔除面板伪节点、升级 HTTPS 测速 URL、并对同秒 300s 周期错峰。

    1. unified-delay 开启时 mihomo 会对测速 URL 连发两次 HEAD；部分机场在第一次明文 HTTP
       返回 204 后截断第二次请求，统一升级到 HTTPS `TEST_URL` 可彻底规避。
    2. 机场自带的 `自动选择`/`故障转移` 默认均为 `interval: 300`，若与 `AI-MANUAL` (300s)
       同秒触发，会对共享节点（如英国/韩国节点）产生 4 路并发测速踩踏，导致排在队尾的测速
       超时并引发 fallback 误切换。将非 AI 组的 300s 周期错峰为互质素数周期可根除碰撞。
    """
    managed_ai = {
        AI_US_GROUP,
        AI_SG_GROUP,
        AI_AUTO_GROUP,
        AI_MANUAL_GROUP,
        AI_GEMINI_GROUP,
        AI_CLAUDE_GROUP,
    }
    keepalive_groups = {
        AI_MANUAL_KEEPALIVE_GROUP,
        AI_GEMINI_KEEPALIVE_GROUP,
        AI_CLAUDE_KEEPALIVE_GROUP,
    }
    stagger_idx = 0
    for group in groups:
        if not isinstance(group, dict):
            continue
        name = str(group.get("name") or "")
        if name in keepalive_groups:
            continue
        gtype = str(group.get("type") or "").lower()
        if name not in AUTO_POLICY_NAMES and gtype not in AUTO_GROUP_TYPES:
            continue
        _strip_panel_members(group)
        url = group.get("url")
        if isinstance(url, str) and url.strip().lower().startswith("http://"):
            group["url"] = TEST_URL
        if name not in managed_ai and group.get("interval") == 300:
            group["interval"] = _STAGGERED_AUTO_INTERVALS[stagger_idx % len(_STAGGERED_AUTO_INTERVALS)]
            stagger_idx += 1


_OPENAI_SUB_RULESETS = frozenset({"openai", "openai-site", "openai-ip"})
_CLAUDE_SUB_RULESETS = frozenset({"claude", "claude-site", "claude-ip", "anthropic", "anthropic-site"})


def _normalize_ip_cidr_rule(
    rule: object,
    ip_rule_providers: frozenset[str] = frozenset(),
) -> object:
    """规范化订阅规则：OpenAI/Claude RULE-SET 归口至 AI 策略组，裸 IP/GEOIP/IP-RULE-SET 补齐 `,no-resolve`。"""
    if not isinstance(rule, str):
        return rule
    parts = [item.strip() for item in rule.split(",")]
    if len(parts) < 3:
        return rule
    rtype = parts[0].upper()
    payload_lower = parts[1].lower()
    if rtype == "RULE-SET":
        if payload_lower in _OPENAI_SUB_RULESETS:
            parts[2] = AI_MANUAL_GROUP
        elif payload_lower in _CLAUDE_SUB_RULESETS:
            parts[2] = AI_CLAUDE_GROUP
    if len(parts) == 3 and (
        rtype in {"IP-CIDR", "IP-CIDR6", "GEOIP"}
        or (rtype == "RULE-SET" and (payload_lower in ip_rule_providers or bool(re.search(r"(?:^|[-_])ip$", payload_lower))))
    ):
        parts.append("no-resolve")
    return ",".join(parts)


def _collect_match_nodes(
    match_group: dict,
    group_map: dict[str, dict],
    proxies: list | None,
    extra_names: list[str],
) -> list[str]:
    extra_set = set(extra_names)
    members = [str(item) for item in match_group.get("proxies") or []]
    nodes: list[str] = []
    seen: set[str] = set()

    def add(name: str) -> None:
        if (
            not name
            or name in seen
            or is_panel_info_node(name)
            or name in SPECIAL_POLICY_LEAVES
            or name in AUTO_POLICY_NAMES
            or name in extra_set
            or _is_extra_node(name, extra_names)
            or name in group_map
        ):
            return
        seen.add(name)
        nodes.append(name)

    for member in members:
        if member in extra_set:
            continue
        child = group_map.get(member)
        if child is not None:
            child_type = str(child.get("type") or "").lower()
            if member in AUTO_POLICY_NAMES or child_type in AUTO_GROUP_TYPES:
                for nested in child.get("proxies") or []:
                    add(str(nested))
            continue
        if member in AUTO_POLICY_NAMES or member in SPECIAL_POLICY_LEAVES:
            continue
        add(member)
    if not nodes:
        for proxy in proxies or []:
            if isinstance(proxy, dict) and proxy.get("name"):
                add(str(proxy["name"]))
    return nodes


def _reshape_match_country_groups(data: dict, groups: list, group_map: dict[str, dict]) -> None:
    """给 MATCH 指向的主订阅 select 组注入独立国家 selector，并剔除面板信息节点。

    不复用 AI 的 `🇯🇵 Japan`：默认流量与 AI 出口必须能各自选日本节点。
    附加订阅入口从 MATCH 成员里拿掉，保持与主订阅同级。
    """
    match_name = _match_group_name(data.get("rules"))
    extra_names = _extra_subscription_names(data)
    if not match_name or match_name in RESERVED_MATCH_NAMES or match_name in extra_names:
        return
    match_group = group_map.get(match_name)
    if not isinstance(match_group, dict):
        return
    if str(match_group.get("type") or "").lower() not in SELECTABLE_GROUP_TYPES:
        return

    extra_set = set(extra_names)
    members = [str(item) for item in match_group.get("proxies") or [] if str(item) not in extra_set]
    for member in members:
        child = group_map.get(member)
        if child is not None and (
            member in AUTO_POLICY_NAMES or str(child.get("type") or "").lower() in AUTO_GROUP_TYPES
        ):
            _strip_panel_members(child)

    nodes = _collect_match_nodes(match_group, group_map, data.get("proxies"), extra_names)
    region_group_names: list[str] = []
    grouped_nodes: set[str] = set()
    if nodes:
        buckets: dict[str, list[str]] = {}
        for node in nodes:
            buckets.setdefault(match_region(node), []).append(node)
        for region in SUBSCRIPTION_REGION_ORDER:
            region_members = buckets.get(region) or []
            if not region_members:
                continue
            label = SWITCH_REGION_LABELS.get(region, region)
            if label == match_name or label in extra_set or label in RESERVED_MATCH_NAMES:
                continue
            existing = group_map.get(label)
            if existing is None:
                injected = {"name": label, "type": "select", "proxies": list(region_members)}
                groups.append(injected)
                group_map[label] = injected
                grouped_nodes.update(region_members)
                region_group_names.append(label)
            elif str(existing.get("type") or "").lower() in SELECTABLE_GROUP_TYPES and existing is not match_group:
                existing["proxies"] = list(region_members)
                grouped_nodes.update(region_members)
                region_group_names.append(label)
            elif existing is not match_group:
                # 保留订阅原有的同名非 select 组（如 url-test/fallback），不覆盖其定义也不丢失引用
                region_group_names.append(label)
                existing_members = {str(m) for m in (existing.get("proxies") or [])}
                grouped_nodes.update(m for m in region_members if m in existing_members)

    auto_members: list[str] = []
    special_members: list[str] = []
    leftover_nested: list[str] = []
    ungrouped_leaves: list[str] = []
    for member in members:
        if is_panel_info_node(member):
            continue
        child = group_map.get(member)
        child_type = str(child.get("type") or "").lower() if child is not None else ""
        if member in AUTO_POLICY_NAMES or child_type in AUTO_GROUP_TYPES:
            auto_members.append(member)
        elif member in SPECIAL_POLICY_LEAVES:
            special_members.append(member)
        elif member in region_group_names:
            continue
        elif child is not None:
            if member in {AI_US_GROUP, AI_SG_GROUP, AI_REGION_JP, AI_REGION_US, AI_REGION_SG}:
                continue
            leftover_nested.append(member)
        elif member not in grouped_nodes:
            ungrouped_leaves.append(member)

    rebuilt: list[str] = []
    for member in auto_members + leftover_nested + region_group_names + ungrouped_leaves + special_members:
        if member not in rebuilt:
            rebuilt.append(member)
    if rebuilt:
        match_group["proxies"] = rebuilt


_FOREIGN_DNS_RE = re.compile(
    r"(?:^|//|@)(?:1\.1\.1\.1|1\.0\.0\.1|8\.8\.8\.8|8\.8\.4\.4|9\.9\.9\.9|149\.112\.112\.112|"
    r"208\.67\.222\.222|208\.67\.220\.220)(?:[:/#?]|$)|cloudflare-dns\.com|dns\.google|dns\.quad9\.net|opendns\.com",
    re.IGNORECASE,
)
_SELF_LOOP_DNS_RE = re.compile(
    r"(?:^|//|@)(?:127\.\d+\.\d+\.\d+|0\.0\.0\.0|localhost|\[?::1?\]?)(?:[:/#?]|$)",
    re.IGNORECASE,
)
_IPV6_LITERAL_DNS_RE = re.compile(
    r"^(?:(?:udp|tcp|tls|quic)://)?\[?[0-9a-fA-F:]*:[0-9a-fA-F:]*:[0-9a-fA-F:]+\]?(?::\d+)?(?:/.*)?$"
)
_TRUSTED_DOMESTIC_DNS_RE = re.compile(
    r"^(?:(?:udp|tcp|tls|quic|https|h3)://)?(?:system|223\.5\.5\.5|223\.6\.6\.6|119\.29\.29\.29|119\.28\.28\.28|"
    r"120\.53\.53\.53|114\.114\.114\.114|114\.114\.115\.115|180\.76\.76\.76|1\.12\.12\.12|180\.184\.1\.1|"
    r"180\.184\.2\.2|10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|172\.(?:1[6-9]|2\d|3[01])\.\d+\.\d+|"
    r"(?:[a-z0-9-]+\.)*(?:alidns\.com|doh\.pub|dnspod\.cn|360\.cn))(?::\d+)?(?:/[^#]*)?$",
    re.IGNORECASE,
)


def _is_trusted_domestic_dns_entry(entry: object) -> bool:
    item = str(entry or "").strip()
    return bool(
        item
        and "#" not in item
        and not _SELF_LOOP_DNS_RE.search(item)
        and not _FOREIGN_DNS_RE.search(item)
        and not _IPV6_LITERAL_DNS_RE.match(item)
        and _TRUSTED_DOMESTIC_DNS_RE.match(item)
    )


def _sanitize_dns_fallback_filter(data: dict) -> None:
    # 部分订阅的 dns.fallback-filter.geosite 依赖 GeoSite.dat，会导致 mihomo 启动卡住；
    # Fake-IP 模式下同时清理境外/自环 nameserver 与 nameserver-policy，并移除 fallback/fallback-filter 与 respect-rules。
    dns = data.get("dns")
    if not isinstance(dns, dict):
        return
    fallback_filter = dns.get("fallback-filter")
    if isinstance(fallback_filter, dict):
        fallback_filter.pop("geosite", None)
    enhanced_mode = str(dns.get("enhanced-mode") or "").strip().lower()
    if not enhanced_mode or enhanced_mode == "fake-ip":
        raw_ns = dns.get("nameserver")
        if isinstance(raw_ns, list) and raw_ns:
            kept_ns = [str(item).strip() for item in raw_ns if _is_trusted_domestic_dns_entry(item)]
            dns["nameserver"] = kept_ns or ["https://223.5.5.5/dns-query", "https://120.53.53.53/dns-query"]
        ns_policy = dns.get("nameserver-policy")
        if isinstance(ns_policy, dict):
            cleaned_policy: dict[str, Any] = {}
            for key, val in ns_policy.items():
                vals = val if isinstance(val, list) else [val]
                kept_vals = [str(item).strip() for item in vals if _is_trusted_domestic_dns_entry(item)]
                if kept_vals:
                    cleaned_policy[key] = kept_vals if isinstance(val, list) else kept_vals[0]
            if cleaned_policy:
                dns["nameserver-policy"] = cleaned_policy
            else:
                dns.pop("nameserver-policy", None)
        dns.pop("fallback", None)
        dns.pop("fallback-filter", None)
        dns["respect-rules"] = False


_WS_CACHE_LOCK = threading.Lock()
_WS_TLS_PROBE_CACHE: dict[tuple[str, int, str], tuple[float, int | None]] = {}
_WS_CDN_IP_RANK_CACHE: dict[tuple[tuple[str, ...], int, str], tuple[float, list[str]]] = {}
_WS_TLS_CACHE_TTL = 300.0


def _tls_handshake_latency_ms(ip: str, port: int, sni: str, timeout: float = 2.5) -> int | None:
    import socket
    import ssl
    import time

    now = time.time()
    cache_key = (ip, port, sni)
    with _WS_CACHE_LOCK:
        cached = _WS_TLS_PROBE_CACHE.get(cache_key)
    if cached is not None and (now - cached[0]) < _WS_TLS_CACHE_TTL:
        return cached[1]
    t0 = time.time()
    sock: socket.socket | None = None
    tls_sock: ssl.SSLSocket | None = None
    latency: int | None = None
    try:
        sock = socket.create_connection((ip, port), timeout=timeout)
        try:
            maxseg = sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_MAXSEG)
            if isinstance(maxseg, int) and 0 < maxseg < 500:
                return None
        except OSError:
            pass
        ctx = ssl.create_default_context()
        tls_sock = ctx.wrap_socket(sock, server_hostname=sni or ip)
        latency = max(1, round((time.time() - t0) * 1000))
    except Exception:
        latency = None
    finally:
        if tls_sock is not None:
            try:
                tls_sock.close()
            except OSError:
                pass
        elif sock is not None:
            try:
                sock.close()
            except OSError:
                pass
    with _WS_CACHE_LOCK:
        _WS_TLS_PROBE_CACHE[cache_key] = (time.time(), latency)
    return latency


def _ws_cdn_ip_log_penalties(
    ips: tuple[str, ...],
    port: int,
    paths: AppPaths | None = None,
) -> tuple[dict[str, int], dict[str, int], set[str]]:
    """从 mihomo 运行日志与当前 runtime.yaml 提取各候选 Anycast IP 的真实拨号超时统计与在用状态。

    返回 `(recent_errors_20m, total_errors, active_ips)`：
    - `recent_errors_20m`: 最近 20 分钟内该 IP 发生 `connect error` / `i/o timeout` 的次数；
    - `total_errors`: 日志尾部（512KB）内该 IP 累计拨号错误次数；
    - `active_ips`: 当前 `runtime.yaml` 中已钉选在用的 IP 集合。
    """
    from datetime import datetime

    recent_errors: dict[str, int] = {ip: 0 for ip in ips}
    total_errors: dict[str, int] = {ip: 0 for ip in ips}
    active_ips: set[str] = set()
    if paths is None:
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return recent_errors, total_errors, active_ips
        from ..config import default_paths

        paths = default_paths()
    try:
        rt_path = runtime_file(paths)
        if rt_path.exists():
            rt_text = rt_path.read_text(encoding="utf-8", errors="ignore")
            rt_servers = set(_extract_proxy_servers(rt_text).values())
            for ip in ips:
                if rt_servers:
                    if ip in rt_servers:
                        active_ips.add(ip)
                elif re.search(rf"(?<![0-9.]){re.escape(ip)}(?![0-9.])", rt_text):
                    active_ips.add(ip)
    except OSError:
        pass
    try:
        from ..config import log_file

        lpath = log_file(paths)
        if not lpath.exists():
            return recent_errors, total_errors, active_ips
        size = lpath.stat().st_size
        with lpath.open("rb") as fh:
            if size > 8388608:
                fh.seek(size - 8388608)
            tail_text = fh.read().decode("utf-8", errors="ignore")
        now_ts = datetime.now(UTC).timestamp()
        for line in tail_text.splitlines():
            if "connect error:" not in line and "i/o timeout" not in line:
                continue
            matched_ips = [
                ip
                for ip in ips
                if f"dial tcp {ip}:{port}:" in line
                or (
                    f"error: {ip}:{port} connect error:" in line
                    and "context deadline exceeded" not in line
                    and "unexpected status:" not in line
                )
            ]
            if not matched_ips:
                continue
            is_recent = False
            if line.startswith('time="') and len(line) >= 31:
                raw_ts = line[6:31]
                try:
                    # 截取秒级 ISO8601 如 2026-10-20T12:05:41+08:00 或带纳秒的时间戳
                    ts_end = line.find('"', 6)
                    iso_str = line[6:ts_end] if ts_end > 6 else raw_ts
                    if "." in iso_str:
                        head, tail = iso_str.split(".", 1)
                        tz_idx = max(tail.find("+"), tail.find("-"), tail.find("Z"))
                        if tz_idx >= 0:
                            iso_str = head + "." + tail[: min(6, tz_idx)] + tail[tz_idx:]
                    dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
                    if (now_ts - dt.timestamp()) <= 1200.0:
                        is_recent = True
                except ValueError:
                    pass
            for ip in matched_ips:
                total_errors[ip] = total_errors.get(ip, 0) + 1
                if is_recent:
                    recent_errors[ip] = recent_errors.get(ip, 0) + 1
    except OSError:
        pass
    return recent_errors, total_errors, active_ips


def _resolve_healthy_ws_cdn_ips(
    domain: str,
    port: int,
    sni: str,
    *,
    rounds: int = 3,
    paths: AppPaths | None = None,
    extra_domains: tuple[str, ...] = (),
) -> list[str]:
    """当 CDN 域名（含原 server 与 ws-opts.headers.Host）解析出多个 IPv4 A 记录时，
    结合多轮并发 TLS 握手与 mihomo 真实拨号超时日志动态评估，
    按（近20m无超时突增、握手成功率↓、近20m错误分桶↑、最大延迟<1200ms、在用健康IP黏性、历史累计超时分桶↑、网段与延迟分桶↑）排序。
    既杜绝周期性刷新在双 Anycast IP 间来回横跳切回偶发黑洞 IP，又能在当前 IP 真正劣化时自动无缝故障转移。
    """
    import ipaddress
    import socket
    import time
    from concurrent.futures import ThreadPoolExecutor

    try:
        ipaddress.ip_address(domain)
        return []
    except ValueError:
        pass
    def _resolve_domain_set(domains: tuple[str, ...]) -> set[str]:
        found: set[str] = set()
        for candidate_domain in domains:
            if not candidate_domain:
                continue
            try:
                ipaddress.ip_address(candidate_domain)
                found.add(candidate_domain)
                continue
            except ValueError:
                pass
            try:
                infos = socket.getaddrinfo(candidate_domain, port, socket.AF_INET, socket.SOCK_STREAM)
                for item in infos:
                    if item and len(item) >= 5 and item[4]:
                        found.add(str(item[4][0]))
            except OSError:
                continue
        return found

    resolved_ips = _resolve_domain_set((domain,))
    if len(resolved_ips) < 2 and extra_domains:
        resolved_ips |= _resolve_domain_set(extra_domains)
    ips = tuple(sorted(resolved_ips))
    if len(ips) < 2:
        return []
    now = time.time()
    rank_key = (ips, port, sni)
    with _WS_CACHE_LOCK:
        cached_rank = _WS_CDN_IP_RANK_CACHE.get(rank_key)
    if cached_rank is not None and (now - cached_rank[0]) < _WS_TLS_CACHE_TTL:
        return list(cached_rank[1])

    samples_by_ip: dict[str, list[int]] = {ip: [] for ip in ips}
    eff_rounds = max(1, int(rounds))
    for r in range(eff_rounds):
        if r > 0:
            with _WS_CACHE_LOCK:
                for ip in ips:
                    _WS_TLS_PROBE_CACHE.pop((ip, port, sni), None)
        with ThreadPoolExecutor(max_workers=min(4, len(ips))) as pool:
            latencies = list(pool.map(lambda ip: (ip, _tls_handshake_latency_ms(ip, port, sni)), ips))
        for ip, ms in latencies:
            if ms is not None:
                samples_by_ip[ip].append(ms)

    recent_errors, total_errors, active_ips = _ws_cdn_ip_log_penalties(ips, port, paths=paths)
    # 若在用非 104.* IP 在近期日志中几乎无真实拨号超时（rec_err < 6），即使恰逢大包上行拥塞导致探针瞬时超时，
    # 仍保留其存活资格，绝不因瞬时上行打满而误切向 104.* 黑洞网段
    max_104_total_err = max((total_errors.get(o, 0) for o in ips if o.startswith("104.")), default=0)
    for ip in ips:
        if (
            not samples_by_ip.get(ip)
            and not ip.startswith("104.")
            and (
                (ip in active_ips and recent_errors.get(ip, 0) < 16)
                or (max_104_total_err >= 10 and total_errors.get(ip, 0) <= max_104_total_err)
            )
        ):
            samples_by_ip[ip] = [450, 450]
    alive_ips = [ip for ip, samples in samples_by_ip.items() if samples]
    if not alive_ips:
        return []
    min_total_err = min(total_errors.get(ip, 0) for ip in alive_ips)

    scored: list[tuple[tuple[int, int, int, int, int, int, int, int, int, int, int, str], str]] = []
    for ip in alive_ips:
        samples = samples_by_ip[ip]
        succ = len(samples)
        max_ms = max(samples)
        avg_ms = round(sum(samples) / succ)
        rec_err = recent_errors.get(ip, 0)
        tot_err = total_errors.get(ip, 0)
        is_active_healthy = (
            ip in active_ips
            and (succ >= max(1, eff_rounds - 1) or (not ip.startswith("104.") and rec_err < 6))
            and max_ms < 1800
            and rec_err < 12
            and ((not ip.startswith("104.") and rec_err < 6) or tot_err <= min_total_err + 5)
        )
        prefer_non_104 = 0 if not ip.startswith("104.") else 1
        has_majority_succ = (
            0
            if (
                succ >= max(1, eff_rounds - 1)
                or (
                    not ip.startswith("104.")
                    and (
                        (ip in active_ips and rec_err < 16)
                        or (max_104_total_err >= 10 and tot_err <= max_104_total_err)
                    )
                )
            )
            else 1
        )
        sort_key = (
            has_majority_succ,
            prefer_non_104,
            0 if rec_err < 12 else 1,
            0 if is_active_healthy else 1,
            0 if tot_err <= min_total_err + 5 else 1,
            -succ,
            tot_err // 5,
            rec_err // 4,
            0 if max_ms < 1200 else 1,
            avg_ms // 100,
            max_ms // 100,
            ip,
        )
        scored.append((sort_key, ip))
    scored.sort(key=lambda item: item[0])
    result = [ip for _k, ip in scored]
    with _WS_CACHE_LOCK:
        _WS_CDN_IP_RANK_CACHE[rank_key] = (time.time(), result)
    return list(result)


def _extract_proxy_servers(raw_yaml: str) -> dict[str, str]:
    if not raw_yaml:
        return {}
    try:
        data = yaml.safe_load(raw_yaml)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    result: dict[str, str] = {}
    for proxy in data.get("proxies") or []:
        if isinstance(proxy, dict) and proxy.get("name") and proxy.get("server"):
            result[str(proxy["name"])] = str(proxy["server"])
    return result


def is_only_ai_group_order_change(old_text: str, new_text: str) -> bool:
    """判断两次渲染的 runtime.yaml 是否仅在 AI 策略组的候选节点排序上有差异（节点定义、server IP、规则完全未变）。"""
    if not old_text or not new_text or old_text == new_text:
        return False
    try:
        old_cfg = yaml.safe_load(old_text)
        new_cfg = yaml.safe_load(new_text)
    except Exception:
        return False
    if not isinstance(old_cfg, dict) or not isinstance(new_cfg, dict):
        return False
    if set(old_cfg.keys()) != set(new_cfg.keys()):
        return False
    for k in old_cfg:
        if k == "proxy-groups":
            continue
        if old_cfg.get(k) != new_cfg.get(k):
            return False
    old_groups = old_cfg.get("proxy-groups")
    new_groups = new_cfg.get("proxy-groups")
    if not isinstance(old_groups, list) or not isinstance(new_groups, list) or len(old_groups) != len(new_groups):
        return False
    for og, ng in zip(old_groups, new_groups, strict=True):
        if not isinstance(og, dict) or not isinstance(ng, dict):
            return False
        if og == ng:
            continue
        if og.get("name") != ng.get("name") or og.get("name") not in (
            AI_MANUAL_GROUP,
            AI_GEMINI_GROUP,
            AI_CLAUDE_GROUP,
        ):
            return False
        if {k: v for k, v in og.items() if k != "proxies"} != {k: v for k, v in ng.items() if k != "proxies"}:
            return False
        op = og.get("proxies") or []
        np = ng.get("proxies") or []
        if not isinstance(op, list) or not isinstance(np, list) or len(op) != len(np) or set(op) != set(np):
            return False
    return True


def _mihomo_in_memory_using_stale_104(paths: AppPaths, new_servers: dict[str, str]) -> bool:
    """检测 mihomo 内存态是否仍滞留在已废弃的 104.* Anycast IP（晚于最近一次配置重载仍有 104.* 拨号报错）。"""
    if not new_servers or any(str(ip).startswith("104.") for ip in new_servers.values()):
        return False
    try:
        from ..config import log_file

        lpath = log_file(paths)
        if not lpath.exists():
            return False
        size = lpath.stat().st_size
        with lpath.open("rb") as fh:
            if size > 262144:
                fh.seek(size - 262144)
            tail = fh.read().decode("utf-8", errors="ignore")
        for line in reversed(tail.splitlines()):
            if "Start initial configuration in progress" in line:
                return False
            if "error: 104." in line and "connect error:" in line:
                return True
    except OSError:
        return False
    return False


def refresh_ws_cdn_ips_if_changed(paths: AppPaths) -> bool:
    """清空 CDN TLS 探测缓存并重新探测渲染；当节点底层 CDN Anycast IP 发生切换或运行实例落后于磁盘配置时热重载 mihomo。"""
    from ..services.ai_watch import has_any_inflight_ai_connection
    from .process import ProcessBackend

    with _WS_CACHE_LOCK:
        _WS_TLS_PROBE_CACHE.clear()
        _WS_CDN_IP_RANK_CACHE.clear()
    rt_path = runtime_file(paths)
    process = ProcessBackend(paths)
    was_stale = process.is_runtime_stale(rt_path) if rt_path.exists() else False
    old_text = rt_path.read_text(encoding="utf-8") if rt_path.exists() else ""
    old_servers = _extract_proxy_servers(old_text)
    RuntimeBackend(paths).render_runtime()
    new_text = rt_path.read_text(encoding="utf-8") if rt_path.exists() else ""
    new_servers = _extract_proxy_servers(new_text)
    servers_changed = bool(old_servers and new_servers and old_servers != new_servers)
    memory_drift_104 = _mihomo_in_memory_using_stale_104(paths, new_servers)
    if servers_changed or was_stale or memory_drift_104:
        recovering_from_104 = memory_drift_104 or any(
            str(old_ip).startswith("104.") and not str(new_servers.get(name, "")).startswith("104.")
            for name, old_ip in old_servers.items()
        )
        if not recovering_from_104 and has_any_inflight_ai_connection(paths):
            return False
        return process.reload_if_running(rt_path)
    if (
        not was_stale
        and old_text
        and new_text
        and old_text != new_text
        and is_only_ai_group_order_change(old_text, new_text)
    ):
        process.mark_runtime_applied(rt_path)
    return False


def _resolve_healthy_ws_cdn_ip(domain: str, port: int, sni: str) -> str | None:
    """返回当前最优的可完成 TLS 握手的健康 CDN Anycast IP。"""
    healthy = _resolve_healthy_ws_cdn_ips(domain, port, sni)
    return healthy[0] if healthy else None


def _tune_anytls_idle_sessions(proxies: list | None) -> None:
    """放宽 anytls 节点的短空闲会话回收（如订阅默认的 30s），减少 AI 工具执行/长思考间隙冷重连抖动。"""
    if not isinstance(proxies, list):
        return
    for proxy in proxies:
        if not isinstance(proxy, dict):
            continue
        if str(proxy.get("type") or "").strip().lower() != "anytls":
            continue
        raw_timeout = proxy.get("idle-session-timeout")
        if isinstance(raw_timeout, int) and not isinstance(raw_timeout, bool) and 0 < raw_timeout < 120:
            proxy["idle-session-timeout"] = 120
        raw_check = proxy.get("idle-session-check-interval")
        if isinstance(raw_check, int) and not isinstance(raw_check, bool) and 0 < raw_check < 60:
            proxy["idle-session-check-interval"] = 60


def _optimize_ws_cdn_servers(
    proxies: list | None,
    *,
    probe_tls: bool = False,
    paths: AppPaths | None = None,
) -> None:
    """将 443 端口 Cloudflare WebSocket 节点的拥塞共享入口域名替换为节点独立 ws-opts.headers.Host，
    并在启用 probe_tls 时自动剔除 TLS 黑洞 IP、将健康 Anycast IP 钉选到各 WebSocket 节点。
    """
    if not isinstance(proxies, list):
        return
    if probe_tls:
        with _WS_CACHE_LOCK:
            _WS_TLS_PROBE_CACHE.clear()
            _WS_CDN_IP_RANK_CACHE.clear()
    for proxy in proxies:
        if not isinstance(proxy, dict):
            continue
        if str(proxy.get("network") or "").strip().lower() != "ws":
            continue
        try:
            port = int(proxy.get("port") or 0)
        except (TypeError, ValueError):
            continue
        if port != 443:
            continue
        server = str(proxy.get("server") or "").strip()
        sni = str(proxy.get("servername") or proxy.get("sni") or "").strip().lower()
        ws_opts = proxy.get("ws-opts")
        headers = ws_opts.get("headers") if isinstance(ws_opts, dict) else None
        ws_host = str(
            (headers.get("Host") or headers.get("host") or "") if isinstance(headers, dict) else ""
        ).strip()
        if not server or not sni or not ws_host:
            continue
        if ws_host.lower() != server.lower() and ws_host.lower().endswith("." + sni):
            proxy["server"] = ws_host
        if probe_tls:
            target_domain = str(proxy.get("server") or "")
            healthy_ips = _resolve_healthy_ws_cdn_ips(
                target_domain,
                port,
                sni,
                paths=paths,
                extra_domains=(server,) if server and server.lower() != target_domain.lower() else (),
            )
            if healthy_ips:
                proxy["server"] = healthy_ips[0]


OPENAI_CLOUDFLARE_ANYCAST_IP = "172.64.155.209"
OPENAI_DIRECT_HOSTS: dict[str, str] = {
    "chatgpt.com": OPENAI_CLOUDFLARE_ANYCAST_IP,
    "*.chatgpt.com": OPENAI_CLOUDFLARE_ANYCAST_IP,
    "+.chatgpt.com": OPENAI_CLOUDFLARE_ANYCAST_IP,
    "api.openai.com": OPENAI_CLOUDFLARE_ANYCAST_IP,
    "auth.openai.com": OPENAI_CLOUDFLARE_ANYCAST_IP,
}


def _inject_openai_cloudflare_hosts(data: dict) -> None:
    """将 OpenAI / ChatGPT 域名固定映射到真实 Cloudflare Anycast IPv4，并为 VLESS 节点开启 ip-version: ipv4。

    部分机场（如 CyberGuard 的 1X WebSocket / 落地节点）在服务端内置了故障的 DNS 解锁劫持，
    当 mihomo 以域名（AtypDomainName: chatgpt.com）拨号时会被落地机劫持到超时的解锁中转 IP，
    导致 TLS ClientHello 卡死（_ssl.c:999: The handshake operation timed out）；
    而在本地通过 hosts + ip-version: ipv4 将目标解析为真实 Cloudflare Anycast IP（172.64.155.209）
    并以 AtypIPv4 发起连接（TLS SNI 仍保持 chatgpt.com），即可绕过故障的远端 DNS 劫持直连 Cloudflare 边缘。
    """
    hosts = data.get("hosts")
    if not isinstance(hosts, dict):
        hosts = {}
    for domain, ip in OPENAI_DIRECT_HOSTS.items():
        hosts.setdefault(domain, ip)
    data["hosts"] = hosts
    dns = data.get("dns")
    if isinstance(dns, dict):
        dns.setdefault("use-hosts", True)
    proxies = data.get("proxies")
    if isinstance(proxies, list):
        for proxy in proxies:
            if isinstance(proxy, dict) and str(proxy.get("type") or "").strip().lower() == "vless":
                proxy.setdefault("ip-version", "ipv4")


def _chinamax_fallback_paths() -> list[Path]:
    """ChinaMax.yml 离线数据源候选路径（包内数据 → 仓库根目录）。"""
    return [
        Path(__file__).resolve().parents[1] / "data" / "ruleset" / "ChinaMax.yml",
        Path(__file__).resolve().parents[3] / "ruleset" / "ChinaMax.yml",
    ]


def _ensure_chinamax_ruleset(data_dir: Path) -> Path:
    """确保 data_dir/ruleset/ChinaMax.yml 存在，防止全新 CPROXY_DATA_DIR 上 mihomo 启动失败。"""
    target = data_dir / "ruleset" / "ChinaMax.yml"
    try:
        if target.is_file() and target.stat().st_size > 0:
            return target
    except OSError:
        pass
    for src in _chinamax_fallback_paths():
        try:
            if src.is_file() and src.stat().st_size > 0:
                atomic_write_bytes(target, src.read_bytes(), mode=0o644)
                return target
        except OSError:
            continue
    atomic_write_text(target, "payload: []\n", mode=0o644)
    return target


class RuntimeBackend:
    def __init__(self, paths: AppPaths):
        self.paths = paths

    def mixed_port(self) -> int:
        for candidate in (runtime_file(self.paths), config_file(self.paths)):
            if not candidate.exists():
                continue
            try:
                data = yaml.safe_load(candidate.read_text(encoding="utf-8")) or {}
            except Exception:
                continue
            if isinstance(data, dict):
                port = data.get("mixed-port") or data.get("port")
                if isinstance(port, int) and port > 0:
                    return port
        return 7890

    def get_groups(self) -> dict[str, ProxyGroup]:
        path = runtime_file(self.paths)
        if not path.exists():
            raise FileNotFoundError(f"runtime config not found: {path}")

        with path.open("r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}

        groups: dict[str, ProxyGroup] = {}
        for item in data.get("proxy-groups", []):
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if not name:
                continue
            proxies = [str(proxy) for proxy in item.get("proxies", [])]
            groups[str(name)] = ProxyGroup(
                name=str(name),
                type=str(item.get("type", "")),
                current=proxies[0] if proxies else "-",
                candidates=proxies,
                source="runtime",
            )
        return groups

    def render_runtime(self) -> Path:
        source_path = config_file(self.paths)
        target_path = runtime_file(self.paths)

        with source_path.open("r", encoding="utf-8") as fh:
            raw_data = yaml.load(fh, Loader=_YamlLoader)
        if raw_data is None:
            data: dict = {}
        elif isinstance(raw_data, dict):
            data = raw_data
        else:
            raise ValueError(f"配置文件格式无效（顶层必须是 YAML 映射）: {source_path}")

        _sanitize_dns_fallback_filter(data)
        _tune_anytls_idle_sessions(data.get("proxies"))
        _optimize_ws_cdn_servers(
            data.get("proxies"),
            probe_tls=not bool(os.environ.get("PYTEST_CURRENT_TEST")),
            paths=self.paths,
        )
        _inject_openai_cloudflare_hosts(data)

        # 若 dns.ipv6 关闭（或未显式开启），同步关闭顶层 ipv6，防止 mihomo 出站拨号对双栈 Cloudflare
        # 优选域名尝试连接不可达的 IPv6 地址（[2606:4700:...]:443 network is unreachable）拖慢建连。
        if not (isinstance(data.get("dns"), dict) and data["dns"].get("ipv6") is True):
            data["ipv6"] = False

        # 关闭 tcp-concurrent：避免出站拨号前先在本机跑 DNS（223.5.5.5 + 1.1.1.1/8.8.8.8 fallback）
        # 造成每次新建 TLS 连接卡顿 4~5s，或把经默认池解析出的日本/香港边缘 IP 喂给韩国/新加坡 AI 节点。
        data["tcp-concurrent"] = False

        # 每个连接都查找发起进程，供 /connections API 与流量统计按进程归因
        if not data.get("find-process-mode"):
            data["find-process-mode"] = "always"

        # 开启 15s TCP Keep-Alive（mihomo 默认 KeepAliveIdle/Interval 为 0，会退回内核默认 7200s），
        # 防止 agy / codex 在本地执行工具或等待用户输入（15~60s 空闲）期间连接被沿途 NAT/网关静默回收。
        data["disable-keep-alive"] = False
        if not data.get("keep-alive-idle"):
            data["keep-alive-idle"] = 15
        if not data.get("keep-alive-interval"):
            data["keep-alive-interval"] = 15

        rule_providers = data.get("rule-providers")
        if not isinstance(rule_providers, dict):
            rule_providers = {}
        if "ChinaMax" not in rule_providers:
            rule_providers["ChinaMax"] = dict(CHINAMAX_PROVIDER)
        data["rule-providers"] = rule_providers
        chinamax_cfg = rule_providers.get("ChinaMax")
        if (
            isinstance(chinamax_cfg, dict)
            and str(chinamax_cfg.get("type") or "").lower() == "file"
            and str(chinamax_cfg.get("path") or "").lstrip("./") == "ruleset/ChinaMax.yml"
        ):
            _ensure_chinamax_ruleset(self.paths.data_dir)

        secret = APIBackend(self.paths).api_secret()
        if secret:
            data["secret"] = secret
        for key in SECRET_PROVIDER_KEYS:
            data.pop(key, None)

        groups = data.get("proxy-groups") or []
        if not isinstance(groups, list):
            raise ValueError("proxy-groups 必须是列表")

        from ..services.ban import filter_unbanned_nodes, load_active_bans

        active_bans = load_active_bans(self.paths)
        group_map = {group["name"]: group for group in groups if isinstance(group, dict) and group.get("name")}
        extra_names = _extra_subscription_names(data)
        region_nodes = _collect_ai_region_nodes(data.get("proxies"), group_map, extra_names)
        us_proxies = filter_unbanned_nodes(region_nodes["US"], active_bans, keep_fallback=True)
        sg_proxies = filter_unbanned_nodes(region_nodes["SG"], active_bans, keep_fallback=True)
        jp_proxies = filter_unbanned_nodes(region_nodes["JP"], active_bans, keep_fallback=False)
        kr_proxies = filter_unbanned_nodes(region_nodes["KR"], active_bans, keep_fallback=False)
        gb_proxies = filter_unbanned_nodes(region_nodes["GB"], active_bans, keep_fallback=False)
        tw_proxies = filter_unbanned_nodes(region_nodes["TW"], active_bans, keep_fallback=False)
        fr_proxies = filter_unbanned_nodes(region_nodes["FR"], active_bans, keep_fallback=False)
        de_proxies = filter_unbanned_nodes(region_nodes["DE"], active_bans, keep_fallback=False)
        raw_max_mult = data.get("max-ai-multiplier")
        try:
            max_ai_mult = float(raw_max_mult) if raw_max_mult is not None else DEFAULT_MAX_AI_MULTIPLIER
        except (TypeError, ValueError):
            max_ai_mult = DEFAULT_MAX_AI_MULTIPLIER

        gemini_prefer = data.get("ai-gemini-prefer")
        if not isinstance(gemini_prefer, list):
            gemini_prefer = []
        gemini_order = _load_ai_gemini_order(self.paths)
        gemini_leaves = _collect_gemini_nodes(data.get("proxies"), group_map, extra_names, gemini_prefer)
        gemini_leaves = filter_unbanned_nodes(gemini_leaves, active_bans, keep_fallback=True)
        # 兼容偏科机场：缺少 US 或 SG 任一地区（或仅含日/韩/台/欧节点）时，优雅借用其它可用 AI 地区池兜底
        fallback_ai_pool = list(us_proxies or sg_proxies or jp_proxies or kr_proxies or gb_proxies or gemini_leaves)
        if not us_proxies and fallback_ai_pool:
            us_proxies = list(fallback_ai_pool)
        if not sg_proxies and fallback_ai_pool:
            sg_proxies = list(sg_proxies or jp_proxies or kr_proxies or gb_proxies or us_proxies)
        if not us_proxies or not sg_proxies:
            raise ValueError("未找到美国或新加坡节点，无法生成 AI 出口")
        if not gemini_leaves:
            # 订阅缺少韩/台/欧等优选区时，退回日美新，避免 render 直接失败
            gemini_leaves = list(jp_proxies) + list(us_proxies) + list(sg_proxies)
        raw_extra_gemini = _collect_extra_ai_nodes(data.get("proxies"), group_map, extra_names, AI_GEMINI_REGION_ORDER)
        if not raw_extra_gemini:
            raw_extra_gemini = _collect_extra_ai_nodes(data.get("proxies"), group_map, extra_names, ("SG", "JP", "US"))
        extra_gemini_nodes = filter_unbanned_nodes(
            raw_extra_gemini,
            active_bans,
            keep_fallback=False,
        )
        proxy_by_name = _proxy_map(data.get("proxies"))
        gemini_proxies = _order_manual_candidates(
            gemini_leaves, gemini_prefer, gemini_order, max_mult=max_ai_mult, proxy_map=proxy_by_name
        ) + _deprioritize_high_multiplier(
            [n for n in extra_gemini_nodes if n not in gemini_leaves], max_mult=max_ai_mult
        )
        from ..services.probe import is_claude_blocked, is_gemini_geo_blocked

        prefer_set = {str(p) for p in gemini_prefer if p}
        non_geo_blocked_gemini = [
            n for n in gemini_proxies if n in prefer_set or not is_gemini_geo_blocked(n, self.paths)
        ]
        geo_blocked_gemini = [
            n for n in gemini_proxies if n not in prefer_set and is_gemini_geo_blocked(n, self.paths)
        ]
        if non_geo_blocked_gemini and geo_blocked_gemini:
            gemini_proxies = non_geo_blocked_gemini + geo_blocked_gemini

        claude_prefer = data.get("ai-claude-prefer")
        if not isinstance(claude_prefer, list):
            claude_prefer = []
        claude_order = _load_ai_claude_order(self.paths)
        claude_leaves = _collect_claude_nodes(data.get("proxies"), group_map, extra_names, claude_prefer)
        claude_leaves = filter_unbanned_nodes(claude_leaves, active_bans, keep_fallback=True)
        if not claude_leaves:
            claude_leaves = list(us_proxies) + list(jp_proxies) + list(sg_proxies)
        raw_extra_claude = _collect_extra_ai_nodes(
            data.get("proxies"), group_map, extra_names, AI_CLAUDE_REGION_ORDER
        )
        extra_claude_nodes = filter_unbanned_nodes(
            raw_extra_claude,
            active_bans,
            keep_fallback=False,
        )
        claude_proxies = _order_manual_candidates(
            claude_leaves, claude_prefer, claude_order, max_mult=max_ai_mult, proxy_map=proxy_by_name
        ) + _deprioritize_high_multiplier(
            [n for n in extra_claude_nodes if n not in claude_leaves], max_mult=max_ai_mult
        )
        non_blocked_claude = [n for n in claude_proxies if not is_claude_blocked(n, self.paths)]
        blocked_claude = [n for n in claude_proxies if is_claude_blocked(n, self.paths)]
        if non_blocked_claude and blocked_claude:
            claude_proxies = non_blocked_claude + blocked_claude

        groups = _drop_named_groups(groups, set(EMOJI_REGION_GROUPS))
        group_map = {group["name"]: group for group in groups if isinstance(group, dict) and group.get("name")}

        # AI-MANUAL 是 fallback：固定节点挂掉后 mihomo 自动切到列表下一个存活节点，
        # 列表顺序即兜底优先级——按「用户钉选 → 实测稳定度 → 静态地区」排。
        # 附加机场 AI 地区节点排在主机场节点之后作跨供应商热备，AI-AUTO 垫底作最终兜底。
        manual_prefer = data.get("ai-manual-prefer")
        if not isinstance(manual_prefer, list):
            manual_prefer = []
        manual_order = _load_ai_manual_order(self.paths)
        us_ordered = _order_manual_candidates(
            us_proxies, manual_prefer, manual_order, max_mult=max_ai_mult, proxy_map=proxy_by_name
        )
        sg_ordered = _order_manual_candidates(
            sg_proxies, manual_prefer, manual_order, max_mult=max_ai_mult, proxy_map=proxy_by_name
        )
        manual_leaves: list[str] = []
        for pool in (
            us_proxies,
            jp_proxies,
            sg_proxies,
            kr_proxies,
            gb_proxies,
            tw_proxies,
            fr_proxies,
            de_proxies,
        ):
            for node_name in pool:
                if node_name not in manual_leaves:
                    manual_leaves.append(node_name)
        manual_leaves = _prefer_non_iepl_nodes(manual_leaves, _proxy_map(data.get("proxies")))
        extra_manual_nodes = filter_unbanned_nodes(
            _collect_extra_ai_nodes(
                data.get("proxies"),
                group_map,
                extra_names,
                ("US", "JP", "SG", "KR", "GB", "TW", "FR", "DE"),
            ),
            active_bans,
            keep_fallback=False,
        )
        manual_ordered = _order_manual_candidates(
            manual_leaves, manual_prefer, manual_order, max_mult=max_ai_mult, proxy_map=proxy_by_name
        )
        manual_candidates = (
            manual_ordered
            + _deprioritize_high_multiplier(
                [n for n in extra_manual_nodes if n not in manual_ordered], max_mult=max_ai_mult
            )
            + [AI_AUTO_GROUP]
        )

        from ..services.h2_keepalive import DEFAULT_KEEPALIVE_PORT, is_h2_keepalive_running

        h2_keepalive_active = is_h2_keepalive_running(self.paths.state_dir)

        # 互质错峰测速间隔：避免多个 fallback 组在同一毫秒并发测速同一节点引发队尾超时与误切换
        ai_groups: list[dict] = [
            {"name": AI_US_GROUP, "type": "fallback", "proxies": us_ordered, "url": TEST_URL, "interval": 283},
            {"name": AI_SG_GROUP, "type": "fallback", "proxies": sg_ordered, "url": TEST_URL, "interval": 293},
            {"name": AI_AUTO_GROUP, "type": "fallback", "proxies": [AI_US_GROUP, AI_SG_GROUP], "url": TEST_URL, "interval": 307},
            {"name": AI_MANUAL_GROUP, "type": "fallback", "proxies": manual_candidates, "url": TEST_URL, "interval": 300},
            {
                "name": AI_GEMINI_GROUP,
                "type": "fallback",
                "proxies": gemini_proxies,
                "url": GEMINI_TEST_URL,
                "interval": 60,
                "lazy": False,
                "max-failed-times": 1,
                "expected-status": 204,
            },
            {
                "name": AI_CLAUDE_GROUP,
                "type": "fallback",
                "proxies": claude_proxies,
                "url": TEST_URL,
                "interval": 120,
                "lazy": False,
                "max-failed-times": 2,
                "expected-status": 204,
            },
        ]
        if h2_keepalive_active:
            ai_groups.extend(
                [
                    {
                        "name": AI_MANUAL_KEEPALIVE_GROUP,
                        "type": "fallback",
                        "proxies": ["H2-KEEPALIVE", AI_MANUAL_GROUP],
                        "url": KEEPALIVE_TEST_URL,
                        "interval": 15,
                        "lazy": False,
                    },
                    {
                        "name": AI_GEMINI_KEEPALIVE_GROUP,
                        "type": "fallback",
                        "proxies": ["H2-KEEPALIVE", AI_GEMINI_GROUP],
                        "url": KEEPALIVE_TEST_URL,
                        "interval": 15,
                        "lazy": False,
                    },
                    {
                        "name": AI_CLAUDE_KEEPALIVE_GROUP,
                        "type": "fallback",
                        "proxies": ["H2-KEEPALIVE", AI_CLAUDE_GROUP],
                        "url": KEEPALIVE_TEST_URL,
                        "interval": 15,
                        "lazy": False,
                    },
                ]
            )

        managed_names = {
            AI_MANUAL_GROUP,
            AI_AUTO_GROUP,
            AI_US_GROUP,
            AI_SG_GROUP,
            AI_GEMINI_GROUP,
            AI_CLAUDE_GROUP,
            AI_MANUAL_KEEPALIVE_GROUP,
            AI_GEMINI_KEEPALIVE_GROUP,
            AI_CLAUDE_KEEPALIVE_GROUP,
        }
        filtered_groups = [group for group in groups if not (isinstance(group, dict) and group.get("name") in managed_names)]

        insert_after = None
        for idx, group in enumerate(filtered_groups):
            if isinstance(group, dict) and group.get("name") in {"Auto", "SSRDOG"}:
                insert_after = idx
                break

        if insert_after is None:
            filtered_groups = ai_groups + filtered_groups
        else:
            filtered_groups = filtered_groups[: insert_after + 1] + ai_groups + filtered_groups[insert_after + 1 :]

        raw_proxies = data.get("proxies")
        if isinstance(raw_proxies, list):
            raw_proxies = [
                p for p in raw_proxies if not (isinstance(p, dict) and p.get("name") == "H2-KEEPALIVE")
            ]
            if h2_keepalive_active:
                raw_proxies.append(
                    {
                        "name": "H2-KEEPALIVE",
                        "type": "http",
                        "server": "127.0.0.1",
                        "port": DEFAULT_KEEPALIVE_PORT,
                    }
                )
            data["proxies"] = raw_proxies

        browser_exclusions = (
            "(OR,((PROCESS-NAME,chrome),(PROCESS-NAME,chrome.exe),(PROCESS-NAME,google-chrome),"
            "(PROCESS-NAME,chromium),(PROCESS-NAME,msedge.exe),(PROCESS-NAME,firefox),"
            "(PROCESS-NAME,firefox.exe),(PROCESS-NAME,brave),(PROCESS-NAME,brave.exe)))"
        )
        h2_keepalive_rule = (
            "AND,((OR,((DOMAIN,daily-cloudcode-pa.googleapis.com),(DOMAIN,aicode.googleapis.com))),"
            f"(NETWORK,TCP),(NOT,((IN-TYPE,SOCKS5)))),{AI_GEMINI_KEEPALIVE_GROUP}"
        )
        codex_keepalive_rule = (
            "AND,((OR,((DOMAIN,chatgpt.com),(DOMAIN,ws.chatgpt.com),(DOMAIN,api.openai.com))),(NETWORK,TCP),"
            f"(OR,((IN-TYPE,HTTP),(IN-TYPE,TUN))),(NOT,({browser_exclusions}))),{AI_MANUAL_KEEPALIVE_GROUP}"
        )
        claude_keepalive_rule = (
            "AND,((DOMAIN,api.anthropic.com),(NETWORK,TCP),"
            f"(OR,((IN-TYPE,HTTP),(IN-TYPE,TUN))),(NOT,({browser_exclusions}))),{AI_CLAUDE_KEEPALIVE_GROUP}"
        )
        # 大流量开发下载源、国产大模型 API 与本机/局域网直连：必须排在 PROCESS-NAME,agy/codex 之前，
        # 避免 TUN/透明代理下 agy/codex 访问国产模型、PyPI/npm 或局域网 MCP 被误劫持进 AI-MANUAL
        bulk_download_direct = [
            "DOMAIN-SUFFIX,pytorch.org,DIRECT",
            "DOMAIN-SUFFIX,pypi.org,DIRECT",
            "DOMAIN-SUFFIX,pythonhosted.org,DIRECT",
            "DOMAIN-SUFFIX,npmjs.org,DIRECT",
            "DOMAIN-SUFFIX,npmmirror.com,DIRECT",
            "DOMAIN-SUFFIX,moonshot.cn,DIRECT",
            "DOMAIN-SUFFIX,minimaxi.com,DIRECT",
            "DOMAIN-SUFFIX,minimax.io,DIRECT",
            "DOMAIN-SUFFIX,deepseek.com,DIRECT",
            "DOMAIN-SUFFIX,dashscope.aliyuncs.com,DIRECT",
        ]
        lan_direct_rules = [
            "IP-CIDR,127.0.0.0/8,DIRECT,no-resolve",
            "IP-CIDR,10.0.0.0/8,DIRECT,no-resolve",
            "IP-CIDR,172.16.0.0/12,DIRECT,no-resolve",
            "IP-CIDR,192.168.0.0/16,DIRECT,no-resolve",
            "IP-CIDR6,::1/128,DIRECT,no-resolve",
            "IP-CIDR6,fc00::/7,DIRECT,no-resolve",
            "IP-CIDR6,fe80::/10,DIRECT,no-resolve",
        ]
        ai_rules = [
            # Google / Gemini / Antigravity —— 必须排在 PROCESS-NAME,agy 之前，
            # 否则 agy 全部出站被 AI-MANUAL（美日新）吃掉，Gemini 仍 400。
            # 精确子域不够：agy 实际打 daily-cloudcode-pa.googleapis.com、
            # oauth2.googleapis.com、antigravity.google、antigravity-unleash.goog。
            f"DOMAIN-SUFFIX,google.com,{AI_GEMINI_GROUP}",
            # 拦截 Google Clearcut 客户端遥测大包上传（可通过 config.yaml `block-google-clearcut: false` 关闭）
            *(["DOMAIN,play.googleapis.com,REJECT"] if bool(data.get("block-google-clearcut", True)) else []),
            *([h2_keepalive_rule] if h2_keepalive_active else []),
            f"DOMAIN-SUFFIX,googleapis.com,{AI_GEMINI_GROUP}",
            f"DOMAIN-SUFFIX,googleusercontent.com,{AI_GEMINI_GROUP}",
            f"DOMAIN-SUFFIX,gstatic.com,{AI_GEMINI_GROUP}",
            f"DOMAIN-SUFFIX,google.dev,{AI_GEMINI_GROUP}",
            f"DOMAIN-SUFFIX,appspot.com,{AI_GEMINI_GROUP}",
            f"DOMAIN-KEYWORD,antigravity,{AI_GEMINI_GROUP}",
            f"DOMAIN-KEYWORD,gemini,{AI_GEMINI_GROUP}",
            f"DOMAIN-SUFFIX,goog,{AI_GEMINI_GROUP}",
            # Anthropic / Claude Code —— 必须排在 PROCESS-NAME,agy/codex 之前，
            # 避免 agy/codex 访问 Anthropic/Claude 时被进程规则抢占到 AI-MANUAL
            *([claude_keepalive_rule] if h2_keepalive_active else []),
            f"DOMAIN-SUFFIX,anthropic.com,{AI_CLAUDE_GROUP}",
            f"DOMAIN-SUFFIX,claude.ai,{AI_CLAUDE_GROUP}",
            f"DOMAIN-SUFFIX,claude.com,{AI_CLAUDE_GROUP}",
            f"DOMAIN-SUFFIX,claudeusercontent.com,{AI_CLAUDE_GROUP}",
            *([codex_keepalive_rule] if h2_keepalive_active else []),
            *bulk_download_direct,
            *lan_direct_rules,
            # agy / codex / ChatGPT 非专属域名出站仍走通用 AI 出口；
            # 热更新后旧会话的二进制名变成 agy.<timestamp>.old，用正则一并兜底
            f"PROCESS-NAME,agy,{AI_MANUAL_GROUP}",
            f"PROCESS-NAME,agy.exe,{AI_MANUAL_GROUP}",
            f"PROCESS-NAME-REGEX,^agy\\.[0-9]+\\.old,{AI_MANUAL_GROUP}",
            f"PROCESS-NAME-REGEX,^agy\\.exe\\.[0-9]+\\.old,{AI_MANUAL_GROUP}",
            f"PROCESS-NAME,codex,{AI_MANUAL_GROUP}",
            f"PROCESS-NAME,codex.exe,{AI_MANUAL_GROUP}",
            f"PROCESS-NAME,ChatGPT.exe,{AI_MANUAL_GROUP}",
            # OpenAI
            f"DOMAIN-SUFFIX,openai.com,{AI_MANUAL_GROUP}",
            f"DOMAIN-SUFFIX,chatgpt.com,{AI_MANUAL_GROUP}",
            f"DOMAIN-SUFFIX,oaistatic.com,{AI_MANUAL_GROUP}",
            f"DOMAIN-SUFFIX,oaiusercontent.com,{AI_MANUAL_GROUP}",
            f"DOMAIN-SUFFIX,chatgpt.livekit.cloud,{AI_MANUAL_GROUP}",
            f"DOMAIN-SUFFIX,host.livekit.cloud,{AI_MANUAL_GROUP}",
            f"DOMAIN-SUFFIX,turn.livekit.cloud,{AI_MANUAL_GROUP}",
            f"DOMAIN,openai-api.arkoselabs.com,{AI_MANUAL_GROUP}",
            f"DOMAIN-SUFFIX,client-api.arkoselabs.com,{AI_MANUAL_GROUP}",
            f"DOMAIN-SUFFIX,featuregates.org,{AI_MANUAL_GROUP}",
            f"DOMAIN-SUFFIX,api.statsig.com,{AI_MANUAL_GROUP}",
            f"DOMAIN-SUFFIX,events.statsigapi.net,{AI_MANUAL_GROUP}",
            f"DOMAIN-SUFFIX,openaiapi-site.azureedge.net,{AI_MANUAL_GROUP}",
            f"DOMAIN-SUFFIX,openaicom.imgix.net,{AI_MANUAL_GROUP}",
            f"DOMAIN,openaicomproductionae4b.blob.core.windows.net,{AI_MANUAL_GROUP}",
            f"DOMAIN,production-openaicom-storage.azureedge.net,{AI_MANUAL_GROUP}",
            f"DOMAIN,openaicom-api-bdcpf8c6d2e9atf6.z01.azurefd.net,{AI_MANUAL_GROUP}",
            f"DOMAIN,chat.openai.com.cdn.cloudflare.net,{AI_MANUAL_GROUP}",
            f"DOMAIN-SUFFIX,sora.com,{AI_MANUAL_GROUP}",
            f"DOMAIN,cdn.auth0.com,{AI_MANUAL_GROUP}",
            # xAI / Meta AI / Azure OpenAI / GitHub Copilot
            f"DOMAIN-SUFFIX,x.ai,{AI_MANUAL_GROUP}",
            f"DOMAIN-SUFFIX,grok.com,{AI_MANUAL_GROUP}",
            f"DOMAIN-SUFFIX,meta.ai,{AI_MANUAL_GROUP}",
            f"DOMAIN-SUFFIX,llama.com,{AI_MANUAL_GROUP}",
            f"DOMAIN-SUFFIX,meta.com,{AI_MANUAL_GROUP}",
            f"DOMAIN-SUFFIX,openai.azure.com,{AI_MANUAL_GROUP}",
            f"DOMAIN-SUFFIX,githubcopilot.com,{AI_MANUAL_GROUP}",
        ]
        mainland_direct = ["GEOIP,CN,DIRECT,no-resolve"]
        rules = data.get("rules") or []

        from ..services.rules import load_custom_rules

        match_grp = _match_group_name(rules)
        user_custom_rules = [
            entry.format_mihomo_rule(match_group=match_grp or "DIRECT")
            for entry in load_custom_rules(self.paths)
        ]

        # 订阅自带或历史遗留的有害/失效规则，重渲染时移除
        stale_rules = {
            # Cursor 后端国内无法直连，删除后回落 MATCH 走代理
            "DOMAIN-SUFFIX,cursor.sh,DIRECT",
            # 被墙域名直连导致浏览器安全浏览反复超时，删除后回落 MATCH 走代理
            "DOMAIN,safebrowsing.googleapis.com,DIRECT",
            # 裸 GEOIP / 裸 ChinaMax 会强制域名真实解析（首连延迟 + DNS 泄漏），
            # 末尾 no-resolve 版本已兜底
            "GEOIP,CN,DIRECT",
            "RULE-SET,ChinaMax,DIRECT",
            "AND,((DOMAIN,daily-cloudcode-pa.googleapis.com),(IN-TYPE,HTTP)),H2-KEEPALIVE",
            "AND,((DOMAIN,daily-cloudcode-pa.googleapis.com),(NOT,((IN-TYPE,SOCKS5)))),H2-KEEPALIVE",
            "AND,((OR,((DOMAIN,chatgpt.com),(DOMAIN,ws.chatgpt.com))),(NETWORK,TCP),(OR,((IN-TYPE,HTTP),(IN-TYPE,TUN)))),H2-KEEPALIVE",
            # 旧版曾将 Anthropic/Claude 归入 AI-MANUAL，现独立至 AI-CLAUDE，热重载时清理残留死规则
            f"DOMAIN-SUFFIX,anthropic.com,{AI_MANUAL_GROUP}",
            f"DOMAIN-SUFFIX,claude.ai,{AI_MANUAL_GROUP}",
            f"DOMAIN-SUFFIX,claude.com,{AI_MANUAL_GROUP}",
            f"DOMAIN-SUFFIX,claudeusercontent.com,{AI_MANUAL_GROUP}",
            # Cloudflare 验证由所有网站共享，不能全局绑死 AI 出口；AI 桌面/CLI 进程已有专属规则
            f"DOMAIN-SUFFIX,challenges.cloudflare.com,{AI_MANUAL_GROUP}",
            h2_keepalive_rule,
            codex_keepalive_rule,
            claude_keepalive_rule,
        }

        ip_rule_providers = frozenset(
            str(rp_name).strip().lower()
            for rp_name, rp_cfg in rule_providers.items()
            if (
                isinstance(rp_cfg, dict)
                and str(rp_cfg.get("behavior") or "").strip().lower() == "ipcidr"
            )
            or bool(re.search(r"(?:^|[-_])ip$", str(rp_name).strip().lower()))
        )
        geoip_cn_re = re.compile(r"^GEOIP,\s*cn,\s*DIRECT(?:\s*,\s*no-resolve)?$", re.IGNORECASE)
        normalized_rules = [_normalize_ip_cidr_rule(rule, ip_rule_providers) for rule in rules]
        clean_rules = [
            rule
            for rule in normalized_rules
            if rule not in user_custom_rules
            and rule not in ai_rules
            and not _is_ai_conflict_rule(rule)
            and rule not in stale_rules
            and not (isinstance(rule, str) and geoip_cn_re.match(rule.strip()))
            and rule != CHINAMAX_RULE
        ]

        # 用户自定义规则置顶，随后是已按优先级排好序的 AI / 直连规则（ai_rules 已含 bulk_download_direct 与 lan_direct_rules）
        front_rules = user_custom_rules + [r for r in ai_rules if r not in user_custom_rules]

        match_index = None
        for idx, rule in enumerate(clean_rules):
            if isinstance(rule, str) and rule.strip().upper().startswith(("MATCH,", "FINAL,")):
                match_index = idx
                break

        tail_rules = [CHINAMAX_RULE] + mainland_direct
        if match_index is None:
            clean_rules = front_rules + clean_rules + tail_rules
        else:
            clean_rules = front_rules + clean_rules[:match_index] + tail_rules + clean_rules[match_index:]

        group_map = {
            group["name"]: group
            for group in filtered_groups
            if isinstance(group, dict) and group.get("name")
        }
        _reshape_match_country_groups(data, filtered_groups, group_map)
        _sanitize_auto_groups(filtered_groups)

        data["proxy-groups"] = filtered_groups
        data["rules"] = clean_rules

        rendered = yaml.safe_dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        # 内容未变化时不重写也不留快照，避免定时任务把快照历史掏空
        if target_path.exists() and target_path.read_text(encoding="utf-8") == rendered:
            return target_path
        # 覆盖运行配置前自动留快照，供 cproxy rollback 回滚
        snapshot_file(self.paths, target_path, "runtime")
        atomic_write_text(target_path, rendered, mode=0o600)
        return target_path
