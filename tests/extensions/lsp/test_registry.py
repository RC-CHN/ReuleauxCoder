"""Tests for LSP language detection, server launch selection, and workspace roots."""

from pathlib import Path

import pytest

from reuleauxcoder.extensions.lsp.registry import (
    LanguageId,
    detect_language,
    get_language_id_string,
    get_server_command,
    resolve_server_launch,
    resolve_workspace_root,
)


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/main.py", LanguageId.PYTHON),
        ("Main.PY", LanguageId.PYTHON),
        ("src/stubs.pyi", LanguageId.PYTHON),
        ("src/lib.rs", LanguageId.RUST),
        ("main.go", LanguageId.GO),
        ("Component.tsx", LanguageId.TYPESCRIPT),
        ("lib.mjs", LanguageId.JAVASCRIPT),
        ("header.h", LanguageId.C),
        ("impl.cc", LanguageId.CPP),
        ("run.bash", LanguageId.BASH),
        ("Config.YAML", LanguageId.YAML),
        ("notes.txt", None),
        ("Dockerfile", None),
    ],
)
def test_detect_language(path: str, expected: LanguageId | None) -> None:
    assert detect_language(path) == expected


def test_every_language_has_lsp_id_and_command() -> None:
    for lang in LanguageId:
        assert get_language_id_string(lang)
        cmd, args = get_server_command(lang)
        assert cmd and isinstance(args, list)
    # Bash maps to 'shellscript' per LSP spec, not 'bash'.
    assert get_language_id_string(LanguageId.BASH) == "shellscript"


class TestTypeScriptLaunchSelection:
    def test_auto_selects_native_without_workspace_package(
        self, tmp_path: Path
    ) -> None:
        launch = resolve_server_launch(LanguageId.TYPESCRIPT, tmp_path)

        assert launch.implementation == "typescript-native"
        assert launch.args[-2:] == ("--lsp", "--stdio")
        assert launch.initialization_options is None

    def test_auto_selects_workspace_native_v7(self, tmp_path: Path) -> None:
        package = tmp_path / "node_modules" / "typescript"
        (package / "bin").mkdir(parents=True)
        (package / "package.json").write_text('{"version":"7.0.2"}')
        (package / "bin" / "tsc").touch()

        launch = resolve_server_launch(LanguageId.TYPESCRIPT, tmp_path)

        assert launch.implementation == "typescript-native"
        assert launch.args[0] == str(package / "bin" / "tsc")

    def test_auto_selects_legacy_adapter_for_v6_workspace(
        self, tmp_path: Path
    ) -> None:
        package = tmp_path / "node_modules" / "typescript"
        (package / "lib").mkdir(parents=True)
        (package / "package.json").write_text('{"version":"6.0.2"}')
        tsserver = package / "lib" / "tsserver.js"
        tsserver.touch()

        launch = resolve_server_launch(LanguageId.JAVASCRIPT, tmp_path)

        assert launch.implementation == "typescript-legacy"
        assert "@typescript/typescript6@6" in launch.args
        assert launch.initialization_options == {"tsserver": {"path": str(tsserver)}}


class TestWorkspaceRootResolution:
    def test_walks_up_to_nearest_marker(self, tmp_path: Path) -> None:
        proj = tmp_path / "project"
        (proj / "src" / "lib" / "deep").mkdir(parents=True)
        (proj / "go.mod").touch()

        root = resolve_workspace_root(
            proj / "src" / "lib" / "deep" / "code.go", LanguageId.GO
        )
        assert root == proj.resolve()

    def test_fallback_to_cwd_or_parent_without_markers(
        self, tmp_path: Path
    ) -> None:
        cwd = tmp_path / "workdir"
        cwd.mkdir()
        script = cwd / "script.sh"
        script.touch()

        assert resolve_workspace_root(script, LanguageId.BASH, cwd=cwd) == cwd.resolve()
        assert (
            resolve_workspace_root("/some/path/script.sh", LanguageId.BASH)
            == Path("/some/path").resolve()
        )

    def test_override_supports_relative_and_beats_markers(
        self, tmp_path: Path
    ) -> None:
        proj = tmp_path / "with_marker"
        (proj / "src").mkdir(parents=True)
        (proj / "Cargo.toml").touch()

        assert (
            resolve_workspace_root(
                proj / "src" / "main.rs",
                LanguageId.RUST,
                override="/forced/path",
            )
            == Path("/forced/path").resolve()
        )
        assert (
            resolve_workspace_root(
                "/any/file.rs",
                LanguageId.RUST,
                override="subproject",
                cwd=Path("/home/user/project"),
            )
            == Path("/home/user/project/subproject").resolve()
        )
