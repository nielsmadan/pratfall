from collections.abc import Mapping
from types import MappingProxyType

from pratfall.adapters.native_args import Flag, validate_flags
from pratfall.adapters.whole_json import document_error, encodable_text, parse, session_text
from pratfall.models import DecodedOutput, Invocation, ResolvedProfile, ResultError

_ALLOWED: Mapping[str, Flag] = MappingProxyType(
    {
        name: Flag(0)
        for name in (
            "--approve-mcps",
            "--force",
            "-f",
            "--plan",
            "--skip-worktree-setup",
            "--yolo",
        )
    }
    | {
        name: Flag(1, joined=name == "-H")
        for name in (
            "--header",
            "-H",
            "--mode",
            "--plugin-dir",
            "--sandbox",
        )
    }
)
_RESERVED: Mapping[str, Flag] = MappingProxyType(
    {
        name: Flag(0, joined=name == "-p")
        for name in ("--continue", "-p", "--print", "--stream-partial-output")
    }
    | {
        name: Flag(1, joined=name == "-w")
        for name in (
            "--model",
            "--output-format",
            "--resume",
            "--workspace",
            "--worktree",
            "--worktree-base",
            "-w",
        )
    }
    | {
        name: Flag(0, joined=name in {"-b", "-c", "-v"})
        for name in (
            "--background",
            "--cloud",
            "--list-models",
            "--show-thinking",
            "-b",
            "-c",
            "-v",
        )
    }
    | {
        name: Flag(1)
        for name in (
            "--conversation-history-file",
            "--data-dir",
            "--new-session-id",
        )
    }
)


def build(resolved: ResolvedProfile, prompt: bytes) -> Invocation:
    arguments = resolved.options.native_args or ()
    argv = [*resolved.command, "--print", "--output-format", "json"]
    if resolved.options.model is not None:
        argv.extend(("--model", resolved.options.model))
    argv.append("agent")
    argv.extend(arguments)
    argv.extend(("--", prompt.decode("utf-8")))
    return Invocation(tuple(argv), b"")


def warnings(resolved: ResolvedProfile) -> tuple[str, ...]:
    if resolved.options.model is None:
        return ()
    return ("Cursor saves the model from --model as its default for later sessions",)


def validate(resolved: ResolvedProfile) -> None:
    validate_flags("Cursor", resolved.options.native_args or (), _ALLOWED, _RESERVED)


def decode(stdout: str) -> DecodedOutput:
    value = parse(stdout, "Cursor")
    if isinstance(value, ResultError):
        return DecodedOutput(error=value)
    if not isinstance(value, dict):
        return _protocol("Cursor result must be a JSON object")
    output = value.get("result")
    if (
        value.get("type") != "result"
        or value.get("subtype") != "success"
        or value.get("is_error") is not False
        or not isinstance(output, str)
    ):
        return _protocol("Cursor success result envelope is malformed")
    return DecodedOutput(
        output=encodable_text(output),
        session_id=session_text(value.get("session_id")),
        error=document_error(value, "Cursor"),
    )


def _protocol(message: str) -> DecodedOutput:
    return DecodedOutput(error=ResultError("protocol_error", message))
