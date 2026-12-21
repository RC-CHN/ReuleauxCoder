"""Root-scoped subagent scheduling, verification and lifecycle management."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from pathlib import Path
import threading
import time
from typing import Literal, cast
import uuid

import reuleauxcoder.extensions.subagent.execution as execution
import reuleauxcoder.extensions.subagent.mailbox as mailbox
import reuleauxcoder.extensions.subagent.restore as restore
from reuleauxcoder.extensions.subagent.execution import (
    _coerce_subagent_result,
    _filter_subagent_tools as _filter_subagent_tools,
    _resolve_subagent_settings as _resolve_subagent_settings,
    _result_from_agent as _result_from_agent,
    _retarget_tools as _retarget_tools,
    _subagent_context_settings as _subagent_context_settings,
    _subagent_llm_kwargs,
)
from reuleauxcoder.extensions.subagent.isolation import remove_worktree
from reuleauxcoder.extensions.subagent.mailbox import (
    _DEFAULT_GUIDANCE_TIMEOUT_SECONDS,
    _DEFAULT_MAX_ROUNDS,
    _DEFAULT_TIMEOUT_SECONDS,
    _MAX_ACTIVE_SUBAGENTS,
    _MAX_TIMEOUT_SECONDS,
    _TERMINAL_JOB_STATUSES,
    _VALID_SUBAGENT_MODES,
    SubagentCapacityError,
    SubagentCommunication,
    SubagentDirective,
    SubagentJob,
    SubagentMessageKind,
    _clamp_subagent_rounds,
    _clamp_timeout_seconds,
    _delivery_state as _delivery_state,
    _publish_job_event,
    _remaining_active_timeout,
)
from reuleauxcoder.extensions.subagent.models import SubagentResult
from reuleauxcoder.extensions.subagent.result_projection import (
    _normalize_subagent_terminal_status as _normalize_subagent_terminal_status,
    _parse_delegated_final_response as _parse_delegated_final_response,
    _resume_workspace_notice,
    build_delegated_prompt as build_delegated_prompt,
)
from reuleauxcoder.extensions.subagent.worker_runtime import run_isolated_worker


class SubagentManager:
    """Manage background/sync sub-agent runs.

    Explore-mode jobs are capped by a fixed worker pool so the parent agent
    can fan out read-only investigations safely.
    """

    def __init__(
        self,
        *,
        max_parallel_explore: int = 4,
        default_max_rounds: int = _DEFAULT_MAX_ROUNDS,
        default_timeout_seconds: int = _DEFAULT_TIMEOUT_SECONDS,
        max_timeout_seconds: int = _MAX_TIMEOUT_SECONDS,
        parent_agent_id: str | None = None,
        initial_generation: int = 0,
        max_depth: int = 1,
        guidance_timeout_seconds: float = _DEFAULT_GUIDANCE_TIMEOUT_SECONDS,
    ):
        self._max_parallel_explore = max(1, int(max_parallel_explore))
        self._default_max_rounds = _clamp_subagent_rounds(default_max_rounds)
        self._max_timeout_seconds = max(1, int(max_timeout_seconds))
        self._default_timeout_seconds = _clamp_timeout_seconds(
            default_timeout_seconds,
            maximum=self._max_timeout_seconds,
        )
        self._runtime_parallel_explore = self._max_parallel_explore
        self._active_explore = 0
        self._explore_pool = ThreadPoolExecutor(max_workers=self._max_parallel_explore)
        self._lock = threading.Lock()
        self._slot_cv = threading.Condition(self._lock)
        self._jobs: dict[str, SubagentJob] = {}
        self._futures: dict[str, Future] = {}
        self._terminal_published: dict[str, threading.Event] = {}
        self._job_schedulers: dict[str, Callable[[], bool]] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._parent_agent_id = parent_agent_id
        self._generation = max(0, int(initial_generation))
        self._shutdown = False
        self._max_depth = max(0, int(max_depth))
        self._guidance_timeout_seconds = max(0.01, float(guidance_timeout_seconds))
        self._guidance_timers: dict[str, threading.Timer] = {}
        self._completion_mailbox: deque[str] = deque()
        self._registered_agents: dict[str, int] = {}
        self._message_queues: dict[str, deque[SubagentDirective]] = {}
        self._agent_jobs: dict[str, str] = {}
        self._agent_parents: dict[str, str] = {}
        self._agent_generations: dict[str, int] = {}
        self._parent_messages: deque[SubagentCommunication] = deque()
        self._claimed_parent_messages: set[str] = set()
        self._next_sequence = 1
        self._root_agent = None
        if parent_agent_id:
            self._registered_agents[parent_agent_id] = 0

    @property
    def max_parallel_explore(self) -> int:
        return self._max_parallel_explore

    @property
    def max_active_jobs(self) -> int:
        return _MAX_ACTIVE_SUBAGENTS

    @property
    def active_job_count(self) -> int:
        with self._lock:
            return self._active_job_count_locked()

    @property
    def runtime_parallel_explore(self) -> int:
        return self._runtime_parallel_explore

    @property
    def default_max_rounds(self) -> int:
        return self._default_max_rounds

    @property
    def max_depth(self) -> int:
        return self._max_depth

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def set_runtime_parallel_explore(self, value: int) -> int:
        with self._lock:
            self._runtime_parallel_explore = max(
                1, min(self._max_parallel_explore, int(value))
            )
            self._slot_cv.notify_all()
            return self._runtime_parallel_explore

    def bind_root_agent(self, agent) -> None:
        """Bind only the root owner used for ledger persistence and recovery."""
        if getattr(agent, "agent_id", None) == self._parent_agent_id:
            self._root_agent = agent

    def _active_job_count_locked(self) -> int:
        return sum(
            job.status not in _TERMINAL_JOB_STATUSES for job in self._jobs.values()
        )

    def submit_background(
        self,
        *,
        parent_agent,
        task: str,
        mode: str,
        max_rounds: int | None = None,
        timeout_seconds: int | None = None,
        parallel_explore: int | None = None,
        model_profile_name: str | None = None,
        context_mode: str = "recent",
        parent_job_id: str | None = None,
        depth: int = 1,
        worktree: bool = False,
        resume_reference: str | None = None,
        max_tool_calls: int | None = 80,
        max_tokens: int | None = None,
        auto_verify: bool = True,
        working_directory: str | None = None,
    ) -> str:
        if depth > self._max_depth:
            raise ValueError(f"Sub-agent depth limit reached ({self._max_depth})")

        parent_agent_id = getattr(parent_agent, "agent_id", None)
        if not parent_agent_id:
            raise ValueError("parent agent must expose a stable agent_id")
        parent_generation = getattr(parent_agent, "session_generation", None)
        if parent_generation is None:
            raise ValueError("parent agent must expose session_generation")

        with self._lock:
            if self._shutdown:
                raise RuntimeError("SubagentManager is shut down")
            if self._parent_agent_id is None:
                self._parent_agent_id = parent_agent_id
                self._generation = parent_generation
            if (
                self._parent_agent_id != parent_agent_id
                and parent_agent_id not in self._registered_agents
            ):
                raise ValueError(
                    "SubagentManager cannot be shared across parent agents"
                )
            if self._generation != parent_generation:
                raise ValueError(
                    "SubagentManager generation does not match the parent session"
                )
        self.bind_root_agent(parent_agent)

        if parallel_explore is not None:
            self.set_runtime_parallel_explore(parallel_explore)

        effective_max_rounds = _clamp_subagent_rounds(
            max_rounds, default=self._default_max_rounds
        )
        effective_timeout_seconds = _clamp_timeout_seconds(
            timeout_seconds,
            default=self._default_timeout_seconds,
            maximum=self._max_timeout_seconds,
        )
        job_id = f"sj_{uuid.uuid4().hex[:10]}"
        now = time.time()
        goal_controller = getattr(parent_agent, "goal_controller", None)
        goal = goal_controller.state if goal_controller else None
        job = SubagentJob(
            id=job_id,
            mode=mode,
            task=task,
            status="queued",
            goal_id=goal.id if goal and goal.status == "active" else None,
            created_at=now,
            parent_agent_id=parent_agent_id,
            parent_session_id=getattr(parent_agent, "current_session_id", None),
            timeout_seconds=effective_timeout_seconds,
            generation=parent_generation,
            parent_job_id=parent_job_id,
            depth=depth,
            context_mode=context_mode,
            max_tool_calls=max_tool_calls,
            max_tokens=max_tokens,
            verification_for=parent_job_id if mode == "verify" else None,
            working_directory=working_directory,
            resume_reference=resume_reference,
            max_rounds=effective_max_rounds,
            model_profile_name=model_profile_name,
            auto_verify=auto_verify,
            agent_id=f"sa_{job_id}",
        )
        cancel_event = threading.Event()

        def _runner() -> str | SubagentResult:
            with self._slot_cv:
                while self._active_explore >= self._runtime_parallel_explore:
                    if cancel_event.is_set() or self._shutdown:
                        return "[Sub-agent finished status=cancelled]"
                    self._slot_cv.wait(timeout=0.5)
                if cancel_event.is_set() or self._shutdown:
                    return "[Sub-agent finished status=cancelled]"
                self._active_explore += 1
                tracked = self._jobs.get(job_id)
                if tracked is not None:
                    tracked.status = "running"
                    tracked.started_at = time.time()
                    tracked.last_activity_at = tracked.started_at
                    tracked.finished_at = None
                    tracked.worker_generation += 1
                    active_resume_reference = tracked.resume_reference
                    initial_prompt_tokens = tracked.prompt_tokens
                    initial_completion_tokens = tracked.completion_tokens
                    initial_tool_calls = tracked.tool_calls
                    initial_model_calls = tracked.model_calls
                    worker_generation = tracked.worker_generation
                    cancellation_epoch = tracked.cancellation_epoch
                    remaining_timeout = _remaining_active_timeout(tracked)
                else:
                    active_resume_reference = None
                    initial_prompt_tokens = 0
                    initial_completion_tokens = 0
                    initial_tool_calls = 0
                    initial_model_calls = 0
                    worker_generation = 1
                    cancellation_epoch = 0
                    remaining_timeout = effective_timeout_seconds
            if tracked is not None:
                _publish_job_event(parent_agent, tracked)
            resume_directives = (
                tuple(
                    directive.model_text() for directive in self.drain_messages(job_id)
                )
                if active_resume_reference
                else ()
            )
            if active_resume_reference:
                resume_directives = (*resume_directives, _resume_workspace_notice())
            try:
                if remaining_timeout <= 0:
                    return SubagentResult(
                        status="timed_out",
                        summary="Sub-agent active execution timeout exhausted.",
                        partial=True,
                    )
                return run_subagent_task(
                    parent_agent=parent_agent,
                    task=task,
                    mode=mode,
                    max_rounds=effective_max_rounds,
                    timeout_seconds=remaining_timeout,
                    model_profile_name=model_profile_name,
                    cancel_event=cancel_event,
                    job_id=job_id,
                    goal_id=job.goal_id,
                    context_mode=context_mode,
                    worktree=worktree,
                    resume_reference=active_resume_reference,
                    resume_directives=resume_directives,
                    initial_prompt_tokens=initial_prompt_tokens,
                    initial_completion_tokens=initial_completion_tokens,
                    initial_tool_calls=initial_tool_calls,
                    initial_model_calls=initial_model_calls,
                    worker_generation=worker_generation,
                    cancellation_epoch=cancellation_epoch,
                    max_tool_calls=max_tool_calls,
                    max_tokens=max_tokens,
                    working_directory=working_directory,
                )
            finally:
                with self._slot_cv:
                    self._active_explore = max(0, self._active_explore - 1)
                    self._slot_cv.notify_all()

        # Register the job before submission. A very fast Future may invoke its
        # callback immediately; it must always find the tracked job.
        with self._lock:
            active_jobs = self._active_job_count_locked()
            if active_jobs >= _MAX_ACTIVE_SUBAGENTS:
                raise SubagentCapacityError(active_jobs)
            self._jobs[job_id] = job
            self._terminal_published[job_id] = threading.Event()
            self._message_queues[job_id] = deque()
            self._cancel_events[job_id] = cancel_event
        _publish_job_event(parent_agent, job)

        def _on_done(done: Future) -> None:
            schedule_verify = False
            resume_immediately = False
            with self._slot_cv:
                tracked = self._jobs.get(job_id)
                if tracked is None:
                    return
                tracked.finished_at = time.time()
                tracked.last_activity_at = tracked.finished_at
                if done.cancelled():
                    tracked.status = "cancelled"
                    tracked.error = "Sub-agent cancelled before it started."
                else:
                    try:
                        result = done.result()
                    except Exception as e:  # pragma: no cover - defensive
                        tracked.error = str(e)
                        tracked.status = "failed"
                    else:
                        if isinstance(result, SubagentResult):
                            tracked.structured_result = result
                            tracked.prompt_tokens = result.prompt_tokens
                            tracked.completion_tokens = result.completion_tokens
                            tracked.tool_calls = result.tool_uses
                            tracked.model_calls = result.model_calls
                            tracked.usage_uncertain = result.usage_uncertain
                            tracked.resume_ready = result.resume_ready
                            tracked.active_seconds += result.duration_seconds
                        if tracked.cancel_requested:
                            if tracked.status != "timed_out":
                                tracked.status = (
                                    result.status
                                    if isinstance(result, SubagentResult)
                                    and result.status in {"cancelled", "killed"}
                                    else "cancelled"
                                )
                            tracked.result = None
                            if tracked.status != "timed_out":
                                tracked.error = (
                                    "Sub-agent cancelled; late result quarantined."
                                )
                            result = None
                        result_text = (
                            result.model_text()
                            if isinstance(result, SubagentResult)
                            else str(result)
                        )
                        if result is None:
                            pass
                        elif isinstance(result, SubagentResult) and result.status in {
                            "cancelled",
                            "killed",
                            "timed_out",
                        }:
                            tracked.structured_result = result
                            tracked.result = result.summary
                            tracked.status = result.status
                            tracked.error = result.summary
                        elif (
                            isinstance(result, SubagentResult)
                            and result.status == "blocked"
                        ):
                            tracked.structured_result = result
                            tracked.result = result.summary
                            tracked.resume_reference = result.transcript_ref
                            tracked.prompt_tokens = result.prompt_tokens
                            tracked.completion_tokens = result.completion_tokens
                            tracked.tool_calls = result.tool_uses
                            tracked.model_calls = result.model_calls
                            tracked.status = "blocked"
                            tracked.finished_at = None
                            tracked.error = None
                            self._arm_guidance_deadline_locked(tracked, preserve=True)
                            resume_immediately = tracked.resume_ready or bool(
                                self._message_queues.get(job_id)
                            )
                            if resume_immediately:
                                tracked.resume_ready = False
                                tracked.status = "resuming"
                                tracked.guidance_request_id = None
                        elif isinstance(result, SubagentResult) and result.status in {
                            "failed",
                            "error",
                            "unverified",
                            "indeterminate",
                        }:
                            tracked.structured_result = result
                            tracked.result = result.summary
                            tracked.worktree_path = result.worktree_path
                            tracked.status = (
                                "indeterminate"
                                if result.status == "indeterminate"
                                else "failed"
                            )
                            tracked.error = result.summary
                        elif "[Sub-agent finished status=cancelled]" in result_text:
                            tracked.status = "cancelled"
                            tracked.error = "Sub-agent cancelled."
                        elif tracked.generation != self._generation:
                            tracked.status = "stale"
                            tracked.error = "Sub-agent completed for an inactive session generation."
                        else:
                            structured = _coerce_subagent_result(result)
                            tracked.structured_result = structured
                            tracked.result = structured.summary
                            tracked.worktree_path = structured.worktree_path
                            if structured.status == "ok":
                                tracked.status = "completed"
                                schedule_verify = (
                                    tracked.mode == "execute" and auto_verify
                                )
                            else:
                                tracked.status = "failed"
                                tracked.error = structured.summary
                if (
                    tracked.generation == self._generation
                    and self._is_actionable_terminal(tracked)
                    and not schedule_verify
                ):
                    dependency = (
                        self._jobs.get(tracked.parent_job_id or "")
                        if tracked.mode == "verify"
                        else None
                    )
                    if dependency is not None and self._is_actionable_terminal(
                        dependency
                    ):
                        self._enqueue_completion_locked(dependency)
                    self._enqueue_completion_locked(tracked)
                self._slot_cv.notify_all()
            _publish_job_event(parent_agent, tracked)

            if resume_immediately:
                scheduler = self._job_schedulers.get(job_id)
                if callable(scheduler):
                    scheduler()

            if schedule_verify:
                verification_root = tracked.worktree_path or (
                    getattr(parent_agent, "runtime_working_directory", None)
                    or str(Path.cwd())
                )
                verification_task = (
                    f"Verify execute job {tracked.id}. Inspect its reported changes, "
                    "run the narrowest relevant tests or diagnostics, and report "
                    "objective evidence. Do not modify implementation files. "
                    f"Execution root: {verification_root}"
                )
                try:
                    verification_id = self.submit_background(
                        parent_agent=parent_agent,
                        task=verification_task,
                        mode="verify",
                        max_rounds=min(effective_max_rounds, 20),
                        timeout_seconds=effective_timeout_seconds,
                        model_profile_name=model_profile_name,
                        context_mode="minimal",
                        parent_job_id=tracked.id,
                        depth=tracked.depth,
                        max_tool_calls=max_tool_calls,
                        max_tokens=max_tokens,
                        auto_verify=False,
                        working_directory=verification_root,
                    )
                except Exception as error:  # fail visible, never strand dependency
                    with self._slot_cv:
                        tracked.error = (
                            "Automatic verification could not start: " + str(error)
                        )
                        if self._is_actionable_terminal(tracked):
                            self._enqueue_completion_locked(tracked)
                        self._slot_cv.notify_all()
                    _publish_job_event(parent_agent, tracked)
                else:
                    with self._lock:
                        tracked.verification_job_id = verification_id
                    _publish_job_event(parent_agent, tracked)

            if tracked.status in _TERMINAL_JOB_STATUSES:
                published = self._terminal_published.get(job_id)
                if published is not None:
                    published.set()
                with self._slot_cv:
                    self._slot_cv.notify_all()

            # The parent drains this mailbox at an API-safe boundary. Worker
            # callbacks never mutate parent history directly.

        def _schedule() -> bool:
            return self._submit_worker(
                job_id, _runner, _on_done, allowed_statuses={"queued", "resuming"}
            )

        with self._lock:
            self._job_schedulers[job_id] = _schedule
        _schedule()
        return job_id

    def _submit_worker(
        self,
        job_id: str,
        runner: Callable[[], str | SubagentResult],
        on_done: Callable[[Future], None],
        *,
        allowed_statuses: set[str],
    ) -> bool:
        """Register the future under lock before attaching a potentially synchronous callback."""
        with self._lock:
            tracked = self._jobs.get(job_id)
            current = self._futures.get(job_id)
            if (
                tracked is None
                or self._shutdown
                or tracked.status not in allowed_statuses
                or (current is not None and not current.done())
            ):
                return False
            future = self._explore_pool.submit(runner)
            self._futures[job_id] = future
        future.add_done_callback(on_done)
        return True

    def list_jobs(self) -> list[SubagentJob]:
        with self._lock:
            jobs = list(self._jobs.values())
        return sorted(jobs, key=lambda item: item.created_at, reverse=True)

    def restore_from_history(self, parent_agent, events) -> int:
        # A parked job may resume long after restore. Resolve the runner at dispatch.
        return restore.restore_from_history(
            self,
            parent_agent,
            events,
            run_task=lambda **kwargs: run_subagent_task(**kwargs),
            submit=self._submit_worker,
            coerce_result=_coerce_subagent_result,
        )

    def get_job(self, job_id: str) -> SubagentJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def register_child_agent(
        self,
        agent_id: str,
        depth: int,
        *,
        parent_agent_id: str,
        job_id: str | None = None,
    ) -> None:
        with self._lock:
            if depth > self._max_depth:
                raise ValueError(f"Sub-agent depth limit reached ({self._max_depth})")
            self._registered_agents[agent_id] = depth
            self._agent_parents[agent_id] = parent_agent_id
            self._agent_generations[agent_id] = self._generation
            if job_id:
                self._agent_jobs[agent_id] = job_id

    def send_to_parent(
        self,
        sender_agent_id: str,
        message: str,
        *,
        kind: SubagentMessageKind = "milestone",
        reply_to: str | None = None,
    ) -> bool:
        """Queue one child report for its immediate parent agent."""
        return mailbox.send_to_parent(
            self, sender_agent_id, message, kind=kind, reply_to=reply_to
        )

    def queue_to_parent(
        self,
        sender_agent_id: str,
        message: str,
        *,
        kind: SubagentMessageKind = "milestone",
        reply_to: str | None = None,
    ) -> SubagentCommunication | None:
        """Queue and return one typed child report for its immediate parent."""
        return mailbox.queue_to_parent(
            self, sender_agent_id, message, kind=kind, reply_to=reply_to
        )

    def request_guidance(
        self,
        sender_agent_id: str,
        question: str,
        *,
        context: str | None = None,
    ) -> SubagentCommunication | None:
        """Begin a ledgered parking transition and publish one blocker."""
        return mailbox.request_guidance(
            self, sender_agent_id, question, context=context
        )

    def record_progress(
        self,
        sender_agent_id: str,
        *,
        phase: str,
        summary: str,
        next_step: str | None = None,
    ) -> bool:
        """Project child-owned progress into its authoritative job snapshot."""
        return mailbox.record_progress(
            self, sender_agent_id, phase=phase, summary=summary, next_step=next_step
        )

    def record_tool_activity(self, sender_agent_id: str, tool_name: str | None) -> bool:
        """Record a newly started broker call or clear its active indicator."""
        return mailbox.record_tool_activity(self, sender_agent_id, tool_name)

    def commit_worker_checkpoint(
        self,
        job_id: str,
        reference: str,
        checkpoint,
        *,
        resume_ready: bool = False,
    ) -> bool:
        """Durably project a provider-safe checkpoint before ParkAck."""
        return mailbox.commit_worker_checkpoint(
            self, job_id, reference, checkpoint, resume_ready=resume_ready
        )

    def drain_parent_messages(
        self, parent_agent_id: str
    ) -> list[SubagentCommunication]:
        return mailbox.drain_parent_messages(self, parent_agent_id)

    def acknowledge_parent_message(self, item_id: str) -> bool:
        """Remove a safely injected mailbox item and persist its watermark."""
        return mailbox.acknowledge_parent_message(self, item_id)

    def release_parent_message(self, item_id: str) -> None:
        """Return an uncommitted claim to the mailbox for a later safe boundary."""
        return mailbox.release_parent_message(self, item_id)

    def wait_for_parent_activity(
        self, parent_agent_id: str, *, timeout: float = 0.1
    ) -> bool:
        """Wait briefly for an actionable completion or child-to-parent message."""
        return mailbox.wait_for_parent_activity(self, parent_agent_id, timeout=timeout)

    def _has_parent_activity_locked(self, parent_agent_id: str) -> bool:
        return any(
            self._jobs.get(job_id) is not None
            and self._jobs[job_id].parent_agent_id == parent_agent_id
            and self._jobs[job_id].generation == self._generation
            for job_id in self._completion_mailbox
        ) or any(
            item.recipient_agent_id == parent_agent_id
            and item.generation == self._generation
            and item.item_id not in self._claimed_parent_messages
            for item in self._parent_messages
        )

    def _allocate_sequence_locked(self) -> int:
        seq = self._next_sequence
        self._next_sequence += 1
        return seq

    @staticmethod
    def _is_actionable_terminal(job: SubagentJob) -> bool:
        return job.status in _TERMINAL_JOB_STATUSES and job.status != "stale"

    def _enqueue_completion_locked(self, job: SubagentJob) -> None:
        if job.id in self._completion_mailbox:
            return
        job.completion_seq = self._allocate_sequence_locked()
        self._completion_mailbox.append(job.id)

    def send_message(
        self,
        job_id: str,
        message: str,
        *,
        sender_agent_id: str | None = None,
        source: Literal["parent", "human"] = "parent",
    ) -> bool:
        """Queue a message for a running worker; it is consumed next model round."""
        return mailbox.send_message(
            self, job_id, message, sender_agent_id=sender_agent_id, source=source
        )

    def queue_message(
        self,
        job_id: str,
        message: str,
        *,
        sender_agent_id: str | None = None,
        source: Literal["parent", "human"] = "parent",
    ) -> SubagentDirective | None:
        """Queue and return one typed directive for a running child."""
        return mailbox.queue_message(
            self, job_id, message, sender_agent_id=sender_agent_id, source=source
        )

    def drain_messages(self, job_id: str) -> list[SubagentDirective]:
        return mailbox.drain_messages(self, job_id)

    def follow_up(
        self,
        *,
        parent_agent,
        job_id: str,
        message: str,
        timeout_seconds: int | None = None,
    ) -> str:
        """Resume a completed explore agent transcript as a new invocation."""
        return mailbox.follow_up(
            self,
            parent_agent=parent_agent,
            job_id=job_id,
            message=message,
            timeout_seconds=timeout_seconds,
        )

    def drain_completed_for_parent(
        self,
        *,
        parent_state_lock: threading.Lock | None = None,
        parent_agent_id: str | None = None,
    ) -> list[SubagentJob]:
        return mailbox.drain_completed_for_parent(
            self, parent_state_lock=parent_state_lock, parent_agent_id=parent_agent_id
        )

    def cleanup_worktree(self, job_id: str) -> bool:
        job = self.get_job(job_id)
        if job is None or not job.worktree_path:
            return False
        remove_worktree(job.worktree_path)
        job.worktree_path = None
        return True

    def wait_job(self, job_id: str, timeout: float | None = None) -> SubagentJob | None:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._lock:
            future = self._futures.get(job_id)
            terminal_published = self._terminal_published.get(job_id)
        if future is None:
            return None

        try:
            future.result(timeout=timeout)
        except FutureTimeoutError:
            return self.get_job(job_id)
        except Exception:
            # The done callback owns the public failed/stale terminal state.
            pass

        with self._slot_cv:
            job = self._jobs.get(job_id)
            while job is not None and (
                job.status not in _TERMINAL_JOB_STATUSES
                or (terminal_published is not None and not terminal_published.is_set())
            ):
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    break
                self._slot_cv.wait(timeout=remaining)
                job = self._jobs.get(job_id)
            return job

    def cancel_job(self, job_id: str) -> bool:
        """Request cancellation and prevent later parent injection."""
        with self._slot_cv:
            job = self._jobs.get(job_id)
            event = self._cancel_events.get(job_id)
            future = self._futures.get(job_id)
            if job is None or event is None or job.status in _TERMINAL_JOB_STATUSES:
                return False
            job.cancel_requested = True
            job.cancellation_epoch += 1
            job.cancellation_id = f"cancel_{job.id}_{job.cancellation_epoch}"
            job.usage_uncertain = job.status not in {"queued", "blocked"}
            self._cancel_guidance_timer_locked(job.id)
            job.guidance_deadline_at = None
            event.set()
            was_blocked = job.status == "blocked"
            job.status = "cancelled" if was_blocked else "cancelling"
            if was_blocked:
                job.finished_at = time.time()
                job.guidance_request_id = None
                job.error = "Sub-agent cancelled while awaiting guidance."
                self._enqueue_completion_locked(job)
            self._slot_cv.notify_all()
        self._cancel_job_approvals(job_id)
        if was_blocked:
            if self._root_agent is not None:
                _publish_job_event(self._root_agent, job)
            published = self._terminal_published.get(job_id)
            if published is not None:
                published.set()
            with self._slot_cv:
                self._slot_cv.notify_all()
            return True
        # Future.cancel() may invoke callbacks synchronously. Never call it
        # while holding the manager lock because callbacks acquire that lock.
        cancelled_before_start = future is not None and future.cancel()
        if cancelled_before_start:
            with self._lock:
                job.status = "cancelled"
                job.finished_at = job.finished_at or time.time()
        return True

    def _cancel_job_approvals(self, job_id: str) -> int:
        root = self._root_agent
        provider = getattr(root, "approval_provider", None)
        coordinator = getattr(provider, "coordinator", None)
        cancel_matching = getattr(coordinator, "cancel_matching", None)
        if not callable(cancel_matching):
            return 0
        request_ids = [
            str(request_id)
            for request_id in cast(
                Iterable[object],
                cancel_matching(
                    lambda request: request.metadata.get("subagent_job_id") == job_id,
                    reason=f"sub-agent {job_id} cancelled",
                )
                or (),
            )
        ]
        interactor = getattr(root, "ui_interactor", None)
        cancel_interaction = getattr(interactor, "cancel", None)
        if callable(cancel_interaction):
            for request_id in request_ids:
                cancel_interaction(
                    request_id,
                    reason=f"sub-agent {job_id} cancelled",
                )
        return len(request_ids)

    def advance_generation(
        self,
        *,
        generation: int | None = None,
        cancel_pending: bool = True,
    ) -> int:
        """Start a new parent session generation.

        Results from older generations remain inspectable but can never be
        injected into the new parent conversation.
        """
        with self._slot_cv:
            next_generation = (
                self._generation + 1 if generation is None else int(generation)
            )
            if next_generation <= self._generation:
                raise ValueError("session generation must increase monotonically")
            self._generation = next_generation
            self._parent_messages.clear()
            self._claimed_parent_messages.clear()
            self._completion_mailbox.clear()
            old_ids = [
                job.id
                for job in self._jobs.values()
                if job.generation < self._generation
                and job.status
                in {"queued", "running", "parking", "blocked", "resuming", "cancelling"}
            ]
        if cancel_pending:
            for job_id in old_ids:
                self.cancel_job(job_id)
        return self._generation

    def prune(self, *, keep: int = 100) -> int:
        """Remove oldest terminal jobs while retaining recent diagnostics."""
        with self._lock:
            finished = sorted(
                (
                    job
                    for job in self._jobs.values()
                    if job.status in _TERMINAL_JOB_STATUSES
                ),
                key=lambda job: job.finished_at or job.created_at,
                reverse=True,
            )
            remove_ids = {job.id for job in finished[max(0, keep) :]}
            for job_id in remove_ids:
                self._jobs.pop(job_id, None)
                self._futures.pop(job_id, None)
                self._terminal_published.pop(job_id, None)
                self._job_schedulers.pop(job_id, None)
                self._cancel_events.pop(job_id, None)
                self._message_queues.pop(job_id, None)
            return len(remove_ids)

    def shutdown(self, *, wait: bool = True) -> None:
        """Cancel all jobs and release the worker pool exactly once."""
        with self._slot_cv:
            if self._shutdown:
                return
            self._shutdown = True
            active_ids = list(self._cancel_events)
            timers = list(self._guidance_timers.values())
            self._guidance_timers.clear()
            self._slot_cv.notify_all()
        for timer in timers:
            timer.cancel()
        for job_id in active_ids:
            self.cancel_job(job_id)
        self._explore_pool.shutdown(wait=wait, cancel_futures=True)

    def _cancel_guidance_timer_locked(self, job_id: str) -> None:
        timer = self._guidance_timers.pop(job_id, None)
        if timer is not None:
            timer.cancel()

    def _arm_guidance_deadline_locked(
        self, job: SubagentJob, *, preserve: bool = False
    ) -> None:
        self._cancel_guidance_timer_locked(job.id)
        if not preserve or job.guidance_deadline_at is None:
            job.guidance_deadline_at = time.time() + self._guidance_timeout_seconds
        expected_deadline = job.guidance_deadline_at
        delay = max(0.0, expected_deadline - time.time())
        timer = threading.Timer(
            delay,
            self._expire_guidance,
            args=(job.id, expected_deadline),
        )
        timer.daemon = True
        self._guidance_timers[job.id] = timer
        timer.start()

    def _expire_guidance(self, job_id: str, expected_deadline: float) -> None:
        with self._slot_cv:
            job = self._jobs.get(job_id)
            if (
                job is None
                or job.status != "blocked"
                or job.guidance_deadline_at != expected_deadline
            ):
                return
            self._guidance_timers.pop(job_id, None)
            job.cancel_requested = True
            job.cancellation_epoch += 1
            job.cancellation_id = f"guidance_timeout_{job.id}_{job.cancellation_epoch}"
            job.status = "timed_out"
            job.finished_at = time.time()
            job.last_activity_at = job.finished_at
            job.guidance_request_id = None
            job.guidance_deadline_at = None
            job.error = "Sub-agent guidance deadline expired."
            self._enqueue_completion_locked(job)
            self._slot_cv.notify_all()
        if self._root_agent is not None:
            _publish_job_event(self._root_agent, job)
        published = self._terminal_published.get(job_id)
        if published is not None:
            published.set()
        with self._slot_cv:
            self._slot_cv.notify_all()


def get_subagent_manager(agent) -> SubagentManager:
    manager = getattr(agent, "_subagent_manager", None)
    if isinstance(manager, SubagentManager):
        manager.bind_root_agent(agent)
        return manager

    default_rounds = getattr(agent, "max_rounds", 50)
    manager = SubagentManager(
        max_parallel_explore=2,
        default_max_rounds=default_rounds,
        parent_agent_id=getattr(agent, "agent_id", None),
        initial_generation=getattr(agent, "session_generation", 0),
        max_depth=1,
    )
    manager.bind_root_agent(agent)
    agent._subagent_manager = manager
    return manager


def run_subagent_task(
    *,
    parent_agent,
    task: str,
    mode: str,
    max_rounds: int = _DEFAULT_MAX_ROUNDS,
    timeout_seconds: int = _DEFAULT_TIMEOUT_SECONDS,
    **kwargs,
) -> str | SubagentResult:
    """Run one sub-agent task with isolated message history."""
    if mode not in _VALID_SUBAGENT_MODES:
        raise ValueError(f"Unknown sub-agent mode: {mode}")

    effective_max_rounds = _clamp_subagent_rounds(max_rounds)
    effective_timeout_seconds = _clamp_timeout_seconds(timeout_seconds)
    return execution.run_subagent_task(
        manager=get_subagent_manager(parent_agent),
        parent_agent=parent_agent,
        task=task,
        mode=mode,
        max_rounds=effective_max_rounds,
        timeout_seconds=effective_timeout_seconds,
        llm_kwargs_fn=_subagent_llm_kwargs,
        isolated_worker_runner=run_isolated_worker,
        **kwargs,
    )
