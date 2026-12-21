"""Negotiate tool approvals and revalidate workspace targets before execution."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from copy import deepcopy
from dataclasses import dataclass
from typing import Protocol, cast

from reuleauxcoder.domain.agent.tool_outcome import ToolErrorKind, ToolOutcome, ToolOutcomeStatus
from reuleauxcoder.domain.agent.tool_outcome_validation import (
    _with_failure_facts,
    _with_pre_effect_facts,
)
from reuleauxcoder.domain.approval import (
    ApprovalDecision,
    ApprovalGrantCandidate,
    ApprovalGrantScope,
    ApprovalPreview,
    ApprovalProvider,
    ApprovalRequest,
    ApprovalSectionKind,
)
from reuleauxcoder.domain.approval_preview import (
    ApprovalDocumentSnapshot,
    build_approval_preview,
    capture_approval_document,
    diff_approval_documents,
)
from reuleauxcoder.domain.config.models import ApprovalRuleConfig
from reuleauxcoder.domain.hooks.types import BeforeToolExecuteContext, GuardDecision
from reuleauxcoder.domain.llm.models import ToolCall
from reuleauxcoder.domain.tools import Tool
from reuleauxcoder.domain.workspace import WorkspacePort, WorkspaceRevision


_EXTERNAL_PATH_ARGUMENTS = {
    "edit_file": "file_path",
    "glob": "path",
    "grep": "path",
    "list_file": "path",
    "lsp": "filePath",
    "read_file": "file_path",
    "write_file": "file_path",
}
_EXTERNAL_MUTATION_TOOLS = frozenset({"edit_file", "write_file"})


class InvalidApprovalScopeResult(RuntimeError):
    pass


class InvalidApprovalPreview(RuntimeError):
    pass


class InvalidApprovalDecisionResult(RuntimeError):
    pass


class _ApprovalHost(Protocol):
    approval_provider: ApprovalProvider | None
    agent_id: str
    session_generation: int
    _current_turn_id: str | None


class _PhaseTracker(Protocol):
    phase: str


@dataclass(frozen=True, slots=True)
class ApprovalStageResult:
    denial_outcome: ToolOutcome | None = None
    expected_workspace_revision: WorkspaceRevision | None = None
    reviewed_diff: str | None = None
    workspace_changes: tuple[str, ...] = ()


def _approval_grant_candidates(
    tool,
    tc: ToolCall,
    *,
    tool_source: str,
    mcp_server: str | None,
    profile: str | None,
    subjects: tuple[str, ...],
    scope_key: str,
) -> tuple[ApprovalGrantCandidate, ...]:
    build_scopes = getattr(tool, "approval_grant_scopes", None)
    raw_scopes = build_scopes(deepcopy(tc.arguments), subjects) if callable(build_scopes) else ()
    if not isinstance(raw_scopes, (tuple, list)):
        raise InvalidApprovalScopeResult
    scopes = tuple(raw_scopes)
    if not scopes and tool_source == "mcp":
        scopes = (
            ApprovalGrantScope(
                id="exact_tool",
                label="This MCP tool",
                description=(f"{mcp_server} · {tc.name}" if mcp_server else tc.name),
            ),
        )

    candidates: list[ApprovalGrantCandidate] = []
    seen_ids: set[str] = set()
    for scope in scopes:
        if (
            not isinstance(scope, ApprovalGrantScope)
            or not isinstance(scope.id, str)
            or not scope.id.strip()
            or scope.id in seen_ids
            or not isinstance(scope.label, str)
            or not scope.label.strip()
            or not isinstance(scope.description, str)
            or not isinstance(scope.patterns, (tuple, list))
            or any(not isinstance(pattern, str) or not pattern for pattern in scope.patterns)
            or not isinstance(scope.broad, bool)
        ):
            raise InvalidApprovalScopeResult
        seen_ids.add(scope.id)
        patterns: tuple[str | None, ...] = tuple(scope.patterns) if scope.patterns else (None,)
        rules = tuple(
            ApprovalRuleConfig(
                tool_name=tc.name,
                tool_source=tool_source,
                mcp_server=mcp_server,
                profile=profile,
                pattern=pattern,
                scope_key=scope_key,
                action="allow",
            )
            for pattern in patterns
        )
        if not rules:
            continue
        candidates.append(
            ApprovalGrantCandidate(
                id=scope.id,
                label=scope.label,
                description=scope.description,
                proposed_rules=rules,
                scope_key=scope_key,
                broad=scope.broad,
            )
        )
    return tuple(candidates)


def _external_workspace_target(tool, arguments: dict) -> str | None:
    """Detect an exact local file target outside the configured workspace."""
    tool_name = getattr(tool, "name", None)
    path_argument = _EXTERNAL_PATH_ARGUMENTS.get(tool_name) if isinstance(tool_name, str) else None
    if tool is None or path_argument is None:
        return None
    workspace = getattr(getattr(tool, "backend", None), "workspace", None)
    inspect_external = getattr(workspace, "external_path", None)
    grant_external = getattr(workspace, "grant_external_path", None)
    file_path = arguments.get(path_argument, ".")
    if not callable(inspect_external) or not callable(grant_external):
        return None
    if not isinstance(file_path, str) or not file_path:
        return None
    external = inspect_external(file_path)
    return str(external) if external is not None else None


@contextmanager
def _workspace_access_scope(workspace, external_target: str | None) -> Iterator[None]:
    """Grant an approved exact path for the duration of one local operation."""
    grant_external = getattr(workspace, "grant_external_path", None)
    if external_target is None or not callable(grant_external):
        yield
        return
    access_scope = cast(AbstractContextManager[object], grant_external(external_target))
    with access_scope:
        yield


def _request_decision(
    agent: _ApprovalHost,
    provider: ApprovalProvider,
    tc: ToolCall,
    approval_request: ApprovalRequest,
    approval_attempt: int,
    record_monitor_failure: Callable[[BaseException], None],
) -> ApprovalDecision:
    try:
        monitor = getattr(agent, "performance_monitor", None)
    except BaseException as error:
        monitor = None
        record_monitor_failure(error)
    approval_started = time.monotonic()
    approval_status = "ok"
    try:
        return provider.request_approval(approval_request)
    except BaseException:
        approval_status = "error"
        raise
    finally:
        if monitor is not None:
            try:
                monitor.record(
                    "tool",
                    "approval_wait",
                    (time.monotonic() - approval_started) * 1000,
                    status=approval_status,
                    attributes={
                        "tool_name": tc.name,
                        "tool_call_id": tc.id,
                        "approval_attempt": approval_attempt + 1,
                        "turn_id": agent._current_turn_id,
                    },
                )
            except BaseException as error:
                record_monitor_failure(error)


def _validate_decision(decision: ApprovalDecision) -> None:
    if (
        not isinstance(decision, ApprovalDecision)
        or decision.mode not in {"allow_once", "allow_session", "deny_once"}
        or (decision.reason is not None and not isinstance(decision.reason, str))
        or not isinstance(decision.reviewed, bool)
        or (decision.grant is not None and not isinstance(decision.grant, ApprovalGrantCandidate))
        or (decision.mode == "allow_session" and decision.grant is None)
    ):
        raise InvalidApprovalDecisionResult


def run_approval_stage(
    agent: _ApprovalHost,
    tc: ToolCall,
    tool: Tool,
    *,
    before_context: BeforeToolExecuteContext,
    approval_subjects: tuple[str, ...],
    current_scope_key: str,
    approval_required: GuardDecision | None,
    workspace: WorkspacePort | None,
    external_target: str | None,
    external_mutation: bool,
    expected_workspace_revision: WorkspaceRevision | None,
    pre_effect: _PhaseTracker,
    pre_effect_denial: Callable[..., ToolOutcome],
    record_monitor_failure: Callable[[BaseException], None],
    validated_preflight_failure: Callable[[object], ToolOutcome | None],
    build_grants: Callable[..., tuple[ApprovalGrantCandidate, ...]] = _approval_grant_candidates,
    workspace_access: Callable[..., AbstractContextManager] = _workspace_access_scope,
    build_preview: Callable[..., ApprovalPreview] = build_approval_preview,
    capture_document: Callable[..., ApprovalDocumentSnapshot | None] = capture_approval_document,
    diff_documents: Callable[
        [ApprovalDocumentSnapshot, ApprovalDocumentSnapshot], str
    ] = diff_approval_documents,
) -> ApprovalStageResult:
    """Refresh stale previews and bind execution to the last approved revision."""
    if approval_required is None:
        return ApprovalStageResult(expected_workspace_revision=expected_workspace_revision)

    reviewed_diff: str | None = None
    workspace_changes: list[str] = []
    pre_effect.phase = "approval_provider"
    provider = agent.approval_provider
    if provider is None:
        message = (
            approval_required.reason
            or f"Tool '{tc.name}' requires approval, but no approval provider is configured"
        )
        denial = pre_effect_denial(
            message, phase="approval_provider", error_type="ApprovalProviderUnavailable"
        )
        return ApprovalStageResult(denial_outcome=denial)

    try:
        # Reuse the canonical arguments when refreshing a stale preview.
        approval_tool_args = deepcopy(tc.arguments)
        for approval_attempt in range(3):
            tool_source = str(before_context.metadata.get("tool_source") or "unknown")
            mcp_server = before_context.metadata.get("mcp_server")
            profile = before_context.metadata.get("profile")
            pre_effect.phase = "approval_scope"
            grant_candidates = build_grants(
                tool,
                tc,
                tool_source=tool_source,
                mcp_server=(str(mcp_server) if mcp_server is not None else None),
                profile=str(profile) if profile is not None else None,
                subjects=approval_subjects,
                scope_key=current_scope_key,
            )
            if external_mutation:
                grant_candidates = tuple(
                    candidate for candidate in grant_candidates if not candidate.broad
                )
            pre_effect.phase = "approval_request"
            approval_request = ApprovalRequest(
                tool_name=tc.name,
                tool_args=approval_tool_args,
                tool_source=tool_source,
                mcp_server=(str(mcp_server) if mcp_server is not None else None),
                reason=approval_required.reason,
                effect_class=before_context.metadata.get("effect_class"),
                profile=str(profile) if profile is not None else None,
                subjects=approval_subjects,
                scope_key=current_scope_key,
                grant_candidates=grant_candidates,
                metadata={
                    "agent_id": agent.agent_id,
                    "session_generation": agent.session_generation,
                    "turn_id": agent._current_turn_id,
                    "tool_call_id": tc.id,
                    "approval_attempt": approval_attempt,
                    "workspace_changed_during_approval": bool(workspace_changes),
                    "invocation_reason": tc.arguments.get("reason"),
                    "policy_reason": approval_required.reason,
                    "is_subagent": bool(getattr(agent, "subagent_job_id", None)),
                    "subagent_job_id": getattr(agent, "subagent_job_id", None),
                    "subagent_mode": getattr(agent, "subagent_mode", None),
                    "subagent_task": getattr(agent, "subagent_task", None),
                    "external_workspace_path": external_target,
                    "workspace_root": (
                        str(getattr(workspace, "root", "")) if external_target is not None else None
                    ),
                    "force_human_review": external_mutation,
                    "approval_subjects": approval_subjects,
                },
            )
            if not external_mutation and isinstance(tc.arguments.get("reason"), str):
                approval_request.reason = tc.arguments["reason"].strip()
            pre_effect.phase = "approval_preview"
            with workspace_access(workspace, external_target):
                before_approval = capture_document(approval_request, workspace=workspace)
                if tc.name == "write_file" and before_approval is not None:
                    approval_request.metadata["approval_operation"] = (
                        "Create file" if before_approval.content is None else "Overwrite file"
                    )
                elif tc.name == "edit_file":
                    approval_request.metadata["approval_operation"] = "Edit file"
                elif tc.name == "shell":
                    approval_request.metadata["approval_operation"] = "Run command"
                custom_preview = getattr(tool, "approval_preview", None)
                preview = (
                    custom_preview(deepcopy(tc.arguments)) if callable(custom_preview) else None
                )
                if preview is None:
                    preview = build_preview(
                        approval_request, workspace=workspace, document=before_approval
                    )
                if not isinstance(preview, ApprovalPreview):
                    raise InvalidApprovalPreview
                approval_request.preview = preview
            pre_effect.phase = "approval_provider"
            decision = _request_decision(
                agent, provider, tc, approval_request, approval_attempt, record_monitor_failure
            )
            pre_effect.phase = "approval_decision"
            _validate_decision(decision)
            if not decision.approved:
                break
            pre_effect.phase = "approval_revalidation"
            with workspace_access(workspace, external_target):
                after_approval = capture_document(approval_request, workspace=workspace)
            if before_approval is None and after_approval is None:
                break
            if before_approval is not None and after_approval is not None:
                if before_approval.same_content(after_approval):
                    expected_workspace_revision = after_approval.revision
                    break
                pre_effect.phase = "approval_revalidation"
                workspace_changes.append(diff_documents(before_approval, after_approval))
        else:
            message = (
                f"Tool '{tc.name}' target kept changing during approval; "
                "retry after editor changes settle"
            )
            failure = _with_failure_facts(
                ToolOutcome(
                    status=ToolOutcomeStatus.FAILED,
                    content=(
                        "Tool execution failed before effects began "
                        "(phase=approval_revalidation, error_type=ApprovalTargetUnstable, "
                        "effect_state=not_started).\n\n"
                        f"{message}"
                    ),
                    error_kind=ToolErrorKind.EXECUTION,
                ),
                phase="approval_revalidation",
                error_type="ApprovalTargetUnstable",
                effect_state="not_started",
                completion_state="not_started",
                retry_safety="safe_to_retry",
                replace_existing=True,
            )
            return ApprovalStageResult(denial_outcome=failure)
    except (KeyboardInterrupt, EOFError) as error:
        message = f"Tool '{tc.name}' approval interrupted by user"
        interrupted = _with_failure_facts(
            ToolOutcome(
                status=ToolOutcomeStatus.CANCELLED,
                content=message,
                error_kind=ToolErrorKind.INTERRUPTED,
            ),
            phase="approval_provider",
            error_type=(
                "ApprovalInterrupted"
                if isinstance(error, KeyboardInterrupt)
                else "ApprovalInputClosed"
            ),
            effect_state="not_started",
            completion_state="not_started",
            retry_safety="safe_to_retry",
            replace_existing=True,
        )
        return ApprovalStageResult(denial_outcome=interrupted)

    pre_effect.phase = "approval_decision"
    if not decision.approved:
        message = decision.reason or f"Tool '{tc.name}' denied by approval provider"
        denial = pre_effect_denial(message, phase="approval_decision", error_type="ApprovalDenied")
        return ApprovalStageResult(denial_outcome=denial)
    if decision.reviewed and approval_request.preview is not None:
        reviewed_diff = next(
            (
                str(section.content)
                for section in approval_request.preview.sections
                if section.kind is ApprovalSectionKind.DIFF
            ),
            None,
        )

    if external_mutation:
        pre_effect.phase = "post_approval_preflight"
        with workspace_access(workspace, external_target):
            preflight_failure = validated_preflight_failure(
                tool.preflight_validate(deepcopy(tc.arguments))
            )
        if preflight_failure is not None:
            failure = _with_pre_effect_facts(
                preflight_failure,
                phase="post_approval_preflight",
                error_type="ToolPreflightRejected",
            )
            return ApprovalStageResult(denial_outcome=failure)

    return ApprovalStageResult(
        expected_workspace_revision=expected_workspace_revision,
        reviewed_diff=reviewed_diff,
        workspace_changes=tuple(workspace_changes),
    )
