"""Build a scoped child agent and run its isolated worker."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
import threading
import time
import uuid
from typing import Callable, cast

from reuleauxcoder.domain.agent.events import AgentEvent
from reuleauxcoder.domain.config.models import resolve_context_strategies
from reuleauxcoder.extensions.subagent.context import project_parent_context
from reuleauxcoder.extensions.subagent.isolation import create_worktree
from reuleauxcoder.extensions.subagent.models import (
    SubagentResult,
    SubagentTranscriptStore,
)
from reuleauxcoder.extensions.subagent.result_projection import (
    ResultSnapshot,
    _normalize_subagent_terminal_status,
    build_delegated_prompt,
    project_result,
)
from reuleauxcoder.extensions.subagent.scoped_tools import materialize_subagent_tool
from reuleauxcoder.extensions.subagent.worker_protocol import WorkerSpec, WorkerToolSpec
from reuleauxcoder.extensions.subagent.worker_runtime import (
    ParentToolBroker,
    WorkerExecutionResult,
    run_isolated_worker,
)
from reuleauxcoder.infrastructure.platform import get_platform_info
from reuleauxcoder.services.llm.factory import llm_runtime_kwargs


def _resolve_subagent_settings(parent_agent, route: str | None):
    config = getattr(parent_agent, "runtime_config", None)
    if config is None:
        return parent_agent.llm, None
    profiles = getattr(config, "model_profiles", {}) or {}
    normalized = (route or "").strip().lower()
    if normalized == "main":
        profile_name = (
            getattr(config, "active_main_model_profile", None)
            or getattr(config, "active_model_profile", None)
            or getattr(config, "active_sub_model_profile", None)
        )
    else:
        profile_name = (
            getattr(config, "active_sub_model_profile", None)
            or getattr(config, "active_main_model_profile", None)
            or getattr(config, "active_model_profile", None)
        )
    profile = profiles.get(profile_name) if profile_name else None
    return (profile, profile_name) if profile is not None else (parent_agent.llm, None)


def _subagent_llm_kwargs(parent_agent, route: str | None) -> dict:
    settings, _profile_name = _resolve_subagent_settings(parent_agent, route)
    kwargs = llm_runtime_kwargs(
        settings,
        debug_trace=getattr(parent_agent.llm, "debug_trace", False),
    )
    for field in ("reasoning_effort_values", "reasoning_effort_param"):
        if hasattr(settings, field):
            kwargs[field] = getattr(settings, field)
    return kwargs


def _subagent_context_settings(
    parent_agent, route: str | None
) -> tuple[int, dict[str, bool]]:
    settings, _profile_name = _resolve_subagent_settings(parent_agent, route)
    max_context_tokens = int(
        getattr(settings, "max_context_tokens", parent_agent.context.max_tokens)
    )
    config = getattr(parent_agent, "runtime_config", None)
    context_config = getattr(config, "context", None)
    if context_config is None:
        return max_context_tokens, parent_agent.context.automatic_strategy_settings
    return max_context_tokens, resolve_context_strategies(
        context_config,
        getattr(settings, "context", None),
    )


def _filter_subagent_tools(parent_agent, mode: str):
    from reuleauxcoder.extensions.tools.builtin.control import (
        ReportProgressTool,
        ReportToParentTool,
        RequestGuidanceTool,
    )

    mode_allowlist = {
        "explore": {
            "read_file",
            "list_file",
            "glob",
            "grep",
            "lsp",
            "lsp_status",
            "lsp_diagnostics",
        },
        "execute": {
            "read_file",
            "list_file",
            "glob",
            "grep",
            "lsp",
            "lsp_status",
            "lsp_diagnostics",
            "edit_file",
            "write_file",
            "shell",
            "shell_session",
        },
        "verify": {
            "read_file",
            "list_file",
            "glob",
            "grep",
            "lsp",
            "lsp_status",
            "lsp_diagnostics",
            "shell",
            "shell_session",
        },
    }
    allowed = mode_allowlist[mode]
    allowed.update({"report_progress", "report_to_parent", "request_guidance"})
    selected = [tool for tool in parent_agent.tools if tool.name in allowed]
    present = {tool.name for tool in selected}
    for control_type in (ReportProgressTool, ReportToParentTool, RequestGuidanceTool):
        if control_type.name not in present:
            selected.append(control_type())
    from reuleauxcoder.extensions.tools.base import Tool

    scoped: list[Tool] = [materialize_subagent_tool(tool) for tool in selected]
    return scoped


def run_subagent_task(
    *,
    manager,
    parent_agent,
    task: str,
    mode: str,
    max_rounds: int,
    timeout_seconds: int,
    model_profile_name: str | None = None,
    cancel_event: threading.Event | None = None,
    job_id: str | None = None,
    goal_id: str | None = None,
    context_mode: str = "recent",
    depth: int = 1,
    worktree: bool = False,
    resume_reference: str | None = None,
    resume_directives: tuple[str, ...] = (),
    initial_prompt_tokens: int = 0,
    initial_completion_tokens: int = 0,
    initial_tool_calls: int = 0,
    initial_model_calls: int = 0,
    worker_generation: int = 1,
    cancellation_epoch: int = 0,
    max_tool_calls: int | None = 80,
    max_tokens: int | None = None,
    working_directory: str | None = None,
    llm_kwargs_fn: Callable[..., dict] = _subagent_llm_kwargs,
    isolated_worker_runner: Callable[..., WorkerExecutionResult] = run_isolated_worker,
) -> SubagentResult:
    """Run one child with the manager's validated mode and execution limits."""
    from reuleauxcoder.domain.agent.agent import Agent
    from reuleauxcoder.extensions.subagent.approval import (
        build_subagent_approval_provider,
    )

    lease = None
    sub_tools = _filter_subagent_tools(parent_agent, mode)
    if worktree:
        if mode != "execute":
            raise ValueError("worktree isolation is only supported for execute mode")
        if not job_id:
            raise ValueError("worktree isolation requires a tracked job id")
        root = getattr(parent_agent, "runtime_working_directory", None) or Path.cwd()
        lease = create_worktree(root, job_id)
        _retarget_tools(sub_tools, lease.path)
    elif working_directory:
        _retarget_tools(sub_tools, Path(working_directory))
    child_agent_id = f"sa_{job_id or uuid.uuid4().hex[:12]}"
    subagent_max_context, subagent_context_strategies = _subagent_context_settings(
        parent_agent, model_profile_name
    )
    broker_hooks = parent_agent.hook_registry.clone(scope="subagent")
    broker_hooks.bind_runtime_service(
        "lsp_manager", getattr(parent_agent, "lsp_manager", None)
    )
    sub = Agent(
        shell_name=get_platform_info().get_preferred_shell().value,
        llm=parent_agent.llm,
        tools=sub_tools,
        max_context_tokens=subagent_max_context,
        max_rounds=max_rounds,
        max_tool_calls=max_tool_calls,
        max_total_tokens=max_tokens,
        hook_registry=broker_hooks,
        approval_provider=build_subagent_approval_provider(parent_agent, mode, task),
        agent_id=child_agent_id,
    )
    sub.context.reconfigure(
        subagent_max_context,
        **subagent_context_strategies,
    )
    sub.runtime_config = getattr(parent_agent, "runtime_config", None)
    sub.document_mutation_guard = getattr(parent_agent, "document_mutation_guard", None)
    sub.runtime_working_directory = (
        str(lease.path)
        if lease is not None
        else working_directory
        or getattr(parent_agent, "runtime_working_directory", None)
    )
    sub.current_session_id = getattr(parent_agent, "current_session_id", None)
    sub.process_manager = getattr(parent_agent, "process_manager", None)
    sub.history_ledger.bind_context(
        session_id=sub.current_session_id,
        agent_id=sub.agent_id,
    )
    sub.session_generation = getattr(parent_agent, "session_generation", 0)
    sub.subagent_depth = depth
    sub.parent_agent_id = parent_agent.agent_id
    sub.subagent_job_id = job_id
    sub.subagent_mode = mode
    sub.subagent_task = task
    sub.strict_tool_scope = True
    sub._subagent_manager = manager
    parent_event_sink_raw = getattr(parent_agent, "_emit_event", None)
    parent_event_sink = (
        cast(Callable[[AgentEvent], None], parent_event_sink_raw)
        if callable(parent_event_sink_raw)
        else None
    )
    manager.register_child_agent(
        sub.agent_id,
        depth,
        parent_agent_id=parent_agent.agent_id,
        job_id=job_id,
    )
    for tool in sub.tools:
        bind_agent = getattr(tool, "bind_agent", None)
        if callable(bind_agent):
            bind_agent(sub)
    replay_messages: list[dict] = []
    if resume_reference:
        root = getattr(parent_agent, "runtime_working_directory", None) or Path.cwd()
        replay_messages = SubagentTranscriptStore(root).read(resume_reference)

    delegated_prompt = build_delegated_prompt(
        task=task,
        parent_context=project_parent_context(parent_agent, context_mode),
        context_mode=context_mode,
        worktree_path=str(lease.path) if lease is not None else None,
        working_directory=(
            working_directory if working_directory and lease is None else None
        ),
    )

    cancellation = cancel_event or threading.Event()
    spec = WorkerSpec(
        job_id=job_id or f"sj_{uuid.uuid4().hex[:10]}",
        agent_id=child_agent_id,
        session_id=getattr(parent_agent, "current_session_id", None),
        session_generation=getattr(parent_agent, "session_generation", 0),
        worker_generation=worker_generation,
        cancellation_epoch=cancellation_epoch,
        delegated_prompt=delegated_prompt,
        llm_kwargs=llm_kwargs_fn(parent_agent, model_profile_name),
        tools=tuple(
            WorkerToolSpec(
                name=tool.name,
                description=tool.description,
                parameters=tool.parameters,
            )
            for tool in sub_tools
        ),
        max_context_tokens=subagent_max_context,
        auto_compact=subagent_context_strategies["auto_compact"],
        context_options=(
            asdict(parent_agent.runtime_config.context)
            if getattr(parent_agent, "runtime_config", None) is not None
            else {}
        ),
        max_rounds=max_rounds,
        max_tool_calls=max_tool_calls,
        max_tokens=max_tokens,
        working_directory=sub.runtime_working_directory,
        replay_messages=tuple(replay_messages),
        resume_directives=resume_directives,
        initial_prompt_tokens=initial_prompt_tokens,
        initial_completion_tokens=initial_completion_tokens,
        initial_tool_calls=initial_tool_calls,
        initial_model_calls=initial_model_calls,
    )
    broker = ParentToolBroker(
        sub,
        cancellation_event=cancellation,
        event_sink=parent_event_sink,
    )
    started_at = time.monotonic()
    execution = isolated_worker_runner(
        spec,
        broker,
        cancel_event=cancellation,
        timeout_seconds=timeout_seconds,
        directive_source=((lambda: manager.drain_messages(job_id)) if job_id else None),
        event_sink=parent_event_sink,
        usage_sink=(
            lambda usage: parent_agent.goal_controller.record_usage(goal_id, usage)
        )
        if goal_id
        else None,
        checkpoint_sink=(
            (
                lambda reference, checkpoint, payload: manager.commit_worker_checkpoint(
                    job_id,
                    reference,
                    checkpoint,
                    resume_ready=bool(payload.get("embedded_directive_ids")),
                )
            )
            if job_id
            else None
        ),
    )
    sub.state.messages = list(execution.messages)
    sub.state.total_prompt_tokens = execution.prompt_tokens
    sub.state.total_completion_tokens = execution.completion_tokens
    sub.state.total_tool_calls = execution.tool_calls
    sub.state.total_model_calls = execution.model_calls
    result = execution.summary
    status = _normalize_subagent_terminal_status(execution.status, result)
    checkpoint_reference = None
    if status == "blocked" and job_id:
        tracked = manager.get_job(job_id)
        checkpoint_reference = tracked.resume_reference if tracked is not None else None

    final_result = _result_from_agent(
        sub,
        status=status,
        summary=result,
        started_at=started_at,
        job_id=job_id,
        parent_agent=parent_agent,
        partial=execution.partial
        or status
        in {
            "blocked",
            "cancelled",
            "killed",
            "timed_out",
            "failed",
            "indeterminate",
        },
        usage_uncertain=execution.usage_uncertain,
        resume_ready=execution.resume_ready,
        transcript_ref=checkpoint_reference,
    )
    final_result.worktree_path = str(lease.path) if lease is not None else None
    return final_result


def _coerce_subagent_result(value: object) -> SubagentResult:
    if isinstance(value, SubagentResult):
        return value
    return SubagentResult(status="ok", summary=str(value))


def _result_from_agent(
    sub,
    *,
    status: str,
    summary: str,
    started_at: float,
    job_id: str | None,
    parent_agent,
    partial: bool = False,
    usage_uncertain: bool = False,
    resume_ready: bool = False,
    transcript_ref: str | None = None,
) -> SubagentResult:
    messages = list(getattr(sub, "messages", []))
    tool_facts = tuple(
        event
        for event in getattr(getattr(sub, "history_ledger", None), "events", ())
        if event.kind == "tool_call_finished"
    )
    snapshot = ResultSnapshot(
        tool_facts=tool_facts,
        mode=getattr(sub, "subagent_mode", None),
        elapsed_seconds=max(0.0, time.monotonic() - started_at),
        tool_calls=int(getattr(sub.state, "total_tool_calls", 0)),
        prompt_tokens=int(getattr(sub.state, "total_prompt_tokens", 0)),
        completion_tokens=int(getattr(sub.state, "total_completion_tokens", 0)),
        model_calls=int(getattr(sub.state, "total_model_calls", 0)),
    )
    result = project_result(
        snapshot,
        status=status,
        summary=summary,
        partial=partial,
        usage_uncertain=usage_uncertain,
        resume_ready=resume_ready,
        transcript_ref=transcript_ref,
    )
    if job_id and transcript_ref is None:
        root = getattr(parent_agent, "runtime_working_directory", None) or Path.cwd()
        try:
            result.transcript_ref = SubagentTranscriptStore(root).write(
                job_id,
                messages,
                {
                    "status": result.status,
                    "partial": partial,
                    "failed_tool_outcomes": sum(
                        not event.payload.get("success") for event in tool_facts
                    ),
                },
            )
        except OSError:
            pass
    return result


def _retarget_tools(tools: list, cwd: Path) -> None:
    """Point cloned local tool adapters at an isolated worktree."""

    from reuleauxcoder.infrastructure.workspace import LocalWorkspacePort

    for tool in tools:
        backend = getattr(tool, "backend", None)
        if backend is None:
            continue
        context = getattr(backend, "context", None)
        if context is None:
            continue
        context.cwd = str(cwd)
        context.workspace_root = str(cwd)
        if getattr(backend, "backend_id", None) == "local":
            backend.workspace = LocalWorkspacePort(cwd, cwd=cwd)
        if hasattr(tool, "_cwd"):
            tool._cwd = str(cwd)
