import os
import stat
from collections.abc import Mapping
from pathlib import Path

from pratfall.errors import PratError, plain_reason
from pratfall.models import OptionOrigin


def home_directory(env: Mapping[str, str]) -> Path:
    home = env.get("HOME")
    return Path(home) if home else Path.home()


def expand_home(value: str | Path, env: Mapping[str, str]) -> Path:
    text = str(value)
    if text == "~" or text.startswith("~/"):
        return home_directory(env) / text[2:]
    return Path(text).expanduser()


def resolve_path(value: str, base: Path, origin: OptionOrigin, env: Mapping[str, str]) -> str:
    return str(base / expand_path(value, origin, env))


def expand_path(value: str, origin: OptionOrigin, env: Mapping[str, str]) -> Path:
    try:
        return expand_home(value, env)
    except RuntimeError as error:
        raise PratError(
            f"{origin.label}: cannot expand {value!r}; use an absolute path or a valid ~user path",
            code=origin.code,
        ) from error


def prepare_directories(paths: tuple[str, ...], origin: OptionOrigin) -> tuple[str, ...]:
    prepared: list[str] = []
    for value in paths:
        try:
            path = Path(value).resolve(strict=True)
            is_directory = path.is_dir()
        except FileNotFoundError as error:
            raise PratError(f"{origin.label}: does not exist: {value}", code=origin.code) from error
        except (OSError, RuntimeError, ValueError) as error:
            raise PratError(
                f"{origin.label}: cannot inspect directory {value!r}: {plain_reason(error)}",
                code=origin.code,
            ) from error
        if not is_directory:
            raise PratError(f"{origin.label}: not a directory: {value}", code=origin.code)
        prepared.append(str(path))
    return tuple(prepared)


def prepare_attachments(paths: tuple[str, ...], origin: OptionOrigin) -> tuple[str, ...]:
    prepared: list[str] = []
    for value in paths:
        try:
            path = Path(value).resolve(strict=True)
            if not stat.S_ISREG(path.stat().st_mode):
                raise PratError(
                    f"{origin.label}: not a regular attachment file: {value}", code=origin.code
                )
            descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            try:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise PratError(
                        f"{origin.label}: not a regular attachment file: {value}", code=origin.code
                    )
                os.read(descriptor, 1)
            finally:
                os.close(descriptor)
        except (OSError, RuntimeError, ValueError) as error:
            raise PratError(
                f"{origin.label}: cannot read attachment {value!r}: {plain_reason(error)}",
                code=origin.code,
            ) from error
        prepared.append(str(path))
    return tuple(prepared)
