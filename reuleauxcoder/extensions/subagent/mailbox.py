"""Subagent jobs, events and bidirectional mailboxes sharing the manager's lock."""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, replace
import hashlib
import json
import threading
import time
from typing import Literal
import uuid

from reuleauxcoder.domain.agent.events import AgentEvent
from reuleauxcoder.extensions.subagent.models import SubagentResult


_VALID_SUBAGENT_MODES = frozenset({"explore", "execute", "verify"})
_DEFAULT_MAX_ROUNDS = 50
_DEFAULT_TIMEOUT_SECONDS = 300
_MAX_TIMEOUT_SECONDS = 3_600
_DEFAULT_GUIDANCE_TIMEOUT_SECONDS = 3_600
_MAX_ACTIVE_SUBAGENTS = 4
_TERMINAL_JOB_STATUSES = frozenset({
    "completed", "failed", "cancelled", "killed", "timed_out", "indeterminate", "stale"
})
SubagentMessageKind = Literal[
    "reply", "milestone", "amendment", "warning", "approval_needed", "partial", "guidance"
]


class SubagentCapacityError(RuntimeError):
    """Raised when the root already owns the global active-agent limit."""

    def __init__(self, active: int, maximum: int = _MAX_ACTIVE_SUBAGENTS):
        self.active = active
        self.maximum = maximum
        super().__init__(
            f"Subagent capacity full ({active}/{maximum} active); wait for a child "
            "to finish or interrupt one before spawning another."
        )


@dataclass(slots=True)
class SubagentJob:
    """Tracked background sub-agent job."""

    id: str
    mode: str
    task: str
    status: str
    created_at: float
    parent_agent_id: str | None = None
    parent_session_id: str | None = None
    started_at: float | None = None
    finished_at: float | None = None
    timeout_seconds: int | None = None
    result: str | None = None
    error: str | None = None
    injected_to_parent: bool = False
    generation: int = 0
    cancel_requested: bool = False
    parent_job_id: str | None = None
    depth: int = 0
    context_mode: str = "recent"
    structured_result: SubagentResult | None = None
    progress: tuple[str, ...] = ()
    worktree_path: str | None = None
    max_tool_calls: int | None = None
    max_tokens: int | None = None
    completion_seq: int | None = None
    verification_job_id: str | None = None
    verification_for: str | None = None
    working_directory: str | None = None
    guidance_request_id: str | None = None
    guidance_deadline_at: float | None = None
    resume_reference: str | None = None
    prompt_tokens: int = 0
    goal_id: str | None = None
    completion_tokens: int = 0
    tool_calls: int = 0
    worker_generation: int = 0
    model_calls: int = 0
    cancellation_epoch: int = 0
    current_tool: str | None = None
    last_activity_at: float | None = None
    max_rounds: int = _DEFAULT_MAX_ROUNDS
    model_profile_name: str | None = None
    auto_verify: bool = True
    agent_id: str | None = None
    cancellation_id: str | None = None
    usage_uncertain: bool = False
    resume_ready: bool = False
    active_seconds: float = 0.0


@dataclass(frozen=True, slots=True)
class SubagentCommunication:
    item_id: str
    seq: int
    sender_agent_id: str
    sender_job_id: str | None
    recipient_agent_id: str
    content: str
    created_at: float
    generation: int
    kind: SubagentMessageKind = "milestone"
    reply_to: str | None = None
    content_hash: str = ""


@dataclass(frozen=True, slots=True)
class SubagentDirective:
    directive_id: str
    seq: int
    target_job_id: str
    sender_agent_id: str
    content: str
    created_at: float
    generation: int
    content_hash: str
    source: Literal["parent", "human"] = "parent"

    def model_text(self) -> str:
        return (
            f"directive_id={self.directive_id}\n"
            f"sender_agent_id={self.sender_agent_id}\n"
            f"source={self.source}\n\n"
            f"{self.content}"
        )


def _clamp_subagent_rounds(value: int | None, default: int = _DEFAULT_MAX_ROUNDS) -> int:
    base = default if value is None else int(value)
    return max(1, min(base, _DEFAULT_MAX_ROUNDS))


def _clamp_timeout_seconds(
    value: int | None,
    default: int = _DEFAULT_TIMEOUT_SECONDS,
    maximum: int = _MAX_TIMEOUT_SECONDS,
) -> int:
    base = default if value is None else int(value)
    maximum = max(1, int(maximum))
    return max(1, min(base, maximum))


def _optional_int(value) -> int | None:
    return None if value is None else int(value)


def _optional_float(value) -> float | None:
    return None if value is None else float(value)


def _remaining_active_timeout(job: SubagentJob) -> int:
    configured = job.timeout_seconds or _DEFAULT_TIMEOUT_SECONDS
    remaining = float(configured) - max(0.0, job.active_seconds)
    if remaining <= 0:
        return 0
    # Round down within the cumulative budget, subject to the worker's one-second minimum.
    return max(1, int(remaining))


def _subagent_item_hash(**payload) -> str:
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _delivery_state(job: SubagentJob, parent_agent=None) -> str:
    if job.injected_to_parent:
        replay = getattr(getattr(parent_agent, "state", None), "replay", None)
        items = getattr(replay, "items", ())
        if any(f"id={job.id}" in str(item.get("content", "")) for item in items):
            requests = getattr(getattr(parent_agent, "state", None), "requests", ())
            request_id = requests[-1].request_id if requests else "latest"
            return f"included in parent request {request_id}"
        return "injected; next parent request"
    if job.status not in _TERMINAL_JOB_STATUSES:
        return "working"
    if job.mode == "execute" and job.auto_verify and not job.injected_to_parent:
        return "verifying" if job.verification_job_id else "verification pending"
    return "result queued for parent"


# Keep runtime-only fields out of persisted history, including future additions.
_JOB_HISTORY_FIELDS = (
    "mode", "task", "status", "created_at", "started_at", "finished_at",
    "timeout_seconds", "result", "error", "generation", "parent_session_id",
    "parent_job_id", "depth", "context_mode", "worktree_path", "verification_job_id",
    "verification_for", "working_directory", "guidance_request_id", "guidance_deadline_at",
    "resume_reference", "prompt_tokens", "goal_id", "completion_tokens", "tool_calls",
    "worker_generation", "model_calls", "cancellation_epoch", "progress", "current_tool",
    "last_activity_at", "max_rounds", "model_profile_name", "auto_verify", "agent_id",
    "cancellation_id", "usage_uncertain", "resume_ready", "active_seconds",
)


def _publish_job_event(parent_agent, job: SubagentJob) -> None:
    """Best-effort lifecycle projection; execution never depends on a UI."""
    ledger = getattr(parent_agent, "history_ledger", None)
    if ledger is not None:
        payload: dict[str, object] = {"job_id": job.id}
        for name in _JOB_HISTORY_FIELDS:
            payload[name] = list(job.progress) if name == "progress" else getattr(job, name)
        ledger.append(
            "subagent_job_changed",
            payload,
            agent_id=getattr(parent_agent, "agent_id", None),
            parent_agent_id=job.parent_agent_id,
            job_id=job.id,
            turn_id=getattr(parent_agent, "_current_turn_id", None),
        )
        persist = getattr(parent_agent, "persist_runtime_snapshot", None)
        if callable(persist):
            persist()
    emit = getattr(parent_agent, "_emit_event", None)
    if callable(emit):
        emit(AgentEvent.subagent_completed(
            job_id=job.id, mode=job.mode, task=job.task, status=job.status,
            result=job.result if job.status == "completed" else None,
            error=job.error,
            activity=(
                _delivery_state(job) if job.status in _TERMINAL_JOB_STATUSES
                else job.progress[1] if len(job.progress) > 1 else None
            ),
            current_tool=job.current_tool,
            tool_calls=job.tool_calls,
            max_tool_calls=job.max_tool_calls,
            tokens=job.prompt_tokens + job.completion_tokens,
            max_tokens=job.max_tokens,
            blocker=(job.error or job.guidance_request_id) if job.status == "blocked" else None,
            child_agent_id=job.agent_id,
        ))


def _publish_communication_event(parent_agent, item: SubagentCommunication, *, status: str) -> None:
    """Persist mailbox enqueue/ack so crash recovery is exactly-once."""
    ledger = getattr(parent_agent, "history_ledger", None)
    if ledger is None:
        return
    ledger.append(
        f"subagent_communication_{status}",
        {**asdict(item), "direction": "child_to_parent"},
        agent_id=item.sender_agent_id, parent_agent_id=item.recipient_agent_id,
        job_id=item.sender_job_id, turn_id=getattr(parent_agent, "_current_turn_id", None),
    )
    persist = getattr(parent_agent, "persist_runtime_snapshot", None)
    if callable(persist):
        persist()


def _publish_directive_event(state, item: SubagentDirective, *, status: str) -> None:
    parent_agent = state._root_agent
    generation = state._generation
    ledger = getattr(parent_agent, "history_ledger", None)
    if ledger is None:
        return
    ledger.append(
        f"subagent_communication_{status}",
        {
            "item_id": item.directive_id, "direction": "parent_to_child",
            "target_job_id": item.target_job_id, "sender_agent_id": item.sender_agent_id,
            "content": item.content, "generation": generation, "seq": item.seq,
            "content_hash": item.content_hash, "source": item.source,
        },
        agent_id=item.sender_agent_id,
        job_id=item.target_job_id,
        turn_id=getattr(parent_agent, "_current_turn_id", None),
    )
    persist = getattr(parent_agent, "persist_runtime_snapshot", None)
    if callable(persist):
        persist()


def send_to_parent(state, sender_agent_id, message, *, kind, reply_to) -> bool:
    return state.queue_to_parent(
        sender_agent_id, message, kind=kind, reply_to=reply_to
    ) is not None


def queue_to_parent(
    state, sender_agent_id, message, *, kind, reply_to
) -> SubagentCommunication | None:
    text = message.strip()
    with state._lock:
        recipient = state._agent_parents.get(sender_agent_id)
        if (
            not text
            or recipient is None
            or state._agent_generations.get(sender_agent_id) != state._generation
        ):
            return None
        seq = state._allocate_sequence_locked()
        payload: dict = dict(
            sender_agent_id=sender_agent_id, sender_job_id=state._agent_jobs.get(sender_agent_id),
            recipient_agent_id=recipient, content=text, generation=state._generation,
            kind=kind, reply_to=reply_to,
        )
        queued = SubagentCommunication(
            item_id=f"sc_{uuid.uuid4().hex[:12]}", seq=seq, created_at=time.time(),
            content_hash=_subagent_item_hash(**payload), **payload,
        )
        state._parent_messages.append(queued)
        state._slot_cv.notify_all()
    _publish_communication_event(state._root_agent, queued, status="queued")
    return queued


def request_guidance(state, sender_agent_id, question, *, context) -> SubagentCommunication | None:
    """Begin a ledgered parking transition and publish one blocker."""
    text = question.strip()
    if context and context.strip():
        text = f"{text}\n\nContext:\n{context.strip()}"
    with state._lock:
        job_id = state._agent_jobs.get(sender_agent_id)
        job = state._jobs.get(job_id or "")
        if job is None or job.status != "running":
            return None
        job.status = "parking"
    item = state.queue_to_parent(sender_agent_id, text, kind="guidance")
    if item is None:
        with state._lock:
            if job.status == "parking":
                job.status = "running"
        return None
    with state._lock:
        job.guidance_request_id = item.item_id
    _publish_job_event(state._root_agent, job)
    return item


def record_progress(state, sender_agent_id, *, phase, summary, next_step) -> bool:
    with state._lock:
        job = state._jobs.get(state._agent_jobs.get(sender_agent_id, ""))
        if job is None or job.status not in {"running", "parking"}:
            return False
        job.progress = tuple(filter(None, (phase.strip(), summary.strip(), next_step)))
        job.last_activity_at = time.time()
    _publish_job_event(state._root_agent, job)
    return True


def record_tool_activity(state, sender_agent_id, tool_name) -> bool:
    with state._lock:
        job = state._jobs.get(state._agent_jobs.get(sender_agent_id, ""))
        if job is None or job.status not in {"running", "parking"}:
            return False
        job.current_tool = tool_name
        if tool_name is not None:
            job.tool_calls += 1
        job.last_activity_at = time.time()
    _publish_job_event(state._root_agent, job)
    return True


def commit_worker_checkpoint(state, job_id, reference, checkpoint, *, resume_ready) -> bool:
    """Durably project a provider-safe checkpoint before ParkAck."""
    with state._lock:
        job = state._jobs.get(job_id)
        if job is None or job.generation != state._generation:
            return False
        if job.status not in {"parking", "running"} or job.cancel_requested:
            return False
        if job.guidance_request_id and checkpoint.guidance_request_id != job.guidance_request_id:
            return False
        job.status = "blocked"
        job.resume_reference = reference
        job.prompt_tokens = checkpoint.prompt_tokens
        job.completion_tokens = checkpoint.completion_tokens
        job.tool_calls = checkpoint.tool_calls
        job.model_calls = checkpoint.model_calls
        job.current_tool = None
        job.last_activity_at = time.time()
        job.resume_ready = resume_ready
        state._arm_guidance_deadline_locked(job)
    _publish_job_event(state._root_agent, job)
    return True


def drain_parent_messages(state, parent_agent_id) -> list[SubagentCommunication]:
    with state._lock:
        selected = [
            item for item in state._parent_messages
            if item.recipient_agent_id == parent_agent_id
            and item.generation == state._generation
            and item.item_id not in state._claimed_parent_messages
        ]
        state._claimed_parent_messages.update(item.item_id for item in selected)
        return sorted(selected, key=lambda item: item.seq)


def acknowledge_parent_message(state, item_id) -> bool:
    """Remove a safely injected mailbox item and persist its watermark."""
    acknowledged = None
    with state._lock:
        retained: deque[SubagentCommunication] = deque()
        while state._parent_messages:
            item = state._parent_messages.popleft()
            if acknowledged is None and item.item_id == item_id:
                acknowledged = item
            else:
                retained.append(item)
        state._parent_messages = retained
        state._claimed_parent_messages.discard(item_id)
    if acknowledged is None:
        return False
    _publish_communication_event(state._root_agent, acknowledged, status="delivered")
    return True


def release_parent_message(state, item_id) -> None:
    with state._lock:
        state._claimed_parent_messages.discard(item_id)
        state._slot_cv.notify_all()


def wait_for_parent_activity(state, parent_agent_id, *, timeout) -> bool:
    with state._slot_cv:
        if state._has_parent_activity_locked(parent_agent_id):
            return True
        state._slot_cv.wait(timeout=max(0.0, timeout))
        return state._has_parent_activity_locked(parent_agent_id)


def send_message(state, job_id, message, *, sender_agent_id, source) -> bool:
    return state.queue_message(
        job_id, message, sender_agent_id=sender_agent_id, source=source
    ) is not None


def queue_message(state, job_id, message, *, sender_agent_id, source) -> SubagentDirective | None:
    text = message.strip()
    if not text or source not in {"parent", "human"}:
        return None
    directive_id = f"sd_{uuid.uuid4().hex[:12]}"
    sender = sender_agent_id or state._parent_agent_id or "root"
    resume = False
    with state._lock:
        job = state._jobs.get(job_id)
        queue = state._message_queues.get(job_id)
        if job is None or queue is None or job.status not in {
            "queued", "running", "parking", "blocked", "resuming"
        }:
            return None
        if job.status == "blocked" and (
            not job.resume_reference or job_id not in state._job_schedulers
        ):
            return None
        seq = state._allocate_sequence_locked()
        payload: dict = dict(
            directive_id=directive_id, seq=seq, target_job_id=job_id,
            sender_agent_id=sender, content=text, generation=state._generation, source=source,
        )
        directive = SubagentDirective(
            created_at=time.time(), content_hash=_subagent_item_hash(**payload), **payload,
        )
        if source == "human" and job.status in {"parking", "blocked", "resuming"}:
            queue.appendleft(directive)
        else:
            queue.append(directive)
        if job.status == "blocked":
            state._cancel_guidance_timer_locked(job.id)
            job.guidance_deadline_at = None
            job.status = "resuming"
            job.guidance_request_id = None
            resume = True
    _publish_directive_event(state, directive, status="queued")
    if resume:
        _publish_job_event(state._root_agent, job)
        scheduler = state._job_schedulers.get(job_id)
        if callable(scheduler):
            scheduler()
    return directive


def drain_messages(state, job_id) -> list[SubagentDirective]:
    with state._lock:
        queue = state._message_queues.get(job_id)
        if queue is None:
            return []
        messages = list(queue)
        queue.clear()
    for directive in messages:
        _publish_directive_event(state, directive, status="delivered")
    return messages


def follow_up(state, *, parent_agent, job_id, message, timeout_seconds) -> str:
    previous = state.get_job(job_id)
    if previous is None or previous.status != "completed":
        raise ValueError("follow-up requires a completed sub-agent job")
    result = previous.structured_result
    return state.submit_background(
        parent_agent=parent_agent, task=message, mode="explore",
        timeout_seconds=timeout_seconds, context_mode="minimal",
        parent_job_id=job_id, depth=previous.depth,
        resume_reference=result.transcript_ref if result is not None else None,
    )


def drain_completed_for_parent(
    state, *, parent_state_lock: threading.Lock | None, parent_agent_id: str | None
) -> list[SubagentJob]:
    """Claim results under the manager lock, then the optional parent state lock."""
    drained: list[SubagentJob] = []
    with state._lock:
        mailbox_ids: list[str] = []
        retained_mailbox: deque[str] = deque()
        while state._completion_mailbox:
            candidate = state._completion_mailbox.popleft()
            job = state._jobs.get(candidate)
            if job is not None and job.generation != state._generation:
                continue
            if parent_agent_id is None or job is None or job.parent_agent_id == parent_agent_id:
                mailbox_ids.append(candidate)
            else:
                retained_mailbox.append(candidate)
        state._completion_mailbox = retained_mailbox
        # Compatibility for restored/older jobs that predate the mailbox.
        mailbox_ids.extend(
            job.id
            for job in state._jobs.values()
            if state._is_actionable_terminal(job)
            and (parent_agent_id is None or job.parent_agent_id == parent_agent_id)
            and job.generation == state._generation
            and not job.injected_to_parent
            and job.id not in mailbox_ids
        )
        for job_id in mailbox_ids:
            job = state._jobs.get(job_id)
            if job is None or job.injected_to_parent or not state._is_actionable_terminal(job):
                continue
            if parent_state_lock is not None:
                parent_state_lock.acquire()
            try:
                # Parent injection may have won the race since the first check.
                if job.injected_to_parent:
                    continue
                job.injected_to_parent = True
                drained.append(replace(job, injected_to_parent=False))
            finally:
                if parent_state_lock is not None:
                    parent_state_lock.release()
    return sorted(
        drained,
        key=lambda item: item.completion_seq if item.completion_seq is not None else float("inf"),
    )
