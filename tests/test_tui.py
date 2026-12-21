import asyncio
import tempfile
import unittest
from configparser import ConfigParser, Error as ConfigParserError
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from prompt_toolkit.buffer import Buffer
from prompt_toolkit.layout import VSplit

from prestic.prestic import Profile
from prestic.tui import (
    _PALETTES,
    _clean_text,
    _clean_log_text,
    _detail_fragments,
    _find_log_match,
    _list_fragments,
    _read_status_file,
    _read_task_log,
    _set_log_buffer_text,
    _service_status,
    _status_style,
    _task_rows,
    _visible_rows,
    _style_for,
    resolve_theme,
    run_tui,
)


class TuiTests(unittest.TestCase):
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

    def test_selected_task_name_is_padded_and_uses_inverted_dark_colors(self):
        task = Profile("backup", {"command": ["backup"]})
        rows = _task_rows([task], ConfigParser(), now=100)
        fragments = _list_fragments(rows, 0, 10)
        selected_style = _style_for("dark").get_attrs_for_style_str("class:selected")

        self.assertIn(("class:selected", " backup "), fragments)
        self.assertEqual(
            (selected_style.color, selected_style.bgcolor),
            ("161b22", "e6edf3"),
        )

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

    def test_run_and_stop_hotkeys_send_actions_for_the_selected_task(self):
        test = self

        class CapturedApplication:
            def __init__(self, **kwargs):
                self.layout = kwargs["layout"]
                self.key_bindings = kwargs["key_bindings"]

            def invalidate(self):
                pass

            def run(self, pre_run=None):
                for key in ("r", "s"):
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
                side_effect=["run-request", "stop-request"],
            ) as request:
                run_tui([task], status_path, ConfigParser(), theme="mono")

        self.assertEqual(
            [args for args, _kwargs in request.call_args_list],
            [(status_path, "backup", "run"), (status_path, "backup", "stop")],
        )

    def test_state_reader_reports_malformed_file_and_accepts_missing_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            status_path = Path(temporary, "status.ini")
            self.assertEqual(_read_status_file(status_path).sections(), [])

            status_path.write_text("not an ini section\n", encoding="utf-8")
            with self.assertRaises(ConfigParserError):
                _read_status_file(status_path)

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
                fullscreen = self.layout.container.children[1].content
                fullscreen_title = fullscreen.children[0].content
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
