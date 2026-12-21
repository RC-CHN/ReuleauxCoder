"""Remote relay tool backend implementation."""

from __future__ import annotations

import base64
import binascii
import concurrent.futures
import hashlib
import math
import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from reuleauxcoder.domain.runtime.notification_kind import UIEventBusPort
from reuleauxcoder.domain.agent.tool_outcome import (
    ToolErrorKind,
    ToolOutcome,
    ToolOutcomeStatus,
    ToolRetentionHint,
    ToolRetentionStrategy,
)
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
from reuleauxcoder.domain.workspace import (
    DEFAULT_SEARCH_LIMITS,
    DEFAULT_READ_MAX_CHARS,
    WorkspaceDocumentSnapshot,
    WorkspaceEntry,
    WorkspaceError,
    WorkspaceErrorCode,
    WorkspaceGlobResult,
    WorkspaceListResult,
    WorkspaceMutationReceipt,
    WorkspaceMutationResult,
    WorkspaceMutationVerification,
    WorkspaceRevision,
    WorkspaceSearchLimits,
    WorkspaceSearchMatch,
    WorkspaceSearchResult,
    WorkspaceTextPage,
    glob_paths_via_primitives,
)
from reuleauxcoder.extensions.remote_exec.errors import (
    PeerNotFoundError,
    RemoteExecError,
)
from reuleauxcoder.extensions.remote_exec.protocol import (
    ExecToolRequest,
    ToolStreamChunk,
    WorkspaceRequest,
)
from reuleauxcoder.extensions.remote_exec.server import RelayServer
from reuleauxcoder.extensions.tools.backend import ExecutionContext, ToolBackend

_REMOTE_PROCESS_START_ACK_SECONDS = 2
_REMOTE_PROCESS_CONTROL_ACK_SECONDS = 2


class RemoteRelayToolBackend(ToolBackend):
    """Backend that forwards tool execution to a remote peer via the relay server."""

    backend_id = "remote_relay"

    def __init__(
        self,
        relay_server: RelayServer,
        context: ExecutionContext | None = None,
        ui_bus: UIEventBusPort | None = None,
    ):
        super().__init__(context or ExecutionContext(execution_target="remote"))
        self.relay_server = relay_server
        self.ui_bus = ui_bus
        self.workspace = RemoteWorkspacePort(self)
        self.process = RemoteProcessPort(self)

    def clone_for_scope(self, scope: str) -> RemoteRelayToolBackend:
        """Rebuild remote adapters while sharing only the relay transport."""
        del scope
        context = ExecutionContext(
            peer_id=self.context.peer_id,
            cwd=self.context.cwd,
            workspace_root=self.context.workspace_root,
            execution_target=self.context.execution_target,
            remote_stream_handler=self.context.remote_stream_handler,
            cancellation_event=None,
        )
        return RemoteRelayToolBackend(
            relay_server=self.relay_server,
            context=context,
            ui_bus=self.ui_bus,
        )

    def resolve_peer_id(self) -> str:
        peer_id = self.context.peer_id
        if peer_id is None:
            peer = self.relay_server.registry.pick_default_peer()
            if peer is None:
                raise WorkspaceError(
                    WorkspaceErrorCode.IO_ERROR,
                    "no remote peer is currently connected",
                )
            peer_id = peer.peer_id
        return peer_id

    def supports_capability(self, capability: str) -> bool:
        try:
            peer = self.relay_server.registry.get(self.resolve_peer_id())
        except WorkspaceError:
            return False
        return bool(
            peer is not None
            and int(peer.meta.get("protocol_version", 1)) >= 2
            and capability in peer.capabilities
        )

    def exec_tool(self, tool_name: str, args: dict[str, Any]) -> str:
        """Execute a tool on the remote peer and return the text result.

        If no peer is explicitly selected, picks the single online peer (MVP).
        """
        return self.exec_tool_outcome(tool_name, args).model_text

    def exec_tool_outcome(self, tool_name: str, args: dict[str, Any]) -> ToolOutcome:
        """Adapt protocol-v1 execution into the canonical Host outcome."""
        peer_id = self.context.peer_id
        if peer_id is None:
            peer = self.relay_server.registry.pick_default_peer()
            if peer is None:
                return _remote_failure("Error: no remote peer is currently connected")
            peer_id = peer.peer_id

        timeout = None
        if tool_name == "shell":
            timeout = args.get("timeout", 120)
            if timeout <= 0:
                return _remote_failure(
                    "Legacy shell execution requires an explicit positive timeout. "
                    "Use a bound process-session backend for background work; "
                    "the command was not started.",
                    metadata={"executed": False},
                )
        else:
            timeout = 30

        request = ExecToolRequest(
            tool_name=tool_name,
            args=args,
            cwd=self.context.cwd,
            timeout_sec=timeout,
        )

        downstream_stream_handler = self._build_stream_handler(tool_name)
        captured = {"stdout": [], "stderr": []}

        def stream_handler(chunk: ToolStreamChunk) -> None:
            captured.setdefault(chunk.chunk_type, []).append(chunk.data)
            if downstream_stream_handler is not None:
                downstream_stream_handler(chunk)

        try:
            result = self.relay_server.send_exec_request(
                peer_id=peer_id,
                request=request,
                timeout_sec=timeout,
                stream_handler=stream_handler,
            )
        except PeerNotFoundError:
            return _remote_failure(f"Error: peer '{peer_id}' is not online")
        except RemoteExecError as e:
            if e.code == "REMOTE_TIMEOUT" and tool_name == "shell":
                return ToolOutcome(
                    status=ToolOutcomeStatus.TIMED_OUT,
                    content=(
                        f"[system] Remote command timed out after {timeout}s; "
                        "output captured until transport timeout."
                    ),
                    stdout="".join(captured["stdout"]).strip(),
                    stderr="".join(captured["stderr"]).strip(),
                    error_kind=ToolErrorKind.INTERRUPTED,
                    metadata={"remote_error_code": e.code},
                    retention_hint=ToolRetentionHint(
                        strategy=ToolRetentionStrategy.TAIL
                    ),
                )
            return _remote_failure(
                f"Error [{e.code}]: {e.message}", metadata={"remote_error_code": e.code}
            )
        except Exception as e:
            return _remote_failure(f"Error executing {tool_name} remotely: {e}")

        if result.ok:
            return ToolOutcome(content=result.result, metadata=dict(result.meta))
        error_msg = result.error_message or "unknown remote error"
        return _remote_failure(
            f"Error [{result.error_code or 'REMOTE_TOOL_ERROR'}]: {error_msg}",
            metadata={
                **dict(result.meta),
                "remote_error_code": result.error_code or "REMOTE_TOOL_ERROR",
            },
        )

    def _build_stream_handler(self, tool_name: str):
        remote_stream_handler = self.current_stream_handler() or getattr(
            self.context,
            "remote_stream_handler",
            None,
        )
        if tool_name != "shell" and remote_stream_handler is None:
            return None
        if (
            tool_name == "shell"
            and self.ui_bus is None
            and not callable(remote_stream_handler)
        ):
            return None

        def _handle(chunk: ToolStreamChunk) -> None:
            if not chunk.data:
                return
            if callable(remote_stream_handler):
                try:
                    remote_stream_handler(tool_name, chunk)
                except Exception:
                    pass
            elif tool_name == "shell" and self.ui_bus is not None:
                self.ui_bus.emit_remote_stream(
                    tool_name=tool_name,
                    stream=chunk.chunk_type,
                    chunk=chunk.data,
                )

        return _handle


def _remote_failure(
    message: str, *, metadata: dict[str, object] | None = None
) -> ToolOutcome:
    return ToolOutcome(
        status=ToolOutcomeStatus.FAILED,
        content=message,
        error_kind=ToolErrorKind.EXECUTION,
        metadata=metadata or {},
    )


class RemoteWorkspacePort:
    """WorkspacePort adapter backed by generic peer primitives."""

    def __init__(self, backend: RemoteRelayToolBackend):
        self.backend = backend
        self.root = Path(backend.context.workspace_root or backend.context.cwd or "/")

    def resolve(self, path: str | Path) -> Path:
        value = Path(path)
        return value if value.is_absolute() else self.root / value

    def _request(self, operation: str, **args: Any) -> dict[str, Any]:
        try:
            result = self.backend.relay_server.send_workspace_request(
                self.backend.resolve_peer_id(),
                WorkspaceRequest(
                    operation=operation,
                    args=args,
                    cwd=self.backend.context.cwd,
                ),
            )
        except WorkspaceError:
            raise
        except Exception as error:
            raise WorkspaceError(WorkspaceErrorCode.IO_ERROR, str(error)) from error
        if not result.ok:
            try:
                code = WorkspaceErrorCode(result.error_code or "io_error")
            except ValueError:
                code = WorkspaceErrorCode.IO_ERROR
            receipt_data = result.data.get("mutation_receipt")
            receipt = (
                WorkspaceMutationReceipt.from_dict(receipt_data)
                if isinstance(receipt_data, dict)
                else None
            )
            raise WorkspaceError(
                code,
                result.error_message or "remote workspace operation failed",
                mutation_receipt=receipt,
            )
        return result.data

    def read_text(self, path: str | Path) -> str:
        return str(self._request("fs.read_text", path=str(path)).get("content", ""))

    def read_bytes(self, path: str | Path, *, max_bytes: int) -> bytes:
        if type(max_bytes) is not int or max_bytes < 1:
            raise WorkspaceError(
                WorkspaceErrorCode.INVALID_PATH, "max_bytes must be a positive integer"
            )
        if not self.backend.supports_capability("workspace.fs.read_bytes"):
            raise WorkspaceError(
                WorkspaceErrorCode.IO_ERROR,
                "Remote peer does not support bounded binary reads; upgrade the peer",
            )
        data = self._request("fs.read_bytes", path=str(path), max_bytes=max_bytes)
        encoded = data.get("data")
        if not isinstance(encoded, str):
            raise WorkspaceError(
                WorkspaceErrorCode.IO_ERROR, "remote binary read omitted data"
            )
        try:
            content = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as error:
            raise WorkspaceError(
                WorkspaceErrorCode.IO_ERROR, "invalid remote binary data"
            ) from error
        if len(content) > max_bytes:
            raise WorkspaceError(
                WorkspaceErrorCode.IO_ERROR, "remote binary read exceeded its byte limit"
            )
        return content

    def read_text_page(
        self,
        path: str | Path,
        *,
        offset: int = 1,
        limit: int = 2000,
        max_chars: int = DEFAULT_READ_MAX_CHARS,
    ) -> WorkspaceTextPage:
        self.backend.resolve_peer_id()
        if not self.backend.supports_capability("workspace.fs.read_text_page"):
            raise WorkspaceError(
                WorkspaceErrorCode.IO_ERROR,
                "Remote peer does not support paged reads; upgrade the peer, or use "
                "override=true to explicitly read the full file.",
            )
        data = self._request(
            "fs.read_text_page",
            path=str(path),
            offset=offset,
            limit=limit,
            max_chars=max_chars,
        )
        lines = data.get("lines")
        total = data.get("total_lines")
        if (
            not isinstance(lines, list)
            or any(not isinstance(line, str) for line in lines)
            or len(lines) > limit
            or sum(map(len, lines)) > max_chars
            or (total is not None and (type(total) is not int or total < 0))
            or type(data.get("has_more")) is not bool
            or type(data.get("truncated")) is not bool
        ):
            raise WorkspaceError(
                WorkspaceErrorCode.IO_ERROR, "invalid remote text page"
            )
        return WorkspaceTextPage(
            tuple(lines), total, data["has_more"], data["truncated"]
        )

    def snapshot_text(self, path: str | Path) -> WorkspaceDocumentSnapshot:
        if self.backend.supports_capability("workspace.fs.snapshot_text"):
            data = self._request("fs.snapshot_text", path=str(path))
            revision = data.get("revision")
            if not isinstance(revision, dict):
                raise WorkspaceError(
                    WorkspaceErrorCode.IO_ERROR,
                    "remote snapshot omitted its revision",
                )
            content = data.get("content")
            return WorkspaceDocumentSnapshot(
                resolved_path=str(data.get("resolved_path") or self.resolve(path)),
                content=content if isinstance(content, str) else None,
                revision=WorkspaceRevision.from_dict(revision),
            )

        try:
            content = self.read_text(path)
        except WorkspaceError as error:
            if error.code is not WorkspaceErrorCode.NOT_FOUND:
                raise
            return WorkspaceDocumentSnapshot(
                resolved_path=str(self.resolve(path)),
                content=None,
                revision=WorkspaceRevision(
                    exists=False,
                    sha256=None,
                    size_bytes=0,
                    authoritative=False,
                ),
            )
        encoded = content.encode("utf-8")
        return WorkspaceDocumentSnapshot(
            resolved_path=str(self.resolve(path)),
            content=content,
            revision=WorkspaceRevision(
                exists=True,
                sha256=hashlib.sha256(encoded).hexdigest(),
                size_bytes=len(encoded),
                authoritative=False,
            ),
        )

    def stat_entry(self, path: str | Path) -> WorkspaceEntry:
        item = self._request("fs.stat", path=str(path))["entry"]
        return _workspace_entry(item)

    def write_text_verified(
        self,
        path: str | Path,
        content: str,
        *,
        expected_revision: WorkspaceRevision | None = None,
    ) -> WorkspaceMutationResult:
        if self.backend.supports_capability("workspace.fs.write_text_verified"):
            args: dict[str, Any] = {"path": str(path), "content": content}
            if expected_revision is not None:
                args["expected_revision"] = expected_revision.to_dict()
            return self._verified_mutation_result(
                self._request("fs.write_text_verified", **args)
            )

        before = self.snapshot_text(path)
        try:
            data = self._request(
                "fs.write_text_atomic",
                path=str(path),
                content=content,
            )
        except WorkspaceError as error:
            raise self._legacy_mutation_error(
                error,
                path=path,
                before=before.revision,
                intended_content=content,
                expected_revision=expected_revision,
            ) from error
        old_content = data.get("old_content")
        return WorkspaceMutationResult(
            old_content=(
                old_content if isinstance(old_content, str) else before.content
            ),
            new_content=content,
            receipt=self._legacy_mutation_receipt(
                path=path,
                before=before.revision,
                intended_content=content,
                expected_revision=expected_revision,
                atomic_replace=True,
            ),
        )

    def replace_exact_verified(
        self,
        path: str | Path,
        old: str,
        new: str,
        *,
        expected_revision: WorkspaceRevision | None = None,
    ) -> WorkspaceMutationResult:
        if self.backend.supports_capability("workspace.fs.replace_exact_verified"):
            args: dict[str, Any] = {
                "path": str(path),
                "old": old,
                "new": new,
            }
            if expected_revision is not None:
                args["expected_revision"] = expected_revision.to_dict()
            return self._verified_mutation_result(
                self._request("fs.replace_exact_verified", **args)
            )

        before = self.snapshot_text(path)
        prepared_content = before.content or ""
        intended_content = (
            prepared_content.replace(old, new, 1)
            if prepared_content.count(old) == 1
            else prepared_content
        )
        try:
            data = self._request(
                "fs.replace_exact_atomic",
                path=str(path),
                old=old,
                new=new,
            )
        except WorkspaceError as error:
            raise self._legacy_mutation_error(
                error,
                path=path,
                before=before.revision,
                intended_content=intended_content,
                expected_revision=expected_revision,
            ) from error
        old_content = data.get("old_content")
        new_content = data.get("new_content")
        actual_old = old_content if isinstance(old_content, str) else before.content
        actual_new = new_content if isinstance(new_content, str) else ""
        return WorkspaceMutationResult(
            old_content=actual_old,
            new_content=actual_new,
            receipt=self._legacy_mutation_receipt(
                path=path,
                before=before.revision,
                intended_content=actual_new,
                expected_revision=expected_revision,
                atomic_replace=True,
            ),
        )

    @staticmethod
    def _verified_mutation_result(data: dict[str, Any]) -> WorkspaceMutationResult:
        receipt = data.get("mutation_receipt")
        if not isinstance(receipt, dict):
            raise WorkspaceError(
                WorkspaceErrorCode.IO_ERROR,
                "remote verified mutation omitted its receipt",
            )
        old_content = data.get("old_content")
        new_content = data.get("new_content")
        return WorkspaceMutationResult(
            old_content=old_content if isinstance(old_content, str) else None,
            new_content=new_content if isinstance(new_content, str) else "",
            receipt=WorkspaceMutationReceipt.from_dict(receipt),
        )

    def _legacy_mutation_receipt(
        self,
        *,
        path: str | Path,
        before: WorkspaceRevision,
        intended_content: str,
        expected_revision: WorkspaceRevision | None,
        atomic_replace: bool,
    ) -> WorkspaceMutationReceipt:
        encoded = intended_content.encode("utf-8")
        try:
            observed = self.snapshot_text(path).revision
        except WorkspaceError:
            observed = None
        return WorkspaceMutationReceipt(
            resolved_path=str(self.resolve(path)),
            before=before,
            intended_after_sha256=hashlib.sha256(encoded).hexdigest(),
            intended_size_bytes=len(encoded),
            observed_after=observed,
            atomic_replace=atomic_replace,
            verification=WorkspaceMutationVerification.UNKNOWN,
            expected_before=expected_revision,
            external_change_before_write=(
                expected_revision is not None
                and not expected_revision.same_content(before)
            ),
        )

    def _legacy_mutation_error(
        self,
        error: WorkspaceError,
        *,
        path: str | Path,
        before: WorkspaceRevision,
        intended_content: str,
        expected_revision: WorkspaceRevision | None,
    ) -> WorkspaceError:
        return WorkspaceError(
            error.code,
            error.message,
            mutation_receipt=self._legacy_mutation_receipt(
                path=path,
                before=before,
                intended_content=intended_content,
                expected_revision=expected_revision,
                atomic_replace=False,
            ),
        )

    def list_entries(
        self,
        path: str | Path,
        *,
        recursive: bool = False,
        include_hidden: bool = True,
        max_entries: int = 10_000,
    ) -> WorkspaceListResult:
        data = self._request(
            "fs.list",
            path=str(path),
            recursive=recursive,
            include_hidden=include_hidden,
            max_entries=max_entries,
        )
        entries = tuple(_workspace_entry(item) for item in data.get("entries", []))
        return WorkspaceListResult(entries, truncated=bool(data.get("truncated")))

    def search_text(
        self,
        pattern: str,
        path: str | Path,
        *,
        include: str | None = None,
        exclude_dirs: tuple[str, ...] = (),
        max_files: int = 5_000,
        max_matches: int = 200,
        literal: bool = False,
        include_ignored: bool = False,
        limits: WorkspaceSearchLimits = DEFAULT_SEARCH_LIMITS,
        cancellation: CancellationSignal | None = None,
    ) -> WorkspaceSearchResult:
        if cancellation is not None and cancellation.is_set():
            return WorkspaceSearchResult((), True, ("cancelled",))
        self.backend.resolve_peer_id()
        if not self.backend.supports_capability("workspace.fs.search_text.bounded"):
            raise WorkspaceError(
                WorkspaceErrorCode.IO_ERROR,
                "Remote grep requires an upgraded rcoder-peer with bounded search support",
            )
        data = self._request(
            "fs.search_text",
            path=str(path),
            pattern=pattern,
            literal=literal,
            include=include,
            exclude_dirs=list(exclude_dirs),
            max_files=max_files,
            max_matches=max_matches,
            include_ignored=include_ignored,
            limits=asdict(limits),
        )
        return WorkspaceSearchResult(
            matches=tuple(WorkspaceSearchMatch(**item) for item in data["matches"]),
            truncated=bool(data["truncated"]),
            reasons=tuple(data["reasons"]),
            scanned_files=int(data["scanned_files"]),
            scanned_bytes=int(data["scanned_bytes"]),
        )

    def glob_paths(
        self,
        pattern: str,
        path: str | Path,
        *,
        max_entries: int = 20_000,
        max_matches: int = 100,
    ) -> WorkspaceGlobResult:
        if self.backend.supports_capability("workspace.fs.glob") and _peer_glob_safe(
            pattern
        ):
            data = self._request(
                "fs.glob",
                path=str(path),
                pattern=pattern,
                max_entries=max_entries,
                max_matches=max_matches,
            )
            return WorkspaceGlobResult(
                entries=tuple(
                    _workspace_entry(item) for item in data.get("entries", [])
                ),
                match_count=int(data.get("match_count", 0)),
                listing_truncated=bool(data.get("listing_truncated")),
            )
        return glob_paths_via_primitives(
            self,
            pattern,
            path,
            max_entries=max_entries,
            max_matches=max_matches,
        )


def _workspace_entry(item: dict[str, Any]) -> WorkspaceEntry:
    return WorkspaceEntry(
        path=str(item["path"]),
        relative_path=str(item["relative_path"]),
        name=str(item["name"]),
        is_file=bool(item["is_file"]),
        is_dir=bool(item["is_dir"]),
        size=int(item["size"]),
        mtime=float(item["mtime"]),
        mode=int(item["mode"]),
    )


def _peer_glob_safe(pattern: str) -> bool:
    return "\\" not in pattern and "[" not in pattern and "]" not in pattern


class RemoteProcessPort:
    """ProcessPort over one exact peer's resumable process primitives."""

    backend_name = "remote"

    def __init__(self, backend: RemoteRelayToolBackend):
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
            entry.state = ProcessState.UNKNOWN
            entry.termination_reason = "transport_unknown"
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
            except (
                PeerNotFoundError,
                RemoteExecError,
                concurrent.futures.CancelledError,
            ):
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
        except concurrent.futures.CancelledError:
            return self._snapshot(entry, current)
        except (PeerNotFoundError, RemoteExecError):
            with entry.lock:
                if entry.state is not ProcessState.EXITED:
                    entry.state = ProcessState.UNKNOWN
                    entry.termination_reason = "transport_unknown"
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
            self._request(
                entry,
                "process.interrupt",
                {"process_id": entry.process_id},
            )
        except (PeerNotFoundError, RemoteExecError) as error:
            with entry.lock:
                if entry.state is not ProcessState.EXITED:
                    entry.state = ProcessState.UNKNOWN
                    entry.termination_reason = "transport_unknown"
            raise ProcessOperationUnconfirmed(
                f"remote soft-interrupt delivery could not be confirmed: {error}",
                snapshot=self._snapshot(entry, ProcessCursor()),
            ) from error
        return self._snapshot(entry, ProcessCursor())

    def terminate(
        self,
        session_id: str,
        *,
        reason: str = "terminated",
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
        except (PeerNotFoundError, RemoteExecError):
            with entry.lock:
                if entry.state is not ProcessState.EXITED:
                    entry.state = ProcessState.UNKNOWN
                    entry.termination_reason = "transport_unknown"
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
                    entry,
                    "process.release",
                    {"process_id": entry.process_id},
                )
            except (PeerNotFoundError, RemoteExecError):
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
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=min(32, len(unresolved))
            ) as pool:
                confirmations = tuple(
                    pool.map(
                        lambda entry: self._terminate_entry(
                            entry,
                            reason="shutdown",
                        ),
                        unresolved,
                    )
                )
        unconfirmed = sum(
            not confirmed or entry.state is ProcessState.UNKNOWN
            for entry, confirmed in zip(
                unresolved,
                confirmations,
                strict=True,
            )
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
                    terminated = self.terminate(
                        handle.session_id,
                        reason="cancelled",
                    )
                except ProcessOperationUnconfirmed:
                    termination_unconfirmed = True
                    terminated = self._snapshot(
                        self._lookup(handle.session_id),
                        cursor,
                    )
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
                    self.terminate(
                        handle.session_id,
                        reason="transport_unknown",
                    )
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


def _optional_int(value: object) -> int | None:
    if value is None:
        return None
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
        milliseconds = float(value)
    except (TypeError, ValueError):
        return None
    return milliseconds / 1000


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
    return error.code in {
        "PEER_DISCONNECTED",
        "PEER_NOT_FOUND",
        "REMOTE_TIMEOUT",
    }
