"""Tests for remote execution protocol contract and validation rules."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reuleauxcoder.extensions.remote_exec.protocol import (
    ChatControlRequest,
    ChatControlResponse,
    DisconnectNotice,
    DisconnectRequest,
    ExecToolRequest,
    InteractionReplyRequest,
    RegisterRequest,
    RegisterResponse,
    RelayEnvelope,
    TerminalCapabilities,
    TokenRefreshRequest,
    ToolStreamChunk,
    WorkspaceRequest,
    WorkspaceResult,
)


_CONTRACT_FIXTURES = (
    Path(__file__).resolve().parents[3]
    / "protocol"
    / "fixtures"
    / "remote_contract.json"
)

_FIXTURE_MODELS = {
    model.__name__: model
    for model in (
        RegisterRequest,
        TokenRefreshRequest,
        DisconnectRequest,
        InteractionReplyRequest,
        RelayEnvelope,
        WorkspaceRequest,
        WorkspaceResult,
        ToolStreamChunk,
        ExecToolRequest,
    )
}


@pytest.mark.parametrize(
    "case", json.loads(_CONTRACT_FIXTURES.read_text(encoding="utf-8"))
)
def test_shared_contract_fixture_roundtrips_through_python(case: dict) -> None:
    model = _FIXTURE_MODELS[case["model"]]

    restored = model.from_dict(case["payload"])

    assert restored.to_dict() == case["payload"]


def test_terminal_capabilities_are_safely_normalized() -> None:
    terminal = TerminalCapabilities.from_dict(
        {"width": 9999, "color_level": "invented"}
    )

    assert terminal.width == 500
    assert terminal.color_level == "none"


def test_host_capabilities_are_optional_and_roundtrip() -> None:
    response = RegisterResponse(
        peer_id="p1",
        peer_token="pt_xyz",
        host_capabilities=["chat.control.steering.v1"],
    )

    assert RegisterResponse.from_dict(response.to_dict()) == response
    legacy = response.to_dict()
    legacy.pop("host_capabilities")
    assert RegisterResponse.from_dict(legacy).host_capabilities == []


def test_chat_control_models_roundtrip_and_reject_empty_identity() -> None:
    request = ChatControlRequest(
        peer_token="pt_xyz",
        chat_id="chat-1",
        control_id="control-1",
        action="admit_steering",
        content="change direction",
    )
    response = ChatControlResponse(
        ok=True,
        control_id="control-1",
        outcome="admitted",
        steering_id="steer-1",
    )

    assert ChatControlRequest.from_dict(request.to_dict()) == request
    assert ChatControlResponse.from_dict(response.to_dict()) == response
    with pytest.raises(ValueError, match="control_id"):
        ChatControlRequest.from_dict(
            {
                "peer_token": "pt_xyz",
                "chat_id": "chat-1",
                "control_id": "",
                "action": "interrupt_intent",
            }
        )


def test_disconnect_notice_defaults_reason() -> None:
    assert DisconnectNotice.from_dict({}).reason == "peer_initiated"
