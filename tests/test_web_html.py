import io
import json
import unittest
from email.message import Message
from types import SimpleNamespace
from unittest.mock import Mock

from prestic.prestic import WebRequestHandler


class FakeProfile:
    def __init__(self, name, snapshots=None):
        self.name = name
        self.values = {
            "name": name,
            "description": "<description>",
            "repository": "<repository>",
        }
        self.snapshots = snapshots or []

    def __getitem__(self, key):
        if key == "webui-timeout":
            return "1800"
        return self.values[key]

    def run(self, args, **kwargs):
        return SimpleNamespace(
            stdout=io.BytesIO(json.dumps(self.snapshots).encode()),
            returncode=0,
            wait=lambda **kwargs: 0,
            poll=lambda: 0,
        )


class WebHtmlTests(unittest.TestCase):
    def setUp(self):
        self.handler = WebRequestHandler.__new__(WebRequestHandler)
        self.handler.profiles = {}
        self.handler.snapshots_cache = {}

    def test_profile_and_snapshot_metadata_are_escaped(self):
        name = "profile' onmouseover='marker"
        profile = FakeProfile(
            name,
            [
                {
                    "short_id": "abcdef12",
                    "time": "2026-01-01T00:00:00",
                    "hostname": "<host>",
                    "tags": ["<tag>"],
                    "paths": ["<path>"],
                }
            ],
        )
        self.handler.profiles[name] = profile

        _, home = self.handler.route_home()
        _, snapshots = self.handler.route_snapshots(name)

        for value in ("<description>", "<repository>"):
            self.assertNotIn(value, home)
        for value in ("<host>", "<tag>", "<path>"):
            self.assertNotIn(value, snapshots)
        self.assertIn("%27", home)
        self.assertIn("%27", snapshots)
        self.assertNotIn(" onmouseover='marker", home)

    def test_file_name_and_type_are_escaped_and_encoded_in_links(self):
        profile = FakeProfile("profile")
        self.handler.profiles["profile"] = profile
        self.handler.snapshots_cache[(profile, "abcdef12")] = {
            "": [["<file' name>", "file' onclick='marker", 1, "2026-01-01T00:00:00"]]
        }

        _, content = self.handler.route_browse("profile", "abcdef12", "")

        self.assertNotIn("<file' name>", content)
        self.assertIn("&lt;file&#x27; name&gt;", content)
        self.assertIn("%3Cfile%27%20name%3E", content)
        self.assertNotIn(" onclick='marker", content)

    def test_snapshot_without_tags_is_displayed(self):
        profile = FakeProfile("profile", [{
            "short_id": "abcdef12",
            "time": "2026-01-01T00:00:00",
            "hostname": "host",
            "paths": ["/data"],
        }])
        self.handler.profiles["profile"] = profile
        self.assertEqual(self.handler.route_snapshots("profile")[0], 200)

    def test_not_found_path_is_escaped_in_breadcrumb(self):
        self.handler.path = "/unknown/%3Cmarker%3E"
        self.handler.headers = Message()
        self.handler.headers["Host"] = "localhost:8711"
        self.handler.server = SimpleNamespace(server_address=("127.0.0.1", 8711))
        self.handler.wfile = io.BytesIO()
        self.handler.send_response = Mock()
        self.handler.send_header = Mock()
        self.handler.end_headers = Mock()

        self.handler.do_GET()

        self.handler.send_response.assert_called_once_with(404)
        content = self.handler.wfile.getvalue().decode("utf-8")
        self.assertNotIn("<marker>", content)
        self.assertIn("&lt;marker&gt;", content)
        self.assertIn("%3Cmarker%3E", content)
