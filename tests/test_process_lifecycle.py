import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from configparser import ConfigParser
from datetime import datetime
from pathlib import Path
from threading import Event, Lock, Thread
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from prestic.prestic import (
    Profile,
    BaseHandler,
    ServiceHandler,
    _maintenance_fingerprint,
    _open_private_text,
    _retention_group,
    _render_retention_group_preview,
    _terminate_process_tree,
    read_task_control_result,
    request_task_control,
    task_status,
)


class ProcessLifecycleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        patcher = patch("prestic.prestic.PROG_HOME", Path(temporary.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_handler(self):
        handler = ServiceHandler.__new__(ServiceHandler)
        handler.state = ConfigParser()
        handler.gui = None
        handler.set_status = Mock()
        handler.prune_old_logs = Mock()
        handler.cancel_event = Event()
        handler._active_process_lock = Lock()
        handler._termination_lock = Lock()
        handler._active_process = None
        handler._task_finished = Event()
        handler._task_finished.set()
        handler._task_cancelled = False
        handler.shutdown_grace_seconds = 3
        handler._config_matches_loaded = Mock(return_value=True)
        return handler

    def make_task(self, name="backup", **options):
        properties = {
            "command": ["backup"],
            "notifications": False,
            **options,
        }
        return Profile(name, properties)

    def test_gui_task_starts_and_finishes_without_tray_icon_errors(self):
        handler = self.make_handler()
        handler.gui = Mock()
        handler._task_cancel_event = Event()
        task = self.make_task()
        task.run = Mock(return_value=SimpleNamespace(
            pid=os.getpid(), stdout=iter(["done\n"]), poll=lambda: 0, wait=lambda: 0
        ))

        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.PROG_HOME", Path(temporary)
        ):
            handler.run_task(task)

        task.run.assert_called_once()
        self.assertEqual(handler.state["backup"]["last_run_status"], "success")
        self.assertEqual(handler.state["backup"]["started"], "0")

    def test_unexpected_error_marks_attempt_interrupted_and_closes_journal(self):
        handler = self.make_handler()
        handler._task_cancel_event = Event()
        handler.state.read_dict({"backup": {
            "last_run": "100", "last_completed_status": "success",
            "last_successful_backup": "100",
        }})
        task = self.make_task()
        task.run = Mock(side_effect=RuntimeError("unexpected failure"))
        journals = []

        def open_log(*args, **kwargs):
            journal = _open_private_text(*args, **kwargs)
            journals.append(journal)
            return journal

        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.PROG_HOME", Path(temporary)
        ), patch("prestic.prestic._open_private_text", side_effect=open_log):
            with self.assertRaisesRegex(RuntimeError, "unexpected failure"):
                handler.run_task(task)
            self.assertEqual(len(journals), 1)
            self.assertTrue(journals[0].closed)
            state = handler.state["backup"]
            self.assertEqual(state["started"], "0")
            self.assertEqual(state["pid"], "0")
            self.assertEqual(state["last_run_status"], "interrupted")
            self.assertEqual(state["last_completed_status"], "success")
            self.assertEqual(state["last_successful_backup"], "100")
            self.assertEqual(json.loads(state["run_history"])[-1]["status"], "interrupted")
            self.assertEqual(task_status(task, handler.state)["activity"], "idle")
            self.assertTrue(handler._task_finished.is_set())

    def test_retention_policy_is_inherited_and_rejects_unsafe_arguments(self):
        parent = Profile("parent", {"retention-policy": "--keep-daily=7 --keep-weekly 4"})
        child = Profile("child")
        child.inherit(parent)
        self.assertEqual(child["retention-policy"], ["--keep-daily", "7", "--keep-weekly", "4"])
        for policy in ("--keep-last 0", "--keep-daily -1", "--keep-last",
                       "--prune", "--keep-last 1 --repo /other", "--keep-tag confidential"):
            with self.subTest(policy=policy), self.assertRaises(ValueError):
                Profile("invalid", {"retention-policy": policy})
        with self.assertRaises(ValueError):
            child["retention-policy"] = "--keep-last 0"
        self.assertEqual(child["retention-policy"], ["--keep-daily", "7", "--keep-weekly", "4"])

    def test_retention_group_requires_explicit_complete_exact_configuration(self):
        task = self.make_task()
        self.assertIsNone(_retention_group(task))
        task["retention-host"] = "host"
        with self.assertRaises(ValueError):
            _retention_group(task)
        task["retention-paths"] = '"/one path" /two'
        task["retention-tags"] = ""
        self.assertEqual(_retention_group(task), ("host", ["/one path", "/two"], []))
        task["retention-tags"] = "tag tag"
        with self.assertRaises(ValueError):
            _retention_group(task)

    def test_prune_schedule_is_explicit_and_never_inherited(self):
        config = """\
[DEFAULT]
prune-schedule = daily at 01:00
[parent]
repository = /repo
command = backup
prune-schedule = daily at 02:00
[child]
inherit = parent
[explicit]
inherit = parent
prune-schedule = weekly at 03:00
"""
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary, "config.ini")
            path.write_text(config, encoding="utf-8")
            handler = BaseHandler(path)
        self.assertIsNone(handler.profiles["child"]["prune-schedule"])
        self.assertIsNone(handler.profiles["child"].next_prune_run)
        self.assertIsNotNone(handler.profiles["parent"].next_prune_run)
        self.assertIsNotNone(handler.profiles["explicit"].next_prune_run)
        with self.assertRaises(ValueError):
            self.make_task(**{"prune-schedule": "invalid"})
        explicit = handler.profiles["explicit"]
        previous = explicit.next_prune_run
        with self.assertRaises(ValueError):
            explicit["prune-schedule"] = "invalid"
        self.assertEqual(explicit["prune-schedule"], "weekly at 03:00")
        self.assertEqual(explicit.next_prune_run, previous)

    def test_check_options_are_explicit_and_subset_supports_percent(self):
        config = """\
[DEFAULT]
check-schedule = daily at 01:00
check-notification-events = metadata-failed
[parent]
repository = /repo
command = backup
check-schedule = daily at 02:00
check-data-schedule = daily at 03:00
check-data-subset = 5%
check-notification-events = data-failed
[child]
inherit = parent
"""
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary, "config.ini")
            path.write_text(config, encoding="utf-8")
            handler = BaseHandler(path)
        child = handler.profiles["child"]
        self.assertEqual(child["check-data-subset"], "5%")
        self.assertIsNone(child["check-schedule"])
        self.assertIsNone(child["check-data-schedule"])
        self.assertEqual(child["check-notification-events"], [])
        self.assertEqual(handler.profiles["parent"]["check-notification-events"], ["data-failed"])
        for value in ("0", "0%", "101%", "2/1", "1/0", "-1", "5%%", "1 MB", "--read-data"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.make_task(**{"check-data-subset": value})
        for value in ("1/5", "0.5%", "100%", "10M", "100"):
            self.assertEqual(self.make_task(**{"check-data-subset": value})["check-data-subset"], value)
        with self.assertRaises(ValueError):
            self.make_task(**{"check-notification-events": "error"})

    def test_checks_record_separate_history_without_changing_backup(self):
        handler = self.make_handler()
        handler._task_cancel_event = Event()
        handler.send_external_notifications = Mock()
        handler.state.read_dict({"backup": {"last_successful_backup": "123", "run_history": "[]"}})
        task = self.make_task(**{"repository": "/repo", "check-data-subset": "5%"})
        task.run = Mock(side_effect=[
            SimpleNamespace(poll=lambda: 0, wait=lambda: 0),
            SimpleNamespace(poll=lambda: 0, wait=lambda: 1),
        ])
        handler.run_task(task, action="maintenance-check")
        handler.run_task(task, action="maintenance-check-data")
        state = handler.state["backup"]
        self.assertEqual(json.loads(state["maintenance_check_history"])[-1]["status"], "success")
        self.assertEqual(json.loads(state["maintenance_check_data_history"])[-1]["status"], "failed")
        self.assertEqual(state["last_successful_backup"], "123")
        self.assertEqual(state["run_history"], "[]")
        self.assertEqual(task.run.call_args_list[1].args[0], ["check", "--read-data-subset", "5%"])
        handler.send_external_notifications.assert_not_called()
        task["check-notification-events"] = "data-failed"
        handler._notify_check_result(task, "maintenance_check_data", "failed")
        handler.send_external_notifications.assert_called_once_with(
            task, "data-failed", "Repository data check: failed", events=["data-failed"]
        )
        handler._config_matches_loaded.return_value = False
        handler._notify_check_result(task, "maintenance_check_data", "failed")
        self.assertEqual(handler.send_external_notifications.call_count, 1)

    def test_check_schedules_skip_late_runs_and_missing_subset(self):
        handler = self.make_handler()
        handler.run_task = Mock()
        task = self.make_task(**{
            "repository": "/repo", "check-schedule": "daily at 01:00",
            "check-data-schedule": "daily at 02:00",
        })
        now = float(int(time.time()))
        with patch("prestic.prestic.time.time", return_value=now):
            task.next_check_run = datetime.fromtimestamp(now - 60)
            handler.run_scheduled_check(task, "check-schedule")
            handler.run_task.assert_called_once_with(task, action="maintenance-check")
            handler.run_task.reset_mock()
            task.next_check_run = datetime.fromtimestamp(now - 61)
            handler.run_scheduled_check(task, "check-schedule")
            handler.run_task.assert_not_called()
            task.next_check_data_run = datetime.fromtimestamp(now)
            handler.run_scheduled_check(task, "check-data-schedule")
            handler.run_task.assert_not_called()
            self.assertEqual(handler.state["backup"]["maintenance_check_data_status"], "failed")
            self.assertGreater(task.next_check_data_run.timestamp(), now)
            task["check-data-subset"] = "1/10"
            task.next_check_data_run = datetime.fromtimestamp(now)
            handler.run_scheduled_check(task, "check-data-schedule")
            handler.run_task.assert_called_once_with(task, action="maintenance-check-data")

    def test_scheduler_runs_checks_without_backup_schedule(self):
        handler = self.make_handler()
        task = self.make_task(**{"repository": "/repo", "check-schedule": "daily at 01:00"})
        task.next_check_run = datetime.fromtimestamp(int(time.time()) - 1)
        handler.tasks = [task]
        handler.running = True
        handler._scheduler_event = SimpleNamespace(clear=Mock(), wait=Mock())
        handler._next_manual_task = Mock(return_value=None)
        handler.check_stale_tasks = Mock()

        def finish(selected, schedule):
            self.assertIs(selected, task)
            self.assertEqual(schedule, "check-schedule")
            selected.next_check_run = None
            handler.running = False

        handler.run_scheduled_check = Mock(side_effect=finish)
        handler.proc_scheduler()
        handler.run_scheduled_check.assert_called_once_with(task, "check-schedule")

    def test_pruning_rejects_changed_or_missing_configuration_file(self):
        config = ("[backup]\nrepository = /repo\ncommand = backup\nnotifications = false\n"
                  "retention-policy = --keep-last 1\nretention-host = host\n"
                  "retention-paths = /data\nretention-tags =\n"
                  "prune-schedule = daily at 01:00\n")
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary, "config.ini")
            path.write_text(config, encoding="utf-8")
            handler = ServiceHandler(path, headless=True)
            handler.set_status = Mock()
            handler.gui = None
            self.assertTrue(handler._config_matches_loaded())
            path.write_text(config.replace("prune-schedule = daily at 01:00\n", ""), encoding="utf-8")
            self.assertFalse(handler._config_matches_loaded())
            task = handler.tasks[0]
            task.run = Mock()
            task.next_prune_run = datetime.now().replace(microsecond=0)
            handler.run_scheduled_prune(task)
            task.run.assert_not_called()
            self.assertEqual(handler.state["backup"]["maintenance_prune_status"], "failed")
            path.unlink()
            self.assertFalse(handler._config_matches_loaded())

    def test_scheduled_prune_window_and_failed_attempt_are_not_retried(self):
        handler = self.make_handler()
        handler.run_task = Mock()
        task = self.make_task(**{"prune-schedule": "daily at 01:00"})
        now = float(int(time.time()))
        with patch("prestic.prestic.time.time", return_value=now):
            task.next_prune_run = datetime.fromtimestamp(now - 59)
            handler.run_scheduled_prune(task)
            handler.run_task.assert_called_once()
            self.assertGreater(task.next_prune_run.timestamp(), now)
            handler.run_task.reset_mock()
            task.next_prune_run = datetime.fromtimestamp(now - 60)
            handler.run_scheduled_prune(task)
            handler.run_task.assert_called_once()
            handler.run_task.reset_mock()
            task.next_prune_run = datetime.fromtimestamp(now - 61)
            handler.run_scheduled_prune(task)
            handler.run_task.assert_not_called()
            self.assertGreater(task.next_prune_run.timestamp(), now)
            task.next_prune_run = datetime.fromtimestamp(now)
            handler.run_task.side_effect = RuntimeError("failed")
            with self.assertRaises(RuntimeError):
                handler.run_scheduled_prune(task)
            self.assertGreater(task.next_prune_run.timestamp(), now)

    def test_scheduler_checks_prune_without_backup_schedule(self):
        handler = self.make_handler()
        handler.tasks = [self.make_task(**{"prune-schedule": "daily at 01:00"})]
        task = handler.tasks[0]
        task.next_prune_run = datetime.fromtimestamp(int(time.time()) - 1)
        handler.running = True
        handler._scheduler_event = SimpleNamespace(clear=Mock(), wait=Mock())
        handler._next_manual_task = Mock(return_value=None)
        handler.check_stale_tasks = Mock()

        def finish(selected):
            self.assertIs(selected, task)
            selected.next_prune_run = None
            handler.running = False

        handler.run_scheduled_prune = Mock(side_effect=finish)
        handler.proc_scheduler()
        handler.run_scheduled_prune.assert_called_once_with(task)

    def test_scheduled_prune_requires_group_and_aborts_if_schedule_changes(self):
        handler = self.make_handler()
        handler._task_cancel_event = Event()
        task = self.make_task(**{
            "repository": "/repo", "retention-policy": "--keep-last 1",
            "prune-schedule": "daily at 01:00",
        })
        task.run = Mock()
        task.next_prune_run = datetime.now().replace(microsecond=0)
        handler.run_scheduled_prune(task)
        task.run.assert_not_called()
        self.assertEqual(handler.state["backup"]["maintenance_prune_status"], "failed")

        task["retention-host"] = "host"
        task["retention-paths"] = "/data"
        task["retention-tags"] = ""
        entry = {
            "host": "host", "paths": ["/data"], "tags": [],
            "keep": [{"id": "1" * 64, "hostname": "host", "paths": ["/data"]}],
            "remove": [{"id": "2" * 64, "hostname": "host", "paths": ["/data"]}],
        }

        def fake_restic(command, **kwargs):
            kwargs["stdout"].write(json.dumps([entry]))
            kwargs["stdout"].flush()
            if task.run.call_count == 2:
                task["prune-schedule"] = "weekly at 02:00"
            return SimpleNamespace(poll=lambda: 0, wait=lambda: 0)

        task.run.side_effect = fake_restic
        task.next_prune_run = datetime.now().replace(microsecond=0)
        handler.run_scheduled_prune(task)
        self.assertEqual(handler.state["backup"]["maintenance_prune_status"], "failed")
        self.assertEqual(task.run.call_count, 2)
        self.assertTrue(all("--dry-run" in call.args[0] for call in task.run.call_args_list))
        task.run.reset_mock(side_effect=True)
        handler.cancel_event.set()
        task.next_prune_run = datetime.now().replace(microsecond=0)
        handler.run_scheduled_prune(task)
        task.run.assert_not_called()
        self.assertEqual(handler.state["backup"]["maintenance_prune_status"], "cancelled")

    def test_group_preview_rejects_invalid_restic_output(self):
        from io import StringIO

        with self.assertRaises(ValueError):
            _render_retention_group_preview(StringIO('[{"paths":[null]}]'), ("host", ["/a"], []))
        with self.assertRaises(ValueError):
            _render_retention_group_preview(
                StringIO('[{"host":"host","paths":["/a"],"remove":[{"id":"invalid"}]}]'),
                ("host", ["/a"], []),
            )

    def test_group_preview_rejects_unrelated_or_all_removed_snapshots(self):
        from io import StringIO

        def snapshot(number, host):
            return {"id": f"{number:064x}", "hostname": host, "paths": ["/a"], "tags": []}

        for keep, remove in (([snapshot(1, "other")], [snapshot(2, "host")]),
                             ([], [snapshot(2, "host")]),
                             ([snapshot(1, "host")], [snapshot(1, "host")])):
            entry = {"host": "host", "paths": ["/a"], "tags": [], "keep": keep, "remove": remove}
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                _render_retention_group_preview(StringIO(json.dumps([entry])), ("host", ["/a"], []))

    def test_prune_rejects_more_than_256_removals(self):
        handler = self.make_handler()
        handler._task_cancel_event = Event()
        task = self.make_task(**{
            "repository": "/repo", "retention-policy": "--keep-last 1",
            "retention-host": "host", "retention-paths": "/data", "retention-tags": "",
        })

        def snapshot(number):
            return {"id": f"{number:064x}", "hostname": "host", "paths": ["/data"], "tags": []}

        entry = {"host": "host", "paths": ["/data"], "tags": [],
                 "keep": [snapshot(0)], "remove": [snapshot(i) for i in range(1, 258)]}

        def fake_restic(command, **kwargs):
            kwargs["stdout"].write(json.dumps([entry]))
            kwargs["stdout"].flush()
            return SimpleNamespace(poll=lambda: 0, wait=lambda: 0)

        task.run = Mock(side_effect=fake_restic)
        handler.run_task(task, action="maintenance-preview")
        token = handler.state["backup"]["maintenance_preview_token"]
        handler._run_maintenance(task, "maintenance-prune", preview_token=token)
        self.assertEqual(handler.state["backup"]["maintenance_prune_status"], "failed")
        self.assertEqual(handler.state["backup"]["maintenance_preview_token"], "")
        self.assertEqual(task.run.call_count, 2)
        self.assertTrue(all("--dry-run" in call.args[0] for call in task.run.call_args_list))

    def test_prune_does_not_run_without_private_log(self):
        handler = self.make_handler()
        handler._task_cancel_event = Event()
        task = self.make_task(**{"repository": "/repo"})
        task.run = Mock()
        with patch("prestic.prestic._open_private_text", side_effect=OSError("unavailable")):
            handler._run_repository_operation(task, "maintenance_prune", ["forget", "--prune", "0" * 64])
        task.run.assert_not_called()
        self.assertEqual(handler.state["backup"]["maintenance_prune_status"], "failed")

    def test_maintenance_runs_on_selected_profile_without_changing_backup_state(self):
        handler = self.make_handler()
        handler._task_cancel_event = Event()
        task = self.make_task(**{"repository": "/repo", "retention-policy": "--keep-last 1"})
        sentinel = object()
        task.next_run = sentinel
        handler.state.read_dict({"backup": {
            "last_run_status": "success", "last_successful_backup": "123", "run_history": "[]",
        }})
        process = SimpleNamespace(poll=lambda: 0, wait=lambda: 0)
        task.run = Mock(return_value=process)
        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.PROG_HOME", Path(temporary)
        ):
            handler.run_task(task, action="maintenance-check")
            handler.run_task(task, action="maintenance-preview")
            state = handler.state["backup"]
            self.assertEqual(state["maintenance_check_status"], "success")
            self.assertEqual(state["maintenance_preview_status"], "success")
            self.assertTrue(Path(temporary, "logs", state["maintenance_check_log_file"]).is_file())
            self.assertTrue(Path(temporary, "logs", state["maintenance_preview_log_file"]).is_file())
            self.assertEqual(state["last_run_status"], "success")
            self.assertEqual(state["last_successful_backup"], "123")
            self.assertEqual(state["run_history"], "[]")
        self.assertIs(task.next_run, sentinel)
        self.assertEqual(task.run.call_args_list[0].args[0], ["check"])
        self.assertEqual(task.run.call_args_list[1].args[0], ["forget", "--keep-last", "1", "--dry-run"])
        self.assertTrue(all(not call.kwargs["update_schedule"] for call in task.run.call_args_list))

    def test_preview_without_policy_and_prune_never_run_restic(self):
        handler = self.make_handler()
        handler._task_cancel_event = Event()
        task = self.make_task(**{"repository": "/repo"})
        task.run = Mock()
        with self.assertRaises(ValueError):
            handler.run_task(task, action="maintenance-preview")
        task["retention-policy"] = "--keep-last 1"
        handler.run_task(task, action="maintenance-prune")
        self.assertEqual(handler.state["backup"]["maintenance_prune_status"], "failed")
        task.run.assert_not_called()

    @unittest.skipUnless(shutil.which("restic"), "restic is not installed")
    def test_real_preview_preserves_snapshots_from_multiple_groups(self):
        restic = shutil.which("restic")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            (source / "file").write_text("synthetic", encoding="utf-8")
            extra = root / "extra"
            extra.mkdir()
            (extra / "file").write_text("synthetic", encoding="utf-8")
            env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "HOME": temporary,
                "RESTIC_REPOSITORY": str(root / "repo"),
                "RESTIC_PASSWORD": "synthetic-test-password",
                "RESTIC_CACHE_DIR": str(root / "cache"),
            }
            if os.environ.get("SYSTEMROOT"):
                env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]

            def invoke(*args):
                return subprocess.run(
                    [restic, *args], env=env, check=True, capture_output=True, text=True,
                ).stdout

            invoke("init")
            for host, tag in (("synthetic-a", "green"), ("synthetic-a", ""), ("synthetic-b", "green")):
                for day in ("01", "02"):
                    flags = ["--tag", tag] if tag else []
                    invoke("backup", str(source), "--host", host, *flags, "--time", f"2025-01-{day} 12:00:00")
            for day in ("01", "02"):
                invoke("backup", str(source), str(extra), "--host", "synthetic-a",
                       "--tag", "green", "--time", f"2025-01-{day} 12:00:00")
            snapshots = json.loads(invoke("snapshots", "--json"))
            before = {item["id"] for item in snapshots}
            snapshot_path = next(item["paths"][0] for item in snapshots
                                 if item["hostname"] == "synthetic-a" and len(item["paths"]) == 1)
            handler = self.make_handler()
            handler._task_cancel_event = Event()
            handler._active_task_lock = Lock()
            handler._active_task_name = None
            handler._pending_manual_tasks = []
            handler._pending_manual_guards = {}
            handler._scheduler_event = Event()
            task = self.make_task(**{
                "repository": str(root / "repo"),
                "password": "synthetic-test-password",
                "retention-policy": "--keep-last 1",
                "check-data-subset": "100%",
            })
            handler.tasks = [task]
            with patch.dict(os.environ, env, clear=True), patch("prestic.prestic.PROG_HOME", root / "state"):
                handler.run_task(task, action="maintenance-check")
                handler.run_task(task, action="maintenance-check-data")
                self.assertEqual(handler.state["backup"]["maintenance_check_status"], "success")
                self.assertEqual(handler.state["backup"]["maintenance_check_data_status"], "success")
                self.assertNotIn("last_successful_backup", handler.state["backup"])
                self.assertEqual(before, {item["id"] for item in json.loads(invoke("snapshots", "--json"))})
                handler.run_task(task, action="maintenance-preview")
                state = handler.state["backup"]
                self.assertEqual(state["maintenance_preview_status"], "success")
                log = (root / "state" / "logs" / state["maintenance_preview_log_file"]).read_text()
                self.assertIn("remove", log.lower())
                task["retention-host"] = "synthetic-a"
                task["retention-paths"] = [snapshot_path]
                for tag in ("green", ""):
                    task["retention-tags"] = tag
                    handler.run_task(task, action="maintenance-preview")
                    self.assertEqual(state["maintenance_preview_status"], "success")
                    log = (root / "state" / "logs" / state["maintenance_preview_log_file"]).read_text()
                    expected = {
                        item["id"] for item in snapshots
                        if item["hostname"] == "synthetic-a" and (item.get("tags") or []) == ([tag] if tag else [])
                        and item["paths"] == [snapshot_path]
                    }
                    self.assertEqual(len(expected), 2)
                    for snapshot_id in before:
                        self.assertEqual(snapshot_id in log, snapshot_id in expected)
                    self.assertIn("Remove: 1", log)
                self.assertEqual(before, {item["id"] for item in json.loads(invoke("snapshots", "--json"))})
                task["retention-tags"] = "green"
                handler.run_task(task, action="maintenance-preview")
                token = state["maintenance_preview_token"]
                invoke("backup", str(source), "--host", "synthetic-a", "--tag", "green",
                       "--time", "2025-01-03 12:00:00")
                after_backup = {item["id"] for item in json.loads(invoke("snapshots", "--json"))}

                def prune(preview_token):
                    guard = ("maintenance-prune", _maintenance_fingerprint(task, "maintenance-prune"), preview_token)
                    self.assertTrue(handler._maintenance_guard_matches(task, *guard))
                    self.assertTrue(handler._queue_manual_task(task, "maintenance-prune", guard=guard)[0])
                    self.assertEqual(handler._next_manual_task(), (task, "maintenance-prune"))
                    handler.run_task(task, action="maintenance-prune", queued=True)

                prune(token)
                self.assertEqual(state["maintenance_prune_status"], "failed")
                self.assertEqual(after_backup, {item["id"] for item in json.loads(invoke("snapshots", "--json"))})
                handler.run_task(task, action="maintenance-preview")
                token = state["maintenance_preview_token"]
                expected_removed = set(json.loads(state["maintenance_preview_removals"]))
                self.assertEqual(len(expected_removed), 2)
                prune(token)
                self.assertEqual(state["maintenance_prune_status"], "success")
                remaining = {item["id"] for item in json.loads(invoke("snapshots", "--json"))}
                self.assertEqual(remaining, after_backup - expected_removed)
                self.assertEqual(state["maintenance_preview_token"], "")
                self.assertFalse(handler._maintenance_guard_matches(
                    task, "maintenance-prune", _maintenance_fingerprint(task, "maintenance-prune"), token,
                ))
                task["retention-tags"] = ""
                task["prune-schedule"] = "daily at 01:00"
                task.next_prune_run = datetime.now().replace(microsecond=0)
                before_scheduled = remaining
                handler.run_scheduled_prune(task)
                self.assertEqual(state["maintenance_prune_status"], "success")
                scheduled_removed = set(json.loads(state["maintenance_preview_removals"]))
                self.assertEqual(len(scheduled_removed), 1)
                scheduled_after = {item["id"] for item in json.loads(invoke("snapshots", "--json"))}
                self.assertEqual(scheduled_after, before_scheduled - scheduled_removed)
                self.assertGreater(task.next_prune_run, datetime.now())
            self.assertEqual(len(before), 8)

    def test_journal_rotation_runs_after_failed_backup_and_unlock(self):
        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.PROG_HOME", Path(temporary)
        ):
            handler = self.make_handler()
            handler.prune_old_logs = ServiceHandler.prune_old_logs.__get__(handler)
            handler._task_cancel_event = Event()
            task = self.make_task(**{"last_journals": 1})
            task.run = Mock(side_effect=FileNotFoundError())
            log_dir = Path(temporary, "logs")
            log_dir.mkdir()
            old = log_dir / ("backup-maintenance_check-" + "a" * 32 + ".txt")
            old.write_text("old", encoding="utf-8")

            handler.run_task(task)
            first = handler.state["backup"]["log_file"]
            self.assertEqual(handler.state["backup"]["last_run_status"], "failed")
            self.assertEqual({path.name for path in log_dir.iterdir()}, {first})

            handler.run_task(task, action="unlock")
            latest = handler.state["backup"]["unlock_log_file"]
            self.assertEqual(handler.state["backup"]["unlock_status"], "failed")
            self.assertEqual({path.name for path in log_dir.iterdir()}, {latest})

    def test_scheduler_rotates_journals_at_startup_without_a_scheduled_run(self):
        handler = self.make_handler()
        task = self.make_task()
        handler.tasks = [task]
        handler.running = True
        handler._scheduler_event = Mock()
        handler._scheduler_event.wait.side_effect = lambda _: setattr(handler, "running", False)
        handler._next_manual_task = Mock(return_value=None)
        handler.check_stale_tasks = Mock()

        handler.proc_scheduler()

        handler.prune_old_logs.assert_called_once_with(task)

    def test_retries_only_transient_backup_failures_with_capped_backoff(self):
        with tempfile.TemporaryDirectory() as temporary:
            handler = self.make_handler()
            task = self.make_task(**{"retry-attempts": 2, "retry-delay": 10})
            task.run = Mock(
                side_effect=[
                    SimpleNamespace(
                        pid=1,
                        stdout=iter(["Fatal: connection reset by peer\n"]),
                        poll=lambda: 1,
                        wait=lambda: 1,
                    ),
                    SimpleNamespace(
                        pid=1,
                        stdout=iter(["Fatal: connection reset by peer\n"]),
                        poll=lambda: 1,
                        wait=lambda: 1,
                    ),
                    SimpleNamespace(
                        pid=1,
                        stdout=iter(["snapshot saved\n"]),
                        poll=lambda: 0,
                        wait=lambda: 0,
                    ),
                ]
            )

            with patch("prestic.prestic.PROG_HOME", Path(temporary)), patch.object(
                handler, "_wait_for_retry", return_value=False
            ) as wait_for_retry:
                handler.run_task(task)

            self.assertEqual(task.run.call_count, 3)
            self.assertEqual(wait_for_retry.call_args_list, [call(10), call(20)])
            self.assertEqual(handler.state["backup"]["last_run_status"], "success")

    def test_permanent_and_partial_failures_are_not_retried(self):
        cases = [
            ("partial", 3, "Fatal: connection reset by peer\n"),
            ("permanent", 1, "Fatal: permission denied\n"),
        ]

        for name, result, output in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                handler = self.make_handler()
                task = self.make_task(
                    name,
                    **{"retry-attempts": 5, "retry-delay": 10},
                )
                task.run = Mock(
                    return_value=SimpleNamespace(
                        pid=1,
                        stdout=iter([output]),
                        poll=lambda: result,
                        wait=lambda: result,
                    )
                )

                with patch("prestic.prestic.PROG_HOME", Path(temporary)), patch.object(
                    handler, "_wait_for_retry"
                ) as wait_for_retry:
                    handler.run_task(task)

                self.assertEqual(task.run.call_count, 1)
                wait_for_retry.assert_not_called()

    def test_retry_backoff_is_capped_and_cancellation_stops_retries(self):
        with tempfile.TemporaryDirectory() as temporary:
            handler = self.make_handler()
            task = self.make_task(**{"retry-attempts": 2, "retry-delay": 90})
            def failure():
                return SimpleNamespace(
                    pid=1,
                    stdout=iter(["Fatal: connection reset by peer\n"]),
                    poll=lambda: 1,
                    wait=lambda: 1,
                )

            success = SimpleNamespace(
                pid=1,
                stdout=iter(["snapshot saved\n"]),
                poll=lambda: 0,
                wait=lambda: 0,
            )
            task.run = Mock(side_effect=[failure(), failure(), success])

            with patch("prestic.prestic.PROG_HOME", Path(temporary)), patch.object(
                handler, "_wait_for_retry", return_value=False
            ) as wait_for_retry:
                handler.run_task(task)

            self.assertEqual(wait_for_retry.call_args_list, [call(90), call(120)])
            self.assertEqual(handler.state["backup"]["last_run_status"], "success")

        with tempfile.TemporaryDirectory() as temporary:
            handler = self.make_handler()
            task = self.make_task(**{"retry-attempts": 2})
            task.run = Mock(
                return_value=SimpleNamespace(
                    pid=1,
                    stdout=iter(["Fatal: connection reset by peer\n"]),
                    poll=lambda: 1,
                    wait=lambda: 1,
                )
            )

            with patch("prestic.prestic.PROG_HOME", Path(temporary)), patch.object(
                handler, "_wait_for_retry", return_value=True
            ) as wait_for_retry:
                handler.run_task(task)

            task.run.assert_called_once()
            wait_for_retry.assert_called_once_with(10)
            self.assertEqual(handler.state["backup"]["last_run_status"], "cancelled")
            self.assertFalse(handler.state.has_option("backup", "last_successful_backup"))

    @unittest.skipUnless(os.name == "posix", "process-group checks require POSIX")
    def test_idle_timeout_terminates_a_silent_backup(self):
        with tempfile.TemporaryDirectory() as temporary:
            handler = self.make_handler()
            task = self.make_task(
                executable=[
                    sys.executable,
                    "-u",
                    "-c",
                    "import time; print('started', flush=True); time.sleep(10)",
                ],
                **{"idle-timeout": "1", "retry-attempts": 0},
            )

            with patch("prestic.prestic.PROG_HOME", Path(temporary)):
                handler.run_task(task)

            self.assertEqual(handler.state["backup"]["last_run_status"], "timed_out")
            self.assertEqual(handler.state["backup"]["started"], "0")
            self.assertFalse(handler.state.has_option("backup", "last_successful_backup"))

    def test_output_activity_prevents_idle_timeout(self):
        with tempfile.TemporaryDirectory() as temporary:
            handler = self.make_handler()
            task = self.make_task(
                executable=[
                    sys.executable,
                    "-u",
                    "-c",
                    "import time; "
                    "[(print('heartbeat', flush=True), time.sleep(0.4)) for _ in range(3)]",
                ],
                **{"idle-timeout": "1", "retry-attempts": 0},
            )

            with patch("prestic.prestic.PROG_HOME", Path(temporary)):
                handler.run_task(task)

            self.assertEqual(handler.state["backup"]["last_run_status"], "success")

    @unittest.skipUnless(os.name == "posix", "process-group checks require POSIX")
    def test_cancellation_terminates_backup_process_group(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            child_pid_file = root / "child.pid"
            child_stopped_file = root / "child.stopped"
            child_code = (
                "import signal,sys,time;"
                "signal.signal(signal.SIGTERM,lambda *_: "
                "(open(sys.argv[2],'w').close(),sys.exit(0)));"
                "open(sys.argv[1],'w').write(str(__import__('os').getpid()));"
                "time.sleep(60)"
            )
            parent_code = (
                "import subprocess,sys,time;"
                "subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2],sys.argv[3]]);"
                "print('ready',flush=True)"
            )
            handler = self.make_handler()
            task = self.make_task(
                executable=[
                    sys.executable,
                    "-u",
                    "-c",
                    parent_code,
                    child_code,
                    str(child_pid_file),
                    str(child_stopped_file),
                ],
                **{"idle-timeout": "0"},
            )
            worker = Thread(target=handler.run_task, args=(task,))

            with patch("prestic.prestic.PROG_HOME", root):
                worker.start()
                try:
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and not child_pid_file.exists():
                        time.sleep(0.02)
                    self.assertTrue(child_pid_file.exists(), "child process did not start")
                    child_pid = int(child_pid_file.read_text(encoding="utf-8"))
                    process = handler._get_active_process()
                    self.assertIsNotNone(process)
                    parent_deadline = time.monotonic() + 5
                    while time.monotonic() < parent_deadline and process.poll() is None:
                        time.sleep(0.02)
                    self.assertIsNotNone(process.poll(), "parent process did not exit")
                    self.assertEqual(os.getpgid(child_pid), process.pid)

                    handler._cancel_active_process()
                    worker.join(timeout=5)

                    self.assertFalse(worker.is_alive(), "backup worker did not stop")
                    self.assertTrue(child_stopped_file.exists())
                    self.assertEqual(handler.state["backup"]["last_run_status"], "cancelled")
                    self.assertFalse(
                        handler.state.has_option("backup", "last_successful_backup")
                    )
                finally:
                    if worker.is_alive():
                        handler._cancel_active_process()
                        worker.join(timeout=5)

    @unittest.skipUnless(os.name == "posix", "process-group checks require POSIX")
    def test_group_permission_error_does_not_send_signal_to_reused_group(self):
        process = Mock()
        process.pid = 123
        process.poll.return_value = None

        with patch(
            "prestic.prestic.os.killpg",
            side_effect=[None, PermissionError()],
        ) as kill_group:
            _terminate_process_tree(process, grace_period=0.1)

        self.assertEqual(
            kill_group.call_args_list,
            [call(123, signal.SIGTERM), call(123, 0)],
        )
        process.kill.assert_called_once()
        process.wait.assert_called_once()

    def test_retry_and_timeout_defaults_are_safe_and_configurable(self):
        defaults = Profile("defaults", {"command": ["backup"]})
        disabled = Profile(
            "disabled",
            {"command": ["backup"], "idle-timeout": "0", "retry-attempts": "0"},
        )

        self.assertEqual(defaults["retry-attempts"], 5)
        self.assertEqual(defaults["retry-delay"], 10)
        self.assertEqual(defaults["idle-timeout"], 1800)
        self.assertEqual(disabled["retry-attempts"], 0)
        self.assertFalse(disabled["idle-timeout"])
        with self.assertRaises(ValueError):
            Profile("invalid", {"command": ["backup"], "retry-attempts": "6"})

    def test_status_reports_retry_backoff_as_active(self):
        task = self.make_task()
        state = ConfigParser()
        state.read_string(
            "[backup]\nstarted = 100\npid = 0\nlast_run_status = retrying\n"
        )

        status = task_status(task, state, now=110)

        self.assertEqual(status["activity"], "retrying")
        self.assertEqual(status["attempt_status"], "retrying")

    def test_task_control_request_is_queued_for_the_matching_service(self):
        with tempfile.TemporaryDirectory() as temporary:
            status_path = Path(temporary, "status.ini")
            status_path.write_text(
                f"[__prestic__]\npid={os.getpid()}\ncontrol_token=service-token\n",
                encoding="utf-8",
            )
            task = self.make_task()
            request_id = request_task_control(status_path, task.name, "run")
            request_path = Path(temporary, "control", f"request-{request_id}.json")

            handler = ServiceHandler.__new__(ServiceHandler)
            handler.tasks = [task]
            handler._control_token = "service-token"
            handler._scheduler_event = Event()
            handler._active_task_lock = Lock()
            handler._active_task_name = None
            handler._pending_manual_tasks = []

            with patch("prestic.prestic.PROG_HOME", Path(temporary)):
                handler._process_task_control_request(request_path)

            response_path = Path(temporary, "control", f"response-{request_id}.json")
            response = json.loads(response_path.read_text(encoding="utf-8"))
            self.assertTrue(response["success"])
            self.assertEqual(response["message"], "Run queued for backup")
            self.assertTrue(handler._scheduler_event.is_set())
            self.assertEqual(handler._next_manual_task(), (task, "run"))
            self.assertFalse(request_path.exists())
            self.assertEqual(read_task_control_result(status_path, request_id), response)
            self.assertIsNone(read_task_control_result(status_path, request_id))

    def test_maintenance_control_verifies_target_and_policy_in_service(self):
        with tempfile.TemporaryDirectory() as temporary:
            status_path = Path(temporary, "status.ini")
            status_path.write_text(
                f"[__prestic__]\npid={os.getpid()}\ncontrol_token=service-token\n",
                encoding="utf-8",
            )
            backup = Profile("backup", {"repository": "/repo", "command": ["backup"]})
            handler = ServiceHandler.__new__(ServiceHandler)
            handler.tasks = [backup]
            handler._control_token = "service-token"
            handler._scheduler_event = Event()
            handler._active_task_lock = Lock()
            handler._active_task_name = None
            handler._pending_manual_tasks = []
            handler.state = ConfigParser()
            handler._config_matches_loaded = Mock(return_value=True)

            def submit(action, fingerprint=None):
                request_id = request_task_control(
                    status_path, "backup", action,
                    maintenance_fingerprint=fingerprint or _maintenance_fingerprint(backup, action),
                    **({"preview_token": "0" * 64} if action == "maintenance-prune" else {}),
                )
                request_path = Path(temporary, "control", f"request-{request_id}.json")
                with patch("prestic.prestic.PROG_HOME", Path(temporary)):
                    handler._process_task_control_request(request_path)
                return read_task_control_result(status_path, request_id)

            self.assertFalse(submit("maintenance-prune")["success"])
            self.assertFalse(submit("maintenance-preview")["success"])
            self.assertFalse(submit("maintenance-check", "0" * 64)["success"])
            fingerprint = _maintenance_fingerprint(backup, "maintenance-check")
            backup["repository"] = "/other"
            self.assertFalse(submit("maintenance-check", fingerprint)["success"])
            backup["repository"] = "/repo"
            self.assertTrue(submit("maintenance-check")["success"])
            self.assertEqual(handler._next_manual_task(), (backup, "maintenance-check"))
            handler._pending_manual_tasks.clear()
            handler._pending_manual_guards.clear()
            backup["retention-policy"] = "--keep-daily 7"
            self.assertFalse(submit("maintenance-prune")["success"])
            self.assertTrue(submit("maintenance-preview")["success"])
            self.assertEqual(handler._next_manual_task(), (backup, "maintenance-preview"))
            backup["retention-policy"] = "--keep-last 1"
            self.assertIsNone(handler._next_manual_task())
            backup["retention-host"] = "host"
            self.assertFalse(submit("maintenance-preview")["success"])
            backup["retention-paths"] = "/data"
            backup["retention-tags"] = ""
            handler.state.read_dict({"backup": {
                "maintenance_preview_status": "success",
                "maintenance_preview_token": "0" * 64,
                "maintenance_preview_fingerprint": _maintenance_fingerprint(backup, "maintenance-preview"),
            }})
            with self.assertRaises(ValueError):
                request_task_control(status_path, "backup", "maintenance-prune",
                                     maintenance_fingerprint=_maintenance_fingerprint(backup, "maintenance-prune"))
            self.assertTrue(submit("maintenance-prune")["success"])
            self.assertEqual(handler._next_manual_task(), (backup, "maintenance-prune"))
            backup["retention-tags"] = "different"
            self.assertIsNone(handler._next_manual_task())

    def test_manual_run_waits_for_current_task_and_deduplicates(self):
        handler = self.make_handler()
        handler._active_task_lock = Lock()
        handler._active_task_name = None
        handler._pending_manual_tasks = []
        handler._task_cancel_event = Event()
        handler._scheduler_event = Event()
        handler.running = True
        handler.check_stale_tasks = Mock()
        first = self.make_task("first")
        second = self.make_task("second")
        handler.tasks = [first, second]
        started = Event()
        release = Event()
        executed = []

        def execute(task):
            executed.append(task.name)
            if task.name == "first":
                started.set()
                release.wait(5)
            else:
                handler.running = False

        handler._run_task = execute
        self.assertTrue(handler._queue_manual_task(first)[0])
        scheduler = Thread(target=handler.proc_scheduler)
        scheduler.start()
        try:
            self.assertTrue(started.wait(5))
            self.assertFalse(handler._queue_manual_task(first)[0])
            self.assertTrue(handler._queue_manual_task(second)[0])
            self.assertFalse(handler._queue_manual_task(second)[0])
            self.assertEqual(executed, ["first"])
            release.set()
            scheduler.join(5)
            self.assertFalse(scheduler.is_alive())
            self.assertEqual(executed, ["first", "second"])
        finally:
            handler.running = False
            release.set()
            handler._scheduler_event.set()
            scheduler.join(5)

    def test_unlock_request_uses_the_same_serial_queue_as_backups(self):
        with tempfile.TemporaryDirectory() as temporary:
            status_path = Path(temporary, "status.ini")
            status_path.write_text(
                f"[__prestic__]\npid={os.getpid()}\ncontrol_token=token\n",
                encoding="utf-8",
            )
            task = self.make_task()
            handler = self.make_handler()
            handler.tasks = [task]
            handler._control_token = "token"
            handler._scheduler_event = Event()
            handler._active_task_lock = Lock()
            handler._active_task_name = "another"
            handler._pending_manual_tasks = []
            request_id = request_task_control(status_path, task.name, "unlock")
            with patch("prestic.prestic.PROG_HOME", Path(temporary)):
                handler._process_task_control_request(
                    Path(temporary, "control", f"request-{request_id}.json")
                )
            self.assertEqual(handler._next_manual_task(), (task, "unlock"))
            self.assertFalse(handler._queue_manual_task(task)[0])
            self.assertEqual(
                read_task_control_result(status_path, request_id)["message"],
                "Unlock queued for backup",
            )

    def test_unlock_waits_for_another_active_task(self):
        handler = self.make_handler()
        handler._active_task_lock = Lock()
        handler._active_task_name = None
        handler._pending_manual_tasks = []
        handler._task_cancel_event = Event()
        handler._scheduler_event = Event()
        handler.running = True
        handler.check_stale_tasks = Mock()
        first, second = self.make_task("first"), self.make_task("second")
        handler.tasks = [first, second]
        started, release = Event(), Event()
        executed = []

        def run(task):
            executed.append(("run", task.name))
            started.set()
            release.wait(5)

        def unlock(task):
            executed.append(("unlock", task.name))
            handler.running = False

        handler._run_task = run
        handler._run_unlock = unlock
        self.assertTrue(handler._queue_manual_task(first)[0])
        scheduler = Thread(target=handler.proc_scheduler)
        scheduler.start()
        try:
            self.assertTrue(started.wait(5))
            self.assertTrue(handler._queue_manual_task(second, "unlock")[0])
            self.assertEqual(executed, [("run", "first")])
            release.set()
            scheduler.join(5)
            self.assertFalse(scheduler.is_alive())
            self.assertEqual(executed, [("run", "first"), ("unlock", "second")])
        finally:
            handler.running = False
            release.set()
            handler._scheduler_event.set()
            scheduler.join(5)

    def test_unlock_preserves_backup_history_and_schedule(self):
        for returncode in (0, 3):
            with self.subTest(returncode=returncode), tempfile.TemporaryDirectory() as temporary:
                handler = self.make_handler()
                handler._task_cancel_event = Event()
                handler._active_task_lock = Lock()
                handler._active_task_name = None
                task = self.make_task(
                    executable=[sys.executable, "-c", f"import sys; print('unlock output'); sys.exit({returncode})"]
                )
                task.next_run = sentinel = object()
                task.run = Mock(wraps=task.run)
                handler.state.read_dict({
                    "backup": {"last_run_status": "success", "last_successful_backup": "123"}
                })
                with patch("prestic.prestic.PROG_HOME", Path(temporary)):
                    handler.run_task(task, action="unlock")
                state = handler.state["backup"]
                self.assertEqual(state["last_run_status"], "success")
                self.assertEqual(state["last_successful_backup"], "123")
                self.assertEqual(state["unlock_status"], "success" if returncode == 0 else "failed")
                self.assertEqual(state["unlock_exit_code"], str(returncode))
                self.assertIn("unlock output", Path(temporary, "logs", state["unlock_log_file"]).read_text())
                self.assertIs(task.next_run, sentinel)
                self.assertEqual(task.run.call_args.args[0], ["unlock"])
                self.assertFalse(task.run.call_args.kwargs["update_schedule"])

    def test_unlock_start_failure_is_reported_without_changing_backup_status(self):
        with tempfile.TemporaryDirectory() as temporary:
            handler = self.make_handler()
            handler._task_cancel_event = Event()
            task = self.make_task()
            task.run = Mock(side_effect=FileNotFoundError())
            handler.state.read_dict({"backup": {"last_run_status": "success"}})
            with patch("prestic.prestic.PROG_HOME", Path(temporary)):
                handler.run_task(task, action="unlock")
            state = handler.state["backup"]
            self.assertEqual(state["last_run_status"], "success")
            self.assertEqual(state["unlock_status"], "failed")
            self.assertIn(
                "Unable to start",
                Path(temporary, "logs", state["unlock_log_file"]).read_text(),
            )

    @unittest.skipUnless(os.name == "posix", "process-group checks require POSIX")
    def test_stop_cancels_active_unlock(self):
        with tempfile.TemporaryDirectory() as temporary:
            handler = self.make_handler()
            handler._task_cancel_event = Event()
            handler._active_task_lock = Lock()
            handler._active_task_name = None
            task = self.make_task(executable=[sys.executable, "-u", "-c", "import time; time.sleep(60)"])
            worker = Thread(target=handler.run_task, args=(task,), kwargs={"action": "unlock"})
            with patch("prestic.prestic.PROG_HOME", Path(temporary)):
                worker.start()
                try:
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and not handler._get_active_process():
                        time.sleep(0.01)
                    self.assertIsNotNone(handler._get_active_process())
                    self.assertTrue(handler.cancel_task(task.name))
                    worker.join(5)
                    self.assertFalse(worker.is_alive())
                    self.assertEqual(handler.state["backup"]["unlock_status"], "cancelled")
                finally:
                    if worker.is_alive():
                        handler._cancel_active_process()
                        worker.join(5)

    def test_gui_unlock_and_stop_use_service_controls(self):
        handler = self.make_handler()
        handler._active_task_lock = Lock()
        handler._active_task_name = None
        handler._pending_manual_tasks = []
        handler._task_cancel_event = Event()
        handler._scheduler_event = Event()
        handler.notify = Mock()
        task = self.make_task()
        self.assertTrue(handler._gui_task_action(task, "unlock")[0])
        self.assertEqual(handler._pending_manual_tasks, [("backup", "unlock")])
        self.assertFalse(handler._gui_task_action(task, "run")[0])
        handler._active_task_name = task.name
        self.assertTrue(handler._gui_task_action(task, "stop")[0])
        self.assertTrue(handler._task_cancel_event.is_set())

    def test_tray_menu_routes_unlock_to_selected_task(self):
        class FakeMenu:
            SEPARATOR = object()

            def __init__(self, *items):
                self.items = items

        class FakeItem:
            def __init__(self, text, action):
                self.text, self.action = text, action

        class FakeIcon:
            def __init__(self, name, icon, menu):
                self.icon, self.menu = icon, menu

            def update_menu(self):
                pass

            def run(self, setup=None):
                if setup:
                    setup(self)
                next(item for item in self.menu.items
                     if isinstance(item, FakeItem) and item.text == "Install Restic").action()
                tasks_menu = self.menu.items[0].action
                task_item = next(iter(tasks_menu.items[0]()))
                actions = {
                    item.text: item for item in task_item.action.items
                    if isinstance(item, FakeItem)
                }
                actions["Unlock stale locks"].action()
                actions["Stop"].action()
                handler.running = False

        fake_pystray = SimpleNamespace(Menu=FakeMenu, MenuItem=FakeItem, Icon=FakeIcon)
        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.PROG_HOME", Path(temporary)
        ):
            config = Path(temporary, "config.ini")
            config.write_text(
                "[backup]\nrepository=/tmp/repo\ncommand=backup\nnotifications=false\n",
                encoding="utf-8",
            )
            handler = ServiceHandler(config)
            with patch.dict(sys.modules, {"pystray": fake_pystray}), patch(
                "prestic.prestic.Thread"
            ), patch.object(
                handler, "_gui_task_action", wraps=handler._gui_task_action
            ) as action, patch.object(handler, "_gui_install_restic") as install, patch.object(
                handler, "notify"
            ) as notify, patch("prestic.prestic.restic_on_path", return_value=False):
                handler.run(None)
            install.assert_called_once()
            notify.assert_any_call("Restic is not in PATH. Use Install Restic to install it.", "Restic")
            self.assertEqual(
                [args[1] for args, _ in action.call_args_list], ["unlock", "stop"]
            )
            self.assertEqual(handler._pending_manual_tasks, [("backup", "unlock")])

    def test_interrupted_unlock_is_recovered_without_changing_backup_status(self):
        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.PROG_HOME", Path(temporary)
        ):
            config = Path(temporary, "config.ini")
            config.write_text("[backup]\nrepository=/tmp/repo\ncommand=backup\n")
            Path(temporary, "status.ini").write_text(
                "[backup]\nunlock_status=running\nlast_run_status=success\n"
            )
            handler = ServiceHandler(config)
            self.assertEqual(handler.state["backup"]["unlock_status"], "interrupted")
            self.assertEqual(handler.state["backup"]["last_run_status"], "success")
            handler.save_state("backup", {"unlock_status": "running"})
            handler.running = True
            handler.load_config()
            self.assertEqual(handler.state["backup"]["unlock_status"], "running")

    def test_task_control_stop_only_cancels_the_named_active_task(self):
        handler = self.make_handler()
        handler._task_cancel_event = Event()
        handler._active_task_lock = Lock()
        handler._active_task_name = "backup"

        with patch.object(handler, "_terminate_active_process") as terminate:
            self.assertFalse(handler.cancel_task("other"))
            terminate.assert_not_called()
            self.assertTrue(handler.cancel_task("backup"))

        self.assertTrue(handler._task_cancel_event.is_set())
        self.assertFalse(handler.cancel_event.is_set())
        terminate.assert_not_called()

    def test_selected_stop_interrupts_retry_wait(self):
        handler = self.make_handler()
        handler._task_cancel_event = Event()
        handler._active_task_lock = Lock()
        handler._active_task_name = "backup"
        result = []
        worker = Thread(target=lambda: result.append(handler._wait_for_retry(30)))
        worker.start()
        try:
            self.assertTrue(handler.cancel_task("backup"))
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(result, [True])
            self.assertFalse(handler.cancel_event.is_set())
        finally:
            handler._task_cancel_event.set()
            worker.join(2)

    @unittest.skipUnless(os.name == "posix", "process-group checks require POSIX")
    def test_selected_task_stop_does_not_cancel_next_task(self):
        with tempfile.TemporaryDirectory() as temporary:
            handler = self.make_handler()
            handler._active_task_lock = Lock()
            handler._active_task_name = None
            handler._pending_manual_tasks = []
            handler._task_cancel_event = Event()
            task = self.make_task(
                executable=[sys.executable, "-u", "-c",
                            "import time; print('ready', flush=True); time.sleep(60)"],
                **{"idle-timeout": "0"},
            )
            worker = Thread(target=handler.run_task, args=(task,))
            with patch("prestic.prestic.PROG_HOME", Path(temporary)):
                worker.start()
                try:
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and not handler._get_active_process():
                        time.sleep(0.01)
                    self.assertIsNotNone(handler._get_active_process())
                    self.assertFalse(handler.cancel_task("other"))
                    self.assertTrue(handler.cancel_task(task.name))
                    worker.join(timeout=5)
                    self.assertFalse(worker.is_alive())
                    self.assertEqual(handler.state["backup"]["last_run_status"], "cancelled")
                    self.assertFalse(handler.cancel_event.is_set())
                    following = self.make_task(
                        "following", executable=[sys.executable, "-c", "pass"]
                    )
                    handler.run_task(following)
                    self.assertEqual(handler.state["following"]["last_run_status"], "success")
                finally:
                    if worker.is_alive():
                        handler._cancel_active_process()
                        worker.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
