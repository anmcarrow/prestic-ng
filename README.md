![](./assets/logo.png)

# PRestic-NG

[![Package build](https://github.com/anmcarrow/prestic-ng/actions/workflows/build.yml/badge.svg?branch=main)](https://github.com/anmcarrow/prestic-ng/actions/workflows/build.yml?query=branch%3Amain)
[![Tests](https://github.com/anmcarrow/prestic-ng/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/anmcarrow/prestic-ng/actions/workflows/ci.yml?query=branch%3Amain)
[![Dependency security](https://github.com/anmcarrow/prestic-ng/actions/workflows/security.yml/badge.svg?branch=main)](https://github.com/anmcarrow/prestic-ng/actions/workflows/security.yml?query=branch%3Amain)

PRestic is a CLI/TUI/GUI profile manager and task scheduler for [Restic](https://restic.net/).
It runs Restic as a separate processes, supports INI configuration and profile
inheritance, and provides a system tray and a local snapshot browser.

It's remove the most notorious restic "problem" – the lack of backup orchestration in a simple efficient way. 
And it's built as a minimalistic single node drop-in backuper only. So if you need a more "production" and elaborated solution, 
it's probably better to use something like [backrest](https://github.com/garethgeorge/backrest)

## Who Prestic Is For
- For VDS/VPS administrators who tried to replace a bunch of restic-related cronjobs with one simple tool.
- For the same advanced users who prefer to use the same range tools on all of their systems, both server and desktop.  
- For terminal enjoyers, who prefer to use text interfaces on every of their OS.

![](./docs/images/screenshot_gui.png)

![](./docs/images/screenshot_tui.png)

## Requirements and installation

- Python 3.12 or newer.
- [Restic](https://restic.readthedocs.io/en/stable/020_installation.html)
  available on `PATH`, configured with `executable`, or installed by PRestic.
- A supported system tray and keyring backend for the respective optional
  features. On Linux, tray support may require an AppIndicator package such as
  `gir1.2-appindicator3-0.1`.

To download the source and install the package manually from the `dev` branch:

```sh
git clone --branch dev --single-branch https://github.com/anmcarrow/prestic-ng.git
cd prestic-ng
python -m pip install .
```

Install the development branch from GitHub:

```sh
python -m pip install "git+https://github.com/anmcarrow/prestic-ng.git@dev"
```

Install from PyPI:

```sh
python -m pip install prestic-ng
```

It is not necessary to install Restic into the Python environment. Run
`prestic --install-restic` to download the latest stable official release into
the current PRestic data directory's `bin` folder without administrator rights.
The installer checks the downloaded archive against the release's SHA-256
checksum; it does not verify the checksum file's signature. Availability
depends on the official release for the operating system and architecture.
Installing again replaces PRestic's managed binary but does not update or
modify a system Restic installation.

PRestic uses Restic from `PATH` first and its managed binary if the default
`restic` executable is not on `PATH`. Explicitly configured executables are
preserved. PRestic warns when Restic is absent from `PATH` even if a managed
or custom executable is available; installation does not change `PATH`.
The managed binary belongs to the selected `--data-dir`/`PRESTIC_HOME` and
user; services using another account or data directory need their own
installation or an accessible configured executable.

### FreeBSD and Amazon Linux

Basic headless operation has been verified on FreeBSD 14.3 and Amazon Linux
2023 (ARM64): installation, tests, local backup and restore, and service task
control. The graphical tray and interactive TUI have not been verified there.
Python 3.12 or newer is required; Amazon Linux 2023's default Python 3.9 is
insufficient. Install `python3.12` and `python3.12-pip` separately. On FreeBSD,
Pillow may need `jpeg-turbo` and a compiler when installing from PyPI.

The source checkout includes headless service installers. Install Restic
separately and prepare a configuration file and repository first. The service
account needs access to the backup sources, repository and credentials; use
absolute paths and protect password files separately. The installers do not
initialize repositories or install system packages.

On Amazon Linux 2023, using systemd:

```sh
sudo bash scripts/deploy-systemd.sh install --version 0.2.0 --config /path/to/config.ini
sudo systemctl status prestic
sudo journalctl -u prestic
```

On FreeBSD, using rc.d and `daemon(8)`:

```sh
sudo sh scripts/deploy-freebsd.sh install --version 0.2.0 --config /path/to/config.ini
sudo service prestic status
sudo service prestic restart
```

Both helpers support `--dry-run`, `--yes`, `--python PATH`, and `--wheel PATH`
for a locally built wheel of the specified version. FreeBSD uses the `prestic`
account, `/usr/local/etc/prestic/config.ini`, `/var/db/prestic`, and the
root-readable `/var/log/prestic-service.log`. Its service is enabled at boot
and supervised by `daemon`; logs can contain sensitive data. Configure Restic
proxy environment variables in the profile when needed. The service runs
without a tray or web interface.

Remove a deployment with `sudo bash scripts/deploy-systemd.sh remove` or
`sudo sh scripts/deploy-freebsd.sh remove`. Both preserve configuration, state,
the service account and backups. The FreeBSD helper has no in-place upgrade:
remove and reinstall with the new version, passing the existing configuration
as `--config /usr/local/etc/prestic/config.ini`. Review service permissions
and test recovery before relying on any deployment.

## Configuration

The default configuration file is `~/.prestic/config.ini`, or
`%APPDATA%\prestic\config.ini` on Windows when `APPDATA` is available. Use
`-c PATH` to select a different configuration file.

For example:

```ini
[DEFAULT]
keep_journals = 14d

[repository]
repository = /path/to/restic-repository
password-file = /path/to/private-password-file

[documents]
inherit = repository
description = Documents backup
command = backup
args =
    /path/to/Documents
    --exclude=*.tmp
schedule = daily at 02:00
required-paths = /path/to/Documents
last_journals = 14
```

Replace the example paths and prepare the password file and Restic repository
before scheduling backups. For a new, empty repository, after checking the
configured location and credentials, initialize it with
`prestic -p repository init`.

`command` and `args` specify the default Restic invocation. Lists may span
multiple indented lines. A scheduled task needs both a command and a repository.
Profiles can inherit settings; `env.NAME` sets an environment variable for
Restic and `flag.NAME` supplies a global Restic flag.

Other supported settings include `password`, `password-command`,
`password-keyring`, `executable`, `notifications`, `verbose`, `option`,
`cache-dir`, `limit-upload`, `limit-download`, `webui-timeout`,
`required-paths`, `required-mountpoints`, `required-markers`, and
`stale-after`, `retry-attempts`, `retry-delay`, `idle-timeout`, and
`retention-policy`. Set
`stale-after` to a duration such as `7d` or `12h` to mark a backup stale; it is
disabled when omitted or set to `0`. `missed-run-window` controls how long an
overdue scheduled run remains eligible; it defaults to `24h`, and `0` allows a
single catch-up run regardless of age.
`notifications` controls desktop notifications. External notification events
are selected with `notification-events` (`success`, `partial`, `error`, and
`stale`); webhook, SMTP, and sendmail destinations are configured separately.
Webhook requests use the system-configured HTTP proxy, accept HTTP or HTTPS
URLs, and do not follow redirects. SMTP uses STARTTLS by default; SMTP
authentication requires TLS. Passwords and webhook bearer tokens are read from
the system keyring, not the profile file.
For implicit-TLS SMTP, set `smtp-ssl = true` and
`smtp-starttls = false`.
Use `required-paths`, `required-mountpoints`, and `required-markers` to validate
backup sources before Restic starts. These checks are opt-in and do not add
paths to the Restic command; list the same sources in `args` as needed. A
missing or inaccessible required path, unmounted directory, or missing marker
fails the backup instead of silently archiving an empty mount directory.
Configured required sources are all mandatory; PRestic does not silently skip
optional sources.
Backups retry up to five times for recognized transient network errors only.
`retry-attempts` defaults to `5` (set `0` to disable retries), and
`retry-delay` sets the initial exponential backoff in seconds (default `10`,
capped at `120`). Partial backups, authentication or configuration failures,
checks and user cancellations are not retried. `idle-timeout` defaults to
`30m` and limits silence between Restic output lines during backups; it is not
an overall runtime limit. Set it to `0` to disable the timeout. A valid backup
that produces no output for longer than this interval can be terminated.
Stopping the service requests graceful termination of the Restic process tree
and force-terminates remaining processes after `30` seconds.
`cpu-priority` is applied on Windows. The currently declared `io-priority`
and `wait-for-lock` settings do not have an implementation; use appropriate
Restic arguments where applicable.

For example, configure a webhook and an authenticated SMTP destination with:

```ini
[documents]
notification-events = success partial error stale
webhook-url = https://hooks.example.test/backup
webhook-keyring = backup-webhook-token
notification-email-from = prestic@example.test
notification-email-to = ops@example.test
smtp-host = mail.example.test
smtp-username = prestic
smtp-password-keyring = backup-smtp-password
```

Store keyring entries with `prestic --keyring set backup-webhook-token` and
`prestic --keyring set backup-smtp-password`. Alternatively, configure
`sendmail-command` as an argument list and omit the SMTP settings. Notification
delivery failures are logged without exposing message contents or credentials.

Schedules include `daily at 02:00`, `weekly at 02:00`, `monthly at 02:00`,
`mon,tue at 02:00`, and `hourly`. Invalid expressions fail during config load.
Schedules use local wall-clock time: repeated times during the autumn DST
transition run once at their first occurrence, while nonexistent spring
transition times are skipped. After sleep or downtime, each task runs at most
once if its scheduled time is within `missed-run-window`; older missed runs are
skipped rather than replayed. The scheduler runs while the service is running.

## Usage

```sh
# Run the default command from a profile
prestic -p documents

# Override it with a Restic command and arguments
prestic -p repository snapshots
prestic -p repository -- snapshots --json

# Start the scheduler and local web interface
prestic --service

# Start the service through the GUI entry point
prestic-gui

# Show task status and backup freshness without starting the service
prestic --status

# Emit the same status in machine-readable JSON
prestic --status-json

# Install or update PRestic's managed Restic binary
prestic --install-restic
```

The `--` separator lets Restic options pass through the PRestic argument
parser. The service attempts to initialize a tray icon when its dependencies
and a desktop environment are available. If tray initialization fails, the
scheduler and web server can still run.

In the TUI, `r`, `s`, and `u` run, stop, and unlock the selected task.
Press `i` to install Restic; the tray menu also has an **Install Restic** action.
Both download in the background and report the result. The TUI header and tray
warn if Restic is not on `PATH`; existing services must be upgraded and
restarted before they can use the managed binary.
The tray's task menu provides the same actions. Unlock runs `restic unlock`
for the selected profile, removing only stale repository locks; it does not
use `--remove-all`. It waits behind active service tasks and is rejected if
the selected task is already running or queued. Unlock results and their
separate private log are shown in the task details or tray menu; backup
history and scheduling are unchanged. These controls require a running
service and do not force removal of locks belonging to other active clients.

The TUI header summarizes running, failed, warning, stale and never-backed-up
tasks. Task details show an estimated next scheduled run and the configured
source checks. Source checks run as the TUI user, not necessarily the service
account; repository access and credentials are not checked. A successful
source check is not a guarantee that a backup will succeed.

Press `h` for the selected task's run history and Enter to open a recorded
run's log. Press `m` for maintenance of the selected profile's repository:
`check`, `check --read-data-subset`, `forget --dry-run`, or `forget --prune`. Select an action and press Enter to queue it
through the service; `l` opens its latest log and `s` requests cancellation.
The lower panel follows the latest output for the selected maintenance action.
Select either check and press `h` to view its separate history and open its
recorded logs. Check results do not update backup history or successful-backup
time.

Data checks require an explicit `check-data-subset`, for example `5%`, `1/10`,
or `2G`. `100%` explicitly reads all data and can be expensive. Metadata and
data checks can be scheduled independently:

```ini
check-schedule = daily at 02:00
check-data-schedule = weekly at 03:00
check-data-subset = 5%
check-notification-events = metadata-failed data-failed
```

Both schedules and check notification events must be set directly in the
profile; they are not inherited from `[DEFAULT]` or another profile. Checks
are not scheduled and external check notifications are not sent by default.
When explicitly enabled, check events use the existing email/webhook settings;
supported events are `metadata-success`, `metadata-failed`,
`metadata-cancelled`, `data-success`, `data-failed`, and `data-cancelled`.
Notifications do not include Restic output. Interrupted checks are recorded
on service restart but do not trigger external notifications. Missed checks
more than 60 seconds late are skipped, as are all missed checks on restart;
failures are not retried until the next occurrence. Each check history retains
up to 50 entries; log rotation may remove older referenced logs.

The preview requires an explicit `retention-policy` in the selected profile, for
example `retention-policy = --keep-daily 7 --keep-weekly 4 --keep-monthly 12`.
Supported options are `--keep-last`, `--keep-hourly`, `--keep-daily`,
`--keep-weekly`, `--keep-monthly`, and `--keep-yearly`, each with a positive
integer. The policy is inherited like other profile settings. Without it,
the preview is disabled. Without a group configuration the preview includes
all groups considered by Restic. To preview one exact group, configure all
three settings, for example:

```ini
retention-host = backup-host
retention-paths = "/data/projects" "/data/photos"
retention-tags = personal daily
```

Paths and tags must match the complete sets recorded in the snapshot; an empty
`retention-tags =` matches only snapshots without tags. The preview does not
delete snapshots. To prune, first run and open the exact-group preview with `l`,
then select `forget --prune` and explicitly confirm. The service repeats the
preview and aborts if the result or configuration changed. It passes only the
reviewed snapshot IDs to Restic, with a limit of 256 removals per operation;
adjust the policy in stages if it selects more. Prune reclaims unreferenced data across the
repository and interruption can leave an operation partly completed.

The repeat preview and deletion are separate Restic commands: another client
can change the repository between them. Avoid concurrent repository changes
during maintenance. These controls do not restrict separately configured
Restic commands from deleting data.
The service validates the target and policy before queuing and before execution; if they
change while queued, the service drops the request and logs a warning.
Pruning is also rejected if the loaded configuration file changes or becomes
unavailable; restart the service after configuration changes.
Maintenance has separate status and logs and does not change backup history
or scheduling.

Automatic pruning is disabled unless `prune-schedule` is set directly in the
profile, for example `prune-schedule = weekly at 03:00`. It is not inherited
from `[DEFAULT]` or another profile. It also requires the explicit retention
policy and exact group above. This setting authorizes automatic deletion: the
service previews and rechecks the group before removing snapshot IDs, without
interactive confirmation. While running, the service skips occurrences more
than 60 seconds late; on restart it skips all missed occurrences. Failures are
not retried until the next scheduled occurrence.
Restart the service after upgrading to enable the maintenance controls.
Run history is retained
in the private status file for the most recent 50 runs per task; older state
files can show their last recorded run, but cannot reconstruct earlier history.
Logs may be removed independently by the configured log retention policy.

For a supported system keyring, store a password with
`prestic --keyring set NAME`, then set `password-keyring = NAME` in the
profile. Alternatively use Restic's password file or password command
settings. Protect password and configuration files separately; do not put
passwords in command arguments or shared configuration.

## Local web interface

While the service is running, the interface is available at
`http://127.0.0.1:8711/`. It lists profiles and snapshots, browses snapshot
contents, downloads files, shows differences between snapshots, and displays
live task activity, last completed runs and backup freshness.

**The interface has no authentication.** Other users and processes on the
same machine can access it with the permissions of PRestic. Do not expose it
through a network proxy. Host and Origin checks do not authenticate local
users.

Web UI Restic operations stop after 1800 seconds without output by default;
active transfers have no overall time limit. Set `webui-timeout` in a profile
to another number of seconds, or `0` to disable this inactivity timeout. A
timeout during a download interrupts the response. The timeout terminates the
direct Restic process; independently running child processes may remain.

## Local files and logs

PRestic stores task state and logs in its data directory. On POSIX, it
restricts its own data and log directories to `0700` and status and log files
to `0600`. Existing symbolic links remain supported: permissions of a linked
directory itself are not changed, so protect its target and parent directories.
Linked status and log files are written through the link and their target file
permissions are restricted. Hard-linked status and log files are rejected on
POSIX. On Windows, access depends on ACLs.

The status file keeps an active run, the latest completed run and the last
successful full backup separately. A Restic backup exit code of 3 is recorded
as partial; checks, other commands and `backup --dry-run` do not advance the
successful-backup timestamp. If startup finds a leftover running marker, it
records the run as interrupted and clears the saved PID without signaling that
process.

Task logs may contain complete Restic output, including sensitive data. Protect
them and their backups accordingly. If a private log cannot be opened or
written, Restic output is not redirected to desktop notifications or ordinary
diagnostics. Journal rotation is configured globally in `[DEFAULT]` or per
profile. `keep_journals` keeps files by age (`1d`, `14d`, `1w`, `6m`); `m`
means 30-day months here, unlike the minute unit in other duration settings.
`last_journals` keeps the specified positive number of files. The two options
are mutually exclusive: the last one in a section wins, and profile settings
override inherited and global settings. The default is `keep_journals = 14d`.
The older `prune-logs-after` setting remains supported as a number of days and
participates in the same precedence rules.

The limit applies jointly to each task's backup, unlock and maintenance
logs, including failed runs. Rotation runs at service startup, daily and after
each operation; active logs are protected. History entries can outlive their
log files. This does **not** remove Restic snapshots or rotate system service
logs, which are managed separately by the operating system.

## Development and distribution

`uv.lock` fixes the dependency graph used by CI. With
[uv](https://docs.astral.sh/uv/) installed:

```sh
uv sync --locked
uv run --locked python -B -m unittest discover -s tests -q
uv build
uvx --from twine==7.0.0 twine check --strict dist/*
```

The package-build workflow validates both distributions and smoke-tests the
installed wheel. The test workflow runs on Linux, macOS, Windows, FreeBSD 14.3
(VM), and Amazon Linux 2023 (container); FreeBSD and Amazon Linux use x86-64
and ARM64 guests. FreeBSD CI also exercises rc.d
installation; the Amazon Linux container does not exercise systemd. The
dependency-security workflow scans the locked dependencies on pushes, pull
requests and weekly. Normal pip installations resolve the version ranges in
`pyproject.toml`; they do not consume `uv.lock`.

Update the lock with `uv lock --upgrade` and review changes. For architecture,
release preparation and limitations, see the
[development documentation](https://github.com/anmcarrow/prestic-ng/blob/dev/docs/development.md).

## License

[MIT](https://github.com/anmcarrow/prestic-ng/blob/dev/LICENSE).

## Changelog

### 0.2.0

- Adds a TUI with task status and readiness, estimated next runs, live logs,
  run history, and run, stop and unlock controls.
- Adds repository maintenance from the TUI with `check` and confirmed
  `forget --prune`, an explicit `retention-policy`, and separate live logs.
- Adds stale-lock unlock controls to the tray menu.
- Adds deployment scripts and service support for systemd and FreeBSD, with
  CI coverage for FreeBSD and Amazon Linux on x86-64 and ARM64.
- Temporarily excludes Pillow 13.0.0's CVE-2026-137940 from the dependency
  scan until 2027-01-22; no fixed Pillow release is available, and PRestic
  does not use the affected ImageMath operations.

### 0.1.2

- Tracks each task's active and completed result separately from the last
  successful full backup; exposes backup freshness and machine-readable
  `--status-json` output.
- Adds configurable external success, partial, error, and stale notifications
  through webhooks, SMTP, or sendmail.
- Hardens scheduled-run handling across missed runs and daylight-saving
  transitions, and validates configured required source paths, mountpoints,
  and marker files before backup.
- Retries recognized transient network failures with capped exponential
  backoff; adds backup output-inactivity timeouts and process-tree cancellation
  during service shutdown.

### 0.1.0

- Published version 0.1.0 of the `prestic-ng` Python distribution to PyPI using
  GitHub OIDC; the release workflow validates and smoke-tests wheel and source
  distributions before publishing.
- Documents the feature baseline: inherited Restic profiles, scheduled backup
  tasks, CLI passthrough, optional system-tray controls and a local interface
  for browsing snapshots, downloading files and comparing snapshots.
- Includes OS keyring, password-file and password-command integrations, plus
  hardened local state, task logs, web output and download headers.
- CI tests Linux, macOS and Windows on Python 3.12 and 3.13; Trivy scans the
  locked dependency graph.
