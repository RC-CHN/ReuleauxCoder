"""Read-only URL retrieval and web search with provider rotation and failover."""

from __future__ import annotations

import asyncio
import json
import math
import threading

# Explicit aliases preserve existing imports from this module after the split.
import os as os
import socket as socket
from collections.abc import Coroutine as Coroutine
from contextlib import suppress as suppress
from dataclasses import dataclass as dataclass, field as field
from html.parser import HTMLParser as HTMLParser
from ipaddress import (
    IPv4Address as IPv4Address,
    IPv6Address as IPv6Address,
    ip_address as ip_address,
)
from typing import Any as Any, TypeVar as TypeVar
from urllib.parse import (
    SplitResult as SplitResult,
    urljoin,
    urlsplit as urlsplit,
    urlunsplit as urlunsplit,
)

import httpx

from reuleauxcoder.domain.agent.tool_outcome import (
    ToolErrorKind,
    ToolOutcome,
    ToolOutcomeStatus,
)
from reuleauxcoder.domain.cancellation import CancellationSignal as CancellationSignal
from reuleauxcoder.domain.config.web import WebProxyConfigError
from reuleauxcoder.extensions.tools.backend import LocalToolBackend, ToolBackend
from reuleauxcoder.extensions.tools.base import InterruptMode, Tool
from reuleauxcoder.extensions.tools.builtin._web_extract import (
    _CANCELLATION_POLL_SECONDS as _CANCELLATION_POLL_SECONDS,
    _HONEST_USER_AGENT,
    _RESPONSE_CHUNK_BYTES as _RESPONSE_CHUNK_BYTES,
    _FetchedResponse,
    _InvalidWebUrl,
    _MarkdownExtractor as _MarkdownExtractor,
    _PrivateNetworkBlocked,
    _ResponseTooLarge,
    _T as _T,
    _TargetResolutionFailed,
    _TextExtractor as _TextExtractor,
    _TooManyRedirects,
    _WebRequestCancelled,
    _cancelled_failure,
    _decode_response_body as _decode_response_body,
    _disabled_failure,
    _display_url,
    _failure,
    _html_to_markdown,
    _html_to_text,
    _parse_web_url,
    _proxy_failure,
    _read_limited_body,
    _resolve_host_addresses,
    _run_interruptible,
    _safe_http_error,
    _success,
    _validate_connected_peer,
    _validate_network_target,
)
from reuleauxcoder.extensions.tools.builtin._web_search import (
    _EXA_MCP_URL,
    _MAX_SEARCH_RESPONSE_BYTES as _MAX_SEARCH_RESPONSE_BYTES,
    _PARALLEL_MCP_URL,
    _SEARCH_TIMEOUT,
    _SearchHit,
    _format_hits,
    _mcp_result_text as _mcp_result_text,
    _parse_exa_hits as _parse_exa_hits,
    _parse_parallel_hits as _parse_parallel_hits,
    _safe_provider_error,
    _search_exa as _request_exa,
    _search_parallel as _request_parallel,
    _sse_data_items as _sse_data_items,
)
from reuleauxcoder.infrastructure.web_client import WebClient

_FETCH_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
)
_MAX_RESPONSE_BYTES = 5 * 1024 * 1024
_DEFAULT_FETCH_TIMEOUT = 30.0
_MAX_FETCH_TIMEOUT = 120.0
_MAX_REDIRECTS = 20
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_PROVIDERS = ("exa", "parallel")

_rotation_lock = threading.Lock()
_rotation_counter = 0


def _web_settings(tool: Tool) -> tuple[bool, str, bool, str]:
    config = getattr(tool, "_agent_config", None)
    enabled = bool(getattr(config, "web_enabled", True))
    provider = str(getattr(config, "web_search_provider", "auto"))
    allow_private_networks = bool(getattr(config, "web_allow_private_networks", True))
    proxy = getattr(config, "web_proxy", "env")
    return enabled, provider, allow_private_networks, proxy


def _provider_order(preference: str) -> list[str]:
    """Rotation order for one call; explicit preference pins one provider."""
    global _rotation_counter
    if preference in _PROVIDERS:
        return [preference]
    with _rotation_lock:
        _rotation_counter += 1
        start = _rotation_counter % len(_PROVIDERS)
    return [*_PROVIDERS[start:], *_PROVIDERS[:start]]


# Keep the three-argument provider hooks and look up endpoints at call time.
async def _search_exa(
    client: WebClient, query: str, num_results: int
) -> list[_SearchHit]:
    return await _request_exa(client, query, num_results, url=_EXA_MCP_URL)


async def _search_parallel(
    client: WebClient, query: str, num_results: int
) -> list[_SearchHit]:
    return await _request_parallel(client, query, num_results, url=_PARALLEL_MCP_URL)


class WebFetchTool(Tool):
    effect_class = "network_read"
    parallel_safe = True
    interrupt_mode = InterruptMode.CANCEL_WITH_PARTIAL

    name = "web_fetch"
    description = (
        "Fetch one URL over HTTP and return its content. format controls the "
        "rendering: markdown (default) converts HTML, text strips tags, html "
        "returns the source. Responses are capped at 5 MiB; timeout defaults "
        "to 30 s and is capped at 120 s. Requests originate from the rcoder "
        "host. Use web_search for discovery queries."
    )
    parameters = {
        "type": "object",
        "properties": {
            "url": {
                "type": "string",
                "minLength": 1,
                "maxLength": 16384,
                "description": "The URL to fetch (must start with http:// or https://)",
            },
            "format": {
                "type": "string",
                "enum": ["markdown", "text", "html"],
                "description": "Output format (default: markdown)",
            },
            "timeout": {
                "type": "number",
                "minimum": 1,
                "maximum": 120,
                "description": "Optional timeout in seconds (max 120)",
            },
        },
        "required": ["url"],
        "additionalProperties": False,
    }

    def __init__(self, backend: ToolBackend | None = None):
        super().__init__(backend or LocalToolBackend())

    def approval_subjects(self, arguments) -> tuple[str, ...]:
        url = arguments.get("url")
        return (str(url),) if isinstance(url, str) and url else ()

    def _preflight_validate(  # type: ignore[override]
        self, url: str, **_
    ) -> str | None:
        try:
            _parse_web_url(url)
        except _InvalidWebUrl as error:
            return str(error)
        return None

    def execute(  # type: ignore[override]
        self,
        url: str,
        format: str = "markdown",
        timeout: float | None = None,
    ) -> ToolOutcome:
        enabled, _, allow_private_networks, proxy = _web_settings(self)
        if not enabled:
            return _disabled_failure()
        seconds = float(timeout) if timeout is not None else _DEFAULT_FETCH_TIMEOUT
        if not math.isfinite(seconds) or not 1 <= seconds <= _MAX_FETCH_TIMEOUT:
            return _failure(
                "Invalid web fetch timeout",
                "Web fetch timeout must be a finite number between 1 and 120 seconds.",
                code="invalid_timeout",
                error_kind=ToolErrorKind.INVALID_ARGUMENTS,
            )
        if format not in {"markdown", "text", "html"}:
            return _failure(
                "Invalid web fetch format",
                "Web fetch format must be one of markdown, text, or html.",
                code="invalid_format",
                error_kind=ToolErrorKind.INVALID_ARGUMENTS,
            )
        try:
            _parse_web_url(url)
        except _InvalidWebUrl as error:
            return _failure(
                "Invalid web URL",
                str(error),
                code="invalid_url",
                error_kind=ToolErrorKind.INVALID_ARGUMENTS,
            )
        accept = {
            "markdown": "text/markdown;q=1.0, text/x-markdown;q=0.9, "
            "text/plain;q=0.8, text/html;q=0.7, */*;q=0.1",
            "text": "text/plain;q=1.0, text/markdown;q=0.9, text/html;q=0.8, */*;q=0.1",
            "html": "text/html;q=1.0, application/xhtml+xml;q=0.9, */*;q=0.1",
        }[format]
        headers = {
            "User-Agent": _FETCH_USER_AGENT,
            "Accept": accept,
            "Accept-Language": "en-US,en;q=0.9",
        }
        try:
            return asyncio.run(
                _run_interruptible(
                    self._execute_async(
                        url,
                        format,
                        seconds,
                        headers,
                        allow_private_networks=allow_private_networks,
                        proxy=proxy,
                    ),
                    cancellation=self.current_cancellation_signal(),
                    timeout=seconds,
                )
            )
        except WebProxyConfigError as error:
            return _proxy_failure(error)
        except _WebRequestCancelled:
            return _cancelled_failure("Web fetch")
        except (TimeoutError, asyncio.TimeoutError):
            return _failure(
                "Web fetch timed out",
                f"Web fetch timed out after {seconds:g}s.",
                code="timeout",
                status=ToolOutcomeStatus.TIMED_OUT,
                error_kind=ToolErrorKind.INTERRUPTED,
                timeout_seconds=seconds,
            )
        except _PrivateNetworkBlocked as error:
            return _failure(
                "Private network target blocked",
                "Web fetch was blocked because web.allow_private_networks=false "
                "and the requested or redirected target is not globally routable.",
                code="private_network_blocked",
                status=ToolOutcomeStatus.DENIED,
                error_kind=ToolErrorKind.DENIED,
                blocked_url=_display_url(error.url),
            )
        except _TargetResolutionFailed:
            return _failure(
                "Web target validation failed",
                "Web fetch could not validate the target hostname while private "
                "network access is disabled.",
                code="target_resolution_failed",
            )
        except _TooManyRedirects:
            return _failure(
                "Too many web redirects",
                f"Web fetch stopped after {_MAX_REDIRECTS} redirects.",
                code="too_many_redirects",
                redirect_limit=_MAX_REDIRECTS,
            )
        except _ResponseTooLarge:
            return _failure(
                "Web response too large",
                "Web fetch stopped because the response exceeds the 5 MiB limit.",
                code="response_too_large",
                limit_bytes=_MAX_RESPONSE_BYTES,
            )
        except httpx.TransportError as error:
            return _failure(
                "Web fetch failed",
                f"Web fetch failed: {_safe_http_error(error, timeout=seconds)}.",
                code="transport_error",
                transport_error=type(error).__name__,
            )
        except httpx.InvalidURL:
            return _failure(
                "Invalid web URL",
                "The HTTP client rejected the requested or redirected URL.",
                code="invalid_url",
                error_kind=ToolErrorKind.INVALID_ARGUMENTS,
            )

    async def _execute_async(
        self,
        url: str,
        format: str,
        seconds: float,
        headers: dict[str, str],
        *,
        allow_private_networks: bool,
        proxy: str,
    ) -> ToolOutcome:
        async with WebClient(
            proxy,
            timeout=seconds,
            public_only=not allow_private_networks,
        ) as client:
            response, redirect_count = await self._fetch_redirect_chain(
                client,
                url,
                headers,
                allow_private_networks=allow_private_networks,
            )
            # Cloudflare bot challenges key on TLS fingerprints; retry once
            # with an honest UA so legitimate fetches are not challenged.
            if (
                response.status_code == 403
                and response.headers.get("cf-mitigated") == "challenge"
            ):
                response, redirect_count = await self._fetch_redirect_chain(
                    client,
                    url,
                    {**headers, "User-Agent": _HONEST_USER_AGENT},
                    allow_private_networks=allow_private_networks,
                )

        common_metadata = {
            "requested_url": _display_url(url),
            "final_url": _display_url(response.url),
            "redirect_count": redirect_count,
        }
        if response.status_code >= 400:
            return _failure(
                "Web fetch failed",
                f"Web fetch failed: HTTP {response.status_code}.",
                code="http_status",
                http_status=response.status_code,
                **common_metadata,
            )

        content_type = response.headers.get("content-type", "").split(";")[0].strip()
        if content_type.startswith("image/"):
            return _success(
                "Fetched image metadata",
                f"Fetched an image ({content_type}, {len(response.body)} bytes). "
                "Image content is not rendered as text.",
                content_type=content_type,
                size_bytes=len(response.body),
                **common_metadata,
            )
        text = response.body.decode(response.encoding or "utf-8", errors="replace")
        if format == "html" or not content_type.startswith("text/html"):
            content = text
        elif format == "text":
            content = _html_to_text(text)
        else:
            content = _html_to_markdown(text)
        return _success(
            "Fetched web content",
            content,
            content_type=content_type or "unknown",
            size_bytes=len(response.body),
            format=format,
            **common_metadata,
        )

    @staticmethod
    async def _fetch_once(
        client: WebClient,
        url: str,
        headers: dict[str, str],
        *,
        allow_private_networks: bool,
    ) -> _FetchedResponse:
        request = client.stream("GET", url, headers=headers)
        async with request as response:
            _validate_connected_peer(
                response,
                allow_private=allow_private_networks,
            )
            is_redirect = (
                response.status_code in _REDIRECT_STATUSES
                and bool(response.headers.get("location"))
            )
            if response.status_code >= 400 or is_redirect:
                body = b""
            else:
                body = await _read_limited_body(
                    response,
                    max_bytes=_MAX_RESPONSE_BYTES,
                )
            return _FetchedResponse(
                status_code=response.status_code,
                headers=response.headers,
                body=body,
                encoding=response.encoding,
                url=url,
            )

    @classmethod
    async def _fetch_redirect_chain(
        cls,
        client: WebClient,
        url: str,
        headers: dict[str, str],
        *,
        allow_private_networks: bool,
    ) -> tuple[_FetchedResponse, int]:
        current_url = url
        redirect_count = 0
        while True:
            await _validate_network_target(
                current_url,
                allow_private=allow_private_networks,
                resolve=_resolve_host_addresses,
            )
            response = await cls._fetch_once(
                client,
                current_url,
                headers,
                allow_private_networks=allow_private_networks,
            )
            location = response.headers.get("location")
            if response.status_code not in _REDIRECT_STATUSES or not location:
                return response, redirect_count
            if redirect_count >= _MAX_REDIRECTS:
                raise _TooManyRedirects
            current_url = urljoin(current_url, location)
            redirect_count += 1


class WebSearchTool(Tool):
    effect_class = "network_read"
    parallel_safe = True
    interrupt_mode = InterruptMode.CANCEL_WITH_PARTIAL

    name = "web_search"
    description = (
        "Search the web for a query and return unified results (title, URL, "
        "publish date, excerpts). Rotates between hosted search providers "
        "(Exa, Parallel) per call and fails over to the other on errors. "
        "Optional EXA_API_KEY / PARALLEL_API_KEY environment variables raise "
        "provider rate limits. Requests originate from the rcoder host. Use "
        "web_fetch to retrieve a specific URL."
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "minLength": 1,
                "maxLength": 4096,
                "description": "Web search query",
            },
            "num_results": {
                "type": "integer",
                "minimum": 1,
                "maximum": 20,
                "description": "Number of results to return (default: 8)",
            },
        },
        "required": ["query"],
        "additionalProperties": False,
    }

    def __init__(self, backend: ToolBackend | None = None):
        super().__init__(backend or LocalToolBackend())

    def approval_subjects(self, arguments) -> tuple[str, ...]:
        query = arguments.get("query")
        return (str(query),) if isinstance(query, str) and query else ()

    def execute(  # type: ignore[override]
        self, query: str, num_results: int = 8
    ) -> ToolOutcome:
        enabled, preference, _, proxy = _web_settings(self)
        if not enabled:
            return _disabled_failure()
        providers = _provider_order(preference)
        try:
            return asyncio.run(
                _run_interruptible(
                    self._execute_async(query, num_results, providers, proxy),
                    cancellation=self.current_cancellation_signal(),
                    timeout=None,
                )
            )
        except WebProxyConfigError as error:
            return _proxy_failure(error)
        except _WebRequestCancelled:
            return _cancelled_failure("Web search")

    @staticmethod
    async def _execute_async(
        query: str, num_results: int, providers: list[str], proxy: str
    ) -> ToolOutcome:
        searchers = {"exa": _search_exa, "parallel": _search_parallel}
        errors: list[str] = []
        async with WebClient(proxy, timeout=_SEARCH_TIMEOUT) as client:
            for provider in providers:
                try:
                    hits = await asyncio.wait_for(
                        searchers[provider](client, query, num_results),
                        timeout=_SEARCH_TIMEOUT,
                    )
                except WebProxyConfigError:
                    raise
                except (
                    TimeoutError,
                    asyncio.TimeoutError,
                    httpx.HTTPError,
                    ValueError,
                    json.JSONDecodeError,
                ) as error:
                    errors.append(f"{provider}: {_safe_provider_error(error)}")
                    continue
                return _success(
                    (
                        f"Found {len(hits)} web search result(s)"
                        if hits
                        else "No web search results"
                    ),
                    _format_hits(hits, provider, query),
                    provider=provider,
                    result_count=len(hits),
                )
        detail = "; ".join(errors) if errors else "no providers available"
        return _failure(
            "Web search failed",
            f"Web search failed after provider attempts: {detail}.",
            code="providers_failed",
            provider_errors=tuple(errors),
        )
