import json

import pytest

from adapter_helpers import resolved
from pratfall.adapters import cursor
from pratfall.models import DecodedOutput, Options, ResultError


@pytest.mark.parametrize("prompt", [b"login", b"--force"])
def test_cursor_builds_explicit_agent_command_and_protected_prompt(prompt: bytes) -> None:
    profile = resolved("cursor", Options(model="cursor-model", native_args=("--mode", "ask")))
    cursor.validate(profile)
    invocation = cursor.build(profile, prompt)
    assert invocation.argv == (
        "cursor-wrapper",
        "native",
        "--print",
        "--output-format",
        "json",
        "--model",
        "cursor-model",
        "agent",
        "--mode",
        "ask",
        "--",
        prompt.decode(),
    )
    assert invocation.stdin == b""


@pytest.mark.parametrize(
    ("model", "warnings"),
    [
        ("m", ("Cursor saves the model from --model as its default for later sessions",)),
        (None, ()),
    ],
)
def test_cursor_warns_only_when_prat_passes_a_model(
    model: str | None, warnings: tuple[str, ...]
) -> None:
    assert cursor.warnings(resolved("cursor", Options(model=model))) == warnings


def test_cursor_decodes_documented_single_json_success() -> None:
    decoded = cursor.decode(
        json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": "final answer",
                "duration_ms": 1234,
                "session_id": "id",
                "future": True,
            }
        )
    )
    assert decoded == DecodedOutput(output="final answer", session_id="id")


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ("", "invalid Cursor JSON: expecting value (line 1, column 1)"),
        (
            "{",
            (
                "invalid Cursor JSON: "
                "expecting property name enclosed in double quotes (line 1, column 2)"
            ),
        ),
        ("[]", "Cursor result must be a JSON object"),
        ("{}", "Cursor success result envelope is malformed"),
        (
            '{"type":"result","subtype":"error","is_error":true,"result":"partial"}',
            "Cursor success result envelope is malformed",
        ),
        (
            '{"type":"result","subtype":"success","is_error":false,"result":3}',
            "Cursor success result envelope is malformed",
        ),
    ],
)
def test_cursor_rejects_malformed_or_unsuccessful_results(payload: str, message: str) -> None:
    decoded = cursor.decode(payload)
    assert decoded.error == ResultError("protocol_error", message)
