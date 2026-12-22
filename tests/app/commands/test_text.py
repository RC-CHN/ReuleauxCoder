"""Unknown and malformed slash input stays inside the command application."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from reuleauxcoder.app.commands.capabilities import UICapability, UIProfile
from reuleauxcoder.app.commands.registry import ActionRegistry
from reuleauxcoder.app.commands.service import CommandService
from reuleauxcoder.app.commands.specs import ActionSpec, TriggerKind, TriggerSpec
from reuleauxcoder.app.commands.text import _invalid_command_usage, _suggest_command


_CLI_PROFILE = UIProfile(
    ui_id="cli",
    display_name="CLI",
    capabilities=frozenset({UICapability.TEXT_INPUT}),
)


def _make_registry(base_names: set[str]) -> ActionRegistry:
    registry = ActionRegistry()
    for name in sorted(base_names):
        registry.register(
            ActionSpec(
                action_id=f"{name}.test",
                feature_id=name,
                description=f"Test {name}",
                ui_targets=frozenset({"cli"}),
                triggers=(
                    TriggerSpec(
                        kind=TriggerKind.SLASH,
                        value=f"/{name}",
                        ui_targets=frozenset({"cli"}),
                        required_capabilities=frozenset({UICapability.TEXT_INPUT}),
                    ),
                ),
                parser=lambda u, c: object(),
                handler=lambda c, ctx: None,
            )
        )
    return registry


@pytest.mark.parametrize(
    ("raw", "commands", "expected_substr", "forbidden_substr"),
    [
        ("/thinking", {"thinking", "help"}, None, None),
        ("/thinking effort xml", {"thinking"}, None, None),
        ("hello world", {"thinking"}, None, None),
        ("/", {"thinking"}, None, None),
        ("/thiking", {"thinking", "help", "mode"}, "thinking", None),
        ("/thnkng", {"thinking", "help", "mode"}, "thinking", None),
        ("/hlp", {"help", "mode"}, "help", None),
        ("/modl", {"mode", "model"}, "mode", None),
        ("/thwabang", {"thinking"}, "Unknown command", "Did you mean"),
        ("/xyzzy", {"help", "mode"}, "Unknown command", "Did you mean"),
    ],
)
def test_suggest_command(
    raw: str,
    commands: set[str],
    expected_substr: str | None,
    forbidden_substr: str | None,
) -> None:
    suggestion = _suggest_command(raw, _make_registry(commands), _CLI_PROFILE)
    if expected_substr is None:
        assert suggestion is None
    else:
        assert suggestion is not None
        assert expected_substr in suggestion
        if forbidden_substr is not None:
            assert forbidden_substr not in suggestion


def test_invalid_known_command_reports_registered_usage() -> None:
    registry = _make_registry({"thinking"})

    assert (
        _invalid_command_usage("/thinking effort xml", registry, _CLI_PROFILE)
        == "Invalid '/thinking' command. Usage: /thinking"
    )


def test_invalid_known_slash_command_never_falls_through_to_chat() -> None:
    warnings = []
    registry = ActionRegistry(
        [
            ActionSpec(
                action_id="thinking.test",
                feature_id="thinking",
                description="Test thinking",
                ui_targets=frozenset({"cli"}),
                triggers=(
                    TriggerSpec(
                        kind=TriggerKind.SLASH, value="/thinking effort <level>"
                    ),
                ),
                parser=lambda user_input, parse_ctx: None,
            )
        ]
    )
    ui_bus = SimpleNamespace(warning=lambda message, **kwargs: warnings.append(message))

    result = CommandService(
        agent=SimpleNamespace(current_session_id="s1"),
        config=SimpleNamespace(),
        ui_bus=ui_bus,
        ui_profile=_CLI_PROFILE,
        registry=registry,
    ).submit("/thinking effort invalid")

    assert result.control == "continue"
    assert warnings == ["Invalid '/thinking' command. Usage: /thinking effort <level>"]
