import errno
import json
import os
import resource
import selectors
import signal
import subprocess
import sys
from contextlib import suppress
from types import SimpleNamespace
from typing import IO, cast

import pytest

from pratfall import workflow_supervisor as supervisor_module
from pratfall.models import WorkflowStep


def synthesized(status: str, exit_code: int, code: str, message: str) -> dict[str, object]:
    return {
        "schema_version": 1,
        "status": status,
        "exit_code": exit_code,
        "output": "",
        "duration_ms": 0,
        "usage": None,
        "cost_usd": None,
        "error": {"code": code, "message": message},
    }


def test_child_without_a_result_reports_its_exit_status() -> None:
    message = (
        "exited with status -9 without a valid result: Expecting value: line 1 column 1 (char 0)"
    )
    expected = synthesized("error", 1, "internal_error", message)
    assert supervisor_module._child_result(False, b"", -9, None).payload == expected


def test_signalled_child_without_a_result_is_interrupted() -> None:
    expected = synthesized("interrupted", 130, "interrupted", "interrupted by SIGINT (signal 2)")
    assert supervisor_module._child_result(False, b"", -2, signal.SIGINT).payload == expected


VALID_RESULT: dict[str, object] = {
    "schema_version": 1,
    "status": "success",
    "exit_code": 1,
    "output": "ok",
    "usage": None,
    "cost_usd": None,
    "error": None,
}


def child_stdout(**changes: object) -> bytes:
    return json.dumps(VALID_RESULT | changes).encode()


@pytest.mark.parametrize(
    ("stdout", "problem"),
    [
        (b"[]", "result is not a JSON object"),
        (b"5", "result is not a JSON object"),
        (b"[" * 100_000 + b"]" * 100_000, "result nesting is too deep"),
        (child_stdout(cost_usd=float("nan")), "nonfinite number NaN"),
        (child_stdout(exit_code=True), "field 'exit_code' is missing or has the wrong type"),
        (
            child_stdout(usage={"input_tokens": True}),
            "field 'usage' is missing or has the wrong type",
        ),
        (child_stdout(cost_usd=True), "field 'cost_usd' is missing or has the wrong type"),
    ],
)
def test_a_malformed_child_result_is_an_internal_error(stdout: bytes, problem: str) -> None:
    message = f"exited with status 1 without a valid result: {problem}"
    expected = synthesized("error", 1, "internal_error", message)
    assert supervisor_module._child_result(False, stdout, 1, None).payload == expected


@pytest.mark.parametrize(
    ("error", "code", "message"),
    [
        (
            PermissionError(errno.EACCES, "denied"),
            "executable_not_executable",
            "executable 'launcher' cannot be executed",
        ),
        (
            OSError(errno.EIO, "io"),
            "process_io_error",
            "cannot start workflow step 'launcher': [Errno 5] io",
        ),
        *(
            (
                OSError(number, "too many"),
                "process_io_error",
                (
                    "too many open files (limit 256); lower max_parallel or raise the limit with "
                    "ulimit -n"
                ),
            )
            for number in (errno.EMFILE, errno.ENFILE)
        ),
    ],
)
def test_spawn_errors_map_to_launch_codes(error: OSError, code: str, message: str) -> None:
    expected = synthesized(
        "error", 126 if code == "executable_not_executable" else 1, code, message
    )
    assert supervisor_module._spawn_failure(error, "launcher", 256).payload == expected


@pytest.mark.parametrize(
    ("soft", "hard", "per_process", "expected"),
    [
        (256, resource.RLIM_INFINITY, 245760, 245760),
        (256, 1024, 245760, 1024),
        (256, 1024, None, 1024),
        (256, resource.RLIM_INFINITY, None, None),
        (4096, 1024, None, None),
        (1024, 1024, None, None),
    ],
)
def test_open_file_target_is_the_lowest_finite_ceiling_above_the_soft_limit(
    soft: int, hard: int, per_process: int | None, expected: int | None
) -> None:
    assert supervisor_module._raised_open_files(soft, hard, per_process) == expected


@pytest.mark.skipif(sys.platform != "darwin", reason="kern.maxfilesperproc is macOS only")
def test_max_files_per_process_reads_the_macos_ceiling() -> None:
    ceiling = supervisor_module._max_files_per_process()
    assert isinstance(ceiling, int)
    assert ceiling > 0


def test_signal_to_a_vanished_child_group_is_not_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    def vanished(_group: int, _signum: int) -> None:
        raise ProcessLookupError

    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "killpg", vanished)
            assert supervisor_module._signal_child(process, signal.SIGTERM) is False
    finally:
        process.kill()
        process.wait()


def test_relay_drops_output_under_backpressure(monkeypatch: pytest.MonkeyPatch) -> None:
    read_end, write_end = os.pipe()
    os.set_blocking(write_end, False)
    with suppress(BlockingIOError):
        while True:
            os.write(write_end, b"x" * 65536)
    os.set_blocking(write_end, True)
    with os.fdopen(write_end, "w") as stream, os.fdopen(read_end, "rb") as reader:
        monkeypatch.setattr(sys, "stderr", stream)
        relay = supervisor_module._Relay()
        relay.write(b"dropped\n")
        assert relay.failed is False
        assert os.get_blocking(write_end) is True
        monkeypatch.undo()
        stream.close()
        assert set(reader.read()) == {ord("x")}


def test_relay_marks_failure_on_broken_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    read_end, write_end = os.pipe()
    os.close(read_end)
    with os.fdopen(write_end, "w") as stream:
        monkeypatch.setattr(sys, "stderr", stream)
        relay = supervisor_module._Relay()
        relay.write(b"lost\n")
        relay.write(b"ignored\n")
        monkeypatch.undo()
    assert relay.failed is True


def test_relay_ends_a_partially_written_line(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[bytes] = []

    def short_write(_descriptor: int, data: bytes) -> int:
        calls.append(data)
        if len(calls) == 1:
            return 3
        if len(calls) == 2:
            raise BlockingIOError
        return len(data)

    with monkeypatch.context() as patch:
        patch.setattr(os, "write", short_write)
        supervisor_module._write_available(2, b"abcdef\n")
    assert calls == [b"abcdef\n", b"def\n", b"\n"]


def test_relay_adds_no_newline_when_a_short_write_ends_on_a_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[bytes] = []

    def short_write(_descriptor: int, data: bytes) -> int:
        calls.append(data)
        if len(calls) == 1:
            return 4
        raise BlockingIOError

    with monkeypatch.context() as patch:
        patch.setattr(os, "write", short_write)
        supervisor_module._write_available(2, b"abc\ndef\n")
    assert calls == [b"abc\ndef\n", b"def\n"]


def relay_state(
    stream: IO[bytes], writes: list[bytes]
) -> tuple[supervisor_module._Supervision, supervisor_module._Child, selectors.SelectorKey]:
    process = SimpleNamespace(stdout=object(), stderr=stream)
    child = supervisor_module._Child(
        cast(WorkflowStep, None),
        None,
        (0, -1),
        b"[a] ",
        cast(subprocess.Popen[bytes], process),
        0.0,
    )
    selector = selectors.DefaultSelector()
    key = selector.register(stream, selectors.EVENT_READ, child)
    state = SimpleNamespace(selector=selector, relay=SimpleNamespace(write=writes.append))
    return cast(supervisor_module._Supervision, state), child, key


def test_a_read_that_would_block_leaves_the_stream_open() -> None:
    read_end, write_end = os.pipe()
    os.set_blocking(read_end, False)
    writes: list[bytes] = []
    with os.fdopen(read_end, "rb") as stream:
        state, child, key = relay_state(stream, writes)
        supervisor_module._read(state, key)
        assert (child.open_streams, stream.closed, writes) == (2, False, [])
        assert state.selector.get_key(stream).data is child
        state.selector.close()
    os.close(write_end)


def test_a_failed_read_ends_the_stream_and_flushes_its_partial_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_end, write_end = os.pipe()
    writes: list[bytes] = []

    def failing_read(_descriptor: int, _size: int) -> bytes:
        raise OSError(errno.EIO, "Input/output error")

    with os.fdopen(read_end, "rb") as stream:
        state, child, key = relay_state(stream, writes)
        child.line.extend(b"partial")
        with monkeypatch.context() as patch:
            patch.setattr(os, "read", failing_read)
            supervisor_module._read(state, key)
        assert (child.open_streams, stream.closed, writes) == (1, True, [b"[a] partial\n"])
        assert state.selector.get_map() == {}
        state.selector.close()
    os.close(write_end)


def test_a_signal_for_a_child_that_already_exited_is_not_reported_as_its_interruption() -> None:
    process = subprocess.Popen([sys.executable, "-c", "pass"], stdout=subprocess.DEVNULL)
    process.wait()
    child = supervisor_module._Child(cast(WorkflowStep, None), None, (0, -1), b"[a] ", process, 0.0)
    state = cast(supervisor_module._Supervision, SimpleNamespace(signals=[signal.SIGINT]))
    supervisor_module._forward(state, child)
    message = (
        "exited with status 0 without a valid result: Expecting value: line 1 column 1 (char 0)"
    )
    expected = synthesized("error", 1, "internal_error", message)
    assert (child.signalled, child.forwarded) == (False, 1)
    assert supervisor_module._outcome_of(state, child, expired=False).payload == expected
