"""Remote filesystem, search and mutation primitives."""

from __future__ import annotations

import base64
import binascii
import hashlib
from dataclasses import asdict
from pathlib import Path
from typing import Any, Protocol

from reuleauxcoder.domain.cancellation import CancellationSignal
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
from reuleauxcoder.extensions.remote_exec.protocol import WorkspaceRequest
from reuleauxcoder.extensions.remote_exec.server import RelayServer
from reuleauxcoder.extensions.tools.backend import ExecutionContext


class _WorkspaceBackend(Protocol):
    context: ExecutionContext
    relay_server: RelayServer

    def resolve_peer_id(self) -> str: ...
    def supports_capability(self, capability: str) -> bool: ...


class RemoteWorkspacePort:
    """WorkspacePort adapter backed by generic peer primitives."""

    _glob_fallback = staticmethod(glob_paths_via_primitives)

    def __init__(self, backend: _WorkspaceBackend):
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
                    operation=operation, args=args, cwd=self.backend.context.cwd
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
                WorkspaceErrorCode.IO_ERROR,
                "remote binary read exceeded its byte limit",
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
                "fs.write_text_atomic", path=str(path), content=content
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
        supports_glob = self.backend.supports_capability("workspace.fs.glob")
        if supports_glob and _peer_glob_safe(pattern):
            data = self._request(
                "fs.glob",
                path=str(path),
                pattern=pattern,
                max_entries=max_entries,
                max_matches=max_matches,
            )
            entries = tuple(_workspace_entry(item) for item in data.get("entries", []))
            return WorkspaceGlobResult(
                entries=entries,
                match_count=int(data.get("match_count", 0)),
                listing_truncated=bool(data.get("listing_truncated")),
            )
        return self._glob_fallback(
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
