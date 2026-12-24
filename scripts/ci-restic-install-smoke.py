import os
import subprocess
import sys
import tempfile
from pathlib import Path


cli = Path(sys.executable).parent / ("prestic.exe" if os.name == "nt" else "prestic")
with tempfile.TemporaryDirectory(prefix="prestic-install-ci-") as directory:
    root = Path(directory)
    environment = os.environ.copy()
    environment["PATH"] = str(root)
    command = [str(cli), "--data-dir", str(root / "state")]
    installed = subprocess.run(
        command + ["--install-restic"], env=environment,
        capture_output=True, text=True,
    )
    if installed.returncode:
        if (
            sys.platform.startswith("freebsd")
            and "No official Restic release for freebsd/arm64" in installed.stderr
        ):
            assert not (root / "state" / "bin").exists()
            print("No official FreeBSD ARM64 release; installer reported unsupported platform")
            sys.exit(0)
        raise RuntimeError(f"Restic installation failed: {installed.stderr}")

    binary = root / "state" / "bin" / ("restic.exe" if os.name == "nt" else "restic")
    direct = subprocess.run(
        [str(binary), "version"], env=environment, check=True,
        capture_output=True, text=True,
    )
    via_cli = subprocess.run(
        command + ["--", "version"], env=environment, check=True,
        capture_output=True, text=True,
    )
    if not direct.stdout.startswith("restic ") or via_cli.stdout != direct.stdout:
        raise RuntimeError("PRestic did not execute its installed Restic binary")
    print(f"CLI installation and managed Restic execution passed: {direct.stdout.strip()}")
