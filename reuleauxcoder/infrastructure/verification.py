"""Local unattended checks and workspace file evidence."""

from __future__ import annotations

import hashlib
import os
import shutil
import signal
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Callable

from reuleauxcoder.domain.exec import ExecSpec
from reuleauxcoder.domain.jobs import JobSpec
from reuleauxcoder.domain.workspace import portable_glob_match
from reuleauxcoder.infrastructure.persistence.job_store import JobJournal
from reuleauxcoder.infrastructure.process.win_job import WindowsJobObject


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def protected_snapshot(spec: ExecSpec) -> dict[str, str]:
    if not spec.protect:
        return {}
    workspace = Path(spec.workspace)
    snapshot = {}

    def fail(error):
        raise error  # os.walk silently skips unreadable directories by default.

    for directory, dirs, files in os.walk(workspace, onerror=fail):
        if ".git" in dirs:
            dirs.remove(".git")
        for name in files:
            path = Path(directory) / name
            relative = path.relative_to(workspace).as_posix()
            if not any(portable_glob_match(relative, g) for g in spec.protect):
                continue
            if path.is_file() and path.resolve().is_relative_to(workspace):
                snapshot[relative] = _sha256(path)
            elif path.is_symlink():
                # Record the link itself without reading outside the workspace.
                snapshot[relative] = hashlib.sha256(
                    os.fsencode(os.readlink(path))
                ).hexdigest()
    return snapshot


def _stop_check(process: subprocess.Popen) -> None:
    if os.name == "nt":
        killed = subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            capture_output=True,
            check=False,
            timeout=10,
        )
        if killed.returncode != 0 and process.poll() is None:
            raise OSError("Could not stop the verification process tree")
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait()


def verify_outputs(
    spec: JobSpec | ExecSpec,
    journal: JobJournal,
    stopped: Callable[[], bool | str | None],
    *,
    env: Mapping[str, str] | None = None,
) -> dict:
    workspace = Path(spec.workspace)
    exec_run = isinstance(spec, ExecSpec)
    effective_env = dict(env) if env is not None else None
    artifacts, checks = [], []
    for index, check in enumerate(spec.checks):
        argv = list(check.argv)
        if os.name == "nt" and effective_env and effective_env.get("PATH"):
            resolved = shutil.which(argv[0], path=effective_env["PATH"])
            if resolved is not None:
                argv[0] = resolved
        log = (
            journal.path
            / "attempts"
            / f"{journal.state['attempt_id']}-check-{index}.log"
        )
        descriptor = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            check_job = None
            try:
                if os.name == "nt":
                    check_job = WindowsJobObject()
                    process = check_job.launch_suspended(
                        argv,
                        cwd=workspace,
                        output=output,
                        env=effective_env,
                    )
                else:
                    process = subprocess.Popen(
                        argv,
                        cwd=workspace,
                        stdin=subprocess.DEVNULL,
                        stdout=output,
                        stderr=subprocess.STDOUT,
                        env=effective_env,
                        start_new_session=True,
                    )
            except (OSError, ValueError) as error:
                if check_job is not None:
                    check_job.close()
                if not exec_run:
                    raise
                output.write(str(error).encode("utf-8"))
                exit_code, timed_out = None, False
            else:
                deadline = time.monotonic() + check.timeout_seconds
                timed_out = False
                try:
                    while process.poll() is None:
                        if stopped() or time.monotonic() >= deadline:
                            timed_out = True
                            break
                        time.sleep(0.1)
                finally:
                    # Exec checks may leave children even after a successful exit.
                    if check_job is not None:
                        check_job.terminate_and_verify(process)
                    elif exec_run or process.poll() is None:
                        _stop_check(process)
                exit_code = process.returncode
            checks.append(
                {
                    "argv": check.argv,
                    "exit_code": exit_code,
                    "timed_out": timed_out,
                    "log": str(log),
                }
            )
        if stopped():
            break
    for name in spec.artifacts:
        try:
            path = (workspace / name).resolve()
            if not path.is_relative_to(workspace) or not path.is_file():
                artifacts.append(
                    {"path": name, "error": "Required workspace file is missing"}
                )
                continue
            artifacts.append(
                {"path": name, "size": path.stat().st_size, "sha256": _sha256(path)}
            )
        except (OSError, RuntimeError, ValueError) as error:
            if not exec_run:
                raise
            artifacts.append({"path": name, "error": str(error)})
    passed = all("error" not in item for item in artifacts) and all(
        item["exit_code"] == 0 and not item["timed_out"] for item in checks
    )
    return {
        "passed": passed,
        "artifacts": artifacts,
        "checks": checks,
        "basis": "declared_checks"
        if spec.checks or spec.artifacts
        else "agent_reported",
    }
