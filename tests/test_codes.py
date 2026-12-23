import signal
from typing import get_args

import pytest

from pratfall.codes import (
    EXIT_CODES,
    FAILURE_EXIT,
    Code,
    exit_code_for,
    interrupted_by,
    native_exit_code_for,
    signal_cause,
    signal_name,
)


def test_exit_codes_cover_every_code_except_signal_and_native_codes() -> None:
    assert set(EXIT_CODES) | {"interrupted", "native_exit", "native_signal"} == set(get_args(Code))


def test_exit_code_for_defaults_unmapped_codes_to_failure() -> None:
    assert exit_code_for("interrupted") == FAILURE_EXIT
    assert exit_code_for("native_exit") == FAILURE_EXIT
    assert exit_code_for("native_signal") == FAILURE_EXIT


@pytest.mark.parametrize(
    ("native", "expected"),
    [
        (1, 1),
        (2, 1),
        (3, 3),
        (123, 123),
        (124, 1),
        (125, 125),
        (126, 1),
        (127, 1),
        (128, 1),
        (130, 1),
        (255, 1),
    ],
)
def test_native_exit_code_for_remaps_reserved_and_signal_statuses(
    native: int, expected: int
) -> None:
    assert native_exit_code_for(native) == expected


def test_signal_cause_and_interrupted_by_format_known_and_unknown_signals() -> None:
    assert signal_name(signal.SIGINT) == "SIGINT"
    assert signal_cause(signal.SIGINT) == f"SIGINT (signal {int(signal.SIGINT)})"
    assert interrupted_by(signal.SIGINT) == f"interrupted by SIGINT (signal {int(signal.SIGINT)})"
    assert signal_name(999) is None
    assert signal_cause(999) == "signal 999"
    assert interrupted_by(999) == "interrupted by signal 999"
