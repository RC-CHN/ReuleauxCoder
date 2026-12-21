"""Read-only runs use the real loop, tools, RPC, session and shutdown paths."""

import io
import json
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from reuleauxcoder.app.interaction_contracts import (
    ChooseOneRequest,
    ConfirmRequest,
    InputTextRequest,
    ReviewRequest,
)
from reuleauxcoder.domain.agent.agent import Agent
from reuleauxcoder.domain.config.models import (
    Config,
    MCPServerConfig,
    ModelProfileConfig,
)
from reuleauxcoder.domain.exec import ExecSpec, READ_ONLY_POLICY, valid_exec_id
from reuleauxcoder.domain.hooks.types import BeforeToolExecuteContext, HookPoint
from reuleauxcoder.domain.jobs import JobCheck
from reuleauxcoder.domain.llm.errors import LLMRequestCancelled
from reuleauxcoder.domain.llm.models import LLMResponse, ToolCall
from reuleauxcoder.infrastructure.persistence.job_store import (
    atomic_json,
    lease,
    read_json,
)
from reuleauxcoder.infrastructure.persistence.run_paths import ExecJournal, ExecStore
from reuleauxcoder.interfaces import launcher
from reuleauxcoder.interfaces.entrypoint import exec as entrypoint
from reuleauxcoder.interfaces.entrypoint.dependencies import AppDependencies
from reuleauxcoder.interfaces.entrypoint.exec import run_exec
from reuleauxcoder.interfaces.exec import main_exec
from reuleauxcoder.interfaces.exec_interactor import ExecInteractor
from reuleauxcoder.services.config.loader import ConfigLoader
from reuleauxcoder.services.llm.client import LLM


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    return root


def make_run(workspace, **kwargs):
    store = ExecStore(workspace.parent / "runs")
    run_id, _ = store.create(
        ExecSpec("/goal ordinary text", str(workspace), **kwargs), "Test"
    )
    return store, run_id


class Model:
    debug_trace = False

    def __init__(self, handler, config=None, **agent_options):
        self.handler = handler
        self.config = config or Config(api_key="test")
        self.options = agent_options
        self.dependencies = replace(
            AppDependencies(),
            load_config=lambda _: self.config,
            create_llm=self.create_llm,
            create_agent=self.create_agent,
        )

    def create_llm(self, config):
        self.model = config.model
        return self

    def create_agent(self, llm, tools, config, hooks):
        self.agent = Agent(llm, tools, config, hook_registry=hooks, **self.options)
        return self.agent

    def reconfigure(self, **settings):
        self.__dict__.update(settings)

    def chat(self, **kwargs):
        return self.handler(self.agent)


def test_read_only_turn_has_two_guards_private_session_and_real_usage(workspace):
    external = workspace.parent / "outside.txt"
    external.write_text("external contents")
    source = workspace / "src.py"
    source.write_text("unchanged")
    before = source.stat().st_mtime_ns
    store, run_id = make_run(workspace, model="alternate", effort="high")
    paths = store.paths(run_id)
    config = Config(api_key="old", mcp_servers=[MCPServerConfig("unsafe", "unused")])
    config.approval.reviewer = "auto_review"
    config.model_profiles["alternate"] = ModelProfileConfig(
        "alternate",
        "actual-model",
        "new-key",
        base_url="https://example.invalid",
        request_mode="responses",
        max_context_tokens=64000,
        support_modal=("text", "image"),
        reasoning_effort="low",
    )
    allowed = {
        "read_file",
        "view_image",
        "glob",
        "grep",
        "list_file",
        "history_search",
        "history_read",
        "artifact_read",
        "context_inspect",
        "report_progress",
        "update_plan",
    }

    def work(agent):
        if agent.state.current_round == 0:
            return LLMResponse(
                tool_calls=[
                    ToolCall("file", "read_file", {"file_path": str(external)}),
                    ToolCall("image", "view_image", {"path": str(external)}),
                ],
                prompt_tokens=11,
                cached_input_tokens=3,
                completion_tokens=2,
            )
        return LLMResponse(
            content="blocked",
            prompt_tokens=16,
            cached_input_tokens=5,
            completion_tokens=3,
        )

    model = Model(work, config)
    code, handoff = run_exec(store, run_id, dependencies=model.dependencies)
    assert code == 0, handoff
    assert handoff["status"] == handoff["turn_outcome"] == "completed"
    assert handoff["response"] == "blocked"
    assert handoff["usage"] == {
        "input_tokens": 27,
        "cached_input_tokens": 8,
        "output_tokens": 5,
    }
    agent = model.agent
    assert config.mcp_servers and config.approval.reviewer == "auto_review"
    config = agent.config
    assert agent.goal_controller.state is None
    assert agent.session_approval_rules == []
    assert agent.active_main_model_profile == "alternate"
    assert model.model == "actual-model" and model.api_key == "new-key"
    assert (
        model.request_mode == "responses"
        and model.base_url == "https://example.invalid"
    )
    assert (
        model.support_modal == ("text", "image") and agent.context.max_tokens == 64000
    )
    assert model.reasoning_effort == "high"
    assert {t.name for t in agent.tools} == READ_ONLY_POLICY.allowed_tools == allowed
    assert not config.mcp_servers and not config.web_enabled and not config.notes_inject
    assert (
        not config.skills.enabled
        and not config.skills.scan_project
        and not config.skills.scan_user
    )
    assert not config.lsp["enabled"]
    assert config.approval.reviewer == "user" and config.approval.default_mode == "deny"
    assert {
        r.tool_name for r in config.approval.rules if r.action == "allow"
    } == allowed
    assert model.diagnostics_dir == paths.diagnostics_dir
    assert Path(config.tool_output_store_dir) == paths.tool_outputs_dir
    assert any(paths.sessions_dir.iterdir())
    assert list(workspace.iterdir()) == [source]
    assert source.stat().st_mtime_ns == before and source.read_text() == "unchanged"
    point = HookPoint.BEFORE_TOOL_EXECUTE
    guard, policy = agent.hook_registry.hooks_at(point)
    assert (guard.name, guard.priority, policy.priority) == (
        "exec_policy_guard",
        101,
        100,
    )
    for name in ("create_goal", "write_note", "spawn_agent", "read_agent", "shell"):
        ctx = BeforeToolExecuteContext(
            point,
            tool_call=ToolCall("x", name, {}),
            metadata={"effect_class": "internal"},
        )
        assert not agent.hook_registry.run_guards(point, ctx)[0].allowed
    outputs = {
        m["tool_call_id"]: m["content"]
        for m in agent.state.messages
        if m["role"] == "tool"
    }
    assert "external contents" in outputs["file"]
    assert "escapes workspace root" in outputs["image"]
    assert not any(e["kind"] == "interaction_denied" for e in store.read_logs(run_id))
    assert any(
        e.payload == {"state": "turn_completed", "outcome": "completed"}
        for e in agent.history_ledger.events
        if e.kind == "agent_lifecycle"
    )
    assert (
        read_json(paths.attempt_file(handoff["attempt_id"]))
        == read_json(paths.result_file)
        == handoff
    )


@pytest.mark.parametrize("fail", [False, True])
def test_real_llm_diagnostics_are_private(workspace, monkeypatch, fail):
    monkeypatch.setattr(ConfigLoader, "GLOBAL_CONFIG_PATH", workspace.parent / "absent")
    config = workspace.parent / "config.yaml"
    config.write_text("app:\n  api_key: test\n  llm_debug_trace: true\n")
    store, run_id = make_run(workspace, config=str(config), model="custom-model")

    def stream(self, params, **kwargs):
        assert params["model"] == "custom-model"
        if fail:
            raise RuntimeError("offline")
        delta = SimpleNamespace(content="ok", reasoning_content=None, tool_calls=None)
        return iter(
            [SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)]
        )

    monkeypatch.setattr(LLM, "_call_with_retry", stream)
    code, result = run_exec(store, run_id)
    assert code == int(fail), result
    pattern = "llm_error_*.json" if fail else "llm_trace_*.json"
    assert list(store.paths(run_id).diagnostics_dir.glob(pattern))
    assert not list(workspace.iterdir())


def test_interactor_cancels_every_request(workspace):
    store, run_id = make_run(workspace)
    adapter = ExecInteractor(ExecJournal(store, run_id))
    assert not adapter.waiting
    assert adapter.input_text(InputTextRequest("text", "?")).cancelled
    assert adapter.confirm(ConfirmRequest("confirm", "?")).cancelled
    assert adapter.choose_one(ChooseOneRequest("choose", [])).cancelled
    assert adapter.review(ReviewRequest("review", "?")).cancelled
    assert [e["kind"] for e in store.read_logs(run_id)] == ["interaction_denied"] * 4
    assert [e["seq"] for e in store.read_logs(run_id, after=1, limit=2)] == [2, 3]


@pytest.mark.parametrize(
    "option",
    [
        ["--policy", "invalid"],
        ["--lsp", "auto"],
        ["--token-budget", "1"],
        ["--lsp", "on"],
        ["--check-argv", '["echo"]'],
        ["--max-seconds", "inf"],
        ["--max-seconds", "0"],
        ["--id", "Nul"],
    ],
)
def test_cli_rejects_unsafe_flags_before_writes(workspace, option):
    store = workspace.parent / "store"
    assert (
        main_exec(
            [
                "task",
                "--policy",
                "read-only",
                "--cwd",
                str(workspace),
                "--store",
                str(store),
                *option,
            ]
        )
        == 2
    )
    assert not store.exists() and not list(workspace.iterdir())


def test_store_boundary_ids_and_spec(workspace):
    for path in (workspace, workspace / "new" / ".." / "store"):
        assert main_exec(["task", "--cwd", str(workspace), "--store", str(path)]) == 2
    assert not list(workspace.iterdir())
    for name in ("", ".", "../a", "a/b", "X" * 81, "con", "prn", "Aux", "COM1", "lpt9"):
        with pytest.raises(ValueError):
            valid_exec_id(name)
    store, run_id = make_run(workspace, artifacts=("file",))
    spec = store.spec(run_id)
    assert run_id == "test" and store.create(spec, "TEST") == (run_id, False)
    assert ExecSpec.from_dict(spec.to_dict()) == spec
    with pytest.raises(ValueError):
        replace(spec, checks=(JobCheck(["echo"]),))


def test_max_rounds_and_limit_fail_closed(workspace):
    store, run_id = make_run(workspace)
    responses = iter(
        [
            LLMResponse(tool_calls=[ToolCall("inspect", "context_inspect", {})]),
            LLMResponse(content="Everything is complete"),
        ]
    )
    model = Model(lambda _: next(responses), max_rounds=1)
    code, handoff = run_exec(store, run_id, dependencies=model.dependencies)
    assert handoff["response"] == "Everything is complete"
    assert (code, handoff["status"], handoff["turn_outcome"]) == (
        3,
        "blocked",
        "max_rounds",
    )
    for options, outcome, expected in [
        ({"max_total_tokens": 0}, "token_budget", 1),
        ({}, None, 7),
    ]:
        spec = replace(store.spec(run_id), max_seconds=300 if options else 1e-9)
        other, _ = store.create(spec)
        model = Model(lambda _: pytest.fail("unexpected call"), **options)
        code, handoff = run_exec(store, other, dependencies=model.dependencies)
        assert (code, handoff["turn_outcome"]) == (expected, outcome)
        assert model.agent.state.total_model_calls == 0


@pytest.mark.parametrize("action,code", [("pause", 4), ("cancel", 130)])
def test_control_interruption_wins(workspace, action, code):
    store, run_id = make_run(workspace)

    def stop(agent):
        store.control(run_id, action)
        assert store.control(run_id, "pause")["requested"] == action
        assert agent._stop_event.wait(5)
        raise LLMRequestCancelled("stopped")

    result, handoff = run_exec(store, run_id, dependencies=Model(stop).dependencies)
    assert result == code, handoff
    assert handoff["turn_outcome"] == "cancelled"
    assert handoff["status"] == ("paused" if action == "pause" else "cancelled")


def test_cleanup_precedes_commit_and_invalidates_success(workspace, monkeypatch):
    store, run_id = make_run(workspace)
    paths = store.paths(run_id)
    cleanup = entrypoint.AppRunner.cleanup

    def fail_cleanup(runner):
        cleanup(runner)
        assert store.status(run_id)["status"] == "finalizing"
        assert not paths.result_file.exists() and not list(paths.attempts_dir.iterdir())
        with pytest.raises(ValueError):
            store.control(run_id, "pause")
        runner._last_cleanup_failures = (("stop_processes", "OSError", 1),)

    monkeypatch.setattr(entrypoint.AppRunner, "cleanup", fail_cleanup)
    model = Model(lambda _: LLMResponse(content="ok"))
    code, result = run_exec(store, run_id, dependencies=model.dependencies)
    assert (code, result["status"]) == (1, "failed")
    assert "Cleanup failed" in result["error"]["message"]


def test_crash_after_attempt_before_projections(workspace):
    store, run_id = make_run(workspace)
    paths = store.paths(run_id)
    with lease(paths.run_lock):
        ExecJournal(store, run_id).update(status="finalizing", attempt_id="a")
        assert store.list_runs(alive_only=True)[0]["status"] == "finalizing"
    assert store.status(run_id)["status"] == "interrupted"
    atomic_json(paths.attempt_file("a"), {"status": "blocked", "exit_code": 3})
    recovered = store.status(run_id)
    assert recovered["recovered_from_attempt"] and recovered["status"] == "blocked"
    with pytest.raises(FileExistsError):
        store.commit_terminal(run_id, "a", {"status": "completed"})


def test_cli_launch_idempotency_and_logs(workspace, monkeypatch, capsys):
    model = Model(lambda _: LLMResponse(content="summary"), max_rounds=0)
    monkeypatch.setattr(
        entrypoint,
        "run_exec",
        lambda *args: run_exec(*args, dependencies=model.dependencies),
    )
    store = ["--store", str(workspace.parent / "runs")]
    args = [*store, "--policy", "read-only", "--cwd", str(workspace), "--id", "STABLE"]
    monkeypatch.setattr(sys, "argv", ["rcoder", "exec", *args, "task"])
    assert launcher.main() == 3
    assert json.loads(capsys.readouterr().out)["response"] == "summary"
    assert main_exec([*args, "task"]) == 3
    assert json.loads(capsys.readouterr().out)["status"] == "blocked"
    assert main_exec([*args, "other"]) == 2
    assert main_exec(["status", "stable", *store]) == 0
    assert json.loads(capsys.readouterr().out)["exit_code"] == 3
    assert main_exec(["logs", "stable", *store, "--after", "1", "--limit", "2"]) == 0
    assert json.loads(capsys.readouterr().out)["cursor"] == 3
    assert main_exec(["list", "--alive-only", *store]) == 0
    assert json.loads(capsys.readouterr().out) == []


@pytest.mark.parametrize("output", [True, False])
def test_ephemeral_keeps_handoff_until_delivery(workspace, monkeypatch, capsys, output):
    model = Model(lambda _: LLMResponse(content="summary"))
    monkeypatch.setattr(
        entrypoint,
        "run_exec",
        lambda *args: run_exec(*args, dependencies=model.dependencies),
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO("instructions"))
    target = workspace / "results" / "out.json"
    args = [
        "--policy",
        "read-only",
        "--cwd",
        str(workspace),
        "--ephemeral",
        "--task-file",
        "-",
    ]
    assert main_exec(args + (["-o", str(target)] if output else [])) == 0
    data = read_json(target) if output else json.loads(capsys.readouterr().out)
    assert data["status"] == "completed" and data["response"] == "summary"
    assert not model.diagnostics_dir.parent.parent.exists()
    assert not (workspace / ".rcoder").exists()


def test_bad_export_preserves_authoritative_result(workspace, capsys):
    store, run_id = make_run(workspace, output_path=str(workspace))
    code, handoff = run_exec(
        store,
        run_id,
        dependencies=Model(lambda _: LLMResponse(content="ok")).dependencies,
    )
    assert code == 1 and "output" in capsys.readouterr().err
    assert (
        read_json(store.paths(run_id).attempt_file(handoff["attempt_id"]))["status"]
        == "completed"
    )
