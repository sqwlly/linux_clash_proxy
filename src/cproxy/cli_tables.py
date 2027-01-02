"""CLI ANSI 着色、区块标题与通用表格渲染原语。"""

from __future__ import annotations

import os
import sys
from functools import lru_cache

from .config import default_paths, read_config
from .textwidth import display_width as _display_width
from .textwidth import pad_left as _pad_left
from .textwidth import pad_right as _pad_right

ANSI_RESET = "\033[0m"
ANSI_BOLD = "\033[1m"
ANSI_DIM = "\033[2m"
ANSI_BLUE = "\033[34m"
ANSI_GREEN = "\033[32m"
ANSI_YELLOW = "\033[33m"
ANSI_RED = "\033[31m"
ANSI_CYAN = "\033[36m"
ANSI_MAGENTA = "\033[35m"

POSITIVE_STATUSES = {"正常", "运行中", "可访问", "已就绪", "已启用"}
WARNING_STATUSES = {"部分异常", "待刷新", "未知"}
NEGATIVE_STATUSES = {"失败", "异常", "未运行", "不可访问"}

STATUS_ICONS = {
    "正常": "✓",
    "运行中": "●",
    "可访问": "✓",
    "已就绪": "✓",
    "已启用": "✓",
    "部分异常": "!",
    "待刷新": "!",
    "未知": "?",
    "失败": "✗",
    "异常": "✗",
    "未运行": "○",
    "不可访问": "✗",
}

_SECTION_RULE_WIDTH = 36
_TABLE_GUTTER = "  "
_KV_GUTTER = 4
TableCell = tuple[str, tuple[str, ...]]

@lru_cache(maxsize=1)
def _output_config() -> dict:
    try:
        return read_config(default_paths())
    except Exception:
        return {}

def _truthy(value: object) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "on"}

def _falsey(value: object) -> bool:
    return str(value).strip().lower() in {"0", "false", "no", "off"}

def _color_mode() -> str:
    env_mode = os.environ.get("CPROXY_COLOR")
    if env_mode:
        normalized = env_mode.strip().lower()
        if normalized in {"auto", "always", "never"}:
            return normalized

    if os.environ.get("FORCE_COLOR") == "1":
        return "always"
    if os.environ.get("NO_COLOR"):
        return "never"

    config = _output_config()
    if "output-color" in config:
        config_mode = str(config.get("output-color")).strip().lower()
        if config_mode in {"auto", "always", "never"}:
            return config_mode

    # 如果配置中未显式声明 output-color，在 CLI 侧保持更保守行为：
    # 无图标输出时按 auto（TTY 自动），有图标时默认恢复为 always，兼容之前的开箱即用体验。
    if _icons_enabled():
        return "always"

    return "auto"

def _color_enabled(stream: object | None = None) -> bool:
    """是否上色。`stream=None` 时按 stdout 判定（历史行为）；传 stderr 则按 stderr 判。

    门控规则（CPROXY_COLOR / NO_COLOR / FORCE_COLOR / config 的 output-color）
    仍由 `_color_mode()` 单点决定，这里只负责挑 TTY。
    """
    mode = _color_mode()
    if mode == "always":
        return True
    if mode == "never":
        return False
    target = sys.stdout if stream is None else stream
    isatty = getattr(target, "isatty", None)
    return bool(isatty()) if callable(isatty) else False

def _icons_enabled() -> bool:
    env_icons = os.environ.get("CPROXY_ICONS")
    if env_icons:
        if _truthy(env_icons):
            return True
        if _falsey(env_icons):
            return False

    config = _output_config()
    if "output-icons" not in config and os.environ.get("NO_COLOR"):
        return False

    config_icons = config.get("output-icons", False)
    if isinstance(config_icons, bool):
        return config_icons
    if _truthy(config_icons):
        return True
    if _falsey(config_icons):
        return False
    return False

def _style(text: object, *codes: str, stream: object | None = None) -> str:
    content = str(text)
    if not _color_enabled(stream) or not codes:
        return content
    return f"{''.join(codes)}{content}{ANSI_RESET}"

def print_error(message: object) -> None:
    """统一的 stderr 错误出口：整条着红，非 TTY / NO_COLOR 下逐字降级。

    整条包裹而非只染「错误: 」前缀是刻意的——测试断言
    `"错误: Mihomo API 不可访问" in stderr`，只染前缀会把 ANSI 复位码插进
    这个子串中间，反而打爆断言。
    """
    print(_style(message, ANSI_RED, stream=sys.stderr), file=sys.stderr)

def _section_title(title: str) -> str:
    return _style(title, ANSI_BOLD, ANSI_BLUE)

def _accent(text: object) -> str:
    return _style(text, ANSI_CYAN)

def _status_cell(text: str) -> tuple[str, tuple[str, ...]]:
    """状态文案 → 「带图标的文本 + 上色码」。

    文本与色码**分开**返回：表格要先把文本 pad 到列宽、再上色（见 `_render_table`），
    否则 ANSI 转义会掺进宽度计算。图标受 `_icons_enabled()` 门控（`NO_COLOR` 下
    同时关掉颜色与图标）。

    注：图标现在与文本同色（此前图标是无色、文本有色），属刻意的外观统一。
    """
    if text in POSITIVE_STATUSES:
        codes: tuple[str, ...] = (ANSI_GREEN,)
    elif text in WARNING_STATUSES:
        codes = (ANSI_YELLOW,)
    elif text in NEGATIVE_STATUSES:
        codes = (ANSI_RED,)
    else:
        codes = ()
    icon = STATUS_ICONS.get(text) if _icons_enabled() else None
    return (f"{icon} {text}" if icon else text), codes

def _status_label(text: str) -> str:
    label, codes = _status_cell(text)
    return _style(label, *codes)

def _section_heading(title: str, *, icon: str = "▸") -> str:
    """区块标题文本；图标随 `_icons_enabled()` 开关（沿用历史 legacy `proxy.sh` 的
    `section_label`，该脚本已于 2026-10-17 删除）。

    与 :func:`_section_title` 的分工：`_section_title` 只是“加粗蓝字”原语，也被
    通知类文本复用；本函数专用于**区块标题**，因此承载图标门控。
    """
    return _section_title(f"{icon} {title}" if _icons_enabled() else title)

def _section_rule() -> str:
    """标题下的细分隔线；配色与标题一致，NO_COLOR 下为普通横线。"""
    return _style("─" * _SECTION_RULE_WIDTH, ANSI_BLUE)

def _print_section(title: str, *, rule: bool = True) -> None:
    print(_section_heading(title))
    if rule:
        print(_section_rule())

def _table_widths(headers: list[str], rows: list[list[TableCell]]) -> list[int]:
    """逐列宽度（取表头与所有单元格文本的最大显示宽度）。"""
    return [
        max([_display_width(headers[i]), *(_display_width(row[i][0]) for row in rows)])
        for i in range(len(headers))
    ]

def _render_table(
    headers: list[str],
    rows: list[list[TableCell]],
    *,
    aligns: list[str] | None = None,
    widths: list[int] | None = None,
    grid: bool = False,
) -> None:
    """渲染列对齐的表格。

    单元格传**未着色文本 + 上色码**，pad 到列宽之后再上色——与
    `_render_traffic_table` 同一心法，ANSI 转义不会掺进宽度计算（CJK 走
    `display_width`）。`aligns` 逐列给 `"l"`/`"r"`，缺省全左；表头加粗。

    `grid=True` 时画出完整的行列分隔线（`│` 竖线 + 表头下与各行间的 `─` 横线，
    浅色），表宽相应变宽；缺省只用列间距，留给不需要视觉重量表的调用方。

    列宽完全由内容决定，不感知终端宽度：过窄的终端会折行，但不会丢信息。
    """
    if not rows:
        return
    aligns = aligns or ["l"] * len(headers)
    widths = widths if widths is not None else _table_widths(headers, rows)

    def cells_of(row: list[TableCell]) -> list[str]:
        out = []
        for (text, codes), width, align in zip(row, widths, aligns, strict=True):
            padded = _pad_left(text, width) if align == "r" else _pad_right(text, width)
            out.append(_style(padded, *codes))
        return out

    if grid:
        # 每列左右各留一空格，边框用浅色以免压过内容
        def grid_line(cells: list[str]) -> str:
            return _style("│ ", ANSI_DIM) + _style(" │ ", ANSI_DIM).join(cells) + _style(" │", ANSI_DIM)

        def node(left: str, mid: str, right: str) -> str:
            return _style(left + mid.join("─" * (width + 2) for width in widths) + right, ANSI_DIM)

        print(node("┌", "┬", "┐"))
        print(grid_line(cells_of([(header, (ANSI_BOLD,)) for header in headers])))
        # 逐行之间也画横线：只隔列不隔行时，相邻行的值容易连读成同一格
        for row in rows:
            print(node("├", "┼", "┤"))
            print(grid_line(cells_of(row)))
        print(node("└", "┴", "┘"))
        return

    def plain_line(cells: list[str]) -> str:
        return _TABLE_GUTTER.join(cells).rstrip()

    print(plain_line(cells_of([(header, (ANSI_BOLD,)) for header in headers])))
    for row in rows:
        print(plain_line(cells_of(row)))

def _truncate_display(text: str, max_width: int) -> str:
    if max_width <= 0 or _display_width(text) <= max_width:
        return text
    if max_width == 1:
        return "…"
    trimmed = text
    while trimmed and _display_width(trimmed) + 1 > max_width:
        trimmed = trimmed[:-1]
    return trimmed + "…"

def _format_compact_int(value: int) -> str:
    n = max(0, int(value))
    if n < 1_000:
        return str(n)
    if n < 100_000:
        return f"{n / 1_000:.1f}k"
    if n < 1_000_000:
        return f"{round(n / 1_000)}k"
    return f"{n / 1_000_000:.1f}M"

def _render_rounded_table(
    headers: list[str],
    rows: list[list[TableCell]],
    *,
    aligns: list[str] | None = None,
    indent: str = "  ",
    max_table_width: int | None = None,
) -> None:
    if not rows:
        return
    aligns = aligns or ["l"] * len(headers)
    display_rows = rows
    widths = _table_widths(headers, display_rows)
    if max_table_width is not None and len(widths) >= 2:
        chrome = len(indent) + 4 + 3 * (len(widths) - 1)
        total = chrome + sum(widths)
        if total > max_table_width:
            overflow = total - max_table_width
            min_last = max(_display_width(headers[-1]), 12)
            target_last = max(min_last, widths[-1] - overflow)
            if target_last < widths[-1]:
                display_rows = [
                    [
                        *row[:-1],
                        (_truncate_display(row[-1][0], target_last), row[-1][1]),
                    ]
                    for row in rows
                ]
                widths = _table_widths(headers, display_rows)

    def b(s: str) -> str:
        return _style(s, ANSI_DIM)

    def fmt_row(row: list[TableCell]) -> str:
        cells = []
        for (text, codes), w, align in zip(row, widths, aligns, strict=True):
            padded = _pad_left(text, w) if align == "r" else _pad_right(text, w)
            cells.append(_style(padded, *codes))
        return f"{indent}{b('│ ')}" + b(" │ ").join(cells) + b(" │")

    def border(left: str, mid: str, right: str) -> str:
        return f"{indent}" + b(left + mid.join("─" * (w + 2) for w in widths) + right)

    print(border("╭", "┬", "╮"))
    print(fmt_row([(h, (ANSI_BOLD,)) for h in headers]))
    print(border("├", "┼", "┤"))
    for row in display_rows:
        print(fmt_row(row))
    print(border("╰", "┴", "╯"))

def _sched_phase_bar(task: dict, width: int = 6) -> TableCell:
    if not task.get("active"):
        return ("○" + "─" * (width - 1), (ANSI_DIM,))
    if task.get("degraded"):
        return ("━×━×━▸", (ANSI_YELLOW,))
    if task.get("name") in ("h2-keepalive", "keepalive-gw"):
        return ("━◆━◆━▸", (ANSI_CYAN,))
    ago = task.get("last_ago_sec")
    nxt = task.get("next_in_sec")
    if isinstance(ago, (int, float)) and isinstance(nxt, (int, float)) and (ago + nxt) > 0:
        ratio = max(0.0, min(1.0, float(ago) / float(ago + nxt)))
        pos = min(width - 1, max(0, int(round(ratio * (width - 1)))))
        track = "━" * pos + "●" + "─" * (width - 1 - pos)
        return (track, (ANSI_GREEN,))
    return ("━━●───", (ANSI_GREEN,))

def _strip_flag_chars(text: str) -> str:
    return "".join(ch for ch in text if not (0x1F1E6 <= ord(ch) <= 0x1F1FF)).strip()

def _box_cell(text: str, inner_width: int, *codes: str) -> str:
    trimmed = text
    while _display_width(trimmed) > inner_width and trimmed:
        trimmed = trimmed[:-1]
    padded = _pad_right(trimmed, inner_width)
    return _style(padded, *codes) if codes else padded


def _render_kv(rows: list[tuple[str, str]]) -> None:
    """按东亚宽度对齐输出「标签  值」两列；空值行自动跳过。"""
    visible = [(label, value) for label, value in rows if value]
    if not visible:
        return
    width = max(_display_width(label) for label, _ in visible) + _KV_GUTTER
    for label, value in visible:
        print(f"{_pad_right(label, width)}{value}")
