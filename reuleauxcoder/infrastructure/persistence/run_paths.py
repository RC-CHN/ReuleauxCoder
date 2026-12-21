"""Private exec records. Only a committed attempt establishes a terminal result."""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import uuid4

from reuleauxcoder.domain.exec import ExecSpec, valid_exec_id
from reuleauxcoder.infrastructure.persistence.job_store import (
    JobJournal,
    atomic_json,
    is_locked,
    lease,
    read_json,
)


def resolve_workspace_lock_root(workspace: Path | str) -> Path:
    root = Path(workspace).expanduser().resolve()
    try:
        result = subprocess.run(
            [
                "git",
                "--no-pager",
                "--no-optional-locks",
                "rev-parse",
                "--show-toplevel",
            ],
            cwd=root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=True,
        )
        top = os.fsdecode(result.stdout).rstrip("\r\n")
        if top and Path(top).is_dir():
            return Path(top).resolve()
    except (OSError, subprocess.SubprocessError):
        pass  # Git is optional, including for non-repository workspaces.
    return root


def workspace_unattended_lock_path(workspace: Path | str) -> Path:
    directory = resolve_workspace_lock_root(workspace) / ".rcoder"
    directory.mkdir(exist_ok=True)
    return directory / "unattended.lock"


@dataclass(frozen=True)
class RunPaths:
    store_root: Path
    run_id: str

    def __post_init__(self):
        object.__setattr__(self, "run_id", valid_exec_id(self.run_id))

    @property
    def locks_dir(self) -> Path:
        return self.store_root / ".locks"

    @property
    def run_lock(self) -> Path:
        return self.locks_dir / f"{self.run_id}.run.lock"

    @property
    def run_dir(self) -> Path:
        return self.store_root / self.run_id

    @property
    def spec_file(self) -> Path:
        return self.run_dir / "spec.json"

    @property
    def state_file(self) -> Path:
        return self.run_dir / "state.json"

    @property
    def result_file(self) -> Path:
        return self.run_dir / "result.json"

    @property
    def events_file(self) -> Path:
        return self.run_dir / "events.jsonl"

    @property
    def control_lock(self) -> Path:
        return self.run_dir / "control.lock"

    @property
    def control_file(self) -> Path:
        return self.run_dir / "control.json"

    @property
    def attempts_dir(self) -> Path:
        return self.run_dir / "attempts"

    @property
    def sessions_dir(self) -> Path:
        return self.run_dir / "sessions"

    @property
    def diagnostics_dir(self) -> Path:
        return self.run_dir / "diagnostics"

    @property
    def tool_outputs_dir(self) -> Path:
        return self.run_dir / "tool-outputs"

    def attempt_file(self, attempt_id: str) -> Path:
        return self.attempts_dir / f"{valid_exec_id(attempt_id)}.json"


def ensure_store_outside_workspace(store_root: Path, workspace: Path) -> None:
    if (
        store_root.expanduser()
        .resolve()
        .is_relative_to(workspace.expanduser().resolve())
    ):
        raise ValueError("Exec store must be outside the source workspace")


_ACTIVE = {"starting", "running", "stopping"}


class ExecStore:
    def __init__(self, root: Path | str | None = None):
        # Defer all writes until the workspace boundary has been checked.
        self.root = (
            Path(root if root is not None else Path.home() / ".rcoder" / "exec")
            .expanduser()
            .resolve()
        )

    def paths(self, run_id: str) -> RunPaths:
        return RunPaths(self.root, run_id)

    def path(self, run_id: str) -> Path:
        return self.paths(run_id).run_dir

    def create(self, spec: ExecSpec, run_id: str | None = None) -> tuple[str, bool]:
        paths = self.paths(uuid4().hex if run_id is None else run_id)
        workspace = Path(spec.workspace)
        for directory in (self.root, paths.locks_dir, paths.run_dir):
            ensure_store_outside_workspace(directory, workspace)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        paths.locks_dir.mkdir(mode=0o700, exist_ok=True)
        with lease(paths.locks_dir / "create.lock", wait=True):
            if paths.run_dir.exists():
                if self.spec(paths.run_id) != spec:
                    raise ValueError(
                        "Exec ID already belongs to a different specification"
                    )
                return paths.run_id, False
            with TemporaryDirectory(dir=self.root, prefix=".creating-") as temp:
                staging = RunPaths(Path(temp), paths.run_id)
                staging.run_dir.mkdir(mode=0o700)
                for directory in (
                    staging.attempts_dir,
                    staging.sessions_dir,
                    staging.diagnostics_dir,
                    staging.tool_outputs_dir,
                ):
                    directory.mkdir(mode=0o700)
                atomic_json(staging.spec_file, spec.to_dict())
                now = time.time()
                atomic_json(
                    staging.state_file,
                    {
                        "version": 1,
                        "run_id": paths.run_id,
                        "workspace": spec.workspace,
                        "policy": spec.policy,
                        "status": "queued",
                        "attempt_id": None,
                        "session_id": None,
                        "created_at": now,
                        "updated_at": now,
                    },
                )
                os.replace(staging.run_dir, paths.run_dir)
        return paths.run_id, True

    def spec(self, run_id: str) -> ExecSpec:
        return ExecSpec.from_dict(read_json(self.paths(run_id).spec_file))

    def commit_terminal(self, run_id: str, attempt_id: str, handoff: dict) -> Path:
        paths = self.paths(run_id)
        attempt = paths.attempt_file(attempt_id)
        with lease(paths.control_lock, wait=True):
            if attempt.exists():
                raise FileExistsError(f"Attempt already committed: {attempt_id}")
            state = read_json(paths.state_file)
            atomic_json(attempt, handoff)
            atomic_json(paths.result_file, handoff)
            atomic_json(
                paths.state_file, {**state, **handoff, "attempt_id": attempt_id}
            )
        return attempt

    def status(self, run_id: str) -> dict:
        paths = self.paths(run_id)
        state = read_json(paths.state_file)
        alive = is_locked(paths.run_lock)
        if not alive and state["status"] in _ACTIVE | {"finalizing"}:
            attempt_id = state.get("attempt_id")
            if attempt_id and paths.attempt_file(attempt_id).is_file():
                state.update(read_json(paths.attempt_file(attempt_id)))
                state["recovered_from_attempt"] = True
            else:
                state["status"] = "interrupted"
        return {**state, "alive": alive}

    def list_runs(self, *, alive_only: bool = False) -> list[dict]:
        if not self.root.exists():
            return []
        runs = []
        for path in sorted(self.root.iterdir()):
            if path.name.startswith(".") or not (path / "state.json").is_file():
                continue
            state = self.status(path.name)
            if not alive_only or state["alive"]:
                runs.append(state)
        return runs

    def read_logs(self, run_id: str, *, after: int = 0, limit: int = 100) -> list[dict]:
        if after < 0 or not 1 <= limit <= 1000:
            raise ValueError("Use a nonnegative cursor and limit 1–1000")
        paths = self.paths(run_id)
        if not paths.events_file.exists():
            paths.state_file.stat()  # Distinguish an unknown ID from an empty log.
            return []
        events = []
        with paths.events_file.open("rb") as stream:
            for line in stream:
                if not line.endswith(b"\n"):
                    break  # Concurrent append or torn tail.
                event = json.loads(line)
                if event["seq"] > after:
                    events.append(event)
                    if len(events) == limit:
                        break
        return events

    def control(self, run_id: str, action: Literal["pause", "cancel"]) -> dict:
        if action not in ("pause", "cancel"):
            raise ValueError("Unknown exec control")
        paths = self.paths(run_id)
        paths.state_file.stat()  # Never create a control lock for an unknown run.
        # Probe run.lock first. Admission still rechecks finalizing under control.lock.
        if not is_locked(paths.run_lock):
            raise ValueError("Exec is not running")
        with lease(paths.control_lock, wait=True):
            state = read_json(paths.state_file)
            if state["status"] not in _ACTIVE:
                raise ValueError("Exec is not running or is already finalizing")
            attempt_id = state["attempt_id"]
            if paths.control_file.exists():
                previous = read_json(paths.control_file)
                if (
                    previous.get("attempt_id") == attempt_id
                    and previous["action"] == "cancel"
                ):
                    action = "cancel"
            atomic_json(
                paths.control_file, {"attempt_id": attempt_id, "action": action}
            )
        return {"run_id": paths.run_id, "requested": action}


class ExecJournal(JobJournal):
    """ExecStore.path supplies the same state and event layout as JobJournal."""

    def __init__(self, store: ExecStore, run_id: str):
        self.paths = store.paths(run_id)
        super().__init__(store, run_id)
