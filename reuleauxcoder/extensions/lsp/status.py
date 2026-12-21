"""LSP request models, transport state, failure snapshots and performance metrics."""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import threading
import time
import uuid
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any

from reuleauxcoder.domain.runtime.performance import PerformanceValue, RuntimePerformanceMonitor
from reuleauxcoder.extensions.lsp.client import (
    LspClient,
    LspClientError,
    LspFailureFacts,
    LspRequestCancelled,
    LspRequestTimedOut,
    LspStderrCapture,
    render_lsp_failure,
)
from reuleauxcoder.extensions.lsp.config import LspConfig
from reuleauxcoder.extensions.lsp.diagnostics import DiagnosticBatch, DiagnosticRoute
from reuleauxcoder.extensions.lsp.documents import _DocumentStamp
from reuleauxcoder.extensions.lsp.registry import (
    LanguageId,
    detect_language,
    get_language_id_string,
)

# Preserve the manager's logging category across all worker operations.
logger = logging.getLogger(f"{__package__}.manager")

MAX_RESPWANS = 3
WORKER_SHUTDOWN_TIMEOUT = 5.0  # one total manager deadline, including active-work cancellation
_TOOL_REQUEST_POLL_INTERVAL = 0.05
_WORKER_WAKEUP_FALLBACK_INTERVAL = 0.01
SPAWN_TIMEOUT = 30.0
MISSING_COMMAND_TTL_SECONDS = 30.0
DIAGNOSTIC_BATCH_TTL_SECONDS = 300.0
MAX_PENDING_DIAGNOSTIC_BATCHES_PER_OWNER = 32
MAX_TRANSPORT_STATE_HISTORY = 256
MAX_LSP_STDERR_RECORDS = 16
_KNOWN_LAUNCHER_NAMES = frozenset({"npx", "rust-analyzer", "gopls", "clangd", "node"})
_LSP_PERFORMANCE_ATTRIBUTE_KEYS = frozenset({
    "language", "root_hash", "launcher", "transport_generation",
    "work_kind", "request_kind", "sync_kind", "shutdown_phase",
    "outcome", "cache_result", "cold_start",
    "document_committed", "document_version", "diagnostic_generation", "diagnostic_count",
    "transport_count", "depth", "respawn_count", "error_type",
})
_INTERNAL_RESTART_METHOD = "reuleauxcoder/restart"
_LSP_REQUEST_KINDS = {
    "textDocument/definition": "definition",
    "textDocument/references": "references",
    "textDocument/documentSymbol": "document_symbol",
    _INTERNAL_RESTART_METHOD: "restart",
}
TransportKey = tuple[LanguageId, Path]
AvailabilityCacheKey = tuple[TransportKey, str]
DiagnosticOwnerKey = tuple[str | None, int | None, str | None]


class LspTransportState(str, Enum):
    """Observable lifecycle of one language/workspace transport slot."""

    UNSTARTED = "unstarted"
    RESOLVING = "resolving"
    STARTING = "starting"
    INITIALIZING = "initializing"
    READY = "ready"
    DEGRADED = "degraded"
    STOPPING = "stopping"
    STOPPED = "stopped"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class LspTransportStatus:
    """Immutable current state/transition record for one transport slot."""

    language: LanguageId
    workspace_root: Path
    state: LspTransportState
    generation: int
    sequence: int
    updated_at_monotonic: float
    launcher: str | None = None
    error_type: str | None = None
    error_phase: str | None = None
    protocol_error_code: int | None = None
    return_code: int | None = None
    stderr_ref: str | None = None
    retry_at_monotonic: float | None = None


@dataclass(frozen=True, slots=True)
class LspStderrReference:
    """Content-free metadata for one opaque in-memory stderr reference."""

    ref: str
    total_bytes: int
    truncated: bool
    tail_available: bool
    finalized: bool | None
    read_error_type: str | None = None
    cleanup_operation: str | None = None
    cleanup_error_type: str | None = None
    metadata_error_type: str | None = None


@dataclass(frozen=True, slots=True)
class LspTransportStatusView:
    """Default-deny transport projection safe for UI and model diagnostics."""

    language: str
    root_hash: str
    state: LspTransportState
    generation: int
    launcher: str | None = None
    error_phase: str | None = None
    error_type: str | None = None
    protocol_error_code: int | None = None
    return_code: int | None = None
    retry_at_monotonic: float | None = None
    stderr: LspStderrReference | None = None


@dataclass(frozen=True, slots=True)
class LspStatusTransportSnapshot:
    """Model-safe state for one transport, without launch or path identity."""

    language: str
    root_hash: str
    state: LspTransportState
    generation: int
    error_phase: str | None = None
    error_type: str | None = None
    protocol_error_code: int | None = None
    return_code: int | None = None
    retry_scheduled: bool = False


@dataclass(frozen=True, slots=True)
class LspStatusSnapshot:
    """One immutable, side-effect-free operational status projection."""

    enabled: bool
    configured_languages: tuple[str, ...]
    transports: tuple[LspStatusTransportSnapshot, ...]
    availability_metrics: tuple[tuple[str, int], ...]
    diagnostic_batch_metrics: tuple[tuple[str, int], ...]


@dataclass(frozen=True, slots=True)
class LspRestartResult:
    """Model-safe result of one serialized transport restart."""

    language: str
    root_hash: str
    previous_state: LspTransportState
    previous_generation: int
    state: LspTransportState
    generation: int
    replaced_process: bool


@dataclass(frozen=True, slots=True)
class _LspStderrRecord:
    ref: str
    transport_key: TransportKey
    generation: int
    capture_id: int
    capture: LspStderrCapture


@dataclass
class LspHealthReport:
    """Result of startup health check."""

    total: int = 0
    available: int = 0
    languages: list[tuple[str, bool, str]] = field(default_factory=list)


@dataclass
class ToolRequest:
    """A synchronous active-tool request from the main thread."""

    file_path: Path
    language_id: LanguageId
    method: str
    params: dict[str, Any]
    future: concurrent.futures.Future[Any]
    timeout_seconds: float
    deadline_at: float
    needs_sync: bool = True  # Whether to sync file content before the query
    transport_key: TransportKey | None = None
    enqueue_sequence: int = 0
    enqueued_at: float = field(default_factory=time.monotonic)
    queue_depth: int = 0
    abandonment_status: str | None = None
    phase: str = "queue"


@dataclass(frozen=True, slots=True)
class DiagnosticRequest:
    """A routed diagnostics request owned by one edit operation."""

    batch_id: str
    route: DiagnosticRoute
    request_sequence: int
    document_committed: bool = False
    transport_key: TransportKey | None = None
    enqueue_sequence: int = 0
    enqueued_at: float = field(default_factory=time.monotonic)
    queue_depth: int = 0


@dataclass(frozen=True, slots=True)
class _ActiveWork:
    kind: str
    item: ToolRequest | DiagnosticRequest
    task: asyncio.Task[None]


class LspStatusMixin(ABC):
    """Observe and transition the facade's state under its existing lock."""

    _lock: threading.RLock
    _config: LspConfig
    _workspace_cwd: Path
    _command_lookup: Callable[[str], str | None]
    _transports: dict[TransportKey, LspClient]
    _transport_statuses: dict[TransportKey, LspTransportStatus]
    _transport_state_history: deque[LspTransportStatus]
    _transport_state_clock: Callable[[], float]
    _next_transport_state_sequence: int
    _stderr_records: dict[str, _LspStderrRecord]
    _stderr_ref_by_owner: dict[tuple[TransportKey, int, int], str]
    _availability_metrics: dict[str, int]
    _re_spawn_counts: dict[TransportKey, int]
    _document_sync_stamps: dict[tuple[TransportKey, Path], _DocumentStamp]
    _diagnostic_batches: dict[str, DiagnosticBatch]
    _diagnostic_batch_metrics: dict[str, int]
    performance_monitor: RuntimePerformanceMonitor | None

    @abstractmethod
    def _prune_expired_diagnostic_batches_locked(self) -> None: ...

    @abstractmethod
    def _canonicalize_path(self, file_path: Path) -> Path: ...

    @abstractmethod
    def _transport_key(self, lang: LanguageId, file_path: Path) -> TransportKey: ...

    @abstractmethod
    def _resolve_command(self, lang: LanguageId) -> tuple[str, list[str]]: ...

    @staticmethod
    @abstractmethod
    def _workspace_identifier(root: Path) -> str: ...

    @staticmethod
    @abstractmethod
    def _command_lookup_target(command: str, root: Path) -> str: ...

    @staticmethod
    @abstractmethod
    def _launcher_name(command: str) -> str: ...

    @classmethod
    @abstractmethod
    def _runtime_failure_type(cls, reason: str, returncode: int | None) -> str: ...

    def status_snapshot(self) -> LspStatusSnapshot:
        """Copy current status once without probing, pruning, or retaining data."""
        with self._lock:
            configured_languages = self.configured_languages()
            transports: list[LspStatusTransportSnapshot] = []
            for status in self._transport_statuses.values():
                transports.append(LspStatusTransportSnapshot(
                    language=get_language_id_string(status.language),
                    root_hash=self._workspace_identifier(status.workspace_root),
                    state=status.state,
                    generation=status.generation,
                    error_phase=(
                        self._safe_fact(status.error_phase, "unknown")
                        if status.error_phase is not None else None
                    ),
                    error_type=(
                        self._safe_fact(status.error_type, "Error")
                        if status.error_type is not None else None
                    ),
                    protocol_error_code=status.protocol_error_code,
                    return_code=status.return_code,
                    retry_scheduled=status.retry_at_monotonic is not None,
                ))
            transports.sort(key=lambda item: (item.language, item.root_hash))
            return LspStatusSnapshot(
                enabled=self._config.enabled,
                configured_languages=tuple(sorted(configured_languages)),
                transports=tuple(transports),
                availability_metrics=tuple(sorted(self._availability_metrics.items())),
                diagnostic_batch_metrics=tuple(sorted(self._diagnostic_batch_metrics.items())),
            )

    def describe_scopes(self) -> tuple[str, ...]:
        """Return secret-free transport and pending-batch ownership diagnostics."""
        with self._lock:
            self._prune_expired_diagnostic_batches_locked()
            statuses = tuple(self._transport_statuses.values())
            pending = tuple(sorted(
                f"pending:g{batch.route.session_generation}:"
                f"file={self._workspace_identifier(batch.route.file_path)}"
                for batch in self._diagnostic_batches.values()
            ))
        transports = tuple(sorted(
            self._describe_transport_status(self._transport_status_view(status))
            for status in statuses
        ))
        return (*transports, *pending)

    def transport_statuses(self) -> tuple[LspTransportStatus, ...]:
        """Return privileged raw slots; UI/model code must use status views."""
        with self._lock:
            return tuple(sorted(
                self._transport_statuses.values(),
                key=lambda status: (
                    get_language_id_string(status.language), str(status.workspace_root)
                ),
            ))

    def transport_status_views(self) -> tuple[LspTransportStatusView, ...]:
        """Return a stable default-deny projection without paths or raw errors."""
        with self._lock:
            statuses = tuple(self._transport_statuses.values())
        views = tuple(self._transport_status_view(status) for status in statuses)
        return tuple(sorted(views, key=lambda view: (view.language, view.root_hash)))

    def stderr_reference(self, ref: str) -> LspStderrReference | None:
        """Resolve content-free metadata; raw stderr is deliberately unavailable."""
        with self._lock:
            record = self._stderr_records.get(ref)
        if record is None:
            return None
        try:
            return self._stderr_reference_from_record(record)
        except Exception as error:
            logger.warning(
                "LSP stderr metadata snapshot failed: error_type=%s", type(error).__name__
            )
            return LspStderrReference(
                ref=ref, total_bytes=0, truncated=False, tail_available=False, finalized=None,
                metadata_error_type=type(error).__name__,
            )

    def describe_failure_for_file(
        self, file_path: Path, *, phase: str, error_type: str,
        protocol_error_code: int | None = None,
    ) -> str:
        """Build a model-safe failure fact without external error text."""
        path = self._canonicalize_path(file_path)
        language = detect_language(path)
        key = self._transport_key(language, path) if language is not None else None
        facts = self._capture_failure_facts(
            key, phase=phase, error_type=error_type, protocol_error_code=protocol_error_code
        )
        return render_lsp_failure(facts, fallback_phase=phase, fallback_error_type=error_type)

    def _capture_failure_facts(
        self, key: TransportKey | None, *, phase: str, error_type: str,
        protocol_error_code: int | None = None,
    ) -> LspFailureFacts:
        """Freeze one causal failure without retaining paths or free-form text."""
        safe_phase = self._safe_fact(phase, "unknown")
        safe_error_type = self._safe_fact(error_type, "Error")
        try:
            status: LspTransportStatus | None = None
            client: LspClient | None = None
            if key is not None:
                with self._lock:
                    status = self._transport_statuses.get(key)
                    client = self._transports.get(key)
            view = self._transport_status_view(status) if status is not None else None
            stderr = view.stderr if view is not None else None
            status_failed = view is not None and view.state is LspTransportState.ERROR
            client_failure_reason = client.transport_failure_reason if client is not None else None
            client_failed = client_failure_reason is not None
            if client_failed and not status_failed and key is not None and status is not None:
                stderr_ref = self._retain_client_stderr(key, status.generation, client)
                stderr = self.stderr_reference(stderr_ref) if stderr_ref is not None else None
            if protocol_error_code is None and status_failed:
                protocol_error_code = view.protocol_error_code
            transport_error_type = (
                view.error_type if status_failed
                else self._runtime_failure_type(
                    client_failure_reason or "transport closed",
                    client.transport_failure_returncode if client is not None else None,
                )
                if client_failed else None
            )
            return LspFailureFacts(
                phase=safe_phase,
                error_type=safe_error_type,
                language=(
                    view.language if view is not None
                    else get_language_id_string(key[0]) if key is not None else None
                ),
                root_hash=(
                    view.root_hash if view is not None
                    else self._workspace_identifier(key[1]) if key is not None else None
                ),
                state=(
                    LspTransportState.ERROR.value if client_failed and not status_failed
                    else view.state.value if view is not None else None
                ),
                generation=view.generation if view is not None else None,
                launcher=view.launcher if view is not None else None,
                transport_error_phase=(
                    view.error_phase if status_failed else "runtime" if client_failed else None
                ),
                transport_error_type=transport_error_type,
                transport_observation_error_type=(
                    client.transport_failure_callback_error_type
                    if client_failed and client is not None else None
                ),
                protocol_error_code=protocol_error_code,
                return_code=(
                    view.return_code if status_failed
                    else client.transport_failure_returncode
                    if client_failed and client is not None else None
                ),
                retry_scheduled=(status_failed and view.retry_at_monotonic is not None),
                stderr_ref=stderr.ref if stderr is not None else None,
                stderr_bytes=stderr.total_bytes if stderr is not None else None,
                stderr_truncated=stderr.truncated if stderr is not None else False,
                stderr_finalized=stderr.finalized if stderr is not None else None,
                stderr_read_error_type=(stderr.read_error_type if stderr is not None else None),
                stderr_cleanup_operation=(stderr.cleanup_operation if stderr is not None else None),
                stderr_cleanup_error_type=(
                    stderr.cleanup_error_type if stderr is not None else None
                ),
                stderr_metadata_error_type=(
                    stderr.metadata_error_type if stderr is not None else None
                ),
            )
        except Exception as projection_error:
            logger.warning(
                "LSP failure snapshot failed: error_type=%s", type(projection_error).__name__
            )
            return LspFailureFacts(
                phase=safe_phase,
                error_type=safe_error_type,
                failure_projection_error_type=self._safe_fact(
                    type(projection_error).__name__, "Error"
                ),
            )

    def _freeze_failure(
        self, error: Exception, key: TransportKey | None, *, phase: str
    ) -> Exception:
        """Attach an immutable safe snapshot before crossing thread boundaries."""
        try:
            existing = getattr(error, "failure_facts", None)
        except Exception:
            existing = None
        if isinstance(existing, LspFailureFacts):
            return error
        try:
            code = getattr(error, "code", None)
        except Exception:
            code = None
        try:
            secondary_operation = getattr(error, "secondary_error_operation", None)
            secondary_error_type = getattr(error, "secondary_error_type", None)
        except Exception:
            secondary_operation = None
            secondary_error_type = None
        facts = self._capture_failure_facts(
            key, phase=phase, error_type=type(error).__name__,
            protocol_error_code=self._safe_protocol_error_code(code),
        )
        if isinstance(secondary_operation, str) or isinstance(secondary_error_type, str):
            facts = replace(
                facts,
                secondary_error_operation=(
                    self._safe_fact(secondary_operation, "cleanup")
                    if isinstance(secondary_operation, str) else None
                ),
                secondary_error_type=(
                    self._safe_fact(secondary_error_type, "Error")
                    if isinstance(secondary_error_type, str) else None
                ),
            )
        try:
            error.failure_facts = facts  # type: ignore[attr-defined]
            return error
        except Exception:
            fallback = LspClientError(
                render_lsp_failure(
                    facts, fallback_phase=phase, fallback_error_type=type(error).__name__
                )
            )
            fallback.failure_facts = facts
            return fallback

    def _diagnostic_failure_facts(
        self, error: Exception, key: TransportKey | None, *, phase: str
    ) -> LspFailureFacts:
        """Freeze the same safe facts used by active tools for diagnostics."""
        frozen = self._freeze_failure(error, key, phase=phase)
        facts = getattr(frozen, "failure_facts", None)
        if isinstance(facts, LspFailureFacts):
            return facts
        return self._capture_failure_facts(key, phase=phase, error_type=type(error).__name__)

    def transport_status_for_file(self, file_path: Path) -> LspTransportStatus | None:
        """Resolve a privileged raw slot, initially ``unstarted g0``."""
        path = self._canonicalize_path(file_path)
        language = detect_language(path)
        if not self._config.enabled or language is None:
            return None
        key = self._transport_key(language, path)
        return self._ensure_transport_status(key)

    def transport_state_history(self) -> tuple[LspTransportStatus, ...]:
        """Return privileged raw transition history, oldest first."""
        with self._lock:
            return tuple(self._transport_state_history)

    def health_check(self) -> LspHealthReport:
        """Explicitly probe PATH without changing lazy runtime availability."""
        from reuleauxcoder.extensions.lsp.registry import iter_supported_languages

        report = LspHealthReport()
        for lang in iter_supported_languages():
            cmd, args = self._resolve_command(lang)
            lookup_target = self._command_lookup_target(cmd, self._workspace_cwd)
            found = self._command_lookup(lookup_target) is not None

            lang_name = get_language_id_string(lang)
            details = f"launcher={self._launcher_name(cmd)} arg_count={len(args)}"
            report.languages.append((lang_name, found, details))
            report.total += 1
            if found:
                report.available += 1

        return report

    def configured_languages(self) -> tuple[str, ...]:
        """Return the declarative catalog without probing PATH or starting work."""
        from reuleauxcoder.extensions.lsp.registry import iter_supported_languages

        return tuple(get_language_id_string(language) for language in iter_supported_languages())

    def availability_metrics(self) -> dict[str, int]:
        """Return content-free counters for lazy command resolution."""
        with self._lock:
            return dict(self._availability_metrics)

    async def _observe_lsp_phase(
        self, name: str, operation: Awaitable[Any], *, transport_key: TransportKey | None,
        attributes: Mapping[str, PerformanceValue] | None = None,
    ) -> Any:
        """Await one operation and retain a bounded, content-free timing."""
        started_at = time.monotonic()
        status = "ok"
        details = dict(attributes or {})
        try:
            return await operation
        except BaseException as error:
            status = self._performance_status(error)
            details["error_type"] = type(error).__name__
            raise
        finally:
            self._record_lsp_performance(
                name, started_at=started_at, status=status,
                transport_key=transport_key, attributes=details,
            )

    def _record_lsp_performance(
        self, name: str, *, started_at: float, status: str = "ok",
        transport_key: TransportKey | None = None,
        attributes: Mapping[str, PerformanceValue] | None = None,
    ) -> None:
        monitor = self.performance_monitor
        if monitor is None:
            return
        try:
            details: dict[str, PerformanceValue] = {}
            if transport_key is not None:
                language, root = transport_key
                with self._lock:
                    transport_status = self._transport_statuses.get(transport_key)
                    respawn_count = self._re_spawn_counts.get(transport_key, 0)
                details.update({
                    "language": get_language_id_string(language),
                    "root_hash": self._workspace_identifier(root),
                    "transport_generation": (
                        transport_status.generation if transport_status is not None else 0
                    ),
                    "launcher": transport_status.launcher if transport_status is not None else None,
                    "respawn_count": respawn_count,
                })
            details.update(
                (key, value)
                for key, value in (attributes or {}).items()
                if key in _LSP_PERFORMANCE_ATTRIBUTE_KEYS
            )
            error_type = details.get("error_type")
            if isinstance(error_type, str):
                details["error_type"] = error_type[:64]
            monitor.record(
                "lsp", name, (time.monotonic() - started_at) * 1000,
                status=status, attributes=details,
            )
        except Exception as error:
            logger.warning("LSP performance sample failed: error_type=%s", type(error).__name__)

    @staticmethod
    def _performance_status(error: BaseException) -> str:
        if isinstance(error, (asyncio.CancelledError, LspRequestCancelled)):
            return "cancelled"
        if isinstance(error, (asyncio.TimeoutError, LspRequestTimedOut)):
            return "timeout"
        return "error"

    @staticmethod
    def _safe_fact(value: str, fallback: str) -> str:
        """Keep externally visible failure fields content-free and bounded."""
        safe = "".join(
            character
            for character in value
            if character.isascii() and (character.isalnum() or character in {"_", "-", "."})
        )[:64]
        return safe or fallback

    @staticmethod
    def _safe_protocol_error_code(value: object) -> int | None:
        if type(value) is int and -(2**31) <= value <= 2**31 - 1:
            return value
        return None

    def _retain_client_stderr(
        self, key: TransportKey, generation: int, client: LspClient
    ) -> str | None:
        try:
            capture = getattr(client, "stderr_capture", None)
        except Exception as error:
            logger.warning(
                "LSP stderr capture retention failed: error_type=%s", type(error).__name__
            )
            return None
        if not isinstance(capture, LspStderrCapture):
            return None
        owner = (key, generation, id(capture))
        with self._lock:
            ref = self._stderr_ref_by_owner.get(owner)
            if ref is not None and ref in self._stderr_records:
                return ref
            try:
                ref = f"lspstderr_{uuid.uuid4().hex}"
            except Exception as error:
                logger.warning(
                    "LSP stderr reference allocation failed: error_type=%s", type(error).__name__
                )
                return None
            self._stderr_records[ref] = _LspStderrRecord(
                ref=ref, transport_key=key, generation=generation,
                capture_id=id(capture), capture=capture,
            )
            self._stderr_ref_by_owner[owner] = ref
            while len(self._stderr_records) > MAX_LSP_STDERR_RECORDS:
                stale_ref = next(iter(self._stderr_records))
                stale = self._stderr_records.pop(stale_ref)
                stale_owner = (stale.transport_key, stale.generation, stale.capture_id)
                if self._stderr_ref_by_owner.get(stale_owner) == stale_ref:
                    self._stderr_ref_by_owner.pop(stale_owner, None)
            return ref

    @staticmethod
    def _record_client_cleanup_error(
        client: LspClient, operation: str, error: BaseException
    ) -> None:
        """Retain a secondary cleanup fault without masking the primary failure."""
        try:
            capture = getattr(client, "stderr_capture", None)
            if isinstance(capture, LspStderrCapture):
                capture.record_cleanup_error(operation, error)
        except Exception as observation_error:
            logger.warning(
                "LSP cleanup-failure observation failed: error_type=%s",
                type(observation_error).__name__,
            )

    @staticmethod
    def _stderr_reference_from_record(record: _LspStderrRecord) -> LspStderrReference:
        metadata = record.capture.metadata()
        return LspStderrReference(
            ref=record.ref,
            total_bytes=metadata.total_bytes,
            truncated=metadata.truncated,
            tail_available=metadata.tail_available,
            finalized=metadata.finalized,
            read_error_type=metadata.read_error_type,
            cleanup_operation=metadata.cleanup_operation,
            cleanup_error_type=metadata.cleanup_error_type,
        )

    def _transport_status_view(self, status: LspTransportStatus) -> LspTransportStatusView:
        key = (status.language, status.workspace_root)
        with self._lock:
            client = self._transports.get(key)
        client_failure_reason = client.transport_failure_reason if client is not None else None
        client_failed = (
            client_failure_reason is not None and status.state is not LspTransportState.ERROR
        )
        stderr_ref = status.stderr_ref
        if client_failed and stderr_ref is None and client is not None:
            stderr_ref = self._retain_client_stderr(key, status.generation, client)
        stderr = self.stderr_reference(stderr_ref) if stderr_ref is not None else None
        if stderr_ref is not None and stderr is None:
            stderr = LspStderrReference(
                ref=stderr_ref, total_bytes=0, truncated=False, tail_available=False,
                finalized=True, read_error_type="ReferenceExpired",
            )
        return LspTransportStatusView(
            language=get_language_id_string(status.language),
            root_hash=self._workspace_identifier(status.workspace_root),
            state=(LspTransportState.ERROR if client_failed else status.state),
            generation=status.generation,
            launcher=(
                self._safe_fact(status.launcher, "configured-launcher")
                if status.launcher is not None else None
            ),
            error_phase=(
                "runtime" if client_failed
                else self._safe_fact(status.error_phase, "unknown")
                if status.error_phase is not None else None
            ),
            error_type=(
                self._runtime_failure_type(
                    client_failure_reason or "transport closed",
                    client.transport_failure_returncode if client is not None else None,
                )
                if client_failed
                else self._safe_fact(status.error_type, "Error")
                if status.error_type is not None else None
            ),
            protocol_error_code=status.protocol_error_code,
            return_code=(
                client.transport_failure_returncode
                if client_failed and client is not None else status.return_code
            ),
            retry_at_monotonic=(None if client_failed else status.retry_at_monotonic),
            stderr=stderr,
        )

    @staticmethod
    def _request_kind(method: str) -> str:
        return _LSP_REQUEST_KINDS.get(method, "other")

    @staticmethod
    def _document_version(client: Any, file_path: Path) -> int | None:
        getter = getattr(client, "document_version", None)
        if not callable(getter):
            return None
        try:
            return int(getter(file_path))
        except Exception:
            return None

    def _record_queue_wait(
        self, work: ToolRequest | DiagnosticRequest, *,
        transport_key: TransportKey | None, status: str = "ok",
    ) -> None:
        attributes: dict[str, PerformanceValue] = {
            "work_kind": "tool" if isinstance(work, ToolRequest) else "diagnostics",
            "depth": work.queue_depth,
        }
        if isinstance(work, ToolRequest):
            attributes["request_kind"] = self._request_kind(work.method)
        else:
            attributes["document_committed"] = work.document_committed
        self._record_lsp_performance(
            "queue_wait", started_at=work.enqueued_at, status=status,
            transport_key=transport_key, attributes=attributes,
        )

    def _ensure_transport_status(self, key: TransportKey) -> LspTransportStatus:
        with self._lock:
            return self._ensure_transport_status_locked(key)

    def _ensure_transport_status_locked(self, key: TransportKey) -> LspTransportStatus:
        status = self._transport_statuses.get(key)
        if status is not None:
            return status
        return self._record_transport_status_locked(
            key, state=LspTransportState.UNSTARTED, generation=0
        )

    def _begin_transport_attempt(self, key: TransportKey, command: str) -> int:
        """Advance one slot generation and enter resolving atomically."""
        with self._lock:
            current = self._ensure_transport_status_locked(key)
            generation = current.generation + 1
            self._document_sync_stamps = {
                document_key: stamp
                for document_key, stamp in self._document_sync_stamps.items()
                if document_key[0] != key
            }
            self._record_transport_status_locked(
                key, state=LspTransportState.RESOLVING, generation=generation,
                launcher=self._launcher_name(command),
            )
            return generation

    def _transition_transport(
        self, key: TransportKey, generation: int, state: LspTransportState, *,
        command: str | None = None,
        error_type: str | None = None, error_phase: str | None = None,
        protocol_error_code: int | None = None, return_code: int | None = None,
        stderr_ref: str | None = None, retry_at: float | None = None,
    ) -> bool:
        """CAS one transition; stale generation completions are rejected."""
        protocol_error_code = self._safe_protocol_error_code(protocol_error_code)
        with self._lock:
            current = self._ensure_transport_status_locked(key)
            if current.generation != generation:
                return False
            launcher = self._launcher_name(command) if command is not None else current.launcher
            if state is not LspTransportState.ERROR:
                error_type = None
                error_phase = None
                protocol_error_code = None
                return_code = None
                stderr_ref = None
                retry_at = None
            elif stderr_ref is None:
                # Reclassification within one failed generation must not lose
                # the only correlation to that process's bounded stderr.
                stderr_ref = current.stderr_ref
            if (
                current.state is state
                and current.launcher == launcher
                and current.error_type == error_type
                and current.error_phase == error_phase
                and current.protocol_error_code == protocol_error_code
                and current.return_code == return_code
                and current.stderr_ref == stderr_ref
                and current.retry_at_monotonic == retry_at
            ):
                return True
            self._record_transport_status_locked(
                key, state=state, generation=generation, launcher=launcher,
                error_type=error_type, error_phase=error_phase,
                protocol_error_code=protocol_error_code, return_code=return_code,
                stderr_ref=stderr_ref, retry_at=retry_at,
            )
            return True

    def _record_transport_status_locked(
        self, key: TransportKey, *, state: LspTransportState, generation: int,
        launcher: str | None = None,
        error_type: str | None = None, error_phase: str | None = None,
        protocol_error_code: int | None = None, return_code: int | None = None,
        stderr_ref: str | None = None, retry_at: float | None = None,
    ) -> LspTransportStatus:
        self._next_transport_state_sequence += 1
        status = LspTransportStatus(
            language=key[0], workspace_root=key[1],
            state=state, generation=generation,
            sequence=self._next_transport_state_sequence,
            updated_at_monotonic=self._transport_state_clock(),
            launcher=launcher,
            error_type=error_type, error_phase=error_phase,
            protocol_error_code=protocol_error_code, return_code=return_code,
            stderr_ref=stderr_ref, retry_at_monotonic=retry_at,
        )
        self._transport_statuses[key] = status
        self._transport_state_history.append(status)
        return status

    @staticmethod
    def _describe_transport_status(status: LspTransportStatusView) -> str:
        description = (
            f"{status.language}:root={status.root_hash}:g{status.generation}:{status.state.value}"
        )
        if status.launcher:
            description += f":launcher={status.launcher}"
        if status.error_phase:
            description += f":phase={status.error_phase}"
        if status.error_type:
            description += f":error={status.error_type}"
        if status.protocol_error_code is not None:
            description += f":protocol_code={status.protocol_error_code}"
        if status.return_code is not None:
            description += f":return_code={status.return_code}"
        if status.retry_at_monotonic is not None:
            description += ":retry_scheduled=true"
        if status.stderr is not None:
            description += (
                f":stderr={status.stderr.ref}"
                f":stderr_bytes={status.stderr.total_bytes}"
                f":stderr_truncated={str(status.stderr.truncated).lower()}"
            )
            if status.stderr.finalized is False:
                description += ":stderr_pending=true"
            elif status.stderr.finalized is None:
                description += ":stderr_finalized=unknown"
            if status.stderr.read_error_type is not None:
                description += f":stderr_read_error={status.stderr.read_error_type}"
            if status.stderr.cleanup_operation is not None:
                description += f":stderr_cleanup={status.stderr.cleanup_operation}"
            if status.stderr.cleanup_error_type is not None:
                description += f":stderr_cleanup_error={status.stderr.cleanup_error_type}"
            if status.stderr.metadata_error_type is not None:
                description += f":stderr_metadata_error={status.stderr.metadata_error_type}"
        return description
