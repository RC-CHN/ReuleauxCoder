"""UI-neutral categories shared by runtime notification producers and adapters."""

from enum import Enum
from typing import Any, Protocol


class UIEventKind(Enum):
    """Logical kind for interface-layer events."""

    SYSTEM = "system"
    COMMAND = "command"
    SESSION = "session"
    MODEL = "model"
    MCP = "mcp"
    APPROVAL = "approval"
    VIEW = "view"
    AGENT = "agent"
    CONTEXT = "context"
    REMOTE = "remote"


class UIEventBusPort(Protocol):
    """Notifications emitted by services and extensions."""

    def info(self, message: str, *, kind: UIEventKind) -> None: ...

    def success(self, message: str, *, kind: UIEventKind, **data: Any) -> None: ...

    def warning(
        self, message: str, *, kind: UIEventKind = UIEventKind.SYSTEM, **data: Any
    ) -> None: ...

    def error(self, message: str, *, kind: UIEventKind) -> None: ...

    def debug(self, message: str, *, kind: UIEventKind, **data: Any) -> None: ...

    def emit_remote_stream(self, *, tool_name: str, stream: str, chunk: str) -> None: ...

    def emit_operation_phase(
        self,
        *,
        operation_id: str,
        operation: str,
        phase: str,
        status: str = "running",
        detail: str | None = None,
        started_at: float | None = None,
        elapsed_ms: int | None = None,
        attempt: int | None = None,
        max_attempts: int | None = None,
        cancelable: bool = False,
        endpoint_host: str | None = None,
        error_type: str | None = None,
        agent_id: str | None = None,
        session_generation: int | None = None,
        session_id: str | None = None,
        turn_id: str | None = None,
    ) -> None: ...
