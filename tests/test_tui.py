import tempfile
import unittest
from configparser import ConfigParser, Error as ConfigParserError
from pathlib import Path

from prestic.prestic import Profile
from prestic.tui import (
    _PALETTES,
    _clean_text,
    _list_fragments,
    _read_status_file,
    _status_style,
    _task_rows,
    _visible_rows,
    _style_for,
    resolve_theme,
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

    def test_state_reader_reports_malformed_file_and_accepts_missing_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            status_path = Path(temporary, "status.ini")
            self.assertEqual(_read_status_file(status_path).sections(), [])

            status_path.write_text("not an ini section\n", encoding="utf-8")
            with self.assertRaises(ConfigParserError):
                _read_status_file(status_path)

    def test_control_characters_are_removed_from_terminal_text(self):
        self.assertEqual(_clean_text("line\nnext\x1b[2J"), "line next[2J")


if __name__ == "__main__":
    unittest.main()
