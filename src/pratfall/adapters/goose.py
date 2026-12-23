from collections.abc import Mapping
from types import MappingProxyType

from pratfall.adapters.accounting import cost
from pratfall.adapters.native_args import Flag, validate_flags
from pratfall.adapters.providers import native_provider
from pratfall.adapters.whole_json import document_error, parse, utf8_text
from pratfall.models import DecodedOutput, Invocation, ResolvedProfile, ResultError

_ALLOWED: Mapping[str, Flag] = MappingProxyType({"--provider": Flag(1)})
_RESERVED: Mapping[str, Flag] = MappingProxyType(
    {
        name: Flag(0)
        for name in ("--quiet", "-q", "--no-session", "--resume", "-r", "--interactive", "-s")
    }
    | {
        name: Flag(1, joined=name in {"-i", "-t"})
        for name in (
            "--model",
            "--max-turns",
            "--output-format",
            "--instructions",
            "-i",
            "--text",
            "-t",
            "--recipe",
            "--system",
            "--params",
            "--sub-recipe",
            "--name",
            "--path",
            "--session-id",
        )
    }
    | {
        name: Flag(0)
        for name in (
            "--explain",
            "--render-recipe",
            "--stats",
        )
    }
    | {
        name: Flag(1, joined=name in {"-n"})
        for name in (
            "--id",
            "--scheduled-job-id",
            "-n",
        )
    }
)


def build(resolved: ResolvedProfile, prompt: bytes) -> Invocation:
    argv = [
        *resolved.command,
        "run",
        "--quiet",
        "--no-session",
        "--output-format",
        "json",
        "--instructions",
        "-",
    ]
    argv.extend(native_provider(resolved.options))
    if resolved.options.model is not None:
        argv.extend(("--model", resolved.options.model))
    if resolved.options.max_turns is not None:
        argv.extend(("--max-turns", str(resolved.options.max_turns)))
    argv.extend(resolved.options.native_args or ())
    return Invocation(tuple(argv), prompt)


def validate(resolved: ResolvedProfile) -> None:
    reserved = (
        {**_RESERVED, "--provider": _ALLOWED["--provider"]}
        if resolved.options.provider is not None
        else _RESERVED
    )
    validate_flags("Goose", resolved.options.native_args or (), _ALLOWED, reserved)


def decode(stdout: str) -> DecodedOutput:
    value = parse(stdout, "Goose")
    if isinstance(value, ResultError):
        if value.code == "protocol_error" and stdout.lstrip().startswith("error:"):
            return DecodedOutput(error=ResultError("provider_error", stdout.strip()))
        return DecodedOutput(error=value)
    if not isinstance(value, dict):
        return DecodedOutput(error=_protocol("Goose result must be a JSON object"))
    messages, metadata = value.get("messages"), value.get("metadata")
    if not isinstance(messages, list) or not isinstance(metadata, dict):
        return DecodedOutput(error=_protocol("Goose messages or metadata are malformed"))
    texts = [_assistant_text(message) for message in messages]
    error = next((text for text in texts if isinstance(text, ResultError)), None)
    output = next((text for text in reversed(texts) if isinstance(text, str) and text), "")
    status = metadata.get("status")
    if status == "error":
        error = ResultError("provider_error", "Goose reported a failed run")
    elif status != "completed":
        error = error or _protocol("Goose result is missing completed status")
    cost_usd, cost_error = cost(metadata.get("cost_usd"), "Goose cost_usd")
    return DecodedOutput(
        output=output,
        cost_usd=cost_usd,
        error=error or cost_error or document_error(value, "Goose"),
    )


def _assistant_text(message: object) -> str | ResultError | None:
    if not isinstance(message, dict) or not isinstance(message.get("role"), str):
        return _protocol("Goose message is malformed")
    if message["role"] != "assistant":
        return None
    content = message.get("content")
    if not isinstance(content, list):
        return _protocol("Goose assistant content is malformed")
    texts = []
    for block in content:
        if not isinstance(block, dict) or not isinstance(block.get("type"), str):
            return _protocol("Goose content block is malformed")
        if block["type"] == "text":
            text = block.get("text")
            if not isinstance(text, str):
                return _protocol("Goose text block is malformed")
            encoded, text_error = utf8_text(text)
            if text_error is not None:
                return text_error
            texts.append(encoded)
    return "\n\n".join(texts)


def _protocol(message: str) -> ResultError:
    return ResultError("protocol_error", message)
