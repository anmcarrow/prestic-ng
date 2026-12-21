import json
import os
import signal
import sys
import tempfile
import time
import unittest
from configparser import ConfigParser
from pathlib import Path
from threading import Event, Lock, Thread
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from prestic.prestic import (
    Profile,
    ServiceHandler,
    _terminate_process_tree,
    read_task_control_result,
    request_task_control,
    task_status,
)


class ProcessLifecycleTests(unittest.TestCase):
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
        return handler

    def make_task(self, name="backup", **options):
        properties = {
            "command": ["backup"],
            "notifications": False,
            **options,
        }
        return Profile(name, properties)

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
            self.assertIs(handler._next_manual_task(), task)
            self.assertFalse(request_path.exists())
            self.assertEqual(read_task_control_result(status_path, request_id), response)
            self.assertIsNone(read_task_control_result(status_path, request_id))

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
