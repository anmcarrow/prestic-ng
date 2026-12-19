import subprocess
import sys
import unittest
from datetime import datetime
from email.message import Message
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

from prestic.prestic import Profile, WebRequestHandler, _WebResticStream, _web_restic


class WebTimeoutTests(unittest.TestCase):
    def process(self, code):
        return subprocess.Popen(
            [sys.executable, "-u", "-c", code],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

    def test_idle_process_is_stopped_and_reaped(self):
        process = self.process("import time; print('started', flush=True); time.sleep(10)")
        with _WebResticStream(process, 5) as stream:
            lines = iter(stream)
            self.assertEqual(next(lines).strip(), b"started")
            stream.timeout = 0.3
            with self.assertRaises(TimeoutError):
                next(lines)
        self.assertIsNotNone(process.poll())
        self.assertTrue(process.stdout.closed)

    def test_periodic_output_can_exceed_total_timeout(self):
        process = self.process(
            "import time\nprint('ready', flush=True)\n"
            "for i in range(4):\n time.sleep(0.3)\n print(i, flush=True)"
        )
        with _WebResticStream(process, 5) as stream:
            lines = iter(stream)
            self.assertEqual(next(lines).strip(), b"ready")
            stream.timeout = 0.9
            self.assertEqual([line.strip() for line in lines], [b"0", b"1", b"2", b"3"])
        self.assertEqual(process.returncode, 0)

    def test_closing_early_stops_process(self):
        process = self.process("import time; print('started', flush=True); time.sleep(10)")
        with _WebResticStream(process, 5) as stream:
            self.assertEqual(next(iter(stream)).strip(), b"started")
        self.assertIsNotNone(process.poll())
        self.assertTrue(process.stdout.closed)

    def test_timeout_defaults_to_1800_seconds(self):
        self.assertEqual(Profile("test")["webui-timeout"], "1800")

    def test_web_operation_preserves_task_schedule(self):
        profile = Profile("test", {
            "executable": [sys.executable, "-c", "print('output')"],
        })
        profile.last_run = datetime(2026, 1, 1)
        profile.next_run = datetime(2026, 1, 2)

        with _web_restic(profile, ["snapshots"]) as stream:
            self.assertEqual(stream.read().splitlines(), [b"output"])

        self.assertEqual(profile.last_run, datetime(2026, 1, 1))
        self.assertEqual(profile.next_run, datetime(2026, 1, 2))

    def test_disconnect_before_headers_stops_process(self):
        process = self.process("import time; time.sleep(10)")
        stream = _WebResticStream(process, 5)
        handler = WebRequestHandler.__new__(WebRequestHandler)
        handler.send_response = Mock(side_effect=BrokenPipeError())
        with self.assertRaises(BrokenPipeError):
            handler.respond(200, stream)
        self.assertIsNotNone(process.poll())
        self.assertTrue(process.stdout.closed)

    def test_listing_timeout_returns_gateway_timeout(self):
        process = self.process("import time; time.sleep(10)")
        profile = MagicMock()
        profile.__getitem__.return_value = "0.3"
        profile.run.return_value = process
        handler = WebRequestHandler.__new__(WebRequestHandler)
        handler.profiles = {"test": profile}
        handler.path = "/test"
        handler.headers = Message()
        handler.headers["Host"] = "localhost:8711"
        handler.server = SimpleNamespace(server_address=("127.0.0.1", 8711))
        handler.respond = Mock()

        handler.do_GET()

        handler.respond.assert_called_once_with(504, "Restic operation timed out")
        self.assertIsNotNone(process.poll())

    def test_invalid_timeout_is_rejected_before_starting_process(self):
        profile = MagicMock()
        for value in ("-1", "nan", "inf", "invalid"):
            with self.subTest(value=value):
                profile.__getitem__.return_value = value
                with self.assertRaises(ValueError):
                    _web_restic(profile, ["snapshots"])
        profile.run.assert_not_called()
