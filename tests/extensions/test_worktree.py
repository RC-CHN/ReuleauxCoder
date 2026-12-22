"""Worktree topology, identity, cleanup recovery, environment and patch export."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from reuleauxcoder.domain.exec import ExecSpec
from reuleauxcoder.extensions import worktree as wt
from reuleauxcoder.extensions.worktree import (
    WorktreeRecord,
    build_worktree_env,
    cleanup_worktree,
    create_worktree,
    export_worktree_patch,
    resolve_repo_topology,
    resolve_safe_execution_cwd,
    resolve_worktree_base_sha,
    verify_worktree_identity,
    worktree_mgmt_lock_path,
)
from reuleauxcoder.infrastructure.persistence import job_store
from reuleauxcoder.infrastructure.persistence.job_store import LeaseBusy, lease
from reuleauxcoder.infrastructure.persistence.run_paths import (
    ExecStore,
    RunPaths,
    is_symlink_or_junction,
    validate_output_path,
    validate_store_layout,
)
from reuleauxcoder.infrastructure.version_control.git_env import (
    LOCAL_GIT_ENV_VARS,
    clean_git_env,
)
from reuleauxcoder.infrastructure.version_control.git_monitor import GitMonitor
from reuleauxcoder.infrastructure.workspace import search as search_module


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=check,
        capture_output=True,
        text=True,
    )


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.setenv("USERPROFILE", str(path))
    return path


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "config", "user.name", "Test")
    (root / "a.txt").write_text("one\n")
    (root / "src").mkdir()
    (root / "src" / "b.txt").write_text("two\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    return root


def create_run(tmp_path, workspace, run_id="run1"):
    topology = resolve_repo_topology(workspace)
    base_ref, base_sha = resolve_worktree_base_sha(topology, None)
    store = ExecStore(tmp_path / "store")
    spec = ExecSpec(
        "task",
        str(workspace),
        policy="workspace-auto",
        worktree=True,
        worktree_base=base_ref,
        worktree_base_sha=base_sha,
    )
    run_id, _ = store.create(spec, run_id)
    paths = store.paths(run_id)
    validate_store_layout(
        paths,
        topology.forbidden_store_roots,
        worktree_target=store.root
        / ".worktrees"
        / f"{topology.repo_hash}-{run_id}",
    )
    record = create_worktree(
        paths, topology, base_ref=base_ref, base_sha=base_sha
    )
    return topology, base_ref, base_sha, store, paths, record


def cleanup(record, store, paths, topology, base_sha, *, force=False):
    return cleanup_worktree(
        record,
        expected_run_id=record.run_id,
        expected_store_root=store.root,
        expected_source_repo_root=topology.current_toplevel,
        expected_base_sha=base_sha,
        worktree_file=paths.worktree_file,
        force=force,
    )


def test_clean_git_env_strips_local_vars_and_disables_prompt():
    base = {name: "1" for name in LOCAL_GIT_ENV_VARS}
    base.update(
        {
            "GIT_TERMINAL_PROMPT": "1",
            "PATH": "/bin",
            "KEEP": "yes",
        }
    )
    cleaned = clean_git_env(base)
    assert all(name not in cleaned for name in LOCAL_GIT_ENV_VARS)
    assert cleaned["GIT_TERMINAL_PROMPT"] == "0"
    assert cleaned["PATH"] == "/bin" and cleaned["KEEP"] == "yes"


def test_git_monitor_and_search_ignore_polluted_git_environment(
    tmp_path, repo, monkeypatch
):
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_SHALLOW_FILE", "GIT_INDEX_FILE"):
        monkeypatch.setenv(name, str(tmp_path / "does-not-exist"))
    snapshot = GitMonitor(repo).snapshot(turn_id="test")
    assert snapshot is not None
    listed = list(search_module._git_files(repo, 10.0))
    assert repo / "a.txt" in listed
    searched = list(
        search_module._files(repo, set(), False, 10.0, lambda: False)
    )
    assert repo / "a.txt" in searched


def test_run_paths_layout_and_store_remove_state(tmp_path, home):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = ExecStore(tmp_path / "store")
    run_id, _ = store.create(
        ExecSpec("task", str(workspace), policy="read-only"), "run1"
    )
    paths = store.paths(run_id)
    assert paths.worktrees_dir == store.root / ".worktrees"
    assert paths.control_lock == store.root / ".locks" / "run1.control.lock"
    assert paths.worktree_file == paths.run_dir / "worktree.json"
    assert paths.patch_file == paths.run_dir / "changes.patch"
    with lease(paths.run_lock):
        store.remove_state(run_id)
    assert not paths.run_dir.exists()
    assert paths.locks_dir.is_dir()
    assert paths.run_lock.exists()


def test_store_remove_state_refuses_busy_control_lock(tmp_path, home):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = ExecStore(tmp_path / "store")
    run_id, _ = store.create(
        ExecSpec("task", str(workspace), policy="read-only"), "run1"
    )
    paths = store.paths(run_id)
    with lease(paths.run_lock):
        with lease(paths.control_lock):
            with pytest.raises(LeaseBusy):
                store.remove_state(run_id)
        assert paths.run_dir.exists()


def test_validate_store_layout_and_output_path(tmp_path, repo, home):
    forbidden = (repo,)
    inside = RunPaths(repo / "store", "run1")
    with pytest.raises(ValueError):
        validate_store_layout(inside, forbidden)

    containing = RunPaths(tmp_path, "run1")
    with pytest.raises(ValueError):
        validate_store_layout(containing, forbidden)

    store = tmp_path / "store"
    store.mkdir()
    target = tmp_path / "other"
    target.mkdir()
    (store / ".locks").symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError):
        validate_store_layout(RunPaths(store, "run1"), forbidden)
    (store / ".locks").unlink()

    (store / ".worktrees").symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError):
        validate_store_layout(RunPaths(store, "run1"), forbidden)
    (store / ".worktrees").unlink()

    paths = RunPaths(store, "run1")
    existing = store / ".worktrees" / "repo-run1"
    existing.mkdir(parents=True)
    with pytest.raises(ValueError):
        validate_store_layout(paths, forbidden, worktree_target=existing)
    assert is_symlink_or_junction(store / ".worktrees") is False

    lock_dir = home / ".rcoder" / ".worktree-locks"
    lock_dir.mkdir(parents=True)
    unattended = repo / ".rcoder" / "unattended.lock"
    with pytest.raises(ValueError):
        validate_output_path(
            store / "out.json", store_root=store
        )
    with pytest.raises(ValueError):
        validate_output_path(
            lock_dir / "out.json",
            store_root=store,
            forbidden_lock_dirs=(lock_dir,),
        )
    with pytest.raises(ValueError):
        validate_output_path(
            unattended,
            store_root=store,
            forbidden_lock_dirs=(paths.locks_dir,),
            forbidden_files=(unattended,),
        )
    validate_output_path(
        tmp_path / "result.json",
        store_root=store,
        forbidden_lock_dirs=(paths.locks_dir, lock_dir),
        forbidden_files=(unattended,),
    )


def test_posix_lease_timeout_and_validation(tmp_path):
    path = tmp_path / "lock"
    for bad in (-1, float("nan"), float("inf"), True):
        with pytest.raises(ValueError):
            with lease(path, timeout_seconds=bad):
                pass
    with lease(path):
        with pytest.raises(LeaseBusy):
            with lease(path, wait=True, timeout_seconds=0):
                pass
        with pytest.raises(LeaseBusy):
            with lease(path, wait=True, timeout_seconds=0.05):
                pass
    with lease(path, wait=True, timeout_seconds=0.5):
        pass


def test_windows_lease_retries_only_contention_and_propagates_errors(
    tmp_path, monkeypatch
):
    class FakeMsvcrt:
        LK_NBLCK = 2
        LK_UNLCK = 0

        def __init__(self, effects):
            self.effects = list(effects)
            self.calls = []

        def locking(self, fd, mode, count):
            self.calls.append(mode)
            if mode == self.LK_UNLCK:
                return
            effect = self.effects.pop(0) if self.effects else None
            if effect is not None:
                raise effect

    monkeypatch.setattr(job_store.os, "name", "nt")
    path = tmp_path / "win.lock"

    permanent = FakeMsvcrt([OSError(errno.EIO, "io failure")])
    monkeypatch.setitem(sys.modules, "msvcrt", permanent)
    with pytest.raises(OSError) as error:
        with lease(path, wait=True, timeout_seconds=1):
            pass
    assert error.value.errno == errno.EIO
    assert permanent.calls == [FakeMsvcrt.LK_NBLCK]

    busy = OSError(errno.EACCES, "busy")
    timeout_zero = FakeMsvcrt([busy])
    monkeypatch.setitem(sys.modules, "msvcrt", timeout_zero)
    with pytest.raises(LeaseBusy):
        with lease(path, wait=True, timeout_seconds=0):
            pass
    assert len(timeout_zero.calls) == 1

    win_busy = OSError(errno.EACCES, "busy")
    win_busy.winerror = 32
    retries = FakeMsvcrt([busy, win_busy, None])
    monkeypatch.setitem(sys.modules, "msvcrt", retries)
    with lease(path, wait=True, timeout_seconds=1):
        pass
    assert retries.calls.count(FakeMsvcrt.LK_NBLCK) == 3
    assert retries.calls[-1] == FakeMsvcrt.LK_UNLCK


def test_resolve_topology_from_linked_worktree_and_safe_cwd(tmp_path, repo):
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "--detach", str(linked), "HEAD")
    topology = resolve_repo_topology(linked)
    assert topology.current_toplevel == linked.resolve()
    assert topology.main_worktree_root == repo.resolve()
    assert topology.relative_subdir == ""
    assert topology.git_common_dir == (repo / ".git").resolve()
    assert topology.source_cwd in topology.forbidden_store_roots
    assert topology.main_worktree_root in topology.forbidden_store_roots

    sub_topology = resolve_repo_topology(repo / "src")
    assert sub_topology.relative_subdir == "src"

    _, _, _, store, paths, record = create_run(tmp_path, repo)
    assert resolve_safe_execution_cwd(Path(record.path), "") == Path(
        record.path
    )
    assert resolve_safe_execution_cwd(
        Path(record.path), record.relative_subdir
    ) == Path(record.path)
    sub = resolve_safe_execution_cwd(Path(record.path), "src")
    assert sub == Path(record.path) / "src"

    with pytest.raises(ValueError):
        resolve_safe_execution_cwd(Path(record.path), "../repo")
    with pytest.raises(ValueError):
        resolve_safe_execution_cwd(Path(record.path), "missing")

    target = repo / "src"
    (Path(record.path) / "src" / "b.txt").unlink()
    (Path(record.path) / "src").rmdir()
    (Path(record.path) / "src").symlink_to(
        target, target_is_directory=True
    )
    with pytest.raises(ValueError):
        resolve_safe_execution_cwd(Path(record.path), "src")
    assert store.paths(paths.run_id).worktree_file.exists()


def test_worktree_identity_rejects_tampering_even_with_force(tmp_path, repo):
    topology, base_ref, base_sha, store, paths, record = create_run(
        tmp_path, repo
    )
    inspection = verify_worktree_identity(
        record,
        expected_run_id=record.run_id,
        expected_store_root=store.root,
        expected_source_repo_root=topology.current_toplevel,
        expected_base_sha=base_sha,
    )
    assert inspection.path == Path(record.path)
    assert inspection.head_sha == base_sha
    assert not inspection.dirty_files and not inspection.has_new_commits

    tampered = replace(record, base_sha="0" * 40)
    with pytest.raises(ValueError):
        verify_worktree_identity(
            tampered,
            expected_run_id=record.run_id,
            expected_store_root=store.root,
            expected_source_repo_root=topology.current_toplevel,
            expected_base_sha=base_sha,
        )
    with pytest.raises(ValueError):
        cleanup(
            tampered,
            store,
            paths,
            topology,
            base_sha,
            force=True,
        )

    tampered_path = replace(record, path=str(tmp_path / "elsewhere"))
    with pytest.raises(ValueError):
        verify_worktree_identity(
            tampered_path,
            expected_run_id=record.run_id,
            expected_store_root=store.root,
            expected_source_repo_root=topology.current_toplevel,
            expected_base_sha=base_sha,
        )

    back_pointer = Path(record.worktree_gitdir) / "gitdir"
    original_back = back_pointer.read_text()
    back_pointer.write_text(str(tmp_path / "other-worktree" / ".git") + "\n")
    with pytest.raises(ValueError):
        verify_worktree_identity(
            record,
            expected_run_id=record.run_id,
            expected_store_root=store.root,
            expected_source_repo_root=topology.current_toplevel,
            expected_base_sha=base_sha,
        )
    with pytest.raises(ValueError):
        cleanup(record, store, paths, topology, base_sha, force=True)
    back_pointer.write_text(original_back)

    with pytest.raises(ValueError):
        verify_worktree_identity(
            record,
            expected_run_id="other",
            expected_store_root=store.root,
            expected_source_repo_root=topology.current_toplevel,
            expected_base_sha=base_sha,
        )
    with pytest.raises(ValueError):
        verify_worktree_identity(
            record,
            expected_run_id=record.run_id,
            expected_store_root=store.root,
            expected_source_repo_root=topology.current_toplevel,
            expected_base_sha="1" * 40,
        )


def test_cleanup_ready_dirty_new_commit_and_force(tmp_path, repo):
    topology, base_ref, base_sha, store, paths, record = create_run(
        tmp_path, repo
    )
    root = Path(record.path)
    (root / "a.txt").write_text("dirty\n")
    with pytest.raises(ValueError):
        cleanup(record, store, paths, topology, base_sha)
    assert root.exists()

    result = cleanup(record, store, paths, topology, base_sha, force=True)
    assert result["removed"] and result["state"] == "removed"
    assert not root.exists()
    record_file = WorktreeRecord.from_dict(json.loads(paths.worktree_file.read_text()))
    assert record_file.state == "removed"
    again = cleanup(record_file, store, paths, topology, base_sha)
    assert again["already_removed"] is True

    topology2, _, base_sha2, store2, paths2, record2 = create_run(
        tmp_path, repo, run_id="run2"
    )
    root2 = Path(record2.path)
    git(root2, "commit", "--allow-empty", "-m", "extra")
    with pytest.raises(ValueError):
        cleanup(record2, store2, paths2, topology2, base_sha2)
    result = cleanup(record2, store2, paths2, topology2, base_sha2, force=True)
    assert result["removed"] and result["head_sha"] != base_sha2
    assert not root2.exists()


def test_cleanup_recovery_matrix_states(tmp_path, repo):
    # removing after Git already deleted the worktree -> idempotent completion
    topology, _, base_sha, store, paths, record = create_run(tmp_path, repo)
    root = Path(record.path)
    git(repo, "worktree", "remove", "--force", str(root))
    removing = replace(record, state="removing")
    wt._write_record(paths.worktree_file, removing)
    result = cleanup(removing, store, paths, topology, base_sha)
    assert result["removed"] and result["state"] == "removed"
    assert WorktreeRecord.from_dict(
        json.loads(paths.worktree_file.read_text())
    ).state == "removed"

    # creating after Git registered (crash before writing ready)
    topology2, _, base_sha2, store2, paths2, record2 = create_run(
        tmp_path, repo, run_id="run2"
    )
    creating = replace(record2, state="creating", worktree_gitdir=None)
    wt._write_record(paths2.worktree_file, creating)
    result = cleanup(creating, store2, paths2, topology2, base_sha2)
    assert result["removed"] and not Path(record2.path).exists()

    # creating with unregistered partial directory: requires force
    topology3, _, base_sha3, store3, paths3, record3 = create_run(
        tmp_path, repo, run_id="run3"
    )
    root3 = Path(record3.path)
    git(repo, "worktree", "remove", "--force", str(root3))
    root3.mkdir()
    (root3 / "partial.txt").write_text("partial\n")
    creating3 = replace(record3, state="creating", worktree_gitdir=None)
    wt._write_record(paths3.worktree_file, creating3)
    with pytest.raises(ValueError):
        cleanup(creating3, store3, paths3, topology3, base_sha3)
    assert root3.exists()
    result = cleanup(
        creating3, store3, paths3, topology3, base_sha3, force=True
    )
    assert result["removed"] and not root3.exists()

    # creating partial directory with foreign .git is never deleted
    topology4, _, base_sha4, store4, paths4, record4 = create_run(
        tmp_path, repo, run_id="run4"
    )
    root4 = Path(record4.path)
    git(repo, "worktree", "remove", "--force", str(root4))
    root4.mkdir()
    (root4 / ".git").write_text(
        f"gitdir: {tmp_path / 'other-repository' / '.git' / 'worktrees' / 'x'}\n"
    )
    creating4 = replace(record4, state="creating", worktree_gitdir=None)
    wt._write_record(paths4.worktree_file, creating4)
    with pytest.raises(ValueError):
        cleanup(creating4, store4, paths4, topology4, base_sha4, force=True)
    assert root4.exists()

    # removing registered performs identity check and removal
    topology5, _, base_sha5, store5, paths5, record5 = create_run(
        tmp_path, repo, run_id="run5"
    )
    removing5 = replace(record5, state="removing")
    wt._write_record(paths5.worktree_file, removing5)
    result = cleanup(removing5, store5, paths5, topology5, base_sha5)
    assert result["removed"] and not Path(record5.path).exists()

    # removing with orphan directory on disk is refused
    topology6, _, base_sha6, store6, paths6, record6 = create_run(
        tmp_path, repo, run_id="run6"
    )
    root6 = Path(record6.path)
    git(repo, "worktree", "remove", "--force", str(root6))
    root6.mkdir()
    removing6 = replace(record6, state="removing")
    wt._write_record(paths6.worktree_file, removing6)
    with pytest.raises(ValueError):
        cleanup(removing6, store6, paths6, topology6, base_sha6, force=True)
    assert root6.exists()

    # removed with resources still present is inconsistent
    removed7 = replace(record6, state="removed")
    with pytest.raises(ValueError):
        cleanup(removed7, store6, paths6, topology6, base_sha6)


def test_git_worktree_remove_failure_keeps_removing_state(
    tmp_path, repo, monkeypatch
):
    topology, _, base_sha, store, paths, record = create_run(tmp_path, repo)

    def fail_remove(*args, **kwargs):
        raise RuntimeError("simulated git failure")

    with monkeypatch.context() as patch:
        patch.setattr(wt, "_git_worktree_remove", fail_remove)
        with pytest.raises(RuntimeError):
            cleanup(record, store, paths, topology, base_sha)
    assert Path(record.path).exists()
    persisted = WorktreeRecord.from_dict(
        json.loads(paths.worktree_file.read_text())
    )
    assert persisted.state == "removing"

    result = cleanup(persisted, store, paths, topology, base_sha)
    assert result["removed"] and not Path(record.path).exists()


def test_build_worktree_env_cleans_path_and_isolates_caches(
    tmp_path, repo, home
):
    run_dir = tmp_path / "store" / "run1"
    run_dir.mkdir(parents=True)
    tools = tmp_path / "tools"
    tools.mkdir()
    venv = tmp_path / "venv"
    conda = tmp_path / "conda"
    for directory in (venv / "bin", conda / "Scripts", conda / "Library" / "bin"):
        directory.mkdir(parents=True)
    base_env = {
        "PATH": os.pathsep.join(
            [
                str(repo / ".venv" / "bin"),
                f'"{venv / "bin"}"',
                str(conda / "Scripts"),
                "relative/bin",
                "",
                f"'{tools}'",
            ]
        ),
        "VIRTUAL_ENV": str(venv),
        "CONDA_PREFIX": str(conda),
        "UV_PROJECT_ENVIRONMENT": "old",
        "PYTHONPATH": "old-pythonpath",
        "PYTHONHOME": "/old/pythonhome",
        "POETRY_ACTIVE": "1",
        "GIT_DIR": "/bad/gitdir",
        "GIT_WORK_TREE": "/bad/worktree",
        "PYTEST_ADDOPTS": "-x",
        "SECRET_KEEP": "yes",
    }
    env = build_worktree_env(repo, run_dir, base_env)
    assert env["PATH"] == str(tools.resolve())
    for name in (
        "VIRTUAL_ENV",
        "CONDA_PREFIX",
        "PYTHONPATH",
        "PYTHONHOME",
        "POETRY_ACTIVE",
        "GIT_DIR",
        "GIT_WORK_TREE",
    ):
        assert name not in env
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["SECRET_KEEP"] == "yes"
    env_root = run_dir / "env"
    assert env_root.is_dir()
    assert env["UV_PROJECT_ENVIRONMENT"] == str(env_root / "venv")
    assert env["RUFF_CACHE_DIR"] == str(env_root / "ruff-cache")
    assert env["MYPY_CACHE_DIR"] == str(env_root / "mypy-cache")
    assert env["PYTEST_ADDOPTS"].startswith("-x ")
    assert env["PYTEST_ADDOPTS"].endswith(
        f"-o cache_dir={env_root / 'pytest-cache'}"
    )


def test_export_empty_patch(tmp_path, repo):
    _, _, _, _, paths, record = create_run(tmp_path, repo)
    result = export_worktree_patch(record, patch_path=paths.patch_file)
    assert result["patch_status"] == "empty"
    assert result["patch_path"] is None
    assert result["changed_files"] == []
    assert not paths.patch_file.exists()


def test_export_patch_variants_and_untouched_real_index(tmp_path, repo):
    (repo / "delete.txt").write_text("gone\n")
    (repo / "rename.txt").write_text("move me\n")
    (repo / "binary.bin").write_bytes(b"\x00\x01\x02")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "more")
    _, _, base_sha, _, paths, record = create_run(tmp_path, repo)
    root = Path(record.path)
    real_index = Path(record.worktree_gitdir) / "index"
    before = real_index.read_bytes()

    (root / "a.txt").write_text("changed\n")
    (root / "new.txt").write_text("new\n")
    (root / "delete.txt").unlink()
    (root / "rename.txt").rename(root / "moved.txt")
    (root / "binary.bin").write_bytes(b"\x00\xff\x10\x11")

    result = export_worktree_patch(record, patch_path=paths.patch_file)
    assert result["patch_status"] == "verified", result
    assert result["patch_error"] is None
    assert result["patch_path"] == str(paths.patch_file)
    assert paths.patch_file.is_file()
    assert result["patch_sha256"] == hashlib.sha256(
        paths.patch_file.read_bytes()
    ).hexdigest()
    assert result["exported_tree_oid"]
    assert {"a.txt", "new.txt", "delete.txt", "binary.bin", "moved.txt"} <= set(
        result["changed_files"]
    )
    assert ".rcoder" not in " ".join(result["changed_files"])
    assert result["diff_stat"]
    assert real_index.read_bytes() == before

    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", str(repo), str(clone)],
        check=True,
        capture_output=True,
    )
    git(clone, "checkout", "-q", base_sha)
    applied = subprocess.run(
        ["git", "apply", "--index", str(paths.patch_file)],
        cwd=clone,
        capture_output=True,
        text=True,
    )
    assert applied.returncode == 0, applied.stderr
    assert (clone / "a.txt").read_text() == "changed\n"
    assert (clone / "new.txt").read_text() == "new\n"
    assert not (clone / "delete.txt").exists()
    assert (clone / "binary.bin").read_bytes() == b"\x00\xff\x10\x11"
    assert (clone / "moved.txt").exists()


def test_export_excludes_untracked_rcoder_and_keeps_tracked_files(
    tmp_path, repo
):
    (repo / ".rcoder").mkdir()
    (repo / ".rcoder" / "keep.txt").write_text("keep\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "tracked rcoder")
    _, _, _, _, paths, record = create_run(tmp_path, repo)
    root = Path(record.path)
    (root / ".rcoder" / "keep.txt").write_text("keep changed\n")
    untracked_content = "unique untracked rcoder content\n"
    (root / ".rcoder" / "untracked.txt").write_text(untracked_content)

    result = export_worktree_patch(record, patch_path=paths.patch_file)
    assert result["patch_status"] == "verified", result
    assert ".rcoder/keep.txt" in result["changed_files"]
    assert ".rcoder/untracked.txt" not in result["changed_files"]

    blob = hashlib.sha1(
        f"blob {len(untracked_content.encode())}\0".encode()
        + untracked_content.encode()
    ).hexdigest()
    exists = git(repo, "cat-file", "-e", blob, check=False)
    assert exists.returncode != 0


def test_export_submodule_detection_from_root_and_subdir(tmp_path, repo):
    (repo / ".gitmodules").write_text(
        '[submodule "x"]\n\tpath = x\n\turl = https://example.invalid/x.git\n'
    )
    git(repo, "add", ".gitmodules")
    git(repo, "commit", "-qm", "gitmodules")
    _, _, _, _, paths, record = create_run(tmp_path, repo, run_id="subm")
    result = export_worktree_patch(record, patch_path=paths.patch_file)
    assert result["patch_status"] == "unsupported_submodules"
    assert result["patch_path"] is None
    assert result["patch_warning"]
    assert not paths.patch_file.exists()

    # Nested .git scanning always uses the worktree root, even from a subdir.
    _, _, _, _, paths2, record2 = create_run(
        tmp_path, repo / "src", run_id="subdir"
    )
    assert record2.relative_subdir == "src"
    root2 = Path(record2.path)
    (root2 / "nested").mkdir()
    (root2 / "nested" / ".git").mkdir()
    result2 = export_worktree_patch(record2, patch_path=paths2.patch_file)
    assert result2["patch_status"] == "unsupported_submodules"


def test_export_rejects_gitlink_entry(tmp_path, repo):
    head = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{head},sub")
    git(repo, "commit", "-qm", "gitlink")
    _, _, _, _, paths, record = create_run(tmp_path, repo)
    result = export_worktree_patch(record, patch_path=paths.patch_file)
    assert result["patch_status"] == "unsupported_submodules"
    assert result["patch_path"] is None


def test_export_from_subdir_covers_whole_worktree_root(tmp_path, repo):
    _, _, _, _, paths, record = create_run(tmp_path, repo / "src")
    root = Path(record.path)
    (root / "a.txt").write_text("root changed\n")
    (root / "src" / "b.txt").write_text("sub changed\n")
    result = export_worktree_patch(record, patch_path=paths.patch_file)
    assert result["patch_status"] == "verified", result
    assert {"a.txt", "src/b.txt"} <= set(result["changed_files"])


def test_export_tree_mismatch_returns_check_failed(tmp_path, repo, monkeypatch):
    _, _, _, _, paths, record = create_run(tmp_path, repo)
    (Path(record.path) / "a.txt").write_text("changed\n")
    original = wt._git_text
    writes = {"count": 0}

    def fake(args, **kwargs):
        result = original(args, **kwargs)
        if "write-tree" in args:
            writes["count"] += 1
            if writes["count"] == 2 and result.returncode == 0:
                return subprocess.CompletedProcess(
                    result.args,
                    0,
                    stdout="f" * 40 + "\n",
                    stderr="",
                )
        return result

    monkeypatch.setattr(wt, "_git_text", fake)
    result = export_worktree_patch(record, patch_path=paths.patch_file)
    assert result["patch_status"] == "check_failed"
    assert result["patch_error"]
    assert result["patch_path"] == str(paths.patch_file)


def test_worktree_record_roundtrip_metadata():
    record = WorktreeRecord(
        run_id="run",
        path="/tmp/worktree",
        source_repo_root="/tmp/repo",
        source_cwd="/tmp/repo/src",
        relative_subdir="src",
        base_ref="HEAD",
        base_sha="a" * 40,
        git_common_dir="/tmp/repo/.git",
        worktree_gitdir="/tmp/repo/.git/worktrees/run",
        state="ready",
        created_at=1.0,
        updated_at=2.0,
        head_sha="b" * 40,
        patch_status="verified",
        patch_path="/tmp/patch",
        patch_sha256="c" * 64,
        exported_tree_oid="d" * 40,
        changed_files=("a.txt",),
        diff_stat="1 file changed",
    )
    assert WorktreeRecord.from_dict(record.to_dict()) == record
    legacy = dict(record.to_dict())
    for key in (
        "head_sha",
        "patch_status",
        "patch_path",
        "patch_sha256",
        "exported_tree_oid",
        "changed_files",
        "diff_stat",
    ):
        legacy.pop(key)
    assert WorktreeRecord.from_dict(legacy).state == "ready"


def test_worktree_mgmt_lock_path_uses_common_dir_hash(repo, home):
    topology = resolve_repo_topology(repo)
    path = worktree_mgmt_lock_path(topology.git_common_dir)
    assert path.parent == home / ".rcoder" / ".worktree-locks"
    assert path.name.endswith(".lock")
    assert len(path.stem) == 16
