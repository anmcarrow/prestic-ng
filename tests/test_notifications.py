import json
import tempfile
import unittest
from configparser import ConfigParser
from pathlib import Path
from unittest.mock import ANY, MagicMock, Mock, patch

from prestic.prestic import Profile, ServiceHandler, _NoRedirectHandler


class NotificationTests(unittest.TestCase):
    def make_handler(self):
        handler = ServiceHandler.__new__(ServiceHandler)
        handler.state = ConfigParser()
        return handler

    def test_webhook_posts_json_without_credentials_in_payload(self):
        handler = self.make_handler()
        task = Profile(
            "backup",
            {
                "notification-events": ["success"],
                "notification-timeout": "4",
                "webhook-url": "http://127.0.0.1:8000/hook",
                "webhook-keyring": "webhook-token",
            },
        )
        response = MagicMock()
        response.status = 202
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = response

        with patch("prestic.prestic.keyring") as keyring, patch(
            "prestic.prestic.build_opener", return_value=opener
        ) as build_opener:
            keyring.get_password.return_value = "webhook-secret"
            handler.send_external_notifications(task, "success", "Backup complete")

        request, = opener.open.call_args.args
        payload = json.loads(request.data)
        self.assertEqual(payload["task"], "backup")
        self.assertEqual(payload["event"], "success")
        self.assertNotIn("webhook-secret", request.data.decode())
        self.assertEqual(request.get_header("Authorization"), "Bearer webhook-secret")
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 4)
        build_opener.assert_called_once_with(_NoRedirectHandler)

    def test_check_webhook_requires_separate_opt_in_and_contains_no_output(self):
        handler = self.make_handler()
        handler._config_matches_loaded = Mock(return_value=True)
        task = Profile("backup", {
            "notification-events": "error",
            "webhook-url": "http://127.0.0.1:8000/hook",
        })
        response = MagicMock()
        response.status = 202
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = response
        with patch("prestic.prestic.build_opener", return_value=opener):
            handler._notify_check_result(task, "maintenance_check", "failed")
            opener.open.assert_not_called()
            task["check-notification-events"] = "metadata-failed"
            handler._notify_check_result(task, "maintenance_check", "failed")
        request = opener.open.call_args.args[0]
        payload = json.loads(request.data)
        self.assertEqual(payload["event"], "metadata-failed")
        self.assertEqual(payload["message"], "Repository metadata check: failed")

    def test_smtp_uses_keyring_and_tls_by_default(self):
        handler = self.make_handler()
        task = Profile(
            "backup",
            {
                "notification-events": ["error"],
                "notification-email-from": "backup@example.test",
                "notification-email-to": ["ops@example.test"],
                "smtp-host": "mail.example.test",
                "smtp-username": "backup-agent",
                "smtp-password-keyring": "smtp-password",
            },
        )
        client = MagicMock()
        client.__enter__.return_value = client

        with patch("prestic.prestic.keyring") as keyring, patch(
            "prestic.prestic.smtplib.SMTP", return_value=client
        ) as smtp:
            keyring.get_password.return_value = "smtp-secret"
            handler.send_external_notifications(task, "error", "Backup failed")

        smtp.assert_called_once_with("mail.example.test", 587, timeout=10)
        client.starttls.assert_called_once_with(context=ANY)
        client.login.assert_called_once_with("backup-agent", "smtp-secret")
        email = client.send_message.call_args.args[0]
        self.assertEqual(email["To"], "ops@example.test")
        self.assertNotIn("smtp-secret", email.as_string())

    def test_sendmail_uses_argument_vector_and_recipients_in_message(self):
        handler = self.make_handler()
        task = Profile(
            "backup",
            {
                "notification-events": ["partial"],
                "notification-email-from": "backup@example.test",
                "notification-email-to": ["ops@example.test"],
                "sendmail-command": ["/usr/sbin/sendmail", "-i"],
            },
        )

        with patch("prestic.prestic.subprocess.run", return_value=Mock(returncode=0)) as run:
            handler.send_external_notifications(task, "partial", "Some files failed")

        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ["/usr/sbin/sendmail", "-i", "-t"])
        self.assertNotIn("shell", run.call_args.kwargs)
        self.assertEqual(run.call_args.kwargs["timeout"], 10)
        self.assertIn(b"ops@example.test", run.call_args.kwargs["input"])

    def test_authenticated_smtp_rejects_plaintext_transport(self):
        handler = self.make_handler()
        task = Profile(
            "backup",
            {
                "notification-events": ["error"],
                "notification-email-from": "backup@example.test",
                "notification-email-to": ["ops@example.test"],
                "smtp-host": "mail.example.test",
                "smtp-starttls": False,
                "smtp-username": "backup-agent",
                "smtp-password-keyring": "smtp-password",
            },
        )

        with patch("prestic.prestic.smtplib.SMTP") as smtp:
            handler.send_external_notifications(task, "error", "Backup failed")

        smtp.assert_not_called()

    def test_stale_notification_is_emitted_once_until_fresh_again(self):
        handler = self.make_handler()
        task = Profile(
            "backup",
            {
                "command": ["backup"],
                "stale-after": "1h",
                "notification-events": ["stale"],
                "notifications": False,
            },
        )
        handler.tasks = [task]
        handler.state.read_string("[backup]\nlast_successful_backup = 100\n")
        handler.send_external_notifications = Mock()

        with tempfile.TemporaryDirectory() as temporary, patch(
            "prestic.prestic.PROG_HOME", Path(temporary)
        ), patch("prestic.prestic.time.time", return_value=10000):
            handler.check_stale_tasks()
            handler.check_stale_tasks()
            self.assertEqual(handler.send_external_notifications.call_count, 1)
            self.assertTrue(handler.state["backup"].get("stale_notified"))

            handler.save_state("backup", {"last_successful_backup": 9999})
            handler.check_stale_tasks()

        self.assertEqual(handler.state["backup"].get("stale_notified"), "")


if __name__ == "__main__":
    unittest.main()
