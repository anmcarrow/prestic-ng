# PRestic development

PRestic is a Python 3.12+ profile manager and scheduler for an external
Restic executable. This document describes the current implementation rather
than planned features. User-facing setup is in the
[README](https://github.com/anmcarrow/prestic-ng/blob/dev/README.md).

## Architecture

Most application code is in `prestic/prestic.py`:

- `Profile` converts configuration values to Restic arguments and environment
  variables and calculates the next scheduled run.
- `BaseHandler` loads profiles and state. `CommandHandler` runs a one-shot
  command, `ServiceHandler` runs the scheduler and local web server, and
  `KeyringHandler` manages keyring entries.
- `WebRequestHandler` serves snapshot views. The scheduler, web server and
  tray event loop run independently; scheduled tasks themselves are sequential.
- `prestic` and `prestic-gui` are the console and GUI entry points declared
  in `pyproject.toml`.

Profiles are INI sections. `inherit` copies properties from other profiles;
`command` and `args` specify the default command. A command supplied on the
CLI replaces those defaults. `env.*` values are passed in Restic's environment,
and `flag.*` values become global Restic arguments. The repository and
password settings are mapped to Restic flags or environment variables.
Avoid placing secrets in command-line arguments.

The scheduler keeps task status in `status.ini` and captures Restic stdout and
stderr in per-task logs. It records the actual exit code, treats Restic backup
exit code 3 as a warning, and retries a failed task after an automatic
`restic unlock` only when the existing stale-lock message condition is met.
The status file keeps active, completed and last-successful-backup state
separate. Only a completed full backup with exit code 0 advances the
last-successful-backup timestamp; exit code 3 is partial, and checks, other
commands and `backup --dry-run` do not advance it. Existing `last_run` values
remain readable and are not assumed to be successful backups. State updates
use a private temporary file and atomic replacement. A leftover active marker
on startup is recorded as interrupted; PRestic clears its saved PID but does
not signal a possibly still-running process. Per-task backup, unlock and
maintenance logs are rotated together at service startup, daily and after
each operation. The default is 14 days; `keep_journals` configures age and
`last_journals` configures file count. `prune-logs-after` remains a
days-based compatibility setting. Active logs are protected, and this
rotation is unrelated to Restic snapshot retention.

`prestic --status` prints each task's current activity, last completed result,
last successful backup, and freshness. The Web UI and tray menu show the same
status. `stale-after` accepts seconds or `s`, `m`, `h`, `d`, and `w` units;
freshness classification is disabled unless a task configures a threshold.
`prestic --status-json` emits the same task information as JSON for external
monitoring. External notifications can be sent for configured `success`,
`partial`, `error`, and `stale` events using HTTP(S) webhooks, SMTP, or a
configured sendmail executable. Webhooks use urllib's system proxy settings
and reject redirects; webhook and SMTP credentials are fetched from the OS
keyring. SMTP uses STARTTLS by default and rejects authenticated plaintext
connections. A stale event is recorded once per stale period and is reset when
the backup becomes fresh again.
Schedule expressions are parsed strictly and calculated in local wall time;
invalid schedules and cyclic inheritance fail during configuration loading.
On DST fall-back, a repeated local time runs only at its first occurrence;
nonexistent spring-forward times are skipped. A task may run once after a
missed schedule when the scheduled time is within `missed-run-window` (default
`24h`); older missed occurrences are skipped, not replayed. A value of `0`
removes the age limit but still permits only one catch-up run per task.
Deadlines are reevaluated against system timestamps, so forward clock changes
apply the same missed-run window and a backward change does not replay an
already handled local schedule occurrence.
Profiles may declare `required-paths`, `required-mountpoints`, and
`required-markers`; PRestic checks these before any backup process starts.
They validate sources but do not add them to the Restic arguments. A failed
check records a failed task without changing the last successful backup.
Configured sources are mandatory; no optional source is silently skipped.
Backup retries are limited to recognized transient network errors with exit
code 1. `retry-attempts` defaults to 5 and is capped at 5; `retry-delay`
defaults to 10 seconds, doubles after each failure, and is capped at 120
seconds. Partial results, authentication/configuration errors, checks and
cancellations do not retry. `idle-timeout` defaults to 1800 seconds and applies
only to backups; it measures time since the last Restic output line, not total
runtime. Setting it to `0` disables the timeout. A valid but silent backup can
therefore time out. Service shutdown signals the active Restic process group,
waits up to 30 seconds, then force-terminates remaining processes.

The data directory defaults to `~/.prestic`, or `%APPDATA%\prestic` on Windows
when `APPDATA` is available. `-c` selects a configuration file, not a separate
data directory. On POSIX, PRestic restricts its data and log directories and
state/log files; existing symbolic links are supported and their containing
directories and targets still need suitable protection. Windows uses the
system's ACLs. Password files and configuration files need separate protection.

## Web interface

The service binds `127.0.0.1:8711`; it has **no authentication**. Other local
users and processes can access backup contents with PRestic's permissions.
Host and Origin checks do not replace authentication. Do not expose this
service through a network proxy.

The implemented GET routes are:

| Route | Purpose |
|---|---|
| `/` | List profiles with repositories |
| `/<profile>` | List snapshots |
| `/<profile>/browse/<snapshot>/<path>` | Browse a snapshot |
| `/<profile>/download/<snapshot>/<path>` | Download a file |
| `/<profile>/diff/<snapshot1>..<snapshot2>` | Show a Restic diff |

Profile names and paths are URL-encoded and HTML output is escaped. Downloads
use attachment and restrictive browser headers. One snapshot listing is cached
at a time; the size of that listing is not bounded. `webui-timeout` controls
Restic inactivity in web requests and defaults to 1800 seconds; `0` disables
it. The direct Restic process is stopped on timeout or interrupted response,
but independently running child processes may remain. The server is
single-threaded and slow clients can delay other requests.

## Known limitations

- Missed-run handling is limited, and some schedule calculations fail at hour
  or day boundaries. Cyclic profile inheritance is not safely detected.
- `io-priority` and `wait-for-lock` are declared but not applied. CPU priority
  is currently applied only on Windows.
- There is no built-in policy for snapshot retention, periodic repository
  verification, external alerting or backup execution history. Individual
  Restic commands can be configured or run separately.
- Scheduled task logging can contain secrets from Restic output. A failed
  private log does not redirect that output to ordinary diagnostics.
- Full browser security scenarios, Windows ACLs and production portable
  distributions have not been independently validated.

## Tests and CI

With [uv](https://docs.astral.sh/uv/) installed:

```sh
uv sync --locked
uv run --locked python -B -m unittest discover -s tests -q
```

Tests use temporary files, synthetic data and fake processes; they should not
read real backup repositories or user configuration. CI includes:

- `ci.yml`: tests on Linux, macOS and Windows with Python 3.12 and 3.13.
- `build.yml`: builds an sdist and wheel, runs `twine check --strict`, and
  installs and smoke-tests the wheel in a clean environment.
- `security.yml`: exports `uv.lock` and scans that dependency graph with Trivy,
  including a weekly run. This does not scan all possible pip resolutions.
- `python-releases.yml`: checks published stable releases from python.org
  weekly or on manual dispatch and proposes a draft PR to test the next
  untested Python minor version on Linux, macOS and Windows.
- `ci-triage.yml`: gives limited automated guidance for failed CI on eligible
  dependency-update and Python-version PRs.

The lock file is for development and CI. A normal pip installation resolves
the dependency ranges declared in `pyproject.toml`.

Dependabot checks uv dependencies and pinned GitHub Actions weekly, with
version update PRs targeting `dev`. The uv configuration requests lockfile-only
updates; review compatibility with the uv version used by CI. Dependabot
configuration and scheduled Actions must reach the default branch before
GitHub activates them. Security update PRs follow GitHub's separate
default-branch behavior. Review Trivy exceptions, including `.trivyignore.yaml`,
when evaluating dependency updates.

The Python-release draft changes only the GitHub-hosted CI matrix; it does not
claim support in package metadata or verify FreeBSD and Amazon Linux on the new
version. Check those platforms separately before declaring support. No
classifier change, release or merge is automatic. GitHub may require approval
before running workflows for PRs created using `GITHUB_TOKEN`. Repository
Actions settings must also allow Actions to create pull requests; if creation
fails after pushing, the workflow leaves its branch intact for manual PR
creation. Existing automation branches and PRs are never overwritten.

### Automated CI triage

After a `Tests`, `Package build` or `Dependency security` workflow fails,
`ci-triage.yml` considers open Dependabot or Python-automation PRs targeting
`dev`, only when their current head SHA matches the failed run and both
branches belong to this repository. It does not process other PRs. For each
eligible run attempt, LangGraph asks `openai/gpt-4.1-mini` via OpenRouter to
choose from a fixed set of review steps and posts a comment. The output is
general guidance, not a root-cause diagnosis or code fix.

Only a fixed workflow category and failed step categories are sent as model
input; source code, job logs, PR content and other credentials are excluded.
The OpenRouter API key is used for authentication.
OpenRouter routing is restricted to OpenAI endpoints marked zero-data-retention,
with fallbacks and data collection disabled. No model-generated commands or
free-form text are executed or published. A failed model request fails triage
without changing the original CI result. Set an OpenRouter spending limit and
provide `OPENROUTER_API_KEY` as an Actions repository secret. The key is
available only to the model job; PR code and artifacts are never checked out
or executed by this workflow. The comment job has no OpenRouter key and
rechecks the PR head before posting.

The workflow and its pinned dependencies must reach the default branch before
`workflow_run` can trigger. The original PR workflows must actually run;
approval may be required. OpenRouter model/provider availability and quota
can prevent triage. Disable the `CI triage` workflow in GitHub Actions to stop
requests. Test the isolated agent without a real API key:

```sh
uv sync --locked --project .github/ci-triage
uv run --locked --project .github/ci-triage python -B -m unittest discover -s tests -p test_ci_triage.py -q
```

### Copilot CI triage

For a failed dependency-update or Python-version PR, inspect the failed job
and confirm that it belongs to the current PR head. A maintainer can ask
Copilot to investigate using **Fix with Copilot** on the failed Actions job,
or a PR conversation comment mentioning `@copilot`. Availability and usage
cost depend on the account and repository settings; no Copilot session starts
automatically. GitHub's cloud automations are not available for public
repositories. See [using Copilot in the cloud on GitHub](https://docs.github.com/en/copilot/how-tos/use-copilot-agents/cloud-agent/use-cloud-agent-on-github).

**Fix with Copilot** and ordinary PR comments can result in commits directly
to the PR branch. If the branch must remain untouched, explicitly ask for a
separate PR targeting that branch and verify the resulting base before review.
For example:

```text
@copilot Investigate the failed CI checks on this PR and explain the cause.
If a code change is needed, propose a minimal fix in a separate PR targeting
this PR's branch. Use synthetic test data only. Do not change security checks,
retention policies, release workflows or dependency constraints to bypass a
failure. Do not merge, create tags or publish releases. Report tests run and
any unavailable checks.
```

Do not include credentials, private configuration, real backup data or
Restic logs in the request. Copilot may access repository content and CI logs;
inspect them before starting a session. The prompt is guidance, not an
enforced access restriction. Review the agent's diff and verify tests, package
build and security checks on the final commit; queued, unavailable or
cancelled jobs are not successful. Reviewers must decide whether to merge.

## Building and preparing a release

Build and validate distributions in a clean checkout:

```sh
uv build
uvx --from twine==7.0.0 twine check --strict dist/*
```

The wheel contains the Python package and tray icons; the sdist contains the
source and license. These are Python distributions, not standalone
PyInstaller bundles. A full portable build and its platform-specific resources
require separate validation.

PyPI releases use GitHub Trusted Publishing (OIDC), not a repository secret
or a local Twine token. Configure the PyPI trusted publisher for repository
`anmcarrow/prestic-ng`, workflow `release-pypi.yml`, and GitHub environment
`pypi`. The release workflow runs only for version tags matching `v*`, verifies
that the tagged commit is reachable from `main` and that the tag matches
`pyproject.toml`, runs tests, builds and validates both distributions, and
smoke-tests the installed wheel before the separate publish job receives
`id-token: write`. A tag on an unmerged development commit cannot publish.

To publish a release, merge the release commit into `main`, choose a new
version in `pyproject.toml`, update and commit `uv.lock`, and push the matching
tag from that main-line commit, for example `v0.1.2`. PyPI filenames and
versions are immutable. Check that the package name is available and that the
configured trusted publisher matches this repository, workflow and environment
before a release. Do not add PyPI credentials to GitHub secrets or local
project files.

The project is MIT licensed; see
[LICENSE](https://github.com/anmcarrow/prestic-ng/blob/dev/LICENSE).
