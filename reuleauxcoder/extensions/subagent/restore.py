"""Replay subagent history and reinstall dormant guidance schedulers."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
import threading
import time

from reuleauxcoder.extensions.subagent.mailbox import (
    _DEFAULT_MAX_ROUNDS,
    _MAX_ACTIVE_SUBAGENTS,
    _TERMINAL_JOB_STATUSES,
    SubagentCommunication,
    SubagentDirective,
    SubagentJob,
    _optional_float,
    _optional_int,
    _publish_job_event,
    _remaining_active_timeout,
    _subagent_item_hash,
)
from reuleauxcoder.extensions.subagent.models import SubagentResult
from reuleauxcoder.extensions.subagent.result_projection import _resume_workspace_notice


def restore_from_history(
    state,
    parent_agent,
    events,
    *,
    run_task: Callable[..., str | SubagentResult],
    submit: Callable[..., bool],
    coerce_result: Callable[[object], SubagentResult],
) -> int:
    """Rebuild inspectable jobs; live workers never survive process resume."""
    events = list(events)
    state.bind_root_agent(parent_agent)
    with state._lock:
        state._jobs.clear()
        state._futures.clear()
        state._terminal_published.clear()
        state._job_schedulers.clear()
        state._message_queues.clear()
        state._cancel_events.clear()
        state._parent_messages.clear()
        state._claimed_parent_messages.clear()
        state._completion_mailbox.clear()
        state._parent_agent_id = getattr(parent_agent, "agent_id", None)
        state._generation = getattr(parent_agent, "session_generation", 0)
    latest: dict[str, dict] = {}
    queued_messages: dict[str, dict] = {}
    delivered_messages: set[str] = set()
    queued_directives: dict[str, dict] = {}
    delivered_directives: set[str] = set()
    for event in events:
        kind = getattr(event, "kind", None)
        payload = getattr(event, "payload", {})
        if kind == "subagent_job_changed":
            job_id = str(payload.get("job_id") or "")
            if job_id:
                latest[job_id] = dict(payload)
        elif kind == "subagent_communication_queued":
            if payload.get("direction") == "parent_to_child":
                item_id = str(payload.get("item_id") or "")
                if item_id:
                    queued_directives[item_id] = dict(payload)
                continue
            item_id = str(payload.get("item_id") or "")
            if item_id:
                queued_messages[item_id] = dict(payload)
        elif kind == "subagent_communication_delivered":
            if payload.get("direction") == "parent_to_child":
                item_id = str(payload.get("item_id") or "")
                if item_id:
                    delivered_directives.add(item_id)
                continue
            item_id = str(payload.get("item_id") or "")
            if item_id:
                delivered_messages.add(item_id)

    visible_context = "\n".join(
        str(message.get("content") or "")
        for message in getattr(parent_agent, "messages", ())
    )
    restored: list[SubagentJob] = []
    stale_jobs: list[SubagentJob] = []
    for job_id, payload in latest.items():
        status = str(payload.get("status") or "stale")
        error = payload.get("error")
        if status not in _TERMINAL_JOB_STATUSES and status != "blocked":
            status = "stale"
            error = "Worker was not recoverable after process resume."
        job = SubagentJob(
            id=job_id,
            mode=str(payload.get("mode") or "explore"),
            task=str(payload.get("task") or "restored sub-agent task"),
            status=status,
            created_at=float(payload.get("created_at") or time.time()),
            parent_agent_id=getattr(parent_agent, "agent_id", None),
            parent_session_id=(
                payload.get("parent_session_id")
                or getattr(parent_agent, "current_session_id", None)
            ),
            started_at=_optional_float(payload.get("started_at")),
            finished_at=_optional_float(payload.get("finished_at")),
            timeout_seconds=_optional_int(payload.get("timeout_seconds")),
            result=payload.get("result"),
            error=error,
            generation=getattr(parent_agent, "session_generation", 0),
            parent_job_id=payload.get("parent_job_id"),
            depth=int(payload.get("depth") or 0),
            context_mode=str(payload.get("context_mode") or "recent"),
            worktree_path=payload.get("worktree_path"),
            injected_to_parent=f"id={job_id}" in visible_context,
            verification_job_id=payload.get("verification_job_id"),
            verification_for=payload.get("verification_for"),
            working_directory=payload.get("working_directory"),
            guidance_request_id=payload.get("guidance_request_id"),
            guidance_deadline_at=_optional_float(payload.get("guidance_deadline_at")),
            resume_reference=payload.get("resume_reference"),
            prompt_tokens=int(payload.get("prompt_tokens") or 0),
            goal_id=payload.get("goal_id"),
            completion_tokens=int(payload.get("completion_tokens") or 0),
            tool_calls=int(payload.get("tool_calls") or 0),
            worker_generation=int(payload.get("worker_generation") or 0),
            model_calls=int(payload.get("model_calls") or 0),
            cancellation_epoch=int(payload.get("cancellation_epoch") or 0),
            progress=tuple(str(item) for item in payload.get("progress") or ()),
            current_tool=payload.get("current_tool"),
            last_activity_at=_optional_float(payload.get("last_activity_at")),
            max_rounds=int(payload.get("max_rounds") or _DEFAULT_MAX_ROUNDS),
            model_profile_name=payload.get("model_profile_name"),
            auto_verify=bool(payload.get("auto_verify", True)),
            agent_id=payload.get("agent_id") or f"sa_{job_id}",
            cancellation_id=payload.get("cancellation_id"),
            usage_uncertain=bool(payload.get("usage_uncertain", False)),
            resume_ready=bool(payload.get("resume_ready", False)),
            active_seconds=float(payload.get("active_seconds") or 0.0),
        )
        restored.append(job)
        if status == "stale" and str(payload.get("status")) != "stale":
            stale_jobs.append(job)

    # Older releases could persist more parked workers than the global
    # admission limit. Preserve the four newest resumable jobs and make
    # every overflow explicit instead of silently restoring an over-cap
    # control plane.
    restored_active = sorted(
        (job for job in restored if job.status not in _TERMINAL_JOB_STATUSES),
        key=lambda job: job.created_at,
        reverse=True,
    )
    for overflow in restored_active[_MAX_ACTIVE_SUBAGENTS:]:
        overflow.status = "cancelled"
        overflow.finished_at = time.time()
        overflow.guidance_request_id = None
        overflow.guidance_deadline_at = None
        overflow.error = "Restored subagent exceeded the global four-agent limit."
        stale_jobs.append(overflow)

    pending_messages: list[SubagentCommunication] = []
    for item_id, payload in queued_messages.items():
        if item_id in delivered_messages or f"item_id={item_id}" in visible_context:
            continue
        sender = str(payload.get("sender_agent_id") or "restored-child")
        recipient = str(
            payload.get("recipient_agent_id")
            or getattr(parent_agent, "agent_id", "root")
        )
        content = str(payload.get("content") or "").strip()
        if not content:
            continue
        kind = str(payload.get("kind") or "milestone")
        if kind not in {
            "reply",
            "milestone",
            "amendment",
            "warning",
            "approval_needed",
            "partial",
            "guidance",
        }:
            kind = "milestone"
        pending_messages.append(
            SubagentCommunication(
                item_id=item_id,
                seq=max(1, int(payload.get("seq") or 1)),
                sender_agent_id=sender,
                sender_job_id=payload.get("sender_job_id"),
                recipient_agent_id=recipient,
                content=content,
                created_at=float(payload.get("created_at") or time.time()),
                generation=getattr(parent_agent, "session_generation", 0),
                kind=kind,  # type: ignore[arg-type]
                reply_to=payload.get("reply_to"),
                content_hash=_subagent_item_hash(
                    sender_agent_id=sender,
                    sender_job_id=payload.get("sender_job_id"),
                    recipient_agent_id=recipient,
                    generation=getattr(parent_agent, "session_generation", 0),
                    kind=kind,
                    reply_to=payload.get("reply_to"),
                    content=content,
                ),
            )
        )

    pending_directives: list[SubagentDirective] = []
    for directive_id, payload in queued_directives.items():
        if directive_id in delivered_directives:
            continue
        target_job_id = str(payload.get("target_job_id") or "")
        content = str(payload.get("content") or "").strip()
        source = str(payload.get("source") or "parent")
        if not target_job_id or not content or source not in {"parent", "human"}:
            continue
        seq = max(1, int(payload.get("seq") or 1))
        sender = str(payload.get("sender_agent_id") or state._parent_agent_id or "root")
        pending_directives.append(
            SubagentDirective(
                directive_id=directive_id,
                seq=seq,
                target_job_id=target_job_id,
                sender_agent_id=sender,
                content=content,
                created_at=float(payload.get("created_at") or time.time()),
                generation=getattr(parent_agent, "session_generation", 0),
                content_hash=str(payload.get("content_hash") or ""),
                source=source,  # type: ignore[arg-type]
            )
        )

    with state._lock:
        state._parent_agent_id = getattr(parent_agent, "agent_id", None)
        state._generation = getattr(parent_agent, "session_generation", 0)
        for job in restored:
            state._jobs[job.id] = job
            state._terminal_published[job.id] = threading.Event()
            if job.status in _TERMINAL_JOB_STATUSES:
                state._terminal_published[job.id].set()
            state._message_queues.setdefault(job.id, deque())
            state._cancel_events.setdefault(job.id, threading.Event())
        for directive in sorted(pending_directives, key=lambda item: item.seq):
            queue = state._message_queues.get(directive.target_job_id)
            if queue is not None:
                queue.append(directive)
        state._parent_messages.extend(
            sorted(pending_messages, key=lambda item: item.seq)
        )
        if pending_messages or pending_directives:
            state._next_sequence = max(
                state._next_sequence,
                max(
                    [item.seq for item in pending_messages]
                    + [item.seq for item in pending_directives]
                )
                + 1,
            )
    for job in restored:
        if job.status == "blocked" and job.resume_reference:
            install_restored_blocked_scheduler(
                state,
                parent_agent,
                job.id,
                run_task=run_task,
                submit=submit,
                coerce_result=coerce_result,
            )
            with state._lock:
                state._arm_guidance_deadline_locked(job, preserve=True)
    for job in stale_jobs:
        _publish_job_event(parent_agent, job)
    return len(restored)


def install_restored_blocked_scheduler(
    state,
    parent_agent,
    job_id: str,
    *,
    run_task: Callable[..., str | SubagentResult],
    submit: Callable[..., bool],
    coerce_result: Callable[[object], SubagentResult],
) -> None:
    """Recreate a dormant resume closure without starting the worker."""
    cancel_event = state._cancel_events[job_id]

    def _runner():
        with state._slot_cv:
            while state._active_explore >= state._runtime_parallel_explore:
                if cancel_event.is_set() or state._shutdown:
                    return "[Sub-agent finished status=cancelled]"
                state._slot_cv.wait(timeout=0.5)
            job = state._jobs[job_id]
            if cancel_event.is_set() or state._shutdown:
                return "[Sub-agent finished status=cancelled]"
            state._active_explore += 1
            job.status = "running"
            job.started_at = time.time()
            job.last_activity_at = job.started_at
            job.finished_at = None
            job.worker_generation += 1
            remaining_timeout = _remaining_active_timeout(job)
        _publish_job_event(parent_agent, job)
        directives = tuple(
            directive.model_text() for directive in state.drain_messages(job_id)
        )
        directives = (*directives, _resume_workspace_notice())
        try:
            if remaining_timeout <= 0:
                return SubagentResult(
                    status="timed_out",
                    summary="Sub-agent active execution timeout exhausted.",
                    partial=True,
                )
            return run_task(
                parent_agent=parent_agent,
                task=job.task,
                mode=job.mode,
                max_rounds=job.max_rounds,
                timeout_seconds=remaining_timeout,
                model_profile_name=job.model_profile_name,
                cancel_event=cancel_event,
                job_id=job.id,
                goal_id=job.goal_id,
                context_mode=job.context_mode,
                depth=job.depth,
                resume_reference=job.resume_reference,
                resume_directives=directives,
                initial_prompt_tokens=job.prompt_tokens,
                initial_completion_tokens=job.completion_tokens,
                initial_tool_calls=job.tool_calls,
                initial_model_calls=job.model_calls,
                worker_generation=job.worker_generation,
                cancellation_epoch=job.cancellation_epoch,
                max_tool_calls=job.max_tool_calls,
                max_tokens=job.max_tokens,
                working_directory=job.worktree_path or job.working_directory,
            )
        finally:
            with state._slot_cv:
                state._active_explore = max(0, state._active_explore - 1)
                state._slot_cv.notify_all()

    def _on_done(done: Future) -> None:
        resume_immediately = False
        with state._slot_cv:
            job = state._jobs.get(job_id)
            if job is None:
                return
            try:
                result = done.result()
            except Exception as error:  # pragma: no cover - defensive
                job.status = "failed"
                job.error = str(error)
                job.finished_at = time.time()
                job.last_activity_at = job.finished_at
            else:
                if isinstance(result, SubagentResult):
                    job.structured_result = result
                    job.prompt_tokens = result.prompt_tokens
                    job.completion_tokens = result.completion_tokens
                    job.tool_calls = result.tool_uses
                    job.model_calls = result.model_calls
                    job.usage_uncertain = result.usage_uncertain
                    job.resume_ready = result.resume_ready
                    job.active_seconds += result.duration_seconds
                if job.cancel_requested:
                    if job.status != "timed_out":
                        job.status = "cancelled"
                    job.result = None
                    if job.status != "timed_out":
                        job.error = "Sub-agent cancelled; late result quarantined."
                    job.finished_at = time.time()
                elif isinstance(result, SubagentResult) and result.status == "blocked":
                    job.status = "blocked"
                    job.structured_result = result
                    job.result = result.summary
                    job.resume_reference = result.transcript_ref
                    job.prompt_tokens = result.prompt_tokens
                    job.completion_tokens = result.completion_tokens
                    job.tool_calls = result.tool_uses
                    job.model_calls = result.model_calls
                    job.finished_at = None
                    state._arm_guidance_deadline_locked(job, preserve=True)
                    resume_immediately = job.resume_ready or bool(
                        state._message_queues.get(job_id)
                    )
                    if resume_immediately:
                        job.resume_ready = False
                        job.status = "resuming"
                        job.guidance_request_id = None
                else:
                    structured = coerce_result(result)
                    job.structured_result = structured
                    job.result = structured.summary
                    job.worktree_path = structured.worktree_path or job.worktree_path
                    job.status = (
                        "completed" if structured.status == "ok" else structured.status
                    )
                    if not state._is_actionable_terminal(job):
                        job.status = "failed"
                    job.error = (
                        None if job.status == "completed" else structured.summary
                    )
                    job.finished_at = time.time()
            if state._is_actionable_terminal(job):
                state._enqueue_completion_locked(job)
            state._slot_cv.notify_all()
        _publish_job_event(parent_agent, job)
        if resume_immediately:
            _schedule()
        if job.status in _TERMINAL_JOB_STATUSES:
            published = state._terminal_published.get(job_id)
            if published is not None:
                published.set()
            with state._slot_cv:
                state._slot_cv.notify_all()

    def _schedule() -> bool:
        return submit(job_id, _runner, _on_done, allowed_statuses={"resuming"})

    with state._lock:
        state._job_schedulers[job_id] = _schedule
