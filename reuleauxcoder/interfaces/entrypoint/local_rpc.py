"""Compose the runtime server and in-process RPC connections."""

from dataclasses import dataclass

from reuleauxcoder.app.commands.builtin import create_builtin_command_panel_registry
from reuleauxcoder.app.commands.service import CommandService
from reuleauxcoder.app.rpc.client import RuntimeClient
from reuleauxcoder.app.rpc.server import RuntimeServer
from reuleauxcoder.infrastructure.rpc.peer import RpcPeer
from reuleauxcoder.infrastructure.rpc.transport import MemoryTransport


def create_server(ctx, peer, profile, *, max_no_progress_turns: int | None = None):
    commands = CommandService(
        ctx.agent,
        ctx.config,
        ctx.ui_bus,
        profile,
        ctx.action_registry,
        sessions_dir=ctx.sessions_dir,
        session_exit_time=ctx.session_exit_time,
        skills_service=ctx.skills_service,
        panels=create_builtin_command_panel_registry(),
    )
    server = RuntimeServer(
        commands,
        peer,
        host_mode=ctx.config.remote_exec.enabled and ctx.config.remote_exec.host_mode,
        max_no_progress_turns=max_no_progress_turns,
    )
    configuration = getattr(ctx, "configuration_service", None)
    if configuration is not None:
        from reuleauxcoder.app.rpc.configuration import bind_configuration
        bind_configuration(peer, configuration, allow_checks=not server.host_mode)
        server.configuration_api = True
    ctx.ui_interactor = server.interactions
    return server


@dataclass
class LocalConnection:
    client: RuntimeClient
    server: RuntimeServer

    def close(self):
        try:
            if not self.client.peer.closed.is_set():
                self.client.shutdown()
        finally:
            self.client.close()
            self.server.peer.close()
            # The composition root also owns cleanup after connection loss.
            self.server.shutdown()


def connect_local(
    ctx,
    profile,
    ui_bus,
    interactor,
    *,
    foreground_interactions=False,
    activate=True,
    max_no_progress_turns: int | None = None,
):
    left, right = MemoryTransport.pair()
    frontend, backend = RpcPeer(left), RpcPeer(right)
    client = RuntimeClient(
        frontend, ui_bus, interactor, foreground_interactions=foreground_interactions
    )
    server = create_server(
        ctx, backend, profile, max_no_progress_turns=max_no_progress_turns
    )
    backend.start()
    frontend.start()
    try:
        client.initialize(profile, activate=activate)
    except BaseException:
        client.close()
        backend.close()
        raise
    return LocalConnection(client, server)
