import atexit
import json
import os
import shlex
import sys
import time
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import ClassVar, Literal, NamedTuple, Protocol, TextIO

from pratfall.codes import INTERNAL_ERROR, exit_code_for
from pratfall.errors import PratError, plain_reason
from pratfall.limits import DEFAULT_MAX_PARALLEL, WORKFLOW_EACH_ITEMS
from pratfall.models import (
    SCHEMA_VERSION,
    Activity,
    Config,
    Invocation,
    ResolvedProfile,
    ResultError,
    WorkflowStep,
)
from pratfall.nonblocking import (
    POST_RUN_WAIT,
    TRUNCATION_NOTE,
    TRUNCATION_NOTE_WAIT,
    write_nonblocking,
)
from pratfall.notify import format_duration
from pratfall.prompt_input import PromptLimit, argument_limit_text, size_text

Which = Callable[[str], str | None]

ACTIVITY_LABELS: Mapping[Activity, str] = MappingProxyType(
    {
        "starting": "starting",
        "working": "working",
        "reasoning": "reasoning",
        "tool": "using tools",
        "answering": "answering",
        "finishing": "finishing",
    }
)


def _error_payload(error: PratError) -> dict[str, object]:
    return {
        "status": "error",
        "exit_code": error.exit_code,
        "error": {"code": error.code, "message": str(error)},
    }


def _problem_records(problems: Sequence[PratError]) -> list[dict[str, object]]:
    return [{"code": problem.code, "message": str(problem)} for problem in problems]


def _problems_error(problems: Sequence[PratError]) -> PratError:
    return PratError("; ".join(map(str, problems)), code=problems[0].code)


@dataclass
class _StdoutLatch:
    emitted: bool = False


def _emit(
    payload: dict[str, object],
    lines: list[str],
    *,
    json_mode: bool,
    latch: _StdoutLatch | None = None,
) -> None:
    if json_mode:
        _emit_json({"schema_version": SCHEMA_VERSION, **payload}, latch)
    else:
        for line in lines:
            if latch is None:
                print(line)
            else:
                _emit_stdout(line, latch)


# devnull replacements assigned to sys.stdout/stderr stay referenced for the
# process lifetime, so a broken-stream recovery is not garbage-collected and
# closed under the test harness (pytest hooks ResourceWarning on the GC close).
_DEVNULL_STREAMS: dict[str, TextIO] = {}


def _close_devnull_streams() -> None:
    while _DEVNULL_STREAMS:
        _, stream = _DEVNULL_STREAMS.popitem()
        with suppress(OSError):
            stream.close()


atexit.register(_close_devnull_streams)


def each_options(step: WorkflowStep) -> list[str]:
    if step.each is None:
        return []
    candidates = (
        (f"each={step.each}", True),
        (f"split={step.split}", step.split != "lines"),
        (f"as={step.as_parameter}", step.as_parameter is not None),
        (f"max_parallel={step.max_parallel}", step.max_parallel != DEFAULT_MAX_PARALLEL),
        (f"max_items={step.max_items}", step.max_items != WORKFLOW_EACH_ITEMS),
        ("overflow=truncate", step.overflow == "truncate"),
    )
    return [option for option, shown in candidates if shown]


def each_fields(step: WorkflowStep) -> dict[str, object]:
    return {
        "each": step.each,
        "split": None if step.each is None else step.split,
        "as": step.as_parameter,
        "max_parallel": None if step.each is None else step.max_parallel,
        "max_items": None if step.each is None else step.max_items,
        "overflow": None if step.each is None else step.overflow,
    }


_CONTROL_ESCAPES: Mapping[int, str] = MappingProxyType(
    {code: f"\\x{code:02x}" for code in (*range(0x20), *range(0x7F, 0xA0)) if code != ord("\t")}
    | {ord("\n"): "\\n", ord("\r"): "\\r"}
    | {code: f"\\u{code:04x}" for code in (*range(0x202A, 0x202F), *range(0x2066, 0x206A))}
)
_PREVIEW_ESCAPES: Mapping[int, str] = MappingProxyType(
    {code: text for code, text in _CONTROL_ESCAPES.items() if code != ord("\n")}
)


def _escape_controls(text: str) -> str:
    return text.translate(_CONTROL_ESCAPES)


_TABLE_ESCAPES: Mapping[int, str] = MappingProxyType({**_CONTROL_ESCAPES, ord("\t"): "\\t"})
_MIN_CUT_WIDTH = 20


def display_width(text: str) -> int:
    return sum(_char_width(char) for char in text)


def _char_width(char: str) -> int:
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1


def _cut(text: str, width: int) -> str:
    if display_width(text) <= width:
        return text
    kept: list[str] = []
    used = 0
    for char in text:
        used += _char_width(char)
        if used > width - 1:
            break
        kept.append(char)
    return "".join(kept) + "…"


def _pad(text: str, width: int) -> str:
    return text + " " * (width - display_width(text))


def render_table(
    rows: Sequence[Sequence[str]], *, cut: int | None = None, width: int | None = None
) -> list[str]:
    cells = [[cell.translate(_TABLE_ESCAPES) or "-" for cell in row] for row in rows]
    widths = [max(display_width(row[index]) for row in cells) for index in range(len(cells[0]))]
    if cut is not None and width is not None:
        others = sum(widths) - widths[cut] + 2 * (len(widths) - 1)
        widths[cut] = min(widths[cut], max(width - others, _MIN_CUT_WIDTH))
        cells = [
            [_cut(cell, widths[cut]) if index == cut else cell for index, cell in enumerate(row)]
            for row in cells
        ]
    return [
        "  ".join(
            [*(_pad(cell, size) for cell, size in zip(row[:-1], widths, strict=False)), row[-1]]
        )
        for row in cells
    ]


type Tone = Literal["failure", "warning", "plain"]
_TONE_CODES: Mapping[Tone, str] = MappingProxyType({"failure": "1;31", "warning": "33"})


def colour_enabled(environ: Mapping[str, str], *, tty: bool) -> bool:
    if environ.get("NO_COLOR") or environ.get("TERM") == "dumb":
        return False
    return tty or environ.get("CLICOLOR_FORCE", "") not in {"", "0"}


def labelled(tone: Tone, message: str, *, colour: bool) -> str:
    code = _TONE_CODES.get(tone)
    label = f"\x1b[{code}mprat:\x1b[0m" if colour and code is not None else "prat:"
    return f"{label} {_escape_controls(message)}\n"


def _stderr_colour(
    environ: Mapping[str, str] | None = None, *, stderr_is_tty: bool | None = None
) -> bool:
    return colour_enabled(
        os.environ if environ is None else environ,
        tty=_stderr_is_tty() if stderr_is_tty is None else stderr_is_tty,
    )


def _print_diagnostic(
    message: object,
    tone: Tone = "failure",
    *,
    environ: Mapping[str, str] | None = None,
    stderr_is_tty: bool | None = None,
) -> None:
    sys.stderr.write(
        labelled(
            tone,
            str(message),
            colour=_stderr_colour(environ, stderr_is_tty=stderr_is_tty),
        )
    )


class _Diagnostics(Protocol):
    start_errors: ClassVar[tuple[type[Exception], ...]]
    write_errors: ClassVar[tuple[type[Exception], ...]]

    def open(self) -> None: ...

    def close(self) -> None: ...

    def progress_callback(self) -> Callable[[int, Activity], None] | None: ...

    def after_run(self) -> None: ...

    def fail(self) -> None: ...

    def line(self, value: str) -> None: ...

    def text(self, value: str) -> None: ...

    def bytes(self, value: bytes) -> None: ...

    def flush(self) -> None: ...


class _StreamDiagnostics:
    start_errors: ClassVar[tuple[type[Exception], ...]] = (OSError, ValueError)
    write_errors: ClassVar[tuple[type[Exception], ...]] = (OSError, ValueError)

    def __init__(self) -> None:
        self.failed = False

    def open(self) -> None:
        return None

    def close(self) -> None:
        return None

    def progress_callback(self) -> Callable[[int, Activity], None] | None:
        return None

    def after_run(self) -> None:
        return None

    def fail(self) -> None:
        self.failed = True
        _silence_broken_stream("stderr")

    def line(self, value: str) -> None:
        if self.failed:
            return
        print(_escape_controls(value), file=sys.stderr)

    def text(self, value: str) -> None:
        if self.failed:
            return
        sys.stderr.write(value)

    def bytes(self, value: bytes) -> None:
        if self.failed:
            return
        stream = getattr(sys.stderr, "buffer", None)
        if stream is None:
            sys.stderr.write(value.decode("utf-8"))
        else:
            stream.write(value)

    def flush(self) -> None:
        if self.failed:
            return
        sys.stderr.flush()


class _ProgressDiagnostics:
    start_errors: ClassVar[tuple[type[Exception], ...]] = (AttributeError, OSError, ValueError)
    write_errors: ClassVar[tuple[type[Exception], ...]] = (OSError,)

    def __init__(self) -> None:
        self.failed = False
        self.fd: int | None = None
        self.deadline: float | None = None
        self.truncation: bytes | None = None

    def open(self) -> None:
        if self.fd is None:
            self.fd = sys.stderr.fileno()

    def close(self) -> None:
        self.fd = None

    def progress_callback(self) -> Callable[[int, Activity], None] | None:
        return self.progress

    def after_run(self) -> None:
        self.deadline = time.monotonic() + POST_RUN_WAIT

    def fail(self) -> None:
        self.failed = True

    def line(self, value: str) -> None:
        self.text(_escape_controls(value) + "\n")

    def text(self, value: str) -> None:
        self.bytes(value.encode("utf-8", errors="replace"))

    def bytes(self, value: bytes) -> None:
        descriptor = self.fd
        if self.failed or self.truncation is not None or descriptor is None:
            return
        try:
            written = write_nonblocking(descriptor, value, self.deadline)
        except OSError:
            self.failed = True
            raise
        if self.deadline is not None and written < len(value):
            cut = written > 0 and value[written - 1] != ord("\n")
            self.truncation = (b"\n" if cut else b"") + TRUNCATION_NOTE

    def flush(self) -> None:
        descriptor, note = self.fd, self.truncation
        if self.failed or descriptor is None or not note:
            return
        self.truncation = b""
        try:
            write_nonblocking(descriptor, note, time.monotonic() + TRUNCATION_NOTE_WAIT)
        except OSError:
            self.failed = True
            raise

    def progress(self, elapsed_ms: int, category: Activity) -> None:
        self.line(f"prat: {format_duration(elapsed_ms)} {ACTIVITY_LABELS[category]}")


def _diagnostics_for(*, progress: bool) -> _Diagnostics:
    return _ProgressDiagnostics() if progress else _StreamDiagnostics()


def _emit_config_warnings(
    config: Config,
    diagnostics: _Diagnostics,
    environ: Mapping[str, str] | None = None,
    *,
    stderr_is_tty: bool | None = None,
) -> None:
    if not config.warnings:
        return
    start_errors: tuple[type[Exception], ...] = (*diagnostics.start_errors, AttributeError)
    write_errors: tuple[type[Exception], ...] = (*diagnostics.write_errors, AttributeError)
    try:
        diagnostics.open()
    except start_errors as error:
        diagnostics.close()
        diagnostics.fail()
        raise PratError(
            f"cannot write config warnings: {plain_reason(error)}", code="output_io_error"
        ) from error
    try:
        colour = _stderr_colour(environ, stderr_is_tty=stderr_is_tty)
        for warning in config.warnings:
            diagnostics.text(labelled("warning", f"warning: {warning}", colour=colour))
        diagnostics.flush()
    except write_errors as error:
        diagnostics.close()
        diagnostics.fail()
        raise PratError(
            f"cannot write config warnings: {plain_reason(error)}", code="output_io_error"
        ) from error


def _guard[T](action: Callable[[], T], recover: Callable[[Exception], T]) -> T:
    try:
        return action()
    except BrokenPipeError:
        raise
    except Exception as error:  # noqa: BLE001 - last resort so no failure escapes as a traceback
        return recover(error)


def _printable(error: Exception) -> str:
    text = _guard(lambda: f"{type(error).__name__}: {error}", lambda _: type(error).__name__)
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _internal_message(error: Exception) -> str:
    return f"unexpected failure: {_printable(error)}"


def _stderr_is_tty() -> bool:
    try:
        return sys.stderr.isatty()
    except (AttributeError, ValueError, OSError):
        return False


def stderr_is_tty() -> bool:
    return _stderr_is_tty()


def _stdin_is_tty() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError, OSError):
        return False


def _stdout_is_tty() -> bool:
    try:
        return sys.stdout.isatty()
    except (AttributeError, ValueError, OSError):
        return False


def _status_lines(*, progress: bool, stderr_is_tty: bool | None = None) -> bool:
    return progress or (_stderr_is_tty() if stderr_is_tty is None else stderr_is_tty)


def _presentation_error(error: Exception) -> ResultError:
    return ResultError(
        "output_io_error", f"cannot write diagnostics to stderr: {plain_reason(error)}"
    )


def _internal_failure(
    error: Exception,
    payload: Callable[[str], Mapping[str, object]],
    latch: _StdoutLatch,
    *,
    json_mode: bool,
) -> int:
    message = _internal_message(error)
    with suppress(OSError, ValueError):
        if json_mode and not latch.emitted:
            _emit_json(payload(message), latch)
        else:
            _print_diagnostic(message)
    return exit_code_for(INTERNAL_ERROR)


_SCHEMA_TRANSPORT_TEXT: Mapping[str, str] = MappingProxyType(
    {"file": "temporary prepared file", "inline": "inline JSON"}
)


class PromptPreview(NamedTuple):
    text: bytes
    limit: PromptLimit
    limit_origin: str


class PreviewParts(NamedTuple):
    payload: dict[str, object]
    lines: list[str]
    stdin: str
    warnings: tuple[str, ...] = ()


def preview_parts(
    resolved: ResolvedProfile, invocation: Invocation, cwd: Path, prompt: PromptPreview
) -> PreviewParts:
    argv = list(invocation.argv)
    schema = resolved.prepared_schema
    if schema is not None and schema.path is not None:
        argv = [arg.replace(schema.path, "<temporary prepared schema>") for arg in argv]
    payload = {
        "schema_version": SCHEMA_VERSION,
        "dry_run": True,
        "agent": resolved.agent.name,
        "profile": resolved.profile,
        "model": resolved.options.model,
        "fast": resolved.options.fast,
        "argv": argv,
        "cwd": str(cwd),
        "timeout": resolved.options.timeout,
        "max_prompt": prompt.limit.size,
        "stdin_bytes": len(invocation.stdin),
        "prompt": prompt.text.decode("utf-8"),
    }
    public_env = tuple(item for item in invocation.env if item[0] not in invocation.private_env)
    if public_env:
        payload["env"] = dict(public_env)
    if invocation.private_env:
        payload["env_names"] = list(invocation.private_env)
    transport = None if schema is None else "file" if schema.path else "inline"
    if transport is not None:
        payload["schema"] = resolved.options.schema
        payload["schema_transport"] = transport
    fast = "native" if resolved.options.fast is None else str(resolved.options.fast).lower()
    command = (
        ["env", *(f"{key}={value}" for key, value in public_env), *argv] if public_env else argv
    )
    lines = [
        f"command: {shlex.join(command)}",
        *([f"env: {', '.join(invocation.private_env)}"] if invocation.private_env else []),
        *(
            [f"schema: {resolved.options.schema} ({_SCHEMA_TRANSPORT_TEXT[transport]})"]
            if transport is not None
            else []
        ),
        f"cwd: {cwd}",
        f"timeout: {_timeout_text(resolved.options.timeout)}",
        f"max_prompt: {_max_prompt_text(prompt.limit, prompt.limit_origin)}",
        f"fast: {fast}",
        f"stdin: {len(invocation.stdin)} bytes",
    ]
    return PreviewParts(
        payload,
        [line.translate(_PREVIEW_ESCAPES) for line in lines],
        invocation.stdin.decode("utf-8").translate(_PREVIEW_ESCAPES),
    )


def _preview(
    resolved: ResolvedProfile,
    invocation: Invocation,
    cwd: Path,
    latch: _StdoutLatch,
    *,
    json_mode: bool,
    prompt: PromptPreview,
) -> None:
    parts = preview_parts(resolved, invocation, cwd, prompt)
    if json_mode:
        _emit_json(parts.payload, latch)
        return
    stdin = ["prompt:", parts.stdin] if parts.stdin else []
    _emit_stdout("\n".join([*parts.lines, *stdin]), latch)


def _emit_stdout(text: str, latch: _StdoutLatch) -> None:
    committed = True
    try:
        print(text)
    except UnicodeEncodeError:
        committed = False
        raise
    finally:
        latch.emitted = latch.emitted or committed


def _emit_json(payload: Mapping[str, object], latch: _StdoutLatch | None = None) -> None:
    text = json.dumps(payload, ensure_ascii=False)
    if latch is None:
        print(text)
    else:
        _emit_stdout(text, latch)


def _emit_result(result: dict[str, object], latch: _StdoutLatch, *, json_mode: bool) -> None:
    if json_mode:
        _emit_json(result, latch)
        return
    output = result["output"]
    if isinstance(output, str) and output:
        _emit_stdout(output.removesuffix("\n"), latch)


def _silence_broken_stream(name: Literal["stdout", "stderr"]) -> None:
    descriptor = os.open(os.devnull, os.O_WRONLY)
    target: int | None = None
    try:
        try:
            target = getattr(sys, name).fileno()
            os.dup2(descriptor, target)
        except (AttributeError, OSError, ValueError):
            previous = _DEVNULL_STREAMS.get(name)
            if previous is not None:
                with suppress(OSError):
                    previous.close()
            replacement = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
            _DEVNULL_STREAMS[name] = replacement
            setattr(sys, name, replacement)
        with suppress(OSError, ValueError):
            getattr(sys, name).flush()
    finally:
        if descriptor != target:
            os.close(descriptor)


def _flush_stdout() -> bool:
    try:
        sys.stdout.flush()
    except OSError:
        _silence_broken_stream("stdout")
        return False
    return True


def _max_prompt_text(limit: PromptLimit, origin: str) -> str:
    if limit.agent is None:
        return f"{size_text(limit.size)} ({origin})"
    return argument_limit_text(limit)


def _timeout_text(timeout: float | None) -> str:
    return f"{timeout:g}s" if timeout else "none"
