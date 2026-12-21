from collections.abc import Iterable
from difflib import get_close_matches

from pratfall.codes import Code, exit_code_for


class PratError(Exception):
    def __init__(
        self, message: str, *, code: Code = "invalid_config", option: str | None = None
    ) -> None:
        super().__init__(message)
        self.option = option
        self.code = code
        self.exit_code = exit_code_for(code)


def did_you_mean(value: str, candidates: Iterable[str], otherwise: str = "") -> str:
    choices = sorted(set(candidates))
    matches = get_close_matches(value, choices, n=1, cutoff=0.75) or [
        choice for choice in choices if _transposed(value, choice)
    ]
    if matches:
        return f"; did you mean '{matches[0]}'?"
    return f"; {otherwise}" if otherwise else ""


def _transposed(value: str, candidate: str) -> bool:
    return len(value) == len(candidate) and any(
        value[:index] + value[index + 1] + value[index] + value[index + 2 :] == candidate
        for index in range(len(value) - 1)
    )


def plain_reason(error: Exception) -> str:
    if isinstance(error, OSError) and error.strerror:
        return error.strerror[:1].lower() + error.strerror[1:]
    return str(error)


def reason_with_path(error: Exception) -> str:
    filename = error.filename if isinstance(error, OSError) else None
    return plain_reason(error) if filename is None else f"{filename}: {plain_reason(error)}"
