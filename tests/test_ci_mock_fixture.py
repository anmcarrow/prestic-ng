import importlib.util
import unittest
from pathlib import Path


spec = importlib.util.spec_from_file_location(
    "triage_mock_fixture", Path(__file__).resolve().parents[1] / "prestic" / "triage_mock_fixture.py"
)
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


class MockFixtureTests(unittest.TestCase):
    def test_answer(self):
        self.assertEqual(fixture.answer(), 42)


if __name__ == "__main__":
    unittest.main()
