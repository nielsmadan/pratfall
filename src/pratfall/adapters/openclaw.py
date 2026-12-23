import math
from collections.abc import Mapping
from dataclasses import replace
from types import MappingProxyType

from pratfall.adapters.accounting import cost, split_error, token_count
from pratfall.adapters.accounting import model as native_model
from pratfall.adapters.native_args import Flag, validate_flags
from pratfall.adapters.providers import prefixed_model, require_model
from pratfall.adapters.whole_json import document_error, encodable_text, parse, utf8_text
from pratfall.errors import PratError
from pratfall.models import DecodedOutput, Invocation, ResolvedProfile, ResultError, Usage

_ALLOWED: Mapping[str, Flag] = MappingProxyType(
    {
        name: Flag(0)
        for name in (
            "--auth-env-only",
            "--isolated",
            "--local-model-lean",
            "--no-auth-env-only",
        )
    }
    | {name: Flag(1) for name in ("--code-mode", "--config", "--fallback")}
)
_RESERVED: Mapping[str, Flag] = MappingProxyType(
    {name: Flag(0) for name in ("--json",)}
    | {
        name: Flag(1)
        for name in (
            "--cwd",
            "--message",
            "--message-file",
            "--model",
            "--state-dir",
            "--thinking",
            "--timeout",
            "-m",
        )
    }
    | {
        name: Flag(0, joined=name in {"-V"})
        for name in (
            "--dev",
            "-V",
        )
    }
    | {
        name: Flag(1)
        for name in (
            "--container",
            "--profile",
        )
    }
)


def build(resolved: ResolvedProfile, prompt: bytes) -> Invocation:
    arguments = resolved.options.native_args or ()
    argv = [*resolved.command, "agent", "exec", "--json", "--message-file", "-"]
    options = resolved.options
    model = prefixed_model(options)
    if model is not None:
        argv.extend(("--model", model))
    if options.effort is not None:
        argv.extend(("--thinking", options.effort))
    if options.timeout:
        argv.extend(("--timeout", str(math.ceil(options.timeout))))
    argv.extend(arguments)
    return Invocation(tuple(argv), prompt)


def validate(resolved: ResolvedProfile) -> None:
    require_model(resolved.options, "OpenClaw")
    arguments = resolved.options.native_args or ()
    validate_flags("OpenClaw", arguments, _ALLOWED, _RESERVED)
    fallback = _fallback(arguments)
    if fallback is not None and resolved.options.model is None:
        raise PratError(
            f"OpenClaw native argument {fallback!r}: needs a model; set --model or model",
            code="invalid_arguments",
        )


def decode(stdout: str) -> DecodedOutput:
    value = parse(stdout, "OpenClaw")
    if isinstance(value, ResultError):
        return DecodedOutput(error=value)
    if not isinstance(value, dict):
        return _protocol("OpenClaw result must be a JSON object")
    return _decode_envelope(value)


def _decode_envelope(value: dict[str, object]) -> DecodedOutput:
    reported_models, cost_usd, accounting_error = _accounting(value)
    status = value.get("status")
    ok = value.get("ok")
    final = value.get("final")
    payloads = _payloads(value.get("payloads"))
    if (
        not isinstance(ok, bool)
        or not isinstance(status, str)
        or status not in {"ok", "error", "timeout"}
        or not isinstance(final, str)
    ):
        return DecodedOutput(
            reported_models=reported_models,
            cost_usd=cost_usd,
            error=ResultError("protocol_error", "OpenClaw result envelope is malformed"),
        )
    final = encodable_text(final)
    decoded = DecodedOutput(
        output=final,
        reported_models=reported_models,
        cost_usd=cost_usd,
    )
    if isinstance(payloads, ResultError):
        return replace(decoded, error=payloads)
    usage, usage_error = split_error(_usage(value.get("usage")) if "usage" in value else None)
    decoded = replace(decoded, usage=usage)
    detail_error = usage_error or accounting_error or document_error(value, "OpenClaw")
    native_error = _error(value["error"]) if "error" in value else None
    payload_error = _payload_error(payloads)
    provider_error = _provider_error(native_error, payload_error)
    error, timed_out = _failure(
        status=status,
        ok=ok,
        provider_error=provider_error,
        native_error=native_error,
        detail_error=detail_error,
    )
    from_payload = payload_error is not None and provider_error is payload_error
    output = "" if _repeats_answer(error, final, from_payload=from_payload) else final
    return replace(decoded, output=output, error=error, timed_out=timed_out)


def _failure(
    *,
    status: str,
    ok: bool,
    provider_error: ResultError | None,
    native_error: ResultError | None,
    detail_error: ResultError | None,
) -> tuple[ResultError | None, bool]:
    if status == "timeout":
        failure = provider_error or native_error or detail_error
        if failure is None:
            return _missing_error(), False
        if failure.code != "provider_error":
            return failure, False
        return ResultError("timeout", failure.message), True
    if provider_error is not None:
        return provider_error, False
    if native_error is not None or detail_error is not None:
        return native_error or detail_error, False
    if status == "ok" and ok:
        return None, False
    if status != "ok" and not ok:
        return _missing_error(), False
    return _envelope_mismatch(), False


def _repeats_answer(error: ResultError | None, final: str, *, from_payload: bool) -> bool:
    return (
        from_payload and error is not None and error.message.rstrip("\r\n") == final.rstrip("\r\n")
    )


def _accounting(
    value: dict[str, object],
) -> tuple[tuple[str, ...] | None, int | float | None, ResultError | None]:
    reported_model, model_error = native_model(value.get("model"), "OpenClaw model")
    reported_provider, provider_error = native_model(value.get("provider"), "OpenClaw provider")
    if reported_model is None or provider_error is not None:
        reported_models = None
    else:
        identifier = (
            f"{reported_provider}/{reported_model}"
            if reported_provider is not None
            else reported_model
        )
        reported_models = (identifier,)
    cost_usd, cost_error = cost(value.get("costUsd"), "OpenClaw costUsd")
    return reported_models, cost_usd, model_error or provider_error or cost_error


def _fallback(arguments: tuple[str, ...]) -> str | None:
    return next(
        (
            argument
            for argument in arguments
            if argument == "--fallback" or argument.startswith("--fallback=")
        ),
        None,
    )


def _usage(value: object) -> Usage | ResultError:
    if not isinstance(value, dict):
        return ResultError("protocol_error", "OpenClaw usage is malformed")
    counts = {name: value.get(name) for name in ("input", "output", "total")}
    if any(not token_count(count) for count in counts.values()):
        return ResultError("protocol_error", "OpenClaw usage is malformed")
    return Usage(input_tokens=counts["input"], output_tokens=counts["output"])


def _payloads(value: object) -> tuple[dict[str, object], ...] | ResultError:
    if not isinstance(value, list):
        return ResultError("protocol_error", "OpenClaw payloads are malformed")
    if not all(isinstance(payload, dict) and _valid_payload(payload) for payload in value):
        return ResultError("protocol_error", "OpenClaw payloads are malformed")
    return tuple(value)


def _valid_payload(payload: dict[object, object]) -> bool:
    if "text" in payload and not isinstance(payload["text"], str):
        return False
    if "mediaUrl" in payload and not (
        isinstance(payload["mediaUrl"], str) or payload["mediaUrl"] is None
    ):
        return False
    media_urls = payload.get("mediaUrls")
    if "mediaUrls" in payload and (
        not isinstance(media_urls, list) or not all(isinstance(url, str) for url in media_urls)
    ):
        return False
    return all(
        name not in payload or isinstance(payload[name], bool)
        for name in ("isError", "isReasoning", "isCommentary")
    )


def _payload_error(payloads: tuple[dict[str, object], ...]) -> ResultError | None:
    for payload in payloads:
        if payload.get("isError") is True:
            message = payload.get("text")
            if isinstance(message, str) and message.strip():
                text, error = utf8_text(message)
                return error or ResultError("provider_error", text)
            return ResultError("provider_error", "OpenClaw reported an error payload")
    return None


def _error(value: object) -> ResultError:
    if not isinstance(value, dict):
        return ResultError("protocol_error", "OpenClaw error is malformed")
    message = value.get("message")
    kind = value.get("kind")
    if not isinstance(message, str) or not isinstance(kind, str):
        return ResultError("protocol_error", "OpenClaw error is malformed")
    text, error = utf8_text(message or f"OpenClaw reported {kind}")
    return error or ResultError("provider_error", text)


def _provider_error(*errors: ResultError | None) -> ResultError | None:
    return next(
        (error for error in errors if error is not None and error.code == "provider_error"), None
    )


def _envelope_mismatch() -> ResultError:
    return ResultError("protocol_error", "OpenClaw ok and status fields disagree")


def _missing_error() -> ResultError:
    return ResultError("protocol_error", "OpenClaw failure envelope is missing an error")


def _protocol(message: str) -> DecodedOutput:
    return DecodedOutput(error=ResultError("protocol_error", message))
