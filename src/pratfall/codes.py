import signal
from collections.abc import Mapping
from types import MappingProxyType
from typing import Literal

Code = Literal[
    "executable_not_executable",
    "executable_not_found",
    "internal_error",
    "interrupted",
    "invalid_arguments",
    "invalid_config",
    "native_exit",
    "native_signal",
    "output_encoding",
    "output_io_error",
    "process_io_error",
    "protocol_error",
    "provider_error",
    "stderr_limit_exceeded",
    "stdout_limit_exceeded",
    "timeout",
    "unsupported_platform",
]

EXECUTABLE_NOT_EXECUTABLE: Code = "executable_not_executable"
EXECUTABLE_NOT_FOUND: Code = "executable_not_found"
INTERNAL_ERROR: Code = "internal_error"
INTERRUPTED: Code = "interrupted"
INVALID_ARGUMENTS: Code = "invalid_arguments"
INVALID_CONFIG: Code = "invalid_config"
NATIVE_EXIT: Code = "native_exit"
NATIVE_SIGNAL: Code = "native_signal"
OUTPUT_ENCODING: Code = "output_encoding"
OUTPUT_IO_ERROR: Code = "output_io_error"
PROCESS_IO_ERROR: Code = "process_io_error"
PROTOCOL_ERROR: Code = "protocol_error"
PROVIDER_ERROR: Code = "provider_error"
STDERR_LIMIT_EXCEEDED: Code = "stderr_limit_exceeded"
STDOUT_LIMIT_EXCEEDED: Code = "stdout_limit_exceeded"
TIMEOUT: Code = "timeout"
UNSUPPORTED_PLATFORM: Code = "unsupported_platform"

FAILURE_EXIT = 1
USAGE_EXIT = 2
TIMEOUT_EXIT = 124
NOT_EXECUTABLE_EXIT = 126
NOT_FOUND_EXIT = 127
SIGNAL_EXIT_BASE = 128

EXIT_CODES: Mapping[Code, int] = MappingProxyType(
    {
        EXECUTABLE_NOT_EXECUTABLE: NOT_EXECUTABLE_EXIT,
        EXECUTABLE_NOT_FOUND: NOT_FOUND_EXIT,
        INTERNAL_ERROR: FAILURE_EXIT,
        INVALID_ARGUMENTS: USAGE_EXIT,
        INVALID_CONFIG: USAGE_EXIT,
        OUTPUT_ENCODING: FAILURE_EXIT,
        OUTPUT_IO_ERROR: FAILURE_EXIT,
        PROCESS_IO_ERROR: FAILURE_EXIT,
        PROTOCOL_ERROR: FAILURE_EXIT,
        PROVIDER_ERROR: FAILURE_EXIT,
        STDERR_LIMIT_EXCEEDED: FAILURE_EXIT,
        STDOUT_LIMIT_EXCEEDED: FAILURE_EXIT,
        TIMEOUT: TIMEOUT_EXIT,
        UNSUPPORTED_PLATFORM: FAILURE_EXIT,
    }
)


_RESERVED_EXITS = frozenset({USAGE_EXIT, TIMEOUT_EXIT, NOT_EXECUTABLE_EXIT, NOT_FOUND_EXIT})


def exit_code_for(code: Code) -> int:
    return EXIT_CODES.get(code, FAILURE_EXIT)


def native_exit_code_for(native_exit: int) -> int:
    reserved = native_exit in _RESERVED_EXITS or native_exit >= SIGNAL_EXIT_BASE
    return FAILURE_EXIT if reserved else native_exit


def signal_name(signum: int) -> str | None:
    try:
        return signal.Signals(signum).name
    except ValueError:
        return None


def signal_cause(signum: int) -> str:
    name = signal_name(signum)
    return f"signal {signum}" if name is None else f"{name} (signal {signum})"


def interrupted_by(signum: int) -> str:
    return f"interrupted by {signal_cause(signum)}"
