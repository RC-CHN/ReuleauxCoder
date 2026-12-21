"""One backend session owns execution, admission and interaction lifecycle."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
import json
import logging
from pathlib import Path
import threading
import uuid
from typing import get_type_hints

from reuleauxcoder import __version__
from reuleauxcoder.app.commands.requests import ActionRequest, CommandResult
from reuleauxcoder.app.commands.capabilities import UIProfile
from reuleauxcoder.app.commands.service import CommandService
from reuleauxcoder.app.commands.view_models import GoalViewModel
from reuleauxcoder.app.rpc.codec import encode, decode
from reuleauxcoder.app.rpc.models import QueuedInput, RuntimeSnapshot, Submission
from reuleauxcoder.app.rpc.remote_interactor import RemoteInteractor
from reuleauxcoder.app.rpc.submissions import SubmissionAdmissions
from reuleauxcoder.app.rpc.images import ImageUploads
from reuleauxcoder.app.rpc.attachments import AttachmentUploads
from reuleauxcoder.app.rpc.editor_documents import EditorDocuments
from reuleauxcoder.domain.agent.events import AgentEvent, AgentEventType
from reuleauxcoder.domain.images import ChatInput, display_content, image_parts
from reuleauxcoder.infrastructure.persistence.images import ImageStore
from reuleauxcoder.app.runtime.approval import build_runtime_approval_provider
from reuleauxcoder.app.runtime.approval_interaction import make_approval_handler
from reuleauxcoder.app.runtime.interactions import InteractionCoordinator
from reuleauxcoder.app.ui_events import AgentEventBridge, UIEventKind
from reuleauxcoder.domain.session.models import Session
from reuleauxcoder.domain.runtime.events import RuntimeEvent, SubagentJobChanged
from reuleauxcoder.infrastructure.rpc.peer import RpcError, RpcPeer
from reuleauxcoder.infrastructure.fs.paths import get_sessions_dir
from reuleauxcoder.infrastructure.persistence.history_query import SessionHistory
from reuleauxcoder.infrastructure.platform import get_platform_info

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _GoalContinuation:
    goal_id: str
    generation: int


_PROGRESS_READS = {
    "read_file", "view_image", "glob", "grep", "list_file", "history_search",
    "history_read", "artifact_read", "lsp", "lsp_status", "lsp_diagnostics", "lsp_restart",
}


class RuntimeServer:
    def __init__(
        self,
        commands: CommandService,
        peer: RpcPeer,
        *,
        host_mode=False,
        max_no_progress_turns: int | None = None,
    ):
        self.commands, self.peer = commands, peer
        self.host_mode = host_mode
        self.configuration_api = False
        self.agent, self.config, self.bus = (
            commands.agent,
            commands.config,
            commands.ui_bus,
        )
        self._lock = threading.Condition(threading.RLock())
        self._running = False
        self._closing = False
        self._initialized = False
        self._ready = False
        self._shutdown_lock = threading.Lock()
        self._shutdown_complete = False
        self._snapshot: RuntimeSnapshot | None = None
        self._published_revision = 0
        self._workers: set[threading.Thread] = set()
        self._submissions = SubmissionAdmissions()
        self._cancelled_inputs: dict[str, dict] = {}
        self._cancelled_generation = self.agent.session_generation
        self.editor_documents = EditorDocuments()
        self.agent.document_mutation_guard = self.editor_documents.guard
        if self.agent.image_store is None:
            self.agent.image_store = ImageStore(
                commands.sessions_dir or self.config.session_dir or get_sessions_dir(),
                self.config.image,
            )
        self.agent.llm.image_store = self.agent.image_store
        self.images = ImageUploads(self)
        self.attachments = AttachmentUploads(self)
        self.interactions = InteractionCoordinator(RemoteInteractor(peer))
        commands.interactions = self.interactions
        self.agent.ui_interactor = self.interactions
        self.agent.approval_provider = build_runtime_approval_provider(
            self.agent, make_approval_handler(self.interactions)
        )
        bridge = AgentEventBridge(
            self.bus, generation_owner_agent_id=self.agent.agent_id
        )
        self.agent.add_event_handler(bridge.on_agent_event)
        self._max_no_progress_turns = max_no_progress_turns
        if max_no_progress_turns is not None:
            self._progress_lock = threading.Lock()
            self._no_progress_goal_id = None
            self._consecutive_no_progress_turns = 0
            self._seen_read_calls: set[tuple[str, str]] = set()
            self._tool_arguments: dict[str, dict] = {}
            self._successful_calls: list[tuple[str, dict]] = []
            self.agent.add_event_handler(self._observe_goal_tool)
        self.bus.subscribe(self._event, replay_history=False)
        self.agent.goal_controller.on_change = self._goal_changed
        self.agent.can_auto_continue_goal = self._can_auto_continue_goal
        peer.methods.update(
            {
                "initialize": self.initialize,
                "runtime.ready": self.ready,
                "goal.get": lambda: encode(self.agent.goal_controller.state),
                "runtime.submit": self.submit,
                "review.document": self.interactions.adapter.document,
                "runtime.editor_documents": self.editor_documents.update,
                "images.begin": self.images.begin,
                "images.append": self.images.append,
                "images.complete": self.images.complete,
                "images.cancel": self.images.cancel,
                "images.preview": self.images.preview,
                "attachments.begin": self.attachments.begin,
                "attachments.append": self.attachments.append,
                "attachments.complete": self.attachments.complete,
                "attachments.cancel": self.attachments.cancel,
                "runtime.interrupt": self.interrupt,
                "runtime.admit_steering": self.admit_steering,
                "runtime.cancel_input": self.cancel_input,
                "runtime.stop": self.stop,
                "runtime.resize": self.resize,
                "runtime.report_issue": self.agent.record_runtime_issue,
                "runtime.record_performance": self.record_performance,
                "runtime.shutdown": self.shutdown,
                "runtime.snapshot": self.snapshot_reply,
                "runtime.git": self.git_snapshot,
                "history.read": lambda **params: self.history_query("read", **params),
                "history.search": lambda **params: self.history_query(
                    "search", **params
                ),
                "history.artifact": lambda **params: self.history_query(
                    "artifact", **params
                ),
                "view.panel": lambda payload: encode(
                    commands.build_panel(decode(payload))
                ),
            }
        )

    def _notify(self, method, **params):
        try:
            self.peer.notify(method, params)
        except ConnectionError:
            if not self.peer.closed.is_set():
                raise

    def _event(self, event):
        if self._initialized:
            self._notify(
                "runtime.event",
                event=encode(event),
                session_generation=self.agent.session_generation,
            )

    def snapshot(self):
        agent = self.agent
        with self._lock:
            revision = self._snapshot.revision if self._snapshot else 0
            manager = agent.mcp_manager
            context = agent.context
            review = self.interactions.adapter.review_request
            modalities = tuple(getattr(agent.llm, "support_modal", ("text",)))
            withheld = (
                len(image_parts(list(agent.messages)))
                if "image" not in modalities
                else 0
            )
            queued_inputs = tuple(
                QueuedInput(display_content(item.content), item.submission_id, item.steering_id)
                for item in agent.pending_user_steering_entries()
            ) + tuple(
                QueuedInput(item.display_text, item.submission_id)
                if isinstance(item, ChatInput) else QueuedInput(item)
                for item in self.commands.pending_chat_inputs
            )
            state = RuntimeSnapshot(
                revision=revision,
                session_id=self.commands.session_id,
                agent_id=agent.agent_id,
                session_generation=agent.session_generation,
                running=self._running,
                stopping=self._running and agent.stop_requested(),
                interrupt_pending=agent.round_interrupt_pending(),
                queued_commands=self.commands.pending_commands,
                queued_steering=tuple(item.text for item in queued_inputs),
                queued_inputs=queued_inputs,
                model=agent.llm.model,
                support_modal=modalities,
                images_withheld=withheld,
                context_tokens=context.predict_request_tokens(agent.messages),
                context_limit=context.request_input_limit,
                mcp_enabled=sum(server.enabled for server in self.config.mcp_servers),
                mcp_tools=manager.available_tool_count if manager else 0,
                mcp_state=manager.initial_state if manager else "ready",
                workspace=str(agent.runtime_working_directory or Path.cwd()),
                exit_saved_session_id=self.commands.exit_saved_session_id,
                approval_waiting=review.queue_status.waiting if review else 0,
                mode=agent.active_mode,
                approval_policy=self.config.approval.default_mode,
                goal=agent.goal_controller.state,
            )
            previous = self._snapshot
            if (
                previous and previous.goal and state.goal
                and state.goal.status == previous.goal.status == "active"
            ):
                # Elapsed time is sampled for the reader, not a change to the goal.
                previous_goal = replace(previous.goal, time_used_seconds=state.goal.time_used_seconds)
                previous = replace(previous, goal=previous_goal)
            self._snapshot = state if state == previous else replace(state, revision=revision + 1)
            return self._snapshot

    def snapshot_reply(self, known_revision=None):
        state = self.snapshot()
        return None if state.revision == known_revision else encode(state)

    def git_snapshot(self, cached=False):
        monitor = self.agent.git_monitor
        workspace = monitor.workspace_snapshot(max_age_seconds=5 if cached else 0) if monitor else None
        return encode(workspace)

    def history_query(self, operation, session_id=None, **parameters):
        with self._lock:
            if not self._initialized:
                raise RpcError(-32002, "Initialize first")
            session_id = session_id or self.commands.session_id
            generation = self.agent.session_generation
        if session_id is None:
            raise RpcError(-32002, "No saved session is available yet")
        history = SessionHistory(
            self.commands.sessions_dir or self.config.session_dir or get_sessions_dir()
        )
        page = getattr(history, operation)(session_id, **parameters)
        return encode({"session_generation": generation, "page": page})

    def _publish_state(self):
        with self._lock:
            state = self.snapshot()
            if state.revision <= self._published_revision:
                return state
            self._published_revision = state.revision
        self._notify("runtime.state", state=encode(state))
        return state

    def initialize(self, profile, version=1):
        with self._lock:
            if version != 1:
                raise RpcError(-32001, "Unsupported protocol version")
            if self._initialized:
                raise RpcError(-32002, "Already initialized")
            profile = self._decode(profile)
            if not isinstance(profile, UIProfile):
                raise RpcError(-32602, "Expected a UI profile")
            self.commands.ui_profile = profile
            recent = Session(
                id=self.commands.session_id or "new",
                model=self.agent.llm.model,
                saved_at="",
                messages=list(self.agent.messages),
                history_events=list(self.agent.history_ledger.events),
                history_behavior_projection_safe=self.agent.history_completeness
                != "degraded",
            ).get_recent_conversation(max_user_turns=3)
            controller = self.agent.plan_controller
            result = encode(
                {
                    "version": 1,
                    "core_version": __version__,
                    # Revision 2 adds bounded image previews and restore references.
                    "editor_api_version": 2,
                    "workspace_git": self.agent.git_monitor is not None,
                    "cached_workspace_git": True,
                    "conditional_snapshots": True,
                    "submission_ids": True,
                    "steering_promotion": True,
                    "input_cancellation": True,
                    "review_documents": True,
                    "editor_documents": True,
                    "history_query": True,
                    "goals": True,
                    "image_uploads": True,
                    "attachment_uploads": True,
                    "catalog": self.commands.catalog,
                    "state": self.snapshot(),
                    "presentation": asdict(self.config.ui),
                    "host_mode": self.host_mode,
                    "model_configured": bool(self.config.api_key),
                    "configuration_api": 2 if self.configuration_api else None,
                    "runtime_environment": {
                        "system": get_platform_info().system,
                        "shell": get_platform_info().get_preferred_shell().value,
                    },
                    "base_url": self.config.base_url,
                    "startup_events": self.bus.history_snapshot(),
                    "recent_conversation": recent,
                    "conversation_preview": {
                        "max_user_turns": 3,
                        "model_context": "complete_restored_session",
                        "full_history_available": True,
                    },
                    "plan": controller.state,
                    "progress": controller.progress,
                    "runtime_events": self._restored_job_events(),
                }
            )
            self._initialized = True
            return result

    def _restored_job_events(self):
        manager = self.agent._subagent_manager
        if manager is None:
            return ()
        return tuple(
            RuntimeEvent(
                payload=SubagentJobChanged(
                    job_id=job.id,
                    mode=job.mode,
                    task=job.task,
                    status=job.status,
                    result=job.result,
                    error=job.error,
                ),
                agent_id=self.agent.agent_id,
                session_generation=self.agent.session_generation,
                session_id=self.commands.session_id,
            )
            for job in manager.list_jobs()
        )

    def record_performance(
        self, category, name, elapsed_ms, status="ok", attributes=None
    ):
        monitor = self.agent.performance_monitor
        if monitor is not None:
            monitor.record(
                category, name, elapsed_ms, status=status, attributes=attributes
            )

    @staticmethod
    def _decode(value):
        try:
            return decode(value)
        except (KeyError, TypeError, ValueError) as error:
            raise RpcError(-32602, "Invalid wire value") from error

    def _input(self, value):
        value = self._decode(value)
        if isinstance(value, (str, ChatInput)):
            return value
        if not isinstance(value, ActionRequest) or not isinstance(value.command, dict):
            raise RpcError(-32602, "Expected text or an action request")
        action = next(
            (
                action
                for action in self.commands.registry.iter_actions(
                    self.commands.ui_profile
                )
                if action.action_id == value.action_id
            ),
            None,
        )
        if action is None:
            raise RpcError(-32602, "Unavailable action")
        try:
            command = action.command_type(**value.command)
            for name, expected in get_type_hints(action.command_type).items():
                # Builtin command parameters are primitives and optional primitives.
                if not isinstance(getattr(command, name), expected):
                    raise TypeError(name)
            return ActionRequest(value.action_id, command)
        except (TypeError, ValueError) as error:
            raise RpcError(-32602, "Invalid action parameters") from error

    def submit(self, value, submission_id=None, session_generation=None):
        if submission_id is None:
            return self._submit(value)
        if session_generation != self.agent.session_generation:
            raise RpcError(-32002, "Session changed; submission was not accepted")
        entry = self._submissions.get(
            submission_id, value, generation=session_generation,
        )
        # Waiting for another delivery of the same ID never owns admission.
        with entry.lock:
            if session_generation != self.agent.session_generation:
                raise RpcError(-32002, "Session changed; submission was not accepted")
            with self._lock:
                if (self._cancelled_generation == session_generation
                        and submission_id in self._cancelled_inputs):
                    return encode(Submission("cancelled", self.snapshot(), submission_id))
            if entry.receipt is not None:
                if entry.status != "rejected":
                    return encode(entry.receipt)
                entry.receipt = None
                entry.status = None
            if entry.error is not None:
                raise entry.error
            try:
                if entry.status is None:
                    return self._submit(value, submission_id=submission_id, admission=entry)
                # A prior attempt admitted the input but failed its snapshot.
                if entry.status == "steering":
                    self.agent.persist_runtime_snapshot()
                entry.receipt = Submission(entry.status, self.snapshot(), submission_id)
                return encode(entry.receipt)
            except BaseException as error:
                if entry.status is None and not (
                    isinstance(error, RpcError) and error.code in {-32602, -32002}
                ):
                    entry.error = error
                raise

    def _submit(self, value, *, submission_id=None, admission=None):
        if not self._initialized:
            raise RpcError(-32002, "Initialize first")
        value = self._input(value)
        with self._lock:
            if self._closing:
                raise RpcError(-32002, "Session is closing")
            if admission is not None and admission.generation != self.agent.session_generation:
                raise RpcError(-32002, "Session changed; submission was not accepted")
            if submission_id is None and self._running and (isinstance(value, ChatInput)
                                         or isinstance(value, str) and not value.startswith("/")):
                submission_id = getattr(value, "submission_id", None) or uuid.uuid4().hex
            if submission_id is not None:
                if isinstance(value, str) and not value.startswith("/"):
                    value = ChatInput(text=value, submission_id=submission_id)
                elif isinstance(value, ChatInput):
                    value = replace(value, submission_id=submission_id)
            self._validate_chat_images(value)
            if isinstance(value, str) and value.startswith("/"):
                self._notify("runtime.command", text=value)
            if self._running:
                if (
                    isinstance(value, ChatInput)
                    or isinstance(value, str)
                    and not value.startswith("/")
                ):
                    accepted = self.agent.submit_user_steering(value, persist=False)
                    status = "steering" if accepted else "rejected"
                    if not accepted and not self.agent.stop_requested():
                        self.commands.queue_input(value)
                        status = "queued"
                else:
                    request = self.commands.prepare_during_turn(value)
                    status = "queued" if request is None else "running"
                    if request is not None:
                        self._spawn(request, concurrent=True)
            else:
                # Clear the previous turn's stop before admission becomes visible.
                # Workers must preserve interrupts received after this boundary.
                self.agent.clear_stop_request()
                self._running = True
                status = "running"
                self._spawn(value)
            if admission is not None:
                admission.status = status
            if status == "queued":
                self._lock.notify_all()
            submission = Submission(status, self._publish_state(), submission_id)
        # Admission remains atomic and ledger-durable. Snapshot capture can
        # wait for context/goal work that itself publishes through this lock.
        if status == "steering":
            self.agent.persist_runtime_snapshot()
        if admission is not None:
            admission.receipt = submission
        return encode(submission)

    def _validate_chat_images(self, value, *, check_model=True):
        if not isinstance(value, ChatInput):
            return
        if not value.text.strip() and not value.images:
            raise RpcError(-32602, "Chat input is empty")
        if not value.images:
            return
        self.images._check_session(value.session_id, value.session_generation)
        # Capability fallback happens during provider projection. Canonical history
        # retains path references for the initial text-only case and later switches.
        try:
            for image in value.images:
                self.agent.image_store.validate_reference(value.session_id, image)
        except (OSError, ValueError) as error:
            raise RpcError(-32602, str(error)) from error

    def _spawn(self, value, *, concurrent=False):
        worker = threading.Thread(
            target=self._run,
            args=(value, concurrent),
            name="runtime-operation",
            daemon=True,
        )
        self._workers.add(worker)
        worker.start()

    def _goal_changed(self):
        if self._initialized:
            self._publish_state()
            self.bus.refresh_view(
                GoalViewModel(
                    self.agent.goal_controller.state,
                    self.config.goal_default_token_budget,
                ),
                title="Goal",
                reuse_key="goal",
            )

    def ready(self):
        with self._lock:
            if not self._initialized:
                raise RpcError(-32002, "Initialize first")
            self._ready = True
            self._wake_goal()
            return encode(self._publish_state())

    def _next_goal(self):
        goal = self.agent.goal_controller.state
        if (
            not self._ready
            or self._closing
            or self.agent.stop_requested()
            or goal is None
            or goal.status != "active"
            or self.agent.active_mode == "planner"
            or not self.agent.is_tool_allowed_in_mode("update_goal")
        ):
            return None
        return _GoalContinuation(goal.id, self.agent.session_generation)

    def _can_auto_continue_goal(self) -> bool:
        with self._lock:
            return self._next_goal() is not None

    @contextmanager
    def _admit_goal_turn(self, candidate):
        with self._lock:
            admitted = (
                len(self._workers) == 1
                and not self.commands.has_pending
                and self._next_goal() == candidate
            )
            yield admitted
        if admitted:
            self.bus.info("Continuing the active goal automatically.")

    def _wake_goal(self) -> bool:
        # Called under the admission lock, after all user/client work is drained.
        if self._running or self._workers:
            return False
        value = self._next_goal()
        if value is None:
            return False
        self.agent.clear_stop_request()
        self._running = True
        self._spawn(value)
        return True

    def _next_main_operation(self):
        # Keep the main worker busy while concurrent controls settle so wait_idle()
        # cannot finish between two turns of the same active goal.
        while not self._closing:
            pending = self.commands.next_pending()
            if pending is not None:
                return pending
            goal = self._next_goal()
            if goal is None or len(self._workers) == 1:
                return goal
            self._lock.wait()
        return None

    def _observe_goal_tool(self, event: AgentEvent) -> None:
        if event.agent_id != self.agent.agent_id or not event.tool_name:
            return
        # Parallel calls publish arguments at start and outcomes at finish.
        key = event.correlation_id or event.tool_name
        with self._progress_lock:
            if event.event_type is AgentEventType.TOOL_CALL_START:
                self._tool_arguments[key] = event.tool_args or {}
            elif event.event_type is AgentEventType.TOOL_CALL_END:
                args = self._tool_arguments.pop(key, event.tool_args or {})
                success = (
                    event.tool_outcome.success
                    if event.tool_outcome
                    else event.tool_success
                )
                if success:
                    self._successful_calls.append((event.tool_name, args))

    def _chat(self, *args, **kwargs):
        limit = self._max_no_progress_turns
        if limit is None:
            return self.agent.chat(*args, **kwargs)
        with self._progress_lock:
            self._tool_arguments.clear()
            self._successful_calls.clear()
        controller = self.agent.goal_controller
        goal = controller.state
        if goal is None or goal.status != "active":
            return self.agent.chat(*args, **kwargs)
        if goal.id != self._no_progress_goal_id:
            self._no_progress_goal_id = goal.id
            self._consecutive_no_progress_turns = 0
            self._seen_read_calls.clear()
        plan_before = self.agent.plan_controller.state
        response = self.agent.chat(*args, **kwargs)
        current = controller.state
        if (
            current is None
            or current.id != goal.id
            or current.status != "active"
            or self.agent.stop_requested()
            or self._closing
        ):
            return response

        if self._made_progress(plan_before):
            self._consecutive_no_progress_turns = 0
        else:
            self._consecutive_no_progress_turns += 1
            if self._consecutive_no_progress_turns >= limit:
                controller.stop("blocked")
                self.bus.warning(
                    f"Goal blocked after {limit} consecutive turns with no progress."
                )
        return response

    def _made_progress(self, plan_before) -> bool:
        # Record every new read even if a different call already made progress.
        with self._progress_lock:
            calls = list(self._successful_calls)
        progress = False
        for name, arguments in calls:
            if name in {"write_file", "edit_file", "apply_patch", "shell"}:
                progress = True
            elif name == "shell_session" and arguments.get("action") in {
                "write", "interrupt", "terminate",
            }:
                progress = True
            elif name in _PROGRESS_READS:
                key = (
                    name,
                    json.dumps(arguments, sort_keys=True, separators=(",", ":"), default=str),
                )
                if key not in self._seen_read_calls:
                    self._seen_read_calls.add(key)
                    progress = True
            elif name == "update_plan":
                # Identical replacements still receive a new revision and event ID.
                plan = self.agent.plan_controller.state
                if (plan.items, plan.explanation) != (plan_before.items, plan_before.explanation):
                    progress = True
        return progress

    def _run(self, value, concurrent):
        try:
            while value is not None:
                try:
                    continuation = isinstance(value, _GoalContinuation)
                    if continuation:
                        response = self._chat(
                            "", goal_continuation=True, clear_stop=False,
                            turn_admission=self._admit_goal_turn(value),
                        )
                        result = CommandResult(
                            session_id=self.commands.session_id, response=response,
                            turn_outcome=getattr(self.agent, "last_turn_outcome", None),
                        )
                    else:
                        result = self.commands.submit(
                            value, during_turn=concurrent, clear_stop=False
                        )
                    if result.control == "chat":
                        with self._lock:
                            # An accepted, queued image survives a later model switch.
                            # The request projection decides whether its bytes are sent.
                            self._validate_chat_images(value, check_model=False)
                        response = self._chat(
                            self.commands.prepare_chat_input(value), clear_stop=False
                        )
                        result = CommandResult(
                            session_id=self.commands.session_id, response=response,
                            turn_outcome=getattr(self.agent, "last_turn_outcome", None),
                        )
                    self._notify("runtime.completed", result=encode(result))
                    if result.control == "exit":
                        with self._lock:
                            self._closing = True
                    if (
                        not concurrent
                        and not self._closing
                        and self.agent.stop_requested()
                    ):
                        self.agent.goal_controller.stop("paused")
                except KeyboardInterrupt:
                    self.agent.goal_controller.stop("paused")
                    self.agent.request_stop()
                    self.bus.warning("Interrupted.")
                except BaseException as error:
                    if not concurrent:
                        self.agent.goal_controller.stop(
                            "usage_limited"
                            if getattr(error, "status_code", None) == 429
                            else "blocked"
                        )
                    log.exception("Runtime operation failed")
                    try:
                        self.commands.record_chat_failure(error)
                    except Exception:
                        log.exception("Failed to record chat failure")
                    self.bus.error(
                        f"Operation failed: {type(error).__name__}: {error}",
                        kind=UIEventKind.SYSTEM,
                    )
                    self._notify(
                        "runtime.failed",
                        error_type=type(error).__name__,
                        message=str(error),
                    )
                with self._lock:
                    value = None if concurrent else self._next_main_operation()
                    if not concurrent:
                        self._running = value is not None
                        if self._running:
                            self.agent.clear_stop_request()
                    self._publish_state()
        except BaseException:
            log.exception("Runtime could not record or publish its result")
            with self._lock:
                self._closing = True
                if not concurrent:
                    self._running = False
            self.peer.close()
        finally:
            with self._lock:
                self._workers.discard(threading.current_thread())
                if self._wake_goal():
                    self._publish_state()
                self._lock.notify_all()

    def admit_steering(self, text):
        if not isinstance(text, str):
            raise RpcError(-32602, "Expected steering text")
        with self._lock:
            result = (
                self.agent.admit_user_steering(text, persist=False)
                if self._running and not self._closing
                else None
            )
        if result is not None:
            self.agent.persist_runtime_snapshot()
        self._publish_state()
        return result

    def stop(self):
        with self._lock:
            self.agent.request_stop()
        self.interactions.cancel_all(reason="turn stopped")
        self.agent.goal_controller.stop("paused")
        self._publish_state()

    def cancel_input(self, input_id, session_generation):
        if not isinstance(input_id, str) or not input_id:
            raise RpcError(-32602, "Expected a queued input ID")
        with self._lock:
            if session_generation != self.agent.session_generation:
                raise RpcError(-32002, "Session changed before the message was withdrawn")
            if self._cancelled_generation != session_generation:
                self._cancelled_inputs.clear()
                self._cancelled_generation = session_generation
            result = self._cancelled_inputs.get(input_id)
            if result is None:
                item = self.agent.cancel_user_steering(input_id)
                if item is not None:
                    content, submission_id, steering_id = item.content, item.submission_id, item.steering_id
                else:
                    queued = self.commands.cancel_pending_input(input_id)
                    if queued is None:
                        return {"outcome": "not_pending"}
                    content, submission_id, steering_id = queued.content(""), queued.submission_id, None
                    self.agent.history_ledger.append(
                        "queued_input_cancelled", {"submission_id": submission_id},
                        agent_id=self.agent.agent_id,
                    )
                result = {"outcome": "cancelled", "input_id": input_id,
                          "submission_id": submission_id, "steering_id": steering_id,
                          "content": content, "session_generation": session_generation}
                for key in (input_id, submission_id, steering_id):
                    if key:
                        self._cancelled_inputs[key] = result
        # Snapshot persistence must not hold the runtime admission lock.
        self.agent.persist_runtime_snapshot()
        self._notify("runtime.input_cancelled", **result)
        self._publish_state()
        return result

    def interrupt(self, *, steering_only=False, session_generation=None):
        if not isinstance(steering_only, bool):
            raise RpcError(-32602, "steering_only must be a boolean")
        with self._lock:
            if session_generation is not None and (
                type(session_generation) is not int
                or session_generation != self.agent.session_generation
            ):
                raise RpcError(-32002, "Session changed before steering was promoted")
            result = self.agent.request_interrupt_intent(steering_only=steering_only)
        if steering_only and result.outcome.value != "promoted":
            return {"outcome": result.outcome.value, "discarded_count": 0}
        self.interactions.cancel_all(reason="turn interrupted")
        if not steering_only:
            self.agent.goal_controller.stop("paused")
        self._publish_state()
        return {
            "outcome": result.outcome.value,
            "discarded_count": result.discarded_count,
        }

    def resize(self, rows, columns):
        manager = self.agent.process_manager
        if manager is not None:
            manager.resize_tty_sessions(
                rows=max(1, int(rows)),
                columns=max(1, int(columns)),
                agent_id=self.agent.agent_id,
                owner_session_id=self.commands.session_id,
                session_generation=self.agent.session_generation,
            )

    def shutdown(self):
        with self._shutdown_lock:
            if not self._shutdown_complete:
                self._shutdown()
                self._shutdown_complete = True
            return self.commands.exit_saved_session_id

    def _shutdown(self):
        def progress(message):
            self._notify("runtime.shutdown_progress", message=message)

        progress("Stopping active tasks...")
        with self._lock:
            self._closing = True
            self._lock.notify_all()
            self.images.close()
            self.attachments.close()
            self.commands.clear_pending()
            discarded = self.agent.discard_pending_user_steering(
                reason="session_exit", persist=False
            )
            self.agent.request_stop()
        if discarded:
            self.agent.persist_runtime_snapshot()
        self.interactions.shutdown(reason="session closed")
        self.agent.approval_provider.close()
        with self._lock:
            if not self._lock.wait_for(lambda: not self._workers, timeout=10):
                raise TimeoutError("Backend operations did not stop within 10 seconds")
        self.agent.reconcile_pending_tool_calls("session closed")
        self.commands.save_exit(progress=progress)
        if getattr(self.agent, "_session_writer_lease", None) is not None:
            self.agent.unbind_session_persistence()
        self._publish_state()
