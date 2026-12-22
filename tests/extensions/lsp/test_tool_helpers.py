"""Unit tests for active LSP tool helpers."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from reuleauxcoder.extensions.lsp.client import MAX_LSP_FILE_SIZE_BYTES
from reuleauxcoder.extensions.lsp.registry import LanguageId
from reuleauxcoder.extensions.lsp.tool_helpers import (
    MAX_REFERENCES,
    format_document_symbols,
    format_location,
    format_locations,
    format_references,
    resolve_file_path,
    validate_position,
)


class TestResolveFilePath:
    def test_valid_and_invalid_paths(self, tmp_path: Path) -> None:
        py = tmp_path / "test.py"
        py.write_text("x = 1\n")
        assert resolve_file_path(str(py)) == (LanguageId.PYTHON, py.resolve())

        with pytest.raises(FileNotFoundError, match="not found"):
            resolve_file_path("/nonexistent/file.xyz")
        with pytest.raises(ValueError, match="not a file"):
            resolve_file_path(str(tmp_path))

        unknown = tmp_path / "data.bin"
        unknown.write_text("hello")
        with pytest.raises(ValueError, match=r"No LSP server available"):
            resolve_file_path(str(unknown))


class TestValidatePosition:
    def test_bounds_and_empty_file(self, tmp_path: Path) -> None:
        f = tmp_path / "test.py"
        f.write_text("line1\nline2\nline3\n")
        assert validate_position(f, 2, 1) == 4
        with pytest.raises(ValueError, match="beyond end of file"):
            validate_position(f, 99, 1)
        with pytest.raises(ValueError, match="Line number must be >= 1"):
            validate_position(f, 0, 1)

        empty = tmp_path / "empty.py"
        empty.write_text("")
        with pytest.raises(ValueError, match="beyond end of file"):
            validate_position(empty, 1, 1)

    def test_oversized_file_is_not_loaded_during_validation(
        self, tmp_path: Path
    ) -> None:
        file_path = tmp_path / "large.py"
        with file_path.open("wb") as handle:
            handle.truncate(MAX_LSP_FILE_SIZE_BYTES + 1)

        with patch.object(Path, "open") as open_file:
            assert validate_position(file_path, 1, 1) == 0

        open_file.assert_not_called()


class TestFormatting:
    def test_format_location_and_location_link(self) -> None:
        loc = {
            "uri": "file:///home/user/src/main.py",
            "range": {"start": {"line": 9, "character": 4}},
        }
        link = {
            "targetUri": "file:///home/user/src/main.py",
            "targetRange": {"start": {"line": 0, "character": 0}},
        }
        assert ":10:5" in (format_location(loc) or "")
        assert ":1:1" in (format_location(link) or "")
        assert format_location({"range": {"start": {"line": 1, "character": 2}}}) is None
        assert format_location({"uri": "file:///x.py"}) is None

    def test_format_locations_single_multiple_and_empty(self) -> None:
        single = format_locations(
            {
                "uri": "file:///src/core.py",
                "range": {"start": {"line": 14, "character": 4}},
            },
            file_path="/tmp/test.py",
        )
        assert "Defined in" in single and "src/core.py" in single

        multi = format_locations(
            [
                {"uri": "file:///src/base.py", "range": {"start": {"line": 9, "character": 2}}},
                {"uri": "file:///src/impl.py", "range": {"start": {"line": 4, "character": 4}}},
            ],
            file_path="/tmp/test.py",
        )
        assert "Found 2 definitions" in multi
        assert "src/base.py" in multi and "src/impl.py" in multi
        assert "No definition found" in format_locations(None, file_path="/tmp/test.py")

    def test_format_references_grouping_and_truncation(self) -> None:
        grouped = format_references(
            [
                {"uri": "file:///src/a.py", "range": {"start": {"line": 5, "character": 10}}},
                {"uri": "file:///src/b.py", "range": {"start": {"line": 1, "character": 2}}},
            ],
            file_path="/tmp/test.py",
        )
        assert "2 references" in grouped and "across 2 files" in grouped
        assert "Line 6:11" in grouped

        many = [
            {"uri": "file:///src/x.py", "range": {"start": {"line": i, "character": 0}}}
            for i in range(MAX_REFERENCES + 10)
        ]
        truncated = format_references(many, file_path="/tmp/test.py")
        assert f"{MAX_REFERENCES + 10} references" in truncated
        assert "not shown" in truncated
        assert "No references found" in format_references(None, file_path="/tmp/test.py")

    def test_format_document_symbols_hierarchy_and_flat(self) -> None:
        nested = format_document_symbols(
            [
                {
                    "name": "A",
                    "kind": 5,
                    "range": {"start": {"line": 0, "character": 0}},
                    "children": [
                        {
                            "name": "B",
                            "kind": 6,
                            "range": {"start": {"line": 1, "character": 2}},
                            "children": [
                                {
                                    "name": "C",
                                    "kind": 12,
                                    "range": {"start": {"line": 2, "character": 4}},
                                }
                            ],
                        }
                    ],
                }
            ],
            file_path="/tmp/test.py",
        )
        lines = nested.split("\n")
        assert "3 symbols" in nested
        assert "  [class] A" in lines[1]
        assert "    [method] B" in lines[2]
        assert "      [function] C" in lines[3]

        flat = format_document_symbols(
            [
                {
                    "name": "main",
                    "kind": 12,
                    "location": {"range": {"start": {"line": 20, "character": 0}}},
                }
            ],
            file_path="/tmp/test.py",
        )
        assert "1 symbol" in flat and "[function] main" in flat
        assert "No symbols found" in format_document_symbols(None, file_path="/tmp/test.py")
