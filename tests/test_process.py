import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from prestic.prestic import Profile


class MacOSProcessTests(unittest.TestCase):
    def test_failed_process_reports_real_status_output_and_environment(self):
        script = (
            "import json, os, sys; "
            "print(json.dumps({'password_file': os.environ.get('RESTIC_PASSWORD_FILE'), "
            "'custom': os.environ.get('PRESTIC_TEST_VALUE'), 'args': sys.argv[1:]})); "
            "sys.exit(23)"
        )
        profile = Profile(
            "test",
            {
                "executable": [sys.executable, "-c", script],
                "password-file": os.path.join("directory with spaces", "password file"),
                "env.PRESTIC_TEST_VALUE": "value with spaces",
            },
        )

        with patch("prestic.prestic.sys.platform", "darwin"), patch(
            "prestic.prestic.os.system", side_effect=AssertionError("unexpected shell")
        ):
            process = profile.run(["argument with spaces"], stdout=subprocess.PIPE)
            output, _ = process.communicate(timeout=10)

        self.assertEqual(process.returncode, 23)
        self.assertGreater(process.pid, 0)
        self.assertEqual(
            json.loads(output),
            {
                "password_file": os.path.join("directory with spaces", "password file"),
                "custom": "value with spaces",
                "args": ["argument with spaces"],
            },
        )
        self.assertIsNotNone(profile.last_run)
