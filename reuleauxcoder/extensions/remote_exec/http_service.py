"""HTTP transport adapter for the remote relay host."""

from __future__ import annotations

import json
import queue
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import urlparse

from reuleauxcoder.extensions.remote_exec.bootstrap import generate_bootstrap_script
from reuleauxcoder.extensions.remote_exec.artifacts import (
    PEER_ARTIFACT_SHA256_HEADER,
    peer_artifact_sha256,
    validate_peer_artifact_size,
)
from reuleauxcoder.extensions.remote_exec.errors import RegisterRejectedError
from reuleauxcoder.extensions.remote_exec.protocol import (
    ApprovalReplyRequest,
    ApprovalReplyResponse,
    ChatRequest,
    ChatCancelRequest,
    ChatCancelResponse,
    ChatControlRequest,
    ChatControlResponse,
    ChatResponse,
    ChatStartRequest,
    ChatStartResponse,
    ChatStreamRequest,
    ChatStreamResponse,
    CleanupResult,
    DisconnectNotice,
    DisconnectRequest,
    ExecToolResult,
    Heartbeat,
    InteractionReplyRequest,
    InteractionReplyResponse,
    RegisterRejected,
    RegisterRequest,
    TokenRefreshRequest,
    TokenRefreshResponse,
    RelayEnvelope,
)
from reuleauxcoder.extensions.remote_exec.server import RelayServer
from reuleauxcoder.domain.runtime.notification_kind import UIEventBusPort, UIEventKind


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
                        outcome=(
                            "admitted" if steering_id is not None else "rejected"
                        ),
                        steering_id=steering_id,
                        reason=(
                            None if steering_id is not None else "turn_not_accepting"
                        ),
                    )
            elif request.action == "queue":
                callback = self.queue_control_callback
                if callback is None:
                    cache_response = False
                    response = ChatControlResponse(ok=False, control_id=request.control_id,
                                                   outcome="rejected", reason="chat_control_not_ready")
                else:
                    response = ChatControlResponse(ok=True, control_id=request.control_id,
                                                   outcome="queue", message=callback(request.content or ""))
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


class RemoteRelayHTTPService:
    """Expose ``RelayServer`` over a minimal HTTP API for remote peers."""

    def __init__(
        self,
        relay_server: RelayServer,
        bind: str,
        *,
        ui_bus: UIEventBusPort | None = None,
        artifact_provider: callable | None = None,
        chat_handler: Callable[[str, str], ChatResponse] | None = None,
        stream_chat_handler: Callable[[str, str, _RemoteChatSession], None]
        | None = None,
        bootstrap_access_secret: str = "",
        bootstrap_token_ttl_sec: int = 300,
    ) -> None:
        self.relay_server = relay_server
        self.bind = bind
        self.ui_bus = ui_bus
        self.artifact_provider = artifact_provider
        self.chat_handler = chat_handler
        self.stream_chat_handler = stream_chat_handler
        self.peer_disconnect_handler: Callable[[str], None] | None = None
        self.bootstrap_access_secret = bootstrap_access_secret
        self.bootstrap_token_ttl_sec = bootstrap_token_ttl_sec
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._queues: dict[str, queue.Queue[RelayEnvelope]] = {}
        self._queues_lock = threading.Lock()
        self._peer_chat_locks: dict[str, threading.Lock] = {}
        self._peer_chat_locks_lock = threading.Lock()
        self._chat_sessions: dict[str, _RemoteChatSession] = {}
        self._chat_sessions_lock = threading.Lock()
        self._chat_session_ttl_sec = 300.0
        self.relay_server._send_fn = self._enqueue_outbound

    @property
    def base_url(self) -> str:
        host, port = _parse_bind(self.bind)
        if host == "0.0.0.0":
            host = "127.0.0.1"
        return f"http://{host}:{port}"

    def start(self) -> None:
        if self._server is not None:
            return
        host, port = _parse_bind(self.bind)
        handler_cls = self._build_handler()
        self._server = ThreadingHTTPServer((host, port), handler_cls)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        if self.ui_bus is not None:
            self.ui_bus.info(
                f"Remote relay HTTP service listening on {self.base_url}",
                kind=UIEventKind.REMOTE,
            )

    def stop(self) -> None:
        if self._server is None:
            return
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None
        self._server = None

    def issue_bootstrap_token(self, ttl_sec: int = 300) -> str:
        return self.relay_server.issue_bootstrap_token(ttl_sec=ttl_sec)

    def set_chat_handler(
        self, handler: Callable[[str, str], ChatResponse] | None
    ) -> None:
        self.chat_handler = handler

    def set_stream_chat_handler(
        self,
        handler: Callable[[str, str, _RemoteChatSession], None] | None,
    ) -> None:
        self.stream_chat_handler = handler

    def _create_chat_session(self, peer_id: str) -> _RemoteChatSession:
        self._gc_chat_sessions()
        session = _RemoteChatSession(chat_id=str(uuid.uuid4()), peer_id=peer_id)
        with self._chat_sessions_lock:
            self._chat_sessions[session.chat_id] = session
        return session

    def _gc_chat_sessions(self) -> None:
        now = time.time()
        with self._chat_sessions_lock:
            stale_ids = [
                chat_id
                for chat_id, session in self._chat_sessions.items()
                if session.done
                and session.finished_at is not None
                and now - session.finished_at > self._chat_session_ttl_sec
            ]
            for chat_id in stale_ids:
                self._chat_sessions.pop(chat_id, None)

    def _get_chat_session(self, chat_id: str) -> _RemoteChatSession | None:
        self._gc_chat_sessions()
        with self._chat_sessions_lock:
            return self._chat_sessions.get(chat_id)

    def _get_peer_chat_lock(self, peer_id: str) -> threading.Lock:
        with self._peer_chat_locks_lock:
            return self._peer_chat_locks.setdefault(peer_id, threading.Lock())

    def _abort_peer_chat_sessions(self, peer_id: str, reason: str) -> None:
        with self._chat_sessions_lock:
            peer_sessions = [
                session
                for session in self._chat_sessions.values()
                if session.peer_id == peer_id and not session.done
            ]
        for session in peer_sessions:
            session.cancel_pending_approvals(reason)
            session.append_event("error", {"message": reason})
            session.mark_done()

    def _enqueue_outbound(self, peer_id: str, envelope: RelayEnvelope) -> None:
        with self._queues_lock:
            peer_queue = self._queues.setdefault(peer_id, queue.Queue())
        peer_queue.put(envelope)

    def _next_envelope(
        self, peer_id: str, *, timeout_sec: float = 0
    ) -> RelayEnvelope | None:
        with self._queues_lock:
            peer_queue = self._queues.setdefault(peer_id, queue.Queue())
        try:
            if timeout_sec > 0:
                return peer_queue.get(timeout=min(timeout_sec, 30.0))
            return peer_queue.get_nowait()
        except queue.Empty:
            return None

    def _build_handler(self):
        service = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
                return

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path == "/remote/bootstrap.sh":
                    self._handle_bootstrap(parsed)
                    return
                if parsed.path.startswith("/remote/artifacts/"):
                    self._handle_artifact(parsed.path)
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path == "/remote/register":
                    self._handle_register()
                    return
                if parsed.path == "/remote/heartbeat":
                    self._handle_heartbeat()
                    return
                if parsed.path == "/remote/token/refresh":
                    self._handle_token_refresh()
                    return
                if parsed.path == "/remote/poll":
                    self._handle_poll()
                    return
                if parsed.path == "/remote/result":
                    self._handle_result()
                    return
                if parsed.path == "/remote/disconnect":
                    self._handle_disconnect()
                    return
                if parsed.path == "/remote/chat":
                    self._handle_chat()
                    return
                if parsed.path == "/remote/chat/start":
                    self._handle_chat_start()
                    return
                if parsed.path == "/remote/chat/stream":
                    self._handle_chat_stream()
                    return
                if parsed.path == "/remote/chat/cancel":
                    self._handle_chat_cancel()
                    return
                if parsed.path == "/remote/chat/control":
                    self._handle_chat_control()
                    return
                if parsed.path == "/remote/approval/reply":
                    self._handle_approval_reply()
                    return
                if parsed.path == "/remote/interaction/reply":
                    self._handle_interaction_reply()
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

            def _read_json(self) -> dict[str, Any]:
                content_length = int(self.headers.get("Content-Length", "0"))
                if content_length <= 0:
                    return {}
                raw = self.rfile.read(content_length)
                if not raw:
                    return {}
                return json.loads(raw.decode("utf-8"))

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_text(
                self,
                status: int,
                body: str,
                content_type: str = "text/plain; charset=utf-8",
            ) -> None:
                data = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _handle_bootstrap(self, parsed) -> None:
                del parsed
                configured_secret = service.bootstrap_access_secret
                presented_secret = self.headers.get("X-RC-Bootstrap-Secret", "")
                if not configured_secret:
                    self._send_json(
                        HTTPStatus.FORBIDDEN, {"error": "bootstrap_disabled"}
                    )
                    return
                if not secrets.compare_digest(presented_secret, configured_secret):
                    self._send_json(
                        HTTPStatus.FORBIDDEN, {"error": "invalid_bootstrap_secret"}
                    )
                    return
                token = service.issue_bootstrap_token(
                    ttl_sec=service.bootstrap_token_ttl_sec
                )
                host_header = self.headers.get("Host")
                forwarded_proto = self.headers.get("X-Forwarded-Proto", "http")
                request_base_url = (
                    f"{forwarded_proto}://{host_header}"
                    if host_header
                    else service.base_url
                )
                script = generate_bootstrap_script(request_base_url, token)
                self._send_text(
                    HTTPStatus.OK, script, "text/x-shellscript; charset=utf-8"
                )

            def _handle_artifact(self, path: str) -> None:
                if service.artifact_provider is None:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {
                            "error": "artifact_unavailable",
                            "message": "peer artifact not uploaded yet",
                        },
                    )
                    return
                suffix = path.removeprefix("/remote/artifacts/")
                parts = suffix.split("/")
                if len(parts) != 3:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                    return
                os_name, arch, artifact_name = parts
                try:
                    artifact = service.artifact_provider(os_name, arch, artifact_name)
                except RuntimeError as exc:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"error": "artifact_unavailable", "message": str(exc)},
                    )
                    return
                if artifact is None:
                    self._send_json(
                        HTTPStatus.NOT_FOUND, {"error": "artifact_unavailable"}
                    )
                    return
                content, content_type = artifact
                try:
                    validate_peer_artifact_size(content)
                except ValueError as exc:
                    self._send_json(
                        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                        {"error": "artifact_too_large", "message": str(exc)},
                    )
                    return
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(content)))
                self.send_header(
                    PEER_ARTIFACT_SHA256_HEADER, peer_artifact_sha256(content)
                )
                self.end_headers()
                self.wfile.write(content)

            def _handle_register(self) -> None:
                payload = self._read_json()
                try:
                    resp = service.relay_server._on_register(
                        RegisterRequest.from_dict(payload)
                    )
                except RegisterRejectedError as exc:
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {
                            "type": "register_rejected",
                            "payload": RegisterRejected(reason=exc.message).to_dict(),
                        },
                    )
                    return
                service.ui_bus and service.ui_bus.success(
                    f"Remote peer registered: {resp.peer_id}",
                    kind=UIEventKind.REMOTE,
                    peer_id=resp.peer_id,
                )
                self._send_json(
                    HTTPStatus.OK, {"type": "register_ok", "payload": resp.to_dict()}
                )

            def _handle_heartbeat(self) -> None:
                payload = self._read_json()
                hb = Heartbeat.from_dict(payload)
                peer_id = service.relay_server.refresh_peer_token(hb.peer_token)
                if peer_id is None:
                    self._send_json(
                        HTTPStatus.UNAUTHORIZED, {"error": "invalid_peer_token"}
                    )
                    return
                service.relay_server.registry.update_heartbeat(peer_id)
                if hb.terminal is not None:
                    service.relay_server.registry.update_terminal(
                        peer_id, hb.terminal.to_dict()
                    )
                self._send_json(HTTPStatus.OK, {"ok": True, "peer_id": peer_id})

            def _handle_token_refresh(self) -> None:
                payload = self._read_json()
                try:
                    req = TokenRefreshRequest.from_dict(payload)
                except Exception:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        TokenRefreshResponse(
                            ok=False, error="peer_token_required"
                        ).to_dict(),
                    )
                    return
                peer_id = service.relay_server.refresh_peer_token(req.peer_token)
                if peer_id is None:
                    self._send_json(
                        HTTPStatus.UNAUTHORIZED,
                        TokenRefreshResponse(
                            ok=False, error="lease_refresh_rejected"
                        ).to_dict(),
                    )
                    return
                service.relay_server.registry.update_heartbeat(peer_id)
                self._send_json(
                    HTTPStatus.OK,
                    TokenRefreshResponse(
                        ok=True,
                        peer_token=req.peer_token,
                        expires_in_sec=service.relay_server.peer_token_ttl_sec,
                    ).to_dict(),
                )

            def _handle_poll(self) -> None:
                payload = self._read_json()
                peer_token = payload.get("peer_token")
                timeout_sec = float(payload.get("timeout_sec", 0) or 0)
                if not isinstance(peer_token, str) or not peer_token:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST, {"error": "peer_token_required"}
                    )
                    return
                peer_id = service.relay_server.token_manager.verify_peer_token(
                    peer_token
                )
                if peer_id is None:
                    self._send_json(
                        HTTPStatus.UNAUTHORIZED, {"error": "invalid_peer_token"}
                    )
                    return
                service.relay_server.registry.update_heartbeat(peer_id)
                env = service._next_envelope(peer_id, timeout_sec=max(0.0, timeout_sec))
                if env is None:
                    self._send_json(HTTPStatus.OK, {"type": "noop", "payload": {}})
                    return
                self._send_json(HTTPStatus.OK, env.to_dict())

            def _handle_result(self) -> None:
                payload = self._read_json()
                peer_token = payload.get("peer_token")
                request_id = payload.get("request_id")
                result_type = payload.get("type", "tool_result")
                result_payload = payload.get("payload", {})
                peer_id = service.relay_server.token_manager.verify_peer_token(
                    peer_token
                )
                if peer_id is None:
                    self._send_json(
                        HTTPStatus.UNAUTHORIZED, {"error": "invalid_peer_token"}
                    )
                    return
                if not isinstance(request_id, str) or not request_id:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST, {"error": "request_id_required"}
                    )
                    return
                if result_type == "cleanup_result":
                    result = CleanupResult.from_dict(result_payload)
                    env = RelayEnvelope(
                        type="cleanup_result",
                        request_id=request_id,
                        peer_id=peer_id,
                        payload=result.to_dict(),
                    )
                elif result_type == "workspace_result":
                    env = RelayEnvelope(
                        type="workspace_result",
                        request_id=request_id,
                        peer_id=peer_id,
                        payload=result_payload,
                    )
                elif result_type == "tool_stream":
                    env = RelayEnvelope(
                        type="tool_stream",
                        request_id=request_id,
                        peer_id=peer_id,
                        payload=result_payload,
                    )
                else:
                    result = ExecToolResult.from_dict(result_payload)
                    env = RelayEnvelope(
                        type="tool_result",
                        request_id=request_id,
                        peer_id=peer_id,
                        payload=result.to_dict(),
                    )
                service.relay_server.handle_inbound(peer_id, env)
                self._send_json(HTTPStatus.OK, {"ok": True})

            def _handle_chat(self) -> None:
                payload = self._read_json()
                try:
                    req = ChatRequest.from_dict(payload)
                except Exception:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST, {"error": "invalid_chat_request"}
                    )
                    return

                peer_id = service.relay_server.token_manager.verify_peer_token(
                    req.peer_token
                )
                if peer_id is None:
                    self._send_json(
                        HTTPStatus.UNAUTHORIZED, {"error": "invalid_peer_token"}
                    )
                    return

                if service.chat_handler is None:
                    self._send_json(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        ChatResponse(response="", error="chat_unavailable").to_dict(),
                    )
                    return

                with service._get_peer_chat_lock(peer_id):
                    try:
                        response = service.chat_handler(peer_id, req.prompt)
                    except Exception as exc:
                        response = ChatResponse(response="", error=str(exc))

                self._send_json(HTTPStatus.OK, response.to_dict())

            def _handle_chat_start(self) -> None:
                payload = self._read_json()
                try:
                    req = ChatStartRequest.from_dict(payload)
                except Exception:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST, {"error": "invalid_chat_start_request"}
                    )
                    return

                peer_id = service.relay_server.token_manager.verify_peer_token(
                    req.peer_token
                )
                if peer_id is None:
                    self._send_json(
                        HTTPStatus.UNAUTHORIZED, {"error": "invalid_peer_token"}
                    )
                    return
                if service.stream_chat_handler is None:
                    self._send_json(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        ChatStartResponse(
                            chat_id="", error="chat_stream_unavailable"
                        ).to_dict(),
                    )
                    return

                session = service._create_chat_session(peer_id)
                session.append_event("chat_start", {"prompt": req.prompt})
                session.mark_running()

                def _run_chat() -> None:
                    with service._get_peer_chat_lock(peer_id):
                        try:
                            service.stream_chat_handler(peer_id, req.prompt, session)
                        except Exception as exc:
                            session.append_event("error", {"message": str(exc)})
                        finally:
                            session.mark_done()

                threading.Thread(target=_run_chat, daemon=True).start()
                self._send_json(
                    HTTPStatus.OK, ChatStartResponse(chat_id=session.chat_id).to_dict()
                )

            def _handle_chat_stream(self) -> None:
                payload = self._read_json()
                try:
                    req = ChatStreamRequest.from_dict(payload)
                except Exception:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST, {"error": "invalid_chat_stream_request"}
                    )
                    return

                peer_id = service.relay_server.token_manager.verify_peer_token(
                    req.peer_token
                )
                if peer_id is None:
                    self._send_json(
                        HTTPStatus.UNAUTHORIZED, {"error": "invalid_peer_token"}
                    )
                    return
                session = service._get_chat_session(req.chat_id)
                if session is None or session.peer_id != peer_id:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "chat_not_found"})
                    return

                events, done, next_cursor = session.wait_events(
                    req.cursor, req.timeout_sec
                )
                self._send_json(
                    HTTPStatus.OK,
                    ChatStreamResponse(
                        events=events, done=done, next_cursor=next_cursor
                    ).to_dict(),
                )

            def _handle_chat_cancel(self) -> None:
                payload = self._read_json()
                try:
                    req = ChatCancelRequest.from_dict(payload)
                except Exception:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        ChatCancelResponse(ok=False, error="invalid_request").to_dict(),
                    )
                    return
                peer_id = service.relay_server.token_manager.verify_peer_token(
                    req.peer_token
                )
                if peer_id is None:
                    self._send_json(
                        HTTPStatus.UNAUTHORIZED, {"error": "invalid_peer_token"}
                    )
                    return
                session = service._get_chat_session(req.chat_id)
                if session is None or session.peer_id != peer_id:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        ChatCancelResponse(ok=False, error="chat_not_found").to_dict(),
                    )
                    return
                already_done = session.done
                accepted = session.request_cancel(req.reason)
                self._send_json(
                    HTTPStatus.OK,
                    ChatCancelResponse(
                        ok=accepted or already_done,
                        already_done=already_done,
                    ).to_dict(),
                )

            def _handle_chat_control(self) -> None:
                payload = self._read_json()
                try:
                    req = ChatControlRequest.from_dict(payload)
                except Exception:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        ChatControlResponse(
                            ok=False,
                            control_id=str(payload.get("control_id", "")),
                            outcome="rejected",
                            reason="invalid_request",
                        ).to_dict(),
                    )
                    return
                peer_id = service.relay_server.token_manager.verify_peer_token(
                    req.peer_token
                )
                if peer_id is None:
                    self._send_json(
                        HTTPStatus.UNAUTHORIZED, {"error": "invalid_peer_token"}
                    )
                    return
                session = service._get_chat_session(req.chat_id)
                if session is None or session.peer_id != peer_id:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        ChatControlResponse(
                            ok=False,
                            control_id=req.control_id,
                            outcome="rejected",
                            reason="chat_not_found",
                        ).to_dict(),
                    )
                    return
                self._send_json(HTTPStatus.OK, session.apply_control(req).to_dict())

            def _handle_approval_reply(self) -> None:
                payload = self._read_json()
                try:
                    req = ApprovalReplyRequest.from_dict(payload)
                except Exception:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "invalid_approval_reply_request"},
                    )
                    return

                peer_id = service.relay_server.token_manager.verify_peer_token(
                    req.peer_token
                )
                if peer_id is None:
                    self._send_json(
                        HTTPStatus.UNAUTHORIZED, {"error": "invalid_peer_token"}
                    )
                    return
                session = service._get_chat_session(req.chat_id)
                if session is None or session.peer_id != peer_id:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        ApprovalReplyResponse(
                            ok=False, error="chat_not_found"
                        ).to_dict(),
                    )
                    return
                ok = session.resolve_approval(req.approval_id, req.decision, req.reason)
                if not ok:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        ApprovalReplyResponse(
                            ok=False, error="approval_not_found"
                        ).to_dict(),
                    )
                    return
                self._send_json(HTTPStatus.OK, ApprovalReplyResponse(ok=True).to_dict())

            def _handle_interaction_reply(self) -> None:
                payload = self._read_json()
                try:
                    req = InteractionReplyRequest.from_dict(payload)
                except Exception:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "invalid_interaction_reply_request"},
                    )
                    return
                peer_id = service.relay_server.token_manager.verify_peer_token(
                    req.peer_token
                )
                if peer_id is None:
                    self._send_json(
                        HTTPStatus.UNAUTHORIZED, {"error": "invalid_peer_token"}
                    )
                    return
                session = service._get_chat_session(req.chat_id)
                if session is None or session.peer_id != peer_id:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        InteractionReplyResponse(
                            ok=False, error="chat_not_found"
                        ).to_dict(),
                    )
                    return
                ok = session.resolve_interaction(
                    req.request_id, req.value, req.cancelled, req.reason
                )
                if not ok:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        InteractionReplyResponse(
                            ok=False, error="interaction_not_found"
                        ).to_dict(),
                    )
                    return
                self._send_json(
                    HTTPStatus.OK, InteractionReplyResponse(ok=True).to_dict()
                )

            def _handle_disconnect(self) -> None:
                request = DisconnectRequest.from_dict(self._read_json())
                peer_id = service.relay_server.token_manager.verify_peer_token(
                    request.peer_token
                )
                if peer_id is None:
                    self._send_json(
                        HTTPStatus.UNAUTHORIZED, {"error": "invalid_peer_token"}
                    )
                    return
                notice = DisconnectNotice(reason=request.reason)
                service._abort_peer_chat_sessions(
                    peer_id, f"peer_disconnected: {notice.reason}"
                )
                # An explicitly disconnected ID cannot start another writer, even
                # if its last poll arrives late. Its token can still read final events.
                service.relay_server.registry.remove(peer_id)
                service.relay_server.handle_inbound(
                    peer_id,
                    RelayEnvelope(
                        type="disconnect", peer_id=peer_id, payload=notice.to_dict()
                    ),
                )
                if service.peer_disconnect_handler is not None:
                    try:
                        service.peer_disconnect_handler(peer_id)
                    except Exception:
                        self._send_json(
                            HTTPStatus.SERVICE_UNAVAILABLE, {"error": "peer_shutdown_failed"}
                        )
                        return
                service.ui_bus and service.ui_bus.warning(
                    f"Remote peer disconnected: {peer_id}",
                    kind=UIEventKind.REMOTE,
                    peer_id=peer_id,
                    reason=notice.reason,
                )
                self._send_json(HTTPStatus.OK, {"ok": True})

        return Handler


def _parse_bind(bind: str) -> tuple[str, int]:
    from reuleauxcoder.domain.config.validation import parse_relay_bind

    return parse_relay_bind(bind)
