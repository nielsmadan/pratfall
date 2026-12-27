import errno
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import termios
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, NamedTuple

from pratfall.errors import PratError, reason_with_path
from pratfall.interruption import InterruptionState
from pratfall.limits import FINAL_DRAIN_GRACE, TERMINATE_GRACE
from pratfall.prompt_input import MAX_PROMPT, PromptLimit, input_signal_handlers, read_edited_prompt

_EDITOR_LAUNCH = """
import os, signal, sys
errors = int(sys.argv[1])
os.set_inheritable(errors, False)
name = ''
try:
    previous = signal.signal(signal.SIGTTOU, signal.SIG_IGN)
    os.tcsetpgrp(0, os.getpgrp())
    signal.signal(signal.SIGTTOU, previous)
    name = sys.argv[2] + ': '
    os.execvp(sys.argv[2], sys.argv[2:])
except OSError as error:
    reason = error.strerror or str(error)
    detail = name + reason[:1].lower() + reason[1:]
    os.write(errors, detail.encode('utf-8', errors='replace')[:4096])
    sys.exit(127 if isinstance(error, FileNotFoundError) else 126)
"""
_NO_TERMINAL = {errno.ENXIO, errno.ENODEV, errno.ENOENT}


def edit_prompt(
    draft: bytes,
    invocation_cwd: Path,
    environ: Mapping[str, str],
    limit: PromptLimit = MAX_PROMPT,
    flag: str = "-e",
) -> bytes:
    state = InterruptionState()
    with input_signal_handlers(state):
        try:
            command = _editor_command(environ)
            with tempfile.TemporaryDirectory(prefix="prat-edit-") as directory:
                with tempfile.NamedTemporaryFile(dir=directory, suffix=".md", delete=False) as file:
                    file.write(draft)
                    path = Path(file.name)
                _edit([*command, str(path)], invocation_cwd, state, flag)
                return read_edited_prompt(path, state, limit)
        except termios.error as error:
            detail = (
                error.args[1]
                if len(error.args) > 1 and isinstance(error.args[1], str) and error.args[1]
                else str(error)
            )
            reason = detail[:1].lower() + detail[1:]
            raise PratError(f"cannot edit prompt: {reason}", code="invalid_arguments") from error
        except (OSError, ValueError) as error:
            raise PratError(
                f"cannot edit prompt: {reason_with_path(error)}", code="invalid_arguments"
            ) from error


def _editor_command(environ: Mapping[str, str]) -> list[str]:
    value = next(
        (value for name in ("VISUAL", "EDITOR") if (value := environ.get(name, "")).strip()),
        "vi",
    )
    try:
        command = shlex.split(value)
    except ValueError as error:
        reason = str(error)
        raise PratError(
            f"cannot edit prompt: {reason[:1].lower()}{reason[1:]}", code="invalid_arguments"
        ) from error
    if not command or not command[0] or any("\0" in part for part in command):
        raise PratError("editor command must contain a valid executable", code="invalid_arguments")
    return command


@contextmanager
def _terminal_ownership_change() -> Iterator[None]:
    previous = signal.signal(signal.SIGTTOU, signal.SIG_IGN)
    try:
        yield
    finally:
        signal.signal(signal.SIGTTOU, previous)


def _edit(command: list[str], invocation_cwd: Path, state: InterruptionState, flag: str) -> None:
    descriptor = _open_terminal(flag)
    try:
        foreground = os.tcgetpgrp(descriptor)
        attributes = termios.tcgetattr(descriptor)
        terminal = _Terminal(descriptor, foreground, attributes)
        _run_editor(command, invocation_cwd, terminal, state)
    finally:
        os.close(descriptor)


def _open_terminal(flag: str) -> int:
    try:
        return os.open("/dev/tty", os.O_RDWR | getattr(os, "O_CLOEXEC", 0))
    except OSError as error:
        if error.errno not in _NO_TERMINAL:
            raise
        raise PratError(
            f"{flag}: editing needs a terminal; no controlling terminal is available",
            code="invalid_arguments",
        ) from error


class _Terminal(NamedTuple):
    descriptor: int
    foreground: int
    attributes: list[Any]


def _restore_terminal(terminal: _Terminal) -> None:
    with _terminal_ownership_change():
        try:
            os.tcsetpgrp(terminal.descriptor, terminal.foreground)
        finally:
            termios.tcsetattr(terminal.descriptor, termios.TCSANOW, terminal.attributes)


def _run_editor(
    command: list[str], invocation_cwd: Path, terminal: _Terminal, state: InterruptionState
) -> None:
    if state.received is not None:
        return
    descriptor = terminal.descriptor
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as errors, os.fdopen(write_fd, "wb") as report:
        process = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", _EDITOR_LAUNCH, str(write_fd), *command],
            cwd=invocation_cwd,
            stdin=descriptor,
            stdout=descriptor,
            stderr=descriptor,
            process_group=0,
            pass_fds=(write_fd,),
        )
        report.close()
        released = False
        try:
            code = _wait_editor(process, state, terminal)
            if code is None:
                released = True
                return
            detail = (
                errors.read(4096).decode("utf-8", errors="replace")
                if state.received is None
                else ""
            )
            state.received = _editor_outcome(code, detail, state.received)
        finally:
            try:
                _cleanup(process, state)
            finally:
                if not released:
                    _restore_terminal(terminal)


def _editor_outcome(code: int, detail: str, received: int | None) -> int | None:
    if received is not None:
        return received
    if detail:
        raise PratError(f"cannot edit prompt: {detail}", code="invalid_arguments")
    if code in (-signal.SIGINT, -signal.SIGTERM, -signal.SIGHUP):
        return -code
    if code != 0:
        raise PratError(f"editor exited with status {code}", code="invalid_arguments")
    return None


def _wait_editor(
    process: subprocess.Popen[bytes], state: InterruptionState, terminal: _Terminal
) -> int | None:
    while state.received is None:
        if process.returncode is not None:
            return process.returncode
        pid, status = os.waitpid(process.pid, os.WNOHANG | os.WUNTRACED)
        if pid:
            if os.WIFSTOPPED(status):
                resumed = os.WSTOPSIG(status) in (signal.SIGTTIN, signal.SIGTTOU) or (
                    _suspend_with(process.pid, terminal, state)
                )
                if not resumed:
                    return None
                _signal_group(process.pid, signal.SIGCONT)
            else:
                process.returncode = os.waitstatus_to_exitcode(status)
                return process.returncode
        time.sleep(0.02)
    return 0


def _suspend_with(editor: int, terminal: _Terminal, state: InterruptionState) -> bool:
    editor_attributes = termios.tcgetattr(terminal.descriptor)
    with _terminal_ownership_change():
        os.tcsetpgrp(terminal.descriptor, terminal.foreground)
        termios.tcsetattr(terminal.descriptor, termios.TCSANOW, terminal.attributes)
    os.kill(0, signal.SIGTSTP)
    while (
        state.received is None
        and os.tcgetpgrp(terminal.descriptor) != terminal.foreground
        and signal.getsignal(signal.SIGTTIN) is not signal.SIG_IGN
    ):
        os.kill(0, signal.SIGTTIN)
    if state.received is not None:
        return os.tcgetpgrp(terminal.descriptor) == terminal.foreground
    with _terminal_ownership_change():
        termios.tcsetattr(terminal.descriptor, termios.TCSANOW, editor_attributes)
        os.tcsetpgrp(terminal.descriptor, editor)
    return True


def _signal_group(group: int, chosen: signal.Signals) -> None:
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(group, chosen)


def _group_exists(group: int) -> bool:
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _cleanup(process: subprocess.Popen[bytes], state: InterruptionState) -> None:
    start = time.monotonic()
    _signal_group(process.pid, signal.SIGTERM)
    _signal_group(process.pid, signal.SIGCONT)
    killed = False
    while True:
        reaped = process.poll() is not None
        if not _group_exists(process.pid) and reaped:
            return
        elapsed = time.monotonic() - start
        if not killed and (state.repeated or elapsed >= TERMINATE_GRACE):
            _signal_group(process.pid, signal.SIGKILL)
            killed = True
        if elapsed >= TERMINATE_GRACE + FINAL_DRAIN_GRACE:
            raise PratError("could not clean up editor process group", code="invalid_arguments")
        time.sleep(0.02)
