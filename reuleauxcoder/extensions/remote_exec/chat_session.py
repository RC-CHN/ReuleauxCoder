"""Per-chat event stream, interactions and control for remote peers."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from reuleauxcoder.extensions.remote_exec.protocol import (
    ChatControlRequest,
    ChatControlResponse,
)


@dataclass
class _RemoteChatSession:
    chat_id: str
    peer_id: str
    events: list[dict[str, Any]] = field(default_factory=list)
    done: bool = False
    running: bool = False
    seq_next: int = 1
    interaction_waiters: dict[str, dict[str, Any]] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    cond: threading.Condition = field(default_factory=threading.Condition)
    cancel_callback: Callable[[], None] | None = None
    admit_steering_callback: Callable[[str], str | None] | None = None
    interrupt_intent_callback: Callable[[], Any] | None = None
    queue_control_callback: Callable[[str], str] | None = None
    stop_turn_callback: Callable[[], None] | None = None
    control_responses: dict[str, ChatControlResponse] = field(default_factory=dict)
    cancel_requested: bool = False

    def append_event(
        self, event_type: str, payload: dict[str, Any] | None = None
    ) -> int:
        with self.cond:
            seq = self.seq_next
            self.seq_next += 1
            self.events.append(
                {
                    "chat_id": self.chat_id,
                    "seq": seq,
                    "type": event_type,
                    "payload": payload or {},
                }
            )
            self.cond.notify_all()
            return seq

    def wait_events(
        self, cursor: int, timeout_sec: float
    ) -> tuple[list[dict[str, Any]], bool, int]:
        deadline = time.time() + max(timeout_sec, 0.0)
        with self.cond:
            while cursor >= len(self.events) and not self.done:
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                self.cond.wait(timeout=remaining)
            out = self.events[cursor:]
            return out, self.done, len(self.events)

    def mark_running(self) -> None:
        with self.cond:
            self.running = True

    def mark_done(self) -> None:
        with self.cond:
            self.running = False
            self.done = True
            self.finished_at = time.time()
            for waiter in self.interaction_waiters.values():
                if waiter.get("done"):
                    continue
                waiter["done"] = True
                waiter["value"] = None
                waiter["cancelled"] = True
                waiter["reason"] = "chat_closed"
            self.cond.notify_all()

    def register_interaction(self, request_id: str) -> None:
        with self.cond:
            self.interaction_waiters[request_id] = (
                {"done": True, "cancelled": True, "reason": "chat cancelled"}
                if self.cancel_requested or self.done
                else {}
            )

    def resolve_interaction(
        self,
        request_id: str,
        value: Any,
        cancelled: bool,
        reason: str | None,
    ) -> bool:
        with self.cond:
            waiter = self.interaction_waiters.get(request_id)
            if waiter is None:
                return False
            waiter["done"] = True
            waiter["value"] = value
            waiter["cancelled"] = cancelled
            waiter["reason"] = reason
            self.cond.notify_all()
            return True

    def wait_interaction(
        self, request_id: str, timeout_sec: float | None = None
    ) -> tuple[Any, bool, str | None]:
        deadline = time.time() + timeout_sec if timeout_sec else None
        with self.cond:
            waiter = self.interaction_waiters.setdefault(request_id, {})
            while not waiter.get("done"):
                if deadline is None:
                    self.cond.wait(timeout=0.5)
                    continue
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                self.cond.wait(timeout=remaining)
            value = waiter.get("value")
            cancelled = bool(waiter.get("cancelled", not waiter.get("done")))
            reason = waiter.get("reason")
            self.interaction_waiters.pop(request_id, None)
            return value, cancelled, reason if isinstance(reason, str) else None

    # Protocol v1 compatibility aliases.
    def register_approval(self, approval_id: str) -> None:
        self.register_interaction(approval_id)

    def resolve_approval(
        self, approval_id: str, decision: str, reason: str | None
    ) -> bool:
        return self.resolve_interaction(
            approval_id, decision == "allow_once", False, reason
        )

    def wait_approval(
        self, approval_id: str, timeout_sec: float | None = None
    ) -> tuple[str, str | None]:
        value, cancelled, reason = self.wait_interaction(approval_id, timeout_sec)
        return "allow_once" if value is True and not cancelled else "deny_once", reason

    def cancel_pending_approvals(self, reason: str) -> None:
        with self.cond:
            for waiter in self.interaction_waiters.values():
                if waiter.get("done"):
                    continue
                waiter["done"] = True
                waiter["value"] = None
                waiter["cancelled"] = True
                waiter["reason"] = reason
            self.cond.notify_all()

    def request_cancel(self, reason: str) -> bool:
        with self.cond:
            if self.done:
                return False
            self.cancel_requested = True
            callback = self.cancel_callback
            for waiter in self.interaction_waiters.values():
                if waiter.get("done"):
                    continue
                waiter["done"] = True
                waiter["value"] = None
                waiter["cancelled"] = True
                waiter["reason"] = reason
            self.cond.notify_all()
        if callback is not None:
            callback()
        return True

    def bind_chat_control(
        self,
        *,
        admit_steering: Callable[[str], str | None],
        interrupt_intent: Callable[[], Any],
        stop_turn: Callable[[], None],
        queue_control: Callable[[str], str] | None = None,
    ) -> None:
        with self.cond:
            self.admit_steering_callback = admit_steering
            self.interrupt_intent_callback = interrupt_intent
            self.stop_turn_callback = stop_turn
            self.queue_control_callback = queue_control
            cancelled = self.cancel_requested
            self.cond.notify_all()
        if cancelled:
            stop_turn()

    def apply_control(self, request: ChatControlRequest) -> ChatControlResponse:
        """Apply one idempotent peer control operation."""
        with self.cond:
            cached = self.control_responses.get(request.control_id)
            if cached is not None:
                return cached
            cache_response = True
            if self.done:
                response = ChatControlResponse(
                    ok=True,
                    control_id=request.control_id,
                    outcome="already_done",
                )
            elif request.action == "admit_steering":
                callback = self.admit_steering_callback
                if callback is None:
                    cache_response = False
                    response = ChatControlResponse(
                        ok=False,
                        control_id=request.control_id,
                        outcome="rejected",
                        reason="chat_control_not_ready",
                    )
                elif not request.content or not request.content.strip():
                    response = ChatControlResponse(
                        ok=False,
                        control_id=request.control_id,
                        outcome="rejected",
                        reason="empty_content",
                    )
                else:
                    steering_id = callback(request.content)
                    response = ChatControlResponse(
                        ok=steering_id is not None,
                        control_id=request.control_id,
                        outcome=("admitted" if steering_id is not None else "rejected"),
                        steering_id=steering_id,
                        reason=(
                            None if steering_id is not None else "turn_not_accepting"
                        ),
                    )
            elif request.action == "queue":
                callback = self.queue_control_callback
                if callback is None:
                    cache_response = False
                    response = ChatControlResponse(
                        ok=False,
                        control_id=request.control_id,
                        outcome="rejected",
                        reason="chat_control_not_ready",
                    )
                else:
                    response = ChatControlResponse(
                        ok=True,
                        control_id=request.control_id,
                        outcome="queue",
                        message=callback(request.content or ""),
                    )
            elif request.action == "interrupt_intent":
                callback = self.interrupt_intent_callback
                if callback is None:
                    cache_response = False
                    response = ChatControlResponse(
                        ok=False,
                        control_id=request.control_id,
                        outcome="rejected",
                        reason="chat_control_not_ready",
                    )
                else:
                    result = callback()
                    outcome = getattr(result, "outcome", result)
                    outcome = getattr(outcome, "value", outcome)
                    response = ChatControlResponse(
                        ok=True,
                        control_id=request.control_id,
                        outcome=str(outcome),
                    )
            elif request.action == "stop_turn":
                callback = self.stop_turn_callback or self.cancel_callback
                if callback is None:
                    cache_response = False
                    response = ChatControlResponse(
                        ok=False,
                        control_id=request.control_id,
                        outcome="rejected",
                        reason="chat_control_not_ready",
                    )
                else:
                    callback()
                    response = ChatControlResponse(
                        ok=True,
                        control_id=request.control_id,
                        outcome="stop_requested",
                    )
            else:
                response = ChatControlResponse(
                    ok=False,
                    control_id=request.control_id,
                    outcome="rejected",
                    reason="unsupported_action",
                )
            if cache_response:
                self.control_responses[request.control_id] = response
            self.append_event("control_outcome", response.to_dict())
            if response.outcome == "admitted":
                self.append_event(
                    "steering_admitted",
                    {
                        "control_id": request.control_id,
                        "steering_id": response.steering_id,
                        "content": request.content,
                    },
                )
            return response
