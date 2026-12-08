"""Interactive terminal TUI rendering, welcome banner, bell policy, and command palette."""
import os
import sys
from collections import deque
from contextlib import contextmanager
from datetime import datetime

from rich.console import Console, Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from xuloom.editions import edition, profile
from xuloom.terminal_markdown import MarkdownStream, terminal_links

BELL_AFTER_SECONDS = 10


def should_ring_bell(elapsed: float, is_terminal: bool) -> bool:
    """Ring after long turns so a backgrounded terminal can flash; XULOOM_TERMINAL_BELL=0 disables it."""
    return is_terminal and elapsed >= BELL_AFTER_SECONDS and os.environ.get("XULOOM_TERMINAL_BELL", "1") != "0"


class InteractiveTerminalTUI:
    """Append stable Markdown blocks without repainting terminal scrollback."""

    HIDE_CURSOR = "\x1b[?25l"
    SHOW_CURSOR = "\x1b[?25h"
    ERASE_LINE = "\x1b[2K"

    def __init__(self, console: Console, engine_getter):
        self.console = console
        self.engine_getter = engine_getter
        self._stream = sys.stderr if sys.stderr.isatty() else sys.stdout
        self.live = False
        self.reset_turn()

    @property
    def engine(self):
        return self.engine_getter()

    def reset_turn(self, user_input: str = ""):
        self.user_input = user_input.strip()
        self.current_turn_text = ""
        self.running = False
        self.turn_number = 0
        self.tool_count = 0
        self.last_tool = ""
        self.last_transition = ""
        self.last_stop_reason = ""
        self.pending_auto_commit = False
        self.replayed = False
        self.event_log: deque[dict] = deque(maxlen=10)
        self._status_visible = False
        self._streaming_text = False
        self.compacting = False
        self.compaction_ids: set[object] = set()
        self.markdown = MarkdownStream(
            self.console, getattr(self.engine, "session_cwd", os.getcwd()), terminal_links(self.console)
        )

    def status_text(self) -> str:
        icon = "● RUNNING" if self.running else "○ IDLE"
        parts = [
            icon,
            f"Mode: {self.engine.get_mode()}",
            f"Turn: {self.turn_number or '-'}",
            f"Tools: {self.tool_count}",
        ]
        if self.compacting:
            parts.append("正在压缩上下文…")
        if self.last_tool:
            parts.append(f"Active: {self.last_tool}")
        return " │ ".join(parts)

    def _write_status_line(self):
        """Overwrite the current line with a compact status bar."""
        if self.live:
            return
        line = self.status_text()
        try:
            cols = os.get_terminal_size().columns
        except OSError:
            cols = 100
        line = line[: cols - 1]
        self._stream.write(f"\r{self.ERASE_LINE}{line}")
        self._stream.flush()
        self._status_visible = True

    def _clear_status_line(self):
        if self._status_visible:
            self._stream.write(f"\r{self.ERASE_LINE}\r")
            self._stream.flush()
            self._status_visible = False

    def _end_text_line(self):
        if self._streaming_text:
            if not self.live:
                self._stream.write("\n")
            self._streaming_text = False

    def start_streaming(self, live: bool = False):
        # Live input draws a prompt below the output; raw cursor writes would corrupt it.
        self.live = live
        if live:
            return
        self._stream.write(self.HIDE_CURSOR)
        self._stream.flush()
        self._write_status_line()

    def stop_streaming(self):
        self._clear_status_line()
        self.markdown.finish()
        if not self.live:
            self._stream.write(self.SHOW_CURSOR)
            self._stream.flush()
        self.live = False

    def track_stream_event(self, event: dict):
        event_type = event.get("type")
        if event_type == "message_start":
            self.running = True
            self.turn_number = int(event.get("turn", 0) or 0)
            self.current_turn_text = ""
            self.last_stop_reason = ""
            self._write_status_line()
        elif event_type == "text_delta":
            text = event.get("text", "")
            if text:
                self.current_turn_text += text
                self.replayed = bool(event.get("replayed"))
                if not self._streaming_text:
                    self._clear_status_line()
                    self._streaming_text = True
                self.markdown.append(text)
        elif event_type == "context_compaction":
            self._clear_status_line()
            status = event.get("status")
            self.compacting = status == "running"
            self.markdown.finish()
            if self.compacting:
                self.console.print("正在压缩上下文…", markup=False)
            else:
                labels = {
                    "completed": "上下文已自动压缩",
                    "failed": "上下文压缩失败，原始记录已保留",
                    "cancelled": "上下文压缩已取消",
                    "interrupted": "上下文压缩已中断",
                }
                if event.get("id") not in self.compaction_ids:
                    self.console.print(labels.get(str(status), "上下文压缩状态变化"), markup=False)
                    self.compaction_ids.add(event.get("id"))
            self._write_status_line()
        elif event_type == "tool_scheduled":
            self.markdown.finish()
            self.tool_count += 1
            self.last_tool = event.get("tool_name", "") or ""
            self._end_text_line()
            self._clear_status_line()
            self.console.print(f"  [dim cyan]⚡ {self.last_tool}[/dim cyan]")
            self._write_status_line()
        elif event_type == "loop_transition":
            self.last_transition = event.get("reason", "") or ""
            self._end_text_line()
            self._clear_status_line()
            self.console.print(f"  [dim]⚡ State transition: {self.last_transition}[/dim]")
            self._write_status_line()
        elif event_type == "auto_commit_proposal":
            self.pending_auto_commit = True
        elif event_type == "user_input_applied":
            self.markdown.finish()
            for item in event.get("inputs") or []:
                self.console.print(f"  ↳ 补充要求已送达：{item.get('text', '')}", style="dim", markup=False)
        elif event_type == "message_stop":
            self.markdown.finish()
            self.running = False
            self.last_stop_reason = event.get("stop_reason", "") or ""
            self._end_text_line()
            self._clear_status_line()
            if self.last_stop_reason:
                self.console.print(f"  [dim]⚡ Message stopped: {self.last_stop_reason}[/dim]")

    @contextmanager
    def suspend_streaming(self):
        was_visible = self._status_visible
        self._clear_status_line()
        if not self.live:
            self._stream.write(self.SHOW_CURSOR)
            self._stream.flush()
        try:
            yield
        finally:
            if was_visible and not self.live:
                self._stream.write(self.HIDE_CURSOR)
                self._stream.flush()
                self._write_status_line()

    def choose_menu(self, *, title: str, body_lines: list[str], options: list[dict], prompt_label: str, default_value=None):
        with self.suspend_streaming():
            self.console.print()
            self.console.print(Panel("\n".join(body_lines), title=title, border_style="yellow", expand=False))
            for index, option in enumerate(options, start=1):
                self.console.print(f"[cyan]{index}[/cyan]. {option['label']}")

            while True:
                raw = self.console.input(f"[bold yellow]{prompt_label}[/bold yellow] [1-{len(options)}]: ").strip().lower()
                if raw == "" and default_value is not None:
                    return default_value
                for index, option in enumerate(options, start=1):
                    aliases = set(str(alias).lower() for alias in option.get("aliases", []))
                    aliases.add(str(option.get("value", "")).lower())
                    aliases.add(str(index))
                    if raw in aliases:
                        return option.get("value")
                self.console.print("[red]Invalid selection.[/red] Please enter a valid number.")


def render_welcome_screen(console: Console):
    if edition() == "core":
        console.print("Xuloom Core · /model · /help", style="bold cyan", markup=False)
        return
    console.print()

    art_lines = [
        "  \u2584\u2588\u2588\u2584              \u2584\u2588\u2588\u2584  ",
        "  \u2588\u2588\u2588\u2588  \u2584\u2588\u2588\u2588\u2588\u2588\u2588\u2588\u2588\u2584  \u2588\u2588\u2588\u2588  ",
        "  \u2588\u2588\u2588\u2588 \u2588  [bold cyan]\u2588\u2588[/]  [bold cyan]\u2588\u2588[/]  \u2588 \u2588\u2588\u2588\u2588  ",
        "   \u2580\u2588\u2588 \u2588 [#f08080]\u2592\u2592[/] vv [#f08080]\u2592\u2592[/] \u2588 \u2588\u2588\u2580   ",
        "   \u2580\u2588\u2588\u2588\u2588\u2588\u2588\u2588\u2588\u2588\u2588\u2580           ",
    ]
    bot_art = Text()
    for line in art_lines:
        bot_art.append_text(Text.from_markup(line, style="white"))
        bot_art.append("\n")
    bot_art.append("   Xuloom               ", style="bold deep_sky_blue1")

    display_provider = os.environ.get("XULOOM_MODEL_PROVIDER", "").strip() or ""
    display_model = ""
    if display_provider == "openai":
        display_model = os.environ.get("OPENAI_MODEL", "")
    elif display_provider == "anthropic":
        display_model = os.environ.get("ANTHROPIC_MODEL", "")
    if not display_provider:
        display_model = os.environ.get("ANTHROPIC_MODEL", "") or os.environ.get("OPENAI_MODEL", "")

    model_str = f"[cyan]{display_model}[/cyan]" if display_model else "[dim](not set — use /model)[/dim]"
    provider_str = f"[green]{display_provider}[/green]" if display_provider else "[dim](not set — use /model)[/dim]"

    info_table = Table.grid(padding=(0, 2))
    info_table.add_column()
    info_table.add_row("[bold white]Welcome to Xuloom CLI![/bold white]")
    info_table.add_row("[dim]Send /help or /model to configure.[/dim]\n")
    info_table.add_row(f"[dim]Model:[/dim]    {model_str}")
    info_table.add_row(f"[dim]Provider:[/dim] {provider_str}\n")

    main_grid = Table.grid(padding=(1, 4))
    main_grid.add_column(justify="center", vertical="top")
    main_grid.add_column(justify="left", vertical="top")
    main_grid.add_row(bot_art, info_table)

    lower_table = Table.grid(padding=(0, 4, 0, 0))
    lower_table.add_column(justify="left", min_width=15)
    lower_table.add_column(justify="left", min_width=12)
    lower_table.add_column(justify="left", min_width=10)
    lower_table.add_column(justify="left")

    lower_table.add_row(
        "[bold white]Protocols[/bold white]",
        "[bold white]Shortcuts[/bold white]",
        "[bold white]Status[/bold white]",
        "[bold white]Date & Time[/bold white]",
    )
    lower_table.add_row("", "", "", "")

    def _p_indicator(name):
        if display_provider and name.startswith(display_provider):
            return f"[green]● {name}[/green]"
        return f"[dim]○ {name}[/dim]"

    has_key = bool(os.environ.get("ANTHROPIC_API_KEY", "") or os.environ.get("OPENAI_API_KEY", "")) if display_provider else False
    status_str = "[green]● Ready[/green]" if (display_provider and display_model and has_key) else "[yellow]● Not configured[/yellow]"

    lower_table.add_row(
        _p_indicator("anthropic"),
        "[cyan]/palette[/cyan]",
        status_str,
        f"[cyan]{datetime.now().strftime('%b %d')}[/cyan]",
    )
    lower_table.add_row(
        _p_indicator("openai"),
        "[cyan]/model[/cyan]",
        "",
        f"[cyan]{datetime.now().strftime('%I:%M %p')}[/cyan]",
    )
    lower_table.add_row(
        _p_indicator("local"),
        "[cyan]/quit[/cyan]",
        "",
        "",
    )

    content = Group(main_grid, "\n", lower_table)
    panel = Panel(content, border_style="deep_sky_blue1", expand=False, padding=(1, 2))
    console.print(panel)
    console.print()


def run_palette(tui: InteractiveTerminalTUI, console: Console) -> str:
    choice = tui.choose_menu(
        title="Command Palette",
        body_lines=[
            "Select a built-in command.",
            "Press Enter to cancel and return to input mode.",
        ],
        options=[
            option
            for option in [
                {"value": "/help", "label": "Show help"},
                {"value": "/status", "label": "View runtime status"},
                {"value": "/git", "label": "View repository and branch"},
                {"value": "/summary", "label": "View saved output files and sources"},
                {"value": "/summary all", "label": "View outputs and sources for the whole conversation"},
                {"value": "/history", "label": "Read saved dialogue; /history agent-id shows a registered child"},
                {"value": "/link", "label": "Show this chat's local deep link"},
                {"value": "/tools", "label": "View tool activity"},
                {"value": "/todos", "label": "View structured todos"},
                {"value": "/mode", "label": "View current mode"},
                {"value": "/review", "label": "Review uncommitted Git changes"},
                {"value": "/plan", "label": "Enable plan mode"},
                {"value": "/plan off", "label": "Disable plan mode"},
                {"value": "/coordinator", "label": "Enable coordinator mode"},
                {"value": "/coordinator off", "label": "Disable coordinator mode"},
                {"value": "/team", "label": "View team status"},
                {"value": "/model", "label": "Switch model/provider"},
                {"value": "/model status", "label": "Show current model runtime"},
                {"value": "/media", "label": "Media models and generation / 媒体模型与生成"},
                {"value": "/attach", "label": "List next-message attachments / 查看待发送附件"},
                {"value": "/permissions", "label": "Change permissions / 切换权限"},
                {"value": "/sandbox", "label": "Change execution isolation / 切换执行隔离"},
                {"value": "/thinking", "label": "Thinking on/off / 思考开关"},
                {"value": "/effort", "label": "Reasoning effort / 推理强度"},
                {"value": "/search", "label": "Web search service / 网页搜索"},
                {"value": "/sessions", "label": "List session history"},
                {"value": "/resume", "label": "Open a saved session"},
                {"value": "/continue", "label": "Continue the stopped task"},
                {"value": "/pending", "label": "List undelivered instructions"},
                {"value": "/quit", "label": "Quit CLI"},
            ]
            if edition() != "core" or option["value"].split()[0] in profile()["slashCommands"]
        ],
        prompt_label="Command",
        default_value="",
    )
    if edition() == "core" and choice and choice.split()[0] not in profile()["slashCommands"]:
        return ""
    if choice == "/resume":
        with tui.suspend_streaming():
            sid = console.input("[bold yellow]Session ID[/bold yellow]: ").strip()
        return f"/resume {sid}" if sid else ""
    return choice or ""
