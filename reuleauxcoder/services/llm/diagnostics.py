"""LLM diagnostic dump helpers."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Protocol

from reuleauxcoder.infrastructure.fs.paths import get_diagnostics_dir
from reuleauxcoder.domain.images import content_text
from reuleauxcoder.domain.llm.models import LLMResponse


MAX_SNAPSHOT_MESSAGES = 10
MAX_CONTENT_CHARS = 500
MAX_TOOL_RESULT_CHARS = 500
MAX_ERROR_BODY_CHARS = 4000


def resolve_diagnostics_dir(directory: Path | str | None) -> Path:
    if directory is None:
        return get_diagnostics_dir()
    path = Path(directory)
    path.mkdir(parents=True, exist_ok=True)
    return path


def snapshot_messages(
    messages: list[dict], limit: int = MAX_SNAPSHOT_MESSAGES
) -> list[dict[str, Any]]:
    """Build a compact tail snapshot of messages for diagnostics."""
    tail = messages[-limit:] if len(messages) > limit else list(messages)
    snapshot: list[dict[str, Any]] = []
    start_index = max(0, len(messages) - len(tail))
    for offset, msg in enumerate(tail):
        item: dict[str, Any] = {
            "index": start_index + offset,
            "role": msg.get("role", "?"),
        }
        content = msg.get("content")
        if content is not None:
            text = content_text(content)
            item["content"] = text[:MAX_CONTENT_CHARS] + (
                "..." if len(text) > MAX_CONTENT_CHARS else ""
            )
        reasoning_content = msg.get("reasoning_content")
        if reasoning_content is not None:
            reasoning_text = str(reasoning_content)
            item["reasoning_content"] = reasoning_text[:MAX_CONTENT_CHARS] + (
                "..." if len(reasoning_text) > MAX_CONTENT_CHARS else ""
            )
        if msg.get("tool_call_id"):
            item["tool_call_id"] = msg.get("tool_call_id")
        if msg.get("tool_calls"):
            item["tool_calls"] = msg.get("tool_calls")
        snapshot.append(item)
    return snapshot


class _TraceSettings(Protocol):
    model: str
    base_url: str | None
    request_mode: str
    reasoning_replay_mode: str | None
    thinking_enabled: bool | None
    preserve_reasoning_content: bool
    last_dispatched_request: dict[str, Any] | None


def build_debug_trace(
    *,
    settings: _TraceSettings,
    session_id: str | None,
    trace_id: str | None,
    params: dict[str, Any],
    stream_options_enabled: bool,
    raw_messages: list[dict],
    messages: list[dict],
    events: list[dict[str, Any]],
    response: LLMResponse,
    metadata: dict[str, Any],
) -> dict[str, Any]:
    """Snapshot the dispatched request and streamed response before response hooks."""
    reasoning_received = bool(response.reasoning_content)
    reasoning_stream_chunks = sum(
        1 for ev in events if ev.get("type") == "reasoning"
    )
    return {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "session_id": session_id,
        "trace_id": trace_id,
        "model": settings.model,
        "base_url": settings.base_url,
        "request": {
            "request_mode": settings.request_mode,
            "temperature": params.get("temperature"),
            "max_tokens": params.get("max_tokens"),
            "stream": params.get("stream"),
            "stream_options": params.get("stream_options"),
            "stream_options_enabled": stream_options_enabled,
            "tool_count": len(params.get("tools") or []),
            "reasoning_effort": params.get("reasoning_effort"),
            "reasoning_replay_mode": settings.reasoning_replay_mode or "none",
            "thinking_enabled": settings.thinking_enabled,
            "thinking_type": ((params.get("extra_body") or {}).get("thinking") or {}).get("type"),
            "preserve_reasoning_content": settings.preserve_reasoning_content,
        },
        # Credential-free, hook-transformed request exactly as it
        # was handed to the provider adapter. This is
        # intentionally debug-only and never embedded in the
        # append-only session ledger.
        "dispatched_request": settings.last_dispatched_request,
        "messages": {
            "raw_count": len(raw_messages),
            "sanitized_count": len(messages),
            "raw_tail": snapshot_messages(raw_messages),
            "sanitized_tail": snapshot_messages(messages),
        },
        "stream": {
            "event_count": len(events),
            "reasoning_chunks": reasoning_stream_chunks,
            "events": events,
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
        "metadata": dict(metadata),
    }


def persist_llm_error_diagnostic(
    *,
    model: str,
    base_url: str | None,
    session_id: str | None,
    request_params: dict[str, Any],
    raw_messages: list[dict],
    sanitized_messages: list[dict],
    error: Exception,
    metadata: dict[str, Any] | None = None,
    diagnostics_dir: Path | str | None = None,
) -> Path:
    """Persist an LLM error diagnostic JSON dump and return the path."""
    diagnostics_dir = resolve_diagnostics_dir(diagnostics_dir)
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    session_slug = session_id or "no_session"
    file_path = diagnostics_dir / f"llm_error_{timestamp}_{session_slug}.json"

    body = getattr(error, "body", None)
    error_payload = {
        "type": type(error).__name__,
        "message": str(error),
    }
    if body is not None:
        body_text = (
            body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
        )
        error_payload["body"] = body_text[:MAX_ERROR_BODY_CHARS]

    tool_schemas = request_params.get("tools") or []
    tool_names: list[str] = []
    for tool in tool_schemas:
        function_def = tool.get("function") if isinstance(tool, dict) else None
        if isinstance(function_def, dict):
            name = function_def.get("name")
            if isinstance(name, str) and name:
                tool_names.append(name)

    payload = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "session_id": session_id,
        "model": model,
        "base_url": base_url,
        "error": error_payload,
        "request": {
            "stream": request_params.get("stream"),
            "temperature": request_params.get("temperature"),
            "max_tokens": request_params.get("max_tokens"),
            "tool_count": len(tool_schemas),
            "tool_names": tool_names,
        },
        "messages": {
            "raw_count": len(raw_messages),
            "sanitized_count": len(sanitized_messages),
            "raw_tail": snapshot_messages(raw_messages),
            "sanitized_tail": snapshot_messages(sanitized_messages),
        },
        "metadata": dict(metadata or {}),
    }

    file_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return file_path
