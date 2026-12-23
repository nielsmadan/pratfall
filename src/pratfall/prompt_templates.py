import shlex
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from re import Match
from string import Template
from types import MappingProxyType

from pratfall.errors import PratError, did_you_mean
from pratfall.prompt_input import (
    MAX_PROMPT,
    PromptLimit,
    PromptSource,
    _argument_error,
    prompt_too_large,
)

_INPUT = "input"
_QUOTED_LENGTH = 20


@dataclass(frozen=True)
class BoundInput:
    source: PromptSource | None
    parameters: Mapping[str, str]


def validate_template(prompt: str, label: str) -> None:
    for match in _matches(prompt):
        if match.group("invalid") is not None:
            raise PratError(f"{label}: {_invalid_placeholder(prompt, match.start())}")
        identifier = _identifier(match)
        if identifier is not None and identifier != _INPUT and identifier.lower() == _INPUT:
            raise PratError(
                f"{label}: placeholder '{identifier}' differs from 'input' only in case; "
                "use $input or ${input} for the base prompt"
            )


def template_parameters(prompt: str) -> tuple[str, ...]:
    identifiers = (_identifier(match) for match in _matches(prompt))
    return tuple(dict.fromkeys(name for name in identifiers if name is not None and name != _INPUT))


def bind_run_input(
    prompt: str | None,
    label: str,
    words: tuple[str, ...],
    named: tuple[str, ...],
    explicit: PromptSource | None,
    *,
    selector: str,
) -> BoundInput:
    names = () if prompt is None else template_parameters(prompt)
    if not names and not named:
        return BoundInput(_plain_source(words, explicit, selector, selector), MappingProxyType({}))
    active = None if prompt is None else label
    return bind_input(names, active, words, named, explicit, selector=selector)


def bind_input(
    names: tuple[str, ...],
    label: str | None,
    words: tuple[str, ...],
    named: tuple[str, ...],
    explicit: PromptSource | None,
    *,
    selector: str,
) -> BoundInput:
    if named and not names:
        target = "no template is active" if label is None else f"{label} has no parameters"
        raise _argument_error(f"--param needs a prompt with parameters, but {target}")
    if label is None or not names:
        source = _plain_source(words, explicit, selector, label or selector)
        return BoundInput(source, MappingProxyType({}))
    return BoundInput(explicit, MappingProxyType(_bind_parameters(names, label, words, named)))


def render_template(
    prompt: str,
    base: bytes,
    *,
    parameters: Mapping[str, str] | None = None,
    allow_blank: bool = False,
    limit: PromptLimit = MAX_PROMPT,
) -> bytes:
    values = dict(parameters or {})
    lengths = {name: len(value.encode("utf-8")) for name, value in values.items()}
    matches = list(_matches(prompt))
    interpolated = any(_identifier(match) == _INPUT for match in matches)
    size = len(prompt.encode("utf-8")) + sum(
        _size_change(match, len(base), lengths) for match in matches
    )
    if not interpolated and base:
        size += 2 + len(base)
    if size > limit.size:
        raise prompt_too_large(size, limit)
    if interpolated:
        values[_INPUT] = base.decode("utf-8")
    body = Template(prompt).substitute(values)
    if (
        not allow_blank
        and _is_blank(body)
        and (interpolated or not base or _is_blank(base.decode("utf-8")))
    ):
        raise _argument_error("prompt is empty or whitespace-only")
    encoded = body.encode("utf-8")
    return b"".join((encoded, b"\n\n", base)) if not interpolated and base else encoded


def _size_change(match: Match[str], base: int, lengths: Mapping[str, int]) -> int:
    identifier = _identifier(match)
    if match.group("escaped") is not None:
        return -1
    if identifier is None:
        return 0
    replacement = base if identifier == _INPUT else lengths[identifier]
    return replacement - len(match.group().encode("utf-8"))


def _matches(prompt: str) -> Iterator[Match[str]]:
    return Template.pattern.finditer(prompt)


def _identifier(match: Match[str]) -> str | None:
    return match.group("named") or match.group("braced")


def _invalid_placeholder(prompt: str, start: int) -> str:
    text = prompt[start:].split(maxsplit=1)[0]
    if len(text) > _QUOTED_LENGTH:
        text = text[:_QUOTED_LENGTH] + "…"
    line = prompt.count("\n", 0, start) + 1
    where = f"line {line}: " if "\n" in prompt else ""
    return (
        f"{where}'{text}' is not a placeholder; write $$ for a literal dollar, "
        "or $name or ${name} for a parameter"
    )


def _plain_source(
    words: tuple[str, ...], explicit: PromptSource | None, selector: str, subject: str
) -> PromptSource | None:
    if not words:
        return explicit
    if explicit is not None:
        raise _argument_error(
            f"provide exactly one prompt source; got {explicit.flag} and a prompt word"
        )
    if len(words) > 1:
        raise _argument_error(
            f"{subject} takes one prompt but got {len(words)} words; quote it: "
            f"prat {selector} {shlex.quote(' '.join(words))}"
        )
    return PromptSource("stdin") if words[0] == "-" else PromptSource("inline", words[0])


def _bind_parameters(
    names: tuple[str, ...], label: str, words: tuple[str, ...], named: tuple[str, ...]
) -> dict[str, str]:
    if len(words) > len(names):
        raise _argument_error(
            f"{label} takes {len(names)} parameter value(s) ({', '.join(names)}) but got "
            f"{len(words)}; pass free text with --prompt=TEXT or --file PATH"
        )
    bound: dict[str, str] = {}
    for name, word in zip(names, words, strict=False):
        if word == "-":
            raise _argument_error(
                f"{label}: '-' cannot be the value of parameter '{name}'; "
                f"use --param {name}=- for a literal dash or --file - to read standard input"
            )
        bound[name] = word
    for raw in named:
        name, value = _split_named(raw, names, label)
        if name in bound:
            raise _argument_error(f"{label}: parameter '{name}' is bound more than once")
        bound[name] = value
    missing = [name for name in names if name not in bound]
    if missing:
        raise _argument_error(f"{label}: missing value for parameter(s) {', '.join(missing)}")
    for name in names:
        _check_value(bound[name], name, label)
    return {name: bound[name] for name in names}


def _split_named(raw: str, names: tuple[str, ...], label: str) -> tuple[str, str]:
    name, separator, value = raw.partition("=")
    if not separator:
        raise _argument_error(f"{label}: --param '{raw}' must have the form NAME=VALUE")
    if not name:
        raise _argument_error(f"{label}: --param '{raw}' has an empty parameter name")
    if name == _INPUT:
        raise _argument_error(
            f"{label}: 'input' is not a parameter; provide the base prompt with "
            "--prompt=TEXT, --file PATH, or standard input"
        )
    if name not in names:
        raise _argument_error(
            f"{label} has no parameter '{name}'"
            + did_you_mean(name, names, f"its parameters are {', '.join(names)}")
        )
    return name, value


def _is_blank(text: str) -> bool:
    return not text or text.isspace()


def _validate_text(
    value: str,
    subject: str,
    *,
    blank_message: str,
) -> None:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise _argument_error(f"{subject} is not valid UTF-8") from error
    if "\0" in value:
        raise _argument_error(f"{subject} must not contain NUL bytes")
    if _is_blank(value):
        raise _argument_error(blank_message)


def _check_value(value: str, name: str, label: str) -> None:
    subject = f"{label}: parameter '{name}'"
    _validate_text(value, subject, blank_message=f"{subject} must not be empty or whitespace-only")
