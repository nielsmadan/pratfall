import signal
from dataclasses import replace

import pytest

from pratfall.catalog import BY_NAME
from pratfall.fences import extract_code
from pratfall.models import (
    DecodedOutput,
    Options,
    RawCapture,
    ResolvedProfile,
    ResultError,
    Usage,
)
from pratfall.notify import format_duration
from pratfall.output import normalize, result_dict
from pratfall.runner import ProcessResult

RESOLVED = ResolvedProfile(
    BY_NAME["codex"], "profile", ("codex",), Options(model="model", timeout=10)
)


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("before\n```python\nprint('hello')\n```\nafter", "print('hello')\n"),
        ("~~~text\n  indented\n\talso indented\n~~~", "  indented\n\talso indented\n"),
        (" ```\none\n ```", "one\n"),
        ("  ```\ntwo\n  ```", "two\n"),
        ("   ```\nthree\n   ```", "three\n"),
        ("```\nbody\n````` \t\n", "body\n"),
        ("~~~~`info`\nbody\n~~~~~\t", "body\n"),
        ("```\n```", ""),
        ("```\n\n```", "\n"),
        ("```\nfirst\n```\n~~~\nsecond\n~~~", "first\n"),
        ("```\r\n  π 🐍\r\n\r\n```\r\n", "  π 🐍\r\n\r\n"),
        ("```\rbody\r```", "body\r"),
        ("```\nbody\r\nmore\r```", "body\r\nmore\r"),
        ("```\nbody\u2028```\u2029\n```", "body\u2028```\u2029\n"),
        ("```bad`info\n~~~\nvalid\n~~~", "valid\n"),
        (
            "````\n```\n~~~\n```` closing text\n    ````\n\t````\n````\u00a0\n````",
            "```\n~~~\n```` closing text\n    ````\n\t````\n````\u00a0\n",
        ),
    ],
)
def test_extract_code_preserves_first_fenced_body(answer: str, expected: str) -> None:
    assert extract_code(answer) == expected


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "ordinary answer\n",
        "```",
        "```python\nunclosed",
        "````\nfirst unclosed\n~~~\nother complete block\n~~~\n",
        "    ```\nnot a fence\n    ```",
        "\t~~~\nnot a fence\n\t~~~",
        "``\nshort\n``",
        "~~\nshort\n~~",
        "prefix ```\ninline\nend ```",
        "```bad`info\ninvalid\n```bad`info",
        "```\nwrong character\n~~~",
        "````\nshort closing\n```",
        "```\nclosing info\n``` python",
        "before\u2028```\nnot an opening\nend",
    ],
)
def test_extract_code_returns_original_without_complete_first_block(answer: str) -> None:
    assert extract_code(answer) == answer


def process(
    native: int | None = 0,
    error: ResultError | None = None,
    *,
    timeout: bool = False,
    interrupted: int | None = None,
) -> ProcessResult:
    return ProcessResult(RawCapture(), b"", native, 42, error, timeout, interrupted)


@pytest.mark.parametrize(
    ("ran", "status"),
    [
        (process(), "success"),
        (process(3), "error"),
        (process(None, timeout=True), "timeout"),
        (process(None, interrupted=signal.SIGINT), "interrupted"),
    ],
)
def test_output_drops_every_trailing_line_break_and_keeps_the_rest(
    ran: ProcessResult, status: str
) -> None:
    decoded = DecodedOutput(output="\n  first\r\n\nsecond \t\r\n\n\r")
    result = normalize(RESOLVED, ran, decoded)
    assert result.status == status
    assert result.output == "\n  first\r\n\nsecond \t"


def test_runner_failure_outranks_native_and_decoder_failures() -> None:
    runner_error = ResultError("stdout_limit_exceeded", "too much")
    decoded = DecodedOutput(
        output="safe partial",
        usage=Usage(input_tokens=1),
        reported_models=("native-a", "native-b"),
        cost_usd=0,
        error=ResultError("provider_error", "provider"),
    )
    result = normalize(RESOLVED, process(9, runner_error), decoded)
    assert result.status == "error"
    assert result.exit_code == 1
    assert result.native_exit_code == 9
    assert result.output == "safe partial"
    assert result.reported_models == ("native-a", "native-b")
    assert result.cost_usd == 0
    assert result.error == replace(runner_error, summary=f"{runner_error.message} after 42ms")


def test_native_nonzero_outranks_protocol_failure() -> None:
    result = normalize(
        RESOLVED,
        process(23),
        DecodedOutput(error=ResultError("protocol_error", "truncated")),
    )
    assert result.exit_code == 23
    assert result.error is not None
    assert result.error.code == "native_exit"


@pytest.mark.parametrize(
    ("native", "expected"),
    [
        (1, 1),
        (3, 3),
        (125, 125),
        (127, 1),
        (2, 1),
        (124, 1),
        (126, 1),
        (128, 1),
        (130, 1),
        (255, 1),
    ],
)
def test_native_exit_maps_reserved_statuses_to_one(native: int, expected: int) -> None:
    result = normalize(RESOLVED, process(native), DecodedOutput())
    assert result.exit_code == expected
    assert result.native_exit_code == native
    assert result.error == ResultError(
        "native_exit",
        f"Codex exited with status {native}",
        f"Codex exited with status {native} after 42ms",
    )


@pytest.mark.parametrize(
    ("duration_ms", "text"),
    [
        (0, "0ms"),
        (41, "41ms"),
        (999, "999ms"),
        (1050, "1.1s"),
        (1053, "1.1s"),
        (1150, "1.2s"),
        (14_500, "14.5s"),
        (59_949, "59.9s"),
        (59_950, "1m 0s"),
        (65_000, "1m 5s"),
        (89_500, "1m 30s"),
        (90_500, "1m 31s"),
        (252_000, "4m 12s"),
        (600_000, "10m 0s"),
        (3_725_000, "1h 2m 5s"),
    ],
)
def test_durations_read_as_milliseconds_seconds_or_minutes(duration_ms: int, text: str) -> None:
    assert format_duration(duration_ms) == text


def test_a_runner_timeout_names_the_agent_and_its_closing_line_has_no_duration() -> None:
    error = ResultError("timeout", "agent exceeded the 1 second timeout")
    result = normalize(RESOLVED, process(None, error, timeout=True), DecodedOutput())
    assert result.error == ResultError("timeout", "Codex exceeded the 1 second timeout")


def test_an_adapter_reported_timeout_closing_line_names_the_agent_without_a_duration() -> None:
    decoded = DecodedOutput(error=ResultError("timeout", "Request timed out"), timed_out=True)
    result = normalize(RESOLVED, process(0), decoded)
    assert result.error == ResultError(
        "timeout", "Request timed out", "Codex reported a timeout; Request timed out"
    )


def test_an_interrupted_closing_line_carries_the_duration() -> None:
    error = ResultError("interrupted", "interrupted by SIGINT (signal 2)")
    result = normalize(
        RESOLVED, process(-signal.SIGINT, error, interrupted=signal.SIGINT), DecodedOutput()
    )
    assert result.error == ResultError(
        "interrupted",
        "interrupted by SIGINT (signal 2)",
        "interrupted by SIGINT (signal 2) after 42ms",
    )


@pytest.mark.parametrize(
    ("decoded", "summary"),
    [
        (
            DecodedOutput(error=ResultError("provider_error", "reported a failed run")),
            "Codex reported an error after 42ms; reported a failed run",
        ),
        (
            DecodedOutput(error=ResultError("provider_error", "x" * 4097)),
            f"Codex reported an error after 42ms; {'x' * 4096} [diagnostic truncated]",
        ),
        (
            DecodedOutput(error=ResultError("protocol_error", "Codex stream ended early")),
            "Codex stream ended early after 42ms",
        ),
    ],
)
def test_a_failure_the_agent_reported_carries_the_duration_on_its_closing_line(
    decoded: DecodedOutput, summary: str
) -> None:
    error = normalize(RESOLVED, process(0), decoded).error
    assert error is not None
    assert error.summary == summary


def test_an_agent_that_never_started_has_no_duration_on_its_closing_line() -> None:
    error = ResultError("process_io_error", "cannot start executable 'codexwrap': No such file")
    result = normalize(RESOLVED, process(None, error), DecodedOutput())
    assert result.error == error


def test_provider_timeout_maps_to_124_even_with_native_nonzero() -> None:
    error = ResultError("timeout", "provider timeout")
    result = normalize(RESOLVED, process(2), DecodedOutput(error=error, timed_out=True))
    assert result.status == "timeout"
    assert result.exit_code == 124
    assert result.native_exit_code == 2


def test_process_io_failure_outranks_decoded_provider_timeout() -> None:
    io_error = ResultError("stderr_limit_exceeded", "too much stderr")
    provider_timeout = ResultError("timeout", "provider timeout")
    result = normalize(
        RESOLVED,
        process(2, io_error),
        DecodedOutput(error=provider_timeout, timed_out=True),
    )
    assert result.status == "error"
    assert result.exit_code == 1
    assert result.error == replace(io_error, summary="too much stderr after 42ms")


def test_cancellation_outranks_timeout() -> None:
    error = ResultError("interrupted", "signal")
    result = normalize(
        RESOLVED,
        process(-signal.SIGKILL, error, timeout=True, interrupted=signal.SIGTERM),
        DecodedOutput(timed_out=True),
    )
    assert result.status == "interrupted"
    assert result.exit_code == 128 + signal.SIGTERM


@pytest.mark.parametrize(
    ("native", "interrupted", "status", "exit_code", "native_signal", "message"),
    [
        (-signal.SIGSEGV, None, "error", 139, "SIGSEGV", "Codex died from SIGSEGV (signal 11)"),
        (-200, None, "error", 328, None, "Codex died from signal 200"),
        (-signal.SIGTERM, signal.SIGINT, "interrupted", 130, "SIGTERM", "interrupted"),
        (3, None, "error", 3, None, "Codex exited with status 3"),
    ],
)
def test_native_signal_names_the_signal_and_leaves_no_negative_exit_code(
    native: int,
    interrupted: int | None,
    status: str,
    exit_code: int,
    native_signal: str | None,
    message: str,
) -> None:
    error = None if interrupted is None else ResultError("interrupted", "interrupted")
    result = normalize(RESOLVED, process(native, error, interrupted=interrupted), DecodedOutput())
    payload = result_dict(result)
    assert (payload["status"], payload["exit_code"]) == (status, exit_code)
    assert (payload["native_exit_code"], payload["native_signal"]) == (
        None if native < 0 else native,
        native_signal,
    )
    assert result.error is not None
    assert result.error.message == message


def test_native_signal_and_success_json_shape() -> None:
    killed = normalize(RESOLVED, process(-signal.SIGKILL), DecodedOutput())
    assert (killed.status, killed.exit_code) == ("error", 128 + signal.SIGKILL)
    assert (killed.native_exit_code, killed.native_signal) == (None, "SIGKILL")
    assert killed.error == ResultError(
        "native_signal",
        "Codex died from SIGKILL (signal 9)",
        "Codex died from SIGKILL (signal 9) after 42ms",
    )
    success = normalize(
        RESOLVED,
        process(),
        DecodedOutput(output="answer", usage=Usage(output_tokens=2)),
    )
    assert result_dict(success) == {
        "schema_version": 1,
        "agent": "codex",
        "profile": "profile",
        "model": "model",
        "reported_models": None,
        "cost_usd": None,
        "structured_output": None,
        "status": "success",
        "output": "answer",
        "exit_code": 0,
        "native_exit_code": 0,
        "native_signal": None,
        "native_session_id": None,
        "duration_ms": 42,
        "usage": {
            "input_tokens": None,
            "cached_input_tokens": None,
            "cache_write_input_tokens": None,
            "output_tokens": 2,
            "reasoning_output_tokens": None,
        },
        "error": None,
    }


def test_envelope_reports_the_session_the_agent_named() -> None:
    result = normalize(RESOLVED, process(), DecodedOutput(output="answer", session_id="abc123"))
    assert result_dict(result)["native_session_id"] == "abc123"


@pytest.mark.parametrize("native", [1, 23])
def test_native_failure_retains_provider_diagnostic(native: int) -> None:
    result = normalize(
        RESOLVED,
        process(native),
        DecodedOutput(error=ResultError("provider_error", "Missing API key.")),
    )
    assert result.exit_code == native
    assert result.error == ResultError(
        "native_exit",
        f"Codex exited with status {native}\nMissing API key.",
        f"Codex exited with status {native} after 42ms; Missing API key.",
    )


def test_native_failure_includes_bounded_stderr() -> None:
    native = ProcessResult(RawCapture(), b"x" * 5000, 1, 42)
    result = normalize(RESOLVED, native, DecodedOutput())
    assert result.error == ResultError(
        "native_exit",
        "Codex exited with status 1\n" + "x" * 4096 + "\n[diagnostic truncated]",
        "Codex exited with status 1 after 42ms",
    )


@pytest.mark.parametrize(
    ("provider", "expected"),
    [
        ("Provider reported a failed run.", "401 Unauthorized\nProvider reported a failed run."),
        ("401 Unauthorized", "401 Unauthorized"),
    ],
)
def test_native_failure_retains_stderr_alongside_provider_error(
    provider: str, expected: str
) -> None:
    native = ProcessResult(RawCapture(), b"401 Unauthorized\n", 1, 42)
    result = normalize(
        RESOLVED, native, DecodedOutput(error=ResultError("provider_error", provider))
    )
    assert result.error == ResultError(
        "native_exit",
        "Codex exited with status 1\n" + expected,
        f"Codex exited with status 1 after 42ms; {provider}",
    )


def test_combined_native_diagnostics_are_bounded() -> None:
    native = ProcessResult(RawCapture(), b"x" * 3000, 1, 42)
    result = normalize(
        RESOLVED, native, DecodedOutput(error=ResultError("provider_error", "y" * 3000))
    )
    assert result.error == ResultError(
        "native_exit",
        "Codex exited with status 1\n"
        + "x" * 3000
        + "\n"
        + "y" * 1095
        + "\n[diagnostic truncated]",
        "Codex exited with status 1 after 42ms; " + "y" * 3000,
    )


def test_the_closing_line_bounds_the_provider_failure_it_appends() -> None:
    native = ProcessResult(RawCapture(), b"", 1, 42)
    result = normalize(
        RESOLVED, native, DecodedOutput(error=ResultError("provider_error", "y" * 5000))
    )
    assert result.error is not None
    assert result.error.summary == (
        "Codex exited with status 1 after 42ms; " + "y" * 4096 + " [diagnostic truncated]"
    )


def test_estimated_cost_is_nulled_only_when_provider_is_set() -> None:
    decoded = DecodedOutput(output="ok", cost_usd=0.05)
    with_provider = replace(RESOLVED, options=replace(RESOLVED.options, provider="openrouter"))
    assert normalize(RESOLVED, process(), decoded, estimated_cost=True).cost_usd == 0.05
    assert normalize(with_provider, process(), decoded, estimated_cost=True).cost_usd is None
    assert normalize(with_provider, process(), decoded, estimated_cost=False).cost_usd == 0.05
