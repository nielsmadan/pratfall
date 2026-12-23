import re
from collections.abc import Mapping
from types import MappingProxyType

from pratfall.adapters.native_args import Flag, validate_flags
from pratfall.adapters.opencode_stream import consumer as stream_consumer
from pratfall.adapters.opencode_stream import decode as decode_stream
from pratfall.adapters.providers import prefixed_model, require_model
from pratfall.consumer import DEFAULT_CONSUMER_LIMITS, ConsumerLimits, JsonlConsumer
from pratfall.errors import PratError
from pratfall.models import DecodedOutput, Invocation, ResolvedProfile

_ALLOWED: Mapping[str, Flag] = MappingProxyType(
    {
        name: Flag(0)
        for name in (
            "--auto",
            "--dangerously-skip-permissions",
            "--print-logs",
            "--pure",
            "--thinking",
            "--yolo",
        )
    }
    | {
        name: Flag(1, joined=name == "-f")
        for name in ("--agent", "--file", "-f", "--log-level", "--title")
    }
)
_RESERVED: Mapping[str, Flag] = MappingProxyType(
    {
        name: Flag(0, joined=name in {"-c", "-i"})
        for name in (
            "--continue",
            "-c",
            "--fork",
            "--interactive",
            "-i",
            "--standalone",
        )
    }
    | {
        name: Flag(1, joined=name in {"-m", "-p", "-s", "-u"})
        for name in (
            "--attach",
            "--command",
            "--dir",
            "--format",
            "-m",
            "--model",
            "-p",
            "--password",
            "--port",
            "-s",
            "--server",
            "--session",
            "-u",
            "--username",
            "--variant",
        )
    }
    | {
        name: Flag(0, joined=name in {"-v"})
        for name in (
            "--demo",
            "--get-yargs-completions",
            "--mini",
            "--wizard",
            "-v",
        )
    }
    | {
        name: Flag(1, joined=name in {"-w"})
        for name in (
            "--completions",
            "--worktree",
            "-w",
        )
    }
)


_V2_REMOVED = frozenset({"--pure", "--log-level"})
_V2_ALLOWED: Mapping[str, Flag] = MappingProxyType(
    {name: flag for name, flag in _ALLOWED.items() if name not in _V2_REMOVED}
)

_VERSION = re.compile(r"(?<![\d.])(\d+)\.\d+")
V2_MAJOR = 2


def major_version(version: str) -> int:
    match = _VERSION.search(version)
    if match is None:
        raise PratError(
            f"OpenCode version output is not recognized: {version!r}", code="protocol_error"
        )
    try:
        return int(match.group(1))
    except ValueError as error:
        raise PratError(
            f"OpenCode version output is not recognized: {version!r}", code="protocol_error"
        ) from error


def build(resolved: ResolvedProfile, prompt: bytes) -> Invocation:
    options = resolved.options
    selected = prefixed_model(options)
    model = () if selected is None else ("--model", selected)
    effort = () if options.effort is None else ("--variant", options.effort)
    return _invocation(resolved, prompt, ("run", "--format", "json", *model, *effort))


def build_v2(resolved: ResolvedProfile, prompt: bytes) -> Invocation:
    model, effort = prefixed_model(resolved.options), resolved.options.effort
    selected = (
        () if model is None else ("--model", model if effort is None else f"{model}#{effort}")
    )
    return _invocation(resolved, prompt, ("run", "--standalone", "--format", "json", *selected))


def _invocation(resolved: ResolvedProfile, prompt: bytes, head: tuple[str, ...]) -> Invocation:
    attachments = (f"--file={attachment}" for attachment in resolved.options.attachments or ())
    return Invocation(
        (*resolved.command, *head, *attachments, *(resolved.options.native_args or ())), prompt
    )


def validate(resolved: ResolvedProfile) -> None:
    _validate_flags(resolved, _ALLOWED)


def validate_v2(resolved: ResolvedProfile) -> None:
    removed = next(
        (
            argument
            for argument in resolved.options.native_args or ()
            if argument.split("=", 1)[0] in _V2_REMOVED
        ),
        None,
    )
    if removed is not None:
        raise PratError(
            f"OpenCode native argument {removed!r}: OpenCode 2 does not accept this option",
            code="invalid_arguments",
        )
    _validate_flags(resolved, _V2_ALLOWED)
    model, effort = resolved.options.model, resolved.options.effort
    if effort is None:
        return
    if model is None:
        raise PratError(
            "OpenCode 2 selects effort as a model variant; set --model or model",
            code="invalid_arguments",
            option="effort",
        )
    if "#" in model:
        raise PratError(
            f"OpenCode 2 model {model!r} already names a #variant; remove it or the effort",
            code="invalid_arguments",
            option="effort",
        )


def _validate_flags(resolved: ResolvedProfile, allowed: Mapping[str, Flag]) -> None:
    require_model(resolved.options, "OpenCode")
    reserved = dict(_RESERVED) | (
        {name: allowed[name] for name in ("--file", "-f")} if resolved.options.attachments else {}
    )
    validate_flags(
        "OpenCode",
        resolved.options.native_args or (),
        allowed,
        reserved,
        attached_short_values=False,
    )


def decode(stdout: str) -> DecodedOutput:
    return decode_stream(stdout)


def consumer(limits: ConsumerLimits = DEFAULT_CONSUMER_LIMITS) -> JsonlConsumer:
    return stream_consumer(limits)


def consumer_v2(limits: ConsumerLimits = DEFAULT_CONSUMER_LIMITS) -> JsonlConsumer:
    return stream_consumer(limits, final_finish_optional=True)
