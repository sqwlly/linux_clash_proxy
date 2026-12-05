"""AI 策略组、场景 profile 与保活主机的单一真源注册表。

将原本散落在 runtime、probe、output、completion、flush、refresh、bundle、prompt、verge、
traffic 等模块中的 AI 策略组名与场景映射收敛到此处，避免新增 AI 出口（如 AI-CLAUDE）
时在周边模块遗漏而出现静默漂移。
"""

from __future__ import annotations

AI_MANUAL_GROUP = "AI-MANUAL"
AI_GEMINI_GROUP = "AI-GEMINI"
AI_CLAUDE_GROUP = "AI-CLAUDE"
AI_AUTO_GROUP = "AI-AUTO"
AI_US_GROUP = "AI-US"
AI_SG_GROUP = "AI-SG"

AI_MANUAL_KEEPALIVE_GROUP = "AI-MANUAL-KEEPALIVE"
AI_GEMINI_KEEPALIVE_GROUP = "AI-GEMINI-KEEPALIVE"
AI_CLAUDE_KEEPALIVE_GROUP = "AI-CLAUDE-KEEPALIVE"

AI_KEEPALIVE_GROUP_BY_EGRESS: dict[str, str] = {
    AI_MANUAL_GROUP: AI_MANUAL_KEEPALIVE_GROUP,
    AI_GEMINI_GROUP: AI_GEMINI_KEEPALIVE_GROUP,
    AI_CLAUDE_GROUP: AI_CLAUDE_KEEPALIVE_GROUP,
}

# 三条用户可见的主 AI 出口组（均可由 mihomo fallback 故障转移并允许手动切入）
AI_EGRESS_GROUPS: tuple[str, ...] = (
    AI_MANUAL_GROUP,
    AI_GEMINI_GROUP,
    AI_CLAUDE_GROUP,
)

# `cproxy flush --stale` 等运维命令看护的全部 AI 相关策略组
AI_MANAGED_GROUPS: tuple[str, ...] = (
    AI_MANUAL_GROUP,
    AI_GEMINI_GROUP,
    AI_CLAUDE_GROUP,
    AI_US_GROUP,
    AI_SG_GROUP,
)

# 允许 `cproxy switch` / shell 补全手动指定的 fallback 策略组
AI_SELECTABLE_FALLBACK_GROUPS: frozenset[str] = frozenset(AI_EGRESS_GROUPS)

# 策略组 → config.yaml 偏好键名
AI_PREFER_CONFIG_KEYS: dict[str, str] = {
    AI_MANUAL_GROUP: "ai-manual-prefer",
    AI_GEMINI_GROUP: "ai-gemini-prefer",
    AI_CLAUDE_GROUP: "ai-claude-prefer",
}

# 场景 profile → 默认探测/切换的目标策略组
AI_PROFILE_DEFAULT_GROUP: dict[str, str] = {
    "codex": AI_MANUAL_GROUP,
    "gemini": AI_GEMINI_GROUP,
    "claude": AI_CLAUDE_GROUP,
}

# 策略组人读短标签
AI_GROUP_LABELS: dict[str, str] = {
    AI_MANUAL_GROUP: "通用",
    AI_GEMINI_GROUP: "Gemini",
    AI_CLAUDE_GROUP: "Claude",
}

# 长连接抗断流优选（非 IEPL/IPLC 优先）覆盖的组与 profile
AI_NON_IEPL_GROUPS: frozenset[str] = frozenset(AI_EGRESS_GROUPS)
AI_NON_IEPL_PROFILES: frozenset[str] = frozenset({"codex", "gemini", "claude"})

# 本地 H2/WebSocket 保活网关服务的 AI 主机分组（供流量归因与 keepalive 共享）
CLOUDCODE_KEEPALIVE_HOSTS: frozenset[str] = frozenset(
    {"daily-cloudcode-pa.googleapis.com", "aicode.googleapis.com"}
)
OPENAI_KEEPALIVE_HOSTS: frozenset[str] = frozenset(
    {"chatgpt.com", "ws.chatgpt.com", "api.openai.com"}
)
CLAUDE_KEEPALIVE_HOSTS: frozenset[str] = frozenset({"api.anthropic.com"})
ALL_KEEPALIVE_HOSTS: frozenset[str] = (
    CLOUDCODE_KEEPALIVE_HOSTS | OPENAI_KEEPALIVE_HOSTS | CLAUDE_KEEPALIVE_HOSTS
)


def default_group_for_profile(profile: str) -> str:
    """根据 AI 场景 profile 返回默认目标策略组。"""
    return AI_PROFILE_DEFAULT_GROUP.get(str(profile or "").strip().lower(), AI_MANUAL_GROUP)


def should_prefer_non_iepl(group: str | None = None, profile: str | None = None) -> bool:
    """判断给定策略组或 AI profile 是否应启用非 IEPL 长连接抗断流优选。"""
    if group and group in AI_NON_IEPL_GROUPS:
        return True
    if profile and profile.strip().lower() in AI_NON_IEPL_PROFILES:
        return True
    return False
