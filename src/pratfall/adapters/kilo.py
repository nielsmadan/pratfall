from collections.abc import Mapping
from types import MappingProxyType

from pratfall.adapters.native_args import Flag, validate_flags
from pratfall.adapters.opencode_stream import consumer as stream_consumer
from pratfall.adapters.opencode_stream import decode as decode_stream
from pratfall.adapters.providers import prefixed_model, require_model
from pratfall.consumer import DEFAULT_CONSUMER_LIMITS, ConsumerLimits, JsonlConsumer
from pratfall.models import DecodedOutput, Invocation, ResolvedProfile

_ALLOWED: Mapping[str, Flag] = MappingProxyType(
    {name: Flag(0) for name in ("--auto", "--thinking", "--print-logs")}
    | {
        name: Flag(1, joined=name == "-f")
        for name in ("--agent", "--title", "--log-level", "--file", "-f")
    }
)
_RESERVED: Mapping[str, Flag] = MappingProxyType(
    {name: Flag(0) for name in ("--continue", "-c", "--fork", "--interactive")}
    | {
        name: Flag(1, joined=name in {"-m", "-s"})
        for name in (
            "--model",
            "-m",
            "--variant",
            "--format",
            "--attach",
            "--session",
            "-s",
            "--command",
            "--dir",
            "--port",
            "--hostname",
            "--password",
            "--username",
        )
    }
    | {
        name: Flag(0, joined=name in {"-i", "-v"})
        for name in (
            "--cloud-fork",
            "--demo",
            "--mini",
            "--replay",
            "-i",
            "-v",
        )
    }
    | {
        name: Flag(1, joined=name in {"-p", "-u"})
        for name in (
            "--replay-limit",
            "-p",
            "-u",
        )
    }
)


def build(resolved: ResolvedProfile, prompt: bytes) -> Invocation:
    argv = [*resolved.command, "run", "--format", "json"]
    model = prefixed_model(resolved.options)
    if model is not None:
        argv.extend(("--model", model))
    if resolved.options.effort is not None:
        argv.extend(("--variant", resolved.options.effort))
    argv.extend(f"--file={attachment}" for attachment in resolved.options.attachments or ())
    argv.extend(resolved.options.native_args or ())
    return Invocation(tuple(argv), prompt, env=(("KILO_NO_DAEMON", "1"),))


def validate(resolved: ResolvedProfile) -> None:
    require_model(resolved.options, "Kilo")
    reserved = (
        {**_RESERVED, "--file": _ALLOWED["--file"], "-f": _ALLOWED["-f"]}
        if resolved.options.attachments
        else _RESERVED
    )
    validate_flags(
        "Kilo", resolved.options.native_args or (), _ALLOWED, reserved, attached_short_values=False
    )


def decode(stdout: str) -> DecodedOutput:
    return decode_stream(stdout, "Kilo")


def consumer(limits: ConsumerLimits = DEFAULT_CONSUMER_LIMITS) -> JsonlConsumer:
    return stream_consumer(limits, "Kilo")
