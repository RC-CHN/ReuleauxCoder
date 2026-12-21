"""Agent loop - the main conversation loop."""

from __future__ import annotations

import inspect
from copy import deepcopy
from typing import TYPE_CHECKING, Any, Callable, cast

if TYPE_CHECKING:
    from reuleauxcoder.domain.agent.agent import Agent

from reuleauxcoder.domain.agent.events import AgentEvent, AgentEventType
from reuleauxcoder.domain.agent.request_projection import RequestProjector, RequestProjectionState
from reuleauxcoder.domain.cancellation import CancellationView
from reuleauxcoder.domain.context.replay import (
    content_hash,
)
from reuleauxcoder.domain.hooks.types import BeforeLLMRequestContext, HookPoint
from reuleauxcoder.domain.images import image_parts
from reuleauxcoder.domain.llm.models import LLMResponse
from reuleauxcoder.domain.llm.context_messages import (
    mark_synthetic_user_message,
    normalize_provider_message_roles,
    synthetic_user_message,
)
from reuleauxcoder.domain.llm.errors import (
    INCOMPLETE_FINISH_REASONS, ContextWindowExceeded, IncompleteModelResponse,
    LLMRequestCancelled, LLMRequestDeferred,
)
from reuleauxcoder.domain.context.summary import CompactionError


class _RequestTokenBudgetExhausted(RuntimeError):
    """Raised after request hooks make a payload exceed the remaining budget."""


class _ContextPressure(LLMRequestDeferred):
    """Suspend a prepared request before any dispatch effects or provider call."""

    def __init__(self, context):
        self.messages = deepcopy(context.messages)
        self.tools = deepcopy(context.request_params.get("tools") or [])
        self.output_tokens = int(context.request_params.get("max_tokens") or 0)


class _DispatchPayloadContractViolation(RuntimeError):
    """Raised when a callback marked as shrinking a request instead grows it."""


class _FinalRequestBudget:
    """Apply the token budget at the final before-request hook boundary."""

    def __init__(
        self,
        agent: "Agent",
        *,
        preliminary_max_output_tokens: int | None,
        check_context: bool = False,
    ) -> None:
        self._agent = agent
        self._preliminary_max_output_tokens = preliminary_max_output_tokens
        self._requested_output_ceiling: int | None = None
        self.local_request_estimate: int | None = None
        self._check_context = check_context
        self.prepared_context = None

    def apply(self, context: BeforeLLMRequestContext) -> None:
        estimate = self.refresh_estimate(context)
        self.prepared_context = context

        pressure = self._agent.context.predict_request_tokens(
            context.messages, context.request_params.get("tools"), complete=True, local_estimate=estimate,
        )
        output = int(context.request_params.get("max_tokens") or getattr(self._agent.llm, "max_tokens", 0))
        if (self._check_context and self._agent.context.automatic_strategies
                and pressure >= self._agent.context.pressure_threshold(output)):
            raise _ContextPressure(context)
        if pressure + output > self._agent.context.max_tokens:
            raise ContextWindowExceeded("Prepared request exceeds the configured context window.")

        if self._agent.max_total_tokens is None:
            return
        remaining = (
            self._agent.max_total_tokens
            - self._agent.state.total_prompt_tokens
            - self._agent.state.total_completion_tokens
            - estimate
        )
        if remaining <= 0:
            raise _RequestTokenBudgetExhausted

        transformed_limit = context.request_params.get("max_tokens")
        if transformed_limit == self._preliminary_max_output_tokens:
            transformed_limit = getattr(self._agent.llm, "max_tokens", remaining)
        requested = (
            remaining if transformed_limit is None else max(1, int(transformed_limit))
        )
        self._requested_output_ceiling = requested
        context.request_params["max_tokens"] = min(requested, remaining)

    def refresh_estimate(self, context: BeforeLLMRequestContext) -> int:
        """Refresh calibration after a dispatch callback only shrinks payload."""
        messages = normalize_provider_message_roles(context.messages)
        context.messages = messages
        request_tools = context.request_params.get("tools")
        tools = (
            list(request_tools) if isinstance(request_tools, (list, tuple)) else None
        )
        estimate = self._agent.context.estimate_request_tokens(messages, tools)
        self.local_request_estimate = estimate
        return estimate

    def refresh_after_dispatch(self, context: BeforeLLMRequestContext) -> None:
        """Rebudget after a deferred callback removes part of the payload."""
        previous_estimate = self.local_request_estimate
        estimate = self.refresh_estimate(context)
        if previous_estimate is not None and estimate > previous_estimate:
            raise _DispatchPayloadContractViolation(
                "dispatch callback marked the request as reduced, "
                "but its token estimate increased"
            )
        if (
            self._agent.max_total_tokens is None
            or self._requested_output_ceiling is None
        ):
            return
        remaining = (
            self._agent.max_total_tokens
            - self._agent.state.total_prompt_tokens
            - self._agent.state.total_completion_tokens
            - estimate
        )
        if remaining <= 0:
            raise _RequestTokenBudgetExhausted
        context.request_params["max_tokens"] = min(
            self._requested_output_ceiling,
            remaining,
        )


class _BudgetingHookRegistry:
    """Delegate hooks once, then budget their final before-request payload."""

    def __init__(self, registry: Any, budget: _FinalRequestBudget) -> None:
        self._registry = registry
        self._budget = budget

    def __getattr__(self, name: str) -> Any:
        return getattr(self._registry, name)

    def run_guards(self, hook_point: HookPoint, context: Any):
        return self._registry.run_guards(hook_point, context)

    def run_transforms(self, hook_point: HookPoint, context: Any):
        transformed = self._registry.run_transforms(hook_point, context)
        if hook_point is HookPoint.BEFORE_LLM_REQUEST:
            self._budget.apply(cast(BeforeLLMRequestContext, transformed))
        return transformed

    def run_observers(self, hook_point: HookPoint, context: Any):
        return self._registry.run_observers(hook_point, context)

    def refresh_final_request_budget(
        self,
        context: BeforeLLMRequestContext,
    ) -> None:
        self._budget.refresh_after_dispatch(context)


class AgentLoop:
    """Manages the agent's conversation loop."""

    def __init__(
        self, agent: "Agent", *, prompt_fn: Callable[..., str], shell_name: str
    ):
        self.agent = agent
        self._projection = RequestProjector(
            agent, prompt_fn=prompt_fn, shell_name=shell_name,
            state=getattr(agent, "request_projection_state", RequestProjectionState()),
        )
        self.last_response_streamed = False
        self.last_turn_outcome: str = "completed"
        self.round_limit_reached = False

    def _flush_runtime_issues(self) -> bool:
        flush = getattr(
            self.agent._executor,
            "flush_pending_runtime_issues",
            None,
        )
        return not callable(flush) or flush() is not None


    def _wire_settings(self, *args, **kwargs):
        return self._projection._wire_settings(*args, **kwargs)


    def _full_messages(self, *args, **kwargs):
        return self._projection._full_messages(*args, **kwargs)


    def _record_request_envelopes(self, *args, **kwargs):
        return self._projection._record_request_envelopes(*args, **kwargs)

    def _record_dispatched_request_envelope(self, *args, **kwargs):
        return self._projection._record_dispatched_request_envelope(*args, **kwargs)


    def _tool_schemas(self, *args, **kwargs):
        return self._projection._tool_schemas(*args, **kwargs)

    def _record_image_traffic(self, attempt_id: str) -> None:
        attempts = getattr(self.agent.llm, "last_image_attempts", None)
        if not attempts or not any(
            item.get("image_count") or item.get("degradation_level")
            for item in attempts
        ):
            return
        self.agent.history_ledger.append(
            "image_payload_observed",
            {
                "attempt_id": attempt_id,
                "attempts": [dict(item) for item in attempts],
                "image_base64_bytes": sum(
                    item.get("image_base64_bytes", 0) for item in attempts
                ),
                "measurement": "base64 payload bytes across provider attempts; not network wire bytes",
            },
            agent_id=self.agent.agent_id,
            turn_id=self.agent._current_turn_id,
            api_round_id=attempt_id,
        )

    def _record_request_interrupt_marker(
        self, *, attempt_id: str, interrupt_epoch: int
    ) -> None:
        marker = mark_synthetic_user_message(
            "<request_interrupted>\n"
            "The preceding assistant response was interrupted before completion.\n"
            "Treat it as incomplete and follow the user's latest direction.\n"
            "</request_interrupted>",
            tag="request_interrupted",
            source="interrupt_marker",
        )
        self.agent._append_message(
            marker,
            source="interrupt_marker",
            history_metadata={
                "attempt_id": attempt_id,
                "interrupt_epoch": interrupt_epoch,
            },
        )

    def _dispatch_round_attempt(self, round_num: int, *, final_handoff: bool = False):
        """Dispatch until one attempt settles without a round interrupt."""
        pressure_checked = False
        overflow_retries = 0
        while True:
            attempt_id = self.agent.next_request_attempt_id(round_num)
            # A steering admission becomes model-visible only at this boundary,
            # and is correlated with the request that will consume it.
            self.agent._drain_user_steering(attempt_id=attempt_id)
            self.agent._inject_completed_subagent_jobs()

            streamed_output = False
            streamed_reasoning = False
            image_traffic_recorded = False

            def _on_token(token: str) -> None:
                nonlocal streamed_output
                streamed_output = True
                self.agent._emit_event(AgentEvent.stream_token(token))

            def _on_reasoning(token: str) -> None:
                nonlocal streamed_reasoning
                streamed_reasoning = True
                self.agent._emit_event(
                    AgentEvent(
                        event_type=AgentEventType.STREAM_REASONING,
                        data={
                            "token": token,
                            "display_mode": self.agent.reasoning_display_mode,
                        },
                    )
                )

            if not self.agent.recover_control_plane_if_required():
                raise RuntimeError(
                    "Control state persistence is unavailable; refusing to issue "
                    "another model request until ledger recovery can be saved."
                )
            self.agent.report_operation_phase(
                "request_build",
                detail=f"round {round_num + 1}",
            )
            request_messages = self._full_messages()
            request_tools = None if final_handoff else self._tool_schemas()
            restored = getattr(self.agent, "_restored_replay_envelope", None)
            if (
                not final_handoff
                and restored is not None
                and restored.validate()
                and content_hash(request_tools) == content_hash(restored.tools)
            ):
                request_tools = [dict(tool) for tool in restored.tools]
            local_request_estimate = self.agent.context.estimate_request_tokens(
                request_messages, request_tools
            )
            local_history_estimate = self.agent.context.get_context_tokens(
                self.agent.state.messages
            )
            max_output_tokens = None
            if self.agent.max_total_tokens is not None:
                remaining = (
                    self.agent.max_total_tokens
                    - self.agent.state.total_prompt_tokens
                    - self.agent.state.total_completion_tokens
                    - local_request_estimate
                )
                max_output_tokens = min(
                    int(getattr(self.agent.llm, "max_tokens", max(1, remaining))),
                    max(1, remaining),
                )
            final_budget = _FinalRequestBudget(
                self.agent,
                preliminary_max_output_tokens=max_output_tokens,
                check_context=not pressure_checked,
            )

            baseline_epoch = self.agent.round_interrupt_epoch()
            cancellation = CancellationView(
                self.agent._stop_event,
                self.agent.round_interrupt_epoch,
                baseline_epoch,
            )
            self.agent.history_ledger.append(
                "request_attempt_dispatched",
                {
                    "attempt_id": attempt_id,
                    "round_index": round_num,
                    **({"summary_phase": True} if final_handoff else {}),
                    "interrupt_epoch_baseline": baseline_epoch,
                },
                agent_id=self.agent.agent_id,
                turn_id=self.agent._current_turn_id,
                api_round_id=attempt_id,
            )
            try:
                images = image_parts(request_messages)
                modalities = tuple(getattr(self.agent.llm, "support_modal", ()) or ())
                notice_key = (
                    self.agent.image_turn_id
                    or self.agent._current_turn_id
                    or "restored-history",
                    str(getattr(self.agent.llm, "model", "unknown")),
                )
                if (
                    images
                    and "image" not in modalities
                    and self.agent._image_omission_notice_key != notice_key
                ):
                    self.agent._image_omission_notice_key = notice_key
                    self.agent._emit_event(
                        AgentEvent.diagnostic(
                            f"{len(images)} image(s) remain in history but are withheld "
                            "from this request because the current model is text-only.",
                            code="images.withheld_text_model",
                            severity="info",
                            details={"count": len(images), "model": notice_key[1]},
                        )
                    )
                self.agent.state.total_model_calls += 1
                resp = self.agent.llm.chat(
                    messages=request_messages,
                    tools=request_tools,
                    on_token=_on_token,
                    on_reasoning_token=_on_reasoning,
                    hook_registry=_BudgetingHookRegistry(
                        self.agent.hook_registry,
                        final_budget,
                    ),
                    session_id=getattr(self.agent, "current_session_id", None),
                    trace_id=attempt_id.replace(":", "_"),
                    metadata={
                        "agent_id": self.agent.agent_id,
                        "session_generation": self.agent.session_generation,
                        "turn_id": self.agent._current_turn_id,
                        "round_index": round_num,
                        **({"summary_phase": True} if final_handoff else {}),
                        "image_turn_id": self.agent.image_turn_id,
                        "image_retention": getattr(
                            getattr(self.agent.runtime_config, "context", None),
                            "image_retention",
                            "history",
                        ),
                        "attempt_id": attempt_id,
                        "active_mode": self.agent.active_mode,
                        "pending_tool_calls": len(
                            self.agent._collect_pending_tool_calls()
                        ),
                        "volatile_tail": True,
                    },
                    cancellation_event=cancellation,
                    max_output_tokens=max_output_tokens,
                )
            except IncompleteModelResponse as error:
                # Record the dispatched request and usage through the same path as
                # other responses before reporting the incomplete turn to its caller.
                resp = error.response
            except _ContextPressure as pressure:
                # This attempt never reached the provider. Auxiliary traffic is
                # recorded with its own compaction event, not this attempt ID.
                image_traffic_recorded = True
                self.agent.state.total_model_calls -= 1
                pressure_checked = True
                self.agent.history_ledger.append(
                    "request_attempt_deferred",
                    {"attempt_id": attempt_id, "reason": "context_compaction"},
                    agent_id=self.agent.agent_id, turn_id=self.agent._current_turn_id,
                    api_round_id=attempt_id,
                )
                try:
                    self.agent.maybe_compress_context(
                        self.agent.llm, reason="request pressure checkpoint",
                        request_messages=pressure.messages, request_tools=pressure.tools,
                        output_tokens=pressure.output_tokens,
                    )
                except CompactionError as error:
                    self.agent._emit_event(AgentEvent.diagnostic(
                        str(error), code="compression.failed", severity="warning",
                    ))
                continue
            except ContextWindowExceeded:
                self._record_image_traffic(attempt_id)
                image_traffic_recorded = True
                if (not self.agent.context.automatic_strategies
                        or overflow_retries >= self.agent.context.max_overflow_retries
                        or streamed_output or streamed_reasoning):
                    raise
                prepared = final_budget.prepared_context
                if prepared is None:
                    raise
                try:
                    changed = self.agent.maybe_compress_context(
                        self.agent.llm, reason="context overflow recovery",
                        request_messages=prepared.messages,
                        request_tools=prepared.request_params.get("tools"),
                        output_tokens=prepared.request_params.get("max_tokens"),
                        trigger="context-overflow",
                    )
                except CompactionError as error:
                    self.agent._emit_event(AgentEvent.diagnostic(
                        str(error), code="compression.failed", severity="warning",
                    ))
                    changed = False
                if not changed:
                    raise
                overflow_retries += 1
                pressure_checked = True
                continue
            except _DispatchPayloadContractViolation as error:
                self.agent.state.total_model_calls -= 1
                self.agent.history_ledger.append(
                    "request_attempt_rejected",
                    {
                        "attempt_id": attempt_id,
                        "round_index": round_num,
                        **({"summary_phase": True} if final_handoff else {}),
                        "reason": "dispatch_payload_contract_violation",
                        "error": str(error),
                    },
                    agent_id=self.agent.agent_id,
                    turn_id=self.agent._current_turn_id,
                    api_round_id=attempt_id,
                )
                raise
            except _RequestTokenBudgetExhausted:
                self.agent.state.total_model_calls -= 1
                self.agent.history_ledger.append(
                    "request_attempt_rejected",
                    {
                        "attempt_id": attempt_id,
                        "round_index": round_num,
                        "reason": "token_budget_exhausted",
                        **({"summary_phase": True} if final_handoff else {}),
                    },
                    agent_id=self.agent.agent_id,
                    turn_id=self.agent._current_turn_id,
                    api_round_id=attempt_id,
                )
                return None
            except LLMRequestCancelled:
                interrupt_epoch = self.agent.round_interrupt_epoch()
                self.agent.history_ledger.append(
                    "request_attempt_cancelled",
                    {
                        "attempt_id": attempt_id,
                        "round_index": round_num,
                        "interrupt_epoch": interrupt_epoch,
                        **({"summary_phase": True} if final_handoff else {}),
                    },
                    agent_id=self.agent.agent_id,
                    turn_id=self.agent._current_turn_id,
                    api_round_id=attempt_id,
                )
                if self.agent.stop_requested() or interrupt_epoch <= baseline_epoch:
                    raise
                if streamed_output or streamed_reasoning:
                    self.agent._emit_event(
                        AgentEvent.assistant_stream_interrupted(
                            attempt_id=attempt_id,
                            interrupt_epoch=interrupt_epoch,
                        )
                    )
                if streamed_output or streamed_reasoning:
                    self._record_request_interrupt_marker(
                        attempt_id=attempt_id,
                        interrupt_epoch=interrupt_epoch,
                    )
                continue

            finally:
                if not image_traffic_recorded:
                    self._record_image_traffic(attempt_id)

            if final_budget.local_request_estimate is not None:
                local_request_estimate = final_budget.local_request_estimate

            self._record_dispatched_request_envelope(
                request_messages,
                request_tools or [],
                attempt_id=attempt_id,
            )
            self._record_response(resp, local_request_estimate, local_history_estimate, attempt_id)
            return resp, streamed_output, attempt_id, baseline_epoch

    def _record_response(
        self, resp: LLMResponse, local_request_estimate: int,
        local_history_estimate: int, attempt_id: str,
    ) -> None:
        cached_tokens = getattr(resp, "cached_input_tokens", None)
        self.agent.state.total_prompt_tokens += resp.prompt_tokens
        self.agent.state.total_completion_tokens += resp.completion_tokens
        self.agent.state.total_cached_input_tokens += cached_tokens or 0
        self.agent.context.observe_usage(
            actual_prompt_tokens=resp.prompt_tokens,
            cached_input_tokens=cached_tokens,
            local_request_estimate=local_request_estimate,
            local_history_estimate=local_history_estimate,
            request_boundary=attempt_id,
            model_profile=str(getattr(self.agent.llm, "model", "unknown")),
        )
        self.agent.history_ledger.append(
            "usage_observed",
            {
                "actual_prompt_tokens": resp.prompt_tokens,
                "cached_input_tokens": cached_tokens,
                "local_request_estimate": local_request_estimate,
                "local_history_estimate": local_history_estimate,
                "request_boundary": attempt_id,
                "attempt_id": attempt_id,
                "model_profile": str(getattr(self.agent.llm, "model", "unknown")),
            },
            agent_id=self.agent.agent_id,
            turn_id=self.agent._current_turn_id,
            api_round_id=attempt_id,
        )

        if getattr(resp, "finish_reason", None) not in INCOMPLETE_FINISH_REASONS:
            return
        metadata = {"attempt_id": attempt_id, "finish_reason": resp.finish_reason}
        if resp.content:
            self.agent._append_message(
                {"role": "assistant", "content": resp.content},
                source="assistant_partial", history_metadata=metadata,
            )
        error = IncompleteModelResponse(resp)
        self.agent._append_message(
            synthetic_user_message("runtime_instruction", str(error), source="response_incomplete"),
            source="response_incomplete", history_metadata=metadata,
        )
        raise error

    def run(self) -> str:
        """Run the conversation loop."""
        self.last_turn_outcome = "completed"
        self.round_limit_reached = False
        self.agent.report_operation_phase("mcp_wait")
        self.agent.seal_startup_capabilities()
        if not self._flush_runtime_issues():
            self.last_turn_outcome = "runtime_issues_failed"
            return "(stopped: runtime failure facts could not be published)"
        if self.agent.stop_requested():
            self.last_turn_outcome = "cancelled"
            return "(stopped by cancellation request)"

        for round_num in range(self.agent.max_rounds):
            if self.agent.stop_requested():
                self.last_turn_outcome = "cancelled"
                return "(stopped by cancellation request)"
            if (
                self.agent.max_total_tokens is not None
                and self.agent.state.total_prompt_tokens
                + self.agent.state.total_completion_tokens
                >= self.agent.max_total_tokens
            ):
                self.last_turn_outcome = "token_budget"
                return "(sub-agent token budget exhausted)"

            message_source = self.agent._external_message_source
            if callable(message_source):
                for external_message in message_source():
                    content = (
                        external_message.model_text()
                        if hasattr(external_message, "model_text")
                        else str(external_message)
                    )
                    self.agent._append_message(
                        synthetic_user_message(
                            "inter_agent_message",
                            content,
                            source="parent_to_child_mailbox",
                        ),
                        source="parent_to_child",
                    )

            self.agent.state.current_round = round_num
            dispatched_attempt = self._dispatch_round_attempt(round_num)
            if dispatched_attempt is None:
                self.last_turn_outcome = "token_budget"
                return "(sub-agent token budget exhausted before request)"
            (
                resp,
                streamed_output,
                attempt_id,
                tool_interrupt_baseline,
            ) = dispatched_attempt

            # Store reasoning content for /thinking command
            if resp.reasoning_content:
                self.agent.last_reasoning_content = resp.reasoning_content
                self.agent.history_ledger.append(
                    "reasoning_metadata",
                    {
                        "present": True,
                        "characters": len(resp.reasoning_content),
                        "display_mode": self.agent.reasoning_display_mode,
                    },
                    agent_id=self.agent.agent_id,
                    turn_id=self.agent._current_turn_id,
                    api_round_id=attempt_id,
                )

            # No tool calls -> done
            if not resp.tool_calls:
                self.agent._append_message(resp.message, source="assistant_response")
                if self.agent._has_user_steering():
                    continue
                if self.agent._has_subagent_activity():
                    self.agent._inject_completed_subagent_jobs()
                    continue
                self.last_response_streamed = streamed_output
                self.last_turn_outcome = "completed"
                return resp.content

            # Tool calls -> execute
            self.agent._append_message(resp.message, source="assistant_tool_calls")

            if (
                self.agent.max_tool_calls is not None
                and self.agent.state.total_tool_calls + len(resp.tool_calls)
                > self.agent.max_tool_calls
            ):
                for tc in resp.tool_calls:
                    self.agent._append_message(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": "Sub-agent tool-call budget exhausted; summarize current findings.",
                        },
                        source="tool_budget_result",
                    )
                continue
            self.agent.state.total_tool_calls += len(resp.tool_calls)

            if len(resp.tool_calls) == 1:
                tc = resp.tool_calls[0]
                self.agent._emit_event(
                    AgentEvent.tool_call_start(
                        tc.name, tc.arguments, tool_call_id=tc.id
                    )
                )
                execute = self.agent._executor.execute
                if "interrupt_baseline" in inspect.signature(execute).parameters:
                    result = execute(
                        tc,
                        interrupt_baseline=tool_interrupt_baseline,
                    )
                else:
                    result = execute(tc)
                self.agent._append_message(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": result,
                    },
                    source="tool_result",
                )
            else:
                # Tool execution stays concurrent. The root-scoped approval
                # coordinator serializes only calls that actually reach a
                # human review prompt.
                for tc in resp.tool_calls:
                    self.agent._emit_event(
                        AgentEvent.tool_call_start(
                            tc.name, tc.arguments, tool_call_id=tc.id
                        )
                    )
                execute_parallel = self.agent._executor.execute_parallel
                if (
                    "interrupt_baseline"
                    in inspect.signature(execute_parallel).parameters
                ):
                    results = execute_parallel(
                        resp.tool_calls,
                        interrupt_baseline=tool_interrupt_baseline,
                    )
                else:
                    results = execute_parallel(resp.tool_calls)
                for tc, result in zip(resp.tool_calls, results):
                    self.agent._append_message(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": result,
                        },
                        source="tool_result",
                    )

            if not self._flush_runtime_issues():
                self.last_turn_outcome = "runtime_issues_failed"
                return "(stopped: runtime failure facts could not be published)"

            if self.agent._park_request is not None:
                request_id = self.agent._park_request.get("guidance_request_id", "-")
                self.last_turn_outcome = "parked"
                return f"(sub-agent parked for guidance: {request_id})"

            # Flush any sub-agent injections buffered during tool execution.
            self.agent._flush_pending_subagent_injections()
            self.agent._inject_completed_subagent_jobs()

        self.round_limit_reached = True
        if self.agent.stop_requested():
            self.last_turn_outcome = "cancelled"
            return "(stopped by cancellation request)"

        # The runtime can resume the same goal with its existing history and tools.
        if self.agent.max_rounds > 0 and self.agent.can_auto_continue_goal():
            self.last_turn_outcome = "max_rounds"
            return ""

        summary_prompt = (
            "Your working-round budget is exhausted. Stop working and do not call any tools. "
            "Return a concise handoff of the work already performed. Include: "
            "(1) completed findings or changes, (2) concrete evidence and relevant files, "
            "(3) incomplete items or blockers, and (4) the recommended next step. "
            "Do not discard partial results and do not claim unfinished work is complete."
        )
        self.agent._append_message(
            synthetic_user_message(
                "runtime_instruction",
                summary_prompt,
                source="max_round_handoff",
                attributes={"kind": "max_round_handoff"},
            ),
            source="max_round_summary_instruction",
        )
        attempt = self._dispatch_round_attempt(self.agent.max_rounds, final_handoff=True)
        if attempt is None:
            self.last_turn_outcome = "token_budget"
            return "(sub-agent token budget exhausted before final handoff)"
        summary_resp, summary_streamed, _, _ = attempt

        self.last_response_streamed = summary_streamed
        self.agent._append_message(summary_resp.message, source="assistant_summary")
        self.last_turn_outcome = "max_rounds"
        return summary_resp.content or "(reached maximum tool-call rounds)"
