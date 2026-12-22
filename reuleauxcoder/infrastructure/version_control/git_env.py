"""Environment sanitation shared by Git discovery, monitoring and export."""

from __future__ import annotations

from collections.abc import Mapping
import os

LOCAL_GIT_ENV_VARS = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CONFIG",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_NOSYSTEM",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_SYSTEM",
    "GIT_DIR",
    "GIT_GRAFT_FILE",
    "GIT_INDEX_FILE",
    "GIT_NAMESPACE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE",
    "GIT_SUPER_PREFIX",
    "GIT_WORK_TREE",
)

_LOCAL_GIT_ENV_VARS = frozenset(LOCAL_GIT_ENV_VARS)


def clean_git_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return an environment without repository-local Git overrides."""
    env = dict(os.environ if base_env is None else base_env)
    if os.name == "nt":
        for key in list(env):
            if key.upper() in _LOCAL_GIT_ENV_VARS:
                env.pop(key, None)
    else:
        for key in LOCAL_GIT_ENV_VARS:
            env.pop(key, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env
