"""Session discovery, manifest validation and newest-first inventory ranking."""

from __future__ import annotations

import math
import stat
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

from reuleauxcoder.domain.session.models import (
    Session,
    SessionMetadata,
    SessionRestoreIssue,
    is_safe_session_preview,
)
from reuleauxcoder.infrastructure.persistence.session_io import (
    ensure_sessions_root,
    read_json_artifact,
    safe_path_status,
)
from reuleauxcoder.infrastructure.persistence.session_paths import (
    is_encoded_session_path_component,
    is_safe_session_id,
    session_storage_path,
)
from reuleauxcoder.infrastructure.persistence.session_validation import (
    _HISTORY_COMPLETENESS_VALUES,
    _MAX_PERSISTED_COUNTER,
    _MAX_RUNTIME_TEXT_CHARS,
    _SESSION_STORAGE_SCHEMA_VERSION,
    _UNKNOWN_INVENTORY_MTIME_NS,
    DEFAULT_SESSION_FINGERPRINT,
    SessionPayloadValidator,
    SessionRestoreError,
    _bounded_projection_count,
    _bounded_projection_length,
    _collect_persisted_restore_issues,
    _is_bounded_safe_text,
    _is_valid_token_count,
    _RestoreIssueCollector,
    _safe_error_type,
)

INDEX_DIRECTORY_NAME = ".inventory"


@dataclass(frozen=True, slots=True)
class SessionProjectionRow:
    metadata: SessionMetadata
    rank_mtime_ns: int
    rank_saved_at: float
    source_kind: str
    source_mtime_ns: int
    prompt_tokens: int = 0
    completion_tokens: int = 0
    event_count: int = 0
    request_count: int = 0
    checkpoint_count: int = 0


@dataclass(frozen=True, slots=True)
class _InventoryFailure:
    issue: SessionRestoreIssue
    rank: tuple[int, float, str]
    blocking: bool = True


@dataclass(frozen=True, slots=True)
class SessionInventoryResult:
    """One immutable inventory scan, including its degraded facts."""

    sessions: tuple[SessionMetadata, ...]
    issues: tuple[SessionRestoreIssue, ...]


@dataclass(frozen=True, slots=True)
class LatestSessionResult:
    """Latest compatible session and issues from the exact same scan."""

    session: SessionMetadata | None
    issues: tuple[SessionRestoreIssue, ...]


@dataclass(frozen=True, slots=True)
class _InventoryScan:
    ranked_sessions: tuple[tuple[tuple[int, float, str], SessionMetadata], ...]
    failures: tuple[_InventoryFailure, ...]
    projection_rows: tuple[SessionProjectionRow, ...] = ()

    @property
    def issues(self) -> tuple[SessionRestoreIssue, ...]:
        return _RestoreIssueCollector(failure.issue for failure in self.failures).facts()

    def with_projection_issue(self, issue: SessionRestoreIssue) -> _InventoryScan:
        failure = _InventoryFailure(
            issue=issue, rank=(-1, float("-inf"), "session_index"), blocking=False
        )
        return replace(self, failures=(*self.failures, failure))

    @classmethod
    def from_projection(cls, projected: tuple[SessionProjectionRow, ...]) -> _InventoryScan:
        for row in projected:
            SessionPayloadValidator._validate_metadata(row.metadata, ref="manifest")
            SessionPayloadValidator._parse_saved_at(row.metadata.saved_at, ref="manifest")
            if (
                row.rank_mtime_ns < 0
                or not math.isfinite(row.rank_saved_at)
                or any(
                    value < 0 or value > _MAX_PERSISTED_COUNTER
                    for value in (
                        row.prompt_tokens,
                        row.completion_tokens,
                        row.event_count,
                        row.request_count,
                        row.checkpoint_count,
                    )
                )
            ):
                raise ValueError("invalid session projection row")
        return cls(
            ranked_sessions=tuple(
                ((row.rank_mtime_ns, row.rank_saved_at, row.metadata.id), row.metadata)
                for row in projected
            ),
            failures=(),
            projection_rows=projected,
        )

    def latest_result(self) -> LatestSessionResult:
        latest_rank, latest = (
            self.ranked_sessions[0] if self.ranked_sessions else ((-1, float("-inf"), ""), None)
        )
        relevant_failures = tuple(failure for failure in self.failures if failure.blocking)
        newest_failure = max(relevant_failures, key=lambda item: item.rank, default=None)
        if newest_failure is not None and (latest is None or newest_failure.rank >= latest_rank):
            raise SessionRestoreError(
                phase=newest_failure.issue.phase,
                error_type=newest_failure.issue.error_type,
                ref=newest_failure.issue.ref,
            ) from None
        return LatestSessionResult(session=latest, issues=self.issues)


def is_reserved_session_directory(directory: Path) -> bool:
    """Empty reservations and unsent image caches contain no saved conversation."""
    try:
        for child in directory.iterdir():
            if child.name != "images" or not stat.S_ISDIR(child.lstat().st_mode):
                return False
    except OSError as error:
        raise SessionRestoreError(
            phase="session_discovery",
            error_type=_safe_error_type(error),
            ref="session_directory",
        ) from None
    return True


def validate_canonical_manifest(
    sessions_dir: Path,
    manifest: dict,
    directory: Path,
    expected_session_id: str | None,
) -> tuple[SessionRestoreIssue, ...]:
    preview_invalid = not is_safe_session_preview(manifest.get("preview", ""))
    if preview_invalid:
        manifest["preview"] = ""
    metadata = SessionMetadata(
        id=manifest.get("id"),
        model=manifest.get("model"),
        saved_at=manifest.get("saved_at"),
        preview=manifest.get("preview", ""),
        fingerprint=manifest.get("fingerprint", DEFAULT_SESSION_FINGERPRINT),
    )
    SessionPayloadValidator._validate_metadata(metadata, ref="manifest")
    SessionPayloadValidator._parse_saved_at(metadata.saved_at, ref="manifest")
    if session_storage_path(sessions_dir, metadata.id) != directory or (
        expected_session_id is not None and metadata.id != expected_session_id
    ):
        raise SessionRestoreError(
            phase="manifest_validate",
            error_type="SessionIdentityMismatchError",
            ref="manifest",
        ) from None
    if "storage_schema_version" in manifest:
        schema_version = manifest["storage_schema_version"]
        if (
            not isinstance(schema_version, int)
            or isinstance(schema_version, bool)
            or schema_version < 1
        ):
            raise SessionRestoreError(
                phase="manifest_validate",
                error_type="SessionStorageSchemaValidationError",
                ref="manifest",
            ) from None
        if schema_version > _SESSION_STORAGE_SCHEMA_VERSION:
            raise SessionRestoreError(
                phase="manifest_validate",
                error_type="UnsupportedSessionStorageSchemaError",
                ref="manifest",
            ) from None
    if "event_payload_policy" in manifest and manifest["event_payload_policy"] != "bounded":
        raise SessionRestoreError(
            phase="manifest_validate",
            error_type="EventPayloadPolicyValidationError",
            ref="manifest",
        ) from None
    active_mode = manifest.get("active_mode")
    history_completeness = manifest.get("history_completeness")
    if (
        active_mode is not None
        and not _is_bounded_safe_text(active_mode, max_chars=_MAX_RUNTIME_TEXT_CHARS)
    ) or (
        history_completeness is not None
        and (
            not isinstance(history_completeness, str)
            or history_completeness not in _HISTORY_COMPLETENESS_VALUES
        )
    ):
        raise SessionRestoreError(
            phase="manifest_validate",
            error_type="SessionManifestValidationError",
            ref="manifest",
        ) from None
    if "runtime_state" in manifest:
        try:
            SessionPayloadValidator._validate_runtime_state_payload(manifest["runtime_state"])
        except ValueError:
            raise SessionRestoreError(
                phase="manifest_validate",
                error_type="SessionRuntimeStateValidationError",
                ref="manifest",
            ) from None
    raw_restore_issues = manifest.get("restore_issues", [])
    issue_collector = _collect_persisted_restore_issues(raw_restore_issues)
    if preview_invalid:
        issue_collector.record(
            "preview_validate",
            "SessionPreviewValidationError",
            "preview",
        )
    manifest["restore_issues"] = [issue.to_dict() for issue in issue_collector.facts()]
    for key in ("total_prompt_tokens", "total_completion_tokens"):
        value = manifest.get(key, 0)
        if _is_valid_token_count(value):
            continue
        # These are cumulative provider usage counters, so zero is the
        # only honest fallback when their persisted projection is invalid.
        manifest[key] = 0
        issue_collector.record(
            "token_counts_validate",
            "TokenUsageCounterValidationError",
            key,
        )
    if "message_token_counts" in manifest:
        token_counts = manifest["message_token_counts"]
        if not isinstance(token_counts, list) or not all(
            value is None or _is_valid_token_count(value) for value in token_counts
        ):
            manifest.pop("message_token_counts", None)
            issue_collector.record(
                "token_counts_validate",
                "MessageTokenCountsValidationError",
                "message_token_counts",
            )
    return issue_collector.facts()


def metadata_rank(
    sessions_dir: Path,
    metadata: SessionMetadata,
    source_path: Path,
    *,
    ref: str,
) -> tuple[int, float, str]:
    try:
        safe_path_status(
            sessions_dir,
            source_path,
            phase="inventory_rank",
            ref=ref,
        )
        modified_ns = source_path.stat().st_mtime_ns
    except SessionRestoreError:
        raise
    except OSError as error:
        raise SessionRestoreError(
            phase="inventory_rank",
            error_type=_safe_error_type(error),
            ref=ref,
        ) from None
    saved_at_rank = SessionPayloadValidator._parse_saved_at(metadata.saved_at, ref=ref)
    try:
        saved_timestamp = saved_at_rank.timestamp()
    except (OSError, OverflowError, ValueError) as error:
        raise SessionRestoreError(
            phase="inventory_rank",
            error_type=_safe_error_type(error),
            ref=ref,
        ) from None
    return modified_ns, saved_timestamp, metadata.id


def load_directory_metadata(
    sessions_dir: Path,
    directory: Path,
) -> tuple[SessionMetadata, tuple[SessionRestoreIssue, ...], dict]:
    manifest_path = directory / "manifest.json"
    manifest = read_json_artifact(sessions_dir, manifest_path, ref="manifest")
    issues = validate_canonical_manifest(
        sessions_dir,
        manifest,
        directory,
        # The manifest owns the business ID; the first validation clause
        # verifies that its portable path mapping resolves to this exact
        # directory.
        expected_session_id=None,
    )
    metadata = SessionMetadata(
        id=manifest.get("id"),
        model=manifest.get("model"),
        saved_at=manifest.get("saved_at"),
        preview=manifest.get("preview", ""),
        fingerprint=manifest.get("fingerprint", DEFAULT_SESSION_FINGERPRINT),
    )
    return metadata, issues, manifest


def session_metadata(session: Session) -> SessionMetadata:
    return SessionMetadata(
        id=session.id,
        model=session.model,
        saved_at=session.saved_at,
        preview=session.get_preview(),
        fingerprint=session.fingerprint,
    )


def load_legacy_session(
    sessions_dir: Path, path: Path, session_id: str
) -> tuple[Session, SessionMetadata]:
    data = read_json_artifact(sessions_dir, path, ref="legacy_session")
    try:
        SessionPayloadValidator._validate_legacy_session_payload(data)
        session = Session.from_dict(data)
        SessionPayloadValidator._validate_legacy_session_identity(session, session_id)
        metadata = session_metadata(session)
        SessionPayloadValidator._validate_metadata(metadata, ref="legacy_session")
    except SessionRestoreError:
        raise
    except Exception as error:
        error_type = _safe_error_type(error)
    else:
        error_type = None
    if error_type is not None:
        raise SessionRestoreError(
            phase="legacy_session_validate",
            error_type=error_type,
            ref="legacy_session",
        ) from None
    return session, metadata


def scan_inventory(
    sessions_dir: Path,
    *,
    fingerprint: str | None,
    rank_metadata: Callable[..., tuple[int, float, str]] | None = None,
) -> _InventoryScan:
    """Scan manifests once; authoritative replay/history stay lazy."""
    if rank_metadata is None:
        rank_metadata = partial(metadata_rank, sessions_dir)
    sessions_status = ensure_sessions_root(sessions_dir, create=False)
    if sessions_status is None:
        return _InventoryScan((), ())

    ranked_sessions: list[tuple[tuple[int, float, str], SessionMetadata]] = []
    projection_rows: list[SessionProjectionRow] = []
    failures: list[_InventoryFailure] = []
    seen_ids: set[str] = set()
    canonical_keys: set[str] = set()

    def source_rank(
        source_path: Path,
    ) -> tuple[tuple[int, float, str], SessionRestoreIssue | None]:
        rank_error_type: str | None = None
        try:
            safe_path_status(
                sessions_dir,
                source_path,
                phase="inventory_rank",
                ref=("manifest" if source_path.name == "manifest.json" else "legacy_session"),
            )
            modified_ns = source_path.stat().st_mtime_ns
        except SessionRestoreError as error:
            rank_error_type = error.error_type
            modified_ns = _UNKNOWN_INVENTORY_MTIME_NS
        except OSError as error:
            rank_error_type = _safe_error_type(error)
            modified_ns = _UNKNOWN_INVENTORY_MTIME_NS
        source_id = (
            source_path.parent.name if source_path.name == "manifest.json" else source_path.stem
        )
        # A corrupt entry cannot provide a trusted saved_at value. On an
        # mtime tie, fail closed instead of silently preferring health.
        rank = (modified_ns, float("inf"), source_id)
        if rank_error_type is None:
            return rank, None
        return rank, SessionRestoreIssue(
            phase="inventory_rank",
            error_type=rank_error_type,
            ref=("manifest" if source_path.name == "manifest.json" else "legacy_session"),
        )

    def record_failure(
        error: SessionRestoreError,
        *,
        source_path: Path,
        rank: tuple[int, float, str] | None = None,
    ) -> None:
        rank_issue = None
        if rank is None:
            if error.phase == "inventory_rank":
                source_id = (
                    source_path.parent.name
                    if source_path.name == "manifest.json"
                    else source_path.stem
                )
                rank = (
                    _UNKNOWN_INVENTORY_MTIME_NS,
                    float("inf"),
                    source_id,
                )
                rank_issue = SessionRestoreIssue(
                    phase=error.phase,
                    error_type=error.error_type,
                    ref=error.ref,
                )
            else:
                rank, rank_issue = source_rank(source_path)
        failures.append(
            _InventoryFailure(
                issue=SessionRestoreIssue(
                    phase=error.phase,
                    error_type=error.error_type,
                    ref=error.ref,
                ),
                rank=rank,
            )
        )
        if rank_issue is not None and (
            rank_issue.phase,
            rank_issue.error_type,
            rank_issue.ref,
        ) != (error.phase, error.error_type, error.ref):
            failures.append(
                _InventoryFailure(
                    issue=rank_issue,
                    rank=rank,
                    blocking=False,
                )
            )

    try:
        entries = list(sessions_dir.iterdir())
    except OSError as error:
        raise SessionRestoreError(
            phase="session_discovery",
            error_type=_safe_error_type(error),
            ref="session_directory",
        ) from None

    legacy_files: list[Path] = []
    for entry in sorted(entries, key=lambda path: path.name):
        try:
            entry_status = entry.lstat()
        except FileNotFoundError:
            is_legacy = entry.suffix == ".json"
            record_failure(
                SessionRestoreError(
                    phase="session_discovery",
                    error_type="FileNotFoundError",
                    ref=("legacy_session" if is_legacy else "session_directory"),
                ),
                source_path=entry if is_legacy else entry / "manifest.json",
            )
            continue
        except OSError as error:
            record_failure(
                SessionRestoreError(
                    phase="session_discovery",
                    error_type=_safe_error_type(error),
                    ref="session_inventory",
                ),
                source_path=entry / "manifest.json",
            )
            continue
        if stat.S_ISLNK(entry_status.st_mode):
            is_legacy = entry.suffix == ".json"
            record_failure(
                SessionRestoreError(
                    phase="session_discovery",
                    error_type="SymbolicLinkError",
                    ref="legacy_session" if is_legacy else "session_directory",
                ),
                source_path=entry if is_legacy else entry / "manifest.json",
            )
            continue
        if stat.S_ISREG(entry_status.st_mode) and entry.suffix == ".json":
            legacy_files.append(entry)
            continue
        if not stat.S_ISDIR(entry_status.st_mode):
            continue
        if entry.name in {INDEX_DIRECTORY_NAME, ".writers"}:
            continue
        manifest_path = entry / "manifest.json"
        if not (is_safe_session_id(entry.name) or is_encoded_session_path_component(entry.name)):
            canonical_keys.add(entry.name)
            record_failure(
                SessionRestoreError(
                    phase="manifest_validate",
                    error_type="SessionIdentityValidationError",
                    ref="manifest",
                ),
                source_path=manifest_path,
            )
            continue
        try:
            if is_reserved_session_directory(entry):
                continue
        except SessionRestoreError as error:
            canonical_keys.add(entry.name)
            record_failure(
                error,
                source_path=manifest_path,
            )
            continue
        canonical_keys.add(entry.name)
        try:
            metadata, metadata_issues, manifest = load_directory_metadata(sessions_dir, entry)
        except SessionRestoreError as error:
            record_failure(error, source_path=manifest_path)
            continue
        try:
            rank = rank_metadata(metadata, manifest_path, ref="manifest")
        except SessionRestoreError as error:
            record_failure(
                error,
                source_path=manifest_path,
            )
            continue
        for issue in metadata_issues:
            failures.append(
                _InventoryFailure(
                    issue=issue,
                    rank=rank,
                    blocking=False,
                )
            )
        projection_rows.append(
            SessionProjectionRow(
                metadata=metadata,
                rank_mtime_ns=rank[0],
                rank_saved_at=rank[1],
                source_kind="manifest",
                source_mtime_ns=rank[0],
                prompt_tokens=_bounded_projection_count(manifest.get("total_prompt_tokens")),
                completion_tokens=_bounded_projection_count(
                    manifest.get("total_completion_tokens")
                ),
                event_count=_bounded_projection_count(manifest.get("event_count")),
                request_count=_bounded_projection_length(manifest.get("request_ids")),
                checkpoint_count=_bounded_projection_length(manifest.get("checkpoint_ids")),
            )
        )
        seen_ids.add(metadata.id)
        if fingerprint is None or metadata.fingerprint == fingerprint:
            ranked_sessions.append((rank, metadata))

    for file_path in legacy_files:
        if file_path.stem in canonical_keys or file_path.stem in seen_ids:
            continue
        try:
            session, metadata = load_legacy_session(sessions_dir, file_path, file_path.stem)
            rank = rank_metadata(metadata, file_path, ref="legacy_session")
        except SessionRestoreError as error:
            record_failure(
                error,
                source_path=file_path,
            )
            continue
        except Exception as error:
            record_failure(
                SessionRestoreError(
                    phase="legacy_session_validate",
                    error_type=_safe_error_type(error),
                    ref="legacy_session",
                ),
                source_path=file_path,
            )
            continue
        for issue in session.restore_issues:
            failures.append(
                _InventoryFailure(
                    issue=issue,
                    rank=rank,
                    blocking=False,
                )
            )
        projection_rows.append(
            SessionProjectionRow(
                metadata=metadata,
                rank_mtime_ns=rank[0],
                rank_saved_at=rank[1],
                source_kind="legacy",
                source_mtime_ns=rank[0],
                prompt_tokens=_bounded_projection_count(session.total_prompt_tokens),
                completion_tokens=_bounded_projection_count(session.total_completion_tokens),
                event_count=len(session.history_events),
                request_count=len(session.request_envelopes),
                checkpoint_count=len(session.checkpoints),
            )
        )
        seen_ids.add(metadata.id)
        if fingerprint is None or metadata.fingerprint == fingerprint:
            ranked_sessions.append((rank, metadata))

    ranked_sessions.sort(key=lambda item: item[0], reverse=True)
    return _InventoryScan(
        tuple(ranked_sessions),
        tuple(failures),
        tuple(projection_rows),
    )
