import json
import os
import re
import sys
import queue
import threading
import base64
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath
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


class SourcePatchFile(TypedDict):
    path: str
    content: str


class SourcePatch(TypedDict):
    summary: str
    files: list[SourcePatchFile]


ALLOWED_PATCH_ROOTS = ("prestic/",)
MAX_PATCH_FILE_BYTES = 100_000
MAX_PATCH_FILES = 3


def validate_source_patch(patch):
    if not isinstance(patch, dict) or set(patch) != {"summary", "files"}:
        raise ValueError("Invalid source patch shape")
    summary = patch["summary"]
    files = patch["files"]
    if not isinstance(summary, str) or not 1 <= len(summary) <= 500:
        raise ValueError("Invalid patch summary")
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_PATCH_FILES:
        raise ValueError("Invalid source patch file list")
    seen = set()
    validated = []
    for item in files:
        if not isinstance(item, dict) or set(item) != {"path", "content"}:
            raise ValueError("Invalid source patch file")
        path = item["path"]
        content = item["content"]
        if not isinstance(path, str) or not isinstance(content, str):
            raise ValueError("Invalid source patch values")
        posix = PurePosixPath(path)
        if (
            posix.is_absolute()
            or ".." in posix.parts
            or "\\" in path
            or posix.as_posix() != path
            or any(ord(char) < 32 or ord(char) == 127 for char in path)
        ):
            raise ValueError("Unsafe source patch path")
        if not path.endswith(".py") or not path.startswith(ALLOWED_PATCH_ROOTS):
            raise ValueError("Source patch path is outside the source-only allowlist")
        if path in seen:
            raise ValueError("Duplicate source patch path")
        if len(content.encode("utf-8")) > MAX_PATCH_FILE_BYTES:
            raise ValueError("Source patch file is too large")
        seen.add(path)
        validated.append({"path": path, "content": content})
    return {"summary": summary, "files": validated}


def apply_source_patch(patch_path):
    with open(patch_path, encoding="utf-8") as stream:
        patch = validate_source_patch(json.load(stream))
    root = Path.cwd().resolve()
    for item in patch["files"]:
        destination = root
        for part in PurePosixPath(item["path"]).parts:
            destination = destination / part
            if destination.is_symlink():
                raise ValueError("Source patch cannot follow symbolic links")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(item["content"], encoding="utf-8")
    return patch


def check_agent_pr(event, number, sha):
    if not isinstance(sha, str) or not SHA_PATTERN.fullmatch(sha):
        raise ValueError("Invalid PR SHA")
    pr = api(f"/repos/{event['repository']['full_name']}/pulls/{number}")
    if sha != event["workflow_run"].get("head_sha") or not eligible(event, pr):
        raise ValueError("PR changed or is no longer eligible")
    return pr["head"]["ref"]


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


def changed_source_files(repo, number, sha):
    files = github_pages(f"/repos/{repo}/pulls/{number}/files")
    changed = []
    for item in files:
        path = item.get("filename")
        if (
            isinstance(path, str)
            and path.endswith(".py")
            and path.startswith(ALLOWED_PATCH_ROOTS)
            and item.get("status") != "removed"
            and len(changed) < MAX_PATCH_FILES
        ):
            changed.append(path)
    return changed


def read_source_file(repo, path, sha):
    encoded = urllib.parse.quote(path, safe="/")
    item = api(f"/repos/{repo}/contents/{encoded}?ref={urllib.parse.quote(sha, safe='')}")
    content = item.get("content")
    encoding = item.get("encoding")
    if encoding != "base64" or not isinstance(content, str):
        raise ValueError("Unable to read source file")
    raw = base64.b64decode(content)
    if len(raw) > MAX_PATCH_FILE_BYTES:
        raise ValueError("Source file is too large")
    return raw.decode("utf-8")


def generate_source_patch(repo, number, sha, metadata, model=None):
    if metadata["workflow"] not in {"tests", "build"} or "environment" in metadata["stages"]:
        print("agent: no source patch for this failure category")
        return None
    paths = changed_source_files(repo, number, sha)
    if not paths:
        print("agent: no changed source files")
        return None
    source = []
    for path in paths:
        source.append({"path": path, "content": read_source_file(repo, path, sha)})

    from langgraph.graph import END, START, StateGraph
    from pydantic import BaseModel

    class PatchFile(BaseModel):
        path: str
        content: str

    class PatchResponse(BaseModel):
        summary: str
        files: list[PatchFile]

    if model is None:
        from langchain_openrouter import ChatOpenRouter

        model = ChatOpenRouter(
            model="openai/gpt-4.1-mini",
            temperature=0,
            max_tokens=4000,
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

    class PatchGraphState(TypedDict):
        response: dict

    def propose(state):
        request = {
            "summary": "Fix the failed test without changing CI, workflows, tests, docs, or secrets.",
            "metadata": validate_metadata(metadata),
            "source": source,
        }
        response = invoke_with_timeout(
            lambda: model.with_structured_output(PatchResponse, method="json_schema").invoke([
                ("system",
                 "You repair application source code only. Return full corrected file contents for at most three "
                 "Python files under prestic/. Never edit tests, .github, workflows, scripts, docs, secrets, "
                 "configuration or dependencies. Never include shell commands or patch instructions."),
                ("human", json.dumps(request, sort_keys=True)),
            ]),
            timeout_seconds=25,
        )
        return {"response": response.model_dump()}

    graph = StateGraph(PatchGraphState)
    graph.add_node("propose", propose)
    graph.add_edge(START, "propose")
    graph.add_edge("propose", END)
    patch = validate_source_patch(graph.compile().invoke({"response": {}})["response"])
    return patch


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
    if command == "generate":
        repo = os.environ["GITHUB_REPOSITORY"]
        number = int(os.environ["PR_NUMBER"])
        sha = os.environ["PR_SHA"]
        metadata = json.loads(os.environ["TRIAGE_METADATA"])
        try:
            patch = generate_source_patch(repo, number, sha, validate_metadata(metadata))
        except TimeoutError:
            print("agent: OpenRouter timed out; no patch generated")
            Path("agent-patch.json").unlink(missing_ok=True)
            write_outputs(patch_ready="false")
            return 0
        if patch is None:
            Path("agent-patch.json").unlink(missing_ok=True)
            write_outputs(patch_ready="false")
            return 0
        patch_path = Path("agent-patch.json")
        patch_path.write_text(json.dumps(patch, ensure_ascii=False), encoding="utf-8")
        write_outputs(patch_ready="true")
    elif command == "apply-patch":
        patch = apply_source_patch(os.environ.get("PATCH_FILE", "agent-patch.json"))
        print("agent: applied source patch:", patch["summary"])
    elif command == "check-agent-pr":
        with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as stream:
            event = json.load(stream)
        print(check_agent_pr(event, int(os.environ["PR_NUMBER"]), os.environ["PR_SHA"]))
    elif command == "direct":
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
        try:
            actions = advise(json.loads(os.environ["TRIAGE_METADATA"]))
        except TimeoutError:
            actions = ["inspect_logs", "environment"]
            print("advise: OpenRouter timed out; using bounded fallback")
        write_outputs(actions=json.dumps(actions, separators=(",", ":")))
    elif command == "publish":
        with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as stream:
            event = json.load(stream)
        publish(event, int(os.environ["PR_NUMBER"]), os.environ["PR_SHA"], json.loads(os.environ["TRIAGE_ACTIONS"]))
    else:
        raise ValueError("Unknown command")


if __name__ == "__main__":
    main()
