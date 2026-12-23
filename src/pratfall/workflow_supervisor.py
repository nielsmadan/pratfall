import ctypes
import errno
import json
import math
import os
import resource
import selectors
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType
from typing import IO, NamedTuple, cast

from pratfall.codes import (
    EXECUTABLE_NOT_EXECUTABLE,
    EXECUTABLE_NOT_FOUND,
    INTERNAL_ERROR,
    INVALID_ARGUMENTS,
    PROCESS_IO_ERROR,
    STDOUT_LIMIT_EXCEEDED,
    TIMEOUT,
    signal_cause,
)
from pratfall.errors import PratError, plain_reason
from pratfall.interruption import Handler, handling
from pratfall.limits import (
    STDERR_BYTES,
    TERMINATE_GRACE,
    WORKFLOW_RESULT_BYTES,
    workflow_spec_bytes,
)
from pratfall.models import Workflow, WorkflowStep
from pratfall.nonblocking import (
    POST_RUN_WAIT,
    TRUNCATION_NOTE,
    TRUNCATION_NOTE_WAIT,
    write_nonblocking,
)
from pratfall.workflow_plan import (
    EachItems,
    InputLimit,
    StepOutcome,
    StepResult,
    each_items,
    each_result,
    input_problem,
    instance_arguments,
    instance_input,
    interrupted_result,
    item_labels,
    parse_step_result,
    ready_work,
    step_arguments,
    step_input,
    step_spec,
    synthesized_result,
)

_WORKFLOW_SIGNALS: tuple[signal.Signals, ...] = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
BACKSTOP_SLACK = 10.0
SPEC_BYTES_VARIABLE = "PRAT_STEP_SPEC_BYTES"
OPEN_FILES_VARIABLE = "PRAT_STEP_OPEN_FILES"
RELAY_LINE_BYTES = 64 * 1024
_TICK = 0.05
_READ_SIZE = 64 * 1024


@dataclass(frozen=True)
class PreparedWorkflow:
    name: str
    workflow: Workflow
    prompts: Mapping[str, str | None]
    values: Mapping[str, str]
    timeouts: Mapping[str, float]
    base: str | None
    passthrough: tuple[str, ...]
    prompt_limit: InputLimit
    config_digest: str | None
    status_lines: bool


class LaunchInput(NamedTuple):
    text: str | None
    arguments: tuple[str, ...]
    problem: str | None


def launch_input(
    prepared: PreparedWorkflow,
    step: WorkflowStep,
    item: str | None,
    outputs: Mapping[str, str],
    *,
    check_size: bool = True,
) -> LaunchInput:
    prompt = prepared.prompts[step.selector]
    if item is None:
        text = step_input(step, outputs, prepared.base)
        arguments = step_arguments(
            step, prompt, prepared.passthrough, values=prepared.values, outputs=outputs
        )
    else:
        text = instance_input(step, item, outputs, prepared.base)
        arguments = instance_arguments(
            step, prompt, item, prepared.passthrough, values=prepared.values, outputs=outputs
        )
    limit = prepared.prompt_limit if check_size else None
    problem = input_problem(step, prompt, text, outputs, item, limit=limit)
    return LaunchInput(text, arguments, problem)


class Supervised(NamedTuple):
    outcomes: tuple[StepOutcome, ...]
    interrupted_by: int | None
    items: Mapping[str, EachItems]


class _StepItems(NamedTuple):
    listed: EachItems
    labels: tuple[str, ...]


type _Work = tuple[str, int | None]


@dataclass(eq=False)
class _Child:
    step: WorkflowStep
    index: int | None
    order: tuple[int, int]
    prefix: bytes
    process: subprocess.Popen[bytes]
    deadline: float
    stdout: bytearray = field(default_factory=bytearray)
    line: bytearray = field(default_factory=bytearray)
    overflow: bool = False
    open_streams: int = 2
    forwarded: int = 0
    signalled: bool = False


@dataclass
class _Relay:
    failed: bool = False
    pending: bytearray = field(default_factory=bytearray)
    dropped: bool = False
    cut: bool = False

    def write(self, data: bytes) -> None:
        if self.failed:
            return
        self.flush()
        if len(self.pending) + len(data) > STDERR_BYTES:
            self.dropped = True
        else:
            self.pending.extend(data)
        self.flush()

    def flush(self) -> None:
        self._send(None)

    def finish(self) -> None:
        self._send(time.monotonic() + POST_RUN_WAIT)
        if self.failed or not (self.pending or self.dropped):
            return
        note = (b"\n" if self.cut else b"") + TRUNCATION_NOTE
        self.pending.clear()
        with suppress(AttributeError, OSError, ValueError):
            write_nonblocking(sys.stderr.fileno(), note, time.monotonic() + TRUNCATION_NOTE_WAIT)

    def _send(self, deadline: float | None) -> None:
        if self.failed or not self.pending:
            return
        try:
            written = write_nonblocking(sys.stderr.fileno(), self.pending, deadline)
        except (AttributeError, OSError, ValueError):
            self.failed = True
            return
        if written:
            self.cut = self.pending[written - 1] != ord("\n")
            del self.pending[:written]


@dataclass
class _Supervision:
    prepared: PreparedWorkflow
    launcher: tuple[str, ...]
    cwd: Path
    selector: selectors.BaseSelector
    open_files: int
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ)
    signals: list[int] = field(default_factory=list)
    outcomes: list[StepOutcome] = field(default_factory=list)
    outputs: dict[str, str] = field(default_factory=dict)
    items: dict[str, _StepItems] = field(default_factory=dict)
    running: dict[_Work, _Child] = field(default_factory=dict)
    started: set[str] = field(default_factory=set)
    launched: Counter[str] = field(default_factory=Counter)
    instances: dict[str, list[StepOutcome]] = field(default_factory=dict)
    failed: bool = False
    collected: int = 0
    relay: _Relay = field(default_factory=_Relay)


def supervise(
    prepared: PreparedWorkflow,
    launcher: tuple[str, ...],
    cwd: Path,
    environ: Mapping[str, str] | None = None,
) -> Supervised:
    base_env = os.environ if environ is None else environ
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = _raised_open_files(soft, hard, _max_files_per_process())
    if target is not None:
        _set_open_files(target, hard)
    try:
        with selectors.DefaultSelector() as selector:
            state = _Supervision(prepared, launcher, cwd, selector, soft, base_env)
            with handling(_recorder(state), _WORKFLOW_SIGNALS):
                try:
                    _launch_ready(state)
                    while state.running:
                        _tick(state)
                        _launch_ready(state)
                finally:
                    _teardown(state, list(state.running.values()))
                    state.relay.finish()
    finally:
        if target is not None:
            _set_open_files(soft, hard)
    return Supervised(tuple(state.outcomes), _first_signal(state), _listed(state))


def _raised_open_files(soft: int, hard: int, per_process: int | None) -> int | None:
    ceilings = [
        limit
        for limit in (hard, per_process)
        if limit is not None and limit != resource.RLIM_INFINITY
    ]
    target = min(ceilings, default=None)
    return target if target is not None and target > soft else None


def restore_open_files(value: str) -> None:
    if value.isdigit():
        _set_open_files(int(value), resource.getrlimit(resource.RLIMIT_NOFILE)[1])


def _set_open_files(soft: int, hard: int) -> None:
    with suppress(OSError, ValueError):
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def _max_files_per_process() -> int | None:
    if sys.platform != "darwin":
        return None
    value = ctypes.c_int()
    size = ctypes.c_size_t(ctypes.sizeof(value))
    try:
        status = ctypes.CDLL(None).sysctlbyname(
            b"kern.maxfilesperproc", ctypes.byref(value), ctypes.byref(size), None, 0
        )
    except (AttributeError, OSError):
        return None
    return value.value if status == 0 else None


def _first_signal(state: _Supervision) -> int | None:
    return state.signals[0] if state.signals else None


def _recorder(state: _Supervision) -> Handler:
    def receive(signum: int, _frame: FrameType | None) -> None:
        state.signals.append(signum)

    return receive


def _stopped(state: _Supervision) -> bool:
    return bool(state.signals) or state.failed


def _launch_ready(state: _Supervision) -> None:
    workflow = state.prepared.workflow
    while not _stopped(state):
        ready = ready_work(
            workflow,
            items={name: entry.listed.items for name, entry in state.items.items()},
            succeeded=state.outputs.keys(),
            started=state.started,
            launched=state.launched,
            running=Counter(name for name, _ in state.running),
        )
        if not ready:
            return
        for step, index in ready:
            if _stopped(state):
                return
            if index is None and step.each is not None:
                state.started.add(step.name)
                _prepare_items(state, step, step.each)
            else:
                _start(state, step, index)


def _start(state: _Supervision, step: WorkflowStep, index: int | None) -> None:
    if index is not None:
        state.launched[step.name] += 1
    else:
        state.started.add(step.name)
    prepared = state.prepared
    value = None if index is None else state.items[step.name].listed.items[index]
    text, arguments, problem = launch_input(prepared, step, value, state.outputs)
    prefix = step_prefix(step.name, None if index is None else state.items[step.name].labels[index])
    if problem is not None:
        _record(state, step, index, synthesized_result("error", INVALID_ARGUMENTS, problem))
        return
    spec = step_spec(
        arguments,
        text,
        parent=os.getpid(),
        config_digest=prepared.config_digest,
        status_lines=prepared.status_lines,
    )
    try:
        process = _spawn(
            state.launcher,
            spec,
            state.cwd,
            prepared.prompt_limit.size,
            state.open_files,
            state.environ,
        )
    except PratError as error:
        _record(
            state,
            step,
            index,
            synthesized_result("error", error.code, str(error), error.exit_code),
        )
        return
    except OSError as error:
        open_files = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
        _record(state, step, index, _spawn_failure(error, state.launcher[0], state.cwd, open_files))
        return
    timeout = prepared.timeouts[step.name]
    deadline = time.monotonic() + _backstop_seconds(timeout) if timeout else math.inf
    order = (prepared.workflow.steps.index(step), -1 if index is None else index)
    child = _Child(step, index, order, prefix.encode(), process, deadline)
    state.running[step.name, index] = child
    for stream in (process.stdout, process.stderr):
        if stream is not None:
            os.set_blocking(stream.fileno(), False)
            state.selector.register(stream, selectors.EVENT_READ, child)
    _forward(state, child)


def step_prefix(name: str, label: str | None = None) -> str:
    return f"[{name}] " if label is None else f"[{name} {label}] "


def _listed(state: _Supervision) -> dict[str, EachItems]:
    return {name: entry.listed for name, entry in state.items.items()}


def _spawn(
    launcher: tuple[str, ...],
    spec: Mapping[str, object],
    cwd: Path,
    prompt_limit: int,
    open_files: int,
    environ: Mapping[str, str] | None = None,
) -> subprocess.Popen[bytes]:
    limit = workflow_spec_bytes(prompt_limit)
    encoded = json.dumps(spec).encode("utf-8")
    if len(encoded) > limit:
        raise PratError(
            f"workflow step spec exceeds the {limit} byte limit",
            code=INVALID_ARGUMENTS,
        )
    try:
        spec_file = tempfile.TemporaryFile()  # noqa: SIM115
    except OSError as error:
        if error.errno in {errno.EMFILE, errno.ENFILE}:
            raise
        raise PratError(
            f"cannot create workflow step spec: {plain_reason(error)}",
            code=PROCESS_IO_ERROR,
        ) from error
    with spec_file:
        try:
            spec_file.write(encoded)
            spec_file.seek(0)
        except OSError as error:
            raise PratError(
                f"cannot write workflow step spec: {plain_reason(error)}",
                code=PROCESS_IO_ERROR,
            ) from error
        return subprocess.Popen(
            launcher,
            cwd=cwd,
            stdin=spec_file,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            env={
                **(os.environ if environ is None else environ),
                SPEC_BYTES_VARIABLE: str(limit),
                OPEN_FILES_VARIABLE: str(open_files),
            },
        )


def _spawn_failure(error: OSError, executable: str, cwd: Path, open_files: int) -> StepResult:
    if error.filename is not None and os.fsdecode(error.filename) == os.fsdecode(cwd):
        message = f"cannot enter working directory {str(cwd)!r}: {plain_reason(error)}"
        return synthesized_result("error", PROCESS_IO_ERROR, message)
    if isinstance(error, FileNotFoundError) or error.errno == errno.ENOENT:
        return synthesized_result(
            "error", EXECUTABLE_NOT_FOUND, f"executable {executable!r} was not found"
        )
    if isinstance(error, PermissionError) or error.errno in {errno.EACCES, errno.ENOEXEC}:
        message = f"executable {executable!r} cannot be executed"
        return synthesized_result("error", EXECUTABLE_NOT_EXECUTABLE, message)
    if error.errno in {errno.EMFILE, errno.ENFILE}:
        message = (
            f"too many open files (limit {open_files}); lower max_parallel or raise the limit "
            "with ulimit -n"
        )
        return synthesized_result("error", PROCESS_IO_ERROR, message)
    message = f"cannot start executable {executable!r}: {plain_reason(error)}"
    return synthesized_result("error", PROCESS_IO_ERROR, message)


def _prepare_items(state: _Supervision, step: WorkflowStep, source: str) -> None:
    result = next(
        outcome.result
        for outcome in state.outcomes
        if outcome.step == source and outcome.index is None
    )
    try:
        listed = each_items(step, result)
    except PratError as error:
        failure = synthesized_result("error", error.code, str(error), error.exit_code)
        _record(state, step, None, failure)
        return
    state.items[step.name] = _StepItems(listed, item_labels(listed.items))
    if listed.dropped:
        kept = len(listed.items)
        state.relay.write(
            f"prat: workflow '{state.prepared.name}' step '{step.name}': "
            f"running the first {kept} of {kept + listed.dropped} items\n".encode()
        )
    if not listed.items:
        state.outputs[step.name] = ""


def _record(state: _Supervision, step: WorkflowStep, index: int | None, result: StepResult) -> None:
    outcome = StepOutcome(step.name, result, index)
    state.outcomes.append(outcome)
    if index is None:
        _publish(state, step.name, result)
        return
    instances = state.instances.setdefault(step.name, [])
    instances.append(outcome)
    listed = state.items[step.name].listed
    if result.status != "success":
        state.failed = True
    elif len(instances) == len(listed.items):
        _publish(state, step.name, each_result(step, listed, tuple(instances)))


def _publish(state: _Supervision, name: str, result: StepResult) -> None:
    if result.status == "success":
        state.outputs[name] = result.output
    else:
        state.failed = True


def _tick(state: _Supervision) -> None:
    for key, _ in state.selector.select(_TICK):
        _read(state, key)
    for child in state.running.values():
        _forward(state, child)
    now = time.monotonic()
    expired = [child for child in state.running.values() if now >= child.deadline]
    _teardown(state, expired)
    finished = [
        child
        for child in state.running.values()
        if child not in expired and not child.open_streams and child.process.poll() is not None
    ]
    for child in sorted([*expired, *finished], key=lambda child: child.order):
        del state.running[child.step.name, child.index]
        _record(state, child.step, child.index, _outcome_of(state, child, expired=child in expired))
    state.relay.flush()


def _outcome_of(state: _Supervision, child: _Child, *, expired: bool) -> StepResult:
    if expired:
        if child.stdout:
            state.collected -= len(child.stdout)
        return _backstop(state.prepared.timeouts[child.step.name])
    interrupting = _first_signal(state) if child.signalled else None
    result, kept = _resolved_child_result(
        child.overflow, child.stdout, child.process.returncode, interrupting
    )
    if not kept and child.stdout:
        state.collected -= len(child.stdout)
    return result


def _read(state: _Supervision, key: selectors.SelectorKey) -> None:
    child = cast(_Child, key.data)
    is_stdout = key.fileobj is child.process.stdout
    try:
        chunk = os.read(key.fd, _READ_SIZE)
    except BlockingIOError:
        return
    except OSError:
        chunk = b""
    if not chunk:
        _close_stream(state, child, cast(IO[bytes], key.fileobj))
        if not is_stdout and child.line:
            state.relay.write(child.prefix + bytes(child.line) + b"\n")
            child.line.clear()
        return
    if is_stdout:
        _collect(state, child, chunk)
        return
    child.line.extend(chunk)
    _relay_lines(state, child)


def _collect(state: _Supervision, child: _Child, chunk: bytes) -> None:
    if child.overflow or state.collected + len(chunk) > WORKFLOW_RESULT_BYTES:
        state.collected -= len(child.stdout)
        child.overflow = True
        child.stdout.clear()
        return
    state.collected += len(chunk)
    child.stdout.extend(chunk)


def _relay_lines(state: _Supervision, child: _Child) -> None:
    lines: list[bytes] = []
    while child.line:
        end = child.line.find(b"\n", 0, RELAY_LINE_BYTES)
        if end >= 0:
            lines.append(bytes(child.line[: end + 1]))
            del child.line[: end + 1]
        elif len(child.line) >= RELAY_LINE_BYTES:
            lines.append(bytes(child.line[:RELAY_LINE_BYTES]) + b"\n")
            del child.line[:RELAY_LINE_BYTES]
        else:
            break
    if lines:
        state.relay.write(b"".join(child.prefix + line for line in lines))


def _close_stream(state: _Supervision, child: _Child, stream: IO[bytes]) -> None:
    with suppress(KeyError, ValueError):
        state.selector.unregister(stream)
    stream.close()
    child.open_streams -= 1


def _forward(state: _Supervision, child: _Child) -> None:
    count = len(state.signals)
    for signum in state.signals[child.forwarded : count]:
        chosen = signal.SIGTERM if signum == signal.SIGHUP else signal.Signals(signum)
        if _signal_child(child.process, chosen):
            child.signalled = True
    child.forwarded = count


def _signal_child(process: subprocess.Popen[bytes], chosen: signal.Signals) -> bool:
    if process.poll() is not None:
        return False
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, chosen)
        return True
    return False


def _teardown(state: _Supervision, children: list[_Child]) -> None:
    if not children:
        return
    for child in children:
        for stream in (child.process.stdout, child.process.stderr):
            if stream is not None and not stream.closed:
                _close_stream(state, child, stream)
    processes = [child.process for child in children]
    for _ in range(2):
        live = [process for process in processes if process.poll() is None]
        for process in live:
            _signal_child(process, signal.SIGTERM)
        _wait_all(live, TERMINATE_GRACE)
    for process in processes:
        _signal_child(process, signal.SIGKILL)
        process.wait()


def _wait_all(processes: list[subprocess.Popen[bytes]], grace: float) -> None:
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline and any(process.poll() is None for process in processes):
        time.sleep(_TICK)


def _backstop_seconds(timeout: float) -> float:
    return timeout + 2 * TERMINATE_GRACE + BACKSTOP_SLACK


def _backstop(timeout: float) -> StepResult:
    message = f"exceeded the {_backstop_seconds(timeout):g} second workflow backstop"
    return synthesized_result("timeout", TIMEOUT, message)


def _child_result(
    overflow: bool, stdout: bytes | bytearray, returncode: int, interrupting: int | None
) -> StepResult:
    result, _ = _resolved_child_result(overflow, stdout, returncode, interrupting)
    return result


def _resolved_child_result(
    overflow: bool, stdout: bytes | bytearray, returncode: int, interrupting: int | None
) -> tuple[StepResult, bool]:
    if overflow:
        message = f"step results exceeded the {WORKFLOW_RESULT_BYTES} byte workflow budget"
        return synthesized_result("error", STDOUT_LIMIT_EXCEEDED, message), False
    try:
        result = parse_step_result(stdout)
    except ValueError as error:
        if interrupting is not None:
            return interrupted_result(interrupting), False
        if returncode < 0:
            message = f"died from {signal_cause(-returncode)} without a valid result"
        else:
            message = f"exited with status {returncode} without a valid result: {error}"
        return synthesized_result("error", INTERNAL_ERROR, message), False
    if result.exit_code != returncode:
        message = f"exited with status {returncode} but reported exit code {result.exit_code}"
        return synthesized_result("error", INTERNAL_ERROR, message), False
    return result, True
