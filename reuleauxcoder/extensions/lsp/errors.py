"""LSP limits, exceptions, failure facts and bounded stderr capture.

Raw stderr stays in the capture and its snapshots. Use metadata and failure
facts when reporting a transport failure outside the diagnostics interface.
"""

from __future__ import annotations

import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path

# Max file size for LSP analysis (matches zenfun-code limit)
MAX_LSP_FILE_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB

# Default timeouts
INITIALIZE_TIMEOUT = 30.0  # seconds — initial indexing can be slow
REQUEST_TIMEOUT = 10.0  # seconds — per-request timeout for active tools
ABORT_TIMEOUT = 1.0
SHUTDOWN_TIMEOUT = 5.0
_FORCE_CLOSE_RESERVE = 0.25
_PROCESS_EXIT_POLL_INTERVAL = 0.05
_UNEXPECTED_EXIT_STDERR_GRACE = 0.25

# Bounded stderr capture
LSP_STDERR_TAIL_BYTES = 64 * 1024
_STDERR_READ_BYTES = 8 * 1024

# JSON-RPC framing and error codes
LSP_PROTOCOL_VERSION = "2.0"
MAX_LSP_MESSAGE_BYTES = 16 * 1024 * 1024
_MIN_PROTOCOL_ERROR_CODE = -(2**31)
_MAX_PROTOCOL_ERROR_CODE = 2**31 - 1

# Server launch
_KNOWN_LAUNCHER_NAMES = frozenset({"npx", "rust-analyzer", "gopls", "clangd", "node"})
_CREATE_NEW_PROCESS_GROUP = getattr(
    subprocess,
    "CREATE_NEW_PROCESS_GROUP",
    0x00000200,
)


def _safe_failure_value(value: str, fallback: str = "unknown") -> str:
    """Bound a failure label to characters safe for a single log field."""
    safe = "".join(
        character
        for character in value
        if character.isascii() and (character.isalnum() or character in {"_", "-", "."})
    )[:128]
    return safe or fallback


def _safe_protocol_error_code(value: object) -> int | None:
    """Accept signed 32-bit integers and exclude JSON booleans."""
    if (
        type(value) is int
        and _MIN_PROTOCOL_ERROR_CODE <= value <= _MAX_PROTOCOL_ERROR_CODE
    ):
        return value
    return None


def _safe_launcher_name(command: str) -> str:
    """Avoid exposing arbitrary executable names or paths in failure reports."""
    name = Path(command).name
    return name if name in _KNOWN_LAUNCHER_NAMES else "configured-launcher"


@dataclass(frozen=True, slots=True)
class LspFailureFacts:
    """Immutable, content-free facts captured at the causal failure boundary.

    Keep the primary failure separate from errors observed while collecting
    stderr, cleaning up the transport or rendering the failure.
    """

    phase: str
    error_type: str
    language: str | None = None
    root_hash: str | None = None
    state: str | None = None
    generation: int | None = None
    launcher: str | None = None
    transport_error_phase: str | None = None
    transport_error_type: str | None = None
    transport_observation_error_type: str | None = None
    protocol_error_code: int | None = None
    return_code: int | None = None
    retry_scheduled: bool = False
    stderr_ref: str | None = None
    stderr_bytes: int | None = None
    stderr_truncated: bool = False
    stderr_finalized: bool | None = None
    stderr_read_error_type: str | None = None
    stderr_cleanup_operation: str | None = None
    stderr_cleanup_error_type: str | None = None
    stderr_metadata_error_type: str | None = None
    secondary_error_operation: str | None = None
    secondary_error_type: str | None = None
    failure_projection_error_type: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "protocol_error_code",
            _safe_protocol_error_code(self.protocol_error_code),
        )

    def render(self) -> str:
        """Format sanitized fields without including server-provided text."""
        fields = [
            f"phase={_safe_failure_value(self.phase)}",
            f"error_type={_safe_failure_value(self.error_type, 'Error')}",
        ]
        for name, value in (
            ("language", self.language),
            ("root_hash", self.root_hash),
            ("state", self.state),
            ("generation", self.generation),
            ("launcher", self.launcher),
            ("transport_phase", self.transport_error_phase),
            ("transport_error_type", self.transport_error_type),
            ("transport_observation_error_type", self.transport_observation_error_type),
            ("protocol_error_code", self.protocol_error_code),
            ("return_code", self.return_code),
            ("stderr_ref", self.stderr_ref),
            ("stderr_bytes", self.stderr_bytes),
            ("stderr_read_error_type", self.stderr_read_error_type),
            ("stderr_cleanup_operation", self.stderr_cleanup_operation),
            ("stderr_cleanup_error_type", self.stderr_cleanup_error_type),
            ("stderr_metadata_error_type", self.stderr_metadata_error_type),
            ("secondary_error_operation", self.secondary_error_operation),
            ("secondary_error_type", self.secondary_error_type),
            ("failure_projection_error_type", self.failure_projection_error_type),
        ):
            if value is not None:
                rendered = (
                    _safe_failure_value(value) if isinstance(value, str) else str(value)
                )
                fields.append(f"{name}={rendered}")
        if self.retry_scheduled:
            fields.append("retry_scheduled=true")
        if self.stderr_truncated:
            fields.append("stderr_truncated=true")
        if self.stderr_ref is not None:
            if self.stderr_finalized is False:
                fields.append("stderr_pending=true")
            elif self.stderr_finalized is None:
                fields.append("stderr_finalized=unknown")
        return "LSP request failed (" + ", ".join(fields) + ")"


def render_lsp_failure(
    facts: LspFailureFacts,
    *,
    fallback_phase: str,
    fallback_error_type: str,
) -> str:
    """Render failure facts without letting projection become a fatal fault."""
    try:
        return facts.render()
    except Exception as projection_error:
        return (
            "LSP request failed "
            f"(phase={_safe_failure_value(fallback_phase)}, "
            f"error_type={_safe_failure_value(fallback_error_type, 'Error')}, "
            "failure_projection_error_type="
            f"{_safe_failure_value(type(projection_error).__name__, 'Error')})"
        )


class LspClientError(Exception):
    """Raised when the LSP client encounters a fatal error."""

    failure_facts: LspFailureFacts | None = None


class LspServerError(LspClientError):
    """A server-declared JSON-RPC error without its untrusted message text."""

    def __init__(self, code: int | None) -> None:
        self.code = _safe_protocol_error_code(code)
        rendered = str(self.code) if self.code is not None else "unknown"
        super().__init__(f"LSP server returned error code {rendered}")


class LspRequestTimedOut(LspClientError):
    """Raised when an end-to-end LSP operation exhausts its deadline."""


class LspRequestCancelled(LspClientError):
    """Raised when the caller abandons an in-flight LSP operation."""


class LspServerUnavailable(LspClientError):
    """Raised when no usable transport can serve the requested file."""


class LspDocumentStatError(LspClientError):
    """Raised when document metadata cannot be read safely."""


class LspDocumentReadError(LspClientError):
    """Raised when document bytes cannot be read safely."""


class LspDocumentDecodeError(LspClientError):
    """Raised when document bytes are not valid UTF-8."""


class LspDocumentTooLarge(LspClientError):
    """Raised before syncing a document beyond the configured size bound."""


class LspDocumentChangedDuringRead(LspClientError):
    """Raised when a document cannot be read as one stable snapshot."""


class LspDocumentCloseError(LspClientError):
    """Raised when a successfully read document handle cannot be closed."""


class LspProtocolFramingError(LspClientError):
    """Raised when an incoming JSON-RPC frame is invalid or oversized."""


class LspProtocolDecodeError(LspClientError):
    """Raised when an incoming JSON-RPC body cannot be decoded."""


class LspProtocolMessageError(LspClientError):
    """Raised when a decoded JSON-RPC value has an invalid shape."""


@dataclass(frozen=True, slots=True)
class LspStderrSnapshot:
    """Raw in-memory stderr state that callers must sanitize before projection.

    Text may contain source code, paths or secrets from the language server.
    Use LspStderrMetadata for status and failure reporting.
    """

    text: str = field(repr=False)
    total_bytes: int
    truncated: bool
    finalized: bool
    read_error: str | None = field(default=None, repr=False)
    cleanup_error: str | None = field(default=None, repr=False)
    read_error_type: str | None = None
    cleanup_operation: str | None = None
    cleanup_error_type: str | None = None


@dataclass(frozen=True, slots=True)
class LspStderrMetadata:
    """Content-free stderr counters safe for ordinary projections."""

    total_bytes: int
    truncated: bool
    tail_available: bool
    finalized: bool
    read_error_type: str | None = None
    cleanup_operation: str | None = None
    cleanup_error_type: str | None = None


class LspStderrCapture:
    """Bounded stderr tail shared by the reader task and status consumers.

    The reader updates the tail and counters under one lock so a snapshot
    always describes the same point in the stream. Never serialize this
    handle or its raw snapshots.
    """

    def __init__(self, max_bytes: int = LSP_STDERR_TAIL_BYTES) -> None:
        self._max_bytes = max_bytes
        self._tail = bytearray()
        self._total_bytes = 0
        self._read_error: str | None = None
        self._cleanup_error: str | None = None
        self._read_error_type: str | None = None
        self._cleanup_operation: str | None = None
        self._cleanup_error_type: str | None = None
        self._finalized = False
        self._lock = threading.Lock()

    def append(self, chunk: bytes) -> None:
        """Count every byte and retain only the bounded tail."""
        if not chunk:
            return
        with self._lock:
            self._total_bytes += len(chunk)
            self._tail.extend(chunk)
            excess = len(self._tail) - self._max_bytes
            if excess > 0:
                del self._tail[:excess]

    def record_error(self, error: BaseException | str) -> None:
        """Keep the first reader failure, even if cleanup also fails."""
        if isinstance(error, BaseException):
            detail = f"{type(error).__name__}: {error}"
            error_type = type(error).__name__
        else:
            detail = error
            error_type = "StderrDrainIncomplete"
        bounded = " ".join(detail.split())[:256] or "stderr reader failed"
        with self._lock:
            if self._read_error is None:
                self._read_error = bounded
                self._read_error_type = error_type

    def record_cleanup_error(self, operation: str, error: BaseException) -> None:
        """Record the first cleanup operation and exception type."""
        safe_operation = (
            "".join(
                character
                for character in operation
                if character.isascii()
                and (character.isalnum() or character in {"_", "-"})
            )[:64]
            or "stderr_cleanup"
        )
        bounded = f"{safe_operation}: {type(error).__name__}"[:128]
        with self._lock:
            if self._cleanup_error is None:
                self._cleanup_error = bounded
                self._cleanup_operation = safe_operation
                self._cleanup_error_type = type(error).__name__

    def mark_finalized(self) -> None:
        """Mark that no further stderr bytes can be captured."""
        with self._lock:
            self._finalized = True

    def snapshot(self) -> LspStderrSnapshot:
        """Copy the live tail and counters together before decoding the text."""
        with self._lock:
            raw = bytes(self._tail)
            total_bytes = self._total_bytes
            read_error = self._read_error
            cleanup_error = self._cleanup_error
            read_error_type = self._read_error_type
            cleanup_operation = self._cleanup_operation
            cleanup_error_type = self._cleanup_error_type
            finalized = self._finalized
        return LspStderrSnapshot(
            text=raw.decode("utf-8", errors="replace"),
            total_bytes=total_bytes,
            truncated=total_bytes > len(raw),
            finalized=finalized,
            read_error=read_error,
            cleanup_error=cleanup_error,
            read_error_type=read_error_type,
            cleanup_operation=cleanup_operation,
            cleanup_error_type=cleanup_error_type,
        )

    def metadata(self) -> LspStderrMetadata:
        """Read counters and typed failures without copying or decoding raw text."""
        with self._lock:
            retained_bytes = len(self._tail)
            return LspStderrMetadata(
                total_bytes=self._total_bytes,
                truncated=self._total_bytes > retained_bytes,
                tail_available=retained_bytes > 0,
                finalized=self._finalized,
                read_error_type=self._read_error_type,
                cleanup_operation=self._cleanup_operation,
                cleanup_error_type=self._cleanup_error_type,
            )
