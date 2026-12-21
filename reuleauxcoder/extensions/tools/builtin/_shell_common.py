"""Agent bindings and process outcomes shared by the shell tools."""

from __future__ import annotations

import json
import threading
from typing import Any

from reuleauxcoder.domain.agent.tool_outcome import (
    ToolErrorKind,
    ToolOutcome,
    ToolOutcomeStatus,
    ToolRetentionHint,
    ToolRetentionStrategy,
)
from reuleauxcoder.domain.process import (
    ProcessSnapshot,
    ProcessState,
)
from reuleauxcoder.domain.process_manager import ProcessManager
from reuleauxcoder.extensions.tools.backend import LocalToolBackend, ToolBackend
from reuleauxcoder.extensions.tools.base import (
    InterruptMode,
    Tool,
)

_DEFAULT_RUNTIME_TIMEOUT_SECONDS = 0
_DEFAULT_INITIAL_YIELD_MS = 5_000
_DEFAULT_POLL_WAIT_MS = 5_000
_MODEL_OUTPUT_BYTES_PER_STREAM = 64 * 1024


class _BoundProcessTool(Tool):
    """Common agent/process-manager binding without changing Tool's core layer."""

    interrupt_mode = InterruptMode.CANCEL_WITH_PARTIAL

    def __init__(self, backend: ToolBackend | None = None) -> None:
        super().__init__(backend or LocalToolBackend())
        self._agent: Any = None
        self._execution = threading.local()

    def bind_agent(self, agent: Any) -> None:
        self._agent = agent

    def bind_execution(self, *, tool_call_id: str, session_generation: int) -> None:
        self._execution.tool_call_id = tool_call_id
        self._execution.session_generation = session_generation

    @property
    def _manager(self) -> ProcessManager | None:
        manager = getattr(self._agent, "process_manager", None)
        return manager if isinstance(manager, ProcessManager) else None

    def _identity(self) -> tuple[str, str | None, int, str | None]:
        if self._agent is None:
            raise RuntimeError("shell tool is not bound to an agent")
        generation = getattr(
            self._execution,
            "session_generation",
            self._agent.session_generation,
        )
        return (
            str(self._agent.agent_id),
            self._agent.current_session_id,
            int(generation),
            self._agent._current_turn_id,
        )

    def _consumer(self) -> str:
        agent_id, _, _, _ = self._identity()
        return f"model:{agent_id}"


def _snapshot_dict(snapshot: ProcessSnapshot) -> dict[str, object]:
    return {
        "session_id": snapshot.session_id,
        "state": snapshot.state.value,
        "stream_mode": snapshot.stream_mode.value,
        "backend": snapshot.backend,
        "stdout": snapshot.stdout,
        "stderr": snapshot.stderr,
        "exit_code": snapshot.exit_code,
        "termination_reason": snapshot.termination_reason,
        "elapsed_seconds": round(snapshot.elapsed_seconds, 3),
        "runtime_timeout_seconds": snapshot.runtime_timeout_seconds,
        "output_truncated": snapshot.output_truncated,
        "output_decode_replaced": snapshot.output_decode_replaced,
    }


def _outcome_from_snapshot(
    snapshot: ProcessSnapshot,
    *,
    duration: float,
    operation_error: str | None = None,
    call_cancelled: bool = False,
    operation_succeeded: bool = False,
    operation_executed: bool = True,
    operation_confirmed: bool | None = None,
) -> ToolOutcome:
    facts = _snapshot_dict(snapshot)
    if operation_confirmed is None:
        operation_confirmed = (
            not operation_executed or snapshot.state is not ProcessState.UNKNOWN
        )
    if call_cancelled:
        status = ToolOutcomeStatus.CANCELLED
        error_kind = ToolErrorKind.INTERRUPTED
    elif operation_error is not None:
        status = ToolOutcomeStatus.FAILED
        error_kind = ToolErrorKind.EXECUTION
    elif operation_succeeded:
        status = ToolOutcomeStatus.SUCCEEDED
        error_kind = None
    elif snapshot.termination_reason == "timeout":
        status = ToolOutcomeStatus.TIMED_OUT
        error_kind = ToolErrorKind.INTERRUPTED
    elif snapshot.state is ProcessState.UNKNOWN:
        status = ToolOutcomeStatus.FAILED
        error_kind = ToolErrorKind.EXECUTION
    elif snapshot.state is ProcessState.EXITED and snapshot.exit_code not in {None, 0}:
        status = ToolOutcomeStatus.FAILED
        error_kind = ToolErrorKind.EXECUTION
    else:
        status = ToolOutcomeStatus.SUCCEEDED
        error_kind = None

    projection: dict[str, object] = {
        "executed": operation_executed,
        "confirmed": operation_confirmed,
        "process_snapshot": facts,
        "output_trust": {
            "stdout": "untrusted_process_output",
            "stderr": "untrusted_process_output",
        },
    }
    if operation_error is not None:
        projection["operation_error"] = operation_error
    model_content = json.dumps(projection, ensure_ascii=False, indent=2)
    if snapshot.state is ProcessState.RUNNING:
        summary = (
            f"Process {snapshot.session_id} running · "
            f"{_format_duration(snapshot.elapsed_seconds)}"
        )
    elif snapshot.state is ProcessState.UNKNOWN:
        summary = f"Process {snapshot.session_id} state unknown"
    else:
        summary = f"Process {snapshot.session_id} exited" + (
            f" with code {snapshot.exit_code}" if snapshot.exit_code is not None else ""
        )
    return ToolOutcome(
        status=status,
        summary=summary,
        stdout=snapshot.stdout,
        stderr=snapshot.stderr,
        exit_code=snapshot.exit_code,
        duration_seconds=duration,
        error_kind=error_kind,
        model_content=model_content,
        metadata={"process_snapshot": facts},
        retention_hint=ToolRetentionHint(strategy=ToolRetentionStrategy.TAIL),
    )


def _boundary_failure(
    message: str,
    *,
    code: str,
    error_kind: ToolErrorKind = ToolErrorKind.EXECUTION,
    duration: float | None = None,
) -> ToolOutcome:
    return ToolOutcome(
        status=ToolOutcomeStatus.FAILED,
        summary="Shell operation was not executed",
        content=message,
        model_content=json.dumps(
            {
                "executed": False,
                "confirmed": True,
                "rejection": {
                    "code": code,
                    "message": message,
                },
            },
            ensure_ascii=False,
            indent=2,
        ),
        duration_seconds=duration,
        error_kind=error_kind,
        metadata={"preflight_code": code},
    )


def _format_duration(seconds: float) -> str:
    if seconds < 0.01:
        return "<0.01s"
    if seconds < 10:
        return f"{seconds:.2f}s"
    return f"{seconds:.1f}s"
