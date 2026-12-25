import json
import os
import re
import sys
import queue
import threading
import urllib.parse
import urllib.request
from typing import Literal, TypedDict


WORKFLOWS = {"Tests": "tests", "Package build": "build", "Dependency security": "security"}
STAGES = {"environment", "dependencies", "tests", "build", "security", "unknown"}
ACTIONS = {
    "inspect_logs": "Inspect the failed job's logs for the actual error.",
    "environment": "Check runner availability, setup steps and external services.",
    "dependencies": "Check dependency resolution and compatibility with the tested Python version.",
    "tests": "Reproduce the failed tests on the affected platform and Python version.",
    "build": "Inspect package build, validation and wheel installation failures.",
    "security": "Review the security scan findings and dependency versions; do not bypass the scan.",
}
SHA_PATTERN = re.compile(r"[0-9a-f]{40}\Z")


def api(path, *, data=None):
    token = os.environ["GH_TOKEN"]
    request = urllib.request.Request(
        "https://api.github.com" + path,
        data=json.dumps(data).encode() if data is not None else None,
        headers={
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method="POST" if data is not None else "GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        body = error.read(4_096).decode("utf-8", "replace")
        raise RuntimeError(f"GitHub API HTTP {error.code}: {body}") from None


def github_pages(path, key=None):
    values = []
    for page in range(1, 11):
        separator = "&" if "?" in path else "?"
        result = api(f"{path}{separator}per_page=100&page={page}")
        items = result[key] if key else result
        if not isinstance(items, list):
            raise ValueError("Invalid GitHub API response")
        values.extend(items)
        if len(items) < 100:
            return values
    raise ValueError("GitHub API pagination limit reached")


def eligible(event, pr):
    run = event["workflow_run"]
    repository = event["repository"]["full_name"]
    branch = run.get("head_branch") or ""
    author = pr.get("user", {}).get("login")
    run_event = run.get("event")
    valid_author = (
        author == "dependabot[bot]" and branch.startswith("dependabot/")
        or author == "github-actions[bot]" and re.fullmatch(r"automation/python-3\.[0-9]+", branch)
    )
    head = pr.get("head", {})
    return bool(
        run_event in {"pull_request", "dynamic", "workflow_dispatch"}
        and run.get("conclusion") == "failure"
        and run.get("name") in WORKFLOWS
        and isinstance(run.get("head_sha"), str)
        and SHA_PATTERN.fullmatch(run["head_sha"])
        and (run.get("head_repository") or {}).get("full_name") == repository
        and pr.get("state") == "open"
        and pr.get("base", {}).get("ref") == "dev"
        and head.get("ref") == branch
        and head.get("sha") == run["head_sha"]
        and (head.get("repo") or {}).get("full_name") == repository
        and valid_author
    )


def stages_for_jobs(jobs):
    stages = set()
    for job in jobs:
        if job.get("conclusion") != "failure":
            continue
        failed = [s.get("name", "") for s in job.get("steps", []) if s.get("conclusion") == "failure"]
        if not failed:
            stages.add("unknown")
        for name in failed:
            if name.startswith("Run uv sync --locked") or name == "Export locked dependencies":
                stages.add("dependencies")
            elif name.startswith("Run uv run --locked") and "unittest" in name:
                stages.add("tests")
            elif name in {"Build wheel and source distribution", "Validate distributions", "Install and smoke-test wheel"}:
                stages.add("build")
            elif name.startswith("Run aquasecurity/trivy-action@"):
                stages.add("security")
            elif name.startswith(("Set up job", "Run actions/checkout@", "Run actions/setup-python@", "Run astral-sh/setup-uv@")):
                stages.add("environment")
            else:
                stages.add("unknown")
    return sorted(stages or {"unknown"})


def validate_metadata(metadata):
    if not isinstance(metadata, dict) or set(metadata) != {"workflow", "stages"}:
        raise ValueError("Invalid triage metadata")
    stages = metadata["stages"]
    if metadata["workflow"] not in WORKFLOWS.values() or not isinstance(stages, list):
        raise ValueError("Invalid triage metadata")
    if not stages or len(stages) > len(STAGES) or any(stage not in STAGES for stage in stages):
        raise ValueError("Invalid triage stages")
    return {"workflow": metadata["workflow"], "stages": sorted(set(stages))}


def validate_actions(actions):
    if not isinstance(actions, list) or not actions or len(actions) > 4:
        raise ValueError("Invalid model response")
    if any(not isinstance(action, str) or action not in ACTIONS for action in actions):
        raise ValueError("Invalid model response")
    if len(actions) == 4 and "inspect_logs" not in actions:
        raise ValueError("Invalid model response")
    return list(dict.fromkeys(["inspect_logs", *actions]))


def write_outputs(**values):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        for key, value in values.items():
            output.write(f"{key}={value}\n")


def gather(event):
    repo = event["repository"]["full_name"]
    run = event["workflow_run"]
    if run.get("conclusion") != "failure":
        print("gather: eligible=false; reason=not_failed")
        return None
    if run.get("name") not in WORKFLOWS:
        print("gather: eligible=false; reason=workflow_not_eligible")
        return None
    prs = github_pages(f"/repos/{repo}/pulls?{urllib.parse.urlencode({'state': 'open'})}")
    matches = [pr for pr in prs if eligible(event, pr)]
    if len(matches) != 1:
        print(f"gather: eligible=false; reason=no_eligible_pr; matches={len(matches)}")
        return None
    jobs = github_pages(f"/repos/{repo}/actions/runs/{int(run['id'])}/jobs?filter=latest", "jobs")
    return {
        "number": int(matches[0]["number"]),
        "sha": run["head_sha"],
        "metadata": validate_metadata({"workflow": WORKFLOWS[run["name"]], "stages": stages_for_jobs(jobs)}),
    }


class GraphState(TypedDict):
    metadata: dict
    actions: list[str]


def invoke_with_timeout(call, timeout_seconds):
    result = queue.Queue(maxsize=1)

    def run():
        try:
            result.put((True, call()))
        except BaseException as error:
            result.put((False, error))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        success, value = result.get(timeout=timeout_seconds)
    except queue.Empty:
        raise TimeoutError("OpenRouter advice timed out")
    if success:
        return value
    raise value


def advise(metadata, model=None):
    from langgraph.graph import END, START, StateGraph
    from pydantic import BaseModel

    class Advice(BaseModel):
        actions: list[Literal["inspect_logs", "environment", "dependencies", "tests", "build", "security"]]

    if model is None:
        from langchain_openrouter import ChatOpenRouter

        model = ChatOpenRouter(
            model="openai/gpt-4.1-mini",
            temperature=0,
            max_tokens=160,
            max_retries=0,
            timeout=30,
            openrouter_provider={
                "only": ["OpenAI"],
                "allow_fallbacks": False,
                "data_collection": "deny",
                "zdr": True,
                "require_parameters": True,
            },
        )

    def select_actions(state):
        data = validate_metadata(state["metadata"])
        response = invoke_with_timeout(
            lambda: model.with_structured_output(Advice, method="json_schema").invoke([
                ("system", "Choose up to three relevant next steps. Only job stage categories are known; "
                 "do not infer the root cause. Always include inspect_logs."),
                ("human", json.dumps(data, sort_keys=True)),
            ]),
            timeout_seconds=25,
        )
        return {"actions": validate_actions(response.actions)}

    graph = StateGraph(GraphState)
    graph.add_node("select_actions", select_actions)
    graph.add_edge(START, "select_actions")
    graph.add_edge("select_actions", END)
    return graph.compile().invoke({"metadata": validate_metadata(metadata)})["actions"]


def publish(event, number, sha, actions):
    repo = event["repository"]["full_name"]
    run = event["workflow_run"]
    pr = api(f"/repos/{repo}/pulls/{number}")
    if sha != run["head_sha"] or not eligible(event, pr):
        raise ValueError("PR changed or is no longer eligible")
    marker = f"<!-- prestic-ci-triage:{int(run['id'])} -->"
    comments = github_pages(f"/repos/{repo}/issues/{number}/comments")
    if any(c.get("user", {}).get("login") == "github-actions[bot]" and marker in c.get("body", "") for c in comments):
        return False
    actions = validate_actions(actions)
    body = "\n".join([
        marker,
        "### Automated CI triage",
        "",
        "This is guidance based only on the failed workflow and step categories, not a diagnosis.",
        "No source code or logs were sent to the model. Review the current CI run and its logs.",
        "",
        *(f"- {ACTIONS[action]}" for action in actions),
        "",
        "Do not merge until the required checks pass on the current commit.",
    ])
    pr = api(f"/repos/{repo}/pulls/{number}")
    if not eligible(event, pr):
        raise ValueError("PR changed before publishing")
    api(f"/repos/{repo}/issues/{number}/comments", data={"body": body})
    return True


def main():
    command = sys.argv[1]
    if command == "direct":
        if not os.environ.get("GH_TOKEN"):
            raise RuntimeError("CI_TRIAGE_GITHUB_TOKEN is not configured")
        with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as stream:
            pr_event = json.load(stream)
        pr = pr_event["pull_request"]
        event = {
            "repository": pr_event["repository"],
            "workflow_run": {
                "id": int(os.environ["GITHUB_RUN_ID"]),
                "run_attempt": int(os.environ.get("GITHUB_RUN_ATTEMPT", "1")),
                "name": "Tests",
                "event": "pull_request",
                "conclusion": "failure",
                "head_sha": pr["head"]["sha"],
                "head_branch": pr["head"]["ref"],
                "head_repository": pr["head"]["repo"],
            },
        }
        result = gather(event)
        if result is None:
            print("direct: eligible=false")
            return 0
        try:
            actions = advise(result["metadata"])
        except TimeoutError:
            actions = ["inspect_logs", "environment"]
            print("direct: OpenRouter timed out; publishing bounded fallback")
        publish(event, result["number"], result["sha"], actions)
    elif command == "gather":
        with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as stream:
            result = gather(json.load(stream))
        if result is None:
            write_outputs(eligible="false")
        else:
            write_outputs(eligible="true", number=result["number"], sha=result["sha"],
                          metadata=json.dumps(result["metadata"], separators=(",", ":")))
    elif command == "advise":
        actions = advise(json.loads(os.environ["TRIAGE_METADATA"]))
        write_outputs(actions=json.dumps(actions, separators=(",", ":")))
    elif command == "publish":
        with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as stream:
            event = json.load(stream)
        publish(event, int(os.environ["PR_NUMBER"]), os.environ["PR_SHA"], json.loads(os.environ["TRIAGE_ACTIONS"]))
    else:
        raise ValueError("Unknown command")


if __name__ == "__main__":
    main()
