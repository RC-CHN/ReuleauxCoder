"""Exa and Parallel search adapters and MCP response parsing."""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass, field
from typing import Any

import httpx

from reuleauxcoder.extensions.tools.builtin._web_extract import (
    _HONEST_USER_AGENT,
    _decode_response_body,
    _read_limited_body,
    _ResponseTooLarge,
    _safe_http_error,
)
from reuleauxcoder.infrastructure.web_client import WebClient

_MAX_SEARCH_RESPONSE_BYTES = 2 * 1024 * 1024
_SEARCH_TIMEOUT = 25.0
_EXA_MCP_URL = "https://mcp.exa.ai/mcp"
_PARALLEL_MCP_URL = "https://search.parallel.ai/mcp"


def _safe_provider_error(error: Exception) -> str:
    if isinstance(error, _ResponseTooLarge):
        return "response exceeded the 2 MiB limit"
    if isinstance(error, httpx.HTTPError):
        return _safe_http_error(error, timeout=_SEARCH_TIMEOUT)
    if isinstance(error, json.JSONDecodeError):
        return "provider returned invalid JSON"
    if isinstance(error, ValueError):
        return "provider returned an invalid response"
    if isinstance(error, (TimeoutError, asyncio.TimeoutError)):
        return f"timed out after {_SEARCH_TIMEOUT:g}s"
    return f"provider request failed ({type(error).__name__})"


def _sse_data_items(body: str) -> list[str]:
    items: list[str] = []
    data_lines: list[str] = []

    def flush() -> None:
        if data_lines:
            items.append("\n".join(data_lines))
            data_lines.clear()

    for line in body.splitlines():
        if not line:
            flush()
            continue
        if line.startswith(":"):
            continue
        if line == "data":
            data_lines.append("")
        elif line.startswith("data:"):
            value = line[len("data:") :]
            data_lines.append(value[1:] if value.startswith(" ") else value)
    flush()
    return items


def _mcp_result_text(body: str) -> str:
    """Extract the matching text result from a JSON or SSE MCP response."""
    trimmed = body.strip()
    if trimmed.startswith("{"):
        candidates = [trimmed]
    else:
        candidates = _sse_data_items(body)

    parsed_payload = False
    last_json_error: json.JSONDecodeError | None = None
    for candidate in candidates:
        if not candidate.strip() or candidate.strip() == "[DONE]":
            continue
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError as error:
            last_json_error = error
            continue
        if not isinstance(payload, dict):
            continue
        parsed_payload = True
        if payload.get("id") not in {None, 1}:
            continue
        if payload.get("error") is not None:
            raise ValueError("search provider returned a JSON-RPC error")
        result = payload.get("result")
        if not isinstance(result, dict):
            continue
        for item in result.get("content") or []:
            if (
                isinstance(item, dict)
                and item.get("type") == "text"
                and item.get("text")
            ):
                return str(item["text"])
    if not parsed_payload:
        if last_json_error is not None:
            raise last_json_error
        raise ValueError("search provider returned an unrecognized response")
    raise ValueError("search provider returned no text content")


@dataclass(frozen=True)
class _SearchHit:
    title: str
    url: str
    published: str | None = None
    excerpts: tuple[str, ...] = field(default=())


def _parse_exa_hits(text: str) -> list[_SearchHit]:
    hits: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in text.splitlines():
        if line.startswith("Title: "):
            current = {
                "title": line[len("Title: ") :].strip(),
                "url": "",
                "published": None,
                "excerpts": [],
            }
            hits.append(current)
        elif current is None:
            continue
        elif line.startswith("URL: "):
            current["url"] = line[len("URL: ") :].strip()
        elif line.startswith("Published: "):
            published = line[len("Published: ") :].strip()
            current["published"] = None if published in {"", "N/A"} else published
        elif line.startswith(("Author: ", "Highlights:")):
            continue
        elif line.strip():
            current["excerpts"].append(line.strip())
    return [
        _SearchHit(
            title=str(hit["title"]),
            url=str(hit["url"]),
            published=hit["published"],
            excerpts=tuple(hit["excerpts"][:3]),
        )
        for hit in hits
        if hit["url"]
    ]


def _parse_parallel_hits(text: str) -> list[_SearchHit]:
    data = json.loads(text)
    hits: list[_SearchHit] = []
    for item in data.get("results") or []:
        if not isinstance(item, dict) or not item.get("url"):
            continue
        hits.append(
            _SearchHit(
                title=str(item.get("title") or item["url"]),
                url=str(item["url"]),
                published=item.get("publish_date") or None,
                excerpts=tuple(
                    str(excerpt) for excerpt in (item.get("excerpts") or [])[:3]
                ),
            )
        )
    return hits


async def _search_exa(
    client: WebClient, query: str, num_results: int, *, url: str = _EXA_MCP_URL
) -> list[_SearchHit]:
    api_key = os.environ.get("EXA_API_KEY", "").strip()
    request = client.stream(
        "POST",
        url,
        params={"exaApiKey": api_key} if api_key else None,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "web_search_exa",
                "arguments": {
                    "query": query,
                    "numResults": num_results,
                    "type": "auto",
                    "livecrawl": "fallback",
                },
            },
        },
        headers={"Accept": "application/json, text/event-stream"},
        timeout=_SEARCH_TIMEOUT,
    )
    async with request as response:
        response.raise_for_status()
        body = await _read_limited_body(
            response,
            max_bytes=_MAX_SEARCH_RESPONSE_BYTES,
        )
        return _parse_exa_hits(_mcp_result_text(_decode_response_body(response, body)))


async def _search_parallel(
    client: WebClient, query: str, num_results: int, *, url: str = _PARALLEL_MCP_URL
) -> list[_SearchHit]:
    headers = {
        "Accept": "application/json, text/event-stream",
        "User-Agent": _HONEST_USER_AGENT,
    }
    api_key = os.environ.get("PARALLEL_API_KEY", "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = client.stream(
        "POST",
        url,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "web_search",
                "arguments": {
                    "objective": query,
                    "search_queries": [query],
                },
            },
        },
        headers=headers,
        timeout=_SEARCH_TIMEOUT,
    )
    async with request as response:
        response.raise_for_status()
        body = await _read_limited_body(
            response,
            max_bytes=_MAX_SEARCH_RESPONSE_BYTES,
        )
        return _parse_parallel_hits(
            _mcp_result_text(_decode_response_body(response, body))
        )[:num_results]


def _format_hits(hits: list[_SearchHit], provider: str, query: str) -> str:
    if not hits:
        return (
            f"No search results found for {query!r} (provider: {provider}). "
            "Try a different query."
        )
    lines = [f"Search results for {query!r} (provider: {provider}):", ""]
    for index, hit in enumerate(hits, 1):
        lines.append(f"{index}. {hit.title}")
        lines.append(f"   URL: {hit.url}")
        if hit.published:
            lines.append(f"   Published: {hit.published}")
        for excerpt in hit.excerpts:
            lines.append(f"   > {excerpt}")
        lines.append("")
    return "\n".join(lines).strip()
