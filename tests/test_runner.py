import errno
import fcntl
import io
import itertools
import os
import selectors
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

import pytest

import pratfall.runner as runner_module
from pratfall.adapters import codex
from pratfall.consumer import ConsumerLimits
from pratfall.limits import STDERR_BYTES, STDOUT_BYTES
from pratfall.models import (
    NO_TIMEOUT,
    Activity,
    ConsumedCapture,
    DecodedOutput,
    Invocation,
    RawCapture,
    ResultError,
)
from pratfall.runner import ProcessResult, RunLimits, executable_problem, raw_stdout, run


def consumed(result: ProcessResult) -> DecodedOutput:
    capture = result.capture
    assert isinstance(capture, ConsumedCapture)
    return capture.decoded


def test_cleanup_rechecks_group_after_transient_probe_permission_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signals: list[int] = []

    def killpg(group: int, chosen: int) -> None:
        assert group == 123
        signals.append(chosen)
        if chosen == 0:
            if signals.count(0) == 1:
                raise PermissionError(1, "Operation not permitted")
            raise ProcessLookupError

    monkeypatch.setattr(os, "killpg", killpg)
    assert runner_module.cleanup_process_group(123) is None
    assert signals == [signal.SIGTERM, 0, 0, 0]


def test_cleanup_reports_persistent_probe_permission_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signals: list[int] = []

    def killpg(group: int, chosen: int) -> None:
        assert group == 123
        signals.append(chosen)
        if chosen == 0:
            raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "killpg", killpg)
    no_grace = RunLimits(terminate_grace=0, final_drain_grace=0)
    assert runner_module.cleanup_process_group(123, no_grace) == (
        "could not verify owned process-group cleanup before the deadline"
    )
    assert signals == [signal.SIGTERM, 0, signal.SIGKILL, 0]


@pytest.mark.parametrize("denied", [signal.SIGTERM, signal.SIGKILL])
def test_cleanup_preserves_signal_permission_failure(
    monkeypatch: pytest.MonkeyPatch, denied: signal.Signals
) -> None:
    signals: list[int] = []

    def killpg(group: int, chosen: int) -> None:
        assert group == 123
        signals.append(chosen)
        if chosen in (0, denied):
            raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "killpg", killpg)
    limits = RunLimits(terminate_grace=0)
    assert runner_module.cleanup_process_group(123, limits) == "operation not permitted"
    assert signals == (
        [signal.SIGTERM] if denied == signal.SIGTERM else [signal.SIGTERM, 0, signal.SIGKILL]
    )


@pytest.mark.parametrize(
    ("denied_signal", "persistent_probe", "cleanup_error"),
    [
        (None, False, None),
        (None, True, "could not verify owned process-group cleanup before the deadline"),
        (signal.SIGTERM, False, "operation not permitted"),
        (signal.SIGKILL, False, "operation not permitted"),
    ],
)
def test_timeout_verifies_cleanup_after_parent_exits_and_pipes_close(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    denied_signal: signal.Signals | None,
    persistent_probe: bool,
    cleanup_error: str | None,
) -> None:
    signals: list[int] = []
    lock_path = tmp_path / "agent.lock"
    pending = tmp_path / "agent.pending"
    ready = tmp_path / "agent.ready"
    code = (
        "import fcntl,os;"
        f"lock=open({str(lock_path)!r},'wb');fcntl.flock(lock,fcntl.LOCK_EX);"
        f"open({str(pending)!r},'w').write(str(os.getpid()));"
        f"os.replace({str(pending)!r},{str(ready)!r})"
    )
    offset = [0.0]
    resumed: list[float] = []

    def await_exit_then_expire(_elapsed: int, activity: Activity) -> None:
        if activity != "starting":
            return
        wait_for_file(ready)
        assert_process_terminated(int(ready.read_text()), lock_path)
        offset[0] = 5.0
        resumed.append(time.monotonic())

    def killpg(_group: int, chosen: int) -> None:
        signals.append(chosen)
        if chosen == denied_signal:
            raise PermissionError(1, "Operation not permitted")
        if chosen == 0:
            if persistent_probe or signals.count(0) == 1:
                raise PermissionError(1, "Operation not permitted")
            raise ProcessLookupError

    monkeypatch.setattr(
        runner_module, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + offset[0])
    )
    monkeypatch.setattr(os, "killpg", killpg)
    limits = RunLimits(terminate_grace=0, final_drain_grace=0.15)
    result = run(python(code), tmp_path, 5, limits=limits, progress=await_exit_then_expire)
    finished = time.monotonic()

    message = "agent exceeded the 5 second timeout"
    if cleanup_error is not None:
        message += f"; process-group cleanup failed: {cleanup_error}"
    assert result.error == ResultError("timeout", message)
    assert result.timed_out is True
    assert result.native_exit_code == 0
    assert finished - resumed[0] < 1.0
    assert signals[0] == signal.SIGTERM
    assert signal.SIGKILL in signals
    if denied_signal is None and not persistent_probe:
        assert signals.count(0) == 2
    if persistent_probe:
        assert signals.count(0) >= 1


def python(code: str, stdin: bytes = b"") -> Invocation:
    return Invocation((sys.executable, "-c", code), stdin)


def wait_for_file(path: Path) -> None:
    deadline = time.monotonic() + 10
    while not path.exists():
        if time.monotonic() >= deadline:
            pytest.fail(f"fake agent did not write {path.name}")
        time.sleep(0.01)


def starts_after(ready: Path, resumed: list[float]) -> Callable[[int, Activity], None]:
    def await_ready(_elapsed: int, activity: Activity) -> None:
        if activity == "starting":
            wait_for_file(ready)
            resumed.append(time.monotonic())

    return await_ready


def assert_process_terminated(pid: int, lock_path: Path) -> None:
    deadline = time.monotonic() + 2
    with lock_path.open("a+b") as stream:
        while time.monotonic() < deadline:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                time.sleep(0.05)
                continue
            fcntl.flock(stream, fcntl.LOCK_UN)
            return
    pytest.fail(f"descendant {pid} still holds its process-lifetime lock")


def test_runner_drains_large_stdout_and_stderr_concurrently(tmp_path: Path) -> None:
    size = 1024 * 1024
    code = (
        "import os,threading;"
        f"a=threading.Thread(target=lambda:os.write(1,b'a'*{size}));"
        f"b=threading.Thread(target=lambda:os.write(2,b'b'*{size}));"
        "a.start();b.start();a.join();b.join()"
    )
    result = run(python(code), tmp_path, 5)
    assert result.error is None
    assert result.native_exit_code == 0
    assert result.capture == RawCapture(b"a" * size)
    assert result.stderr == b"b" * size


def test_runner_uses_bounded_file_for_large_stdin(tmp_path: Path) -> None:
    prompt = b"p" * (1024 * 1024)
    result = run(python("import sys;print(len(sys.stdin.buffer.read()))", prompt), tmp_path, 5)
    assert result.error is None
    assert result.capture == RawCapture(b"1048576\n")


@pytest.mark.parametrize(
    ("fd", "limit", "code"),
    [
        ("stdout", STDOUT_BYTES, "import os;os.write(1,b'x'*(8*1024*1024+1))"),
        ("stderr", STDERR_BYTES, "import os;os.write(2,b'x'*(2*1024*1024+1))"),
    ],
)
def test_output_bounds_fail_and_stop_child(tmp_path: Path, fd: str, limit: int, code: str) -> None:
    result = run(python(code), tmp_path, 5)
    assert result.error is not None
    assert result.error.code == f"{fd}_limit_exceeded"
    captured = raw_stdout(result.capture) if fd == "stdout" else result.stderr
    assert len(captured) == limit
    assert result.duration_ms < 4_000


def test_runner_accepts_explicit_capture_bounds_without_changing_defaults(tmp_path: Path) -> None:
    limited = run(
        python("import os;os.write(1,b'12345')"),
        tmp_path,
        5,
        limits=RunLimits(stdout=4, stderr=7),
    )
    assert limited.capture == RawCapture(b"1234")
    assert limited.error is not None
    assert limited.error.code == "stdout_limit_exceeded"
    ordinary = run(python("import os;os.write(1,b'12345')"), tmp_path, 5)
    assert ordinary.capture == RawCapture(b"12345")
    assert ordinary.error is None


def test_runner_preserves_failing_native_exit_and_output(tmp_path: Path) -> None:
    result = run(
        python("import os,sys;os.write(1,b'out');os.write(2,b'err');sys.exit(17)"),
        tmp_path,
        5,
    )
    assert result.error is None
    assert result.native_exit_code == 17
    assert result.capture == RawCapture(b"out")
    assert result.stderr == b"err"


def test_missing_and_nonexecutable_commands_are_distinguished(tmp_path: Path) -> None:
    missing = run(Invocation((str(tmp_path / "missing"),), b""), tmp_path, 1)
    assert missing.error is not None
    assert missing.error.code == "executable_not_found"
    file = tmp_path / "file"
    file.write_text("plain text", encoding="utf-8")
    blocked = run(Invocation((str(file),), b""), tmp_path, 1)
    assert blocked.error is not None
    assert blocked.error.code == "executable_not_executable"


def test_a_runnable_file_that_cannot_start_reports_the_os_reason(tmp_path: Path) -> None:
    wrapper = tmp_path / "wrap.sh"
    wrapper.write_text("#!/nonexistent/interpreter\n", encoding="utf-8")
    wrapper.chmod(0o755)
    result = run(Invocation((str(wrapper),), b""), tmp_path, 1)
    assert result.error == ResultError(
        "process_io_error", f"cannot start executable {str(wrapper)!r}: no such file or directory"
    )


def test_a_runnable_file_without_a_shebang_reports_the_exec_format_error(
    tmp_path: Path,
) -> None:
    script = tmp_path / "agent"
    script.write_text("echo hi\n", encoding="utf-8")
    script.chmod(0o755)
    result = run(Invocation((str(script),), b""), tmp_path, 1)
    assert result.error == ResultError(
        "process_io_error", f"cannot start executable {str(script)!r}: exec format error"
    )


def test_a_command_line_too_long_for_the_system_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def too_long(argv: tuple[str, ...], **_options: object) -> None:
        raise OSError(errno.E2BIG, "Argument list too long", argv[0])

    monkeypatch.setattr(subprocess, "Popen", too_long)
    result = run(Invocation(("gemini", "--prompt=x"), b""), tmp_path, 1)
    assert result.error == ResultError(
        "process_io_error", "the command line for 'gemini' is too long for the system (E2BIG)"
    )


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_an_unsearchable_working_directory_is_named_instead_of_the_executable(
    tmp_path: Path,
) -> None:
    closed = tmp_path / "closed"
    closed.mkdir(mode=0o000)
    try:
        result = run(Invocation(("/bin/echo", "hi"), b""), closed, 1)
    finally:
        closed.chmod(0o755)
    assert result.error == ResultError(
        "process_io_error", f"cannot enter working directory {str(closed)!r}: permission denied"
    )


def test_a_full_disk_while_writing_the_input_names_the_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FullFile(io.BytesIO):
        def write(self, _data: object) -> int:
            raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(tempfile, "TemporaryFile", FullFile)
    result = run(python("print('never')"), tmp_path, 1)
    assert result.error == ResultError(
        "process_io_error",
        "cannot write agent input to a temporary file: no space left on device",
    )


def test_an_io_failure_after_the_spawn_names_the_supervision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def exhausted() -> selectors.BaseSelector:
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(selectors, "DefaultSelector", exhausted)
    result = run(python("print('ok')"), tmp_path, 1)
    assert result.error == ResultError(
        "process_io_error", "cannot supervise the agent process: too many open files"
    )


def test_deadline_covers_pipes_held_by_grandchild(tmp_path: Path) -> None:
    lock_path = tmp_path / "descendant.lock"
    descendant = (
        "import fcntl,os,sys,time;"
        "lock=open(sys.argv[1],'wb');fcntl.flock(lock,fcntl.LOCK_EX);"
        "print(os.getpid(),flush=True);time.sleep(30)"
    )
    code = (
        "import subprocess,sys;"
        f"subprocess.Popen([sys.executable,'-c',{descendant!r},{str(lock_path)!r}])"
    )
    result = run(python(code), tmp_path, 0.3)
    descendant_pid = int(raw_stdout(result.capture))
    assert result.timed_out is True
    assert result.error is not None
    assert result.error.code == "timeout"
    assert result.native_exit_code == 0
    assert 250 <= result.duration_ms < 3_000
    try:
        assert_process_terminated(descendant_pid, lock_path)
    finally:
        with suppress(ProcessLookupError):
            os.kill(descendant_pid, signal.SIGKILL)


def test_timeout_still_kills_descendant_after_parent_exits_and_pipes_close(tmp_path: Path) -> None:
    lock_path = tmp_path / "descendant.lock"
    ready = tmp_path / "ready"
    descendant = (
        "import fcntl,os,signal,sys,time;"
        "lock=open(sys.argv[2],'wb');fcntl.flock(lock,fcntl.LOCK_EX);"
        "os.close(1);os.close(2);"
        "signal.signal(signal.SIGTERM,signal.SIG_IGN);"
        "ready=int(sys.argv[1]);os.write(ready,b'1');os.close(ready);"
        "time.sleep(30)"
    )
    code = (
        "import os,subprocess,sys,time;"
        "ready_read,ready_write=os.pipe();"
        f"child=subprocess.Popen([sys.executable,'-c',{descendant!r},str(ready_write),"
        f"{str(lock_path)!r}],"
        "pass_fds=(ready_write,));"
        "os.close(ready_write);os.read(ready_read,1);os.close(ready_read);"
        f"print(child.pid,flush=True);open({str(ready)!r},'w').close();time.sleep(30)"
    )
    resumed: list[float] = []
    started = time.monotonic()
    result = run(python(code), tmp_path, 0.2, progress=starts_after(ready, resumed))
    descendant_pid = int(raw_stdout(result.capture))
    assert result.timed_out is True
    assert result.native_exit_code == -signal.SIGTERM
    assert 2_100 <= result.duration_ms < (resumed[0] - started) * 1000 + 4_000
    try:
        assert_process_terminated(descendant_pid, lock_path)
    finally:
        with suppress(ProcessLookupError):
            os.kill(descendant_pid, signal.SIGKILL)


def test_timeout_kills_process_group_that_ignores_term(tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    lock_path = tmp_path / "descendant.lock"
    descendant = (
        "import fcntl,os,signal,sys,time;"
        "signal.signal(signal.SIGTERM,signal.SIG_IGN);"
        "lock=open(sys.argv[2],'wb');fcntl.flock(lock,fcntl.LOCK_EX);"
        "ready=int(sys.argv[1]);os.write(ready,b'1');os.close(ready);"
        "time.sleep(30)"
    )
    code = (
        "import os,signal,subprocess,sys,time;"
        "signal.signal(signal.SIGTERM,signal.SIG_IGN);"
        "ready_read,ready_write=os.pipe();"
        f"child=subprocess.Popen([sys.executable,'-c',{descendant!r},str(ready_write),"
        f"{str(lock_path)!r}],pass_fds=(ready_write,));"
        "os.close(ready_write);os.read(ready_read,1);os.close(ready_read);"
        f"print(child.pid,flush=True);open({str(ready)!r},'w').close();time.sleep(30)"
    )
    result = run(python(code), tmp_path, 0.2, progress=starts_after(ready, []))
    descendant_pid = int(raw_stdout(result.capture))
    try:
        assert result.error == ResultError("timeout", "agent exceeded the 0.2 second timeout")
        assert result.timed_out is True
        assert result.native_exit_code == -signal.SIGKILL
        assert 2_100 <= result.duration_ms < 8_000
        assert_process_terminated(descendant_pid, lock_path)
    finally:
        with suppress(ProcessLookupError):
            os.kill(descendant_pid, signal.SIGKILL)


def test_timeout_does_not_wait_unused_term_grace_after_group_exits(tmp_path: Path) -> None:
    executable = tmp_path / "prompt-exit"
    executable.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n", encoding="utf-8")
    executable.chmod(0o755)
    result = run(Invocation((str(executable),), b""), tmp_path, 0.1)
    assert result.timed_out is True
    assert result.native_exit_code == -signal.SIGTERM
    assert result.duration_ms < 1_500


@pytest.mark.parametrize("chosen", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
@pytest.mark.parametrize("startup_delay", [0, 0.4])
def test_runner_converts_cancellation_and_restores_handler(
    tmp_path: Path, chosen: signal.Signals, startup_delay: float
) -> None:
    previous = signal.getsignal(chosen)
    result = run(
        python(
            f"import os,time;time.sleep({startup_delay});"
            f"os.kill(os.getppid(),{int(chosen)});time.sleep(30)"
        ),
        tmp_path,
        5,
    )
    assert result.interrupted_by == chosen
    assert result.native_exit_code == -signal.SIGTERM
    assert result.error is not None
    assert result.error.code == "interrupted"
    assert signal.getsignal(chosen) == previous


@pytest.mark.parametrize("chosen", [signal.SIGINT, signal.SIGHUP])
def test_runner_keeps_an_inherited_ignored_signal_ignored(
    tmp_path: Path, chosen: signal.Signals
) -> None:
    previous = signal.signal(chosen, signal.SIG_IGN)
    try:
        result = run(
            python(f"import os;os.kill(os.getppid(),{int(chosen)});print('done',end='')"),
            tmp_path,
            5,
        )
        assert signal.getsignal(chosen) is signal.SIG_IGN
    finally:
        signal.signal(chosen, previous)
    assert (result.interrupted_by, result.error, result.native_exit_code) == (None, None, 0)
    assert result.capture == RawCapture(b"done")


@pytest.mark.parametrize("startup_delay", [0, 0.4])
def test_repeated_interrupt_escalates_without_stranding_child(
    tmp_path: Path, startup_delay: float
) -> None:
    previous = signal.getsignal(signal.SIGINT)
    code = f"""import os,signal,time
time.sleep({startup_delay})
def interrupt_again(_signum, _frame):
    print("termination requested", flush=True)
    os.kill(os.getppid(), signal.SIGINT)
signal.signal(signal.SIGTERM, interrupt_again)
os.kill(os.getppid(), signal.SIGINT)
time.sleep(30)
"""
    result = run(
        python(code),
        tmp_path,
        5,
    )
    assert result.interrupted_by == signal.SIGINT
    assert result.capture == RawCapture(b"termination requested\n")
    assert result.native_exit_code == -signal.SIGKILL
    assert result.duration_ms < 2_000
    assert signal.getsignal(signal.SIGINT) == previous


def test_runner_streams_stdout_to_consumer_without_retaining_trace(tmp_path: Path) -> None:
    stream = (
        '{"type":"item.completed","item":{"id":"answer","type":"agent_message",'
        '"text":"done"}}\n'
        '{"type":"turn.completed","usage":{"input_tokens":1,'
        '"cached_input_tokens":0,"output_tokens":2}}\n'
    )
    result = run(
        python(f"import os;os.write(1,{stream.encode()!r})"),
        tmp_path,
        5,
        consumer=codex.consumer(),
    )
    assert consumed(result).output == "done"
    assert result.error is None


def test_runner_finishes_consumer_once_after_stdout_closes(tmp_path: Path) -> None:
    class CountingConsumer:
        def __init__(self) -> None:
            self.feeds: list[bytes] = []
            self.finishes = 0

        def feed(self, data: bytes) -> Activity | None:
            self.feeds.append(data)
            return None

        def finish(self) -> DecodedOutput:
            self.finishes += 1
            return DecodedOutput(output=b"".join(self.feeds).decode())

    consumer = CountingConsumer()
    result = run(python("print('answer',end='')"), tmp_path, 5, consumer=consumer)
    assert consumer.finishes == 1
    assert consumed(result) == DecodedOutput(output="answer")


def test_finish_time_limit_cleans_descendant_and_preserves_decoded_output(tmp_path: Path) -> None:
    lock_path = tmp_path / "stream-descendant.lock"
    pid_path = tmp_path / "stream-descendant.pid"
    descendant = (
        "import fcntl,os,sys,time;"
        "lock=open(sys.argv[2],'wb');fcntl.flock(lock,fcntl.LOCK_EX);"
        "open(sys.argv[3],'w').write(str(os.getpid()));"
        "os.close(1);os.close(2);os.write(int(sys.argv[1]),b'1');"
        "os.close(int(sys.argv[1]));time.sleep(30)"
    )
    answer = (
        b'{"type":"item.completed","item":{"id":"a","type":"agent_message","text":"partial"}}\n'
    )
    code = (
        "import os,subprocess,sys;"
        "ready_read,ready_write=os.pipe();"
        f"subprocess.Popen([sys.executable,'-c',{descendant!r},str(ready_write),"
        f"{str(lock_path)!r},{str(pid_path)!r}],pass_fds=(ready_write,));"
        "os.close(ready_write);os.read(ready_read,1);os.close(ready_read);"
        f"os.write(1,{answer!r}+b'x'*256+b'\\r')"
    )
    try:
        result = run(
            python(code),
            tmp_path,
            5,
            consumer=codex.consumer(ConsumerLimits(event_bytes=256, state_bytes=1024, records=10)),
        )
        assert result.error is not None
        assert result.error.code == "stdout_limit_exceeded"
        assert consumed(result).output == "partial"
        assert_process_terminated(int(pid_path.read_text()), lock_path)
    finally:
        if pid_path.exists():
            with suppress(ProcessLookupError):
                os.kill(int(pid_path.read_text()), signal.SIGKILL)


def test_a_limit_at_stream_end_outranks_native_exit_and_cleans_descendant(
    tmp_path: Path,
) -> None:
    lock_path = tmp_path / "missing-terminal-descendant.lock"
    pid_path = tmp_path / "missing-terminal-descendant.pid"
    descendant = (
        "import fcntl,os,sys,time;"
        "lock=open(sys.argv[2],'wb');fcntl.flock(lock,fcntl.LOCK_EX);"
        "open(sys.argv[3],'w').write(str(os.getpid()));"
        "os.close(1);os.close(2);os.write(int(sys.argv[1]),b'1');"
        "os.close(int(sys.argv[1]));time.sleep(30)"
    )
    answer = (
        b'{"type":"item.completed","item":{"id":"","type":"agent_message","text":"answer12345"}}'
    )
    code = (
        "import os,subprocess,sys;"
        "ready_read,ready_write=os.pipe();"
        f"subprocess.Popen([sys.executable,'-c',{descendant!r},str(ready_write),"
        f"{str(lock_path)!r},{str(pid_path)!r}],pass_fds=(ready_write,));"
        "os.close(ready_write);os.read(ready_read,1);os.close(ready_read);"
        f"os.write(1,{answer!r});sys.exit(17)"
    )
    try:
        result = run(
            python(code),
            tmp_path,
            5,
            consumer=codex.consumer(ConsumerLimits(event_bytes=256, state_bytes=10, records=10)),
        )
        assert result.error == ResultError(
            "stdout_limit_exceeded", "agent retained output state exceeded 10 bytes"
        )
        assert result.native_exit_code == 17
        assert_process_terminated(int(pid_path.read_text()), lock_path)
    finally:
        if pid_path.exists():
            with suppress(ProcessLookupError):
                os.kill(int(pid_path.read_text()), signal.SIGKILL)


def test_a_failed_starting_progress_write_kills_the_started_agent(tmp_path: Path) -> None:
    lock_path = tmp_path / "starting-child.lock"
    ready = tmp_path / "starting-child.pid"
    pending = tmp_path / "starting-child.pending"
    code = (
        "import fcntl,os,time;"
        f"lock=open({str(lock_path)!r},'wb');fcntl.flock(lock,fcntl.LOCK_EX);"
        f"open({str(pending)!r},'w').write(str(os.getpid()));"
        f"os.replace({str(pending)!r},{str(ready)!r});time.sleep(30)"
    )

    def fail_starting(_elapsed: int, activity: Activity) -> None:
        if activity == "starting":
            wait_for_file(ready)
            raise BrokenPipeError("closed progress pipe")

    try:
        result = run(python(code), tmp_path, 10, progress=fail_starting)
        assert result.error == ResultError(
            "output_io_error", "cannot write progress to stderr: closed progress pipe"
        )
        assert result.native_exit_code == -signal.SIGKILL
        assert_process_terminated(int(ready.read_text()), lock_path)
    finally:
        if ready.exists():
            with suppress(ProcessLookupError):
                os.kill(int(ready.read_text()), signal.SIGKILL)


def test_a_consumer_failure_while_streaming_stops_the_agent(tmp_path: Path) -> None:
    lock_path = tmp_path / "feed-child.lock"
    pid_path = tmp_path / "feed-child.pid"
    code = (
        "import fcntl,os,time;"
        f"lock=open({str(lock_path)!r},'wb');fcntl.flock(lock,fcntl.LOCK_EX);"
        f"open({str(pid_path)!r},'w').write(str(os.getpid()));"
        "os.write(1,b'x'*300+b'\\n');time.sleep(30)"
    )
    try:
        result = run(
            python(code),
            tmp_path,
            5,
            consumer=codex.consumer(ConsumerLimits(event_bytes=256, state_bytes=1024, records=10)),
        )
        assert result.error == ResultError(
            "stdout_limit_exceeded", "agent output event exceeded 256 bytes"
        )
        assert result.native_exit_code == -signal.SIGTERM
        assert_process_terminated(int(pid_path.read_text()), lock_path)
    finally:
        if pid_path.exists():
            with suppress(ProcessLookupError):
                os.kill(int(pid_path.read_text()), signal.SIGKILL)


def test_progress_failure_terminates_child_and_preserves_streamed_answer(tmp_path: Path) -> None:
    lock_path = tmp_path / "progress-child.lock"
    pid_path = tmp_path / "progress-child.pid"
    code = (
        "import fcntl,json,time;"
        f"lock=open({str(lock_path)!r},'wb');fcntl.flock(lock,fcntl.LOCK_EX);"
        f"open({str(pid_path)!r},'w').write(str(__import__('os').getpid()));"
        "print(json.dumps({'type':'item.completed','item':"
        "{'id':'a','type':'agent_message','text':'partial'}}),flush=True);time.sleep(30)"
    )
    calls = 0

    def fail_progress(_elapsed: int, _category: str) -> None:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise BrokenPipeError("closed progress pipe")

    try:
        result = run(
            python(code),
            tmp_path,
            10,
            consumer=codex.consumer(),
            progress=fail_progress,
        )
        assert result.error == ResultError(
            "output_io_error", "cannot write progress to stderr: closed progress pipe"
        )
        assert consumed(result).output == "partial"
        assert_process_terminated(int(pid_path.read_text()), lock_path)
    finally:
        if pid_path.exists():
            with suppress(ProcessLookupError):
                os.kill(int(pid_path.read_text()), signal.SIGKILL)


@pytest.mark.parametrize("interrupt", [False, True])
def test_timeout_and_interruption_feed_term_cleanup_bytes_to_consumer(
    tmp_path: Path, interrupt: bool
) -> None:
    ready = tmp_path / "cleanup-bytes-ready"
    payload = (
        b'{"type":"item.completed","item":{"id":"a","type":"agent_message",'
        b'"text":"cleanup answer"}}\n'
        b'{"type":"turn.completed","usage":{"input_tokens":1,'
        b'"cached_input_tokens":0,"output_tokens":1}}\n'
    )
    code = (
        "import os,signal,time;"
        f"payload={payload!r};"
        "signal.signal(signal.SIGTERM,lambda *_:(os.write(1,payload),os._exit(0)));"
        f"open({str(ready)!r},'w').write('ready');"
        f"{'os.kill(os.getppid(),signal.SIGINT);' if interrupt else ''}"
        "time.sleep(30)"
    )
    result = run(
        python(code),
        tmp_path,
        5 if interrupt else 1,
        consumer=codex.consumer(),
    )
    assert ready.read_text() == "ready"
    assert consumed(result).output == "cleanup answer"
    assert consumed(result).error is None
    if interrupt:
        assert result.interrupted_by == signal.SIGINT
    else:
        assert result.timed_out is True


@pytest.mark.parametrize(
    ("pending", "elapsed", "expected"),
    [
        ("tool", 0.5, None),
        ("tool", 1.0, "tool"),
        (None, 4.9, None),
        (None, 5.0, "working"),
        ("answering", 6.0, "answering"),
    ],
)
def test_progress_category_coalesces_activity_and_emits_idle_heartbeat(
    pending: Activity | None, elapsed: float, expected: Activity | None
) -> None:
    assert runner_module._progress_category(pending, elapsed) == expected


def test_progress_keeps_an_activity_seen_in_an_earlier_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    go = tmp_path / "go"
    code = f"""import os,time
os.write(1,b'tool')
deadline=time.monotonic()+10
while not os.path.exists({str(go)!r}) and time.monotonic()<deadline:
    time.sleep(0.01)
os.write(1,b'quiet')
"""
    offset = [0.0]
    monkeypatch.setattr(
        runner_module, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + offset[0])
    )

    class ToolThenQuiet:
        def __init__(self) -> None:
            self.feeds: list[bytes] = []

        def feed(self, data: bytes) -> Activity | None:
            self.feeds.append(data)
            if len(self.feeds) == 1:
                go.touch()
                return "tool"
            offset[0] = 2.0
            return None

        def finish(self) -> DecodedOutput:
            return DecodedOutput(output=b"".join(self.feeds).decode())

    categories: list[Activity] = []
    consumer = ToolThenQuiet()
    result = run(
        python(code),
        tmp_path,
        NO_TIMEOUT,
        consumer=consumer,
        progress=lambda _elapsed, category: categories.append(category),
    )
    assert consumer.feeds == [b"tool", b"quiet"]
    assert consumed(result) == DecodedOutput(output="toolquiet")
    assert categories == ["starting", "tool"]


def _jumping_clock(step: float) -> SimpleNamespace:
    ticks = itertools.count()
    return SimpleNamespace(monotonic=lambda: time.monotonic() + step * next(ticks))


@pytest.mark.parametrize(("timeout", "timed_out"), [(NO_TIMEOUT, False), (3600.0, True)])
def test_no_timeout_never_expires_however_far_the_clock_moves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timeout: float, timed_out: bool
) -> None:
    monkeypatch.setattr(runner_module, "time", _jumping_clock(100_000.0))
    result = run(python("import time;time.sleep(0.3);print('done')"), tmp_path, timeout)
    assert result.timed_out is timed_out
    if not timed_out:
        assert result.native_exit_code == 0
        assert raw_stdout(result.capture) == b"done\n"


def _executable(path: Path, mode: int = 0o755) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(mode)
    return path


def test_executable_problem_finds_an_executable_on_path(tmp_path: Path) -> None:
    _executable(tmp_path / "bin" / "agent")
    assert executable_problem("agent", tmp_path, {"PATH": str(tmp_path / "bin")}) is None


def test_executable_problem_reports_a_missing_executable(tmp_path: Path) -> None:
    problem = executable_problem("agent", tmp_path, {"PATH": str(tmp_path / "bin")})
    assert problem == ResultError("executable_not_found", "executable 'agent' was not found")


def test_executable_problem_skips_a_non_executable_match_for_a_later_executable_one(
    tmp_path: Path,
) -> None:
    _executable(tmp_path / "first" / "agent", 0o644)
    _executable(tmp_path / "second" / "agent")
    path = f"{tmp_path / 'first'}{os.pathsep}{tmp_path / 'second'}"
    assert executable_problem("agent", tmp_path, {"PATH": path}) is None


def test_executable_problem_reports_a_match_that_cannot_be_executed(tmp_path: Path) -> None:
    _executable(tmp_path / "bin" / "agent", 0o644)
    problem = executable_problem("agent", tmp_path, {"PATH": str(tmp_path / "bin")})
    assert problem == ResultError(
        "executable_not_executable", "executable 'agent' cannot be executed"
    )


def test_executable_problem_resolves_relative_names_and_path_entries_against_cwd(
    tmp_path: Path,
) -> None:
    run_dir = tmp_path / "run"
    _executable(run_dir / "tools" / "agent")
    assert executable_problem("./tools/agent", run_dir, {"PATH": ""}) is None
    assert executable_problem("agent", run_dir, {"PATH": "tools"}) is None
    assert executable_problem("./tools/agent", tmp_path, {"PATH": ""}) == ResultError(
        "executable_not_found", "executable './tools/agent' was not found"
    )


def test_executable_problem_skips_a_path_directory_it_cannot_search(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    _executable(tmp_path / "bin" / "agent")
    locked.chmod(0)
    try:
        path = f"{locked}{os.pathsep}{tmp_path / 'bin'}"
        assert executable_problem("agent", tmp_path, {"PATH": path}) is None
    finally:
        locked.chmod(0o755)


def test_repeat_interrupt_handler_suppresses_permission_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def denied(_group: int, _chosen: int) -> None:
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "killpg", denied)
    state = runner_module._SignalState(process_group=123)
    handler = runner_module._interrupt_handler(state)
    handler(signal.SIGINT, None)
    handler(signal.SIGINT, None)
    assert (state.received, state.repeated) == (signal.SIGINT, True)
    with pytest.raises(PermissionError):
        runner_module._signal_group(123, signal.SIGKILL)


def test_read_ready_unregisters_and_closes_stream_on_os_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_fd, write_fd = os.pipe()
    os.close(write_fd)
    stream = os.fdopen(read_fd, "rb", buffering=0)
    selector = selectors.DefaultSelector()
    try:
        key = selector.register(stream, selectors.EVENT_READ, "stdout")

        def broken_read(_fd: int, _size: int) -> bytes:
            raise OSError(errno.EIO, "Input/output error")

        monkeypatch.setattr(os, "read", broken_read)
        output = runner_module._OutputState(bytearray(), bytearray(), None)
        error = runner_module._read_ready(selector, key, output, RunLimits())
        assert error == ResultError(
            "output_io_error", "cannot read agent stdout: input/output error"
        )
        assert not selector.get_map()
        assert stream.closed
    finally:
        selector.close()
        if not stream.closed:
            stream.close()


def test_collect_closes_selector_when_stream_registration_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed = False
    registered: list[object] = []

    class FailingSelector(selectors.DefaultSelector):
        def register(
            self, fileobj: object, events: int, data: object = None
        ) -> selectors.SelectorKey:
            if registered:
                raise OSError(errno.EMFILE, "Too many open files")
            registered.append(fileobj)
            return super().register(fileobj, events, data)  # type: ignore[arg-type]

        def close(self) -> None:
            nonlocal closed
            closed = True
            super().close()

    monkeypatch.setattr(selectors, "DefaultSelector", FailingSelector)
    result = run(python("print('ok')"), tmp_path, 5)
    assert closed is True
    assert result.error == ResultError(
        "process_io_error", "cannot supervise the agent process: too many open files"
    )


def test_starting_progress_error_reports_interruption_when_signal_arrived(
    tmp_path: Path,
) -> None:
    def interrupt_then_fail(_elapsed: int, activity: Activity) -> None:
        if activity == "starting":
            os.kill(os.getpid(), signal.SIGINT)
            raise BrokenPipeError("closed progress pipe")

    result = run(python("import time;time.sleep(30)"), tmp_path, 5, progress=interrupt_then_fail)
    assert result.interrupted_by == signal.SIGINT
    assert result.error is not None
    assert result.error.code == "interrupted"


def test_force_cleanup_reports_unreaped_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def never_reaped(self: subprocess.Popen[bytes], timeout: float | None = None) -> int:
        raise subprocess.TimeoutExpired(self.args, timeout or 0.0)

    def fail_starting(_elapsed: int, activity: Activity) -> None:
        if activity == "starting":
            raise BrokenPipeError("closed progress pipe")

    real_popen = subprocess.Popen
    spawned: list[subprocess.Popen[bytes]] = []

    def tracking_popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        proc: subprocess.Popen[bytes] = real_popen(*args, **kwargs)  # type: ignore[call-overload]
        spawned.append(proc)
        return proc

    monkeypatch.setattr(subprocess, "Popen", tracking_popen)
    monkeypatch.setattr(real_popen, "wait", never_reaped)
    monkeypatch.setattr(real_popen, "poll", lambda _self: None)
    try:
        result = run(
            python("import time;time.sleep(30)"),
            tmp_path,
            5,
            limits=RunLimits(final_drain_grace=0.01),
            progress=fail_starting,
        )
        assert result.error == ResultError(
            "output_io_error",
            "cannot write progress to stderr: closed progress pipe; "
            "process-group cleanup failed: agent process could not be reaped",
        )
    finally:
        monkeypatch.undo()
        for proc in spawned:
            with suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
            with suppress(OSError):
                proc.wait(timeout=2)


def test_base_exception_runs_group_cleanup_before_force_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    real_force = runner_module._force_cleanup
    real_group = runner_module.cleanup_process_group

    def tracked_force(process: subprocess.Popen[bytes], limits: RunLimits) -> str | None:
        order.append("force")
        return real_force(process, limits)

    def tracked_group(
        process_group: int, limits: RunLimits = runner_module.DEFAULT_LIMITS
    ) -> str | None:
        order.append("group")
        return real_group(process_group, limits)

    def abort_starting(_elapsed: int, activity: Activity) -> None:
        if activity == "starting":
            raise KeyboardInterrupt

    monkeypatch.setattr(runner_module, "_force_cleanup", tracked_force)
    monkeypatch.setattr(runner_module, "cleanup_process_group", tracked_group)
    with pytest.raises(KeyboardInterrupt):
        run(python("import time;time.sleep(30)"), tmp_path, 5, progress=abort_starting)
    assert order == ["group", "force"]


def test_spawn_and_startup_failures_return_consumed_capture_when_consumer_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = run(
        Invocation((str(tmp_path / "missing"),), b""),
        tmp_path,
        1,
        consumer=codex.consumer(),
    )
    assert missing.error is not None
    assert missing.error.code == "executable_not_found"
    assert missing.capture == ConsumedCapture(DecodedOutput())

    monkeypatch.setattr(os, "name", "nt")
    unsupported = run(
        Invocation((str(tmp_path / "missing"),), b""),
        tmp_path,
        1,
        consumer=codex.consumer(),
    )
    assert unsupported.error == ResultError(
        "unsupported_platform", "process execution requires POSIX"
    )
    assert unsupported.capture == ConsumedCapture(DecodedOutput())
