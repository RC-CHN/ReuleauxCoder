import pytest

from reuleauxcoder.domain.config.models import (
    ApprovalConfig,
    ApprovalRuleConfig,
    Config,
    ContextConfig,
    ContextStrategyOverrides,
    ModeConfig,
    ModelProfileConfig,
    UIConfig,
    resolve_context_strategies,
)


def test_approval_rule_serialization_preserves_snapshot_and_compact_formats() -> None:
    rule = ApprovalRuleConfig(tool_name="shell", pattern="", action="warn")
    snapshot = {
        "tool_name": "shell",
        "tool_source": None,
        "mcp_server": None,
        "effect_class": None,
        "profile": None,
        "pattern": "",
        "scope_key": None,
        "action": "warn",
    }
    compact = {"tool_name": "shell", "pattern": "", "action": "warn"}

    assert rule.to_dict() == snapshot
    assert rule.to_dict(omit_none=True) == compact
    assert ApprovalRuleConfig.from_dict(snapshot) == rule
    assert ApprovalRuleConfig.from_dict(compact) == rule


@pytest.mark.parametrize(
    ("data", "default_action", "expected_action"),
    [
        ({}, None, "require_approval"),
        ({}, "warn", "warn"),
        ({"action": "deny"}, "allow", "deny"),
        ({"action": None}, "warn", None),
    ],
)
def test_approval_rule_parsing_preserves_missing_and_explicit_actions(
    data, default_action, expected_action
) -> None:
    rule = ApprovalRuleConfig.from_dict(
        {**data, "scope_key": "workspace-session", "unknown_field": "ignored"},
        default_action=default_action,
    )

    assert rule.action == expected_action
    assert rule.scope_key == "workspace-session"


@pytest.mark.parametrize("settings", [
    {"threshold_ratio": 1}, {"retain_ratio": .9},
    {"summary_max_tokens": 0}, {"compaction_retries": -1},
    {"max_overflow_retries": -1},
])
def test_invalid_compaction_budgets_are_rejected(settings):
    assert any("context" in error for error in Config(
        api_key="test", context=ContextConfig(**settings),
    ).validate())


def test_model_context_strategy_overrides_roundtrip_and_inherit() -> None:
    profile = ModelProfileConfig.from_dict(
        "careful",
        {
            "context": {
                "auto_compact": False,
            }
        },
    )
    defaults = ContextConfig(
        auto_compact=True,
    )

    assert profile.context == ContextStrategyOverrides(
        auto_compact=False,
    )
    assert profile.to_dict()["context"] == {
        "auto_compact": False,
    }
    assert resolve_context_strategies(defaults, profile.context) == {
        "auto_compact": False,
    }


def test_model_profile_config_roundtrips_responses_mode() -> None:
    profile = ModelProfileConfig.from_dict(
        "responses",
        {
            "model": "gpt-5.6-luna",
            "api_key": "key",
            "request_mode": "responses",
            "responses": {
                "state": "local",
                "cache": {"mode": "implicit"},
            },
        },
    )

    assert profile.request_mode == "responses"
    assert profile.responses.state == "local"
    assert profile.responses.cache.mode == "implicit"
    assert profile.to_dict()["responses"] == {
        "state": "local",
        "cache": {"mode": "implicit"},
    }


def test_config_rejects_incompatible_request_mode() -> None:
    config = Config(
        api_key="key",
        provider="anthropic",
        request_mode="responses",
    )

    assert "anthropic provider requires request_mode messages" in config.validate()


def test_model_profile_config_reasoning_effort_values_roundtrip() -> None:
    profile = ModelProfileConfig(
        name="test",
        model="m",
        api_key="k",
        reasoning_effort="high",
        reasoning_effort_values={"low": 1, "medium": 5, "high": 10},
        reasoning_effort_param="think",
    )
    restored = ModelProfileConfig.from_dict("test", profile.to_dict())
    assert restored.reasoning_effort_values == {"low": 1, "medium": 5, "high": 10}
    assert restored.reasoning_effort_param == "think"


def test_mode_config_from_dict_normalizes_invalid_fields() -> None:
    mode = ModeConfig.from_dict(
        "coder",
        {
            "description": None,
            "tools": ["shell", 123],
            "prompt_append": None,
            "allowed_subagent_modes": "explore",
        },
    )
    assert mode.name == "coder"
    assert mode.description == ""
    assert mode.tools == ["shell", "123"]
    assert mode.prompt_append == ""
    assert mode.allowed_subagent_modes == []


def test_config_validate_collects_multiple_errors() -> None:
    config = Config(
        api_key="",
        provider="unsupported",
        max_tokens=0,
        temperature=3.0,
        tool_output_max_chars=0,
        tool_output_max_lines=0,
        ui=UIConfig(
            verbosity="verbose",  # type: ignore[arg-type]
            max_preview_chars=0,
            max_preview_lines=0,
        ),
        active_model_profile="missing",
        active_main_model_profile="missing-main",
        active_sub_model_profile="missing-sub",
        active_mode="missing-mode",
        model_profiles={
            "bad": ModelProfileConfig(
                name="bad",
                model="gpt",
                api_key="",
                provider="unsupported",
                max_tokens=0,
                temperature=5.0,
                max_context_tokens=0,
            )
        },
        modes={"coder": ModeConfig(name="coder")},
        approval=ApprovalConfig(
            default_mode="invalid",  # type: ignore[arg-type]
            rules=[ApprovalRuleConfig(action="invalid")],  # type: ignore[arg-type]
        ),
    )

    errors = config.validate()

    assert "api_key is required" in errors
    assert "max_tokens must be positive" in errors
    assert "temperature must be between 0 and 2" in errors
    assert "provider must be openai-compatible or anthropic" in errors
    assert (
        "model_profiles[bad].provider must be openai-compatible or anthropic"
        in errors
    )
    assert "tool_output_max_chars must be positive" in errors
    assert "tool_output_max_lines must be positive" in errors
    assert "ui.max_preview_chars must be positive" in errors
    assert "ui.max_preview_lines must be positive" in errors
    assert "ui.verbosity must be compact, standard, or debug" in errors
    assert "active_model_profile must exist in model_profiles" in errors
    assert "active_main_model_profile must exist in model_profiles" in errors
    assert "active_sub_model_profile must exist in model_profiles" in errors
    assert "active_mode must exist in modes" in errors
    assert "model_profiles[bad].api_key is required" in errors
    assert "model_profiles[bad].max_tokens must be positive" in errors
    assert "model_profiles[bad].max_context_tokens must be positive" in errors
    assert "model_profiles[bad].temperature must be between 0 and 2" in errors
    assert (
        "approval.default_mode must be one of allow, warn, require_approval, deny"
        in errors
    )
    assert (
        "approval.rules[0].action must be one of allow, warn, require_approval, deny"
        in errors
    )


def test_auto_review_config_rejects_missing_or_unknown_profile() -> None:
    missing = Config(
        api_key="key",
        approval=ApprovalConfig(reviewer="auto_review"),
    )
    unknown = Config(
        api_key="key",
        approval=ApprovalConfig(
            reviewer="auto_review", auto_review_model_profile="guardian"
        ),
    )

    assert (
        "approval.auto_review_model_profile is required for auto_review"
        in missing.validate()
    )
    assert (
        "approval.auto_review_model_profile must exist in model_profiles"
        in unknown.validate()
    )


@pytest.mark.parametrize(
    "proxy",
    [
        None,
        False,
        "",
        "automatic",
        "ftp://host",
        "http://host:99999",
        "http://user:private@host/path",
        "http://host/?password=secret",
    ],
)
def test_web_proxy_validation_rejects_invalid_settings_without_echoing_secrets(proxy):
    errors = Config(api_key="key", web_proxy=proxy).validate()
    assert any("web.proxy" in error for error in errors)
    assert "private" not in " ".join(errors)
    assert "secret" not in " ".join(errors)


@pytest.mark.parametrize(
    "proxy",
    [
        "env",
        "direct",
        "http://localhost:7890",
        "https://user:secret@[::1]:443",
        "socks5://127.0.0.1:1080",
        "socks5h://host:1080",
    ],
)
def test_web_proxy_configuration_accepts_supported_modes(proxy):
    assert not any(
        "web.proxy" in error
        for error in Config(api_key="key", web_proxy=proxy).validate()
    )
