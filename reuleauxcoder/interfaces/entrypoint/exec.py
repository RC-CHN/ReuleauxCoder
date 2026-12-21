"""Run a private read-only turn or bounded workspace goal over local RPC."""

from __future__ import annotations

import os
import shutil
import signal
import sys
import threading
import time
from contextlib import ExitStack
from dataclasses import asdict, fields, replace
from pathlib import Path
from uuid import uuid4

from reuleauxcoder.app.commands.capabilities import UICapability, UIProfile
from reuleauxcoder.app.runtime.approval import refresh_approval_runtime
from reuleauxcoder.app.ui_events import UIEventBus
from reuleauxcoder.domain.approval_engine import ToolApprovalContext
from reuleauxcoder.domain.config.lsp import LspConfig
from reuleauxcoder.domain.exec import (
    ExecSpec,
    build_exec_approval_config,
    get_execution_policy,
)
from reuleauxcoder.domain.hooks.types import HookPoint
from reuleauxcoder.domain.images import ChatInput
from reuleauxcoder.domain.jobs import EXIT_CODES
from reuleauxcoder.domain.llm.models import ToolCall
from reuleauxcoder.extensions.hooks.builtin.exec_policy import ExecPolicyGuardHook
from reuleauxcoder.extensions.hooks.builtin.tool_policy import ToolPolicyGuardHook
from reuleauxcoder.infrastructure.persistence.job_store import (
    LeaseBusy,
    atomic_json,
    lease,
    read_json,
)
from reuleauxcoder.infrastructure.persistence.run_paths import (
    ExecJournal,
    ExecStore,
    RunPaths,
    ensure_store_outside_workspace,
    workspace_unattended_lock_path,
)
from reuleauxcoder.infrastructure.verification import protected_snapshot, verify_outputs
from reuleauxcoder.interfaces.entrypoint.dependencies import AppDependencies, AppOptions
from reuleauxcoder.interfaces.entrypoint.local_rpc import connect_local
from reuleauxcoder.interfaces.entrypoint.runner import AppRunner
from reuleauxcoder.interfaces.exec_interactor import ExecInteractor
from reuleauxcoder.services.llm.client import LLM
from reuleauxcoder.services.llm.factory import llm_runtime_kwargs


def _dependencies(
    spec: ExecSpec, paths: RunPaths, base: AppDependencies | None
) -> AppDependencies:
    providers = base or AppDependencies()
    policy = get_execution_policy(spec.policy)

    def load_config(path):
        nonlocal policy
        config = replace(providers.load_config(path))
        if config.remote_exec.enabled and config.remote_exec.host_mode:
            raise ValueError("Exec requires a local workspace runtime")
        if spec.model is not None:
            profile = config.model_profiles.get(spec.model)
            # Fresh session restore applies the selected profile through
            # apply_main_model_profile, including its context strategy overrides.
            config.active_main_model_profile = config.active_model_profile = (
                spec.model if profile else None
            )
            if profile:
                for item in fields(profile):
                    if item.name not in ("name", "context"):
                        setattr(config, item.name, getattr(profile, item.name))
            else:
                config.model = spec.model
        if not config.model or not config.model.strip():
            raise ValueError("A model name is required")
        if not config.api_key or not config.api_key.strip():
            raise ValueError("No model API key configured")
        config.mcp_servers = []
        config.skills = replace(
            config.skills, enabled=False, scan_project=False, scan_user=False
        )
        config.notes_inject = False
        config.web_enabled = False
        lsp_enabled = spec.lsp == "on" or (
            spec.lsp == "auto" and LspConfig.from_config(config).enabled
        )
        config.lsp = (
            {**(config.lsp or {}), "enabled": True}
            if lsp_enabled
            else {"enabled": False}
        )
        policy = get_execution_policy(spec.policy, lsp_enabled=lsp_enabled)
        config.approval = build_exec_approval_config(policy)
        config.session_dir = str(paths.sessions_dir)
        config.tool_output_store_dir = str(paths.tool_outputs_dir)
        config.session_auto_save = True
        return config

    def create_llm(config):
        if base is None:
            return LLM(
                **llm_runtime_kwargs(config, debug_trace=config.llm_debug_trace),
                diagnostics_dir=paths.diagnostics_dir,
            )
        llm = providers.create_llm(config)
        llm.diagnostics_dir = paths.diagnostics_dir
        return llm

    def load_tools(backend):
        return [
            tool
            for tool in providers.load_tools(backend)
            if tool.name in policy.allowed_tools
        ]

    return replace(
        providers, load_config=load_config, create_llm=create_llm, load_tools=load_tools
    )


def _validate_goal_tools(agent) -> None:
    engine = next(
        (
            hook.approval_engine
            for hook in agent.hook_registry.hooks_at(HookPoint.BEFORE_TOOL_EXECUTE)
            if isinstance(hook, ToolPolicyGuardHook)
        ),
        None,
    )
    tools = {tool.name for tool in agent.tools}
    for name in ("get_goal", "update_goal"):
        context = ToolApprovalContext(ToolCall("exec", name, {}), name, "builtin")
        if (
            name not in tools
            or agent.active_mode == "planner"
            or not agent.is_tool_allowed_in_mode(name)
            or engine is None
            or engine.evaluate(context).action != "allow"
        ):
            raise ValueError(
                f"workspace-auto requires an available and allowed {name} tool"
            )


def _verify_exec(
    spec: ExecSpec, journal: ExecJournal, stopped, baseline: dict[str, str]
) -> dict:
    verification = verify_outputs(spec, journal, stopped)
    current = protected_snapshot(spec)
    violations = [
        {
            "path": name,
            "before_sha256": baseline.get(name),
            "after_sha256": current.get(name),
        }
        for name in sorted(baseline.keys() | current.keys())
        if baseline.get(name) != current.get(name)
    ]
    if spec.protect:
        verification["basis"] = "declared_checks"
    verification["protected_files"] = violations
    verification["passed"] = verification["passed"] and not violations
    return verification


def _attempt(
    spec: ExecSpec,
    journal: ExecJournal,
    dependencies: AppDependencies | None,
    interrupted: threading.Event,
) -> dict:
    paths = journal.paths
    attempt_id = uuid4().hex
    started = time.monotonic()
    journal.update(status="starting", attempt_id=attempt_id, pid=os.getpid())
    journal.event("attempt_started", {})
    connection = agent = result = error = stop_reason = None
    verification = cleanup_error = None
    baseline = {}
    policy = get_execution_policy(spec.policy)
    runner = AppRunner(
        AppOptions(
            config_path=Path(spec.config) if spec.config else None,
            auto_resume_latest=False,
        ),
        dependencies=_dependencies(spec, paths, dependencies),
        startup_progress=lambda text: journal.event("startup", {"message": text}),
    )

    def check_stop():
        nonlocal stop_reason
        if paths.control_file.exists():
            request = read_json(paths.control_file)
            if request.get("attempt_id") == attempt_id:
                stop_reason = "cancelled" if request["action"] == "cancel" else "paused"
        if interrupted.is_set() and stop_reason is None:
            stop_reason = "paused"
        if (
            stop_reason is None
            and spec.max_seconds is not None
            and time.monotonic() - started >= spec.max_seconds
        ):
            stop_reason = "time_limited"
        return stop_reason

    def pump():
        if check_stop() and journal.state["status"] != "stopping":
            journal.update(status="stopping")
            connection.client.stop()

    def on_completed(value):
        nonlocal result
        result = value

    try:
        ctx = runner.initialize()
        agent = ctx.agent
        policy = get_execution_policy(
            spec.policy, lsp_enabled=ctx.config.lsp["enabled"]
        )
        if spec.effort is not None:
            ctx.config.reasoning_effort = agent.llm.reasoning_effort = spec.effort
        agent.session_approval_rules = []
        refresh_approval_runtime(agent, build_exec_approval_config(policy))
        agent.register_hook(
            HookPoint.BEFORE_TOOL_EXECUTE,
            ExecPolicyGuardHook(
                policy,
                workspace_root=Path(spec.workspace),
                protect_globs=spec.protect,
                no_commit=spec.no_commit,
            ),
        )
        if policy.uses_goal:
            _validate_goal_tools(agent)
            baseline = protected_snapshot(spec)
        agent.persist_runtime_snapshot()
        journal.update(session_id=agent.current_session_id, model=agent.llm.model)
        interactor = ExecInteractor(journal)
        bus = UIEventBus()
        bus.subscribe(interactor.notify, replay_history=False)
        connection = connect_local(
            ctx,
            UIProfile("exec", "Exec", frozenset({UICapability.STREAM_OUTPUT})),
            bus,
            interactor,
            activate=False,
            max_no_progress_turns=spec.max_no_progress_turns
            if policy.uses_goal
            else None,
        )
        connection.client.on_completed = on_completed
        if policy.uses_goal:
            # ready() immediately wakes an existing active goal. Activate the
            # empty session first so the submitted prompt owns the first turn.
            connection.client.ready()
            goal = agent.goal_controller.create(spec.objective, spec.token_budget)
            journal.update(goal=goal.to_dict())
        if not check_stop():
            journal.update(status="running")
            connection.client.submit(ChatInput(text=spec.prompt))
            connection.client.wait_idle(pump=pump)
    except KeyboardInterrupt:
        if stop_reason is None:
            stop_reason = "paused"
    except BaseException as exc:
        error = {"type": type(exc).__name__, "message": str(exc)}
        journal.event("failure", error)
    finally:
        try:
            with ExitStack() as cleanup:
                cleanup.callback(runner.cleanup)
                if connection is not None:
                    cleanup.callback(connection.close)
                # Close control admission before releasing runtime resources.
                with lease(paths.control_lock, wait=True):
                    check_stop()
                    journal.update(status="finalizing")
            report = runner._last_process_shutdown_report
            if runner._last_cleanup_failures or (
                report and (report.unknown or report.reap_timeouts)
            ):
                raise RuntimeError(
                    f"Cleanup failed: {runner._last_cleanup_failures}, {report}"
                )
        except BaseException as exc:
            cleanup_error = {"type": type(exc).__name__, "message": str(exc)}
            journal.event("cleanup_failed", cleanup_error)
            if error is None:
                error = cleanup_error

    report = runner._last_process_shutdown_report
    outcome = getattr(result, "turn_outcome", None)
    final_goal = agent.goal_controller.state if agent else None
    if cleanup_error:
        status = "failed"
    elif check_stop():
        status = stop_reason
    elif final_goal and final_goal.status in {
        "blocked",
        "budget_limited",
        "usage_limited",
        "paused",
    }:
        status = final_goal.status
    elif error:
        status = "failed"
    elif policy.uses_goal:
        try:
            if not final_goal or final_goal.objective != spec.objective:
                raise ValueError(
                    "The runtime lost or replaced the assigned exec objective"
                )
            if final_goal.status != "complete":
                raise ValueError("Exec stopped without a terminal goal")
            verification = _verify_exec(spec, journal, check_stop, baseline)
            status = "completed" if verification["passed"] else "verification_failed"
        except Exception as exc:
            status = "failed"
            error = {"type": type(exc).__name__, "message": str(exc)}
            journal.event("failure", error)
    else:
        status = {
            "completed": "completed",
            "max_rounds": "blocked",
            "cancelled": "cancelled",
        }.get(outcome, "failed")
    with lease(paths.control_lock, wait=True):
        if check_stop() and status != "failed":
            status = stop_reason
    state = agent.state if agent else None
    journal.event("attempt_finished", {"status": status, "turn_outcome": outcome})
    finished = time.time()
    return {
        **journal.state,
        "status": status,
        "exit_code": EXIT_CODES[status],
        "response": result.response if result is not None else None,
        "turn_outcome": outcome,
        "stop_reason": stop_reason,
        "error": error,
        "goal": final_goal.to_dict() if final_goal else None,
        "verification": verification,
        "cleanup": {
            "passed": cleanup_error is None,
            "failures": [list(failure) for failure in runner._last_cleanup_failures],
            "processes": asdict(report) if report else None,
        },
        "usage": {
            "input_tokens": state.total_prompt_tokens if state else 0,
            "cached_input_tokens": state.total_cached_input_tokens if state else 0,
            "output_tokens": state.total_completion_tokens if state else 0,
        },
        "sequence": journal.sequence,
        "updated_at": finished,
        "finished_at": finished,
        "seconds_used": time.monotonic() - started,
    }


def run_exec(
    store: ExecStore,
    run_id: str,
    created: bool = False,
    *,
    dependencies: AppDependencies | None = None,
) -> tuple[int, dict]:
    paths = store.paths(run_id)
    spec = store.spec(run_id)
    ensure_store_outside_workspace(store.root, Path(spec.workspace))
    with lease(paths.run_lock), ExitStack() as scope:
        journal = ExecJournal(store, run_id)
        if journal.state["status"] != "queued":
            raise ValueError("This exec run has already started")
        if get_execution_policy(spec.policy).requires_workspace_lease:
            lock_path = workspace_unattended_lock_path(spec.workspace)
            try:
                scope.enter_context(lease(lock_path))
            except LeaseBusy:
                if created and journal.state["attempt_id"] is None:
                    shutil.rmtree(paths.run_dir)
                raise
        interrupted = threading.Event()
        if threading.current_thread() is threading.main_thread():
            for name in (signal.SIGINT, signal.SIGTERM):
                previous = signal.signal(name, lambda *_: interrupted.set())
                scope.callback(signal.signal, name, previous)
        scope.callback(os.chdir, Path.cwd())
        os.chdir(spec.workspace)
        handoff = _attempt(spec, journal, dependencies, interrupted)
        store.commit_terminal(run_id, handoff["attempt_id"], handoff)
        if spec.output_path is not None:
            output = Path(spec.output_path)
            try:
                output.parent.mkdir(parents=True, exist_ok=True)
                atomic_json(output, handoff)
            except (OSError, ValueError) as exc:
                print(f"Cannot write exec output {output}: {exc}", file=sys.stderr)
                return 1, handoff
        return handoff["exit_code"], handoff
