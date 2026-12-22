"""Asynchronous LSP client over JSON-RPC subprocess pipes."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

from reuleauxcoder.extensions.lsp import protocol
from reuleauxcoder.extensions.lsp.diagnostics import (
    Diagnostic,
    SEVERITY_ERROR as SEVERITY_ERROR,
)
from reuleauxcoder.extensions.lsp.errors import (
    ABORT_TIMEOUT,
    INITIALIZE_TIMEOUT,
    LSP_PROTOCOL_VERSION,
    LSP_STDERR_TAIL_BYTES as LSP_STDERR_TAIL_BYTES,
    LspClientError,
    LspDocumentChangedDuringRead as LspDocumentChangedDuringRead,
    LspDocumentCloseError as LspDocumentCloseError,
    LspDocumentDecodeError as LspDocumentDecodeError,
    LspDocumentReadError as LspDocumentReadError,
    LspDocumentStatError as LspDocumentStatError,
    LspDocumentTooLarge as LspDocumentTooLarge,
    LspFailureFacts as LspFailureFacts,
    LspProtocolDecodeError as LspProtocolDecodeError,
    LspProtocolFramingError,
    LspProtocolMessageError,
    LspRequestCancelled as LspRequestCancelled,
    LspRequestTimedOut,
    LspServerError,
    LspServerUnavailable as LspServerUnavailable,
    LspStderrCapture,
    LspStderrMetadata as LspStderrMetadata,
    LspStderrSnapshot,
    MAX_LSP_FILE_SIZE_BYTES as MAX_LSP_FILE_SIZE_BYTES,
    MAX_LSP_MESSAGE_BYTES as MAX_LSP_MESSAGE_BYTES,
    REQUEST_TIMEOUT,
    SHUTDOWN_TIMEOUT,
    _CREATE_NEW_PROCESS_GROUP,
    _FORCE_CLOSE_RESERVE,
    _KNOWN_LAUNCHER_NAMES as _KNOWN_LAUNCHER_NAMES,
    _MAX_PROTOCOL_ERROR_CODE as _MAX_PROTOCOL_ERROR_CODE,
    _MIN_PROTOCOL_ERROR_CODE as _MIN_PROTOCOL_ERROR_CODE,
    _PROCESS_EXIT_POLL_INTERVAL,
    _STDERR_READ_BYTES,
    _UNEXPECTED_EXIT_STDERR_GRACE,
    _safe_failure_value as _safe_failure_value,
    _safe_launcher_name,
    _safe_protocol_error_code,
    render_lsp_failure as render_lsp_failure,
)
from reuleauxcoder.extensions.lsp.registry import LanguageId, get_language_id_string

logger = logging.getLogger(__name__)


class LspClient:
    """Minimal LSP client over stdio."""

    def __init__(
        self,
        language_id: LanguageId,
        workspace_root: Path,
        *,
        on_unexpected_exit: Callable[[LspClient, str, int | None], None] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._language_id = language_id
        self._language_id_string = get_language_id_string(language_id)
        self._workspace_root = workspace_root
        self._env = dict(env) if env is not None else None
        self._process: asyncio.subprocess.Process | None = None
        self._on_unexpected_exit = on_unexpected_exit
        self._closing = False
        self._transport_failed = False
        self._transport_failure_reason: str | None = None
        self._transport_failure_callback_error_type: str | None = None
        self._exit_reported = False
        self._reported_returncode: int | None = None
        self._request_id: int = 0
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._initialized: bool = False
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_capture = LspStderrCapture()
        self._process_wait_task: asyncio.Task[None] | None = None
        self._server_response_tasks: set[asyncio.Task[None]] = set()
        self._stdin_write_lock = asyncio.Lock()
        self._diagnostics_buffer: dict[str, list[Diagnostic]] = {}
        self._diagnostics_changed = asyncio.Event()
        self._diagnostics_snapshots: dict[str, list[Diagnostic]] = {}
        self._diagnostic_generations: dict[str, int] = {}
        self._diagnostic_document_versions: dict[str, int] = {}
        self._diagnostic_result_ids: dict[str, str] = {}
        self._document_versions: dict[str, int] = {}
        self._supports_pull_diagnostics = False

    # === Properties ===

    @property
    def is_alive(self) -> bool:
        """Check whether the subprocess still needs to be reaped."""
        return self._process is not None and self._process.returncode is None

    @property
    def is_usable(self) -> bool:
        """Check whether the subprocess transport can serve requests."""
        return self.is_alive and not self._transport_failed

    @property
    def is_initialized(self) -> bool:
        return self._initialized

    @property
    def transport_failure_reason(self) -> str | None:
        return self._transport_failure_reason

    @property
    def transport_failure_callback_error_type(self) -> str | None:
        return self._transport_failure_callback_error_type

    @property
    def transport_failure_returncode(self) -> int | None:
        return self._reported_returncode

    @property
    def stderr_snapshot(self) -> LspStderrSnapshot:
        """Return the bounded raw tail without placing it in model context."""
        return self._stderr_capture.snapshot()

    @property
    def stderr_capture(self) -> LspStderrCapture:
        """Return the live raw capture for manager-owned opaque references."""
        return self._stderr_capture

    # === Spawn & Initialize ===

    async def spawn(self, cmd: str, args: list[str]) -> None:
        """Start the LSP server subprocess."""
        self._closing = False
        self._transport_failed = False
        self._transport_failure_reason = None
        self._transport_failure_callback_error_type = None
        self._exit_reported = False
        self._reported_returncode = None
        stderr_capture = LspStderrCapture()
        self._stderr_capture = stderr_capture
        full_args = [cmd] + args
        logger.info(
            "Spawning LSP server: launcher=%s arg_count=%d lang=%s",
            _safe_launcher_name(cmd),
            len(args),
            self._language_id_string,
        )

        try:
            process_options: dict[str, object]
            if os.name == "nt":
                process_options = {"creationflags": _CREATE_NEW_PROCESS_GROUP}
            else:
                process_options = {"start_new_session": True}
            if self._env is not None:
                process_options["env"] = dict(self._env)
            self._process = await asyncio.create_subprocess_exec(
                *full_args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self._workspace_root),
                **process_options,
            )
        except FileNotFoundError:
            stderr_capture.mark_finalized()
            raise LspClientError(
                f"LSP launcher was not found (launcher={_safe_launcher_name(cmd)})"
            ) from None
        except OSError as e:
            stderr_capture.mark_finalized()
            raise LspClientError(
                f"LSP launcher failed to start (error_type={type(e).__name__})"
            ) from e

        # Drain stderr independently so a noisy server cannot block its own
        # protocol loop when the OS pipe buffer fills.
        self._stderr_task = asyncio.create_task(
            self._drain_stderr(self._process, stderr_capture)
        )
        # Start reading responses/notifications from stdout.
        self._reader_task = asyncio.create_task(self._read_responses())
        self._process_wait_task = asyncio.create_task(
            self._watch_process_exit(self._process)
        )

    async def initialize(
        self, init_opts: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Perform the LSP initialize handshake and return the response."""
        if self._process is None:
            raise LspClientError("Cannot initialize: server not spawned")

        root_uri = self._workspace_root.resolve().as_uri()

        params: dict[str, Any] = {
            "processId": os.getpid(),
            "rootUri": root_uri,
            "rootPath": str(self._workspace_root),
            "workspaceFolders": [{"uri": root_uri, "name": self._workspace_root.name}],
            "capabilities": {
                "textDocument": {
                    "publishDiagnostics": {},
                    "diagnostic": {
                        "dynamicRegistration": False,
                        "relatedDocumentSupport": False,
                    },
                    "definition": {"linkSupport": True},
                    "references": {},
                    "documentSymbol": {
                        "hierarchicalDocumentSymbolSupport": True,
                    },
                },
                "workspace": {"diagnostics": {"refreshSupport": True}},
            },
        }

        if init_opts:
            params["initializationOptions"] = init_opts

        capabilities = await self._send_request(
            "initialize", params, timeout=INITIALIZE_TIMEOUT
        )

        server_capabilities = capabilities.get("capabilities", {})
        self._supports_pull_diagnostics = bool(
            server_capabilities.get("diagnosticProvider")
        )

        # Send initialized notification
        await self._send_notification("initialized", {})

        self._initialized = True
        logger.info("LSP server initialized: lang=%s", self._language_id_string)
        return capabilities

    # === Document Sync ===

    async def did_open(self, file_path: Path, content: str) -> None:
        """Notify the server that a file has been opened."""
        uri = self._file_uri(file_path)
        self._document_versions[uri] = 1
        await self._send_notification(
            "textDocument/didOpen",
            {
                "textDocument": {
                    "uri": uri,
                    "languageId": self._language_id_string,
                    "version": 1,
                    "text": content,
                }
            },
        )

    async def did_change(
        self, file_path: Path, content: str, version: int | None = None
    ) -> None:
        """Notify the server that a file has changed."""
        uri = self._file_uri(file_path)
        current = self._document_versions.get(uri, 0)
        next_version = current + 1 if version is None else max(version, current + 1)
        self._document_versions[uri] = next_version
        await self._send_notification(
            "textDocument/didChange",
            {
                "textDocument": {
                    "uri": uri,
                    "version": next_version,
                },
                "contentChanges": [{"text": content}],
            },
        )

    async def did_save(self, file_path: Path) -> None:
        """Notify the server that a file has been saved."""
        await self._send_notification(
            "textDocument/didSave",
            {
                "textDocument": {
                    "uri": self._file_uri(file_path),
                }
            },
        )

    async def refresh_diagnostics(self, file_path: Path) -> None:
        """Request pull diagnostics after document synchronization completes."""
        await self._pull_document_diagnostics(file_path)

    # === Diagnostics ===

    async def wait_for_diagnostics(
        self,
        file_path: Path,
        timeout: float = 5.0,
        *,
        after_generation: int | None = None,
    ) -> list[Diagnostic]:
        """Wait for a fresh diagnostic generation without polling.

        Diagnostics arrive asynchronously via the _read_responses loop.
        This method waits for at least one publishDiagnostics notification
        for the given file, or returns an empty list on timeout.
        """
        file_uri = self._file_uri(file_path)
        current_generation = self._diagnostic_generations.get(file_uri, 0)
        if after_generation is None:
            baseline = (
                current_generation - 1
                if file_uri in self._diagnostics_buffer
                else current_generation
            )
        else:
            baseline = after_generation

        try:
            async with asyncio.timeout(timeout):
                while self._diagnostic_generations.get(file_uri, 0) <= baseline:
                    # Publishers and waiters run on the same event loop; no
                    # publish can slip between the generation check and clear.
                    self._diagnostics_changed.clear()
                    await self._diagnostics_changed.wait()
        except TimeoutError:
            return []
        return self._diagnostics_buffer.pop(file_uri, [])

    def diagnostics_generation(self, file_path: Path) -> int:
        """Return the latest publish generation observed for one document."""
        return self._diagnostic_generations.get(self._file_uri(file_path), 0)

    def document_version(self, file_path: Path) -> int:
        """Return the last monotonically increasing version sent for a document."""
        return self._document_versions.get(self._file_uri(file_path), 0)

    def diagnostic_document_version(self, file_path: Path) -> int:
        """Return the document version associated with the latest publish."""
        return self._diagnostic_document_versions.get(self._file_uri(file_path), 0)

    # === Active Tool Requests ===

    async def send_request(
        self,
        method: str,
        params: dict[str, Any],
        timeout: float = REQUEST_TIMEOUT,
    ) -> Any:
        """Send a synchronous LSP request and wait for the response."""
        result = await self._send_request(method, params, timeout=timeout)
        try:
            self._validate_active_result(method, result)
        except LspProtocolMessageError as error:
            self._report_protocol_message_failure(error)
            raise
        return result

    async def send_notification(
        self,
        method: str,
        params: dict[str, Any],
    ) -> None:
        """Send a fire-and-forget LSP notification."""
        await self._send_notification(method, params)

    # === Shutdown ===

    async def shutdown(self, *, deadline_at: float | None = None) -> None:
        """Gracefully shutdown, then force-close within one total deadline."""
        self._closing = True
        process = self._process
        if process is None:
            return
        if deadline_at is None:
            deadline_at = time.monotonic() + SHUTDOWN_TIMEOUT
        graceful_deadline = max(time.monotonic(), deadline_at - _FORCE_CLOSE_RESERVE)

        logger.info("Shutting down LSP server for %s", self._language_id_string)

        try:
            remaining = graceful_deadline - time.monotonic()
            if remaining > 0:
                with suppress(Exception):
                    await asyncio.wait_for(
                        self._send_request("shutdown", {}, timeout=remaining),
                        timeout=remaining,
                    )

            remaining = graceful_deadline - time.monotonic()
            if remaining > 0:
                with suppress(Exception):
                    await asyncio.wait_for(
                        self._send_notification("exit", {}),
                        timeout=remaining,
                    )

            remaining = graceful_deadline - time.monotonic()
            if process.returncode is None and remaining > 0:
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(process.wait(), timeout=remaining)
        finally:
            await self.abort(deadline_at=deadline_at)

    async def abort(self, *, deadline_at: float | None = None) -> None:
        """Force-close a failed or cancelled transport without an LSP handshake."""
        if deadline_at is None:
            deadline_at = time.monotonic() + ABORT_TIMEOUT
        cleanup = asyncio.create_task(self._abort_impl(deadline_at=deadline_at))
        cancelled = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                cancelled = True
        cleanup.result()
        if cancelled:
            raise asyncio.CancelledError

    async def _abort_impl(self, *, deadline_at: float) -> None:
        """Finish force-close once started, even if the owner is cancelled."""
        self._closing = True
        process = self._process
        reader_task = self._reader_task
        stderr_task = self._stderr_task
        stderr_capture = self._stderr_capture
        process_wait_task = self._process_wait_task

        current_task = asyncio.current_task()
        if process_wait_task is not None and process_wait_task is not current_task:
            if not process_wait_task.done():
                process_wait_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await process_wait_task

        if reader_task is not None:
            reader_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await reader_task

        response_tasks = tuple(self._server_response_tasks)
        for task in response_tasks:
            if not task.done():
                task.cancel()
        if response_tasks:
            await asyncio.gather(*response_tasks, return_exceptions=True)
        self._server_response_tasks.clear()

        if process is not None and process.stdin is not None:
            with suppress(Exception):
                process.stdin.close()

        if process is not None and process.returncode is None:
            with suppress(ProcessLookupError):
                process.terminate()
            remaining = self._cleanup_remaining(deadline_at)
            graceful_remaining = max(0.0, remaining - _FORCE_CLOSE_RESERVE)
            if graceful_remaining > 0:
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(process.wait(), timeout=graceful_remaining)
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                remaining = self._cleanup_remaining(deadline_at)
                if remaining > 0:
                    with suppress(asyncio.TimeoutError, Exception):
                        await asyncio.wait_for(process.wait(), timeout=remaining)

        await self._settle_stderr_task(
            stderr_task,
            stderr_capture,
            deadline_at=deadline_at,
        )

        if process is not None and process.stdin is not None:
            remaining = self._cleanup_remaining(deadline_at)
            if remaining > 0:
                with suppress(asyncio.TimeoutError, Exception):
                    await asyncio.wait_for(
                        process.stdin.wait_closed(),
                        timeout=remaining,
                    )

        self._fail_all_pending("LSP server aborted")
        if process is None or process.returncode is not None:
            self._reset_runtime_state()
        else:
            self._reader_task = None
            self._process_wait_task = None
            self._transport_failed = True
            self._initialized = False

    @staticmethod
    def _cleanup_remaining(deadline_at: float | None) -> float:
        if deadline_at is None:
            return ABORT_TIMEOUT
        return max(0.0, min(ABORT_TIMEOUT, deadline_at - time.monotonic()))

    async def _settle_stderr_task(
        self,
        task: asyncio.Task[None] | None,
        capture: LspStderrCapture,
        *,
        deadline_at: float,
    ) -> None:
        """Wait for stderr EOF after reaping, then cancel within the deadline."""
        if task is None:
            return
        if not task.done():
            remaining = max(0.0, deadline_at - time.monotonic())
            if remaining > 0:
                with suppress(asyncio.TimeoutError, asyncio.CancelledError):
                    await asyncio.wait_for(asyncio.shield(task), timeout=remaining)
        if not task.done():
            capture.record_error(
                "stderr reader did not reach EOF before cleanup deadline"
            )
            task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task
        if self._stderr_task is task:
            self._stderr_task = None

    # === Internal: Request/Response ===

    async def _send_request(
        self,
        method: str,
        params: dict[str, Any],
        timeout: float = REQUEST_TIMEOUT,
    ) -> Any:
        """Send a JSON-RPC request and wait for the matching response."""
        if self._process is None or self._process.stdin is None:
            raise LspClientError("LSP server not running")

        self._request_id += 1
        req_id = self._request_id

        message = {
            "jsonrpc": LSP_PROTOCOL_VERSION,
            "id": req_id,
            "method": method,
            "params": params,
        }

        future: asyncio.Future[Any] = asyncio.get_event_loop().create_future()
        self._pending[req_id] = future

        try:
            await self._write_message(message)
            return await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError as error:
            raise LspRequestTimedOut(
                f"LSP request '{method}' timed out after {timeout}s"
            ) from error
        finally:
            pending = self._pending.pop(req_id, None)
            if pending is future and not future.done():
                future.cancel()

    async def _send_notification(
        self,
        method: str,
        params: dict[str, Any],
    ) -> None:
        """Send a JSON-RPC notification (no response expected)."""
        message = {
            "jsonrpc": LSP_PROTOCOL_VERSION,
            "method": method,
            "params": params,
        }
        await self._write_message(message)

    async def _write_message(self, message: dict[str, Any]) -> None:
        """Write a JSON-RPC message to the server's stdin."""
        frame = protocol.encode_message(message)
        async with self._stdin_write_lock:
            process = self._process
            if process is None or process.stdin is None:
                raise LspClientError("LSP server not running")
            try:
                process.stdin.write(frame)
                await process.stdin.drain()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self._report_transport_failure(
                    f"protocol write failed: {type(error).__name__}",
                    process.returncode,
                )
                self._force_kill_failed_process(
                    process,
                    operation="protocol_write_force_kill_failed",
                )
                raise

    # === Internal: Response Reader ===

    async def _watch_process_exit(self, process: asyncio.subprocess.Process) -> None:
        """Observe process exit even when a descendant keeps stdout open."""
        try:
            while process.returncode is None:
                await asyncio.sleep(_PROCESS_EXIT_POLL_INTERVAL)
        except asyncio.CancelledError:
            return
        if self._process is process:
            self._report_transport_failure("process exited", process.returncode)
            if not self._closing:
                await self._settle_stderr_task(
                    self._stderr_task,
                    self._stderr_capture,
                    deadline_at=time.monotonic() + _UNEXPECTED_EXIT_STDERR_GRACE,
                )

    async def _drain_stderr(
        self,
        process: asyncio.subprocess.Process,
        capture: LspStderrCapture,
    ) -> None:
        """Continuously drain stderr without parsing lines or blocking stdout."""
        stderr = process.stderr
        if stderr is None:
            capture.mark_finalized()
            return
        try:
            while chunk := await stderr.read(_STDERR_READ_BYTES):
                capture.append(chunk)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            capture.record_error(error)
            self._report_transport_failure(
                f"stderr reader failed: {type(error).__name__}",
                process.returncode,
            )
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                except Exception as cleanup_error:
                    capture.record_cleanup_error(
                        "stderr_force_kill_failed",
                        cleanup_error,
                    )
                    logger.warning(
                        "Failed to kill LSP after stderr reader failure: "
                        "lang=%s error_type=%s",
                        self._language_id_string,
                        type(cleanup_error).__name__,
                    )
            logger.warning(
                "LSP stderr reader failed: lang=%s error_type=%s",
                self._language_id_string,
                type(error).__name__,
            )
        finally:
            capture.mark_finalized()

    def _report_transport_failure(self, reason: str, returncode: int | None) -> None:
        """Notify once, plus one later refinement from unknown to known exit code."""
        bounded_reason = " ".join(reason.split())[:256] or "transport closed"
        self._transport_failed = True
        if self._transport_failure_reason is None:
            self._transport_failure_reason = bounded_reason
        self._fail_all_pending(bounded_reason)
        if self._closing:
            return
        is_returncode_refinement = (
            self._exit_reported
            and self._reported_returncode is None
            and returncode is not None
        )
        if self._exit_reported and not is_returncode_refinement:
            return
        self._exit_reported = True
        self._reported_returncode = returncode
        callback = self._on_unexpected_exit
        if callback is None:
            return
        try:
            callback(self, bounded_reason, returncode)
        except Exception as error:
            self._transport_failure_callback_error_type = type(error).__name__
            logger.warning(
                "LSP unexpected-exit callback failed: error_type=%s",
                type(error).__name__,
            )

    async def _read_responses(self) -> None:
        """Read and dispatch JSON-RPC messages until EOF or transport failure."""
        if self._process is None or self._process.stdout is None:
            return

        process = self._process
        stdout = self._process.stdout
        failure_reason: str | None = None
        try:
            while True:
                try:
                    header_bytes = await stdout.readuntil(b"\r\n\r\n")
                except asyncio.CancelledError:
                    return
                except asyncio.LimitOverrunError as error:
                    raise LspProtocolFramingError(
                        "LSP response header exceeds the stream bound"
                    ) from error
                except asyncio.IncompleteReadError:
                    failure_reason = "server stdout closed"
                    logger.debug(
                        "LSP server stdout closed (lang=%s)", self._language_id_string
                    )
                    return

                content_length = protocol.parse_content_length(header_bytes)
                try:
                    body_bytes = await stdout.readexactly(content_length)
                except asyncio.CancelledError:
                    return
                except asyncio.IncompleteReadError:
                    failure_reason = "server stdout closed mid-message"
                    logger.debug(
                        "LSP server stdout closed mid-message (lang=%s)",
                        self._language_id_string,
                    )
                    return

                self._dispatch_message(protocol.decode_message(body_bytes))
        except Exception as error:
            failure_reason = f"response reader error: {type(error).__name__}"
            logger.debug(
                "LSP response reader stopped: error_type=%s",
                type(error).__name__,
            )
        finally:
            if failure_reason is not None:
                # Give asyncio's subprocess transport one event-loop turn to
                # publish a concrete return code before the EOF fallback.
                await asyncio.sleep(0)
                self._report_transport_failure(failure_reason, process.returncode)
                self._force_kill_failed_process(
                    process,
                    operation="response_reader_force_kill_failed",
                )

    def _force_kill_failed_process(
        self,
        process: asyncio.subprocess.Process,
        *,
        operation: str,
    ) -> None:
        """Best-effort containment after a fatal transport/protocol failure."""
        if self._closing or process.returncode is not None:
            return
        try:
            process.kill()
        except ProcessLookupError:
            pass
        except Exception as cleanup_error:
            self._stderr_capture.record_cleanup_error(operation, cleanup_error)
            logger.warning(
                "Failed to kill LSP after transport failure: "
                "lang=%s operation=%s error_type=%s",
                self._language_id_string,
                operation,
                type(cleanup_error).__name__,
            )

    def _report_protocol_message_failure(
        self,
        error: LspProtocolMessageError,
    ) -> None:
        process = self._process
        returncode = process.returncode if process is not None else None
        self._report_transport_failure(
            f"protocol message error: {type(error).__name__}",
            returncode,
        )
        if process is not None:
            self._force_kill_failed_process(
                process,
                operation="protocol_message_force_kill_failed",
            )

    def _dispatch_message(self, message: dict[str, Any]) -> None:
        """Route an incoming JSON-RPC message."""
        protocol.validate_message(message)
        if "method" in message:
            method = message["method"]
            params = message.get("params", {})
            if "id" in message:
                self._handle_server_request(message["id"], method, params)
            elif method == "textDocument/publishDiagnostics":
                self._handle_publish_diagnostics(params)
            return

        req_id = message["id"]
        future = self._pending.get(req_id)
        if future is None or future.done():
            return
        self._pending.pop(req_id, None)
        if "error" in message:
            code = _safe_protocol_error_code(message["error"].get("code"))
            future.set_exception(LspServerError(code))
        else:
            future.set_result(message["result"])

    def _handle_publish_diagnostics(self, params: dict[str, Any]) -> None:
        """Process a textDocument/publishDiagnostics notification."""
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri:
            raise LspProtocolMessageError(
                "LSP diagnostics uri must be a non-empty string"
            )
        published_version = params.get("version")
        if published_version is not None and type(published_version) is not int:
            raise LspProtocolMessageError("LSP diagnostics version must be an integer")
        current_version = self._document_versions.get(uri, 0)
        if (
            type(published_version) is int
            and current_version
            and published_version < current_version
        ):
            logger.debug(
                "Ignoring stale diagnostics: lang=%s version=%s current=%s",
                self._language_id_string,
                published_version,
                current_version,
            )
            return
        items = self._decode_diagnostics(params.get("diagnostics"))

        # publishDiagnostics is a full replacement for this document. Keeping
        # the key for an empty list is essential: it signals that stale errors
        # were explicitly cleared by the server.
        self._diagnostics_buffer[uri] = items
        self._diagnostics_snapshots[uri] = items
        self._diagnostic_generations[uri] = self._diagnostic_generations.get(uri, 0) + 1
        self._diagnostic_document_versions[uri] = (
            published_version if type(published_version) is int else current_version
        )
        self._diagnostics_changed.set()

    async def _pull_document_diagnostics(self, file_path: Path) -> None:
        if not self._supports_pull_diagnostics:
            return
        uri = self._file_uri(file_path)
        params: dict[str, Any] = {"textDocument": {"uri": uri}}
        if result_id := self._diagnostic_result_ids.get(uri):
            params["previousResultId"] = result_id
        result = await self._send_request(
            "textDocument/diagnostic", params, timeout=REQUEST_TIMEOUT
        )
        try:
            self._store_pull_diagnostics_result(uri, result)
        except LspProtocolMessageError as error:
            self._report_protocol_message_failure(error)
            raise

    def _store_pull_diagnostics_result(self, uri: str, result: object) -> None:
        """Validate and store one method-specific pull diagnostics payload."""
        if not isinstance(result, dict):
            raise LspProtocolMessageError(
                "LSP pull diagnostics result must be a JSON object"
            )
        kind = result.get("kind")
        if kind == "unchanged":
            items = list(self._diagnostics_snapshots.get(uri, []))
        elif kind == "full":
            items = self._decode_diagnostics(result.get("items"))
        else:
            raise LspProtocolMessageError("LSP pull diagnostics kind is invalid")
        result_id = result.get("resultId")
        if result_id is not None and not isinstance(result_id, str):
            raise LspProtocolMessageError(
                "LSP pull diagnostics resultId must be a string"
            )
        if isinstance(result_id, str):
            self._diagnostic_result_ids[uri] = result_id
        self._diagnostics_buffer[uri] = items
        self._diagnostics_snapshots[uri] = items
        self._diagnostic_generations[uri] = self._diagnostic_generations.get(uri, 0) + 1
        self._diagnostic_document_versions[uri] = self._document_versions.get(uri, 0)
        self._diagnostics_changed.set()

    def _handle_server_request(
        self, request_id: int | str, method: str, params: dict[str, Any]
    ) -> None:
        if method == "workspace/configuration":
            items = params.get("items", [])
            result: Any = [{} for _ in items] if isinstance(items, list) else []
        else:
            # Registration, progress and diagnostic refresh requests do not
            # require product-specific state in this minimal client.
            result = None
        task = asyncio.create_task(
            self._write_message(
                {
                    "jsonrpc": LSP_PROTOCOL_VERSION,
                    "id": request_id,
                    "result": result,
                }
            )
        )
        self._server_response_tasks.add(task)
        task.add_done_callback(self._server_response_done)

    def _server_response_done(self, task: asyncio.Task[None]) -> None:
        self._server_response_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            self._report_transport_failure(
                f"server response write failed: {type(error).__name__}",
                self._process.returncode if self._process is not None else None,
            )

    def _fail_all_pending(self, reason: str) -> None:
        """Fail all outstanding requests (used on server crash / shutdown)."""
        for future in self._pending.values():
            if not future.done():
                future.set_exception(LspClientError(reason))
                # Retrieve the exception so asyncio does not warn about
                # "Future exception was never retrieved".
                future.exception()
        self._pending.clear()

    def _reset_runtime_state(self) -> None:
        self._process = None
        self._reader_task = None
        self._stderr_task = None
        self._process_wait_task = None
        self._server_response_tasks.clear()
        self._transport_failed = False
        self._transport_failure_reason = None
        self._transport_failure_callback_error_type = None
        self._initialized = False
        self._diagnostics_buffer.clear()
        self._diagnostics_snapshots.clear()
        self._diagnostic_generations.clear()
        self._diagnostic_document_versions.clear()
        self._diagnostic_result_ids.clear()
        self._document_versions.clear()
        self._supports_pull_diagnostics = False

    # Keep the original helper signatures for callers of LspClient.
    @classmethod
    def _decode_diagnostics(cls, diagnostics_raw: object) -> list[Diagnostic]:
        return protocol.decode_diagnostics(diagnostics_raw)

    @classmethod
    def _validate_active_result(cls, method: str, result: object) -> None:
        protocol.validate_active_result(method, result)

    @classmethod
    def _valid_location(cls, value: object, *, allow_link: bool = True) -> bool:
        return protocol.valid_location(value, allow_link=allow_link)

    @classmethod
    def _valid_range(cls, value: object) -> bool:
        return protocol.valid_range(value)

    @staticmethod
    def _valid_position(value: object) -> bool:
        return protocol.valid_position(value)

    @classmethod
    def _valid_symbols(cls, values: list[object]) -> bool:
        return protocol.valid_symbols(values)

    def _file_uri(self, file_path: Path) -> str:
        return protocol.file_uri(file_path)
