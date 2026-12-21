import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import prestic.prestic as prestic


class CliModeTests(unittest.TestCase):
    def test_check_config_does_not_create_data_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.ini"
            data_dir = root / "state"
            config.write_text(
                "[backup]\nrepository = /repo\ncommand = backup\n",
                encoding="utf-8",
            )
            output = io.StringIO()

            with patch.dict(
                os.environ, {"HOME": str(root), "USERPROFILE": str(root)}
            ), patch(
                "prestic.prestic.PROG_HOME", data_dir
            ), patch("sys.stdout", output):
                result = prestic.main(
                    ["--check-config", "--config", "~/config.ini", "--data-dir", str(data_dir)]
                )

            self.assertEqual(result, 0)
            self.assertIn("Configuration valid", output.getvalue())
            self.assertFalse(data_dir.exists())

    def test_check_config_reports_invalid_profile_without_writing_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.ini"
            data_dir = root / "state"
            config.write_text(
                "[first]\ninherit = second\ncommand = backup\nrepository = /repo\n"
                "\n[second]\ninherit = first\n",
                encoding="utf-8",
            )

            with patch("prestic.prestic.PROG_HOME", data_dir), patch(
                "sys.stderr", io.StringIO()
            ), self.assertRaises(SystemExit) as error:
                prestic.main(
                    ["--check-config", "--config", str(config), "--data-dir", str(data_dir)]
                )

            self.assertEqual(error.exception.code, 2)
            self.assertFalse(data_dir.exists())

    def test_tui_requires_interactive_stdin_and_stdout(self):
        with patch("sys.stdin", io.StringIO()), patch(
            "sys.stdout", io.StringIO()
        ), patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit) as error:
            prestic.main(["--tui"])

        self.assertEqual(error.exception.code, 2)

    def test_headless_requires_service_and_invalid_data_dir_is_not_retained(self):
        previous_data_dir = prestic.PROG_HOME
        with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            prestic.main(["--headless"])
        self.assertEqual(prestic.PROG_HOME, previous_data_dir)

        with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            prestic.main(["--data-dir", "relative/path", "--status"])
        self.assertEqual(prestic.PROG_HOME, previous_data_dir)


if __name__ == "__main__":
    unittest.main()
