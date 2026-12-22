import json
import threading
from pathlib import Path

import pytest

from reuleauxcoder.domain.agent.agent import Agent, RuntimeIssue
from reuleauxcoder.domain.agent.events import AgentEvent
from reuleauxcoder.domain.agent.tool_outcome import ToolOutcome, ToolOutcomeStatus
from reuleauxcoder.domain.context.replay import ReplayEnvelope, content_hash
from reuleauxcoder.domain.history import HistoryLedger
from reuleauxcoder.domain.session.models import Session
from reuleauxcoder.infrastructure.persistence.session_store import SessionStore


class _LLM:
    model = "test-model"


def test_context_replacement_does_not_delete_prior_history_events() -> None:
    agent = Agent(llm=_LLM(), tools=[])
    raw = {"role": "tool", "tool_call_id": "call", "content": "raw output"}
    agent._append_message(raw, source="tool_result")

    agent._replace_context_messages(
        [{"role": "system", "content": "checkpoint"}],
        reason="test checkpoint",
    )

    events = agent.history_ledger.events
    assert events[0].kind == "message_committed"
    assert events[0].payload["message"]["content"] == "raw output"
    assert events[1].kind == "tool_result"
    assert events[2].kind == "context_view_committed"
    assert agent.messages == [{"role": "system", "content": "checkpoint"}]


def test_raise_floor_reserves_sequences_without_emitting_events() -> None:
    ledger = HistoryLedger()
    ledger.append("session_lifecycle", {"state": "started"})

    ledger.raise_floor(4)

    assert ledger.last_sequence == 4
    assert len(ledger.events) == 1
    event = ledger.append("session_lifecycle", {"state": "resumed"})
    assert event.seq == 5


def test_raise_floor_never_lowers_the_current_floor() -> None:
    ledger = HistoryLedger()
    ledger.append("session_lifecycle", {"state": "started"})

    ledger.raise_floor(0)
    assert ledger.last_sequence == 1

    ledger.raise_floor(1)
    assert ledger.last_sequence == 1


def test_raise_floor_rejects_invalid_floors() -> None:
    ledger = HistoryLedger()

    with pytest.raises(ValueError):
        ledger.raise_floor(-1)
    with pytest.raises(ValueError):
        ledger.raise_floor(True)  # type: ignore[arg-type]


def test_message_ledger_event_has_top_level_runtime_attribution(tmp_path) -> None:
    agent = Agent(llm=_LLM(), tools=[])
    agent.current_session_id = "session-1"
    agent.bind_session_persistence(
        events_path=tmp_path / "events.jsonl", callback=lambda: None
    )
    agent._current_turn_id = "turn-7"
    agent.state.current_round = 2
    agent._append_message({"role": "user", "content": "hello"}, source="user_input")

    event = agent.history_ledger.events[-1]
    encoded = event.to_dict()
    assert event.schema_version == 2
    assert event.session_id == "session-1"
    assert event.agent_id == agent.agent_id
    assert event.turn_id == "turn-7"
    assert event.api_round_id == "turn-7:2"
    assert event.role == "user"
    assert encoded["timestamp"] == event.created_at


def test_one_message_batches_semantic_events_into_one_fsync(
    tmp_path, monkeypatch
) -> None:
    fsync_calls = []
    monkeypatch.setattr(
        "reuleauxcoder.domain.history.os.fsync",
        lambda fd: fsync_calls.append(fd),
    )
    ledger = HistoryLedger(sink_path=tmp_path / "events.jsonl")

    ledger.append_message(
        {"role": "user", "content": "hello"},
        source="user_input",
    )

    assert [event.kind for event in ledger.events] == [
        "message_committed",
        "user_message",
    ]
    assert len(fsync_calls) == 1


def test_events_appended_while_unbound_are_flushed_on_bind(tmp_path) -> None:
    ledger = HistoryLedger()
    event = ledger.append("steering_discarded", {"steering_id": "s1"})
    path = tmp_path / "events.jsonl"

    ledger.bind_jsonl(path)

    persisted = [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
    ]
    assert [item["event_id"] for item in persisted] == [event.event_id]


def test_binding_empty_ledger_does_not_materialize_session_directory(tmp_path) -> None:
    ledger = HistoryLedger()
    path = tmp_path / "session" / "events.jsonl"

    ledger.bind_jsonl(path)

    assert not path.parent.exists()


def test_failed_unbound_flush_is_retained_for_a_later_bind(
    tmp_path, monkeypatch
) -> None:
    ledger = HistoryLedger()
    event = ledger.append("steering_discarded", {"steering_id": "s1"})
    path = tmp_path / "events.jsonl"
    write = ledger._write_sink_events
    attempts = 0

    def flaky_write(events) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("disk unavailable")
        write(events)

    monkeypatch.setattr(ledger, "_write_sink_events", flaky_write)

    with pytest.raises(OSError, match="disk unavailable"):
        ledger.bind_jsonl(path)
    ledger.bind_jsonl(path)

    persisted = [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
    ]
    assert [item["event_id"] for item in persisted] == [event.event_id]


def test_structured_tool_lifecycle_is_persisted_as_runtime_truth() -> None:
    agent = Agent(llm=_LLM(), tools=[])
    agent._current_turn_id = "turn"
    agent._emit_event(
        AgentEvent.tool_call_start("shell", {"command": "false"}, tool_call_id="tc")
    )
    agent._emit_event(
        AgentEvent.tool_call_end(
            "shell",
            "failed",
            tool_call_id="tc",
            outcome=ToolOutcome(
                status=ToolOutcomeStatus.FAILED,
                summary="command failed",
                exit_code=1,
            ),
        )
    )

    started, finished = agent.history_ledger.events
    assert started.kind == "tool_call_started"
    assert started.payload["arguments"] == {"command": "false"}
    assert finished.kind == "tool_call_finished"
    assert finished.payload["status"] == "failed"
    assert finished.payload["exit_code"] == 1


def test_request_audit_keeps_overlay_out_of_replay_items() -> None:
    agent = Agent(llm=_LLM(), tools=[])
    agent._append_message({"role": "user", "content": "do work"}, source="user_input")
    request_messages = agent._loop._projection._full_messages()

    agent._loop._projection._record_request_envelopes(request_messages, [])

    replay = agent.replay_envelope
    assert replay is not None and replay.validate()
    assert list(replay.items) == [{"role": "user", "content": "do work"}]
    assert len(replay.item_provenance) == len(replay.items)
    assert replay.item_provenance[0]["source_event_ids"]
    request_event = agent.history_ledger.events[-1]
    assert request_event.kind == "request_committed"
    assert "<execution_state" in request_event.payload["overlay"]["content"]
    assert request_event.payload["replay"]["item_count"] == 1
    assert "items" not in request_event.payload["replay"]
    assert all(
        "<execution_state" not in str(item.get("content")) for item in replay.items
    )


def test_request_audit_hashes_exact_dispatched_payload() -> None:
    agent = Agent(llm=_LLM(), tools=[])
    messages = agent._loop._projection._full_messages()
    payload = {
        "model": "hook-selected-model",
        "messages": messages,
        "tools": [],
        "stream": True,
        "temperature": 0.25,
        "stream_options": {"include_usage": True},
    }

    agent._loop._projection._record_request_envelopes(
        messages,
        [],
        request_settings={
            "stream": True,
            "temperature": 0.25,
            "stream_options": {"include_usage": True},
        },
        model_profile="hook-selected-model",
        canonical_request_payload=payload,
    )

    replay = agent.replay_envelope
    assert replay is not None
    assert replay.request_settings["dispatched"]["temperature"] == 0.25
    assert "configured" in replay.request_settings
    assert agent.request_envelopes[-1].canonical_request_hash == content_hash(payload)


def test_resume_restores_committed_history_and_cache_watermarks() -> None:
    agent = Agent(llm=_LLM(), tools=[])
    replay = ReplayEnvelope.create(
        session_id="session",
        cache_epoch=3,
        history_version=7,
        model_profile="test-model",
        provider_family="openai-compatible",
        request_mode="chat-completions",
        instructions=[{"role": "system", "content": "stable"}],
        tools=[],
        items=[{"role": "user", "content": "restored"}],
    )
    session = Session(
        id="session",
        model="test-model",
        saved_at="now",
        messages=list(replay.items),
        replay_envelope=replay,
        history_completeness="complete",
    )

    agent.restore_history_runtime(session)

    assert agent.messages[0]["content"] == "restored"
    assert agent.context.history_version == 7
    assert agent.context.cache_epoch == 3
    assert agent.request_projection_state.restored_replay is replay


def test_legacy_event_migration_preserves_longest_resume_request_prefix(
    tmp_path: Path,
) -> None:
    original_agent = Agent(llm=_LLM(), tools=[])
    system = original_agent._loop._projection._full_messages()[0]
    items = [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "first answer"},
        {"role": "user", "content": "continue from here"},
    ]
    settings = original_agent._loop._projection._wire_settings()
    replay = ReplayEnvelope.create(
        session_id="session-prefix",
        cache_epoch=4,
        history_version=9,
        model_profile="test-model",
        provider_family="openai-compatible",
        request_mode="chat-completions",
        request_settings={"configured": settings, "dispatched": settings},
        instructions=[system],
        tools=[],
        items=items,
    )
    ledger = HistoryLedger()
    legacy_request = ledger.append(
        "request_committed",
        {"request": {}, "replay": replay.to_dict(), "overlay": {}},
    )
    store = SessionStore(tmp_path)
    store.save(
        messages=items,
        model="test-model",
        session_id="session-prefix",
        history_events=list(ledger.events),
        replay_envelope=replay,
    )
    # Recreate the pre-v2 on-disk event shape; normal writes already compact it.
    events_path = tmp_path / "session-prefix" / "events.jsonl"
    events_path.write_text(
        json.dumps(legacy_request.to_dict(), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    loaded = store.load("session-prefix")
    assert loaded is not None and loaded.replay_envelope is not None
    resumed_agent = Agent(llm=_LLM(), tools=[])
    resumed_agent.restore_history_runtime(loaded)
    next_request = resumed_agent._loop._projection._full_messages()
    previous_stable_prefix = [dict(system), *items]
    matched = 0
    for previous, current in zip(previous_stable_prefix, next_request):
        if previous != current:
            break
        matched += 1

    assert matched == len(previous_stable_prefix)
    assert len(next_request) > matched
    assert loaded.replay_envelope.stable_prefix_hash == replay.stable_prefix_hash
    assert resumed_agent.context.cache_epoch == 4
    assert resumed_agent.context.history_version == 9


def test_resume_migrates_legacy_system_prefix_once() -> None:
    agent = Agent(llm=_LLM(), tools=[])
    replay = ReplayEnvelope.create(
        session_id="session",
        cache_epoch=3,
        history_version=7,
        model_profile="old-model",
        provider_family="openai-compatible",
        request_mode="chat-completions",
        request_settings={},
        instructions=[{"role": "system", "content": "old stable instructions"}],
        tools=[],
        items=[{"role": "user", "content": "restored user message"}],
    )
    session = Session(
        id="session",
        model="old-model",
        saved_at="now",
        messages=list(replay.items),
        replay_envelope=replay,
        history_completeness="complete",
    )
    agent.restore_history_runtime(session)

    first = agent._loop._projection._full_messages()
    second = agent._loop._projection._full_messages()

    assert first[0]["role"] == "system"
    assert "# Runtime Context Protocol" in first[0]["content"]
    assert first[1] == {"role": "user", "content": "restored user message"}
    assert second[0] == first[0]
    assert agent.request_projection_state.restored_replay is None
    assert agent.context.history_version == 8
    assert agent.context.cache_epoch == 4
    migrations = [
        event
        for event in agent.history_ledger.events
        if event.kind == "stable_context_updated"
    ]
    assert len(migrations) == 1


def test_resume_does_not_emit_false_update_for_matching_configured_settings() -> None:
    agent = Agent(llm=_LLM(), tools=[])
    current_system = agent._loop._projection._full_messages()[0]
    replay = ReplayEnvelope.create(
        session_id="session",
        cache_epoch=0,
        history_version=0,
        model_profile="test-model",
        provider_family="openai-compatible",
        request_mode="chat-completions",
        request_settings={
            "configured": agent._loop._projection._wire_settings(),
            "dispatched": {"stream": True},
        },
        instructions=[current_system],
        tools=[],
        items=[{"role": "user", "content": "restored"}],
        item_provenance=[{}],
    )
    agent.restore_history_runtime(
        Session(
            id="session",
            model="test-model",
            saved_at="now",
            messages=list(replay.items),
            replay_envelope=replay,
            history_completeness="complete",
        )
    )

    messages = agent._loop._projection._full_messages()

    assert messages[0] == current_system
    assert not any(
        str(item.get("content") or "").startswith("[Runtime context update]")
        for item in agent.messages
    )


def test_resume_restores_actual_usage_calibration_from_ledger() -> None:
    ledger = HistoryLedger(session_id="session", agent_id="root")
    ledger.append(
        "usage_observed",
        {
            "actual_prompt_tokens": 1_200,
            "cached_input_tokens": 900,
            "local_request_estimate": 1_000,
            "local_history_estimate": 800,
            "request_boundary": "turn:1",
            "model_profile": "test-model",
        },
        turn_id="turn",
        api_round_id="turn:1",
    )
    session = Session(
        id="session",
        model="test-model",
        saved_at="now",
        messages=[{"role": "user", "content": "restored"}],
        history_events=list(ledger.events),
    )
    agent = Agent(llm=_LLM(), tools=[])
    agent.restore_history_runtime(session)

    assert agent.context._latest_usage is not None
    assert agent.context._latest_usage.actual_prompt_tokens == 1_200
    assert agent.context._latest_usage.cached_input_tokens == 900


def test_degraded_history_keeps_audit_but_does_not_restore_usage_projection() -> None:
    ledger = HistoryLedger(session_id="session", agent_id="root")
    usage = ledger.append(
        "usage_observed",
        {
            "actual_prompt_tokens": 1_200,
            "cached_input_tokens": 900,
            "local_request_estimate": 1_000,
            "local_history_estimate": 800,
            "request_boundary": "turn:1",
            "model_profile": "test-model",
        },
    )
    session = Session(
        id="session",
        model="test-model",
        saved_at="now",
        messages=[{"role": "user", "content": "restored"}],
        history_events=list(ledger.events),
        history_behavior_projection_safe=False,
    )
    agent = Agent(llm=_LLM(), tools=[])

    agent.restore_history_runtime(session)

    assert usage in agent.history_ledger.events
    assert agent.context._latest_usage is None


def test_degraded_completeness_disables_behavior_even_if_legacy_flag_is_true() -> None:
    ledger = HistoryLedger(session_id="session", agent_id="root")
    ledger.append(
        "usage_observed",
        {
            "actual_prompt_tokens": 1_200,
            "cached_input_tokens": 900,
            "local_request_estimate": 1_000,
            "local_history_estimate": 800,
            "request_boundary": "turn:1",
            "model_profile": "test-model",
        },
    )
    session = Session(
        id="session",
        model="test-model",
        saved_at="now",
        messages=[{"role": "user", "content": "restored"}],
        history_events=list(ledger.events),
        history_completeness="degraded",
        history_behavior_projection_safe=True,
    )
    agent = Agent(llm=_LLM(), tools=[])

    agent.restore_history_runtime(session)

    assert agent.history_ledger.events == ledger.events
    assert agent.context._latest_usage is None


def test_reset_preserves_ledger_truth_but_commits_empty_runtime_view() -> None:
    agent = Agent(llm=_LLM(), tools=[])
    agent._append_message({"role": "user", "content": "keep truth"}, source="user")

    agent.reset()

    assert agent.messages == []
    kinds = [event.kind for event in agent.history_ledger.events]
    assert kinds == [
        "message_committed",
        "user_message",
        "runtime_reset",
        "session_lifecycle",
        "context_view_committed",
    ]
    assert agent.context.cache_epoch == 1


def test_runtime_issues_are_bounded_aggregated_non_consuming_and_reset() -> None:
    agent = Agent(llm=_LLM(), tools=[])
    sentinel = "runtime-issue-secret"
    agent.record_runtime_issue("ui_subscriber", "RuntimeError", "dispatch", 2)
    agent.record_runtime_issue("ui_subscriber", "RuntimeError", "dispatch")
    agent.record_runtime_issue(
        f"ui:{sentinel}",
        sentinel,
        f"../{sentinel}",
        True,
    )
    for index in range(10):
        agent.record_runtime_issue("ui_projection", "SystemExit", f"ref_{index}")

    first = agent.runtime_issue_snapshot()
    second = agent.runtime_issue_snapshot()

    assert first == second
    assert first[0] == RuntimeIssue(
        phase="ui_subscriber",
        error_type="RuntimeError",
        ref="dispatch",
        count=3,
    )
    assert first[1] == RuntimeIssue(
        phase="runtime",
        error_type="Exception",
        ref="observer",
        count=1,
    )
    assert len(first) == 8
    assert first[-1] == RuntimeIssue(
        phase="runtime_issue",
        error_type="Overflow",
        ref="capacity",
        count=5,
    )
    assert sentinel not in repr(first)

    previous_generation = agent.session_generation
    agent.reset()

    assert agent.session_generation == previous_generation + 1
    assert agent.runtime_issue_snapshot() == ()


def test_runtime_issue_rejects_explicit_foreign_or_stale_route() -> None:
    agent = Agent(llm=_LLM(), tools=[])

    assert (
        agent.record_runtime_issue(
            "ui_projection",
            "RuntimeError",
            "execution",
            agent_id="other-agent",
            session_generation=agent.session_generation,
        )
        is False
    )
    assert (
        agent.record_runtime_issue(
            "ui_projection",
            "RuntimeError",
            "execution",
            agent_id=agent.agent_id,
            session_generation=agent.session_generation + 1,
        )
        is False
    )
    assert agent.runtime_issue_snapshot() == ()


def test_runtime_issue_count_saturates() -> None:
    agent = Agent(llm=_LLM(), tools=[])

    agent.record_runtime_issue(
        "ui_projection",
        "RuntimeError",
        "execution",
        2_000_000,
    )
    agent.record_runtime_issue(
        "ui_projection",
        "RuntimeError",
        "execution",
        2_000_000,
    )

    assert agent.runtime_issue_snapshot()[0].count == 1_000_000


def test_event_failure_finishing_after_reset_cannot_pollute_new_generation() -> None:
    agent = Agent(llm=_LLM(), tools=[])
    entered = threading.Event()
    release = threading.Event()

    def late_failure(_event) -> None:
        entered.set()
        assert release.wait(timeout=1)
        raise SystemExit("old-generation-secret")

    agent.add_event_handler(late_failure)
    worker = threading.Thread(target=agent._emit_event, args=(AgentEvent.chat_start("old"),))
    worker.start()
    assert entered.wait(timeout=1)
    agent.reset()
    release.set()
    worker.join(timeout=1)

    assert not worker.is_alive()
    assert agent.runtime_issue_snapshot() == ()


def test_agent_event_handler_failure_is_visible_and_does_not_block_peers() -> None:
    agent = Agent(llm=_LLM(), tools=[])
    seen = []
    agent.add_event_handler(
        lambda _event: (_ for _ in ()).throw(SystemExit("handler-secret"))
    )
    agent.add_event_handler(lambda event: seen.append(event.event_type.value))

    agent._emit_event(AgentEvent.chat_start("event-secret"))

    assert seen == ["chat_start"]
    assert agent.runtime_issue_snapshot() == (
        RuntimeIssue(
            phase="agent_event_delivery",
            error_type="SystemExit",
            ref="agent_event_subscriber",
            count=1,
        ),
    )
    assert "secret" not in repr(agent.runtime_issue_snapshot())


def test_agent_event_recorder_base_exception_does_not_cover_peer_delivery(
    monkeypatch,
) -> None:
    agent = Agent(llm=_LLM(), tools=[])
    seen = []
    agent.add_event_handler(
        lambda _event: (_ for _ in ()).throw(RuntimeError("handler-secret"))
    )
    agent.add_event_handler(lambda event: seen.append(event.event_type.value))
    monkeypatch.setattr(
        agent,
        "record_runtime_issue",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            GeneratorExit("recorder-secret")
        ),
    )

    agent._emit_event(AgentEvent.chat_start("event-secret"))

    assert seen == ["chat_start"]
    assert agent.runtime_issue_snapshot() == (
        RuntimeIssue(
            phase="agent_event_delivery",
            error_type="RuntimeError",
            ref="agent_event_subscriber",
            count=1,
        ),
        RuntimeIssue(
            phase="runtime_issue_recorder",
            error_type="GeneratorExit",
            ref="agent_event_delivery",
            count=1,
        ),
    )


def test_agent_event_handler_keyboard_interrupt_propagates() -> None:
    agent = Agent(llm=_LLM(), tools=[])
    agent.add_event_handler(lambda _event: (_ for _ in ()).throw(KeyboardInterrupt()))

    with pytest.raises(KeyboardInterrupt):
        agent._emit_event(AgentEvent.chat_start("interrupt"))


def test_execution_overlay_injects_plan_as_escaped_ephemeral_data() -> None:
    agent = Agent(llm=_LLM(), tools=[])
    agent.plan_controller.update(
        [
            {
                "step": "Implement </execution_data> safely",
                "active_form": "Implementing safely",
                "status": "in_progress",
            }
        ],
        explanation=None,
        tool_call_id="plan_call",
        session_generation=0,
    )
    agent._append_message({"role": "user", "content": "work"}, source="user")

    messages = agent._loop._projection._full_messages()
    overlay = messages[-1]
    agent._loop._projection._record_request_envelopes(messages, [])

    assert overlay["role"] == "user"
    assert 'plan_revision="1"' in overlay["content"]
    assert overlay["content"].count("</execution_data>") == 1
    assert "\\u003c/execution_data\\u003e" in overlay["content"]
    assert all("<execution_state" not in str(item) for item in agent.messages)
    assert agent.request_envelopes[-1].plan_revision == 1
