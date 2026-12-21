"""LLM client - wraps OpenAI-compatible APIs."""

import json
import queue as queue
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any, Optional, cast
from urllib.parse import urlparse

from openai import OpenAI, APIConnectionError, APITimeoutError, RateLimitError

from reuleauxcoder.domain.cancellation import CancellationSignal
from reuleauxcoder.domain.images import (
    ImageRecovery,
    ImageStorePort,
    project_images,
    image_request_stats,
    image_parts,
    input_modalities,
)
from reuleauxcoder.domain.context.replay import content_hash
from reuleauxcoder.domain.hooks.registry import HookRegistry
from reuleauxcoder.domain.hooks.types import (
    AfterLLMResponseContext,
    BeforeLLMRequestContext,
    HookDiagnostic,
    HookKind,
    HookPoint,
)
from reuleauxcoder.domain.llm.context_messages import normalize_provider_message_roles
from reuleauxcoder.domain.llm.errors import (
    INCOMPLETE_FINISH_REASONS as INCOMPLETE_FINISH_REASONS,
    ContextWindowExceeded,
    IncompleteModelResponse,
    LLMRequestCancelled,
    LLMRequestDeferred,
)
from reuleauxcoder.domain.llm.models import ToolCall as ToolCall, LLMResponse
from reuleauxcoder.domain.runtime.performance import RuntimePerformanceMonitor
from reuleauxcoder.domain.runtime.notification_kind import UIEventBusPort, UIEventKind
from reuleauxcoder.services.llm.diagnostics import (
    build_debug_trace,
    persist_llm_error_diagnostic,
    resolve_diagnostics_dir,
    snapshot_messages as snapshot_messages,
)
from reuleauxcoder.services.llm.sanitizer import (
    DEFAULT_REASONING_REPLAY_PLACEHOLDER,
    sanitize_messages_for_llm,
)
from reuleauxcoder.services.llm.providers import (
    ANTHROPIC_DEFAULT_BASE_URL,
    AnthropicMessagesProvider,
    OpenAICompatibleProvider,
    OpenAIResponsesProvider,
    ProviderAdapter,
    close_provider,
    normalize_provider_family,
    normalize_request_mode,
    is_context_window_error,
)
from reuleauxcoder.services.llm.streaming import (
    ChatStreamState,
    LLMDispatchCallbackError,
    LLMToolArgumentsError,
    _CANCELLATION_POLL_SECONDS,
    _cancellable_stream_open,
    _safe_exception_type,
    _stream_options_unsupported,
    consume_chat_stream,
    # Compatibility re-exports for callers importing helpers through client.py.
    MAX_DEBUG_STREAM_EVENTS as MAX_DEBUG_STREAM_EVENTS,
    _STREAM_DONE as _STREAM_DONE,
    _STREAM_QUEUE_MAXSIZE as _STREAM_QUEUE_MAXSIZE,
    _cancellable_stream_chunks as _cancellable_stream_chunks,
    _close_stream as _close_stream,
    _close_stream_detached as _close_stream_detached,
    _extract_stream_event as _extract_stream_event,
    _parse_tool_arguments as _parse_tool_arguments,
    _reject_non_finite_json as _reject_non_finite_json,
)


LLM_MAX_ATTEMPTS = 3


def canonicalize_request_params(params: dict[str, Any]) -> dict[str, Any]:
    """Detach the JSON-compatible provider payload from mutable hook state."""

    def snapshot(value: Any) -> Any:
        if isinstance(value, dict):
            return {str(key): snapshot(child) for key, child in value.items()}
        if isinstance(value, list | tuple):
            return [snapshot(child) for child in value]
        if value is None or isinstance(value, str | int | float | bool):
            return value
        return str(value)

    return snapshot(params)


def _persist_debug_trace(
    payload: dict[str, Any], *, session_id: str | None, trace_id: str | None,
    diagnostics_dir: Path | str | None = None,
) -> Path:
    diagnostics_dir = resolve_diagnostics_dir(diagnostics_dir)
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    session_slug = session_id or "no_session"
    trace_slug = trace_id or "no_trace"
    path = diagnostics_dir / f"llm_trace_{timestamp}_{session_slug}_{trace_slug}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


class _ChatOperation:
    """Track a single request, including retries that can outlive cancellation."""

    def __init__(
        self, llm: "LLM", session_id: str | None, trace_id: str | None,
        metadata: dict[str, Any] | None, cancellation_event: CancellationSignal | None,
    ) -> None:
        self.llm = llm
        self.session_id = session_id
        self.trace_id = trace_id
        self.cancellation_event = cancellation_event
        self.operation_id = trace_id or f"model-{uuid.uuid4().hex}"
        self.started = time.monotonic()
        self.metadata = dict(metadata or {})
        self.metadata.setdefault("session_id", session_id)
        self.phase: str | None = None
        self.phase_started = self.started
        self.attempt: int | None = None
        self.lock = threading.RLock()
        self.terminal = False

    def report_phase(
        self, phase: str, *, status: str = "running", detail: str | None = None,
        attempt: int | None = None, max_attempts: int | None = None,
        error_type: str | None = None,
    ) -> None:
        now = time.monotonic()
        monitor = self.llm.performance_monitor

        def record(name: str, started: float, **attributes: Any) -> None:
            if monitor is not None:
                monitor.record(
                    "llm", name, (now - started) * 1000,
                    status={"failed": "error", "cancelled": "cancelled"}.get(status, "ok"),
                    attributes={
                        "model": self.llm.model,
                        **attributes,
                        "session_id": self.metadata.get("session_id"),
                        "turn_id": self.metadata.get("turn_id"),
                        "trace_id": self.trace_id,
                        "error_type": error_type,
                    },
                )

        if self.phase is not None:
            record(self.phase, self.phase_started, attempt=self.attempt)
        running = status == "running"
        if running:
            self.phase, self.attempt, self.phase_started = phase, attempt, now
        else:
            self.phase = self.attempt = None
            record("request_total", self.started)
        self.llm._emit_operation_phase(
            operation_id=self.operation_id, phase=phase, status=status, detail=detail,
            started_at=time.time() if running else None,
            elapsed_ms=None if running else int((time.monotonic() - self.started) * 1000),
            attempt=attempt, max_attempts=max_attempts,
            cancelable=self.cancellation_event is not None,
            error_type=error_type, metadata=self.metadata,
        )

    def finish_operation(
        self, phase: str, *, status: str, detail: str | None = None,
        error_type: str | None = None,
    ) -> None:
        with self.lock:
            if self.terminal:
                return
            self.terminal = True
            self.report_phase(phase, status=status, detail=detail, error_type=error_type)

    def retry_observer(
        self, attempt: int, maximum: int, wait: float, error: BaseException,
    ) -> None:
        with self.lock:
            if self.terminal:
                return
            self.report_phase(
                "retry_backoff", detail=f"{type(error).__name__}; waiting {wait:.0f}s",
                attempt=attempt, max_attempts=maximum,
            )


class LLM:
    """LLM client that wraps OpenAI-compatible APIs."""

    def __init__(
        self,
        model: str,
        api_key: str,
        base_url: Optional[str] = None,
        provider: str = "openai-compatible",
        request_mode: str | None = None,
        responses_state: str = "local",
        responses_cache_mode: str = "implicit",
        temperature: float = 0.0,
        max_tokens: int = 4096,
        preserve_reasoning_content: bool = True,
        backfill_reasoning_content_for_tool_calls: bool = False,
        reasoning_effort: str | None = None,
        thinking_enabled: bool | None = None,
        reasoning_replay_mode: str | None = None,
        reasoning_replay_placeholder: str = DEFAULT_REASONING_REPLAY_PLACEHOLDER,
        reasoning_effort_values: dict[str, object] | None = None,
        reasoning_effort_param: str = "reasoning_effort",
        debug_trace: bool = False,
        ui_bus: UIEventBusPort | None = None,
        support_modal: tuple[str, ...] = ("text",),
        diagnostics_dir: Path | str | None = None,
    ):
        self.model = model
        self.diagnostics_dir = diagnostics_dir
        self.support_modal = input_modalities(support_modal)
        self.image_store: ImageStorePort | None = None
        self._image_recovery_key: tuple | None = None
        self._image_recovery = ImageRecovery()
        self.last_image_attempts: list[dict[str, Any]] = []
        self.image_projection_sources: dict[str, dict] = {}
        self.provider_family = normalize_provider_family(provider)
        self.provider = self.provider_family
        if self.provider_family not in {"openai-compatible", "anthropic"}:
            raise ValueError(f"Unsupported model provider: {self.provider_family}")
        self.request_mode = normalize_request_mode(
            self.provider_family, request_mode
        )
        if responses_state != "local":
            raise ValueError("responses_state must be local")
        if responses_cache_mode not in {"implicit", "explicit"}:
            raise ValueError("responses_cache_mode must be implicit or explicit")
        self.responses_state = responses_state
        self.responses_cache_mode = responses_cache_mode
        effective_base_url = (
            base_url
            if base_url is not None or self.provider_family != "anthropic"
            else ANTHROPIC_DEFAULT_BASE_URL
        )
        # Retry ownership lives in _call_with_retry so attempts are observable
        # and cannot multiply with the SDK's own retry loop.
        self._provider_adapter = self._build_provider_adapter(
            self.provider_family,
            request_mode=self.request_mode,
            responses_cache_mode=self.responses_cache_mode,
            api_key=api_key,
            base_url=effective_base_url,
        )
        self.api_key = api_key
        self.base_url = effective_base_url
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.preserve_reasoning_content = preserve_reasoning_content
        self.backfill_reasoning_content_for_tool_calls = (
            backfill_reasoning_content_for_tool_calls
        )
        self.reasoning_effort = reasoning_effort
        self.reasoning_effort_values = reasoning_effort_values
        self.reasoning_effort_param = reasoning_effort_param
        self.thinking_enabled = thinking_enabled
        self.reasoning_replay_mode = reasoning_replay_mode
        self.reasoning_replay_placeholder = reasoning_replay_placeholder
        self.debug_trace = debug_trace
        self.ui_bus = ui_bus
        self.last_dispatched_request: dict[str, Any] | None = None
        self.last_debug_trace_path: str | None = None
        self.last_provider_cleanup_error_type: str | None = None
        self.performance_monitor: RuntimePerformanceMonitor | None = None

    def reconfigure(
        self,
        *,
        model: str,
        api_key: str,
        base_url: Optional[str],
        provider: str | None = None,
        request_mode: str | None = None,
        responses_state: str = "local",
        responses_cache_mode: str = "implicit",
        temperature: float,
        max_tokens: int,
        preserve_reasoning_content: bool | None = None,
        backfill_reasoning_content_for_tool_calls: bool | None = None,
        reasoning_effort: str | None = None,
        thinking_enabled: bool | None = None,
        reasoning_replay_mode: str | None = None,
        reasoning_replay_placeholder: str | None = None,
        reasoning_effort_values: dict[str, object] | None = None,
        reasoning_effort_param: str | None = None,
        debug_trace: bool | None = None,
        support_modal: tuple[str, ...] = ("text",),
    ) -> None:
        """Hot-swap runtime model/client settings.

        All optional fields are always applied, even when ``None``, so that
        switching model profiles fully resets reasoning/thinking state.
        """
        provider_family = normalize_provider_family(
            self.provider_family if provider is None else provider
        )
        if provider_family not in {"openai-compatible", "anthropic"}:
            raise ValueError(f"Unsupported model provider: {provider_family}")
        effective_request_mode = normalize_request_mode(
            provider_family, request_mode
        )
        if responses_state != "local":
            raise ValueError("responses_state must be local")
        if responses_cache_mode not in {"implicit", "explicit"}:
            raise ValueError("responses_cache_mode must be implicit or explicit")
        effective_base_url = (
            base_url
            if base_url is not None or provider_family != "anthropic"
            else ANTHROPIC_DEFAULT_BASE_URL
        )
        replacement = self._build_provider_adapter(
            provider_family,
            request_mode=effective_request_mode,
            responses_cache_mode=responses_cache_mode,
            api_key=api_key,
            base_url=effective_base_url,
        )
        previous = self._provider_adapter
        self._provider_adapter = replacement
        cleanup_error_type = close_provider(previous)
        self.last_provider_cleanup_error_type = cleanup_error_type
        if cleanup_error_type is not None:
            monitor = self.performance_monitor
            if monitor is not None:
                try:
                    monitor.record(
                        "model",
                        "provider_cleanup",
                        0.0,
                        status="error",
                        attributes={"error_type": cleanup_error_type},
                    )
                except Exception:
                    pass
            try:
                self._emit_debug(
                    "[llm] previous provider cleanup failed",
                    phase="provider_cleanup",
                    error_type=cleanup_error_type,
                )
            except Exception:
                pass
        self.model = model
        self.support_modal = input_modalities(support_modal)
        self._image_recovery_key = None
        self._image_recovery = ImageRecovery()
        self.provider_family = provider_family
        self.provider = provider_family
        self.request_mode = effective_request_mode
        self.responses_state = responses_state
        self.responses_cache_mode = responses_cache_mode
        self.api_key = api_key
        self.base_url = effective_base_url
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.preserve_reasoning_content = (
            preserve_reasoning_content
            if preserve_reasoning_content is not None
            else True
        )
        self.backfill_reasoning_content_for_tool_calls = (
            backfill_reasoning_content_for_tool_calls or False
        )
        self.reasoning_effort = reasoning_effort
        self.thinking_enabled = thinking_enabled
        self.reasoning_replay_mode = reasoning_replay_mode
        self.reasoning_replay_placeholder = reasoning_replay_placeholder
        self.reasoning_effort_values = reasoning_effort_values
        self.reasoning_effort_param = reasoning_effort_param or "reasoning_effort"
        if debug_trace is not None:
            self.debug_trace = debug_trace

    @staticmethod
    def _build_provider_adapter(
        family: str,
        *,
        request_mode: str,
        responses_cache_mode: str,
        api_key: str,
        base_url: str | None,
    ) -> ProviderAdapter:
        if family == "anthropic":
            return AnthropicMessagesProvider(
                api_key=api_key,
                base_url=base_url,
            )
        client = OpenAI(
            api_key=api_key,
            base_url=base_url,
            max_retries=0,
        )
        retryable = (RateLimitError, APITimeoutError, APIConnectionError)
        if request_mode == "responses":
            return OpenAIResponsesProvider(
                client,
                retryable,
                cache_mode=responses_cache_mode,
            )
        return OpenAICompatibleProvider(client, retryable)

    @property
    def client(self) -> object:
        """Compatibility access to the active adapter's concrete client."""
        return self._provider_adapter.client

    @client.setter
    def client(self, value: object) -> None:
        self._provider_adapter.client = value

    def close(self) -> None:
        """Release the active provider; runner cleanup owns failure isolation."""
        self._provider_adapter.close()

    @property
    def supports_images(self) -> bool:
        return "image" in self.support_modal

    def _emit_debug(self, message: str, **data: Any) -> None:
        """Emit a debug UI event when a bus is attached."""
        if self.ui_bus is not None:
            self.ui_bus.debug(message, kind=UIEventKind.AGENT, **data)

    def _emit_operation_phase(
        self,
        *,
        operation_id: str,
        phase: str,
        status: str = "running",
        detail: str | None = None,
        started_at: float | None = None,
        elapsed_ms: int | None = None,
        attempt: int | None = None,
        max_attempts: int | None = None,
        cancelable: bool = False,
        error_type: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Publish a credential-free request lifecycle transition."""
        if self.ui_bus is None:
            return
        event_metadata = metadata or {}
        endpoint_host = None
        if self.base_url:
            try:
                endpoint_host = urlparse(str(self.base_url)).hostname
            except ValueError:
                endpoint_host = None
        self.ui_bus.emit_operation_phase(
            operation_id=operation_id,
            operation="model",
            phase=phase,
            status=status,
            detail=detail,
            started_at=started_at,
            elapsed_ms=elapsed_ms,
            attempt=attempt,
            max_attempts=max_attempts,
            cancelable=cancelable,
            endpoint_host=endpoint_host,
            error_type=error_type,
            agent_id=event_metadata.get("agent_id"),
            session_generation=event_metadata.get("session_generation"),
            session_id=event_metadata.get("session_id"),
            turn_id=event_metadata.get("turn_id"),
        )

    def chat(
        self,
        messages: list[dict],
        tools: Optional[list[dict]] = None,
        on_token: Optional[Callable[[str], None]] = None,
        on_reasoning_token: Optional[Callable[[str], None]] = None,
        hook_registry: HookRegistry | None = None,
        session_id: str | None = None,
        trace_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        cancellation_event: CancellationSignal | None = None,
        max_output_tokens: int | None = None,
    ) -> LLMResponse:
        """Send messages, stream back response, handle tool calls."""
        from reuleauxcoder.domain.llm.usage import usage_recorder

        recorder = usage_recorder.get()
        usage_sink = recorder() if recorder is not None else None
        operation = _ChatOperation(self, session_id, trace_id, metadata, cancellation_event)
        operation.report_phase("request_build")
        self.last_dispatched_request = None
        image_request_id = self._image_request_id = object()
        self.last_image_attempts = []
        self.image_projection_sources = {}
        self.last_debug_trace_path = None
        raw_messages = [dict(msg) for msg in messages]
        messages, params = self._prepare_chat_messages(
            operation, messages, tools, metadata, max_output_tokens,
        )
        before_context = BeforeLLMRequestContext(
            hook_point=HookPoint.BEFORE_LLM_REQUEST,
            agent_id=(metadata or {}).get("agent_id"),
            session_generation=(metadata or {}).get("session_generation"),
            request_params=dict(params),
            messages=list(messages),
            tools=list(tools) if tools else [],
            model=self.model,
            session_id=session_id,
            turn_id=(metadata or {}).get("turn_id"),
            trace_id=trace_id,
            metadata=dict(metadata or {}),
        )
        # Guard and transform failures finish the operation before provider diagnostics apply.
        before_context = self._run_before_request_hooks(
            operation, hook_registry, before_context,
        )

        state = ChatStreamState()
        try:
            if cancellation_event is not None and cancellation_event.is_set():
                raise LLMRequestCancelled("LLM request cancelled before dispatch")
            has_dispatch_effects = self._commit_dispatch_callbacks(
                operation, hook_registry, before_context,
            )
            # Freeze the payload only after callbacks have claimed or removed their
            # contributions. Keep the current params available for diagnostics.
            params = dict(before_context.request_params)
            params["messages"] = normalize_provider_message_roles(
                self._project_for_model(operation, before_context.messages)
            )
            original_image_messages = params["messages"]
            params["messages"] = self._project_image_recovery(original_image_messages)
            stream, stream_options_enabled = self._open_chat_stream(
                operation,
                params,
                original_messages=original_image_messages,
                image_request_id=image_request_id,
                has_dispatch_effects=has_dispatch_effects,
            )
            operation.report_phase("await_first_chunk")
            response = consume_chat_stream(
                stream,
                state,
                settings=self,
                cancellation_event=cancellation_event,
                on_first_chunk=lambda: operation.report_phase("streaming"),
                on_token=on_token,
                on_reasoning_token=on_reasoning_token,
            )
            return self._finalize_chat_response(
                operation,
                response,
                state,
                params=params,
                stream_options_enabled=stream_options_enabled,
                raw_messages=raw_messages,
                messages=messages,
                before_context=before_context,
                hook_registry=hook_registry,
            )
        except IncompleteModelResponse as error:
            operation.finish_operation(
                "incomplete", status="failed", detail=str(error),
                error_type=type(error).__name__,
            )
            raise
        except LLMRequestCancelled:
            operation.finish_operation("cancelled", status="cancelled")
            raise
        except Exception as error:
            self._handle_chat_error(
                operation,
                error,
                params=params,
                raw_messages=raw_messages,
                messages=messages,
                before_context=before_context,
            )
            raise
        finally:
            if usage_sink is not None and state.received_first_chunk:
                usage_sink(state.usage(messages))

    def _project_for_model(self, operation: _ChatOperation, source: list[dict]) -> list[dict]:
        session_id = operation.session_id
        metadata = operation.metadata
        projected = project_images(
            source,
            supports_images=self.supports_images,
            load_image=(lambda image: self.image_store.data_url(session_id, image))
            if self.image_store is not None and session_id else None,
            retention=metadata.get("image_retention", "history"),
            turn_id=metadata.get("image_turn_id", metadata.get("turn_id")),
        )
        for original, message in zip(source, projected):
            if image_parts([original]):
                self.image_projection_sources[content_hash(message)] = (
                    self.image_projection_sources.get(content_hash(original), original)
                )
        return projected

    def _prepare_chat_messages(
        self, operation: _ChatOperation, messages: list[dict], tools: list[dict] | None,
        metadata: dict[str, Any] | None, max_output_tokens: int | None,
    ) -> tuple[list[dict], dict[str, Any]]:
        session_id = operation.session_id
        event_metadata = operation.metadata
        recovery_key = (
            session_id,
            event_metadata.get("agent_id"),
            event_metadata.get("image_turn_id")
            or event_metadata.get("turn_id")
            or operation.operation_id,
        )
        if recovery_key != self._image_recovery_key and (
            event_metadata.get("turn_id")
            or event_metadata.get("image_turn_id")
            or image_parts(messages)
        ):
            self._image_recovery_key = recovery_key
            self._image_recovery = ImageRecovery()

        messages = sanitize_messages_for_llm(
            self._project_for_model(operation, messages),
            preserve_reasoning_content=self.preserve_reasoning_content,
            backfill_reasoning_content_for_tool_calls=self.backfill_reasoning_content_for_tool_calls,
            reasoning_replay_mode=self.reasoning_replay_mode,
            reasoning_replay_placeholder=self.reasoning_replay_placeholder
            or DEFAULT_REASONING_REPLAY_PLACEHOLDER,
            thinking_enabled=bool(self.thinking_enabled),
        )

        if self.thinking_enabled and self.preserve_reasoning_content:
            placeholder = self.reasoning_replay_placeholder
            backfilled_indices = [
                idx
                for idx, msg in enumerate(messages)
                if msg.get("role") == "assistant"
                and msg.get("tool_calls")
                and isinstance(msg.get("reasoning_content"), str)
                and msg["reasoning_content"] == placeholder
            ]
            if backfilled_indices:
                self._emit_debug(
                    "[reasoning] sanitizer backfilled placeholder "
                    "reasoning_content for tool-call assistant messages",
                    placeholder=placeholder,
                    message_indices=backfilled_indices,
                    count=len(backfilled_indices),
                )
        from reuleauxcoder.services.llm.request_parameters import model_request_parameters

        params = model_request_parameters(self, messages, max_output_tokens=max_output_tokens)
        if self.request_mode == "responses":
            if session_id:
                params["_rc_session_id"] = session_id
            if (metadata or {}).get("volatile_tail"):
                params["_rc_volatile_tail_count"] = 1
        if tools:
            params["tools"] = tools
        return messages, params

    def _run_before_request_hooks(
        self, operation: _ChatOperation, registry: HookRegistry | None,
        context: BeforeLLMRequestContext,
    ) -> BeforeLLMRequestContext:
        if registry is None:
            return context
        point = HookPoint.BEFORE_LLM_REQUEST
        try:
            guards = registry.run_guards(point, context)
            denied = next((d for d in guards if not d.allowed), None)
            if denied is not None:
                raise RuntimeError(denied.reason or "LLM request blocked by guard hook")
            transformed = registry.run_transforms(point, context)
            registry.run_observers(point, transformed)
            return cast(BeforeLLMRequestContext, transformed)
        except LLMRequestDeferred:
            operation.finish_operation(
                "completed", status="completed", detail="Deferred for context compaction",
            )
            raise
        except LLMRequestCancelled:
            operation.finish_operation("cancelled", status="cancelled")
            raise
        except Exception as error:
            operation.finish_operation(
                "failed",
                status="failed",
                detail=str(error)[:160] or type(error).__name__,
                error_type=type(error).__name__,
            )
            raise

    def _commit_dispatch_callbacks(
        self, operation: _ChatOperation, hook_registry: HookRegistry | None,
        before_context: BeforeLLMRequestContext,
    ) -> bool:
        has_dispatch_effects = before_context._has_dispatch_callbacks()
        # A broken telemetry sink must neither block nor revive dispatch.
        if has_dispatch_effects:
            with suppress(Exception):
                operation.report_phase("dispatch_callback")
        failures = before_context._commit_dispatch_callbacks()
        if failures:
            primary_error_type = _safe_exception_type(failures[0])
            for error in failures:
                error_type = _safe_exception_type(error)
                diagnostic = HookDiagnostic(
                    hook_name="deferred_dispatch",
                    hook_point=HookPoint.BEFORE_LLM_REQUEST,
                    hook_kind=HookKind.OBSERVER,
                    message=(
                        "Deferred dispatch callback failed "
                        f"(phase=dispatch_callback, error_type={error_type})"
                    ),
                    severity="error",
                )
                with suppress(Exception):
                    if hook_registry is not None:
                        hook_registry.report_diagnostic(diagnostic)
                    else:
                        self._emit_debug(
                            f"[hooks] {diagnostic.message}",
                            phase="dispatch_callback", error_type=error_type,
                        )
            with suppress(Exception):
                operation.finish_operation(
                    "dispatch_callback", status="failed",
                    detail=f"Deferred dispatch callback failed (error_type={primary_error_type})",
                    error_type=primary_error_type,
                )
            raise LLMDispatchCallbackError(error_type=primary_error_type) from None
        if before_context._consume_dispatch_payload_changed():
            refresh_budget = getattr(hook_registry, "refresh_final_request_budget", None)
            if callable(refresh_budget):
                refresh_budget(before_context)
        return has_dispatch_effects

    def _open_chat_stream(
        self, operation: _ChatOperation, params: dict[str, Any], *,
        original_messages: list[dict], image_request_id: object, has_dispatch_effects: bool,
    ) -> tuple[Any, bool]:
        cancellation_event = operation.cancellation_event
        provider_attempts = 1 if has_dispatch_effects else LLM_MAX_ATTEMPTS
        retry_cancellation = None if has_dispatch_effects else cancellation_event

        def open_stream(detail: str | None = None) -> Any:
            self.last_dispatched_request = canonicalize_request_params(params)
            operation.report_phase(
                "connect", detail=detail, attempt=1, max_attempts=provider_attempts,
            )
            return _cancellable_stream_open(
                lambda: self._call_with_image_recovery(
                    params,
                    operation.retry_observer,
                    original_messages=original_messages,
                    cancellation_event=retry_cancellation,
                    max_attempts=provider_attempts,
                    request_id=image_request_id,
                    recovery_cancellation=cancellation_event,
                ),
                cancellation_event,
            )

        try:
            params["stream_options"] = {"include_usage": True}
            return open_stream(), True
        except LLMRequestCancelled:
            raise
        except Exception as error:
            if not _stream_options_unsupported(error):
                raise
            if cancellation_event is not None and cancellation_event.is_set():
                raise LLMRequestCancelled("LLM request cancelled before fallback dispatch")
            params.pop("stream_options", None)
            return open_stream("retrying without stream usage extension"), False

    def _finalize_chat_response(
        self, operation: _ChatOperation, response: LLMResponse, state: ChatStreamState, *,
        params: dict[str, Any], stream_options_enabled: bool, raw_messages: list[dict],
        messages: list[dict], before_context: BeforeLLMRequestContext,
        hook_registry: HookRegistry | None,
    ) -> LLMResponse:
        session_id, trace_id = operation.session_id, operation.trace_id
        if self.thinking_enabled and self.preserve_reasoning_content and not state.reasoning_parts:
            self._emit_debug(
                "[reasoning] thinking enabled but no reasoning_content received in stream",
                model=self.model, has_tool_calls=bool(response.tool_calls),
                content_chars=len(response.content or ""),
            )

        if self.debug_trace:
            trace_payload = build_debug_trace(
                settings=self, session_id=session_id, trace_id=trace_id,
                params=params, stream_options_enabled=stream_options_enabled,
                raw_messages=raw_messages, messages=messages, events=state.debug_events,
                response=response, metadata=before_context.metadata,
            )
            trace_path = _persist_debug_trace(
                trace_payload, session_id=session_id, trace_id=trace_id,
                diagnostics_dir=self.diagnostics_dir,
            )
            self.last_debug_trace_path = str(trace_path)
            self._emit_debug(
                f"LLM trace saved: {trace_path}",
                trace_path=str(trace_path),
                session_id=session_id,
                trace_id=trace_id,
            )

        after_context = AfterLLMResponseContext(
            hook_point=HookPoint.AFTER_LLM_RESPONSE,
            request_params=dict(params),
            response=response,
            model=self.model,
            session_id=session_id,
            trace_id=trace_id,
            metadata=dict(before_context.metadata),
        )

        if hook_registry is not None:
            after_context = hook_registry.run_transforms(
                HookPoint.AFTER_LLM_RESPONSE, after_context
            )
            hook_registry.run_observers(HookPoint.AFTER_LLM_RESPONSE, after_context)

        after_context = cast(AfterLLMResponseContext, after_context)
        operation.finish_operation("completed", status="completed")
        return after_context.response or response

    def _handle_chat_error(
        self, operation: _ChatOperation, error: Exception, *, params: dict[str, Any],
        raw_messages: list[dict], messages: list[dict], before_context: BeforeLLMRequestContext,
    ) -> None:
        session_id = operation.session_id
        phase, error_type = "failed", type(error).__name__
        if isinstance(error, LLMToolArgumentsError):
            phase, error_type = error.phase, error.error_type
        # Telemetry must not replace the original provider failure.
        with suppress(Exception):
            operation.finish_operation(
                phase, status="failed", detail=str(error)[:160] or type(error).__name__,
                error_type=error_type,
            )
        diagnostic_path: Path | None = None
        try:
            diagnostic_path = persist_llm_error_diagnostic(
                model=self.model,
                base_url=self.base_url,
                session_id=session_id,
                request_params=params,
                raw_messages=raw_messages,
                sanitized_messages=messages,
                error=error,
                metadata=dict(before_context.metadata),
                diagnostics_dir=self.diagnostics_dir,
            )
        except Exception as diagnostic_error:
            with suppress(Exception):
                self._emit_debug(
                    "[llm] error diagnostic persistence failed",
                    phase="error_diagnostic",
                    error_type=_safe_exception_type(diagnostic_error),
                )
        if diagnostic_path is not None:
            setattr(error, "llm_diagnostic_path", str(diagnostic_path))
            if session_id:
                before_context.metadata["llm_error_diagnostic_path"] = str(
                    diagnostic_path
                )
        if not isinstance(error, ContextWindowExceeded) and is_context_window_error(error):
            raise ContextWindowExceeded(
                "Provider rejected the request: context window exceeded."
            ) from error

    def _call_with_image_recovery(
        self,
        params: dict,
        on_retry,
        *,
        original_messages: list[dict],
        cancellation_event,
        max_attempts: int,
        request_id,
        recovery_cancellation,
    ):
        while True:
            if self._image_request_id is not request_id:
                raise LLMRequestCancelled("Superseded image request")
            self.last_dispatched_request = canonicalize_request_params(params)
            stats = {
                **image_request_stats(params["messages"]),
                "degradation_level": self._image_recovery.level,
            }
            try:
                return self._call_with_retry_observed(
                    params,
                    on_retry,
                    cancellation_event=cancellation_event,
                    max_attempts=max_attempts,
                )
            except Exception as error:
                if getattr(error, "status_code", None) != 413:
                    raise
                if (
                    self._image_request_id is not request_id
                    or recovery_cancellation is not None
                    and recovery_cancellation.is_set()
                ):
                    raise LLMRequestCancelled("LLM image recovery cancelled") from error
                if not stats["image_count"] or not self._image_recovery.advance(
                    original_messages
                ):
                    raise
                params["messages"] = self._project_image_recovery(original_messages)
                if self.ui_bus is not None:
                    self.ui_bus.warning(
                        "Provider rejected request size. Retrying with "
                        + (
                            "the latest two images."
                            if self._image_recovery.level == 1
                            else "existing images replaced by text markers."
                        )
                        + " Saved image history is preserved."
                    )

    def _project_image_recovery(self, messages: list[dict]) -> list[dict]:
        projected = project_images(
            messages,
            supports_images=self.supports_images,
            recovery=self._image_recovery,
        )
        for original, message in zip(messages, projected):
            source = self.image_projection_sources.get(content_hash(original))
            if source is not None:
                self.image_projection_sources[content_hash(message)] = source
        return projected

    def _record_image_attempt(self, params: dict) -> dict:
        stats = {
            **image_request_stats(params["messages"]),
            "degradation_level": self._image_recovery.level,
        }
        self.last_image_attempts.append(stats)
        return stats

    def _call_with_retry_observed(
        self,
        params: dict,
        on_retry: Callable[[int, int, float, BaseException], None],
        *,
        cancellation_event: CancellationSignal | None,
        max_attempts: int,
    ) -> Any:
        """Keep test/provider overrides compatible while observing core retries."""
        call = self._call_with_retry
        if getattr(call, "__func__", None) is LLM._call_with_retry:
            return call(
                params,
                max_retries=max_attempts,
                on_retry=on_retry,
                cancellation_event=cancellation_event,
            )
        stats = self._record_image_attempt(params)
        try:
            return call(params)
        except Exception as error:
            stats["status_code"] = getattr(error, "status_code", None)
            raise

    def _call_with_retry(
        self,
        params: dict,
        max_retries: int = LLM_MAX_ATTEMPTS,
        *,
        on_retry: Callable[[int, int, float, BaseException], None] | None = None,
        cancellation_event: CancellationSignal | None = None,
    ) -> Any:
        """Retry on transient errors with exponential backoff."""
        for attempt in range(max_retries):
            if cancellation_event is not None and cancellation_event.is_set():
                raise LLMRequestCancelled("LLM request cancelled before retry")
            stats = self._record_image_attempt(params)
            try:
                return self._provider_adapter.open_stream(params)
            except Exception as error:
                stats["status_code"] = getattr(error, "status_code", None)
                if not self._provider_adapter.is_retryable(error):
                    raise
                if cancellation_event is not None and cancellation_event.is_set():
                    raise LLMRequestCancelled("LLM request cancelled during retry")
                if attempt == max_retries - 1:
                    raise
                wait = 2**attempt
                if on_retry is not None:
                    on_retry(attempt + 2, max_retries, wait, error)
                deadline = time.monotonic() + wait
                while True:
                    if cancellation_event is not None and cancellation_event.is_set():
                        raise LLMRequestCancelled(
                            "LLM request cancelled during retry backoff"
                        )
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(_CANCELLATION_POLL_SECONDS, remaining))
