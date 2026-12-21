"""Stateful session persistence, writer coordination and inventory projection."""

from __future__ import annotations

import re
import stat
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from typing import Optional

from reuleauxcoder.domain.context.checkpoint import CompactionCheckpoint
from reuleauxcoder.domain.context.manager import ensure_message_token_counts
from reuleauxcoder.domain.context.replay import (
    ItemProvenanceIndex,
    ReplayEnvelope,
    RequestEnvelope,
)
from reuleauxcoder.domain.goal import Goal
from reuleauxcoder.domain.history import HistoryEvent, HistoryLedger
from reuleauxcoder.domain.llm.context_messages import synthetic_user_message
from reuleauxcoder.domain.llm.tool_history import reconcile_tool_call_adjacency
from reuleauxcoder.domain.session.models import (
    Session,
    SessionMetadata,
    SessionRestoreIssue,
    SessionRuntimeState,
)
from reuleauxcoder.infrastructure.fs.paths import get_sessions_dir
from reuleauxcoder.infrastructure.persistence.session_directory import (
    _DirectoryWriteCursor,
    _HistoryLoadResult,
    _record_reconcile_issues,
    _SessionMaintenanceRequired,
    create_session_replay,
    load_history_events,
    load_session_directory,
    reconcile_restored_session,
    validate_session_write,
    write_session_directory,
)
from reuleauxcoder.infrastructure.persistence.session_inventory import (
    LatestSessionResult,
    SessionInventoryResult,
    SessionProjectionRow,
    _InventoryScan,
    is_reserved_session_directory,
    load_legacy_session,
    metadata_rank,
    scan_inventory,
    session_metadata,
    validate_canonical_manifest,
)
from reuleauxcoder.infrastructure.persistence.session_io import (
    SessionWriterBusy,
    SessionWriterLease,
    atomic_replace_bytes,
    atomic_write_json,
    ensure_safe_directory,
    ensure_sessions_root,
    read_manifest_last_event_seq,
    remove_legacy_file,
    safe_path_status,
)
from reuleauxcoder.infrastructure.persistence.session_paths import (
    session_path_component,
    session_storage_path,
)
from reuleauxcoder.infrastructure.persistence.session_projection import (
    SessionInventoryProjection,
    SessionProjectionError,
    SessionProjectionSummary,
)
from reuleauxcoder.infrastructure.persistence.session_validation import (
    _MAX_REQUEST_RECORDS,
    DEFAULT_SESSION_FINGERPRINT,
    SessionPayloadValidator,
    SessionRestoreError,
    _RestoreIssueCollector,
    _safe_error_type,
)

__all__ = [
    "DEFAULT_SESSION_FINGERPRINT",
    "LatestSessionResult",
    "SessionInventoryResult",
    "SessionRestoreError",
    "SessionStore",
    "SessionWriterBusy",
    "SessionWriterLease",
]


class SessionStore:
    """File-backed store for conversation sessions."""

    def __init__(
        self,
        sessions_dir: Path | None = None,
        progress: Callable[[str], None] | None = None,
    ):
        self._sessions_dir = sessions_dir or get_sessions_dir()
        self._progress = progress
        self._lock = threading.RLock()
        self._loading_for_writer: str | None = None
        self._write_cursors: dict[str, _DirectoryWriteCursor] = {}
        self._projection = SessionInventoryProjection(self._sessions_dir)
        self._projection_issue: SessionRestoreIssue | None = None
        self._seq_floors: dict[str, int] = {}
        # Retain only the most recently saved ledger, not every visited session.
        self._provenance_index = ItemProvenanceIndex()

    @property
    def sessions_dir(self) -> Path:
        """Return the underlying session directory."""
        return self._sessions_dir

    def writer_lease(
        self, session_id: str, current=None, *, for_resume=False
    ) -> SessionWriterLease:
        SessionPayloadValidator._require_safe_session_id(session_id)
        directory = self._sessions_dir / ".writers"
        path = directory / (session_path_component(session_id) + ".lock")
        if (
            for_resume
            and safe_path_status(self._sessions_dir, path, phase="session_open", ref="writer_lock")
            is None
        ):
            # Older sessions may have no lock file yet. Validate them without
            # changing the directory; only a successful open creates new files.
            if self._load(session_id, maintenance=False) is None:
                raise SessionRestoreError(
                    phase="session_discovery",
                    error_type="FileNotFoundError",
                    ref="session",
                )
        ensure_sessions_root(self._sessions_dir, create=True)
        ensure_safe_directory(self._sessions_dir, directory, ref="writer_directory")
        safe_path_status(self._sessions_dir, path, phase="session_open", ref="writer_lock")
        path = path.absolute()
        return current if current is not None and current.path == path else SessionWriterLease(path)

    def last_persisted_sequence(self, session_id: str) -> int:
        """Return the highest event sequence known to be persisted."""
        try:
            SessionPayloadValidator._require_safe_session_id(session_id)
        except SessionRestoreError:
            return 0
        return self._effective_seq_floor(session_id, 0)

    def _effective_seq_floor(self, session_id: str, passed_floor: int) -> int:
        floor = max(passed_floor, self._seq_floors.get(session_id, 0))
        manifest_seq = read_manifest_last_event_seq(self._sessions_dir, session_id)
        if manifest_seq is not None and manifest_seq > floor:
            floor = manifest_seq
        return floor

    def set_progress_callback(self, progress: Callable[[str], None] | None) -> None:
        self._progress = progress

    def _report_progress(self, message: str) -> None:
        if self._progress is not None:
            self._progress(message)

    @property
    def session_projection_path(self) -> Path:
        """Return the disposable SQLite projection path for diagnostics."""
        return self._projection.database_path

    def _record_projection_failure(self, error: BaseException) -> None:
        error_type = (
            error.error_type
            if isinstance(error, SessionProjectionError)
            else _safe_error_type(error)
        )
        self._projection_issue = SessionRestoreIssue(
            phase="session_projection",
            error_type=error_type,
            ref="session_index",
        )
        self._report_progress(
            "Session query projection degraded "
            f"(error_type={error_type}); authoritative artifacts remain available."
        )
        try:
            self._projection.retain_failure(error_type)
        except BaseException:
            return

    def _consume_projection_failure(self) -> None:
        try:
            error_type = self._projection.consume_failure()
        except KeyboardInterrupt:
            raise
        except BaseException as error:
            self._record_projection_failure(error)
            return
        if error_type is not None:
            self._projection_issue = SessionRestoreIssue(
                phase="session_projection",
                error_type=error_type,
                ref="session_index",
            )

    def _reset_projection_after_failure(self) -> None:
        try:
            self._projection.reset()
        except KeyboardInterrupt:
            raise
        except BaseException as error:
            self._record_projection_failure(error)

    def _begin_projection_update(self) -> bool:
        try:
            return self._projection.mark_dirty()
        except KeyboardInterrupt:
            raise
        except BaseException as error:
            self._record_projection_failure(error)
            self._reset_projection_after_failure()
            return False

    def _finish_projection_update(
        self,
        session: Session,
        *,
        projection_was_ready: bool,
    ) -> None:
        if not projection_was_ready:
            return
        manifest_path = self._get_session_directory(session.id) / "manifest.json"
        metadata = session_metadata(session)
        try:
            rank = self._metadata_rank(metadata, manifest_path, ref="manifest")
            self._projection.upsert(
                SessionProjectionRow(
                    metadata=metadata,
                    rank_mtime_ns=rank[0],
                    rank_saved_at=rank[1],
                    source_kind="manifest",
                    source_mtime_ns=rank[0],
                    prompt_tokens=session.total_prompt_tokens,
                    completion_tokens=session.total_completion_tokens,
                    event_count=len(session.history_events),
                    request_count=len(session.request_envelopes),
                    checkpoint_count=len(session.checkpoints),
                )
            )
        except KeyboardInterrupt:
            raise
        except BaseException as error:
            self._record_projection_failure(error)
            self._reset_projection_after_failure()

    def _with_projection_issue(self, scan: _InventoryScan) -> _InventoryScan:
        issue = self._projection_issue
        if issue is None:
            return scan
        self._projection_issue = None
        return scan.with_projection_issue(issue)

    def _inventory_scan(
        self,
        *,
        fingerprint: str | None,
        limit: int,
    ) -> _InventoryScan:
        self._consume_projection_failure()
        try:
            projected = self._projection.query(
                fingerprint=fingerprint,
                limit=limit,
            )
        except KeyboardInterrupt:
            raise
        except BaseException as error:
            self._record_projection_failure(error)
            self._reset_projection_after_failure()
            projected = None
        if projected is not None:
            try:
                scan = _InventoryScan.from_projection(projected)
            except KeyboardInterrupt:
                raise
            except BaseException:
                self._record_projection_failure(
                    SessionProjectionError("ProjectionRowValidationError")
                )
                self._reset_projection_after_failure()
            else:
                return self._with_projection_issue(scan)

        scan = self._scan_inventory(fingerprint=fingerprint)
        if ensure_sessions_root(self._sessions_dir, create=False) is None:
            return self._with_projection_issue(scan)
        if scan.failures:
            self._reset_projection_after_failure()
        else:
            self._report_progress("Rebuilding session query projection...")
            try:
                self._projection.replace(scan.projection_rows)
            except KeyboardInterrupt:
                raise
            except BaseException as error:
                self._record_projection_failure(error)
                self._reset_projection_after_failure()
        return self._with_projection_issue(scan)

    def projection_summary(self) -> SessionProjectionSummary | None:
        """Return aggregate counters when the clean projection is available."""
        with self._lock:
            scan = self._inventory_scan(fingerprint=None, limit=1)
            if any(failure.blocking for failure in scan.failures):
                return None
            try:
                return self._projection.summary()
            except KeyboardInterrupt:
                raise
            except BaseException as error:
                self._record_projection_failure(error)
                self._reset_projection_after_failure()
                return None

    def _scan_inventory(self, *, fingerprint: str | None) -> _InventoryScan:
        return scan_inventory(
            self._sessions_dir, fingerprint=fingerprint, rank_metadata=self._metadata_rank
        )

    def _metadata_rank(
        self, metadata: SessionMetadata, source_path: Path, *, ref: str
    ) -> tuple[int, float, str]:
        return metadata_rank(self._sessions_dir, metadata, source_path, ref=ref)

    def _atomic_replace_bytes(self, path: Path, payload: bytes, *, phase: str, ref: str) -> None:
        atomic_replace_bytes(self._sessions_dir, path, payload, phase=phase, ref=ref)

    def _atomic_write_json(
        self, path: Path, payload: dict, *, ref: str, skip_if_unchanged: bool = False
    ) -> None:
        atomic_write_json(
            self._sessions_dir,
            path,
            payload,
            ref=ref,
            skip_if_unchanged=skip_if_unchanged,
            replace_bytes=self._atomic_replace_bytes,
        )

    def save(
        self,
        messages: list[dict],
        model: str,
        session_id: Optional[str] = None,
        is_exit: bool = False,
        total_prompt_tokens: int = 0,
        total_completion_tokens: int = 0,
        active_mode: str | None = None,
        runtime_state: SessionRuntimeState | None = None,
        fingerprint: str = DEFAULT_SESSION_FINGERPRINT,
        history_events: list[HistoryEvent] | tuple[HistoryEvent, ...] | None = None,
        history_next_seq_floor: int = 0,
        replay_envelope: ReplayEnvelope | None = None,
        request_envelopes: list[RequestEnvelope] | tuple[RequestEnvelope, ...] = (),
        history_completeness: str | None = None,
        checkpoints: list[CompactionCheckpoint] | tuple[CompactionCheckpoint, ...] = (),
        restore_issues: list[SessionRestoreIssue] | tuple[SessionRestoreIssue, ...] = (),
        incremental: bool = False,
        events_already_persisted: bool = False,
    ) -> str:
        """Save conversation to disk and return the session ID."""
        with self._lock:
            ensure_sessions_root(self._sessions_dir, create=True)

            if not session_id:
                session_id = self.generate_session_id()
            SessionPayloadValidator._require_safe_session_id(session_id)

            validate_session_write(
                messages=messages,
                model=model,
                fingerprint=fingerprint,
                runtime_state=runtime_state,
                replay_envelope=replay_envelope,
                history_completeness=history_completeness,
                request_envelopes=request_envelopes,
                checkpoints=checkpoints,
            )

            reconcile_counts: dict[str, int] = {}
            saved_messages, _ = reconcile_tool_call_adjacency(
                [dict(message) for message in messages],
                missing_content=lambda _tool_call_id, tool_name: (
                    f"Tool '{tool_name}' interrupted before session persistence."
                ),
                mutation_counts=reconcile_counts,
            )
            restore_issue_collector = _RestoreIssueCollector(restore_issues)
            _record_reconcile_issues(restore_issue_collector, reconcile_counts)
            ensure_message_token_counts(saved_messages)
            exit_events: tuple[HistoryEvent, ...] = ()
            exit_message: dict | None = None
            if is_exit:
                exit_time = time.strftime("%Y-%m-%d %H:%M:%S %Z")
                exit_message = {
                    "role": "user",
                    "content": f"[SESSION_EXIT] User left the session at {exit_time}.",
                }
                ensure_message_token_counts([exit_message])
                saved_messages.append(exit_message)

            history_next_seq_floor = self._effective_seq_floor(session_id, history_next_seq_floor)
            ledger = HistoryLedger(
                history_events or (),
                next_seq_floor=history_next_seq_floor,
                session_id=session_id,
            )
            if history_events is None:
                for message in saved_messages:
                    event_count = len(ledger.events)
                    ledger.append_message(message, source="legacy_save_snapshot")
                    if exit_message is not None and message is exit_message:
                        exit_events = ledger.events[event_count:]
            elif is_exit:
                assert exit_message is not None
                event_count = len(ledger.events)
                ledger.append_message(exit_message, source="session_exit")
                exit_events = ledger.events[event_count:]

            effective_runtime = runtime_state or SessionRuntimeState(
                model=model, active_mode=active_mode
            )
            if effective_runtime.model is None:
                effective_runtime.model = model
            if effective_runtime.active_mode is None:
                effective_runtime.active_mode = active_mode

            if not events_already_persisted:
                # Only the live append-only ledger permits reuse. Other callers
                # may have edited event payloads before asking for a full save.
                self._provenance_index = ItemProvenanceIndex()
            replay = create_session_replay(
                session_id=session_id,
                model=effective_runtime.model or model,
                base_replay=replay_envelope,
                messages=saved_messages,
                events=ledger.events,
                provenance_index=self._provenance_index,
            )
            session = Session(
                id=session_id,
                model=effective_runtime.model or model,
                saved_at=datetime.now().isoformat(timespec="microseconds"),
                fingerprint=fingerprint or DEFAULT_SESSION_FINGERPRINT,
                messages=saved_messages,
                active_mode=effective_runtime.active_mode or active_mode,
                total_prompt_tokens=total_prompt_tokens,
                total_completion_tokens=total_completion_tokens,
                runtime_state=effective_runtime,
                history_events=list(ledger.events),
                replay_envelope=replay,
                request_envelopes=list(request_envelopes)[-_MAX_REQUEST_RECORDS:],
                checkpoints=list(checkpoints),
                history_completeness=(
                    history_completeness
                    or ("complete" if history_events is not None else "legacy_compacted_or_unknown")
                ),
                history_next_seq_floor=ledger.last_sequence,
                restore_issues=restore_issue_collector.facts(),
            )
            try:
                SessionPayloadValidator._validate_metadata(
                    session_metadata(session), ref="manifest"
                )
            except SessionRestoreError as error:
                raise SessionRestoreError(
                    phase="session_write_validate",
                    error_type=error.error_type,
                    ref="session",
                ) from None
            projection_was_ready = self._begin_projection_update()
            write_session_directory(
                self._sessions_dir,
                session,
                write_cursors=self._write_cursors,
                report_progress=self._report_progress,
                write_json=self._atomic_write_json,
                incremental=incremental,
                events_already_persisted=events_already_persisted,
                additional_events=(exit_events if events_already_persisted else ()),
            )
            self._finish_projection_update(
                session,
                projection_was_ready=projection_was_ready,
            )
            self._seq_floors[session_id] = max(
                self._seq_floors.get(session_id, 0),
                ledger.last_sequence,
            )
            return session_id

    def append_system_message(
        self,
        session_id: str,
        model: str,
        content: str,
        *,
        active_mode: str | None = None,
        runtime_state: SessionRuntimeState | None = None,
        fingerprint: str = DEFAULT_SESSION_FINGERPRINT,
    ) -> None:
        """Append a tagged runtime diagnostic, retaining the legacy API name."""
        appended = synthetic_user_message(
            "session_diagnostic",
            content,
            source="session_store",
        )
        with self._lock:
            loaded = self.load(session_id)
            if loaded is None:
                self.save(
                    messages=[appended],
                    model=model,
                    session_id=session_id,
                    active_mode=active_mode,
                    runtime_state=runtime_state,
                    fingerprint=fingerprint,
                )
                return

            updated_messages = list(loaded.messages)
            updated_messages.append(appended)
            ledger = HistoryLedger(
                loaded.history_events,
                next_seq_floor=loaded.history_next_seq_floor,
            )
            ledger.append_message(appended, source="session_diagnostic")
            self.save(
                messages=updated_messages,
                model=loaded.model or model,
                session_id=session_id,
                total_prompt_tokens=loaded.total_prompt_tokens,
                total_completion_tokens=loaded.total_completion_tokens,
                active_mode=loaded.active_mode or active_mode,
                runtime_state=runtime_state or loaded.runtime_state,
                fingerprint=loaded.fingerprint or fingerprint,
                history_events=list(ledger.events),
                history_next_seq_floor=ledger.last_sequence,
                replay_envelope=loaded.replay_envelope,
                request_envelopes=loaded.request_envelopes,
                checkpoints=loaded.checkpoints,
                history_completeness=loaded.history_completeness,
                restore_issues=loaded.restore_issues,
            )

    @staticmethod
    def generate_session_id() -> str:
        """Generate a new session ID."""
        return f"session_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}"

    def load_for_writer(self, session_id: str, writer: SessionWriterLease) -> Session | None:
        """Keep store adapters' load hook while authorizing repairs for this read."""
        if self.writer_lease(session_id, writer) is not writer or not writer._holders:
            raise ValueError("Session writer reservation does not match this session")
        with self._lock:
            previous = self._loading_for_writer
            self._loading_for_writer = session_id
            try:
                return self.load(session_id)
            finally:
                self._loading_for_writer = previous

    def load(self, session_id: str) -> Session | None:
        """Load a snapshot; repairs and legacy migration require exclusive access."""
        try:
            with self._lock:
                return self._load(
                    session_id, maintenance=True if self._loading_for_writer == session_id else None
                )
        except _SessionMaintenanceRequired:
            pass
        with ExitStack() as scope:
            try:
                scope.enter_context(self.writer_lease(session_id).reserve())
            except SessionRestoreError:
                # Readers can still project the legacy data in memory.
                return self._load(session_id, maintenance=False)
            # The ledger may have changed since the first scan.
            return self._load(session_id, maintenance=True)

    def _load(self, session_id: str, *, maintenance: bool | None) -> Session | None:
        with self._lock:
            self._report_progress(f"Loading session files for {session_id}...")
            if ensure_sessions_root(self._sessions_dir, create=False) is None:
                return None
            path = self._get_session_path(session_id)
            directory = self._get_session_directory(session_id)
            directory_status = safe_path_status(
                self._sessions_dir,
                directory,
                phase="session_discovery",
                ref="session_directory",
            )
            legacy_status = safe_path_status(
                self._sessions_dir,
                path,
                phase="session_discovery",
                ref="legacy_session",
            )
            if legacy_status is not None and maintenance is None:
                raise _SessionMaintenanceRequired
            if directory_status is None and legacy_status is None:
                return None

            if directory_status is not None and not stat.S_ISDIR(directory_status.st_mode):
                raise SessionRestoreError(
                    phase="session_discovery",
                    error_type="NotADirectoryError",
                    ref="session_directory",
                )
            if directory_status is not None and legacy_status is not None:
                # An unsent image cache must not shadow a legacy JSON session.
                if is_reserved_session_directory(directory):
                    directory_status = None
            if directory_status is not None:
                session = self._load_session_directory(
                    directory,
                    expected_session_id=session_id,
                    maintenance=maintenance,
                )
            else:
                session, _ = load_legacy_session(self._sessions_dir, path, session_id)
                SessionPayloadValidator._parse_saved_at(session.saved_at, ref="legacy_session")
                session.history_behavior_projection_safe = (
                    session.history_completeness == "complete"
                )

            # Reject an unusable goal before a caller switches away from its live session.
            try:
                Goal.from_history(session.runtime_state.goal, session.history_events)
            except (KeyError, TypeError, ValueError, OverflowError):
                raise SessionRestoreError(
                    phase="goal_validate",
                    error_type="SessionGoalValidationError",
                    ref="goal",
                ) from None

            if maintenance and directory_status is not None and legacy_status is not None:
                # A validated canonical directory supersedes the old
                # compatibility snapshot. Keeping both doubles current-state
                # storage and makes it unclear which copy is authoritative.
                remove_legacy_file(path, session)
            reconcile_restored_session(
                session, report_progress=self._report_progress, monotonic=time.monotonic
            )
            if directory_status is None and maintenance:
                # Reading a legacy single-file session upgrades it to the
                # canonical directory format. Only remove the duplicate after
                # every canonical artifact has been written successfully.
                self.save(
                    messages=session.messages,
                    model=session.model,
                    session_id=session.id or session_id,
                    total_prompt_tokens=session.total_prompt_tokens,
                    total_completion_tokens=session.total_completion_tokens,
                    active_mode=session.active_mode,
                    runtime_state=session.runtime_state,
                    fingerprint=session.fingerprint,
                    history_events=session.history_events or None,
                    replay_envelope=session.replay_envelope,
                    request_envelopes=session.request_envelopes,
                    history_completeness=session.history_completeness,
                    checkpoints=session.checkpoints,
                    restore_issues=session.restore_issues,
                )
                session = self._load_session_directory(directory, expected_session_id=session.id)
                remove_legacy_file(path, session)
            return session

    def _load_session_directory(
        self,
        directory: Path,
        *,
        expected_session_id: str | None = None,
        maintenance: bool | None = True,
    ) -> Session:
        session = load_session_directory(
            self._sessions_dir,
            directory,
            expected_session_id=expected_session_id,
            maintenance=maintenance,
            validate_manifest=validate_canonical_manifest,
            read_history=self._load_history_events,
            report_progress=self._report_progress,
            monotonic=time.monotonic,
        )
        self._seq_floors[session.id] = max(
            self._seq_floors.get(session.id, 0), session.history_next_seq_floor
        )
        return session

    def _load_history_events(
        self,
        events_path: Path,
        *,
        expected_session_id: str,
        trusted_last_event_seq: int = 0,
        maintenance: bool | None = True,
    ) -> _HistoryLoadResult:
        return load_history_events(
            self._sessions_dir,
            events_path,
            expected_session_id=expected_session_id,
            trusted_last_event_seq=trusted_last_event_seq,
            maintenance=maintenance,
            report_progress=self._report_progress,
            monotonic=time.monotonic,
        )

    def list(
        self,
        limit: int = 20,
        *,
        fingerprint: str | None = DEFAULT_SESSION_FINGERPRINT,
    ) -> list[SessionMetadata]:
        """List available sessions, newest first."""
        return list(self.list_result(limit=limit, fingerprint=fingerprint).sessions)

    def list_result(
        self,
        limit: int = 20,
        *,
        fingerprint: str | None = DEFAULT_SESSION_FINGERPRINT,
    ) -> SessionInventoryResult:
        """Return sessions and diagnostics from one projection generation."""
        with self._lock:
            scan = self._inventory_scan(fingerprint=fingerprint, limit=limit)
            selected = tuple(metadata for _, metadata in scan.ranked_sessions[:limit])
            return SessionInventoryResult(sessions=selected, issues=scan.issues)

    def get_latest(
        self, *, fingerprint: str | None = DEFAULT_SESSION_FINGERPRINT
    ) -> SessionMetadata | None:
        """Return the most recent session metadata, if any."""
        return self.get_latest_result(fingerprint=fingerprint).session

    def get_latest_result(
        self, *, fingerprint: str | None = DEFAULT_SESSION_FINGERPRINT
    ) -> LatestSessionResult:
        """Select latest metadata and diagnostics without a last-scan race."""
        with self._lock:
            scan = self._inventory_scan(fingerprint=fingerprint, limit=1)
        return scan.latest_result()

    @staticmethod
    def get_exit_time(messages: list[dict]) -> str | None:
        """Extract exit time from persisted session messages, if present."""
        for msg in reversed(messages):
            if not isinstance(msg, dict):
                continue
            role = msg.get("role", "")
            if role not in ("system", "user"):
                continue
            content = msg.get("content", "")
            if not isinstance(content, str):
                continue
            match = re.search(r"\[SESSION_EXIT\].* at (.+?)\.$", content)
            if match:
                return match.group(1)
        return None

    def _get_session_path(self, session_id: str) -> Path:
        """Map session ID to JSON file path."""
        SessionPayloadValidator._require_safe_session_id(session_id)
        return session_storage_path(self._sessions_dir, session_id, suffix=".json")

    def _get_session_directory(self, session_id: str) -> Path:
        SessionPayloadValidator._require_safe_session_id(session_id)
        return session_storage_path(self._sessions_dir, session_id)

    def get_session_events_path(self, session_id: str) -> Path:
        """Resolve the durable ledger with the same injective ID policy."""
        ensure_sessions_root(self._sessions_dir, create=True)
        directory = self._get_session_directory(session_id)
        ensure_safe_directory(self._sessions_dir, directory, ref="session_directory")
        events_path = directory / "events.jsonl"
        safe_path_status(
            self._sessions_dir,
            events_path,
            phase="history_write",
            ref="history_ledger",
        )
        return events_path
