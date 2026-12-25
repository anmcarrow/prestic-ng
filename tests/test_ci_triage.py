import importlib.util
import json
import unittest
import tempfile
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location(
    "ci_triage", Path(__file__).resolve().parents[1] / ".github" / "ci-triage" / "triage.py"
)
triage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(triage)


class CITriageTests(unittest.TestCase):
    def setUp(self):
        self.sha = "a" * 40
        self.event = {
            "repository": {"full_name": "owner/repo"},
            "workflow_run": {
                "id": 123,
                "run_attempt": 1,
                "name": "Tests",
                "event": "pull_request",
                "conclusion": "failure",
                "head_sha": self.sha,
                "head_branch": "dependabot/uv/package-2",
                "head_repository": {"full_name": "owner/repo"},
            },
        }
        self.pr = {
            "number": 7,
            "state": "open",
            "user": {"login": "dependabot[bot]"},
            "base": {"ref": "dev"},
            "head": {
                "ref": "dependabot/uv/package-2",
                "sha": self.sha,
                "repo": {"full_name": "owner/repo"},
            },
        }

    def test_only_current_same_repository_automation_prs_are_eligible(self):
        self.assertTrue(triage.eligible(self.event, self.pr))
        for field, value in (("sha", "b" * 40), ("repo", {"full_name": "fork/repo"})):
            with self.subTest(field=field):
                original = self.pr["head"][field]
                self.pr["head"][field] = value
                self.assertFalse(triage.eligible(self.event, self.pr))
                self.pr["head"][field] = original
        self.pr["user"]["login"] = "someone"
        self.assertFalse(triage.eligible(self.event, self.pr))
        self.pr["user"]["login"] = "github-actions[bot]"
        self.assertFalse(triage.eligible(self.event, self.pr))

    def test_python_automation_pr_and_other_run_types(self):
        self.pr["user"]["login"] = "github-actions[bot]"
        self.event["workflow_run"]["head_branch"] = self.pr["head"]["ref"] = "automation/python-3.14"
        self.assertTrue(triage.eligible(self.event, self.pr))
        self.event["workflow_run"]["event"] = "dynamic"
        self.assertTrue(triage.eligible(self.event, self.pr))
        self.event["workflow_run"]["event"] = "workflow_dispatch"
        self.assertTrue(triage.eligible(self.event, self.pr))
        self.event["workflow_run"]["event"] = "push"
        self.assertFalse(triage.eligible(self.event, self.pr))

    def test_only_stage_categories_are_extracted(self):
        jobs = [
            {"conclusion": "failure", "steps": [
                {"conclusion": "failure", "name": "Run uv sync --locked --python xyz SECRET"},
                {"conclusion": "failure", "name": "secret string from a job"},
            ]},
            {"conclusion": "success", "steps": [{"conclusion": "failure", "name": "ignored"}]},
        ]
        self.assertEqual(triage.stages_for_jobs(jobs), ["dependencies", "unknown"])
        metadata = triage.validate_metadata({"workflow": "tests", "stages": triage.stages_for_jobs(jobs)})
        self.assertNotIn("SECRET", json.dumps(metadata))
        with self.assertRaises(ValueError):
            triage.validate_metadata({"workflow": "tests", "stages": ["private log"]})
        with self.assertRaises(ValueError):
            triage.validate_metadata({"workflow": "tests", "stages": ["tests"], "log": "private"})

    def test_gather_validates_and_reduces_input(self):
        jobs = [{"conclusion": "failure", "steps": [{"name": "Run uv run --locked python -m unittest",
                                                        "conclusion": "failure"}]}]
        with patch.object(triage, "github_pages", side_effect=[[self.pr], jobs]) as request:
            result = triage.gather(self.event)
            paths = [call.args[0] for call in request.call_args_list]
            self.assertTrue(all("head=" not in path for path in paths))
        self.assertEqual(result["metadata"], {"workflow": "tests", "stages": ["tests"]})
        self.assertEqual(result["number"], 7)
        self.assertEqual(result["sha"], self.sha)
        self.pr["head"]["sha"] = "b" * 40
        with patch.object(triage, "github_pages", return_value=[self.pr]) as request:
            self.assertIsNone(triage.gather(self.event))
            self.assertEqual(request.call_count, 1)

    def test_advise_times_out_instead_of_hanging(self):
        def slow_call():
            import time
            time.sleep(1)

        with self.assertRaises(TimeoutError):
            triage.invoke_with_timeout(slow_call, timeout_seconds=0.05)

    def test_generate_source_patch_rejects_environment_and_security(self):
        with patch.object(triage, "changed_source_files") as changed:
            self.assertIsNone(triage.generate_source_patch(
                "owner/repo", 7, "a" * 40,
                {"workflow": "tests", "stages": ["environment"]},
            ))
            changed.assert_not_called()

    def test_publishing_is_idempotent_and_rechecks_sha(self):
        actions = ["tests"]
        with patch.object(triage, "api", side_effect=[self.pr, self.pr, {}]) as request:
            with patch.object(triage, "github_pages", return_value=[]):
                self.assertTrue(triage.publish(self.event, 7, self.sha, actions))
            body = request.call_args.kwargs["data"]["body"]
            self.assertIn("<!-- prestic-ci-triage:123 -->", body)
            self.assertIn(triage.ACTIONS["tests"], body)
        comment = {"user": {"login": "github-actions[bot]"}, "body": "<!-- prestic-ci-triage:123 -->"}
        with patch.object(triage, "api", return_value=self.pr) as request:
            with patch.object(triage, "github_pages", return_value=[comment]):
                self.assertFalse(triage.publish(self.event, 7, self.sha, actions))
            self.assertEqual(request.call_count, 1)
        changed = {**self.pr, "head": {**self.pr["head"], "sha": "b" * 40}}
        with patch.object(triage, "api", side_effect=[self.pr, changed]) as request:
            with patch.object(triage, "github_pages", return_value=[]), self.assertRaises(ValueError):
                triage.publish(self.event, 7, self.sha, actions)
            self.assertEqual(request.call_count, 2)
        self.pr["head"]["sha"] = "b" * 40
        with patch.object(triage, "api", return_value=self.pr), self.assertRaises(ValueError):
            triage.publish(self.event, 7, self.sha, actions)

    def test_rejects_untrusted_model_output(self):
        for actions in ([], ["execute arbitrary command"], ["tests\n@someone"], ["tests"] * 5):
            with self.subTest(actions=actions), self.assertRaises(ValueError):
                triage.validate_actions(actions)
        self.assertEqual(triage.validate_actions(["tests"]), ["inspect_logs", "tests"])

    def test_source_patch_allowlist_and_application(self):
        valid = {
            "summary": "Fix source state",
            "files": [{"path": "prestic/prestic.py", "content": "print('fixed')\n"}],
        }
        self.assertEqual(triage.validate_source_patch(valid), valid)
        for invalid in (
            {"summary": "Bad", "files": [{"path": ".github/workflows/ci.yml", "content": "x"}]},
            {"summary": "Bad", "files": [{"path": "../prestic/prestic.py", "content": "x"}]},
            {"summary": "Bad", "files": [{"path": "prestic/other.txt", "content": "x"}]},
        ):
            with self.subTest(path=invalid["files"][0]["path"]), self.assertRaises(ValueError):
                triage.validate_source_patch(invalid)
        with tempfile.TemporaryDirectory() as directory:
            previous = os.getcwd()
            os.chdir(directory)
            try:
                path = Path("patch.json")
                path.write_text(json.dumps(valid), encoding="utf-8")
                applied = triage.apply_source_patch(path)
                self.assertEqual(applied, valid)
                self.assertEqual(Path("prestic/prestic.py").read_text(encoding="utf-8"), "print('fixed')\n")
            finally:
                os.chdir(previous)

    def test_graph_uses_only_validated_metadata(self):
        try:
            import langgraph  # noqa: F401
        except ImportError:
            self.skipTest("CI triage dependencies are installed separately")

        class FakeModel:
            def with_structured_output(self, schema, method):
                self.schema = schema
                return self

            def invoke(self, messages):
                self.messages = messages
                return SimpleNamespace(actions=["tests"])

        model = FakeModel()
        result = triage.advise({"workflow": "tests", "stages": ["tests"]}, model)
        self.assertEqual(result, ["inspect_logs", "tests"])
        self.assertEqual(json.loads(model.messages[1][1]), {"workflow": "tests", "stages": ["tests"]})

    def test_real_model_adapter_receives_only_fixed_metadata(self):
        try:
            from langchain_openrouter import ChatOpenRouter
        except ImportError:
            self.skipTest("CI triage dependencies are installed separately")
        send = Mock(return_value={
            "choices": [{"message": {"role": "assistant", "content": '{"actions":["tests"]}'},
                         "finish_reason": "stop"}],
        })
        client = SimpleNamespace(chat=SimpleNamespace(send=send))
        model = ChatOpenRouter(model="openai/gpt-4.1-mini", client=client, api_key="test-key")
        with patch("langchain_openrouter.ChatOpenRouter", return_value=model) as constructor:
            self.assertEqual(triage.advise({"workflow": "tests", "stages": ["tests"]}),
                             ["inspect_logs", "tests"])
        self.assertEqual(constructor.call_args.kwargs["openrouter_provider"]["zdr"], True)
        messages = send.call_args.kwargs["messages"]
        self.assertEqual(json.loads(messages[1]["content"]), {"workflow": "tests", "stages": ["tests"]})
        self.assertEqual(send.call_args.kwargs["response_format"]["type"], "json_schema")


if __name__ == "__main__":
    unittest.main()
