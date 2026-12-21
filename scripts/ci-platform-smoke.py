import configparser
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from prestic.prestic import read_task_control_result, request_task_control
from prestic.tui import _service_status


with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    source = root / "source"
    source.mkdir()
    (source / "data").write_text("platform integration test\n")
    (root / "password").write_text("temporary-test-password\n")
    (root / "password").chmod(0o600)
    config = root / "config.ini"
    config.write_text(
        f"[test]\nrepository = {root}/repo\npassword-file = {root}/password\n"
        f"command = backup\nargs = {source}\nschedule = daily at 23:59\n"
    )
    command = [
        str(Path(sys.executable).parent / "prestic"),
        "-c", str(config), "--data-dir", str(root / "state"),
    ]
    subprocess.run(command + ["--check-config"], check=True)
    subprocess.run(command + ["-p", "test", "init"], check=True)
    subprocess.run(command + ["-p", "test"], check=True)
    result = subprocess.run(
        command + ["-p", "test", "--", "snapshots", "--json"],
        check=True, capture_output=True, text=True,
    )
    assert len(json.loads(result.stdout)) == 1
    subprocess.run(
        command + ["-p", "test", "--", "restore", "latest", "--target", str(root / "restore")],
        check=True,
    )
    assert (root / "restore" / str(source).lstrip("/") / "data").read_bytes() == (
        source / "data"
    ).read_bytes()

    status = root / "state/status.ini"
    process = subprocess.Popen(command + ["--service", "--headless"])
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            state = configparser.ConfigParser()
            state.read(status)
            if _service_status(state) == "running":
                break
            if process.poll() is not None:
                raise RuntimeError(f"service exited: {process.returncode}")
            time.sleep(0.1)
        else:
            raise RuntimeError("service failed to become ready")
        request = request_task_control(status, "test", "run")
        while time.monotonic() < deadline:
            response = read_task_control_result(status, request)
            if response is not None:
                if not response.get("success"):
                    raise RuntimeError(str(response))
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("service did not respond to task request")
        while time.monotonic() < deadline:
            state = configparser.ConfigParser()
            state.read(status)
            if state.get("test", "last_completed_status", fallback="") == "success":
                break
            time.sleep(0.2)
        else:
            raise RuntimeError("scheduled service backup did not complete successfully")
    finally:
        process.terminate()
        process.wait(timeout=45)

print("Backup, restore, headless service and task control passed")
