"""Directory snapshots, history ledger persistence and replay recovery."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path

from reuleauxcoder.domain.context.checkpoint import CompactionCheckpoint
from reuleauxcoder.domain.context.manager import (
    MESSAGE_TOKEN_KEY,
    ensure_message_token_counts,
    token_count_backend_name,
)
from reuleauxcoder.domain.context.replay import (
    ItemProvenanceIndex,
    ReplayEnvelope,
    RequestEnvelope,
    validate_provider_message,
    validate_replay_payload,
)
from reuleauxcoder.domain.history import HistoryEvent
from reuleauxcoder.domain.llm.tool_history import reconcile_tool_call_adjacency
from reuleauxcoder.domain.session.models import (
    Session,
    SessionRestoreIssue,
    SessionRuntimeState,
)
from reuleauxcoder.infrastructure.persistence.session_io import (
    _reject_non_finite_json,
    atomic_replace_history,
    atomic_write_json,
    encode_history_event,
    ensure_safe_directory,
    history_event_fingerprint,
    read_json_artifact,
    safe_path_status,
    sync_directory,
)
from reuleauxcoder.infrastructure.persistence.session_paths import session_storage_path
from reuleauxcoder.infrastructure.persistence.session_validation import (
    _HISTORY_COMPLETENESS_VALUES,
    _MAX_PERSISTED_COUNTER,
    _MAX_REQUEST_RECORDS,
    _SESSION_STORAGE_SCHEMA_VERSION,
    SessionPayloadValidator,
    SessionRestoreError,
    _is_safe_artifact_id,
    _is_valid_token_count,
    _RestoreIssueCollector,
    _safe_error_type,
    _validate_strict_utf8_tree,
)


@dataclass(slots=True)
class _DirectoryWriteCursor:
    initialized: bool = False
    request_ids: set[str] = field(default_factory=set)
    checkpoint_ids: set[str] = field(default_factory=set)


class _SessionMaintenanceRequired(Exception):
    """Retry the read under the session lock before modifying canonical files."""


@dataclass(frozen=True, slots=True)
class _HistoryLoadResult:
    events: tuple[HistoryEvent, ...]
    issues: tuple[SessionRestoreIssue, ...]
    next_seq_floor: int


def _record_reconcile_issues(
    collector: _RestoreIssueCollector,
    mutation_counts: dict[str, int],
) -> None:
    """Expose every protocol repair instead of presenting rewritten history as clean."""
    error_types = {
        "synthesized": "SynthesizedToolResult",
        "reordered": "ReorderedToolResult",
        "discarded": "DiscardedToolResult",
        "filled_content": "FilledToolResultContent",
    }
    for mutation, error_type in error_types.items():
        count = mutation_counts.get(mutation, 0)
        if count <= 0:
            continue
        collector.add(
            SessionRestoreIssue(
                phase="message_reconcile",
                error_type=error_type,
                ref="message_history",
                count=count,
            )
        )


def _ensure_restore_token_counts(
    messages: list[dict],
    *,
    reason: str,
    report_progress: Callable[[str], None],
    monotonic: Callable[[], float],
) -> int:
    pending = 0
    for message in messages:
        if _is_valid_token_count(message.get(MESSAGE_TOKEN_KEY)):
            continue
        message.pop(MESSAGE_TOKEN_KEY, None)
        pending += 1
    if not pending:
        return ensure_message_token_counts(messages)
    report_progress(f"Calculating token counts for {pending} {reason} message(s)...")
    started = monotonic()
    total = ensure_message_token_counts(messages)
    report_progress(
        f"Token counts ready ({pending} message(s), "
        f"{token_count_backend_name()}, "
        f"{monotonic() - started:.1f}s)."
    )
    return total


def reconcile_restored_session(
    session: Session,
    *,
    report_progress: Callable[[str], None],
    monotonic: Callable[[], float],
) -> None:
    reconcile_counts: dict[str, int] = {}
    updated_messages, _ = reconcile_tool_call_adjacency(
        [dict(message) for message in session.messages],
        missing_content=lambda _tool_call_id, tool_name: (
            f"Tool '{tool_name}' interrupted in persisted session."
        ),
        mutation_counts=reconcile_counts,
    )
    if any(reconcile_counts.values()):
        collector = _RestoreIssueCollector(session.restore_issues)
        _record_reconcile_issues(collector, reconcile_counts)
        session.restore_issues = collector.facts()
    _ensure_restore_token_counts(
        updated_messages,
        reason="restored",
        report_progress=report_progress,
        monotonic=monotonic,
    )
    session.messages = updated_messages
    if session.runtime_state.model is None:
        session.runtime_state.model = session.model
    if session.runtime_state.active_mode is None:
        session.runtime_state.active_mode = session.active_mode


def validate_session_write(
    *,
    messages: list[dict],
    model: str,
    fingerprint: str,
    runtime_state: SessionRuntimeState | None,
    replay_envelope: ReplayEnvelope | None,
    history_completeness: str | None,
    request_envelopes: list[RequestEnvelope] | tuple[RequestEnvelope, ...],
    checkpoints: list[CompactionCheckpoint] | tuple[CompactionCheckpoint, ...],
) -> None:
    try:
        _validate_strict_utf8_tree(messages)
        _validate_strict_utf8_tree(model)
        _validate_strict_utf8_tree(fingerprint)
        for message in messages:
            validate_provider_message(message)
        if runtime_state is not None:
            _validate_strict_utf8_tree(runtime_state.to_dict())
            SessionPayloadValidator._validate_runtime_state_payload(runtime_state.to_dict())
        if replay_envelope is not None:
            _validate_strict_utf8_tree(replay_envelope.to_dict())
    except (TypeError, UnicodeError, ValueError) as error:
        raise SessionRestoreError(
            phase="session_write_validate",
            error_type=_safe_error_type(error),
            ref="session",
        ) from None
    if history_completeness is not None and (
        not isinstance(history_completeness, str)
        or history_completeness not in _HISTORY_COMPLETENESS_VALUES
    ):
        raise SessionRestoreError(
            phase="session_write_validate",
            error_type="HistoryCompletenessValidationError",
            ref="session",
        ) from None
    for request in request_envelopes:
        if not _is_safe_artifact_id(getattr(request, "request_id", None)):
            raise SessionRestoreError(
                phase="request_record_validate",
                error_type="ArtifactIdentityValidationError",
                ref="request_record",
            ) from None
        try:
            _validate_strict_utf8_tree(request.to_dict())
        except (AttributeError, TypeError, UnicodeError, ValueError) as error:
            raise SessionRestoreError(
                phase="request_record_write_validate",
                error_type=_safe_error_type(error),
                ref="request_record",
            ) from None
    for checkpoint in checkpoints:
        if not _is_safe_artifact_id(getattr(checkpoint, "id", None)):
            raise SessionRestoreError(
                phase="checkpoint_validate",
                error_type="ArtifactIdentityValidationError",
                ref="checkpoint",
            ) from None
        try:
            _validate_strict_utf8_tree(checkpoint.to_dict())
        except (AttributeError, TypeError, UnicodeError, ValueError) as error:
            raise SessionRestoreError(
                phase="checkpoint_write_validate",
                error_type=_safe_error_type(error),
                ref="checkpoint",
            ) from None


def create_session_replay(
    *,
    session_id: str,
    model: str,
    base_replay: ReplayEnvelope | None,
    messages: list[dict],
    events: tuple[HistoryEvent, ...],
    provenance_index: ItemProvenanceIndex,
) -> ReplayEnvelope:
    try:
        return ReplayEnvelope.create(
            session_id=session_id,
            cache_epoch=base_replay.cache_epoch if base_replay else 0,
            history_version=(base_replay.history_version if base_replay else 0),
            model_profile=(base_replay.model_profile if base_replay else model),
            provider_family=(base_replay.provider_family if base_replay else "openai-compatible"),
            request_mode=(base_replay.request_mode if base_replay else "chat-completions"),
            request_settings=(dict(base_replay.request_settings) if base_replay else {}),
            instructions=(list(base_replay.instructions) if base_replay else []),
            tools=list(base_replay.tools) if base_replay else [],
            items=messages,
            item_provenance=provenance_index.align(messages, events),
        )
    except (TypeError, UnicodeError, ValueError) as error:
        raise SessionRestoreError(
            phase="replay_write_validate",
            error_type=_safe_error_type(error),
            ref="replay",
        ) from None


def write_session_directory(
    sessions_dir: Path,
    session: Session,
    *,
    write_cursors: dict[str, _DirectoryWriteCursor],
    report_progress: Callable[[str], None],
    write_json: Callable[..., None] | None = None,
    incremental: bool = False,
    events_already_persisted: bool = False,
    additional_events: tuple[HistoryEvent, ...] = (),
) -> None:
    if write_json is None:
        write_json = partial(atomic_write_json, sessions_dir)
    SessionPayloadValidator._require_safe_session_id(session.id)
    directory = session_storage_path(sessions_dir, session.id)
    ensure_safe_directory(sessions_dir, directory, ref="session_directory")
    requests_dir = directory / "requests"
    ensure_safe_directory(sessions_dir, requests_dir, ref="request_record")
    checkpoints_dir = directory / "checkpoints"
    ensure_safe_directory(sessions_dir, checkpoints_dir, ref="checkpoint")

    for request in session.request_envelopes:
        if not _is_safe_artifact_id(request.request_id):
            raise SessionRestoreError(
                phase="request_record_validate",
                error_type="ArtifactIdentityValidationError",
                ref="request_record",
            ) from None
    for checkpoint in session.checkpoints:
        if not _is_safe_artifact_id(checkpoint.id):
            raise SessionRestoreError(
                phase="checkpoint_validate",
                error_type="ArtifactIdentityValidationError",
                ref="checkpoint",
            ) from None

    cursor = write_cursors.setdefault(session.id, _DirectoryWriteCursor())
    if incremental and not cursor.initialized:
        # The manifest projection is authoritative. Files not referenced by
        # the in-memory session are inert and belong to a separate GC path.
        # Check only the bounded live projection; unchanged durable records
        # can be reused even by a fresh store (as during exit).
        cursor.request_ids.clear()
        cursor.checkpoint_ids.clear()
        cursor.initialized = True

    events_path = directory / "events.jsonl"
    safe_path_status(
        sessions_dir,
        events_path,
        phase="history_write",
        ref="history_ledger",
    )
    new_events: list[HistoryEvent] = list(additional_events)
    replace_history = not incremental and not events_already_persisted
    if not events_already_persisted:
        existing_event_fingerprints: dict[str, bytes] = {}
        existing_last_seq = 0
        if events_path.exists():
            try:
                previous_seq = 0
                with events_path.open("rb") as stream:
                    for line in stream:
                        decoded = json.loads(
                            line,
                            parse_constant=_reject_non_finite_json,
                        )
                        _validate_strict_utf8_tree(decoded)
                        SessionPayloadValidator._validate_history_event_payload(
                            decoded,
                            expected_session_id=session.id,
                        )
                        event = HistoryEvent.from_dict(decoded)
                        if (
                            event.event_id in existing_event_fingerprints
                            or event.seq <= previous_seq
                        ):
                            raise ValueError("history event ordering is invalid")
                        compacted, _ = compact_legacy_request_event(event)
                        existing_event_fingerprints[event.event_id] = history_event_fingerprint(
                            compacted
                        )
                        previous_seq = event.seq
                existing_last_seq = previous_seq
            except (
                AttributeError,
                json.JSONDecodeError,
                KeyError,
                OSError,
                OverflowError,
                RecursionError,
                TypeError,
                UnicodeError,
                ValueError,
            ) as error:
                raise SessionRestoreError(
                    phase="history_write_validate",
                    error_type=_safe_error_type(error),
                    ref="history_ledger",
                ) from None
        desired_events: list[HistoryEvent] = []
        desired_ids: set[str] = set()
        desired_previous_seq = 0
        for event in sorted(session.history_events, key=lambda item: item.seq):
            compacted, _ = compact_legacy_request_event(event)
            payload = compacted.to_dict()
            try:
                _validate_strict_utf8_tree(payload)
                SessionPayloadValidator._validate_history_event_payload(
                    payload,
                    expected_session_id=session.id,
                )
                if compacted.event_id in desired_ids or compacted.seq <= desired_previous_seq:
                    raise ValueError("history event ordering is invalid")
            except (TypeError, UnicodeError, ValueError) as error:
                raise SessionRestoreError(
                    phase="history_write_validate",
                    error_type=_safe_error_type(error),
                    ref="history_ledger",
                ) from None
            desired_ids.add(compacted.event_id)
            desired_previous_seq = compacted.seq
            desired_events.append(compacted)
            existing_fingerprint = existing_event_fingerprints.get(compacted.event_id)
            if existing_fingerprint is not None:
                if existing_fingerprint != history_event_fingerprint(compacted):
                    raise SessionRestoreError(
                        phase="history_write_validate",
                        error_type="HistoryEventConflictError",
                        ref="history_ledger",
                    ) from None
        if replace_history:
            new_events = desired_events
        else:
            new_events = [
                event
                for event in desired_events
                if event.event_id not in existing_event_fingerprints
            ]
            if new_events and new_events[0].seq <= existing_last_seq:
                raise SessionRestoreError(
                    phase="history_write_validate",
                    error_type="HistorySequenceConflictError",
                    ref="history_ledger",
                ) from None
    if new_events or replace_history:
        action = "Writing" if replace_history else "Appending"
        report_progress(f"{action} {len(new_events)} history event(s)...")
        if replace_history:
            atomic_replace_history(sessions_dir, events_path, new_events)
        else:
            try:
                encoded_events = [encode_history_event(event) for event in new_events]
                with events_path.open("ab") as stream:
                    for encoded_event in encoded_events:
                        stream.write(encoded_event)
                    stream.flush()
                    os.fsync(stream.fileno())
            except (TypeError, UnicodeError, ValueError) as error:
                raise SessionRestoreError(
                    phase="history_write_validate",
                    error_type=_safe_error_type(error),
                    ref="history_ledger",
                ) from None
            except OSError as error:
                raise SessionRestoreError(
                    phase="history_write",
                    error_type=_safe_error_type(error),
                    ref="history_ledger",
                ) from None

    replay = session.replay_envelope
    if replay is not None:
        report_progress(f"Writing replay snapshot ({len(replay.items)} item(s))...")
        write_json(directory / "replay.json", replay.to_dict(), ref="replay")
    pending_requests = [
        request
        for request in session.request_envelopes
        if not incremental or request.request_id not in cursor.request_ids
    ]
    if pending_requests:
        report_progress(f"Writing {len(pending_requests)} request record(s)...")
    for index, request in enumerate(pending_requests, 1):
        write_json(
            requests_dir / f"{request.request_id}.json",
            request.to_dict(),
            ref="request_record",
            skip_if_unchanged=True,
        )
        cursor.request_ids.add(request.request_id)
        if index % 10 == 0 or index == len(pending_requests):
            report_progress(f"Request records ready: {index}/{len(pending_requests)}...")
    pending_checkpoints = [
        checkpoint
        for checkpoint in session.checkpoints
        if not incremental or checkpoint.id not in cursor.checkpoint_ids
    ]
    if pending_checkpoints:
        report_progress(f"Writing {len(pending_checkpoints)} context checkpoint(s)...")
    for index, checkpoint in enumerate(pending_checkpoints, 1):
        write_json(
            checkpoints_dir / f"{checkpoint.id}.json",
            checkpoint.to_dict(),
            ref="checkpoint",
            skip_if_unchanged=True,
        )
        cursor.checkpoint_ids.add(checkpoint.id)
        if index % 10 == 0 or index == len(pending_checkpoints):
            report_progress(f"Context checkpoints ready: {index}/{len(pending_checkpoints)}...")
    manifest = session.metadata_dict()
    manifest["checkpoint_ids"] = [item.id for item in session.checkpoints]
    manifest["request_ids"] = [item.request_id for item in session.request_envelopes]
    manifest["preview"] = session.get_preview()
    manifest["message_token_counts"] = [
        message.get(MESSAGE_TOKEN_KEY) for message in session.messages
    ]
    manifest["storage_schema_version"] = _SESSION_STORAGE_SCHEMA_VERSION
    manifest["event_payload_policy"] = "bounded"
    manifest["event_count"] = len(session.history_events)
    manifest["last_event_seq"] = max(
        max((event.seq for event in session.history_events), default=0),
        session.history_next_seq_floor,
    )
    report_progress("Committing session manifest...")
    write_json(directory / "manifest.json", manifest, ref="manifest")
    sync_directory(sessions_dir)
    cursor.initialized = True
    cursor.request_ids.intersection_update(manifest["request_ids"])
    cursor.checkpoint_ids.intersection_update(manifest["checkpoint_ids"])


def load_session_directory(
    sessions_dir: Path,
    directory: Path,
    *,
    report_progress: Callable[[str], None],
    validate_manifest: Callable[[Path, dict, Path, str | None], tuple[SessionRestoreIssue, ...]],
    read_history: Callable[..., _HistoryLoadResult],
    monotonic: Callable[[], float],
    expected_session_id: str | None = None,
    maintenance: bool | None = True,
) -> Session:
    directory_status = safe_path_status(
        sessions_dir,
        directory,
        phase="session_discovery",
        ref="session_directory",
    )
    if directory_status is None or not stat.S_ISDIR(directory_status.st_mode):
        raise SessionRestoreError(
            phase="session_discovery",
            error_type=("FileNotFoundError" if directory_status is None else "NotADirectoryError"),
            ref="session_directory",
        ) from None
    manifest_path = directory / "manifest.json"
    replay_path = directory / "replay.json"
    report_progress("Reading session manifest and replay snapshot...")
    manifest = read_json_artifact(sessions_dir, manifest_path, ref="manifest")
    persisted_issues = validate_manifest(
        sessions_dir,
        manifest,
        directory,
        expected_session_id,
    )
    replay_payload = read_json_artifact(sessions_dir, replay_path, ref="replay")
    try:
        validate_replay_payload(
            replay_payload,
            expected_session_id=manifest["id"],
        )
        replay = ReplayEnvelope.from_dict(replay_payload)
    except Exception as error:
        replay_error_type = _safe_error_type(error)
    else:
        replay_error_type = None
    if replay_error_type is not None:
        raise SessionRestoreError(
            phase="replay_validate",
            error_type=replay_error_type,
            ref="replay",
        ) from None
    try:
        replay_valid = replay.validate() and replay.validate_protocol()
    except Exception as error:
        replay_error_type = _safe_error_type(error)
        replay_valid = False
    if not replay_valid:
        raise SessionRestoreError(
            phase="replay_validate",
            error_type=replay_error_type or "ReplayValidationError",
            ref="replay",
        ) from None

    events_path = directory / "events.jsonl"
    expected_event_count = manifest.get("event_count")
    expected_last_event_seq = manifest.get("last_event_seq")
    trusted_last_event_seq = (
        expected_last_event_seq
        if isinstance(expected_last_event_seq, int)
        and not isinstance(expected_last_event_seq, bool)
        and expected_last_event_seq >= 0
        and expected_last_event_seq <= _MAX_PERSISTED_COUNTER
        else 0
    )
    history_result = read_history(
        events_path,
        expected_session_id=manifest["id"],
        trusted_last_event_seq=trusted_last_event_seq,
        maintenance=maintenance,
    )
    events = list(history_result.events)
    history_issues = history_result.issues
    if expected_event_count == 0:
        history_issues = tuple(
            issue
            for issue in history_issues
            if not (issue.phase == "history_read" and issue.error_type == "FileNotFoundError")
        )
    issue_collector = _RestoreIssueCollector(persisted_issues)
    for issue in history_issues:
        issue_collector.add(issue)
    history_restore_degraded = any(
        issue.ref == "history_ledger" for issue in (*persisted_issues, *history_issues)
    )

    def record_restore_issue(
        phase: str,
        error_type: str,
        ref: str,
    ) -> None:
        issue_collector.record(phase, error_type, ref)

    def referenced_paths(
        directory_path: Path,
        manifest_key: str,
        artifact_ref: str,
        *,
        max_records: int | None = None,
        newest_by_mtime: bool = False,
    ) -> list[Path]:
        try:
            directory_status = safe_path_status(
                sessions_dir,
                directory_path,
                phase=f"{artifact_ref}_read",
                ref=artifact_ref,
            )
        except SessionRestoreError as error:
            record_restore_issue(error.phase, error.error_type, error.ref)
            return []
        if directory_status is not None and not stat.S_ISDIR(directory_status.st_mode):
            record_restore_issue(
                f"{artifact_ref}_read",
                "NotADirectoryError",
                artifact_ref,
            )
            return []
        record_ids = manifest.get(manifest_key)
        if isinstance(record_ids, list):
            paths: list[Path] = []
            selected_ids = record_ids[-max_records:] if max_records else record_ids
            for record_id in selected_ids:
                if not _is_safe_artifact_id(record_id):
                    record_restore_issue(
                        f"{artifact_ref}_validate",
                        "ArtifactReferenceValidationError",
                        artifact_ref,
                    )
                    continue
                paths.append(directory_path / f"{record_id}.json")
            return paths
        if manifest_key in manifest:
            record_restore_issue(
                f"{artifact_ref}_validate",
                "ArtifactReferenceValidationError",
                artifact_ref,
            )
        try:
            paths = list(directory_path.glob("*.json"))
            for path in paths:
                safe_path_status(
                    sessions_dir,
                    path,
                    phase=f"{artifact_ref}_read",
                    ref=artifact_ref,
                )
                if not _is_safe_artifact_id(path.stem):
                    raise SessionRestoreError(
                        phase=f"{artifact_ref}_validate",
                        error_type="ArtifactIdentityValidationError",
                        ref=artifact_ref,
                    ) from None
            paths.sort(
                key=(
                    (lambda path: path.stat().st_mtime_ns)
                    if newest_by_mtime
                    else (lambda path: path.name)
                )
            )
        except SessionRestoreError as error:
            record_restore_issue(error.phase, error.error_type, error.ref)
            return []
        except OSError as error:
            record_restore_issue(
                f"{artifact_ref}_read",
                _safe_error_type(error),
                artifact_ref,
            )
            return []
        return paths[-max_records:] if max_records else paths

    if "event_count" in manifest and (
        not isinstance(expected_event_count, int)
        or isinstance(expected_event_count, bool)
        or expected_event_count < 0
        or expected_event_count > _MAX_PERSISTED_COUNTER
    ):
        record_restore_issue(
            "history_validate",
            "HistoryEventCountValidationError",
            "history_ledger",
        )
        history_restore_degraded = True
    elif isinstance(expected_event_count, int) and expected_event_count > len(events):
        record_restore_issue(
            "history_validate",
            "HistoryEventCountMismatch",
            "history_ledger",
        )
        history_restore_degraded = True
    if "last_event_seq" in manifest:
        if (
            not isinstance(expected_last_event_seq, int)
            or isinstance(expected_last_event_seq, bool)
            or expected_last_event_seq < 0
            or expected_last_event_seq > _MAX_PERSISTED_COUNTER
        ):
            record_restore_issue(
                "history_validate",
                "HistoryLastEventSequenceValidationError",
                "history_ledger",
            )
            history_restore_degraded = True
        elif expected_last_event_seq > max((event.seq for event in events), default=0):
            record_restore_issue(
                "history_validate",
                "HistoryLastEventSequenceMismatch",
                "history_ledger",
            )
            history_restore_degraded = True
    requests: list[RequestEnvelope] = []
    requests_dir = directory / "requests"
    request_paths = referenced_paths(
        requests_dir,
        "request_ids",
        "request_record",
        max_records=_MAX_REQUEST_RECORDS,
        newest_by_mtime=True,
    )
    if request_paths:
        report_progress(f"Reading {len(request_paths)} request record(s)...")
    for request_path in request_paths:
        try:
            request_payload = read_json_artifact(
                sessions_dir,
                request_path,
                ref="request_record",
            )
        except SessionRestoreError as error:
            record_restore_issue(error.phase, error.error_type, error.ref)
            continue
        try:
            SessionPayloadValidator._validate_request_record_payload(
                request_payload,
                expected_id=request_path.stem,
            )
            requests.append(RequestEnvelope(**request_payload))
        except Exception as error:
            record_restore_issue(
                "request_record_validate",
                _safe_error_type(error),
                "request_record",
            )
    checkpoints: list[CompactionCheckpoint] = []
    checkpoints_dir = directory / "checkpoints"
    checkpoint_paths = referenced_paths(
        checkpoints_dir,
        "checkpoint_ids",
        "checkpoint",
    )
    if checkpoint_paths:
        report_progress(f"Reading {len(checkpoint_paths)} context checkpoint(s)...")
    for checkpoint_path in checkpoint_paths:
        try:
            checkpoint_payload = read_json_artifact(
                sessions_dir,
                checkpoint_path,
                ref="checkpoint",
            )
        except SessionRestoreError as error:
            record_restore_issue(error.phase, error.error_type, error.ref)
            continue
        try:
            SessionPayloadValidator._validate_checkpoint_payload(
                checkpoint_payload,
                expected_id=checkpoint_path.stem,
            )
            checkpoints.append(CompactionCheckpoint.from_dict(checkpoint_payload))
        except Exception as error:
            record_restore_issue(
                "checkpoint_validate",
                _safe_error_type(error),
                "checkpoint",
            )
    # Avoid serializing these potentially huge structures to dictionaries
    # only for Session.from_dict() to reconstruct the same objects again.
    for key in (
        "messages",
        "history_events",
        "replay_envelope",
        "request_envelopes",
        "checkpoints",
    ):
        manifest.pop(key, None)
    try:
        session = Session.from_dict(manifest)
    except Exception as error:
        manifest_error_type = _safe_error_type(error)
    else:
        manifest_error_type = None
    if manifest_error_type is not None:
        raise SessionRestoreError(
            phase="manifest_validate",
            error_type=manifest_error_type,
            ref="manifest",
        ) from None
    session.messages = []
    for replay_item in replay.items:
        message = dict(replay_item)
        if MESSAGE_TOKEN_KEY in message and not _is_valid_token_count(message[MESSAGE_TOKEN_KEY]):
            record_restore_issue(
                "token_counts_validate",
                "MessageTokenMetadataValidationError",
                "message_token_metadata",
            )
        # The compact manifest is the canonical cache projection. Never
        # let duplicated metadata embedded in replay bypass validation.
        message.pop(MESSAGE_TOKEN_KEY, None)
        session.messages.append(message)
    token_counts = manifest.get("message_token_counts", [])
    if "message_token_counts" in manifest and len(token_counts) != len(session.messages):
        record_restore_issue(
            "token_counts_validate",
            "MessageTokenCountMismatch",
            "message_token_counts",
        )
    elif len(token_counts) == len(session.messages):
        for message, token_count in zip(session.messages, token_counts):
            if isinstance(token_count, int):
                message[MESSAGE_TOKEN_KEY] = token_count
    recovered_count = 0
    if not history_restore_degraded:
        session.messages, recovered_count = recover_replay_tail(
            session.messages,
            replay,
            events,
        )
    for message in session.messages:
        if MESSAGE_TOKEN_KEY not in message or _is_valid_token_count(message[MESSAGE_TOKEN_KEY]):
            continue
        message.pop(MESSAGE_TOKEN_KEY, None)
        record_restore_issue(
            "token_counts_validate",
            "MessageTokenMetadataValidationError",
            "message_token_metadata",
        )
    if recovered_count:
        report_progress(
            f"Recovering {recovered_count} message update(s) from the durable history tail..."
        )
        _ensure_restore_token_counts(
            session.messages,
            reason="recovered",
            report_progress=report_progress,
            monotonic=monotonic,
        )
        report_progress(
            f"Recovered {recovered_count} message update(s) from the durable history tail."
        )
    session.replay_envelope = replay
    session.history_events = events
    session.history_next_seq_floor = history_result.next_seq_floor
    session.history_behavior_projection_safe = (
        not history_issues
        and not history_restore_degraded
        and session.history_completeness == "complete"
    )
    session.request_envelopes = requests
    session.checkpoints = checkpoints
    session.restore_issues = issue_collector.facts()
    if history_restore_degraded:
        session.history_completeness = "degraded"
    return session


def recover_replay_tail(
    snapshot_messages: list[dict],
    replay: ReplayEnvelope,
    events: list[HistoryEvent],
) -> tuple[list[dict], int]:
    """Apply durable message/view events committed after the replay snapshot."""
    if not events:
        return snapshot_messages, 0
    seq_by_id = {event.event_id: event.seq for event in events}
    snapshot_seq = max(
        (
            seq_by_id.get(str(event_id), 0)
            for provenance in replay.item_provenance
            for event_id in provenance.get("source_event_ids", ())
        ),
        default=0,
    )
    if snapshot_seq <= 0 and snapshot_messages:
        # Legacy replay provenance cannot safely establish a boundary.
        # Its synchronous snapshots remain authoritative.
        return snapshot_messages, 0

    recovered = [dict(message) for message in snapshot_messages]
    applied = 0
    for event in events:
        if event.seq <= snapshot_seq:
            continue
        if event.kind == "context_view_committed":
            items = event.payload.get("items")
            if isinstance(items, list) and all(isinstance(item, dict) for item in items):
                recovered = [dict(item) for item in items]
                applied += 1
            continue
        if event.kind != "message_committed":
            continue
        message = event.payload.get("message")
        if isinstance(message, dict):
            recovered.append(dict(message))
            applied += 1
    return recovered, applied


def load_history_events(
    sessions_dir: Path,
    events_path: Path,
    *,
    report_progress: Callable[[str], None],
    monotonic: Callable[[], float],
    expected_session_id: str,
    trusted_last_event_seq: int = 0,
    maintenance: bool | None = True,
) -> _HistoryLoadResult:
    """Load history, retaining safe facts for every recoverable failure."""
    decoded_events: list[HistoryEvent] = []
    events: list[HistoryEvent] = []
    issues = _RestoreIssueCollector()
    physical_line_count = 0
    decoded_sequence_floor = 0

    def record_issue(phase: str, error_type: str) -> None:
        issues.record(phase, error_type, "history_ledger")

    try:
        events_status = safe_path_status(
            sessions_dir,
            events_path,
            phase="history_read",
            ref="history_ledger",
        )
    except SessionRestoreError as error:
        record_issue(error.phase, error.error_type)
        return _HistoryLoadResult((), issues.facts(), max(0, trusted_last_event_seq))
    if events_status is None:
        record_issue("history_read", "FileNotFoundError")
        return _HistoryLoadResult((), issues.facts(), max(0, trusted_last_event_seq))
    if not stat.S_ISREG(events_status.st_mode):
        record_issue("history_read", "NotAFileError")
        return _HistoryLoadResult((), issues.facts(), max(0, trusted_last_event_seq))
    total_bytes = events_status.st_size

    total_mb = total_bytes / (1024 * 1024)
    report_progress(f"Reading history ledger ({total_mb:.1f} MB)...")
    started = monotonic()
    next_percent = 10

    def read_lines():
        try:
            with events_path.open("rb") as stream:
                yield from stream
        except (OSError, UnicodeError) as error:
            record_issue("history_read", _safe_error_type(error))

    read_bytes = 0
    with closing(read_lines()) as lines:
        for line in lines:
            read_bytes += len(line)
            physical_line_count += 1
            failure_type: str | None = None
            try:
                payload = json.loads(
                    line,
                    parse_constant=_reject_non_finite_json,
                )
                _validate_strict_utf8_tree(payload)
                if isinstance(payload, dict):
                    raw_seq = payload.get("seq")
                    if (
                        isinstance(raw_seq, int)
                        and not isinstance(raw_seq, bool)
                        and raw_seq >= 0
                        and raw_seq <= _MAX_PERSISTED_COUNTER
                    ):
                        decoded_sequence_floor = max(decoded_sequence_floor, raw_seq)
                SessionPayloadValidator._validate_history_event_payload(
                    payload,
                    expected_session_id=expected_session_id,
                )
                event = HistoryEvent.from_dict(payload)
                event, _ = compact_legacy_request_event(event)
            except (
                AttributeError,
                json.JSONDecodeError,
                KeyError,
                OverflowError,
                RecursionError,
                TypeError,
                UnicodeError,
                ValueError,
            ) as error:
                failure_type = _safe_error_type(error)
            if failure_type is not None:
                record_issue("history_decode", failure_type)
                continue
            decoded_events.append(event)
            if total_bytes and monotonic() - started >= 0.5:
                percent = min(100, int(read_bytes * 100 / total_bytes))
                if percent >= next_percent and percent < 100:
                    report_progress(
                        f"Reading history ledger... {percent}% ({len(decoded_events)} event(s))."
                    )
                    next_percent = (percent // 10 + 1) * 10

    repaired_events, repaired = repair_legacy_store_side_sequence_reuse(decoded_events)
    repaired_is_complete = (
        repaired
        and not issues.facts()
        and len(decoded_events) == physical_line_count
        and history_event_ordering_is_valid(repaired_events)
    )
    if repaired_is_complete and maintenance is None:
        raise _SessionMaintenanceRequired
    if repaired_is_complete and maintenance is False:
        decoded_events = repaired_events
    if repaired_is_complete and maintenance:
        try:
            atomic_replace_history(sessions_dir, events_path, repaired_events)
        except SessionRestoreError as error:
            record_issue(error.phase, error.error_type)
        else:
            decoded_events = repaired_events

    seen_event_ids: set[str] = set()
    previous_seq = 0
    for event in decoded_events:
        if event.event_id in seen_event_ids or event.seq <= previous_seq:
            record_issue("history_decode", "ValueError")
            continue
        events.append(event)
        seen_event_ids.add(event.event_id)
        previous_seq = event.seq

    report_progress(f"History ledger ready ({len(events)} event(s), {monotonic() - started:.1f}s).")
    return _HistoryLoadResult(
        tuple(events),
        issues.facts(),
        max(
            trusted_last_event_seq,
            decoded_sequence_floor,
            physical_line_count,
            max((event.seq for event in events), default=0),
        ),
    )


def history_event_ordering_is_valid(events: list[HistoryEvent]) -> bool:
    seen_event_ids: set[str] = set()
    previous_seq = 0
    for event in events:
        if event.event_id in seen_event_ids or event.seq <= previous_seq:
            return False
        seen_event_ids.add(event.event_id)
        previous_seq = event.seq
    return True


def repair_legacy_store_side_sequence_reuse(
    events: list[HistoryEvent],
) -> tuple[list[HistoryEvent], bool]:
    """Repair the exact sequence-reuse pattern produced by old stores."""
    repaired = list(events)
    changed = False
    index = 1
    while index + 2 < len(repaired):
        diagnostic = repaired[index - 1]
        exit_message = repaired[index]
        exit_lifecycle = repaired[index + 1]
        following = repaired[index + 2]

        diagnostic_message = diagnostic.payload.get("message")
        diagnostic_content = (
            diagnostic_message.get("content") if isinstance(diagnostic_message, dict) else None
        )
        exit_payload_message = exit_message.payload.get("message")
        exit_content = (
            exit_payload_message.get("content") if isinstance(exit_payload_message, dict) else None
        )
        matches_legacy_bug = (
            diagnostic.kind == "message_committed"
            and diagnostic.payload.get("source") == "session_diagnostic"
            and isinstance(diagnostic_content, str)
            and "[LLM_ERROR_DIAGNOSTIC]" in diagnostic_content
            and exit_message.kind == "message_committed"
            and exit_message.payload.get("source") == "session_exit"
            and isinstance(exit_content, str)
            and exit_content.startswith("[SESSION_EXIT]")
            and exit_message.seq == diagnostic.seq
            and exit_lifecycle.kind == "session_lifecycle"
            and exit_lifecycle.payload.get("source") == "session_exit"
            and exit_lifecycle.payload.get("message_event_id") == exit_message.event_id
            and exit_lifecycle.seq == diagnostic.seq + 1
            and following.seq == diagnostic.seq + 3
        )
        if not matches_legacy_bug:
            index += 1
            continue

        repaired[index] = replace(exit_message, seq=diagnostic.seq + 1)
        repaired[index + 1] = replace(
            exit_lifecycle,
            seq=diagnostic.seq + 2,
        )
        changed = True
        index += 3
    return repaired, changed


# Older request_committed events embedded the complete replay on every API
# round. Since every replay contained all preceding messages, that made the
# ledger grow quadratically. The latest complete replay remains authoritative
# in replay.json; request events retain only stable request/replay metadata.
def compact_legacy_request_event(
    event: HistoryEvent,
) -> tuple[HistoryEvent, bool]:
    if event.kind != "request_committed":
        return event, False
    replay = event.payload.get("replay")
    if not isinstance(replay, dict) or "items" not in replay:
        return event, False

    payload = dict(event.payload)
    payload["replay"] = {
        "schema_version": replay.get("schema_version"),
        "view_id": replay.get("view_id"),
        "cache_epoch": replay.get("cache_epoch", 0),
        "history_version": replay.get("history_version", 0),
        "model_profile": replay.get("model_profile"),
        "provider_family": replay.get("provider_family"),
        "request_mode": replay.get("request_mode"),
        "instruction_count": len(replay.get("instructions") or ()),
        "tool_count": len(replay.get("tools") or ()),
        "item_count": len(replay.get("items") or ()),
        "stable_prefix_hash": replay.get("stable_prefix_hash"),
        "canonical_payload_hash": replay.get("canonical_payload_hash"),
        "migrated_from_full_replay": True,
    }
    return replace(event, payload=payload), True
