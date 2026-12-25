#!/usr/bin/env python3
""" Prestic is a profile manager and task scheduler for restic """

import logging
import os
import shlex
import sys
import stat
import time
import mimetypes
import json
import hashlib
import html
import urllib.parse
import re
import shutil
import signal
import tempfile
import errno
import smtplib
import ssl
import subprocess
import uuid
from argparse import ArgumentParser
from configparser import ConfigParser, Error as ConfigParserError
from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
from email.message import EmailMessage
from getpass import getpass
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler
from io import StringIO, BytesIO
from math import floor, ceil, isfinite
from pathlib import Path, PurePosixPath
from queue import Empty, Full, Queue
from subprocess import Popen, PIPE, STDOUT
from socketserver import TCPServer
from threading import Event, Lock, Thread
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from base64 import b64decode

from .restic_install import ResticInstallError, install_restic, managed_restic, restic_on_path

try:
    import keyring
except:
    keyring = None


PROG_NAME = "prestic"
PROG_ICON_PATH = Path(__file__).parent / "icon.png"
PROG_BUILD = "$Format:%h$"
_RUN_HISTORY_LIMIT = 50
_JOURNAL_OPTIONS = ("keep_journals", "last_journals", "prune-logs-after")
_DEFAULT_JOURNAL_AGE = 14 * 86400
_PRUNE_SCHEDULE_WINDOW = 60
_CHECK_SCHEDULE_WINDOW = 60
_MAINTENANCE_SCHEDULES = {
    "prune-schedule": "next_prune_run",
    "check-schedule": "next_check_run",
    "check-data-schedule": "next_check_data_run",
}
_NONINHERITED_OPTIONS = {*_MAINTENANCE_SCHEDULES, "check-notification-events"}
_CHECK_OPERATIONS = {"maintenance_check": "metadata", "maintenance_check_data": "data"}
_CHECK_NOTIFICATION_EVENTS = {
    f"{kind}-{result}" for kind in ("metadata", "data")
    for result in ("success", "failed", "cancelled")
}


def _read_run_history(section, key="run_history"):
    if not section:
        return []
    try:
        history = json.loads(section.get(key, "[]", raw=True))
    except (TypeError, ValueError):
        return []
    if not isinstance(history, list):
        return []
    return [entry for entry in history if isinstance(entry, dict)][-_RUN_HISTORY_LIMIT:]


def _encode_run_history(history):
    return json.dumps(history[-_RUN_HISTORY_LIMIT:], separators=(",", ":")).replace("%", "\\u0025")


def _parse_schedule(schedule):
    value = str(schedule).strip().lower()
    if not value:
        raise ValueError("schedule cannot be empty")

    parts = value.replace(",", " ").split()
    if "at" in parts:
        at_index = parts.index("at")
        if parts.count("at") != 1 or at_index == 0 or at_index != len(parts) - 2:
            raise ValueError(f"invalid schedule {schedule!r}")
        parts.remove("at")

    frequencies = {"daily", "weekly", "monthly", "hourly"}
    weekdays = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
    selected_frequencies = [part for part in parts if part in frequencies]
    selected_weekdays = [weekdays[part] for part in parts if part in weekdays]
    times = [part for part in parts if re.fullmatch(r"(?:\*|\d{1,2}):\d{1,2}", part)]
    known = frequencies | set(weekdays) | set(times)
    if len(selected_frequencies) > 1 or len(times) > 1 or any(part not in known for part in parts):
        raise ValueError(f"invalid schedule {schedule!r}")

    frequency = selected_frequencies[0] if selected_frequencies else None
    has_weekdays = bool(selected_weekdays)
    if frequency in {"daily", "monthly", "hourly"} and has_weekdays:
        raise ValueError(f"schedule {schedule!r} combines incompatible selectors")
    if frequency == "hourly" and times:
        raise ValueError(f"schedule {schedule!r} cannot combine hourly with a time")

    minute = 0
    hour = 0 if not times else None
    if times:
        hour_text, minute_text = times[0].split(":")
        minute = int(minute_text)
        if minute > 59:
            raise ValueError(f"invalid time in schedule {schedule!r}")
        if hour_text != "*":
            hour = int(hour_text)
            if hour > 23:
                raise ValueError(f"invalid time in schedule {schedule!r}")

    if hour is None:
        if frequency in {"daily", "weekly", "monthly"}:
            raise ValueError(f"schedule {schedule!r} requires a fixed hour")
        return {"kind": "hourly", "minute": minute, "weekdays": set(selected_weekdays)}

    if frequency == "hourly":
        return {"kind": "hourly", "minute": 0, "weekdays": set()}
    if frequency == "weekly" or has_weekdays:
        selected_weekdays = selected_weekdays or [0]
        kind = "weekly"
    elif frequency == "monthly":
        kind = "monthly"
    else:
        kind = "daily"
    return {
        "kind": kind,
        "hour": hour,
        "minute": minute,
        "weekdays": set(selected_weekdays),
    }


def _local_wall_timestamps(candidate):
    timestamps = set()
    for daylight_saving in (0, 1):
        try:
            timestamp = time.mktime((*candidate.timetuple()[:8], daylight_saving))
            if datetime.fromtimestamp(timestamp) == candidate:
                timestamps.add(timestamp)
        except (OverflowError, OSError, ValueError):
            continue
    return sorted(timestamps)


def _local_wall_time_exists(candidate):
    return bool(_local_wall_timestamps(candidate))


class SourcePreconditionError(Exception):
    """A required backup source is missing or unavailable."""


def _retention_args(policy):
    allowed = {
        "--keep-last", "--keep-hourly", "--keep-daily", "--keep-weekly",
        "--keep-monthly", "--keep-yearly",
    }
    arguments = []
    tokens = iter(policy)
    for token in tokens:
        if not isinstance(token, str):
            raise ValueError("retention policy options must be strings")
        flag, separator, value = token.partition("=")
        if flag not in allowed:
            raise ValueError(f"unsupported retention policy option: {flag}")
        if not separator:
            value = next(tokens, "")
        if not isinstance(value, str) or not value.isascii() or not value.isdigit() or int(value) < 1:
            raise ValueError(f"retention option {flag} requires a positive integer")
        arguments.extend([flag, value])
    return arguments


def _check_data_subset(value):
    if not isinstance(value, str) or not value.isascii():
        raise ValueError("Invalid check data subset")
    value = value.strip()
    if not value:
        return ""
    fraction = re.fullmatch(r"([1-9][0-9]*)/([1-9][0-9]*)", value)
    if fraction and int(fraction[1]) <= int(fraction[2]):
        return value
    percent = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)%", value)
    if percent and 0 < Decimal(percent[1]) <= 100:
        return value
    if re.fullmatch(r"[1-9][0-9]*[kKmMgGtT]?", value):
        return value
    raise ValueError("Check data subset must be a positive size, percentage, or n/t")


def _retention_group(task):
    keys = ("retention-host", "retention-paths", "retention-tags")
    defined = [task.is_defined(key) for key in keys]
    if not any(defined):
        return None
    if not all(defined):
        raise ValueError("Retention group requires host, paths, and tags (which may be empty)")
    host, paths, tags = (task[key] for key in keys)
    if not isinstance(host, str) or not host.strip():
        raise ValueError("Retention group host must not be empty")
    for label, items in (("paths", paths), ("tags", tags)):
        if not isinstance(items, list) or any(not isinstance(item, str) or not item for item in items):
            raise ValueError(f"Invalid retention group {label}")
        if len(set(items)) != len(items):
            raise ValueError(f"Duplicate retention group {label}")
    if not paths:
        raise ValueError("Retention group paths must not be empty")
    return host, sorted(paths), sorted(tags)


def _retention_group_preview(output, group):
    entries = json.load(output)
    if not isinstance(entries, list):
        raise ValueError("Invalid Restic preview")
    host, paths, tags = group
    matching = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Invalid Restic preview group")
        entry_paths, entry_tags = entry.get("paths"), entry.get("tags") or []
        if (not isinstance(entry_paths, list) or not isinstance(entry_tags, list)
                or any(not isinstance(item, str) for item in [*entry_paths, *entry_tags])):
            raise ValueError("Invalid Restic preview group")
        if entry.get("host") == host and sorted(entry_paths) == paths and sorted(entry_tags) == tags:
            matching.append(entry)
    if len(matching) > 1:
        raise ValueError("Multiple matching Restic preview groups")
    lines = [
        "Retention preview for exact snapshot group",
        f"Host: {json.dumps(host, ensure_ascii=True)}",
        f"Paths: {json.dumps(paths, ensure_ascii=True)}",
        f"Tags: {json.dumps(tags, ensure_ascii=True)}",
    ]
    if not matching:
        return "\n".join([*lines, "No matching snapshots.", ""]), []
    seen = set()
    removals = []
    for key in ("keep", "remove"):
        snapshots = matching[0].get(key) or []
        if not isinstance(snapshots, list):
            raise ValueError("Invalid Restic preview snapshots")
        lines.append(f"{key.title()}: {len(snapshots)}")
        ids = []
        for snapshot in snapshots:
            if (not isinstance(snapshot, dict) or not isinstance(snapshot.get("id"), str)
                    or not re.fullmatch(r"[0-9a-f]{64}", snapshot["id"])):
                raise ValueError("Invalid Restic preview snapshot")
            snapshot_paths, snapshot_tags = snapshot.get("paths"), snapshot.get("tags") or []
            if (not isinstance(snapshot_paths, list) or not isinstance(snapshot_tags, list)
                    or any(not isinstance(item, str) for item in [*snapshot_paths, *snapshot_tags])
                    or snapshot.get("hostname") != host
                    or sorted(snapshot_paths) != paths or sorted(snapshot_tags) != tags
                    or snapshot["id"] in seen):
                raise ValueError("Snapshot does not match retention group")
            seen.add(snapshot["id"])
            ids.append(snapshot["id"])
        ids.sort()
        lines.extend(f"  {snapshot_id}" for snapshot_id in ids)
        if key == "keep":
            kept = ids
        else:
            removals = ids
    if removals and not kept:
        raise ValueError("Refusing to remove every snapshot in the group")
    return "\n".join([*lines, ""]), removals


def _render_retention_group_preview(output, group):
    return _retention_group_preview(output, group)[0]


if sys.platform == "win32" and os.getenv("APPDATA") and Path(os.environ["APPDATA"]).exists():
    _DEFAULT_PROG_HOME = Path(os.environ["APPDATA"]).joinpath(PROG_NAME)
else:
    _DEFAULT_PROG_HOME = Path.home().joinpath("." + PROG_NAME)
PROG_HOME = Path(os.environ.get("PRESTIC_HOME", _DEFAULT_PROG_HOME)).expanduser()


class Profile:
    _options = [
        # (key, datatype, remap, default)
        ("inherit", "list", None, []),
        ("description", "str", None, "no description"),
        ("repository", "str", "flag.repo", None),
        ("password", "str", "env.RESTIC_PASSWORD", None),
        ("password-command", "str", "env.RESTIC_PASSWORD_COMMAND", None),
        ("password-file", "str", "env.RESTIC_PASSWORD_FILE", None),
        ("password-keyring", "str", None, None),
        ("executable", "list", None, ["restic"]),
        ("command", "list", None, []),
        ("args", "list", None, []),
        ("retention-policy", "list", None, []),
        ("retention-host", "str", None, None),
        ("retention-paths", "list", None, []),
        ("retention-tags", "list", None, []),
        ("prune-schedule", "str", None, None),
        ("check-schedule", "str", None, None),
        ("check-data-schedule", "str", None, None),
        ("check-data-subset", "str", None, None),
        ("check-notification-events", "list", None, []),
        ("keep_journals", "journal-duration", None, None),
        ("last_journals", "journal-count", None, None),
        ("prune-logs-after", "journal-days", None, None),
        ("schedule", "str", None, None),
        ("missed-run-window", "duration", None, None),
        ("required-paths", "list", None, []),
        ("required-mountpoints", "list", None, []),
        ("required-markers", "list", None, []),
        ("retry-attempts", "int", None, 5),
        ("retry-delay", "int", None, 10),
        ("idle-timeout", "duration", None, 1800),
        ("stale-after", "duration", None, None),
        ("notifications", "bool", None, True),
        ("notification-events", "list", None, ["success", "partial", "error", "stale"]),
        ("notification-email-from", "str", None, None),
        ("notification-email-to", "list", None, []),
        ("sendmail-command", "list", None, []),
        ("smtp-host", "str", None, None),
        ("smtp-port", "int", None, 587),
        ("smtp-starttls", "bool", None, True),
        ("smtp-ssl", "bool", None, False),
        ("smtp-username", "str", None, None),
        ("smtp-password-keyring", "str", None, None),
        ("webhook-url", "str", None, None),
        ("webhook-keyring", "str", None, None),
        ("notification-timeout", "int", None, 10),
        ("wait-for-lock", "str", None, None),
        ("webui-timeout", "str", None, "1800"),
        ("cpu-priority", "str", None, None),
        ("io-priority", "str", None, None),
        ("limit-upload", "size", None, None),
        ("limit-download", "size", None, None),
        ("verbose", "int", "flag.verbose", None),
        ("option", "list", "flag.option", None),
        ("cache-dir", "str", "env.RESTIC_CACHE_DIR", None),
    ]
    # Break down _options for easier access
    _keymap = {key: remap or key for key, datatype, remap, default in _options}
    _types = {remap or key: datatype for key, datatype, remap, default in _options}
    _defaults = {remap or key: default for key, datatype, remap, default in _options}

    def __init__(self, name, properties={}):
        self._properties = {"name": name}
        self._parents = []
        self.last_run = None
        self.next_run = None
        self.next_prune_run = None
        self.next_check_run = None
        self.next_check_data_run = None

        for key in properties:
            self[key] = properties[key]

    def __getattr__(self, name):
        return self[name]

    def __getitem__(self, key):
        key = self._keymap.get(key, key)
        return self._properties.get(key, self._defaults.get(key))

    def __setitem__(self, key, value):
        key = self._keymap.get(key, key)
        datatype = self._types.get(key)
        if key in _MAINTENANCE_SCHEDULES:
            try:
                _parse_schedule(str(value))
            except ValueError as error:
                raise ValueError(f"invalid {key} for profile {self.name}: {error}") from error
        if key == "check-data-subset":
            value = _check_data_subset(value)
        if key in _JOURNAL_OPTIONS:
            if datatype == "journal-duration":
                if isinstance(value, int):
                    parsed = value
                else:
                    match = re.fullmatch(r"\s*([0-9]+)\s*([dwm])\s*", str(value).lower())
                    if not match:
                        raise ValueError("keep_journals requires a positive duration in d, w or m")
                    parsed = int(match.group(1)) * {"d": 86400, "w": 604800, "m": 2592000}[match.group(2)]
            else:
                text = str(value).strip()
                if not text.isascii() or not text.isdigit():
                    raise ValueError(f"{key} requires a positive integer")
                parsed = int(text)
            if parsed <= 0:
                raise ValueError(f"{key} must be greater than zero")
            for other in _JOURNAL_OPTIONS:
                self._properties.pop(other, None)
            self._properties[key] = parsed
        elif datatype == "list":
            items = shlex.split(value) if type(value) is str else list(value)
            if key == "retention-policy":
                items = _retention_args(items)
            if key == "check-notification-events" and not set(items) <= _CHECK_NOTIFICATION_EVENTS:
                raise ValueError("Invalid check notification event")
            self._properties[key] = items
        elif datatype == "bool":
            self._properties[key] = value in [True, "true", "on", "yes", "1"]
        elif datatype == "size":  # if unit is not specified, KB is assumed.
            self._properties[key] = int(value) if str(value).isnumeric() else (parse_size(value) / 1024)
        elif datatype == "duration":
            self._properties[key] = parse_duration(value)
        elif datatype == "int":
            value = int(value)
            if key == "retry-attempts" and value < 0:
                raise ValueError("retry-attempts must be non-negative")
            if key == "retry-attempts" and value > 5:
                raise ValueError("retry-attempts must not exceed 5")
            if key == "retry-delay" and value < 1:
                raise ValueError("retry-delay must be greater than zero")
            self._properties[key] = value
        else:  # if datatype == "str":
            self._properties[key] = str(value)
        if key == "schedule" or key in _MAINTENANCE_SCHEDULES:
            try:
                next_run = self.find_next_run(schedule=self[key])
            except ValueError as error:
                raise ValueError(
                    f"invalid {key} for profile {self.name}: {error}"
                ) from error
            if key == "schedule":
                self.next_run = next_run
            else:
                setattr(self, _MAINTENANCE_SCHEDULES[key], next_run)

    def is_defined(self, key):
        return self._keymap.get(key, key) in self._properties

    def inherit(self, profile):
        for key, value in profile._properties.items():
            if key in _NONINHERITED_OPTIONS:
                continue
            if key in _JOURNAL_OPTIONS and any(self.is_defined(option) for option in _JOURNAL_OPTIONS):
                continue
            if not self.is_defined(key) and profile.is_defined(key):
                self[key] = deepcopy(value)
        self._parents.append([profile.name, profile._parents])

    def find_next_run(self, from_time=None, *, schedule=None):
        schedule = self.schedule if schedule is None else schedule
        if schedule:
            reference = from_time or datetime.now()
            spec = _parse_schedule(schedule)
            if spec["kind"] == "hourly":
                candidate = reference.replace(
                    minute=spec["minute"],
                    second=0,
                    microsecond=0,
                )
                if candidate <= reference:
                    candidate += timedelta(hours=1)
                for _ in range(24 * 8):
                    if (
                        (not spec["weekdays"] or candidate.weekday() in spec["weekdays"])
                        and _local_wall_time_exists(candidate)
                    ):
                        return candidate
                    candidate += timedelta(hours=1)
            else:
                for day_offset in range(366):
                    current_date = reference.date() + timedelta(days=day_offset)
                    if spec["kind"] == "weekly" and current_date.weekday() not in spec["weekdays"]:
                        continue
                    if spec["kind"] == "monthly" and current_date.day != 1:
                        continue
                    candidate = datetime(
                        current_date.year,
                        current_date.month,
                        current_date.day,
                        spec["hour"],
                        spec["minute"],
                    )
                    if candidate > reference and _local_wall_time_exists(candidate):
                        return candidate

        return None

    def set_last_run(self, last_run=None):
        self.last_run = last_run or datetime.now()
        self.next_run = self.find_next_run(self.last_run)

    def validate_sources(self):
        def check_path(value, description, *, marker=False):
            path = Path(value)
            try:
                info = path.stat()
            except OSError as error:
                raise SourcePreconditionError(
                    f"Required {description} is unavailable: {path}"
                ) from error

            if marker and not stat.S_ISREG(info.st_mode):
                raise SourcePreconditionError(f"Required marker is not a file: {path}")
            access = os.R_OK | (os.X_OK if stat.S_ISDIR(info.st_mode) else 0)
            if not os.access(path, access):
                raise SourcePreconditionError(f"Required {description} is not accessible: {path}")
            return info

        for path in self["required-paths"]:
            check_path(path, "source path")

        for path in self["required-mountpoints"]:
            info = check_path(path, "mountpoint")
            if not stat.S_ISDIR(info.st_mode) or not os.path.ismount(path):
                raise SourcePreconditionError(f"Required mountpoint is not mounted: {path}")

        for path in self["required-markers"]:
            check_path(path, "marker", marker=True)

    def get_command(self, cmd_args=[]):
        args = [*self["executable"]]
        env = {}

        for key in self._properties:  # and defaults?
            if key.startswith("env."):
                env[key[4:]] = self[key]
            elif key.startswith("flag."):
                values = self[key] if type(self[key]) is list else [self[key]]
                for val in values:
                    if type(val) is bool and val:
                        args += [f"--{key[5:]}"]
                    elif type(val) is str:
                        args += [f"--{key[5:]}={val}"] if val.isalnum() else [f"--{key[5:]}", val]

        if self["password-keyring"]:
            username = shlex.quote(self["password-keyring"])
            python = shlex.quote(sys.executable)
            env["RESTIC_PASSWORD_COMMAND"] = f"{python} -m keyring get {PROG_NAME} {username}"
            if not keyring:
                logging.warning(f"keyring module missing, required by profile {self.name}")

        if self["limit-upload"]:
            args += [f"--limit-upload={self['limit-upload']}"]
        if self["limit-download"]:
            args += [f"--limit-download={self['limit-download']}"]
        if self["limit-upload"] or self["limit-download"]:
            env["RCLONE_BWLIMIT"] = f"{self['limit-upload'] or 'off'}:{self['limit-download'] or 'off'}"

        # Ignore default command if any argument was given
        if cmd_args:
            args += cmd_args
        elif self.command:
            args += self.command
            args += self.args

        if args and args[0] == "restic":
            path = env.get("PATH", os.environ.get("PATH", os.defpath))
            managed = managed_restic(PROG_HOME)
            if not shutil.which("restic", path=path) and managed.is_file() and os.access(managed, os.X_OK):
                args[0] = str(managed)

        return env, args

    def run(self, cmd_args=[], text_output=True, stdout=None, stderr=None, update_schedule=True):
        is_backup = (
            cmd_args[0] == "backup"
            if cmd_args
            else _is_backup_task(self)
        )
        if is_backup:
            self.validate_sources()
        env, args = self.get_command(cmd_args)

        p_args = {"args": args, "env": {**os.environ, **env}, "stdout": stdout, "stderr": stderr}

        if text_output:
            p_args["universal_newlines"] = True
            p_args["encoding"] = "utf-8"
            p_args["errors"] = "replace"
            p_args["bufsize"] = 1

        if sys.platform == "win32":
            cpu_priorities = {"idle": 0x0040, "low": 0x4000, "normal": 0x0020, "high": 0x0080}
            p_args["creationflags"] = cpu_priorities.get(self["cpu-priority"], 0)
            p_args["creationflags"] |= 0x00000200  # CREATE_NEW_PROCESS_GROUP
            if stdout is not None or stderr is not None:
                p_args["creationflags"] |= 0x08000000  # CREATE_NO_WINDOW
        else:
            p_args["start_new_session"] = True

        if update_schedule:
            self.last_run = datetime.now()
            self.next_run = None  # Disable scheduling while running

        logging.info("running Restic")
        return Popen(**p_args)


def _ensure_private_directory(path):
    path = Path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "posix":
        return
    if path.is_symlink():
        logging.warning("Permissions of linked directory %s are unchanged", path)
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("Private directory is not a directory")
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def _open_private_text(path, *, encoding=None, errors=None):
    path = Path(path)
    if path.is_symlink():
        path = path.resolve()
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("Private file is not a regular file")
        if os.name == "posix":
            if info.st_nlink != 1:
                raise OSError("Private file has multiple hard links")
            os.fchmod(fd, 0o600)
        os.ftruncate(fd, 0)
        return os.fdopen(fd, "w", encoding=encoding, errors=errors)
    except BaseException:
        os.close(fd)
        raise


def _atomic_write_private_text(path, text):
    path = Path(path)
    if path.is_symlink():
        path = path.resolve()

    if path.exists():
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise OSError("Private file is not a regular file")
            if os.name == "posix":
                if info.st_nlink != 1:
                    raise OSError("Private file has multiple hard links")
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)

    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary_path, path)
        temporary_path = None
        if os.name == "posix":
            directory_fd = os.open(
                path.parent,
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
            )
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass


_TASK_CONTROL_ID = re.compile(r"[0-9a-f]{32}\Z")


def _maintenance_fingerprint(task, action):
    value = json.dumps(
        [task["repository"], action, task["retention-policy"], task["prune-schedule"],
         task["check-data-subset"], task["check-schedule"], task["check-data-schedule"],
         [(key, task.is_defined(key), task[key]) for key in
          ("retention-host", "retention-paths", "retention-tags")]],
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def request_task_control(
    status_path, task_name, action, *, maintenance_fingerprint=None, preview_token=None
):
    if not isinstance(action, str) or action not in {"run", "stop", "unlock", "maintenance-check", "maintenance-check-data", "maintenance-prune", "maintenance-preview"}:
        raise ValueError(f"unsupported task action: {action}")
    if not isinstance(task_name, str) or not task_name:
        raise ValueError("task name must be a non-empty string")
    if action.startswith("maintenance-") and (
        not isinstance(maintenance_fingerprint, str)
        or not re.fullmatch(r"[0-9a-f]{64}", maintenance_fingerprint)
    ):
        raise ValueError("maintenance requires a configuration fingerprint")
    if action == "maintenance-prune" and (
        not isinstance(preview_token, str) or not re.fullmatch(r"[0-9a-f]{64}", preview_token)
    ):
        raise ValueError("pruning requires a confirmed preview")

    state = ConfigParser()
    try:
        with Path(status_path).open(encoding="utf-8") as status_file:
            state.read_file(status_file)
    except FileNotFoundError as error:
        raise RuntimeError("The background service is not running") from error

    service_state = state["__prestic__"] if state.has_section("__prestic__") else None
    pid = _state_number(service_state, "pid")
    control_token = (
        service_state.get("control_token", raw=True, fallback="")
        if service_state
        else ""
    )
    if not pid or not pid.is_integer() or not control_token:
        raise RuntimeError("Restart the background service to enable TUI controls")
    if not _process_is_running(int(pid)):
        raise RuntimeError("The background service is not running")

    request_id = uuid.uuid4().hex
    control_dir = Path(status_path).parent / "control"
    _ensure_private_directory(control_dir)
    if control_dir.is_symlink():
        raise OSError("Task control directory must not be a symbolic link")
    request = {
        "id": request_id,
        "action": action,
        "task": task_name,
        "service_pid": int(pid),
        "control_token": control_token,
        "created_at": time.time(),
    }
    if maintenance_fingerprint is not None:
        request["maintenance_fingerprint"] = maintenance_fingerprint
    if preview_token is not None:
        request["preview_token"] = preview_token
    _atomic_write_private_text(
        control_dir / f"request-{request_id}.json",
        json.dumps(request, separators=(",", ":")),
    )
    return request_id


def _read_task_control_json(path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if path.is_symlink():
        raise ValueError("linked task control file")
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
            raise ValueError("invalid task control file")
        with os.fdopen(fd, encoding="utf-8") as file:
            fd = None
            return json.loads(file.read(4097))
    finally:
        if fd is not None:
            os.close(fd)


def read_task_control_result(status_path, request_id):
    if not isinstance(request_id, str) or not _TASK_CONTROL_ID.fullmatch(request_id):
        raise ValueError("invalid task control request id")

    response_path = Path(status_path).parent / "control" / f"response-{request_id}.json"
    try:
        response = _read_task_control_json(response_path)
    except FileNotFoundError:
        return None
    if not isinstance(response, dict) or not isinstance(response.get("message"), str):
        raise ValueError("invalid task control response")
    response_path.unlink()
    return response


def _is_backup_task(task):
    return "backup" in (getattr(task, "command", []) or [])


def _has_dry_run(task):
    arguments = [
        *(getattr(task, "command", []) or []),
        *(getattr(task, "args", []) or []),
    ]
    dry_run_flag = getattr(task, "_properties", {}).get("flag.dry-run")
    if str(dry_run_flag).lower() in {"1", "true", "yes", "on"}:
        return True
    return any(
        argument == "--dry-run"
        or argument.partition("=")[0] == "--dry-run"
        and argument.partition("=")[2].lower() in {"1", "true", "yes", "on"}
        for argument in arguments
    )


def _classify_task_result(task, return_code, *, process_started=True):
    if not process_started:
        return "failed"
    if return_code in (-signal.SIGINT, 128 + signal.SIGINT, 0xC000013A):
        return "cancelled"
    if return_code is None or return_code < 0:
        return "interrupted"
    if _is_backup_task(task) and return_code == 3:
        return "partial"
    if return_code != 0:
        return "failed"
    if _is_backup_task(task) and _has_dry_run(task):
        return "dry_run"
    return "success"


def _is_successful_backup(task, status):
    return _is_backup_task(task) and status == "success"


_TRANSIENT_RESTIC_ERRORS = (
    "connection reset by peer",
    "connection refused",
    "connection timed out",
    "network is unreachable",
    "no route to host",
    "i/o timeout",
    "tls handshake timeout",
    "temporary failure in name resolution",
    "context deadline exceeded",
    "unexpected eof",
    "broken pipe",
)
_PERMANENT_RESTIC_ERRORS = (
    "permission denied",
    "unauthorized",
    "forbidden",
    "authentication failed",
    "wrong password",
    "no key found",
    "repository does not exist",
    "invalid config",
)


def _is_transient_restic_error(line):
    line = line.casefold()
    return "fatal:" in line and any(marker in line for marker in _TRANSIENT_RESTIC_ERRORS)


def _is_permanent_restic_error(line):
    line = line.casefold()
    return any(marker in line for marker in _PERMANENT_RESTIC_ERRORS)


def _state_number(section, key):
    if not section or not section.get(key):
        return None
    try:
        value = float(section[key])
    except ValueError:
        logging.warning("Ignoring invalid %s value in task state", key)
        return None
    return value if value > 0 and isfinite(value) else None


def _process_is_running(pid):
    if pid <= 0 or pid > 0xFFFFFFFF:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(0x101000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 5
        try:
            result = kernel32.WaitForSingleObject(handle, 0)
            if result == 0x102:
                return True
            if result == 0:
                return False
            raise OSError(ctypes.get_last_error(), "Unable to inspect process state")
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as error:
        if error.errno == errno.ESRCH:
            return False
        if error.errno == errno.EPERM:
            return True
        raise
    return True


def _process_group_is_running(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as error:
        if error.errno == errno.ESRCH:
            return False
        if error.errno == errno.EPERM:
            return True
        raise
    return True


def _terminate_process_tree(process, grace_period):
    if os.name == "posix":
        group_signal_available = True
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            group_signal_available = False
        except PermissionError:
            group_signal_available = False
            try:
                process.terminate()
            except ProcessLookupError:
                pass

        deadline = time.monotonic() + grace_period
        while time.monotonic() < deadline:
            process.poll()
            if group_signal_available:
                try:
                    os.killpg(process.pid, 0)
                except ProcessLookupError:
                    group_signal_available = False
                    break
                except PermissionError:
                    group_signal_available = False
            elif process.poll() is not None:
                break
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(0.05, remaining))
        if group_signal_available:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        if process.poll() is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        process.wait()
        return

    if process.poll() is not None:
        return

    if os.name == "nt":
        try:
            process.send_signal(getattr(signal, "CTRL_BREAK_EVENT", signal.SIGTERM))
        except OSError:
            process.terminate()
        try:
            process.wait(timeout=grace_period)
        except subprocess.TimeoutExpired:
            pass
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=max(1, grace_period),
            check=False,
        )
        if process.poll() is None:
            process.kill()
        process.wait()
        return

    process.terminate()
    try:
        process.wait(timeout=grace_period)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def task_status(task, state, now=None):
    now = time.time() if now is None else now
    section = state[task.name] if state and state.has_section(task.name) else None
    started = _state_number(section, "started")
    pid = _state_number(section, "pid")
    completed_at = _state_number(section, "last_run")
    successful_backup_at = _state_number(section, "last_successful_backup")

    attempt_status = section.get("last_run_status", fallback=None) if section else None
    completed_status = section.get("last_completed_status", fallback=None) if section else None
    if section and completed_status is None and completed_at is not None:
        try:
            stored_exit_code = section.get("exit_code", fallback=None)
            exit_code = int(stored_exit_code) if stored_exit_code is not None else None
        except ValueError:
            exit_code = None
        if exit_code is not None:
            if exit_code == 3 and _is_backup_task(task):
                completed_status = "partial"
            else:
                completed_status = "success" if exit_code == 0 else "failed"
    last_run_finished = _state_number(section, "last_run_finished")
    completion_marker = max(completed_at or 0, last_run_finished or 0)
    if started is not None and completion_marker >= started:
        started = None
        if attempt_status in {"starting", "running", "retrying"}:
            attempt_status = completed_status or "interrupted"
    if started is not None and pid is None:
        if attempt_status == "retrying":
            activity = "retrying"
        else:
            activity = "starting"
            attempt_status = "starting"
    elif (
        started is not None
        and pid is not None
        and pid.is_integer()
        and _process_is_running(int(pid))
    ):
        activity = "running"
        attempt_status = "running"
    elif started is not None:
        activity = "interrupted"
        attempt_status = "interrupted"
    elif attempt_status == "running":
        activity = "idle"
        attempt_status = "interrupted"
    else:
        activity = "idle"
    if attempt_status is None:
        attempt_status = completed_status or "never"

    age = max(0, now - successful_backup_at) if successful_backup_at is not None else None
    try:
        stale_after = task["stale-after"]
    except KeyError:
        stale_after = None
    if age is None:
        freshness = "no history"
    elif stale_after is None:
        freshness = "threshold not configured"
    elif age >= stale_after:
        freshness = "stale"
    else:
        freshness = "fresh"

    duration = _state_number(section, "last_completed_duration")
    if duration is None:
        duration = _state_number(section, "last_run_duration")
    active_duration = max(0, now - started) if started is not None else None
    return {
        "activity": activity,
        "attempt_status": attempt_status,
        "completed_status": completed_status or "never",
        "completed_at": completed_at,
        "completed_duration": duration,
        "active_duration": active_duration,
        "successful_backup_at": successful_backup_at,
        "backup_age": age,
        "stale_after": stale_after,
        "freshness": freshness,
    }


def _history_with_legacy(task, state):
    section = state[task.name] if state is not None and state.has_section(task.name) else None
    history = _read_run_history(section)
    if section and not history:
        previous = task_status(task, state)
        if previous["completed_at"] is not None:
            history.append({
                "finished": previous["completed_at"],
                "status": previous["completed_status"],
                "duration": previous["completed_duration"],
                "exit_code": None,
                "log_file": section.get("log_file", fallback="", raw=True)
                if _state_number(section, "started") is None else "",
            })
    return history


def _is_scheduled_run_within_window(task, scheduled_for, now):
    timestamps = _local_wall_timestamps(scheduled_for)
    if not timestamps:
        return False
    scheduled_timestamp = timestamps[0]
    now_timestamp = float(now)
    if now_timestamp < scheduled_timestamp:
        return False
    window = task["missed-run-window"]
    if window is None and not task.is_defined("missed-run-window"):
        window = 24 * 60 * 60
    return window is None or now_timestamp - scheduled_timestamp <= window


def _reschedule_after_scheduled_run(task, scheduled_for, now):
    task.next_run = task.find_next_run(max(now, scheduled_for))


def _format_status_time(timestamp, now):
    if timestamp is None:
        return "never"
    when = datetime.fromtimestamp(timestamp)
    return f"{when:%Y-%m-%d %H:%M:%S} ({time_diff(when, datetime.fromtimestamp(now))})"


def _format_duration(seconds):
    if seconds is None:
        return "unknown"
    seconds = int(seconds)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {seconds}s"
    return f"{seconds}s"


def _config_fingerprint(config):
    content = StringIO()
    config.write(content)
    return hashlib.sha256(content.getvalue().encode("utf-8")).digest()


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, new_url):
        return None


class BaseHandler:
    recover_interrupted_runs = False

    def __init__(self, config_file=None, *, create_data_dir=True):
        self.config_file = Path(config_file) if config_file else Path(PROG_HOME, "config.ini")
        if create_data_dir:
            _ensure_private_directory(PROG_HOME)
            if self.config_file.parent != Path(PROG_HOME):
                self.config_file.parent.mkdir(exist_ok=True)
        self.running = False
        self.load_config()

    def load_config(self):
        config = ConfigParser()
        status = ConfigParser(interpolation=None)
        config.optionxform = lambda x: str(x) if x.startswith("env.") else x.lower()

        if config.read(self.config_file):
            self.config_source = self.config_file
            logging.info(f"configuration loaded from file {self.config_file}")
        elif config.read(Path(__file__).parent.joinpath("prestic.ini")):
            self.config_source = Path(__file__).parent.joinpath("prestic.ini")
            logging.info(f"configuration loaded from file prestic.ini")
        else:
            self.config_source = None
        self._loaded_config_fingerprint = _config_fingerprint(config) if self.config_source else None

        status.read(Path(PROG_HOME, "status.ini"))

        def journal_option(keys):
            return next((key for key in reversed(list(keys)) if key in _JOURNAL_OPTIONS), None)

        self.profiles = {"default": Profile("default")}
        for name in config.sections():
            properties = {key: config.get(name, key, raw=key == "check-data-subset") for key in config[name]
                          if key not in _JOURNAL_OPTIONS
                          and (key not in _NONINHERITED_OPTIONS or key in config._sections[name])}
            # ConfigParser merges DEFAULT into section proxies; retain the
            # section's own option order before applying global defaults.
            local = journal_option(config._sections[name])
            if local:
                properties[local] = config.get(name, local)
            self.profiles[name] = Profile(name, properties)
        WebRequestHandler.profiles = self.profiles # Temp hack :()

        def resolve_inheritance(name, ancestors=()):
            if name in ancestors:
                chain = " -> ".join((*ancestors, name))
                raise ValueError(f"cyclic profile inheritance: {chain}")
            profile = self.profiles[name]
            while profile["inherit"]:
                parent_name = profile["inherit"][0]
                if parent_name not in self.profiles:
                    raise ValueError(
                        f"profile {name} inherits non-existing parent {parent_name}"
                    )
                resolve_inheritance(parent_name, (*ancestors, name))
                profile.inherit(self.profiles[parent_name])
                profile["inherit"].pop(0)

        for name in self.profiles:
            resolve_inheritance(name)

        global_journal = journal_option(config.defaults())
        if global_journal:
            for name, profile in self.profiles.items():
                if not any(profile.is_defined(option) for option in _JOURNAL_OPTIONS):
                    section = name if config.has_section(name) else config.default_section
                    profile[global_journal] = config.get(section, global_journal)

        self.tasks = [t for t in self.profiles.values() if t.command and t.repository]
        self.state = status

        # Setup task status
        interrupted_tasks = False
        for task in self.tasks:
            section = status[task.name] if status.has_section(task.name) else None
            started = section.getfloat("started", fallback=0) if section else 0
            state_values = {"started": 0, "pid": 0} if self.recover_interrupted_runs else {}
            if section:
                if (
                    self.recover_interrupted_runs
                    and not self.running
                    and section.get("unlock_status", fallback="") == "running"
                ):
                    state_values.update({
                        "unlock_status": "interrupted",
                        "unlock_finished": time.time(),
                        "unlock_exit_code": "",
                    })
                    interrupted_tasks = True
                for operation in ("maintenance_check", "maintenance_check_data", "maintenance_prune", "maintenance_preview"):
                    if (
                        self.recover_interrupted_runs and not self.running
                        and section.get(f"{operation}_status", fallback="") == "running"
                    ):
                        now = time.time()
                        state_values.update({
                            f"{operation}_status": "interrupted",
                            f"{operation}_finished": now,
                            f"{operation}_exit_code": "",
                        })
                        if operation in _CHECK_OPERATIONS:
                            started_at = _state_number(section, f"{operation}_started")
                            history = _read_run_history(section, f"{operation}_history")
                            history.append({
                                "finished": now, "status": "interrupted",
                                "duration": max(0, now - started_at) if started_at else None,
                                "exit_code": None,
                                "log_file": section.get(f"{operation}_log_file", "", raw=True),
                            })
                            state_values[f"{operation}_history"] = _encode_run_history(history)
                        interrupted_tasks = True
                if started > 0 and self.recover_interrupted_runs:
                    now = time.time()
                    history = _history_with_legacy(task, status)
                    history.append({
                        "finished": now,
                        "status": "interrupted",
                        "duration": max(0, now - started),
                        "exit_code": None,
                        "log_file": section.get("log_file", fallback="", raw=True),
                    })
                    state_values.update(
                        {
                            "last_run_started": started,
                            "last_run_status": "interrupted",
                            "last_run_finished": now,
                            "last_run_duration": max(0, now - started),
                            "run_history": _encode_run_history(history),
                        }
                    )
                    interrupted_tasks = True
                last_run = section.get("last_run", fallback=None)
                if last_run:
                    try:
                        task.set_last_run(datetime.fromtimestamp(float(last_run)))
                    except (OverflowError, OSError, ValueError):
                        logging.warning("Ignoring invalid last-run timestamp for task %s", task.name)

            if state_values:
                self.save_state(task.name, state_values, False)

        if interrupted_tasks:
            self._write_state()
        WebRequestHandler.state = self.state

    def save_state(self, section, values, write=True):
        if not self.state.has_section(section):
            self.state.add_section(section)
        self.state[section].update({k: str(v) for k, v in values.items()})
        if write:
            self._write_state()

    def _write_state(self):
        state = StringIO()
        self.state.write(state)
        _atomic_write_private_text(Path(PROG_HOME, "status.ini"), state.getvalue())

    def dump_profiles(self):
        print(f"\nAvailable profiles:")
        for name, profile in self.profiles.items():
            if profile.repository:
                print(f"    > {name} ({profile.description})")

    def dump_status(self, as_json=False):
        now = time.time()
        statuses = [task_status(task, self.state, now) for task in self.tasks]
        results = []
        for task, status in zip(self.tasks, statuses):
            results.append(
                {
                    "task": task.name,
                    "activity": status["activity"],
                    "last_attempt_status": status["attempt_status"],
                    "last_completed_status": status["completed_status"],
                    "last_completed_at": status["completed_at"],
                    "last_completed_duration_seconds": status["completed_duration"],
                    "last_successful_backup_at": status["successful_backup_at"],
                    "backup_age_seconds": status["backup_age"],
                    "stale_after_seconds": status["stale_after"],
                    "freshness": status["freshness"],
                }
            )
        if as_json:
            print(json.dumps({"tasks": results}, ensure_ascii=False, indent=2))
            return
        if not self.tasks:
            print("No backup tasks configured.")
            return
        for task, status in zip(self.tasks, statuses):
            active = (
                f"{status['activity']} for "
                f"{_format_duration(status['active_duration'])}"
                if status["activity"] in {"running", "starting", "retrying"}
                else status["attempt_status"]
            )
            print(
                f"{task.name}: {active}; "
                f"last completed {status['completed_status']} at "
                f"{_format_status_time(status['completed_at'], now)} "
                f"({_format_duration(status['completed_duration'])}); "
                f"last successful backup "
                f"{_format_status_time(status['successful_backup_at'], now)}; "
                f"freshness {status['freshness']}"
            )

    def run(self, profile=None, args=[]):
        logging.info(f"running {args} on {profile}!")
        self.running = True

    def stop(self):
        logging.info("shutting down...")
        self.running = False


class ServiceHandler(BaseHandler):
    """Run in service mode (task scheduler) and output to log files"""

    recover_interrupted_runs = True

    recover_interrupted_runs = True
    shutdown_grace_seconds = 30

    def __init__(self, config_file=None, *, headless=False):
        self.cancel_event = Event()
        self._task_cancel_event = Event()
        self._scheduler_event = Event()
        self._control_event = Event()
        self._active_task_lock = Lock()
        self._active_task_name = None
        self._pending_manual_tasks = []
        self._pending_manual_guards = {}
        self._control_token = uuid.uuid4().hex
        self._active_process_lock = Lock()
        self._termination_lock = Lock()
        self._active_process = None
        self._task_finished = Event()
        self._task_finished.set()
        self._task_cancelled = False
        self._restic_install_lock = Lock()
        self.headless = headless
        super().__init__(config_file)

    def _gui_install_restic(self):
        if not self._restic_install_lock.acquire(blocking=False):
            self.notify("Restic installation is already in progress.", "Restic")
            return

        def install():
            try:
                path, version = install_restic(PROG_HOME)
                message = f"Restic {version} installed at {path}"
            except ResticInstallError as error:
                message = str(error)
                logging.error("%s", message)
            finally:
                self._restic_install_lock.release()
            self.notify(message, "Restic")
            if self.gui:
                self.gui.update_menu()

        Thread(target=install, name="install-restic", daemon=True).start()

    def _config_matches_loaded(self):
        if not self.config_source or self._loaded_config_fingerprint is None:
            return False
        config = ConfigParser()
        config.optionxform = lambda x: str(x) if x.startswith("env.") else x.lower()
        try:
            return bool(config.read(self.config_source)) and _config_fingerprint(config) == self._loaded_config_fingerprint
        except (OSError, UnicodeError, ConfigParserError, ValueError):
            return False

    def _set_active_process(self, process):
        lock = getattr(self, "_active_process_lock", None)
        if lock:
            with lock:
                self._active_process = process
        else:
            self._active_process = process

    def _get_active_process(self):
        lock = getattr(self, "_active_process_lock", None)
        if lock:
            with lock:
                return self._active_process
        return getattr(self, "_active_process", None)

    def _cancel_active_process(self):
        cancel_event = getattr(self, "cancel_event", None)
        if cancel_event:
            cancel_event.set()
        self._terminate_active_process(cancelled=True)

    def cancel_task(self, task_name):
        with self._active_task_lock:
            if self._active_task_name != task_name:
                return False
            self._task_cancel_event.set()
            self._task_cancelled = True
            return True

    def _queue_manual_task(self, task, action="run", *, guard=None):
        if action not in {"run", "unlock", "maintenance-check", "maintenance-check-data", "maintenance-prune", "maintenance-preview"}:
            raise ValueError(f"unsupported queued action: {action}")
        with self._active_task_lock:
            if self._active_task_name == task.name:
                return False, f"{task.name} is already running"
            if any(name == task.name for name, _ in self._pending_manual_tasks):
                return False, f"{task.name} is already queued"
            self._pending_manual_tasks.append((task.name, action))
            if guard is not None:
                if not hasattr(self, "_pending_manual_guards"):
                    self._pending_manual_guards = {}
                self._pending_manual_guards[task.name] = guard
        self._scheduler_event.set()
        return True, f"{action.title()} queued for {task.name}"

    def _gui_task_action(self, task, action):
        if action == "stop":
            success = self.cancel_task(task.name)
            message = (
                f"Stop requested for {task.name}" if success
                else f"{task.name} is not running"
            )
        else:
            success, message = self._queue_manual_task(task, action)
        if task["notifications"] or not success:
            self.notify(message)
        return success, message

    def _next_manual_task(self):
        with self._active_task_lock:
            while self._pending_manual_tasks:
                task_name, action = self._pending_manual_tasks[0]
                task = next((task for task in self.tasks if task.name == task_name), None)
                guards = getattr(self, "_pending_manual_guards", {})
                guard = guards.get(task_name)
                if task and (guard is None or self._maintenance_guard_matches(task, *guard)):
                    return task, action
                self._pending_manual_tasks.pop(0)
                guards.pop(task_name, None)
                logging.warning("Queued task %s no longer matches the service configuration", task_name)
            return None

    def _maintenance_guard_matches(self, task, action, fingerprint, preview_token=None):
        try:
            group = _retention_group(task) if action in {"maintenance-preview", "maintenance-prune"} else None
            if action == "maintenance-check-data" and not _check_data_subset(task["check-data-subset"] or ""):
                return False
        except ValueError:
            return False
        if action == "maintenance-prune":
            state = getattr(self, "state", None)
            section = state[task.name] if state is not None and state.has_section(task.name) else None
            if not (
                self._config_matches_loaded() and group and section and isinstance(preview_token, str)
                and re.fullmatch(r"[0-9a-f]{64}", preview_token)
                and section.get("maintenance_preview_status", "") == "success"
                and section.get("maintenance_preview_token", "") == preview_token
                and section.get("maintenance_preview_fingerprint", "")
                == _maintenance_fingerprint(task, "maintenance-preview")
            ):
                return False
        return bool(
            task["repository"] and action in {"maintenance-check", "maintenance-check-data", "maintenance-preview", "maintenance-prune"}
            and (action in {"maintenance-check", "maintenance-check-data"} or task["retention-policy"])
            and _maintenance_fingerprint(task, action) == fingerprint
        )

    def _terminate_active_process(self, *, cancelled):
        lock = getattr(self, "_termination_lock", None)
        if lock:
            with lock:
                self._terminate_active_process_locked(cancelled)
        else:
            self._terminate_active_process_locked(cancelled)

    def _terminate_active_process_locked(self, cancelled):
        process = self._get_active_process()
        if process:
            if cancelled:
                self._task_cancelled = True
            _terminate_process_tree(process, self.shutdown_grace_seconds)

    def _wait_for_retry(self, seconds):
        cancel_event = getattr(self, "cancel_event", None)
        task_cancel_event = getattr(self, "_task_cancel_event", None)
        deadline = time.monotonic() + seconds
        while True:
            if (
                cancel_event and cancel_event.is_set()
                or task_cancel_event and task_cancel_event.is_set()
            ):
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            wait_time = min(remaining, 0.1)
            if cancel_event:
                cancel_event.wait(wait_time)
            elif task_cancel_event:
                task_cancel_event.wait(wait_time)
            else:
                time.sleep(wait_time)

    def _write_task_control_response(self, request_id, success, message):
        control_dir = Path(PROG_HOME) / "control"
        _ensure_private_directory(control_dir)
        _atomic_write_private_text(
            control_dir / f"response-{request_id}.json",
            json.dumps(
                {"success": success, "message": message},
                separators=(",", ":"),
            ),
        )

    def _process_task_control_request(self, request_path):
        request_id = request_path.stem.removeprefix("request-")
        if not _TASK_CONTROL_ID.fullmatch(request_id):
            request_path.unlink(missing_ok=True)
            return
        if request_path.is_symlink():
            request_path.unlink(missing_ok=True)
            logging.warning("Ignoring linked task control request")
            return

        try:
            request = _read_task_control_json(request_path)
            if not isinstance(request, dict):
                raise ValueError("request must be an object")
        except FileNotFoundError:
            return
        except (OSError, ValueError) as error:
            logging.warning("Ignoring invalid task control request (%s)", type(error).__name__)
            self._write_task_control_response(
                request_id, False, "Invalid task control request"
            )
            request_path.unlink(missing_ok=True)
            return

        # Claim the request before executing it, so a failed response cannot replay it.
        request_path.unlink()
        now = time.time()
        created_at = request.get("created_at")
        if (
            request.get("id") != request_id
            or request.get("service_pid") != os.getpid()
            or request.get("control_token") != self._control_token
            or not isinstance(created_at, (int, float))
            or not isfinite(created_at)
            or created_at < now - 30
            or created_at > now + 5
        ):
            success, message = False, "Request expired or belongs to another service"
        else:
            action = request.get("action")
            task_name = request.get("task")
            task = next(
                (task for task in self.tasks if task.name == task_name),
                None,
            )
            if not isinstance(action, str):
                success, message = False, "Unsupported task action"
            elif task is None:
                success, message = False, "Task is not configured in this service"
            elif action in {"maintenance-check", "maintenance-check-data", "maintenance-preview", "maintenance-prune"}:
                guard = (
                    action, request.get("maintenance_fingerprint"),
                    request.get("preview_token"),
                )
                if not self._maintenance_guard_matches(task, *guard):
                    success, message = False, "Maintenance task or repository no longer matches"
                else:
                    success, message = self._queue_manual_task(task, action, guard=guard)
            elif action == "run":
                success, message = self._queue_manual_task(task)
            elif action == "unlock":
                success, message = self._queue_manual_task(task, "unlock")
            elif action == "stop":
                success = self.cancel_task(task.name)
                message = (
                    f"Stop requested for {task.name}"
                    if success
                    else f"{task.name} is not running"
                )
            else:
                success, message = False, "Unsupported task action"

        self._write_task_control_response(request_id, success, message)

    def proc_control(self):
        control_dir = Path(PROG_HOME) / "control"
        while self.running:
            try:
                if control_dir.is_symlink():
                    logging.warning("Ignoring linked task control directory")
                elif control_dir.is_dir():
                    for request_path in sorted(control_dir.glob("request-*.json")):
                        self._process_task_control_request(request_path)
            except OSError as error:
                logging.warning(
                    "Task control polling failed (%s)", type(error).__name__
                )
            self._control_event.wait(0.25)
            self._control_event.clear()

    def _has_failed_tasks(self):
        failure_statuses = {"cancelled", "failed", "interrupted", "partial", "timed_out"}
        for task in self.tasks:
            status = task_status(task, self.state)
            if (
                status["completed_status"] in failure_statuses
                or status["attempt_status"] in failure_statuses
            ):
                return True
        return False

    def set_status(self, message, busy=False):
        WebRequestHandler.service_status = message
        if self.gui:
            if message != self.status:
                self.gui.title = "Prestic backup manager\n" + (message or "idle")
            icon_name = "busy" if busy else "fail" if self._has_failed_tasks() else "norm"
            icon = self.icons[icon_name]
            if self.gui.icon is not icon:
                self.gui.icon = icon
            if message != self.status:
                # This can cause issues if the menu is currently open but there is no way to know if it is...
                self.gui.update_menu()
        if message != self.status:
            logging.info(f"status: {message}")
            self.status = message

    def notify(self, message, title=None):
        try:
            if self.gui and hasattr(self.gui, 'HAS_NOTIFICATION') and self.gui.HAS_NOTIFICATION:
                self.gui.notify(message, f"{PROG_NAME}: {title}" if title else PROG_NAME)
                time.sleep(5)  # 0.5s needed for stability, rest to give time for reading
        except Exception as e:
            logging.warning(f"Notification failed: {e}")

    def send_external_notifications(self, task, event, message, *, events=None):
        events = task["notification-events"] if events is None else events
        if not isinstance(events, list) or event not in events:
            return

        timeout = task["notification-timeout"]
        if timeout <= 0:
            logging.warning("Notification timeout must be greater than zero for task %s", task.name)
            return

        payload = {
            "event": event,
            "task": task.name,
            "message": message,
            "timestamp": datetime.now().astimezone().isoformat(),
            "last_successful_backup": None,
        }
        if self.state.has_section(task.name):
            payload["last_successful_backup"] = self.state[task.name].get(
                "last_successful_backup"
            )
        body = json.dumps(payload, ensure_ascii=False)

        if task["webhook-url"]:
            try:
                url = urllib.parse.urlsplit(task["webhook-url"])
                if url.scheme not in {"http", "https"} or not url.netloc:
                    raise ValueError("webhook URL must use HTTP or HTTPS")
                headers = {"Content-Type": "application/json", "User-Agent": "prestic-ng"}
                if task["webhook-keyring"]:
                    if not keyring:
                        raise RuntimeError("keyring is unavailable")
                    try:
                        token = keyring.get_password(PROG_NAME, task["webhook-keyring"])
                    except Exception as error:
                        raise RuntimeError(
                            f"webhook keyring lookup failed ({type(error).__name__})"
                        ) from None
                    if not token:
                        raise RuntimeError("webhook keyring entry is unavailable")
                    headers["Authorization"] = f"Bearer {token}"
                request = Request(
                    url.geturl(),
                    data=body.encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                opener = build_opener(_NoRedirectHandler)
                with opener.open(request, timeout=timeout) as response:
                    if not 200 <= response.status < 300:
                        raise RuntimeError(f"webhook returned HTTP {response.status}")
            except (OSError, HTTPException, URLError, ValueError, RuntimeError) as error:
                logging.warning(
                    "Webhook notification failed for task %s (%s)",
                    task.name,
                    type(error).__name__,
                )

        recipients = task["notification-email-to"]
        sender = task["notification-email-from"]
        if not (recipients or task["sendmail-command"] or task["smtp-host"]):
            return
        if not recipients or not sender:
            logging.warning("Email notification needs sender and recipients for task %s", task.name)
            return

        try:
            email = EmailMessage()
            email["From"] = sender
            email["To"] = ", ".join(recipients)
            email["Subject"] = f"[prestic] {event}: {task.name}"
            email.set_content(body)
        except (TypeError, ValueError) as error:
            logging.warning(
                "Email notification configuration is invalid for task %s (%s)",
                task.name,
                type(error).__name__,
            )
            return

        if task["smtp-host"]:
            try:
                if task["smtp-ssl"] and task["smtp-starttls"]:
                    raise ValueError("smtp-ssl and smtp-starttls cannot both be enabled")
                if (
                    task["smtp-username"]
                    and not task["smtp-ssl"]
                    and not task["smtp-starttls"]
                ):
                    raise ValueError("SMTP authentication requires TLS")
                context = ssl.create_default_context()
                client_type = smtplib.SMTP_SSL if task["smtp-ssl"] else smtplib.SMTP
                with client_type(
                    task["smtp-host"],
                    task["smtp-port"],
                    timeout=timeout,
                    **({"context": context} if task["smtp-ssl"] else {}),
                ) as client:
                    if task["smtp-starttls"]:
                        client.starttls(context=context)
                    if task["smtp-username"]:
                        if not keyring:
                            raise RuntimeError("keyring is unavailable")
                        try:
                            password = keyring.get_password(
                                PROG_NAME,
                                task["smtp-password-keyring"],
                            )
                        except Exception as error:
                            raise RuntimeError(
                                f"SMTP keyring lookup failed ({type(error).__name__})"
                            ) from None
                        if not password:
                            raise RuntimeError("SMTP password keyring entry is unavailable")
                        client.login(task["smtp-username"], password)
                    client.send_message(email)
            except (OSError, smtplib.SMTPException, ValueError, RuntimeError) as error:
                logging.warning(
                    "SMTP notification failed for task %s (%s)",
                    task.name,
                    type(error).__name__,
                )

        if task["sendmail-command"]:
            try:
                command = list(task["sendmail-command"])
                if "-t" not in command:
                    command.append("-t")
                result = subprocess.run(
                    command,
                    input=email.as_bytes(),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=timeout,
                    check=False,
                )
                if result.returncode:
                    raise RuntimeError(f"sendmail exited with code {result.returncode}")
            except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as error:
                logging.warning(
                    "Sendmail notification failed for task %s (%s)",
                    task.name,
                    type(error).__name__,
                )

    def prune_old_logs(self, task, preserve=None):
        """Rotate this task's backup and repository-operation logs."""
        try:
            log_dir = Path(PROG_HOME, "logs")
            if not log_dir.exists():
                return

            count = task["last_journals"] or None
            age = task["keep_journals"] or None
            if age is None and task["prune-logs-after"]:
                age = int(task["prune-logs-after"]) * 86400
            if age is None and count is None:
                age = _DEFAULT_JOURNAL_AGE
            names = {urllib.parse.quote(task.name, safe="")}
            if not any(char in task.name for char in "/\\%"):
                names.add(task.name)
            timestamp_pattern = r"^\d{4}\.\d{2}\.\d{2}_\d{2}\.\d{2}-"
            patterns = [
                re.compile(timestamp_pattern + re.escape(name) + r"\.txt$")
                for name in names
            ]
            patterns.append(re.compile(
                timestamp_pattern + r"@[0-9a-f]{32}@"
                + re.escape(urllib.parse.quote(task.name, safe="")) + r"\.txt$"
            ))
            patterns.append(re.compile(
                re.escape(urllib.parse.quote(task.name, safe=""))
                + r"-(?:unlock|maintenance_check|maintenance_check_data|maintenance_prune|maintenance_preview)-[0-9a-f]{32}\.txt$"
            ))
            other_names = {
                name
                for other in getattr(self, "tasks", [])
                if other.name != task.name
                for name in (other.name, urllib.parse.quote(other.name, safe=""))
            }
            protected = {preserve} if preserve else set()
            state = getattr(self, "state", None)
            if state is not None and state.has_section(task.name):
                section = state[task.name]
                if section.get("started", "0") not in {"", "0"}:
                    protected.add(section.get("log_file", "", raw=True))
                for operation in ("unlock", "maintenance_check", "maintenance_check_data", "maintenance_prune", "maintenance_preview"):
                    if section.get(f"{operation}_status", "") == "running":
                        protected.add(section.get(f"{operation}_log_file", "", raw=True))
            candidates = []
            for log_file in log_dir.iterdir():
                if log_file.is_symlink() or not log_file.is_file():
                    continue
                if not any(pattern.fullmatch(log_file.name) for pattern in patterns):
                    continue
                if any(re.fullmatch(timestamp_pattern + re.escape(name) + r"\.txt$", log_file.name)
                       for name in other_names):
                    continue
                candidates.append((log_file.stat().st_mtime_ns, log_file))
            candidates.sort(key=lambda item: (item[0], item[1].name), reverse=True)
            cutoff = time.time() - age if age is not None else None
            protected_count = sum(path.name in protected for _, path in candidates)
            index = 0
            for modified_ns, log_file in candidates:
                if log_file.name in protected:
                    continue
                if (count is not None and index >= max(0, count - protected_count)) or (
                    cutoff is not None and modified_ns < cutoff * 1_000_000_000
                ):
                    logging.info(f"Deleting old log file: {log_file}")
                    log_file.unlink()
                index += 1
        except Exception as e:
            logging.error(f"Error while pruning logs for task {task.name}: {e}")

    def proc_scheduler(self):
        logging.info("scheduler running with %d tasks" % len(self.tasks))
        for task in self.tasks:
            logging.info(f"    > {task.name} will next run {time_diff(task.next_run)}")

        next_log_rotation = 0
        while self.running:
            scheduler_event = getattr(self, "_scheduler_event", None)
            if scheduler_event:
                scheduler_event.clear()
            next_task = None
            next_maintenance = None
            sleep_time = 60
            try:
                if time.monotonic() >= next_log_rotation:
                    for task in self.tasks:
                        self.prune_old_logs(task)
                    next_log_rotation = time.monotonic() + 86400
                manual_task = self._next_manual_task()
                if manual_task:
                    task, action = manual_task
                    self.run_task(task, action=action, queued=True)
                    continue
                for task in self.tasks:
                    if self._next_manual_task():
                        break
                    if task.next_run:
                        scheduled_timestamps = _local_wall_timestamps(task.next_run)
                        if not scheduled_timestamps:
                            task.next_run = task.find_next_run(datetime.now())
                        elif scheduled_timestamps[0] <= time.time():
                            self.run_scheduled_task(task)
                        if task.next_run and (not next_task or task.next_run < next_task.next_run):
                            next_task = task
                    if self._next_manual_task():
                        break
                    for schedule, attribute in _MAINTENANCE_SCHEDULES.items():
                        scheduled = getattr(task, attribute)
                        if not scheduled or not task[schedule]:
                            continue
                        timestamps = _local_wall_timestamps(scheduled)
                        if not timestamps:
                            setattr(task, attribute, task.find_next_run(datetime.now(), schedule=task[schedule]))
                        elif timestamps[0] <= time.time():
                            if schedule == "prune-schedule":
                                self.run_scheduled_prune(task)
                            else:
                                self.run_scheduled_check(task, schedule)
                        scheduled = getattr(task, attribute)
                        if scheduled:
                            timestamps = _local_wall_timestamps(scheduled)
                            if timestamps and (next_maintenance is None or timestamps[0] < next_maintenance[0]):
                                next_maintenance = (timestamps[0], task, schedule, scheduled)

                self.check_stale_tasks()

                if next_task:
                    next_timestamp = _local_wall_timestamps(next_task.next_run)[0]
                    sleep_time = max(0, next_timestamp - time.time())
                    self.set_status(f"{next_task.name} will run {time_diff(next_task.next_run)}")
                else:
                    self.set_status(f"no scheduled task")
                if next_maintenance:
                    sleep_time = min(sleep_time, max(0, next_maintenance[0] - time.time()))
                    if next_task is None or next_maintenance[0] < next_timestamp:
                        self.set_status(f"{next_maintenance[1].name} {next_maintenance[2]} will run {time_diff(next_maintenance[3])}")

            except Exception as e:
                logging.error(f"service_loop crashed: {type(e).__name__} '{e}'")
                import traceback
                logging.error(traceback.format_exc())
                try:
                    if self.gui and hasattr(self.gui, 'HAS_NOTIFICATION') and self.gui.HAS_NOTIFICATION:
                        self.notify(str(e), f"Unhandled exception: {type(e).__name__}")
                except:
                    pass
                # raise e

            if scheduler_event:
                scheduler_event.wait(min(sleep_time, 10))
            else:
                time.sleep(min(sleep_time, 10))

    def run_scheduled_task(self, task):
        scheduled_for = task.next_run
        now = time.time()
        if not scheduled_for or not _is_scheduled_run_within_window(task, scheduled_for, now):
            if scheduled_for:
                logging.info(
                    "Skipping overdue task %s; scheduled for %s and outside its run window",
                    task.name,
                    scheduled_for.isoformat(),
                )
                task.next_run = task.find_next_run(datetime.now())
            return

        try:
            self.run_task(task)
        finally:
            _reschedule_after_scheduled_run(task, scheduled_for, datetime.now())

    def run_scheduled_prune(self, task):
        scheduled_for = task.next_prune_run
        schedule = task["prune-schedule"]
        if not scheduled_for or not schedule:
            return
        timestamps = _local_wall_timestamps(scheduled_for)
        now = time.time()
        if timestamps and now < timestamps[0]:
            return
        task.next_prune_run = task.find_next_run(datetime.fromtimestamp(now), schedule=schedule)
        if not timestamps or now - timestamps[0] > _PRUNE_SCHEDULE_WINDOW:
            logging.info("Skipping overdue scheduled prune for %s", task.name)
            return
        if not self._config_matches_loaded():
            self._record_maintenance_result(task, "maintenance_prune", "failed", "Configuration changed or is unavailable; restart the service.")
            return
        try:
            self.run_task(task, action="scheduled-prune", authorized_schedule=schedule,
                          scheduled_timestamp=timestamps[0])
        finally:
            current_schedule = task["prune-schedule"]
            task.next_prune_run = (
                task.find_next_run(datetime.now(), schedule=current_schedule)
                if current_schedule else None
            )

    def run_scheduled_check(self, task, schedule_key):
        if schedule_key not in {"check-schedule", "check-data-schedule"}:
            raise ValueError("Invalid check schedule")
        attribute = _MAINTENANCE_SCHEDULES[schedule_key]
        scheduled_for = getattr(task, attribute)
        schedule = task[schedule_key]
        if not scheduled_for or not schedule:
            return
        timestamps = _local_wall_timestamps(scheduled_for)
        now = time.time()
        if timestamps and now < timestamps[0]:
            return
        setattr(task, attribute, task.find_next_run(datetime.fromtimestamp(now), schedule=schedule))
        if not timestamps or now - timestamps[0] > _CHECK_SCHEDULE_WINDOW:
            logging.info("Skipping overdue scheduled check for %s", task.name)
            return
        action = "maintenance-check-data" if schedule_key == "check-data-schedule" else "maintenance-check"
        operation = action.replace("-", "_")
        if not self._config_matches_loaded() or not task["repository"] or (
            action == "maintenance-check-data" and not task["check-data-subset"]
        ):
            self._record_maintenance_result(task, operation, "failed", "Check configuration is incomplete or changed; restart the service.")
            return
        try:
            self.run_task(task, action=action)
        finally:
            current_schedule = task[schedule_key]
            setattr(task, attribute, task.find_next_run(datetime.now(), schedule=current_schedule) if current_schedule else None)

    def check_stale_tasks(self):
        now = time.time()
        for task in self.tasks:
            status = task_status(task, self.state, now)
            notified = (
                self.state.get(task.name, "stale_notified", fallback="")
                if self.state.has_section(task.name)
                else ""
            )
            if status["freshness"] == "stale" and status["activity"] not in {
                "running",
                "starting",
            }:
                if notified or "stale" not in task["notification-events"]:
                    continue
                message = (
                    f"Task {task.name} has a stale backup; last successful backup "
                    f"{_format_status_time(status['successful_backup_at'], now)}."
                )
                if task["notifications"]:
                    self.notify(message, "Backup is stale")
                self.send_external_notifications(task, "stale", message)
                self.save_state(task.name, {"stale_notified": now})
            elif status["freshness"] != "stale" and notified:
                self.save_state(task.name, {"stale_notified": ""})

    def proc_webui(self):
        time.sleep(1)  # Wait for the gui to come up so we can show errors
        try:
            # TO DO: Stop the web server after a period of inactivity (to release memory but also for security)
            self.webui_server = TCPServer(self.webui_listen, WebRequestHandler)
            self.webui_listen = self.webui_server.server_address  # In case we use automatic assignment
            self.webui_token = ""
            self.webui_url = f"http://{self.webui_listen[0]}:{self.webui_listen[1]}/?token={self.webui_token}"
            logging.info(f"webui running at {self.webui_url}")
            self.webui_server.serve_forever()
        except Exception as e:
            logging.error(f"webui error: {type(e).__name__} '{e}'")
            self.notify(str(e), "Webui couldn't start")

    def run_task(self, task, action="run", *, queued=False, authorized_schedule=None, scheduled_timestamp=None):
        task_finished = getattr(self, "_task_finished", None)
        if task_finished:
            task_finished.clear()
        task_cancel_event = getattr(self, "_task_cancel_event", None)
        lock = getattr(self, "_active_task_lock", None)
        guard = None
        if lock:
            with lock:
                if task_cancel_event:
                    task_cancel_event.clear()
                self._task_cancelled = False
                self._active_task_name = task.name
                if queued:
                    self._pending_manual_tasks.remove((task.name, action))
                    guard = getattr(self, "_pending_manual_guards", {}).pop(task.name, None)
        else:
            self._task_cancelled = False
            self._active_task_name = task.name
        try:
            if action == "unlock":
                self._run_unlock(task)
            elif action == "scheduled-prune":
                now = time.time()
                try:
                    group = _retention_group(task)
                except ValueError:
                    group = None
                if (not authorized_schedule or task["prune-schedule"] != authorized_schedule
                        or not self._config_matches_loaded()
                        or not isinstance(scheduled_timestamp, (int, float))
                        or not 0 <= now - scheduled_timestamp <= _PRUNE_SCHEDULE_WINDOW
                        or not task["repository"] or not task["retention-policy"] or not group):
                    self._record_maintenance_result(task, "maintenance_prune", "failed", "Scheduled prune is not authorized or its configuration is incomplete.")
                else:
                    self._run_maintenance(task, "maintenance-preview", automatic=True)
                    section = self.state[task.name]
                    token = section.get("maintenance_preview_token", "")
                    if section.get("maintenance_preview_status", "") == "success" and token:
                        self._run_maintenance(task, "maintenance-prune", preview_token=token,
                                              automatic=True, authorized_schedule=authorized_schedule)
                    else:
                        result = "cancelled" if self.cancel_event.is_set() or self._task_cancel_event.is_set() else "failed"
                        self._record_maintenance_result(task, "maintenance_prune", result, "Scheduled preview did not complete successfully.")
            elif action in {"maintenance-check", "maintenance-check-data", "maintenance-prune", "maintenance-preview"}:
                if action == "maintenance-prune" and (
                    not queued or guard is None or not self._maintenance_guard_matches(task, *guard)
                ):
                    self._record_maintenance_result(task, "maintenance_prune", "failed", "Confirmed preview is no longer valid.")
                else:
                    self._run_maintenance(task, action, preview_token=guard[2] if guard and action == "maintenance-prune" else None)
            else:
                self._run_task(task)
            state = getattr(self, "state", None)
            preserve = None
            if state is not None and state.has_section(task.name):
                field = {
                    "unlock": "unlock_log_file",
                    "maintenance-check": "maintenance_check_log_file",
                    "maintenance-check-data": "maintenance_check_data_log_file",
                    "maintenance-prune": "maintenance_prune_log_file",
                    "scheduled-prune": "maintenance_prune_log_file",
                    "maintenance-preview": "maintenance_preview_log_file",
                }.get(action, "log_file")
                preserve = state[task.name].get(field, "", raw=True)
            self.prune_old_logs(task, preserve=preserve)
        finally:
            if lock:
                with lock:
                    self._active_task_name = None
                    if task_cancel_event:
                        task_cancel_event.clear()
            else:
                self._active_task_name = None
            if task_finished:
                task_finished.set()

    def _run_unlock(self, task):
        self._run_repository_operation(task, "unlock", ["unlock"])

    def _check_history_values(self, task, operation, result, started, finished, exit_code, log_file):
        if operation not in _CHECK_OPERATIONS:
            return {}
        section = self.state[task.name] if self.state.has_section(task.name) else None
        history = _read_run_history(section, f"{operation}_history")
        history.append({
            "finished": finished, "status": result, "duration": max(0, finished - started),
            "exit_code": exit_code if isinstance(exit_code, int) else None,
            "log_file": log_file,
        })
        return {f"{operation}_history": _encode_run_history(history)}

    def _notify_check_result(self, task, operation, result):
        if operation not in _CHECK_OPERATIONS:
            return
        events = task["check-notification-events"]
        event = f"{_CHECK_OPERATIONS[operation]}-{result}"
        if events and event in events and self._config_matches_loaded():
            self.send_external_notifications(task, event, f"Repository {_CHECK_OPERATIONS[operation]} check: {result}", events=events)

    def _record_maintenance_result(self, task, operation, result, message):
        log_file = Path(PROG_HOME, "logs", f"{urllib.parse.quote(task.name, safe='')}-{operation}-{uuid.uuid4().hex}.txt")
        try:
            _ensure_private_directory(log_file.parent)
            with _open_private_text(log_file, encoding="utf-8", errors="replace") as log:
                log.write(message + "\n")
        except (OSError, ValueError):
            logging.warning("Could not write private %s log for %s", operation, task.name)
            log_file = Path("-")
        now = time.time()
        self.save_state(task.name, {
            f"{operation}_status": result, f"{operation}_started": now,
            f"{operation}_finished": now, f"{operation}_exit_code": "",
            f"{operation}_log_file": log_file.name,
            **self._check_history_values(task, operation, result, now, now, "", log_file.name),
        })
        self.set_status(f"{operation} for {task.name}: {result}")
        if task["notifications"]:
            self.notify(f"{operation.replace('_', ' ').title()} for {task.name}: {result}")
        self._notify_check_result(task, operation, result)

    def _run_maintenance(self, task, action, *, preview_token=None, automatic=False, authorized_schedule=None):
        if action == "maintenance-check":
            self._run_repository_operation(task, "maintenance_check", ["check"])
        elif action == "maintenance-check-data":
            subset = _check_data_subset(task["check-data-subset"] or "")
            if not subset:
                raise ValueError("Check data subset must be explicitly configured")
            self._run_repository_operation(task, "maintenance_check_data", ["check", "--read-data-subset", subset])
        elif action == "maintenance-prune":
            fingerprint = _maintenance_fingerprint(task, "maintenance-prune")
            if (automatic and (not authorized_schedule or task["prune-schedule"] != authorized_schedule)
                    or not self._maintenance_guard_matches(task, action, fingerprint, preview_token)):
                self._record_maintenance_result(task, "maintenance_prune", "failed", "Confirmed preview is no longer valid.")
                return
            self._run_maintenance(task, "maintenance-preview", automatic=True)
            section = self.state[task.name]
            current_token = section.get("maintenance_preview_token", "")
            try:
                removals = json.loads(section.get("maintenance_preview_removals", "[]"))
            except ValueError:
                removals = None
            valid = (
                section.get("maintenance_preview_status", "") == "success"
                and current_token == preview_token
                and fingerprint == _maintenance_fingerprint(task, "maintenance-prune")
                and (not automatic or task["prune-schedule"] == authorized_schedule)
                and self._config_matches_loaded()
                and isinstance(removals, list)
                and len(removals) <= 256
                and all(isinstance(item, str) and re.fullmatch(r"[0-9a-f]{64}", item) for item in removals)
            )
            self.save_state(task.name, {"maintenance_preview_token": ""})
            if self.cancel_event.is_set() or self._task_cancel_event.is_set():
                self._record_maintenance_result(task, "maintenance_prune", "cancelled", "Prune cancelled before deletion.")
            elif not valid:
                self._record_maintenance_result(task, "maintenance_prune", "failed", "Preview changed, failed, or exceeds the removal limit; no snapshots were removed.")
            elif not removals:
                self._record_maintenance_result(task, "maintenance_prune", "success", "No snapshots to remove.")
            else:
                self._run_repository_operation(task, "maintenance_prune", ["forget", "--prune", *removals])
        elif action == "maintenance-preview":
            policy = _retention_args(task["retention-policy"])
            if not policy:
                raise ValueError("Cannot apply retention without a retention policy")
            group = _retention_group(task)
            command = ["forget", *policy, "--dry-run"]
            if group:
                command.extend(["--json", "--group-by", "host,paths,tags", f"--host={group[0]}"])
            self._run_repository_operation(
                task, action.replace("-", "_"), command, preview_group=group, notify=not automatic,
            )
        else:
            raise ValueError(f"unsupported maintenance action: {action}")

    def _run_repository_operation(self, task, operation, command, *, preview_group=None, notify=True):
        log_file = Path(
            PROG_HOME, "logs",
            f"{urllib.parse.quote(task.name, safe='')}-{operation}-{uuid.uuid4().hex}.txt",
        )
        log_fd = None
        try:
            _ensure_private_directory(log_file.parent)
            log_fd = _open_private_text(log_file, encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            logging.warning("Could not open private %s log for %s", operation, task.name)
            log_file = Path("-")

        started = time.time()
        self.save_state(task.name, {
            f"{operation}_status": "running",
            f"{operation}_started": started,
            f"{operation}_finished": "",
            f"{operation}_exit_code": "",
            f"{operation}_log_file": log_file.name,
            **({"maintenance_preview_token": "", "maintenance_preview_fingerprint": "",
                "maintenance_preview_removals": ""} if operation == "maintenance_preview" else {}),
        })
        self.set_status(f"{operation} for {task.name}", True)
        result = "failed"
        exit_code = ""
        process = None
        captured = None
        preview_values = {}
        try:
            if self.cancel_event.is_set() or self._task_cancel_event.is_set():
                result = "cancelled"
            else:
                if operation == "maintenance_prune" and not log_fd:
                    raise OSError("A private log is required for pruning")
                if preview_group:
                    if not log_fd:
                        raise OSError("A private log is required for a grouped preview")
                    captured = tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace")
                process = task.run(
                    command, stdout=captured or log_fd or subprocess.DEVNULL,
                    stderr=STDOUT, update_schedule=False,
                )
                self._set_active_process(process)
                while process.poll() is None:
                    if self.cancel_event.is_set() or self._task_cancel_event.is_set():
                        self._terminate_active_process(cancelled=True)
                    self._task_cancel_event.wait(0.25)
                exit_code = process.wait()
                result = "cancelled" if self._task_cancelled else (
                    "success" if exit_code == 0 else "failed"
                )
                if captured and result == "success":
                    captured.seek(0)
                    preview_text, removals = _retention_group_preview(captured, preview_group)
                    log_fd.write(preview_text)
                    log_fd.flush()
                    fingerprint = _maintenance_fingerprint(task, "maintenance-preview")
                    token = hashlib.sha256((fingerprint + "\n" + preview_text).encode("utf-8")).hexdigest()
                    preview_values = {
                        "maintenance_preview_token": token,
                        "maintenance_preview_fingerprint": fingerprint,
                        "maintenance_preview_removals": json.dumps(removals if len(removals) <= 256 else None),
                    }
                elif captured and log_fd:
                    log_fd.write("Restic preview did not complete successfully.\n")
        except (OSError, ValueError, TypeError):
            result = "failed"
            preview_values = {}
            logging.exception("Could not run Restic %s for task %s", operation, task.name)
            if log_fd:
                try:
                    log_fd.write("Unable to start or interpret the Restic operation.\n")
                except OSError:
                    pass
        finally:
            if captured:
                captured.close()
            process_running = process is not None and process.poll() is None
            if os.name == "posix" and isinstance(process, Popen):
                process_running = _process_group_is_running(process.pid)
            if process_running:
                self._terminate_active_process(cancelled=False)
            self._set_active_process(None)
            if log_fd:
                try:
                    log_fd.close()
                except OSError:
                    logging.warning("Could not close private %s log for %s", operation, task.name)
                    result = "failed"
                    preview_values = {}
            finished = time.time()
            self.save_state(task.name, {
                f"{operation}_status": result,
                f"{operation}_finished": finished,
                f"{operation}_exit_code": exit_code,
                **preview_values,
                **self._check_history_values(task, operation, result, started, finished, exit_code, log_file.name),
            })
            self.set_status(f"{operation} for {task.name}: {result}")
            if notify and task["notifications"]:
                self.notify(f"{operation.replace('_', ' ').title()} for {task.name}: {result}")
            self._notify_check_result(task, operation, result)

    def _run_task(self, task):
        with ExitStack() as cleanup:
            try:
                self._run_task_impl(task, cleanup)
            except Exception:
                section = self.state[task.name] if self.state.has_section(task.name) else None
                started = _state_number(section, "started")
                if started is not None:
                    now = time.time()
                    history = _history_with_legacy(task, self.state)
                    history.append({
                        "finished": now,
                        "status": "interrupted",
                        "duration": max(0, now - started),
                        "exit_code": None,
                        "log_file": section.get("log_file", fallback="", raw=True),
                    })
                    self.save_state(task.name, {
                        "started": 0,
                        "pid": 0,
                        "last_run_started": started,
                        "last_run_status": "interrupted",
                        "last_run_finished": now,
                        "last_run_duration": max(0, now - started),
                        "run_history": _encode_run_history(history),
                    })
                raise

    def _run_task_impl(self, task, cleanup):
        previous_history = _history_with_legacy(task, getattr(self, "state", None))
        try:
            safe_name = urllib.parse.quote(task.name, safe="")
            log_file = Path(
                PROG_HOME, "logs",
                f"{time.strftime('%Y.%m.%d_%H.%M')}-@{uuid.uuid4().hex}@{safe_name}.txt",
            )
            _ensure_private_directory(log_file.parent)
            log_fd = _open_private_text(log_file, encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            logging.warning("Could not open private task log; Restic output will not be recorded")
            log_file = Path("-")
            log_fd = None

        def close_unfinished_log():
            if log_fd:
                try:
                    log_fd.close()
                except OSError:
                    logging.warning("Could not finish private task log")

        cleanup.callback(close_unfinished_log)

        if _is_backup_task(task):  # and task.verbose < 2:
            log_filter = re.compile(r"^unchanged\\s/")
        else:
            log_filter = None

        started_at = time.time()
        self.save_state(
            task.name,
            {
                "started": started_at,
                "pid": 0,
                "last_run_started": started_at,
                "last_run_finished": 0,
                "last_run_duration": 0,
                "last_run_status": "running",
                "log_file": log_file.name,
            },
        )
        self.set_status(f"running task {task.name}", True)
        if task["notifications"]:
            self.notify(f"Running task {task.name}")

        def task_log(line):
            nonlocal log_fd
            if log_fd:
                try:
                    log_fd.write(line + "\n")
                    log_fd.flush()
                except OSError:
                    logging.warning("Could not write private task log; remaining Restic output will not be recorded")
                    try:
                        log_fd.close()
                    except OSError:
                        pass
                    log_fd = None

        idle_timeout = task["idle-timeout"] if _is_backup_task(task) else None
        retry_attempts = task["retry-attempts"]
        retry_delay = task["retry-delay"]
        if retry_attempts is None:
            retry_attempts = 5
        if retry_delay is None:
            retry_delay = 10

        def try_run(cmd_args=[]):
            cancel_event = getattr(self, "cancel_event", None)
            task_cancel_event = getattr(self, "_task_cancel_event", None)
            if (
                cancel_event and cancel_event.is_set()
                or task_cancel_event and task_cancel_event.is_set()
            ):
                self._task_cancelled = True
                return None, -signal.SIGINT, False, False, False, False

            self.save_state(task.name, {"pid": 0, "last_run_status": "running"})
            try:
                proc = task.run(cmd_args, stdout=PIPE, stderr=STDOUT)
            except SourcePreconditionError as error:
                logging.error("%s", error)
                task_log(str(error))
                return None, -1, False, False, False, False
            except OSError:
                logging.error("Unable to start Restic for task %s", task.name)
                task_log("Unable to start Restic.")
                return None, -1, False, False, False, False

            last_line = None
            transient_error = False
            permanent_error = False
            timed_out = False
            output_queue = Queue(maxsize=256)
            output_done = object()
            reader = None

            def read_output():
                try:
                    for output_line in proc.stdout:
                        output_queue.put(output_line)
                except OSError as error:
                    output_queue.put(error)
                finally:
                    close_output = getattr(proc.stdout, "close", None)
                    if close_output:
                        try:
                            close_output()
                        except OSError:
                            pass
                    output_queue.put(output_done)

            try:
                self._set_active_process(proc)
                self.save_state(task.name, {"pid": proc.pid})
                task_log("Restic output:\n ")
                reader = Thread(target=read_output, name=f"output-{task.name}", daemon=True)
                reader.start()
                last_output_at = time.monotonic()

                while True:
                    process_running = not hasattr(proc, "poll") or proc.poll() is None
                    if os.name == "posix" and isinstance(proc, Popen):
                        process_running = _process_group_is_running(proc.pid)
                    if cancel_event and cancel_event.is_set():
                        self._cancel_active_process()
                    if task_cancel_event and task_cancel_event.is_set():
                        self._terminate_active_process(cancelled=True)
                    elapsed = time.monotonic() - last_output_at
                    if idle_timeout and elapsed >= idle_timeout and process_running:
                        timed_out = True
                        self._terminate_active_process(cancelled=False)

                    wait_time = 0.25
                    if idle_timeout:
                        wait_time = min(wait_time, max(0, idle_timeout - elapsed))
                    try:
                        line = output_queue.get(timeout=wait_time)
                    except Empty:
                        continue
                    if line is output_done:
                        break
                    if isinstance(line, OSError):
                        logging.warning(
                            "Could not read output from task %s (%s)",
                            task.name,
                            type(line).__name__,
                        )
                        continue

                    line = line.decode("utf-8", errors="replace") if isinstance(line, bytes) else line
                    last_output_at = time.monotonic()
                    if "fatal:" in line.casefold():
                        transient_error |= _is_transient_restic_error(line)
                    permanent_error |= _is_permanent_restic_error(line)
                    if not log_filter or not log_filter.match(line):
                        task_log(line.strip())
                        last_line = line.strip()

                ret = proc.wait()
                task_log(f" \nRestic exit code: {ret}\n ")
                return (
                    last_line,
                    ret,
                    True,
                    timed_out,
                    transient_error,
                    permanent_error,
                )
            finally:
                process_running = isinstance(proc, Popen) and proc.poll() is None
                if os.name == "posix" and isinstance(proc, Popen):
                    process_running = _process_group_is_running(proc.pid)
                if process_running:
                    self._terminate_active_process(cancelled=False)
                self._set_active_process(None)
                if reader:
                    reader.join(timeout=1)

        last_line, ret, process_started, timed_out, transient_error, permanent_error = try_run()

        # This naive method could be a problem, we should check the lock time ourselves
        # see https://github.com/restic/restic/pull/2391
        if ret == 1 and last_line and "remove stale locks" in last_line:
            logging.warning("task failed because of a stale lock. attempting unlock...")
            (
                _unlock_line,
                unlock_ret,
                _unlock_started,
                _unlock_timed_out,
                _unlock_transient,
                _unlock_permanent,
            ) = try_run(["unlock"])
            if unlock_ret == 0:
                (
                    last_line,
                    ret,
                    process_started,
                    timed_out,
                    transient_error,
                    permanent_error,
                ) = try_run()

        retry_number = 0
        while (
            retry_number < retry_attempts
            and ret == 1
            and process_started
            and not timed_out
            and not self._task_cancelled
            and _is_backup_task(task)
            and not _has_dry_run(task)
            and transient_error
            and not permanent_error
        ):
            delay = min(retry_delay * (2**retry_number), 120)
            retry_number += 1
            logging.warning(
                "Transient Restic network error for task %s; retry %d/%d in %d seconds",
                task.name,
                retry_number,
                retry_attempts,
                delay,
            )
            task_log(
                f"Transient network error; retry {retry_number}/{retry_attempts} "
                f"in {delay} seconds."
            )
            self.save_state(task.name, {"pid": 0, "last_run_status": "retrying"})
            if self._wait_for_retry(delay):
                self._task_cancelled = True
                ret = -signal.SIGINT
                process_started = True
                break
            (
                last_line,
                ret,
                process_started,
                timed_out,
                transient_error,
                permanent_error,
            ) = try_run()

        task.set_last_run()
        cleanup.pop_all()
        if log_fd:
            try:
                log_fd.close()
            except OSError:
                logging.warning("Could not finish private task log")
                log_fd = None

        if timed_out:
            run_status = "timed_out"
        elif self._task_cancelled:
            run_status = "cancelled"
        else:
            run_status = _classify_task_result(task, ret, process_started=process_started)
        finished_at = time.time()
        if run_status == "timed_out":
            status_txt = f"task {task.name} timed out due to inactivity."
        elif run_status == "cancelled":
            status_txt = f"task {task.name} was cancelled."
        elif run_status == "partial":
            status_txt = f"task {task.name} finished with some warnings..."
        elif run_status == "interrupted":
            status_txt = f"task {task.name} was interrupted."
        elif ret == 0:
            status_txt = f"task {task.name} finished successfully."
        else:
            status_txt = f"task {task.name} FAILED with exit code: {ret} !"
            if log_file.exists():
                logging.error(f"Check log file: {log_file}")

        state_values = {
            "started": 0,
            "pid": 0,
            "last_run": finished_at,
            "exit_code": ret,
            "last_run_finished": finished_at,
            "last_run_duration": max(0, finished_at - started_at),
            "last_run_status": run_status,
            "last_completed_status": run_status,
            "last_completed_exit_code": ret,
            "last_completed_duration": max(0, finished_at - started_at),
        }
        state = getattr(self, "state", None)
        section = state[task.name] if state is not None and state.has_section(task.name) else None
        history = _read_run_history(section) or previous_history
        history.append({
            "finished": finished_at,
            "status": run_status,
            "duration": max(0, finished_at - started_at),
            "exit_code": ret,
            "log_file": log_file.name if log_file.name != "-" else "",
        })
        state_values["run_history"] = _encode_run_history(history)
        if _is_successful_backup(task, run_status):
            state_values["last_successful_backup"] = finished_at
            state_values["stale_notified"] = ""
        self.save_state(task.name, state_values)
        self.set_status(status_txt)
        if run_status == "partial":
            event = "partial"
        elif run_status != "success":
            event = "error"
        elif _is_successful_backup(task, run_status):
            event = "success"
        else:
            event = None
        if event:
            self.send_external_notifications(task, event, status_txt)
        if task["notifications"] and ret == 0 and run_status not in {"cancelled", "timed_out"}:
            self.notify(status_txt)
        if task["notifications"] and (ret != 0 or run_status in {"cancelled", "timed_out"}):
            self.notify(
                "See the private task log for details." if log_fd else "Private task log unavailable.",
                status_txt,
            )

    def run(self, profile, args=[]):
        self.webui_listen = ("127.0.0.1", 8711)  # 0
        self.webui_server = None
        self.webui_url = None
        self.running = True
        self.status = None
        self.gui = None
        self.cancel_event.clear()

        self.save_state(
            "__prestic__",
            {"pid": os.getpid(), "control_token": self._control_token},
        )
        self.set_status("service started")

        Thread(target=self.proc_control, name="task-control", daemon=True).start()
        Thread(target=self.proc_scheduler, name="scheduler").start()
        if self.headless:
            self.webui_server = None
            self.gui = None
        else:
            Thread(target=self.proc_webui, name="webui").start()

            try:
                from PIL import Image
                import pystray

                icon = Image.open(PROG_ICON_PATH).convert("RGBA")
                self.icons = {
                    "norm": icon,
                    "busy": Image.alpha_composite(Image.new("RGBA", icon.size, (0, 0, 0, 255)), icon),
                    "fail": Image.open(PROG_ICON_PATH.parent / "icon-err.png").convert("RGBA"),
                }

                def make_cb(fn, arg):  # Binds fn to arg
                    return lambda: fn(arg)

                def on_run_now_click(task):
                    self._gui_task_action(task, "run")

                def on_unlock_click(task):
                    self._gui_task_action(task, "unlock")

                def on_stop_click(task):
                    self._gui_task_action(task, "stop")

                def on_log_click(task):
                    if log_file := self.state[task.name].get("log_file", ""):
                        os_open_url(Path(PROG_HOME, "logs", log_file))

                def on_unlock_log_click(task):
                    log_file = self.state.get(task.name, "unlock_log_file", fallback="")
                    if log_file and log_file != "-" and Path(log_file).name == log_file:
                        os_open_url(Path(PROG_HOME, "logs", log_file))

                def tasks_menu():
                    for task in self.tasks:
                        status = task_status(task, self.state)
                        activity = (
                            f"{status['activity'].title()} for "
                            f"{_format_duration(status['active_duration'])}"
                            if status["activity"] in {"running", "starting", "retrying"}
                            else status["attempt_status"]
                        )
                        task_menu = pystray.Menu(
                            pystray.MenuItem(task.description, lambda: 1),
                            pystray.Menu.SEPARATOR,
                            pystray.MenuItem(f"Status: {activity}", lambda: 1),
                            pystray.MenuItem(
                                f"Last completed: {status['completed_status']} "
                                f"{time_diff(datetime.fromtimestamp(status['completed_at'])) if status['completed_at'] else 'never'} "
                                f"({_format_duration(status['completed_duration'])})",
                                lambda: 1,
                            ),
                            pystray.MenuItem(
                                f"Last successful backup: "
                                f"{time_diff(datetime.fromtimestamp(status['successful_backup_at'])) if status['successful_backup_at'] else 'never'}",
                                lambda: 1,
                            ),
                            pystray.MenuItem(f"Freshness: {status['freshness']}", lambda: 1),
                            pystray.MenuItem(
                                f"Last unlock: {self.state.get(task.name, 'unlock_status', fallback='never')}",
                                lambda: 1,
                            ),
                            pystray.Menu.SEPARATOR,
                            pystray.MenuItem(f"Next run: {time_diff(task.next_run)}", lambda: 1),
                            pystray.MenuItem(
                                f"Last log: {time_diff(task.last_run)}", make_cb(on_log_click, task)
                            ),
                            pystray.MenuItem("Last unlock log", make_cb(on_unlock_log_click, task)),
                            pystray.Menu.SEPARATOR,
                            pystray.MenuItem("Run Now", make_cb(on_run_now_click, task)),
                            pystray.MenuItem("Stop", make_cb(on_stop_click, task)),
                            pystray.MenuItem("Unlock stale locks", make_cb(on_unlock_click, task)),
                        )
                        yield pystray.MenuItem(task.name, task_menu)

                self.gui = pystray.Icon(
                    name=PROG_NAME,
                    icon=icon,
                    menu=pystray.Menu(
                        pystray.MenuItem("Tasks", pystray.Menu(tasks_menu)),
                        pystray.MenuItem(
                            lambda _item: "Restic: available in PATH" if restic_on_path()
                            else "Warning: Restic not in PATH",
                            lambda: None,
                        ),
                        pystray.MenuItem("Install Restic", self._gui_install_restic),
                        pystray.MenuItem("Open web interface", lambda: os_open_url(self.webui_url)),
                        pystray.MenuItem("Open prestic folder", lambda: os_open_url(PROG_HOME)),
                        pystray.MenuItem("Reload config", lambda: self.load_config()),
                        pystray.MenuItem("Quit", lambda: self.stop()),
                    ),
                )
                self.set_status(self.status)
                def gui_ready(icon):
                    icon.visible = True
                    if not restic_on_path():
                        self.notify("Restic is not in PATH. Use Install Restic to install it.", "Restic")

                self.gui.run(setup=gui_ready)
            except Exception as e:
                logging.warning("pystray (gui) couldn't be initialized...")
                logging.warning(f"proc_gui error: {type(e).__name__} '{e}'")

        while self.running:
            self.cancel_event.wait(60)

    def stop(self, rc=0):
        logging.info("shutting down...")
        self.running = False
        self._control_event.set()
        self._scheduler_event.set()
        self._cancel_active_process()
        if self.gui:
            self.gui.visible = False
        if self.webui_server:
            Thread(target=self.webui_server.shutdown, daemon=True).start()
        if not self._task_finished.wait(self.shutdown_grace_seconds + 5):
            logging.error("Active backup did not finish cleanup after process termination")
        os._exit(rc)


class KeyringHandler(BaseHandler):
    """Keyring manager (basically a `keyring` clone)"""

    def run(self, profile, args=[]):
        if len(args) != 2 or args[0] not in ["get", "set", "del"]:
            exit("Usage: get|set|del username")
        try:
            if args[0] == "get":
                ret = keyring.get_password(PROG_NAME, args[1])
                if ret is None:
                    exit("Error: Not found")
                print(ret, end="")
            elif args[0] == "set":
                keyring.set_password(PROG_NAME, args[1], getpass())
                print("OK")
            elif args[0] == "del":
                keyring.delete_password(PROG_NAME, args[1])
                print("OK")
        except Exception as e:
            exit(f"Error: {repr(e)}")


class CommandHandler(BaseHandler):
    """Run a single command and output to stdout"""

    def run(self, profile_name, args=[]):
        profile = self.profiles.get(profile_name)
        if profile:
            logging.info(f"profile: {profile.name} ({profile.description})")
            try:
                exit(profile.run(args).wait())
            except SourcePreconditionError as error:
                logging.error("%s", error)
                exit(-1)
            except OSError as e:
                logging.error(f"unable to start restic: {e}")
        else:
            logging.error(f"profile {profile_name} does not exist")
            self.dump_profiles()
        exit(-1)


class _HtmlFragment(str):
    pass


def _web_link(href, label, css_class=None):
    class_attr = f" class='{html.escape(str(css_class), quote=True)}'" if css_class else ""
    return _HtmlFragment(
        f"<a{class_attr} href='{html.escape(str(href), quote=True)}'>"
        f"{html.escape(str(label), quote=True)}</a>"
    )


def _web_component(value):
    return urllib.parse.quote(str(value), safe="")


def _web_cell(value):
    return str(value) if isinstance(value, _HtmlFragment) else html.escape(str(value), quote=True)


class _WebResticStream:
    def __init__(self, process, timeout):
        self.process = process
        self.timeout = float(timeout)
        if self.timeout < 0:
            raise ValueError("webui-timeout must not be negative")
        self.stopped = Event()
        self.chunks = Queue(maxsize=1)
        self.buffer = b""
        self.eof = False
        self.reader = Thread(target=self._read_output, daemon=True)
        self.reader.start()

    def _read_output(self):
        try:
            while not self.stopped.is_set():
                try:
                    item = (self.process.stdout.read1(65536), None)
                except OSError as error:
                    item = (b"", error)
                while not self.stopped.is_set():
                    try:
                        self.chunks.put(item, timeout=0.1)
                        break
                    except Full:
                        continue
                if not item[0]:
                    break
        finally:
            self.process.stdout.close()

    def _chunk(self):
        if self.eof:
            return b""
        try:
            data, error = self.chunks.get(timeout=self.timeout or None)
        except Empty:
            raise TimeoutError("Restic produced no output before the Web UI timeout") from None
        if error:
            raise error
        if not data:
            self.eof = True
            try:
                self.process.wait(timeout=self.timeout or None)
            except subprocess.TimeoutExpired:
                raise TimeoutError("Restic did not exit before the Web UI timeout") from None
        return data

    def read(self, size=-1):
        if size < 0:
            chunks = [self.buffer]
            self.buffer = b""
            while data := self._chunk():
                chunks.append(data)
            return b"".join(chunks)
        if not self.buffer:
            self.buffer = self._chunk()
        data, self.buffer = self.buffer[:size], self.buffer[size:]
        return data

    def __iter__(self):
        while True:
            while b"\n" not in self.buffer and not self.eof:
                self.buffer += self._chunk()
            if not self.buffer:
                break
            line, separator, self.buffer = self.buffer.partition(b"\n")
            yield line + separator

    def close(self):
        self.stopped.set()
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()
        self.reader.join(timeout=1)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def _web_restic(profile, args):
    timeout = float(profile["webui-timeout"])
    if not 0 <= timeout < float("inf"):
        raise ValueError("webui-timeout must be a non-negative finite number")
    process = profile.run(args, stdout=PIPE, text_output=False, update_schedule=False)
    return _WebResticStream(process, timeout)


class WebRequestHandler(BaseHTTPRequestHandler):
    """Handler"""

    template = """
        <html>
        <head>
            <style>
                h1,h2,h3 {text-align:center; margin: 0.5em;}
                pre {width: min-content;}
                table,pre {margin: 0 auto;}
                table {border-collapse: collapse; }
                thead th {text-align: left; font-weight: bold;}
                tbody tr:hover {background: #eee;}
                table, td, tr, th { border: 1px solid black; padding: .1em .5em;}
                a.download:before {content: '💾'}
                a.file:before {content: '📄'}
                a.dir:before {content: '📁'}
            </style>
        </head>
        <body>%s</body>
        </html>
    """

    profiles = {}
    snapshots_cache = {}
    state = ConfigParser()
    service_status = None

    def gen_table(self, rows, header=None):
        content = "<table>"
        if header:
            content += "<thead><tr><th>" + ("</th><th>".join(_web_cell(cell) for cell in header)) + "</th></tr></thead>"
        content += "<tbody>"
        for row in rows:
            content += "<tr><td>" + ("</td><td>".join(_web_cell(cell) for cell in row)) + "</td></tr>"
        content += "</tbody></table>"
        return content

    def route_home(self):
        table = []
        now = time.time()
        running_tasks = []
        for p in self.profiles.values():
            if not p["repository"]:
                continue
            status = task_status(p, self.state, now)
            if status["activity"] in {"running", "starting", "retrying"}:
                running_tasks.append(p.name)
            activity = (
                f"{status['activity']} for {_format_duration(status['active_duration'])}"
                if status["activity"] in {"running", "starting", "retrying"}
                else f"{status['activity']}; last attempt {status['attempt_status']}"
            )
            completed = (
                f"{status['completed_status']} at "
                f"{_format_status_time(status['completed_at'], now)} "
                f"({_format_duration(status['completed_duration'])})"
            )
            successful = _format_status_time(status["successful_backup_at"], now)
            table.append(
                [
                    p["name"],
                    p["description"],
                    activity,
                    completed,
                    successful,
                    status["freshness"],
                    p["repository"],
                    _web_link(f"/{_web_component(p['name'])}", "snapshots"),
                ]
            )
        service_status = self.service_status
        if service_status is None:
            service_status = (
                f"Running task(s): {', '.join(running_tasks)}"
                if running_tasks
                else "No task currently running"
            )
        header = f"<h3>Service status: {_web_cell(service_status)}</h3>"
        return (
            200,
            header
            + self.gen_table(
                table,
                [
                    "Name",
                    "Description",
                    "Activity",
                    "Last completed run",
                    "Last successful backup",
                    "Freshness",
                    "Repository",
                    "Actions",
                ],
            ),
        )

    def route_snapshots(self, profile_name):
        if not (profile := self.profiles.get(profile_name)):
            return (404, "Profile not found")
        with _web_restic(profile, ["snapshots", "--json"]) as stream:
            data = stream.read()
            if stream.process.returncode:
                return (502, "Unable to list snapshots")
        if not (snapshots := json.loads(data)):
            return (404, "No snapshot found")
        prev_id = None
        table = []
        for s in sorted(snapshots, key=lambda x: x["time"]):
            profile_path = _web_component(profile.name)
            snapshot_path = _web_component(s["short_id"])
            browse = _web_link(f"/{profile_path}/browse/{snapshot_path}/", "browse")
            diff = _web_link(f"/{profile_path}/diff/{_web_component(prev_id)}..{snapshot_path}", "diff")
            links = _HtmlFragment(f"{browse} | {diff}")
            table.append([s["short_id"], format_date(s["time"]), str(s["hostname"]), str(s.get("tags", [])), str(s["paths"]), links])
            prev_id = s["short_id"]
        table.reverse()
        return (200, self.gen_table(table, ["ID", "Time", "Host", "Tags", "Paths", "Actions"]))

    def route_diff(self, profile_name, snapshot1, snapshot2):
        if not (profile := self.profiles.get(profile_name)):
            return (404, "Profile not found")
        return (200, _web_restic(profile, ["diff", snapshot1, snapshot2]), "text/plain")

    def route_download(self, profile_name, snapshot_id, browse_path):
        if not (profile := self.profiles.get(profile_name)):
            return (404, "Profile not found")
        stream = _web_restic(profile, ["dump", snapshot_id, browse_path])
        content_type, _encoding = mimetypes.guess_type(browse_path)
        return (
            200,
            stream,
            content_type or "application/octet-stream",
            {
                "Content-Disposition": "attachment",
                "Content-Security-Policy": "default-src 'none'; sandbox",
            },
        )

    def route_browse(self, profile_name, snapshot_id, browse_path=None):
        if not (profile := self.profiles.get(profile_name)):
            return (404, "Profile not found")

        path = str(PurePosixPath(browse_path or "/")).strip("/")

        cache_key = (profile, snapshot_id)
        if cache_key not in self.snapshots_cache:
            self.snapshots_cache.clear()
            files = {}
            with _web_restic(profile, ["ls", "--json", snapshot_id]) as stream:
                for line in stream:
                    f = json.loads(line)
                    if f and f["struct_type"] == "node":
                        parent_path = str(PurePosixPath(f["path"]).parent).strip("/")
                        node_path = str(PurePosixPath(f["path"])).strip("/")
                        if f["type"] == "dir" and node_path not in files:
                            files[node_path] = []
                        if parent_path not in files:
                            files[parent_path] = []
                        files[parent_path].append([f["name"], f["type"], f["size"] if "size" in f else "", f["mtime"]])
                if stream.process.returncode:
                    return (502, "Unable to list snapshot")
            self.snapshots_cache[cache_key] = files

        if path not in self.snapshots_cache[cache_key]:
            return (404, "Path not found")

        files = sorted(self.snapshots_cache[cache_key][path], key=lambda x: x[1])
        table = []
        profile_path = _web_component(profile.name)
        snapshot_path = _web_component(snapshot_id)
        encoded_path = urllib.parse.quote(path, safe="/")

        if browse_path:
            table.append([_web_link(f"/{profile_path}/browse/{snapshot_path}/{encoded_path}/..", "..", "dir"), "", "", ""])

        for name, type, size, mtime in files:
            encoded_name = _web_component(name)
            dl_url = f"/{profile_path}/download/{snapshot_path}/{encoded_path}/{encoded_name}"
            nav_url = f"/{profile_path}/browse/{snapshot_path}/{encoded_path}/{encoded_name}" if type == 'dir' else dl_url
            table.append([_web_link(nav_url, name, type), str(size), format_date(mtime), _web_link(dl_url, "Download")])

        return (200, self.gen_table(table, ["Name", "Size", "Date modified", "Download"]))

    def respond(self, code, content, content_type="text/html; charset=utf-8", headers=None):
        try:
            self.send_response(code)
            self.send_header("Content-type", content_type)
            self.send_header("X-Content-Type-Options", "nosniff")
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            if type(content) is str:
                segments = []
                path = urllib.parse.unquote(self.path.split("?")[0])
                path = PurePosixPath(path)
                while str(path) != "/":
                    segments.append(_web_link(urllib.parse.quote(str(path), safe="/"), path.name))
                    path = path.parent
                segments.append(_web_link("/", "Home"))
                content = f"<h2>{' / '.join(reversed(segments))}</h2>" + content
                self.wfile.write((self.template % content).encode("utf-8"))
            elif type(content) is bytes:
                self.wfile.write(content)
            else:
                while data := content.read(64 * 1024):
                    self.wfile.write(data)
        except TimeoutError:
            self.close_connection = True
            logging.warning("Restic Web UI operation timed out")
        finally:
            if isinstance(content, _WebResticStream):
                content.close()

    def _local_request(self):
        hosts = self.headers.get_all("Host", [])
        origins = self.headers.get_all("Origin", [])
        if len(hosts) != 1 or len(origins) > 1:
            return False
        if any(ord(char) <= 32 or ord(char) == 127 for value in hosts + origins for char in value):
            return False
        try:
            host = urllib.parse.urlsplit(f"//{hosts[0]}")
            if (
                host.hostname not in {"localhost", "127.0.0.1"}
                or host.username is not None
                or host.password is not None
                or host.path
                or host.query
                or host.fragment
                or host.port not in (None, self.server.server_address[1])
            ):
                return False
            if origins:
                origin = urllib.parse.urlsplit(origins[0])
                if (
                    origin.scheme != "http"
                    or origin.hostname != host.hostname
                    or origin.username is not None
                    or origin.password is not None
                    or origin.path
                    or origin.query
                    or origin.fragment
                    or (origin.port if origin.port is not None else 80)
                    != (host.port if host.port is not None else 80)
                ):
                    return False
        except ValueError:
            return False
        return True

    def do_GET(self):
        if not self._local_request():
            self.send_error(403)
            return
        routes = [
            (r"^([^/]+)/diff/([a-z0-9]{6,})\.\.([a-z0-9]{6,})$", self.route_diff),  # Browse files in snapshot
            (r"^([^/]+)/download/([a-z0-9]{6,})(/.*)$", self.route_download),  # Download path in snapshot
            (r"^([^/]+)/browse/([a-z0-9]{6,})(|/.*)$", self.route_browse),  # Browse files in snapshot
            (r"^([^/]+)$", self.route_snapshots),  # list snapshots
            (r"^$", self.route_home),  # list profiles
        ]

        path = urllib.parse.unquote(self.path.split("?")[0])
        path = path.strip("/")

        for route_path, route_action in routes:
            if m := re.match(route_path, path):
                try:
                    self.respond(*route_action(*m.groups()))
                except TimeoutError:
                    self.respond(504, "Restic operation timed out")
                return
        self.respond(404, "Not found")


def time_diff(time, from_time=None):
    if not time:
        return "never"
    from_time = from_time or datetime.now()
    time_diff = (time - from_time).total_seconds()
    days = floor(abs(time_diff) / 86400)
    hours = floor(abs(time_diff) / 3600) % 24
    minutes = floor(abs(time_diff) / 60) % 60
    suffix = "from now" if time_diff > 0 else "ago"
    if abs(time_diff) < 60:
        return "just now"
    return f"{days}d {hours}h {minutes}m {suffix}"


def os_open_url(path):
    if sys.platform == "win32":
        Popen(["start", str(path)], shell=True).wait()
    elif sys.platform == "darwin":
        Popen(["open", str(path)], shell=True).wait()
    else:
        Popen(["xdg-open", str(path)]).wait()


def format_date(dt):
    if type(dt) is str:
        dt = re.sub(r"\.[0-9]{3,}", "", dt)  # Python doesn't like variable ms precision
        dt = datetime.fromisoformat(dt)
    return str(dt)


def parse_size(size):
    if m := re.match(r"^\s*([\d\.]+)\s*([BKMGTP])B?$", f"{size}".upper()):
        return int(float(m.group(1)) * (2 ** (10 * "BKMGTP".index(m.group(2)))))
    elif m := re.match(r"^\s*([\d]+)\s*$", f"{size}"):
        return int(m.group(1))
    return 0


def parse_duration(duration):
    if duration is None or str(duration).strip() == "":
        return None
    match = re.fullmatch(r"\s*(\d+)\s*([a-zA-Z]*)\s*", str(duration))
    if not match:
        raise ValueError("value must be a non-negative duration")
    units = {
        "": 1,
        "s": 1,
        "sec": 1,
        "second": 1,
        "seconds": 1,
        "m": 60,
        "min": 60,
        "minute": 60,
        "minutes": 60,
        "h": 3600,
        "hr": 3600,
        "hour": 3600,
        "hours": 3600,
        "d": 86400,
        "day": 86400,
        "days": 86400,
        "w": 604800,
        "week": 604800,
        "weeks": 604800,
    }
    value, unit = match.groups()
    unit = unit.lower()
    if unit not in units:
        raise ValueError("unsupported duration unit; use seconds, minutes, hours, days or weeks")
    value = int(value)
    if value == 0:
        return None
    return value * units[unit]


def main(argv=None):
    global PROG_HOME

    parser = ArgumentParser(description="Prestic Backup Manager (for restic)")
    parser.add_argument("-c", "--config", default=None, help="config file")
    parser.add_argument("-p", "--profile", default="default", help="profile to use")
    parser.add_argument("--status", action="store_true", help="show task status and backup freshness")
    parser.add_argument("--status-json", action="store_true", help="emit task status as JSON")
    parser.add_argument("--service", const=True, action="store_const", help="start service")
    parser.add_argument(
        "--headless",
        action="store_true",
        help="run service without tray or local web interface (requires --service)",
    )
    parser.add_argument("--data-dir", default=None, help="PRestic state directory")
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="validate configuration without creating state or starting Restic",
    )
    parser.add_argument("--tui", action="store_true", help="show interactive task status")
    parser.add_argument("--install-restic", action="store_true", help="install Restic into the data directory")
    parser.add_argument(
        "--tui-theme",
        choices=("auto", "dark", "light", "high-contrast", "mono"),
        default="auto",
        help="color theme for --tui",
    )
    parser.add_argument("--keyring", const=True, action="store_const", help="keyring management")
    parser.add_argument("command", nargs="*", help="restic command to run...")
    args = parser.parse_args(argv)
    if args.config:
        args.config = str(Path(args.config).expanduser())

    if args.headless and not args.service:
        parser.error("--headless requires --service")
    if args.tui_theme != "auto" and not args.tui:
        parser.error("--tui-theme requires --tui")
    if args.tui and (
        args.status or args.status_json or args.service or args.keyring or args.command
    ):
        parser.error("--tui cannot be combined with another mode or a Restic command")
    if args.check_config and (
        args.status or args.status_json or args.service or args.keyring or args.tui or args.command or args.install_restic
    ):
        parser.error("--check-config cannot be combined with another mode or a Restic command")
    if args.install_restic and (
        args.status or args.status_json or args.service or args.keyring or args.tui or args.command
    ):
        parser.error("--install-restic cannot be combined with another mode or a Restic command")

    selected_prog_home = Path(args.data_dir).expanduser() if args.data_dir else PROG_HOME
    if not selected_prog_home.is_absolute():
        parser.error("--data-dir and PRESTIC_HOME must be absolute paths")
    previous_prog_home = PROG_HOME
    PROG_HOME = selected_prog_home

    logging.basicConfig(format="[%(levelname)s] %(message)s", level=logging.INFO)
    if not restic_on_path():
        logging.warning("Restic is not in PATH; use --install-restic or configure executable")

    previous_sigterm_handler = None
    handler = None
    try:
        if args.install_restic:
            try:
                path, version = install_restic(PROG_HOME)
            except ResticInstallError as error:
                logging.error("%s", error)
                return 1
            print(f"Restic {version} installed at {path}")
            return 0
        if args.check_config:
            config_file = Path(args.config).expanduser() if args.config else Path(PROG_HOME, "config.ini")
            if not config_file.is_file():
                parser.error(f"configuration file not found: {config_file}")
            try:
                handler = BaseHandler(args.config, create_data_dir=False)
            except (OSError, ConfigParserError, ValueError) as error:
                parser.error(f"invalid configuration: {error}")
            if handler.config_source != handler.config_file:
                parser.error(f"could not read configuration file: {handler.config_file}")
            print(f"Configuration valid: {handler.config_file}")
            return 0

        if args.tui:
            if not getattr(sys.stdin, "isatty", lambda: False)() or not getattr(
                sys.stdout, "isatty", lambda: False
            )():
                parser.error("--tui requires an interactive terminal; use --status or --status-json")
            handler = BaseHandler(args.config, create_data_dir=False)
            from .tui import run_tui

            run_tui(
                handler.tasks,
                Path(PROG_HOME, "status.ini"),
                initial_state=handler.state,
                theme=args.tui_theme,
            )
            return 0

        if args.status or args.status_json:
            handler = BaseHandler(args.config)
            handler.dump_status(as_json=args.status_json)
            return 0
        if args.service:
            handler = ServiceHandler(args.config, headless=args.headless)
        elif args.keyring:
            handler = KeyringHandler(args.config)
        else:
            handler = CommandHandler(args.config)

        if args.service:
            previous_sigterm_handler = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGTERM, lambda _signum, _frame: handler.stop(0))
        handler.run(args.profile, args.command)
    except KeyboardInterrupt:
        if handler is None:
            return 130
        handler.stop()
    finally:
        if previous_sigterm_handler is not None:
            signal.signal(signal.SIGTERM, previous_sigterm_handler)
        PROG_HOME = previous_prog_home


def gui():
    # Fixes some issues when invoked by pythonw.exe (but we should use .prestic/stderr.txt I suppose)
    sys.stdout = sys.stdout or open(os.devnull, "w", encoding="utf-8")
    sys.stderr = sys.stderr or open(os.devnull, "w", encoding="utf-8")

    main([*sys.argv[1:], "--service"])


if __name__ == "__main__":
    main()
