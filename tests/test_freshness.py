import io
import json
import os
import tempfile
import unittest
from configparser import ConfigParser
from pathlib import Path
from unittest.mock import Mock, patch

from prestic.prestic import (
    BaseHandler,
    Profile,
    ServiceHandler,
    WebRequestHandler,
    main,
    parse_duration,
    task_status,
)


class FreshnessTests(unittest.TestCase):
    def test_tray_failure_icon_persists_until_failed_task_succeeds(self):
        state = ConfigParser()
        state.read_string(
            "[backup]\nlast_completed_status = failed\n"
            "\n[check]\nlast_completed_status = success\n"
        )
        handler = ServiceHandler.__new__(ServiceHandler)
        handler.state = state
        handler.tasks = [
            Profile("backup", {"command": ["backup"]}),
            Profile("check", {"command": ["check"]}),
        ]
        handler.gui = Mock()
        handler.gui.icon = None
        handler.icons = {name: object() for name in ("norm", "busy", "fail")}
        handler.status = "no scheduled task"

        handler.set_status("no scheduled task")
        self.assertIs(handler.gui.icon, handler.icons["fail"])

        handler.set_status("running task check", busy=True)
        self.assertIs(handler.gui.icon, handler.icons["busy"])

        state["backup"]["last_completed_status"] = "success"
        state["backup"]["last_run_status"] = "interrupted"
        handler.set_status("no scheduled task")
        self.assertIs(handler.gui.icon, handler.icons["fail"])

        state["backup"]["last_run_status"] = "success"
        handler.set_status("no scheduled task")
        self.assertIs(handler.gui.icon, handler.icons["norm"])

    def test_duration_threshold_parsing(self):
        self.assertEqual(parse_duration("90"), 90)
        self.assertEqual(parse_duration("2h"), 7200)
        self.assertEqual(parse_duration("7 days"), 604800)
        self.assertIsNone(parse_duration("0"))
        with self.assertRaises(ValueError):
            parse_duration("-1h")
        with self.assertRaises(ValueError):
            parse_duration("tomorrow")

    def test_status_distinguishes_fresh_stale_missing_and_running(self):
        task = Profile("backup", {"command": ["backup"], "stale-after": "1h"})
        state = ConfigParser()
        state.read_string(
            "[fresh]\nlast_successful_backup = 7000\n"
            "last_run = 7500\nlast_completed_status = success\n"
            "\n[stale]\nlast_successful_backup = 6000\n"
            "\n[boundary]\nlast_successful_backup = 6400\n"
            f"\n[running]\nstarted = 9900\npid = {os.getpid()}\n"
            "last_successful_backup = 6000\n"
        )

        fresh = task_status(Profile("fresh", {"command": ["backup"], "stale-after": "1h"}), state, 10000)
        stale = task_status(Profile("stale", {"command": ["backup"], "stale-after": "1h"}), state, 10000)
        boundary = task_status(
            Profile("boundary", {"command": ["backup"], "stale-after": "1h"}),
            state,
            10000,
        )
        no_history = task_status(task, ConfigParser(), 10000)
        unconfigured = task_status(
            Profile("fresh", {"command": ["backup"]}),
            state,
            10000,
        )
        running = task_status(
            Profile("running", {"command": ["backup"], "stale-after": "1h"}),
            state,
            10000,
        )

        self.assertEqual(fresh["freshness"], "fresh")
        self.assertEqual(fresh["completed_status"], "success")
        self.assertEqual(stale["freshness"], "stale")
        self.assertEqual(boundary["freshness"], "stale")
        self.assertEqual(no_history["freshness"], "no history")
        self.assertEqual(unconfigured["freshness"], "threshold not configured")
        self.assertEqual(running["activity"], "running")
        self.assertEqual(running["active_duration"], 100)
        self.assertEqual(running["freshness"], "stale")

    def test_legacy_state_shows_run_result_without_claiming_backup_history(self):
        task = Profile("check", {"command": ["check"]})
        state = ConfigParser()
        state.read_string("[check]\nlast_run = 100\nexit_code = 0\n")

        status = task_status(task, state, 200)

        self.assertEqual(status["completed_status"], "success")
        self.assertEqual(status["freshness"], "no history")
        self.assertIsNone(status["successful_backup_at"])

    def test_dead_process_marker_is_not_reported_as_running(self):
        task = Profile("backup", {"command": ["backup"]})
        state = ConfigParser()
        state.read_string("[backup]\nstarted = 100\npid = 999999999\n")

        status = task_status(task, state, 200)

        self.assertEqual(status["activity"], "interrupted")
        self.assertEqual(status["attempt_status"], "interrupted")

    def test_completed_run_overrides_stale_start_marker(self):
        task = Profile("backup", {"command": ["backup"]})
        state = ConfigParser()
        state.read_string(
            "[backup]\nstarted = 100\npid = 0\nlast_run = 110\n"
            "last_run_status = running\nexit_code = 11\n"
        )

        completed = task_status(task, state, 120)

        self.assertEqual(completed["activity"], "idle")
        self.assertEqual(completed["attempt_status"], "failed")
        self.assertEqual(completed["completed_status"], "failed")
        self.assertIsNone(completed["active_duration"])

        state["backup"]["started"] = "120"
        in_progress = task_status(task, state, 130)
        self.assertEqual(in_progress["activity"], "starting")

    def test_cli_status_does_not_clear_active_service_marker(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "home"
            home.mkdir()
            config = root / "config.ini"
            config.write_text(
                "[backup]\nrepository = /repo\ncommand = backup\nstale-after = 1h\n",
                encoding="utf-8",
            )
            status_file = home / "status.ini"
            status_file.write_text(
                f"[backup]\nstarted = 150\npid = {os.getpid()}\n"
                "last_successful_backup = 100\n",
                encoding="utf-8",
            )

            output = io.StringIO()
            with patch("prestic.prestic.PROG_HOME", home), patch("sys.stdout", output):
                main(["--config", str(config), "--status"])

            self.assertIn("running for", output.getvalue())
            self.assertIn("last successful backup", output.getvalue())
            self.assertEqual(ConfigParser().read(status_file), [str(status_file)])
            state = ConfigParser()
            state.read(status_file)
            self.assertEqual(state["backup"]["started"], "150")
            self.assertEqual(state["backup"]["pid"], str(os.getpid()))

            output = io.StringIO()
            with patch("prestic.prestic.PROG_HOME", home), patch("sys.stdout", output):
                main(["--config", str(config), "--status-json"])

            status = json.loads(output.getvalue())
            self.assertEqual(status["tasks"][0]["task"], "backup")
            self.assertEqual(status["tasks"][0]["activity"], "running")
            self.assertEqual(status["tasks"][0]["freshness"], "stale")

    def test_web_home_renders_live_status_and_escapes_dynamic_text(self):
        handler = WebRequestHandler.__new__(WebRequestHandler)
        handler.profiles = {
            "backup": Profile("<backup>", {
                "repository": "/repo",
                "command": ["backup"],
                "stale-after": "1h",
            })
        }
        handler.state = ConfigParser()
        handler.state.read_string(
            f"[<backup>]\nstarted = 900\npid = {os.getpid()}\n"
            "last_successful_backup = 100\n"
        )
        handler.service_status = "<script>alert(1)</script>"

        code, body = handler.route_home()

        self.assertEqual(code, 200)
        self.assertIn("Freshness", body)
        self.assertIn("running for", body)
        self.assertIn("&lt;script&gt;", body)
        self.assertNotIn("<script>", body)


if __name__ == "__main__":
    unittest.main()
