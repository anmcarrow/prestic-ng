import asyncio
import os
import unicodedata
from configparser import ConfigParser, Error as ConfigParserError
from datetime import datetime
from pathlib import Path

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import Dimension, HSplit, Layout, VSplit, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.styles import Style
from prompt_toolkit.filters import Condition
from prompt_toolkit.widgets import Frame

from .prestic import task_status


_FAILURE_STATUSES = {"cancelled", "failed", "interrupted", "partial", "timed_out"}
_ACTIVE_STATUSES = {"retrying", "running", "starting"}
_THEMES = {"auto", "dark", "light", "high-contrast", "mono"}

_PALETTES = {
    "dark": {
        "root": "fg:#e6edf3 bg:#0d1117",
        "panel": "fg:#e6edf3 bg:#161b22",
        "border": "fg:#6e7681",
        "title": "fg:#ffffff bg:#21262d bold",
        "selected": "fg:#ffffff bg:#1f6feb bold",
        "muted": "fg:#8b949e",
        "success": "fg:#3fb950 bold",
        "warning": "fg:#d29922 bold",
        "error": "fg:#ff7b72 bold",
        "info": "fg:#79c0ff",
    },
    "light": {
        "root": "fg:#1f2328 bg:#ffffff",
        "panel": "fg:#1f2328 bg:#f6f8fa",
        "border": "fg:#57606a",
        "title": "fg:#ffffff bg:#0969da bold",
        "selected": "fg:#ffffff bg:#0969da bold",
        "muted": "fg:#57606a",
        "success": "fg:#116329 bold",
        "warning": "fg:#7d4e00 bold",
        "error": "fg:#cf222e bold",
        "info": "fg:#0550ae",
    },
    "high-contrast": {
        "root": "fg:#ffffff bg:#000000",
        "panel": "fg:#ffffff bg:#000000",
        "border": "fg:#ffffff bold",
        "title": "fg:#000000 bg:#ffffff bold",
        "selected": "fg:#000000 bg:#00ffff bold",
        "muted": "fg:#ffffff",
        "success": "fg:#00ff00 bold",
        "warning": "fg:#ffff00 bold",
        "error": "fg:#ff5555 bold",
        "info": "fg:#00ffff bold",
    },
    "mono": {
        "root": "",
        "panel": "",
        "border": "",
        "title": "bold",
        "selected": "reverse bold",
        "muted": "",
        "success": "bold",
        "warning": "bold",
        "error": "bold reverse",
        "info": "bold",
    },
}


def resolve_theme(theme, *, is_tty=None, environment=None):
    if theme not in _THEMES:
        raise ValueError(f"unknown TUI theme: {theme}")
    environment = os.environ if environment is None else environment
    if theme != "auto":
        return theme
    if is_tty is None:
        is_tty = os.isatty(1)
    if not is_tty or environment.get("NO_COLOR") or environment.get("TERM") == "dumb":
        return "mono"
    return "dark"


def _style_for(theme):
    palette = _PALETTES[theme]
    return Style.from_dict(
        {
            "tui": palette["root"],
            "panel": palette["panel"],
            "frame.border": palette["border"],
            "frame.label": palette["info"],
            "title": palette["title"],
            "selected": palette["selected"],
            "muted": palette["muted"],
            "info": palette["info"],
            "status.success": palette["success"],
            "status.warning": palette["warning"],
            "status.error": palette["error"],
            "status.info": palette["info"],
            "filter": palette["info"],
        }
    )


def _clean_text(value):
    text = str(value).replace("\r", " ").replace("\n", " ")
    return "".join(
        char
        for char in text
        if unicodedata.category(char) not in {"Cc", "Cf", "Cs"}
    )


def _status_label(status):
    activity = status["activity"]
    if activity in _ACTIVE_STATUSES:
        return activity.upper()
    completed = status["completed_status"]
    return "NEVER" if completed == "never" else completed.upper()


def _status_style(status):
    if status["completed_status"] in _FAILURE_STATUSES - {"partial"} or status[
        "attempt_status"
    ] in _FAILURE_STATUSES - {"partial"}:
        return "class:status.error"
    if status["activity"] in _ACTIVE_STATUSES:
        return "class:status.warning"
    if status["freshness"] == "stale":
        return "class:status.error"
    if status["completed_status"] == "partial":
        return "class:status.warning"
    if status["completed_status"] in {"success", "dry_run"}:
        return "class:status.success"
    return "class:status.info"


def _format_timestamp(timestamp):
    if timestamp is None:
        return "never"
    try:
        return datetime.fromtimestamp(timestamp).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    except (OverflowError, OSError, ValueError):
        return "unknown"


def _format_duration(seconds):
    if seconds is None:
        return "unknown"
    seconds = max(0, int(seconds))
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    if hours:
        return f"{hours}h {minutes:02}m {seconds:02}s"
    if minutes:
        return f"{minutes}m {seconds:02}s"
    return f"{seconds}s"


def _task_rows(tasks, state, now=None):
    return [
        (task, task_status(task, state, now))
        for task in sorted(tasks, key=lambda item: item.name.casefold())
    ]


def _visible_rows(rows, query):
    query = query.casefold().strip()
    if not query:
        return rows
    return [(task, status) for task, status in rows if query in task.name.casefold()]


def _list_fragments(rows, selected, max_lines):
    if not rows:
        return [("class:muted", "  No matching tasks")]

    max_lines = max(1, max_lines)
    start = max(0, min(selected - max_lines + 1, len(rows) - max_lines))
    fragments = []
    for index in range(start, min(len(rows), start + max_lines)):
        task, status = rows[index]
        marker = "> " if index == selected else "  "
        style = "class:selected" if index == selected else ""
        fragments.append((style, marker))
        fragments.append((_status_style(status), f"[{_status_label(status)}] "))
        fragments.append((style, _clean_text(task.name)))
        fragments.append(("", "\n"))
    return fragments[:-1]


def _detail_fragments(row):
    if row is None:
        return [("class:muted", "Select a task to view its status.")]

    task, status = row
    lines = [
        ("class:title", _clean_text(task.name)),
        ("", ""),
        ("class:muted", "Activity: "),
        (_status_style(status), _clean_text(status["activity"])),
        ("", f" ({_format_duration(status['active_duration'])})\n" if status["active_duration"] is not None else "\n"),
        ("class:muted", "Last result: "),
        (_status_style(status), _clean_text(status["completed_status"])),
        ("", f" at {_format_timestamp(status['completed_at'])}\n"),
        ("class:muted", "Duration: "),
        ("", f"{_format_duration(status['completed_duration'])}\n"),
        ("class:muted", "Last successful backup: "),
        ("", f"{_format_timestamp(status['successful_backup_at'])}\n"),
        ("class:muted", "Freshness: "),
        (_status_style(status), _clean_text(status["freshness"])),
    ]
    description = _clean_text(getattr(task, "description", ""))
    if description:
        lines.extend([("", "\n"), ("class:muted", description)])
    return lines


def _read_status_file(path):
    state = ConfigParser()
    path = Path(path)
    try:
        with path.open(encoding="utf-8") as status_file:
            state.read_file(status_file)
    except FileNotFoundError:
        pass
    return state


def run_tui(tasks, status_path, initial_state=None, theme="auto", refresh_interval=1.0):
    if refresh_interval <= 0:
        raise ValueError("refresh_interval must be greater than zero")

    theme = resolve_theme(theme)
    state = {
        "rows": _task_rows(tasks, initial_state or ConfigParser()),
        "selected": 0,
        "query": "",
        "last_updated": datetime.now().astimezone(),
        "error": None,
        "help": False,
        "wrap": False,
    }

    def filtered_rows():
        return _visible_rows(state["rows"], state["query"])

    def selected_row():
        rows = filtered_rows()
        if not rows:
            return None
        state["selected"] = min(state["selected"], len(rows) - 1)
        return rows[state["selected"]]

    def max_list_lines():
        return max(1, app.output.get_size().rows - 8)

    def list_text():
        return _list_fragments(filtered_rows(), state["selected"], max_list_lines())

    def detail_text():
        return _detail_fragments(selected_row())

    def footer_text():
        if state["help"]:
            text = "Up/Down select  Tab switch panes  / filter  w wrap  ? help  q quit"
            style = "class:info"
        else:
            text = "Up/Down select  Tab switch panes  / filter  ? help  q quit"
            style = "class:muted"
        updated = state["last_updated"].strftime("%H:%M:%S")
        if state["error"]:
            return [
                ("class:status.error", f"Status refresh failed ({state['error']}); "),
                (style, f"showing last good snapshot  |  Updated {updated}"),
            ]
        return [(style, f"{text}  |  Updated {updated}")]

    filter_buffer = Buffer(multiline=False)
    filter_control = BufferControl(buffer=filter_buffer)
    list_control = FormattedTextControl(list_text, focusable=True)
    detail_control = FormattedTextControl(detail_text, focusable=True)

    list_window = Window(content=list_control, wrap_lines=False, style="class:panel")
    detail_window = Window(
        content=detail_control,
        wrap_lines=state["wrap"],
        style="class:panel",
    )
    filter_window = Window(content=filter_control, height=1, style="class:filter")
    root = HSplit(
        [
            Window(
                FormattedTextControl(
                    [("class:title", " PRestic task status")]
                ),
                height=1,
                style="class:tui",
            ),
            Window(
                FormattedTextControl(
                    [("class:muted", " Filter (/): ")]
                ),
                height=1,
                style="class:tui",
            ),
            filter_window,
            VSplit(
                [
                    Frame(list_window, title="Tasks", width=Dimension(weight=1)),
                    Frame(detail_window, title="Selected task", width=Dimension(weight=2)),
                ],
                padding=1,
            ),
            Window(FormattedTextControl(footer_text), height=1, style="class:tui"),
        ],
        style="class:tui",
    )

    key_bindings = KeyBindings()
    app = Application(
        layout=Layout(root, focused_element=list_window),
        key_bindings=key_bindings,
        style=_style_for(theme),
        full_screen=True,
        refresh_interval=0.25,
        mouse_support=False,
        erase_when_done=True,
    )

    def filter_changed(_buffer):
        state["query"] = filter_buffer.text
        state["selected"] = 0
        app.invalidate()

    filter_buffer.on_text_changed += filter_changed

    def is_filter_focused():
        return app.layout.current_window is filter_window

    @key_bindings.add("c-c")
    def _(event):
        event.app.exit()

    @key_bindings.add("q", filter=Condition(lambda: not is_filter_focused()))
    def _(event):
        event.app.exit()

    @key_bindings.add("up", filter=Condition(lambda: not is_filter_focused()))
    def _(event):
        rows = filtered_rows()
        if rows:
            state["selected"] = (state["selected"] - 1) % len(rows)
            event.app.invalidate()

    @key_bindings.add("down", filter=Condition(lambda: not is_filter_focused()))
    def _(event):
        rows = filtered_rows()
        if rows:
            state["selected"] = (state["selected"] + 1) % len(rows)
            event.app.invalidate()

    @key_bindings.add("tab")
    def _(event):
        windows = [list_window, detail_window, filter_window]
        current = event.app.layout.current_window
        event.app.layout.focus(windows[(windows.index(current) + 1) % len(windows)])

    @key_bindings.add("enter", filter=Condition(is_filter_focused))
    def _(event):
        event.app.layout.focus(list_window)

    @key_bindings.add("/", filter=Condition(lambda: not is_filter_focused()))
    def _(event):
        event.app.layout.focus(filter_window)

    @key_bindings.add("?", filter=Condition(lambda: not is_filter_focused()))
    def _(event):
        state["help"] = not state["help"]
        event.app.invalidate()

    @key_bindings.add("w", filter=Condition(lambda: not is_filter_focused()))
    def _(event):
        state["wrap"] = not state["wrap"]
        detail_window.wrap_lines = state["wrap"]
        event.app.invalidate()

    async def poll_status():
        while True:
            await asyncio.sleep(refresh_interval)
            try:
                new_state = _read_status_file(status_path)
                state["rows"] = _task_rows(tasks, new_state)
                state["last_updated"] = datetime.now().astimezone()
                state["error"] = None
                state["selected"] = min(state["selected"], max(0, len(filtered_rows()) - 1))
            except (OSError, UnicodeError, ConfigParserError) as error:
                state["error"] = type(error).__name__
            app.invalidate()

    app.run(pre_run=lambda: app.create_background_task(poll_status()))
