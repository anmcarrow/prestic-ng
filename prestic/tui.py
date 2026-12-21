import asyncio
import os
import time
import unicodedata
from configparser import ConfigParser, Error as ConfigParserError
from datetime import datetime
from pathlib import Path

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import Dimension, HSplit, Layout, VSplit, Window
from prompt_toolkit.layout.containers import ConditionalContainer
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.styles import Style
from prompt_toolkit.filters import Condition
from prompt_toolkit.widgets import Frame

from .prestic import (
    _process_is_running,
    read_task_control_result,
    request_task_control,
    task_status,
)


_FAILURE_STATUSES = {"cancelled", "failed", "interrupted", "partial", "timed_out"}
_ACTIVE_STATUSES = {"retrying", "running", "starting"}
_THEMES = {"auto", "dark", "light", "high-contrast", "mono"}
_LOG_TAIL_LINES = 12
_LOG_TAIL_BYTES = 64 * 1024

_PALETTES = {
    "dark": {
        "root": "fg:#e6edf3 bg:#0d1117",
        "panel": "fg:#e6edf3 bg:#161b22",
        "border": "fg:#6e7681",
        "title": "fg:#ffffff bg:#21262d bold",
        "selected": "fg:#161b22 bg:#e6edf3 bold",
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
        "selected": "fg:#f6f8fa bg:#1f2328 bold",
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
        "selected": "fg:#000000 bg:#ffffff bold",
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


def _clean_log_text(value):
    return "".join(
        char
        for char in str(value)
        if char == "\n" or unicodedata.category(char) not in {"Cc", "Cf", "Cs"}
    )


def _set_log_buffer_text(buffer, text, cursor_position=None):
    text = _clean_log_text(text)
    if cursor_position is None:
        cursor_position = len(text)
    cursor_position = max(0, min(cursor_position, len(text)))
    buffer.set_document(
        Document(text=text, cursor_position=cursor_position),
        bypass_readonly=True,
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
        name = _clean_text(task.name)
        fragments.append((style, f" {name} " if index == selected else name))
        fragments.append(("", "\n"))
    return fragments[:-1]


def _detail_fragments(row, log_tail=None):
    if row is None:
        return [("class:muted", "Select a task to view its status.")]

    task, status = row
    lines = [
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
    if log_tail is not None:
        lines.extend(
            [
                ("", "\n\n"),
                ("class:muted bold", "RECENT LOG:\n"),
                ("class:muted", "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"),
                ("", _clean_log_text(log_tail.rstrip("\n"))),
            ]
        )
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


def _task_log_path(log_dir, filename):
    if not filename or filename == "-":
        return None
    if Path(filename).name != filename or filename in {".", ".."}:
        raise ValueError("invalid task log filename")

    path = Path(log_dir) / filename
    if path.is_symlink():
        raise ValueError("task log must not be a symbolic link")
    if not path.is_file():
        raise FileNotFoundError(path)
    return path


def _read_task_log(log_dir, filename, tail_lines=_LOG_TAIL_LINES):
    path = _task_log_path(log_dir, filename)
    if path is None:
        return None

    with path.open("rb") as log_file:
        if tail_lines is None:
            return log_file.read().decode("utf-8", errors="replace")
        if tail_lines < 1:
            raise ValueError("tail_lines must be greater than zero")

        end = log_file.seek(0, 2)
        start = max(0, end - _LOG_TAIL_BYTES)
        log_file.seek(start)
        content = log_file.read().decode("utf-8", errors="replace")
        if start:
            first_newline = content.find("\n")
            if first_newline >= 0:
                content = content[first_newline + 1 :]
        return "".join(content.splitlines(keepends=True)[-tail_lines:])


def _find_log_match(text, query, start=0, reverse=False):
    if not query:
        return None
    text = text.casefold()
    query = query.casefold()
    if reverse:
        return text.rfind(query, 0, max(0, start))
    return text.find(query, max(0, start))


def _service_status(config):
    try:
        pid = int(config.get("__prestic__", "pid", raw=True, fallback="0"))
    except ValueError:
        return "stopped"
    if not 0 < pid <= 0xFFFFFFFF:
        return "stopped"
    try:
        return "running" if _process_is_running(pid) else "stopped"
    except (OSError, OverflowError):
        return "unknown"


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
        "log_wrap": False,
        "status_config": initial_state or ConfigParser(),
        "service_status": _service_status(initial_state or ConfigParser()),
        "full_log": False,
        "log_fullscreen": False,
        "log_searching": False,
        "log_search_message": None,
        "log_tail": "No task log available.",
        "tail_source": None,
        "full_log_source": None,
        "pending_actions": {},
        "action_message": None,
    }
    log_buffer = Buffer(multiline=True, read_only=True)
    log_search_buffer = Buffer(multiline=False)

    def filtered_rows():
        return _visible_rows(state["rows"], state["query"])

    def selected_row():
        rows = filtered_rows()
        if not rows:
            return None
        state["selected"] = min(state["selected"], len(rows) - 1)
        return rows[state["selected"]]

    def update_log_display(force_full=False):
        row = selected_row()
        if row is None:
            state["log_tail"] = "No task log available."
            state["tail_source"] = None
            state["full_log_source"] = None
            if state["full_log"]:
                _set_log_buffer_text(log_buffer, state["log_tail"])
            return

        task, _status = row
        config = state["status_config"]
        section = config[task.name] if config.has_section(task.name) else None
        filename = section.get("log_file", raw=True, fallback="") if section else ""
        if not filename or filename == "-":
            state["log_tail"] = "No task log available."
            state["tail_source"] = (task.name, filename, None)
            state["full_log_source"] = None
            if state["full_log"] and (
                force_full or log_buffer.text != state["log_tail"]
            ):
                _set_log_buffer_text(log_buffer, state["log_tail"])
            return

        try:
            path = _task_log_path(Path(status_path).parent / "logs", filename)
            stat = path.stat()
            source = (task.name, filename, stat.st_mtime_ns, stat.st_size)
            if source != state["tail_source"]:
                state["log_tail"] = _read_task_log(
                    path.parent, path.name, tail_lines=_LOG_TAIL_LINES
                ) or "No log output yet."
                state["tail_source"] = source

            if state["full_log"] and (
                force_full or source != state["full_log_source"]
            ):
                old_text = log_buffer.text
                old_cursor = log_buffer.cursor_position
                follow_tail = force_full or old_cursor >= len(old_text) - 1
                new_text = _read_task_log(path.parent, path.name, tail_lines=None)
                new_text = new_text or "No log output yet."
                _set_log_buffer_text(
                    log_buffer,
                    new_text,
                    cursor_position=len(new_text) if follow_tail else old_cursor,
                )
                state["full_log_source"] = source
            state["log_search_message"] = None
        except (OSError, UnicodeError, ValueError) as error:
            message = f"Task log unavailable ({type(error).__name__})."
            state["log_tail"] = message
            state["tail_source"] = None
            state["full_log_source"] = None
            if state["full_log"]:
                _set_log_buffer_text(log_buffer, message)

    def max_list_lines():
        return max(1, app.output.get_size().rows - 9)

    def list_text():
        return _list_fragments(filtered_rows(), state["selected"], max_list_lines())

    def detail_text():
        visible_lines = max(1, app.output.get_size().rows - 18)
        tail_lines = state["log_tail"].splitlines()[-visible_lines:]
        return _detail_fragments(selected_row(), "\n".join(tail_lines))

    def title_text():
        service_status = state["service_status"]
        service_style = {
            "running": "class:status.success",
            "stopped": "class:status.error",
            "unknown": "class:status.warning",
        }[service_status]
        return [
            ("class:title", " PRestic task status  |  Service: "),
            (service_style, service_status.upper()),
        ]

    def footer_text():
        if state["full_log"] and state["log_searching"]:
            text = "Type to search  Enter jump  Esc cancel"
            style = "class:info"
        elif state["full_log"]:
            mode_key = "f windowed" if state["log_fullscreen"] else "f fullscreen"
            wrap_status = "ON" if state["log_wrap"] else "OFF"
            text = (
                "Arrows/PgUp/Dn scroll  / search  n/N  "
                f"w wrap:{wrap_status}  {mode_key}  Esc back"
            )
            style = "class:muted"
        elif state["help"]:
            text = (
                "Up/Down select  r run now  s stop  Tab panes  / filter  "
                "w wrap  ? help  q quit"
            )
            style = "class:info"
        else:
            text = (
                "Up/Down select  r run now  s stop  Tab panes  / filter  "
                "l full log  ? help  q quit"
            )
            style = "class:muted"
        if state["full_log"] and state["log_search_message"]:
            text = f"{state['log_search_message']}  |  {text}"
        if state["action_message"]:
            text = f"{state['action_message']}  |  {text}"
        updated = state["last_updated"].strftime("%H:%M:%S")
        if state["error"]:
            return [
                ("class:status.error", f"Status refresh failed ({state['error']}); "),
                (style, f"showing last good snapshot  |  Updated {updated}"),
            ]
        return [(style, f"{text}  |  Updated {updated}")]

    filter_buffer = Buffer(multiline=False)
    filter_control = BufferControl(buffer=filter_buffer)
    log_control = BufferControl(buffer=log_buffer)
    fullscreen_log_control = BufferControl(buffer=log_buffer)
    log_search_control = BufferControl(buffer=log_search_buffer)
    fullscreen_log_search_control = BufferControl(buffer=log_search_buffer)
    list_control = FormattedTextControl(list_text, focusable=True)
    detail_control = FormattedTextControl(detail_text, focusable=True)

    list_window = Window(content=list_control, wrap_lines=False, style="class:panel")
    detail_window = Window(
        content=detail_control,
        wrap_lines=state["wrap"],
        style="class:panel",
    )
    log_window = Window(
        content=log_control,
        wrap_lines=state["log_wrap"],
        style="class:panel",
    )
    fullscreen_log_window = Window(
        content=fullscreen_log_control,
        wrap_lines=state["log_wrap"],
        style="class:panel",
    )
    log_search_window = Window(
        content=log_search_control,
        height=1,
        style="class:filter",
    )
    fullscreen_log_search_window = Window(
        content=fullscreen_log_search_control,
        height=1,
        style="class:filter",
    )
    log_search_bar = ConditionalContainer(
        VSplit(
            [
                Window(
                    FormattedTextControl([("class:muted", " Search: ")]),
                    width=Dimension.exact(8),
                ),
                log_search_window,
            ]
        ),
        filter=Condition(lambda: state["log_searching"]),
    )
    fullscreen_log_search_bar = ConditionalContainer(
        VSplit(
            [
                Window(
                    FormattedTextControl([("class:muted", " Search: ")]),
                    width=Dimension.exact(8),
                ),
                fullscreen_log_search_window,
            ]
        ),
        filter=Condition(lambda: state["log_searching"]),
    )
    filter_window = Window(
        content=filter_control, height=1, wrap_lines=False, style="class:filter"
    )
    main_root = HSplit(
        [
            Window(
                FormattedTextControl(title_text),
                height=1,
                style="class:tui",
            ),
            Frame(
                VSplit(
                    [
                        Window(
                            FormattedTextControl([("class:muted", " Filter: ")]),
                            width=Dimension.exact(9),
                            height=1,
                            style="class:tui",
                        ),
                        filter_window,
                    ],
                    height=1,
                ),
            ),
            VSplit(
                [
                    Frame(list_window, title="Tasks", width=Dimension(weight=1)),
                    ConditionalContainer(
                        Frame(
                            detail_window,
                            title="Selected task",
                            width=Dimension(weight=2),
                        ),
                        filter=Condition(lambda: not state["full_log"]),
                    ),
                    ConditionalContainer(
                        Frame(
                            HSplit([log_window, log_search_bar]),
                            title="Task log",
                            width=Dimension(weight=2),
                        ),
                        filter=Condition(lambda: state["full_log"]),
                    ),
                ],
                padding=1,
            ),
            Window(FormattedTextControl(footer_text), height=1, style="class:tui"),
        ],
        style="class:tui",
    )
    fullscreen_root = HSplit(
        [
            Window(FormattedTextControl(title_text), height=1, style="class:tui"),
            fullscreen_log_window,
            fullscreen_log_search_bar,
            Window(FormattedTextControl(footer_text), height=1, style="class:tui"),
        ],
        style="class:tui",
    )
    root = HSplit(
        [
            ConditionalContainer(
                main_root,
                filter=Condition(lambda: not state["log_fullscreen"]),
            ),
            ConditionalContainer(
                fullscreen_root,
                filter=Condition(lambda: state["log_fullscreen"]),
            ),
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
        update_log_display()
        app.invalidate()

    filter_buffer.on_text_changed += filter_changed

    def log_search_changed(_buffer):
        state["log_search_message"] = None
        app.invalidate()

    log_search_buffer.on_text_changed += log_search_changed

    def is_filter_focused():
        return app.layout.current_window is filter_window

    def is_log_search_focused():
        return app.layout.current_window in (
            log_search_window,
            fullscreen_log_search_window,
        )

    def request_selected_action(action):
        row = selected_row()
        if row is None:
            state["action_message"] = "No task selected"
            app.invalidate()
            return

        task, _status = row
        try:
            request_id = request_task_control(status_path, task.name, action)
        except (OSError, RuntimeError, ValueError, ConfigParserError) as error:
            state["action_message"] = _clean_text(str(error))
        else:
            state["pending_actions"][request_id] = (
                time.monotonic(),
                task.name,
                action,
            )
            state["action_message"] = _clean_text(
                f"{action.title()} requested for {task.name}"
            )
        app.invalidate()

    def poll_control_responses():
        for request_id, (requested_at, task_name, action) in list(
            state["pending_actions"].items()
        ):
            try:
                response = read_task_control_result(status_path, request_id)
            except (OSError, ValueError) as error:
                state["action_message"] = (
                    f"Could not read {action} response for {task_name} "
                    f"({type(error).__name__})"
                )
                state["pending_actions"].pop(request_id, None)
            else:
                if response is not None:
                    state["action_message"] = _clean_text(response["message"])
                    state["pending_actions"].pop(request_id, None)
                elif time.monotonic() - requested_at > 10:
                    state["action_message"] = _clean_text(
                        f"No response from service for {action} on {task_name}; "
                        "outcome unknown"
                    )
                    state["pending_actions"].pop(request_id, None)

    def close_full_log(event):
        state["full_log"] = False
        state["log_fullscreen"] = False
        state["log_searching"] = False
        event.app.layout.focus(list_window)
        event.app.invalidate()

    def active_log_window():
        return fullscreen_log_window if state["log_fullscreen"] else log_window

    def active_log_search_window():
        return (
            fullscreen_log_search_window
            if state["log_fullscreen"]
            else log_search_window
        )

    @key_bindings.add("c-c")
    def _(event):
        event.app.exit()

    @key_bindings.add(
        "r",
        filter=Condition(
            lambda: not state["full_log"]
            and not is_filter_focused()
            and not is_log_search_focused()
        ),
    )
    def _(event):
        request_selected_action("run")

    @key_bindings.add(
        "s",
        filter=Condition(
            lambda: not state["full_log"]
            and not is_filter_focused()
            and not is_log_search_focused()
        ),
    )
    def _(event):
        request_selected_action("stop")

    @key_bindings.add(
        "q",
        filter=Condition(lambda: state["full_log"] and not is_log_search_focused()),
    )
    def _(event):
        close_full_log(event)

    @key_bindings.add(
        "q",
        filter=Condition(lambda: not state["full_log"] and not is_filter_focused()),
    )
    def _(event):
        event.app.exit()

    @key_bindings.add("escape", filter=Condition(is_log_search_focused))
    def _(event):
        state["log_searching"] = False
        event.app.layout.focus(active_log_window())
        event.app.invalidate()

    @key_bindings.add(
        "escape",
        filter=Condition(lambda: state["full_log"] and not is_log_search_focused()),
    )
    def _(event):
        close_full_log(event)

    @key_bindings.add(
        "up",
        filter=Condition(lambda: not is_filter_focused() and not state["full_log"]),
    )
    def _(event):
        rows = filtered_rows()
        if rows:
            state["selected"] = (state["selected"] - 1) % len(rows)
            update_log_display()
            event.app.invalidate()

    @key_bindings.add(
        "down",
        filter=Condition(lambda: not is_filter_focused() and not state["full_log"]),
    )
    def _(event):
        rows = filtered_rows()
        if rows:
            state["selected"] = (state["selected"] + 1) % len(rows)
            update_log_display()
            event.app.invalidate()

    @key_bindings.add("tab")
    def _(event):
        if state["full_log"]:
            close_full_log(event)
            return
        windows = [list_window, detail_window, filter_window]
        current = event.app.layout.current_window
        event.app.layout.focus(windows[(windows.index(current) + 1) % len(windows)])

    @key_bindings.add("enter", filter=Condition(is_filter_focused))
    def _(event):
        event.app.layout.focus(list_window)

    @key_bindings.add(
        "/",
        filter=Condition(lambda: state["full_log"] and not is_log_search_focused()),
    )
    def _(event):
        state["log_searching"] = True
        event.app.layout.focus(active_log_search_window())
        event.app.invalidate()

    @key_bindings.add(
        "/",
        filter=Condition(lambda: not state["full_log"] and not is_filter_focused()),
    )
    def _(event):
        event.app.layout.focus(filter_window)

    @key_bindings.add("enter", filter=Condition(is_log_search_focused))
    def _(event):
        match = _find_log_match(log_buffer.text, log_search_buffer.text)
        if match is None:
            state["log_search_message"] = "No matches"
        else:
            log_buffer.cursor_position = match
            state["log_search_message"] = None
        state["log_searching"] = False
        event.app.layout.focus(active_log_window())
        event.app.invalidate()

    @key_bindings.add(
        "n",
        filter=Condition(lambda: state["full_log"] and not is_log_search_focused()),
    )
    def _(event):
        query = log_search_buffer.text
        start = log_buffer.cursor_position + max(1, len(query))
        match = _find_log_match(log_buffer.text, query, start)
        if match is None:
            match = _find_log_match(log_buffer.text, query)
        if match is None:
            state["log_search_message"] = "No matches"
        else:
            log_buffer.cursor_position = match
            state["log_search_message"] = None
        event.app.invalidate()

    @key_bindings.add(
        "N",
        filter=Condition(lambda: state["full_log"] and not is_log_search_focused()),
    )
    def _(event):
        query = log_search_buffer.text
        match = _find_log_match(
            log_buffer.text,
            query,
            log_buffer.cursor_position,
            reverse=True,
        )
        if match is None:
            match = _find_log_match(
                log_buffer.text,
                query,
                len(log_buffer.text),
                reverse=True,
            )
        if match is None:
            state["log_search_message"] = "No matches"
        else:
            log_buffer.cursor_position = match
            state["log_search_message"] = None
        event.app.invalidate()

    @key_bindings.add(
        "l",
        filter=Condition(lambda: not is_filter_focused() and not is_log_search_focused()),
    )
    def _(event):
        if state["full_log"]:
            close_full_log(event)
            return
        state["full_log"] = True
        state["log_fullscreen"] = False
        state["log_searching"] = False
        update_log_display(force_full=True)
        event.app.layout.focus(log_window)
        event.app.invalidate()

    @key_bindings.add(
        "f",
        filter=Condition(lambda: state["full_log"] and not is_log_search_focused()),
    )
    def _(event):
        state["log_fullscreen"] = not state["log_fullscreen"]
        event.app.layout.focus(active_log_window())
        event.app.invalidate()

    @key_bindings.add(
        "?",
        filter=Condition(lambda: not is_filter_focused() and not state["full_log"]),
    )
    def _(event):
        state["help"] = not state["help"]
        event.app.invalidate()

    @key_bindings.add(
        "w",
        filter=Condition(lambda: not is_filter_focused() and not is_log_search_focused()),
    )
    def _(event):
        if state["full_log"]:
            state["log_wrap"] = not state["log_wrap"]
            log_window.wrap_lines = state["log_wrap"]
            fullscreen_log_window.wrap_lines = state["log_wrap"]
        else:
            state["wrap"] = not state["wrap"]
            detail_window.wrap_lines = state["wrap"]
        event.app.invalidate()

    async def poll_status():
        while True:
            await asyncio.sleep(refresh_interval)
            try:
                new_state = _read_status_file(status_path)
                state["status_config"] = new_state
                state["service_status"] = _service_status(new_state)
                state["rows"] = _task_rows(tasks, new_state)
                state["last_updated"] = datetime.now().astimezone()
                state["error"] = None
                state["selected"] = min(state["selected"], max(0, len(filtered_rows()) - 1))
                update_log_display()
            except (OSError, UnicodeError, ConfigParserError) as error:
                state["error"] = type(error).__name__
                state["service_status"] = "unknown"
            poll_control_responses()
            app.invalidate()

    update_log_display()
    app.run(pre_run=lambda: app.create_background_task(poll_status()))
