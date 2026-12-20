import os
import tempfile
import unittest
from configparser import ConfigParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from prestic.prestic import (
    BaseHandler,
    Profile,
    ServiceHandler,
    _classify_task_result,
)


class RunStateTests(unittest.TestCase):
    def test_legacy_state_loads_without_inventing_backup_success(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "home"
            home.mkdir()
            config = root / "config.ini"
            config.write_text(
                "[documents]\nrepository = /repo\ncommand = backup\n",
                encoding="utf-8",
            )
            (home / "status.ini").write_text(
                "[documents]\nlast_run = 1700000000\nexit_code = 0\n",
                encoding="utf-8",
            )

            with patch("prestic.prestic.PROG_HOME", home):
                handler = BaseHandler(config)

            self.assertEqual(handler.tasks[0].last_run.timestamp(), 1_700_000_000)
            self.assertFalse(handler.state.has_option("documents", "last_successful_backup"))

    def test_unfinished_run_is_recorded_as_interrupted_on_restart(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "home"
            home.mkdir()
            config = root / "config.ini"
            config.write_text(
                "[documents]\nrepository = /repo\ncommand = backup\n",
                encoding="utf-8",
            )
            status_file = home / "status.ini"
            status_file.write_text(
                "[documents]\n"
                "started = 150\n"
                "pid = 123\n"
                "last_run = 100\n"
                "exit_code = 0\n"
                "last_successful_backup = 90\n"
                "last_completed_status = success\n",
                encoding="utf-8",
            )

            with patch("prestic.prestic.PROG_HOME", home), patch(
                "prestic.prestic.time.time", return_value=200
            ):
                handler = ServiceHandler(config)

            state = handler.state["documents"]
            self.assertEqual(state.get("started"), "0")
            self.assertEqual(state.get("pid"), "0")
            self.assertEqual(state.get("last_run_status"), "interrupted")
            self.assertEqual(state.getfloat("last_run_finished"), 200)
            self.assertEqual(state.getfloat("last_run_duration"), 50)
            self.assertEqual(state.getfloat("last_run"), 100)
            self.assertEqual(state.getfloat("last_successful_backup"), 90)
            self.assertEqual(state.get("last_completed_status"), "success")

            persisted = ConfigParser()
            persisted.read(status_file)
            self.assertEqual(persisted["documents"]["last_run_status"], "interrupted")

    def test_state_write_is_atomic_and_keeps_old_file_on_replace_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            status_file = home / "status.ini"
            status_file.write_text("[task]\nvalue = old\n", encoding="utf-8")
            handler = BaseHandler.__new__(BaseHandler)
            handler.state = ConfigParser()
            handler.state.read_string("[task]\nvalue = new\n")

            with patch("prestic.prestic.PROG_HOME", home), patch(
                "prestic.prestic.os.replace", side_effect=OSError("replace failed")
            ), self.assertRaises(OSError):
                handler._write_state()

            self.assertEqual(
                status_file.read_text(encoding="utf-8"),
                "[task]\nvalue = old\n",
            )
            self.assertEqual(list(home.glob(".status.ini.*")), [])

    @unittest.skipUnless(os.name == "posix", "POSIX hard-link checks required")
    def test_state_write_rejects_hard_links_without_modifying_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            target = home / "target.ini"
            target.write_text("[task]\nvalue = keep\n", encoding="utf-8")
            status_file = home / "status.ini"
            try:
                os.link(target, status_file)
            except OSError as error:
                self.skipTest(f"hard links unavailable: {error}")

            handler = BaseHandler.__new__(BaseHandler)
            handler.state = ConfigParser()
            handler.state.read_string("[task]\nvalue = changed\n")
            with patch("prestic.prestic.PROG_HOME", home), self.assertRaises(OSError):
                handler._write_state()

            self.assertEqual(target.read_text(encoding="utf-8"), "[task]\nvalue = keep\n")

    def test_result_classification_distinguishes_backup_outcomes(self):
        backup = Profile("backup", {"command": ["backup"]})
        dry_run = Profile("dry-run", {"command": ["backup"], "args": ["--dry-run"]})
        command_dry_run = Profile("command-dry-run", {"command": ["backup", "--dry-run=true"]})
        flag_dry_run = Profile("flag-dry-run", {"command": ["backup"], "flag.dry-run": "true"})
        check = Profile("check", {"command": ["check"]})

        self.assertEqual(_classify_task_result(backup, 0), "success")
        self.assertEqual(_classify_task_result(backup, 3), "partial")
        self.assertEqual(_classify_task_result(dry_run, 0), "dry_run")
        self.assertEqual(_classify_task_result(command_dry_run, 0), "dry_run")
        self.assertEqual(_classify_task_result(flag_dry_run, 0), "dry_run")
        self.assertEqual(_classify_task_result(check, 0), "success")
        self.assertEqual(_classify_task_result(check, 3), "failed")
        self.assertEqual(_classify_task_result(backup, -2), "cancelled")
        self.assertEqual(_classify_task_result(backup, 0xC000013A), "cancelled")
        self.assertEqual(_classify_task_result(backup, -15), "interrupted")
        self.assertEqual(
            _classify_task_result(backup, -1, process_started=False),
            "failed",
        )

    def test_only_complete_backup_updates_last_successful_timestamp(self):
        cases = [
            ("backup", ["backup"], [], 0, "success", True),
            ("partial", ["backup"], [], 3, "partial", False),
            ("dry-run", ["backup"], ["--dry-run"], 0, "dry_run", False),
            ("check", ["check"], [], 0, "success", False),
            ("forget", ["forget"], [], 0, "success", False),
        ]

        for name, command, args, return_code, expected_status, updates_success in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                task = Profile(
                    name,
                    {
                        "command": command,
                        "args": args,
                        "notifications": False,
                    },
                )
                task.run = Mock(
                    return_value=SimpleNamespace(
                        pid=1,
                        stdout=iter(()),
                        wait=lambda: return_code,
                    )
                )
                handler = ServiceHandler.__new__(ServiceHandler)
                handler.state = ConfigParser()
                handler.state.read_string(
                    f"[{name}]\nlast_successful_backup = 42\n"
                )
                handler.gui = None
                handler.set_status = Mock()
                handler.prune_old_logs = Mock()

                with patch("prestic.prestic.PROG_HOME", Path(temporary)):
                    handler.run_task(task)

                state = handler.state[name]
                self.assertEqual(state.get("last_run_status"), expected_status)
                self.assertEqual(state.get("started"), "0")
                self.assertEqual(
                    handler.state.has_option(name, "last_successful_backup"),
                    True,
                )
                if updates_success:
                    self.assertGreater(state.getfloat("last_successful_backup"), 42)
                else:
                    self.assertEqual(state.getfloat("last_successful_backup"), 42)
                self.assertEqual(
                    handler.state.has_option(name, "last_completed_status"),
                    True,
                )
