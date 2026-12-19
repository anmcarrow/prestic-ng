import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from prestic.prestic import BaseHandler, Profile, ServiceHandler


class DiagnosticTask:
    name = "test"
    command = ["backup"]
    repository = "https://reader:repo-secret@example.test/data"

    def __getitem__(self, key):
        return key == "notifications"

    def run(self, *args, **kwargs):
        return SimpleNamespace(
            pid=1,
            args=["fake-restic", "--password", "argument-secret"],
            stdout=iter(["raw-restic-output\n"]),
            wait=lambda: 1,
        )

    def set_last_run(self):
        pass


class DiagnosticsTests(unittest.TestCase):
    def handler(self):
        handler = ServiceHandler.__new__(ServiceHandler)
        handler.gui = None
        handler.save_state = Mock()
        handler.set_status = Mock()
        handler.notify = Mock()
        return handler

    def test_process_does_not_log_command_arguments(self):
        profile = Profile("test", {"executable": ["fake-restic"]})
        with patch("prestic.prestic.Popen"), self.assertLogs(level="INFO") as logs:
            profile.run(["--password", "argument-secret"])
        self.assertNotIn("argument-secret", "\n".join(logs.output))

    def test_private_log_preserves_restic_output_but_not_raw_invocation(self):
        with tempfile.TemporaryDirectory() as temporary:
            handler = self.handler()
            with patch("prestic.prestic.PROG_HOME", Path(temporary)):
                handler.run_task(DiagnosticTask())

            log = next((Path(temporary) / "logs").iterdir()).read_text(encoding="utf-8")
            self.assertIn("raw-restic-output", log)
            self.assertNotIn("repo-secret", log)
            self.assertNotIn("argument-secret", log)
            self.assertNotIn("raw-restic-output", str(handler.notify.call_args_list))

    def test_log_open_failure_does_not_print_restic_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            handler = self.handler()
            with patch("prestic.prestic.PROG_HOME", Path(temporary)), patch(
                "prestic.prestic._open_private_text", side_effect=OSError("unavailable")
            ), self.assertLogs(level="WARNING") as logs:
                handler.run_task(DiagnosticTask())
            text = "\n".join(logs.output)
            self.assertNotIn("raw-restic-output", text)
            self.assertNotIn("argument-secret", text)
            self.assertNotIn("repo-secret", text)

    def test_profile_list_does_not_print_repository_or_command(self):
        handler = BaseHandler.__new__(BaseHandler)
        handler.profiles = {
            "test": Profile("test", {
                "repository": "https://reader:repo-secret@example.test/data",
                "command": ["backup", "--option=argument-secret"],
            })
        }
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            handler.dump_profiles()
        self.assertIn("test", output.getvalue())
        self.assertNotIn("repo-secret", output.getvalue())
        self.assertNotIn("argument-secret", output.getvalue())

    def test_log_write_failure_does_not_abort_or_expose_restic_output(self):
        log = Mock()
        log.write.side_effect = OSError("disk full")
        handler = self.handler()
        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.PROG_HOME", Path(temporary)
        ), patch("prestic.prestic._open_private_text", return_value=log), self.assertLogs(
            level="WARNING"
        ) as logs:
            handler.run_task(DiagnosticTask())

        log.close.assert_called_once()
        self.assertEqual(handler.save_state.call_args.args[1]["exit_code"], 1)
        self.assertNotIn("raw-restic-output", "\n".join(logs.output))
        self.assertIn("Private task log unavailable", str(handler.notify.call_args_list))

    def test_log_close_failure_does_not_abort_task(self):
        log = Mock()
        log.close.side_effect = OSError("disk full")
        handler = self.handler()
        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.PROG_HOME", Path(temporary)
        ), patch("prestic.prestic._open_private_text", return_value=log), self.assertLogs(
            level="WARNING"
        ):
            handler.run_task(DiagnosticTask())

        self.assertEqual(handler.save_state.call_args.args[1]["exit_code"], 1)
        self.assertIn("Private task log unavailable", str(handler.notify.call_args_list))
