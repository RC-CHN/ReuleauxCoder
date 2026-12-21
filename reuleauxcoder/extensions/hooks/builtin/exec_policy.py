"""Additional guard registered only by the non-interactive exec frontend."""

from reuleauxcoder.domain.exec import ExecutionPolicy
from reuleauxcoder.domain.hooks.base import GuardHook
from reuleauxcoder.domain.hooks.types import BeforeToolExecuteContext, GuardDecision


class ExecPolicyGuardHook(GuardHook[BeforeToolExecuteContext]):
    def __init__(self, policy: ExecutionPolicy):
        super().__init__(name="exec_policy_guard", priority=101)
        self.policy = policy

    def evaluate(self, context: BeforeToolExecuteContext) -> GuardDecision:
        call = context.tool_call
        if call is None or call.name not in self.policy.allowed_tools:
            return GuardDecision.deny(f"Tool blocked by {self.policy.name} exec policy")
        # File/search tools use the executor's temporary external read scope.
        # view_image performs its own workspace boundary check.
        return GuardDecision.allow()

    run = evaluate
