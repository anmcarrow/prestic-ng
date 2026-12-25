import os
import tempfile
import time
import unittest
from configparser import ConfigParser
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock, patch

from prestic.prestic import BaseHandler, Profile, ServiceHandler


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
    def test_journal_settings_global_local_order_and_inheritance(self):
        config = """\
[DEFAULT]
last_journals = 9
keep_journals = 6m

[parent]
last_journals = 3

[inherited]
inherit = parent

[local]
last_journals = 2
keep_journals = 1w

[reverse]
keep_journals = invalid
last_journals = 6

[legacy]
prune-logs-after = 21

[override-legacy]
prune-logs-after = 21
last_journals = 1

[global]
command = backup
repository = /repo
"""
        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.PROG_HOME", Path(temporary)
        ):
            path = Path(temporary, "config.ini")
            path.write_text(config, encoding="utf-8")
            profiles = BaseHandler(path).profiles

        self.assertEqual(profiles["global"]["keep_journals"], 180 * 86400)
        self.assertIsNone(profiles["global"]["last_journals"])
        self.assertEqual(profiles["inherited"]["last_journals"], 3)
        self.assertIsNone(profiles["inherited"]["keep_journals"])
        self.assertEqual(profiles["local"]["keep_journals"], 7 * 86400)
        self.assertIsNone(profiles["local"]["last_journals"])
        self.assertEqual(profiles["reverse"]["last_journals"], 6)
        self.assertEqual(profiles["legacy"]["prune-logs-after"], 21)
        self.assertIsNone(profiles["legacy"]["keep_journals"])
        self.assertEqual(profiles["override-legacy"]["last_journals"], 1)
        self.assertIsNone(profiles["override-legacy"]["prune-logs-after"])

    def test_invalid_journal_settings_are_rejected(self):
        for key, value in (
            ("keep_journals", "0d"), ("keep_journals", "1h"),
            ("keep_journals", "-1d"), ("last_journals", "0"),
            ("last_journals", "-1"), ("last_journals", "1.5"),
        ):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                Profile("bad", {key: value})

    def test_global_journal_setting_uses_profile_interpolation(self):
        config = """\
[DEFAULT]
journal_period = 14d
keep_journals = %(journal_period)s

[backup]
journal_period = 1w
"""
        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.PROG_HOME", Path(temporary)
        ):
            path = Path(temporary, "config.ini")
            path.write_text(config, encoding="utf-8")
            profiles = BaseHandler(path).profiles
        self.assertEqual(profiles["backup"]["keep_journals"], 7 * 86400)

    def test_journal_age_rotation_defaults_to_two_weeks_and_includes_maintenance(self):
        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.PROG_HOME", Path(temporary)
        ):
            log_dir = Path(temporary, "logs")
            log_dir.mkdir()
            old = log_dir / ("backup-unlock-" + "a" * 32 + ".txt")
            recent = log_dir / ("backup-maintenance_check-" + "b" * 32 + ".txt")
            other = log_dir / ("other-unlock-" + "c" * 32 + ".txt")
            now = time.time()
            for path, age in ((old, 15), (recent, 13), (other, 20)):
                path.write_text("log", encoding="utf-8")
                os.utime(path, (now - age * 86400, now - age * 86400))
            handler = ServiceHandler.__new__(ServiceHandler)
            handler.prune_old_logs(Profile("backup"))
            self.assertFalse(old.exists())
            self.assertTrue(recent.exists())
            self.assertTrue(other.exists())

    def test_count_rotation_combines_log_types_and_protects_active_logs(self):
        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.PROG_HOME", Path(temporary)
        ):
            log_dir = Path(temporary, "logs")
            log_dir.mkdir()
            filenames = [
                "2026.01.01_00.00-@" + "a" * 32 + "@backup.txt",
                "backup-unlock-" + "b" * 32 + ".txt",
                "backup-maintenance_check-" + "c" * 32 + ".txt",
                "backup-maintenance_prune-" + "d" * 32 + ".txt",
                "backup-maintenance_preview-" + "e" * 32 + ".txt",
            ]
            for index, name in enumerate(filenames):
                path = log_dir / name
                path.write_text("log", encoding="utf-8")
                os.utime(path, (100 + index, 100 + index))
            handler = ServiceHandler.__new__(ServiceHandler)
            handler.state = ConfigParser(interpolation=None)
            handler.state.read_dict({"backup": {
                "started": "1", "log_file": filenames[0],
            }})
            handler.prune_old_logs(Profile("backup", {"last_journals": "2"}))
            self.assertEqual({path.name for path in log_dir.iterdir()},
                             {filenames[0], filenames[-1]})

    def test_rotation_does_not_follow_symlinks(self):
        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.PROG_HOME", Path(temporary)
        ):
            log_dir = Path(temporary, "logs")
            log_dir.mkdir()
            target = Path(temporary, "outside.txt")
            target.write_text("keep", encoding="utf-8")
            link = log_dir / ("backup-unlock-" + "a" * 32 + ".txt")
            try:
                link.symlink_to(target)
            except OSError:
                self.skipTest("symlinks unavailable")
            ServiceHandler.__new__(ServiceHandler).prune_old_logs(
                Profile("backup", {"last_journals": "1"})
            )
            self.assertTrue(link.is_symlink())
            self.assertEqual(target.read_text(encoding="utf-8"), "keep")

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
