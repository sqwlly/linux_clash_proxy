from __future__ import annotations

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widget import Widget
from textual.widgets import Button, Label

from ...api import APIUnavailableError
from ...backend.models import AIProbeResult
from ...backend.runtime import (
    AI_AUTO_GROUP,
    AI_MANUAL_GROUP,
    AI_SG_GROUP,
    AI_US_GROUP,
    ai_manual_toggle_target,
    resolve_ai_route,
)
from ...config import AppPaths
from ...services.diagnostics import DiagnosticsService
from ...services.query import QueryService
from ..ai_status import IDLE, chain_markup, exit_line_or_idle, mode_markup
from ..widgets import NavigationDataTable as DataTable
from ..widgets import coerce_worker_error, escape_markup, safe_call_from_thread


class AIRouteScreen(Widget):
    BINDINGS = [
        Binding("p", "probe_ai", "探测"),
        Binding("s", "switch_us_sg", "切换"),
        Binding("r", "refresh_data", "刷新"),
    ]

    def __init__(self, paths: AppPaths, **kwargs):
        super().__init__(**kwargs)
        self.paths = paths
        self._probe_running = False

    def compose(self) -> ComposeResult:
        with Vertical():
            with Horizontal(classes="compact-row"):
                with Vertical(classes="ai-route-panel ai-selector-panel"):
                    yield Label("选择器", classes="ai-route-title")
                    with Horizontal(classes="field-row"):
                        yield Label("模式", classes="label-key")
                        yield Label("─", id="ai-route-mode", classes="metric-value")
                    with Horizontal(classes="field-row"):
                        yield Label("通用", classes="label-key")
                        yield Label("─", id="ai-route-active", classes="metric-value")
                    with Horizontal(classes="field-row"):
                        yield Label("Gemini", classes="label-key")
                        yield Label("─", id="ai-route-gemini", classes="metric-value")
                    with Horizontal(classes="field-row"):
                        yield Label("Claude", classes="label-key")
                        yield Label("─", id="ai-route-claude", classes="metric-value")
                    with Horizontal(classes="field-row"):
                        yield Label("备用", classes="label-key")
                        yield Label("─", id="ai-route-standby", classes="metric-value")

                with Vertical(classes="ai-route-panel ai-chain-panel"):
                    yield Label("路由链", classes="ai-route-title")
                    yield Label("─", id="ai-route-chain", classes="current-info")

            with Vertical(classes="panel output-panel"):
                with Horizontal(classes="panel-header"):
                    yield Label("连通性探测", classes="panel-title")
                    yield Label("─", id="ai-probe-status", classes="status-strip")
                yield DataTable(id="ai-probe-table")
                with Horizontal(classes="toolbar"):
                    yield Button("探测", id="btn-ai-probe", classes="action-button primary-button")
                    yield Button("切换美/新", id="btn-ai-switch", classes="action-button success-button")
                    yield Button("刷新", id="btn-ai-refresh", classes="action-button muted-button")

    def on_mount(self) -> None:
        probe_table = self.query_one("#ai-probe-table", DataTable)
        probe_table.add_columns(("目标", "target"), ("状态", "status"), ("详情", "detail"))
        probe_table.show_header = True
        if not list(self.app.query("#main-tabs")):
            self.call_later(self.refresh_data)

    def refresh_data(self) -> None:
        self.query_one("#ai-route-mode", Label).update("[#f6c177]刷新中…[/]")
        self._refresh_route_worker()

    @work(thread=True, exclusive=True, group="ai-route-refresh")
    def _refresh_route_worker(self) -> None:
        try:
            groups = QueryService(self.paths).get_ai_status_groups()
            safe_call_from_thread(self, self._apply_route, groups, None)
        except (Exception, SystemExit) as exc:
            safe_call_from_thread(self, self._apply_route, None, coerce_worker_error(exc))

    def _paint_route(self, *, mode: str, active: str, gemini: str, claude: str, standby: str, chain: str) -> None:
        """一次写完六个标签——三条分支（报错/未配置/正常）都要整屏刷新。"""
        for widget_id, text in (
            ("#ai-route-mode", mode),
            ("#ai-route-active", active),
            ("#ai-route-gemini", gemini),
            ("#ai-route-claude", claude),
            ("#ai-route-standby", standby),
            ("#ai-route-chain", chain),
        ):
            self.query_one(widget_id, Label).update(text)

    def _apply_route(self, groups: dict | None, error: Exception | None) -> None:
        if not self.is_mounted:
            return
        if error is not None or groups is None:
            label = "API 不可访问" if isinstance(error, APIUnavailableError) else f"错误: {escape_markup(error)}"
            self._paint_route(mode=f"[#fb7185]{label}[/]", active=IDLE, gemini=IDLE, claude=IDLE, standby=IDLE, chain=IDLE)
            return
        try:
            route = resolve_ai_route(groups)
            if not route.present:
                self._paint_route(
                    mode="[#8b98aa]尚未配置[/]",
                    active=IDLE,
                    gemini=IDLE,
                    claude=IDLE,
                    standby=IDLE,
                    chain="[#8b98aa]请先生成运行配置[/]",
                )
                return
            self._paint_route(
                mode=mode_markup(route),
                active=exit_line_or_idle(route.active, groups),
                gemini=exit_line_or_idle(route.gemini, groups),
                claude=exit_line_or_idle(route.claude, groups),
                standby=exit_line_or_idle(route.standby, groups),
                chain=chain_markup(route),
            )
        except Exception as e:
            self._paint_route(
                mode=f"[#fb7185]错误: {escape_markup(e)}[/]",
                active=IDLE,
                gemini=IDLE,
                claude=IDLE,
                standby=IDLE,
                chain=IDLE,
            )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn-ai-refresh":
            self.refresh_data()
        elif event.button.id == "btn-ai-probe":
            self.action_probe_ai()
        elif event.button.id == "btn-ai-switch":
            self.action_switch_us_sg()

    def action_probe_ai(self) -> None:
        if self._probe_running:
            return
        self._probe_running = True
        self.query_one("#ai-probe-table", DataTable).clear()
        self.query_one("#ai-probe-status", Label).update("[#f6c177]◐ 探测中…[/]")
        self.query_one("#btn-ai-probe", Button).disabled = True
        self._probe_ai_worker()

    @work(thread=True, exclusive=True, group="ai-route-probe")
    def _probe_ai_worker(self) -> None:
        try:
            report = DiagnosticsService(self.paths).run_ai_probe(on_result=self._probe_result_from_worker)
        except (Exception, SystemExit) as exc:
            self._call_from_probe_thread(self._fail_probe_ai, coerce_worker_error(exc))
            return
        self._call_from_probe_thread(self._finish_probe_ai, report)

    def _probe_result_from_worker(self, item: AIProbeResult) -> None:
        self._call_from_probe_thread(self._apply_probe_result, item)

    def _call_from_probe_thread(self, callback, *args) -> None:
        if not safe_call_from_thread(self, callback, *args):
            self._probe_running = False

    def _apply_probe_result(self, item: AIProbeResult) -> None:
        if not self.is_mounted:
            return
        probe_table = self.query_one("#ai-probe-table", DataTable)
        status = "[#a3e635]● 正常[/]" if item.ok else "[#fb7185]○ 失败[/]"
        # 成功时显示探测地址而非 HTTP 401/403（可达但需鉴权，摆在「正常」旁像故障码）
        detail = Text(item.url if item.ok else (item.detail or item.url))
        if item.name in probe_table.rows:
            probe_table.update_cell(item.name, "status", status, update_width=True)
            probe_table.update_cell(item.name, "detail", detail, update_width=True)
        else:
            probe_table.add_row(Text(item.name), status, detail, key=item.name)

    def _finish_probe_ai(self, report) -> None:
        if not self.is_mounted:
            self._probe_running = False
            return
        probe_table = self.query_one("#ai-probe-table", DataTable)
        expected = {item.name for item in report.results}
        for row_key in list(probe_table.rows.keys()):
            if row_key.value not in expected:
                probe_table.remove_row(row_key)
        for item in report.results:
            self._apply_probe_result(item)

        ok_count = sum(1 for item in report.results if item.ok)
        total = len(report.results)

        if total == 0:
            probe_status = "[#8b98aa]○ 无探测目标[/]"
        elif ok_count == total:
            probe_status = f"[#a3e635]● {ok_count}/{total} 正常[/]"
        elif ok_count == 0:
            probe_status = f"[#fb7185]○ {ok_count}/{total} 失败[/]"
        else:
            probe_status = f"[#f6c177]◐ {ok_count}/{total} 部分正常[/]"
        self.query_one("#ai-probe-status", Label).update(probe_status)
        self.query_one("#btn-ai-probe", Button).disabled = False
        self._probe_running = False
        self.notify("探测完成", severity="information", markup=False)

    def _fail_probe_ai(self, error: Exception) -> None:
        if not self.is_mounted:
            self._probe_running = False
            return
        self.query_one("#ai-probe-status", Label).update(f"[#fb7185]探测失败: {escape_markup(error)}[/]")
        self.query_one("#btn-ai-probe", Button).disabled = False
        self._probe_running = False
        self.notify(f"探测失败: {error}", severity="error", markup=False)

    def action_switch_us_sg(self) -> None:
        self.query_one("#ai-route-mode", Label).update("[#f6c177]切换中…[/]")
        self._switch_us_sg_worker()

    @work(thread=True, exclusive=True, group="ai-route-action")
    def _switch_us_sg_worker(self) -> None:
        try:
            service = QueryService(self.paths)
            groups = service.get_ai_status_groups()
            manual = groups.get("AI-MANUAL")
            auto = groups.get("AI-AUTO")

            if manual is None or auto is None:
                safe_call_from_thread(
                    self,
                    self._finish_switch,
                    "",
                    "",
                    RuntimeError("AI-MANUAL 或 AI-AUTO 尚未配置"),
                )
                return

            auto_mode = manual.current == AI_AUTO_GROUP
            active_group_name = auto.current if auto_mode else manual.current

            # 手动分支的目标可能取不到（无可切的美/新节点），先声明为 Optional
            target: str | None
            if auto_mode:
                target = AI_SG_GROUP if active_group_name == AI_US_GROUP else AI_US_GROUP
                service.switch_group(AI_AUTO_GROUP, target)
            else:
                target = ai_manual_toggle_target(list(manual.candidates), active_group_name)
                if not target:
                    safe_call_from_thread(
                        self,
                        self._finish_switch,
                        "",
                        "",
                        RuntimeError("AI-MANUAL 没有可切换的美国/新加坡节点"),
                    )
                    return
                service.switch_group(AI_MANUAL_GROUP, target)

            safe_call_from_thread(self, self._finish_switch, active_group_name, target, None)

        except (Exception, SystemExit) as exc:
            safe_call_from_thread(self, self._finish_switch, "", "", coerce_worker_error(exc))

    def _finish_switch(self, active: str, target: str, error: Exception | None) -> None:
        if not self.is_mounted:
            return
        if error is None:
            self.notify(f"已切换: {active} → {target}", severity="information", markup=False)
            self.refresh_data()
        elif isinstance(error, APIUnavailableError):
            self.query_one("#ai-route-mode", Label).update("[#fb7185]API 不可访问[/]")
            self.notify("API 不可访问", severity="error", markup=False)
        else:
            self.query_one("#ai-route-mode", Label).update(f"[#fb7185]切换失败: {escape_markup(error)}[/]")
            self.notify(f"切换失败: {error}", severity="error", markup=False)
