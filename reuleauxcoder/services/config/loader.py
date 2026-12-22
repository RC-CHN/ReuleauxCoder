"""Configuration loader - loads config.yaml with global + workspace merge."""

from pathlib import Path
from typing import Optional

from reuleauxcoder.domain.config.management import ConfigOperationError
from reuleauxcoder.domain.config.models import Config
from reuleauxcoder.infrastructure.fs import paths
from reuleauxcoder.infrastructure.persistence.config_files import MAX_CONFIG_BYTES
from reuleauxcoder.services.config.parser import ConfigParser
from reuleauxcoder.services.config.validation import parse_document, resolve_layers


class ConfigLoader(ConfigParser):
    """Loads configuration from config.yaml.

    Configuration priority (later overrides earlier):
    1. Global config: ~/.rcoder/config.yaml
    2. Workspace config: ./.rcoder/config.yaml
    3. Explicit path: --config argument
    """

    GLOBAL_CONFIG_PATH = paths.get_user_config_dir() / "config.yaml"
    WORKSPACE_CONFIG_PATH = paths.WORKSPACE_CONFIG_PATH

    def __init__(
        self,
        config_path: Optional[Path] = None,
        *,
        workspace_config_path: Optional[Path] = None,
    ):
        super().__init__()
        self.config_path = config_path
        self.workspace_config_path = workspace_config_path

    def _load_yaml(self, path: Path) -> dict:
        """Distinguish missing files from invalid configuration; never erase errors."""
        try:
            with path.open("rb") as stream:
                content = stream.read(MAX_CONFIG_BYTES + 1)
        except FileNotFoundError:
            return {}
        except OSError as error:
            raise ConfigOperationError("unreadable_config", f"Cannot read configuration: {path}") from error
        data, issues = parse_document(content, str(path))
        if issues:
            issue = issues[0]
            location = f"{path}:{issue.line}" if issue.line else str(path)
            raise ConfigOperationError(issue.code, f"{location}: {issue.message} Run rcoder config check to diagnose or repair it.")
        return data

    def load(self) -> Config:
        """Read and validate the same layered configuration as CLI and editor checks."""
        workspace_path = (
            self.workspace_config_path
            if self.workspace_config_path is not None
            else self.WORKSPACE_CONFIG_PATH
        )
        layers = [(name, self._load_yaml(path)) for name, path in (
            ("user", self.GLOBAL_CONFIG_PATH), ("workspace", workspace_path),
            *([("explicit", self.config_path)] if self.config_path else []),
        )]
        config, issues = resolve_layers(layers)
        errors = [issue for issue in issues if issue.severity == "error"]
        if errors:
            issue = errors[0]
            raise ConfigOperationError(issue.code, f"{issue.source or 'configuration'}{issue.path}: {issue.message} Run rcoder config check for details.")
        return config

    @classmethod
    def from_path(
        cls,
        path: Optional[Path] = None,
        *,
        workspace_config_path: Optional[Path] = None,
    ) -> Config:
        """Convenience method to load config from a path."""
        loader = cls(path, workspace_config_path=workspace_config_path)
        return loader.load()
