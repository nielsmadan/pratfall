import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import BinaryIO

from pratfall.cli.parsing import (
    SELECTOR_REQUIRED,
    _json_requested,
    _management_mode,
    build_parser,
    json_help_path,
    parse_management,
    prat_version,
    version_json_requested,
)
from pratfall.cli.presentation import (
    _emit,
    _error_payload,
    _guard,
    _internal_failure,
    _print_diagnostic,
    _silence_broken_stream,
    _stdin_is_tty,
    _StdoutLatch,
)
from pratfall.cli.shell_completion import _complete_command
from pratfall.codes import INTERNAL_ERROR, OUTPUT_IO_ERROR, exit_code_for
from pratfall.errors import PratError, plain_reason
from pratfall.limits import DEFAULT_MAX_PROMPT, WORKFLOW_WATCHDOG_INTERVAL, workflow_spec_bytes
from pratfall.models import SCHEMA_VERSION


def _watch_parent(
    original: int,
    interval: float,
    terminate: Callable[[], None],
    *,
    getppid: Callable[[], int] = os.getppid,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    while getppid() == original:
        sleep(interval)
    terminate()


def _start_parent_watchdog(parent: int) -> None:
    watcher = threading.Thread(
        target=_watch_parent,
        args=(parent, WORKFLOW_WATCHDOG_INTERVAL, lambda: os.kill(os.getpid(), signal.SIGTERM)),
        daemon=True,
    )
    watcher.start()


def _detach_stdin() -> BinaryIO:
    spec = os.fdopen(os.dup(0), "rb")
    null = os.open(os.devnull, os.O_RDONLY)
    try:
        os.dup2(null, 0)
    finally:
        os.close(null)
    return spec


def _step_entry() -> int:
    from pratfall.cli.dispatch import _step_command, _step_failure  # noqa: PLC0415
    from pratfall.workflow_supervisor import (  # noqa: PLC0415
        OPEN_FILES_VARIABLE,
        SPEC_BYTES_VARIABLE,
        restore_open_files,
    )

    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    restore_open_files(os.environ.pop(OPEN_FILES_VARIABLE, ""))
    if _stdin_is_tty():
        error = PratError("'__step' is internal; workflows run it", code="invalid_arguments")
        _print_diagnostic(error)
        return error.exit_code
    try:
        spec = _detach_stdin()
    except OSError as error:
        return _step_failure(
            PratError(
                f"cannot set up workflow step input: {plain_reason(error)}",
                code="invalid_arguments",
            )
        )
    spec_bytes = _spec_bytes(os.environ.pop(SPEC_BYTES_VARIABLE, ""))
    with spec:
        return _step_command(spec, Path.cwd(), os.environ, _start_parent_watchdog, spec_bytes)


def _spec_bytes(value: str) -> int:
    return (
        int(value)
        if value.isascii() and value.isdigit()
        else workflow_spec_bytes(DEFAULT_MAX_PROMPT)
    )


def _management_internal_payload(message: str) -> dict[str, object]:
    return {
        "schema_version": SCHEMA_VERSION,
        **_error_payload(PratError(message, code=INTERNAL_ERROR)),
    }


def _run_management(arguments: list[str], latch: _StdoutLatch) -> int:
    try:
        if version_json_requested(arguments):
            _emit({"version": prat_version()}, [], json_mode=True, latch=latch)
            return 0
        help_path = json_help_path(arguments)
        if help_path is not None:
            from pratfall.cli.dispatch import _emit_command_help  # noqa: PLC0415

            _emit_command_help(help_path, json_mode=True, latch=latch)
            return 0
        args = parse_management(arguments)
        if args.command is None:
            if arguments or not _stdin_is_tty():
                raise PratError(SELECTOR_REQUIRED, code="invalid_arguments")
            build_parser().print_help()
            return 0
        from pratfall.cli.dispatch import _dispatch  # noqa: PLC0415

        return _dispatch(args, Path.cwd(), os.environ, latch)
    except PratError as error:
        if _json_requested(arguments):
            _emit(_error_payload(error), [], json_mode=True, latch=latch)
        else:
            _print_diagnostic(error)
        return error.exit_code


def _main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["__complete"]:
        return _complete_command(arguments[1:], os.environ)
    if arguments[:1] == ["__step"]:
        return _step_entry()
    if not _management_mode(arguments):
        from pratfall.cli.dispatch import _run_command  # noqa: PLC0415

        return _run_command(arguments, Path.cwd(), os.environ, stdin=sys.stdin)
    latch = _StdoutLatch()
    return _guard(
        lambda: _run_management(arguments, latch),
        lambda error: _internal_failure(
            error,
            _management_internal_payload,
            latch,
            json_mode=_json_requested(arguments),
        ),
    )


def _flush_stdout() -> bool:
    try:
        sys.stdout.flush()
    except OSError:
        _silence_broken_stream("stdout")
        return False
    return True


def main(argv: Sequence[str] | None = None) -> int:
    try:
        try:
            exit_code = _main(argv)
        except SystemExit:
            if not _flush_stdout():
                return exit_code_for(OUTPUT_IO_ERROR)
            raise
        if not _flush_stdout():
            return exit_code_for(OUTPUT_IO_ERROR)
    except BrokenPipeError:
        _silence_broken_stream("stdout")
        return 1
    return exit_code
