"""Worker-owned LSP transport lifecycle, workspace resolution and command availability."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from reuleauxcoder.domain.runtime.performance import PerformanceValue
from reuleauxcoder.extensions.lsp.client import (
    LspClient,
    LspClientError,
    LspServerError,
    LspServerUnavailable,
)
from reuleauxcoder.extensions.lsp.registry import (
    LanguageId,
    LspServerLaunch,
    detect_language,
    get_language_id_string,
    get_server_command,
    resolve_server_launch,
    resolve_workspace_root,
)
from reuleauxcoder.extensions.lsp.status import (
    MAX_RESPWANS,
    MISSING_COMMAND_TTL_SECONDS,
    _KNOWN_LAUNCHER_NAMES,
    AvailabilityCacheKey,
    LspRestartResult,
    LspStatusMixin,
    LspTransportState,
    ToolRequest,
    TransportKey,
    logger,
)


class TransportPoolMixin(LspStatusMixin):
    """Manage one client per language and workspace on the owning event loop."""

    _workspace_roots: dict[TransportKey, Path]
    _availability: dict[LanguageId, bool]
    _negative_availability_until: dict[AvailabilityCacheKey, float]
    _availability_clock: Callable[[], float]
    _stop_event: threading.Event
    _shutdown_deadline_at: float | None

    async def _get_or_create_server(
        self,
        lang: LanguageId,
        file_path: Path,
        *,
        transport_key: TransportKey | None = None,
    ) -> LspClient | None:
        """Get or create an LSP server (called from worker thread)."""
        key = transport_key or self._transport_key(lang, file_path)
        self._ensure_transport_status(key)
        server = self._transports.get(key)
        if server is not None and server.is_usable:
            return server

        count = self._re_spawn_counts.get(key, 0)
        if count >= MAX_RESPWANS:
            logger.error(
                "LSP respawn limit reached: language=%s root_hash=%s limit=%d",
                lang.name,
                self._workspace_identifier(key[1]),
                MAX_RESPWANS,
            )
            status = self._ensure_transport_status(key)
            self._transition_transport(
                key,
                status.generation,
                LspTransportState.ERROR,
                error_type="RespawnLimitReached",
                error_phase="restart",
            )
            return None

        if server is not None:
            await self._discard_transport_async(key, server)
            with self._lock:
                self._re_spawn_counts[key] = count + 1
            if count + 1 >= MAX_RESPWANS:
                status = self._ensure_transport_status(key)
                self._transition_transport(
                    key,
                    status.generation,
                    LspTransportState.ERROR,
                    error_type="RespawnLimitReached",
                    error_phase="restart",
                )
                return None

        return await self._spawn_async(
            lang,
            file_path,
            transport_key=key,
        )

    async def _spawn_async(
        self,
        lang: LanguageId,
        file_path: Path,
        *,
        transport_key: TransportKey | None = None,
    ) -> LspClient | None:
        """Spawn + initialize from the worker thread (inline await)."""
        key = transport_key or self._transport_key(lang, file_path)
        root = key[1]
        self._ensure_transport_status(key)
        launch = self._resolve_launch(lang, root)
        cmd, args = launch.command, list(launch.args)
        init_opts = launch.initialization_options

        cached_retry_at = self._negative_command_retry_at(key, cmd)
        if cached_retry_at is not None:
            status = self._ensure_transport_status(key)
            if status.state is not LspTransportState.ERROR:
                generation = (
                    self._begin_transport_attempt(key, cmd)
                    if status.generation == 0
                    else status.generation
                )
                self._transition_transport(
                    key,
                    generation,
                    LspTransportState.ERROR,
                    command=cmd,
                    error_type="LauncherNotFound",
                    error_phase="availability",
                    retry_at=cached_retry_at,
                )
            return None

        generation = self._begin_transport_attempt(key, cmd)
        found, retry_at = self._lookup_command_availability(key, cmd)
        if not found:
            logger.info(
                "LSP command unavailable: language=%s launcher=%s",
                get_language_id_string(lang),
                self._launcher_name(cmd),
            )
            self._transition_transport(
                key,
                generation,
                LspTransportState.ERROR,
                command=cmd,
                error_type="LauncherNotFound",
                error_phase="availability",
                retry_at=retry_at,
            )
            return None

        self._transition_transport(
            key,
            generation,
            LspTransportState.STARTING,
            command=cmd,
        )
        client = LspClient(
            language_id=lang,
            workspace_root=root,
            on_unexpected_exit=lambda current, reason, returncode: self._on_client_exit(
                key,
                current,
                generation,
                reason,
                returncode,
            ),
            env=getattr(self, "_env", None),
        )

        failure_phase = "spawn"
        try:
            cold_start = generation == 1
            await self._observe_lsp_phase(
                "spawn",
                client.spawn(cmd, args),
                transport_key=key,
                attributes={"cold_start": cold_start},
            )
            if not self._transition_transport(
                key,
                generation,
                LspTransportState.INITIALIZING,
                command=cmd,
            ):
                await self._close_transport_observed(key, client, graceful=False)
                return None
            failure_phase = "initialize"
            await self._observe_lsp_phase(
                "initialize",
                client.initialize(init_opts),
                transport_key=key,
                attributes={"cold_start": cold_start},
            )
            await asyncio.sleep(0)
            if not client.is_usable:
                raise LspClientError("LSP server exited during initialization")
        except asyncio.CancelledError:
            if self._stop_event.is_set():
                self._transition_transport(
                    key,
                    generation,
                    LspTransportState.STOPPING,
                    command=cmd,
                )
                await self._close_transport_observed(
                    key,
                    client,
                    deadline_at=self._shutdown_deadline_at,
                    graceful=False,
                )
                self._transition_transport(
                    key,
                    generation,
                    LspTransportState.STOPPED,
                    command=cmd,
                )
            else:
                await self._close_transport_observed(key, client, graceful=False)
                stderr_ref = self._retain_client_stderr(key, generation, client)
                self._transition_transport(
                    key,
                    generation,
                    LspTransportState.ERROR,
                    command=cmd,
                    error_type="StartCancelled",
                    error_phase=failure_phase,
                    stderr_ref=stderr_ref,
                )
            raise
        except Exception as e:
            try:
                await self._close_transport_observed(key, client, graceful=False)
            except Exception as cleanup_error:
                self._record_client_cleanup_error(
                    client,
                    "manager_start_cleanup_failed",
                    cleanup_error,
                )
                logger.warning(
                    "LSP failed-start cleanup failed: language=%s error_type=%s",
                    lang.name,
                    type(cleanup_error).__name__,
                )
            stderr_ref = self._retain_client_stderr(key, generation, client)
            logger.warning(
                "Failed to start LSP server: language=%s launcher=%s "
                "arg_count=%d error_type=%s",
                lang.name,
                self._launcher_name(cmd),
                len(args),
                type(e).__name__,
            )
            with self._lock:
                self._re_spawn_counts[key] = self._re_spawn_counts.get(key, 0) + 1
            self._transition_transport(
                key,
                generation,
                LspTransportState.ERROR,
                command=cmd,
                error_type=type(e).__name__,
                error_phase=failure_phase,
                protocol_error_code=(e.code if isinstance(e, LspServerError) else None),
                stderr_ref=stderr_ref,
            )
            return None

        with self._lock:
            status = self._ensure_transport_status_locked(key)
            if (
                status.generation != generation
                or status.state is not LspTransportState.INITIALIZING
            ):
                stale = True
            else:
                stale = False
                self._transports[key] = client
                self._re_spawn_counts[key] = 0
                self._record_transport_status_locked(
                    key,
                    state=LspTransportState.READY,
                    generation=generation,
                    launcher=self._launcher_name(cmd),
                )
        if stale:
            await self._close_transport_observed(key, client, graceful=False)
            return None

        logger.info(
            "LSP server ready: language=%s root_hash=%s generation=%d",
            get_language_id_string(lang),
            self._workspace_identifier(root),
            generation,
        )
        return client

    async def _restart_transport_async(
        self,
        req: ToolRequest,
        key: TransportKey,
    ) -> LspRestartResult:
        """Stop the current process, then start exactly one newer generation."""
        with self._lock:
            previous = self._ensure_transport_status_locked(key)
            client = self._transports.pop(key, None)
            if client is not None:
                self._record_transport_status_locked(
                    key,
                    state=LspTransportState.STOPPING,
                    generation=previous.generation,
                    launcher=previous.launcher,
                )

        if client is not None:
            try:
                await self._close_transport_observed(
                    key,
                    client,
                    deadline_at=req.deadline_at,
                )
                if client.is_alive:
                    raise LspClientError("LSP restart could not stop old transport")
            except BaseException as error:
                self._record_client_cleanup_error(
                    client,
                    "manager_restart_shutdown_failed",
                    error,
                )
                if client.is_alive:
                    with self._lock:
                        self._transports[key] = client
                stderr_ref = self._retain_client_stderr(
                    key,
                    previous.generation,
                    client,
                )
                self._transition_transport(
                    key,
                    previous.generation,
                    LspTransportState.ERROR,
                    error_type=type(error).__name__,
                    error_phase="restart_shutdown",
                    stderr_ref=stderr_ref,
                )
                if isinstance(error, asyncio.CancelledError):
                    raise
                frozen = self._freeze_failure(
                    error,
                    key,
                    phase="restart_shutdown",
                )
                if frozen is error:
                    raise
                raise frozen from error
            self._transition_transport(
                key,
                previous.generation,
                LspTransportState.STOPPED,
            )

        with self._lock:
            self._re_spawn_counts[key] = 0
        req.phase = "restart_start"
        server = await self._spawn_async(
            req.language_id,
            req.file_path,
            transport_key=key,
        )
        if server is None:
            raise self._freeze_failure(
                LspServerUnavailable("LSP restart failed to start new transport"),
                key,
                phase="restart_start",
            )
        current = self._ensure_transport_status(key)
        if current.state is not LspTransportState.READY:
            raise self._freeze_failure(
                LspClientError("LSP restart did not reach ready state"),
                key,
                phase="restart_start",
            )
        return LspRestartResult(
            language=get_language_id_string(key[0]),
            root_hash=self._workspace_identifier(key[1]),
            previous_state=previous.state,
            previous_generation=previous.generation,
            state=current.state,
            generation=current.generation,
            replaced_process=client is not None,
        )

    async def _close_transport_observed(
        self,
        key: TransportKey,
        client: LspClient,
        *,
        deadline_at: float | None = None,
        graceful: bool | None = None,
    ) -> None:
        """Close one client and retain the actual stopped/unreaped outcome."""
        started_at = time.monotonic()
        graceful_attempt = client.is_usable if graceful is None else graceful
        shutdown_phase = "graceful_attempt" if graceful_attempt else "abort_only"
        status = "ok"
        attributes: dict[str, PerformanceValue] = {
            "shutdown_phase": shutdown_phase,
        }
        try:
            if graceful_attempt:
                if deadline_at is None:
                    await client.shutdown()
                else:
                    await client.shutdown(deadline_at=deadline_at)
            else:
                if deadline_at is None:
                    await client.abort()
                else:
                    await client.abort(deadline_at=deadline_at)
        except BaseException as error:
            status = self._performance_status(error)
            attributes["error_type"] = type(error).__name__
            raise
        finally:
            if client.is_alive:
                status = "incomplete"
                attributes["outcome"] = "unreaped"
            else:
                attributes["outcome"] = "stopped"
            self._record_lsp_performance(
                "shutdown",
                started_at=started_at,
                status=status,
                transport_key=key,
                attributes=attributes,
            )

    async def _discard_transport_async(
        self,
        key: TransportKey,
        client: LspClient | None,
    ) -> None:
        """Remove and shut down a transport on the worker event loop."""
        if client is None:
            return
        generation: int | None = None
        with self._lock:
            if self._transports.get(key) is client:
                self._transports.pop(key, None)
                status = self._ensure_transport_status_locked(key)
                generation = status.generation
                self._record_transport_status_locked(
                    key,
                    state=LspTransportState.STOPPING,
                    generation=generation,
                    launcher=status.launcher,
                )
        try:
            await self._close_transport_observed(key, client)
        except Exception as error:
            self._record_client_cleanup_error(
                client,
                "manager_discard_failed",
                error,
            )
            logger.warning(
                "LSP transport discard failed: error_type=%s",
                type(error).__name__,
            )
        finally:
            if generation is not None:
                if client.is_alive:
                    stderr_ref = self._retain_client_stderr(
                        key,
                        generation,
                        client,
                    )
                    self._transition_transport(
                        key,
                        generation,
                        LspTransportState.ERROR,
                        error_type="ShutdownIncomplete",
                        error_phase="shutdown",
                        stderr_ref=stderr_ref,
                    )
                else:
                    self._transition_transport(
                        key,
                        generation,
                        LspTransportState.STOPPED,
                    )

    async def _shutdown_clients_async(self, *, deadline_at: float) -> bool:
        """Shut down all transports concurrently under one manager deadline."""
        with self._lock:
            clients = dict(self._transports)
            self._transports.clear()
            self._document_sync_stamps.clear()
            generations: dict[TransportKey, int] = {}
            for key in clients:
                status = self._ensure_transport_status_locked(key)
                generations[key] = status.generation
                self._record_transport_status_locked(
                    key,
                    state=LspTransportState.STOPPING,
                    generation=status.generation,
                    launcher=status.launcher,
                )
            for key, status in tuple(self._transport_statuses.items()):
                if key not in clients and status.state is not LspTransportState.STOPPED:
                    self._record_transport_status_locked(
                        key,
                        state=LspTransportState.STOPPED,
                        generation=status.generation,
                        launcher=status.launcher,
                    )

        if not clients:
            return True
        remaining = max(0.0, deadline_at - time.monotonic())
        if remaining <= 0:
            await asyncio.gather(
                *(
                    self._close_transport_observed(
                        key,
                        client,
                        deadline_at=deadline_at,
                    )
                    for key, client in clients.items()
                ),
                return_exceptions=True,
            )
            completed = all(not client.is_alive for client in clients.values())
            self._finalize_transport_shutdown_states(clients, generations)
            return completed
        shutdowns = asyncio.gather(
            *(
                self._close_transport_observed(
                    key,
                    client,
                    deadline_at=deadline_at,
                )
                for key, client in clients.items()
            ),
            return_exceptions=True,
        )
        timed_out = False
        try:
            await asyncio.wait_for(shutdowns, timeout=remaining)
        except asyncio.TimeoutError:
            timed_out = True
        self._finalize_transport_shutdown_states(clients, generations)
        return not timed_out and all(not client.is_alive for client in clients.values())

    def _finalize_transport_shutdown_states(
        self,
        clients: dict[TransportKey, LspClient],
        generations: dict[TransportKey, int],
    ) -> None:
        for key, client in clients.items():
            if client.is_alive:
                stderr_ref = self._retain_client_stderr(
                    key,
                    generations[key],
                    client,
                )
                self._transition_transport(
                    key,
                    generations[key],
                    LspTransportState.ERROR,
                    error_type="ShutdownIncomplete",
                    error_phase="shutdown",
                    stderr_ref=stderr_ref,
                )
            else:
                self._transition_transport(
                    key,
                    generations[key],
                    LspTransportState.STOPPED,
                )

    def _on_client_exit(
        self,
        key: TransportKey,
        client: LspClient,
        generation: int,
        _reason: str,
        returncode: int | None,
    ) -> None:
        """Accept an unexpected exit only from the current ready generation."""
        failure_type = self._runtime_failure_type(_reason, returncode)
        changed = False
        refined = False
        with self._lock:
            status = self._transport_statuses.get(key)
            current_generation = (
                self._transports.get(key) is client
                and status is not None
                and status.generation == generation
            )
            if current_generation and status.state is LspTransportState.READY:
                stderr_ref = self._retain_client_stderr(
                    key,
                    generation,
                    client,
                )
                self._record_transport_status_locked(
                    key,
                    state=LspTransportState.ERROR,
                    generation=generation,
                    launcher=status.launcher,
                    error_type=failure_type,
                    error_phase="runtime",
                    return_code=returncode,
                    stderr_ref=stderr_ref,
                )
                changed = True
            elif (
                current_generation
                and status.state is LspTransportState.ERROR
                and status.return_code is None
                and returncode is not None
            ):
                self._record_transport_status_locked(
                    key,
                    state=LspTransportState.ERROR,
                    generation=generation,
                    launcher=status.launcher,
                    error_type=status.error_type,
                    error_phase=status.error_phase,
                    protocol_error_code=status.protocol_error_code,
                    return_code=returncode,
                    stderr_ref=status.stderr_ref,
                    retry_at=status.retry_at_monotonic,
                )
                changed = True
                refined = True
        if changed:
            logger.warning(
                "LSP transport exited: language=%s root_hash=%s "
                "generation=%d error_type=%s return_code=%s refined=%s",
                get_language_id_string(key[0]),
                self._workspace_identifier(key[1]),
                generation,
                status.error_type if refined else failure_type,
                returncode,
                refined,
            )

    @classmethod
    def _runtime_failure_type(
        cls,
        reason: str,
        returncode: int | None,
    ) -> str:
        """Classify client-owned reason strings without projecting their text."""
        prefixes = (
            ("stderr reader failed:", "StderrReader"),
            ("response reader error:", "ResponseReader"),
            ("server response write failed:", "ServerResponseWrite"),
            ("protocol write failed:", "ProtocolWrite"),
            ("protocol message error:", "ProtocolMessage"),
        )
        for prefix, label in prefixes:
            if reason.startswith(prefix):
                cause = cls._safe_fact(reason.removeprefix(prefix), "Error")
                return f"{label}{cause}"[:64]
        if returncode is not None:
            return "ProcessExited"
        return "TransportClosed"

    def _on_transport_error(
        self,
        lang: LanguageId,
        file_path: Path,
        error_type: str,
        *,
        transport_key: TransportKey | None = None,
    ) -> None:
        """Mark the current file transport as errored after an I/O failure."""
        key = transport_key or self._transport_key(lang, file_path)
        status = self._ensure_transport_status(key)
        with self._lock:
            client = self._transports.get(key)
        stderr_ref = (
            self._retain_client_stderr(key, status.generation, client)
            if client is not None
            else None
        )
        preserve_cause = status.state is LspTransportState.ERROR
        self._transition_transport(
            key,
            status.generation,
            LspTransportState.ERROR,
            error_type=(
                status.error_type
                if preserve_cause
                else self._safe_fact(error_type, "TransportIOError")
            ),
            error_phase=(status.error_phase if preserve_cause else "runtime"),
            protocol_error_code=(
                status.protocol_error_code if preserve_cause else None
            ),
            return_code=status.return_code if preserve_cause else None,
            stderr_ref=stderr_ref,
            retry_at=status.retry_at_monotonic if preserve_cause else None,
        )
        logger.warning(
            "LSP transport marked dead: language=%s error_type=%s",
            lang.name,
            self._safe_fact(error_type, "TransportIOError"),
        )

    def _canonicalize_path(self, file_path: Path) -> Path:
        path = Path(file_path)
        if not path.is_absolute():
            path = self._workspace_cwd / path
        return path.resolve()

    def _enabled_for_file(self, file_path: Path) -> bool:
        """Check cheap configuration/file gates without probing PATH."""
        if not self._config.enabled:
            return False
        lang = detect_language(file_path)
        if lang is None:
            return False
        with self._lock:
            forced_availability = self._availability.get(lang)
        return forced_availability is not False

    @staticmethod
    def _launcher_name(command: str) -> str:
        name = Path(command).name
        return name if name in _KNOWN_LAUNCHER_NAMES else "configured-launcher"

    def _command_available(self, key: TransportKey, command: str) -> bool:
        """Resolve one launcher lazily, retrying missing commands after a TTL."""
        if self._negative_command_retry_at(key, command) is not None:
            return False
        found, _ = self._lookup_command_availability(key, command)
        return found

    def _negative_command_retry_at(
        self, key: TransportKey, command: str
    ) -> float | None:
        """Return an active negative-cache deadline without touching PATH."""
        started_at = time.monotonic()
        lang, root = key
        cache_key = (key, self._command_lookup_target(command, root))
        retry_at: float | None = None
        with self._lock:
            forced = self._availability.get(lang)
            if forced is not None:
                return None
            now = self._availability_clock()
            self._negative_availability_until = {
                cached_key: expires_at
                for cached_key, expires_at in self._negative_availability_until.items()
                if expires_at > now
            }
            unavailable_until = self._negative_availability_until.get(cache_key, 0)
            if unavailable_until > now:
                self._availability_metrics["negative_cache_hits"] += 1
                retry_at = unavailable_until
        if retry_at is not None:
            self._record_lsp_performance(
                "availability_lookup",
                started_at=started_at,
                status="unavailable",
                transport_key=key,
                attributes={
                    "cache_result": "negative_hit",
                    "outcome": "unavailable",
                },
            )
        return retry_at

    def _lookup_command_availability(
        self, key: TransportKey, command: str
    ) -> tuple[bool, float | None]:
        """Perform one launcher lookup and update the negative cache."""
        started_at = time.monotonic()
        lang, root = key
        lookup_target = self._command_lookup_target(command, root)
        cache_key = (key, lookup_target)
        with self._lock:
            forced = self._availability.get(lang)
        if forced is not None:
            self._record_lsp_performance(
                "availability_lookup",
                started_at=started_at,
                status="ok" if forced else "unavailable",
                transport_key=key,
                attributes={
                    "cache_result": "forced",
                    "outcome": "available" if forced else "unavailable",
                },
            )
            return forced, None
        try:
            found = self._command_lookup(lookup_target) is not None
        except BaseException as error:
            self._record_lsp_performance(
                "availability_lookup",
                started_at=started_at,
                status=self._performance_status(error),
                transport_key=key,
                attributes={
                    "cache_result": "miss",
                    "error_type": type(error).__name__,
                },
            )
            raise
        with self._lock:
            self._availability_metrics["lookups"] += 1
            if found:
                self._availability_metrics["available"] += 1
                self._negative_availability_until.pop(cache_key, None)
                retry_at = None
            else:
                self._availability_metrics["unavailable"] += 1
                retry_at = self._availability_clock() + MISSING_COMMAND_TTL_SECONDS
                self._negative_availability_until[cache_key] = retry_at
        self._record_lsp_performance(
            "availability_lookup",
            started_at=started_at,
            status="ok" if found else "unavailable",
            transport_key=key,
            attributes={
                "cache_result": "miss",
                "outcome": "available" if found else "unavailable",
            },
        )
        return found, retry_at

    @staticmethod
    def _command_lookup_target(command: str, root: Path) -> str:
        """Resolve path-like launchers as the subprocess cwd would resolve them."""
        path = Path(command)
        if path.is_absolute() or path.name == command:
            return command
        return str((root / path).resolve())

    def _resolve_root(self, lang: LanguageId, file_path: Path) -> Path:
        """Resolve and cache workspace root for a language."""
        override = self._get_workspace_root_override(lang)
        root = resolve_workspace_root(
            file_path, lang, cwd=self._workspace_cwd, override=override
        )
        resolved = root.resolve()
        with self._lock:
            self._workspace_roots[(lang, resolved)] = resolved
        return resolved

    def _transport_key(self, lang: LanguageId, file_path: Path) -> TransportKey:
        return lang, self._resolve_root(lang, file_path)

    def _resolve_command(self, lang: LanguageId) -> tuple[str, list[str]]:
        """Get server command with config overrides applied."""
        cmd, args = get_server_command(lang)
        cfg_override = self._config.get_override(lang.name.lower())
        if cfg_override:
            if cfg_override.cmd is not None:
                cmd = cfg_override.cmd
            if cfg_override.args is not None:
                args = cfg_override.args
        return cmd, args

    def _resolve_launch(self, lang: LanguageId, root: Path) -> LspServerLaunch:
        """Resolve the exact root-aware launch consumed by availability and spawn."""
        launch = resolve_server_launch(
            lang,
            root,
            typescript_mode=self._config.typescript_mode,
            env=getattr(self, "_env", None),
        )
        override = self._config.get_override(lang.name.lower())
        if override is None:
            return launch
        return LspServerLaunch(
            command=override.cmd if override.cmd is not None else launch.command,
            args=(tuple(override.args) if override.args is not None else launch.args),
            initialization_options=(
                override.init_opts
                if override.init_opts is not None
                else launch.initialization_options
            ),
            implementation=launch.implementation,
        )

    def _resolve_init_opts(self, lang: LanguageId) -> dict[str, Any] | None:
        """Get initialization options from config override."""
        cfg_override = self._config.get_override(lang.name.lower())
        if cfg_override and cfg_override.init_opts is not None:
            return cfg_override.init_opts
        return None

    def _get_workspace_root_override(self, lang: LanguageId) -> str | None:
        """Get config-level workspace_root override for a language."""
        lang_key = lang.name.lower()
        override = self._config.get_override(lang_key)
        if override and override.workspace_root:
            return override.workspace_root
        return None

    def _relativize_path(self, file_path: Path) -> str:
        """Convert absolute path to workspace-relative, or basename.

        Normalises to forward slashes for cross-platform consistency
        (LSP URIs and diagnostics use /).
        """
        try:
            return file_path.relative_to(self._workspace_cwd).as_posix()
        except ValueError:
            return file_path.name
