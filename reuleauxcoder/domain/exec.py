"""Versioned execution contract for private read-only and workspace runs."""

from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass, replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Literal

from reuleauxcoder.domain.config.models import ApprovalConfig, ApprovalRuleConfig
from reuleauxcoder.domain.goal import validate_budget
from reuleauxcoder.domain.jobs import JobCheck


def valid_exec_id(value: str) -> str:
    if not isinstance(value, str) or not value.isascii():
        raise ValueError("Invalid exec ID")
    value = value.lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", value) or re.fullmatch(
        r"con|prn|aux|nul|com[1-9]|lpt[1-9]", value
    ):
        raise ValueError("Invalid or reserved exec ID")
    return value


@dataclass(frozen=True)
class ExecutionPolicy:
    name: Literal["read-only", "workspace-auto"]
    allowed_tools: frozenset[str]
    uses_goal: bool = False
    requires_workspace_lease: bool = False
    allow_external_reads: bool = True


READ_ONLY_POLICY = ExecutionPolicy(
    "read-only",
    frozenset(
        {
            "read_file",
            "view_image",
            "glob",
            "grep",
            "list_file",
            "history_search",
            "history_read",
            "artifact_read",
            "context_inspect",
            "report_progress",
            "update_plan",
        }
    ),
)

WORKSPACE_AUTO_POLICY = ExecutionPolicy(
    "workspace-auto",
    READ_ONLY_POLICY.allowed_tools
    | {
        "write_file",
        "edit_file",
        "apply_patch",
        "shell",
        "shell_session",
        "get_goal",
        "update_goal",
    },
    uses_goal=True,
    requires_workspace_lease=True,
)


def get_execution_policy(
    policy_name: str, *, lsp_enabled: bool = False
) -> ExecutionPolicy:
    if policy_name == "read-only":
        return READ_ONLY_POLICY
    if policy_name != "workspace-auto":
        raise ValueError(f"Unsupported policy {policy_name!r}")
    if not lsp_enabled:
        return WORKSPACE_AUTO_POLICY
    return replace(
        WORKSPACE_AUTO_POLICY,
        allowed_tools=WORKSPACE_AUTO_POLICY.allowed_tools
        | {"lsp", "lsp_status", "lsp_diagnostics", "lsp_restart"},
    )


def _protect_glob(pattern: str) -> str:
    if not isinstance(pattern, str) or not pattern.strip():
        raise ValueError("--protect requires a nonempty relative glob")
    path = PurePosixPath(pattern.replace("\\", "/"))
    if not path.parts or PureWindowsPath(pattern).anchor or ".." in path.parts:
        raise ValueError("--protect globs must be relative to the workspace")
    return path.as_posix()


def build_exec_approval_config(policy: ExecutionPolicy) -> ApprovalConfig:
    return ApprovalConfig(
        default_mode="deny",
        reviewer="user",
        rules=[
            ApprovalRuleConfig(tool_name=name, action="allow")
            for name in sorted(policy.allowed_tools)
        ],
    )


@dataclass(frozen=True)
class ExecSpec:
    prompt: str
    workspace: str
    policy: str = "read-only"
    config: str | None = None
    model: str | None = None
    effort: str | None = None
    lsp: Literal["off", "on", "auto"] = "off"
    ephemeral: bool = False
    output_path: str | None = None
    max_seconds: float | None = 300.0
    checks: tuple[JobCheck, ...] = ()
    artifacts: tuple[str, ...] = ()
    review_mode: Literal["uncommitted", "base"] | None = None
    review_base: str | None = None
    version: int = 1
    objective: str = ""
    token_budget: int | None = None
    max_no_progress_turns: int | None = None
    protect: tuple[str, ...] = ()
    no_commit: bool = False
    worktree: bool = False
    worktree_base: str | None = None
    worktree_base_sha: str | None = None

    def __post_init__(self):
        if type(self.version) is not int or self.version != 1:
            raise ValueError("Unsupported exec specification version")
        policy = get_execution_policy(self.policy)
        if not isinstance(self.worktree, bool):
            raise ValueError("worktree must be a boolean")
        if self.worktree:
            if policy.name != "workspace-auto":
                raise ValueError("--worktree requires --policy workspace-auto")
            if self.ephemeral or self.review_mode is not None:
                raise ValueError("--worktree does not permit --ephemeral or review")
            if self.worktree_base is not None and (
                not isinstance(self.worktree_base, str)
                or not self.worktree_base.strip()
            ):
                raise ValueError("--worktree-base requires a nonempty ref")
            if not isinstance(self.worktree_base_sha, str) or not re.fullmatch(
                r"[0-9a-f]{40}|[0-9a-f]{64}", self.worktree_base_sha
            ):
                raise ValueError(
                    "worktree_base_sha must be a lowercase 40- or 64-digit commit OID"
                )
        else:
            if self.worktree_base is not None or self.worktree_base_sha is not None:
                raise ValueError("worktree_base requires --worktree")
        if not isinstance(self.prompt, str) or not self.prompt.strip():
            raise ValueError("Task instructions are required")
        if not isinstance(self.objective, str) or len(self.objective) > 4000:
            raise ValueError("Objective must be at most 4000 characters")
        if policy.uses_goal:
            if self.ephemeral or self.review_mode is not None:
                raise ValueError("workspace-auto does not permit --ephemeral or review")
            if self.lsp not in ("auto", "on", "off"):
                raise ValueError("Invalid --lsp mode")
            objective = self.objective.strip() or self.prompt.strip()
            if len(objective) > 4000:
                raise ValueError("Provide --objective for prompts over 4000 characters")
            object.__setattr__(self, "objective", objective)
            validate_budget(self.token_budget)
        else:
            if self.lsp != "off":
                raise ValueError("read-only requires --lsp off")
            if self.checks or self.token_budget is not None:
                raise ValueError(
                    "read-only does not permit --check-argv or --token-budget"
                )
        if self.max_no_progress_turns is not None and (
            type(self.max_no_progress_turns) is not int
            or self.max_no_progress_turns <= 0
        ):
            raise ValueError("--max-no-progress-turns must be a positive integer")
        object.__setattr__(self, "protect", tuple(map(_protect_glob, self.protect)))
        if self.effort not in (None, "low", "medium", "high"):
            raise ValueError("Invalid reasoning effort")
        if self.max_seconds is not None and (
            type(self.max_seconds) not in (int, float)
            or not math.isfinite(self.max_seconds)
            or self.max_seconds <= 0
        ):
            raise ValueError("max_seconds must be positive and finite")
        if self.review_mode not in (None, "uncommitted", "base"):
            raise ValueError("Invalid review mode")
        if (self.review_mode == "base") != bool(self.review_base):
            raise ValueError("Base review requires --base <ref>")
        workspace = Path(self.workspace).expanduser().resolve(strict=True)
        if not workspace.is_dir():
            raise ValueError("Workspace must be an existing directory")
        object.__setattr__(self, "workspace", str(workspace))
        if self.config is not None:
            config = Path(self.config).expanduser().resolve(strict=True)
            if not config.is_file():
                raise ValueError("Config must be a file")
            object.__setattr__(self, "config", str(config))
        if self.output_path is not None:
            output = Path(self.output_path).expanduser().absolute()
            object.__setattr__(self, "output_path", str(output))

    def to_dict(self) -> dict:
        data = asdict(self)
        data["checks"] = list(data["checks"])
        data["artifacts"] = list(self.artifacts)
        data["protect"] = list(self.protect)
        return data

    @classmethod
    def from_dict(cls, value: dict) -> ExecSpec:
        data = dict(value)
        data["checks"] = tuple(JobCheck(**check) for check in data.get("checks", ()))
        data["artifacts"] = tuple(data.get("artifacts", ()))
        return cls(**data)
