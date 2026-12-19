import io
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from prestic.prestic import WebRequestHandler


class DownloadProfile:
    def __getitem__(self, key):
        return "1800"

    def run(self, args, **kwargs):
        return SimpleNamespace(
            stdout=io.BytesIO(b"download"),
            returncode=0,
            wait=lambda **kwargs: 0,
            poll=lambda: 0,
        )


class WebDownloadTests(unittest.TestCase):
    def setUp(self):
        self.handler = WebRequestHandler.__new__(WebRequestHandler)
        self.handler.profiles = {"test": DownloadProfile()}
        self.handler.path = "/test/download/abcdef12/file.html"
        self.handler.wfile = io.BytesIO()
        self.handler.send_response = Mock()
        self.handler.send_header = Mock()
        self.handler.end_headers = Mock()

    def test_download_is_attachment_with_valid_mime_and_safe_headers(self):
        self.handler.respond(*self.handler.route_download("test", "abcdef12", "/file.html"))

        self.handler.send_header.assert_any_call("Content-type", "text/html")
        self.handler.send_header.assert_any_call("Content-Disposition", "attachment")
        self.handler.send_header.assert_any_call("X-Content-Type-Options", "nosniff")
        self.assertEqual(self.handler.wfile.getvalue(), b"download")

    def test_unknown_download_type_defaults_to_octet_stream(self):
        response = self.handler.route_download("test", "abcdef12", "/file.unknownextensionxyz")
        self.assertEqual(response[2], "application/octet-stream")
        response[1].close()
