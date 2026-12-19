import json

import pytest

from adapter_helpers import antigravity_usage, codex_stream, resolved
from pratfall.adapters import antigravity
from pratfall.models import DecodedOutput, Options, ResultError, Usage


def test_antigravity_builds_one_turn_stream_json_stdin_invocation() -> None:
    invocation = antigravity.build(
        resolved(
            "antigravity",
            Options(model="ag-model", effort="high", native_args=("--sandbox",)),
        ),
        b"multi\nline",
    )
    assert invocation.argv == (
        "antigravity-wrapper",
        "native",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--model",
        "ag-model",
        "--effort",
        "high",
        "--sandbox",
    )
    assert json.loads(invocation.stdin) == {
        "event": "user",
        "message": {"content": "multi\nline"},
    }
    assert invocation.stdin.endswith(b"\n")


def test_antigravity_decodes_terminal_result_and_ignores_tool_steps() -> None:
    decoded = antigravity.decode(
        codex_stream(
            {"event": "future.before"},
            {"event": "init", "conversation_id": "id", "init": {"cwd": "/work"}},
            {
                "event": "step_update",
                "step_update": {"step_type": "tool", "tool_info": {"output": "secret"}},
            },
            {
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "response": "answer",
                    "usage": antigravity_usage(),
                    "future": True,
                },
            },
            {"event": "future.after"},
        )
    )
    assert decoded.output == "answer"
    assert decoded.usage == Usage(
        input_tokens=10,
        cached_input_tokens=3,
        output_tokens=4,
        reasoning_output_tokens=2,
    )
    assert decoded.error is None


@pytest.mark.parametrize(
    ("response", "output"),
    [("PRAT_OK\n", "PRAT_OK"), ("first\nsecond\r\n\n", "first\nsecond")],
)
def test_antigravity_drops_trailing_line_breaks_from_the_response(
    response: str, output: str
) -> None:
    decoded = antigravity.decode(
        codex_stream(
            {"event": "init", "init": {}},
            {
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "response": response,
                    "usage": antigravity_usage(),
                },
            },
        )
    )
    assert decoded == DecodedOutput(
        output=output,
        usage=Usage(
            input_tokens=10, cached_input_tokens=3, output_tokens=4, reasoning_output_tokens=2
        ),
    )


def test_antigravity_failure_preserves_safe_response_and_usage() -> None:
    decoded = antigravity.decode(
        codex_stream(
            {"event": "init", "init": {}},
            {
                "event": "result",
                "result": {
                    "status": "ERROR",
                    "response": "partial",
                    "error": "permission denied",
                    "usage": antigravity_usage(),
                },
            },
        )
    )
    assert decoded.output == "partial"
    assert decoded.error == ResultError("provider_error", "permission denied")


@pytest.mark.parametrize(
    ("events", "message"),
    [
        (
            (
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "response": "answer",
                        "usage": antigravity_usage(),
                    },
                },
                {"event": "init", "init": {}},
            ),
            "Antigravity result event is malformed",
        ),
        (
            (
                {"event": "step_update", "step_update": {}},
                {"event": "init", "init": {}},
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "response": "answer",
                        "usage": antigravity_usage(),
                    },
                },
            ),
            "Antigravity step_update event is malformed",
        ),
        (
            (
                {"event": "init", "init": {}},
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "response": "answer",
                        "usage": antigravity_usage(),
                    },
                },
                {"event": "step_update", "step_update": {}},
            ),
            "Antigravity step_update event is malformed",
        ),
    ],
)
def test_antigravity_rejects_recognized_event_order(
    events: tuple[dict[str, object], ...], message: str
) -> None:
    decoded = antigravity.decode(codex_stream(*events))
    assert decoded.output == "answer"
    assert decoded.error == ResultError("protocol_error", message)


def test_antigravity_provider_failure_precedes_event_order_error() -> None:
    decoded = antigravity.decode(
        codex_stream(
            {
                "event": "result",
                "result": {
                    "status": "ERROR",
                    "response": "partial",
                    "error": "unavailable",
                    "usage": antigravity_usage(),
                },
            },
            {"event": "init", "init": {}},
        )
    )
    assert decoded.output == "partial"
    assert decoded.error == ResultError("provider_error", "unavailable")


@pytest.mark.parametrize(
    ("stream", "message"),
    [
        ("", "Antigravity stream ended without a result event"),
        (
            "{\n",
            "invalid Antigravity JSONL on line 1: Expecting property name enclosed in double quotes",
        ),
        (codex_stream({"event": "future"}), "Antigravity stream ended without a result event"),
        (
            codex_stream({"event": "result", "result": {"status": "SUCCESS", "response": "x"}}),
            "Antigravity result event is malformed",
        ),
        (
            codex_stream(
                {"event": "init", "init": {}},
                {
                    "event": "result",
                    "result": {"status": "RUNNING", "response": "x", "usage": antigravity_usage()},
                },
            ),
            "Antigravity result has nonterminal status 'RUNNING'",
        ),
        (
            codex_stream(
                {"event": "init", "init": {}},
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "response": "x",
                        "usage": antigravity_usage(output_tokens=-1),
                    },
                },
            ),
            "Antigravity usage field 'output_tokens' is malformed",
        ),
    ],
)
def test_antigravity_rejects_malformed_truncated_and_unknown_only_streams(
    stream: str, message: str
) -> None:
    decoded = antigravity.decode(stream)
    assert decoded.error == ResultError("protocol_error", message)


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (
            {"status": 3, "response": "x", "usage": antigravity_usage()},
            DecodedOutput(
                error=ResultError("protocol_error", "Antigravity result envelope is malformed")
            ),
        ),
        (
            {"status": "FUTURE", "response": "x", "usage": antigravity_usage()},
            DecodedOutput(
                error=ResultError(
                    "protocol_error", "Antigravity result has unknown status 'FUTURE'"
                )
            ),
        ),
        (
            {"status": "ERROR", "response": "x", "error": 3, "usage": antigravity_usage()},
            DecodedOutput(
                output="x",
                error=ResultError("protocol_error", "Antigravity error field is malformed"),
            ),
        ),
        (
            {"status": "SUCCESS", "response": "x", "usage": antigravity_usage(total_tokens=-1)},
            DecodedOutput(
                output="x",
                error=ResultError(
                    "protocol_error", "Antigravity usage field 'total_tokens' is malformed"
                ),
            ),
        ),
    ],
)
def test_antigravity_maps_malformed_result_fields(
    result: dict[str, object], expected: DecodedOutput
) -> None:
    decoded = antigravity.decode(
        codex_stream({"event": "init", "init": {}}, {"event": "result", "result": result})
    )
    assert decoded == expected


@pytest.mark.parametrize("status", ["CANCELED", "INTERRUPTED", "INVALID"])
def test_antigravity_unsuccessful_status_without_error_names_the_status(status: str) -> None:
    decoded = antigravity.decode(
        codex_stream(
            {"event": "init", "init": {}},
            {
                "event": "result",
                "result": {"status": status, "response": "partial", "usage": antigravity_usage()},
            },
        )
    )
    assert decoded == DecodedOutput(
        output="partial",
        usage=Usage(
            input_tokens=10, cached_input_tokens=3, output_tokens=4, reasoning_output_tokens=2
        ),
        error=ResultError("provider_error", f"Antigravity reported {status}"),
    )


@pytest.mark.parametrize(
    ("events", "activity"),
    [
        (({"event": "init", "init": {}},), "starting"),
        (({"event": "init", "init": {}}, {"event": "step_update", "step_update": {}}), "working"),
        (
            (
                {"event": "init", "init": {}},
                {
                    "event": "result",
                    "result": {"status": "SUCCESS", "response": "x", "usage": antigravity_usage()},
                },
            ),
            "finishing",
        ),
    ],
)
def test_antigravity_reports_event_activity(
    events: tuple[dict[str, object], ...], activity: str
) -> None:
    assert antigravity.consumer().feed(codex_stream(*events).encode()) == activity
