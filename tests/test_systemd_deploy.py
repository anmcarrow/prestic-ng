import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deploy-systemd.sh"


@unittest.skipUnless(os.name == "posix", "systemd deployment script requires a POSIX host")
class SystemdDeployTests(unittest.TestCase):
    def run_script(self, *args):
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_install_dry_run_lists_actions_without_requiring_linux(self):
        result = self.run_script(
            "install",
            "--version",
            "0.1.2",
            "--config",
            "/tmp/example.ini",
            "--dry-run",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Install prestic-ng 0.1.2", result.stdout)
        self.assertIn("only if it does not exist", result.stdout)
        self.assertIn("/var/lib/prestic", result.stdout)

    def test_remove_dry_run_promises_to_keep_user_data(self):
        result = self.run_script("remove", "--dry-run")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Keep /etc/prestic, /var/lib/prestic", result.stdout)

    def test_local_wheel_is_supported_for_reproducible_deployment(self):
        with tempfile.TemporaryDirectory() as temporary:
            wheel = Path(temporary, "prestic_ng-0.1.2-py3-none-any.whl")
            wheel.touch()
            result = self.run_script(
                "install",
                "--version",
                "0.1.2",
                "--config",
                "/tmp/example.ini",
                "--wheel",
                str(wheel),
                "--dry-run",
            )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"from {wheel}", result.stdout)

    def test_install_rejects_unpinned_versions(self):
        result = self.run_script(
            "install", "--version", "latest", "--config", "/tmp/example.ini", "--dry-run"
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("fixed version", result.stderr)

    def test_service_user_is_restricted_to_safe_unit_value(self):
        result = self.run_script(
            "install",
            "--version",
            "0.1.2",
            "--config",
            "/tmp/example.ini",
            "--user",
            "bad/name",
            "--dry-run",
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid service user", result.stderr)


if __name__ == "__main__":
    unittest.main()
