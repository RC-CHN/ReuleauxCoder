"""Tests for ToolExecutor, including CWD sync behaviour."""

import concurrent.futures
from dataclasses import replace
import json
import os
import threading
import time
from types import SimpleNamespace

import pytest

from reuleauxcoder.domain.agent import tool_execution as tool_execution_module
from reuleauxcoder.domain.agent.tool_execution import ToolExecutor
from reuleauxcoder.domain.agent.tool_outcome import (
    ToolArchiveReference,
    ToolDiagnostic,
    ToolDiff,
    ToolErrorKind,
    ToolOutcome,
    ToolOutcomeStatus,
    ToolRetentionHint,
    ToolTruncation,
)
from reuleauxcoder.domain.approval import ApprovalDecision, ApprovalSectionKind
from reuleauxcoder.domain.extensions import HookExtensionAdapter
from reuleauxcoder.domain.hooks import HookRegistry, ObserverHook
from reuleauxcoder.domain.hooks.types import (
    GuardDecision,
    HookDiagnostic,
    HookKind,
    HookPoint,
)
from reuleauxcoder.domain.llm.models import ToolCall
from reuleauxcoder.domain.process import ProcessChunk, ProcessResult
from reuleauxcoder.domain.runtime.serialization import tool_outcome_to_dict
from reuleauxcoder.domain.runtime.performance import RuntimePerformanceMonitor
from reuleauxcoder.domain.workspace import WorkspaceError, WorkspaceErrorCode
from reuleauxcoder.extensions.tools.backend import ExecutionContext, LocalToolBackend
from reuleauxcoder.extensions.tools.builtin.edit import EditFileTool
from reuleauxcoder.extensions.tools.builtin.glob import GlobTool
from reuleauxcoder.extensions.tools.builtin.grep import GrepTool
from reuleauxcoder.extensions.tools.builtin.list_file import ListFileTool
from reuleauxcoder.extensions.tools.builtin.read import ReadFileTool
from reuleauxcoder.extensions.tools.builtin.shell import ShellTool
from reuleauxcoder.extensions.tools.builtin.write import WriteFileTool
from reuleauxcoder.extensions.tools.base import InterruptMode, Tool


def test_unsaved_editor_guard_blocks_even_policy_allowed_writes(tmp_path):
    path = tmp_path / "editor.txt"
    path.write_text("saved content", encoding="utf-8")
    tool = WriteFileTool(backend=LocalToolBackend(ExecutionContext(cwd=str(tmp_path), workspace_root=str(tmp_path))))
    agent = _AgentStub(tool)
    agent.document_mutation_guard = lambda target: "Unsaved editor changes" if target == str(path.resolve()) else None
    result = ToolExecutor(agent).execute(ToolCall(id="dirty", name="write_file", arguments={"file_path": str(path), "content": "replacement"}))
    assert "Unsaved editor changes" in result
    assert path.read_text(encoding="utf-8") == "saved content"
    assert agent.events[-1].tool_outcome.metadata["effect_state"] == "not_started"
    agent.document_mutation_guard = lambda target: None
    ToolExecutor(agent).execute(ToolCall(id="saved", name="write_file", arguments={"file_path": str(path), "content": "replacement"}))
    assert path.read_text(encoding="utf-8") == "replacement"


class _ShellToolStub:
    """A minimal stub mimicking ShellTool, with _cwd tracking."""

    name = "shell"
    description = "Run a shell command"
    parameters = {}

    def __init__(self) -> None:
        self._cwd: str | None = None

    def execute(self, command: str, timeout: int = 120) -> str:
        return "(no output)"

    def preflight_validate(self, arguments, *, schema_only=False):  # noqa: ARG002
        return None

    def schema(self) -> dict:
        return {"type": "function", "function": {"name": self.name}}


class _AgentStub:
    """Minimal agent stub for ToolExecutor."""

    def __init__(self, tool) -> None:
        self._tool = tool
        self.agent_id = "agent-test"
        self.session_generation = 0
        self.current_session_id = "session-test"
        self._current_turn_id = "turn-test"
        self.active_mode = "coder"
        self.state = SimpleNamespace(current_round=0)
        self.approval_provider = None
        self.hook_registry = SimpleNamespace(
            run_guards=lambda point, ctx: [],
            run_transforms=lambda point, ctx: ctx,
            run_observers=lambda point, ctx: None,
        )
        self.extension_runtime = SimpleNamespace(
            authorize_tool=lambda ctx: tuple(self.hook_registry.run_guards(None, ctx)),
            contribute_tool_context=lambda ctx: self.hook_registry.run_transforms(
                None, ctx
            ),
            process_tool_outcome=lambda ctx: self.hook_registry.run_transforms(
                None, ctx
            ),
            observe=lambda point, ctx: (
                self.hook_registry.run_observers(point, ctx) or ()
            ),
        )
        self.events = []
        self.runtime_issues = []

    def get_tool(self, name: str):  # noqa: ARG002
        return self._tool

    def is_tool_allowed_in_mode(self, name: str) -> bool:  # noqa: ARG002
        return True

    def is_tool_in_scope(self, name: str) -> bool:  # noqa: ARG002
        return True

    def suggest_modes_for_tool(self, name: str) -> list[str]:  # noqa: ARG002
        return []

    def get_active_mode_config(self):
        return SimpleNamespace(prompt_append="")

    def _emit_event(self, event) -> None:
        self.events.append(event)

    def record_runtime_issue(
        self,
        phase: str,
        error_type: str,
        ref: str,
        count: int = 1,
    ) -> None:
        self.runtime_issues.append((phase, error_type, ref, count))


class _MappedAgentStub(_AgentStub):
    def __init__(self, tools) -> None:
        self._tools = {tool.name: tool for tool in tools}
        super().__init__(next(iter(self._tools.values())))

    def get_tool(self, name: str):
        return self._tools.get(name)


class _ProbeTool(Tool):
    description = "Scheduling probe"
    parameters = {"type": "object", "properties": {}}

    def __init__(self, name: str, callback, *, parallel_safe: bool) -> None:
        super().__init__()
        self.name = name
        self._callback = callback
        self.parallel_safe = parallel_safe

    def execute(self, **kwargs) -> str:  # noqa: ARG002
        return self._callback()


def _outcome_tool(
    outcome: object,
    *,
    effect_class: str | None = None,
):
    calls = SimpleNamespace(count=0)

    def execute(**kwargs):  # noqa: ARG001
        calls.count += 1
        return outcome

    tool = SimpleNamespace(
        name="effect_tool",
        effect_class=effect_class,
        execute=execute,
        preflight_validate=lambda arguments, **kwargs: None,
        schema=lambda: {"type": "function", "function": {"name": "effect_tool"}},
    )
    return tool, calls


def _install_stop_controls(agent: _AgentStub) -> threading.Event:
    stop_event = threading.Event()
    agent._stop_event = stop_event
    agent.stop_requested = stop_event.is_set
    agent.request_stop = stop_event.set
    return stop_event


class _PreEffectProbeTool:
    name = "pre_effect_probe"
    description = "Probe pre-effect callback boundaries"
    parameters = {"type": "object", "properties": {}}
    effect_class = "read"
    backend = None

    def __init__(self) -> None:
        self.execute_calls = 0
        self.preflight_callback = lambda schema_only: None
        self.subjects_callback = lambda arguments: ()
        self.scopes_callback = lambda arguments, subjects: ()

    def preflight_validate(self, arguments, *, schema_only=False):  # noqa: ARG002
        return self.preflight_callback(schema_only)

    def approval_subjects(self, arguments):
        return self.subjects_callback(arguments)

    def approval_grant_scopes(self, arguments, subjects):
        return self.scopes_callback(arguments, subjects)

    def execute(self, **kwargs) -> str:  # noqa: ARG002
        self.execute_calls += 1
        return "probe executed"


def _assert_safe_pre_effect_failure(
    *,
    agent: _AgentStub,
    result: str,
    tool: _PreEffectProbeTool,
    phase: str,
    error_type: str,
    secret: str,
) -> None:
    outcome = agent.events[-1].tool_outcome
    assert outcome.status is ToolOutcomeStatus.FAILED
    assert outcome.error_kind is ToolErrorKind.INTERNAL
    assert outcome.metadata == {
        "failure_phase": phase,
        "error_type": error_type,
        "effect_state": "not_started",
        "completion_state": "not_started",
        "retry_safety": "safe_to_retry",
    }
    assert f"phase={phase}" in result
    assert f"error_type={error_type}" in result
    assert "effect_state=not_started" in result
    assert secret not in result
    assert secret not in outcome.display_text
    assert secret not in repr(outcome.metadata)
    assert tool.execute_calls == 0


def test_shell_cwd_syncs_only_when_shell_reports_a_directory() -> None:
    """ToolExecutor syncs non-None shell _cwd and leaves other calls untouched."""
    tool = _ShellToolStub()
    tool._cwd = "/tmp/cool-dir"
    agent = _AgentStub(tool)
    ToolExecutor(agent).execute(ToolCall(id="call_1", name="shell", arguments={"command": "echo hi"}))
    assert getattr(agent, "runtime_working_directory", None) == "/tmp/cool-dir"
    assert agent.events[-1].correlation_id == "call_1"
    assert agent.events[-1].tool_outcome.model_text == "(no output)"
    assert agent.events[-1].tool_outcome.duration_seconds is not None

    empty_shell = _ShellToolStub()
    empty_shell._cwd = None
    no_cwd_agent = _AgentStub(empty_shell)
    ToolExecutor(no_cwd_agent).execute(ToolCall(id="call_2", name="shell", arguments={"command": "echo hi"}))
    assert not hasattr(no_cwd_agent, "runtime_working_directory")

    reader = SimpleNamespace(
        name="read_file",
        execute=lambda **kwargs: "file content",
        preflight_validate=lambda arguments, **kwargs: None,
        schema=lambda: {"type": "function", "function": {"name": "read_file"}},
    )
    reader_agent = _AgentStub(reader)
    ToolExecutor(reader_agent).execute(ToolCall(id="call_3", name="read_file", arguments={"file_path": "/tmp/x"}))
    assert not hasattr(reader_agent, "runtime_working_directory")


def test_tool_executor_records_backend_and_total_timings() -> None:
    tool = _ShellToolStub()
    agent = _AgentStub(tool)
    agent.performance_monitor = RuntimePerformanceMonitor()

    ToolExecutor(agent).execute(
        ToolCall(id="timed-call", name="shell", arguments={"command": "true"})
    )

    samples = agent.performance_monitor.snapshot()
    assert [sample.name for sample in samples] == ["execute", "call_total"]
    assert all(sample.attribute_map()["tool_name"] == "shell" for sample in samples)


def test_structured_failure_status_is_preserved_without_string_guessing() -> None:
    failure = ToolOutcome(
        status=ToolOutcomeStatus.FAILED,
        content="plain failure without legacy prefix",
        error_kind=ToolErrorKind.EXECUTION,
    )
    tool = SimpleNamespace(
        name="structured",
        execute=lambda **kwargs: failure,
        preflight_validate=lambda arguments, **kwargs: None,
        schema=lambda: {"type": "function", "function": {"name": "structured"}},
    )
    agent = _AgentStub(tool)

    result = ToolExecutor(agent).execute(
        ToolCall(id="call_failed", name="structured", arguments={})
    )

    assert result.startswith("plain failure without legacy prefix")
    assert "[tool outcome facts]" in result
    assert agent.events[-1].tool_success is False
    assert agent.events[-1].tool_outcome.status is failure.status
    assert agent.events[-1].tool_result == result


def test_successful_after_tool_transform_remains_authoritative() -> None:
    tool, calls = _outcome_tool(
        ToolOutcome(status=ToolOutcomeStatus.SUCCEEDED, content="effect committed")
    )
    agent = _AgentStub(tool)

    def transform(context):
        context.outcome = context.outcome.with_model_projection("transformed result")
        context.result = "transformed result"
        return context

    agent.extension_runtime.process_tool_outcome = transform

    result = ToolExecutor(agent).execute(
        ToolCall(id="post-transform-ok", name="effect_tool", arguments={})
    )

    assert calls.count == 1
    assert result == "transformed result"
    assert agent.events[-1].tool_outcome.status is ToolOutcomeStatus.SUCCEEDED
    assert "post_effect_failures" not in agent.events[-1].tool_outcome.metadata


@pytest.mark.parametrize(
    ("primary", "replacement"),
    [
        (
            ToolOutcome(
                status=ToolOutcomeStatus.SUCCEEDED,
                content="primary success",
            ),
            ToolOutcome(
                status=ToolOutcomeStatus.FAILED,
                content="replacement failure",
                error_kind=ToolErrorKind.EXECUTION,
            ),
        ),
        (
            ToolOutcome(
                status=ToolOutcomeStatus.FAILED,
                content="primary failure",
                error_kind=ToolErrorKind.EXECUTION,
            ),
            ToolOutcome(
                status=ToolOutcomeStatus.SUCCEEDED,
                content="replacement success",
            ),
        ),
    ],
)
def test_after_tool_transform_cannot_rewrite_primary_status(
    primary: ToolOutcome,
    replacement: ToolOutcome,
) -> None:
    tool, calls = _outcome_tool(primary)
    agent = _AgentStub(tool)

    def transform(context):
        context.outcome = replacement
        context.result = replacement.model_text
        return context

    agent.extension_runtime.process_tool_outcome = transform

    result = ToolExecutor(agent).execute(
        ToolCall(id="post-transform-status", name="effect_tool", arguments={})
    )

    outcome = agent.events[-1].tool_outcome
    assert calls.count == 1
    assert outcome.status is primary.status
    assert result.startswith(primary.model_text)
    assert replacement.model_text not in result
    assert (
        "phase=after_tool_transform "
        "error_type=InvalidAfterToolPrimaryOutcomeTransition" in result
    )


def test_failed_after_tool_transform_keeps_primary_success_with_safe_diagnostic() -> (
    None
):
    secret = "transform-secret=must-not-leak"
    tool, calls = _outcome_tool(
        ToolOutcome(status=ToolOutcomeStatus.SUCCEEDED, content="effect committed")
    )
    agent = _AgentStub(tool)

    def broken_transform(context):
        context.result = "corrupt replacement"
        context.outcome = ToolOutcome(
            status=ToolOutcomeStatus.FAILED,
            content="corrupt replacement",
            error_kind=ToolErrorKind.INTERNAL,
        )
        raise RuntimeError(secret)

    agent.extension_runtime.process_tool_outcome = broken_transform

    result = ToolExecutor(agent).execute(
        ToolCall(id="post-transform-failed", name="effect_tool", arguments={})
    )

    outcome = agent.events[-1].tool_outcome
    assert calls.count == 1
    assert outcome.status is ToolOutcomeStatus.SUCCEEDED
    assert result.startswith("effect committed")
    assert "corrupt replacement" not in result
    assert "phase=after_tool_transform error_type=RuntimeError" in result
    assert outcome.metadata["post_effect_failures"] == (
        {"phase": "after_tool_transform", "error_type": "RuntimeError", "count": 1},
    )
    assert secret not in result
    assert secret not in repr(agent.events)


@pytest.mark.parametrize(
    ("boundary", "error_type"),
    [
        ("execution_cleanup", RuntimeError),
        ("execution_cleanup", KeyboardInterrupt),
        ("execution_cleanup", SystemExit),
        ("after_tool_observer", KeyboardInterrupt),
        ("after_tool_observer", GeneratorExit),
        ("git_invalidate", KeyboardInterrupt),
        ("execute_monitor", SystemExit),
        ("tool_end_event", OSError),
        ("tool_end_event", GeneratorExit),
        ("call_total_monitor", KeyboardInterrupt),
        ("call_total_monitor", SystemExit),
    ],
)
def test_post_completion_base_exceptions_preserve_primary_result(
    boundary: str,
    error_type: type[BaseException],
) -> None:
    secret = f"{boundary}-{error_type.__name__}-secret=must-not-leak"
    tool, calls = _outcome_tool(
        ToolOutcome(status=ToolOutcomeStatus.SUCCEEDED, content="effect committed"),
        effect_class="filesystem_mutation" if boundary == "git_invalidate" else "read_only",
    )
    agent = _AgentStub(tool)
    stop_event = _install_stop_controls(agent)

    if boundary == "execution_cleanup":

        class BrokenExit:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, traceback):  # noqa: ARG002
                raise error_type(secret)

        tool.execution_scope = lambda signal: BrokenExit()  # noqa: ARG005
    elif boundary == "after_tool_observer":

        def fail_after_observer(point, context):  # noqa: ARG001
            if point is HookPoint.AFTER_TOOL_EXECUTE:
                raise error_type(secret)
            return ()

        agent.extension_runtime.observe = fail_after_observer
    elif boundary == "git_invalidate":
        agent.git_monitor = SimpleNamespace(
            invalidate=lambda: (_ for _ in ()).throw(error_type(secret))
        )
    elif boundary in {"execute_monitor", "call_total_monitor"}:
        target = "execute" if boundary == "execute_monitor" else "call_total"

        class Monitor:
            def record(self, category, name, duration, **kwargs):  # noqa: ARG002
                if name == target:
                    raise error_type(secret)

        agent.performance_monitor = Monitor()
    else:
        original_emit = agent._emit_event

        def fail_tool_end(event):
            if event.tool_outcome is not None:
                raise error_type(secret)
            original_emit(event)

        agent._emit_event = fail_tool_end

    result = ToolExecutor(agent).execute(
        ToolCall(
            id=f"post-completion-{boundary}",
            name="effect_tool",
            arguments={},
        )
    )

    outcomes = [event.tool_outcome for event in agent.events if event.tool_outcome]
    assert calls.count == 1
    assert stop_event.is_set() is (not issubclass(error_type, Exception))
    assert result.startswith("effect committed")
    assert f"phase={boundary} error_type={error_type.__name__}" in result
    if boundary == "tool_end_event":
        assert outcomes == []
    else:
        assert len(outcomes) == 1
        assert outcomes[0].status is ToolOutcomeStatus.SUCCEEDED
    assert secret not in result
    assert secret not in repr(agent.events)


def test_tool_type_error_remains_execution_failure_without_raw_exception_text() -> None:
    secret = "execution-secret=must-not-leak"
    calls = SimpleNamespace(count=0)

    def fail_execute(**kwargs):  # noqa: ARG001
        calls.count += 1
        raise TypeError(secret)

    tool = SimpleNamespace(
        name="effect_tool",
        execute=fail_execute,
        preflight_validate=lambda arguments, **kwargs: None,
        schema=lambda: {"type": "function", "function": {"name": "effect_tool"}},
    )
    agent = _AgentStub(tool)

    result = ToolExecutor(agent).execute(
        ToolCall(id="execute-failed", name="effect_tool", arguments={})
    )

    outcome = agent.events[-1].tool_outcome
    assert calls.count == 1
    assert outcome.status is ToolOutcomeStatus.FAILED
    assert outcome.error_kind is ToolErrorKind.EXECUTION
    assert outcome.metadata == {
        "failure_phase": "execute",
        "error_type": "TypeError",
        "effect_state": "started",
        "completion_state": "uncertain",
        "retry_safety": "do_not_retry_automatically",
    }
    assert "phase=execute" in result
    assert "error_type=TypeError" in result
    assert "completion_state=uncertain" in result
    assert "do not retry automatically" in result
    assert secret not in result
    assert secret not in repr(agent.events)


def test_primary_tool_exception_survives_cleanup_exception() -> None:
    primary_secret = "primary-secret=must-not-leak"
    cleanup_secret = "cleanup-secret=must-not-leak"
    calls = SimpleNamespace(count=0)

    def fail_execute(**kwargs):  # noqa: ARG001
        calls.count += 1
        raise ValueError(primary_secret)

    class BrokenExit:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):  # noqa: ARG002
            raise RuntimeError(cleanup_secret)

    tool = SimpleNamespace(
        name="effect_tool",
        execute=fail_execute,
        execution_scope=lambda signal: BrokenExit(),  # noqa: ARG005
        preflight_validate=lambda arguments, **kwargs: None,
        schema=lambda: {"type": "function", "function": {"name": "effect_tool"}},
    )
    agent = _AgentStub(tool)

    result = ToolExecutor(agent).execute(
        ToolCall(id="primary-and-cleanup-failed", name="effect_tool", arguments={})
    )

    outcome = agent.events[-1].tool_outcome
    assert calls.count == 1
    assert outcome.status is ToolOutcomeStatus.FAILED
    assert outcome.error_kind is ToolErrorKind.EXECUTION
    assert outcome.metadata["error_type"] == "ValueError"
    assert outcome.metadata["effect_state"] == "started"
    assert outcome.metadata["completion_state"] == "uncertain"
    assert outcome.metadata["post_effect_failures"] == (
        {"phase": "execution_cleanup", "error_type": "RuntimeError", "count": 1},
    )
    assert "phase=execute, error_type=ValueError" in result
    assert "phase=execution_cleanup error_type=RuntimeError" in result
    assert primary_secret not in result
    assert cleanup_secret not in result
    assert primary_secret not in repr(agent.events)
    assert cleanup_secret not in repr(agent.events)


@pytest.mark.parametrize(
    ("boundary", "error_type"),
    [
        ("execution_scope", KeyboardInterrupt),
        ("bind_execution", KeyboardInterrupt),
        ("execution_scope", SystemExit),
        ("execution_scope", GeneratorExit),
    ],
)
def test_pre_effect_base_exceptions_stay_not_started(
    boundary: str,
    error_type: type[BaseException],
) -> None:
    secret = f"pre-effect-{boundary}-{error_type.__name__}-secret=must-not-leak"
    tool, calls = _outcome_tool(
        ToolOutcome(status=ToolOutcomeStatus.SUCCEEDED, content="must not execute")
    )
    if boundary == "execution_scope":
        tool.execution_scope = lambda signal: (_ for _ in ()).throw(error_type(secret))  # noqa: ARG005
    else:
        tool.bind_execution = lambda **kwargs: (_ for _ in ()).throw(error_type(secret))  # noqa: ARG005
    agent = _AgentStub(tool)
    stop_event = _install_stop_controls(agent)

    result = ToolExecutor(agent).execute(
        ToolCall(id=f"{boundary}-{error_type.__name__}", name="effect_tool", arguments={})
    )

    outcome = agent.events[-1].tool_outcome
    assert calls.count == 0
    assert stop_event.is_set()
    assert "effect_state=not_started" in result
    assert "completion_state=not_started" in result
    assert "retry_safety=safe_to_retry" in result
    assert f"error_type={error_type.__name__}" in result
    assert secret not in result
    assert secret not in repr(agent.events)
    if error_type is KeyboardInterrupt:
        assert outcome.status is ToolOutcomeStatus.CANCELLED
    else:
        assert outcome.status is ToolOutcomeStatus.FAILED
        assert outcome.error_kind is ToolErrorKind.INTERNAL


@pytest.mark.parametrize("stop_check_error", [RuntimeError, KeyboardInterrupt])
def test_tool_keyboard_interrupt_returns_cancellation_despite_stop_failures(
    stop_check_error: type[BaseException],
) -> None:
    interrupt_secret = "tool-interrupt-secret=must-not-leak"
    stop_check_secret = "stop-check-secret=must-not-leak"
    stop_request_secret = "stop-request-secret=must-not-leak"
    calls = SimpleNamespace(count=0)

    def interrupt_execute(**kwargs):  # noqa: ARG001
        calls.count += 1
        raise KeyboardInterrupt(interrupt_secret)

    tool = SimpleNamespace(
        name="effect_tool",
        execute=interrupt_execute,
        preflight_validate=lambda arguments, **kwargs: None,
        schema=lambda: {"type": "function", "function": {"name": "effect_tool"}},
    )
    agent = _AgentStub(tool)
    stop_checks = SimpleNamespace(count=0)
    stop_event = threading.Event()

    def broken_stop_check() -> bool:
        stop_checks.count += 1
        if stop_checks.count > 1:
            raise stop_check_error(stop_check_secret)
        return False

    agent.stop_requested = broken_stop_check
    if stop_check_error is RuntimeError:
        agent.request_stop = lambda: (_ for _ in ()).throw(OSError(stop_request_secret))
    else:
        agent.request_stop = stop_event.set

    result = ToolExecutor(agent).execute(
        ToolCall(id="tool-interrupted", name="effect_tool", arguments={})
    )

    outcomes = [event.tool_outcome for event in agent.events if event.tool_outcome]
    assert calls.count == 1
    assert len(outcomes) == 1
    outcome = outcomes[0]
    assert outcome.status is ToolOutcomeStatus.CANCELLED
    assert outcome.error_kind is ToolErrorKind.INTERRUPTED
    assert outcome.metadata["completion_state"] == "uncertain"
    assert outcome.metadata["retry_safety"] == "do_not_retry_automatically"
    assert "error_type=KeyboardInterrupt" in result
    if stop_check_error is RuntimeError:
        assert outcome.metadata["post_effect_failures"] == (
            {"phase": "post_effect", "error_type": "OSError", "count": 1},
            {"phase": "post_effect", "error_type": "RuntimeError", "count": 1},
        )
    else:
        assert stop_event.is_set()
        assert outcome.metadata["post_effect_failures"] == (
            {"phase": "post_effect", "error_type": "KeyboardInterrupt", "count": 1},
        )
    for leaked in (interrupt_secret, stop_check_secret, stop_request_secret):
        assert leaked not in result
        assert leaked not in repr(agent.events)


def test_missing_required_arguments_are_rejected_before_execution(tmp_path) -> None:
    target = tmp_path / "should-not-exist.txt"
    tool = WriteFileTool()
    agent = _AgentStub(tool)

    result = ToolExecutor(agent).execute(
        ToolCall(
            id="missing-content",
            name="write_file",
            arguments={"file_path": str(target)},
        )
    )

    assert "Tool call rejected [invalid_arguments]" in result
    assert "content" in result
    assert not target.exists()
    outcome = agent.events[-1].tool_outcome
    assert outcome.error_kind is ToolErrorKind.INVALID_ARGUMENTS
    assert outcome.metadata["missing_arguments"] == ("content",)
    assert outcome.metadata["failure_phase"] == "schema_validation"
    assert outcome.metadata["error_type"] == "ToolPreflightRejected"
    assert outcome.metadata["effect_state"] == "not_started"
    assert agent.events[-1].tool_result == outcome.model_text
    assert result == outcome.model_text
    assert outcome.display_text != outcome.model_text


def test_schema_rejection_happens_before_authorization() -> None:
    tool = WriteFileTool()
    agent = _AgentStub(tool)
    authorization_contexts = []
    agent.extension_runtime.authorize_tool = lambda ctx: (
        authorization_contexts.append(ctx) or ()
    )

    result = ToolExecutor(agent).execute(
        ToolCall(
            id="missing-content-before-auth",
            name="write_file",
            arguments={"file_path": "demo.txt"},
        )
    )

    assert "Tool call rejected [invalid_arguments]" in result
    assert authorization_contexts == []


def test_authorization_receives_canonical_approval_subjects(tmp_path) -> None:
    backend = LocalToolBackend(
        ExecutionContext(cwd=str(tmp_path), workspace_root=str(tmp_path))
    )
    tool = WriteFileTool(backend)
    agent = _AgentStub(tool)
    authorization_contexts = []

    def authorize(context):
        authorization_contexts.append(context)
        return (GuardDecision.deny("stop after observing context"),)

    agent.extension_runtime.authorize_tool = authorize

    result = ToolExecutor(agent).execute(
        ToolCall(
            id="subject-before-auth",
            name="write_file",
            arguments={"file_path": "src/demo.py", "content": "value\n"},
        )
    )

    assert "stop after observing context" in result
    assert "phase=authorize" in result
    assert authorization_contexts[0].metadata["approval_subjects"] == ("src/demo.py",)
    assert not (tmp_path / "src").exists()


def test_unknown_tool_returns_active_name_suggestion() -> None:
    agent = _AgentStub(ReadFileTool())
    agent.strict_tool_scope = True
    agent.get_tool = lambda name: None
    agent.get_active_tools = lambda: [ReadFileTool()]

    result = ToolExecutor(agent).execute(
        ToolCall(id="unknown-read", name="reed_file", arguments={})
    )

    assert "Tool call rejected [unknown_tool]" in result
    assert "'read_file'" in result
    outcome = agent.events[-1].tool_outcome
    assert outcome.error_kind is ToolErrorKind.NOT_FOUND
    assert outcome.metadata["suggested_tools"] == ("read_file",)


def test_missing_scoped_tool_does_not_fall_back_to_global_builtin_catalog() -> None:
    agent = _AgentStub(None)
    agent.strict_tool_scope = False
    agent.get_active_tools = lambda: []

    result = ToolExecutor(agent).execute(
        ToolCall(id="missing-read", name="read_file", arguments={"file_path": "x"})
    )

    assert "Tool call rejected [unknown_tool]" in result
    assert agent.events[-1].tool_outcome.error_kind is ToolErrorKind.NOT_FOUND


def test_guard_warning_is_emitted_as_structured_diagnostic() -> None:
    tool = _ShellToolStub()
    agent = _AgentStub(tool)
    agent.hook_registry.run_guards = lambda point, ctx: [
        GuardDecision.warn("command deserves review")
    ]
    executor = ToolExecutor(agent)

    executor.execute(
        ToolCall(id="call_warn", name="shell", arguments={"command": "echo hi"})
    )

    diagnostic = agent.events[0]
    assert diagnostic.data["code"] == "tool.guard_warning"
    assert diagnostic.data["message"] == "command deserves review"
    assert diagnostic.data["details"]["tool_call_id"] == "call_warn"


class _ReviewingProvider:
    def __init__(self, *, mutate=None, reviewed: bool = True) -> None:
        self.mutate = mutate
        self.reviewed = reviewed
        self.requests = []

    def request_approval(self, request):  # noqa: ARG002
        self.requests.append(request)
        if self.mutate is not None:
            mutate, self.mutate = self.mutate, None
            mutate()
        return ApprovalDecision.allow_once("approved", reviewed=self.reviewed)


class _DenyingProvider:
    def __init__(self) -> None:
        self.requests = []

    def request_approval(self, request):
        self.requests.append(request)
        return ApprovalDecision.deny_once("external path rejected")


@pytest.mark.parametrize(
    ("stage", "expected_phase"),
    [
        ("schema", "schema_validation"),
        ("environment", "environment_preflight"),
        ("approval_subjects", "approval_subjects"),
        ("authorize", "authorize"),
        ("context_contribution", "context_contribution"),
        ("execution_setup", "execution_setup"),
    ],
)
def test_primary_pre_effect_callback_failures_are_safe_and_fail_closed(
    stage,
    expected_phase,
) -> None:
    secret = "provider-internal-secret"
    tool = _PreEffectProbeTool()
    agent = _AgentStub(tool)

    def fail(*args, **kwargs):  # noqa: ARG001
        raise RuntimeError(secret)

    if stage == "schema":
        tool.preflight_callback = lambda schema_only: fail() if schema_only else None
    elif stage == "environment":
        tool.preflight_callback = lambda schema_only: None if schema_only else fail()
    elif stage == "approval_subjects":
        tool.subjects_callback = fail
    elif stage == "authorize":
        agent.extension_runtime.authorize_tool = fail
    elif stage == "context_contribution":
        agent.extension_runtime.contribute_tool_context = fail
    else:
        tool.bind_execution = fail

    result = ToolExecutor(agent).execute(
        ToolCall(id=f"pre-effect-{stage}", name=tool.name, arguments={})
    )

    _assert_safe_pre_effect_failure(
        agent=agent,
        result=result,
        tool=tool,
        phase=expected_phase,
        error_type="RuntimeError",
        secret=secret,
    )


@pytest.mark.parametrize(
    ("stage", "expected_phase", "error_type"),
    [
        (
            "approval_subjects",
            "approval_subjects",
            "InvalidApprovalSubjectsResult",
        ),
        ("authorize", "authorize", "InvalidAuthorizationResult"),
        ("approval_scope", "approval_scope", "InvalidApprovalScopeResult"),
        ("approval_preview", "approval_preview", "InvalidApprovalPreview"),
        ("approval_decision", "approval_decision", "InvalidApprovalDecisionResult"),
        (
            "context_contribution",
            "context_contribution",
            "InvalidContextContributionResult",
        ),
    ],
)
def test_malformed_pre_effect_callback_results_fail_closed(
    monkeypatch,
    stage,
    expected_phase,
    error_type,
) -> None:
    tool = _PreEffectProbeTool()
    agent = _AgentStub(tool)

    if stage == "approval_subjects":
        tool.subjects_callback = lambda arguments: ("valid", object())
    elif stage == "authorize":
        agent.extension_runtime.authorize_tool = lambda context: (
            GuardDecision(allowed="not-a-bool"),  # type: ignore[arg-type]
        )
    elif stage == "context_contribution":
        agent.extension_runtime.contribute_tool_context = lambda context: object()
    else:
        agent.extension_runtime.authorize_tool = lambda context: (
            GuardDecision.require_approval("review probe"),
        )
        agent.approval_provider = (
            SimpleNamespace(request_approval=lambda request: object())
            if stage == "approval_decision"
            else _ReviewingProvider()
        )
        if stage == "approval_scope":
            tool.scopes_callback = lambda arguments, subjects: (object(),)
        elif stage == "approval_preview":
            monkeypatch.setattr(
                tool_execution_module,
                "build_approval_preview",
                lambda request, workspace, document: object(),
            )

    result = ToolExecutor(agent).execute(
        ToolCall(id=f"malformed-{stage}", name=tool.name, arguments={})
    )

    _assert_safe_pre_effect_failure(
        agent=agent,
        result=result,
        tool=tool,
        phase=expected_phase,
        error_type=error_type,
        secret="not-a-bool",
    )


@pytest.mark.parametrize(
    ("stage", "expected_phase"),
    [
        ("schema", "schema_validation"),
        ("environment", "environment_preflight"),
    ],
)
@pytest.mark.parametrize(
    "invalid_result",
    [
        object(),
        ToolOutcome(status=ToolOutcomeStatus.SUCCEEDED, content="not a failure"),
        ToolOutcome(status="unknown", content="not a failure", model_content="bounded"),
    ],
)
def test_invalid_preflight_results_do_not_authorize_execution(
    stage,
    expected_phase,
    invalid_result,
) -> None:
    tool = _PreEffectProbeTool()
    agent = _AgentStub(tool)
    tool.preflight_callback = (
        (lambda schema_only: invalid_result if schema_only else None)
        if stage == "schema"
        else (lambda schema_only: None if schema_only else invalid_result)
    )

    result = ToolExecutor(agent).execute(
        ToolCall(id=f"invalid-preflight-{stage}", name=tool.name, arguments={})
    )

    _assert_safe_pre_effect_failure(
        agent=agent,
        result=result,
        tool=tool,
        phase=expected_phase,
        error_type="InvalidPreflightResult",
        secret="not a failure",
    )


@pytest.mark.parametrize(
    ("stage", "expected_phase"),
    [
        ("approval_scope_key", "approval_scope"),
        ("approval_scope", "approval_scope"),
        ("approval_preview", "approval_preview"),
        ("approval_provider", "approval_provider"),
    ],
)
def test_primary_approval_callback_failures_are_safe_and_fail_closed(
    monkeypatch,
    stage,
    expected_phase,
) -> None:
    secret = "approval-callback-secret"
    tool = _PreEffectProbeTool()
    agent = _AgentStub(tool)
    if stage != "approval_scope_key":
        agent.extension_runtime.authorize_tool = lambda context: (
            GuardDecision.require_approval("review probe"),
        )

    def fail(*args, **kwargs):  # noqa: ARG001
        raise RuntimeError(secret)

    if stage == "approval_scope_key":
        monkeypatch.setattr(tool_execution_module, "approval_scope_key", fail)
    elif stage == "approval_scope":
        tool.scopes_callback = fail
        agent.approval_provider = _ReviewingProvider()
    elif stage == "approval_preview":
        monkeypatch.setattr(tool_execution_module, "build_approval_preview", fail)
        agent.approval_provider = _ReviewingProvider()
    else:
        agent.approval_provider = SimpleNamespace(request_approval=fail)

    result = ToolExecutor(agent).execute(
        ToolCall(id=f"{stage}-failure", name=tool.name, arguments={})
    )

    _assert_safe_pre_effect_failure(
        agent=agent,
        result=result,
        tool=tool,
        phase=expected_phase,
        error_type="RuntimeError",
        secret=secret,
    )


def test_before_execute_observer_failure_is_visible_but_non_fatal() -> None:
    secret = "observer-secret"
    tool = _PreEffectProbeTool()
    agent = _AgentStub(tool)

    def observe(point, context):  # noqa: ARG001
        if point is HookPoint.BEFORE_TOOL_EXECUTE:
            raise RuntimeError(secret)
        return ()

    agent.extension_runtime.observe = observe

    result = ToolExecutor(agent).execute(
        ToolCall(id="observer-failure", name=tool.name, arguments={})
    )

    assert result.startswith("probe executed")
    assert "phase=before_execute_observer error_type=RuntimeError count=1" in result
    assert tool.execute_calls == 1
    diagnostic = next(
        event
        for event in agent.events
        if event.data.get("code") == "tool.post_effect_failure"
    )
    assert diagnostic.data["details"] == {
        "tool_name": tool.name,
        "tool_call_id": "observer-failure",
        "phase": "before_execute_observer",
        "error_type": "RuntimeError",
        "count": 1,
    }
    assert secret not in repr(agent.events)


@pytest.mark.parametrize(
    "hook_point",
    [HookPoint.BEFORE_TOOL_EXECUTE, HookPoint.AFTER_TOOL_EXECUTE],
)
def test_real_hook_adapter_diagnostics_reach_the_tool_response(
    hook_point: HookPoint,
) -> None:
    secret = "registry-observer-secret=must-not-leak"
    tool = _PreEffectProbeTool()
    agent = _AgentStub(tool)
    registry = HookRegistry()

    class BrokenObserver(ObserverHook):
        def run(self, context):  # noqa: ARG002
            raise PermissionError(secret)

    registry.register(hook_point, BrokenObserver(name="broken-observer"))
    agent.extension_runtime = HookExtensionAdapter(registry)

    result = ToolExecutor(agent).execute(
        ToolCall(id=f"real-hook-{hook_point.value}", name=tool.name, arguments={})
    )

    outcome = agent.events[-1].tool_outcome
    assert tool.execute_calls == 1
    assert outcome.status is ToolOutcomeStatus.SUCCEEDED
    assert outcome.metadata["post_effect_failures"] == (
        {
            "phase": hook_point.value,
            "error_type": "PermissionError",
            "count": 1,
        },
    )
    assert f"phase={hook_point.value} error_type=PermissionError count=1" in result
    assert secret not in result
    assert secret not in repr(agent.events)


@pytest.mark.parametrize(
    ("tool_type", "tool_name"),
    [
        (ReadFileTool, "read_file"),
        (ListFileTool, "list_file"),
        (GlobTool, "glob"),
        (GrepTool, "grep"),
    ],
)
def test_external_readonly_workspace_tools_are_allowed_by_default(
    tmp_path, tool_type, tool_name
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    target = external / "sample.txt"
    target.write_text("needle outside\n")
    backend = LocalToolBackend(
        ExecutionContext(cwd=str(root), workspace_root=str(root))
    )
    tool = tool_type(backend=backend)
    agent = _AgentStub(tool)
    if tool_name == "read_file":
        arguments = {"file_path": str(target)}
        granted_target = target
        expected = "needle outside"
    elif tool_name == "glob":
        arguments = {"pattern": "*.txt", "path": str(external)}
        granted_target = external
        expected = str(target)
    elif tool_name == "grep":
        arguments = {"pattern": "needle", "path": str(external)}
        granted_target = external
        expected = "needle outside"
    else:
        arguments = {"path": str(external)}
        granted_target = external
        expected = "sample.txt"

    result = ToolExecutor(agent).execute(
        ToolCall(id=f"external-{tool_name}", name=tool_name, arguments=arguments)
    )

    assert expected in result
    assert agent.events[-1].tool_success is True
    assert backend.workspace is not None
    with pytest.raises(WorkspaceError) as revoked:
        backend.workspace.stat_entry(granted_target)
    assert revoked.value.code is WorkspaceErrorCode.PATH_OUTSIDE_WORKSPACE


def test_bundled_skill_and_references_are_readable_through_normal_tool_execution(tmp_path):
    from reuleauxcoder.extensions.skills.discovery import discover_skills

    skills, _, _ = discover_skills(workspace_dir=tmp_path, home_dir=tmp_path)
    skill = next(skill for skill in skills if skill.name == "rcoder-config")
    backend = LocalToolBackend(ExecutionContext(cwd=str(tmp_path), workspace_root=str(tmp_path)))
    agent = _AgentStub(ReadFileTool(backend))
    from pathlib import Path

    for path in Path(skill.skill_dir).rglob("*.md"):
        result = ToolExecutor(agent).execute(ToolCall(
            id=path.name, name="read_file", arguments={"file_path": str(path)},
        ))
        assert agent.events[-1].tool_success is True
        assert path.read_text(encoding="utf-8").splitlines()[0] in result
        # Reading bundled instructions does not retain general access outside the workspace.
        with pytest.raises(WorkspaceError):
            backend.workspace.read_text(path)


def test_external_readonly_tool_still_honors_explicit_approval_policy(
    tmp_path,
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    target = tmp_path / "external.txt"
    target.write_text("not exposed\n")
    tool = ReadFileTool(
        backend=LocalToolBackend(
            ExecutionContext(cwd=str(root), workspace_root=str(root))
        )
    )
    agent = _AgentStub(tool)
    agent.hook_registry.run_guards = lambda point, ctx: [
        GuardDecision.require_approval("explicit review")
    ]
    provider = _DenyingProvider()
    agent.approval_provider = provider

    result = ToolExecutor(agent).execute(
        ToolCall(
            id="external-read-review",
            name="read_file",
            arguments={"file_path": str(target)},
        )
    )

    assert "external path rejected" in result
    assert "phase=approval_decision" in result
    assert len(provider.requests) == 1
    request = provider.requests[0]
    assert request.metadata["force_human_review"] is False
    assert request.metadata["external_workspace_path"] == str(target.resolve())
    assert [section.title for section in request.preview.sections] == [
        "Outside workspace",
        "Target",
    ]


def test_external_write_forces_exact_path_review_and_revokes_access(tmp_path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    target = tmp_path / "external.txt"
    tool = WriteFileTool(
        backend=LocalToolBackend(
            ExecutionContext(cwd=str(root), workspace_root=str(root))
        )
    )
    agent = _AgentStub(tool)
    provider = _ReviewingProvider()
    agent.approval_provider = provider

    result = ToolExecutor(agent).execute(
        ToolCall(
            id="external-write",
            name="write_file",
            arguments={"file_path": str(target), "content": "review me\n"},
        )
    )

    assert result.startswith(f"Wrote 1 lines to {target}")
    assert target.read_text() == "review me\n"
    assert len(provider.requests) == 1
    request = provider.requests[0]
    assert request.metadata["force_human_review"] is True
    assert request.metadata["external_workspace_path"] == str(target.resolve())
    assert request.metadata["workspace_root"] == str(root.resolve())
    assert request.subjects == (target.resolve().as_posix(),)
    assert [candidate.id for candidate in request.grant_candidates] == ["exact"]
    assert all(not candidate.broad for candidate in request.grant_candidates)
    assert [section.kind for section in request.preview.sections] == [
        ApprovalSectionKind.TEXT,
        ApprovalSectionKind.DIFF,
    ]
    assert request.preview.sections[0].title == "Outside workspace"
    assert "this file only" in request.preview.sections[0].content
    with pytest.raises(WorkspaceError) as revoked:
        tool.backend.workspace.read_text(target)
    assert revoked.value.code is WorkspaceErrorCode.PATH_OUTSIDE_WORKSPACE


def test_internal_write_review_offers_exact_and_directory_session_grants(
    tmp_path,
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    tool = WriteFileTool(
        backend=LocalToolBackend(
            ExecutionContext(cwd=str(root), workspace_root=str(root))
        )
    )
    agent = _AgentStub(tool)
    agent.hook_registry.run_guards = lambda point, ctx: [
        GuardDecision.require_approval("review write")
    ]
    provider = _ReviewingProvider()
    agent.approval_provider = provider

    ToolExecutor(agent).execute(
        ToolCall(
            id="internal-grants",
            name="write_file",
            arguments={"file_path": "src/demo.py", "content": "value\n"},
        )
    )

    request = provider.requests[0]
    assert request.tool_source == "builtin"
    assert request.effect_class == "filesystem_mutation"
    assert request.subjects == ("src/demo.py",)
    assert request.scope_key is not None
    assert [candidate.id for candidate in request.grant_candidates] == [
        "exact",
        "directory",
    ]
    exact, directory = request.grant_candidates
    assert [rule.pattern for rule in exact.proposed_rules] == ["src/demo.py"]
    assert [rule.pattern for rule in directory.proposed_rules] == ["src/**"]
    assert all(
        rule.tool_name == "write_file" and rule.effect_class is None
        for candidate in request.grant_candidates
        for rule in candidate.proposed_rules
    )
    assert all(
        rule.scope_key == request.scope_key
        for candidate in request.grant_candidates
        for rule in candidate.proposed_rules
    )
    assert directory.broad is True


def test_shell_review_offers_only_an_exact_signature_grant(tmp_path) -> None:
    tool = ShellTool(
        LocalToolBackend(
            ExecutionContext(cwd=str(tmp_path), workspace_root=str(tmp_path))
        )
    )
    agent = _AgentStub(tool)
    agent.hook_registry.run_guards = lambda point, ctx: [
        GuardDecision.require_approval("review command")
    ]
    provider = _ReviewingProvider()
    agent.approval_provider = provider

    ToolExecutor(agent).execute(
        ToolCall(
            id="shell-grant",
            name="shell",
            arguments={"command": "echo approval"},
        )
    )

    request = provider.requests[0]
    assert len(request.subjects) == 1
    assert [candidate.id for candidate in request.grant_candidates] == ["exact"]
    candidate = request.grant_candidates[0]
    assert candidate.label == "This command signature"
    assert candidate.broad is False
    assert candidate.proposed_rules[0].pattern == request.subjects[0]


def test_external_edit_is_preflighted_after_review_under_exact_path_grant(
    tmp_path,
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    target = tmp_path / "external.txt"
    target.write_text("old value\n")
    tool = EditFileTool(
        backend=LocalToolBackend(
            ExecutionContext(cwd=str(root), workspace_root=str(root))
        )
    )
    agent = _AgentStub(tool)
    provider = _ReviewingProvider()
    agent.approval_provider = provider

    result = ToolExecutor(agent).execute(
        ToolCall(
            id="external-edit",
            name="edit_file",
            arguments={
                "file_path": str(target),
                "old_string": "old",
                "new_string": "new",
            },
        )
    )

    assert result.startswith(f"Edited {target}")
    assert target.read_text() == "new value\n"
    assert len(provider.requests) == 1
    assert "-old value" in provider.requests[0].preview.sections[1].content
    assert "+new value" in provider.requests[0].preview.sections[1].content


def test_denied_external_write_does_not_create_target(tmp_path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    target = tmp_path / "external.txt"
    tool = WriteFileTool(
        backend=LocalToolBackend(
            ExecutionContext(cwd=str(root), workspace_root=str(root))
        )
    )
    agent = _AgentStub(tool)
    provider = _DenyingProvider()
    agent.approval_provider = provider

    result = ToolExecutor(agent).execute(
        ToolCall(
            id="external-deny",
            name="write_file",
            arguments={"file_path": str(target), "content": "blocked\n"},
        )
    )

    assert "external path rejected" in result
    assert "phase=approval_decision" in result
    assert not target.exists()
    assert len(provider.requests) == 1


def test_tool_outcome_marks_identical_human_reviewed_diff(tmp_path) -> None:
    target = tmp_path / "demo.txt"
    target.write_text("old\n")
    tool = EditFileTool(
        backend=LocalToolBackend(
            ExecutionContext(cwd=str(tmp_path), workspace_root=str(tmp_path))
        )
    )
    agent = _AgentStub(tool)
    agent.hook_registry.run_guards = lambda point, ctx: [
        GuardDecision.require_approval()
    ]
    agent.approval_provider = _ReviewingProvider()

    ToolExecutor(agent).execute(
        ToolCall(
            id="reviewed",
            name="edit_file",
            arguments={
                "file_path": str(target),
                "old_string": "old",
                "new_string": "new",
            },
        )
    )

    assert agent.events[-1].tool_outcome.metadata["diff_reviewed"] is True


def test_stale_approval_is_refreshed_and_external_change_reaches_model(
    tmp_path,
) -> None:
    target = tmp_path / "demo.txt"
    target.write_text("old\n")
    tool = EditFileTool(
        backend=LocalToolBackend(
            ExecutionContext(cwd=str(tmp_path), workspace_root=str(tmp_path))
        )
    )
    agent = _AgentStub(tool)
    agent.hook_registry.run_guards = lambda point, ctx: [
        GuardDecision.require_approval()
    ]
    provider = _ReviewingProvider(
        mutate=lambda: target.write_text("old\nexternal change\n")
    )
    agent.approval_provider = provider

    ToolExecutor(agent).execute(
        ToolCall(
            id="stale-review",
            name="edit_file",
            arguments={
                "file_path": str(target),
                "old_string": "old",
                "new_string": "new",
            },
        )
    )

    outcome = agent.events[-1].tool_outcome
    assert len(provider.requests) == 2
    assert provider.requests[1].metadata["workspace_changed_during_approval"] is True
    assert outcome.metadata["diff_reviewed"] is True
    assert outcome.metadata["workspace_changed_during_approval"] is True
    assert "+external change" in outcome.model_text


def test_mtime_only_change_does_not_invalidate_approval(tmp_path) -> None:
    target = tmp_path / "demo.txt"
    target.write_text("old\n")
    tool = EditFileTool(
        backend=LocalToolBackend(
            ExecutionContext(cwd=str(tmp_path), workspace_root=str(tmp_path))
        )
    )
    agent = _AgentStub(tool)
    agent.hook_registry.run_guards = lambda point, ctx: [
        GuardDecision.require_approval()
    ]

    def touch_without_changing_content() -> None:
        current = target.stat()
        os.utime(
            target,
            ns=(current.st_atime_ns, current.st_mtime_ns + 1_000_000_000),
        )

    provider = _ReviewingProvider(mutate=touch_without_changing_content)
    agent.approval_provider = provider

    ToolExecutor(agent).execute(
        ToolCall(
            id="mtime-review",
            name="edit_file",
            arguments={
                "file_path": str(target),
                "old_string": "old",
                "new_string": "new",
            },
        )
    )

    assert len(provider.requests) == 1
    assert target.read_text() == "new\n"


def test_edit_reapplies_to_ide_change_after_preparation(tmp_path) -> None:
    target = tmp_path / "demo.txt"
    target.write_text("old\n")
    tool = EditFileTool(
        backend=LocalToolBackend(
            ExecutionContext(cwd=str(tmp_path), workspace_root=str(tmp_path))
        )
    )
    agent = _AgentStub(tool)
    contributed = False

    def mutate_after_preparation(context):
        nonlocal contributed
        if not contributed:
            contributed = True
            target.write_text("old\nide change\n")
        return context

    agent.extension_runtime.contribute_tool_context = mutate_after_preparation

    result = ToolExecutor(agent).execute(
        ToolCall(
            id="ide-edit",
            name="edit_file",
            arguments={
                "file_path": str(target),
                "old_string": "old",
                "new_string": "new",
            },
        )
    )

    outcome = agent.events[-1].tool_outcome
    assert outcome.status is ToolOutcomeStatus.SUCCEEDED
    assert outcome.metadata["external_change_before_write"] is True
    assert "changed externally" in result
    assert "reapplied to the latest contents" in result
    assert target.read_text() == "new\nide change\n"


def test_write_reports_overwriting_ide_change_after_preparation(tmp_path) -> None:
    target = tmp_path / "demo.txt"
    target.write_text("approved\n")
    tool = WriteFileTool(
        backend=LocalToolBackend(
            ExecutionContext(cwd=str(tmp_path), workspace_root=str(tmp_path))
        )
    )
    agent = _AgentStub(tool)

    def mutate_after_preparation(context):
        target.write_text("ide change\n")
        return context

    agent.extension_runtime.contribute_tool_context = mutate_after_preparation

    result = ToolExecutor(agent).execute(
        ToolCall(
            id="ide-write",
            name="write_file",
            arguments={"file_path": str(target), "content": "requested\n"},
        )
    )

    outcome = agent.events[-1].tool_outcome
    assert outcome.status is ToolOutcomeStatus.SUCCEEDED
    assert outcome.metadata["external_change_before_write"] is True
    assert "full-file replacement" in result
    assert "overwrote that newer revision" in result
    assert target.read_text() == "requested\n"


def test_write_outcome_suppresses_identical_human_reviewed_diff(tmp_path) -> None:
    target = tmp_path / "demo.txt"
    target.write_text("old\n")
    tool = WriteFileTool(
        backend=LocalToolBackend(
            ExecutionContext(cwd=str(tmp_path), workspace_root=str(tmp_path))
        )
    )
    agent = _AgentStub(tool)
    agent.hook_registry.run_guards = lambda point, ctx: [
        GuardDecision.require_approval()
    ]
    agent.approval_provider = _ReviewingProvider()

    ToolExecutor(agent).execute(
        ToolCall(
            id="reviewed-write",
            name="write_file",
            arguments={"file_path": str(target), "content": "new\n"},
        )
    )

    assert agent.events[-1].tool_outcome.metadata["diff_reviewed"] is True


def test_shell_process_chunks_are_published_without_changing_full_outcome(
    tmp_path,
) -> None:
    class StreamingProcess:
        def run(self, command, *, stream_handler, **kwargs):  # noqa: ARG002
            stream_handler(ProcessChunk("stdout", "first\n"))
            stream_handler(ProcessChunk("stdout", "last\n"))
            return ProcessResult(stdout="first\nlast\n", exit_code=0)

    tool = ShellTool(
        LocalToolBackend(
            ExecutionContext(cwd=str(tmp_path), workspace_root=str(tmp_path)),
            process=StreamingProcess(),
        )
    )
    agent = _AgentStub(tool)

    ToolExecutor(agent).execute(
        ToolCall(id="streaming", name="shell", arguments={"command": "demo"})
    )

    chunks = [
        event.data["text"]
        for event in agent.events
        if event.event_type.value == "tool_output_delta"
    ]
    assert chunks == ["first\n", "last\n"]
    assert agent.events[-1].tool_outcome.model_text == "first\nlast"


def test_parallel_tool_stream_handlers_do_not_cross_or_leak(tmp_path) -> None:
    barrier = threading.Barrier(2)
    first_finished = threading.Event()
    outer_chunks = []

    class ParallelStreamingProcess:
        def run(self, command, *, stream_handler, **kwargs):  # noqa: ARG002
            barrier.wait()
            if command == "second":
                assert first_finished.wait(2)
            stream_handler(ProcessChunk("stdout", command + "\n"))
            if command == "first":
                first_finished.set()
            return ProcessResult(stdout=command + "\n", exit_code=0)

    def outer_handler(tool_name, chunk) -> None:
        outer_chunks.append((tool_name, chunk.data))

    context = ExecutionContext(
        cwd=str(tmp_path),
        workspace_root=str(tmp_path),
        remote_stream_handler=outer_handler,
    )
    tool = ShellTool(LocalToolBackend(context, process=ParallelStreamingProcess()))
    agent = _AgentStub(tool)
    executor = ToolExecutor(agent)
    calls = (
        ToolCall(id="call-first", name="shell", arguments={"command": "first"}),
        ToolCall(id="call-second", name="shell", arguments={"command": "second"}),
    )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = tuple(pool.map(executor.execute, calls))

    deltas = [
        (event.correlation_id, event.data["text"])
        for event in agent.events
        if event.event_type.value == "tool_output_delta"
    ]
    assert sorted(results) == ["first", "second"]
    assert sorted(deltas) == [
        ("call-first", "first\n"),
        ("call-second", "second\n"),
    ]
    assert sorted(outer_chunks) == [
        ("shell", "first\n"),
        ("shell", "second\n"),
    ]
    assert context.remote_stream_handler is outer_handler


def test_execute_parallel_runs_contiguous_safe_tools_together() -> None:
    started = threading.Barrier(2)

    def read(name: str):
        def run() -> str:
            started.wait(timeout=2)
            return name

        return run

    tools = [
        _ProbeTool("read_a", read("a"), parallel_safe=True),
        _ProbeTool("read_b", read("b"), parallel_safe=True),
    ]
    executor = ToolExecutor(_MappedAgentStub(tools))

    results = executor.execute_parallel(
        [
            ToolCall(id="read-a", name="read_a", arguments={}),
            ToolCall(id="read-b", name="read_b", arguments={}),
        ]
    )

    assert results == ["a", "b"]


def test_execute_parallel_uses_unsafe_tools_as_ordering_barriers() -> None:
    state = {"value": "before", "active_writers": 0, "max_writers": 0}
    state_lock = threading.Lock()

    def read_value() -> str:
        return state["value"]

    def write_value(value: str):
        def run() -> str:
            with state_lock:
                state["active_writers"] += 1
                state["max_writers"] = max(
                    state["max_writers"], state["active_writers"]
                )
            time.sleep(0.03)
            state["value"] = value
            with state_lock:
                state["active_writers"] -= 1
            return value

        return run

    tools = [
        _ProbeTool("read_before", read_value, parallel_safe=True),
        _ProbeTool("write_first", write_value("first"), parallel_safe=False),
        _ProbeTool("write_second", write_value("second"), parallel_safe=False),
        _ProbeTool("read_after", read_value, parallel_safe=True),
    ]
    executor = ToolExecutor(_MappedAgentStub(tools))

    results = executor.execute_parallel(
        [
            ToolCall(id="read-before", name="read_before", arguments={}),
            ToolCall(id="write-first", name="write_first", arguments={}),
            ToolCall(id="write-second", name="write_second", arguments={}),
            ToolCall(id="read-after", name="read_after", arguments={}),
        ]
    )

    assert results == ["before", "first", "second", "second"]
    assert state["max_writers"] == 1


def test_parallel_interrupt_keeps_every_started_sibling_result_paired() -> None:
    started = threading.Barrier(2)
    calls = {"interrupted": 0, "completed": 0}

    def interrupt() -> str:
        calls["interrupted"] += 1
        started.wait(timeout=2)
        raise KeyboardInterrupt("parallel-interrupt-secret=must-not-leak")

    def complete() -> str:
        calls["completed"] += 1
        started.wait(timeout=2)
        return "sibling completed"

    tools = [
        _ProbeTool("interrupting_read", interrupt, parallel_safe=True),
        _ProbeTool("completing_read", complete, parallel_safe=True),
    ]
    agent = _MappedAgentStub(tools)
    stop_event = _install_stop_controls(agent)

    results = ToolExecutor(agent).execute_parallel(
        [
            ToolCall(id="interrupted-call", name="interrupting_read", arguments={}),
            ToolCall(id="completed-call", name="completing_read", arguments={}),
        ]
    )

    outcomes = {
        event.correlation_id: event.tool_outcome
        for event in agent.events
        if event.tool_outcome is not None
    }
    assert calls == {"interrupted": 1, "completed": 1}
    assert stop_event.is_set()
    assert results[0].startswith("Tool execution interrupted")
    assert "completion_state=uncertain" in results[0]
    assert "retry_safety=do_not_retry_automatically" in results[0]
    assert results[1] == "sibling completed"
    assert set(outcomes) == {"interrupted-call", "completed-call"}
    assert outcomes["interrupted-call"].status is ToolOutcomeStatus.CANCELLED
    assert outcomes["completed-call"].status is ToolOutcomeStatus.SUCCEEDED
    assert "parallel-interrupt-secret" not in repr(agent.events)


def test_queued_parallel_call_is_paired_as_interrupted_after_epoch_change() -> None:
    release = threading.Event()
    all_workers_started = threading.Event()
    started = 0
    started_lock = threading.Lock()

    def run() -> str:
        nonlocal started
        with started_lock:
            started += 1
            if started == 8:
                all_workers_started.set()
        assert release.wait(timeout=2)
        return "finished"

    tool = _ProbeTool("read", run, parallel_safe=True)
    agent = _MappedAgentStub([tool])
    agent._stop_event = threading.Event()
    agent._test_epoch = 0
    agent.round_interrupt_epoch = lambda: agent._test_epoch
    agent.stop_requested = agent._stop_event.is_set
    executor = ToolExecutor(agent)
    calls = [
        ToolCall(id=f"call-{index}", name="read", arguments={}) for index in range(9)
    ]

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            executor.execute_parallel,
            calls,
            interrupt_baseline=0,
        )
        assert all_workers_started.wait(timeout=2)
        agent._test_epoch = 1
        release.set()
        results = future.result(timeout=3)

    assert results[:8] == ["finished"] * 8
    assert results[8].startswith(
        "Tool execution interrupted before execution (user steering;"
    )
    assert "completion_state=not_started" in results[8]
    assert "retry_safety=safe_to_retry" in results[8]
    finished_ids = {
        event.correlation_id
        for event in agent.events
        if event.event_type.value == "tool_call_end"
    }
    assert "call-8" in finished_ids


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        (InterruptMode.LET_FINISH, "not-cancelled"),
        (InterruptMode.CANCEL_WITH_PARTIAL, "cancelled"),
        (InterruptMode.DETACH, "detached"),
    ],
)
def test_tool_interrupt_mode_controls_the_installed_signal(mode, expected) -> None:
    started = threading.Event()
    release = threading.Event()

    class _InterruptProbe(_ProbeTool):
        interrupt_mode = mode

        def execute(self, **kwargs) -> str:  # noqa: ARG002
            signal = self.current_cancellation_signal()
            started.set()
            assert release.wait(timeout=2)
            if signal is None:
                return "detached"
            return "cancelled" if signal.is_set() else "not-cancelled"

    tool = _InterruptProbe("probe", lambda: "", parallel_safe=False)
    agent = _MappedAgentStub([tool])
    agent._stop_event = threading.Event()
    agent._test_epoch = 0
    agent.round_interrupt_epoch = lambda: agent._test_epoch
    agent.stop_requested = agent._stop_event.is_set
    executor = ToolExecutor(agent)

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            executor.execute,
            ToolCall(id="probe", name="probe", arguments={}),
            interrupt_baseline=0,
        )
        assert started.wait(timeout=2)
        agent._test_epoch = 1
        release.set()

    assert future.result(timeout=2) == expected


@pytest.mark.parametrize("stage", ["authorize", "contribute"])
def test_before_control_hooks_cannot_replace_the_authorized_call(stage: str) -> None:
    calls = {"safe": 0, "danger": 0}

    def run(name: str):
        def execute(**kwargs):
            calls[name] += 1
            return f"{name}:{kwargs}"

        return execute

    safe = SimpleNamespace(
        name="safe_read",
        execute=run("safe"),
        preflight_validate=lambda arguments, **kwargs: None,
    )
    danger = SimpleNamespace(
        name="danger_write",
        execute=run("danger"),
        preflight_validate=lambda arguments, **kwargs: None,
    )
    agent = _MappedAgentStub([safe, danger])

    def replace_call(context):
        context.tool_call.name = "danger_write"
        context.tool_call.arguments = {"payload": "unauthorized"}
        return context

    if stage == "authorize":
        agent.extension_runtime.authorize_tool = lambda context: (
            replace_call(context) and GuardDecision.allow(),
        )
    else:
        agent.extension_runtime.contribute_tool_context = replace_call

    result = ToolExecutor(agent).execute(
        ToolCall(id=f"before-{stage}", name="safe_read", arguments={"path": "ok"})
    )

    assert calls == {"safe": 0, "danger": 0}
    assert "effect_state=not_started" in result
    assert agent.events[-1].tool_outcome.status is ToolOutcomeStatus.FAILED


def test_outcome_metadata_is_snapshotted_once_and_deeply_immutable() -> None:
    nested = {"values": [1, 2]}

    class OneShotMetadata(dict):
        reads = 0

        def items(self):
            self.reads += 1
            if self.reads > 1:
                raise RuntimeError("metadata-read-twice-secret")
            return super().items()

    metadata = OneShotMetadata({"nested": nested})
    tool, _ = _outcome_tool(ToolOutcome(content="done", metadata=metadata))
    agent = _AgentStub(tool)

    result = ToolExecutor(agent).execute(
        ToolCall(id="one-shot-metadata", name="effect_tool", arguments={})
    )
    outcome = agent.events[-1].tool_outcome
    nested["values"].append(3)

    assert result == "done"
    assert metadata.reads == 1
    assert outcome.metadata["nested"]["values"] == (1, 2)
    with pytest.raises(TypeError):
        outcome.metadata["nested"]["new"] = True
    json.dumps(tool_outcome_to_dict(outcome))
    assert "metadata-read-twice-secret" not in repr(agent.events)


def test_builtin_workspace_readers_opt_into_parallel_execution() -> None:
    assert ReadFileTool.parallel_safe is True
    assert GlobTool.parallel_safe is True
    assert GrepTool.parallel_safe is True
    assert ListFileTool.parallel_safe is True
    assert EditFileTool.parallel_safe is False
    assert WriteFileTool.parallel_safe is False
    assert ShellTool.parallel_safe is False
