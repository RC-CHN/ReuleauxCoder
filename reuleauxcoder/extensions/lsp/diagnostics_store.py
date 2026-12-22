"""Owner-scoped LSP diagnostics, from enqueue through delivery and acknowledgement."""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from abc import abstractmethod
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from reuleauxcoder.domain.cancellation import CancellationSignal
from reuleauxcoder.domain.runtime.events import (
    DiagnosticsCleared,
    DiagnosticsPublished,
    RuntimeDiagnostic,
    RuntimeEvent,
)
from reuleauxcoder.domain.runtime.performance import PerformanceValue
from reuleauxcoder.extensions.lsp.client import (
    LspClient,
    LspClientError,
    LspFailureFacts,
    LspRequestCancelled,
    LspRequestTimedOut,
    LspServerUnavailable,
)
from reuleauxcoder.extensions.lsp.diagnostic_outcomes import (
    DiagnosticOutcome,
    DiagnosticOutcomeStatus,
)
from reuleauxcoder.extensions.lsp.diagnostics import (
    DiagnosticBatch,
    DiagnosticBlock,
    DiagnosticRoute,
    DiagnosticRouteFilter,
)
from reuleauxcoder.extensions.lsp.documents import DocumentReader
from reuleauxcoder.extensions.lsp.registry import (
    LanguageId,
    detect_language,
    get_language_id_string,
)
from reuleauxcoder.extensions.lsp.status import (
    DIAGNOSTIC_BATCH_TTL_SECONDS,
    MAX_PENDING_DIAGNOSTIC_BATCHES_PER_OWNER,
    _TOOL_REQUEST_POLL_INTERVAL,
    DiagnosticOwnerKey,
    DiagnosticRequest,
    LspStatusMixin,
    ToolRequest,
    TransportKey,
    logger,
)


class DiagnosticsStoreMixin(LspStatusMixin):
    """Run diagnostics using the facade's worker and transport hooks."""

    _diagnostic_results_changed: threading.Condition
    _diagnostic_clock: Callable[[], float]
    _diagnostic_failure_outcomes: dict[str, DiagnosticOutcome]
    _pending_diagnostic_requests: set[str]
    _acknowledged_batches: dict[str, str]
    _latest_diagnostic_sequence: dict[tuple[str | None, int | None, str | None, Path], int]
    _session_generations: dict[str, int]
    _next_diagnostic_sequence: int
    _next_work_sequence: int
    _diagnostics_queue: list[DiagnosticRequest]
    _tool_queue: list[ToolRequest]
    _accepting_work: bool
    _abort_current: bool
    _stop_event: threading.Event
    _runtime_event_sink: Callable[[RuntimeEvent], None] | None

    _load_document_for_sync = staticmethod(DocumentReader._load_document_for_sync)

    @abstractmethod
    def start_worker(self) -> None: ...

    @abstractmethod
    def _wake_worker(self) -> None: ...

    @abstractmethod
    def _enabled_for_file(self, file_path: Path) -> bool: ...

    @abstractmethod
    def _relativize_path(self, file_path: Path) -> str: ...

    @abstractmethod
    async def _get_or_create_server(
        self, lang: LanguageId, file_path: Path, *, transport_key: TransportKey | None = None
    ) -> LspClient | None: ...

    @abstractmethod
    def _on_transport_error(
        self,
        lang: LanguageId,
        file_path: Path,
        error_type: str,
        *,
        transport_key: TransportKey | None = None,
    ) -> None: ...

    async def _sync_document(
        self,
        server: LspClient,
        transport_key: TransportKey | None,
        file_path: Path,
        *,
        force: bool,
        attributes: dict[str, PerformanceValue],
    ) -> str:
        """Notify the server of the on-disk document and commit its stamp.

        Returns ``unchanged``, ``open`` or ``change`` and records the same
        value in ``attributes`` before the notification, so a rejected open or
        change still reports the attempt. The stamp is committed only after
        the server accepted the notification.
        """
        document_key = (transport_key, file_path)
        with self._lock:
            last_stamp = self._document_sync_stamps.get(document_key)
        snapshot = self._load_document_for_sync(
            file_path, last_stamp=last_stamp, force=force,
        )
        if snapshot is None:
            attributes["sync_kind"] = "unchanged"
            return "unchanged"
        sync_kind = "open" if last_stamp is None else "change"
        attributes["sync_kind"] = sync_kind
        if last_stamp is None:
            await server.did_open(file_path, snapshot.content)
        else:
            await server.did_change(file_path, snapshot.content)
        with self._lock:
            self._document_sync_stamps[document_key] = snapshot.stamp
        return sync_kind

    def enqueue_diagnostics(
        self,
        file_path: Path,
        *,
        route: DiagnosticRoute | None = None,
        document_committed: bool = False,
    ) -> str | None:
        """Enqueue diagnostics and return the future batch identity.

        Stale rejection uses a manager-owned monotonic sequence because round
        numbers are not unique across multiple edits in one LLM response.
        ``document_committed`` keeps document sync, didSave, and diagnostics in
        one ordered worker item after a successful file mutation.
        """
        path = self._canonicalize_path(file_path)
        if not self._enabled_for_file(path):
            return None
        language = detect_language(path)
        if language is None:
            return None
        transport_key = self._transport_key(language, path)

        if route is None:
            route = DiagnosticRoute(file_path=path)
        elif self._canonicalize_path(route.file_path) != path:
            raise ValueError("diagnostic route file_path must match request path")
        elif route.file_path != path:
            route = replace(route, file_path=path)

        self.start_worker()
        with self._lock:
            if not self._accepting_work or self._stop_event.is_set():
                return None
            self._prune_expired_diagnostic_batches_locked()
            if route.agent_id is not None and route.session_generation is not None:
                current_generation = self._session_generations.get(route.agent_id)
                if current_generation is not None and route.session_generation < current_generation:
                    return None
                if current_generation is None or route.session_generation > current_generation:
                    self._advance_session_generation_locked(
                        route.agent_id, route.session_generation
                    )
            self._next_diagnostic_sequence += 1
            request_sequence = self._next_diagnostic_sequence
            self._next_work_sequence += 1
            enqueue_sequence = self._next_work_sequence
            key = (route.agent_id, route.session_generation, route.session_id, path)
            self._latest_diagnostic_sequence[key] = request_sequence
            batch_id = uuid.uuid4().hex
            superseded = tuple(
                item
                for item in self._diagnostics_queue
                if (
                    item.route.agent_id,
                    item.route.session_generation,
                    item.route.session_id,
                    item.route.file_path,
                )
                == key
            )
            superseded_ids = {item.batch_id for item in superseded}
            self._diagnostics_queue = [
                item for item in self._diagnostics_queue if item.batch_id not in superseded_ids
            ]
            for item in superseded:
                self._complete_diagnostic_request_locked(
                    item, status=DiagnosticOutcomeStatus.STALE_DISCARDED
                )
            queue_depth = len(self._tool_queue) + len(self._diagnostics_queue) + 1
            self._diagnostics_queue.append(
                DiagnosticRequest(
                    batch_id=batch_id,
                    route=route,
                    request_sequence=request_sequence,
                    document_committed=document_committed,
                    transport_key=transport_key,
                    enqueue_sequence=enqueue_sequence,
                    queue_depth=queue_depth,
                )
            )
            self._pending_diagnostic_requests.add(batch_id)

        self._wake_worker()
        return batch_id

    def advance_session_generation(self, agent_id: str, generation: int) -> None:
        """Reject and evict diagnostics owned by an older Agent session."""
        if not agent_id:
            raise ValueError("agent_id must be non-empty")
        if generation < 0:
            raise ValueError("generation cannot be negative")
        with self._lock:
            current = self._session_generations.get(agent_id)
            if current is not None and generation <= current:
                return
            self._advance_session_generation_locked(agent_id, generation)

    def _advance_session_generation_locked(self, agent_id: str, generation: int) -> None:
        self._prune_expired_diagnostic_batches_locked()
        self._session_generations[agent_id] = generation
        stale_requests = tuple(
            request
            for request in self._diagnostics_queue
            if self._is_older_generation(request.route, agent_id, generation)
        )
        stale_request_ids = {request.batch_id for request in stale_requests}
        self._diagnostics_queue = [
            request
            for request in self._diagnostics_queue
            if request.batch_id not in stale_request_ids
        ]
        for request in stale_requests:
            self._complete_diagnostic_request_locked(
                request, status=DiagnosticOutcomeStatus.STALE_DISCARDED
            )
        previous_result_ids = set(self._diagnostic_batches) | set(self._diagnostic_failure_outcomes)
        self._diagnostic_batches = {
            batch_id: batch
            for batch_id, batch in self._diagnostic_batches.items()
            if not self._is_older_generation(batch.route, agent_id, generation)
        }
        self._diagnostic_failure_outcomes = {
            batch_id: outcome
            for batch_id, outcome in self._diagnostic_failure_outcomes.items()
            if not self._is_older_generation(outcome.route, agent_id, generation)
        }
        retained_result_ids = set(self._diagnostic_batches) | set(self._diagnostic_failure_outcomes)
        self._diagnostic_batch_metrics["stale_discarded"] += len(
            previous_result_ids - retained_result_ids
        )
        self._latest_diagnostic_sequence = {
            key: sequence
            for key, sequence in self._latest_diagnostic_sequence.items()
            if not (key[0] == agent_id and key[1] is not None and key[1] < generation)
        }

    @staticmethod
    def _is_older_generation(route: DiagnosticRoute, agent_id: str, generation: int) -> bool:
        return (
            route.agent_id == agent_id
            and route.session_generation is not None
            and route.session_generation < generation
        )

    def pending_diagnostic_batches(
        self, *, route: DiagnosticRouteFilter | None = None, batch_id: str | None = None
    ) -> tuple[DiagnosticBatch, ...]:
        """Return matching unacknowledged batches without consuming them."""
        with self._lock:
            self._prune_expired_diagnostic_batches_locked()
            return tuple(
                batch
                for current_id, batch in self._diagnostic_batches.items()
                if (batch_id is None or current_id == batch_id)
                and (route is None or self._route_matches(batch.route, route))
            )

    def diagnostic_request_result(self, batch_id: str) -> tuple[DiagnosticBatch, ...] | None:
        """Return ``None`` while work is pending, otherwise its final batch set."""
        with self._lock:
            self._prune_expired_diagnostic_batches_locked()
            batch = self._diagnostic_batches.get(batch_id)
            if batch is not None:
                return (batch,)
            if batch_id in self._pending_diagnostic_requests:
                return None
            return ()

    def diagnostic_request_outcome(self, batch_id: str) -> DiagnosticOutcome | None:
        """Return a typed terminal outcome, or ``None`` while still pending.

        Published results are projected from the legacy batch store.  Failed,
        timed-out, stale and cancelled results are retained independently so
        they cannot be mistaken for a clean publish.
        """
        with self._lock:
            self._prune_expired_diagnostic_batches_locked()
            batch = self._diagnostic_batches.get(batch_id)
            if batch is not None:
                return DiagnosticOutcome.from_batch(batch)
            outcome = self._diagnostic_failure_outcomes.get(batch_id)
            if outcome is not None:
                return outcome
            return None

    def pending_diagnostic_batches_for_owner(
        self, *, agent_id: str | None, session_generation: int | None, session_id: str | None
    ) -> tuple[DiagnosticBatch, ...]:
        """Return batches for one exact session owner, across origin turns."""
        owner = (agent_id, session_generation, session_id)
        with self._lock:
            self._prune_expired_diagnostic_batches_locked()
            return tuple(
                batch
                for batch in self._diagnostic_batches.values()
                if self._diagnostic_owner(batch.route) == owner
            )

    def pending_diagnostic_failure_outcomes_for_owner(
        self, *, agent_id: str | None, session_generation: int | None, session_id: str | None
    ) -> tuple[DiagnosticOutcome, ...]:
        """Return unacknowledged non-published outcomes for one session owner."""
        owner = (agent_id, session_generation, session_id)
        with self._lock:
            self._prune_expired_diagnostic_batches_locked()
            return tuple(
                outcome
                for outcome in self._diagnostic_failure_outcomes.values()
                if self._diagnostic_owner(outcome.route) == owner
            )

    def acknowledge_diagnostic_batch(
        self, batch_id: str, *, consumer_id: str, carried_forward: bool = False
    ) -> bool:
        """Acknowledge exactly one batch, preventing a second consumer."""
        with self._lock:
            batch = self._diagnostic_batches.pop(batch_id, None)
            outcome = self._diagnostic_failure_outcomes.pop(batch_id, None)
            if batch is None and outcome is None:
                return False
            self._record_acknowledgement(batch_id, consumer_id)
            if carried_forward:
                self._diagnostic_batch_metrics["carried_forward"] += 1
            return True

    def acknowledge_diagnostic_batches(
        self,
        batch_ids: tuple[str, ...],
        *,
        consumer_id: str,
        carried_forward_ids: set[str] | None = None,
    ) -> bool:
        """Atomically acknowledge an exact rendered terminal-result set."""
        carried = carried_forward_ids or set()
        with self._lock:
            available_ids = set(self._diagnostic_batches) | set(self._diagnostic_failure_outcomes)
            if len(set(batch_ids)) != len(batch_ids) or any(
                batch_id not in available_ids for batch_id in batch_ids
            ):
                return False
            for batch_id in batch_ids:
                self._diagnostic_batches.pop(batch_id, None)
                self._diagnostic_failure_outcomes.pop(batch_id, None)
                self._record_acknowledgement(batch_id, consumer_id)
                if batch_id in carried:
                    self._diagnostic_batch_metrics["carried_forward"] += 1
            return True

    def consume_diagnostic_batches(
        self,
        *,
        consumer_id: str,
        route: DiagnosticRouteFilter | None = None,
        batch_id: str | None = None,
    ) -> tuple[DiagnosticBatch, ...]:
        """Atomically select and acknowledge matching batches."""
        with self._lock:
            self._prune_expired_diagnostic_batches_locked()
            selected = tuple(
                batch
                for current_id, batch in self._diagnostic_batches.items()
                if (batch_id is None or current_id == batch_id)
                and (route is None or self._route_matches(batch.route, route))
            )
            for batch in selected:
                self._diagnostic_batches.pop(batch.batch_id, None)
                self._diagnostic_failure_outcomes.pop(batch.batch_id, None)
                self._record_acknowledgement(batch.batch_id, consumer_id)
            return selected

    def diagnostic_batch_acknowledgement(self, batch_id: str) -> str | None:
        """Return the consumer which acknowledged a batch, if any."""
        with self._lock:
            return self._acknowledged_batches.get(batch_id)

    def diagnostic_batch_metrics(self) -> dict[str, int]:
        """Return bounded-delivery counters for diagnostics batches."""
        with self._lock:
            self._prune_expired_diagnostic_batches_locked()
            return dict(self._diagnostic_batch_metrics)

    def wait_for_diagnostic_request(
        self, batch_id: str, *, timeout: float, cancellation: CancellationSignal | None = None
    ) -> DiagnosticOutcome | None:
        """Briefly await an existing request without cancelling or consuming it.

        Publication wakes the waiter immediately. A caller deadline or stop
        leaves the worker result available for request-time delivery.
        """
        deadline = time.monotonic() + max(0.0, timeout)
        with self._diagnostic_results_changed:
            while True:
                if cancellation is not None and cancellation.is_set():
                    return None
                outcome = self.diagnostic_request_outcome(batch_id)
                if outcome is not None:
                    return outcome
                remaining = deadline - time.monotonic()
                if remaining <= 0 or batch_id not in self._pending_diagnostic_requests:
                    return None
                self._diagnostic_results_changed.wait(
                    min(remaining, _TOOL_REQUEST_POLL_INTERVAL)
                    if cancellation is not None
                    else remaining
                )

    def request_diagnostics_sync(
        self,
        file_path: Path,
        *,
        timeout: float = 10.0,
        cancellation: CancellationSignal | None = None,
    ) -> DiagnosticOutcome:
        """Wait for one explicit diagnostics request without a second I/O path.

        The worker still owns document sync, pull/publish waiting, and the typed
        terminal outcome.  A caller timeout or cancellation only detaches this
        waiter; the accepted request remains observable through the bounded
        outcome store instead of being rewritten as a clean publish.
        """
        if timeout <= 0:
            raise ValueError("LSP diagnostics timeout must be positive")
        deadline_at = time.monotonic() + timeout
        path = self._canonicalize_path(file_path)
        language = detect_language(path)
        if language is None:
            raise LspClientError(f"No LSP support for file type: {path.suffix}")
        key = self._transport_key(language, path)
        if cancellation is not None and cancellation.is_set():
            raise self._freeze_failure(
                LspRequestCancelled("LSP diagnostics request was cancelled"), key, phase="queue"
            )

        batch_id = self.enqueue_diagnostics(path, route=DiagnosticRoute(file_path=path))
        if batch_id is None:
            raise self._freeze_failure(
                LspServerUnavailable("LSP diagnostics request was not accepted"), key, phase="queue"
            )

        while True:
            outcome = self.diagnostic_request_outcome(batch_id)
            if outcome is not None:
                return outcome
            if cancellation is not None and cancellation.is_set():
                outcome = self.diagnostic_request_outcome(batch_id)
                if outcome is not None:
                    return outcome
                raise self._freeze_failure(
                    LspRequestCancelled("LSP diagnostics request was cancelled"),
                    key,
                    phase="diagnostics_wait",
                )
            remaining = deadline_at - time.monotonic()
            if remaining <= 0:
                outcome = self.diagnostic_request_outcome(batch_id)
                if outcome is not None:
                    return outcome
                raise self._freeze_failure(
                    LspRequestTimedOut(
                        f"LSP diagnostics request timed out after {timeout:g}s total"
                    ),
                    key,
                    phase="diagnostics_wait",
                )
            time.sleep(min(_TOOL_REQUEST_POLL_INTERVAL, remaining))

    async def _handle_diagnostics_request(
        self, request: DiagnosticRequest, *, transport_key: TransportKey | None = None
    ) -> None:
        """Process diagnostics and retain exactly one typed terminal outcome."""
        file_path = request.route.file_path
        lang = detect_language(file_path)
        resolved_transport_key = (
            transport_key
            or request.transport_key
            or (self._transport_key(lang, file_path) if lang is not None else None)
        )
        total_status = "ok"
        total_attributes: dict[str, PerformanceValue] = {
            "work_kind": "diagnostics",
            "document_committed": request.document_committed,
        }
        failure_phase = "availability"
        terminal_status: DiagnosticOutcomeStatus | None = None
        terminal_batch: DiagnosticBatch | None = None
        terminal_failure: LspFailureFacts | None = None
        self._record_queue_wait(request, transport_key=resolved_transport_key)

        try:
            if lang is None:
                raise LspClientError("Unsupported diagnostics language")
            server = await self._get_or_create_server(
                lang, file_path, transport_key=resolved_transport_key
            )
            if server is None:
                total_status = "unavailable"
                total_attributes["outcome"] = "server_unavailable"
                terminal_status = DiagnosticOutcomeStatus.SERVER_UNAVAILABLE
                terminal_failure = self._diagnostic_failure_facts(
                    LspServerUnavailable("LSP server unavailable"),
                    resolved_transport_key,
                    phase=failure_phase,
                )
                return

            baseline_generation = server.diagnostics_generation(file_path)

            # Sync file content
            # A successful mutation is authoritative even when the filesystem
            # timestamp has not advanced (coarse or preserved mtimes). Always
            # send the committed on-disk content before didSave.
            failure_phase = "document_sync"
            sync_started_at = time.monotonic()
            sync_status = "skipped"
            sync_attributes: dict[str, PerformanceValue] = {
                "work_kind": "diagnostics",
                "sync_kind": "unchanged",
                "document_committed": request.document_committed,
            }
            try:
                try:
                    sync_kind = await self._sync_document(
                        server,
                        resolved_transport_key,
                        file_path,
                        force=request.document_committed,
                        attributes=sync_attributes,
                    )
                except Exception as error:
                    # The outer phase handler reports every failure once; a
                    # rejected notification is reported here as well.
                    if sync_attributes["sync_kind"] != "unchanged":
                        logger.warning(
                            "LSP diagnostics document sync failed: language=%s error_type=%s",
                            get_language_id_string(lang),
                            type(error).__name__,
                        )
                    raise
                if sync_kind != "unchanged":
                    sync_status = "ok"

                # A successful file mutation is one ordered operation:
                # synchronize the committed content, then notify save, then
                # observe diagnostics. Keeping these steps in this request
                # prevents queue priority from moving diagnostics ahead of
                # didSave.
                if request.document_committed:
                    await server.did_save(file_path)
                    sync_attributes["document_version"] = self._document_version(server, file_path)
                    if "error_type" not in sync_attributes:
                        sync_status = "ok"
                await server.refresh_diagnostics(file_path)
            except Exception as e:
                sync_status = self._performance_status(e)
                sync_attributes["error_type"] = type(e).__name__
                logger.warning(
                    "LSP diagnostics sync phase failed: language=%s error_type=%s",
                    get_language_id_string(lang),
                    type(e).__name__,
                )
                raise
            except BaseException as error:
                sync_status = self._performance_status(error)
                sync_attributes["error_type"] = type(error).__name__
                raise
            finally:
                self._record_lsp_performance(
                    "document_sync",
                    started_at=sync_started_at,
                    status=sync_status,
                    transport_key=resolved_transport_key,
                    attributes=sync_attributes,
                )

            # Wait for diagnostics
            failure_phase = "diagnostics_wait"
            wait_started_at = time.monotonic()
            wait_status = "ok"
            wait_attributes: dict[str, PerformanceValue] = {
                "document_committed": request.document_committed,
                "document_version": self._document_version(server, file_path),
            }
            try:
                diagnostics = await server.wait_for_diagnostics(
                    file_path,
                    timeout=self._config.poll_timeout_ms / 1000,
                    after_generation=baseline_generation,
                )
                diagnostic_generation = server.diagnostics_generation(file_path)
                wait_attributes["diagnostic_generation"] = diagnostic_generation
                wait_attributes["diagnostic_count"] = len(diagnostics)
                if diagnostic_generation <= baseline_generation:
                    wait_status = "timeout"
                    wait_attributes["outcome"] = "timeout"
                else:
                    wait_attributes["outcome"] = "published"
            except BaseException as error:
                wait_status = self._performance_status(error)
                wait_attributes["error_type"] = type(error).__name__
                raise
            finally:
                self._record_lsp_performance(
                    "diagnostics_wait",
                    started_at=wait_started_at,
                    status=wait_status,
                    transport_key=resolved_transport_key,
                    attributes=wait_attributes,
                )
            if diagnostic_generation <= baseline_generation:
                # Timeout is not an explicit clean publish.  Retaining no batch
                # is safer than clearing diagnostics from a previous version.
                total_status = "timeout"
                total_attributes["outcome"] = "timeout"
                terminal_status = DiagnosticOutcomeStatus.TIMED_OUT
                terminal_failure = self._diagnostic_failure_facts(
                    LspRequestTimedOut("LSP diagnostics publish timed out"),
                    resolved_transport_key,
                    phase=failure_phase,
                )
                return

            block = DiagnosticBlock(file_path=self._relativize_path(file_path), items=diagnostics)
            terminal_batch = DiagnosticBatch(
                batch_id=request.batch_id,
                route=request.route,
                request_sequence=request.request_sequence,
                document_version=server.diagnostic_document_version(file_path),
                diagnostic_generation=diagnostic_generation,
                block=block,
                created_at=self._diagnostic_clock(),
            )
            terminal_status = (
                DiagnosticOutcomeStatus.PUBLISHED_NONEMPTY
                if diagnostics
                else DiagnosticOutcomeStatus.PUBLISHED_CLEAN
            )
            total_attributes["outcome"] = terminal_status.value
            total_attributes["diagnostic_count"] = len(diagnostics)
            total_attributes["diagnostic_generation"] = diagnostic_generation

        except asyncio.CancelledError as error:
            total_status = "cancelled"
            total_attributes["error_type"] = type(error).__name__
            total_attributes["outcome"] = "cancelled"
            terminal_status = DiagnosticOutcomeStatus.CANCELLED
            terminal_failure = self._diagnostic_failure_facts(
                LspRequestCancelled("LSP diagnostics request cancelled"),
                resolved_transport_key,
                phase=failure_phase,
            )
            raise
        except (BrokenPipeError, ConnectionResetError, OSError) as e:
            total_status = self._performance_status(e)
            total_attributes["error_type"] = type(e).__name__
            logger.warning(
                "LSP diagnostics transport error: language=%s error_type=%s",
                lang.name if lang is not None else "unknown",
                type(e).__name__,
            )
            if lang is not None:
                self._on_transport_error(
                    lang, file_path, type(e).__name__, transport_key=resolved_transport_key
                )
            terminal_status = DiagnosticOutcomeStatus.ERROR
            total_attributes["outcome"] = terminal_status.value
            terminal_failure = self._diagnostic_failure_facts(
                e, resolved_transport_key, phase=failure_phase
            )
        except Exception as e:
            total_status = self._performance_status(e)
            total_attributes["error_type"] = type(e).__name__
            logger.warning(
                "LSP diagnostics request failed: language=%s error_type=%s",
                lang.name if lang is not None else "unknown",
                type(e).__name__,
            )
            if isinstance(e, (LspRequestTimedOut, asyncio.TimeoutError)):
                terminal_status = DiagnosticOutcomeStatus.TIMED_OUT
            elif isinstance(e, LspServerUnavailable):
                terminal_status = DiagnosticOutcomeStatus.SERVER_UNAVAILABLE
            else:
                terminal_status = DiagnosticOutcomeStatus.ERROR
            total_attributes["outcome"] = terminal_status.value
            terminal_failure = self._diagnostic_failure_facts(
                e, resolved_transport_key, phase=failure_phase
            )
        finally:
            if terminal_status is None:
                terminal_status = DiagnosticOutcomeStatus.ERROR
                total_status = "error"
                total_attributes["outcome"] = terminal_status.value
                terminal_failure = self._diagnostic_failure_facts(
                    LspClientError("Diagnostics request ended without a result"),
                    resolved_transport_key,
                    phase=failure_phase,
                )

            completed = False
            published_batch: DiagnosticBatch | None = None
            with self._lock:
                if terminal_status in {
                    DiagnosticOutcomeStatus.PUBLISHED_NONEMPTY,
                    DiagnosticOutcomeStatus.PUBLISHED_CLEAN,
                }:
                    route_key = (
                        request.route.agent_id,
                        request.route.session_generation,
                        request.route.session_id,
                        file_path,
                    )
                    if (
                        self._abort_current
                        or self._latest_diagnostic_sequence.get(route_key)
                        != request.request_sequence
                        or not self._route_generation_is_current(request.route)
                    ):
                        terminal_status = DiagnosticOutcomeStatus.STALE_DISCARDED
                        terminal_batch = None
                        total_status = "cancelled"
                        total_attributes["outcome"] = terminal_status.value
                        self._diagnostic_batch_metrics["stale_discarded"] += 1
                completed = self._complete_diagnostic_request_locked(
                    request, status=terminal_status, batch=terminal_batch, failure=terminal_failure
                )
                if completed and terminal_status in {
                    DiagnosticOutcomeStatus.PUBLISHED_NONEMPTY,
                    DiagnosticOutcomeStatus.PUBLISHED_CLEAN,
                }:
                    published_batch = terminal_batch

            if published_batch is not None:
                # Runtime event delivery is an observer.  Its own failure is
                # isolated and cannot rewrite the already committed primary
                # diagnostics outcome.
                try:
                    self._publish_diagnostic_event(published_batch)
                except Exception as error:
                    logger.warning(
                        "Runtime diagnostics observer failed: error_type=%s", type(error).__name__
                    )
            self._record_lsp_performance(
                "total",
                started_at=request.enqueued_at,
                status=total_status,
                transport_key=resolved_transport_key,
                attributes=total_attributes,
            )

    def _route_generation_is_current(self, route: DiagnosticRoute) -> bool:
        if route.agent_id is None or route.session_generation is None:
            return True
        current = self._session_generations.get(route.agent_id)
        return current is None or route.session_generation >= current

    @staticmethod
    def _route_matches(actual: DiagnosticRoute, query: DiagnosticRouteFilter) -> bool:
        if query.file_path is not None and actual.file_path != query.file_path:
            return False
        for name in ("agent_id", "session_generation", "session_id", "turn_id", "tool_call_id"):
            expected = getattr(query, name)
            if expected is not None and getattr(actual, name) != expected:
                return False
        return True

    @staticmethod
    def _diagnostic_owner(route: DiagnosticRoute) -> DiagnosticOwnerKey:
        return route.agent_id, route.session_generation, route.session_id

    def _complete_diagnostic_request_locked(
        self,
        request: DiagnosticRequest,
        *,
        status: DiagnosticOutcomeStatus,
        batch: DiagnosticBatch | None = None,
        failure: LspFailureFacts | None = None,
    ) -> bool:
        """Atomically move one accepted request from pending to one terminal."""
        if request.batch_id not in self._pending_diagnostic_requests:
            return False

        if status in {
            DiagnosticOutcomeStatus.PUBLISHED_NONEMPTY,
            DiagnosticOutcomeStatus.PUBLISHED_CLEAN,
        }:
            if batch is None:
                raise ValueError("published diagnostic outcome requires a batch")
            self._store_diagnostic_batch_locked(batch)
        else:
            if batch is not None:
                raise ValueError("failed diagnostic outcome cannot carry a batch")
            self._store_diagnostic_failure_outcome_locked(
                DiagnosticOutcome(
                    batch_id=request.batch_id,
                    route=request.route,
                    request_sequence=request.request_sequence,
                    status=status,
                    created_at=self._diagnostic_clock(),
                    failure=failure,
                )
            )

        self._pending_diagnostic_requests.remove(request.batch_id)
        self._diagnostic_batch_metrics[f"outcome_{status.value}"] += 1
        self._diagnostic_results_changed.notify_all()
        return True

    def _store_diagnostic_failure_outcome_locked(self, outcome: DiagnosticOutcome) -> None:
        """Retain a real failure without changing published document state."""
        if outcome.is_published:
            raise ValueError("published outcomes belong in the diagnostic batch store")
        self._prune_expired_diagnostic_batches_locked()
        self._diagnostic_failure_outcomes[outcome.batch_id] = outcome
        self._bound_diagnostic_results_for_owner_locked(self._diagnostic_owner(outcome.route))

    def _store_diagnostic_batch_locked(self, batch: DiagnosticBatch) -> None:
        """Store the newest document state and bound one owner's backlog."""
        self._prune_expired_diagnostic_batches_locked()
        owner = self._diagnostic_owner(batch.route)

        overwritten = [
            batch_id
            for batch_id, pending in self._diagnostic_batches.items()
            if self._diagnostic_owner(pending.route) == owner
            and pending.route.file_path == batch.route.file_path
        ]
        for batch_id in overwritten:
            self._diagnostic_batches.pop(batch_id, None)
        self._diagnostic_batch_metrics["overwritten"] += len(overwritten)

        self._diagnostic_batches[batch.batch_id] = batch
        self._bound_diagnostic_results_for_owner_locked(owner)

    def _bound_diagnostic_results_for_owner_locked(self, owner: DiagnosticOwnerKey) -> None:
        published = sorted(
            (batch.created_at, batch.request_sequence, batch.batch_id)
            for batch in self._diagnostic_batches.values()
            if self._diagnostic_owner(batch.route) == owner
        )
        failed = sorted(
            (outcome.created_at, outcome.request_sequence, outcome.batch_id)
            for outcome in self._diagnostic_failure_outcomes.values()
            if self._diagnostic_owner(outcome.route) == owner
        )
        overflow = len(published) + len(failed) - MAX_PENDING_DIAGNOSTIC_BATCHES_PER_OWNER
        # A failure is observation, not a new document state.  Prefer evicting
        # old failure observations so their arrival cannot clear the last
        # successfully published diagnostics for a document.
        evicted = (failed + published)[: max(0, overflow)]
        for _, _, batch_id in evicted:
            self._diagnostic_batches.pop(batch_id, None)
            self._diagnostic_failure_outcomes.pop(batch_id, None)
        self._diagnostic_batch_metrics["capacity_evicted"] += len(evicted)

    def _prune_expired_diagnostic_batches_locked(self) -> None:
        cutoff = self._diagnostic_clock() - DIAGNOSTIC_BATCH_TTL_SECONDS
        expired_batches = [
            batch_id
            for batch_id, batch in self._diagnostic_batches.items()
            if batch.created_at <= cutoff
        ]
        expired_outcomes = [
            batch_id
            for batch_id, outcome in self._diagnostic_failure_outcomes.items()
            if outcome.created_at <= cutoff
        ]
        for batch_id in expired_batches:
            self._diagnostic_batches.pop(batch_id, None)
        for batch_id in expired_outcomes:
            self._diagnostic_failure_outcomes.pop(batch_id, None)
        self._diagnostic_batch_metrics["expired"] += len(expired_batches) + len(expired_outcomes)

    def _record_acknowledgement(self, batch_id: str, consumer_id: str) -> None:
        self._acknowledged_batches[batch_id] = consumer_id
        while len(self._acknowledged_batches) > 1024:
            self._acknowledged_batches.pop(next(iter(self._acknowledged_batches)))

    def _publish_diagnostic_event(self, batch: DiagnosticBatch) -> None:
        sink = self._runtime_event_sink
        if sink is None:
            return
        if batch.block.items:
            payload = DiagnosticsPublished(
                batch_id=batch.batch_id,
                file_path=batch.block.file_path,
                document_version=batch.document_version,
                diagnostic_generation=batch.diagnostic_generation,
                diagnostics=tuple(
                    RuntimeDiagnostic(
                        line=item.line,
                        character=item.character,
                        message=item.message,
                        severity=item.severity_label.lower(),
                        code=item.code,
                    )
                    for item in batch.block.items
                ),
            )
        else:
            payload = DiagnosticsCleared(
                batch_id=batch.batch_id,
                file_path=batch.block.file_path,
                document_version=batch.document_version,
                diagnostic_generation=batch.diagnostic_generation,
            )
        try:
            sink(
                RuntimeEvent(
                    payload=payload,
                    agent_id=batch.route.agent_id,
                    session_generation=batch.route.session_generation,
                    session_id=batch.route.session_id,
                    turn_id=batch.route.turn_id,
                    correlation_id=batch.route.tool_call_id or batch.batch_id,
                )
            )
        except Exception as error:
            logger.warning(
                "Runtime diagnostics event sink failed: error_type=%s", type(error).__name__
            )
