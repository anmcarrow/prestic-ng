import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from prestic.prestic import BaseHandler, ServiceHandler, _open_private_text


@unittest.skipUnless(os.name == "posix", "POSIX mode bits required")
class PrivateFilesTests(unittest.TestCase):
    def test_existing_state_file_and_application_directory_become_private(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "prestic"
            home.mkdir(mode=0o755)
            home.chmod(0o755)
            state = home / "status.ini"
            state.write_text("[test]\n", encoding="utf-8")
            state.chmod(0o644)

            with patch("prestic.prestic.PROG_HOME", home):
                handler = BaseHandler()
                handler.save_state("test", {"value": "updated"})

            self.assertEqual(stat.S_IMODE(home.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o600)
            self.assertIn("updated", state.read_text(encoding="utf-8"))

    def test_new_log_file_and_existing_directory_become_private(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "prestic"
            log_dir = home / "logs"
            log_dir.mkdir(parents=True)
            log_dir.chmod(0o755)
            log = log_dir / "2026.01.01_00.00-test.txt"
            log.write_text("old", encoding="utf-8")
            log.chmod(0o644)
            task = MagicMock()
            task.name = "test"
            task.command = ["backup"]
            task.repository = "test"
            task.__getitem__ = Mock(return_value=False)
            task.run.return_value = SimpleNamespace(
                pid=1, args=["fake-restic"], stdout=iter(()), wait=lambda: 0
            )
            handler = ServiceHandler.__new__(ServiceHandler)
            handler.gui = None
            handler.save_state = Mock()
            handler.set_status = Mock()
            handler.prune_old_logs = Mock()

            with patch("prestic.prestic.PROG_HOME", home), patch(
                "prestic.prestic.time.strftime", return_value="2026.01.01_00.00"
            ):
                handler.run_task(task)

            self.assertEqual(stat.S_IMODE(log_dir.stat().st_mode), 0o700)
            self.assertEqual(log.read_text(encoding="utf-8"), "old")
            new_log = next(path for path in log_dir.iterdir() if path != log)
            self.assertEqual(stat.S_IMODE(new_log.stat().st_mode), 0o600)
            with _open_private_text(log, encoding="utf-8"):
                pass
            self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)

    def test_existing_symlinks_are_preserved(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            target_dir = base / "shared"
            target_dir.mkdir()
            target_dir.chmod(0o755)
            home = base / "prestic"
            home.symlink_to(target_dir, target_is_directory=True)
            target_state = base / "state.ini"
            target_state.write_text("[test]\n", encoding="utf-8")
            target_state.chmod(0o644)
            state_link = target_dir / "status.ini"
            state_link.symlink_to(target_state)

            with patch("prestic.prestic.PROG_HOME", home):
                handler = BaseHandler()
                handler.save_state("test", {"value": "updated"})

            self.assertTrue(home.is_symlink())
            self.assertTrue(state_link.is_symlink())
            self.assertEqual(stat.S_IMODE(target_dir.stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(target_state.stat().st_mode), 0o600)
            self.assertIn("updated", target_state.read_text(encoding="utf-8"))

    def test_existing_hard_link_is_not_truncated(self):
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "target"
            target.write_text("keep", encoding="utf-8")
            link = Path(temporary) / "status.ini"
            try:
                os.link(target, link)
            except OSError as error:
                self.skipTest(f"hard links unavailable: {error}")
            with self.assertRaises(OSError):
                _open_private_text(link)
            self.assertEqual(target.read_text(encoding="utf-8"), "keep")
