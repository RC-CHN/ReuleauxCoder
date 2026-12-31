"""Round-trip coverage for session runtime state model restore."""

from types import SimpleNamespace

import pytest

from reuleauxcoder.app.runtime.session_state import (
    apply_session_runtime_state,
    build_session_runtime_state,
    restore_config_runtime_defaults,
)
from reuleauxcoder.domain.config.models import (
    ApprovalConfig,
    ApprovalRuleConfig,
    ContextConfig,
    ContextStrategyOverrides,
    ResponsesCacheConfig,
    ResponsesConfig,
)


class _FakeLLM:
    def __init__(self, model: str = "base-model") -> None:
        self.model = model
        self.debug_trace = False
        self.reconfigured_with = None

    def reconfigure(self, **kwargs) -> None:
        self.reconfigured_with = kwargs
        self.model = kwargs.get("model", self.model)


class _FakeContext:
    def __init__(self) -> None:
        self.max_tokens = 0
        self.strategy_settings = None

    def reconfigure(self, limit: int, **settings) -> None:
        self.max_tokens = limit
        self.strategy_settings = settings


def _profile(name: str) -> SimpleNamespace:
    return SimpleNamespace(
        model=f"model-{name}",
        api_key="sk-test",
        base_url=None,
        temperature=0.5,
        max_tokens=1024,
        preserve_reasoning_content=True,
        backfill_reasoning_content_for_tool_calls=False,
        reasoning_effort=None,
        reasoning_effort_values=None,
        reasoning_effort_param="reasoning_effort",
        thinking_enabled=None,
        reasoning_replay_mode=None,
        reasoning_replay_placeholder=None,
        max_context_tokens=100_000,
        context=ContextStrategyOverrides(auto_compact=False),
    )


def _config() -> SimpleNamespace:
    return SimpleNamespace(
        model="base-model",
        skills=SimpleNamespace(disabled=[]),
        model_profiles={"sonnet": _profile("sonnet")},
        active_main_model_profile=None,
        active_model_profile=None,
        active_sub_model_profile=None,
        active_mode=None,
        llm_debug_trace=False,
        approval=SimpleNamespace(default_mode="warn", rules=[]),
        context=ContextConfig(auto_compact=True),
        max_context_tokens=128_000,
    )


def _agent(model: str = "base-model") -> SimpleNamespace:
    plan_state = SimpleNamespace(to_dict=lambda: {})
    progress_state = SimpleNamespace(to_dict=lambda: {})
    hook_registry = SimpleNamespace(hooks_at=lambda point: ())
    return SimpleNamespace(
        llm=_FakeLLM(model),
        state=SimpleNamespace(
            messages=[], total_prompt_tokens=0, total_completion_tokens=0
        ),
        active_main_model_profile=None,
        active_sub_model_profile=None,
        active_mode=None,
        available_modes={},
        session_approval_rules=[],
        hook_registry=hook_registry,
        context=_FakeContext(),
        plan_controller=SimpleNamespace(
            state=plan_state,
            progress=progress_state,
            restore=lambda plan, progress: None,
        ),
        session_fingerprint=None,
    )


@pytest.mark.parametrize("debug_trace", [False, True])
def test_runtime_state_round_trip_restores_switched_profile(debug_trace) -> None:
    config = _config()
    profile = config.model_profiles["sonnet"]
    profile.request_mode = "responses"
    profile.responses = ResponsesConfig(cache=ResponsesCacheConfig(mode="explicit"))
    config.llm_debug_trace = not debug_trace

    source = _agent(model="model-sonnet")
    source.llm.debug_trace = debug_trace
    source.active_main_model_profile = "sonnet"
    state = build_session_runtime_state(config, source)
    assert state.active_main_model_profile == "sonnet"

    restored = _agent()
    session = SimpleNamespace(
        runtime_state=state,
        messages=[],
        total_prompt_tokens=0,
        total_completion_tokens=0,
        active_mode=None,
        checkpoints=(),
    )
    apply_session_runtime_state(session, config, restored)

    assert restored.llm.model == "model-sonnet"
    assert restored.llm.reconfigured_with is not None
    assert restored.llm.reconfigured_with["api_key"] == "sk-test"
    assert restored.llm.reconfigured_with["debug_trace"] is debug_trace
    assert restored.llm.reconfigured_with["request_mode"] == "responses"
    assert restored.llm.reconfigured_with["responses_cache_mode"] == "explicit"
    assert restored.active_main_model_profile == "sonnet"
    assert restored.context.max_tokens == 100_000
    assert restored.context.strategy_settings == {
        "auto_compact": False,
    }


@pytest.mark.parametrize("debug_trace", [False, True])
def test_fresh_session_uses_config_profile_and_debug_defaults(debug_trace) -> None:
    config = _config()
    config.active_main_model_profile = "sonnet"
    config.llm_debug_trace = debug_trace
    agent = _agent()
    agent.llm.debug_trace = not debug_trace

    restore_config_runtime_defaults(config, agent)

    assert agent.active_main_model_profile == "sonnet"
    assert agent.llm.model == "model-sonnet"
    assert agent.llm.reconfigured_with["debug_trace"] is debug_trace
    assert agent.context.max_tokens == 100_000
    assert agent.context.strategy_settings == {
        "auto_compact": False,
    }


def test_runtime_state_round_trip_restores_skills_disabled() -> None:
    config = _config()

    class _FakeSkillsService:
        def __init__(self) -> None:
            self.disabled_names = ()
            self.restored_with = None

        def restore_disabled_names(self, names) -> bool:
            self.restored_with = list(names)
            self.disabled_names = tuple(sorted(names))
            return True

        def build_catalog(self) -> str:
            return "catalog-without-disabled"

    source = _agent()
    service = _FakeSkillsService()
    service.disabled_names = ("deep-review",)
    source.skills_service = service

    state = build_session_runtime_state(config, source)
    assert state.skills_disabled == ["deep-review"]

    config.skills.disabled = ["other-skill"]
    restored = _agent()
    restored_service = _FakeSkillsService()
    restored.skills_service = restored_service
    restored.skills_catalog = "stale-catalog"
    session = SimpleNamespace(
        runtime_state=state,
        messages=[],
        total_prompt_tokens=0,
        total_completion_tokens=0,
        active_mode=None,
        checkpoints=(),
    )
    apply_session_runtime_state(session, config, restored)

    assert config.skills.disabled == ["deep-review"]
    assert restored_service.restored_with == ["deep-review"]
    assert restored_service.disabled_names == ("deep-review",)
    assert restored.skills_catalog == "catalog-without-disabled"


def test_runtime_state_round_trip_preserves_approval_pattern() -> None:
    config = _config()
    config.approval = ApprovalConfig(default_mode="require_approval")
    source = _agent()
    source.session_approval_rules = [
        ApprovalRuleConfig(
            tool_name="edit_file",
            pattern="src/app.py",
            scope_key="session-workspace",
            action="allow",
        )
    ]

    state = build_session_runtime_state(config, source)
    restored = _agent()
    session = SimpleNamespace(
        runtime_state=state,
        messages=[],
        total_prompt_tokens=0,
        total_completion_tokens=0,
        active_mode=None,
        checkpoints=(),
    )

    apply_session_runtime_state(session, config, restored)

    assert len(restored.session_approval_rules) == 1
    assert restored.session_approval_rules[0].tool_name == "edit_file"
    assert restored.session_approval_rules[0].pattern == "src/app.py"
    assert restored.session_approval_rules[0].scope_key == "session-workspace"


def _session_with_runtime(**runtime_fields) -> SimpleNamespace:
    defaults = dict(
        model=None,
        active_mode=None,
        llm_debug_trace=None,
        active_main_model_profile=None,
        active_sub_model_profile=None,
        skills_disabled=[],
        approval_rules=[],
        plan_state={},
        progress_state={},
        goal=None,
    )
    defaults.update(runtime_fields)
    return SimpleNamespace(
        runtime_state=SimpleNamespace(**defaults),
        messages=[],
        total_prompt_tokens=0,
        total_completion_tokens=0,
        active_mode=None,
        checkpoints=(),
    )


def test_restore_keeps_config_profiles_when_session_model_or_profile_is_stale() -> None:
    config = _config()
    config.model_profiles["flash"] = _profile("flash")
    config.active_main_model_profile = "sonnet"
    config.active_sub_model_profile = "flash"

    # Legacy/empty session with unmatched default model (e.g. gpt-4o) and null profiles.
    agent = _agent()
    apply_session_runtime_state(
        _session_with_runtime(model="gpt-4o", active_main_model_profile=None, active_sub_model_profile=None),
        config,
        agent,
    )
    assert agent.active_main_model_profile == "sonnet"
    assert agent.llm.model == "model-sonnet"
    assert agent.active_sub_model_profile == "flash"

    # Deleted main and sub profiles fall back to current config defaults.
    agent = _agent()
    apply_session_runtime_state(
        _session_with_runtime(
            model="removed-model",
            active_main_model_profile="removed-main",
            active_sub_model_profile="removed-sub",
        ),
        config,
        agent,
    )
    assert agent.active_main_model_profile == "sonnet"
    assert agent.llm.model == "model-sonnet"
    assert agent.active_sub_model_profile == "flash"


def test_restore_matches_unique_profile_by_model_and_skips_ambiguous_or_profileless() -> None:
    config = _config()
    config.model_profiles["flash"] = _profile("flash")
    config.active_main_model_profile = "sonnet"
    config.active_sub_model_profile = "sonnet"

    # Unique match by model ID applies the matching profile cleanly.
    agent = _agent()
    apply_session_runtime_state(
        _session_with_runtime(model="model-flash", active_main_model_profile=None, active_sub_model_profile="flash"),
        config,
        agent,
    )
    assert agent.active_main_model_profile == "flash"
    assert agent.llm.model == "model-flash"
    assert agent.active_sub_model_profile == "flash"

    # Ambiguous model ID shared by two profiles keeps config default.
    config.model_profiles["flash-mirror"] = _profile("flash")
    agent = _agent()
    apply_session_runtime_state(
        _session_with_runtime(model="model-flash", active_main_model_profile=None),
        config,
        agent,
    )
    assert agent.active_main_model_profile == "sonnet"
    assert agent.llm.model == "model-sonnet"

    # Profileless legacy config still restores bare runtime.model.
    legacy_config = _config()
    legacy_config.model_profiles = {}
    agent = _agent()
    apply_session_runtime_state(
        _session_with_runtime(model="custom-legacy-model", active_main_model_profile=None),
        legacy_config,
        agent,
    )
    assert agent.llm.model == "custom-legacy-model"
    assert agent.active_main_model_profile is None
