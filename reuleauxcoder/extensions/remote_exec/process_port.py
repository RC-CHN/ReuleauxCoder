"""Remote process sessions, polling and lifecycle management."""

from __future__ import annotations

import math
import threading
import time
import uuid
from collections.abc import Mapping
from concurrent.futures import CancelledError, ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Protocol

from reuleauxcoder.domain.cancellation import CancellationSignal
from reuleauxcoder.domain.process import (
    MAX_PROCESS_INPUT_BYTES,
    ProcessCapacityError,
    ProcessChunk,
    ProcessCursor,
    ProcessHandle,
    ProcessOperationUnconfirmed,
    ProcessOperationUnsupported,
    ProcessResult,
    ProcessSessionNotFound,
    ProcessShutdownReport,
    ProcessSnapshot,
    ProcessState,
    ProcessStreamHandler,
    ProcessStreamMode,
)
from reuleauxcoder.extensions.remote_exec.errors import RemoteExecError
from reuleauxcoder.extensions.remote_exec.protocol import WorkspaceRequest
from reuleauxcoder.extensions.remote_exec.server import RelayServer
from reuleauxcoder.extensions.tools.backend import ExecutionContext

_REMOTE_PROCESS_START_ACK_SECONDS = 2
_REMOTE_PROCESS_CONTROL_ACK_SECONDS = 2


class _ProcessBackend(Protocol):
    context: ExecutionContext
    relay_server: RelayServer

    def resolve_peer_id(self) -> str: ...


class RemoteProcessPort:
    """ProcessPort over one exact peer's resumable process primitives."""

    backend_name = "remote"

    def __init__(self, backend: _ProcessBackend):
        self.backend = backend
        self._entries: dict[str, _RemoteProcessEntry] = {}
        self._lock = threading.RLock()
        self._closing = False

    def start(
        self,
        command: str,
        *,
        cwd: str,
        runtime_timeout: int,
        tty: bool = False,
        env: Mapping[str, str] | None = None,
        idempotency_key: str | None = None,
        stream_handler: ProcessStreamHandler | None = None,
    ) -> ProcessHandle:
        if env:
            raise ProcessOperationUnsupported(
                "the connected remote peer does not accept process environment overrides"
            )
        if tty:
            raise ProcessOperationUnsupported(
                "the connected remote peer does not advertise PTY support"
            )
        with self._lock:
            if self._closing:
                raise RuntimeError("remote process port is shutting down")
        peer_id = self.backend.resolve_peer_id()
        process_id = f"proc_{uuid.uuid4().hex}"
        entry = _RemoteProcessEntry(
            session_id=process_id,
            process_id=process_id,
            peer_id=peer_id,
            stream_mode=ProcessStreamMode.PIPE,
            runtime_timeout=runtime_timeout,
            started_at=time.time(),
            stream_handler=stream_handler,
            start_args={
                "process_id": process_id,
                "idempotency_key": idempotency_key or process_id,
                "command": command,
                "cwd": cwd,
                "tty": False,
                "runtime_timeout_ms": runtime_timeout * 1000,
                "deadline_unix_ms": int((time.time() + runtime_timeout) * 1000)
                if runtime_timeout
                else 0,
            },
        )
        try:
            data = self._request(
                entry,
                "process.start",
                entry.start_args,
                timeout_sec=_REMOTE_PROCESS_START_ACK_SECONDS,
            )
            entry.process_id = str(data.get("process_id", process_id))
            entry.start_confirmed = True
        except RemoteExecError as error:
            if not _ambiguous_remote_start_error(error):
                if error.code in {
                    "path_outside_workspace",
                    "invalid_path",
                    "not_found",
                }:
                    raise FileNotFoundError(error.message) from error
                if error.code == "REMOTE_CAPABILITY_UNAVAILABLE":
                    raise ProcessOperationUnsupported(error.message) from error
                raise RuntimeError(str(error)) from error
            # Delivery may have happened before the transport failed. Keep the
            # reservation and expose unknown rather than losing a real process.
            entry.mark_transport_unknown()
        with self._lock:
            if self._closing:
                try:
                    self._terminate_entry(entry, reason="shutdown")
                finally:
                    raise RuntimeError("remote process port is shutting down")
            self._entries[entry.session_id] = entry
        return ProcessHandle(entry.session_id, entry.stream_mode)

    def poll(
        self,
        session_id: str,
        *,
        cursor: ProcessCursor | None = None,
        wait_ms: int = 0,
        cancellation: CancellationSignal | None = None,
    ) -> ProcessSnapshot:
        if wait_ms < 0:
            raise ValueError("wait_ms must be non-negative")
        entry = self._lookup(session_id)
        concurrent_poll = self._peer_supports(entry.peer_id, "process.poll.concurrent")
        deadline = time.monotonic() + wait_ms / 1000
        while True:
            remaining = min(
                wait_ms, max(0, math.ceil((deadline - time.monotonic()) * 1000))
            )
            snapshot = self._poll_once(
                session_id,
                cursor=cursor,
                wait_ms=remaining if concurrent_poll else min(50, remaining),
                cancellation=cancellation,
            )
            if (
                snapshot.stdout
                or snapshot.stderr
                or snapshot.state is not ProcessState.RUNNING
                or time.monotonic() >= deadline
                or (cancellation is not None and cancellation.is_set())
            ):
                return snapshot

    def _poll_once(
        self,
        session_id: str,
        *,
        cursor: ProcessCursor | None = None,
        wait_ms: int = 0,
        cancellation: CancellationSignal | None = None,
    ) -> ProcessSnapshot:
        entry = self._lookup(session_id)
        current = cursor or ProcessCursor()
        if cancellation is not None and cancellation.is_set():
            return self._snapshot(entry, current)
        if not entry.start_confirmed:
            try:
                data = self._request(
                    entry,
                    "process.start",
                    entry.start_args,
                    timeout_sec=_REMOTE_PROCESS_START_ACK_SECONDS,
                    cancellation=cancellation,
                )
                confirmed_id = str(data.get("process_id", entry.process_id))
                with entry.lock:
                    entry.process_id = confirmed_id
                    entry.start_confirmed = True
                    if entry.state is not ProcessState.EXITED:
                        entry.state = ProcessState.RUNNING
                        entry.termination_reason = None
            except (RemoteExecError, CancelledError):
                return self._snapshot(entry, current)
        try:
            data = self._request(
                entry,
                "process.poll",
                {
                    "process_id": entry.process_id,
                    "stdout_offset": current.stdout_offset,
                    "stderr_offset": current.stderr_offset,
                    "wait_ms": wait_ms,
                },
                timeout_sec=max(1, int(wait_ms / 1000) + 1),
                cancellation=cancellation,
            )
        except CancelledError:
            return self._snapshot(entry, current)
        except RemoteExecError:
            entry.mark_transport_unknown()
            return self._snapshot(entry, current)

        stdout = str(data.get("stdout", ""))
        stderr = str(data.get("stderr", ""))
        response_stdout_offset = int(
            data.get("stdout_offset", current.stdout_offset + len(stdout))
        )
        response_stderr_offset = int(
            data.get("stderr_offset", current.stderr_offset + len(stderr))
        )
        with entry.lock:
            entry.stdout_offset = max(entry.stdout_offset, response_stdout_offset)
            entry.stderr_offset = max(entry.stderr_offset, response_stderr_offset)
            entry.total_stdout_bytes = max(
                entry.total_stdout_bytes,
                int(data.get("total_stdout_bytes", response_stdout_offset)),
            )
            entry.total_stderr_bytes = max(
                entry.total_stderr_bytes,
                int(data.get("total_stderr_bytes", response_stderr_offset)),
            )
            entry.output_truncated = entry.output_truncated or bool(
                data.get("output_truncated", False)
            )
            entry.output_decode_replaced = entry.output_decode_replaced or bool(
                data.get("output_decode_replaced", False)
            )
            state_value = data.get("state")
            done = bool(data.get("done"))
            if entry.state is not ProcessState.EXITED:
                if state_value == "unknown":
                    entry.state = ProcessState.UNKNOWN
                elif state_value == "exited" or done:
                    entry.state = ProcessState.EXITED
                    entry.exit_code = _optional_int(data.get("exit_code"))
                    entry.termination_reason = _remote_termination_reason(data)
                    entry.finished_at = (
                        _milliseconds_to_seconds(data.get("finished_unix_ms"))
                        or time.time()
                    )
                else:
                    entry.state = ProcessState.RUNNING
            if entry.state is not ProcessState.EXITED:
                entry.exit_code = None
                entry.finished_at = None
                if entry.state is ProcessState.RUNNING:
                    entry.termination_reason = None
            started_at = _milliseconds_to_seconds(data.get("started_unix_ms"))
            if started_at is not None:
                entry.started_at = started_at
        if stdout and entry.stream_handler is not None:
            entry.stream_handler(ProcessChunk("stdout", stdout))
        if stderr and entry.stream_handler is not None:
            entry.stream_handler(ProcessChunk("stderr", stderr))
        return self._snapshot(
            entry,
            ProcessCursor(response_stdout_offset, response_stderr_offset),
            stdout=stdout,
            stderr=stderr,
        )

    def write_input(self, session_id: str, data: str) -> int:
        if len(data.encode("utf-8")) > MAX_PROCESS_INPUT_BYTES:
            raise ProcessCapacityError(
                "process input exceeds the 64 KiB per-write limit"
            )
        entry = self._lookup(session_id)
        if entry.stream_mode is not ProcessStreamMode.PTY:
            raise ProcessOperationUnsupported(
                f"session '{session_id}' uses pipe mode; stdin is closed"
            )
        result = self._request(
            entry,
            "process.input",
            {"process_id": entry.process_id, "data": data, "close": False},
        )
        return int(result.get("bytes_written", 0))

    def resize(self, session_id: str, *, rows: int, columns: int) -> None:
        del rows, columns
        entry = self._lookup(session_id)
        raise ProcessOperationUnsupported(
            f"session '{entry.session_id}' does not support remote terminal resize"
        )

    def interrupt(self, session_id: str) -> ProcessSnapshot:
        entry = self._lookup(session_id)
        if entry.state is ProcessState.EXITED:
            return self._snapshot(entry, ProcessCursor())
        if not self._peer_supports(entry.peer_id, "process.interrupt"):
            raise ProcessOperationUnsupported(
                "the connected remote peer does not support soft process interrupts"
            )
        try:
            self._request(entry, "process.interrupt", {"process_id": entry.process_id})
        except RemoteExecError as error:
            entry.mark_transport_unknown()
            raise ProcessOperationUnconfirmed(
                f"remote soft-interrupt delivery could not be confirmed: {error}",
                snapshot=self._snapshot(entry, ProcessCursor()),
            ) from error
        return self._snapshot(entry, ProcessCursor())

    def terminate(
        self, session_id: str, *, reason: str = "terminated"
    ) -> ProcessSnapshot:
        entry = self._lookup(session_id)
        confirmed = self._terminate_entry(entry, reason=reason)
        if not confirmed:
            raise ProcessOperationUnconfirmed(
                "remote process termination delivery could not be confirmed",
                snapshot=self._snapshot(entry, ProcessCursor()),
            )
        return self._snapshot(entry, ProcessCursor())

    def _terminate_entry(self, entry: _RemoteProcessEntry, *, reason: str) -> bool:
        if entry.state is ProcessState.EXITED:
            return True
        operation = (
            "process.terminate"
            if self._peer_supports(entry.peer_id, "process.terminate")
            else "process.cancel"
        )
        try:
            data = self._request(
                entry,
                operation,
                {"process_id": entry.process_id, "reason": reason},
            )
            if bool(data.get("done", operation == "process.cancel")):
                with entry.lock:
                    entry.state = ProcessState.EXITED
                    entry.exit_code = _optional_int(data.get("exit_code"))
                    entry.termination_reason = str(
                        data.get("termination_reason") or reason
                    )
                    entry.finished_at = time.time()
            return True
        except RemoteExecError:
            entry.mark_transport_unknown()
            return False

    def release(self, session_id: str) -> None:
        entry = self._lookup(session_id)
        if entry.state is not ProcessState.EXITED:
            raise RuntimeError(
                f"cannot release unresolved process session '{session_id}'"
            )
        if self._peer_supports(entry.peer_id, "process.release"):
            try:
                self._request(
                    entry, "process.release", {"process_id": entry.process_id}
                )
            except RemoteExecError:
                pass
        with self._lock:
            self._entries.pop(session_id, None)

    def shutdown(self, *, grace_seconds: float = 0.5) -> ProcessShutdownReport:
        del grace_seconds
        with self._lock:
            self._closing = True
            entries = tuple(self._entries.values())
        live = [entry for entry in entries if entry.state is ProcessState.RUNNING]
        unknown = [entry for entry in entries if entry.state is ProcessState.UNKNOWN]
        terminal = [entry for entry in entries if entry.state is ProcessState.EXITED]
        unresolved = [*live, *unknown]
        confirmations: tuple[bool, ...] = ()
        if unresolved:
            terminate = partial(self._terminate_entry, reason="shutdown")
            with ThreadPoolExecutor(max_workers=min(32, len(unresolved))) as pool:
                confirmations = tuple(pool.map(terminate, unresolved))
        unconfirmed = sum(
            not confirmed or entry.state is ProcessState.UNKNOWN
            for entry, confirmed in zip(unresolved, confirmations, strict=True)
        )
        with self._lock:
            self._entries.clear()
        return ProcessShutdownReport(
            total=len(entries),
            already_exited=len(terminal),
            terminated=len(unresolved),
            unknown=unconfirmed,
        )

    def run(
        self,
        command: str,
        *,
        cwd: str,
        timeout: int,
        cancellation_event=None,
        stream_handler=None,
    ) -> ProcessResult:
        handle = self.start(
            command,
            cwd=cwd,
            runtime_timeout=timeout,
            tty=False,
            stream_handler=stream_handler,
        )
        cursor = ProcessCursor()
        stdout: list[str] = []
        stderr: list[str] = []
        unknown_deadline = time.monotonic() + timeout + 5
        while True:
            if cancellation_event is not None and cancellation_event.is_set():
                termination_unconfirmed = False
                try:
                    terminated = self.terminate(handle.session_id, reason="cancelled")
                except ProcessOperationUnconfirmed:
                    termination_unconfirmed = True
                    terminated = self._snapshot(self._lookup(handle.session_id), cursor)
                return ProcessResult(
                    stdout="".join(stdout),
                    stderr="".join(stderr),
                    cancelled=True,
                    output_truncated=terminated.output_truncated,
                    output_decode_replaced=terminated.output_decode_replaced,
                    state_unknown=termination_unconfirmed,
                )
            snapshot = self.poll(handle.session_id, cursor=cursor, wait_ms=50)
            cursor = snapshot.cursor
            stdout.append(snapshot.stdout)
            stderr.append(snapshot.stderr)
            if snapshot.state is ProcessState.RUNNING:
                continue
            if snapshot.state is ProcessState.UNKNOWN:
                if time.monotonic() < unknown_deadline:
                    time.sleep(0.05)
                    continue
                try:
                    self.terminate(handle.session_id, reason="transport_unknown")
                except ProcessOperationUnconfirmed:
                    pass
                return ProcessResult(
                    stdout="".join(stdout),
                    stderr="".join(stderr),
                    output_truncated=snapshot.output_truncated,
                    output_decode_replaced=snapshot.output_decode_replaced,
                    state_unknown=True,
                )
            result = ProcessResult(
                stdout="".join(stdout),
                stderr="".join(stderr),
                exit_code=snapshot.exit_code,
                timed_out=snapshot.termination_reason == "timeout",
                cancelled=snapshot.termination_reason == "cancelled",
                output_truncated=snapshot.output_truncated,
                output_decode_replaced=snapshot.output_decode_replaced,
            )
            self.release(handle.session_id)
            return result

    def _request(
        self,
        entry: _RemoteProcessEntry,
        operation: str,
        args: dict[str, Any],
        *,
        timeout_sec: int = _REMOTE_PROCESS_CONTROL_ACK_SECONDS,
        cancellation: CancellationSignal | None = None,
    ) -> dict[str, Any]:
        result = self.backend.relay_server.send_workspace_request(
            entry.peer_id,
            WorkspaceRequest(
                operation=operation,
                args=args,
                cwd=self.backend.context.cwd,
                timeout_sec=timeout_sec,
            ),
            timeout_sec=timeout_sec,
            **({"cancellation": cancellation} if cancellation is not None else {}),
        )
        if not result.ok:
            raise RemoteExecError(
                result.error_code or "REMOTE_PROCESS_ERROR",
                result.error_message or "remote process operation failed",
            )
        return result.data

    def _peer_supports(self, peer_id: str, capability: str) -> bool:
        peer = self.backend.relay_server.registry.get(peer_id)
        if peer is None:
            return False
        version = int(peer.meta.get("protocol_version", 1))
        return version >= 2 and capability in peer.capabilities

    def _lookup(self, session_id: str) -> _RemoteProcessEntry:
        with self._lock:
            entry = self._entries.get(session_id)
        if entry is None:
            raise ProcessSessionNotFound(
                f"process session '{session_id}' was not found"
            )
        return entry

    def _snapshot(
        self,
        entry: _RemoteProcessEntry,
        cursor: ProcessCursor,
        *,
        stdout: str = "",
        stderr: str = "",
    ) -> ProcessSnapshot:
        with entry.lock:
            return ProcessSnapshot(
                session_id=entry.session_id,
                state=entry.state,
                stream_mode=entry.stream_mode,
                backend=self.backend_name,
                stdout=stdout,
                stderr=stderr,
                cursor=cursor,
                exit_code=entry.exit_code,
                termination_reason=entry.termination_reason,
                started_at=entry.started_at,
                finished_at=entry.finished_at,
                runtime_timeout_seconds=entry.runtime_timeout,
                output_truncated=entry.output_truncated,
                output_decode_replaced=entry.output_decode_replaced,
                total_stdout_bytes=entry.total_stdout_bytes,
                total_stderr_bytes=entry.total_stderr_bytes,
            )


@dataclass(slots=True)
class _RemoteProcessEntry:
    session_id: str
    process_id: str
    peer_id: str
    stream_mode: ProcessStreamMode
    runtime_timeout: int
    started_at: float
    stream_handler: ProcessStreamHandler | None = None
    start_args: dict[str, Any] = field(default_factory=dict)
    start_confirmed: bool = False
    state: ProcessState = ProcessState.RUNNING
    stdout_offset: int = 0
    stderr_offset: int = 0
    total_stdout_bytes: int = 0
    total_stderr_bytes: int = 0
    exit_code: int | None = None
    termination_reason: str | None = None
    finished_at: float | None = None
    output_truncated: bool = False
    output_decode_replaced: bool = False
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def mark_transport_unknown(self) -> None:
        with self.lock:
            if self.state is not ProcessState.EXITED:
                self.state = ProcessState.UNKNOWN
                self.termination_reason = "transport_unknown"


def _optional_int(value: object) -> int | None:
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _milliseconds_to_seconds(value: object) -> float | None:
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return None
    try:
        return float(value) / 1000
    except (TypeError, ValueError):
        return None


def _remote_termination_reason(data: dict[str, Any]) -> str:
    reason = data.get("termination_reason")
    if isinstance(reason, str) and reason:
        return reason
    if bool(data.get("timed_out")):
        return "timeout"
    if bool(data.get("cancelled")):
        return "cancelled"
    return "exit"


def _ambiguous_remote_start_error(error: RemoteExecError) -> bool:
    return error.code in {"PEER_DISCONNECTED", "PEER_NOT_FOUND", "REMOTE_TIMEOUT"}
