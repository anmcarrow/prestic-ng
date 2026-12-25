import os
import json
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
    def test_history_preserves_encoded_log_name_for_profile_with_slash(self):
        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.PROG_HOME", Path(temporary)
        ):
            config = Path(temporary, "config.ini")
            config.write_text(
                "[team/backup]\nrepository=/repo\ncommand=backup\nnotifications=false\n",
                encoding="utf-8",
            )
            handler = ServiceHandler(config)
            task = handler.tasks[0]
            task.run = Mock(return_value=SimpleNamespace(pid=1, stdout=iter(()), wait=lambda: 0))
            handler.gui = None
            handler.set_status = Mock()
            handler.run_task(task)
            state = ConfigParser(interpolation=None)
            state.read(Path(temporary, "status.ini"))
            history = json.loads(state["team/backup"]["run_history"])
            self.assertIn("team%2Fbackup", history[-1]["log_file"])
            self.assertTrue(Path(temporary, "logs", history[-1]["log_file"]).is_file())

    def test_completed_run_history_is_bounded_and_recovers_invalid_history(self):
        task = Profile("backup", {"command": ["backup"], "notifications": False})
        task.run = Mock(return_value=SimpleNamespace(pid=1, stdout=iter(()), wait=lambda: 0))
        handler = ServiceHandler.__new__(ServiceHandler)
        handler.state = ConfigParser()
        handler.state.read_dict({"backup": {"run_history": json.dumps([
            {"finished": number, "status": "success", "duration": 1, "exit_code": 0}
            for number in range(50)
        ])}})
        handler.gui = None
        handler.set_status = Mock()
        handler.prune_old_logs = Mock()
        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.PROG_HOME", Path(temporary)
        ):
            handler.run_task(task)
            history = json.loads(handler.state["backup"]["run_history"])
            self.assertEqual(len(history), 50)
            self.assertEqual(history[0]["finished"], 1)
            first_log = history[-1]["log_file"]
            handler.state["backup"]["run_history"] = "invalid"
            handler.run_task(task)
            history = json.loads(handler.state["backup"]["run_history"])
            self.assertEqual(len(history), 2)
            self.assertEqual(history[0]["log_file"], first_log)
            self.assertNotEqual(history[-1]["log_file"], first_log)
            self.assertTrue(Path(temporary, "logs", first_log).is_file())

    def test_first_recorded_run_preserves_previous_legacy_result(self):
        task = Profile("backup", {"command": ["backup"], "notifications": False})
        task.run = Mock(return_value=SimpleNamespace(pid=1, stdout=iter(()), wait=lambda: 0))
        handler = ServiceHandler.__new__(ServiceHandler)
        handler.state = ConfigParser(interpolation=None)
        handler.state.read_dict({"backup": {
            "last_run": "100", "last_completed_status": "failed",
            "last_completed_duration": "12", "log_file": "older.txt",
        }})
        handler.gui = None
        handler.set_status = Mock()
        handler.prune_old_logs = Mock()
        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.PROG_HOME", Path(temporary)
        ):
            handler.run_task(task)
        history = json.loads(handler.state["backup"]["run_history"])
        self.assertEqual([entry["status"] for entry in history], ["failed", "success"])
        self.assertEqual(history[0]["log_file"], "older.txt")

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
            history = json.loads(persisted["documents"]["run_history"])
            self.assertEqual(history[-1]["status"], "interrupted")
            self.assertEqual(history[-1]["duration"], 50)

    def test_restart_recovers_multiple_starts_without_process_pids(self):
        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.PROG_HOME", Path(temporary)
        ), patch("prestic.prestic.time.time", return_value=200):
            root = Path(temporary)
            (root / "config.ini").write_text(
                "[backup]\nrepository=/repo\ncommand=backup\n"
                "[prune]\nrepository=/repo\ncommand=forget --prune\n",
                encoding="utf-8",
            )
            (root / "status.ini").write_text(
                "[backup]\nstarted=150\npid=0\nlast_run_status=running\n"
                "[prune]\nstarted=160\npid=0\nlast_run_status=running\n",
                encoding="utf-8",
            )

            ServiceHandler(root / "config.ini")
            state = ConfigParser()
            state.read(root / "status.ini")
            for name in ("backup", "prune"):
                with self.subTest(task=name):
                    self.assertEqual(state[name]["started"], "0")
                    self.assertEqual(state[name]["last_run_status"], "interrupted")
                    self.assertEqual(json.loads(state[name]["run_history"])[-1]["status"], "interrupted")

    def test_restart_records_interrupted_checks_separately(self):
        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.PROG_HOME", Path(temporary)
        ), patch("prestic.prestic.time.time", return_value=200):
            root = Path(temporary)
            (root / "config.ini").write_text(
                "[backup]\nrepository=/repo\ncommand=backup\n", encoding="utf-8"
            )
            (root / "status.ini").write_text(
                "[backup]\nlast_successful_backup=100\nrun_history=[]\n"
                "maintenance_check_status=running\nmaintenance_check_started=150\n"
                "maintenance_check_data_status=running\nmaintenance_check_data_started=160\n",
                encoding="utf-8",
            )
            ServiceHandler(root / "config.ini")
            state = ConfigParser()
            state.read(root / "status.ini")
            for operation in ("maintenance_check", "maintenance_check_data"):
                self.assertEqual(state["backup"][f"{operation}_status"], "interrupted")
                self.assertEqual(json.loads(state["backup"][f"{operation}_history"])[-1]["status"], "interrupted")
            self.assertEqual(state["backup"]["last_successful_backup"], "100")
            self.assertEqual(state["backup"]["run_history"], "[]")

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
                history = json.loads(handler.state[name]["run_history"])
                self.assertEqual(len(history), 1)
                self.assertEqual(history[0]["status"], expected_status)
                self.assertEqual(history[0]["exit_code"], return_code)
