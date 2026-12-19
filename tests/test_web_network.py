import http.client
import threading
import unittest
from email.message import Message
from socketserver import TCPServer
from types import SimpleNamespace
from unittest.mock import Mock

from prestic.prestic import WebRequestHandler


class WebNetworkTests(unittest.TestCase):
    def handler(self, hosts, origins=()):
        handler = WebRequestHandler.__new__(WebRequestHandler)
        handler.path = "/"
        handler.headers = Message()
        for value in hosts:
            handler.headers.add_header("Host", value)
        for value in origins:
            handler.headers.add_header("Origin", value)
        handler.server = SimpleNamespace(server_address=("127.0.0.1", 8711))
        handler.send_error = Mock()
        handler.respond = Mock()
        handler.route_home = Mock(return_value=(200, "ok"))
        return handler

    def test_allowed_local_hosts_without_authentication(self):
        for host in ("localhost:8711", "127.0.0.1:8711", "localhost"):
            with self.subTest(host=host):
                handler = self.handler([host])
                handler.do_GET()
                handler.respond.assert_called_once_with(200, "ok")
                handler.send_error.assert_not_called()

    def test_rejects_nonlocal_or_invalid_host_headers(self):
        for hosts in (
            [],
            ["attacker.test:8711"],
            ["localhost:9999"],
            ["localhost@attacker.test:8711"],
            ["127.0.0.1.attacker.test:8711"],
            ["localhost:8711/path"],
            ["localhost:8711", "127.0.0.1:8711"],
        ):
            with self.subTest(hosts=hosts):
                handler = self.handler(hosts)
                handler.do_GET()
                handler.send_error.assert_called_once_with(403)
                handler.respond.assert_not_called()

    def test_rejects_foreign_or_multiple_origins(self):
        for origins in (
            ["https://attacker.test"],
            ["null"],
            ["http://localhost:8711", "http://localhost:8711"],
            ["http://127.0.0.1:8711"],
            ["http://local\nhost:8711"],
        ):
            with self.subTest(origins=origins):
                handler = self.handler(["localhost:8711"], origins)
                handler.do_GET()
                handler.send_error.assert_called_once_with(403)

    def test_accepts_matching_origin(self):
        handler = self.handler(["localhost:8711"], ["http://localhost:8711"])
        handler.do_GET()
        handler.respond.assert_called_once_with(200, "ok")

    def test_local_server_rejects_foreign_host(self):
        class QuietHandler(WebRequestHandler):
            profiles = {}

            def log_message(self, format, *args):
                pass

        with TCPServer(("127.0.0.1", 0), QuietHandler) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                port = server.server_address[1]
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    connection.request("GET", "/", headers={"Host": f"localhost:{port}"})
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    response.read()
                    connection.request("GET", "/", headers={"Host": f"attacker.test:{port}"})
                    response = connection.getresponse()
                    self.assertEqual(response.status, 403)
                    response.read()
                finally:
                    connection.close()
            finally:
                server.shutdown()
                thread.join(timeout=5)
