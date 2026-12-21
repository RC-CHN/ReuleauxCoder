"""Compose the remote workspace and process ports for host tools.

This module also preserves the original port imports and glob fallback hook.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from reuleauxcoder.domain.agent.tool_outcome import (
    ToolErrorKind,
    ToolOutcome,
    ToolOutcomeStatus,
    ToolRetentionHint,
    ToolRetentionStrategy,
)
from reuleauxcoder.domain.runtime.notification_kind import UIEventBusPort
from reuleauxcoder.domain.workspace import (
    WorkspaceError,
    WorkspaceErrorCode,
    WorkspaceGlobResult,
    WorkspacePort,
    glob_paths_via_primitives,
)
from reuleauxcoder.extensions.remote_exec.errors import (
    PeerNotFoundError,
    RemoteExecError,
)
from reuleauxcoder.extensions.remote_exec.process_port import (
    RemoteProcessPort,
    _RemoteProcessEntry,
)
from reuleauxcoder.extensions.remote_exec.protocol import (
    ExecToolRequest,
    ToolStreamChunk,
)
from reuleauxcoder.extensions.remote_exec.server import RelayServer
from reuleauxcoder.extensions.remote_exec.workspace_port import (
    RemoteWorkspacePort,
    _peer_glob_safe,
)
from reuleauxcoder.extensions.tools.backend import ExecutionContext, ToolBackend

__all__ = [
    "RemoteRelayToolBackend",
    "RemoteWorkspacePort",
    "RemoteProcessPort",
    "_RemoteProcessEntry",
    "_peer_glob_safe",
    "glob_paths_via_primitives",
]


def _glob_fallback(
    workspace: WorkspacePort,
    pattern: str,
    path: str | Path,
    *,
    max_entries: int = 20_000,
    max_matches: int = 100,
) -> WorkspaceGlobResult:
    # Resolve the legacy backend hook at call time, including for existing ports.
    return glob_paths_via_primitives(
        workspace,
        pattern,
        path,
        max_entries=max_entries,
        max_matches=max_matches,
    )


RemoteWorkspacePort._glob_fallback = staticmethod(_glob_fallback)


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
