"""Install an official Restic release into PRestic's data directory."""

import bz2
import hashlib
import io
import os
import platform
import re
import shutil
import stat
import sys
import tempfile
import urllib.request
import urllib.error
import zipfile
from pathlib import Path
from urllib.parse import urlsplit


_MAX_DOWNLOAD = 128 * 1024 * 1024
_MAX_BINARY = 256 * 1024 * 1024
_RELEASE_LATEST = "https://github.com/restic/restic/releases/latest"
_DOWNLOAD_BASE = "https://github.com/restic/restic/releases/download"
_HOSTS = {
    "github.com", "release-assets.githubusercontent.com",
    "objects.githubusercontent.com", "github-releases.githubusercontent.com",
}


class ResticInstallError(Exception):
    pass


class _ReleaseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlsplit(newurl)
        if parsed.scheme != "https" or parsed.hostname not in _HOSTS:
            raise ResticInstallError("Untrusted release download redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(url, limit):
    request = urllib.request.Request(url, headers={"User-Agent": "prestic-ng"})
    opener = urllib.request.build_opener(_ReleaseRedirect())
    with opener.open(request, timeout=30) as response:
        content = response.read(limit + 1)
    if len(content) > limit:
        raise ResticInstallError("Release download exceeds size limit")
    return content


def _latest_tag():
    request = urllib.request.Request(
        _RELEASE_LATEST, headers={"User-Agent": "prestic-ng"}, method="HEAD"
    )
    with urllib.request.build_opener(_ReleaseRedirect()).open(request, timeout=30) as response:
        result = urlsplit(response.geturl())
    match = re.fullmatch(r"/restic/restic/releases/tag/(v\d+\.\d+\.\d+)", result.path)
    if result.scheme != "https" or result.hostname != "github.com" or not match:
        raise ResticInstallError("Invalid Restic release version")
    return match.group(1)


def _platform_asset(system=None, machine=None):
    system = sys.platform if system is None else system
    machine = platform.machine().lower() if machine is None else machine.lower()
    systems = {"darwin": "darwin", "win32": "windows", "linux": "linux"}
    os_name = "freebsd" if system.startswith("freebsd") else systems.get(system)
    arches = {
        "x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64",
        "arm64": "arm64", "i386": "386", "i686": "386",
        "armv7l": "arm",
    }
    arch = arches.get(machine)
    if not os_name or not arch:
        raise ResticInstallError(f"Unsupported platform: {system}/{machine}")
    return os_name, arch


def managed_restic(data_dir):
    name = "restic.exe" if sys.platform == "win32" else "restic"
    return Path(data_dir) / "bin" / name


def restic_on_path():
    return shutil.which("restic") is not None


def _unpack(data, asset, os_name):
    try:
        if os_name == "windows":
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                files = [entry for entry in archive.infolist() if not entry.is_dir()]
                if len(files) != 1 or files[0].filename != asset[:-4] + ".exe":
                    raise ResticInstallError("Unexpected contents in Restic archive")
                if files[0].file_size > _MAX_BINARY:
                    raise ResticInstallError("Restic binary exceeds size limit")
                with archive.open(files[0]) as source:
                    binary = source.read(_MAX_BINARY + 1)
        else:
            decompressor = bz2.BZ2Decompressor()
            binary = decompressor.decompress(data, max_length=_MAX_BINARY + 1)
            if not decompressor.eof or decompressor.unused_data:
                raise ResticInstallError("Invalid or oversized Restic archive")
        if not binary or len(binary) > _MAX_BINARY:
            raise ResticInstallError("Invalid or oversized Restic binary")
        return binary
    except (OSError, EOFError, ValueError, zipfile.BadZipFile) as error:
        raise ResticInstallError("Invalid Restic archive") from error


def install_restic(data_dir):
    os_name, arch = _platform_asset()
    try:
        tag = _latest_tag()
        version = tag[1:]
        extension = "zip" if os_name == "windows" else "bz2"
        asset = f"restic_{version}_{os_name}_{arch}.{extension}"
        base = f"{_DOWNLOAD_BASE}/{tag}"
        sums = _download(f"{base}/SHA256SUMS", 1024 * 1024).decode("ascii")
        matches = [
            match.group(1).lower()
            for line in sums.splitlines()
            if (match := re.fullmatch(r"([0-9a-fA-F]{64}) [ *](.+)", line))
            and match.group(2) == asset
        ]
        if not matches:
            raise ResticInstallError(f"No official Restic release for {os_name}/{arch}")
        if len(matches) != 1:
            raise ResticInstallError("Ambiguous Restic checksum")
        archive = _download(f"{base}/{asset}", _MAX_DOWNLOAD)
        if hashlib.sha256(archive).hexdigest() != matches[0]:
            raise ResticInstallError("Restic checksum verification failed")
        binary = _unpack(archive, asset, os_name)

        destination = managed_restic(data_dir)
        directory = destination.parent
        if directory.is_symlink() or destination.is_symlink():
            raise ResticInstallError("Restic installation path must not be a symbolic link")
        root = Path(data_dir)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for path in (root, directory):
            if path == directory:
                path.mkdir(mode=0o700, exist_ok=True)
            if os.name == "posix" and path.stat().st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                raise ResticInstallError("Restic installation directory is writable by other users")
        fd, temporary = tempfile.mkstemp(prefix=".restic-", dir=directory)
        try:
            with os.fdopen(fd, "wb") as target:
                target.write(binary)
                target.flush()
                os.fsync(target.fileno())
                if os.name == "posix":
                    os.fchmod(target.fileno(), stat.S_IRWXU)
            os.replace(temporary, destination)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return destination, tag
    except ResticInstallError:
        raise
    except urllib.error.HTTPError as error:
        raise ResticInstallError(f"Restic release server returned HTTP {error.code}") from error
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise ResticInstallError(f"Restic installation failed ({type(error).__name__})") from error
