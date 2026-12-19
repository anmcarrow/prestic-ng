import io
import json
import unittest
from unittest.mock import Mock

from prestic.prestic import WebRequestHandler


def node(name):
    return json.dumps({
        "struct_type": "node",
        "path": "/" + name,
        "name": name,
        "type": "file",
        "size": 1,
        "mtime": "2026-01-01T00:00:00",
    }) + "\n"


class WebCacheTests(unittest.TestCase):
    def setUp(self):
        self.handler = WebRequestHandler.__new__(WebRequestHandler)
        self.handler.profiles = {}
        self.handler.snapshots_cache = {}

    def profile(self, name, output, status=0):
        process = Mock(stdout=io.BytesIO(output.encode()), returncode=None)
        process.wait.side_effect = lambda **kwargs: setattr(process, "returncode", status) or status
        process.poll.side_effect = lambda: process.returncode
        profile = unittest.mock.MagicMock(name=name)
        profile.name = name
        profile.__getitem__.return_value = "1800"
        profile.run.return_value = process
        self.handler.profiles[name] = profile
        return profile, process

    def test_equal_snapshot_ids_are_isolated_by_profile(self):
        first, _ = self.profile("first", node("first-file"))
        second, _ = self.profile("second", node("second-file"))

        self.handler.route_browse("first", "abcdef12")
        status, content = self.handler.route_browse("second", "abcdef12")

        self.assertEqual(status, 200)
        self.assertIn("second-file", content)
        self.assertNotIn("first-file", content)
        first.run.assert_called_once()
        second.run.assert_called_once()
        self.assertEqual(list(self.handler.snapshots_cache), [(second, "abcdef12")])

    def test_failed_listing_is_not_cached(self):
        profile, process = self.profile("test", node("partial"), status=1)

        self.assertEqual(self.handler.route_browse("test", "abcdef12")[0], 502)
        self.assertEqual(self.handler.snapshots_cache, {})
        self.assertTrue(process.stdout.closed)
        self.assertEqual(process.wait.call_count, 2)

        replacement = Mock(stdout=io.BytesIO(node("complete").encode()), returncode=0)
        replacement.wait.return_value = 0
        replacement.poll.return_value = 0
        profile.run.return_value = replacement
        status, content = self.handler.route_browse("test", "abcdef12")
        self.assertEqual(status, 200)
        self.assertIn("complete", content)
        self.assertNotIn("partial", content)

    def test_invalid_listing_stops_process_and_is_not_cached(self):
        _, process = self.profile("test", "not json\n")

        with self.assertRaises(json.JSONDecodeError):
            self.handler.route_browse("test", "abcdef12")

        process.kill.assert_called_once()
        process.wait.assert_called_once()
        self.assertTrue(process.stdout.closed)
        self.assertEqual(self.handler.snapshots_cache, {})
