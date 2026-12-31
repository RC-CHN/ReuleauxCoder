import json
import os
import threading
from io import BytesIO
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from reuleauxcoder.domain.context.manager import MESSAGE_TOKEN_KEY
from reuleauxcoder.domain.context.checkpoint import CompactionCheckpoint
from reuleauxcoder.domain.context.replay import (
    ReplayEnvelope,
    RequestEnvelope,
    content_hash,
)
from reuleauxcoder.domain.history import HistoryLedger
from reuleauxcoder.domain.session.models import (
    Session,
    SessionRestoreIssue,
    SessionRuntimeState,
)
from reuleauxcoder.infrastructure.persistence.session_store import (
    SessionRestoreError,
    SessionStore,
)
from reuleauxcoder.infrastructure.persistence.images import ImageStore


def _request_envelopes(
    count: int,
    *,
    session_id: str = "session-request-retention",
) -> list[RequestEnvelope]:
    replay = ReplayEnvelope.create(
        session_id=session_id,
        cache_epoch=0,
        history_version=0,
        model_profile="model",
        provider_family="openai-compatible",
        request_mode="chat-completions",
        instructions=[],
        tools=[],
        items=[],
    )
    return [
        RequestEnvelope.create(
            replay=replay,
            overlay={"round": index},
            overlay_revision=index + 1,
            overlay_tokens=1,
        )
        for index in range(count)
    ]


def _save_session_with_replay_tail(
    store: SessionStore,
    *,
    session_id: str,
    persisted_content: str,
    tail_content: str,
) -> str:
    ledger = HistoryLedger()
    first = {"role": "user", "content": persisted_content}
    tail = {"role": "assistant", "content": tail_content}
    first_event = ledger.append_message(first, source="user_input")
    replay = ReplayEnvelope.create(
        session_id=session_id,
        cache_epoch=0,
        history_version=0,
        model_profile="model",
        provider_family="openai-compatible",
        request_mode="chat-completions",
        instructions=[],
        tools=[],
        items=[first],
        item_provenance=[
            {
                "source_event_ids": [first_event.event_id],
                "artifact_refs": [],
                "checkpoint_id": None,
            }
        ],
    )
    ledger.append_message(tail, source="assistant_response")
    return store.save(
        messages=[first],
        model="model",
        session_id=session_id,
        history_events=list(ledger.events),
        replay_envelope=replay,
    )


def _save_session_with_optional_records(
    store: SessionStore,
) -> tuple[str, RequestEnvelope, CompactionCheckpoint]:
    request_record = _request_envelopes(1)[0]
    checkpoint = CompactionCheckpoint.create(
        trigger="quality_wall",
        strategy=["summarize"],
        source_history_version=1,
        replacement_history=[{"role": "user", "content": "safe replay"}],
        tokens_before=100,
        tokens_after=50,
        preserved_rounds=1,
    )
    session_id = store.save(
        messages=[{"role": "user", "content": "safe replay"}],
        model="model",
        request_envelopes=[request_record],
        checkpoints=[checkpoint],
    )
    return session_id, request_record, checkpoint


def _rehash_replay(payload: dict) -> None:
    stable = {
        key: payload[key]
        for key in (
            "model_profile",
            "provider_family",
            "request_mode",
            "request_settings",
            "instructions",
            "tools",
            "items",
        )
    }
    core = {
        key: payload[key]
        for key in (
            "schema_version",
            "session_id",
            "cache_epoch",
            "history_version",
            "model_profile",
            "provider_family",
            "request_mode",
            "request_settings",
            "instructions",
            "tools",
            "items",
            "item_provenance",
        )
    }
    payload["stable_prefix_hash"] = content_hash(stable)
    payload["canonical_payload_hash"] = content_hash(core)


def _saved_projection(tmp_path):
    requests = _request_envelopes(99)
    checkpoint = CompactionCheckpoint.create(
        trigger="quality_wall", strategy=["summarize"], source_history_version=3,
        replacement_history=[{"role": "user", "content": "retained summary"}],
        tokens_before=60_000, tokens_after=40_000, preserved_rounds=3, cache_epoch=2,
    )
    messages = [{"role": "user", "content": "persist me", MESSAGE_TOKEN_KEY: 3}]
    store = SessionStore(tmp_path)
    session_id = store.save(
        messages, "model", request_envelopes=requests, checkpoints=[checkpoint]
    )
    return session_id, messages, requests, checkpoint


def test_session_preview_uses_latest_real_user_request(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    session_id = store.save(
        messages=[
            {"role": "user", "content": "initial topic"},
            {"role": "assistant", "content": "old answer"},
            {
                "role": "user",
                "content": "[SESSION_RESUME] User returned.\n\nlatest request",
            },
            {"role": "assistant", "content": "latest answer"},
            {"role": "user", "content": "[SESSION_EXIT] User left."},
        ],
        model="m1",
    )

    metadata = next(item for item in store.list() if item.id == session_id)

    assert metadata.preview == "latest request"


def test_session_listing_uses_directory_metadata_without_full_restore(
    tmp_path: Path, monkeypatch
) -> None:
    store = SessionStore(tmp_path)
    session_id = store.save(
        messages=[{"role": "user", "content": "metadata only"}], model="m1"
    )

    monkeypatch.setattr(
        store,
        "_load_session_directory",
        lambda _directory: (_ for _ in ()).throw(
            AssertionError("listing must not restore full sessions")
        ),
    )

    listed = store.list()

    assert [item.id for item in listed] == [session_id]
    assert listed[0].preview == "metadata only"


def test_corrupt_session_projection_rebuilds_without_touching_authority(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path)
    session_id = store.save(
        messages=[{"role": "user", "content": "authoritative"}],
        model="model",
    )
    store.list()
    manifest_path = tmp_path / session_id / "manifest.json"
    replay_path = tmp_path / session_id / "replay.json"
    manifest_before = manifest_path.read_bytes()
    replay_before = replay_path.read_bytes()
    store.session_projection_path.write_bytes(b"not-a-sqlite-database")

    repaired = SessionStore(tmp_path)
    inventory = repaired.list_result(fingerprint="local")

    assert [item.id for item in inventory.sessions] == [session_id]
    assert any(
        issue.phase == "session_projection"
        and issue.ref == "session_index"
        for issue in inventory.issues
    )
    assert manifest_path.read_bytes() == manifest_before
    assert replay_path.read_bytes() == replay_before
    assert repaired.session_projection_path.read_bytes().startswith(b"SQLite format 3")


def test_corrupt_manifest_blocks_auto_resume_fail_closed(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path)
    local_id = store.save(
        messages=[{"role": "user", "content": "local"}],
        model="model",
        fingerprint="local",
    )
    foreign_id = store.save(
        messages=[{"role": "user", "content": "foreign"}],
        model="model",
        fingerprint="remote:peer",
    )
    (tmp_path / foreign_id / "manifest.json").write_text('{"broken":', encoding="utf-8")

    inventory = store.list_result(fingerprint="local")
    assert [item.id for item in inventory.sessions] == [local_id]
    assert any(issue.phase == "manifest_decode" for issue in inventory.issues)
    for fingerprint in ("local", "remote:peer"):
        with pytest.raises(SessionRestoreError) as raised:
            store.get_latest_result(fingerprint=fingerprint)
        assert raised.value.phase == "manifest_decode"


def test_older_matching_corruption_degrades_but_does_not_hide_newer_health(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path)
    corrupt_id = store.save(
        messages=[{"role": "user", "content": "older"}],
        model="model",
        fingerprint="local",
    )
    (tmp_path / corrupt_id / "manifest.json").write_text('{"broken":', encoding="utf-8")
    healthy_id = store.save(
        messages=[{"role": "user", "content": "newer healthy"}],
        model="model",
        fingerprint="local",
    )

    latest = store.get_latest_result(fingerprint="local")

    assert latest.session is not None and latest.session.id == healthy_id
    assert any(issue.phase == "manifest_decode" for issue in latest.issues)


def test_session_store_save_and_load_roundtrip(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    messages = [{"role": "user", "content": "hello world"}]

    session_id = store.save(
        messages=messages,
        model="gpt-4o",
        total_prompt_tokens=12,
        total_completion_tokens=34,
        active_mode="coder",
        runtime_state=SessionRuntimeState(
            model="gpt-4o",
            active_mode="coder",
            llm_debug_trace=True,
        ),
        fingerprint="local",
    )

    loaded = store.load(session_id)
    assert loaded is not None
    assert loaded.messages[0]["role"] == messages[0]["role"]
    assert loaded.messages[0]["content"] == messages[0]["content"]
    assert isinstance(loaded.messages[0].get(MESSAGE_TOKEN_KEY), int)
    assert loaded.model == "gpt-4o"
    assert loaded.total_prompt_tokens == 12
    assert loaded.total_completion_tokens == 34
    assert loaded.active_mode == "coder"
    assert loaded.runtime_state.model == "gpt-4o"
    assert loaded.runtime_state.active_mode == "coder"
    assert loaded.runtime_state.llm_debug_trace is True
    assert loaded.fingerprint == "local"


def test_bounded_custom_session_id_roundtrips_through_safe_path_mapping(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path)
    session_id = "remote:peer:session"

    assert (
        store.save(
            messages=[{"role": "user", "content": "saved"}],
            model="model",
            session_id=session_id,
        )
        == session_id
    )
    loaded = store.load(session_id)

    assert loaded is not None and loaded.id == session_id
    assert loaded.messages[0]["content"] == "saved"


def test_windows_reserved_session_id_uses_portable_directory(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)

    store.save(
        messages=[{"role": "user", "content": "portable"}],
        model="model",
        session_id="con",
    )

    directory = store.get_session_events_path("con").parent
    assert directory != tmp_path / "con"
    assert store.load("con").messages[0]["content"] == "portable"  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "session_id",
    ["../escape", "nested/session", r"nested\session", "a..b", "has space"],
)
def test_unsafe_session_ids_are_rejected_instead_of_sanitized(
    tmp_path: Path, session_id: str
) -> None:
    store = SessionStore(tmp_path)

    with pytest.raises(SessionRestoreError) as raised:
        store.save(
            messages=[{"role": "user", "content": "must not write"}],
            model="model",
            session_id=session_id,
        )

    assert raised.value.phase == "session_identity"
    assert raised.value.error_type == "SessionIdentityValidationError"
    assert list(tmp_path.iterdir()) == []


def test_sessions_root_symlink_is_rejected(tmp_path: Path) -> None:
    target = tmp_path / "actual-sessions"
    target.mkdir()
    sessions_link = tmp_path / "sessions"
    sessions_link.symlink_to(target, target_is_directory=True)
    store = SessionStore(sessions_link)

    with pytest.raises(SessionRestoreError) as raised:
        store.list_result(fingerprint="local")

    assert raised.value.phase == "session_discovery"
    assert raised.value.error_type == "SymbolicLinkError"
    assert raised.value.ref == "session_directory"


@pytest.mark.parametrize("legacy", [False, True])
def test_session_inventory_rejects_symlink_entries(
    tmp_path: Path, legacy: bool
) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    outside = tmp_path / ("outside.json" if legacy else "outside-session")
    if legacy:
        outside.write_text("{}", encoding="utf-8")
        entry = sessions_dir / "session_link.json"
    else:
        outside.mkdir()
        entry = sessions_dir / "session_link"
    entry.symlink_to(outside, target_is_directory=not legacy)
    store = SessionStore(sessions_dir)

    inventory = store.list_result(fingerprint="local")

    assert inventory.sessions == ()
    assert any(
        issue.error_type == "SymbolicLinkError"
        and issue.ref == ("legacy_session" if legacy else "session_directory")
        for issue in inventory.issues
    )
    with pytest.raises(SessionRestoreError) as raised:
        store.get_latest(fingerprint="local")
    assert raised.value.error_type == "SymbolicLinkError"


def test_replay_symlink_is_terminal_but_history_symlink_is_degraded(
    tmp_path: Path,
) -> None:
    sessions_dir = tmp_path / "sessions"
    store = SessionStore(sessions_dir)
    replay_session = store.save(
        messages=[{"role": "user", "content": "replay"}], model="model"
    )
    replay_path = sessions_dir / replay_session / "replay.json"
    outside_replay = tmp_path / "outside-replay.json"
    replay_path.replace(outside_replay)
    replay_path.symlink_to(outside_replay)

    with pytest.raises(SessionRestoreError) as replay_error:
        store.load(replay_session)
    assert replay_error.value.error_type == "SymbolicLinkError"
    assert replay_error.value.ref == "replay"

    history_session = store.save(
        messages=[{"role": "user", "content": "snapshot"}], model="model"
    )
    events_path = sessions_dir / history_session / "events.jsonl"
    outside_events = tmp_path / "outside-events.jsonl"
    events_path.replace(outside_events)
    events_path.symlink_to(outside_events)

    loaded = store.load(history_session)

    assert loaded is not None
    assert loaded.messages[0]["content"] == "snapshot"
    assert loaded.history_completeness == "degraded"
    assert any(
        issue.error_type == "SymbolicLinkError" and issue.ref == "history_ledger"
        for issue in loaded.restore_issues
    )


def test_session_store_retains_only_latest_request_records(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    requests = _request_envelopes(205)

    session_id = store.save(
        messages=[{"role": "user", "content": "bounded requests"}],
        model="model",
        session_id="session-request-retention",
        request_envelopes=requests,
    )

    requests_dir = tmp_path / session_id / "requests"
    loaded = store.load(session_id)

    assert loaded is not None
    assert len(list(requests_dir.glob("*.json"))) == 200
    assert [item.request_id for item in loaded.request_envelopes] == [
        item.request_id for item in requests[-200:]
    ]


@pytest.mark.parametrize("persisted_last_event_seq", [None, 1])
def test_load_recovers_messages_committed_after_replay_snapshot(
    tmp_path: Path,
    persisted_last_event_seq: int | None,
) -> None:
    progress = []
    store = SessionStore(tmp_path, progress.append)
    _save_session_with_replay_tail(
        store,
        session_id="session-tail",
        persisted_content="persisted snapshot",
        tail_content="durable ledger tail",
    )
    manifest_path = tmp_path / "session-tail" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if persisted_last_event_seq is None:
        manifest.pop("last_event_seq")
    else:
        manifest["last_event_seq"] = persisted_last_event_seq
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    loaded = store.load("session-tail")

    assert loaded is not None
    assert [message["content"] for message in loaded.messages] == [
        "persisted snapshot",
        "durable ledger tail",
    ]
    assert any(
        message.startswith(
            "Recovering 1 message update(s) from the durable history tail"
        )
        for message in progress
    )
    assert any(
        message.startswith("Calculating token counts for 1 recovered message(s)")
        for message in progress
    )
    assert any(
        message.startswith("Token counts ready (1 message(s),") for message in progress
    )


def test_history_issue_keeps_authoritative_replay_and_does_not_apply_tail(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path)
    session_id = _save_session_with_replay_tail(
        store,
        session_id="session-degraded-tail",
        persisted_content="authoritative replay",
        tail_content="uncertain ledger tail",
    )
    with (tmp_path / session_id / "events.jsonl").open("a", encoding="utf-8") as stream:
        stream.write("{}\n")

    loaded = store.load(session_id)

    assert loaded is not None
    assert [message["content"] for message in loaded.messages] == [
        "authoritative replay"
    ]
    assert any(issue.phase == "history_decode" for issue in loaded.restore_issues)
    assert loaded.history_completeness == "degraded"


def test_new_session_layout_separates_full_ledger_from_runtime_view(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path)
    ledger = HistoryLedger()
    raw = {"role": "tool", "tool_call_id": "call", "content": "raw-line\n" * 200}
    ledger.append_message(raw, source="tool_result")
    view = [
        {
            "role": "system",
            "content": "[Context checkpoint summary]\nTool output archived.",
        }
    ]
    replay = ReplayEnvelope.create(
        session_id=None,
        cache_epoch=1,
        history_version=1,
        model_profile="model",
        provider_family="openai-compatible",
        request_mode="chat-completions",
        instructions=[{"role": "system", "content": "stable"}],
        tools=[],
        items=view,
    )

    session_id = store.save(
        messages=view,
        model="model",
        history_events=list(ledger.events),
        replay_envelope=replay,
    )

    directory = tmp_path / session_id
    assert (directory / "manifest.json").exists()
    assert (directory / "events.jsonl").exists()
    assert (directory / "replay.json").exists()
    assert "raw-line" in (directory / "events.jsonl").read_text(encoding="utf-8")
    loaded = store.load(session_id)
    assert loaded is not None
    assert loaded.messages[0]["content"].startswith("[Context checkpoint summary]")
    assert loaded.history_completeness == "complete"
    assert loaded.replay_envelope is not None
    assert loaded.replay_envelope.validate()


def test_compaction_checkpoints_are_immutable_session_artifacts(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    checkpoint = CompactionCheckpoint.create(
        trigger="quality_wall",
        strategy=["summarize"],
        source_history_version=3,
        replacement_history=[
            {"role": "system", "content": "[Context checkpoint summary]\nstate"}
        ],
        tokens_before=60_000,
        tokens_after=40_000,
        preserved_rounds=3,
        cache_epoch=2,
        actual_prompt_tokens=61_000,
        cached_input_tokens=50_000,
    )
    session_id = store.save(
        messages=list(checkpoint.replacement_history),
        model="model",
        checkpoints=[checkpoint],
    )

    checkpoint_path = tmp_path / session_id / "checkpoints" / f"{checkpoint.id}.json"
    assert checkpoint_path.exists()
    loaded = store.load(session_id)
    assert loaded is not None
    assert loaded.checkpoints == [checkpoint]


def test_events_jsonl_only_appends_new_event_ids(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    ledger = HistoryLedger()
    ledger.append_message({"role": "user", "content": "one"}, source="user")
    session_id = store.save(
        messages=[{"role": "user", "content": "one"}],
        model="model",
        history_events=list(ledger.events),
    )
    events_path = tmp_path / session_id / "events.jsonl"
    first_lines = events_path.read_text(encoding="utf-8").splitlines()

    store.save(
        messages=[{"role": "user", "content": "one"}],
        model="model",
        session_id=session_id,
        history_events=list(ledger.events),
    )
    assert events_path.read_text(encoding="utf-8").splitlines() == first_lines

    ledger.append_message({"role": "assistant", "content": "two"}, source="assistant")
    store.save(
        messages=[
            {"role": "user", "content": "one"},
            {"role": "assistant", "content": "two"},
        ],
        model="model",
        session_id=session_id,
        history_events=list(ledger.events),
    )
    assert len(events_path.read_text(encoding="utf-8").splitlines()) == 4


def test_incremental_exit_appends_only_new_exit_events(tmp_path: Path) -> None:
    ledger = HistoryLedger()
    message = {"role": "user", "content": "one"}
    ledger.append_message(message, source="user")
    session_id = SessionStore(tmp_path).save(
        messages=[message],
        model="model",
        history_events=list(ledger.events),
    )
    events_path = tmp_path / session_id / "events.jsonl"
    before = events_path.read_text(encoding="utf-8").splitlines()

    SessionStore(tmp_path).save(
        messages=[message],
        model="model",
        session_id=session_id,
        is_exit=True,
        history_events=list(ledger.events),
        incremental=True,
        events_already_persisted=True,
    )

    after = events_path.read_text(encoding="utf-8").splitlines()
    assert after[: len(before)] == before
    assert len(after) == len(before) + 2
    loaded = SessionStore(tmp_path).load(session_id)
    assert loaded is not None
    assert loaded.messages[-1]["content"].startswith("[SESSION_EXIT]")


def test_canonical_session_avoids_and_cleans_stale_legacy_duplicate(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path)
    ledger = HistoryLedger()
    ledger.append_message({"role": "user", "content": "canonical"}, source="user")
    session_id = store.save(
        messages=[{"role": "user", "content": "canonical"}],
        model="model",
        history_events=list(ledger.events),
    )
    assert (tmp_path / session_id / "manifest.json").exists()
    assert (tmp_path / session_id / "replay.json").exists()
    duplicate = tmp_path / f"{session_id}.json"
    assert not duplicate.exists()

    duplicate.write_text("{}", encoding="utf-8")
    loaded = store.load(session_id)
    assert loaded is not None and loaded.messages[0]["content"] == "canonical"
    assert not duplicate.exists()


def test_tampered_canonical_replay_fails_without_legacy_fallback(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path)
    session_id = store.save(
        messages=[{"role": "user", "content": "safe fallback"}], model="model"
    )
    canonical = store.load(session_id)
    assert canonical is not None
    legacy_path = tmp_path / f"{session_id}.json"
    legacy_path.write_text(
        json.dumps(canonical.to_dict(), ensure_ascii=False), encoding="utf-8"
    )
    replay_path = tmp_path / session_id / "replay.json"
    replay_data = json.loads(replay_path.read_text(encoding="utf-8"))
    replay_data["items"][0]["content"] = "tampered"
    replay_path.write_text(json.dumps(replay_data), encoding="utf-8")

    with pytest.raises(SessionRestoreError) as raised:
        store.load(session_id)

    error = raised.value
    assert error.phase == "replay_validate"
    assert error.error_type == "ReplayValidationError"
    assert error.ref == "replay"
    assert error.__cause__ is None
    assert error.__context__ is None
    assert "tampered" not in str(error)
    assert legacy_path.exists()


def test_corrupt_canonical_manifest_is_not_missing_or_legacy_fallback(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path)
    session_id = store.save(
        messages=[{"role": "user", "content": "canonical"}], model="model"
    )
    canonical = store.load(session_id)
    assert canonical is not None
    legacy_path = tmp_path / f"{session_id}.json"
    legacy_path.write_text(json.dumps(canonical.to_dict()), encoding="utf-8")
    sentinel = "manifest-secret-must-not-leak"
    (tmp_path / session_id / "manifest.json").write_text(
        '{"broken":"' + sentinel,
        encoding="utf-8",
    )

    with pytest.raises(SessionRestoreError) as raised:
        store.load(session_id)

    error = raised.value
    assert error.phase == "manifest_decode"
    assert error.error_type == "JSONDecodeError"
    assert error.ref == "manifest"
    assert error.__context__ is None
    assert sentinel not in str(error)
    assert legacy_path.exists()
    with pytest.raises(SessionRestoreError) as latest_error:
        store.get_latest(fingerprint="local")
    assert latest_error.value.phase == "manifest_decode"


def test_missing_canonical_replay_is_corruption_not_missing_session(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path)
    session_id = store.save(
        messages=[{"role": "user", "content": "canonical"}], model="model"
    )
    (tmp_path / session_id / "replay.json").unlink()

    with pytest.raises(SessionRestoreError) as raised:
        store.load(session_id)

    assert raised.value.phase == "replay_read"
    assert raised.value.error_type == "FileNotFoundError"
    assert raised.value.ref == "replay"


def test_replay_from_another_session_is_rejected_as_canonical_mismatch(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path)
    first_id = store.save(
        messages=[{"role": "user", "content": "first"}],
        model="model",
    )
    second_id = store.save(
        messages=[{"role": "user", "content": "second"}],
        model="model",
    )
    second_replay = (tmp_path / second_id / "replay.json").read_text(encoding="utf-8")
    (tmp_path / first_id / "replay.json").write_text(
        second_replay,
        encoding="utf-8",
    )

    with pytest.raises(SessionRestoreError) as raised:
        store.load(first_id)

    assert raised.value.phase == "replay_validate"
    assert raised.value.error_type == "ValueError"
    assert raised.value.ref == "replay"


def test_replay_accepts_legitimate_multimodal_content(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    session_id = store.save(
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "inspect"},
                    {"type": "image_url", "image_url": {"url": "data:image/x"}},
                ],
            }
        ],
        model="model",
    )

    loaded = store.load(session_id)

    assert loaded is not None
    assert isinstance(loaded.messages[0]["content"], list)


def test_manifest_runtime_state_is_strictly_validated(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path)
    session_id = store.save(
        messages=[{"role": "user", "content": "saved"}], model="model"
    )
    manifest_path = tmp_path / session_id / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["runtime_state"]["approval_rules"] = "deny everything"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(SessionRestoreError) as runtime_error:
        store.load(session_id)
    assert runtime_error.value.error_type == "SessionRuntimeStateValidationError"


def test_corrupt_history_restores_degraded_with_safe_facts(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    session_id = store.save(
        messages=[{"role": "user", "content": "replay survives"}], model="model"
    )
    sentinel = "history-secret-must-not-leak"
    events_path = tmp_path / session_id / "events.jsonl"
    with events_path.open("a", encoding="utf-8") as stream:
        stream.write('{"broken":"' + sentinel + "\n")

    loaded = store.load(session_id)

    assert loaded is not None
    assert loaded.messages[0]["content"] == "replay survives"
    assert loaded.history_completeness == "degraded"
    decode_issue = next(
        issue for issue in loaded.restore_issues if issue.phase == "history_decode"
    )
    assert decode_issue.error_type == "JSONDecodeError"
    assert decode_issue.ref == "history_ledger"
    assert sentinel not in decode_issue.render()


def test_optional_record_corruption_restores_with_agent_visible_facts(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path)
    session_id, request_record, checkpoint = _save_session_with_optional_records(store)
    sentinel = "optional-record-content-must-not-leak"
    (
        tmp_path / session_id / "requests" / f"{request_record.request_id}.json"
    ).write_text(
        '{"broken":"' + sentinel,
        encoding="utf-8",
    )
    (tmp_path / session_id / "checkpoints" / f"{checkpoint.id}.json").write_text(
        '{"broken":"' + sentinel,
        encoding="utf-8",
    )

    loaded = store.load(session_id)

    assert loaded is not None
    assert loaded.messages[0]["content"] == "safe replay"
    assert loaded.request_envelopes == []
    assert loaded.checkpoints == []
    assert loaded.history_completeness == "legacy_compacted_or_unknown"
    facts = {issue.phase: issue for issue in loaded.restore_issues}
    assert facts["request_record_decode"].error_type == "JSONDecodeError"
    assert facts["request_record_decode"].ref == "request_record"
    assert facts["checkpoint_decode"].error_type == "JSONDecodeError"
    assert facts["checkpoint_decode"].ref == "checkpoint"
    assert sentinel not in "\n".join(issue.render() for issue in loaded.restore_issues)

    store.save(
        messages=loaded.messages,
        model=loaded.model,
        session_id=session_id,
        history_events=loaded.history_events,
        replay_envelope=loaded.replay_envelope,
        history_completeness=loaded.history_completeness,
        restore_issues=loaded.restore_issues,
    )
    reloaded = store.load(session_id)
    assert reloaded is not None
    persisted_phases = {issue.phase for issue in reloaded.restore_issues}
    assert {"request_record_decode", "checkpoint_decode"} <= persisted_phases


@pytest.mark.parametrize("unsafe_id", ["../escape", "nested/value", "x" * 129])
def test_save_rejects_unsafe_request_and_checkpoint_ids(
    tmp_path: Path, unsafe_id: str
) -> None:
    store = SessionStore(tmp_path)
    request = replace(_request_envelopes(1)[0], request_id=unsafe_id)
    checkpoint = replace(
        CompactionCheckpoint.create(
            trigger="quality_wall",
            strategy=["summarize"],
            source_history_version=1,
            replacement_history=[{"role": "user", "content": "safe"}],
            tokens_before=10,
            tokens_after=5,
            preserved_rounds=1,
        ),
        id=unsafe_id,
    )

    with pytest.raises(SessionRestoreError) as request_error:
        store.save(
            messages=[{"role": "user", "content": "safe"}],
            model="model",
            request_envelopes=[request],
        )
    assert request_error.value.error_type == "ArtifactIdentityValidationError"
    assert request_error.value.ref == "request_record"

    with pytest.raises(SessionRestoreError) as checkpoint_error:
        store.save(
            messages=[{"role": "user", "content": "safe"}],
            model="model",
            checkpoints=[checkpoint],
        )
    assert checkpoint_error.value.error_type == "ArtifactIdentityValidationError"
    assert checkpoint_error.value.ref == "checkpoint"


def test_session_store_save_with_exit_appends_exit_marker(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    session_id = store.save(
        messages=[{"role": "user", "content": "bye"}],
        model="gpt-4o",
        is_exit=True,
    )

    loaded = store.load(session_id)
    assert loaded is not None
    assert loaded.messages[-1]["role"] == "user"
    assert loaded.messages[-1]["content"].startswith("[SESSION_EXIT]")
    assert isinstance(loaded.messages[-1].get(MESSAGE_TOKEN_KEY), int)
    assert store.get_exit_time(loaded.messages) is not None


def test_session_store_places_synthetic_tool_result_before_exit_marker(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path)
    session_id = store.save(
        messages=[
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_pending",
                        "type": "function",
                        "function": {"name": "edit_file", "arguments": "{}"},
                    }
                ],
            }
        ],
        model="gpt-4o",
        is_exit=True,
    )

    loaded = store.load(session_id)

    assert loaded is not None
    assert [message["role"] for message in loaded.messages] == [
        "assistant",
        "tool",
        "user",
    ]
    assert loaded.messages[1]["tool_call_id"] == "call_pending"
    assert loaded.messages[2]["content"].startswith("[SESSION_EXIT]")
    assert any(
        issue.phase == "message_reconcile"
        and issue.error_type == "SynthesizedToolResult"
        and issue.ref == "message_history"
        for issue in loaded.restore_issues
    )


def test_session_store_append_system_message_updates_existing_session(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path)
    session_id = store.save(
        messages=[{"role": "user", "content": "hello"}], model="gpt-4o"
    )

    store.append_system_message(
        session_id,
        "gpt-4o",
        "[LLM_ERROR_DIAGNOSTIC] path=/tmp/demo.json error=BadRequestError: boom",
        active_mode="coder",
    )

    loaded = store.load(session_id)
    assert loaded is not None
    assert loaded.messages[-1]["role"] == "user"
    assert loaded.messages[-1]["content"].startswith("<session_diagnostic")
    assert "[LLM_ERROR_DIAGNOSTIC]" in loaded.messages[-1]["content"]
    assert isinstance(loaded.messages[-1].get(MESSAGE_TOKEN_KEY), int)


def test_save_exit_does_not_reuse_store_side_minted_sequence(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path)
    session_id = store.save(
        messages=[{"role": "user", "content": "hello"}], model="gpt-4o"
    )
    loaded = store.load(session_id)
    assert loaded is not None
    live_events = list(loaded.history_events)
    stale_floor = loaded.history_next_seq_floor

    store.append_system_message(
        session_id,
        "gpt-4o",
        "[LLM_ERROR_DIAGNOSTIC] path=/tmp/demo.json error=BadRequestError: boom",
    )
    after_diagnostic = store.load(session_id)
    assert after_diagnostic is not None
    diagnostic_seq = max(
        event.seq for event in after_diagnostic.history_events
    )
    assert diagnostic_seq > stale_floor

    store.save(
        messages=[
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
        ],
        model="gpt-4o",
        session_id=session_id,
        is_exit=True,
        history_events=live_events,
        history_next_seq_floor=stale_floor,
        events_already_persisted=True,
    )

    reloaded = store.load(session_id)
    assert reloaded is not None
    seqs = [event.seq for event in reloaded.history_events]
    assert seqs == sorted(seqs)
    assert len(seqs) == len(set(seqs))
    assert not any(
        issue.phase == "history_decode" for issue in reloaded.restore_issues
    )
    exit_event = next(
        event
        for event in reloaded.history_events
        if event.kind == "message_committed"
        and event.payload.get("source") == "session_exit"
    )
    assert exit_event.seq > diagnostic_seq


def test_load_does_not_repair_arbitrary_duplicate_sequences(tmp_path: Path) -> None:
    session_id = "session_arbitrary_duplicate_sequences"
    ledger = HistoryLedger(session_id=session_id)
    ledger.append("normal_runtime_event", {"position": "first"})
    duplicate = ledger.append("normal_runtime_event", {"position": "duplicate"})
    ledger.append("normal_runtime_event", {"position": "last"})
    store = SessionStore(tmp_path)
    store.save(
        messages=[{"role": "user", "content": "authoritative"}],
        model="model",
        session_id=session_id,
        history_events=list(ledger.events),
    )
    events_path = tmp_path / session_id / "events.jsonl"
    persisted = [
        json.loads(line)
        for line in events_path.read_text(encoding="utf-8").splitlines()
    ]
    persisted[1]["seq"] = persisted[0]["seq"]
    events_path.write_text(
        "".join(json.dumps(payload) + "\n" for payload in persisted),
        encoding="utf-8",
    )

    loaded = store.load(session_id)

    assert loaded is not None
    assert any(issue.phase == "history_decode" for issue in loaded.restore_issues)
    assert duplicate.event_id not in {
        event.event_id for event in loaded.history_events
    }
    unchanged = [
        json.loads(line)
        for line in events_path.read_text(encoding="utf-8").splitlines()
    ]
    assert [payload["seq"] for payload in unchanged] == [1, 1, 3]


def test_session_store_load_backfills_missing_message_token_counts(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path)
    session_id = "legacy_missing_tokens"
    path = tmp_path / f"{session_id}.json"
    legacy = Session(
        id=session_id,
        model="gpt-4o",
        saved_at="2026-01-01T00:00:00",
        messages=[{"role": "user", "content": "hello"}],
    )
    path.write_text(json.dumps(legacy.to_dict(), ensure_ascii=False), encoding="utf-8")

    loaded = store.load(session_id)
    assert loaded is not None
    assert isinstance(loaded.messages[0].get(MESSAGE_TOKEN_KEY), int)
    assert not path.exists()
    assert (tmp_path / session_id / "replay.json").exists()


def test_legacy_session_identity_mismatch_is_terminal_and_inventory_visible(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path)
    requested_id = "session_legacy_requested"
    legacy = Session(
        id="session_legacy_other",
        model="model",
        saved_at="2026-01-01T00:00:00",
        messages=[{"role": "user", "content": "saved"}],
    )
    (tmp_path / f"{requested_id}.json").write_text(
        json.dumps(legacy.to_dict()), encoding="utf-8"
    )

    with pytest.raises(SessionRestoreError) as raised:
        store.load(requested_id)
    assert raised.value.error_type == "SessionIdentityMismatchError"
    inventory = store.list_result(fingerprint="local")
    assert inventory.sessions == ()
    assert inventory.issues[0].error_type == "SessionIdentityMismatchError"
    with pytest.raises(SessionRestoreError) as latest_error:
        store.get_latest(fingerprint="local")
    assert latest_error.value.error_type == "SessionIdentityMismatchError"


def test_session_store_list_filters_by_fingerprint(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    local_id = store.save(
        messages=[{"role": "user", "content": "first"}], model="m1", fingerprint="local"
    )
    remote_id = store.save(
        messages=[{"role": "user", "content": "second"}],
        model="m2",
        fingerprint="remote:abc",
    )
    (tmp_path / "broken.json").write_text("{not-json}", encoding="utf-8")

    local_sessions = store.list(limit=10, fingerprint="local")
    remote_sessions = store.list(limit=10, fingerprint="remote:abc")
    all_sessions = store.list(limit=10, fingerprint=None)

    assert [item.id for item in local_sessions] == [local_id]
    assert [item.id for item in remote_sessions] == [remote_id]
    assert {item.id for item in all_sessions} == {local_id, remote_id}
    with pytest.raises(SessionRestoreError):
        store.get_latest(fingerprint="local")
    # A corrupt legacy payload has no independently validated fingerprint hint,
    # so it must block every filtered latest-session selection.
    with pytest.raises(SessionRestoreError):
        store.get_latest(fingerprint="remote:abc")


def test_session_store_get_latest_prefers_recently_updated_session(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path)
    first_id = store.save(
        messages=[{"role": "user", "content": "first"}], model="m1", fingerprint="local"
    )
    second_id = store.save(
        messages=[{"role": "user", "content": "second"}],
        model="m2",
        fingerprint="local",
    )

    # Update the older session after the newer one was created.
    store.save(
        messages=[{"role": "user", "content": "first-updated"}],
        model="m1",
        session_id=first_id,
        fingerprint="local",
    )

    latest = store.get_latest(fingerprint="local")
    assert latest is not None
    assert latest.id == first_id
    assert latest.id != second_id


def test_session_store_concurrent_save_keeps_sessions_readable(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    session_id = store.save(
        messages=[{"role": "user", "content": "seed"}], model="m1", fingerprint="local"
    )

    def update_existing(index: int) -> None:
        store.save(
            messages=[{"role": "user", "content": f"existing-{index}"}],
            model="m1",
            session_id=session_id,
            fingerprint="local",
        )

    def create_new(index: int) -> None:
        store.save(
            messages=[{"role": "user", "content": f"new-{index}"}],
            model="m2",
            fingerprint="remote:abc",
        )

    threads = [
        threading.Thread(target=update_existing, args=(i,)) for i in range(4)
    ] + [threading.Thread(target=create_new, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=2)

    loaded = store.load(session_id)
    assert loaded is not None
    assert loaded.messages[0]["content"].startswith("existing-")

    local_latest = store.get_latest(fingerprint="local")
    remote_latest = store.get_latest(fingerprint="remote:abc")
    assert local_latest is not None
    assert local_latest.id == session_id
    assert remote_latest is not None
    assert remote_latest.fingerprint == "remote:abc"

    listed = store.list(limit=20, fingerprint=None)
    assert len(listed) >= 5
