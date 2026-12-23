import tempfile
import unittest
from configparser import ConfigParser
from pathlib import Path
from unittest.mock import patch

from prestic.prestic import Profile, ServiceHandler, SourcePreconditionError


class SourcePreconditionTests(unittest.TestCase):
    def test_required_paths_and_markers_must_be_accessible(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            marker = source / ".volume-ready"
            marker.write_text("ready", encoding="utf-8")
            profile = Profile(
                "backup",
                {
                    "command": ["backup"],
                    "required-paths": [str(source)],
                    "required-markers": [str(marker)],
                },
            )

            profile.validate_sources()

            missing = Profile(
                "missing",
                {
                    "command": ["backup"],
                    "required-paths": [str(root / "absent")],
                },
            )
            with self.assertRaisesRegex(SourcePreconditionError, "source path is unavailable"):
                missing.validate_sources()

            missing_marker = Profile(
                "missing-marker",
                {
                    "command": ["backup"],
                    "required-markers": [str(root / "absent-marker")],
                },
            )
            with self.assertRaisesRegex(SourcePreconditionError, "marker is unavailable"):
                missing_marker.validate_sources()

    def test_required_mountpoint_must_be_mounted(self):
        with tempfile.TemporaryDirectory() as temporary:
            profile = Profile(
                "backup",
                {
                    "command": ["backup"],
                    "required-mountpoints": [temporary],
                },
            )

            with patch("prestic.prestic.os.path.ismount", return_value=False):
                with self.assertRaisesRegex(SourcePreconditionError, "is not mounted"):
                    profile.validate_sources()

    def test_inaccessible_required_path_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            profile = Profile(
                "backup",
                {
                    "command": ["backup"],
                    "required-paths": [temporary],
                },
            )

            with patch("prestic.prestic.os.access", return_value=False):
                with self.assertRaisesRegex(SourcePreconditionError, "not accessible"):
                    profile.validate_sources()

    def test_backup_precondition_fails_before_process_and_records_failed_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            profile = Profile(
                "backup",
                {
                    "repository": str(root / "repo"),
                    "command": ["backup"],
                    "required-paths": [str(root / "missing-source")],
                    "notifications": False,
                    "notification-events": [],
                },
            )
            handler = ServiceHandler.__new__(ServiceHandler)
            handler.state = ConfigParser()
            handler.state.read_string("[backup]\nlast_successful_backup = 42\n")
            handler.gui = None
            handler.set_status = lambda *args, **kwargs: None
            handler.prune_old_logs = lambda task, preserve=None: None

            with patch("prestic.prestic.PROG_HOME", root / "home"), patch(
                "prestic.prestic.Popen"
            ) as popen:
                handler.run_task(profile)

            popen.assert_not_called()
            state = handler.state["backup"]
            self.assertEqual(state.get("last_run_status"), "failed")
            self.assertEqual(state.getfloat("last_successful_backup"), 42)

    def test_non_backup_command_does_not_require_backup_sources(self):
        profile = Profile(
            "check",
            {
                "command": ["check"],
                "required-paths": ["/missing/source"],
            },
        )

        with patch("prestic.prestic.Popen", return_value=object()) as popen:
            profile.run()

        popen.assert_called_once()


if __name__ == "__main__":
    unittest.main()
