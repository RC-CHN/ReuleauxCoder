"""Run one read-only turn through the shared local RPC runtime."""

from __future__ import annotations

import os
import signal
import sys
import threading
import time
from contextlib import ExitStack
from dataclasses import fields, replace
from pathlib import Path
from uuid import uuid4

from reuleauxcoder.app.commands.capabilities import UICapability, UIProfile
from reuleauxcoder.app.runtime.approval import refresh_approval_runtime
from reuleauxcoder.app.ui_events import UIEventBus
from reuleauxcoder.domain.exec import (
    READ_ONLY_POLICY,
    ExecSpec,
    build_exec_approval_config,
)
from reuleauxcoder.domain.hooks.types import HookPoint
from reuleauxcoder.domain.images import ChatInput
from reuleauxcoder.domain.jobs import EXIT_CODES
from reuleauxcoder.extensions.hooks.builtin.exec_policy import ExecPolicyGuardHook
from reuleauxcoder.infrastructure.persistence.job_store import (
    atomic_json,
    lease,
    read_json,
)
from reuleauxcoder.infrastructure.persistence.run_paths import (
    ExecJournal,
    ExecStore,
    RunPaths,
    ensure_store_outside_workspace,
)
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

    def load_config(path):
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
        config.lsp = {"enabled": False}
        config.approval = build_exec_approval_config(READ_ONLY_POLICY)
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
            if tool.name in READ_ONLY_POLICY.allowed_tools
        ]

    return replace(
        providers, load_config=load_config, create_llm=create_llm, load_tools=load_tools
    )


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
        if spec.effort is not None:
            ctx.config.reasoning_effort = agent.llm.reasoning_effort = spec.effort
        agent.session_approval_rules = []
        refresh_approval_runtime(agent, build_exec_approval_config(READ_ONLY_POLICY))
        agent.register_hook(
            HookPoint.BEFORE_TOOL_EXECUTE, ExecPolicyGuardHook(READ_ONLY_POLICY)
        )
        agent.persist_runtime_snapshot()
        journal.update(session_id=agent.current_session_id, model=agent.llm.model)
        interactor = ExecInteractor(journal)
        bus = UIEventBus()
        bus.subscribe(interactor.notify, replay_history=False)
        connection = connect_local(
            ctx,
            UIProfile(
                "exec", "Read-only exec", frozenset({UICapability.STREAM_OUTPUT})
            ),
            bus,
            interactor,
            activate=False,
        )
        connection.client.on_completed = on_completed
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
            if runner._last_cleanup_failures:
                raise RuntimeError(f"Cleanup failed: {runner._last_cleanup_failures}")
        except BaseException as exc:
            cleanup_error = {"type": type(exc).__name__, "message": str(exc)}
            journal.event("cleanup_failed", cleanup_error)
            if error is None:
                error = cleanup_error

    outcome = getattr(result, "turn_outcome", None)
    if stop_reason:
        status = stop_reason
    elif error:
        status = "failed"
    else:
        status = {
            "completed": "completed",
            "max_rounds": "blocked",
            "cancelled": "cancelled",
        }.get(outcome, "failed")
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
    *,
    dependencies: AppDependencies | None = None,
) -> tuple[int, dict]:
    paths = store.paths(run_id)
    spec = store.spec(run_id)
    ensure_store_outside_workspace(store.root, Path(spec.workspace))
    with lease(paths.run_lock):
        journal = ExecJournal(store, run_id)
        if journal.state["status"] != "queued":
            raise ValueError("This exec run has already started")
        interrupted = threading.Event()
        with ExitStack() as scope:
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
