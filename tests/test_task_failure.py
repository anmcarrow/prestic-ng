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
