"""Cancellable provider streams and normalized chat response assembly."""

import json
import queue
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from reuleauxcoder.domain.cancellation import CancellationSignal
from reuleauxcoder.domain.llm.errors import (
    INCOMPLETE_FINISH_REASONS,
    IncompleteModelResponse,
    LLMRequestCancelled,
)
from reuleauxcoder.domain.llm.models import LLMResponse, ToolCall


MAX_DEBUG_STREAM_EVENTS = 200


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


class _StreamSettings(Protocol):
    debug_trace: bool
    preserve_reasoning_content: bool


@dataclass
class ChatStreamState:
    """Per-request observations retained even when consumption fails or is cancelled."""

    received_first_chunk: bool = False
    debug_events: list[dict[str, Any]] = field(default_factory=list)
    content_parts: list[str] = field(default_factory=list)
    reasoning_parts: list[str] = field(default_factory=list)
    tool_calls: dict[int, dict] = field(default_factory=dict)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_input_tokens: int | None = None

    def record_usage(self, usage: Any) -> None:
        self.prompt_tokens = usage.prompt_tokens
        self.completion_tokens = usage.completion_tokens
        details = getattr(usage, "prompt_tokens_details", None)
        if isinstance(details, dict):
            cached = details.get("cached_tokens")
        else:
            cached = getattr(details, "cached_tokens", None)
        for name in ("cache_read_input_tokens", "cached_tokens", "prompt_cache_hit_tokens"):
            if cached is not None:
                break
            cached = getattr(usage, name, None)
        if cached is not None:
            self.cached_input_tokens = max(0, int(cached))

    def usage(self, messages: list[dict]) -> dict[str, Any]:
        estimated = not self.prompt_tokens
        output = "".join(self.content_parts + self.reasoning_parts) + json.dumps(self.tool_calls)
        return {
            "input_tokens": self.prompt_tokens
            or max(1, len(json.dumps(messages, ensure_ascii=False)) // 4),
            "cached_input_tokens": self.cached_input_tokens,
            "output_tokens": self.completion_tokens if not estimated else len(output) // 4,
            "estimated": estimated,
        }

    def add_tool_delta(self, delta: Any) -> None:
        call = self.tool_calls.setdefault(delta.index, {"id": "", "name": "", "args": ""})
        if delta.id:
            call["id"] = delta.id
        if delta.function:
            if delta.function.name:
                call["name"] = delta.function.name
            if delta.function.arguments:
                call["args"] += delta.function.arguments

    def parse_tool_calls(self) -> list[ToolCall]:
        parsed: list[ToolCall] = []
        for tool_call_index, idx in enumerate(sorted(self.tool_calls)):
            raw = self.tool_calls[idx]
            tool_call_id = raw.get("id") or f"tool_call_{idx}"
            args, code, error_type = _parse_tool_arguments(raw.get("args"))
            if args is None or code is not None:
                raise LLMToolArgumentsError(
                    code=code or "invalid_tool_arguments",
                    error_type=error_type or "Exception",
                    tool_call_index=tool_call_index,
                ) from None
            parsed.append(ToolCall(id=tool_call_id, name=raw["name"], arguments=args))
        return parsed


def consume_chat_stream(
    stream: Any,
    state: ChatStreamState,
    *,
    settings: _StreamSettings,
    cancellation_event: CancellationSignal | None,
    on_first_chunk: Callable[[], None],
    on_token: Callable[[str], None] | None,
    on_reasoning_token: Callable[[str], None] | None,
) -> LLMResponse:
    """Consume one stream, keeping raw observations separate from the hook response."""
    finish_reason = None
    for chunk in _cancellable_stream_chunks(stream, cancellation_event):
        if cancellation_event is not None and cancellation_event.is_set():
            raise LLMRequestCancelled("LLM stream cancelled")
        if not state.received_first_chunk:
            state.received_first_chunk = True
            on_first_chunk()
        if settings.debug_trace and len(state.debug_events) < MAX_DEBUG_STREAM_EVENTS:
            state.debug_events.extend(_extract_stream_event(chunk))
            del state.debug_events[MAX_DEBUG_STREAM_EVENTS:]

        if chunk.usage:
            state.record_usage(chunk.usage)
        if not chunk.choices:
            continue
        finish_reason = getattr(chunk.choices[0], "finish_reason", None) or finish_reason
        delta = chunk.choices[0].delta
        if delta.content:
            state.content_parts.append(delta.content)
            if on_token is not None:
                on_token(delta.content)
        if settings.preserve_reasoning_content and getattr(delta, "reasoning_content", None):
            state.reasoning_parts.append(delta.reasoning_content)
            if on_reasoning_token is not None:
                on_reasoning_token(delta.reasoning_content)
        if delta.tool_calls:
            for tool_delta in delta.tool_calls:
                state.add_tool_delta(tool_delta)

    if cancellation_event is not None and cancellation_event.is_set():
        raise LLMRequestCancelled("LLM stream cancelled")

    finish_reason = getattr(stream, "finish_reason", None) or finish_reason
    if finish_reason in INCOMPLETE_FINISH_REASONS:
        # Even valid argument fragments may belong to a truncated batch.
        # Never parse or replay its tool items.
        raise IncompleteModelResponse(
            LLMResponse(
                content="".join(state.content_parts),
                reasoning_content="".join(state.reasoning_parts) or None,
                finish_reason=finish_reason,
                prompt_tokens=state.prompt_tokens,
                completion_tokens=state.completion_tokens,
                cached_input_tokens=state.cached_input_tokens,
            )
        )

    parsed = state.parse_tool_calls()
    return LLMResponse(
        content="".join(state.content_parts),
        reasoning_content=(
            "".join(state.reasoning_parts) if settings.preserve_reasoning_content else None
        ),
        tool_calls=parsed,
        prompt_tokens=state.prompt_tokens,
        completion_tokens=state.completion_tokens,
        cached_input_tokens=state.cached_input_tokens,
        provider_data=getattr(stream, "provider_data", None),
        finish_reason=finish_reason,
        # Response hooks may mutate tokens before the client records usage.
        tokens=list(state.content_parts),
    )
