"""Isolated Git worktrees for concurrent ``rcoder exec`` workspaces."""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import subprocess
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from reuleauxcoder.infrastructure.persistence.job_store import atomic_json, lease
from reuleauxcoder.infrastructure.persistence.run_paths import (
    RunPaths,
    is_symlink_or_junction,
)
from reuleauxcoder.infrastructure.version_control.git_env import clean_git_env

_STABLE_HASH_LENGTH = 16


def _stable_hash(path: Path) -> str:
    return hashlib.sha256(str(path).encode("utf-8")).hexdigest()[
        :_STABLE_HASH_LENGTH
    ]


@dataclass(frozen=True)
class RepoTopology:
    source_cwd: Path
    current_toplevel: Path
    relative_subdir: str
    git_common_dir: Path
    main_worktree_root: Path
    forbidden_store_roots: tuple[Path, ...]

    @property
    def repo_hash(self) -> str:
        return _stable_hash(self.git_common_dir)


@dataclass(frozen=True)
class WorktreeRecord:
    run_id: str
    path: str
    source_repo_root: str
    source_cwd: str
    relative_subdir: str
    base_ref: str
    base_sha: str
    git_common_dir: str
    worktree_gitdir: str | None
    state: str
    created_at: float
    updated_at: float
    head_sha: str | None = None
    patch_status: str | None = None
    patch_path: str | None = None
    patch_sha256: str | None = None
    exported_tree_oid: str | None = None
    changed_files: tuple[str, ...] = ()
    diff_stat: str = ""

    def to_dict(self) -> dict:
        return {
            "version": 1,
            "run_id": self.run_id,
            "path": self.path,
            "source_repo_root": self.source_repo_root,
            "source_cwd": self.source_cwd,
            "relative_subdir": self.relative_subdir,
            "base_ref": self.base_ref,
            "base_sha": self.base_sha,
            "git_common_dir": self.git_common_dir,
            "worktree_gitdir": self.worktree_gitdir,
            "state": self.state,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "head_sha": self.head_sha,
            "patch_status": self.patch_status,
            "patch_path": self.patch_path,
            "patch_sha256": self.patch_sha256,
            "exported_tree_oid": self.exported_tree_oid,
            "changed_files": list(self.changed_files),
            "diff_stat": self.diff_stat,
        }

    @classmethod
    def from_dict(cls, data: Mapping) -> "WorktreeRecord":
        try:
            return cls(
                run_id=str(data["run_id"]),
                path=str(data["path"]),
                source_repo_root=str(data["source_repo_root"]),
                source_cwd=str(data.get("source_cwd") or data["source_repo_root"]),
                relative_subdir=str(data.get("relative_subdir") or ""),
                base_ref=str(data.get("base_ref") or ""),
                base_sha=str(data["base_sha"]),
                git_common_dir=str(data["git_common_dir"]),
                worktree_gitdir=(
                    str(data["worktree_gitdir"])
                    if data.get("worktree_gitdir")
                    else None
                ),
                state=str(data.get("state") or "creating"),
                created_at=float(data.get("created_at") or 0.0),
                updated_at=float(data.get("updated_at") or 0.0),
                head_sha=(
                    str(data["head_sha"]) if data.get("head_sha") else None
                ),
                patch_status=(
                    str(data["patch_status"])
                    if data.get("patch_status")
                    else None
                ),
                patch_path=(
                    str(data["patch_path"]) if data.get("patch_path") else None
                ),
                patch_sha256=(
                    str(data["patch_sha256"])
                    if data.get("patch_sha256")
                    else None
                ),
                exported_tree_oid=(
                    str(data["exported_tree_oid"])
                    if data.get("exported_tree_oid")
                    else None
                ),
                changed_files=tuple(
                    str(item) for item in data.get("changed_files") or ()
                ),
                diff_stat=str(data.get("diff_stat") or ""),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("Invalid worktree record") from error


@dataclass(frozen=True)
class WorktreeInspection:
    path: Path
    worktree_gitdir: Path
    head_sha: str
    dirty_files: tuple[str, ...]
    has_new_commits: bool


def worktree_mgmt_lock_path(git_common_dir: Path) -> Path:
    """Shared cross-store lock path for one repository's common Git dir."""
    digest = _stable_hash(Path(git_common_dir).expanduser().resolve())
    return Path.home() / ".rcoder" / ".worktree-locks" / f"{digest}.lock"


def _git_text(
    args: list[str],
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "--no-optional-locks", *args],
        cwd=cwd,
        env=(
            clean_git_env()
            if env is None
            else {**clean_git_env(), **dict(env)}
        ),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        check=False,
        timeout=timeout,
    )


def _git_bytes(
    args: list[str],
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "--no-optional-locks", *args],
        cwd=cwd,
        env=(
            clean_git_env()
            if env is None
            else {**clean_git_env(), **dict(env)}
        ),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=timeout,
    )


def _require_ok(
    result: subprocess.CompletedProcess, action: str
) -> subprocess.CompletedProcess:
    if result.returncode != 0:
        stderr = result.stderr
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        raise RuntimeError(f"{action} failed: {stderr.strip()}")
    return result


def resolve_repo_topology(workspace: Path) -> RepoTopology:
    """Resolve the source checkout, common dir and main worktree."""
    source_cwd = Path(workspace).expanduser().resolve(strict=True)
    if not source_cwd.is_dir():
        raise ValueError("Workspace must be an existing directory")
    top_result = _git_text(
        ["rev-parse", "--show-toplevel"], cwd=source_cwd, timeout=10.0
    )
    if top_result.returncode != 0:
        raise ValueError("--worktree requires a Git repository workspace")
    current_toplevel = Path(
        top_result.stdout.strip()
    ).expanduser().resolve(strict=True)
    common_result = _require_ok(
        _git_text(
            ["rev-parse", "--git-common-dir"], cwd=source_cwd, timeout=10.0
        ),
        "git rev-parse --git-common-dir",
    )
    raw_common = common_result.stdout.strip()
    common_path = Path(raw_common)
    if not common_path.is_absolute():
        common_path = source_cwd / common_path
    git_common_dir = common_path.expanduser().resolve()
    list_result = _require_ok(
        _git_text(
            ["worktree", "list", "--porcelain"],
            cwd=current_toplevel,
            timeout=10.0,
        ),
        "git worktree list",
    )
    main_worktree_root = None
    for line in list_result.stdout.splitlines():
        if line.startswith("worktree "):
            main_worktree_root = (
                Path(line[len("worktree ") :]).expanduser().resolve()
            )
            break
    if main_worktree_root is None:
        raise ValueError("Cannot determine the main Git worktree")
    relative = source_cwd.relative_to(current_toplevel)
    relative_subdir = "" if relative == Path(".") else relative.as_posix()
    return RepoTopology(
        source_cwd=source_cwd,
        current_toplevel=current_toplevel,
        relative_subdir=relative_subdir,
        git_common_dir=git_common_dir,
        main_worktree_root=main_worktree_root,
        forbidden_store_roots=(
            source_cwd,
            current_toplevel,
            main_worktree_root,
            git_common_dir,
        ),
    )


def resolve_worktree_base_sha(
    topology: RepoTopology, base_ref: str | None
) -> tuple[str, str]:
    """Freeze a user ref (or HEAD) to a commit OID before state creation."""
    if base_ref is not None and (
        not isinstance(base_ref, str) or not base_ref.strip()
    ):
        raise ValueError("--worktree-base requires a nonempty ref")
    effective_ref = "HEAD" if base_ref is None else base_ref
    result = _git_text(
        [
            "-C",
            str(topology.current_toplevel),
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{effective_ref}^{{commit}}",
        ],
        cwd=topology.current_toplevel,
        timeout=10.0,
    )
    if result.returncode != 0:
        raise ValueError(
            f"Cannot resolve worktree base ref {effective_ref!r}: "
            f"{result.stderr.strip()}"
        )
    sha = result.stdout.strip()
    if len(sha) not in (40, 64) or any(
        character not in "0123456789abcdef" for character in sha
    ):
        raise ValueError("Worktree base ref did not resolve to a commit OID")
    return effective_ref, sha


def resolve_safe_execution_cwd(
    worktree_root: Path, relative_subdir: str
) -> Path:
    """Map the source subdirectory into the worktree without following links."""
    root = Path(worktree_root)
    if relative_subdir in ("", "."):
        return root
    if not isinstance(relative_subdir, str):
        raise ValueError("Invalid worktree relative subdirectory")
    normalized = relative_subdir.replace("\\", "/")
    if normalized.startswith("/") or (
        len(normalized) > 1 and normalized[1] == ":"
    ):
        raise ValueError("Worktree relative subdirectory must be relative")
    current = root
    for part in normalized.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError("Worktree relative subdirectory cannot escape its root")
        current = current / part
        if is_symlink_or_junction(current):
            raise ValueError(
                f"Worktree subdirectory must not be a symlink or junction: {current}"
            )
    if not current.exists() or not current.is_dir():
        raise ValueError(
            f"Worktree subdirectory does not exist: {relative_subdir}"
        )
    resolved_root = root.expanduser().resolve()
    resolved_current = current.resolve()
    if not resolved_current.is_relative_to(resolved_root):
        raise ValueError("Worktree subdirectory resolves outside the worktree")
    return current


def _worktree_path(paths: RunPaths, topology: RepoTopology) -> Path:
    store_root = paths.store_root.expanduser().resolve()
    return store_root / ".worktrees" / f"{topology.repo_hash}-{paths.run_id}"


def _write_record(path: Path, record: WorktreeRecord) -> WorktreeRecord:
    updated = replace(record, updated_at=time.time())
    atomic_json(path, updated.to_dict())
    return updated


def _porcelain_worktrees(topology: RepoTopology) -> list[Path]:
    result = _require_ok(
        _git_text(
            ["-C", str(topology.current_toplevel), "worktree", "list", "--porcelain"],
            cwd=topology.current_toplevel,
            timeout=10.0,
        ),
        "git worktree list",
    )
    found = []
    for line in result.stdout.splitlines():
        if line.startswith("worktree "):
            found.append(Path(line[len("worktree ") :]).expanduser().resolve())
    return found


def _is_registered(topology: RepoTopology, expected_path: Path) -> bool:
    return expected_path.resolve() in _porcelain_worktrees(topology)


def _parse_gitdir_file(git_file: Path) -> Path:
    if is_symlink_or_junction(git_file) or not git_file.is_file():
        raise ValueError("Worktree .git must be a regular gitdir pointer file")
    try:
        text = git_file.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise ValueError("Cannot read worktree .git pointer file") from error
    if not text.startswith("gitdir:"):
        raise ValueError("Worktree .git file does not contain a gitdir pointer")
    raw = text[len("gitdir:") :].strip()
    if not raw:
        raise ValueError("Worktree .git file has an empty gitdir pointer")
    pointer = Path(raw)
    if not pointer.is_absolute():
        pointer = git_file.parent / pointer
    return pointer.expanduser().resolve()


def _verify_git_links(
    expected_path: Path,
    topology: RepoTopology,
    *,
    expected_base_sha: str,
) -> Path:
    if is_symlink_or_junction(expected_path):
        raise ValueError("Worktree path must not be a symlink or junction")
    if not expected_path.exists() or not expected_path.is_dir():
        raise ValueError("Worktree path does not exist")
    worktree_gitdir = _parse_gitdir_file(expected_path / ".git")
    if is_symlink_or_junction(worktree_gitdir) or not worktree_gitdir.is_dir():
        raise ValueError("Worktree gitdir must be an existing directory")
    back_pointer = worktree_gitdir / "gitdir"
    if is_symlink_or_junction(back_pointer) or not back_pointer.is_file():
        raise ValueError("Worktree gitdir is missing its gitdir back-pointer")
    try:
        raw_back = back_pointer.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise ValueError("Cannot read worktree gitdir back-pointer") from error
    if not raw_back:
        raise ValueError("Worktree gitdir back-pointer is empty")
    back_target = Path(raw_back)
    if not back_target.is_absolute():
        back_target = worktree_gitdir / back_target
    expected_git_link = (expected_path / ".git").resolve()
    if back_target.expanduser().resolve() != expected_git_link:
        raise ValueError("Worktree gitdir back-pointer does not match its .git file")
    common_result = _require_ok(
        _git_text(
            ["-C", str(expected_path), "rev-parse", "--git-common-dir"],
            cwd=expected_path,
            timeout=10.0,
        ),
        "git rev-parse --git-common-dir",
    )
    raw_common = common_result.stdout.strip()
    common_path = Path(raw_common)
    if not common_path.is_absolute():
        common_path = expected_path / common_path
    if common_path.expanduser().resolve() != topology.git_common_dir.resolve():
        raise ValueError("Worktree common dir does not match the source repository")
    if not _is_registered(topology, expected_path):
        raise ValueError("Worktree is not registered in git worktree list")
    head_result = _git_text(
        ["-C", str(expected_path), "symbolic-ref", "-q", "HEAD"],
        cwd=expected_path,
        timeout=10.0,
    )
    if head_result.returncode == 0:
        raise ValueError("Worktree HEAD must be detached")
    object_result = _git_text(
        [
            "-C",
            str(expected_path),
            "cat-file",
            "-e",
            f"{expected_base_sha}^{{commit}}",
        ],
        cwd=expected_path,
        timeout=10.0,
    )
    if object_result.returncode != 0:
        raise ValueError("Worktree base commit object is missing")
    return worktree_gitdir


def _status_dirty_files(expected_path: Path) -> tuple[str, ...]:
    result = _require_ok(
        _git_bytes(
            [
                "-C",
                str(expected_path),
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
            ],
            cwd=expected_path,
            timeout=30.0,
        ),
        "git status",
    )
    entries = result.stdout.split(b"\0")
    dirty: list[str] = []
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if not entry:
            continue
        text = os.fsdecode(entry)
        if len(text) < 3:
            dirty.append(text)
            continue
        status = text[:2]
        path = text[3:]
        dirty.append(path)
        if "R" in status or "C" in status:
            index += 1
    return tuple(dirty)


def _inspect_registered(
    expected_path: Path,
    topology: RepoTopology,
    *,
    expected_base_sha: str,
) -> tuple[WorktreeInspection, Path]:
    worktree_gitdir = _verify_git_links(
        expected_path, topology, expected_base_sha=expected_base_sha
    )
    head_result = _require_ok(
        _git_text(
            ["-C", str(expected_path), "rev-parse", "HEAD"],
            cwd=expected_path,
            timeout=10.0,
        ),
        "git rev-parse HEAD",
    )
    head_sha = head_result.stdout.strip()
    if len(head_sha) not in (40, 64):
        raise ValueError("Cannot read worktree HEAD")
    dirty = _status_dirty_files(expected_path)
    inspection = WorktreeInspection(
        path=expected_path,
        worktree_gitdir=worktree_gitdir,
        head_sha=head_sha,
        dirty_files=dirty,
        has_new_commits=head_sha != expected_base_sha,
    )
    return inspection, worktree_gitdir


def create_worktree(
    paths: RunPaths,
    topology: RepoTopology,
    *,
    base_ref: str,
    base_sha: str,
) -> WorktreeRecord:
    """Create one detached worktree under the store after persisting intent."""
    target = _worktree_path(paths, topology)
    if os.path.lexists(target):
        raise ValueError(f"Worktree target already exists: {target}")
    paths.worktrees_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    now = time.time()
    record = WorktreeRecord(
        run_id=paths.run_id,
        path=str(target),
        source_repo_root=str(topology.current_toplevel),
        source_cwd=str(topology.source_cwd),
        relative_subdir=topology.relative_subdir,
        base_ref=base_ref,
        base_sha=base_sha,
        git_common_dir=str(topology.git_common_dir),
        worktree_gitdir=None,
        state="creating",
        created_at=now,
        updated_at=now,
    )
    record = _write_record(paths.worktree_file, record)
    lock_path = worktree_mgmt_lock_path(topology.git_common_dir)
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lease(lock_path, wait=True, timeout_seconds=30.0):
        if os.path.lexists(target):
            raise ValueError(f"Worktree target already exists: {target}")
        result = _git_text(
            [
                "-C",
                str(topology.current_toplevel),
                "worktree",
                "add",
                "--detach",
                str(target),
                base_sha,
            ],
            cwd=topology.current_toplevel,
            timeout=300.0,
        )
        if result.returncode != 0:
            # Remove only this invocation's target; never prune the whole repo.
            if os.path.lexists(target):
                _git_text(
                    [
                        "-C",
                        str(topology.current_toplevel),
                        "worktree",
                        "remove",
                        "--force",
                        str(target),
                    ],
                    cwd=topology.current_toplevel,
                    timeout=60.0,
                )
            raise RuntimeError(
                f"git worktree add failed: {result.stderr.strip()}"
            )
        gitdir_result = _require_ok(
            _git_text(
                ["-C", str(target), "rev-parse", "--absolute-git-dir"],
                cwd=target,
                timeout=10.0,
            ),
            "git rev-parse --absolute-git-dir",
        )
        worktree_gitdir = (
            Path(gitdir_result.stdout.strip()).expanduser().resolve()
        )
        record = replace(
            record, state="ready", worktree_gitdir=str(worktree_gitdir)
        )
        record = _write_record(paths.worktree_file, record)
    return record


def verify_worktree_identity(
    record: WorktreeRecord,
    *,
    expected_run_id: str,
    expected_store_root: Path,
    expected_source_repo_root: Path,
    expected_base_sha: str,
) -> WorktreeInspection:
    """Verify every identity binding and Git registration for a worktree."""
    for name, value in (
        ("expected_run_id", expected_run_id),
        ("expected_store_root", expected_store_root),
        ("expected_source_repo_root", expected_source_repo_root),
        ("expected_base_sha", expected_base_sha),
    ):
        if value is None:
            raise ValueError(f"{name} is required")
    if not isinstance(expected_run_id, str) or not expected_run_id:
        raise ValueError("expected_run_id is required")
    if not isinstance(expected_base_sha, str) or not expected_base_sha:
        raise ValueError("expected_base_sha is required")
    source_repo_root = Path(expected_source_repo_root).expanduser().resolve()
    topology = resolve_repo_topology(source_repo_root)
    expected_path = (
        Path(expected_store_root).expanduser().resolve()
        / ".worktrees"
        / f"{topology.repo_hash}-{expected_run_id}"
    )
    if record.run_id != expected_run_id:
        raise ValueError("Worktree record belongs to a different run")
    if Path(record.path).expanduser() != expected_path:
        raise ValueError("Worktree record path does not match this run")
    if (
        Path(record.source_repo_root).expanduser().resolve()
        != source_repo_root
    ):
        raise ValueError("Worktree record source repository does not match")
    if record.base_sha != expected_base_sha:
        raise ValueError("Worktree record base SHA does not match")
    if (
        Path(record.git_common_dir).expanduser().resolve()
        != topology.git_common_dir.resolve()
    ):
        raise ValueError("Worktree record common dir does not match")
    inspection, worktree_gitdir = _inspect_registered(
        expected_path, topology, expected_base_sha=expected_base_sha
    )
    if record.worktree_gitdir is not None and (
        Path(record.worktree_gitdir).expanduser().resolve()
        != worktree_gitdir.resolve()
    ):
        raise ValueError("Worktree record gitdir does not match")
    return inspection


def _assert_record_ownership(
    record: WorktreeRecord,
    *,
    expected_run_id: str,
    expected_store_root: Path,
    expected_source_repo_root: Path,
    expected_base_sha: str,
) -> tuple[RepoTopology, Path]:
    for name, value in (
        ("expected_run_id", expected_run_id),
        ("expected_store_root", expected_store_root),
        ("expected_source_repo_root", expected_source_repo_root),
        ("expected_base_sha", expected_base_sha),
    ):
        if value is None:
            raise ValueError(f"{name} is required")
    if not isinstance(expected_run_id, str) or not expected_run_id:
        raise ValueError("expected_run_id is required")
    if not isinstance(expected_base_sha, str) or not expected_base_sha:
        raise ValueError("expected_base_sha is required")
    source_repo_root = Path(expected_source_repo_root).expanduser().resolve()
    topology = resolve_repo_topology(source_repo_root)
    expected_path = (
        Path(expected_store_root).expanduser().resolve()
        / ".worktrees"
        / f"{topology.repo_hash}-{expected_run_id}"
    )
    if record.run_id != expected_run_id:
        raise ValueError("Worktree record belongs to a different run")
    if Path(record.path).expanduser() != expected_path:
        raise ValueError("Worktree record path does not match this run")
    if (
        Path(record.source_repo_root).expanduser().resolve()
        != source_repo_root
    ):
        raise ValueError("Worktree record source repository does not match")
    if record.base_sha != expected_base_sha:
        raise ValueError("Worktree record base SHA does not match")
    if (
        Path(record.git_common_dir).expanduser().resolve()
        != topology.git_common_dir.resolve()
    ):
        raise ValueError("Worktree record common dir does not match")
    if is_symlink_or_junction(expected_path):
        raise ValueError("Worktree path must not be a symlink or junction")
    return topology, expected_path


def _assert_change_protection(
    inspection: WorktreeInspection,
    *,
    force: bool,
    path: Path,
) -> None:
    if (inspection.dirty_files or inspection.has_new_commits) and not force:
        reasons = []
        if inspection.dirty_files:
            reasons.append("uncommitted changes")
        if inspection.has_new_commits:
            reasons.append("new commits")
        raise ValueError(
            f"Worktree {path} has {' and '.join(reasons)}; use --force to remove it"
        )


def _git_worktree_remove(
    topology: RepoTopology,
    expected_path: Path,
    *,
    force_argument: bool,
) -> None:
    args = [
        "-C",
        str(topology.current_toplevel),
        "worktree",
        "remove",
    ]
    if force_argument:
        args.append("--force")
    args.append(str(expected_path))
    result = _git_text(args, cwd=topology.current_toplevel, timeout=120.0)
    if result.returncode != 0:
        raise RuntimeError(
            f"git worktree remove failed: {result.stderr.strip()}"
        )


def _scan_foreign_git_entries(
    expected_path: Path, topology: RepoTopology
) -> None:
    """Reject partial targets containing repositories that are not ours."""
    errors: list[OSError] = []

    def onerror(error: OSError) -> None:
        errors.append(error)

    root = expected_path
    for directory, dirs, files in os.walk(
        root, onerror=onerror, followlinks=False
    ):
        current = Path(directory)
        for name in list(dirs):
            if name != ".git":
                continue
            if current == root:
                raise ValueError(
                    "Refusing to remove a directory containing its own Git repository"
                )
            raise ValueError(
                f"Refusing to remove directory containing nested Git repository: {current / name}"
            )
        if ".git" in files:
            git_entry = current / ".git"
            if current == root:
                if is_symlink_or_junction(git_entry):
                    raise ValueError(
                        "Refusing to remove a worktree with a linked .git entry"
                    )
                pointer = _parse_gitdir_file(git_entry)
                if not pointer.is_relative_to(topology.git_common_dir.resolve()):
                    raise ValueError(
                        "Refusing to remove a directory whose .git points to another repository"
                    )
            else:
                raise ValueError(
                    f"Refusing to remove directory containing nested Git repository: {git_entry}"
                )
    if errors:
        raise errors[0]


def cleanup_worktree(
    record: WorktreeRecord,
    *,
    expected_run_id: str,
    expected_store_root: Path,
    expected_source_repo_root: Path,
    expected_base_sha: str,
    worktree_file: Path,
    force: bool,
) -> dict:
    """Recover or remove one worktree across all four persisted states."""
    topology, expected_path = _assert_record_ownership(
        record,
        expected_run_id=expected_run_id,
        expected_store_root=expected_store_root,
        expected_source_repo_root=expected_source_repo_root,
        expected_base_sha=expected_base_sha,
    )
    lock_path = worktree_mgmt_lock_path(topology.git_common_dir)
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lease(lock_path, wait=True, timeout_seconds=30.0):
        is_registered = _is_registered(topology, expected_path)
        exists_on_disk = expected_path.exists() or is_symlink_or_junction(
            expected_path
        )
        state = record.state
        if state == "removed":
            if not is_registered and not exists_on_disk:
                return {
                    "state": "removed",
                    "removed": False,
                    "already_removed": True,
                }
            raise ValueError(
                "Worktree record is marked removed but resources still exist"
            )
        if state == "removing":
            if not is_registered and not exists_on_disk:
                updated = _write_record(
                    Path(worktree_file), replace(record, state="removed")
                )
                return {
                    "state": updated.state,
                    "removed": True,
                    "already_removed": False,
                }
            if is_registered:
                inspection = verify_worktree_identity(
                    record,
                    expected_run_id=expected_run_id,
                    expected_store_root=expected_store_root,
                    expected_source_repo_root=expected_source_repo_root,
                    expected_base_sha=expected_base_sha,
                )
                _assert_change_protection(
                    inspection, force=force, path=expected_path
                )
                _git_worktree_remove(
                    topology,
                    expected_path,
                    force_argument=force
                    and bool(inspection.dirty_files or inspection.has_new_commits),
                )
                updated = _write_record(
                    Path(worktree_file), replace(record, state="removed")
                )
                return {
                    "state": updated.state,
                    "removed": True,
                    "already_removed": False,
                    "head_sha": inspection.head_sha,
                    "dirty_files": list(inspection.dirty_files),
                }
            raise ValueError(
                "Worktree directory exists on disk but is not registered in Git; refusing to delete it"
            )
        if state == "creating":
            if not is_registered and not exists_on_disk:
                updated = _write_record(
                    Path(worktree_file), replace(record, state="removed")
                )
                return {
                    "state": updated.state,
                    "removed": True,
                    "already_removed": False,
                }
            if is_registered:
                inspection = verify_worktree_identity(
                    record,
                    expected_run_id=expected_run_id,
                    expected_store_root=expected_store_root,
                    expected_source_repo_root=expected_source_repo_root,
                    expected_base_sha=expected_base_sha,
                )
                _assert_change_protection(
                    inspection, force=force, path=expected_path
                )
                _git_worktree_remove(
                    topology,
                    expected_path,
                    force_argument=force
                    and bool(inspection.dirty_files or inspection.has_new_commits),
                )
                updated = _write_record(
                    Path(worktree_file), replace(record, state="removed")
                )
                return {
                    "state": updated.state,
                    "removed": True,
                    "already_removed": False,
                    "head_sha": inspection.head_sha,
                    "dirty_files": list(inspection.dirty_files),
                }
            if not force:
                raise ValueError(
                    "Unregistered partial worktree exists; use --force to remove it"
                )
            _scan_foreign_git_entries(expected_path, topology)
            shutil.rmtree(expected_path)
            updated = _write_record(
                Path(worktree_file), replace(record, state="removed")
            )
            return {
                "state": updated.state,
                "removed": True,
                "already_removed": False,
            }
        if state == "ready":
            inspection = verify_worktree_identity(
                record,
                expected_run_id=expected_run_id,
                expected_store_root=expected_store_root,
                expected_source_repo_root=expected_source_repo_root,
                expected_base_sha=expected_base_sha,
            )
            _assert_change_protection(
                inspection, force=force, path=expected_path
            )
            record = _write_record(
                Path(worktree_file), replace(record, state="removing")
            )
            _git_worktree_remove(
                topology,
                expected_path,
                force_argument=force
                and bool(inspection.dirty_files or inspection.has_new_commits),
            )
            updated = _write_record(
                Path(worktree_file), replace(record, state="removed")
            )
            return {
                "state": updated.state,
                "removed": True,
                "already_removed": False,
                "head_sha": inspection.head_sha,
                "dirty_files": list(inspection.dirty_files),
            }
        raise ValueError(f"Unknown worktree state: {state!r}")


def _path_entry_key(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def build_worktree_env(
    source_repo_root: Path,
    run_dir: Path,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build an isolated environment for processes started inside a worktree."""
    env = clean_git_env(base_env)
    raw_path = None
    for key in list(env):
        if key.upper() == "PATH":
            if raw_path is None:
                raw_path = env[key]
            env.pop(key)
    virtual_env = None
    conda_prefix = None
    for key in list(env):
        upper = key.upper()
        if upper == "VIRTUAL_ENV":
            virtual_env = env.pop(key)
        elif upper == "CONDA_PREFIX":
            conda_prefix = env.pop(key)
        elif upper in {
            "UV_PROJECT_ENVIRONMENT",
            "PYTHONPATH",
            "PYTHONHOME",
            "POETRY_ACTIVE",
        }:
            env.pop(key)

    repo_root = Path(source_repo_root).expanduser().resolve()
    forbidden: set[str] = set()
    for base in (virtual_env, conda_prefix):
        if not base:
            continue
        candidate = base.strip().strip('"').strip("'")
        if not candidate:
            continue
        base_path = Path(candidate).expanduser()
        if not base_path.is_absolute():
            continue
        base_path = base_path.resolve()
        for suffix in (("bin",), ("Scripts",), ("Library", "bin")):
            forbidden.add(
                _path_entry_key(str(base_path.joinpath(*suffix)))
            )

    cleaned_entries: list[str] = []
    seen: set[str] = set()
    if raw_path:
        for raw_entry in raw_path.split(os.pathsep):
            entry = raw_entry.strip().strip('"').strip("'").strip()
            if not entry:
                continue
            candidate = Path(entry)
            if not candidate.is_absolute():
                continue
            candidate = candidate.resolve()
            key = _path_entry_key(str(candidate))
            if key in forbidden or key in seen:
                continue
            if candidate.is_relative_to(repo_root):
                continue
            seen.add(key)
            cleaned_entries.append(str(candidate))
    env["PATH"] = os.pathsep.join(cleaned_entries)

    env_root = Path(run_dir) / "env"
    env_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    env["UV_PROJECT_ENVIRONMENT"] = str(env_root / "venv")
    env["RUFF_CACHE_DIR"] = str(env_root / "ruff-cache")
    env["MYPY_CACHE_DIR"] = str(env_root / "mypy-cache")
    cache_path = str(env_root / "pytest-cache")
    if os.name == "nt":
        quoted_cache = (
            f'"{cache_path}"'
            if any(ch.isspace() for ch in cache_path)
            else cache_path
        )
    else:
        quoted_cache = shlex.quote(cache_path)
    cache_option = f"-o cache_dir={quoted_cache}"
    existing_addopts = env.get("PYTEST_ADDOPTS", "").strip()
    env["PYTEST_ADDOPTS"] = (
        f"{existing_addopts} {cache_option}".strip()
    )
    return env


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except OSError:
            pass


def _temp_git_env(index_path: Path) -> dict[str, str]:
    env = clean_git_env()
    env["GIT_INDEX_FILE"] = str(index_path)
    return env


def _scan_submodules(
    root: Path,
    base_sha: str,
    *,
    extra_index: Path | None = None,
) -> str | None:
    """Return a warning when the worktree uses submodules or nested repos."""
    trees = ["HEAD", base_sha]
    seen: set[str] = set()
    for treeish in trees:
        if treeish in seen:
            continue
        seen.add(treeish)
        result = _git_bytes(
            ["-C", str(root), "ls-tree", "-r", "-z", treeish],
            cwd=root,
        )
        if result.returncode != 0:
            # A missing HEAD/base is handled elsewhere; still fail closed on
            # an unexpected Git error while scanning.
            if treeish == "HEAD" and b"unknown revision" in result.stderr.lower():
                continue
            raise RuntimeError(
                "Cannot scan worktree history for submodules: "
                + result.stderr.decode("utf-8", errors="replace").strip()
            )
        for entry in result.stdout.split(b"\0"):
            if not entry:
                continue
            decoded = os.fsdecode(entry)
            header, _, path = decoded.partition("\t")
            fields = header.split()
            if len(fields) >= 2 and fields[0] == "160000":
                return (
                    "Submodules are not supported by worktree patch export: "
                    f"{path}"
                )
            if path == ".gitmodules" or path.endswith("/.gitmodules"):
                return (
                    "Submodule metadata (.gitmodules) is not supported by "
                    "worktree patch export"
                )
    index_env = _temp_git_env(extra_index) if extra_index is not None else None
    index_result = _git_bytes(
        ["-C", str(root), "ls-files", "--stage", "-z"],
        cwd=root,
        env=index_env,
    )
    if index_result.returncode != 0:
        raise RuntimeError(
            "Cannot scan worktree index for submodules: "
            + index_result.stderr.decode("utf-8", errors="replace").strip()
        )
    for entry in index_result.stdout.split(b"\0"):
        if not entry:
            continue
        decoded = os.fsdecode(entry)
        header, _, path = decoded.partition("\t")
        fields = header.split()
        if len(fields) >= 2 and fields[0] == "160000":
            return (
                "Submodules are not supported by worktree patch export: "
                f"{path}"
            )
        if path == ".gitmodules" or path.endswith("/.gitmodules"):
            return (
                "Submodule metadata (.gitmodules) is not supported by "
                "worktree patch export"
            )
    if (root / ".gitmodules").exists():
        return (
            "Submodule metadata (.gitmodules) is not supported by "
            "worktree patch export"
        )
    errors: list[OSError] = []

    def onerror(error: OSError) -> None:
        errors.append(error)

    for directory, dirs, files in os.walk(root, onerror=onerror, followlinks=False):
        current = Path(directory)
        if current == root:
            # The worktree's own .git file/directory is expected.
            if ".git" in dirs:
                dirs.remove(".git")
            files = [name for name in files if name != ".git"]
        for name in [*dirs, *files]:
            if name == ".git":
                return (
                    "Nested Git repositories or submodules are not supported "
                    f"by worktree patch export: {current / name}"
                )
    if errors:
        raise errors[0]
    return None


def export_worktree_patch(
    record: WorktreeRecord, *, patch_path: Path
) -> dict:
    """Export a verified binary patch from a worktree without touching its index."""
    root = Path(record.path)
    if not root.is_dir():
        raise RuntimeError("Worktree directory does not exist")
    if is_symlink_or_junction(root):
        raise RuntimeError("Worktree path must not be a symlink or junction")
    base_sha = record.base_sha
    warning = _scan_submodules(root, base_sha)
    if warning is not None:
        return {
            "patch_status": "unsupported_submodules",
            "patch_path": None,
            "patch_sha256": None,
            "exported_tree_oid": None,
            "patch_warning": warning,
            "patch_error": None,
            "changed_files": [],
            "diff_stat": "",
        }
    base_tree_result = _require_ok(
        _git_text(
            ["-C", str(root), "rev-parse", f"{base_sha}^{{tree}}"],
            cwd=root,
        ),
        "git rev-parse base tree",
    )
    base_tree_oid = base_tree_result.stdout.strip()
    tracked_rcoder_result = _git_bytes(
        ["-C", str(root), "ls-tree", "-r", "-z", "--name-only", base_sha, "--", ".rcoder"],
        cwd=root,
    )
    if tracked_rcoder_result.returncode != 0:
        raise RuntimeError(
            "Cannot inspect tracked .rcoder files: "
            + tracked_rcoder_result.stderr.decode("utf-8", errors="replace").strip()
        )
    tracked_rcoder = [
        os.fsdecode(entry)
        for entry in tracked_rcoder_result.stdout.split(b"\0")
        if entry
    ]
    with tempfile.TemporaryDirectory(prefix="rcoder-exec-index-") as temp:
        temp_dir = Path(temp)
        index_one = temp_dir / "index-one"
        index_two = temp_dir / "index-two"
        env_one = _temp_git_env(index_one)
        env_two = _temp_git_env(index_two)
        _require_ok(
            _git_text(
                ["-C", str(root), "read-tree", base_sha],
                cwd=root,
                env=env_one,
            ),
            "git read-tree into export index",
        )
        if tracked_rcoder:
            add_args = [
                "-C",
                str(root),
                "add",
                "-A",
                "--",
                ".",
                ":!.rcoder",
            ]
            _require_ok(
                _git_text(add_args, cwd=root, env=env_one),
                "git add into export index",
            )
            _require_ok(
                _git_text(
                    ["-C", str(root), "add", "-A", "--", *tracked_rcoder],
                    cwd=root,
                    env=env_one,
                ),
                "git add tracked .rcoder files into export index",
            )
        else:
            _require_ok(
                _git_text(
                    ["-C", str(root), "add", "-A", "--", ".", ":!.rcoder"],
                    cwd=root,
                    env=env_one,
                ),
                "git add into export index",
            )
        index_warning = _scan_submodules(
            root, base_sha, extra_index=index_one
        )
        if index_warning is not None:
            return {
                "patch_status": "unsupported_submodules",
                "patch_path": None,
                "patch_sha256": None,
                "exported_tree_oid": None,
                "patch_warning": index_warning,
                "patch_error": None,
                "changed_files": [],
                "diff_stat": "",
            }
        tree_one_result = _require_ok(
            _git_text(
                ["-C", str(root), "write-tree"], cwd=root, env=env_one
            ),
            "git write-tree for export index",
        )
        tree_oid_one = tree_one_result.stdout.strip()
        changed_result = _git_bytes(
            [
                "-C",
                str(root),
                "diff",
                "--cached",
                "--name-only",
                "-z",
                base_sha,
            ],
            cwd=root,
            env=env_one,
        )
        changed_files = (
            [
                os.fsdecode(entry)
                for entry in changed_result.stdout.split(b"\0")
                if entry
            ]
            if changed_result.returncode == 0
            else []
        )
        stat_result = _git_text(
            ["-C", str(root), "diff", "--cached", "--stat", base_sha],
            cwd=root,
            env=env_one,
        )
        diff_stat = (
            stat_result.stdout.strip() if stat_result.returncode == 0 else ""
        )
        if tree_oid_one == base_tree_oid:
            return {
                "patch_status": "empty",
                "patch_path": None,
                "patch_sha256": None,
                "exported_tree_oid": tree_oid_one,
                "patch_warning": None,
                "patch_error": None,
                "changed_files": [],
                "diff_stat": "",
            }
        diff_result = _git_bytes(
            [
                "-C",
                str(root),
                "diff",
                "--cached",
                "--binary",
                "--full-index",
                "--no-ext-diff",
                "--no-textconv",
                "--no-color",
                base_sha,
            ],
            cwd=root,
            env=env_one,
        )
        if diff_result.returncode != 0:
            raise RuntimeError(
                "Cannot export worktree patch: "
                + diff_result.stderr.decode("utf-8", errors="replace").strip()
            )
        patch_bytes = diff_result.stdout
        patch_sha256 = hashlib.sha256(patch_bytes).hexdigest()
        _atomic_write_bytes(patch_path, patch_bytes)
        _require_ok(
            _git_text(
                ["-C", str(root), "read-tree", base_sha],
                cwd=root,
                env=env_two,
            ),
            "git read-tree into verification index",
        )
        apply_result = _git_text(
            [
                "-C",
                str(root),
                "apply",
                "--cached",
                str(patch_path),
            ],
            cwd=root,
            env=env_two,
        )
        if apply_result.returncode != 0:
            return {
                "patch_status": "check_failed",
                "patch_path": str(patch_path),
                "patch_sha256": patch_sha256,
                "exported_tree_oid": tree_oid_one,
                "patch_warning": None,
                "patch_error": (
                    "git apply --cached failed: " + apply_result.stderr.strip()
                ),
                "changed_files": sorted(changed_files),
                "diff_stat": diff_stat,
            }
        tree_two_result = _require_ok(
            _git_text(
                ["-C", str(root), "write-tree"], cwd=root, env=env_two
            ),
            "git write-tree for verification index",
        )
        tree_oid_two = tree_two_result.stdout.strip()
        if tree_oid_two != tree_oid_one:
            return {
                "patch_status": "check_failed",
                "patch_path": str(patch_path),
                "patch_sha256": patch_sha256,
                "exported_tree_oid": tree_oid_one,
                "patch_warning": None,
                "patch_error": (
                    "Patch verification tree mismatch: "
                    f"{tree_oid_one} != {tree_oid_two}"
                ),
                "changed_files": sorted(changed_files),
                "diff_stat": diff_stat,
            }
        return {
            "patch_status": "verified",
            "patch_path": str(patch_path),
            "patch_sha256": patch_sha256,
            "exported_tree_oid": tree_oid_one,
            "patch_warning": None,
            "patch_error": None,
            "changed_files": sorted(changed_files),
            "diff_stat": diff_stat,
        }
