import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deploy-freebsd.sh"


@unittest.skipUnless(os.name == "posix", "FreeBSD deployment requires a POSIX host")
class FreeBSDDeployTests(unittest.TestCase):
    def run_script(self, *args):
        return subprocess.run(
            ["sh", str(SCRIPT), *args], cwd=ROOT, capture_output=True, text=True
        )

    def test_install_preview_and_validation(self):
        result = self.run_script(
            "install", "--version", "0.1.2", "--config", "/tmp/example.ini", "--dry-run"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("only if absent", result.stdout)
        self.assertIn("/var/db/prestic", result.stdout)
        self.assertNotEqual(
            self.run_script("install", "--version", "latest", "--config", "x", "--dry-run").returncode,
            0,
        )
        self.assertNotEqual(
            self.run_script("install", "--version", "0.1.2", "--dry-run").returncode,
            0,
        )

    def test_local_wheel_and_removal_preview(self):
        with tempfile.TemporaryDirectory() as directory:
            wheel = Path(directory, "prestic_ng-0.1.2-py3-none-any.whl")
            wheel.touch()
            result = self.run_script(
                "install", "--version", "0.1.2", "--config", "x",
                "--wheel", str(wheel), "--dry-run",
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(str(wheel), result.stdout)
        result = self.run_script("remove", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("keep /usr/local/etc/prestic, /var/db/prestic", result.stdout)
