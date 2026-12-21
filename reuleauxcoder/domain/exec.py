"""Versioned read-only execution contract, independent of unattended goals."""

from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from reuleauxcoder.domain.config.models import ApprovalConfig, ApprovalRuleConfig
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
    lsp: str = "off"
    ephemeral: bool = False
    output_path: str | None = None
    max_seconds: float | None = 300.0
    checks: tuple[JobCheck, ...] = ()
    artifacts: tuple[str, ...] = ()
    review_mode: Literal["uncommitted", "base"] | None = None
    review_base: str | None = None
    version: int = 1

    def __post_init__(self):
        if type(self.version) is not int or self.version != 1:
            raise ValueError("Unsupported exec specification version")
        if self.policy != "read-only":
            raise ValueError(
                f"Unsupported policy {self.policy!r}. Only read-only is available"
            )
        if self.lsp != "off":
            raise ValueError("read-only requires --lsp off")
        if self.checks:
            raise ValueError("read-only does not permit --check-argv")
        if self.effort not in (None, "low", "medium", "high"):
            raise ValueError("Invalid reasoning effort")
        if self.max_seconds is not None and (
            type(self.max_seconds) not in (int, float)
            or not math.isfinite(self.max_seconds)
            or self.max_seconds <= 0
        ):
            raise ValueError("max_seconds must be positive and finite")
        if not isinstance(self.prompt, str) or not self.prompt.strip():
            raise ValueError("Task instructions are required")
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
        return data

    @classmethod
    def from_dict(cls, value: dict) -> ExecSpec:
        data = dict(value)
        data["checks"] = tuple(JobCheck(**check) for check in data.get("checks", ()))
        data["artifacts"] = tuple(data.get("artifacts", ()))
        return cls(**data)
