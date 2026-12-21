"""Writer leases, confined filesystem access and durable session writes."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import uuid
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from functools import partial
from pathlib import Path

from reuleauxcoder.domain.history import HistoryEvent
from reuleauxcoder.domain.session.models import Session, SessionRestoreIssue
from reuleauxcoder.infrastructure.persistence.job_store import LeaseBusy, lease
from reuleauxcoder.infrastructure.persistence.session_validation import (
    SessionRestoreError,
    _safe_error_type,
    _validate_strict_utf8_tree,
)


class SessionWriterBusy(SessionRestoreError):
    def __init__(self):
        super().__init__(phase="session_open", error_type="SessionWriterBusy", ref="session")

    def __str__(self) -> str:
        return "Another rcoder process is writing this session. Close it before resuming here."


class SessionWriterLease:
    """A restore reservation and its live writer can briefly share one OS lock."""

    def __init__(self, path: Path):
        self.path = path
        self._scope = ExitStack()
        self._holders = 0

    def acquire(self) -> None:
        if not self._holders:
            try:
                self._scope.enter_context(lease(self.path))
            except LeaseBusy:
                raise SessionWriterBusy() from None
            except OSError as error:
                raise SessionRestoreError(
                    phase="session_open",
                    error_type=_safe_error_type(error),
                    ref="writer_lock",
                ) from None
        self._holders += 1

    def release(self) -> None:
        self._holders -= 1
        if not self._holders:
            self._scope.close()

    @contextmanager
    def reserve(self):
        self.acquire()
        try:
            yield self
        finally:
            self.release()


def _reject_non_finite_json(_value: str) -> None:
    raise ValueError("non-finite JSON number")


def _read_json_object(path: Path, *, ref: str) -> dict:
    """Read one canonical artifact or raise content-free failure facts."""
    failure: tuple[str, str] | None = None
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeError as error:
        failure = (f"{ref}_decode", _safe_error_type(error))
    except OSError as error:
        failure = (f"{ref}_read", _safe_error_type(error))
    if failure is not None:
        raise SessionRestoreError(
            phase=failure[0],
            error_type=failure[1],
            ref=ref,
        ) from None

    failure_type: str | None = None
    try:
        payload = json.loads(text, parse_constant=_reject_non_finite_json)
        _validate_strict_utf8_tree(payload)
    except (json.JSONDecodeError, RecursionError, TypeError, ValueError) as error:
        failure_type = _safe_error_type(error)
    if failure_type is not None:
        raise SessionRestoreError(
            phase=f"{ref}_decode",
            error_type=failure_type,
            ref=ref,
        ) from None
    if not isinstance(payload, dict):
        raise SessionRestoreError(
            phase=f"{ref}_validate",
            error_type="TypeError",
            ref=ref,
        ) from None
    return payload


def read_manifest_last_event_seq(sessions_dir: Path, session_id: str) -> int | None:
    try:
        raw = (sessions_dir / session_id / "manifest.json").read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("last_event_seq")
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def remove_legacy_file(path: Path, session: Session) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as error:
        session.restore_issues += (
            SessionRestoreIssue(
                phase="legacy_cleanup",
                error_type=_safe_error_type(error),
                ref="legacy_session",
            ),
        )


def ensure_sessions_root(sessions_dir: Path, *, create: bool) -> os.stat_result | None:
    try:
        status = sessions_dir.lstat()
    except FileNotFoundError:
        if not create:
            return None
        try:
            sessions_dir.mkdir(parents=True, exist_ok=True)
            status = sessions_dir.lstat()
        except OSError as error:
            raise SessionRestoreError(
                phase="session_discovery",
                error_type=_safe_error_type(error),
                ref="session_directory",
            ) from None
    except OSError as error:
        raise SessionRestoreError(
            phase="session_discovery",
            error_type=_safe_error_type(error),
            ref="session_directory",
        ) from None
    if stat.S_ISLNK(status.st_mode):
        raise SessionRestoreError(
            phase="session_discovery",
            error_type="SymbolicLinkError",
            ref="session_directory",
        ) from None
    if not stat.S_ISDIR(status.st_mode):
        raise SessionRestoreError(
            phase="session_discovery",
            error_type="NotADirectoryError",
            ref="session_directory",
        ) from None
    return status


def safe_path_status(
    sessions_dir: Path,
    path: Path,
    *,
    phase: str,
    ref: str,
) -> os.stat_result | None:
    """Return lstat after rejecting symlinks and resolved root escape."""
    root_status = ensure_sessions_root(sessions_dir, create=False)
    if root_status is None:
        return None
    try:
        status = path.lstat()
    except FileNotFoundError:
        status = None
    except OSError as error:
        raise SessionRestoreError(
            phase=phase,
            error_type=_safe_error_type(error),
            ref=ref,
        ) from None
    if status is not None and stat.S_ISLNK(status.st_mode):
        raise SessionRestoreError(
            phase=phase,
            error_type="SymbolicLinkError",
            ref=ref,
        ) from None
    try:
        root = sessions_dir.resolve(strict=True)
        resolved = path.resolve(strict=status is not None)
    except (OSError, RuntimeError) as error:
        raise SessionRestoreError(
            phase=phase,
            error_type=_safe_error_type(error),
            ref=ref,
        ) from None
    if resolved != root and root not in resolved.parents:
        raise SessionRestoreError(
            phase=phase,
            error_type="PathContainmentError",
            ref=ref,
        ) from None
    return status


def read_json_artifact(sessions_dir: Path, path: Path, *, ref: str) -> dict:
    safe_path_status(sessions_dir, path, phase=f"{ref}_read", ref=ref)
    return _read_json_object(path, ref=ref)


def ensure_safe_directory(sessions_dir: Path, path: Path, *, ref: str) -> None:
    status = safe_path_status(sessions_dir, path, phase=f"{ref}_write", ref=ref)
    if status is None:
        try:
            path.mkdir(exist_ok=True)
        except OSError as error:
            raise SessionRestoreError(
                phase=f"{ref}_write",
                error_type=_safe_error_type(error),
                ref=ref,
            ) from None
        status = safe_path_status(sessions_dir, path, phase=f"{ref}_write", ref=ref)
    if status is None or not stat.S_ISDIR(status.st_mode):
        raise SessionRestoreError(
            phase=f"{ref}_write",
            error_type="NotADirectoryError",
            ref=ref,
        ) from None


def sync_directory(path: Path) -> None:
    if os.name == "posix":
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def atomic_replace_bytes(
    sessions_dir: Path,
    path: Path,
    payload: bytes,
    *,
    phase: str,
    ref: str,
) -> None:
    safe_path_status(sessions_dir, path, phase=phase, ref=ref)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    safe_path_status(sessions_dir, temporary, phase=phase, ref=ref)
    try:
        with temporary.open("xb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        sync_directory(path.parent)
    except OSError as error:
        raise SessionRestoreError(
            phase=phase,
            error_type=_safe_error_type(error),
            ref=ref,
        ) from None


def atomic_write_json(
    sessions_dir: Path,
    path: Path,
    payload: dict,
    *,
    ref: str,
    replace_bytes: Callable[..., None] | None = None,
    skip_if_unchanged: bool = False,
) -> None:
    try:
        _validate_strict_utf8_tree(payload)
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        ).encode("utf-8", errors="strict")
    except (TypeError, UnicodeError, ValueError) as error:
        raise SessionRestoreError(
            phase=f"{ref}_write_validate",
            error_type=_safe_error_type(error),
            ref=ref,
        ) from None
    if skip_if_unchanged:
        status = safe_path_status(sessions_dir, path, phase=f"{ref}_write", ref=ref)
        if status is not None and stat.S_ISREG(status.st_mode) and status.st_size == len(encoded):
            try:
                with path.open("rb") as stream:
                    if stream.read(len(encoded) + 1) == encoded:
                        return
            except FileNotFoundError:
                pass  # Recreate an artifact removed since the status check.
            except OSError as error:
                raise SessionRestoreError(
                    phase=f"{ref}_read",
                    error_type=_safe_error_type(error),
                    ref=ref,
                ) from None
    if replace_bytes is None:
        replace_bytes = partial(atomic_replace_bytes, sessions_dir)
    replace_bytes(
        path,
        encoded,
        phase=f"{ref}_write",
        ref=ref,
    )


def encode_history_event(event: HistoryEvent) -> bytes:
    """Encode a history event after directory-level legacy compaction."""
    payload = event.to_dict()
    _validate_strict_utf8_tree(payload)
    return (
        json.dumps(
            payload,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8", errors="strict")
        + b"\n"
    )


def history_event_fingerprint(event: HistoryEvent) -> bytes:
    return hashlib.sha256(encode_history_event(event)).digest()


def atomic_replace_history(
    sessions_dir: Path,
    path: Path,
    events: list[HistoryEvent],
) -> None:
    """Stream a complete ledger into an inert temp file, then replace it."""
    safe_path_status(sessions_dir, path, phase="history_write", ref="history_ledger")
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    safe_path_status(
        sessions_dir,
        temporary,
        phase="history_write",
        ref="history_ledger",
    )
    try:
        with temporary.open("xb") as stream:
            for event in events:
                stream.write(encode_history_event(event))
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        sync_directory(path.parent)
    except (TypeError, UnicodeError, ValueError) as error:
        # A failed temp file is not referenced by the manifest and is inert.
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
