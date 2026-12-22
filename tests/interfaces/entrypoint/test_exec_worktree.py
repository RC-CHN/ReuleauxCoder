"""End-to-end rcoder exec --worktree isolation, config, cleanup and export."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from reuleauxcoder.domain.config.models import Config
from reuleauxcoder.domain.llm.models import ToolCall
from reuleauxcoder.extensions.lsp.config import LspConfig
from reuleauxcoder.extensions.lsp.manager import LspManager
from reuleauxcoder.extensions.lsp.registry import (
    LanguageId,
    resolve_server_launch,
)
from reuleauxcoder.extensions.worktree import (
    WorktreeRecord,
    resolve_repo_topology,
)
from reuleauxcoder.infrastructure.persistence.job_store import (
    lease,
    read_json,
)
from reuleauxcoder.infrastructure.persistence.run_paths import (
    ExecStore,
    workspace_unattended_lock_path,
)
from reuleauxcoder.interfaces import exec as cli
from reuleauxcoder.interfaces.entrypoint import exec as entrypoint
from reuleauxcoder.interfaces.entrypoint.dependencies import (
    _default_load_config,
)
from reuleauxcoder.interfaces.entrypoint.exec import run_exec as real_run_exec
from reuleauxcoder.services.config.loader import ConfigLoader
from tests.interfaces.entrypoint.test_exec import Model
from tests.interfaces.entrypoint.test_exec_write import script

ROOT = Path(__file__).resolve().parents[3]


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=check,
        capture_output=True,
        text=True,
    )


@pytest.fixture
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
    (root / "shared.txt").write_text("base\n")
    (root / "src").mkdir()
    (root / "src" / "local.txt").write_text("local\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    return root


def make_model(*steps, config=None):
    return script(
        *steps,
        config=config
        or Config(api_key="test", lsp={"enabled": False}),
    )


def run_cli(monkeypatch, model, args):
    monkeypatch.setattr(
        entrypoint,
        "run_exec",
        lambda store, run_id, created=False, **kwargs: real_run_exec(
            store, run_id, created, dependencies=model.dependencies
        ),
    )
    return cli.main_exec(args)


def worktree_args(repo: Path, store: Path, run_id: str, *extra: str):
    return [
        "task",
        "--cwd",
        str(repo),
        "--store",
        str(store),
        "--id",
        run_id,
        "--worktree",
        "--lsp",
        "off",
        *extra,
    ]


WORKER_SCRIPT = r'''
import sys
from dataclasses import replace
from reuleauxcoder.domain.agent.agent import Agent
from reuleauxcoder.domain.config.models import Config
from reuleauxcoder.domain.llm.models import LLMResponse, ToolCall
from reuleauxcoder.interfaces import exec as cli
from reuleauxcoder.interfaces.entrypoint import exec as entrypoint
from reuleauxcoder.interfaces.entrypoint.dependencies import AppDependencies
from reuleauxcoder.interfaces.entrypoint.exec import run_exec as real_run_exec

run_id, content = sys.argv[1], sys.argv[2]
cli_args = sys.argv[3:]
config = Config(api_key="test", lsp={"enabled": False})

class Model:
    debug_trace = False

    def __init__(self):
        self.calls = 0
        self.dependencies = replace(
            AppDependencies(),
            load_config=lambda _: config,
            create_llm=self.create_llm,
            create_agent=self.create_agent,
        )

    def create_llm(self, cfg):
        self.model = cfg.model
        return self

    def reconfigure(self, **settings):
        pass

    def create_agent(self, llm, tools, cfg, hooks):
        self.agent = Agent(llm, tools, cfg, hook_registry=hooks)
        return self.agent

    def chat(self, **kwargs):
        self.calls += 1
        if self.calls == 1:
            return LLMResponse(
                tool_calls=[
                    ToolCall(
                        "write",
                        "write_file",
                        {"file_path": "shared.txt", "content": content},
                    )
                ]
            )
        if self.calls == 2:
            return LLMResponse(
                tool_calls=[
                    ToolCall("finish", "update_goal", {"status": "complete"})
                ]
            )
        return LLMResponse(content="done")

model = Model()
entrypoint.run_exec = (
    lambda store, rid, created=False, **kw: real_run_exec(
        store, rid, created, dependencies=model.dependencies
    )
)
raise SystemExit(cli.main_exec(cli_args))
'''


def test_concurrent_worktree_runs_in_separate_subprocesses(tmp_path, repo, home):
    store = tmp_path / "store"
    worker = tmp_path / "worker.py"
    worker.write_text(WORKER_SCRIPT)
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    processes = []
    for run_id, content in (("run-a", "alpha\n"), ("run-b", "beta\n")):
        processes.append(
            subprocess.Popen(
                [
                    sys.executable,
                    str(worker),
                    run_id,
                    content,
                    *worktree_args(repo, store, run_id),
                ],
                cwd=str(ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        )
    outputs = [process.communicate(timeout=180) for process in processes]
    assert [process.returncode for process in processes] == [0, 0], outputs
    assert (repo / "shared.txt").read_text() == "base\n"
    assert not (repo / ".rcoder").exists()
    executor = ExecStore(store)
    paths_seen = set()
    for run_id, content in (("run-a", "alpha\n"), ("run-b", "beta\n")):
        result = read_json(executor.paths(run_id).result_file)
        assert result["status"] == "completed", result
        info = result["worktree"]
        paths_seen.add(info["path"])
        assert info["patch_status"] == "verified"
        worktree_file = Path(info["path"]) / "shared.txt"
        assert worktree_file.read_text() == content
        assert Path(info["patch_path"]).is_file()
        assert info["base_sha"] == info["base_sha"].lower()
    assert len(paths_seen) == 2


def test_worktree_skips_master_job_lock_and_leaves_no_master_lock(
    tmp_path, repo, home, monkeypatch
):
    store = tmp_path / "store"
    lock = workspace_unattended_lock_path(repo)
    with lease(lock):
        model = make_model(
            [
                ToolCall(
                    "w",
                    "write_file",
                    {"file_path": "out.txt", "content": "ok\n"},
                )
            ]
        )
        assert run_cli(monkeypatch, model, worktree_args(repo, store, "free")) == 0
    assert {path.name for path in (repo / ".rcoder").iterdir()} == {
        "unattended.lock"
    }
    result = read_json(ExecStore(store).paths("free").result_file)
    assert result["status"] == "completed", result
    assert result["worktree"]["patch_status"] == "verified"
    assert not (repo / "out.txt").exists()


def test_worktree_from_subdirectory_maps_and_writes(
    tmp_path, repo, home, monkeypatch
):
    store = tmp_path / "store"
    model = make_model(
        [
            ToolCall(
                "w",
                "write_file",
                {"file_path": "local.txt", "content": "changed\n"},
            )
        ]
    )
    code = run_cli(
        monkeypatch,
        model,
        [
            "task",
            "--cwd",
            str(repo / "src"),
            "--store",
            str(store),
            "--id",
            "sub",
            "--worktree",
            "--lsp",
            "off",
        ],
    )
    assert code == 0
    result = read_json(ExecStore(store).paths("sub").result_file)
    assert result["status"] == "completed", result
    info = result["worktree"]
    assert info["relative_subdir"] == "src"
    assert "src/local.txt" in info["changed_files"]
    assert (repo / "src" / "local.txt").read_text() == "local\n"
    assert (Path(info["path"]) / "src" / "local.txt").read_text() == "changed\n"


def test_worktree_from_linked_worktree_and_id_worktrees(
    tmp_path, repo, home, monkeypatch
):
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "--detach", str(linked), "HEAD")
    store = tmp_path / "store"
    model = make_model()
    assert (
        run_cli(monkeypatch, model, worktree_args(linked, store, "linked"))
        == 0
    )
    result = read_json(ExecStore(store).paths("linked").result_file)
    assert result["status"] == "completed", result
    assert result["worktree"]["source_repo_root"] == str(linked.resolve())

    model2 = make_model()
    args = ["task", "--cwd", str(repo), "--store", str(store), "--id", "worktrees", "--worktree", "--lsp", "off"]
    assert run_cli(monkeypatch, model2, args) == 0
    assert (store / "worktrees" / "result.json").is_file()
    assert (store / ".worktrees").is_dir()


def test_output_paths_cannot_target_store_locks_or_master_lock(
    tmp_path, repo, home, monkeypatch
):
    store = tmp_path / "store"
    assert (
        cli.main_exec(
            worktree_args(repo, store, "noout", "-o", str(store / "out.json"))
        )
        == 2
    )
    assert not (store / "noout").exists()

    lock_file = repo / ".rcoder" / "unattended.lock"
    lock_file.parent.mkdir(parents=True)
    lock_file.write_text("sentinel")
    assert (
        cli.main_exec(
            worktree_args(repo, store, "nlock", "-o", str(lock_file))
        )
        == 2
    )
    assert lock_file.read_text() == "sentinel"
    assert not (store / "nlock").exists()

    lock_dir = home / ".rcoder" / ".worktree-locks"
    lock_dir.mkdir(parents=True)
    assert (
        cli.main_exec(
            worktree_args(repo, store, "nwlock", "-o", str(lock_dir / "out"))
        )
        == 2
    )

    non_worktree = [
        "task",
        "--cwd",
        str(repo),
        "--store",
        str(store),
        "--id",
        "plain",
        "-o",
        str(store / "out.json"),
    ]
    assert cli.main_exec(non_worktree) == 2
    assert not (store / "plain").exists()


def test_subdir_symlink_escape_is_blocked(tmp_path, repo, home, monkeypatch):
    (repo / "src" / "local.txt").unlink()
    (repo / "src").rmdir()
    (repo / "src").symlink_to(repo, target_is_directory=True)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "symlink src")
    base_a = git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "src").unlink()
    (repo / "src").mkdir()
    (repo / "src" / "local.txt").write_text("real\n")

    store = tmp_path / "store"
    model = Model(
        lambda _: pytest.fail("unexpected chat"),
        config=Config(api_key="test", lsp={"enabled": False}),
    )
    code = run_cli(
        monkeypatch,
        model,
        [
            "task",
            "--cwd",
            str(repo / "src"),
            "--store",
            str(store),
            "--id",
            "escape",
            "--worktree",
            "--worktree-base",
            base_a,
            "--lsp",
            "off",
        ],
    )
    assert code == 1
    result = read_json(ExecStore(store).paths("escape").result_file)
    assert result["status"] == "failed"
    assert "symlink" in result["error"]["message"]


def test_cleanup_identity_binding_and_force_never_bypasses(
    tmp_path, repo, home, monkeypatch
):
    store_root = tmp_path / "store"
    model = make_model()
    assert run_cli(monkeypatch, model, worktree_args(repo, store_root, "iden")) == 0
    store = ExecStore(store_root)
    paths = store.paths("iden")
    original = read_json(paths.worktree_file)
    worktree_path = Path(original["path"])
    assert worktree_path.is_dir()

    def cleanup(*extra):
        return cli.main_exec(
            ["cleanup", "iden", "--store", str(store_root), *extra]
        )

    tampered = dict(original, base_sha="0" * 40)
    paths.worktree_file.write_text(json.dumps(tampered))
    assert cleanup("--remove-worktree", "--force") == 2
    assert worktree_path.is_dir()

    paths.worktree_file.write_text(
        json.dumps(dict(original, path=str(tmp_path / "elsewhere")))
    )
    assert cleanup("--remove-worktree", "--force") == 2
    assert worktree_path.is_dir()

    paths.worktree_file.write_text(json.dumps(original))
    back_pointer = Path(original["worktree_gitdir"]) / "gitdir"
    saved_back = back_pointer.read_text()
    back_pointer.write_text(str(tmp_path / "foreign" / ".git") + "\n")
    assert cleanup("--remove-worktree", "--force") == 2
    assert worktree_path.is_dir()
    back_pointer.write_text(saved_back)

    paths.worktree_file.write_text(json.dumps(original))
    assert cleanup("--remove-worktree", "--force") == 0
    assert not worktree_path.exists()
    assert cleanup("--remove-worktree", "--force") == 0
    assert (
        WorktreeRecord.from_dict(read_json(paths.worktree_file)).state
        == "removed"
    )


def test_cleanup_active_lock_dirty_commit_and_patch_guard(
    tmp_path, repo, home, monkeypatch
):
    store_root = tmp_path / "store"
    model = make_model(
        [
            ToolCall(
                "w",
                "write_file",
                {"file_path": "changed.txt", "content": "data\n"},
            )
        ]
    )
    assert run_cli(monkeypatch, model, worktree_args(repo, store_root, "dirty")) == 0
    store = ExecStore(store_root)
    paths = store.paths("dirty")
    result = read_json(paths.result_file)
    worktree_path = Path(result["worktree"]["path"])
    assert paths.patch_file.is_file()

    def cleanup(*extra):
        return cli.main_exec(
            ["cleanup", "dirty", "--store", str(store_root), *extra]
        )

    with lease(paths.run_lock):
        assert cleanup("--remove-worktree", "--force") == 2
        assert worktree_path.is_dir()

    assert cleanup("--remove-worktree") == 2
    assert worktree_path.is_dir()
    assert cleanup("--remove-worktree", "--force") == 0
    assert not worktree_path.exists()

    assert cleanup("--remove-state") == 2
    assert paths.run_dir.exists()
    assert cleanup("--remove-state", "--force") == 0
    assert not paths.run_dir.exists()
    assert paths.locks_dir.is_dir()
    assert paths.run_lock.exists()

    # New commit protection and removing-crash retry.
    model2 = make_model()
    assert run_cli(monkeypatch, model2, worktree_args(repo, store_root, "commit")) == 0
    paths2 = store.paths("commit")
    record2 = read_json(paths2.worktree_file)
    worktree2 = Path(record2["path"])
    git(worktree2, "commit", "--allow-empty", "-m", "extra")
    assert (
        cli.main_exec(
            ["cleanup", "commit", "--store", str(store_root), "--remove-worktree"]
        )
        == 2
    )
    assert worktree2.is_dir()

    git(repo, "worktree", "remove", "--force", str(worktree2))
    record2["state"] = "removing"
    paths2.worktree_file.write_text(json.dumps(record2))
    assert (
        cli.main_exec(
            ["cleanup", "commit", "--store", str(store_root), "--remove-worktree"]
        )
        == 0
    )
    assert (
        WorktreeRecord.from_dict(read_json(paths2.worktree_file)).state
        == "removed"
    )
    assert (
        cli.main_exec(
            ["cleanup", "commit", "--store", str(store_root), "--remove-worktree"]
        )
        == 0
    )


def test_default_loader_uses_user_workspace_and_explicit_config(
    tmp_path, repo, home, monkeypatch
):
    home_config = home / ".rcoder" / "config.yaml"
    home_config.parent.mkdir(parents=True)
    home_config.write_text(
        "app:\n  api_key: user-key\n  model: user-model\n  max_context_tokens: 1111\n"
    )
    monkeypatch.setattr(ConfigLoader, "GLOBAL_CONFIG_PATH", home_config)
    workspace_config = repo / ".rcoder" / "config.yaml"
    workspace_config.parent.mkdir(parents=True)
    workspace_config.write_text(
        "app:\n  api_key: workspace-key\n  max_context_tokens: 2222\n"
    )
    explicit = tmp_path / "explicit.yaml"
    explicit.write_text("app:\n  api_key: explicit-key\n")

    model = make_model()
    deps = replace(model.dependencies, load_config=_default_load_config)
    monkeypatch.setattr(
        entrypoint,
        "run_exec",
        lambda store, run_id, created=False, **kwargs: real_run_exec(
            store, run_id, created, dependencies=deps
        ),
    )
    code = cli.main_exec(
        worktree_args(repo, tmp_path / "store", "layers", "--config", str(explicit))
    )
    assert code == 0
    config = model.agent.config
    assert config.api_key == "explicit-key"
    assert config.model == "user-model"
    assert config.max_context_tokens == 2222


def test_clean_env_reaches_shell_checks_and_git_observation(
    tmp_path, repo, home, monkeypatch
):
    fake_venv = repo / ".venv"
    conda = tmp_path / "conda"
    for directory in (fake_venv / "bin", conda / "bin", conda / "Scripts", conda / "Library" / "bin"):
        directory.mkdir(parents=True)
    monkeypatch.setenv("VIRTUAL_ENV", str(fake_venv))
    monkeypatch.setenv("CONDA_PREFIX", str(conda))
    monkeypatch.setenv("PYTHONPATH", "polluted-pythonpath")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "no-git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "no-worktree"))
    monkeypatch.setenv(
        "PATH",
        os.pathsep.join(
            [
                str(fake_venv / "bin"),
                f'"{conda / "bin"}"',
                os.environ.get("PATH", ""),
            ]
        ),
    )
    dump = (
        "import json,os,pathlib;"
        "pathlib.Path('envdump.json').write_text(json.dumps({k:os.environ.get(k) "
        "for k in ['VIRTUAL_ENV','PYTHONPATH','GIT_DIR','PYTEST_ADDOPTS','PATH']}))"
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(dump)}"
    check_code = (
        "import os;"
        "assert 'VIRTUAL_ENV' not in os.environ;"
        "assert 'PYTHONPATH' not in os.environ;"
        "assert 'GIT_DIR' not in os.environ;"
        "assert 'cache_dir=' in os.environ.get('PYTEST_ADDOPTS','')"
    )
    model = make_model(
        [ToolCall("shell", "shell", {"command": command})]
    )
    store_root = tmp_path / "store"
    code = run_cli(
        monkeypatch,
        model,
        worktree_args(
            repo,
            store_root,
            "envrun",
            "--artifact",
            "envdump.json",
            "--check-argv",
            json.dumps([sys.executable, "-c", check_code]),
        ),
    )
    assert code == 0, read_json(ExecStore(store_root).paths("envrun").result_file)
    result = read_json(ExecStore(store_root).paths("envrun").result_file)
    assert result["verification"]["passed"], result["verification"]
    dump_data = read_json(Path(result["worktree"]["path"]) / "envdump.json")
    assert dump_data["VIRTUAL_ENV"] is None
    assert dump_data["PYTHONPATH"] is None
    assert dump_data["GIT_DIR"] is None
    env_root = store_root / "envrun" / "env"
    assert f"cache_dir={env_root / 'pytest-cache'}" in dump_data["PYTEST_ADDOPTS"]
    assert str(fake_venv) not in dump_data["PATH"]
    assert str(conda) not in dump_data["PATH"]


def test_lsp_launcher_lookup_uses_supplied_env_path(tmp_path):
    tools = tmp_path / "tools"
    tools.mkdir()
    node = tools / ("node.cmd" if os.name == "nt" else "node")
    node.write_text("@echo off\n" if os.name == "nt" else "#!/bin/sh\nexit 0\n")
    node.chmod(0o755)
    project = tmp_path / "project"
    package = project / "node_modules" / "typescript"
    package.mkdir(parents=True)
    (package / "package.json").write_text('{"version": "7.0.0"}')
    launch = resolve_server_launch(
        LanguageId.TYPESCRIPT,
        project,
        typescript_mode="native",
        env={"PATH": str(tools)},
    )
    assert Path(launch.command).resolve() == node.resolve()

    fake = tools / ("fake-lsp.cmd" if os.name == "nt" else "fake-lsp")
    fake.write_text("@echo off\n" if os.name == "nt" else "#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    config = LspConfig.from_config(Config(api_key="test"))
    manager = LspManager(
        config, workspace_cwd=tmp_path, env={"PATH": str(tools)}
    )
    assert Path(manager._command_lookup(fake.name)).resolve() == fake.resolve()


def test_patch_export_exception_downgrades_completed_status(
    tmp_path, repo, home, monkeypatch
):
    store_root = tmp_path / "store"

    def fail_export(record, *, patch_path):
        raise RuntimeError("boom export")

    monkeypatch.setattr(entrypoint, "export_worktree_patch", fail_export)
    model = make_model()
    assert run_cli(monkeypatch, model, worktree_args(repo, store_root, "exportfail")) == 1
    result = read_json(ExecStore(store_root).paths("exportfail").result_file)
    assert result["status"] == "failed" and result["exit_code"] == 1
    assert "boom export" in result["error"]["message"]
    info = result["worktree"]
    assert info["patch_status"] == "check_failed"
    assert "boom export" in info["patch_error"]
    persisted = read_json(
        ExecStore(store_root).paths("exportfail").worktree_file
    )
    assert persisted["patch_status"] == "check_failed"


def test_patch_export_check_failed_downgrades_completed_status(
    tmp_path, repo, home, monkeypatch
):
    store_root = tmp_path / "store"
    real_export = entrypoint.export_worktree_patch

    def failed_export(record, *, patch_path):
        result = real_export(record, patch_path=patch_path)
        result["patch_status"] = "check_failed"
        result["patch_error"] = "tree mismatch"
        return result

    monkeypatch.setattr(entrypoint, "export_worktree_patch", failed_export)
    model = make_model(
        [
            ToolCall(
                "w",
                "write_file",
                {"file_path": "changed.txt", "content": "data\n"},
            )
        ]
    )
    assert run_cli(monkeypatch, model, worktree_args(repo, store_root, "checkfail")) == 1
    result = read_json(ExecStore(store_root).paths("checkfail").result_file)
    assert result["status"] == "failed" and result["exit_code"] == 1
    assert "tree mismatch" in result["error"]["message"]
    assert result["worktree"]["patch_status"] == "check_failed"
    assert result["worktree"]["patch_error"] == "tree mismatch"


def test_worktree_topology_for_home_hidden(tmp_path, repo, home):
    # The management lock stays under the user home, never in the repository.
    topology = resolve_repo_topology(repo)
    assert not (repo / ".rcoder").exists()
    assert topology.source_cwd == repo.resolve()
    assert topology.main_worktree_root == repo.resolve()
    assert workspace_unattended_lock_path(repo).parent == repo / ".rcoder"
