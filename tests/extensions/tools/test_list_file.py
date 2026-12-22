"""Tests for list_file built-in tool."""

from pathlib import Path

import pytest

from reuleauxcoder.extensions.tools.backend import ExecutionContext, LocalToolBackend
from reuleauxcoder.extensions.tools.builtin.list_file import (
    ListFileTool,
    _sanitize_name,
)


def test_sanitize_name_escapes_markdown_metacharacters():
    assert _sanitize_name("README.md") == "README.md"
    assert _sanitize_name("`a`_*[b]|<c>.txt") == r"\`a\`\_\*\[b\]\|\<c\>.txt"


class TestListFileExecute:
    @pytest.fixture
    def tool(self, tmp_path: Path):
        return ListFileTool(
            LocalToolBackend(
                ExecutionContext(cwd=str(tmp_path), workspace_root=str(tmp_path))
            )
        )

    def test_listing_dotfiles_long_and_pattern(self, tool, tmp_path: Path):
        (tmp_path / "README.md").write_text("hello")
        (tmp_path / "main.py").write_text("print('hi')")
        (tmp_path / ".hidden").write_text("secret")

        default_out = tool.execute(path=str(tmp_path)).model_text
        assert default_out.splitlines()[0] == f"{tmp_path}/:"
        assert {".hidden", "README.md", "main.py"} <= {
            line.split()[-1] for line in default_out.splitlines()[1:]
        }

        no_hidden = tool.execute(path=str(tmp_path), all=False).model_text
        assert "README.md" in no_hidden and ".hidden" not in no_hidden

        short = tool.execute(path=str(tmp_path), long=False).model_text
        assert f"{tmp_path}/:" not in short and "main.py" in short

        filtered = tool.execute(path=str(tmp_path), pattern="*.py").model_text
        assert "main.py" in filtered and "README.md" not in filtered

    def test_filter_after_scan_limit_reports_incomplete_results(
        self, tool, tmp_path: Path, monkeypatch
    ):
        for name in ("a.txt", "b.txt", "z.py"):
            (tmp_path / name).touch()
        workspace = tool.backend.workspace
        list_entries = workspace.list_entries

        def limited(path, **kwargs):
            return list_entries(path, **{**kwargs, "max_entries": 2})

        monkeypatch.setattr(workspace, "list_entries", limited)
        result = tool.execute(path=str(tmp_path), pattern="*.py")
        assert result.metadata["truncated"] is True
        assert result.metadata["entry_count"] == 0
        assert "partial scan" in result.summary
        assert "results are incomplete" in result.model_text
        assert "no entries matching" not in result.model_text

    def test_complete_empty_listing_is_not_partial(self, tool, tmp_path: Path):
        result = tool.execute(path=str(tmp_path), pattern="*.py")
        assert result.metadata["truncated"] is False
        assert "no entries matching" in result.model_text

    def test_single_file_and_sanitized_name(self, tool, tmp_path: Path):
        f = tmp_path / "tricky`name`.py"
        f.write_text("print('hi')")
        assert tool.execute(path=str(f), long=False).model_text == r"tricky\`name\`.py"
