"""Bounded workspace runs through the real agent, tools, local RPC and leases."""

import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from reuleauxcoder.domain.agent.agent import Agent
from reuleauxcoder.domain.approval_engine import (
    ApprovalPolicyEngine,
    ApprovalPolicyMatch,
)
from reuleauxcoder.domain.config.models import ApprovalRuleConfig, Config
from reuleauxcoder.domain.exec import (
    ExecSpec,
    READ_ONLY_POLICY,
    WORKSPACE_AUTO_POLICY,
    get_execution_policy,
)
from reuleauxcoder.domain.hooks.types import BeforeToolExecuteContext, HookPoint
from reuleauxcoder.domain.jobs import JobCheck, JobSpec
from reuleauxcoder.domain.llm.models import LLMResponse, ToolCall
from reuleauxcoder.domain.llm.usage import usage_recorder
from reuleauxcoder.domain.process import ProcessShutdownReport
from reuleauxcoder.domain.process_manager import ProcessManager
from reuleauxcoder.extensions.hooks.builtin.exec_policy import ExecPolicyGuardHook
from reuleauxcoder.extensions.lsp.manager import LspManager
from reuleauxcoder.infrastructure.persistence.job_store import (
    JobStore,
    LeaseBusy,
    lease,
    read_json,
)
from reuleauxcoder.infrastructure.persistence.run_paths import (
    ExecStore,
    workspace_unattended_lock_path,
)
from reuleauxcoder.infrastructure.platform import ShellType, get_platform_info
from reuleauxcoder.interfaces import exec as cli
from reuleauxcoder.interfaces.entrypoint import exec as entrypoint
from reuleauxcoder.interfaces.entrypoint.exec import run_exec
from reuleauxcoder.interfaces.entrypoint.job import run_job
from tests.interfaces.entrypoint.test_exec import Model, make_run


@pytest.fixture
def workspace(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    return path


def write_run(workspace, **options):
    return make_run(
        workspace, policy="workspace-auto", max_no_progress_turns=2, **options
    )


def script(*steps, config=None):
    responses = iter(
        [
            *(LLMResponse(tool_calls=list(calls)) for calls in steps),
            LLMResponse(
                tool_calls=[ToolCall("finish", "update_goal", {"status": "complete"})]
            ),
            LLMResponse(content="done"),
        ]
    )
    return Model(lambda _: next(responses), config=config)


def test_spec_defaults_and_v1_compatibility(workspace):
    legacy = ExecSpec.from_dict(
        {"version": 1, "prompt": "task", "workspace": str(workspace)}
    )
    assert legacy.policy == "read-only" and legacy.protect == ()
    assert get_execution_policy("read-only", lsp_enabled=True) == READ_ONLY_POLICY
    spec = replace(
        legacy, policy="workspace-auto", prompt=" task ", protect=(r".\src\**\*.py",)
    )
    assert spec.objective == "task" and spec.protect == ("src/**/*.py",)
    assert ExecSpec.from_dict(spec.to_dict()) == spec
    for values in (
        {"objective": "x" * 4001},
        {"objective": "", "prompt": "x" * 4001},
        {"review_mode": "uncommitted"},
        {"token_budget": True},
        {"max_no_progress_turns": 1.5},
        {"lsp": "invalid"},
    ):
        with pytest.raises(ValueError):
            replace(spec, **values)
    for pattern in ("", "/etc/*", "../x", "x/../y", r"C:\abc", r"..\abc"):
        with pytest.raises(ValueError):
            replace(spec, protect=(pattern,))


@pytest.mark.parametrize(
    "flags",
    [
        ["--ephemeral"],
        ["--token-budget", "0"],
        ["--max-no-progress-turns", "-1"],
        ["--check-argv", "[]"],
        ["--check-argv", '["ok",1]'],
        ["--check-argv", "bad"],
        ["--protect", "../secret"],
        ["--objective", "x" * 4001],
    ],
)
def test_write_cli_invalid_options_leave_no_state(workspace, flags):
    store = workspace.parent / "store"
    assert (
        cli.main_exec(["task", "--cwd", str(workspace), "--store", str(store), *flags])
        == 2
    )
    assert not store.exists() and not list(workspace.iterdir())


def test_cli_defaults_goal_and_handoff(workspace, monkeypatch):
    store = ExecStore(workspace.parent / "store")
    output = workspace.parent / "result"
    model = script(
        [ToolCall("write", "write_file", {"file_path": "result", "content": "ok"})],
        config=Config(api_key="test", lsp={"enabled": False}),
    )
    monkeypatch.setattr(
        entrypoint,
        "run_exec",
        lambda *args: run_exec(*args, dependencies=model.dependencies),
    )
    assert (
        cli.main_exec(
            [
                " task ",
                "--cwd",
                str(workspace),
                "--store",
                str(store.root),
                "--id",
                "test",
                "--artifact",
                "result",
                "--protect",
                "*.json",
                "--protect",
                "*.py",
                "--no-commit",
                "--check-argv",
                json.dumps([sys.executable, "-c", "print(123)"]),
                "-o",
                str(output),
            ]
        )
        == 0
    )
    spec = store.spec("test")
    assert (
        spec.policy,
        spec.lsp,
        spec.token_budget,
        spec.max_seconds,
        spec.max_no_progress_turns,
    ) == (
        "workspace-auto",
        "auto",
        200000,
        900.0,
        3,
    )
    assert spec.no_commit and spec.protect == ("*.json", "*.py")
    assert {t.name for t in model.agent.tools} == WORKSPACE_AUTO_POLICY.allowed_tools
    assert len(WORKSPACE_AUTO_POLICY.allowed_tools) == 18
    result = read_json(output)
    paths = store.paths("test")
    assert (
        result
        == read_json(paths.result_file)
        == read_json(paths.attempt_file(result["attempt_id"]))
    )
    assert result["goal"]["objective"] == "task"
    assert result["goal"]["token_budget"] == 200000
    assert result["goal"]["status"] == "complete"
    assert result["cleanup"]["passed"]
    verification = result["verification"]
    assert verification["passed"] and not verification["protected_files"]
    assert verification["artifacts"][0]["size"] == 2
    assert len(verification["artifacts"][0]["sha256"]) == 64
    assert Path(verification["checks"][0]["log"]).read_text().strip() == "123"


def test_write_guard_denies_before_approval_and_allows_recovery(workspace, monkeypatch):
    outside = workspace.parent / "external"
    outside.write_text("outside")
    (workspace / "private.txt").write_text("protected")
    store, run_id = write_run(workspace, protect=("**/private.txt",), no_commit=True)
    config = Config(api_key="test")
    config.approval.reviewer = "auto_review"
    initialize = entrypoint.AppRunner.initialize

    def with_grants(runner):
        ctx = initialize(runner)
        ctx.agent.session_approval_rules = [
            ApprovalRuleConfig(tool_name="spawn_agent", action="allow")
        ]
        return ctx

    monkeypatch.setattr(entrypoint.AppRunner, "initialize", with_grants)
    model = script(
        [
            ToolCall("read", "read_file", {"file_path": str(outside)}),
            ToolCall(
                "outside", "write_file", {"file_path": "../external", "content": "bad"}
            ),
            ToolCall(
                "edit-out",
                "edit_file",
                {
                    "file_path": str(outside),
                    "old_string": "outside",
                    "new_string": "bad",
                },
            ),
            ToolCall(
                "forbidden",
                "write_file",
                {"file_path": "private.txt", "content": "bad"},
            ),
            ToolCall(
                "bad-patch",
                "apply_patch",
                {
                    "patch": "*** Begin Patch\n*** Add File: a\n+x\n*** Add File: ../b\n+y\n*** End Patch"
                },
            ),
            ToolCall("cwd", "shell", {"command": "echo bad", "cwd": ".."}),
            ToolCall(
                "tty",
                "shell_session",
                {"action": "write", "session_id": "none", "chars": "git push\n"},
            ),
        ],
        [ToolCall("write", "write_file", {"file_path": "file", "content": "one"})],
        [
            ToolCall(
                "edit",
                "edit_file",
                {"file_path": "file", "old_string": "one", "new_string": "two"},
            )
        ],
        [
            ToolCall(
                "patch",
                "apply_patch",
                {
                    "patch": "*** Begin Patch\n*** Update File: file\n@@\n-two\n+three\n*** End Patch"
                },
            ),
            ToolCall("shell", "shell", {"command": "echo allowed"}),
        ],
        config=config,
    )
    code, result = run_exec(store, run_id, dependencies=model.dependencies)
    assert code == 0, result
    assert outside.read_text() == "outside" and not (workspace / "a").exists()
    assert (workspace / "file").read_text().strip() == "three"
    agent = model.agent
    assert agent.config.approval.reviewer == "user" and not agent.session_approval_rules
    outputs = {
        m["tool_call_id"]: m["content"] for m in agent.messages if m["role"] == "tool"
    }
    assert "outside" in outputs["read"] and "allowed" in outputs["shell"]
    denied = {
        e.payload["tool_call_id"]
        for e in agent.history_ledger.events
        if e.kind == "tool_call_finished" and e.payload["status"] == "denied"
    }
    assert denied == {"outside", "edit-out", "forbidden", "bad-patch", "cwd", "tty"}
    assert not any(e["kind"] == "interaction_denied" for e in store.read_logs(run_id))


def test_guard_checks_all_targets_and_shell_input(workspace):
    guard = ExecPolicyGuardHook(
        WORKSPACE_AUTO_POLICY,
        workspace_root=workspace,
        protect_globs=("secret",),
        no_commit=True,
    )
    for name, args in [
        ("apply_patch", {"patch": "unparseable"}),
        (
            "apply_patch",
            {
                "patch": "*** Begin Patch\n*** Add File: a\n+x\n*** Delete File: secret\n*** End Patch"
            },
        ),
        ("edit_file", {"file_path": "secret"}),
        ("shell", {"command": "git -C . push origin HEAD"}),
        ("shell", {"command": "git -c user.name=name commit -m x"}),
        ("shell_session", {"action": "write", "chars": "git push\n"}),
        ("create_goal", {}),
        ("spawn_agent", {}),
        ("write_note", {}),
        ("web_search", {}),
    ]:
        decision = guard.run(
            BeforeToolExecuteContext(
                HookPoint.BEFORE_TOOL_EXECUTE, tool_call=ToolCall("call", name, args)
            )
        )
        assert (
            not decision.allowed and decision.reason and not decision.requires_approval
        )


@pytest.mark.parametrize("reason", ["missing", "mode", "approval"])
def test_goal_tools_must_be_reachable_before_chat(workspace, monkeypatch, reason):
    store, run_id = write_run(workspace)
    model = Model(lambda _: pytest.fail("unexpected chat"))
    deps = model.dependencies
    if reason == "missing":
        load = deps.load_tools
        deps = replace(
            deps,
            load_tools=lambda backend: [
                t for t in load(backend) if t.name != "get_goal"
            ],
        )
    elif reason == "mode":
        monkeypatch.setattr(
            Agent, "is_tool_allowed_in_mode", lambda _, name: name != "get_goal"
        )
    else:
        monkeypatch.setattr(
            ApprovalPolicyEngine, "evaluate", lambda *_: ApprovalPolicyMatch("deny")
        )
    code, result = run_exec(store, run_id, dependencies=deps)
    assert code == 1 and "get_goal" in result["error"]["message"]
    assert result["goal"] is None


@pytest.mark.parametrize(
    "turns",
    [
        ["text", "text"],
        ["denied", "denied"],
        ["missing", "missing"],
        ["goal", "goal"],
        ["read", "read", "read"],
        ["plan", "plan", "plan"],
        ["text", "read", "text", "new", "text", "write", "text", "read"],
    ],
)
def test_no_progress_stops_at_exact_goal_boundary(workspace, turns):
    store, run_id = write_run(workspace)
    (workspace / "first").write_text("a")
    (workspace / "second").write_text("b")
    calls = {
        "denied": ("write_file", {"file_path": "../outside", "content": "bad"}),
        "missing": ("read_file", {"file_path": "missing"}),
        "goal": ("get_goal", {}),
        "read": ("read_file", {"file_path": "first", "limit": 1}),
        "new": ("read_file", {"file_path": "second"}),
        "plan": ("update_plan", {"plan": [{"step": "check", "status": "pending"}]}),
        "write": ("write_file", {"file_path": "third", "content": "c"}),
    }
    seen = []

    def work(agent):
        if agent.state.current_round == 0:
            seen.append(agent.goal_controller.state.id)
            turn = turns[len(seen) - 1]
            if turn != "text":
                name, args = calls[turn]
                if len(seen) % 2 == 0:
                    args = dict(reversed(args.items()))
                return LLMResponse(tool_calls=[ToolCall(str(len(seen)), name, args)])
        return LLMResponse(content="continuing")

    model = Model(work)
    code, result = run_exec(store, run_id, dependencies=model.dependencies)
    assert code == 3 and result["goal"]["status"] == "blocked", result
    assert result["error"] is None and result["verification"] is None
    assert seen == [result["goal"]["id"]] * len(turns)
    assert "no progress" in store.paths(run_id).events_file.read_text()
    sources = [
        event.payload.get("source")
        for event in model.agent.history_ledger.events
        if event.kind == "message_committed"
    ]
    assert sources.count("user_input") == 1
    assert sources.count("goal_continuation") == len(turns) - 1


def test_token_budget_counts_uncached_usage(workspace):
    store, run_id = write_run(workspace, token_budget=10)

    def work(agent):
        usage_recorder.get()()(
            {
                "input_tokens": 12,
                "cached_input_tokens": 5,
                "output_tokens": 3,
                "estimated": True,
            }
        )
        return LLMResponse(content="working")

    code, result = run_exec(store, run_id, dependencies=Model(work).dependencies)
    assert code == 5 and result["status"] == "budget_limited"
    assert (
        result["goal"]["tokens_used"] == 10
        and result["goal"]["estimated_requests"] == 1
    )
    assert result["verification"] is None


@pytest.mark.parametrize(
    "status,expected", [("paused", 4), ("usage_limited", 6), ("complete", 1)]
)
def test_non_success_or_mismatched_objective_skips_verification(
    workspace, status, expected
):
    store, run_id = write_run(workspace)

    def work(agent):
        if status == "complete":
            agent.goal_controller.update(objective="different")
        agent.goal_controller.update(status=status)
        return LLMResponse(content="done")

    code, result = run_exec(store, run_id, dependencies=Model(work).dependencies)
    assert code == expected, result
    assert result["goal"]["status"] == status
    assert result["verification"] is None


@pytest.mark.parametrize("reason", ["unknown", "reap_timeouts", "lsp"])
def test_incomplete_cleanup_prevents_checks_and_success(workspace, monkeypatch, reason):
    store, run_id = write_run(
        workspace, lsp="on", checks=(JobCheck([sys.executable, "-V"]),)
    )
    if reason == "lsp":
        monkeypatch.setattr(LspManager, "shutdown_all", lambda _: False)
    else:
        monkeypatch.setattr(
            ProcessManager, "shutdown", lambda _: ProcessShutdownReport(**{reason: 1})
        )
    model = script()
    code, result = run_exec(store, run_id, dependencies=model.dependencies)
    assert code == 1 and result["status"] == "failed", result
    assert result["goal"]["status"] == "complete" and result["verification"] is None
    assert not list(store.paths(run_id).attempts_dir.glob("*.log"))
    assert not result["cleanup"]["passed"]
    cause = "LspShutdownIncomplete" if reason == "lsp" else "ProcessShutdownIncomplete"
    assert result["cleanup"]["failures"][0][1] == cause
    assert result == read_json(store.paths(run_id).result_file)
    assert len(model.agent.tools) == 22
    assert {t.name for t in model.agent.tools} == get_execution_policy(
        "workspace-auto", lsp_enabled=True
    ).allowed_tools


def test_repeated_cleanup_preserves_first_process_report(monkeypatch):
    runner = entrypoint.AppRunner(entrypoint.AppOptions())
    runner._process_manager = ProcessManager()
    report = ProcessShutdownReport(unknown=1)
    monkeypatch.setattr(ProcessManager, "shutdown", lambda _: report)
    runner.cleanup()
    runner.cleanup()
    assert runner._last_process_shutdown_report is report


def test_git_lease_shared_by_job_and_exec_and_race_rolls_back_only_new_run(
    workspace, monkeypatch, capsys
):
    subprocess.run(["git", "init", "--quiet"], cwd=workspace, check=True)
    sub = workspace / "src"
    sub.mkdir()
    jobs = JobStore(workspace.parent / "jobs")
    job_id, _ = jobs.create(JobSpec(str(sub), "task"))
    store = ExecStore(workspace.parent / "runs")
    lock = workspace_unattended_lock_path(workspace)
    assert (
        lock
        == workspace_unattended_lock_path(sub)
        == workspace / ".rcoder/unattended.lock"
    )
    args = ["task", "--store", str(store.root), "--cwd", str(workspace), "--id", "run"]

    def competing_job(agent):
        assert cli.main_exec(args) == 2
        assert not store.root.exists()
        agent.goal_controller.update(status="complete")
        return LLMResponse(content="done")

    assert run_job(jobs, job_id, dependencies=Model(competing_job).dependencies) == 0
    with lease(lock):
        with pytest.raises(LeaseBusy):
            run_job(jobs, job_id)
        assert cli.main_exec(args) == 2
        assert not store.root.exists() and "workspace" in capsys.readouterr().err
        monkeypatch.setattr(cli, "is_locked", lambda _: False)
        assert cli.main_exec(args) == 2
        assert not store.paths("run").run_dir.exists()
        store.create(ExecSpec("task", str(sub), policy="workspace-auto"), "existing")
        with pytest.raises(LeaseBusy):
            run_exec(store, "existing")
        assert store.status("existing")["status"] == "queued"
    assert not (sub / ".rcoder/unattended.lock").exists()


def test_check_timeout_and_external_artifact_fail_verification(workspace):
    external = workspace.parent / "outside"
    external.write_text("secret")
    store, run_id = write_run(
        workspace,
        artifacts=("../outside",),
        checks=(
            JobCheck(
                [sys.executable, "-c", "import time; time.sleep(10)"], timeout_seconds=1
            ),
        ),
    )
    code, result = run_exec(store, run_id, dependencies=script().dependencies)
    assert code == 8, result
    verification = result["verification"]
    assert verification["checks"][0]["timed_out"]
    assert "error" in verification["artifacts"][0]


@pytest.mark.parametrize("failure", ["check", "artifact", "protected"])
def test_verification_failures(workspace, failure):
    for name in ("change.txt", "delete.txt"):
        (workspace / name).write_text("original")
    checks = (
        JobCheck([sys.executable, "-c", "raise SystemExit(4)"]),
        JobCheck([sys.executable, "-V"]),
    )
    store, run_id = write_run(
        workspace,
        protect=("**/*.txt",),
        artifacts=("missing",) if failure == "artifact" else (),
        checks=checks if failure == "check" else (),
    )
    model = script()
    if failure == "protected":
        remove_cmd = (
            "del delete.txt"
            if get_platform_info().get_preferred_shell() is ShellType.CMD
            else "rm delete.txt"
        )
        commands = [
            "echo changed > change.txt",
            "echo created > create.txt",
            remove_cmd,
        ]
        model = script(
            [
                ToolCall(str(i), "shell", {"command": cmd})
                for i, cmd in enumerate(commands)
            ]
        )
    code, result = run_exec(store, run_id, dependencies=model.dependencies)
    assert code == 8 and result["status"] == "verification_failed", result
    verification = result["verification"]
    assert not verification["passed"]
    if failure == "check":
        assert [c["exit_code"] for c in verification["checks"]] == [4, 0]
    elif failure == "artifact":
        assert verification["artifacts"][0]["error"]
    else:
        assert {item["path"] for item in verification["protected_files"]} == {
            "change.txt",
            "create.txt",
            "delete.txt",
        }


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell and process group")
def test_background_shell_and_normal_check_orphan_stopped_before_artifacts(workspace):
    late_write = "import time; time.sleep(.8); open('orphan', 'w').close()"
    spawn = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {late_write!r}])"
    store, run_id = write_run(
        workspace,
        artifacts=("late", "orphan"),
        checks=(
            JobCheck([sys.executable, "-c", spawn]),
            JobCheck([sys.executable, "-c", "import time; time.sleep(1)"]),
        ),
    )
    model = script(
        [
            ToolCall(
                "background",
                "shell",
                {"command": "sleep 1; echo bad > late", "yield_ms": 250},
            )
        ]
    )
    code, result = run_exec(store, run_id, dependencies=model.dependencies)
    assert code == 8, result
    assert result["cleanup"]["processes"]["interrupted"] > 0
    assert all(c["exit_code"] == 0 for c in result["verification"]["checks"])
    assert all("error" in a for a in result["verification"]["artifacts"])
