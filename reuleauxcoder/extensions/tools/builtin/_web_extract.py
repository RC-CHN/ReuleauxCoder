"""URL and peer validation, bounded HTTP reads, and HTML extraction."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import suppress
from dataclasses import dataclass
from html.parser import HTMLParser
from ipaddress import IPv4Address, IPv6Address, ip_address
from typing import Any, TypeVar
from urllib.parse import SplitResult, urlsplit, urlunsplit

import httpx

from reuleauxcoder.domain.agent.tool_outcome import (
    ToolErrorKind,
    ToolOutcome,
    ToolOutcomeStatus,
)
from reuleauxcoder.domain.cancellation import CancellationSignal
from reuleauxcoder.domain.config.web import WebProxyConfigError

_HONEST_USER_AGENT = "reuleauxcoder-web/0.1"
_RESPONSE_CHUNK_BYTES = 64 * 1024
_CANCELLATION_POLL_SECONDS = 0.05
_T = TypeVar("_T")


class _ResponseTooLarge(ValueError):
    """Raised as soon as a streamed response crosses its decoded-byte limit."""


class _WebRequestCancelled(Exception):
    """Raised after the active HTTP task has acknowledged cancellation."""


class _InvalidWebUrl(ValueError):
    """Raised when a requested or redirected URL cannot be fetched safely."""


class _PrivateNetworkBlocked(ValueError):
    """Raised when public-only mode encounters a non-global target."""

    def __init__(self, url: str) -> None:
        self.url = url
        super().__init__("private or non-global network target blocked")


class _TargetResolutionFailed(ValueError):
    """Raised when public-only mode cannot resolve a target for validation."""


class _TooManyRedirects(ValueError):
    """Raised when a fetch exceeds its finite redirect budget."""


@dataclass(frozen=True)
class _FetchedResponse:
    status_code: int
    headers: httpx.Headers
    body: bytes
    encoding: str | None
    url: str


def _success(
    summary: str,
    content: str,
    **metadata: object,
) -> ToolOutcome:
    return ToolOutcome(
        status=ToolOutcomeStatus.SUCCEEDED,
        summary=summary,
        content=content,
        metadata=metadata,
    )


def _failure(
    summary: str,
    content: str,
    *,
    code: str,
    status: ToolOutcomeStatus = ToolOutcomeStatus.FAILED,
    error_kind: ToolErrorKind = ToolErrorKind.EXECUTION,
    **metadata: object,
) -> ToolOutcome:
    return ToolOutcome(
        status=status,
        summary=summary,
        content=content,
        error_kind=error_kind,
        metadata={"web_error_code": code, **metadata},
    )


def _safe_http_error(error: httpx.HTTPError, *, timeout: float) -> str:
    if isinstance(error, httpx.HTTPStatusError):
        response = error.response
        phrase = response.reason_phrase.strip()
        suffix = f" {phrase}" if phrase else ""
        return f"HTTP {response.status_code}{suffix}"
    if isinstance(error, httpx.TimeoutException):
        return f"timed out after {timeout:g}s"
    return f"network transport failed ({type(error).__name__})"


async def _run_interruptible(
    coroutine: Coroutine[Any, Any, _T],
    *,
    cancellation: CancellationSignal | None,
    timeout: float | None,
) -> _T:
    task = asyncio.create_task(coroutine)
    loop = asyncio.get_running_loop()
    deadline = None if timeout is None else loop.time() + timeout
    try:
        while True:
            if task.done():
                return task.result()
            if cancellation is not None and cancellation.is_set():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                raise _WebRequestCancelled

            wait_seconds = _CANCELLATION_POLL_SECONDS
            if deadline is not None:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
                    raise TimeoutError
                wait_seconds = min(wait_seconds, remaining)

            done, _ = await asyncio.wait({task}, timeout=wait_seconds)
            if task in done:
                return task.result()
    finally:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


async def _read_limited_body(
    response: httpx.Response,
    *,
    max_bytes: int,
) -> bytes:
    content_length = response.headers.get("content-length")
    if content_length:
        try:
            declared_length = int(content_length)
        except ValueError:
            declared_length = None
        if declared_length is not None and declared_length > max_bytes:
            raise _ResponseTooLarge

    body = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=_RESPONSE_CHUNK_BYTES):
        if len(body) + len(chunk) > max_bytes:
            raise _ResponseTooLarge
        body.extend(chunk)
    return bytes(body)


def _decode_response_body(response: httpx.Response, body: bytes) -> str:
    return body.decode(response.encoding or "utf-8", errors="replace")


def _disabled_failure() -> ToolOutcome:
    return _failure(
        "Web access disabled",
        "Web access is disabled by configuration (web_enabled=false); "
        "ask the user to enable it before retrying.",
        code="disabled",
        status=ToolOutcomeStatus.DENIED,
        error_kind=ToolErrorKind.DENIED,
    )


def _cancelled_failure(operation: str) -> ToolOutcome:
    return _failure(
        f"{operation} cancelled",
        f"{operation} was cancelled before completion.",
        code="cancelled",
        status=ToolOutcomeStatus.CANCELLED,
        error_kind=ToolErrorKind.INTERRUPTED,
    )


def _proxy_failure(error: WebProxyConfigError) -> ToolOutcome:
    return _failure(
        "Invalid web proxy configuration", str(error), code="proxy_configuration"
    )


def _parse_web_url(url: str) -> SplitResult:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as error:
        raise _InvalidWebUrl("URL contains an invalid host or port") from error
    if parsed.scheme.lower() not in {"http", "https"}:
        raise _InvalidWebUrl("URL scheme must be http or https")
    if not parsed.hostname:
        raise _InvalidWebUrl("URL must include a hostname")
    if any(character.isspace() for character in parsed.hostname):
        raise _InvalidWebUrl("URL hostname cannot contain whitespace")
    if port is not None and not 1 <= port <= 65535:
        raise _InvalidWebUrl("URL port must be between 1 and 65535")
    return parsed


def _display_url(url: str) -> str:
    """Return a diagnostic URL without credentials, query values, or fragments."""
    try:
        parsed = _parse_web_url(url)
    except _InvalidWebUrl:
        return "<invalid URL>"
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    safe = urlunsplit((parsed.scheme.lower(), netloc, parsed.path or "/", "", ""))
    return safe + ("?<redacted>" if parsed.query else "")


async def _resolve_host_addresses(
    host: str,
    port: int,
) -> tuple[IPv4Address | IPv6Address, ...]:
    try:
        literal = ip_address(host)
    except ValueError:
        try:
            records = await asyncio.get_running_loop().getaddrinfo(
                host,
                port,
                type=socket.SOCK_STREAM,
            )
        except OSError as error:
            raise _TargetResolutionFailed("target hostname could not be resolved") from error
        addresses: set[IPv4Address | IPv6Address] = set()
        for record in records:
            value = str(record[4][0]).split("%", 1)[0]
            try:
                addresses.add(ip_address(value))
            except ValueError:
                continue
        if not addresses:
            raise _TargetResolutionFailed(
                "target hostname did not resolve to an IP address"
            )
        return tuple(addresses)
    return (literal,)


async def _validate_network_target(
    url: str,
    *,
    allow_private: bool,
    resolve: Callable[
        [str, int], Awaitable[tuple[IPv4Address | IPv6Address, ...]]
    ] = _resolve_host_addresses,
) -> None:
    parsed = _parse_web_url(url)
    if allow_private:
        return
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    addresses = await resolve(host, port)
    if any(not address.is_global for address in addresses):
        raise _PrivateNetworkBlocked(url)


def _validate_connected_peer(response: httpx.Response, *, allow_private: bool) -> None:
    if allow_private:
        return
    stream = response.extensions.get("network_stream")
    get_extra_info = getattr(stream, "get_extra_info", None)
    if not callable(get_extra_info):
        return
    peer = get_extra_info("server_addr")
    if not isinstance(peer, tuple) or not peer:
        return
    try:
        address = ip_address(str(peer[0]).split("%", 1)[0])
    except ValueError:
        return
    if not address.is_global:
        raise _PrivateNetworkBlocked(str(response.request.url))


class _MarkdownExtractor(HTMLParser):
    """Minimal HTML-to-Markdown extraction for fetched pages."""

    _SKIP_TAGS = {
        "script",
        "style",
        "noscript",
        "iframe",
        "object",
        "embed",
        "template",
        "svg",
    }
    _HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
    _BLOCK_TAGS = {
        "p",
        "div",
        "section",
        "article",
        "header",
        "footer",
        "main",
        "aside",
        "blockquote",
        "pre",
        "tr",
        "table",
        "ul",
        "ol",
        "hr",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0
        self._heading_level = 0
        self._link_href: str | None = None
        self._link_text: list[str] = []

    def _emit(self, text: str) -> None:
        if self._link_href is not None:
            self._link_text.append(text)
        else:
            self._parts.append(text)

    def _newline(self, count: int = 2) -> None:
        self._emit("\n" * count)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag in self._HEADING_TAGS:
            self._heading_level = int(tag[1])
            self._newline()
            self._emit("#" * self._heading_level + " ")
        elif tag in self._BLOCK_TAGS or tag == "br":
            self._newline(1 if tag == "br" else 2)
        elif tag == "li":
            self._newline(1)
            self._emit("- ")
        elif tag == "a":
            href = dict(attrs).get("href")
            if href and href.startswith(("http://", "https://")):
                self._link_href = href
                self._link_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP_TAGS:
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if tag in self._HEADING_TAGS:
            self._heading_level = 0
            self._newline()
        elif tag in self._BLOCK_TAGS:
            self._newline()
        elif tag == "a" and self._link_href is not None:
            text = "".join(self._link_text).strip()
            if text:
                self._parts.append(f"[{text}]({self._link_href})")
            else:
                self._parts.append(self._link_href)
            self._link_href = None
            self._link_text = []

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        text = " ".join(data.split())
        if text:
            self._emit(text + " ")

    def markdown(self) -> str:
        lines = [line.strip() for line in "".join(self._parts).split("\n")]
        compacted: list[str] = []
        for line in lines:
            if line or (compacted and compacted[-1]):
                compacted.append(line)
        return "\n".join(compacted).strip()


def _html_to_markdown(html_text: str) -> str:
    parser = _MarkdownExtractor()
    parser.feed(html_text)
    parser.close()
    return parser.markdown()


class _TextExtractor(HTMLParser):
    """Tag-free HTML extraction that does not emit Markdown syntax."""

    _SKIP_TAGS = _MarkdownExtractor._SKIP_TAGS
    _BLOCK_TAGS = (
        _MarkdownExtractor._BLOCK_TAGS
        | _MarkdownExtractor._HEADING_TAGS
        | {"li", "br"}
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        if tag in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if not self._skip_depth and tag in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP_TAGS:
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if not self._skip_depth and tag in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        text = " ".join(data.split())
        if text:
            self._parts.append(text + " ")

    def text(self) -> str:
        lines = [
            " ".join(line.split())
            for line in "".join(self._parts).splitlines()
        ]
        return "\n".join(line for line in lines if line).strip()


def _html_to_text(html_text: str) -> str:
    parser = _TextExtractor()
    parser.feed(html_text)
    parser.close()
    return parser.text()
