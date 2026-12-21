"""Additional guard registered only by the non-interactive exec frontend."""

import re
from pathlib import Path

from reuleauxcoder.domain.exec import ExecutionPolicy
from reuleauxcoder.domain.hooks.base import GuardHook
from reuleauxcoder.domain.hooks.types import BeforeToolExecuteContext, GuardDecision
from reuleauxcoder.domain.workspace import portable_glob_match


def _patch_targets(patch: str) -> list[str]:
    lines = patch.splitlines()
    if len(lines) < 3 or lines[0] != "*** Begin Patch" or lines[-1] != "*** End Patch":
        return []
    targets = []
    for line in lines[1:-1]:
        if line.startswith("***"):
            header = re.fullmatch(r"\*\*\* (?:Update|Add|Delete) File: (.+)", line)
            if not header or not header[1].strip():
                return []
            targets.append(header[1].strip())
    return targets


# Cooperative checks only. Shell scripts and characters injected into a TTY
# run with host permissions. Strong isolation requires an OS sandbox/container.
_GIT_COMMAND = re.compile(
    r"""\bgit(?:\.exe)?["']?(?:[ \t]+[^\s;&|]+)*?[ \t]+["']?(push|commit)\b""",
    re.IGNORECASE,
)


class ExecPolicyGuardHook(GuardHook[BeforeToolExecuteContext]):
    def __init__(
        self,
        policy: ExecutionPolicy,
        *,
        workspace_root: Path | None = None,
        protect_globs: tuple[str, ...] = (),
        no_commit: bool = False,
    ):
        super().__init__(name="exec_policy_guard", priority=101)
        self.policy = policy
        self.workspace_root = (workspace_root or Path.cwd()).resolve()
        self.protect_globs = protect_globs
        self.no_commit = no_commit

    def _check_path(self, target: str, *, cwd: bool = False) -> GuardDecision | None:
        if not isinstance(target, str) or not target.strip():
            return GuardDecision.deny("A nonempty workspace path is required")
        try:
            path = (self.workspace_root / Path(target).expanduser()).resolve()
        except (OSError, RuntimeError, ValueError):
            return GuardDecision.deny(f"Cannot resolve workspace path: {target}")
        if not path.is_relative_to(self.workspace_root):
            operation = "Shell cwd" if cwd else "Write target"
            return GuardDecision.deny(f"{operation} outside workspace: {target}")
        relative = path.relative_to(self.workspace_root).as_posix()
        if not cwd and any(
            portable_glob_match(relative, g) for g in self.protect_globs
        ):
            return GuardDecision.deny(f"Write to protected file denied: {relative}")
        return None

    def evaluate(self, context: BeforeToolExecuteContext) -> GuardDecision:
        call = context.tool_call
        if call is None or call.name not in self.policy.allowed_tools:
            return GuardDecision.deny(f"Tool blocked by {self.policy.name} exec policy")
        args = call.arguments
        if call.name in {"write_file", "edit_file"}:
            return self._check_path(args.get("file_path")) or GuardDecision.allow()
        if call.name == "apply_patch":
            patch = args.get("patch")
            targets = _patch_targets(patch) if isinstance(patch, str) else []
            if not targets:
                return GuardDecision.deny("Cannot determine all apply_patch targets")
            for target in targets:
                denial = self._check_path(target)
                if denial:
                    return denial
        command = ""
        if call.name == "shell":
            if "cwd" in args:
                denial = self._check_path(args["cwd"], cwd=True)
                if denial:
                    return denial
            command = args.get("command", "")
        elif call.name == "shell_session" and args.get("action") == "write":
            command = args.get("chars", "")
        for match in _GIT_COMMAND.finditer(command):
            action = match[1].lower()
            if action == "push" or self.no_commit:
                return GuardDecision.deny(f"git {action} denied by exec policy")
        return GuardDecision.allow()

    run = evaluate
