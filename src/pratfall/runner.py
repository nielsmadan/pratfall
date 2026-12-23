import errno
import math
import os
import selectors
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, cast

from pratfall.codes import (
    EXECUTABLE_NOT_EXECUTABLE,
    EXECUTABLE_NOT_FOUND,
    INTERRUPTED,
    OUTPUT_IO_ERROR,
    PROCESS_IO_ERROR,
    STDERR_LIMIT_EXCEEDED,
    STDOUT_LIMIT_EXCEEDED,
    TIMEOUT,
    UNSUPPORTED_PLATFORM,
    Code,
    interrupted_by,
)
from pratfall.consumer import ByteConsumer, ConsumerFailure
from pratfall.errors import plain_reason, reason_with_path
from pratfall.interruption import (
    RUN_SIGNALS,
    Handler,
    InterruptionState,
    handler_for,
    handling,
)
from pratfall.limits import FINAL_DRAIN_GRACE, STDERR_BYTES, STDOUT_BYTES, TERMINATE_GRACE
from pratfall.models import (
    Activity,
    Capture,
    ConsumedCapture,
    DecodedOutput,
    Invocation,
    RawCapture,
    ResultError,
)

READ_SIZE = 64 * 1024
PROGRESS_INTERVAL = 1.0
HEARTBEAT_INTERVAL = 5.0


@dataclass(frozen=True)
class ProcessResult:
    capture: Capture
    stderr: bytes
    native_exit_code: int | None
    duration_ms: int
    error: ResultError | None = None
    timed_out: bool = False
    interrupted_by: int | None = None
    process_group: int | None = None


def raw_stdout(capture: Capture) -> bytes:
    if not isinstance(capture, RawCapture):
        raise TypeError("raw stdout is unavailable for a consumed capture")
    return capture.stdout


@dataclass(frozen=True)
class RunLimits:
    stdout: int = STDOUT_BYTES
    stderr: int = STDERR_BYTES
    terminate_grace: float = TERMINATE_GRACE
    final_drain_grace: float = FINAL_DRAIN_GRACE


DEFAULT_LIMITS = RunLimits()


@dataclass
class _SignalState(InterruptionState):
    process_group: int | None = None


@dataclass(frozen=True)
class _RunContext:
    started: float
    timeout: float
    signal_state: _SignalState
    limits: RunLimits
    progress: Callable[[int, Activity], None] | None


def run(
    invocation: Invocation,
    cwd: Path,
    timeout: float,
    *,
    limits: RunLimits = DEFAULT_LIMITS,
    consumer: ByteConsumer | None = None,
    progress: Callable[[int, Activity], None] | None = None,
) -> ProcessResult:
    started = time.monotonic()
    consumer_state = _ConsumerState(consumer)
    if os.name != "posix":
        return _startup_failure(
            started, consumer_state, UNSUPPORTED_PLATFORM, "process execution requires POSIX"
        )
    signal_state = _SignalState()
    process: subprocess.Popen[bytes] | None = None
    with handling(_interrupt_handler(signal_state), RUN_SIGNALS):
        try:
            try:
                with tempfile.TemporaryFile() as child_input:
                    child_input.write(invocation.stdin)
                    child_input.seek(0)
                    try:
                        process = subprocess.Popen(
                            invocation.argv,
                            cwd=cwd,
                            stdin=child_input,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            start_new_session=True,
                            env={**os.environ, **dict(invocation.env)} if invocation.env else None,
                        )
                    except OSError as error:
                        return _spawn_failure(started, consumer_state, error, invocation, cwd)
                    signal_state.process_group = process.pid
                    try:
                        if progress is not None:
                            progress(_duration(started), "starting")
                    except OSError as error:
                        cleanup_error = _force_cleanup(process, limits)
                        _finish_consumer(consumer_state)
                        failure = _final_error(
                            _presentation_error(error),
                            signal_state,
                            timed_out=False,
                            timeout=timeout,
                            cleanup_error=cleanup_error,
                        )
                        return _early_result(
                            started,
                            consumer_state,
                            failure,
                            process=process,
                            interrupted=signal_state.received,
                        )
                    context = _RunContext(started, timeout, signal_state, limits, progress)
                    return _collect(process, context, consumer_state)
            except OSError as error:
                cleanup_error = _force_cleanup(process, limits) if process is not None else None
                consumer_error = _finish_consumer(consumer_state) if process is not None else None
                base_error = consumer_error or ResultError(
                    PROCESS_IO_ERROR, _io_failure(error, spawned=process is not None)
                )
                failure = _final_error(
                    base_error,
                    signal_state,
                    timed_out=False,
                    timeout=timeout,
                    cleanup_error=cleanup_error,
                )
                return _early_result(
                    started,
                    consumer_state,
                    failure,
                    process=process,
                    interrupted=signal_state.received,
                )
        except BaseException:
            if process is not None:
                cleanup_process_group(process.pid, limits)
                _force_cleanup(process, limits)
            raise


def _io_failure(error: OSError, *, spawned: bool) -> str:
    if spawned:
        return f"cannot supervise the agent process: {plain_reason(error)}"
    return f"cannot write agent input to a temporary file: {reason_with_path(error)}"


def _collect(
    process: subprocess.Popen[bytes],
    context: _RunContext,
    consumer_state: "_ConsumerState",
) -> ProcessResult:
    deadline = _deadline(context.started, context.timeout)
    output = _OutputState(bytearray(), bytearray(), consumer_state.consumer)
    selector = selectors.DefaultSelector()
    stdout = cast(BinaryIO, process.stdout)
    stderr = cast(BinaryIO, process.stderr)
    error: ResultError | None
    timed_out: bool
    cleanup_error: str | None = None
    try:
        for name, stream in (("stdout", stdout), ("stderr", stderr)):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ, name)
        error, timed_out = _drain(
            process,
            selector,
            output,
            deadline,
            context,
        )
        needs_cleanup = context.signal_state.received is not None or timed_out or error is not None
        if error is not None:
            output.stdout_stopped = True
        if needs_cleanup:
            cleanup_error = _terminate_after_failure(process, selector, output, context)
        finish_error = _finish_consumer(consumer_state)
        if error is None and finish_error is not None:
            error = finish_error
            if not needs_cleanup:
                output.stdout_stopped = True
                cleanup_error = _terminate_after_failure(process, selector, output, context)
        elif not needs_cleanup:
            process.wait()
    finally:
        for key in list(selector.get_map().values()):
            selector.unregister(key.fileobj)
            cast(BinaryIO, key.fileobj).close()
        selector.close()
        if process.poll() is None:
            with suppress(OSError):
                os.killpg(process.pid, signal.SIGKILL)
            try:
                process.wait(timeout=context.limits.final_drain_grace)
            except subprocess.TimeoutExpired:
                cleanup_error = cleanup_error or "agent process could not be reaped"
    error = _final_error(
        error,
        context.signal_state,
        timed_out=timed_out,
        timeout=context.timeout,
        cleanup_error=cleanup_error,
    )
    return ProcessResult(
        consumer_state.capture(bytes(output.stdout)),
        bytes(output.stderr),
        process.returncode,
        _duration(context.started),
        error,
        timed_out,
        context.signal_state.received,
        process.pid,
    )


def _deadline(started: float, timeout: float) -> float:
    return started + timeout if timeout else math.inf


def _final_error(
    error: ResultError | None,
    signal_state: _SignalState,
    *,
    timed_out: bool,
    timeout: float,
    cleanup_error: str | None,
) -> ResultError | None:
    if signal_state.received is not None:
        error = ResultError(INTERRUPTED, interrupted_by(signal_state.received))
    elif timed_out:
        error = ResultError(TIMEOUT, f"agent exceeded the {timeout:g} second timeout")
    if cleanup_error is not None and error is not None:
        error = ResultError(
            error.code, f"{error.message}; process-group cleanup failed: {cleanup_error}"
        )
    return error


def _early_result(
    started: float,
    consumer_state: "_ConsumerState",
    error: ResultError | None,
    *,
    process: subprocess.Popen[bytes] | None = None,
    interrupted: int | None = None,
) -> ProcessResult:
    return ProcessResult(
        consumer_state.capture(b""),
        b"",
        process.returncode if process is not None else None,
        _duration(started),
        error,
        interrupted_by=interrupted,
    )


@dataclass
class _OutputState:
    stdout: bytearray
    stderr: bytearray
    consumer: ByteConsumer | None
    stdout_stopped: bool = False
    activity: Activity | None = None


@dataclass
class _ConsumerState:
    consumer: ByteConsumer | None
    finished: bool = False
    decoded: DecodedOutput | None = None
    error: ResultError | None = None

    def capture(self, stdout: bytes) -> Capture:
        if self.consumer is None:
            return RawCapture(stdout)
        return ConsumedCapture(self.decoded if self.decoded is not None else DecodedOutput())


def _drain(
    process: subprocess.Popen[bytes],
    selector: selectors.BaseSelector,
    output: _OutputState,
    deadline: float,
    context: _RunContext,
) -> tuple[ResultError | None, bool]:
    last_progress = time.monotonic()
    pending_activity: Activity | None = None
    while True:
        now = time.monotonic()
        native_exit = process.poll()
        if native_exit is not None and not selector.get_map():
            return None, False
        if context.signal_state.received is not None:
            return None, False
        if now >= deadline:
            return None, True
        wait = min(0.05, deadline - now)
        for key, _ in selector.select(max(0.0, wait)):
            read_error = _read_ready(selector, key, output, context.limits)
            if read_error is not None:
                return read_error, False
            pending_activity = output.activity or pending_activity
            output.activity = None
        if context.progress is not None:
            category = _progress_category(pending_activity, now - last_progress)
            if category is not None:
                try:
                    context.progress(_duration(context.started), category)
                except OSError as error:
                    return _presentation_error(error), False
                last_progress = now
                pending_activity = None


def _progress_category(pending: Activity | None, elapsed: float) -> Activity | None:
    if pending is not None and elapsed >= PROGRESS_INTERVAL:
        return pending
    return "working" if elapsed >= HEARTBEAT_INTERVAL else None


def _read_ready(
    selector: selectors.BaseSelector,
    key: selectors.SelectorKey,
    output: _OutputState,
    limits: RunLimits,
) -> ResultError | None:
    name = key.data
    try:
        chunk = os.read(key.fd, READ_SIZE)
    except BlockingIOError:
        return None
    except OSError as error:
        selector.unregister(key.fileobj)
        with suppress(OSError):
            cast(BinaryIO, key.fileobj).close()
        return ResultError(OUTPUT_IO_ERROR, f"cannot read agent {name}: {plain_reason(error)}")
    if not chunk:
        selector.unregister(key.fileobj)
        cast(BinaryIO, key.fileobj).close()
        return None
    if name == "stdout" and output.consumer is not None:
        if output.stdout_stopped:
            return None
        try:
            output.activity = output.consumer.feed(chunk) or output.activity
        except ConsumerFailure as failure:
            output.stdout_stopped = True
            return failure.error
        return None
    buffer = output.stdout if name == "stdout" else output.stderr
    limit = limits.stdout if name == "stdout" else limits.stderr
    remaining = limit - len(buffer)
    buffer.extend(chunk[:remaining])
    if len(chunk) > remaining:
        code: Code = STDOUT_LIMIT_EXCEEDED if name == "stdout" else STDERR_LIMIT_EXCEEDED
        return ResultError(code, f"agent {name} exceeded {limit} bytes")
    return None


def _terminate_and_drain(
    process: subprocess.Popen[bytes],
    selector: selectors.BaseSelector,
    output: _OutputState,
    signal_state: _SignalState,
    limits: RunLimits,
) -> None:
    if not signal_state.repeated:
        _signal_group(process.pid, signal.SIGTERM)
    grace_deadline = time.monotonic() + limits.terminate_grace
    while time.monotonic() < grace_deadline and not signal_state.repeated:
        for key, _ in selector.select(0.05):
            _read_ready(selector, key, output, limits)
        parent_reaped = process.poll() is not None
        if parent_reaped and not selector.get_map() and not _process_group_exists(process.pid):
            break
    _signal_group(process.pid, signal.SIGKILL)
    kill_deadline = time.monotonic() + limits.final_drain_grace
    while time.monotonic() < kill_deadline:
        wait = min(0.05, max(0.0, kill_deadline - time.monotonic()))
        for key, _ in selector.select(wait):
            _read_ready(selector, key, output, limits)
        parent_reaped = process.poll() is not None
        if parent_reaped and not selector.get_map() and not _process_group_exists(process.pid):
            return
    for key in list(selector.get_map().values()):
        selector.unregister(key.fileobj)
        cast(BinaryIO, key.fileobj).close()
    if process.poll() is None:
        raise OSError("agent process could not be reaped")
    if _process_group_exists(process.pid):
        raise OSError("could not verify owned process-group cleanup before the deadline")


def _terminate_after_failure(
    process: subprocess.Popen[bytes],
    selector: selectors.BaseSelector,
    output: _OutputState,
    context: _RunContext,
) -> str | None:
    try:
        _terminate_and_drain(
            process,
            selector,
            output,
            context.signal_state,
            context.limits,
        )
    except OSError as failure:
        with suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)
        return plain_reason(failure)
    return None


def _force_cleanup(process: subprocess.Popen[bytes], limits: RunLimits) -> str | None:
    if process.stdout is not None:
        process.stdout.close()
    if process.stderr is not None:
        process.stderr.close()
    with suppress(OSError):
        os.killpg(process.pid, signal.SIGKILL)
    if process.poll() is None:
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=limits.final_drain_grace)
        if process.poll() is None:
            return "agent process could not be reaped"
    return None


def cleanup_process_group(process_group: int, limits: RunLimits = DEFAULT_LIMITS) -> str | None:
    try:
        _signal_group(process_group, signal.SIGTERM)
        deadline = time.monotonic() + limits.terminate_grace
        while time.monotonic() < deadline and _process_group_exists(process_group):
            time.sleep(0.05)
        if _process_group_exists(process_group):
            _signal_group(process_group, signal.SIGKILL)
            kill_deadline = time.monotonic() + limits.final_drain_grace
            while time.monotonic() < kill_deadline and _process_group_exists(process_group):
                time.sleep(0.01)
            if _process_group_exists(process_group):
                return "could not verify owned process-group cleanup before the deadline"
    except OSError as error:
        return plain_reason(error)
    return None


def _process_group_exists(process_group: int) -> bool:
    try:
        os.killpg(process_group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _interrupt_handler(state: _SignalState) -> Handler:
    def escalate() -> None:
        if state.process_group is not None:
            with suppress(PermissionError):
                _signal_group(state.process_group, signal.SIGKILL)

    return handler_for(state, on_repeat=escalate)


def _signal_group(process_group: int, chosen: signal.Signals) -> None:
    with suppress(ProcessLookupError):
        os.killpg(process_group, chosen)


def _spawn_failure(
    started: float,
    consumer_state: _ConsumerState,
    error: OSError,
    invocation: Invocation,
    cwd: Path,
) -> ProcessResult:
    executable = invocation.argv[0]
    if error.filename is not None and os.fsdecode(error.filename) == os.fsdecode(cwd):
        message = f"cannot enter working directory {str(cwd)!r}: {plain_reason(error)}"
        return _startup_failure(started, consumer_state, PROCESS_IO_ERROR, message)
    if error.errno in {errno.ENOENT, errno.EACCES, errno.ENOEXEC}:
        environ = {**os.environ, **dict(invocation.env)}
        problem = executable_problem(executable, cwd, environ)
        if problem is not None:
            return _startup_failure(started, consumer_state, problem.code, problem.message)
        message = f"cannot start executable {executable!r}: {plain_reason(error)}"
        return _startup_failure(started, consumer_state, PROCESS_IO_ERROR, message)
    if error.errno == errno.E2BIG:
        message = f"the command line for {executable!r} is too long for the system (E2BIG)"
        return _startup_failure(started, consumer_state, PROCESS_IO_ERROR, message)
    message = f"cannot start executable {executable!r}: {plain_reason(error)}"
    return _startup_failure(started, consumer_state, PROCESS_IO_ERROR, message)


def executable_problem(
    executable: str, cwd: Path, environ: Mapping[str, str]
) -> ResultError | None:
    directories = [""] if "/" in executable else os.get_exec_path(environ)
    found = [
        candidate
        for directory in directories
        if os.path.isfile(candidate := cwd / directory / executable)
    ]
    if not found:
        return ResultError(EXECUTABLE_NOT_FOUND, _not_found(executable))
    if not any(os.access(candidate, os.X_OK) for candidate in found):
        return ResultError(EXECUTABLE_NOT_EXECUTABLE, _not_executable(executable))
    return None


def _not_found(executable: str) -> str:
    return f"executable {executable!r} was not found"


def _not_executable(executable: str) -> str:
    return f"executable {executable!r} cannot be executed"


def _startup_failure(
    started: float, consumer_state: _ConsumerState, code: Code, message: str
) -> ProcessResult:
    return _early_result(started, consumer_state, ResultError(code, message))


def _duration(started: float) -> int:
    return max(0, round((time.monotonic() - started) * 1000))


def _finish_consumer(state: _ConsumerState) -> ResultError | None:
    if state.consumer is None:
        return None
    if state.finished:
        return state.error
    state.finished = True
    try:
        state.decoded = state.consumer.finish()
    except ConsumerFailure as failure:
        state.decoded = failure.decoded or DecodedOutput()
        state.error = failure.error
    return state.error


def _presentation_error(error: OSError) -> ResultError:
    return ResultError(OUTPUT_IO_ERROR, f"cannot write progress to stderr: {plain_reason(error)}")
