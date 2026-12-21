"""User steering admissions, interrupt promotion and model-safe delivery."""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from reuleauxcoder.domain.agent.events import AgentEvent
from reuleauxcoder.domain.history import HistoryEvent, HistoryLedger
from reuleauxcoder.domain.images import ChatInput, IMAGE_TURN_KEY, display_content


@dataclass(frozen=True, slots=True)
class PendingUserSteering:
    """One admitted user direction awaiting a model-safe boundary."""

    steering_id: str
    content: str | list[dict]
    generation: int
    turn_id: str
    submission_id: str | None = None


class InterruptIntentOutcome(str, Enum):
    """Authoritative result of interpreting one active-turn interrupt gesture."""

    PROMOTED = "promoted"
    ALREADY_PROMOTED = "already_promoted"
    NOTHING_PENDING = "nothing_pending"
    STOP_REQUESTED = "stop_requested"
    ALREADY_STOPPING = "already_stopping"


@dataclass(frozen=True, slots=True)
class InterruptIntentResult:
    outcome: InterruptIntentOutcome
    steering_ids: tuple[str, ...] = ()
    discarded_count: int = 0
    epoch: int = 0


class _TurnState(Protocol):
    current_round: int
    messages: list[dict]


class _SteeringHost(Protocol):
    agent_id: str
    session_generation: int
    image_turn_id: str | None
    history_ledger: HistoryLedger
    _current_turn_id: str | None
    _stop_event: threading.Event
    _context_revision_lock: threading.RLock
    _context_revision: int
    _steering_lock: threading.Lock
    _pending_user_steering: list[PendingUserSteering]
    _accepting_user_steering: bool
    _round_interrupt_epoch: int
    _round_interrupt_pending: bool
    _turn_attempt_counter: int
    _recovered_discarded_steering_count: int

    @property
    def state(self) -> _TurnState: ...
    def _emit_event(self, event: AgentEvent) -> None: ...
    def persist_runtime_snapshot(self) -> None: ...
    def admit_user_steering(self, text: str | ChatInput, *, persist: bool) -> str | None: ...
    def pending_user_steering_entries(self) -> tuple[PendingUserSteering, ...]: ...
    def _discard_pending_user_steering_locked(self, *, reason: str) -> int: ...


def round_interrupt_epoch(agent: _SteeringHost) -> int:
    with agent._steering_lock:
        return agent._round_interrupt_epoch


def round_interrupt_pending(agent: _SteeringHost) -> bool:
    with agent._steering_lock:
        return agent._round_interrupt_pending


def next_request_attempt_id(agent: _SteeringHost, round_num: int) -> str:
    with agent._steering_lock:
        agent._turn_attempt_counter += 1
        turn_id = agent._current_turn_id or "turn"
        return f"{turn_id}:{round_num}:{agent._turn_attempt_counter}"


def request_interrupt_intent(
    agent: _SteeringHost, *, steering_only: bool = False
) -> InterruptIntentResult:
    with agent._steering_lock:
        if agent._stop_event.is_set():
            return InterruptIntentResult(
                InterruptIntentOutcome.ALREADY_STOPPING, epoch=agent._round_interrupt_epoch
            )
        if agent._round_interrupt_pending:
            if steering_only:
                return InterruptIntentResult(
                    InterruptIntentOutcome.ALREADY_PROMOTED, epoch=agent._round_interrupt_epoch
                )
            discarded = agent._discard_pending_user_steering_locked(reason="turn_stop")
            agent._round_interrupt_pending = False
            agent._stop_event.set()
            return InterruptIntentResult(
                InterruptIntentOutcome.STOP_REQUESTED,
                discarded_count=discarded,
                epoch=agent._round_interrupt_epoch,
            )
        steering_ids = tuple(
            item.steering_id
            for item in agent._pending_user_steering
            if item.generation == agent.session_generation
        )
        if steering_ids:
            agent._round_interrupt_epoch += 1
            agent._round_interrupt_pending = True
            return InterruptIntentResult(
                InterruptIntentOutcome.PROMOTED,
                steering_ids=steering_ids,
                epoch=agent._round_interrupt_epoch,
            )
        if steering_only:
            return InterruptIntentResult(
                InterruptIntentOutcome.NOTHING_PENDING, epoch=agent._round_interrupt_epoch
            )
        agent._stop_event.set()
        return InterruptIntentResult(
            InterruptIntentOutcome.STOP_REQUESTED, epoch=agent._round_interrupt_epoch
        )


def admit_user_steering(
    agent: _SteeringHost, text: str | ChatInput, *, persist: bool = True
) -> str | None:
    content = (
        text.content(agent.image_turn_id or agent._current_turn_id or "")
        if isinstance(text, ChatInput)
        else text.strip()
    )
    if not content:
        return None
    submission_id = text.submission_id if isinstance(text, ChatInput) else None
    with agent._steering_lock:
        if not agent._accepting_user_steering or agent._current_turn_id is None:
            return None
        steering_id = f"steer_{uuid.uuid4().hex}"
        generation = agent.session_generation
        turn_id = agent._current_turn_id
        agent.history_ledger.append(
            "steering_admitted",
            {
                "steering_id": steering_id,
                "turn_id": turn_id,
                "generation": generation,
                "content": content,
                "submission_id": submission_id,
            },
            agent_id=agent.agent_id,
            turn_id=turn_id,
            api_round_id=f"{turn_id}:{agent.state.current_round}",
        )
        agent._pending_user_steering.append(
            PendingUserSteering(steering_id, content, generation, turn_id, submission_id)
        )
    if persist:
        agent.persist_runtime_snapshot()
    return steering_id


def submit_user_steering(
    agent: _SteeringHost, text: str | ChatInput, *, persist: bool = True
) -> bool:
    return agent.admit_user_steering(text, persist=persist) is not None


def has_user_steering(agent: _SteeringHost) -> bool:
    with agent._steering_lock:
        return any(
            item.generation == agent.session_generation
            for item in agent._pending_user_steering
        )


def pending_user_steering(agent: _SteeringHost) -> tuple[str, ...]:
    return tuple(display_content(item.content) for item in agent.pending_user_steering_entries())


def pending_user_steering_entries(agent: _SteeringHost) -> tuple[PendingUserSteering, ...]:
    with agent._steering_lock:
        return tuple(
            item
            for item in agent._pending_user_steering
            if item.generation == agent.session_generation
        )


def _user_message(item: PendingUserSteering, image_turn_id: str | None) -> dict:
    message = {"role": "user", "content": item.content}
    if image_turn_id is not None and isinstance(item.content, list):
        message[IMAGE_TURN_KEY] = image_turn_id
    return message


def drain_user_steering(agent: _SteeringHost, *, attempt_id: str | None = None) -> int:
    """Apply admitted steering to model history at a protocol-safe boundary."""
    applied: list[PendingUserSteering] = []
    # Compression checks the interrupt epoch while holding context. Keep
    # the same order when steering changes context, never the reverse.
    with agent._context_revision_lock, agent._steering_lock:
        pending = agent._pending_user_steering
        agent._pending_user_steering = []
        for item in pending:
            if item.generation != agent.session_generation:
                agent.history_ledger.append(
                    "steering_discarded",
                    {"steering_id": item.steering_id, "reason": "stale_generation"},
                    agent_id=agent.agent_id,
                    turn_id=item.turn_id,
                )
                continue
            agent.history_ledger.append(
                "steering_applied",
                {"steering_id": item.steering_id, "attempt_id": attempt_id},
                agent_id=agent.agent_id,
                turn_id=item.turn_id,
            )
            agent.history_ledger.append_message(
                _user_message(item, agent.image_turn_id),
                source="user_steering",
                agent_id=agent.agent_id,
                turn_id=item.turn_id,
                api_round_id=attempt_id,
                metadata={"steering_id": item.steering_id, "attempt_id": attempt_id},
            )
            applied.append(item)
        if applied:
            with agent._context_revision_lock:
                agent.state.messages.extend(
                    _user_message(item, agent.image_turn_id) for item in applied
                )
                agent._context_revision += 1
        agent._round_interrupt_pending = False
    if applied:
        agent.persist_runtime_snapshot()
        for item in applied:
            agent._emit_event(
                AgentEvent.user_steering(
                    display_content(item.content),
                    steering_id=item.steering_id,
                    attempt_id=attempt_id,
                    submission_id=item.submission_id,
                )
            )
    return len(applied)


def discard_pending_user_steering(agent: _SteeringHost, *, reason: str, persist: bool = True) -> int:
    with agent._steering_lock:
        discarded = agent._discard_pending_user_steering_locked(reason=reason)
        agent._round_interrupt_pending = False
    if discarded and persist:
        agent.persist_runtime_snapshot()
    return discarded


def cancel_user_steering(agent: _SteeringHost, input_id: str) -> PendingUserSteering | None:
    with agent._steering_lock:
        for index, item in enumerate(agent._pending_user_steering):
            if input_id not in (item.submission_id, item.steering_id):
                continue
            agent.history_ledger.append(
                "steering_discarded",
                {"steering_id": item.steering_id, "submission_id": item.submission_id,
                 "reason": "user_cancelled"},
                agent_id=agent.agent_id, turn_id=item.turn_id,
            )
            agent._pending_user_steering.pop(index)
            if not agent._pending_user_steering:
                agent._round_interrupt_pending = False
            return item
    return None


def discard_pending_user_steering_locked(agent: _SteeringHost, *, reason: str) -> int:
    pending = agent._pending_user_steering
    agent._pending_user_steering = []
    for item in pending:
        agent.history_ledger.append(
            "steering_discarded",
            {"steering_id": item.steering_id, "reason": reason},
            agent_id=agent.agent_id,
            turn_id=item.turn_id,
        )
    return len(pending)


def discard_recovered_steering_admissions(
    agent: _SteeringHost,
    events: tuple[HistoryEvent, ...] | None = None,
) -> int:
    """Close admissions that crashed before a model-visible commit.

    ``message_committed`` carrying ``steering_id`` is the authoritative
    applied proof. A preceding ``steering_applied`` audit record without
    that commit is deliberately treated as unsent.
    """
    admitted: dict[str, HistoryEvent] = {}
    terminal: set[str] = set()
    for event in events if events is not None else agent.history_ledger.events:
        steering_id = event.payload.get("steering_id")
        if not isinstance(steering_id, str) or not steering_id:
            continue
        if event.kind == "steering_admitted":
            admitted[steering_id] = event
        elif event.kind in ("steering_discarded", "message_committed"):
            terminal.add(steering_id)
    orphaned = [
        (steering_id, event)
        for steering_id, event in admitted.items()
        if steering_id not in terminal
    ]
    for steering_id, event in orphaned:
        agent.history_ledger.append(
            "steering_discarded",
            {"steering_id": steering_id, "reason": "session_recovery"},
            agent_id=event.agent_id or agent.agent_id,
            turn_id=event.turn_id,
        )
    return len(orphaned)


def take_recovered_steering_discard_count(agent: _SteeringHost) -> int:
    count = agent._recovered_discarded_steering_count
    agent._recovered_discarded_steering_count = 0
    return count
