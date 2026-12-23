import pytest

from adapter_helpers import codex_stream, copilot_result, resolved
from pratfall.adapters import copilot
from pratfall.consumer import ConsumerFailure, ConsumerLimits
from pratfall.models import Options, ResultError


def test_copilot_builds_equals_prompt_and_native_arguments() -> None:
    invocation = copilot.build(
        resolved(
            "copilot",
            Options(
                model="copilot-model",
                effort="xhigh",
                native_args=("--allow-tool", "shell(git status)"),
            ),
        ),
        b"-leading prompt",
    )
    assert invocation.argv == (
        "copilot-wrapper",
        "native",
        "--output-format=json",
        "--model=copilot-model",
        "--effort=xhigh",
        "--allow-tool",
        "shell(git status)",
        "--prompt=-leading prompt",
    )
    assert invocation.stdin == b""


def test_copilot_builds_optional_variadic_native_arguments() -> None:
    native_args = (
        "--available-tools",
        "--allow-tool",
        "shell(git status)",
        "write",
        "--deny-url=https://example.com",
        "--sandbox",
    )
    invocation = copilot.build(resolved("copilot", Options(native_args=native_args)), b"prompt")
    assert invocation.argv == (
        "copilot-wrapper",
        "native",
        "--output-format=json",
        *native_args,
        "--prompt=prompt",
    )


@pytest.mark.parametrize(
    "argument",
    ("--bash-env", "--bash-env=on", "--bash-envon", "--no-bash-env", "--no-bash-env=true"),
)
def test_copilot_passes_native_flags_that_persist_configuration(argument: str) -> None:
    profile = resolved("copilot", Options(native_args=(argument,)))
    copilot.validate(profile)
    assert copilot.build(profile, b"prompt").argv[-2:] == (argument, "--prompt=prompt")


def test_copilot_deduplicates_snapshots_and_excludes_subagent_text() -> None:
    decoded = copilot.decode(
        codex_stream(
            {
                "type": "assistant.message_delta",
                "data": {"messageId": "one", "deltaContent": "part"},
            },
            {
                "type": "assistant.message",
                "data": {"messageId": "one", "content": "complete"},
            },
            {
                "type": "assistant.message_delta",
                "data": {"messageId": "one", "deltaContent": "duplicate"},
            },
            {
                "type": "assistant.message",
                "agentId": "child",
                "data": {"messageId": "child", "content": "subagent"},
            },
            {
                "type": "session.error",
                "data": {"errorType": "model_call", "message": "recovered"},
            },
            copilot_result(),
        )
    )
    assert decoded.output == "complete"
    assert decoded.usage is None
    assert decoded.error is None


def test_copilot_reports_distinct_root_completed_models_only() -> None:
    decoded = copilot.decode(
        codex_stream(
            {
                "type": "assistant.message_delta",
                "data": {"messageId": "one", "deltaContent": "draft", "model": []},
            },
            {
                "type": "assistant.message",
                "agentId": "child",
                "data": {"messageId": "child", "content": "hidden", "model": []},
            },
            {
                "type": "assistant.message",
                "data": {"messageId": "one", "content": "one", "model": "model-a"},
            },
            {
                "type": "assistant.message",
                "data": {"messageId": "two", "content": "two", "model": "model-b"},
            },
            {
                "type": "assistant.message",
                "data": {"messageId": "three", "content": "three", "model": "model-a"},
            },
            {"type": "session.config", "data": {"model": []}},
            copilot_result(),
        )
    )
    assert decoded.output == "one\ntwo\nthree"
    assert decoded.reported_models == ("model-a", "model-b")
    assert decoded.cost_usd is None
    assert decoded.error is None


def test_copilot_terminal_error_beats_protocol_error_and_preserves_text() -> None:
    decoded = copilot.decode(
        codex_stream(
            {"type": "assistant.message", "data": {"messageId": "one", "content": "partial"}},
            {"type": "assistant.message", "data": {}},
            {
                "type": "session.warning",
                "data": {"warningType": "policy_blocked", "message": "blocked by policy"},
            },
            copilot_result(),
        )
    )
    assert decoded.output == "partial"
    assert decoded.error == ResultError("provider_error", "blocked by policy")


_UNKNOWN_ONLY = (
    "Copilot stream ended without a successful result event (only unknown events were received)"
)


@pytest.mark.parametrize(
    ("stream", "message"),
    [
        ("", _UNKNOWN_ONLY),
        (
            "{\n" + codex_stream(copilot_result()),
            (
                "invalid Copilot JSONL on line 1: "
                "expecting property name enclosed in double quotes (column 2)"
            ),
        ),
        (codex_stream({"type": "future.event"}), _UNKNOWN_ONLY),
        (
            codex_stream({"type": "assistant.message", "data": {}}, copilot_result()),
            "Copilot assistant.message event is malformed",
        ),
        (
            codex_stream({"type": "assistant.message", "data": []}, copilot_result()),
            "Copilot assistant.message event is malformed",
        ),
        (
            codex_stream(
                {
                    "type": "assistant.message_delta",
                    "agentId": 5,
                    "data": {"messageId": "one", "deltaContent": "answer"},
                },
                copilot_result(),
            ),
            "Copilot assistant.message_delta event is malformed",
        ),
        (
            codex_stream(
                {
                    "type": "assistant.message",
                    "data": {"messageId": "one", "content": "answer", "model": []},
                },
                copilot_result(),
            ),
            "Copilot assistant model is malformed",
        ),
        (
            codex_stream({**copilot_result(), "usage": {}}, copilot_result()),
            "Copilot result event is malformed",
        ),
        (
            codex_stream(copilot_result(exit_code=True), copilot_result()),
            "Copilot result event is malformed",
        ),
    ],
)
def test_copilot_rejects_malformed_truncated_and_unknown_only_streams(
    stream: str, message: str
) -> None:
    decoded = copilot.decode(stream)
    assert decoded.error == ResultError("protocol_error", message)


def test_copilot_root_session_error_is_a_provider_failure() -> None:
    decoded = copilot.decode(
        codex_stream(
            {"type": "assistant.message", "data": {"messageId": "one", "content": "partial"}},
            {"type": "session.error", "data": {"errorType": "fatal", "message": "quota exhausted"}},
            copilot_result(),
        )
    )
    assert decoded.output == "partial"
    assert decoded.error == ResultError("provider_error", "quota exhausted")


def test_copilot_first_provider_failure_wins() -> None:
    decoded = copilot.decode(
        codex_stream(
            {"type": "session.error", "data": {"errorType": "fatal", "message": "first failure"}},
            {
                "type": "session.warning",
                "data": {"warningType": "policy_blocked", "message": "second failure"},
            },
            copilot_result(),
        )
    )
    assert decoded.error == ResultError("provider_error", "first failure")


@pytest.mark.parametrize(
    ("event_type", "activity"),
    [
        ("assistant.reasoning", "reasoning"),
        ("assistant.reasoning_delta", "reasoning"),
        ("tool.execution_start", "tool"),
        ("tool.execution_complete", "tool"),
    ],
)
def test_copilot_reports_reasoning_and_tool_activity(event_type: str, activity: str) -> None:
    assert copilot.consumer().apply({"type": event_type, "data": {}}) == activity


def test_copilot_many_tiny_and_empty_deltas_share_one_logical_record() -> None:
    incremental = copilot.consumer(ConsumerLimits(event_bytes=1024, state_bytes=5000, records=2))
    events: list[dict[str, object]] = [
        {
            "type": "assistant.message_delta",
            "data": {"messageId": "one", "deltaContent": "x" if index % 2 else ""},
        }
        for index in range(4000)
    ]
    events.append(copilot_result())
    incremental.feed(codex_stream(*events).encode())
    decoded = incremental.finish()
    assert decoded.output == "x" * 2000
    assert decoded.error is None


def test_copilot_answer_join_separator_respects_state_byte_limit() -> None:
    incremental = copilot.consumer(ConsumerLimits(event_bytes=1024, state_bytes=5, records=3))
    incremental.feed(
        codex_stream(
            {"type": "assistant.message", "data": {"messageId": "a", "content": "aa"}}
        ).encode()
    )
    with pytest.raises(ConsumerFailure) as failure:
        incremental.feed(
            codex_stream(
                {"type": "assistant.message", "data": {"messageId": "b", "content": "b"}}
            ).encode()
        )
    assert failure.value.error == ResultError(
        "stdout_limit_exceeded", "agent retained output state exceeded 5 bytes"
    )


def test_copilot_tool_only_messages_add_no_blank_lines() -> None:
    tool_call = {"toolRequests": [{"name": "bash"}]}
    decoded = copilot.decode(
        codex_stream(
            {"type": "assistant.message", "data": {"messageId": "a", "content": "", **tool_call}},
            {"type": "assistant.message_delta", "data": {"messageId": "b", "deltaContent": ""}},
            {"type": "assistant.message", "data": {"messageId": "b", "content": "", **tool_call}},
            {"type": "assistant.message", "data": {"messageId": "c", "content": "Final answer"}},
            copilot_result(),
        )
    )
    assert decoded.output == "Final answer"


def test_copilot_reports_the_native_session_id() -> None:
    decoded = copilot.decode(
        codex_stream(
            {"type": "assistant.message", "data": {"messageId": "one", "content": "answer"}},
            copilot_result(),
        )
    )
    assert decoded.session_id == "session"
    assert decoded.output == "answer"
    assert decoded.error is None


def test_copilot_reports_the_session_on_its_failure_paths() -> None:
    unsuccessful = copilot.decode(
        codex_stream(
            {"type": "assistant.message", "data": {"messageId": "1", "content": "answer"}},
            copilot_result(exit_code=1),
        )
    )
    assert unsuccessful.error is not None
    assert unsuccessful.session_id == "session"

    truncated = copilot.decode(
        codex_stream({"type": "assistant.message", "data": {"messageId": "1", "content": "a"}})
    )
    assert truncated.error is not None
    assert truncated.session_id is None


@pytest.mark.parametrize("location", ["top", "data", "parent"])
@pytest.mark.parametrize(
    "event_type",
    ["assistant.message", "assistant.message_delta", "session.error", "session.warning"],
)
def test_copilot_subagent_records_cannot_override_root_success(
    location: str, event_type: str
) -> None:
    data: dict[str, object] = {
        "messageId": "child",
        "content": "child text",
        "deltaContent": "child delta",
        "model": "child-model",
        "errorType": "fatal",
        "message": "child failed",
        "warningType": "policy_blocked",
    }
    event: dict[str, object] = {"type": event_type, "data": data}
    if location == "top":
        event["agentId"] = "child"
    else:
        data["agentId" if location == "data" else "parentToolCallId"] = "child"
    decoded = copilot.decode(
        codex_stream(
            {
                "type": "assistant.message",
                "data": {"messageId": "root", "content": "root answer", "model": "root-model"},
            },
            event,
            copilot_result(),
        )
    )
    assert decoded.output == "root answer"
    assert decoded.reported_models == ("root-model",)
    assert decoded.error is None


def test_copilot_empty_subagent_markers_preserve_root_answer() -> None:
    decoded = copilot.decode(
        codex_stream(
            {
                "type": "assistant.message",
                "agentId": "",
                "data": {
                    "agentId": "",
                    "parentToolCallId": "",
                    "messageId": "root",
                    "content": "root answer",
                },
            },
            copilot_result(),
        )
    )
    assert decoded.output == "root answer"
    assert decoded.error is None


@pytest.mark.parametrize(
    "native_args", [("--max-ai-credits=5",), ("--max-ai-credits", "5")], ids=["joined", "spaced"]
)
def test_copilot_passes_the_native_credit_limit(native_args: tuple[str, ...]) -> None:
    options = Options(native_args=native_args)
    copilot.validate(resolved("copilot", options))
    argv = copilot.build(resolved("copilot", options), b"task").argv
    assert argv[-1 - len(native_args) : -1] == native_args


@pytest.mark.parametrize(
    "event_type",
    [
        "assistant.reasoning",
        "assistant.reasoning_delta",
        "tool.execution_start",
        "tool.execution_complete",
    ],
)
def test_copilot_recognizes_reasoning_and_tool_events(event_type: str) -> None:
    decoded = copilot.decode(codex_stream({"type": event_type}))
    assert decoded.error == ResultError(
        "protocol_error", "Copilot stream ended without a successful result event"
    )


def test_copilot_rejects_duplicate_result_event() -> None:
    decoded = copilot.decode(
        codex_stream(
            {"type": "assistant.message", "data": {"messageId": "1", "content": "answer"}},
            copilot_result(),
            copilot_result(),
        )
    )
    assert decoded.output == "answer"
    assert decoded.error == ResultError("protocol_error", "Copilot result event is malformed")
