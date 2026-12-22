import os
import tempfile
import time
import unittest
from pathlib import Path
from threading import Event, Thread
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
    def test_running_task_log_is_flushed_before_the_task_finishes(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "prestic"
            release_output = Event()
            task = FakeTask("streaming")

            def read_output():
                yield b"visible before task exit\n"
                release_output.wait(timeout=5)

            task.run = lambda *args, **kwargs: SimpleNamespace(
                pid=1,
                args=["fake-restic"],
                stdout=read_output(),
                wait=lambda: 0,
            )
            handler = ServiceHandler.__new__(ServiceHandler)
            handler.gui = None
            handler.save_state = Mock()
            handler.set_status = Mock()
            handler.prune_old_logs = Mock()
            handler.send_external_notifications = Mock()
            worker = Thread(target=handler.run_task, args=(task,), daemon=True)

            with patch("prestic.prestic.PROG_HOME", home):
                worker.start()
                try:
                    log_path = None
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline:
                        files = list((home / "logs").glob("*.txt")) if (home / "logs").exists() else []
                        if files and "visible before task exit" in files[0].read_text(encoding="utf-8"):
                            log_path = files[0]
                            break
                        time.sleep(0.01)
                    self.assertIsNotNone(log_path)
                finally:
                    release_output.set()
                    worker.join(timeout=5)

            self.assertFalse(worker.is_alive())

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
            unique = log_dir / ("2026.01.01_00.00-@" + "a" * 32 + "@name%20with%20spaces.txt")
            other = log_dir / "2026.01.01_00.00-other-name with spaces.txt"
            for path in (own, unique, other):
                path.write_text("test", encoding="utf-8")
                os.utime(path, (0, 0))
            handler = ServiceHandler.__new__(ServiceHandler)

            with patch("prestic.prestic.PROG_HOME", home):
                handler.prune_old_logs(FakeTask("name with spaces"))

            self.assertFalse(own.exists())
            self.assertFalse(unique.exists())
            self.assertTrue(other.exists())
