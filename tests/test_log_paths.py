import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from prestic.prestic import ServiceHandler


class FakeTask:
    def __init__(self, name):
        self.name = name
        self.command = ["backup"]
        self.repository = "test-repository"

    def __getitem__(self, key):
        return {"notifications": False, "prune-logs-after": "1"}.get(key)

    def run(self, *args, **kwargs):
        return SimpleNamespace(pid=1, args=["fake-restic"], stdout=iter(()), wait=lambda: 0)

    def set_last_run(self):
        pass


class LogPathTests(unittest.TestCase):
    def test_profile_name_cannot_write_outside_log_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "prestic"
            handler = ServiceHandler.__new__(ServiceHandler)
            handler.gui = None
            handler.save_state = Mock()
            handler.set_status = Mock()
            handler.prune_old_logs = Mock()

            with patch("prestic.prestic.PROG_HOME", home):
                handler.run_task(FakeTask("x/../../outside"))

            self.assertFalse((home / "outside.txt").exists())
            files = list((home / "logs").iterdir())
            self.assertEqual(len(files), 1)
            self.assertTrue(files[0].is_file())

    def test_pruning_profile_name_does_not_match_other_logs(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "prestic"
            log_dir = home / "logs"
            log_dir.mkdir(parents=True)
            other = log_dir / "2026.01.01_00.00-other.txt"
            other.write_text("keep", encoding="utf-8")
            os.utime(other, (0, 0))
            handler = ServiceHandler.__new__(ServiceHandler)

            with patch("prestic.prestic.PROG_HOME", home):
                handler.prune_old_logs(FakeTask("*"))

            self.assertTrue(other.exists())

    def test_pruning_retains_other_profiles_and_removes_legacy_names(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "prestic"
            log_dir = home / "logs"
            log_dir.mkdir(parents=True)
            own = log_dir / "2026.01.01_00.00-name with spaces.txt"
            other = log_dir / "2026.01.01_00.00-other-name with spaces.txt"
            for path in (own, other):
                path.write_text("test", encoding="utf-8")
                os.utime(path, (0, 0))
            handler = ServiceHandler.__new__(ServiceHandler)

            with patch("prestic.prestic.PROG_HOME", home):
                handler.prune_old_logs(FakeTask("name with spaces"))

            self.assertFalse(own.exists())
            self.assertTrue(other.exists())
