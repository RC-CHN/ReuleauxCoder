"""Stdio backend process and public entry points for embedded JSON-RPC."""

from contextlib import redirect_stdout
import os
import sys

from reuleauxcoder.app.commands.capabilities import UIProfile, UICapability
from reuleauxcoder.infrastructure.persistence.session_store import SessionRestoreError
from reuleauxcoder.infrastructure.rpc.peer import RpcPeer
from reuleauxcoder.infrastructure.rpc.transport import StreamTransport
from reuleauxcoder.interfaces.entrypoint.local_rpc import (
    LocalConnection,
    connect_local,
    create_server,
)

__all__ = ["LocalConnection", "connect_local", "create_server", "run_stdio"]


def run_stdio(options):
    from reuleauxcoder.interfaces.entrypoint.runner import AppRunner

    reader = sys.stdin.buffer
    writer = os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0)
    with redirect_stdout(sys.stderr):
        runner = AppRunner(options)
        server = None
        peer = RpcPeer(StreamTransport(reader, writer))
        try:
            try:
                ctx = runner.initialize()
            except SessionRestoreError as error:
                print(f"rcoder: {error}", file=sys.stderr)
                if options.resume_session_id:
                    print(
                        "Run again without --resume to skip unreadable sessions, "
                        "or choose another session ID.",
                        file=sys.stderr,
                    )
                return 1
            server = create_server(
                ctx, peer, UIProfile("cli", "RPC", frozenset(UICapability))
            )
            peer.start()
            peer.closed.wait()
        finally:
            try:
                if server is not None:
                    server.shutdown()
            finally:
                peer.close()
                peer.wait_closed(timeout=10)
                runner.cleanup()
