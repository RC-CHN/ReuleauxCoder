"""Stateless JSON-RPC framing and LSP payload validation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from reuleauxcoder.extensions.lsp.diagnostics import SEVERITY_ERROR, Diagnostic
from reuleauxcoder.extensions.lsp.errors import (
    LSP_PROTOCOL_VERSION,
    MAX_LSP_MESSAGE_BYTES,
    LspProtocolDecodeError,
    LspProtocolFramingError,
    LspProtocolMessageError,
)


def encode_message(message: dict[str, Any]) -> bytes:
    """Frame a JSON-RPC message using its UTF-8 byte length."""
    body = json.dumps(message, ensure_ascii=False)
    header = f"Content-Length: {len(body.encode('utf-8'))}\r\n\r\n"
    return (header + body).encode("utf-8")


def parse_content_length(header_bytes: bytes) -> int:
    """Read the single bounded length from a CRLF-terminated header block."""
    try:
        header = header_bytes[:-4].decode("ascii")
    except UnicodeDecodeError as error:
        raise LspProtocolFramingError("LSP response header is not ASCII") from error
    content_lengths: list[int] = []
    for hdr_line in header.split("\r\n"):
        if hdr_line.lower().startswith("content-length:"):
            try:
                content_lengths.append(int(hdr_line.split(":", 1)[1].strip()))
            except ValueError as error:
                raise LspProtocolFramingError(
                    "LSP response Content-Length is invalid"
                ) from error

    if len(content_lengths) != 1:
        raise LspProtocolFramingError("LSP response must contain one Content-Length")
    content_length = content_lengths[0]
    if not 0 < content_length <= MAX_LSP_MESSAGE_BYTES:
        raise LspProtocolFramingError(
            "LSP response Content-Length is outside the safe bound"
        )
    return content_length


def _reject_nonfinite_json(_value: str) -> None:
    raise ValueError("non-finite JSON number")


def decode_message(body_bytes: bytes) -> dict[str, Any]:
    try:
        body = json.loads(
            body_bytes.decode("utf-8"),
            parse_constant=_reject_nonfinite_json,
        )
    except (UnicodeDecodeError, ValueError) as error:
        raise LspProtocolDecodeError(
            "LSP response body is not valid UTF-8 JSON"
        ) from error
    if not isinstance(body, dict):
        raise LspProtocolMessageError("LSP response body must be a JSON object")
    return body


def validate_message(message: dict[str, Any]) -> None:
    """Check the JSON-RPC envelope before dispatching to the client."""
    if message.get("jsonrpc") != LSP_PROTOCOL_VERSION:
        raise LspProtocolMessageError("LSP message has an invalid jsonrpc version")

    has_id = "id" in message
    req_id = message.get("id")
    has_method = "method" in message
    method = message.get("method")

    if has_method:
        if not isinstance(method, str) or not method:
            raise LspProtocolMessageError("LSP method must be a non-empty string")
        if "result" in message or "error" in message:
            raise LspProtocolMessageError(
                "LSP request or notification cannot contain a response payload"
            )
        if not has_id:
            if method == "textDocument/publishDiagnostics" and not isinstance(
                message.get("params", {}), dict
            ):
                raise LspProtocolMessageError(
                    "LSP diagnostics params must be a JSON object"
                )
            return
        if not (type(req_id) is int or isinstance(req_id, str)):
            raise LspProtocolMessageError("LSP server request id is invalid")
        params = message.get("params", {})
        if not isinstance(params, dict):
            raise LspProtocolMessageError(
                "LSP server request params must be a JSON object"
            )
        return

    if not has_id or type(req_id) is not int:
        raise LspProtocolMessageError("LSP response id must be an integer")
    has_error = "error" in message
    has_result = "result" in message
    if has_error == has_result:
        raise LspProtocolMessageError(
            "LSP response must contain exactly one of result or error"
        )
    if has_error and not isinstance(message["error"], dict):
        raise LspProtocolMessageError("LSP response error must be a JSON object")


def decode_diagnostics(diagnostics_raw: object) -> list[Diagnostic]:
    if not isinstance(diagnostics_raw, list):
        raise LspProtocolMessageError("LSP diagnostics must be a JSON array")
    items: list[Diagnostic] = []
    for diagnostic in diagnostics_raw:
        if not isinstance(diagnostic, dict):
            raise LspProtocolMessageError("LSP diagnostic item must be a JSON object")
        rng = diagnostic.get("range")
        if not valid_range(rng):
            raise LspProtocolMessageError("LSP diagnostic range is invalid")
        assert isinstance(rng, dict)
        start = rng.get("start")
        assert isinstance(start, dict)
        line = start.get("line")
        character = start.get("character")
        message = diagnostic.get("message")
        severity = diagnostic.get("severity", SEVERITY_ERROR)
        code = diagnostic.get("code")
        if (
            type(line) is not int
            or line < 0
            or type(character) is not int
            or character < 0
            or not isinstance(message, str)
            or type(severity) is not int
            or severity not in {1, 2, 3, 4}
            or not (code is None or isinstance(code, str) or type(code) is int)
        ):
            raise LspProtocolMessageError(
                "LSP diagnostic item contains an invalid field"
            )
        items.append(
            Diagnostic(
                line=line + 1,
                character=character + 1,
                message=message,
                severity=severity,
                code=str(code) if code is not None else None,
            )
        )
    return items


def validate_active_result(method: str, result: object) -> None:
    if method == "textDocument/definition":
        if result is None:
            return
        locations = result if isinstance(result, list) else [result]
        if not all(valid_location(item) for item in locations):
            raise LspProtocolMessageError(
                "LSP definition result contains an invalid location"
            )
    elif method == "textDocument/references":
        if result is None:
            return
        if not isinstance(result, list) or not all(
            valid_location(item, allow_link=False) for item in result
        ):
            raise LspProtocolMessageError(
                "LSP references result contains an invalid location"
            )
    elif method == "textDocument/documentSymbol":
        if result is None:
            return
        if not isinstance(result, list) or not valid_symbols(result):
            raise LspProtocolMessageError(
                "LSP documentSymbol result contains an invalid symbol"
            )


def valid_location(value: object, *, allow_link: bool = True) -> bool:
    if not isinstance(value, dict):
        return False
    if isinstance(value.get("uri"), str) and bool(value["uri"]):
        return valid_range(value.get("range"))
    if (
        allow_link
        and isinstance(value.get("targetUri"), str)
        and bool(value["targetUri"])
    ):
        return valid_range(value.get("targetRange")) and valid_range(
            value.get("targetSelectionRange")
        )
    return False


def valid_range(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    return valid_position(value.get("start")) and valid_position(value.get("end"))


def valid_position(value: object) -> bool:
    return (
        isinstance(value, dict)
        and type(value.get("line")) is int
        and value["line"] >= 0
        and type(value.get("character")) is int
        and value["character"] >= 0
    )


def valid_symbols(values: list[object]) -> bool:
    for value in values:
        if not isinstance(value, dict):
            return False
        if not isinstance(value.get("name"), str) or type(value.get("kind")) is not int:
            return False
        location = value.get("location")
        if location is not None:
            if not valid_location(location, allow_link=False):
                return False
        elif not (
            valid_range(value.get("range")) and valid_range(value.get("selectionRange"))
        ):
            return False
        children = value.get("children")
        if children is not None and (
            not isinstance(children, list) or not valid_symbols(children)
        ):
            return False
    return True


def file_uri(file_path: Path) -> str:
    """Convert a file path to a file:// URI."""
    return file_path.resolve().as_uri()
