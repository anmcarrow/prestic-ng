import asyncio
import hashlib
import math
import os
import time
import unicodedata
from configparser import ConfigParser, Error as ConfigParserError
from datetime import datetime
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Thread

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
    SourcePreconditionError,
    _is_backup_task,
    _is_scheduled_run_within_window,
    _maintenance_fingerprint,
    _retention_group,
    _process_is_running,
    _read_run_history,
    _state_number,
    read_task_control_result,
    request_task_control,
    task_status,
)
from .restic_install import ResticInstallError, install_restic, restic_on_path


_FAILURE_STATUSES = {"cancelled", "failed", "interrupted"}
_WARNING_STATUSES = {"partial", "timed_out"}
_ACTIVE_STATUSES = {"retrying", "running", "starting"}
_THEMES = {"auto", "dark", "light", "high-contrast", "mono"}
_LOG_TAIL_LINES = 12
_LOG_TAIL_BYTES = 64 * 1024

_PALETTES = {
    "dark": {
        "root": "fg:#839496 bg:default",
        "panel": "fg:#839496 bg:default",
        "border": "fg:#8ab4c8",
        "title": "fg:#93a1a1 bg:default bold",
        "selected": "fg:#93a1a1 bg:default bold",
        "muted": "fg:#657b83",
        "success": "fg:#2aa198 bold",
        "warning": "fg:#e99036 bold",
        "error": "fg:#ff4d4d bold",
        "info": "fg:#2aa198",
        "running": "fg:#42d4c3 bold",
        "neutral": "fg:#268bd2",
    },
    "light": {
        "root": "fg:#1f2328 bg:#ffffff",
        "panel": "fg:#1f2328 bg:default",
        "border": "fg:#57606a",
        "title": "fg:#1f2328 bg:default bold",
        "selected": "fg:#f6f8fa bg:#1f2328 bold",
        "muted": "fg:#57606a",
        "success": "fg:#116329 bold",
        "warning": "fg:#7d4e00 bold",
        "error": "fg:#cf222e bold",
        "info": "fg:#0550ae",
    },
    "high-contrast": {
        "root": "fg:#ffffff bg:#000000",
        "panel": "fg:#ffffff bg:default",
        "border": "fg:#ffffff bold",
        "title": "fg:#ffffff bg:default bold",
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
            "status.running": palette.get("running", palette["warning"]),
            "status.service-running": palette.get("running", palette["success"]),
            "status.neutral": palette.get("neutral", palette["info"]),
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
    completed = status["completed_status"].casefold()
    attempt = status["attempt_status"].casefold()
    if status["activity"] == "running":
        return "class:status.running"
    if status["activity"] in _ACTIVE_STATUSES or completed == "timed_out":
        return "class:status.warning"
    if completed in _FAILURE_STATUSES or attempt in _FAILURE_STATUSES:
        return "class:status.error"
    if status["freshness"] == "stale":
        return "class:status.error"
    if completed in _WARNING_STATUSES or attempt == "timed_out":
        return "class:status.warning"
    if completed in {"success", "dry_run"}:
        return "class:status.success"
    return "class:status.neutral"


def _result_style(result):
    result = result.casefold()
    if result in _FAILURE_STATUSES:
        return "class:status.error"
    if result in _WARNING_STATUSES:
        return "class:status.warning"
    if result in {"success", "dry_run"}:
        return "class:status.success"
    return "class:status.neutral"


def _freshness_style(freshness):
    if freshness == "stale":
        return "class:status.error"
    if freshness == "fresh":
        return "class:status.success"
    return "class:status.neutral"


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
    rows = []
    for task in sorted(tasks, key=lambda item: item.name.casefold()):
        status = task_status(task, state, now)
        status["unlock_status"] = state.get(task.name, "unlock_status", fallback="")
        status["unlock_exit_code"] = state.get(task.name, "unlock_exit_code", fallback="")
        status["unlock_log_file"] = state.get(task.name, "unlock_log_file", fallback="")
        for operation in ("maintenance_check", "maintenance_check_data", "maintenance_prune", "maintenance_preview"):
            for field in ("status", "exit_code", "log_file"):
                key = f"{operation}_{field}"
                status[key] = state.get(task.name, key, fallback="")
        for field in ("token", "fingerprint"):
            key = f"maintenance_preview_{field}"
            status[key] = state.get(task.name, key, fallback="")
        rows.append((task, status))
    return rows


def _visible_rows(rows, query):
    query = query.casefold().strip()
    if not query:
        return rows
    return [(task, status) for task, status in rows if query in task.name.casefold()]


def _summary_fragments(rows):
    running = sum(
        status["activity"] == "running"
        or status.get("maintenance_check_status") == "running"
        or status.get("maintenance_check_data_status") == "running"
        or status.get("maintenance_prune_status") == "running"
        or status.get("maintenance_preview_status") == "running"
        for _, status in rows
    )
    failed = sum(
        any(status[key].casefold() in _FAILURE_STATUSES for key in ("completed_status", "attempt_status"))
        for _, status in rows
    )
    warning = sum(
        any(status[key].casefold() in _WARNING_STATUSES for key in ("completed_status", "attempt_status"))
        for _, status in rows
    )
    stale = sum(_is_backup_task(task) and status["freshness"] == "stale" for task, status in rows)
    missing = sum(_is_backup_task(task) and status["successful_backup_at"] is None for task, status in rows)
    return [
        ("class:status.running", f" | Run:{running}"),
        ("class:status.error" if failed else "class:status.neutral", f" Fail:{failed}"),
        ("class:status.warning" if warning else "class:status.neutral", f" Warn:{warning}"),
        ("class:status.warning" if stale else "class:status.neutral", f" Stale:{stale}"),
        ("class:status.neutral", f" NoBackup:{missing}"),
    ]


_MAINTENANCE_ACTIONS = ("maintenance-check", "maintenance-prune", "maintenance-preview", "maintenance-check-data")


def _history_entries(config, task, status, key="run_history"):
    section = config[task.name] if config.has_section(task.name) else None
    history = [
        entry for entry in _read_run_history(section, key)
        if isinstance(entry.get("finished"), (int, float))
        and math.isfinite(entry["finished"])
        and isinstance(entry.get("status"), str)
        and (
            entry.get("duration") is None
            or isinstance(entry["duration"], (int, float)) and math.isfinite(entry["duration"])
        )
    ]
    if key == "run_history" and not history and status["completed_at"] is not None:
        history = [{
            "finished": status["completed_at"],
            "status": status["completed_status"],
            "duration": status["completed_duration"],
            "exit_code": None,
            "log_file": section.get("log_file", fallback="", raw=True)
            if section and _state_number(section, "started") is None else "",
        }]
    return list(reversed(history))


def _next_run_text(task, status, service_status, now=None):
    if not task["schedule"]:
        return "not scheduled"
    if service_status != "running":
        return f"unknown (service {service_status})"
    if status["activity"] in _ACTIVE_STATUSES:
        return "after current run"
    now = now or datetime.now()
    previous = status["completed_at"]
    try:
        reference = datetime.fromtimestamp(previous) if previous is not None else now
        next_run = task.find_next_run(reference)
        if next_run and next_run <= now and not _is_scheduled_run_within_window(task, next_run, now.timestamp()):
            next_run = task.find_next_run(now)
        if next_run:
            prefix = "overdue: " if next_run <= now else ""
            return f"{prefix}{next_run.astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')} (estimate)"
    except (OSError, OverflowError, TypeError, ValueError):
        pass
    return "unknown"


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
        fragments.append(("", marker))
        status_style = _status_style(status)
        if status["activity"] != "running":
            status_style += " nobold"
        fragments.append((status_style, f"[{_status_label(status)}] "))
        name = _clean_text(task.name)
        fragments.append((style, f" {name} " if index == selected else name))
        fragments.append(("", "\n"))
    return fragments[:-1]


def _detail_fragments(row, log_tail=None, *, service_status=None, readiness=None):
    if row is None:
        return [("class:muted", "Select a task to view its status.")]

    task, status = row
    activity_style = (
        "class:status.neutral" if status["activity"] == "idle"
        else _status_style(status)
    )
    completed_at = _format_timestamp(status["completed_at"])
    duration = _format_duration(status["completed_duration"])
    successful_backup_at = _format_timestamp(status["successful_backup_at"])
    lines = [
        ("class:muted", "Activity: "),
        (activity_style, _clean_text(status["activity"])),
        ("", f" ({_format_duration(status['active_duration'])})\n" if status["active_duration"] is not None else "\n"),
        ("class:muted", "Last result: "),
        (_result_style(status["completed_status"]), _clean_text(status["completed_status"])),
        ("", " at "),
        ("class:status.neutral" if completed_at in {"never", "unknown"} else "", completed_at),
        ("", "\n"),
        ("class:muted", "Duration: "),
        ("class:status.neutral" if duration == "unknown" else "", duration),
        ("", "\n"),
        ("class:muted", "Last successful backup: "),
        ("class:status.neutral" if successful_backup_at in {"never", "unknown"} else "", successful_backup_at),
        ("", "\n"),
        ("class:muted", "Freshness: "),
        (_freshness_style(status["freshness"]), _clean_text(status["freshness"])),
    ]
    if service_status is not None:
        lines.extend([
            ("", "\n"), ("class:muted", "Next run: "),
            ("", _next_run_text(task, status, service_status)),
        ])
    if readiness is not None and _is_backup_task(task):
        readiness_style = {
            "ready": "class:status.success",
            "blocked": "class:status.error",
        }.get(readiness[0], "class:status.neutral")
        lines.extend([
            ("", "\n"), ("class:muted", "Sources (TUI user): "),
            (readiness_style, _clean_text(readiness[1])),
            ("", "\n"), ("class:muted", "Repository and credentials: "),
            ("class:status.neutral", "not checked"),
        ])
    if status.get("unlock_status"):
        unlock = _clean_text(status["unlock_status"])
        unlock_style = (
            "class:status.running" if status["unlock_status"] == "running"
            else _result_style(status["unlock_status"])
        )
        if status.get("unlock_exit_code"):
            unlock += f" (exit {_clean_text(status['unlock_exit_code'])})"
        lines.extend([("", "\n"), ("class:muted", "Last unlock: "), (unlock_style, unlock)])
        if status.get("unlock_log_file") not in {"", "-", None}:
            lines.extend([
                ("", "\n"), ("class:muted", "Unlock log: "),
                ("", _clean_text(status["unlock_log_file"])),
            ])
    for operation, label in (("maintenance_check", "Last metadata check"), ("maintenance_check_data", "Last data check"), ("maintenance_prune", "Last prune"), ("maintenance_preview", "Last preview")):
        result = status.get(f"{operation}_status")
        if result:
            style = "class:status.running" if result == "running" else _result_style(result)
            lines.extend([("", "\n"), ("class:muted", f"{label}: "), (style, _clean_text(result))])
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
    state = ConfigParser(interpolation=None)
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
        "overlay": None,
        "overlay_index": 0,
        "history_key": "run_history",
        "confirm_prune": False,
        "viewed_preview": None,
        "overlay_log_file": None,
        "log_origin": None,
        "maintenance_tail_source": None,
        "readiness": {},
        "readiness_busy": False,
        "install_busy": False,
    }
    readiness_results = SimpleQueue()
    log_buffer = Buffer(multiline=True, read_only=True)
    maintenance_log_buffer = Buffer(multiline=True, read_only=True)
    log_search_buffer = Buffer(multiline=False)

    def filtered_rows():
        return _visible_rows(state["rows"], state["query"])

    def selected_row():
        rows = filtered_rows()
        if not rows:
            return None
        state["selected"] = min(state["selected"], len(rows) - 1)
        return rows[state["selected"]]

    def update_readiness():
        while True:
            try:
                name, result = readiness_results.get_nowait()
            except Empty:
                break
            state["readiness"][name] = (*result, time.monotonic())
            state["readiness_busy"] = False

        row = selected_row()
        if row is None:
            return
        task, _ = row
        if not _is_backup_task(task):
            return
        if not any(task[key] for key in ("required-paths", "required-mountpoints", "required-markers")):
            state["readiness"][task.name] = ("unknown", "checks not configured", time.monotonic())
            return
        current = state["readiness"].get(task.name)
        if state["readiness_busy"] or (current and time.monotonic() - current[2] < 30):
            return
        state["readiness_busy"] = True
        state["readiness"][task.name] = ("unknown", "checking...", time.monotonic())

        def check_sources():
            try:
                task.validate_sources()
            except SourcePreconditionError as error:
                result = ("blocked", f"blocked: {error}")
            except Exception:
                result = ("unknown", "check unavailable")
            else:
                result = ("ready", "checks passed")
            readiness_results.put((task.name, result))
            app.invalidate()

        Thread(target=check_sources, daemon=True).start()

    def update_maintenance_log():
        row = selected_row()
        if row is None:
            filename = None
        else:
            key = _MAINTENANCE_ACTIONS[state["overlay_index"]].replace("-", "_")
            filename = row[1].get(f"{key}_log_file")
        message = None
        if not filename or filename == "-":
            source = None
            message = "No maintenance log available."
        else:
            try:
                path = _task_log_path(Path(status_path).parent / "logs", filename)
                stat = path.stat()
                source = (row[0].name, filename, stat.st_mtime_ns, stat.st_size)
                if source == state["maintenance_tail_source"]:
                    return
                message = _read_task_log(
                    path.parent, path.name,
                    tail_lines=max(_LOG_TAIL_LINES, app.output.get_size().rows),
                ) or "No log output yet."
            except (OSError, UnicodeError, ValueError) as error:
                source = None
                message = f"Maintenance log unavailable ({type(error).__name__})."
        state["maintenance_tail_source"] = source
        text = _clean_log_text(message.rstrip("\n"))
        _set_log_buffer_text(
            maintenance_log_buffer, text, cursor_position=text.rfind("\n") + 1
        )

    def update_log_display(force_full=False):
        update_readiness()
        if state["overlay"] == "maintenance":
            update_maintenance_log()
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
        filename = (
            state["overlay_log_file"]
            if state["overlay_log_file"] is not None
            else section.get("log_file", raw=True, fallback="") if section else ""
        )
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
        return max(1, app.output.get_size().rows - 10)

    def list_text():
        return _list_fragments(filtered_rows(), state["selected"], max_list_lines())

    def detail_text():
        visible_lines = max(1, app.output.get_size().rows - 23)
        tail_lines = state["log_tail"].splitlines()[-visible_lines:]
        row = selected_row()
        readiness = state["readiness"].get(row[0].name, ("unknown", "checking...", 0)) if row else None
        return _detail_fragments(
            row, "\n".join(tail_lines), service_status=state["service_status"], readiness=readiness
        )

    def title_text():
        service_status = state["service_status"]
        service_style = {
            "running": "class:status.service-running",
            "stopped": "class:status.error",
            "unknown": "class:status.warning",
        }[service_status]
        fragments = [
            ("class:title", " PRestic | Service: "),
            (service_style, service_status.upper()),
        ]
        if not restic_on_path():
            fragments.append(("class:status.warning", " | Restic not in PATH"))
        return fragments + _summary_fragments(state["rows"])

    def footer_text():
        if state["overlay"] == "history":
            text = "Up/Down select  Enter open log  Esc close"
            if state["action_message"]:
                text = f"{state['action_message']}  |  {text}"
            return [("class:muted", text)]
        if state["overlay"] == "maintenance":
            text = ("Confirm deletion and prune: y yes  n/Esc cancel"
                    if state["confirm_prune"] else
                    "Up/Down select  Enter run  h history  l log  s stop  Esc close")
            if state["action_message"]:
                text = f"{state['action_message']}  |  {text}"
            return [("class:muted", text)]
        if state["overlay"] == "task-confirm":
            return [("class:status.warning", "Run configured snapshot deletion task? y yes  n/Esc cancel")]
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
                "Up/Down  r run  s stop  u unlock  h history  m maintenance  "
                "i install Restic  Tab panes  / filter  w wrap  ? help  q quit"
            )
            style = "class:info"
        else:
            text = (
                "Up/Down  r run  s stop  u unlock  h history  m maintenance  "
                "i install Restic  l log  / filter  ? help  q quit"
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
    list_control = FormattedTextControl(list_text, focusable=True, show_cursor=False)
    detail_control = FormattedTextControl(detail_text, focusable=True)

    def overlay_text():
        row = selected_row()
        if row is None:
            return [("class:muted", "No task selected.")]
        task, status = row
        if state["overlay"] == "history":
            entries = _history_entries(state["status_config"], task, status, state["history_key"])
            if not entries:
                return [("class:muted", "No recorded runs.")]
            height = max(1, app.output.get_size().rows - 5)
            lines = []
            start = max(0, state["overlay_index"] - height + 1)
            for index in range(start, min(len(entries), start + height)):
                entry = entries[index]
                result = _clean_text(entry["status"])[:80]
                code = entry.get("exit_code")
                code_text = f"  exit {code}" if isinstance(code, int) else ""
                lines.extend([
                    ("", f"{'> ' if index == state['overlay_index'] else '  '}{_format_timestamp(entry['finished'])}  "),
                    (_result_style(result), result),
                    ("", f"  {_format_duration(entry.get('duration'))}{code_text}\n"),
                ])
            return lines
        if state["overlay"] == "task-confirm":
            return [("class:status.warning", f"Configured task: {_clean_text(task.name)}\n"
                     "This task can delete snapshots using its configured arguments.")]
        state["overlay_index"] = min(state["overlay_index"], len(_MAINTENANCE_ACTIONS) - 1)
        lines = [("class:muted", f"Target: {_clean_text(task.name)} (configured repository)\n")]
        for index, action in enumerate(_MAINTENANCE_ACTIONS):
            marker = "> " if index == state["overlay_index"] else "  "
            label = {
                "maintenance-check": "CHECK",
                "maintenance-check-data": "CHECK DATA SUBSET",
                "maintenance-prune": "FORGET --PRUNE (deletes snapshots)",
                "maintenance-preview": "FORGET --DRY-RUN (preview only)",
            }[action]
            if action == "maintenance-prune" and not task["retention-policy"]:
                label += " - disabled"
            elif action == "maintenance-preview" and not task["retention-policy"]:
                label += " - disabled"
            elif action == "maintenance-check-data" and not task["check-data-subset"]:
                label += " - disabled"
            key = action.replace("-", "_")
            result = status.get(f"{key}_status") or "never"
            style = "class:status.running" if result == "running" else _result_style(result)
            lines.extend([
                ("", f"{marker}{label}  "),
                (style, f"[{_clean_text(result).upper()}]"),
                ("", "\n"),
            ])
        lines.extend([("", "\n"), ("class:muted", "Retention policy:\n")])
        policy = task["retention-policy"]
        if not policy:
            lines.append(("class:status.warning", "  not configured (prune and preview disabled)"))
        else:
            for flag, value in zip(policy[::2], policy[1::2]):
                lines.append(("", f"  {_clean_text(flag)} {_clean_text(value)}\n"))
        return lines

    overlay_control = FormattedTextControl(overlay_text, focusable=True, show_cursor=False)
    overlay_window = Window(content=overlay_control, wrap_lines=False, style="class:panel")
    maintenance_log_window = Window(
        content=BufferControl(buffer=maintenance_log_buffer, focusable=False),
        wrap_lines=False,
        style="class:panel",
    )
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
                style="class:tui bg:default",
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
                    Frame(
                        HSplit([Window(height=1, style="class:panel"), list_window]),
                        title="Tasks",
                        width=Dimension(weight=1),
                    ),
                    HSplit(
                        [
                            ConditionalContainer(
                                Frame(
                                    VSplit(
                                        [
                                            Window(width=1, style="class:panel"),
                                            HSplit([Window(height=1, style="class:panel"), detail_window]),
                                        ],
                                        style="class:panel",
                                    ),
                                    title="Selected task",
                                    width=Dimension(weight=2),
                                ),
                                filter=Condition(lambda: not state["full_log"]),
                            ),
                            ConditionalContainer(
                                Frame(
                                    VSplit([
                                        Window(width=1, style="class:panel"),
                                        HSplit([Window(height=1, style="class:panel"), log_window, log_search_bar]),
                                    ], style="class:panel"),
                                    title="Task log",
                                    width=Dimension(weight=2),
                                ),
                                filter=Condition(lambda: state["full_log"]),
                            ),
                        ],
                        width=Dimension(weight=2),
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
            Window(FormattedTextControl(title_text), height=1, style="class:tui bg:default"),
            fullscreen_log_window,
            fullscreen_log_search_bar,
            Window(FormattedTextControl(footer_text), height=1, style="class:tui"),
        ],
        style="class:tui",
    )
    def overlay_height():
        if state["overlay"] != "maintenance":
            return Dimension(weight=1)
        row = selected_row()
        policy_count = len(row[0]["retention-policy"]) // 2 if row else 0
        return Dimension(preferred=9 + max(1, policy_count), weight=1)

    overlay_root = HSplit(
        [
            Window(FormattedTextControl(title_text), height=1, style="class:tui bg:default"),
            Frame(
                overlay_window,
                title=lambda: "Run history" if state["overlay"] == "history" else "Maintenance",
                height=overlay_height,
            ),
            ConditionalContainer(
                Frame(maintenance_log_window, title="Restic log", height=Dimension(min=3, weight=1)),
                filter=Condition(lambda: state["overlay"] == "maintenance"),
            ),
            Window(FormattedTextControl(footer_text), height=1, style="class:tui"),
        ],
        style="class:tui",
    )
    root = HSplit(
        [
            ConditionalContainer(
                main_root,
                filter=Condition(lambda: not state["log_fullscreen"] and not state["overlay"]),
            ),
            ConditionalContainer(
                fullscreen_root,
                filter=Condition(lambda: state["log_fullscreen"] and not state["overlay"]),
            ),
            ConditionalContainer(overlay_root, filter=Condition(lambda: bool(state["overlay"]))),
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

    def request_selected_action(action, task=None, *, preview_token=None):
        row = selected_row() if task is None else None
        if task is None and row is None:
            state["action_message"] = "No task selected"
            app.invalidate()
            return

        if task is None:
            task, _status = row
        try:
            if action in _MAINTENANCE_ACTIONS:
                kwargs = {"maintenance_fingerprint": _maintenance_fingerprint(task, action)}
                if action == "maintenance-prune":
                    kwargs["preview_token"] = preview_token
                request_id = request_task_control(status_path, task.name, action, **kwargs)
            else:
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
        origin = state["log_origin"]
        state["full_log"] = False
        state["log_fullscreen"] = False
        state["log_searching"] = False
        state["overlay_log_file"] = None
        state["log_origin"] = None
        if origin:
            state["overlay"] = origin
            update_log_display()
            event.app.layout.focus(overlay_window)
        else:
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

    def close_overlay(event):
        state["overlay"] = None
        state["confirm_prune"] = False
        event.app.layout.focus(list_window)
        event.app.invalidate()

    @key_bindings.add(
        "h",
        filter=Condition(lambda: not state["overlay"] and not state["full_log"] and not is_filter_focused()),
    )
    @key_bindings.add(
        "m",
        filter=Condition(lambda: not state["overlay"] and not state["full_log"] and not is_filter_focused()),
    )
    def _(event):
        if selected_row() is None:
            state["action_message"] = "No task selected"
            event.app.invalidate()
            return
        state["overlay"] = "history" if event.key_sequence[-1].key == "h" else "maintenance"
        state["history_key"] = "run_history"
        state["overlay_index"] = 0
        state["confirm_prune"] = False
        state["action_message"] = None
        event.app.layout.focus(overlay_window)
        if state["overlay"] == "maintenance":
            update_maintenance_log()
        event.app.invalidate()

    @key_bindings.add("escape", filter=Condition(lambda: bool(state["overlay"])))
    @key_bindings.add("q", filter=Condition(lambda: bool(state["overlay"])))
    def _(event):
        if state["confirm_prune"]:
            state["confirm_prune"] = False
            event.app.invalidate()
        else:
            close_overlay(event)

    @key_bindings.add("up", filter=Condition(lambda: state["overlay"] in {"history", "maintenance"} and not state["confirm_prune"]))
    @key_bindings.add("down", filter=Condition(lambda: state["overlay"] in {"history", "maintenance"} and not state["confirm_prune"]))
    def _(event):
        row = selected_row()
        if row is None:
            return
        entries = (
            _history_entries(state["status_config"], *row, state["history_key"])
            if state["overlay"] == "history" else _MAINTENANCE_ACTIONS
        )
        delta = -1 if event.key_sequence[-1].key == "up" else 1
        state["overlay_index"] = max(0, min(len(entries) - 1, state["overlay_index"] + delta))
        state["action_message"] = None
        if state["overlay"] == "maintenance":
            update_maintenance_log()
        event.app.invalidate()

    def run_maintenance(event):
        row = selected_row()
        if row is None:
            return
        task, status = row
        action = _MAINTENANCE_ACTIONS[state["overlay_index"]]
        if _service_status(state["status_config"]) != "running":
            state["action_message"] = "Service is not running"
        elif action == "maintenance-prune":
            token = status.get("maintenance_preview_token", "")
            fingerprint = _maintenance_fingerprint(task, "maintenance-preview")
            try:
                group = _retention_group(task)
            except ValueError:
                group = None
            if not group or not task["retention-policy"]:
                state["action_message"] = "Configure retention policy and an exact snapshot group"
            elif (status.get("maintenance_preview_status") != "success"
                  or status.get("maintenance_preview_fingerprint") != fingerprint
                  or state["viewed_preview"] != (task.name, token, fingerprint) or not token):
                state["action_message"] = "Run and open the current group preview before pruning"
            else:
                state["confirm_prune"] = True
        elif action == "maintenance-preview" and not task["retention-policy"]:
            state["action_message"] = "Set retention-policy before applying retention"
        elif action == "maintenance-check-data" and not task["check-data-subset"]:
            state["action_message"] = "Set check-data-subset before checking data"
        else:
            request_selected_action(action, task)
        event.app.invalidate()

    @key_bindings.add("enter", filter=Condition(lambda: state["overlay"] == "maintenance" and not state["confirm_prune"]))
    def _(event):
        run_maintenance(event)

    @key_bindings.add("enter", filter=Condition(lambda: state["overlay"] == "history"))
    def _(event):
        row = selected_row()
        entries = _history_entries(state["status_config"], *row, state["history_key"]) if row else []
        if not entries or state["overlay_index"] >= len(entries):
            return
        filename = entries[state["overlay_index"]].get("log_file")
        if not isinstance(filename, str) or not filename or filename == "-":
            state["action_message"] = "No log recorded for this run"
            event.app.invalidate()
            return
        state["overlay_log_file"] = filename
        state["log_origin"] = "history"
        state["overlay"] = None
        state["full_log"] = True
        update_log_display(force_full=True)
        event.app.layout.focus(log_window)
        event.app.invalidate()

    @key_bindings.add("h", filter=Condition(lambda: state["overlay"] == "maintenance" and not state["confirm_prune"]))
    def _(event):
        action = _MAINTENANCE_ACTIONS[state["overlay_index"]]
        if action not in {"maintenance-check", "maintenance-check-data"}:
            state["action_message"] = "Select a check to view its history"
        else:
            state["history_key"] = f"{action.replace('-', '_')}_history"
            state["overlay"] = "history"
            state["overlay_index"] = 0
            state["action_message"] = None
        event.app.invalidate()

    @key_bindings.add("y", filter=Condition(lambda: state["overlay"] == "maintenance" and state["confirm_prune"]))
    def _(event):
        state["confirm_prune"] = False
        row = selected_row()
        if row:
            task, status = row
            token = status.get("maintenance_preview_token", "")
            fingerprint = _maintenance_fingerprint(task, "maintenance-preview")
            if (token and state["viewed_preview"] == (task.name, token, fingerprint)
                    and status.get("maintenance_preview_fingerprint") == fingerprint
                    and status.get("maintenance_preview_status") == "success"):
                request_selected_action("maintenance-prune", task, preview_token=token)
            else:
                state["action_message"] = "Preview changed; review it again"
        event.app.invalidate()

    @key_bindings.add("n", filter=Condition(lambda: state["overlay"] == "maintenance" and state["confirm_prune"]))
    def _(event):
        state["confirm_prune"] = False
        event.app.invalidate()

    @key_bindings.add("l", filter=Condition(lambda: state["overlay"] == "maintenance" and not state["confirm_prune"]))
    def _(event):
        row = selected_row()
        if row is None:
            return
        key = _MAINTENANCE_ACTIONS[state["overlay_index"]].replace("-", "_")
        filename = row[1].get(f"{key}_log_file")
        if not filename or filename == "-":
            state["action_message"] = "No maintenance log available"
            event.app.invalidate()
            return
        state["overlay_log_file"] = filename
        state["log_origin"] = "maintenance"
        state["overlay"] = None
        state["full_log"] = True
        update_log_display(force_full=True)
        if key == "maintenance_preview" and state["full_log_source"]:
            task, status = row
            fingerprint = _maintenance_fingerprint(task, "maintenance-preview")
            token = status.get("maintenance_preview_token", "")
            calculated = hashlib.sha256((fingerprint + "\n" + log_buffer.text).encode("utf-8")).hexdigest()
            if (status.get("maintenance_preview_status") == "success"
                    and status.get("maintenance_preview_fingerprint") == fingerprint
                    and token == calculated):
                state["viewed_preview"] = (task.name, token, fingerprint)
                log_buffer.cursor_position = 0
        event.app.layout.focus(log_window)
        event.app.invalidate()

    @key_bindings.add("s", filter=Condition(lambda: state["overlay"] == "maintenance" and not state["confirm_prune"]))
    def _(event):
        request_selected_action("stop")

    @key_bindings.add("y", filter=Condition(lambda: state["overlay"] == "task-confirm"))
    def _(event):
        request_selected_action("run")
        close_overlay(event)

    @key_bindings.add("n", filter=Condition(lambda: state["overlay"] == "task-confirm"))
    def _(event):
        close_overlay(event)

    @key_bindings.add("c-c")
    def _(event):
        event.app.exit()

    @key_bindings.add(
        "i",
        filter=Condition(
            lambda: not state["overlay"] and not state["full_log"]
            and not is_filter_focused() and not is_log_search_focused()
        ),
    )
    def _(event):
        if state["install_busy"]:
            state["action_message"] = "Restic installation is already in progress"
            event.app.invalidate()
            return
        state["install_busy"] = True
        state["action_message"] = "Installing Restic..."

        def install():
            try:
                path, version = install_restic(Path(status_path).parent)
                state["action_message"] = f"Restic {version} installed at {path}"
            except ResticInstallError as error:
                state["action_message"] = _clean_text(str(error))
            finally:
                state["install_busy"] = False
                app.invalidate()

        Thread(target=install, name="install-restic", daemon=True).start()
        event.app.invalidate()

    @key_bindings.add(
        "r",
        filter=Condition(
            lambda: not state["overlay"] and not state["full_log"]
            and not is_filter_focused()
            and not is_log_search_focused()
        ),
    )
    def _(event):
        row = selected_row()
        if row and row[0].command == ["forget"] and "--prune" in row[0]["args"]:
            state["overlay"] = "task-confirm"
            state["action_message"] = None
            event.app.layout.focus(overlay_window)
            event.app.invalidate()
        else:
            request_selected_action("run")

    @key_bindings.add(
        "s",
        filter=Condition(
            lambda: not state["overlay"] and not state["full_log"]
            and not is_filter_focused()
            and not is_log_search_focused()
        ),
    )
    def _(event):
        request_selected_action("stop")

    @key_bindings.add(
        "u",
        filter=Condition(
            lambda: not state["overlay"] and not state["full_log"]
            and not is_filter_focused()
            and not is_log_search_focused()
        ),
    )
    def _(event):
        request_selected_action("unlock")

    @key_bindings.add(
        "q",
        filter=Condition(lambda: not state["overlay"] and state["full_log"] and not is_log_search_focused()),
    )
    def _(event):
        close_full_log(event)

    @key_bindings.add(
        "q",
        filter=Condition(lambda: not state["overlay"] and not state["full_log"] and not is_filter_focused()),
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
        filter=Condition(lambda: not state["overlay"] and state["full_log"] and not is_log_search_focused()),
    )
    def _(event):
        close_full_log(event)

    @key_bindings.add(
        "up",
        filter=Condition(lambda: not state["overlay"] and not is_filter_focused() and not state["full_log"]),
    )
    def _(event):
        rows = filtered_rows()
        if rows:
            state["selected"] = (state["selected"] - 1) % len(rows)
            update_log_display()
            event.app.invalidate()

    @key_bindings.add(
        "down",
        filter=Condition(lambda: not state["overlay"] and not is_filter_focused() and not state["full_log"]),
    )
    def _(event):
        rows = filtered_rows()
        if rows:
            state["selected"] = (state["selected"] + 1) % len(rows)
            update_log_display()
            event.app.invalidate()

    @key_bindings.add("tab", filter=Condition(lambda: not state["overlay"]))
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
        filter=Condition(lambda: not state["overlay"] and not state["full_log"] and not is_filter_focused()),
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
        filter=Condition(lambda: not state["overlay"] and not is_filter_focused() and not is_log_search_focused()),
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
        filter=Condition(lambda: not state["overlay"] and not is_filter_focused() and not state["full_log"]),
    )
    def _(event):
        state["help"] = not state["help"]
        event.app.invalidate()

    @key_bindings.add(
        "w",
        filter=Condition(lambda: not state["overlay"] and not is_filter_focused() and not is_log_search_focused()),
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
