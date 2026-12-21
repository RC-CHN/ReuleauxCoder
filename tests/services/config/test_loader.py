from pathlib import Path
import pytest

from reuleauxcoder.domain.config.management import ConfigOperationError

from reuleauxcoder.services.config.loader import ConfigLoader


def test_load_yaml_returns_empty_dict_for_missing_file(tmp_path: Path) -> None:
    loader = ConfigLoader()
    assert loader._load_yaml(tmp_path / "missing.yaml") == {}


def test_load_yaml_reports_invalid_yaml_without_treating_it_as_missing(tmp_path: Path) -> None:
    path = tmp_path / "broken.yaml"
    path.write_text("foo: [unterminated", encoding="utf-8")

    loader = ConfigLoader()
    with pytest.raises(ConfigOperationError, match="invalid|Invalid"):
        loader._load_yaml(path)


def test_merge_dicts_recursively_merges_nested_dicts() -> None:
    loader = ConfigLoader()
    merged = loader._merge_dicts(
        {"app": {"model": "a", "temperature": 0.0}},
        {"app": {"temperature": 0.5}},
    )
    assert merged == {"app": {"model": "a", "temperature": 0.5}}


def test_merge_dicts_merges_profile_maps_by_name() -> None:
    loader = ConfigLoader()
    merged = loader._merge_dicts(
        {
            "models": {
                "active": "main",
                "profiles": {
                    "main": {"model": "gpt-4o", "api_key": "k1"},
                    "sub": {"model": "gpt-4o-mini", "api_key": "k2"},
                },
            }
        },
        {
            "models": {
                "active": "sub",
                "profiles": {
                    "main": {"temperature": 0.2},
                    "extra": {"model": "x", "api_key": "k3"},
                },
            }
        },
    )

    assert merged["models"]["active"] == "sub"
    assert merged["models"]["profiles"]["main"] == {
        "model": "gpt-4o",
        "api_key": "k1",
        "temperature": 0.2,
    }
    assert "sub" in merged["models"]["profiles"]
    assert "extra" in merged["models"]["profiles"]


def test_merge_dicts_applies_partial_mcp_server_override() -> None:
    loader = ConfigLoader()

    merged = loader._merge_dicts(
        {
            "mcp": {
                "servers": {
                    "docs": {
                        "command": "uvx",
                        "args": ["docs-server"],
                        "env": {"TOKEN": "secret"},
                        "enabled": True,
                    }
                }
            }
        },
        {"mcp": {"servers": {"docs": {"enabled": False}}}},
    )

    assert merged["mcp"]["servers"]["docs"] == {
        "command": "uvx",
        "args": ["docs-server"],
        "env": {"TOKEN": "secret"},
        "enabled": False,
    }


def test_input_modalities_are_profile_scoped_arrays() -> None:
    config = ConfigLoader()._parse_config(
        {
            "models": {
                "profiles": {
                    "vision": {
                        "model": "vision",
                        "api_key": "test",
                        "support_modal": ["text", "image"],
                    },
                    "text": {"model": "text", "api_key": "test"},
                }
            }
        }
    )
    assert list(config.support_modal) == ["text", "image"]
    assert config.model_profiles["vision"].to_dict()["support_modal"] == [
        "text",
        "image",
    ]
    assert config.model_profiles["text"].to_dict()["support_modal"] == ["text"]
    config.support_modal = "image"
    assert any("support_modal" in error for error in config.validate())


def test_parse_config_reads_automatic_context_strategies() -> None:
    config = ConfigLoader()._parse_config(
        {
            "context": {
                "auto_compact": False,
            }
        }
    )

    assert config.context.auto_compact is False


@pytest.mark.parametrize("scope", ["global", "profile"])
def test_old_context_switches_report_migration_instead_of_silently_changing_policy(scope):
    data = {"context": {"auto_snip": False}}
    if scope == "profile":
        data = {"models": {"profiles": {"main": data}}}
    with pytest.raises(ValueError, match="Removed context settings.*auto_compact"):
        ConfigLoader()._parse_config(data)


def test_parse_config_reads_model_context_strategy_overrides() -> None:
    config = ConfigLoader()._parse_config(
        {
            "context": {
                "auto_compact": True,
            },
            "models": {
                "active_main": "main",
                "profiles": {
                    "main": {
                        "model": "gpt-main",
                        "api_key": "key",
                        "context": {"auto_compact": False},
                    }
                },
            },
        }
    )

    profile = config.model_profiles["main"]
    assert profile.context.auto_compact is False


def test_parse_config_selects_active_profiles_and_modes() -> None:
    loader = ConfigLoader()
    config = loader._parse_config(
        {
            "models": {
                "active_main": "main",
                "active_sub": "sub",
                "profiles": {
                    "main": {
                        "model": "gpt-main",
                        "api_key": "main-key",
                        "provider": "anthropic",
                        "temperature": 0.1,
                        "preserve_reasoning_content": True,
                        "backfill_reasoning_content_for_tool_calls": True,
                    },
                    "sub": {
                        "model": "gpt-sub",
                        "api_key": "sub-key",
                        "temperature": 0.2,
                    },
                },
            },
            "modes": {
                "active": "coder",
                "profiles": {
                    "coder": {
                        "description": "Code mode",
                        "tools": ["shell", "read_file"],
                    }
                },
            },
            "approval": {
                "default_mode": "warn",
                "rules": [
                    {
                        "tool_name": "shell",
                        "pattern": "pytest -q",
                        "scope_key": "session-workspace",
                        "action": "deny",
                    }
                ],
            },
            "skills": {"enabled": True, "scan_project": False, "disabled": ["demo"]},
            "web": {
                "enabled": True,
                "search_provider": "parallel",
                "proxy": "socks5://127.0.0.1:1080",
                "allow_private_networks": False,
            },
            "prompt": {"system_append": "Always answer in Chinese."},
            "ui": {
                "verbosity": "standard",
                "tool_output": "preview",
                "max_preview_lines": 12,
                "max_preview_chars": 800,
                "show_tool_args": False,
                "reasoning_display": "inline",
                "notification_threshold": "warning",
            },
        }
    )

    assert config.model == "gpt-main"
    assert config.api_key == "main-key"
    assert config.provider == "anthropic"
    assert config.model_profiles["sub"].provider == "openai-compatible"
    assert config.active_model_profile == "main"
    assert config.active_main_model_profile == "main"
    assert config.active_sub_model_profile == "sub"
    assert config.active_mode == "coder"
    assert config.modes["coder"].tools == ["shell", "read_file"]
    assert config.approval.default_mode == "warn"
    assert config.approval.rules[0].tool_name == "shell"
    assert config.approval.rules[0].pattern == "pytest -q"
    assert config.approval.rules[0].scope_key == "session-workspace"
    assert config.skills.scan_project is False
    assert config.skills.disabled == ["demo"]
    assert config.web_enabled is True
    assert config.web_search_provider == "parallel"
    assert config.web_proxy == "socks5://127.0.0.1:1080"
    assert config.web_allow_private_networks is False
    assert config.prompt.system_append == "Always answer in Chinese."
    assert config.preserve_reasoning_content is True
    assert config.backfill_reasoning_content_for_tool_calls is True
    assert config.ui.verbosity == "standard"
    assert config.ui.tool_output == "preview"
    assert config.ui.max_preview_lines == 12
    assert config.ui.max_preview_chars == 800
    assert config.ui.show_tool_args is False
    assert config.ui.reasoning_display == "inline"
    assert config.ui.notification_threshold == "warning"


def test_parse_config_keeps_chat_completions_default_and_reads_responses() -> None:
    loader = ConfigLoader()
    legacy = loader._parse_config(
        {
            "models": {
                "profiles": {
                    "main": {"model": "gpt-4.1", "api_key": "key"},
                }
            }
        }
    )
    responses = loader._parse_config(
        {
            "models": {
                "profiles": {
                    "main": {
                        "model": "gpt-5.6-luna",
                        "api_key": "key",
                        "request_mode": "responses",
                        "responses": {
                            "state": "local",
                            "cache": {"mode": "implicit"},
                        },
                    },
                }
            }
        }
    )

    assert legacy.request_mode is None
    assert legacy.responses.cache.mode == "implicit"
    assert responses.request_mode == "responses"
    assert responses.responses.cache.mode == "implicit"


def test_parse_config_requires_explicit_auto_review_profile() -> None:
    loader = ConfigLoader()
    config = loader._parse_config(
        {
            "models": {
                "profiles": {
                    "main": {"model": "main", "api_key": "key"},
                    "guardian": {"model": "reviewer", "api_key": "review-key"},
                }
            },
            "approval": {
                "reviewer": "auto_review",
                "auto_review_model_profile": "guardian",
                "auto_review_policy": "Never approve network access.",
                "auto_review_timeout_seconds": 9,
            },
        }
    )

    assert config.approval.reviewer == "auto_review"
    assert config.approval.auto_review_model_profile == "guardian"
    assert config.approval.auto_review_policy == "Never approve network access."
    assert config.approval.auto_review_timeout_seconds == 9
    assert config.validate() == []


def test_parse_config_reads_remote_exec_settings() -> None:
    loader = ConfigLoader()
    config = loader._parse_config(
        {
            "app": {"api_key": "key"},
            "models": {
                "profiles": {"main": {"model": "gpt-main", "api_key": "main-key"}}
            },
            "modes": {"profiles": {"coder": {}}},
            "remote_exec": {
                "enabled": True,
                "host_mode": True,
                "relay_bind": "0.0.0.0:9999",
                "bootstrap_access_secret": "top-secret",
                "bootstrap_token_ttl_sec": 111,
                "peer_token_ttl_sec": 222,
                "heartbeat_interval_sec": 7,
                "heartbeat_timeout_sec": 21,
                "default_tool_timeout_sec": 44,
                "shell_timeout_sec": 155,
            },
        }
    )

    assert config.remote_exec.enabled is True
    assert config.remote_exec.host_mode is True
    assert config.remote_exec.relay_bind == "0.0.0.0:9999"
    assert config.remote_exec.bootstrap_access_secret == "top-secret"
    assert config.remote_exec.bootstrap_token_ttl_sec == 111
    assert config.remote_exec.peer_token_ttl_sec == 222
    assert config.remote_exec.heartbeat_interval_sec == 7
    assert config.remote_exec.heartbeat_timeout_sec == 21
    assert config.remote_exec.default_tool_timeout_sec == 44
    assert config.remote_exec.shell_timeout_sec == 155


def test_parse_config_falls_back_when_active_profile_missing() -> None:
    loader = ConfigLoader()
    config = loader._parse_config(
        {
            "models": {
                "active_main": "missing",
                "profiles": {
                    "first": {"model": "gpt-first", "api_key": "key-1"},
                },
            },
            "modes": {"profiles": {"coder": {}}},
        }
    )

    assert config.active_main_model_profile == "first"
    assert config.active_sub_model_profile == "first"
    assert config.active_model_profile == "first"
    assert config.model == "gpt-first"
    assert [(item.code, item.path) for item in config.diagnostics] == [
        ("invalid_model_profile", "models.active_main")
    ]


def test_parse_config_reports_legacy_active_alias() -> None:
    loader = ConfigLoader()
    loader._effective_sources["models.active"] = "workspace"

    migrated, diagnostics = loader._migrate_config(
        {
            "models": {
                "active": "first",
                "profiles": {"first": {"model": "gpt-first", "api_key": "key-1"}},
            },
            "modes": {"profiles": {"coder": {}}},
        }
    )
    config = loader._parse_config(migrated)

    diagnostic = diagnostics[0]
    assert diagnostic.source == "workspace"
    assert "active" not in migrated["models"]
    assert migrated["models"]["active_main"] == "first"
    assert not any(item.code == "legacy_config_alias" for item in config.diagnostics)
    assert config.active_main_model_profile == "first"


def test_record_sources_tracks_highest_precedence_leaf() -> None:
    loader = ConfigLoader()
    loader._record_sources(
        {"models": {"active_main": "global", "active_sub": "global"}},
        "global",
    )
    loader._record_sources({"models": {"active_main": "workspace"}}, "workspace")

    assert loader._effective_sources == {
        "models.active_main": "workspace",
        "models.active_sub": "global",
    }


def test_merge_dicts_preserves_active_main_and_active_sub_across_layers() -> None:
    """Workspace active_main / active_sub must override global values."""
    loader = ConfigLoader()

    # Simulate global config
    global_data = {
        "models": {
            "active": "glm-5",
            "active_main": "glm-5",
            "profiles": {
                "glm-5": {"model": "glm-5", "api_key": "k"},
                "ds-v4-pro": {"model": "deepseek-v4-pro", "api_key": "k"},
                "ds-v4-flash": {"model": "deepseek-v4-flash", "api_key": "k"},
            },
        }
    }

    # Simulate workspace override
    workspace_data = {
        "models": {
            "active": "ds-v4-pro",
            "active_main": "ds-v4-pro",
            "active_sub": "ds-v4-flash",
        }
    }

    merged = loader._merge_dicts(global_data, workspace_data)

    assert merged["models"]["active"] == "ds-v4-pro"
    assert merged["models"]["active_main"] == "ds-v4-pro"
    assert merged["models"]["active_sub"] == "ds-v4-flash"
    # Profiles from global should survive
    assert "glm-5" in merged["models"]["profiles"]
    assert merged["models"]["profiles"]["ds-v4-pro"]["model"] == "deepseek-v4-pro"


def test_is_example_config_detects_example_flag() -> None:
    """Global config with meta.example should be detected as example."""
    assert ConfigLoader._is_example_config({"meta": {"example": True}})
    assert ConfigLoader._is_example_config({"meta": {"example": True, "other": 1}})
    assert not ConfigLoader._is_example_config({})
    assert not ConfigLoader._is_example_config({"meta": {}})
    assert not ConfigLoader._is_example_config({"meta": {"example": False}})
    assert not ConfigLoader._is_example_config({"models": {"profiles": {}}})


def test_parse_config_default_approval_rules_allow_builtin_workspace_tools() -> None:
    loader = ConfigLoader()
    config = loader._parse_config(
        {"models": {"profiles": {"main": {"model": "gpt-4o", "api_key": "key"}}}}
    )
    rules_by_tool = {
        rule.tool_name: rule.action
        for rule in config.approval.rules
        if rule.tool_name is not None and rule.tool_source is None
    }
    assert config.approval.default_mode == "require_approval"
    for tool_name in (
        "web_fetch",
        "web_search",
        "write_file",
        "edit_file",
        "apply_patch",
        "shell",
        "shell_session",
        "spawn_agent",
    ):
        assert rules_by_tool[tool_name] == "allow"
    assert any(
        rule.tool_source == "mcp"
        and rule.mcp_server == "filesystem"
        and rule.action == "warn"
        for rule in config.approval.rules
    )
    assert any(
        rule.tool_source == "mcp"
        and rule.mcp_server is None
        and rule.action == "require_approval"
        for rule in config.approval.rules
    )
