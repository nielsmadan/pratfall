import signal
from dataclasses import asdict, replace

from pratfall.codes import (
    FAILURE_EXIT,
    SIGNAL_EXIT_BASE,
    TIMEOUT_EXIT,
    Code,
    exit_code_for,
    native_exit_code_for,
)
from pratfall.fences import extract_code
from pratfall.models import DecodedOutput, NormalizedResult, ResolvedProfile, ResultError
from pratfall.runner import ProcessResult
from pratfall.schema import validate_json

__all__ = ["extract_code", "format_duration", "normalize", "result_dict", "validation_error"]

_DIAGNOSTIC_CHARS = 4096
_MS_PER_SECOND = 1000
_PER_MINUTE = 60


def normalize(
    resolved: ResolvedProfile,
    process: ProcessResult,
    decoded: DecodedOutput,
) -> NormalizedResult:
    after = f" after {format_duration(process.duration_ms)}"
    if process.interrupted_by is not None:
        return _result(
            resolved,
            process,
            decoded,
            "interrupted",
            SIGNAL_EXIT_BASE + process.interrupted_by,
            None if process.error is None else _timed(process.error, after),
        )
    if process.timed_out:
        error = process.error or ResultError("timeout", "the agent timed out")
        named = f"{resolved.agent.label} {error.message.removeprefix('agent ')}"
        return _result(
            resolved,
            process,
            decoded,
            "timeout",
            TIMEOUT_EXIT,
            _timed(replace(error, message=named), after),
        )
    if process.error is not None:
        return _result(
            resolved,
            process,
            decoded,
            "error",
            exit_code_for(process.error.code),
            _timed(process.error, after),
        )
    if decoded.timed_out:
        error = decoded.error or ResultError("timeout", "the agent timed out")
        return _result(resolved, process, decoded, "timeout", TIMEOUT_EXIT, _timed(error, after))
    native_exit = process.native_exit_code
    if native_exit is not None and native_exit < 0:
        signum = -native_exit
        return _result(
            resolved,
            process,
            decoded,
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
        detail = "\n".join(dict.fromkeys(text for text in (stderr, provider) if text))
        if len(detail) > _DIAGNOSTIC_CHARS:
            detail = detail[:_DIAGNOSTIC_CHARS] + "\n[diagnostic truncated]"
        status = f"{resolved.agent.label} exited with status {native_exit}"
        message = f"{status}\n{detail}" if detail else status
        if len(provider) > _DIAGNOSTIC_CHARS:
            provider = provider[:_DIAGNOSTIC_CHARS] + " [diagnostic truncated]"
        summary = f"{status}{after}; {provider}" if provider else f"{status}{after}"
        return _result(
            resolved,
            process,
            decoded,
            "error",
            native_exit_code_for(native_exit),
            ResultError("native_exit", message, summary),
        )
    if decoded.error is not None:
        return _result(
            resolved, process, decoded, "error", FAILURE_EXIT, _timed(decoded.error, after)
        )
    return _result(resolved, process, decoded, "success", 0, None)


def format_duration(duration_ms: int) -> str:
    if duration_ms < _MS_PER_SECOND:
        return f"{max(duration_ms, 0)}ms"
    tenths = round(duration_ms * 10 / _MS_PER_SECOND)
    if tenths < _PER_MINUTE * 10:
        return f"{tenths / 10:.1f}s"
    minutes, seconds = divmod(round(duration_ms / _MS_PER_SECOND), _PER_MINUTE)
    if minutes < _PER_MINUTE:
        return f"{minutes}m {seconds}s"
    hours, minutes = divmod(minutes, _PER_MINUTE)
    return f"{hours}h {minutes}m {seconds}s"


def _timed(error: ResultError, after: str) -> ResultError:
    return replace(error, summary=f"{error.message}{after}")


def signal_cause(signum: int) -> str:
    name = _signal_name(signum)
    return f"signal {signum}" if name is None else f"{name} (signal {signum})"


def _signal_name(signum: int) -> str | None:
    try:
        return signal.Signals(signum).name
    except ValueError:
        return None


def _native_outcome(native_exit: int | None) -> tuple[int | None, str | None]:
    if native_exit is None or native_exit >= 0:
        return native_exit, None
    return None, _signal_name(-native_exit)


def _result(
    resolved: ResolvedProfile,
    process: ProcessResult,
    decoded: DecodedOutput,
    status: str,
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
        output=decoded.output,
        structured_output=decoded.structured_output,
        structured_output_present=decoded.structured_output_present,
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


def result_dict(result: NormalizedResult, *, summary: bool = False) -> dict[str, object]:
    validate_json(result.structured_output)
    payload = asdict(result)
    payload.pop("structured_output_present")
    error = payload["error"]
    if error is not None and (not summary or error["summary"] is None):
        del error["summary"]
    return {"schema_version": 1, **payload}


def validation_error(
    error: Exception,
    code: Code,
    exit_code: int,
    *,
    status: str,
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
