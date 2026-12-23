#!/usr/bin/env python3
"""Prepare a CI matrix change for a newly released Python minor version."""

import json
import re
import sys
import urllib.request
from pathlib import Path


RELEASES_URL = "https://www.python.org/api/v2/downloads/release/"
MATRIX = re.compile(r'^(\s*python:\s*\[)([^\n]*)(\]\s*)$', re.MULTILINE)
VERSION = re.compile(r'"(3\.\d+)"')


def new_matrix(workflow, releases):
    matches = list(MATRIX.finditer(workflow))
    if len(matches) != 1:
        raise ValueError("Expected exactly one Python CI matrix")
    match = matches[0]
    contents = match.group(2)
    versions = VERSION.findall(contents)
    if not versions or re.sub(r'"3\.\d+"|[,\s]', "", contents):
        raise ValueError("Unexpected Python CI matrix format")
    known = {tuple(map(int, version.split("."))) for version in versions}
    latest = max(known)
    if not isinstance(releases, list) or not releases:
        raise ValueError("Invalid Python release list")
    found = set()
    for release in releases:
        if not isinstance(release, dict):
            raise ValueError("Invalid Python release")
        name = release.get("name")
        if not isinstance(name, str) or not isinstance(release.get("is_published"), bool) or not isinstance(release.get("pre_release"), bool):
            raise ValueError("Incomplete Python release metadata")
        version = re.fullmatch(r"Python (3)\.(\d+)\.(\d+)", name)
        if version and release["is_published"] and not release["pre_release"]:
            found.add((int(version.group(1)), int(version.group(2))))
    if not found:
        raise ValueError("No stable Python releases in response")
    candidates = sorted(version for version in found if version > latest)
    if not candidates:
        return None, workflow
    candidate = ".".join(map(str, candidates[0]))
    replacement = match.group(1) + contents.rstrip() + f', "{candidate}"' + match.group(3)
    return candidate, workflow[:match.start()] + replacement + workflow[match.end():]


def main():
    request = urllib.request.Request(RELEASES_URL, headers={"User-Agent": "prestic-ng-python-check"})
    with urllib.request.urlopen(request, timeout=30) as response:
        raw = response.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError("Python release list exceeds size limit")
    releases = json.loads(raw)
    path = Path(".github/workflows/ci.yml")
    original = path.read_text(encoding="utf-8")
    version, updated = new_matrix(original, releases)
    if version:
        path.write_text(updated, encoding="utf-8")
    print(version or "")
    return 0


if __name__ == "__main__":
    sys.exit(main())
