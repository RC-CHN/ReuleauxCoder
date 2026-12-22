"""Workspace-scoped LSP facade, worker lifecycle and synchronous tool bridge."""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import os
import shutil
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import Any

from reuleauxcoder.domain.cancellation import CancellationSignal
from reuleauxcoder.domain.runtime.events import (
    DiagnosticsCleared as DiagnosticsCleared,
    DiagnosticsPublished as DiagnosticsPublished,
    RuntimeDiagnostic as RuntimeDiagnostic,
    RuntimeEvent,
)
from reuleauxcoder.domain.runtime.performance import (
    PerformanceValue,
    RuntimePerformanceMonitor,
)
from reuleauxcoder.extensions.lsp.client import (
    LspClient,
    LspClientError,
    LspFailureFacts as LspFailureFacts,
    LspRequestCancelled,
    LspRequestTimedOut,
    LspServerError as LspServerError,
    LspServerUnavailable,
    LspStderrCapture as LspStderrCapture,
    render_lsp_failure as render_lsp_failure,
)
from reuleauxcoder.extensions.lsp.config import LspConfig
from reuleauxcoder.extensions.lsp.diagnostic_outcomes import (
    DiagnosticOutcome,
    DiagnosticOutcomeStatus,
)
from reuleauxcoder.extensions.lsp.diagnostics import (
    DiagnosticBatch,
    DiagnosticBlock as DiagnosticBlock,
    DiagnosticRoute as DiagnosticRoute,
    DiagnosticRouteFilter as DiagnosticRouteFilter,
)
from reuleauxcoder.extensions.lsp.diagnostics_store import DiagnosticsStoreMixin
from reuleauxcoder.extensions.lsp.documents import DocumentReader, _DocumentStamp
from reuleauxcoder.extensions.lsp.registry import (
    LanguageId,
    LspServerLaunch as LspServerLaunch,
    detect_language,
    get_language_id_string,
    get_server_command as get_server_command,
    resolve_server_launch as resolve_server_launch,
    resolve_workspace_root as resolve_workspace_root,
)
from reuleauxcoder.extensions.lsp.status import (
    DIAGNOSTIC_BATCH_TTL_SECONDS as DIAGNOSTIC_BATCH_TTL_SECONDS,
    MAX_LSP_STDERR_RECORDS as MAX_LSP_STDERR_RECORDS,
    MAX_PENDING_DIAGNOSTIC_BATCHES_PER_OWNER as MAX_PENDING_DIAGNOSTIC_BATCHES_PER_OWNER,
    MAX_RESPWANS as MAX_RESPWANS,
    MAX_TRANSPORT_STATE_HISTORY,
    MISSING_COMMAND_TTL_SECONDS as MISSING_COMMAND_TTL_SECONDS,
    SPAWN_TIMEOUT as SPAWN_TIMEOUT,
    WORKER_SHUTDOWN_TIMEOUT,
    _INTERNAL_RESTART_METHOD,
    _TOOL_REQUEST_POLL_INTERVAL,
    _WORKER_WAKEUP_FALLBACK_INTERVAL,
    _ActiveWork,
    _LspStderrRecord,
    AvailabilityCacheKey,
    DiagnosticOwnerKey as DiagnosticOwnerKey,
    DiagnosticRequest,
    LspHealthReport as LspHealthReport,
    LspRestartResult,
    LspStatusSnapshot as LspStatusSnapshot,
    LspStatusTransportSnapshot as LspStatusTransportSnapshot,
    LspStderrReference as LspStderrReference,
    LspTransportState as LspTransportState,
    LspTransportStatus,
    LspTransportStatusView as LspTransportStatusView,
    ToolRequest,
    TransportKey,
    logger,
)
from reuleauxcoder.extensions.lsp.transport_pool import TransportPoolMixin


# The pool supplies the store's abstract server hooks. Both mixins operate
# on this one instance so worker callbacks always see the same locks and queues.
class LspManager(TransportPoolMixin, DiagnosticsStoreMixin):
    """Workspace-scoped coordinator for LSP server interactions.

    All LSP I/O (subprocess stdin/stdout) passes through one background
    event loop. Work is serialized per transport while independent language
    and workspace transports may run concurrently.
    """

    _read_file_content = staticmethod(DocumentReader._read_file_content)
    _document_stamp = staticmethod(DocumentReader._document_stamp)
    _close_document_handle = staticmethod(DocumentReader._close_document_handle)

    def __init__(
        self,
        config: LspConfig,
        workspace_cwd: Path,
        *,
        ui_bus: Any = None,
        runtime_event_sink: Callable[[RuntimeEvent], None] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._config = config
        self._workspace_cwd = workspace_cwd
        self._env = dict(env) if env is not None else None
        self.ui_bus = ui_bus
        self._runtime_event_sink = runtime_event_sink
        self.performance_monitor: RuntimePerformanceMonitor | None = None

        # Per-language/workspace state. One language server must never index
        # files from an unrelated workspace root.
        self._transports: dict[TransportKey, LspClient] = {}
        self._workspace_roots: dict[TransportKey, Path] = {}
        self._transport_statuses: dict[TransportKey, LspTransportStatus] = {}
        self._transport_state_history: deque[LspTransportStatus] = deque(
            maxlen=MAX_TRANSPORT_STATE_HISTORY
        )
        self._stderr_records: dict[str, _LspStderrRecord] = {}
        self._stderr_ref_by_owner: dict[tuple[TransportKey, int, int], str] = {}
        self._next_transport_state_sequence = 0
        self._transport_state_clock: Callable[[], float] = time.monotonic
        self._availability: dict[LanguageId, bool] = {}
        self._negative_availability_until: dict[AvailabilityCacheKey, float] = {}
        self._availability_clock: Callable[[], float] = time.monotonic
        if self._env is not None and self._env.get("PATH"):
            path_value = self._env["PATH"]

            def _lookup(command: str) -> str | None:
                return shutil.which(command, path=path_value)

            self._command_lookup: Callable[[str], str | None] = _lookup
        else:
            self._command_lookup = shutil.which
        self._availability_metrics: dict[str, int] = {
            "lookups": 0,
            "available": 0,
            "unavailable": 0,
            "negative_cache_hits": 0,
        }
        self._re_spawn_counts: dict[TransportKey, int] = {}
        self._document_sync_stamps: dict[tuple[TransportKey, Path], _DocumentStamp] = {}

        # Queues
        self._diagnostics_queue: list[DiagnosticRequest] = []
        self._tool_queue: list[ToolRequest] = []
        self._next_work_sequence = 0

        # Routed results.  Clean publishes are retained as empty batches until
        # the owning consumer acknowledges them.  Non-published terminal
        # outcomes live separately: a timeout/failure must remain visible but
        # must never clear or replace the last published document state.
        self._diagnostic_batches: dict[str, DiagnosticBatch] = {}
        self._diagnostic_failure_outcomes: dict[str, DiagnosticOutcome] = {}
        self._pending_diagnostic_requests: set[str] = set()
        self._acknowledged_batches: dict[str, str] = {}
        self._latest_diagnostic_sequence: dict[
            tuple[str | None, int | None, str | None, Path], int
        ] = {}
        self._session_generations: dict[str, int] = {}
        self._next_diagnostic_sequence = 0
        self._diagnostic_clock: Callable[[], float] = time.time
        self._diagnostic_batch_metrics: dict[str, int] = {
            "carried_forward": 0,
            "expired": 0,
            "overwritten": 0,
            "capacity_evicted": 0,
            "stale_discarded": 0,
            **{f"outcome_{status.value}": 0 for status in DiagnosticOutcomeStatus},
        }

        # Lock (RLock for reentrancy in health_check)
        self._lock: threading.RLock = threading.RLock()
        self._diagnostic_results_changed = threading.Condition(self._lock)
        self._shutdown_lock = threading.Lock()

        # Worker thread
        self._worker_thread: threading.Thread | None = None
        self._accepting_work = False
        self._closed = False
        self._stop_event = threading.Event()
        self._abort_current = False  # set during shutdown to skip in-flight work

        # Worker event loop reference (set once worker starts)
        self._worker_loop: asyncio.AbstractEventLoop | None = None
        self._worker_wakeup: asyncio.Event | None = None
        self._active_work: dict[TransportKey | None, _ActiveWork] = {}
        self._shutdown_deadline_at: float | None = None
        self._last_shutdown_completed = True

    # === Properties ===

    @property
    def config(self) -> LspConfig:
        return self._config

    @property
    def enabled(self) -> bool:
        return self._config.enabled

    @staticmethod
    def _workspace_identifier(root: Path) -> str:
        return hashlib.sha256(os.fsencode(root)).hexdigest()[:12]

    def start_worker(self) -> None:
        """Start the background worker thread (idempotent)."""
        if self._worker_thread is not None:
            return

        with self._lock:
            if self._worker_thread is not None or self._closed:
                return
            self._stop_event.clear()
            self._abort_current = False
            self._shutdown_deadline_at = None
            self._last_shutdown_completed = True
            self._accepting_work = True
            self._worker_thread = threading.Thread(
                target=self._worker_entry,
                name="lsp-worker",
                daemon=True,
            )
            self._worker_thread.start()
            logger.info("LSP worker thread started")

    def shutdown_all(self, *, timeout: float = WORKER_SHUTDOWN_TIMEOUT) -> bool:
        """Stop all LSP work within one deadline and report actual completion."""
        if timeout <= 0:
            raise ValueError("LSP shutdown timeout must be positive")
        deadline_at = time.monotonic() + timeout
        if not self._shutdown_lock.acquire(
            timeout=max(0.0, deadline_at - time.monotonic())
        ):
            return False
        try:
            return self._shutdown_all_locked(deadline_at=deadline_at)
        finally:
            self._shutdown_lock.release()

    def _shutdown_all_locked(self, *, deadline_at: float) -> bool:
        """Serialize shutdown ownership across callers."""
        logger.info("Shutting down LSP manager")
        had_worker = self._worker_thread is not None
        with self._lock:
            self._closed = True
            self._accepting_work = False
            self._shutdown_deadline_at = deadline_at
            self._abort_current = True
            self._stop_event.set()
            worker_loop = self._worker_loop
            active_work = tuple(self._active_work.values())
            for active in active_work:
                if active.kind == "tool":
                    request = active.item
                    assert isinstance(request, ToolRequest)
                    self._try_set_future_exception(
                        request.future,
                        self._freeze_failure(
                            LspClientError("LSP manager shutting down"),
                            request.transport_key,
                            phase=request.phase,
                        ),
                    )
            for request in self._tool_queue:
                self._try_set_future_exception(
                    request.future,
                    self._freeze_failure(
                        LspClientError("LSP manager shutting down"),
                        request.transport_key,
                        phase=request.phase,
                    ),
                )
            self._tool_queue.clear()
            for request in self._diagnostics_queue:
                self._complete_diagnostic_request_locked(
                    request,
                    status=DiagnosticOutcomeStatus.CANCELLED,
                    failure=self._diagnostic_failure_facts(
                        LspRequestCancelled("LSP manager shutting down"),
                        request.transport_key,
                        phase="shutdown",
                    ),
                )
            self._diagnostics_queue.clear()
            self._diagnostic_batches.clear()
            self._acknowledged_batches.clear()
            self._latest_diagnostic_sequence.clear()
            self._session_generations.clear()

        self._wake_worker()

        active_tasks = tuple(active.task for active in active_work)
        if worker_loop is not None and active_tasks:
            with suppress(RuntimeError):
                worker_loop.call_soon_threadsafe(
                    self._cancel_tasks_once,
                    active_tasks,
                )

        if self._worker_thread is not None:
            self._worker_thread.join(timeout=max(0.0, deadline_at - time.monotonic()))
            if self._worker_thread.is_alive():
                logger.warning("LSP worker thread did not join in time")
            else:
                self._worker_thread = None

        # Fallback for legacy/test-created clients when no worker is alive.
        # Runtime clients are created and closed by the worker event loop.
        if not had_worker and self._worker_thread is None and self._transports:
            try:
                self._last_shutdown_completed = asyncio.run(
                    self._shutdown_clients_async(deadline_at=deadline_at)
                )
            except Exception as error:
                self._last_shutdown_completed = False
                logger.warning(
                    "LSP fallback shutdown failed: error_type=%s",
                    type(error).__name__,
                )
        return (
            self._worker_thread is None
            and not self._transports
            and self._last_shutdown_completed
        )

    # === Active Tools (synchronous bridge) ===

    def send_request_sync(
        self,
        file_path: Path,
        method: str,
        params: dict[str, Any],
        timeout: float = 10.0,
        cancellation: CancellationSignal | None = None,
    ) -> Any:
        """Send a synchronous LSP request via the worker thread.

        Blocks the main thread until the worker resolves the future.
        The worker handles document sync (didOpen/didChange) before
        the actual LSP query.

        Raises LspClientError on timeout or server error.
        """
        return self._run_request_sync(
            file_path,
            method,
            params,
            timeout=timeout,
            cancellation=cancellation,
            needs_sync=True,
        )

    def restart_transport_sync(
        self,
        file_path: Path,
        *,
        timeout: float = 10.0,
        cancellation: CancellationSignal | None = None,
    ) -> LspRestartResult:
        """Serialize a file transport restart with its normal work queue."""
        result = self._run_request_sync(
            file_path,
            _INTERNAL_RESTART_METHOD,
            {},
            timeout=timeout,
            cancellation=cancellation,
            needs_sync=False,
        )
        if not isinstance(result, LspRestartResult):
            raise TypeError("LSP restart returned an invalid result")
        return result

    def _run_request_sync(
        self,
        file_path: Path,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float,
        cancellation: CancellationSignal | None,
        needs_sync: bool,
    ) -> Any:
        """Submit one synchronous worker request under a caller-owned deadline."""
        if timeout <= 0:
            raise ValueError("LSP request timeout must be positive")
        path = self._canonicalize_path(file_path)
        lang = detect_language(path)
        if lang is None:
            raise LspClientError(f"No LSP support for file type: {path.suffix}")
        key = self._transport_key(lang, path)
        if cancellation is not None and cancellation.is_set():
            raise self._freeze_failure(
                LspRequestCancelled(f"LSP request '{method}' was cancelled"),
                key,
                phase="queue",
            )

        deadline_at = time.monotonic() + timeout
        # Start worker if not already running.  The worker owns LSP subprocesses,
        # so it also handles lazy spawn before executing the request.
        self.start_worker()

        # Enqueue the request — worker handles spawn + sync + query
        future: concurrent.futures.Future[Any] = concurrent.futures.Future()
        req = ToolRequest(
            file_path=path,
            language_id=lang,
            method=method,
            params=params,
            future=future,
            timeout_seconds=timeout,
            deadline_at=deadline_at,
            needs_sync=needs_sync,
            transport_key=key,
        )

        with self._lock:
            if not self._accepting_work or self._stop_event.is_set():
                raise self._freeze_failure(
                    LspClientError("LSP manager shutting down"),
                    key,
                    phase="queue",
                )
            self._next_work_sequence += 1
            req.enqueue_sequence = self._next_work_sequence
            self._tool_queue.append(req)
            req.queue_depth = len(self._tool_queue) + len(self._diagnostics_queue)

        self._wake_worker()

        while True:
            remaining = deadline_at - time.monotonic()
            try:
                return future.result(
                    timeout=max(0.0, min(_TOOL_REQUEST_POLL_INTERVAL, remaining))
                )
            except concurrent.futures.TimeoutError:
                # A result settled at an interrupt boundary always wins.
                if future.done():
                    return future.result()

            if cancellation is not None and cancellation.is_set():
                if not self._abandon_tool_request(req, status="cancelled"):
                    return future.result()
                raise self._freeze_failure(
                    LspRequestCancelled(f"LSP request '{method}' was cancelled"),
                    key,
                    phase=req.phase,
                )
            if time.monotonic() >= deadline_at:
                if not self._abandon_tool_request(req, status="timeout"):
                    return future.result()
                raise self._timeout_error(req)

    # === Internal: Worker Thread ===

    def _worker_entry(self) -> None:
        """Entry point for the worker thread."""
        asyncio.run(self._async_worker_main())

    async def _async_worker_main(self) -> None:
        """Dispatch one active work item per transport on the worker loop."""
        worker_loop = asyncio.get_running_loop()
        wakeup = asyncio.Event()
        with self._lock:
            self._worker_loop = worker_loop
            self._worker_wakeup = wakeup

        try:
            while not self._stop_event.is_set():
                if self._dispatch_next_work():
                    continue
                wakeup.clear()
                if self._dispatch_next_work():
                    continue
                if self._stop_event.is_set():
                    break
                # ``call_soon_threadsafe`` normally wakes the selector
                # immediately.  Some restricted runtimes deny writes to
                # asyncio's internal socketpair, so keep a short bounded
                # fallback rather than leaving queued work asleep forever.
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(
                        wakeup.wait(),
                        timeout=_WORKER_WAKEUP_FALLBACK_INTERVAL,
                    )
        finally:
            with self._lock:
                self._accepting_work = False
                active_work = tuple(self._active_work.values())
                for active in active_work:
                    if active.kind == "tool":
                        request = active.item
                        assert isinstance(request, ToolRequest)
                        self._try_set_future_exception(
                            request.future,
                            self._freeze_failure(
                                LspClientError("LSP worker stopped"),
                                request.transport_key,
                                phase=request.phase,
                            ),
                        )
                for request in self._tool_queue:
                    self._try_set_future_exception(
                        request.future,
                        self._freeze_failure(
                            LspClientError("LSP worker stopped"),
                            request.transport_key,
                            phase=request.phase,
                        ),
                    )
                self._tool_queue.clear()
                for request in self._diagnostics_queue:
                    self._complete_diagnostic_request_locked(
                        request,
                        status=DiagnosticOutcomeStatus.CANCELLED,
                        failure=self._diagnostic_failure_facts(
                            LspRequestCancelled("LSP worker stopped"),
                            request.transport_key,
                            phase="shutdown",
                        ),
                    )
                self._diagnostics_queue.clear()
            active_tasks = tuple(active.task for active in active_work)
            self._cancel_tasks_once(active_tasks)
            if active_tasks:
                await asyncio.gather(*active_tasks, return_exceptions=True)
            with self._lock:
                self._active_work.clear()
            try:
                self._last_shutdown_completed = await self._shutdown_clients_async(
                    deadline_at=self._shutdown_deadline_at
                    or time.monotonic() + WORKER_SHUTDOWN_TIMEOUT
                )
            except Exception as error:
                self._last_shutdown_completed = False
                logger.warning(
                    "LSP worker shutdown failed: error_type=%s",
                    type(error).__name__,
                )
            with self._lock:
                self._worker_loop = None
                self._worker_wakeup = None
            logger.info("LSP worker loop exited")

    def _dispatch_next_work(self) -> bool:
        """Atomically claim, create, and register one runnable work item."""
        with self._lock:
            if not self._accepting_work or self._stop_event.is_set():
                return False
            kind, work, transport_key = self._pop_next_work()
            if kind is None:
                return False
            if kind == "tool":
                work_coro = self._handle_tool_request(
                    work,
                    transport_key=transport_key,
                )
            else:
                work_coro = self._handle_diagnostics_request(
                    work,
                    transport_key=transport_key,
                )
            work_task = asyncio.create_task(work_coro)
            self._active_work[transport_key] = _ActiveWork(
                kind=kind,
                item=work,
                task=work_task,
            )
            work_task.add_done_callback(partial(self._work_task_done, transport_key))
            return True

    def _pop_next_work(
        self,
    ) -> tuple[str | None, Any, TransportKey | None]:
        """Pop the oldest runnable item across both ingress queues."""
        with self._lock:
            candidates: list[tuple[int, int, int, str, TransportKey | None]] = []
            for kind_rank, (kind, queue) in enumerate(
                (("tool", self._tool_queue), ("diagnostics", self._diagnostics_queue))
            ):
                for index, work in enumerate(queue):
                    transport_key = self._work_transport_key(kind, work)
                    if transport_key in self._active_work:
                        continue
                    candidates.append(
                        (
                            work.enqueue_sequence,
                            kind_rank,
                            index,
                            kind,
                            transport_key,
                        )
                    )
            if candidates:
                _, _, index, kind, transport_key = min(candidates)
                queue = self._tool_queue if kind == "tool" else self._diagnostics_queue
                return kind, queue.pop(index), transport_key
        return None, None, None

    def _work_transport_key(
        self,
        kind: str,
        work: ToolRequest | DiagnosticRequest,
    ) -> TransportKey | None:
        if work.transport_key is not None:
            return work.transport_key
        if kind == "tool":
            return self._transport_key(work.language_id, work.file_path)
        language = detect_language(work.route.file_path)
        if language is None:
            return None
        return self._transport_key(language, work.route.file_path)

    @staticmethod
    def _cancel_tasks_once(tasks: tuple[asyncio.Task[None], ...]) -> None:
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()

    def _work_task_done(
        self,
        transport_key: TransportKey | None,
        task: asyncio.Task[None],
    ) -> None:
        with self._lock:
            active = self._active_work.get(transport_key)
            if active is not None and active.task is task:
                self._active_work.pop(transport_key, None)
            wakeup = self._worker_wakeup
        if wakeup is not None:
            wakeup.set()
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.error(
                "Unhandled LSP worker task error: error_type=%s",
                type(error).__name__,
            )

    def _wake_worker(self) -> None:
        with self._lock:
            worker_loop = self._worker_loop
            wakeup = self._worker_wakeup
        if worker_loop is not None and wakeup is not None:
            with suppress(RuntimeError):
                worker_loop.call_soon_threadsafe(wakeup.set)

    async def _handle_tool_request(
        self,
        req: ToolRequest,
        *,
        transport_key: TransportKey | None = None,
    ) -> None:
        """Process a synchronous active-tool request."""
        key = (
            transport_key
            or req.transport_key
            or self._transport_key(req.language_id, req.file_path)
        )
        total_status = "ok"
        total_attributes: dict[str, PerformanceValue] = {
            "work_kind": "tool",
            "request_kind": self._request_kind(req.method),
        }
        self._record_queue_wait(
            req,
            transport_key=key,
            status=req.abandonment_status
            or ("cancelled" if req.future.cancelled() else "ok"),
        )
        if req.future.cancelled():
            total_attributes["outcome"] = (
                "deadline_exhausted"
                if req.abandonment_status == "timeout"
                else "caller_abandoned"
            )
            self._record_lsp_performance(
                "total",
                started_at=req.enqueued_at,
                status=req.abandonment_status or "cancelled",
                transport_key=key,
                attributes=total_attributes,
            )
            return
        operation = asyncio.create_task(
            self._execute_tool_request(req, transport_key=transport_key)
        )
        try:
            while not operation.done():
                if req.future.cancelled():
                    total_status = req.abandonment_status or "cancelled"
                    total_attributes["outcome"] = (
                        "deadline_exhausted"
                        if req.abandonment_status == "timeout"
                        else "caller_abandoned"
                    )
                    return
                if self._abort_current:
                    raise self._freeze_failure(
                        LspClientError("LSP manager shutting down"),
                        key,
                        phase=req.phase,
                    )
                remaining = req.deadline_at - time.monotonic()
                if remaining <= 0:
                    raise self._timeout_error(req)
                await asyncio.wait(
                    {operation},
                    timeout=min(_TOOL_REQUEST_POLL_INTERVAL, remaining),
                )

            result = await operation
            if not self._try_set_future_result(req.future, result):
                total_status = req.abandonment_status or "cancelled"
                total_attributes["outcome"] = "late_completion"
        except asyncio.CancelledError:
            total_status = req.abandonment_status or "cancelled"
            if req.abandonment_status is not None:
                total_attributes["outcome"] = (
                    "deadline_exhausted"
                    if req.abandonment_status == "timeout"
                    else "caller_abandoned"
                )
            self._try_set_future_exception(
                req.future,
                self._freeze_failure(
                    LspRequestCancelled("LSP request cancelled"),
                    key,
                    phase=req.phase,
                ),
            )
        except Exception as e:
            total_status = self._performance_status(e)
            total_attributes["error_type"] = type(e).__name__
            if isinstance(e, LspRequestTimedOut):
                total_attributes["outcome"] = "deadline_exhausted"
            self._try_set_future_exception(
                req.future,
                self._freeze_failure(e, key, phase=req.phase),
            )
        finally:
            await self._cancel_and_wait_task(operation)
            self._record_lsp_performance(
                "total",
                started_at=req.enqueued_at,
                status=total_status,
                transport_key=key,
                attributes=total_attributes,
            )

    async def _execute_tool_request(
        self,
        req: ToolRequest,
        *,
        transport_key: TransportKey | None = None,
    ) -> Any:
        """Run start, document sync and query under one caller-owned deadline."""
        key = (
            transport_key
            or req.transport_key
            or self._transport_key(req.language_id, req.file_path)
        )
        if req.method == _INTERNAL_RESTART_METHOD:
            req.phase = "restart_shutdown"
            return await self._restart_transport_async(req, key)

        req.phase = "availability"
        try:
            server = await self._get_or_create_server(
                req.language_id,
                req.file_path,
                transport_key=key,
            )
        except Exception as error:
            frozen = self._freeze_failure(error, key, phase=req.phase)
            if frozen is error:
                raise
            raise frozen from error

        if server is None:
            raise self._freeze_failure(
                LspServerUnavailable("LSP server unavailable"),
                key,
                phase=req.phase,
            )

        # Document sync before query (if needed)
        if req.needs_sync:
            req.phase = "document_sync"
            sync_started_at = time.monotonic()
            sync_status = "skipped"
            sync_attributes: dict[str, PerformanceValue] = {
                "work_kind": "tool",
                "sync_kind": "unchanged",
                "request_kind": self._request_kind(req.method),
            }
            try:
                document_key = (key, req.file_path)
                with self._lock:
                    last_stamp = self._document_sync_stamps.get(document_key)
                snapshot = self._load_document_for_sync(
                    req.file_path,
                    last_stamp=last_stamp,
                    force=False,
                )
                if snapshot is not None:
                    sync_kind = "open" if last_stamp is None else "change"
                    sync_attributes["sync_kind"] = sync_kind
                    if last_stamp is None:
                        await server.did_open(req.file_path, snapshot.content)
                    else:
                        await server.did_change(req.file_path, snapshot.content)
                    with self._lock:
                        self._document_sync_stamps[document_key] = snapshot.stamp
                    sync_attributes["document_version"] = self._document_version(
                        server,
                        req.file_path,
                    )
                    sync_status = "ok"
            except Exception as e:
                sync_status = self._performance_status(e)
                sync_attributes["error_type"] = type(e).__name__
                logger.warning(
                    "LSP tool document sync failed: language=%s error_type=%s",
                    get_language_id_string(req.language_id),
                    type(e).__name__,
                )
                frozen = self._freeze_failure(e, key, phase=req.phase)
                if frozen is e:
                    raise
                raise frozen from e
            except BaseException as error:
                sync_status = self._performance_status(error)
                sync_attributes["error_type"] = type(error).__name__
                raise
            finally:
                self._record_lsp_performance(
                    "document_sync",
                    started_at=sync_started_at,
                    status=sync_status,
                    transport_key=key,
                    attributes=sync_attributes,
                )

        req.phase = "request"
        if self._abort_current:
            raise self._freeze_failure(
                LspClientError("LSP manager shutting down"),
                key,
                phase=req.phase,
            )
        remaining = req.deadline_at - time.monotonic()
        if remaining <= 0:
            raise self._timeout_error(req)
        try:
            return await self._observe_lsp_phase(
                "request",
                server.send_request(req.method, req.params, timeout=remaining),
                transport_key=key,
                attributes={
                    "request_kind": self._request_kind(req.method),
                    "document_version": self._document_version(server, req.file_path),
                },
            )
        except Exception as error:
            frozen = self._freeze_failure(error, key, phase=req.phase)
            if frozen is error:
                raise
            raise frozen from error

    def _timeout_error(self, req: ToolRequest) -> Exception:
        error = LspRequestTimedOut(
            f"LSP request '{req.method}' timed out after {req.timeout_seconds:g}s total"
        )
        key = req.transport_key or self._transport_key(
            req.language_id,
            req.file_path,
        )
        return self._freeze_failure(error, key, phase=req.phase)

    @staticmethod
    def _try_set_future_result(
        future: concurrent.futures.Future[Any], result: Any
    ) -> bool:
        try:
            future.set_result(result)
        except concurrent.futures.InvalidStateError:
            return False
        return True

    @staticmethod
    def _try_set_future_exception(
        future: concurrent.futures.Future[Any], error: BaseException
    ) -> bool:
        try:
            future.set_exception(error)
        except concurrent.futures.InvalidStateError:
            return False
        return True

    @staticmethod
    async def _cancel_and_wait_task(task: asyncio.Task[Any]) -> None:
        """Cancel one child operation and shield its cleanup from outer cancel."""
        if not task.done() and not task.cancelling():
            task.cancel()
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if task.done():
                    break
            except Exception:
                break
        if task.done():
            with suppress(asyncio.CancelledError, Exception):
                task.result()

    def _abandon_tool_request(self, req: ToolRequest, *, status: str) -> bool:
        with self._lock:
            req.abandonment_status = status
            if not req.future.cancel():
                req.abandonment_status = None
                return False
            queued = any(item is req for item in self._tool_queue)
            self._tool_queue = [item for item in self._tool_queue if item is not req]
        if queued:
            key = req.transport_key or self._transport_key(
                req.language_id,
                req.file_path,
            )
            self._record_queue_wait(req, transport_key=key, status=status)
            self._record_lsp_performance(
                "total",
                started_at=req.enqueued_at,
                status=status,
                transport_key=key,
                attributes={
                    "work_kind": "tool",
                    "request_kind": self._request_kind(req.method),
                    "outcome": (
                        "deadline_exhausted"
                        if status == "timeout"
                        else "caller_abandoned"
                    ),
                },
            )
        return True
