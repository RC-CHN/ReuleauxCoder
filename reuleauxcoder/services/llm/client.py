"""LLM client - wraps OpenAI-compatible APIs."""

import json
import queue
import threading
import time
import uuid
from collections.abc import Callable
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
    INCOMPLETE_FINISH_REASONS, ContextWindowExceeded, IncompleteModelResponse,
    LLMRequestCancelled, LLMRequestDeferred,
)
from reuleauxcoder.domain.llm.models import ToolCall, LLMResponse
from reuleauxcoder.domain.runtime.performance import RuntimePerformanceMonitor
from reuleauxcoder.infrastructure.fs.paths import get_diagnostics_dir
from reuleauxcoder.domain.runtime.notification_kind import UIEventBusPort, UIEventKind
from reuleauxcoder.services.llm.diagnostics import (
    persist_llm_error_diagnostic,
    snapshot_messages,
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


MAX_DEBUG_STREAM_EVENTS = 200
LLM_MAX_ATTEMPTS = 3


class LLMDispatchCallbackError(RuntimeError):
    """Safe terminal failure raised before a provider request is dispatched."""

    phase = "dispatch_callback"

    def __init__(self, *, error_type: str) -> None:
        self.error_type = error_type
        super().__init__(
            "LLM request failed before provider dispatch "
            f"(phase={self.phase}, error_type={error_type})"
        )


class LLMToolArgumentsError(RuntimeError):
    """Safe terminal failure for malformed provider tool arguments."""

    phase = "response_parse"

    def __init__(
        self,
        *,
        code: str,
        error_type: str,
        tool_call_index: int,
    ) -> None:
        self.code = code
        self.error_type = error_type
        self.tool_call_index = tool_call_index
        super().__init__(
            "LLM response contained invalid tool arguments "
            f"(phase={self.phase}, code={code}, error_type={error_type}, "
            f"tool_call_index={tool_call_index})"
        )


_STREAM_DONE = object()
_STREAM_QUEUE_MAXSIZE = 256
_CANCELLATION_POLL_SECONDS = 0.05


def _safe_exception_type(error: BaseException) -> str:
    """Return a bounded type fact without rendering exception-controlled text."""
    name = type(error).__name__
    if (
        not name
        or len(name) > 64
        or not name.isascii()
        or not name.replace("_", "").isalnum()
    ):
        return "Exception"
    return name


def _reject_non_finite_json(_value: str) -> None:
    raise ValueError("non-finite JSON number")


def _parse_tool_arguments(
    raw_arguments: object,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Parse one provider payload without retaining exception-controlled text."""
    if not isinstance(raw_arguments, str):
        return None, "invalid_tool_arguments_type", "TypeError"
    try:
        arguments = json.loads(
            raw_arguments,
            parse_constant=_reject_non_finite_json,
        )
    except json.JSONDecodeError:
        return None, "invalid_tool_arguments_json", "JSONDecodeError"
    except (RecursionError, TypeError, ValueError) as error:
        return None, "invalid_tool_arguments_json", _safe_exception_type(error)
    if not isinstance(arguments, dict):
        return None, "invalid_tool_arguments_shape", "TypeError"
    return arguments, None, None


def _stream_options_unsupported(error: BaseException) -> bool:
    """Recognize an explicit provider rejection of the optional usage extension."""
    status = getattr(error, "status_code", None)
    if status not in {400, 422}:
        return False
    text = str(error).lower()
    mentions_option = "stream_options" in text or "include_usage" in text
    rejection = any(
        marker in text
        for marker in (
            "unsupported",
            "unknown",
            "unrecognized",
            "extra field",
            "not permitted",
            "invalid",
        )
    )
    return mentions_option and rejection


def _close_stream(stream) -> None:
    """Best-effort close for an SDK stream."""
    close = getattr(stream, "close", None)
    if not callable(close):
        return
    try:
        close()
    except Exception:
        # Closing an abandoned response is cleanup only.  In particular, a
        # provider transport must not turn cancellation into another failure.
        pass


def _close_stream_detached(stream) -> None:
    """Release a provider stream without holding up the cancelling turn."""
    threading.Thread(
        target=_close_stream,
        args=(stream,),
        name="rcoder-llm-close",
        daemon=True,
    ).start()


def _cancellable_stream_open(
    call: Callable[[], Any], cancellation_event: CancellationSignal | None
) -> Any:
    """Open a stream while allowing its foreground consumer to be dropped.

    OpenAI-compatible clients perform connection setup synchronously.  Once a
    request is in that call there is no portable way to abort every supported
    transport.  Keep the provider call in a daemon thread and transfer stream
    ownership only while the foreground turn is still interested in it.  A
    late stream is closed by that worker and otherwise discarded.
    """
    if cancellation_event is None:
        return call()

    ready = threading.Condition()
    state: dict[str, Any] = {
        "abandoned": False,
        "done": False,
        "succeeded": False,
        "value": None,
    }

    def open_stream() -> None:
        try:
            value = call()
            succeeded = True
        except BaseException as exc:
            value = exc
            succeeded = False

        with ready:
            if state["abandoned"]:
                abandoned_stream = value if succeeded else None
            else:
                state.update(done=True, succeeded=succeeded, value=value)
                abandoned_stream = None
                ready.notify()

        # This is already the detached provider worker, so a slow close cannot
        # delay the cancelled foreground turn.
        if abandoned_stream is not None:
            _close_stream(abandoned_stream)

    threading.Thread(
        target=open_stream,
        name="rcoder-llm-open",
        daemon=True,
    ).start()

    abandoned_stream = None
    with ready:
        while True:
            # Cancellation wins over a response that becomes ready at the same
            # boundary.  That is the drop-consumer behavior expected by Ctrl+C.
            if cancellation_event.is_set():
                state["abandoned"] = True
                if state["done"] and state["succeeded"]:
                    abandoned_stream = state["value"]
                break
            if state["done"]:
                if state["succeeded"]:
                    return state["value"]
                raise state["value"]
            ready.wait(timeout=_CANCELLATION_POLL_SECONDS)

    if abandoned_stream is not None:
        _close_stream_detached(abandoned_stream)
    raise LLMRequestCancelled("LLM request cancelled during dispatch")


def _cancellable_stream_chunks(stream, cancellation_event):
    """Yield stream chunks; abort promptly on cancel even between chunks.

    The SDK stream blocks on socket reads, so a cancel that lands while the
    model is silent (long thinking, slow first chunk) would otherwise wait
    for the next chunk. A producer thread feeds a bounded queue instead; the
    consumer polls with a short timeout, signals the producer to stop, and
    raises as soon as cancellation is observed. Stream cleanup is detached on
    cancellation so a slow provider close cannot hold up the turn. The
    bounded queue back-pressures the producer so a slow consumer cannot
    accumulate unbounded chunks, and the stop event lets the producer exit
    even if the underlying iterator never responds to close().
    """
    if cancellation_event is None:
        yield from stream
        return
    items: queue.Queue = queue.Queue(maxsize=_STREAM_QUEUE_MAXSIZE)
    stop = threading.Event()

    def offer(item) -> bool:
        while not stop.is_set():
            try:
                items.put(item, timeout=_CANCELLATION_POLL_SECONDS)
                return True
            except queue.Full:
                continue
        return False

    def produce() -> None:
        try:
            for chunk in stream:
                if stop.is_set() or not offer(chunk):
                    return
            offer(_STREAM_DONE)
        except Exception as exc:  # surfaced to the consumer thread
            offer(exc)

    threading.Thread(target=produce, name="rcoder-llm-stream", daemon=True).start()
    try:
        while True:
            # Check before every item, not only on an empty queue: a producer
            # that already finished may have left a full queue behind.
            if cancellation_event.is_set():
                raise LLMRequestCancelled("LLM stream cancelled")
            try:
                item = items.get(timeout=_CANCELLATION_POLL_SECONDS)
            except queue.Empty:
                continue
            if cancellation_event.is_set():
                raise LLMRequestCancelled("LLM stream cancelled")
            if item is _STREAM_DONE:
                return
            if isinstance(item, Exception):
                raise item
            yield item
    finally:
        stop.set()
        if cancellation_event.is_set():
            _close_stream_detached(stream)
        else:
            _close_stream(stream)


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


def _extract_stream_event(chunk: Any) -> list[dict[str, Any]]:
    """Extract readable, ordered stream events from a chunk."""
    events: list[dict[str, Any]] = []
    choices = getattr(chunk, "choices", None) or []
    delta = choices[0].delta if choices else None
    if delta is not None:
        content = getattr(delta, "content", None)
        if content:
            events.append({"type": "content", "text": str(content)})
        reasoning = getattr(delta, "reasoning_content", None)
        if reasoning:
            events.append({"type": "reasoning", "text": str(reasoning)})
        tool_calls = getattr(delta, "tool_calls", None) or []
        for tool_call in tool_calls:
            function = getattr(tool_call, "function", None)
            name = getattr(function, "name", None) if function is not None else None
            arguments = (
                getattr(function, "arguments", None) if function is not None else None
            )
            if name:
                events.append(
                    {
                        "type": "tool_name",
                        "text": str(name),
                        "index": getattr(tool_call, "index", None),
                    }
                )
            if arguments:
                events.append(
                    {
                        "type": "tool_arguments",
                        "text": str(arguments),
                        "index": getattr(tool_call, "index", None),
                    }
                )
    usage = getattr(chunk, "usage", None)
    if usage is not None:
        events.append(
            {
                "type": "usage",
                "prompt_tokens": getattr(usage, "prompt_tokens", None),
                "completion_tokens": getattr(usage, "completion_tokens", None),
            }
        )
    return events


def _persist_debug_trace(
    payload: dict[str, Any], *, session_id: str | None, trace_id: str | None
) -> Path:
    diagnostics_dir = get_diagnostics_dir()
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    session_slug = session_id or "no_session"
    trace_slug = trace_id or "no_trace"
    path = diagnostics_dir / f"llm_trace_{timestamp}_{session_slug}_{trace_slug}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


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
    ):
        self.model = model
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
        prompt_tok = completion_tok = 0
        cached_input_tok: int | None = None
        received_first_chunk = False
        finish_reason = None
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tc_map: dict[int, dict] = {}  # index -> {id, name, arguments_str}
        operation_id = trace_id or f"model-{uuid.uuid4().hex}"
        operation_started_monotonic = time.monotonic()
        event_metadata = dict(metadata or {})
        event_metadata.setdefault("session_id", session_id)
        active_phase: str | None = None
        active_phase_started = operation_started_monotonic
        active_phase_attempt: int | None = None
        phase_lifecycle_lock = threading.RLock()
        operation_terminal = False

        def report_phase(
            phase: str,
            *,
            status: str = "running",
            detail: str | None = None,
            attempt: int | None = None,
            max_attempts: int | None = None,
            error_type: str | None = None,
        ) -> None:
            nonlocal active_phase, active_phase_attempt, active_phase_started
            phase_now = time.monotonic()
            monitor = self.performance_monitor
            if monitor is not None and active_phase is not None:
                phase_status = (
                    "error"
                    if status == "failed"
                    else "cancelled"
                    if status == "cancelled"
                    else "ok"
                )
                monitor.record(
                    "llm",
                    active_phase,
                    (phase_now - active_phase_started) * 1000,
                    status=phase_status,
                    attributes={
                        "model": self.model,
                        "attempt": active_phase_attempt,
                        "session_id": event_metadata.get("session_id"),
                        "turn_id": event_metadata.get("turn_id"),
                        "trace_id": trace_id,
                        "error_type": error_type,
                    },
                )
            if status == "running":
                active_phase = phase
                active_phase_attempt = attempt
                active_phase_started = phase_now
            else:
                active_phase = None
                active_phase_attempt = None
                if monitor is not None:
                    monitor.record(
                        "llm",
                        "request_total",
                        (phase_now - operation_started_monotonic) * 1000,
                        status=(
                            "error"
                            if status == "failed"
                            else "cancelled"
                            if status == "cancelled"
                            else "ok"
                        ),
                        attributes={
                            "model": self.model,
                            "session_id": event_metadata.get("session_id"),
                            "turn_id": event_metadata.get("turn_id"),
                            "trace_id": trace_id,
                            "error_type": error_type,
                        },
                    )
            self._emit_operation_phase(
                operation_id=operation_id,
                phase=phase,
                status=status,
                detail=detail,
                started_at=(time.time() if status == "running" else None),
                elapsed_ms=(
                    int((time.monotonic() - operation_started_monotonic) * 1000)
                    if status != "running"
                    else None
                ),
                attempt=attempt,
                max_attempts=max_attempts,
                cancelable=cancellation_event is not None,
                error_type=error_type,
                metadata=event_metadata,
            )

        def finish_operation(
            phase: str,
            *,
            status: str,
            detail: str | None = None,
            error_type: str | None = None,
        ) -> None:
            nonlocal operation_terminal
            with phase_lifecycle_lock:
                if operation_terminal:
                    return
                operation_terminal = True
                report_phase(
                    phase,
                    status=status,
                    detail=detail,
                    error_type=error_type,
                )

        def retry_observer(
            attempt: int,
            maximum: int,
            wait: float,
            error: BaseException,
        ) -> None:
            with phase_lifecycle_lock:
                if operation_terminal:
                    return
                report_phase(
                    "retry_backoff",
                    detail=f"{type(error).__name__}; waiting {wait:.0f}s",
                    attempt=attempt,
                    max_attempts=maximum,
                )

        report_phase("request_build")
        self.last_dispatched_request = None
        image_request_id = self._image_request_id = object()
        self.last_image_attempts = []
        self.image_projection_sources = {}
        self.last_debug_trace_path = None
        raw_messages = [dict(msg) for msg in messages]
        recovery_key = (
            session_id,
            event_metadata.get("agent_id"),
            event_metadata.get("image_turn_id")
            or event_metadata.get("turn_id")
            or operation_id,
        )
        if recovery_key != self._image_recovery_key and (
            event_metadata.get("turn_id")
            or event_metadata.get("image_turn_id")
            or image_parts(messages)
        ):
            self._image_recovery_key = recovery_key
            self._image_recovery = ImageRecovery()

        def project_for_model(source):
            projected = project_images(
                source,
                supports_images=self.supports_images,
                load_image=(lambda image: self.image_store.data_url(session_id, image))
                if self.image_store is not None and session_id
                else None,
                retention=event_metadata.get("image_retention", "history"),
                turn_id=event_metadata.get(
                    "image_turn_id", event_metadata.get("turn_id")
                ),
            )
            for original, message in zip(source, projected):
                if image_parts([original]):
                    self.image_projection_sources[content_hash(message)] = (
                        self.image_projection_sources.get(
                            content_hash(original), original
                        )
                    )
            return projected

        messages = project_for_model(messages)
        messages = sanitize_messages_for_llm(
            messages,
            preserve_reasoning_content=self.preserve_reasoning_content,
            backfill_reasoning_content_for_tool_calls=self.backfill_reasoning_content_for_tool_calls,
            reasoning_replay_mode=self.reasoning_replay_mode,
            reasoning_replay_placeholder=self.reasoning_replay_placeholder
            or DEFAULT_REASONING_REPLAY_PLACEHOLDER,
            thinking_enabled=bool(self.thinking_enabled),
        )

        # Diagnostic: detect placeholder backfills that may mask missing
        # reasoning_content (e.g. when the provider/proxy didn't return any).
        if self.thinking_enabled and self.preserve_reasoning_content:
            placeholder = self.reasoning_replay_placeholder
            backfilled_indices: list[int] = []
            for idx, msg in enumerate(messages):
                if msg.get("role") != "assistant":
                    continue
                if not msg.get("tool_calls"):
                    continue
                rc = msg.get("reasoning_content")
                if isinstance(rc, str) and rc == placeholder:
                    backfilled_indices.append(idx)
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

        try:
            if hook_registry is not None:
                guard_decisions = hook_registry.run_guards(
                    HookPoint.BEFORE_LLM_REQUEST, before_context
                )
                denied = next((d for d in guard_decisions if not d.allowed), None)
                if denied is not None:
                    raise RuntimeError(
                        denied.reason or "LLM request blocked by guard hook"
                    )
                before_context = hook_registry.run_transforms(
                    HookPoint.BEFORE_LLM_REQUEST, before_context
                )
                hook_registry.run_observers(
                    HookPoint.BEFORE_LLM_REQUEST, before_context
                )

            # Narrow back from HookContext — run_transforms preserves the same
            # type, but the type system doesn't track that invariant.
            before_context = cast(BeforeLLMRequestContext, before_context)
        except LLMRequestDeferred:
            finish_operation("completed", status="completed", detail="Deferred for context compaction")
            raise
        except LLMRequestCancelled:
            finish_operation("cancelled", status="cancelled")
            raise
        except Exception as error:
            finish_operation(
                "failed",
                status="failed",
                detail=str(error)[:160] or type(error).__name__,
                error_type=type(error).__name__,
            )
            raise

        debug_stream_events: list[dict[str, Any]] = []
        debug_stream_options_enabled = False

        try:
            if cancellation_event is not None and cancellation_event.is_set():
                raise LLMRequestCancelled("LLM request cancelled before dispatch")
            has_dispatch_effects = before_context._has_dispatch_callbacks()
            if has_dispatch_effects:
                try:
                    report_phase("dispatch_callback")
                except Exception:
                    # Phase reporting is secondary observation. It must not
                    # decide whether a final callback or provider call runs.
                    pass
            dispatch_failures = before_context._commit_dispatch_callbacks()
            if dispatch_failures:
                primary_error_type = _safe_exception_type(dispatch_failures[0])
                for error in dispatch_failures:
                    error_type = _safe_exception_type(error)
                    diagnostic = HookDiagnostic(
                        hook_name="deferred_dispatch",
                        hook_point=HookPoint.BEFORE_LLM_REQUEST,
                        hook_kind=HookKind.OBSERVER,
                        message=(
                            "Deferred dispatch callback failed "
                            "(phase=dispatch_callback, "
                            f"error_type={error_type})"
                        ),
                        severity="error",
                    )
                    try:
                        if hook_registry is not None:
                            hook_registry.report_diagnostic(diagnostic)
                        else:
                            self._emit_debug(
                                f"[hooks] {diagnostic.message}",
                                phase="dispatch_callback",
                                error_type=error_type,
                            )
                    except Exception:
                        # Do not let a broken diagnostic sink replace the
                        # callback failure or revive provider dispatch.
                        pass
                try:
                    finish_operation(
                        "dispatch_callback",
                        status="failed",
                        detail=(
                            "Deferred dispatch callback failed "
                            f"(error_type={primary_error_type})"
                        ),
                        error_type=primary_error_type,
                    )
                except Exception:
                    # Runtime telemetry is also secondary to the real failure.
                    pass
                raise LLMDispatchCallbackError(error_type=primary_error_type) from None
            if before_context._consume_dispatch_payload_changed():
                refresh_budget = getattr(
                    hook_registry,
                    "refresh_final_request_budget",
                    None,
                )
                if callable(refresh_budget):
                    refresh_budget(before_context)
            params = dict(before_context.request_params)
            # Freeze messages only after dispatch callbacks have atomically
            # claimed or removed their final-payload contribution.
            params["messages"] = normalize_provider_message_roles(
                project_for_model(before_context.messages)
            )
            original_image_messages = params["messages"]
            params["messages"] = self._project_image_recovery(original_image_messages)
            provider_attempts = 1 if has_dispatch_effects else LLM_MAX_ATTEMPTS
            retry_cancellation = None if has_dispatch_effects else cancellation_event
            # stream_options is an OpenAI extension
            try:
                params["stream_options"] = {"include_usage": True}
                self.last_dispatched_request = canonicalize_request_params(params)
                report_phase("connect", attempt=1, max_attempts=provider_attempts)
                stream = _cancellable_stream_open(
                    lambda: self._call_with_image_recovery(
                        params,
                        retry_observer,
                        original_messages=original_image_messages,
                        cancellation_event=retry_cancellation,
                        max_attempts=provider_attempts,
                        request_id=image_request_id,
                        recovery_cancellation=cancellation_event,
                    ),
                    cancellation_event,
                )
                debug_stream_options_enabled = True
            except LLMRequestCancelled:
                raise
            except Exception as error:
                if not _stream_options_unsupported(error):
                    raise
                if cancellation_event is not None and cancellation_event.is_set():
                    raise LLMRequestCancelled(
                        "LLM request cancelled before fallback dispatch"
                    )
                params.pop("stream_options", None)
                self.last_dispatched_request = canonicalize_request_params(params)
                report_phase(
                    "connect",
                    detail="retrying without stream usage extension",
                    attempt=1,
                    max_attempts=provider_attempts,
                )
                stream = _cancellable_stream_open(
                    lambda: self._call_with_image_recovery(
                        params,
                        retry_observer,
                        original_messages=original_image_messages,
                        cancellation_event=retry_cancellation,
                        max_attempts=provider_attempts,
                        request_id=image_request_id,
                        recovery_cancellation=cancellation_event,
                    ),
                    cancellation_event,
                )
            report_phase("await_first_chunk")

            # Accumulate response
            tokens: list[str] = []  # Collect streamed tokens
            for chunk in _cancellable_stream_chunks(stream, cancellation_event):
                if cancellation_event is not None and cancellation_event.is_set():
                    raise LLMRequestCancelled("LLM stream cancelled")
                if not received_first_chunk:
                    received_first_chunk = True
                    report_phase("streaming")
                if (
                    self.debug_trace
                    and len(debug_stream_events) < MAX_DEBUG_STREAM_EVENTS
                ):
                    debug_stream_events.extend(_extract_stream_event(chunk))
                    if len(debug_stream_events) > MAX_DEBUG_STREAM_EVENTS:
                        debug_stream_events = debug_stream_events[
                            :MAX_DEBUG_STREAM_EVENTS
                        ]

                # Usage info comes in the final chunk
                if chunk.usage:
                    prompt_tok = chunk.usage.prompt_tokens
                    completion_tok = chunk.usage.completion_tokens
                    details = getattr(chunk.usage, "prompt_tokens_details", None)
                    if isinstance(details, dict):
                        cached_value = details.get("cached_tokens")
                    else:
                        cached_value = getattr(details, "cached_tokens", None)
                    if cached_value is None:
                        cached_value = getattr(
                            chunk.usage, "cache_read_input_tokens", None
                        )
                    if cached_value is None:
                        cached_value = getattr(chunk.usage, "cached_tokens", None)
                    if cached_value is None:
                        cached_value = getattr(chunk.usage, "prompt_cache_hit_tokens", None)
                    if cached_value is not None:
                        cached_input_tok = max(0, int(cached_value))

                if not chunk.choices:
                    continue
                finish_reason = getattr(chunk.choices[0], "finish_reason", None) or finish_reason
                delta = chunk.choices[0].delta

                # Accumulate text
                if delta.content:
                    content_parts.append(delta.content)
                    tokens.append(delta.content)
                    if on_token is not None:
                        on_token(delta.content)

                if self.preserve_reasoning_content and getattr(
                    delta, "reasoning_content", None
                ):
                    reasoning_parts.append(delta.reasoning_content)
                    if on_reasoning_token is not None:
                        on_reasoning_token(delta.reasoning_content)

                # Accumulate tool calls across chunks
                if delta.tool_calls:
                    for tc_delta in delta.tool_calls:
                        idx = tc_delta.index
                        if idx not in tc_map:
                            tc_map[idx] = {"id": "", "name": "", "args": ""}
                        if tc_delta.id:
                            tc_map[idx]["id"] = tc_delta.id
                        if tc_delta.function:
                            if tc_delta.function.name:
                                tc_map[idx]["name"] = tc_delta.function.name
                            if tc_delta.function.arguments:
                                tc_map[idx]["args"] += tc_delta.function.arguments

            if cancellation_event is not None and cancellation_event.is_set():
                raise LLMRequestCancelled("LLM stream cancelled")

            finish_reason = getattr(stream, "finish_reason", None) or finish_reason
            if finish_reason in INCOMPLETE_FINISH_REASONS:
                # Even well-formed argument fragments may belong to a truncated batch.
                # Keep partial text and usage, but never parse or replay its tool items.
                raise IncompleteModelResponse(LLMResponse(
                    content="".join(content_parts),
                    reasoning_content="".join(reasoning_parts) or None,
                    finish_reason=finish_reason,
                    prompt_tokens=prompt_tok,
                    completion_tokens=completion_tok,
                    cached_input_tokens=cached_input_tok,
                ))

            # Parse accumulated tool calls
            parsed: list[ToolCall] = []
            for tool_call_index, idx in enumerate(sorted(tc_map)):
                raw = tc_map[idx]
                tool_call_id = raw.get("id") or f"tool_call_{idx}"
                args, argument_error_code, argument_error_type = _parse_tool_arguments(
                    raw.get("args")
                )
                if args is None or argument_error_code is not None:
                    raise LLMToolArgumentsError(
                        code=argument_error_code or "invalid_tool_arguments",
                        error_type=argument_error_type or "Exception",
                        tool_call_index=tool_call_index,
                    ) from None
                parsed.append(
                    ToolCall(
                        id=tool_call_id,
                        name=raw["name"],
                        arguments=args,
                    )
                )

            response = LLMResponse(
                content="".join(content_parts),
                reasoning_content=(
                    "".join(reasoning_parts)
                    if self.preserve_reasoning_content
                    else None
                ),
                tool_calls=parsed,
                prompt_tokens=prompt_tok,
                completion_tokens=completion_tok,
                cached_input_tokens=cached_input_tok,
                provider_data=getattr(stream, "provider_data", None),
                finish_reason=finish_reason,
                tokens=tokens,
            )

            # Diagnostic: thinking is enabled but the stream delivered zero
            # reasoning_content.  This usually means the provider / proxy does
            # not surface reasoning in deltas (or uses a different field name).
            if (
                self.thinking_enabled
                and self.preserve_reasoning_content
                and not reasoning_parts
            ):
                self._emit_debug(
                    "[reasoning] thinking enabled but no reasoning_content "
                    "received in stream",
                    model=self.model,
                    has_tool_calls=bool(parsed),
                    content_chars=len(response.content or ""),
                )

            if self.debug_trace:
                reasoning_received = bool(response.reasoning_content)
                reasoning_stream_chunks = sum(
                    1 for ev in debug_stream_events if ev.get("type") == "reasoning"
                )
                trace_payload = {
                    "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "session_id": session_id,
                    "trace_id": trace_id,
                    "model": self.model,
                    "base_url": self.base_url,
                    "request": {
                        "request_mode": self.request_mode,
                        "temperature": params.get("temperature"),
                        "max_tokens": params.get("max_tokens"),
                        "stream": params.get("stream"),
                        "stream_options": params.get("stream_options"),
                        "stream_options_enabled": debug_stream_options_enabled,
                        "tool_count": len(params.get("tools") or []),
                        "reasoning_effort": params.get("reasoning_effort"),
                        "reasoning_replay_mode": self.reasoning_replay_mode or "none",
                        "thinking_enabled": self.thinking_enabled,
                        "thinking_type": (
                            (
                                (params.get("extra_body") or {}).get("thinking") or {}
                            ).get("type")
                        ),
                        "preserve_reasoning_content": self.preserve_reasoning_content,
                    },
                    # Credential-free, hook-transformed request exactly as it
                    # was handed to the provider adapter. This is
                    # intentionally debug-only and never embedded in the
                    # append-only session ledger.
                    "dispatched_request": self.last_dispatched_request,
                    "messages": {
                        "raw_count": len(raw_messages),
                        "sanitized_count": len(messages),
                        "raw_tail": snapshot_messages(raw_messages),
                        "sanitized_tail": snapshot_messages(messages),
                    },
                    "stream": {
                        "event_count": len(debug_stream_events),
                        "reasoning_chunks": reasoning_stream_chunks,
                        "events": debug_stream_events,
                    },
                    "response": {
                        "content": response.content or "",
                        "reasoning_content": response.reasoning_content or "",
                        "reasoning_received": reasoning_received,
                        "reasoning_chars": len(response.reasoning_content or ""),
                        "tool_calls": [
                            {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                            for tc in response.tool_calls
                        ],
                        "usage": {
                            "prompt_tokens": response.prompt_tokens,
                            "completion_tokens": response.completion_tokens,
                            "cached_input_tokens": response.cached_input_tokens,
                        },
                    },
                    "metadata": dict(before_context.metadata),
                }
                trace_path = _persist_debug_trace(
                    trace_payload, session_id=session_id, trace_id=trace_id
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

            # Narrow back from HookContext (same reasoning as above).
            after_context = cast(AfterLLMResponseContext, after_context)
            finish_operation("completed", status="completed")
            return after_context.response or response
        except IncompleteModelResponse as error:
            finish_operation("incomplete", status="failed", detail=str(error), error_type=type(error).__name__)
            raise
        except LLMRequestCancelled:
            finish_operation("cancelled", status="cancelled")
            raise
        except Exception as e:
            failure_phase = "failed"
            failure_error_type = type(e).__name__
            if isinstance(e, LLMToolArgumentsError):
                failure_phase = e.phase
                failure_error_type = e.error_type
            try:
                finish_operation(
                    failure_phase,
                    status="failed",
                    detail=str(e)[:160] or type(e).__name__,
                    error_type=failure_error_type,
                )
            except Exception:
                # Telemetry is secondary and must not replace the provider
                # protocol failure that terminated this request.
                pass
            diagnostic_path: Path | None = None
            try:
                diagnostic_path = persist_llm_error_diagnostic(
                    model=self.model,
                    base_url=self.base_url,
                    session_id=session_id,
                    request_params=params,
                    raw_messages=raw_messages,
                    sanitized_messages=messages,
                    error=e,
                    metadata=dict(before_context.metadata),
                )
            except Exception as diagnostic_error:
                try:
                    self._emit_debug(
                        "[llm] error diagnostic persistence failed",
                        phase="error_diagnostic",
                        error_type=_safe_exception_type(diagnostic_error),
                    )
                except Exception:
                    pass
            if diagnostic_path is not None:
                setattr(e, "llm_diagnostic_path", str(diagnostic_path))
                if session_id:
                    before_context.metadata["llm_error_diagnostic_path"] = str(
                        diagnostic_path
                    )
            if not isinstance(e, ContextWindowExceeded) and is_context_window_error(e):
                raise ContextWindowExceeded("Provider rejected the request: context window exceeded.") from e
            raise

        finally:
            if usage_sink is not None and received_first_chunk:
                estimated = not prompt_tok
                output = "".join(content_parts + reasoning_parts) + json.dumps(tc_map)
                usage_sink(
                    {
                        "input_tokens": prompt_tok
                        or max(1, len(json.dumps(messages, ensure_ascii=False)) // 4),
                        "cached_input_tokens": cached_input_tok,
                        "output_tokens": completion_tok
                        if not estimated
                        else len(output) // 4,
                        "estimated": estimated,
                    }
                )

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
