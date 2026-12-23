import errno
import json
import os
import resource
import selectors
import signal
import subprocess
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from typing import IO, cast

import pytest

from pratfall import workflow_supervisor as supervisor_module
from pratfall.errors import PratError
from pratfall.limits import workflow_spec_bytes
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
    message = "died from SIGKILL (signal 9) without a valid result"
    expected = synthesized("error", 1, "internal_error", message)
    assert supervisor_module._child_result(False, b"", -9, None).payload == expected


def test_child_with_positive_exit_and_no_result_reports_parse_error() -> None:
    message = (
        "exited with status 1 without a valid result: Expecting value: line 1 column 1 (char 0)"
    )
    expected = synthesized("error", 1, "internal_error", message)
    assert supervisor_module._child_result(False, b"", 1, None).payload == expected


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
        (
            b'{"status":"success","exit_code":1,"output":"\\ud800","usage":null,"cost_usd":null,"error":null}',
            "field 'output' is missing or has the wrong type",
        ),
        (
            b'{"status":"error","exit_code":1,"output":"","usage":null,"cost_usd":null,"error":{"code":"internal_error","message":"\\ud800"}}',
            "field 'error' is missing or has the wrong type",
        ),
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
            OSError(errno.EIO, "Input/output error"),
            "process_io_error",
            "cannot start executable 'launcher': input/output error",
        ),
        (
            FileNotFoundError(errno.ENOENT, "No such file or directory", "/missing/cwd"),
            "process_io_error",
            "cannot enter working directory '/missing/cwd': no such file or directory",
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
    assert (
        supervisor_module._spawn_failure(error, "launcher", Path("/missing/cwd"), 256).payload
        == expected
    )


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


def test_relay_holds_output_under_backpressure_until_the_final_flush(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_end, write_end = os.pipe()
    os.set_blocking(write_end, False)
    with suppress(BlockingIOError):
        while True:
            os.write(write_end, b"x" * 65536)
    os.set_blocking(write_end, True)
    with os.fdopen(write_end, "w") as stream, os.fdopen(read_end, "rb") as reader:
        monkeypatch.setattr(sys, "stderr", stream)
        relay = supervisor_module._Relay()
        relay.write(b"held\n")
        assert relay.failed is False
        assert os.get_blocking(write_end) is True
        os.set_blocking(read_end, False)
        with suppress(BlockingIOError):
            while reader.read(65536):
                pass
        os.set_blocking(read_end, True)
        relay.finish()
        monkeypatch.undo()
        stream.close()
        assert reader.read() == b"held\n"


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


def scripted_writes(
    monkeypatch: pytest.MonkeyPatch, amounts: list[int]
) -> list[tuple[bytes, bool]]:
    writes: list[tuple[bytes, bool]] = []

    def write(_descriptor: int, data: bytes | bytearray, deadline: float | None = None) -> int:
        amount = amounts.pop(0) if amounts else len(data)
        writes.append((bytes(data[:amount]), deadline is not None))
        return amount

    monkeypatch.setattr(supervisor_module, "write_nonblocking", write)
    return writes


def test_relay_final_flush_ends_a_cut_line_before_the_truncation_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writes = scripted_writes(monkeypatch, [3, 0])
    relay = supervisor_module._Relay()
    relay.write(b"abcdef\n")
    relay.finish()
    assert writes == [
        (b"abc", False),
        (b"", True),
        (b"\nprat: stderr output truncated; the reader did not keep up\n", True),
    ]


def test_relay_final_flush_adds_no_newline_when_the_cut_ends_on_a_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writes = scripted_writes(monkeypatch, [4, 0])
    relay = supervisor_module._Relay()
    relay.write(b"abc\ndef\n")
    relay.finish()
    assert writes == [
        (b"abc\n", False),
        (b"", True),
        (b"prat: stderr output truncated; the reader did not keep up\n", True),
    ]


def test_relay_final_flush_writes_held_lines_within_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writes = scripted_writes(monkeypatch, [0, 0, 0])
    relay = supervisor_module._Relay()
    relay.write(b"one\n")
    relay.write(b"two\n")
    relay.finish()
    assert writes == [(b"", False), (b"", False), (b"", False), (b"one\ntwo\n", True)]


def test_relay_drops_lines_beyond_the_hold_limit_and_notes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(supervisor_module, "STDERR_BYTES", 8)
    writes = scripted_writes(monkeypatch, [0, 0, 0, 0, 0])
    relay = supervisor_module._Relay()
    relay.write(b"one\n")
    relay.write(b"two\n")
    relay.write(b"three\n")
    relay.finish()
    assert writes[-2:] == [
        (b"one\ntwo\n", True),
        (b"prat: stderr output truncated; the reader did not keep up\n", True),
    ]


def test_relay_sends_held_lines_on_flush(monkeypatch: pytest.MonkeyPatch) -> None:
    writes = scripted_writes(monkeypatch, [0])
    relay = supervisor_module._Relay()
    relay.write(b"one\n")
    relay.flush()
    assert writes == [(b"", False), (b"one\n", False)]


def test_relay_sends_held_lines_before_checking_the_hold_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(supervisor_module, "STDERR_BYTES", 4)
    writes = scripted_writes(monkeypatch, [0])
    relay = supervisor_module._Relay()
    relay.write(b"one\n")
    relay.write(b"two\n")
    assert (writes, relay.dropped) == ([(b"", False), (b"one\n", False), (b"two\n", False)], False)


def test_each_tick_sends_held_relay_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    writes = scripted_writes(monkeypatch, [0])
    relay = supervisor_module._Relay()
    relay.write(b"one\n")
    with selectors.DefaultSelector() as selector:
        state = SimpleNamespace(selector=selector, running={}, relay=relay)
        supervisor_module._tick(cast(supervisor_module._Supervision, state))
    assert writes == [(b"", False), (b"one\n", False)]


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


def test_spawn_rejects_oversized_spec_before_launching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launched = False

    def fail_popen(*_args: object, **_kwargs: object) -> subprocess.Popen[bytes]:
        nonlocal launched
        launched = True
        raise AssertionError("Popen should not be called")

    monkeypatch.setattr(subprocess, "Popen", fail_popen)
    prompt_limit = 16
    limit = workflow_spec_bytes(prompt_limit)
    spec = {"version": 1, "input": "x" * (limit + 1)}
    with pytest.raises(
        PratError, match=f"workflow step spec exceeds the {limit} byte limit"
    ) as info:
        supervisor_module._spawn(("launcher",), spec, tmp_path, prompt_limit, 256)
    assert info.value.code == "invalid_arguments"
    assert launched is False


def test_spawn_encodes_spec_as_ascii_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[bytes] = []

    def fake_popen(*_args: object, stdin: IO[bytes], **_kwargs: object) -> subprocess.Popen[bytes]:
        captured.append(stdin.read())
        return cast("subprocess.Popen[bytes]", SimpleNamespace())

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    supervisor_module._spawn(("launcher",), {"input": "caf\u00e9"}, tmp_path, 1024, 256)
    assert captured == [b'{"input": "caf\\u00e9"}']


def test_spawn_maps_temporary_file_errors_to_process_io_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_temp() -> IO[bytes]:
        raise FileNotFoundError(errno.ENOENT, "No such file or directory", "/missing/tmp")

    monkeypatch.setattr(tempfile, "TemporaryFile", failing_temp)
    with pytest.raises(PratError, match="cannot create workflow step spec") as info:
        supervisor_module._spawn(("launcher",), {"version": 1}, tmp_path, 1024, 256)
    assert info.value.code == "process_io_error"


def test_outcome_of_releases_collected_bytes_on_expiry_and_synthesized_errors() -> None:
    step = WorkflowStep(name="a", selector="agent", after=())
    process = cast(subprocess.Popen[bytes], SimpleNamespace(returncode=1))
    expired_child = supervisor_module._Child(
        step, None, (0, -1), b"[a] ", process, 0.0, stdout=bytearray(b"partial")
    )
    state = cast(
        supervisor_module._Supervision,
        SimpleNamespace(
            signals=[],
            collected=len(expired_child.stdout),
            prepared=SimpleNamespace(timeouts={"a": 10.0}),
        ),
    )
    result = supervisor_module._outcome_of(state, expired_child, expired=True)
    assert result.status == "timeout"
    assert state.collected == 0

    bad_child = supervisor_module._Child(
        step, None, (0, -1), b"[a] ", process, 0.0, stdout=bytearray(b"not json")
    )
    state.collected = len(bad_child.stdout)
    bad_result = supervisor_module._outcome_of(state, bad_child, expired=False)
    assert bad_result.status == "error"
    assert state.collected == 0

    good_stdout = child_stdout()
    good_child = supervisor_module._Child(
        step, None, (0, -1), b"[a] ", process, 0.0, stdout=bytearray(good_stdout)
    )
    state.collected = len(good_stdout)
    good_result = supervisor_module._outcome_of(state, good_child, expired=False)
    assert good_result.status == "success"
    assert state.collected == len(good_stdout)
