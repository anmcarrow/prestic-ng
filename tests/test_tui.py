import asyncio
import hashlib
import json
import tempfile
import unittest
from configparser import ConfigParser, Error as ConfigParserError
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.layout import HSplit, VSplit
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.widgets import Frame

from prestic.prestic import Profile
from prestic.tui import (
    _PALETTES,
    _clean_text,
    _clean_log_text,
    _detail_fragments,
    _find_log_match,
    _history_entries,
    _list_fragments,
    _maintenance_fingerprint,
    _next_run_text,
    _read_status_file,
    _read_task_log,
    _set_log_buffer_text,
    _service_status,
    _status_style,
    _task_rows,
    _visible_rows,
    _style_for,
    _summary_fragments,
    resolve_theme,
    run_tui,
)


class TuiTests(unittest.TestCase):
    def test_prune_requires_review_and_explicit_confirmation(self):
        test = self
        task = Profile("backup", {
            "repository": "/repo", "command": ["backup"],
            "retention-policy": "--keep-last 1", "retention-host": "host",
            "retention-paths": "/data", "retention-tags": "",
        })
        fingerprint = _maintenance_fingerprint(task, "maintenance-preview")
        preview = "Retention preview for exact snapshot group\nKeep: 1\nRemove: 1\n"
        token = hashlib.sha256((fingerprint + "\n" + preview).encode()).hexdigest()
        config = ConfigParser()
        config.read_dict({"__prestic__": {"pid": "123"}, "backup": {
            "maintenance_preview_status": "success",
            "maintenance_preview_log_file": "preview.txt",
            "maintenance_preview_fingerprint": fingerprint,
            "maintenance_preview_token": token,
        }})

        class CapturedApplication:
            def __init__(self, **kwargs):
                self.layout = kwargs["layout"]
                self.key_bindings = kwargs["key_bindings"]
                self.output = SimpleNamespace(get_size=lambda: Size(rows=24, columns=100))

            def invalidate(self):
                pass

            def run(self, pre_run=None):
                def press(key):
                    binding = [item for item in self.key_bindings.bindings
                               if item.keys == (key,) and item.filter()][-1]
                    binding.handler(SimpleNamespace(app=self, key_sequence=[SimpleNamespace(key=key)]))

                press("m")
                press("down")
                press("c-m")
                request.assert_not_called()
                press("down")
                press("l")
                test.assertEqual(self.layout.current_window.content.buffer.text, preview)
                press("escape")
                press("up")
                press("c-m")
                press("n")
                request.assert_not_called()
                press("c-m")
                press("y")
                request.assert_called_once_with(
                    status_path, "backup", "maintenance-prune",
                    maintenance_fingerprint=_maintenance_fingerprint(task, "maintenance-prune"),
                    preview_token=token,
                )

        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.tui.Application", CapturedApplication
        ), patch("prestic.tui._process_is_running", return_value=True), patch(
            "prestic.tui.request_task_control", return_value="request"
        ) as request:
            status_path = Path(temporary, "status.ini")
            Path(temporary, "logs").mkdir()
            Path(temporary, "logs", "preview.txt").write_text(preview, encoding="utf-8")
            run_tui([task], status_path, config, theme="dark")

    def test_missing_restic_warning_and_install_action(self):
        test = self

        class ImmediateThread:
            def __init__(self, target, **_kwargs):
                self.target = target

            def start(self):
                self.target()

        class CapturedApplication:
            def __init__(self, **kwargs):
                self.layout = kwargs["layout"]
                self.key_bindings = kwargs["key_bindings"]
                self.output = SimpleNamespace(get_size=lambda: Size(rows=24, columns=100))

            def invalidate(self):
                pass

            def run(self, pre_run=None):
                main_root = self.layout.container.children[0].content
                title = main_root.children[0].content.text()
                test.assertIn("Restic not in PATH", "".join(text for _, text in title))
                binding = [item for item in self.key_bindings.bindings
                           if item.keys == ("i",) and item.filter()][-1]
                binding.handler(SimpleNamespace(app=self))
                footer = main_root.children[-1].content.text()
                test.assertIn("installed", "".join(text for _, text in footer))

        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.tui.Application", CapturedApplication
        ), patch("prestic.tui.Thread", ImmediateThread), patch(
            "prestic.tui.restic_on_path", return_value=False
        ), patch("prestic.tui.install_restic", return_value=(Path(temporary, "bin", "restic"), "v1.2.3")) as install:
            run_tui([], Path(temporary, "status.ini"), ConfigParser(), theme="dark")
            install.assert_called_once_with(Path(temporary))

    def test_prune_is_blocked_when_service_is_stopped(self):
        test = self
        task = Profile("backup", {
            "repository": "/repo", "command": ["backup"],
            "retention-policy": "--keep-last 1 --keep-hourly 2 --keep-daily 7 "
                                "--keep-weekly 4 --keep-monthly 12 --keep-yearly 5",
        })

        class CapturedApplication:
            def __init__(self, **kwargs):
                self.layout = kwargs["layout"]
                self.key_bindings = kwargs["key_bindings"]
                self.output = SimpleNamespace(get_size=lambda: Size(rows=15, columns=80))

            def invalidate(self):
                pass

            def run(self, pre_run=None):
                for key in ("m", "down", "c-m"):
                    binding = [item for item in self.key_bindings.bindings
                               if item.keys == (key,) and item.filter()][-1]
                    binding.handler(SimpleNamespace(app=self, key_sequence=[SimpleNamespace(key=key)]))
                footer = self.layout.container.children[2].content.children[-1].content.text()
                test.assertIn("Service is not running", "".join(text for _, text in footer))
                test.assertFalse(any(item.keys == ("y",) and item.filter() for item in self.key_bindings.bindings))
                request.assert_not_called()

        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.tui.Application", CapturedApplication
        ), patch("prestic.tui.request_task_control") as request:
            run_tui([task], Path(temporary, "status.ini"), ConfigParser(), theme="dark")

    def test_maintenance_log_panel_renders_latest_lines(self):
        task = Profile("backup", {
            "repository": "/repo", "command": ["backup"],
            "retention-policy": "--keep-last 1 --keep-hourly 2 --keep-daily 7 "
                                "--keep-weekly 4 --keep-monthly 12 --keep-yearly 5",
        })
        state = ConfigParser()
        state.read_dict({"backup": {"maintenance_check_log_file": "check.txt"}})
        screen_text = []

        with tempfile.TemporaryDirectory() as temporary, create_pipe_input() as pipe:
            Path(temporary, "logs").mkdir()
            Path(temporary, "logs", "check.txt").write_text(
                "\n".join(f"line {number}" for number in range(30)), encoding="utf-8"
            )

            class SizedOutput(DummyOutput):
                def get_size(self):
                    return Size(rows=20, columns=100)

            class TestApplication(Application):
                def __init__(self, **kwargs):
                    super().__init__(input=pipe, output=SizedOutput(), **kwargs)

                def run(self, pre_run=None):
                    async def exercise():
                        pipe.send_text("m")
                        for _ in range(200):
                            await asyncio.sleep(0.05)
                            screen = self.renderer._last_screen
                            if screen is None:
                                continue
                            screen_text[:] = [
                                "".join(screen.data_buffer[y][x].char for x in range(100))
                                for y in range(20)
                            ]
                            if "Restic log" in "\n".join(screen_text):
                                break
                        self.exit()

                    def start():
                        pre_run()
                        self.create_background_task(exercise())

                    return super().run(pre_run=start)

            with patch("prestic.tui.Application", TestApplication):
                run_tui([task], Path(temporary, "status.ini"), state, theme="dark")
        rendered = "\n".join(screen_text)
        self.assertIn("Restic log", rendered)
        self.assertIn("line 29", rendered)
        self.assertIn("--keep-yearly 5", rendered)

    def test_maintenance_without_retention_blocks_prune_and_opens_check_log(self):
        test = self
        backup = Profile("backup", {"repository": "/repo", "command": ["backup"]})
        config = ConfigParser()
        config.read_dict({"__prestic__": {"pid": "123"}, "backup": {
            "maintenance_check_status": "success", "maintenance_check_log_file": "check.txt",
            "maintenance_prune_status": "failed", "maintenance_prune_log_file": "prune.txt",
        }})

        class CapturedApplication:
            def __init__(self, **kwargs):
                self.layout = kwargs["layout"]
                self.key_bindings = kwargs["key_bindings"]
                self.output = SimpleNamespace(get_size=lambda: SimpleNamespace(rows=24))

            def invalidate(self):
                pass

            def create_background_task(self, coroutine):
                self.poll_task = asyncio.create_task(coroutine)

            def run(self, pre_run=None):
                def press(key):
                    binding = [item for item in self.key_bindings.bindings
                               if item.keys == (key,) and item.filter()][-1]
                    binding.handler(SimpleNamespace(app=self, key_sequence=[SimpleNamespace(key=key)]))

                press("m")
                text = "".join(fragment for _, fragment in self.layout.current_window.content.text())
                test.assertIn("prune and preview disabled", text)
                test.assertIn("[SUCCESS]", text)
                frame = self.layout.container.children[2].content.children[2].content
                log = frame.children[1].children[1].get_container().content.buffer
                test.assertIn("check output", log.text)
                Path(temporary, "logs", "check.txt").write_text("check output\nnew output", encoding="utf-8")

                async def refresh():
                    calls = 0

                    async def sleep(_seconds):
                        nonlocal calls
                        calls += 1
                        if calls > 1:
                            raise asyncio.CancelledError()

                    with patch("prestic.tui.asyncio.sleep", sleep):
                        pre_run()
                        with test.assertRaises(asyncio.CancelledError):
                            await self.poll_task

                asyncio.run(refresh())
                test.assertIn("new output", log.text)
                test.assertEqual(log.cursor_position, log.text.rfind("\n") + 1)
                press("down")
                test.assertIn("prune output", log.text)
                press("up")
                test.assertIn("new output", log.text)
                press("l")
                test.assertIn("check output", self.layout.current_window.content.buffer.text)
                press("escape")
                press("down")
                press("c-m")
                request.assert_not_called()
                footer = self.layout.container.children[2].content.children[-1].content.text()
                test.assertIn("Configure retention policy", "".join(text for _, text in footer))
                press("down")
                press("c-m")
                request.assert_not_called()
                footer = self.layout.container.children[2].content.children[-1].content.text()
                test.assertIn("Set retention-policy", "".join(text for _, text in footer))

        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.tui.Application", CapturedApplication
        ), patch("prestic.tui._process_is_running", return_value=True), patch(
            "prestic.tui.request_task_control"
        ) as request, patch(
            "prestic.tui._read_status_file", return_value=config
        ):
            Path(temporary, "logs").mkdir()
            Path(temporary, "logs", "check.txt").write_text("check output", encoding="utf-8")
            Path(temporary, "logs", "prune.txt").write_text("prune output", encoding="utf-8")
            run_tui([backup], Path(temporary, "status.ini"), config, theme="dark")

    def test_source_readiness_is_shown_for_the_tui_user(self):
        test = self
        for present in (True, False):
            with self.subTest(present=present), tempfile.TemporaryDirectory() as temporary:
                source = Path(temporary, "source")
                if present:
                    source.mkdir()
                task = Profile("backup", {
                    "repository": "/repo", "command": ["backup"],
                    "required-paths": [str(source)],
                })
                panels = {}

                def capture_frame(body, *args, **kwargs):
                    if kwargs.get("title") == "Selected task":
                        panels["details"] = body
                    return Frame(body, *args, **kwargs)

                class InlineThread:
                    def __init__(self, target, daemon):
                        self.target = target

                    def start(self):
                        self.target()

                class CapturedApplication:
                    def __init__(self, **kwargs):
                        self.output = SimpleNamespace(get_size=lambda: SimpleNamespace(rows=30))

                    def invalidate(self):
                        pass

                    def create_background_task(self, coroutine):
                        self.poll_task = asyncio.create_task(coroutine)

                    def run(self, pre_run=None):
                        async def exercise():
                            calls = 0

                            async def sleep(_seconds):
                                nonlocal calls
                                calls += 1
                                if calls > 1:
                                    raise asyncio.CancelledError()

                            with patch("prestic.tui.asyncio.sleep", sleep):
                                pre_run()
                                with test.assertRaises(asyncio.CancelledError):
                                    await self.poll_task

                        asyncio.run(exercise())
                        detail = panels["details"].children[1].children[1].content.text()
                        text = "".join(fragment for _, fragment in detail)
                        test.assertIn("Sources (TUI user):", text)
                        test.assertIn("checks passed" if present else "blocked:", text)
                        test.assertIn("Repository and credentials: not checked", text)

                with patch("prestic.tui.Application", CapturedApplication), patch(
                    "prestic.tui.Frame", side_effect=capture_frame
                ), patch("prestic.tui.Thread", InlineThread):
                    run_tui([task], Path(temporary, "status.ini"), ConfigParser(), theme="dark")

    def test_overlay_windows_render_in_a_real_application(self):
        task = Profile("backup", {"repository": "/repo", "command": ["backup"]})

        with tempfile.TemporaryDirectory() as temporary, create_pipe_input() as pipe:
            class TestApplication(Application):
                def __init__(self, **kwargs):
                    super().__init__(input=pipe, output=DummyOutput(), **kwargs)

                def run(self, pre_run=None):
                    async def exercise():
                        for key in ("h", "q", "m", "q", "q"):
                            pipe.send_text(key)
                            await asyncio.sleep(0.05)

                    def start():
                        pre_run()
                        self.create_background_task(exercise())

                    return super().run(pre_run=start)

            with patch("prestic.tui.Application", TestApplication):
                run_tui([task], Path(temporary, "status.ini"), ConfigParser(), theme="dark")

    def test_summary_history_schedule_and_maintenance_are_scoped(self):
        backup = Profile("backup", {"repository": "/repo", "command": ["backup"], "schedule": "daily at 02:00"})
        state = ConfigParser()
        state.read_dict({"backup": {
            "last_completed_status": "failed", "last_run": "1735689600",
            "run_history": json.dumps([
                {"finished": 1735689500, "status": "success", "duration": 12, "exit_code": 0},
                {"finished": 1735689600, "status": "failed", "duration": 3, "exit_code": 1},
            ]),
        }})
        row = _task_rows([backup], state)[0]
        self.assertIn("Fail:1", "".join(text for _, text in _summary_fragments([row])))
        self.assertIn("NoBackup:1", "".join(text for _, text in _summary_fragments([row])))
        self.assertEqual([entry["status"] for entry in _history_entries(state, *row)], ["failed", "success"])
        self.assertIn("service stopped", _next_run_text(backup, row[1], "stopped"))
        self.assertIn("(estimate)", _next_run_text(backup, row[1], "running", datetime(2025, 1, 2)))
        details = _detail_fragments(row, service_status="stopped", readiness=("blocked", "required path missing"))
        self.assertIn(("class:status.error", "required path missing"), details)
        self.assertIn(("class:status.neutral", "not checked"), details)
        state["backup"]["run_history"] = "invalid"
        self.assertEqual(len(_history_entries(state, *row)), 1)
        state["backup"]["maintenance_check_data_history"] = json.dumps([
            {"finished": 1735689601, "status": "failed", "duration": 3, "log_file": "data.txt"},
        ])
        self.assertEqual(
            _history_entries(state, *row, "maintenance_check_data_history")[0]["log_file"],
            "data.txt",
        )
        self.assertEqual(_history_entries(state, *row, "maintenance_check_history"), [])

    def test_history_and_maintenance_windows_support_preview_and_block_prune(self):
        test = self
        backup = Profile("backup", {
            "repository": "/repo", "command": ["backup"],
            "retention-policy": "--keep-daily 7 --keep-weekly 4",
        })
        prune = Profile("prune", {"repository": "/repo", "command": ["forget"], "args": ["--prune"]})
        config = ConfigParser()
        config.read_dict({"__prestic__": {"pid": "123"}, "backup": {
            "last_completed_status": "success", "last_run": "1735689600", "log_file": "old.txt",
        }})

        class CapturedApplication:
            def __init__(self, **kwargs):
                self.layout = kwargs["layout"]
                self.key_bindings = kwargs["key_bindings"]
                self.output = SimpleNamespace(get_size=lambda: SimpleNamespace(rows=24))

            def invalidate(self):
                pass

            def run(self, pre_run=None):
                def press(key):
                    bindings = [binding for binding in self.key_bindings.bindings
                                if binding.keys == (key,) and binding.filter()]
                    test.assertTrue(bindings, key)
                    bindings[-1].handler(SimpleNamespace(app=self, key_sequence=[SimpleNamespace(key=key)]))

                press("h")
                test.assertIn("success", "".join(text for _, text in self.layout.current_window.content.text()))
                press("c-m")
                test.assertIn("old backup output", self.layout.current_window.content.buffer.text)
                press("escape")
                test.assertIn("success", "".join(text for _, text in self.layout.current_window.content.text()))
                press("escape")
                press("m")
                content = "".join(text for _, text in self.layout.current_window.content.text())
                test.assertIn("CHECK", content)
                test.assertIn("FORGET --PRUNE", content)
                test.assertIn("FORGET --DRY-RUN", content)
                test.assertIn("--keep-daily 7", content)
                press("h")
                test.assertIn("No recorded runs", "".join(text for _, text in self.layout.current_window.content.text()))
                press("escape")
                press("m")
                frame = self.layout.container.children[2].content.children[2].content
                log = frame.children[1].children[1].get_container().content.buffer
                test.assertEqual(log.text, "No maintenance log available.")
                press("c-m")
                request.assert_called_once_with(
                    status_path, "backup", "maintenance-check",
                    maintenance_fingerprint=_maintenance_fingerprint(backup, "maintenance-check"),
                )
                request.reset_mock()
                press("down")
                press("c-m")
                request.assert_not_called()
                press("down")
                press("c-m")
                request.assert_called_once_with(
                    status_path, "backup", "maintenance-preview",
                    maintenance_fingerprint=_maintenance_fingerprint(backup, "maintenance-preview"),
                )
                press("escape")
                request.reset_mock()
                press("down")
                press("r")
                request.assert_not_called()
                press("y")
                request.assert_called_once_with(
                    status_path, "prune", "run",
                )

        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.tui.Application", CapturedApplication
        ), patch("prestic.tui._process_is_running", return_value=True), patch(
            "prestic.tui.request_task_control", return_value="request"
        ) as request:
            status_path = Path(temporary, "status.ini")
            Path(temporary, "logs").mkdir()
            Path(temporary, "logs", "old.txt").write_text("old backup output", encoding="utf-8")
            run_tui([backup, prune], status_path, config, theme="dark")

    def test_columns_have_top_padding_and_right_column_has_left_padding(self):
        panels = {}

        def capture_frame(body, *args, **kwargs):
            if kwargs.get("title") in {"Tasks", "Selected task", "Task log"}:
                panels[kwargs["title"]] = body
            return Frame(body, *args, **kwargs)

        class CapturedApplication:
            def __init__(self, **kwargs):
                pass

            def invalidate(self):
                pass

            def run(self, pre_run=None):
                pass

        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.tui.Application", CapturedApplication
        ), patch("prestic.tui.Frame", side_effect=capture_frame):
            run_tui([], Path(temporary, "status.ini"), ConfigParser(), theme="mono")

        self.assertEqual(set(panels), {"Tasks", "Selected task", "Task log"})
        self.assertIsInstance(panels["Tasks"], HSplit)
        self.assertEqual(panels["Tasks"].children[0].height, 1)
        self.assertFalse(panels["Tasks"].children[1].content.show_cursor)
        for name in ("Selected task", "Task log"):
            panel = panels[name]
            self.assertIsInstance(panel, VSplit)
            self.assertEqual(panel.children[0].width, 1)
            self.assertEqual(panel.style, "class:panel")
            self.assertIsInstance(panel.children[1], HSplit)
            self.assertEqual(panel.children[1].children[0].height, 1)

    def test_auto_theme_respects_terminal_capability_and_no_color(self):
        self.assertEqual(resolve_theme("auto", is_tty=True, environment={}), "dark")
        self.assertEqual(
            resolve_theme("auto", is_tty=True, environment={"NO_COLOR": "1"}),
            "mono",
        )
        self.assertEqual(
            resolve_theme("auto", is_tty=False, environment={}),
            "mono",
        )
        self.assertEqual(
            resolve_theme("auto", is_tty=True, environment={"TERM": "dumb"}),
            "mono",
        )
        self.assertEqual(resolve_theme("light", is_tty=False), "light")

    def test_all_color_schemes_build_and_keep_semantic_styles(self):
        for theme in _PALETTES:
            with self.subTest(theme=theme):
                style = _style_for(theme)
                self.assertIsNotNone(style)

    def test_column_and_header_backgrounds_use_terminal_default(self):
        for theme in _PALETTES:
            with self.subTest(theme=theme):
                style = _style_for(theme)
                for classes in (
                    "class:tui class:panel",
                    "class:tui bg:default class:title",
                    "class:tui bg:default class:status.success",
                ):
                    self.assertIn(style.get_attrs_for_style_str(classes).bgcolor, ("", "default"))

    def test_status_rows_are_sorted_filtered_and_control_text_is_removed(self):
        tasks = [
            Profile("zeta", {"command": ["backup"]}),
            Profile("alpha\x1b[31m", {"command": ["backup"]}),
        ]
        rows = _task_rows(tasks, ConfigParser(), now=100)

        self.assertEqual(rows[0][0].name, "alpha\x1b[31m")
        self.assertEqual([task.name for task, _ in _visible_rows(rows, "ZETA")], ["zeta"])
        rendered = "".join(text for _, text in _list_fragments(rows, 0, 10))
        self.assertNotIn("\x1b", rendered)

    def test_selected_task_name_is_padded_without_underline_or_background(self):
        task = Profile("backup", {"command": ["backup"]})
        rows = _task_rows([task], ConfigParser(), now=100)
        fragments = _list_fragments(rows, 0, 10)
        selected_style = _style_for("dark").get_attrs_for_style_str("class:selected")

        self.assertIn(("class:selected", " backup "), fragments)
        self.assertIn(("", "> "), fragments)
        self.assertIn(selected_style.bgcolor, ("", "default"))
        self.assertFalse(selected_style.underline)
        self.assertTrue(selected_style.bold)
        self.assertIn(_style_for("dark").get_attrs_for_style_str("class:tui").bgcolor, ("", "default"))

    def test_dark_theme_uses_pale_blue_frame_borders(self):
        style = _style_for("dark")
        self.assertEqual(style.get_attrs_for_style_str("class:frame.border").color, "8ab4c8")

    def test_running_and_neutral_indicators_have_independent_colors(self):
        task = Profile("backup", {"command": ["backup"]})
        status = {
            "activity": "running",
            "active_duration": 5,
            "attempt_status": "running",
            "completed_status": "failed",
            "completed_at": None,
            "completed_duration": None,
            "successful_backup_at": None,
            "freshness": "no history",
        }
        style = _style_for("dark")
        list_fragments = _list_fragments([(task, status)], 0, 10)
        detail_fragments = _detail_fragments((task, status))
        self.assertIn(("class:status.running", "[RUNNING] "), list_fragments)
        self.assertIn(("class:status.running", "running"), detail_fragments)
        self.assertIn(("class:status.error", "failed"), detail_fragments)
        self.assertIn(("class:status.neutral", "no history"), detail_fragments)
        self.assertIn(("class:status.neutral", "unknown"), detail_fragments)
        self.assertTrue(style.get_attrs_for_style_str("class:status.running").bold)
        self.assertEqual(style.get_attrs_for_style_str("class:status.neutral").color, "268bd2")

    def test_running_is_brighter_than_other_healthy_indicators_in_dark_theme(self):
        task = Profile("backup", {"command": ["backup"]})
        status = {
            "activity": "idle",
            "active_duration": None,
            "attempt_status": "success",
            "completed_status": "success",
            "completed_at": None,
            "completed_duration": None,
            "successful_backup_at": None,
            "freshness": "fresh",
            "unlock_status": "success",
        }
        style = _style_for("dark")
        self.assertEqual(style.get_attrs_for_style_str("class:status.success").color, "2aa198")
        self.assertEqual(style.get_attrs_for_style_str("class:status.running").color, "42d4c3")
        self.assertEqual(
            style.get_attrs_for_style_str("class:status.service-running").color,
            style.get_attrs_for_style_str("class:status.running").color,
        )
        self.assertIn(("class:status.success nobold", "[SUCCESS] "), _list_fragments([(task, status)], 0, 10))
        details = _detail_fragments((task, status))
        self.assertEqual(details.count(("class:status.success", "success")), 2)
        self.assertIn(("class:status.success", "fresh"), details)
        status["completed_status"] = "dry_run"
        status["unlock_status"] = "running"
        self.assertIn(("class:status.success nobold", "[DRY_RUN] "), _list_fragments([(task, status)], 0, 10))
        self.assertIn(("class:status.running", "running"), _detail_fragments((task, status)))

    def test_failed_partial_and_stale_statuses_use_distinct_semantic_colors(self):
        self.assertEqual(
            _status_style({"completed_status": "failed", "attempt_status": "failed",
                           "activity": "idle", "freshness": "fresh"}),
            "class:status.error",
        )
        self.assertEqual(
            _status_style({"completed_status": "partial", "attempt_status": "partial",
                           "activity": "idle", "freshness": "fresh"}),
            "class:status.warning",
        )
        self.assertEqual(
            _status_style({"completed_status": "success", "attempt_status": "success",
                           "activity": "idle", "freshness": "stale"}),
            "class:status.error",
        )

    def test_failed_task_marker_is_red_regardless_of_status_case(self):
        task = Profile("backup", {"command": ["backup"]})
        style = _style_for("dark")
        for result in ("failed", "FAILED"):
            with self.subTest(result=result):
                state = ConfigParser()
                state.read_dict({"backup": {"last_completed_status": result}})
                row = _task_rows([task], state)[0]
                self.assertIn(("class:status.error nobold", "[FAILED] "), _list_fragments([row], 0, 10))
                self.assertIn(("class:status.error", result), _detail_fragments(row))
        self.assertEqual(style.get_attrs_for_style_str("class:status.error").color, "ff4d4d")

    def test_timed_out_and_partial_indicators_are_orange(self):
        task = Profile("backup", {"command": ["backup"]})
        for result in ("timed_out", "partial"):
            with self.subTest(result=result):
                state = ConfigParser()
                state.read_dict({"backup": {"last_completed_status": result}})
                row = _task_rows([task], state)[0]
                self.assertIn(("class:status.warning nobold", f"[{result.upper()}] "), _list_fragments([row], 0, 10))
                self.assertIn(("class:status.warning", result), _detail_fragments(row))
        timed_out = dict(row[1], completed_status="timed_out", freshness="stale")
        self.assertIn(("class:status.warning nobold", "[TIMED_OUT] "), _list_fragments([(task, timed_out)], 0, 10))
        retrying = dict(row[1], activity="retrying", completed_status="failed")
        self.assertIn(("class:status.warning nobold", "[RETRYING] "), _list_fragments([(task, retrying)], 0, 10))
        self.assertEqual(_style_for("dark").get_attrs_for_style_str("class:status.warning").color, "e99036")

    def test_non_running_list_statuses_are_not_bold_in_any_theme(self):
        task = Profile("backup", {"command": ["backup"]})
        for result in ("success", "failed", "partial", "never"):
            state = ConfigParser()
            state.read_dict({"backup": {"last_completed_status": result}})
            row = _task_rows([task], state)[0]
            status_style = _list_fragments([row], 0, 10)[1][0]
            for theme in _PALETTES:
                with self.subTest(result=result, theme=theme):
                    style = _style_for(theme)
                    self.assertFalse(style.get_attrs_for_style_str(f"class:tui class:panel {status_style}").bold)

    def test_detail_frame_starts_with_status_without_repeating_task_name(self):
        task = Profile("nightly-backup", {"command": ["backup"]})
        status = {
            "activity": "idle",
            "active_duration": None,
            "completed_status": "success",
            "attempt_status": "success",
            "completed_at": None,
            "completed_duration": 1,
            "successful_backup_at": None,
            "freshness": "fresh",
        }

        rendered = "".join(text for _, text in _detail_fragments((task, status)))

        self.assertTrue(rendered.startswith("Activity: "))
        self.assertNotIn(task.name, rendered)

        log_fragments = _detail_fragments((task, status), "first line\nsecond line\n")
        with_log = "".join(text for _, text in log_fragments)
        self.assertIn(
            "\n\nRECENT LOG:\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            "first line\nsecond line",
            with_log,
        )
        self.assertIn(("class:muted bold", "RECENT LOG:\n"), log_fragments)
        self.assertTrue(
            _style_for("dark").get_attrs_for_style_str("class:muted bold").bold
        )

    def test_log_reader_returns_tail_and_full_content_and_search_is_case_insensitive(self):
        with tempfile.TemporaryDirectory() as temporary:
            log_path = Path(temporary, "backup.txt")
            lines = [f"line {number}\n" for number in range(20)]
            log_path.write_bytes("".join(lines).encode("utf-8"))

            self.assertEqual(
                _read_task_log(temporary, "backup.txt", tail_lines=3),
                "".join(lines[-3:]),
            )
            with log_path.open("ab") as log_file:
                log_file.write(b"line 20\n")
            self.assertEqual(
                _read_task_log(temporary, "backup.txt", tail_lines=3),
                "line 18\nline 19\nline 20\n",
            )
            self.assertEqual(
                _read_task_log(temporary, "backup.txt", tail_lines=None),
                "".join(lines) + "line 20\n",
            )
            log_path.write_bytes(b"first\r\nsecond\r\n")
            self.assertEqual(
                _read_task_log(temporary, "backup.txt", tail_lines=1), "second\r\n"
            )
            self.assertEqual(_clean_log_text("first\r\nsecond\r\n"), "first\nsecond\n")
            self.assertEqual(_find_log_match("First match, second match", "MATCH"), 6)
            self.assertEqual(
                _find_log_match(
                    "First match, second match",
                    "match",
                    len("First match, second match"),
                    reverse=True,
                ),
                20,
            )
            self.assertEqual(_clean_log_text("one\n\x1b[31mtwo"), "one\n[31mtwo")

            with self.assertRaises(ValueError):
                _read_task_log(temporary, "../outside.txt")

    def test_read_only_log_buffer_accepts_programmatic_updates(self):
        buffer = Buffer(multiline=True, read_only=True)

        _set_log_buffer_text(buffer, "first line\nsecond line\n", cursor_position=11)

        self.assertEqual(buffer.text, "first line\nsecond line\n")
        self.assertEqual(buffer.cursor_position, 11)

    def test_log_viewer_fullscreen_and_soft_wrap_hotkeys(self):
        test = self

        class CapturedApplication:
            def __init__(self, **kwargs):
                self.layout = kwargs["layout"]
                self.key_bindings = kwargs["key_bindings"]

            def invalidate(self):
                pass

            def run(self, pre_run=None):
                def press(key):
                    bindings = [
                        binding
                        for binding in self.key_bindings.bindings
                        if binding.keys == (key,) and binding.filter()
                    ]
                    test.assertTrue(bindings, f"no active binding for {key!r}")
                    bindings[-1].handler(SimpleNamespace(app=self))

                press("l")
                embedded_log = self.layout.current_window
                press("f")
                fullscreen_log = self.layout.current_window
                test.assertIsNot(fullscreen_log, embedded_log)

                press("w")
                test.assertTrue(embedded_log.wrap_lines)
                test.assertTrue(fullscreen_log.wrap_lines)

                press("f")
                test.assertIs(self.layout.current_window, embedded_log)
                press("w")
                test.assertFalse(embedded_log.wrap_lines)
                test.assertFalse(fullscreen_log.wrap_lines)

                press("escape")
                test.assertIsNot(self.layout.current_window, embedded_log)

        with tempfile.TemporaryDirectory() as temporary:
            with patch("prestic.tui.Application", CapturedApplication):
                run_tui([], Path(temporary, "status.ini"), ConfigParser(), theme="mono")

    def test_run_stop_and_unlock_hotkeys_send_actions_for_the_selected_task(self):
        test = self

        class CapturedApplication:
            def __init__(self, **kwargs):
                self.layout = kwargs["layout"]
                self.key_bindings = kwargs["key_bindings"]

            def invalidate(self):
                pass

            def run(self, pre_run=None):
                for key in ("r", "s", "u"):
                    bindings = [
                        binding
                        for binding in self.key_bindings.bindings
                        if binding.keys == (key,) and binding.filter()
                    ]
                    test.assertTrue(bindings, f"no active binding for {key!r}")
                    bindings[-1].handler(SimpleNamespace(app=self))

        with tempfile.TemporaryDirectory() as temporary:
            status_path = Path(temporary, "status.ini")
            task = Profile("backup", {"command": ["backup"]})
            with patch("prestic.tui.Application", CapturedApplication), patch(
                "prestic.tui.request_task_control",
                side_effect=["run-request", "stop-request", "unlock-request"],
            ) as request:
                run_tui([task], status_path, ConfigParser(), theme="mono")

        self.assertEqual(
            [args for args, _kwargs in request.call_args_list],
            [
                (status_path, "backup", "run"),
                (status_path, "backup", "stop"),
                (status_path, "backup", "unlock"),
            ],
        )

    def test_state_reader_reports_malformed_file_and_accepts_missing_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            status_path = Path(temporary, "status.ini")
            self.assertEqual(_read_status_file(status_path).sections(), [])

            status_path.write_text("not an ini section\n", encoding="utf-8")
            with self.assertRaises(ConfigParserError):
                _read_status_file(status_path)

    def test_unlock_result_is_visible_in_task_details(self):
        task = Profile("backup", {"command": ["backup"]})
        config = ConfigParser()
        config.read_dict({"backup": {
            "unlock_status": "failed", "unlock_exit_code": "3",
            "unlock_log_file": "backup-unlock.txt",
        }})
        row = _task_rows([task], config)[0]
        fragments = _detail_fragments(row)
        text = "".join(fragment for _, fragment in fragments)
        self.assertIn("Last unlock: failed (exit 3)", text)
        self.assertIn(("class:status.error", "failed (exit 3)"), fragments)
        self.assertIn("Unlock log: backup-unlock.txt", text)

    def test_service_indicator_checks_process_instead_of_trusting_saved_pid(self):
        config = ConfigParser()
        config.read_dict({"__prestic__": {"pid": "123"}})
        with patch("prestic.tui._process_is_running", return_value=True) as probe:
            self.assertEqual(_service_status(config), "running")
            probe.assert_called_once_with(123)
        with patch("prestic.tui._process_is_running", return_value=False):
            self.assertEqual(_service_status(config), "stopped")
        with patch("prestic.tui._process_is_running", side_effect=OSError):
            self.assertEqual(_service_status(config), "unknown")
        with patch("prestic.tui._process_is_running") as probe:
            self.assertEqual(_service_status(ConfigParser()), "stopped")
            for value in ("0", "-1", "invalid", "1.5", "nan", "inf", str(2**64)):
                with self.subTest(pid=value):
                    config.set("__prestic__", "pid", value)
                    self.assertEqual(_service_status(config), "stopped")
            probe.assert_not_called()

    def test_header_refreshes_service_indicator_and_keeps_filter_hotkey_in_footer(self):
        test = self
        initial = ConfigParser()
        initial.read_dict({"__prestic__": {"pid": "123"}})

        class CapturedApplication:
            def __init__(self, **kwargs):
                self.layout = kwargs["layout"]

            def invalidate(self):
                pass

            def create_background_task(self, coroutine):
                self.poll_task = asyncio.create_task(coroutine)

            def run(self, pre_run=None):
                main = self.layout.container.children[0].content
                title = main.children[0].content
                columns = main.children[2]
                test.assertEqual(len(columns._all_children), 3)
                test.assertEqual(sum(columns._divide_widths(80)), 80)
                test.assertGreater(columns._divide_widths(80)[-1], 0)
                fullscreen = self.layout.container.children[1].content
                fullscreen_title = fullscreen.children[0].content
                test.assertEqual(main.children[0].style, "class:tui bg:default")
                test.assertEqual(fullscreen.children[0].style, "class:tui bg:default")
                filter_frame = main.children[1]
                filter_row = filter_frame.children[1].children[1].get_container()
                test.assertIsInstance(filter_row, VSplit)
                filter_label = filter_row.children[0].content
                filter_input = filter_row.children[1].content
                filter_input.buffer.insert_text("backup")
                test.assertEqual(filter_input.buffer.text, "backup")
                footer = main.children[-1].content
                test.assertNotIn("/", "".join(text for _, text in filter_label.text))
                test.assertIn("/ filter", "".join(text for _, text in footer.text()))
                expected_statuses = iter(("RUNNING", "STOPPED", "UNKNOWN"))

                async def next_refresh(_seconds):
                    expected = next(expected_statuses)
                    for header in (title, fullscreen_title):
                        test.assertIn(
                            f"Service: {expected}",
                            "".join(text for _, text in header.text()),
                        )
                        if expected == "RUNNING":
                            test.assertIn(("class:status.service-running", "RUNNING"), header.text())
                    if expected == "UNKNOWN":
                        raise asyncio.CancelledError()

                async def exercise():
                    with patch("prestic.tui.asyncio.sleep", next_refresh):
                        pre_run()
                        with test.assertRaises(asyncio.CancelledError):
                            await self.poll_task

                asyncio.run(exercise())

        with tempfile.TemporaryDirectory() as temporary:
            with patch("prestic.tui.Application", CapturedApplication), patch(
                "prestic.tui._process_is_running", return_value=True
            ), patch(
                "prestic.tui._read_status_file",
                side_effect=[ConfigParser(), ConfigParserError("unreadable state")],
            ):
                run_tui([], Path(temporary, "status.ini"), initial, theme="mono")

    def test_control_characters_are_removed_from_terminal_text(self):
        self.assertEqual(_clean_text("line\nnext\x1b[2J"), "line next[2J")


if __name__ == "__main__":
    unittest.main()
