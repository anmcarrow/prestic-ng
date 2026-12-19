import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from prestic.prestic import ServiceHandler


class TaskFailureTests(unittest.TestCase):
    def test_failure_without_output_records_status_and_does_not_unlock(self):
        task = MagicMock()
        task.name = "test"
        task.command = ["backup"]
        task.__getitem__.return_value = False
        task.run.return_value = SimpleNamespace(
            pid=1, args=["fake-restic"], stdout=iter(()), wait=lambda: 1
        )
        handler = ServiceHandler.__new__(ServiceHandler)
        handler.gui = None
        handler.save_state = Mock()
        handler.set_status = Mock()

        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.PROG_HOME", Path(temporary)
        ):
            handler.run_task(task)

        task.run.assert_called_once()
        self.assertEqual(handler.save_state.call_args.args[1]["exit_code"], 1)

    def test_stale_lock_in_last_line_still_unlocks_and_retries(self):
        task = MagicMock()
        task.name = "test"
        task.command = ["backup"]
        task.__getitem__.return_value = False
        task.run.side_effect = [
            SimpleNamespace(pid=1, stdout=iter(["details\n", "remove stale locks\n"]), wait=lambda: 1),
            SimpleNamespace(pid=2, stdout=iter(()), wait=lambda: 0),
            SimpleNamespace(pid=3, stdout=iter(["success\n"]), wait=lambda: 0),
        ]
        handler = ServiceHandler.__new__(ServiceHandler)
        handler.gui = None
        handler.save_state = Mock()
        handler.set_status = Mock()
        handler.prune_old_logs = Mock()

        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.PROG_HOME", Path(temporary)
        ):
            handler.run_task(task)

        self.assertEqual(task.run.call_count, 3)
        self.assertEqual(task.run.call_args_list[1].args[0], ["unlock"])
        self.assertEqual(handler.save_state.call_args.args[1]["exit_code"], 0)

    def test_start_failure_records_error_and_reschedules(self):
        task = MagicMock()
        task.name = "test"
        task.command = ["backup"]
        task.__getitem__.return_value = False
        task.run.side_effect = FileNotFoundError("sensitive argument")
        handler = ServiceHandler.__new__(ServiceHandler)
        handler.gui = None
        handler.save_state = Mock()
        handler.set_status = Mock()

        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.PROG_HOME", Path(temporary)
        ), self.assertLogs(level="ERROR") as logs:
            handler.run_task(task)

        self.assertEqual(handler.save_state.call_args.args[1]["exit_code"], -1)
        self.assertEqual(handler.save_state.call_args.args[1]["pid"], 0)
        self.assertIn("FAILED", handler.set_status.call_args.args[0])
        task.set_last_run.assert_called_once()
        self.assertNotIn("sensitive argument", "\n".join(logs.output))
