import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    "check_python_release", Path(__file__).resolve().parents[1] / "scripts" / "check-python-release.py"
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class PythonReleaseCheckTests(unittest.TestCase):
    workflow = 'matrix:\n  python: ["3.12", "3.13"]\n'

    @staticmethod
    def release(name, published=True, prerelease=False):
        return {"name": name, "is_published": published, "pre_release": prerelease}

    def test_selects_first_new_stable_minor(self):
        releases = [
            self.release("Python 3.13.5"),
            self.release("Python 3.14.0rc1", prerelease=True),
            self.release("Python 3.15.0", published=False),
            self.release("Python 3.14.1"),
            self.release("Python 3.16.0"),
        ]
        version, updated = module.new_matrix(self.workflow, releases)
        self.assertEqual(version, "3.14")
        self.assertEqual(updated, 'matrix:\n  python: ["3.12", "3.13", "3.14"]\n')
        self.assertEqual(module.new_matrix(updated, releases)[0], "3.16")

    def test_no_new_version_leaves_matrix_unchanged(self):
        releases = [self.release("Python 3.13.8"), self.release("Python 3.14.0b1", prerelease=True)]
        self.assertEqual(module.new_matrix(self.workflow, releases), (None, self.workflow))

    def test_invalid_input_fails_closed(self):
        for workflow, releases in (
            ("python: latest", [self.release("Python 3.14.0")]),
            (self.workflow, []),
            (self.workflow, [{"name": "Python 3.14.0"}]),
            (self.workflow, [self.release("Python 3.14.0rc1", prerelease=True)]),
            (self.workflow + self.workflow, [self.release("Python 3.14.0")]),
        ):
            with self.subTest(workflow=workflow, releases=releases), self.assertRaises(ValueError):
                module.new_matrix(workflow, releases)

    def test_main_updates_only_the_matrix_and_is_idempotent(self):
        body = json.dumps([self.release("Python 3.14.0")]).encode()
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary, ".github", "workflows", "ci.yml")
            path.parent.mkdir(parents=True)
            path.write_text(self.workflow, encoding="utf-8")
            previous = os.getcwd()
            try:
                os.chdir(temporary)
                with patch.object(module.urllib.request, "urlopen", side_effect=lambda *a, **k: io.BytesIO(body)):
                    with patch("sys.stdout", new_callable=io.StringIO) as output:
                        self.assertEqual(module.main(), 0)
                    self.assertEqual(output.getvalue(), "3.14\n")
                    with patch("sys.stdout", new_callable=io.StringIO) as output:
                        self.assertEqual(module.main(), 0)
                    self.assertEqual(output.getvalue(), "\n")
                self.assertEqual(path.read_text(encoding="utf-8"),
                                 'matrix:\n  python: ["3.12", "3.13", "3.14"]\n')
            finally:
                os.chdir(previous)
