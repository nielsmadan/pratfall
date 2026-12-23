from dataclasses import asdict, replace

from pratfall.codes import (
    FAILURE_EXIT,
    SIGNAL_EXIT_BASE,
    TIMEOUT_EXIT,
    Code,
    exit_code_for,
    native_exit_code_for,
    signal_cause,
    signal_name,
)
from pratfall.models import (
    SCHEMA_VERSION,
    DecodedOutput,
    NormalizedResult,
    ResolvedProfile,
    ResultError,
    ResultStatus,
)
from pratfall.notify import format_duration
from pratfall.runner import ProcessResult
from pratfall.schema import validate_json

__all__ = ["normalize", "result_dict", "validation_error"]

_DIAGNOSTIC_CHARS = 4096


def normalize(
    resolved: ResolvedProfile,
    process: ProcessResult,
    decoded: DecodedOutput,
    *,
    estimated_cost: bool = False,
) -> NormalizedResult:
    if estimated_cost and resolved.options.provider is not None:
        decoded = replace(decoded, cost_usd=None)
    status, exit_code, error = _outcome(resolved, process, decoded)
    return _result(resolved, process, decoded, status, exit_code, error)


def _outcome(
    resolved: ResolvedProfile,
    process: ProcessResult,
    decoded: DecodedOutput,
) -> tuple[ResultStatus, int, ResultError | None]:
    after = f" after {format_duration(process.duration_ms)}"
    if process.interrupted_by is not None:
        return (
            "interrupted",
            SIGNAL_EXIT_BASE + process.interrupted_by,
            None if process.error is None else _timed(process.error, after),
        )
    if process.timed_out:
        error = process.error or ResultError("timeout", "the agent timed out")
        named = f"{resolved.agent.label} {error.message.removeprefix('agent ')}"
        return "timeout", TIMEOUT_EXIT, replace(error, message=named)
    if process.error is not None:
        return (
            "error",
            exit_code_for(process.error.code),
            process.error if process.native_exit_code is None else _timed(process.error, after),
        )
    if decoded.timed_out:
        error = decoded.error or ResultError("timeout", "the agent timed out")
        line = f"{resolved.agent.label} reported a timeout; {error.message}"
        return "timeout", TIMEOUT_EXIT, replace(error, summary=line)
    native_exit = process.native_exit_code
    if native_exit is not None and native_exit < 0:
        signum = -native_exit
        return (
            "error",
            SIGNAL_EXIT_BASE + signum,
            _timed(
                ResultError(
                    "native_signal", f"{resolved.agent.label} died from {signal_cause(signum)}"
                ),
                after,
            ),
        )
    if native_exit not in {None, 0}:
        provider = (
            decoded.error.message
            if decoded.error is not None and decoded.error.code == "provider_error"
            else ""
        )
        stderr = process.stderr.decode("utf-8", errors="replace").strip()
        detail = _clip("\n".join(dict.fromkeys(text for text in (stderr, provider) if text)), "\n")
        status = f"{resolved.agent.label} exited with status {native_exit}"
        message = f"{status}\n{detail}" if detail else status
        clipped = _clip(provider, " ")
        summary = f"{status}{after}; {clipped}" if clipped else f"{status}{after}"
        return (
            "error",
            native_exit_code_for(native_exit),
            ResultError("native_exit", message, summary),
        )
    if decoded.error is not None:
        return "error", FAILURE_EXIT, _reported(resolved.agent.label, decoded.error, after)
    return "success", 0, None


def _clip(text: str, separator: str) -> str:
    if len(text) <= _DIAGNOSTIC_CHARS:
        return text
    return f"{text[:_DIAGNOSTIC_CHARS]}{separator}[diagnostic truncated]"


def _timed(error: ResultError, after: str) -> ResultError:
    return replace(error, summary=f"{error.message}{after}")


def _reported(label: str, error: ResultError, after: str) -> ResultError:
    if error.code != "provider_error":
        return _timed(error, after)
    provider = _clip(error.message, " ")
    reported = f"{label} reported an error{after}"
    return replace(error, summary=f"{reported}; {provider}" if provider else reported)


def _native_outcome(native_exit: int | None) -> tuple[int | None, str | None]:
    if native_exit is None or native_exit >= 0:
        return native_exit, None
    return None, signal_name(-native_exit)


def _result(
    resolved: ResolvedProfile,
    process: ProcessResult,
    decoded: DecodedOutput,
    status: ResultStatus,
    exit_code: int,
    error: ResultError | None,
) -> NormalizedResult:
    native_exit_code, native_signal = _native_outcome(process.native_exit_code)
    return NormalizedResult(
        agent=resolved.agent.name,
        profile=resolved.profile,
        model=resolved.options.model,
        reported_models=decoded.reported_models,
        cost_usd=decoded.cost_usd,
        status=status,
        output=decoded.output.rstrip("\r\n"),
        structured_output=decoded.structured_output,
        exit_code=exit_code,
        native_exit_code=native_exit_code,
        native_signal=native_signal,
        native_session_id=(
            decoded.session_id if decoded.session_id is not None else resolved.options.session_id
        ),
        duration_ms=process.duration_ms,
        usage=decoded.usage,
        error=error,
    )


def result_dict(result: NormalizedResult, *, include_summary: bool = False) -> dict[str, object]:
    validate_json(result.structured_output)
    payload = asdict(result)
    error = payload["error"]
    if error is not None and (not include_summary or error["summary"] is None):
        del error["summary"]
    return {"schema_version": SCHEMA_VERSION, **payload}


def validation_error(
    error: Exception,
    code: Code,
    exit_code: int,
    *,
    status: ResultStatus,
    resolved: ResolvedProfile | None,
) -> dict[str, object]:
    return result_dict(
        NormalizedResult(
            agent=None if resolved is None else resolved.agent.name,
            profile=None if resolved is None else resolved.profile,
            model=None if resolved is None else resolved.options.model,
            reported_models=None,
            cost_usd=None,
            status=status,
            output="",
            exit_code=exit_code,
            native_exit_code=None,
            native_signal=None,
            duration_ms=0,
            usage=None,
            error=ResultError(code, str(error)),
        )
    )
