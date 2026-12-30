import argparse
import json
import shlex
import shutil
import sys
from collections.abc import Callable, Mapping
from contextlib import ExitStack, closing
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO, NamedTuple, TextIO

from pratfall.adapters.registry import ADAPTER_VARIANTS, ADAPTERS, Adapter
from pratfall.catalog import MANAGEMENT_COMMANDS
from pratfall.cli.doctor import (
    RUN_VERSION_TIMEOUT,
    ConfigCheck,
    _doctor_report,
    _emit_doctor,
    probe_version,
)
from pratfall.cli.listing import View, _origin_text, help_page, help_text, list_view
from pratfall.cli.parsing import (
    HelpRequest,
    RunArguments,
    _json_requested,
    _parse_run,
    _run_cwd,
    check_list_section,
    command_help,
    command_help_page,
    help_request,
    option_flags,
    prat_version,
    run_selector,
    unrecognized_argument,
)
from pratfall.cli.presentation import (
    PreviewParts,
    PromptPreview,
    _Diagnostics,
    _diagnostics_for,
    _emit,
    _emit_config_warnings,
    _emit_json,
    _emit_result,
    _error_payload,
    _escape_controls,
    _flush_stdout,
    _guard,
    _internal_failure,
    _internal_message,
    _presentation_error,
    _preview,
    _print_diagnostic,
    _problem_records,
    _problems_error,
    _silence_broken_stream,
    _status_lines,
    _stderr_colour,
    _stdout_is_tty,
    _StdoutLatch,
    _StreamDiagnostics,
    labelled,
    preview_parts,
    stderr_is_tty,
)
from pratfall.cli.shell_completion import _completion_script
from pratfall.cli.workflow_run import StepPreparer, WorkflowSetup, refuse_flags, run_workflow
from pratfall.codes import (
    EXECUTABLE_NOT_EXECUTABLE,
    EXECUTABLE_NOT_FOUND,
    INTERNAL_ERROR,
    OUTPUT_IO_ERROR,
    SIGNAL_EXIT_BASE,
    Code,
    exit_code_for,
)
from pratfall.config import (
    ConfigFile,
    capability_problem,
    config_files,
    expand_env,
    home_pratfile_advice,
    init_config,
    init_local_config,
    list_trusted_directories,
    load_config,
    load_config_files,
    option_origins,
    reject_blocked,
    replacement_warnings,
    resolve_profile,
    revoke_directory,
    trust_directory,
    untrustable,
    used_names,
)
from pratfall.consumer import ByteConsumer, CapturingConsumer
from pratfall.errors import PratError, did_you_mean, plain_reason
from pratfall.fences import extract_code
from pratfall.instructions import read_instructions
from pratfall.models import (
    AgentSpec,
    Config,
    ConsumedCapture,
    DecodedOutput,
    Invocation,
    NormalizedResult,
    OptionOrigin,
    RawCapture,
    ResolvedProfile,
    ResultError,
)
from pratfall.notify import after_run as notify_after_run
from pratfall.notify import format_duration
from pratfall.option_paths import (
    expand_home,
    expand_path,
    prepare_attachments,
    prepare_directories,
    resolve_path,
)
from pratfall.output import (
    normalize,
    result_dict,
    validation_error,
)
from pratfall.prompt_editor import edit_prompt
from pratfall.prompt_input import (
    STDIN_CONTEXT,
    InputInterrupted,
    PromptLimit,
    PromptSource,
    acquire_prompt,
    prepend_contexts,
    prompt_limit,
    prompt_too_large,
)
from pratfall.prompt_templates import (
    BoundInput,
    bind_run_input,
    render_template,
)
from pratfall.run_log import RUN_LOG_VARIABLE, append_record, run_record
from pratfall.runner import (
    ProcessResult,
    cleanup_process_group,
    executable_problem,
    raw_stdout,
    run,
)
from pratfall.schema import prepare_schema
from pratfall.workflow_plan import parse_step_spec


def _config_view(config: Config, files: tuple[ConfigFile, ...], notes: tuple[str, ...]) -> View:
    return (
        _validation(files, (), notes),
        [
            _escape_controls(
                f"Valid config: {', '.join(str(path) for path in config.sources)}"
                if config.exists
                else f"No config at {config.path}; using built-in defaults."
            )
        ],
    )


@dataclass(frozen=True)
class _NativeLabels:
    configured: str
    typed: str = ""
    typed_count: int = 0


def _validate_native_arguments(
    resolved: ResolvedProfile, labels: _NativeLabels, origins: Mapping[str, OptionOrigin]
) -> None:
    _validate_adapter_arguments(ADAPTERS[resolved.agent.name], resolved, labels, origins)


def _validate_adapter_arguments(
    adapter: Adapter,
    resolved: ResolvedProfile,
    labels: _NativeLabels,
    origins: Mapping[str, OptionOrigin],
) -> None:
    if not labels.typed_count:
        _validate_labelled(adapter, resolved, labels.configured, origins)
        return
    configured = (resolved.options.native_args or ())[: -labels.typed_count]
    _validate_labelled(
        adapter,
        replace(resolved, options=replace(resolved.options, native_args=configured)),
        labels.configured,
        origins,
    )
    if "--" in (resolved.options.native_args or ())[-labels.typed_count :]:
        raise PratError(f"{labels.typed}: a second -- is not accepted", code="invalid_arguments")
    _validate_labelled(adapter, resolved, labels.typed, origins)


def _validate_labelled(
    adapter: Adapter, resolved: ResolvedProfile, label: str, origins: Mapping[str, OptionOrigin]
) -> None:
    try:
        adapter.validate(resolved)
    except PratError as error:
        origin = origins.get(error.option) if error.option is not None else None
        raise PratError(
            f"{origin.label if origin is not None else label}: {error}",
            code=origin.code if origin is not None else error.code,
        ) from error


def _validate_profile_native_arguments(
    config: Config,
    name: str,
    adapter: Adapter | None = None,
    *,
    resolved: ResolvedProfile | None = None,
) -> None:
    resolved = resolve_profile(config, name) if resolved is None else resolved
    source = config.profiles[name].source or config.path
    fallback = OptionOrigin(f"{source}: profiles.{name}.native_args")
    origins = option_origins(config, name)
    labels = _NativeLabels(origins.get("native_args", fallback).label)
    _validate_adapter_arguments(
        ADAPTERS[resolved.agent.name] if adapter is None else adapter,
        resolved,
        labels,
        origins,
    )


def _audit_config(config: Config) -> tuple[tuple[PratError, ...], tuple[str, ...]]:
    found: list[PratError] = [PratError(text) for _, text in config.shadowed]
    notes: list[str] = []
    for name in config.profile_layers:
        if name in config.blocked:
            found.append(PratError(config.blocked[name]))
            continue
        problem = capability_problem(config, name)
        if problem is not None:
            found.append(problem)
            continue
        resolved = resolve_profile(config, name)
        try:
            _validate_profile_native_arguments(config, name, resolved=resolved)
        except PratError as error:
            found.append(error)
            continue
        for version, adapter in ADAPTER_VARIANTS.get(resolved.agent.name, {}).items():
            try:
                _validate_profile_native_arguments(config, name, adapter, resolved=resolved)
            except PratError as error:
                notes.append(
                    f"{resolved.agent.label} {version} would refuse profile {name!r}: {error}"
                )
    found.extend(
        PratError(config.blocked[name]) for name in config.workflows if name in config.blocked
    )
    messages = {str(problem): problem for problem in found}
    return tuple(messages.values()), tuple(notes)


def _validate_selected_native_arguments(config: Config, selector: str) -> None:
    if selector in config.workflows:
        reject_blocked(config, selector)
    elif selector in config.profiles:
        _validate_profile_native_arguments(config, selector)


def _dispatch(
    args: argparse.Namespace,
    cwd: Path,
    environ: Mapping[str, str],
    latch: _StdoutLatch | None = None,
) -> int:
    match (args.command, getattr(args, "config_command", None)):
        case ("completion", _):
            if args.config is not None:
                raise PratError(
                    "completion does not read config; --config is not supported",
                    code="invalid_arguments",
                )
            if args.json:
                raise PratError(
                    "completion prints shell code; --json is not supported",
                    code="invalid_arguments",
                )
            sys.stdout.write(_completion_script(args.shell, environ))
        case ("config", "path"):
            files = config_files(args.config, cwd=cwd, env=environ)
            _emit(
                {"files": [_file_record(file) for file in files]},
                [_file_line(file, cwd, environ) for file in files],
                json_mode=args.json,
                latch=latch,
            )
        case ("config", "init"):
            path, trust_hint = _init_config(args, cwd, environ)
            _emit(
                {"path": str(path), "created": True},
                [_escape_controls(f"Created {path}")],
                json_mode=args.json,
                latch=latch,
            )
            if trust_hint is not None:
                _print_diagnostic(trust_hint, "plain")
        case ("config", "validate"):
            return _validate_config(args, cwd, environ, latch=latch)
        case ("trust", _):
            _trust(args, cwd, environ, latch=latch)
        case ("version", _):
            if args.config is not None:
                raise PratError(
                    "version does not read config; --config is not supported",
                    code="invalid_arguments",
                )
            _emit(
                {"version": prat_version()},
                [f"prat {prat_version()}"],
                json_mode=args.json,
                latch=latch,
            )
        case ("help", _):
            _help_command(
                args.topic, HelpRequest(None, args.config, args.json), cwd, environ, latch=latch
            )
        case ("doctor", _):
            return _doctor_command(args, cwd, environ, latch=latch)
        case ("list", _):
            check_list_section(args.section)
            config = load_config(args.config, cwd=cwd, env=environ)
            _emit_config_warnings(
                config,
                _StreamDiagnostics(),
                environ,
                stderr_is_tty=stderr_is_tty(),
            )
            width = shutil.get_terminal_size().columns if _stdout_is_tty() else None
            payload, lines = list_view(config, args.section, width=width, which=shutil.which)
            _emit(payload, lines, json_mode=args.json, latch=latch)
        case _:
            raise PratError(f"unexpected command {args.command!r}", code=INTERNAL_ERROR)
    return 0


def _validate_config(
    args: argparse.Namespace,
    cwd: Path,
    environ: Mapping[str, str],
    *,
    latch: _StdoutLatch | None = None,
) -> int:
    files = config_files(args.config, cwd=cwd, env=environ) if args.json else ()
    try:
        config = load_config(args.config, cwd=cwd, env=environ)
    except PratError as error:
        located = files or config_files(args.config, cwd=cwd, env=environ)
        _, problems, _ = _load_failure(error, located, environ)
        if not args.json:
            for problem in problems:
                _print_diagnostic(problem)
            return error.exit_code
        return _emit_problems(files, problems, (), latch=latch)
    problems, variant_notes = _audit_config(config)
    notes = (*replacement_warnings(config), *variant_notes)
    if problems:
        return _report_problems(config, files, problems, notes, json_mode=args.json, latch=latch)
    _emit_config_warnings(config, _StreamDiagnostics(), environ, stderr_is_tty=stderr_is_tty())
    _print_notes(notes, json_mode=args.json)
    payload, lines = _config_view(config, files, notes)
    _emit(payload, lines, json_mode=args.json, latch=latch)
    return 0


def _doctor_command(
    args: argparse.Namespace,
    cwd: Path,
    environ: Mapping[str, str],
    *,
    latch: _StdoutLatch | None = None,
) -> int:
    try:
        files = config_files(args.config, cwd=cwd, env=environ)
    except PratError as error:
        unlocated = "the config files could not be located; agents use their built-in command"
        checked = ConfigCheck(
            config=Config(Path()), files=(), file_lines=(), problems=(error,), notes=(unlocated,)
        )
    else:
        checked = _check_config(args.config, files, cwd, environ)
    prepared = _doctor_report(
        checked,
        json_mode=args.json,
        versions=args.versions,
        cwd=cwd,
        which=shutil.which,
    )
    return _emit_doctor(prepared, json_mode=args.json, latch=latch)


def _check_config(
    explicit: str | None, files: tuple[ConfigFile, ...], cwd: Path, environ: Mapping[str, str]
) -> ConfigCheck:
    records = tuple(_file_record(file) for file in files)
    file_lines = tuple(_file_line(file, cwd, environ) for file in files)
    try:
        config = load_config(explicit, cwd=cwd, env=environ)
    except PratError as error:
        fallback, problems, failed = _load_failure(error, files, environ)
        skipped = (*(file.path for file in files if file.exists and not file.loaded), *failed)
        notes = (
            (
                f"{', '.join(map(str, skipped))} did not load; agent commands set there are not applied",
            )
            if skipped
            else ()
        )
        return ConfigCheck(
            config=fallback, files=records, file_lines=file_lines, problems=problems, notes=notes
        )
    _warn_except_collisions(config)
    problems, variant_notes = _audit_config(config)
    return ConfigCheck(
        config=config,
        files=records,
        file_lines=file_lines,
        problems=problems,
        notes=variant_notes,
    )


def _load_failure(
    error: PratError, files: tuple[ConfigFile, ...], environ: Mapping[str, str]
) -> tuple[Config, tuple[PratError, ...], tuple[Path, ...]]:
    loaded = (file.path for file in files if file.loaded)
    fallback, failures = load_config_files(loaded, base=files[0].path, env=environ)
    others = tuple(problem for _, problem in failures if str(problem) != str(error))
    problems = (error, *others, *_audit_config(fallback)[0])
    return fallback, problems, tuple(path for path, _ in failures)


def _warn_except_collisions(config: Config, environ: Mapping[str, str] | None = None) -> None:
    collisions = frozenset(text for _, text in config.shadowed)
    others = tuple(warning for warning in config.warnings if warning not in collisions)
    _emit_config_warnings(
        replace(config, warnings=others),
        _StreamDiagnostics(),
        environ,
        stderr_is_tty=stderr_is_tty(),
    )


def _init_config(
    args: argparse.Namespace, cwd: Path, environ: Mapping[str, str]
) -> tuple[Path, str | None]:
    if not args.local:
        return init_config(args.config, cwd=cwd, env=environ), None
    if args.config is not None:
        raise PratError("--local cannot be combined with --config", code="invalid_arguments")
    return init_local_config(cwd=cwd, env=environ)


def _file_record(file: ConfigFile) -> dict[str, object]:
    return {
        "scope": file.scope,
        "path": str(file.path),
        "exists": file.exists,
        "loaded": file.loaded,
        "trusted": file.trusted,
    }


def _file_line(file: ConfigFile, cwd: Path, environ: Mapping[str, str]) -> str:
    return _escape_controls(_file_note(file, cwd, environ))


def _file_note(file: ConfigFile, cwd: Path, environ: Mapping[str, str]) -> str:
    line = f"{file.scope:<7} {file.path}"
    if file.explicit:
        return f"{line} (--config)"
    if not file.exists:
        return f"{line} (not created; prat config init)"
    advice = home_pratfile_advice(file.path.parent, cwd=cwd, env=environ)
    if file.trusted is False and advice is not None:
        return f"{line} (untrusted, not loaded; {advice})"
    if file.trusted is False and (blocker := untrustable(file.path)) is not None:
        return f"{line} (untrusted, not loaded; {blocker}; pass it with --config)"
    if file.trusted is False:
        return f"{line} (untrusted, not loaded; prat trust {shlex.quote(str(file.path.parent))})"
    return line


def _trust(
    args: argparse.Namespace,
    cwd: Path,
    environ: Mapping[str, str],
    *,
    latch: _StdoutLatch | None = None,
) -> None:
    if args.config is not None:
        raise PratError(
            "a --config file is already trusted; trust a directory with prat trust DIR",
            code="invalid_arguments",
        )
    if args.list and (args.revoke or args.directory is not None):
        raise PratError("--list cannot be combined with --revoke or DIR", code="invalid_arguments")
    if args.list:
        directories = list_trusted_directories(environ)
        _emit(
            {
                "directories": [
                    {"path": str(path), "exists": exists} for path, exists in directories
                ]
            },
            [
                _escape_controls(f"{path}{'' if exists else ' (missing)'}")
                for path, exists in directories
            ],
            json_mode=args.json,
            latch=latch,
        )
    elif args.revoke:
        path, revoked = revoke_directory(args.directory or ".", cwd=cwd, env=environ)
        _emit(
            {"path": str(path), "trusted": False},
            [_escape_controls(f"Revoked {path}" if revoked else f"{path} was not trusted")],
            json_mode=args.json,
            latch=latch,
        )
    else:
        path = trust_directory(args.directory or ".", cwd=cwd, env=environ)
        _emit(
            {"path": str(path), "trusted": True},
            [_escape_controls(f"Trusted {path} and everything under it")],
            json_mode=args.json,
            latch=latch,
        )


_VersionKey = tuple[tuple[str, ...], tuple[tuple[str, str], ...], Path]


def _run_adapter(
    resolved: ResolvedProfile,
    cwd: Path,
    labels: _NativeLabels,
    origins: Mapping[str, OptionOrigin],
    env: tuple[tuple[str, str], ...],
    version_cache: dict[_VersionKey, str] | None = None,
) -> Adapter:
    adapter = ADAPTERS[resolved.agent.name]
    if adapter.for_version is None:
        return adapter
    selected = adapter.for_version(_native_version(resolved, cwd, env, version_cache))
    _validate_adapter_arguments(selected, resolved, labels, origins)
    return selected


def _native_version(
    resolved: ResolvedProfile,
    cwd: Path,
    env: tuple[tuple[str, str], ...],
    version_cache: dict[_VersionKey, str] | None = None,
) -> str:
    key = (resolved.command, env, cwd)
    if version_cache is not None and key in version_cache:
        return version_cache[key]
    process, version, error = probe_version(
        resolved.command, resolved.agent, cwd, RUN_VERSION_TIMEOUT, env
    )
    if process.interrupted_by is not None:
        raise InputInterrupted(process.interrupted_by)
    failure = process.error
    if failure is not None and failure.code in {EXECUTABLE_NOT_FOUND, EXECUTABLE_NOT_EXECUTABLE}:
        raise PratError(failure.message, code=failure.code)
    if version is None:
        raise PratError(
            f"{resolved.agent.label} version probe failed: {error}", code=_probe_code(process)
        )
    if version_cache is not None:
        version_cache[key] = version
    return version


def _probe_code(process: ProcessResult) -> Code:
    if process.error is not None:
        return process.error.code
    if process.native_exit_code is not None and process.native_exit_code < 0:
        return "native_signal"
    return "native_exit"


def _decode_utf8(data: bytes, stream: str) -> tuple[str | None, ResultError | None]:
    try:
        return data.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, ResultError("output_encoding", f"agent {stream} is not valid UTF-8")


def _decode_process(
    adapter: Adapter, process: ProcessResult
) -> tuple[DecodedOutput, str, ResultError | None]:
    capture = process.capture
    decoded = capture.decoded if isinstance(capture, ConsumedCapture) else None
    stdout: str | None = None
    stdout_error: ResultError | None = None
    if decoded is None:
        stdout, stdout_error = _decode_utf8(raw_stdout(capture), "stdout")
    stderr, stderr_error = _decode_utf8(process.stderr, "stderr")
    if decoded is None:
        decoded = adapter.decode(stdout) if stdout is not None else DecodedOutput()
    return decoded, stderr or "", stdout_error or stderr_error


def _with_decode_cleanup_failure(
    decoded: DecodedOutput, stderr: str, cleanup_error: str | None
) -> tuple[DecodedOutput, str]:
    if cleanup_error is None or decoded.error is None:
        return decoded, stderr
    failure = decoded.error
    message = f"{failure.message}; process-group cleanup failed: {cleanup_error}"
    return (
        replace(decoded, error=ResultError(failure.code, message)),
        f"{stderr}\nprat: process-group cleanup failed: {cleanup_error}\n",
    )


def _cleanup_group(process: ProcessResult | None) -> str | None:
    if process is None or process.process_group is None:
        return None
    return cleanup_process_group(process.process_group)


def _with_failure(
    process: ProcessResult, failure: ResultError, cleanup_error: str | None
) -> ProcessResult:
    chosen = process.error or failure
    if cleanup_error is not None:
        chosen = ResultError(
            chosen.code, f"{chosen.message}; process-group cleanup failed: {cleanup_error}"
        )
    return replace(process, error=chosen)


def _after_run_failure(process: ProcessResult, failure: ResultError) -> ProcessResult:
    return _with_failure(process, failure, _cleanup_group(process))


def _after_run_presentation_failure(process: ProcessResult, error: Exception) -> ProcessResult:
    return _after_run_failure(process, _presentation_error(error))


@dataclass(frozen=True)
class _RunPlan:
    resolved: ResolvedProfile
    adapter: Adapter
    invocation: Invocation
    cwd: Path
    timeout: float
    consumer: ByteConsumer | None
    json_mode: bool
    trace: bool
    status_lines: bool
    environ: Mapping[str, str] = field(default_factory=dict)


def _execute(plan: _RunPlan, diagnostics: _Diagnostics) -> tuple[ProcessResult, NormalizedResult]:
    resolved = plan.resolved
    try:
        diagnostics.open()
        if plan.status_lines:
            diagnostics.line(f"prat: launching {resolved.agent.label}")
        diagnostics.flush()
    except diagnostics.start_errors as error:
        diagnostics.fail()
        failed = ProcessResult(RawCapture(), b"", None, 0, _presentation_error(error))
        return failed, normalize(resolved, failed, DecodedOutput())

    process = run(
        plan.invocation,
        plan.cwd,
        plan.timeout,
        consumer=plan.consumer,
        progress=diagnostics.progress_callback(),
    )

    def on_internal_error(error: Exception) -> tuple[ProcessResult, NormalizedResult]:
        failed = _after_run_internal_failure(process, error)
        return failed, normalize(resolved, failed, DecodedOutput())

    return _guard(lambda: _present_run(plan, diagnostics, process), on_internal_error)


def _after_run_internal_failure(process: ProcessResult, error: Exception) -> ProcessResult:
    return _after_run_failure(process, ResultError(INTERNAL_ERROR, _internal_message(error)))


def _present_run(
    plan: _RunPlan, diagnostics: _Diagnostics, process: ProcessResult
) -> tuple[ProcessResult, NormalizedResult]:
    resolved = plan.resolved
    decoded, native_stderr, encoding_error = _decode_process(plan.adapter, process)
    if encoding_error is not None and process.error is None:
        process = _after_run_failure(process, encoding_error)
    if resolved.options.schema is not None and decoded.error is not None:
        decoded, native_stderr = _with_decode_cleanup_failure(
            decoded, native_stderr, _cleanup_group(process)
        )
    result = normalize(resolved, process, decoded, estimated_cost=plan.adapter.estimated_cost)
    presentation_failed = False
    diagnostics.after_run()
    native_stdout = _trace_stdout(plan, process)
    if native_stdout:
        try:
            diagnostics.bytes(native_stdout + (b"" if native_stdout.endswith(b"\n") else b"\n"))
            if isinstance(plan.consumer, CapturingConsumer) and plan.consumer.truncated:
                limit = plan.consumer.limit
                diagnostics.line(f"prat: trace truncated at the {limit} byte limit")
        except diagnostics.write_errors as error:
            process = _after_run_presentation_failure(process, error)
            presentation_failed = True
            diagnostics.fail()
    if native_stderr:
        try:
            diagnostics.text(native_stderr + ("" if native_stderr.endswith("\n") else "\n"))
        except diagnostics.write_errors as error:
            process = _after_run_presentation_failure(process, error)
            presentation_failed = True
            diagnostics.fail()
    try:
        if plan.status_lines and result.status == "success":
            diagnostics.line(
                f"prat: {resolved.agent.label} finished in {format_duration(result.duration_ms)}"
            )
        if (plan.status_lines or not plan.json_mode) and result.error is not None:
            diagnostics.text(
                labelled(
                    "failure",
                    result.error.summary or result.error.message,
                    colour=_stderr_colour(plan.environ, stderr_is_tty=stderr_is_tty()),
                )
            )
        diagnostics.flush()
    except diagnostics.write_errors as error:
        process = _after_run_presentation_failure(process, error)
        presentation_failed = True
        diagnostics.fail()
    if presentation_failed:
        result = normalize(resolved, process, decoded, estimated_cost=plan.adapter.estimated_cost)
    return process, result


def _trace_stdout(plan: _RunPlan, process: ProcessResult) -> bytes:
    if not plan.trace:
        return b""
    if isinstance(plan.consumer, CapturingConsumer):
        return bytes(plan.consumer.stdout)
    if isinstance(process.capture, RawCapture):
        return process.capture.stdout
    return b""


@dataclass
class _RunState:
    json_mode: bool = False
    stdout: _StdoutLatch = field(default_factory=_StdoutLatch)
    resolved: ResolvedProfile | None = None
    process: ProcessResult | None = None
    resources: ExitStack = field(default_factory=ExitStack)
    version_cache: dict[_VersionKey, str] | None = None
    check_limit: bool = True
    stdin: TextIO | None = None


def _run_warnings(config: Config, parsed: RunArguments) -> Config:
    selected = config.blocked.get(parsed.selector)
    used = used_names(config, parsed.selector, parsed.template)
    return replace(
        config,
        warnings=(
            *(item for item in config.warnings if item != selected),
            *replacement_warnings(config, used),
        ),
    )


def _agent_warnings(adapter: Adapter, resolved: ResolvedProfile) -> tuple[str, ...]:
    return adapter.warnings(resolved) if adapter.warnings is not None else ()


def _print_notes(notes: tuple[str, ...], *, json_mode: bool) -> None:
    if not json_mode:
        for note in notes:
            _print_diagnostic(f"note: {note}", "plain")


def _report_problems(
    config: Config,
    files: tuple[ConfigFile, ...],
    problems: tuple[PratError, ...],
    notes: tuple[str, ...],
    *,
    json_mode: bool,
    latch: _StdoutLatch | None = None,
) -> int:
    _warn_except_collisions(config)
    if json_mode:
        return _emit_problems(files, problems, notes, latch=latch)
    for problem in problems:
        _print_diagnostic(problem)
    _print_notes(notes, json_mode=False)
    return problems[0].exit_code


def _emit_problems(
    files: tuple[ConfigFile, ...],
    problems: tuple[PratError, ...],
    notes: tuple[str, ...],
    *,
    latch: _StdoutLatch | None = None,
) -> int:
    error = _problems_error(problems)
    _emit(
        {**_error_payload(error), **_validation(files, problems, notes)},
        [],
        json_mode=True,
        latch=latch,
    )
    return error.exit_code


def _validation(
    files: tuple[ConfigFile, ...], problems: tuple[PratError, ...], notes: tuple[str, ...]
) -> dict[str, object]:
    return {
        "valid": not problems,
        "files": [_file_record(file) for file in files],
        "problems": _problem_records(problems),
        "notes": list(notes),
    }


@dataclass(frozen=True)
class _StepRun:
    input: str | None
    config_digest: str | None
    status_lines: bool = False


def _run_command(
    arguments: list[str],
    invocation_cwd: Path,
    environ: Mapping[str, str],
    step: _StepRun | None = None,
    *,
    stdin: TextIO | None = None,
) -> int:
    request = help_request(arguments) if step is None else None
    if request is not None:
        return _guard(
            lambda: _show_help(request, invocation_cwd, environ),
            lambda error: _run_internal_failure(error, _RunState(json_mode=request.json)),
        )
    state = _RunState(json_mode=step is not None or _json_requested(arguments))
    return _guard(
        lambda: _run_selected(arguments, invocation_cwd, environ, state, step, stdin=stdin),
        lambda error: _run_internal_failure(error, state),
    )


def _show_help(request: HelpRequest, cwd: Path, environ: Mapping[str, str]) -> int:
    try:
        _selector_help(request, cwd, environ)
    except PratError as error:
        if request.json:
            _emit(_error_payload(error), [], json_mode=True)
        else:
            _print_diagnostic(error)
        return error.exit_code
    return 0


def _help_command(
    topic: list[str],
    request: HelpRequest,
    cwd: Path,
    environ: Mapping[str, str],
    *,
    latch: _StdoutLatch | None = None,
) -> None:
    if not topic or topic[0] in MANAGEMENT_COMMANDS:
        _emit_command_help(tuple(topic), json_mode=request.json, latch=latch)
    elif len(topic) > 1:
        raise unrecognized_argument(topic[1], ())
    else:
        _selector_help(replace(request, selector=topic[0]), cwd, environ, latch=latch)


def _emit_command_help(
    path: tuple[str, ...], *, json_mode: bool, latch: _StdoutLatch | None = None
) -> None:
    if json_mode:
        _emit(command_help_page(path), [], json_mode=True, latch=latch)
    else:
        sys.stdout.write(command_help(path))


def _selector_help(
    request: HelpRequest,
    cwd: Path,
    environ: Mapping[str, str],
    *,
    latch: _StdoutLatch | None = None,
) -> None:
    if request.selector is None:
        _emit_command_help((), json_mode=request.json, latch=latch)
        return
    config = load_config(request.config, cwd=cwd, env=environ)
    if request.json:
        _emit(help_page(config, request.selector, shutil.which), [], json_mode=True, latch=latch)
    else:
        sys.stdout.write(help_text(config, request.selector))


def _run_internal_failure(error: Exception, state: _RunState) -> int:
    _cleanup_group(state.process)
    return _internal_failure(
        error,
        lambda message: _internal_payload(message, state.resolved),
        state.stdout,
        json_mode=state.json_mode,
    )


def _internal_payload(message: str, resolved: ResolvedProfile | None) -> dict[str, object]:
    return validation_error(
        Exception(message),
        INTERNAL_ERROR,
        exit_code_for(INTERNAL_ERROR),
        status="error",
        resolved=resolved,
    )


def _resolve_run_paths(
    parsed: RunArguments, invocation_cwd: Path, environ: Mapping[str, str]
) -> RunArguments:
    def resolved_many(values: tuple[str, ...] | None, flag: str) -> tuple[str, ...] | None:
        if values is None:
            return None
        origin = OptionOrigin(flag, "invalid_arguments")
        return tuple(resolve_path(value, invocation_cwd, origin, environ) for value in values)

    def resolved_one(value: str | None, flag: str) -> str | None:
        if value is None:
            return None
        return resolve_path(value, invocation_cwd, OptionOrigin(flag, "invalid_arguments"), environ)

    options = replace(
        parsed.options,
        add_dirs=resolved_many(parsed.options.add_dirs, "--add-dir"),
        attachments=resolved_many(parsed.options.attachments, "--attachment"),
        instructions_file=resolved_one(parsed.options.instructions_file, "--instructions-file"),
        schema=resolved_one(parsed.options.schema, "--schema"),
    )
    cwd = parsed.cwd
    if cwd is not None:
        cwd = str(expand_path(cwd, OptionOrigin("--cwd", "invalid_arguments"), environ))
    source = parsed.prompt_source
    if source is not None and source.kind == "file" and source.value and source.value[0] == "~":
        origin = OptionOrigin(source.flag or "--file", "invalid_arguments")
        source = replace(source, value=str(expand_path(source.value, origin, environ)))
    origin = OptionOrigin("--context", "invalid_arguments")
    contexts = tuple(
        str(expand_path(value, origin, environ)) if value.startswith("~") else value
        for value in parsed.contexts
    )
    return replace(parsed, options=options, cwd=cwd, prompt_source=source, contexts=contexts)


def _prepare_run_instructions(
    resolved: ResolvedProfile, origins: Mapping[str, OptionOrigin]
) -> ResolvedProfile:
    if resolved.options.instructions_file is None:
        return resolved
    text = read_instructions(
        resolved.options.instructions_file,
        origins.get("instructions_file", OptionOrigin("instructions_file")),
    )
    return replace(
        resolved, options=replace(resolved.options, instructions=text, instructions_file=None)
    )


def _prepare_run_paths(
    resolved: ResolvedProfile, origins: Mapping[str, OptionOrigin], labels: _NativeLabels
) -> ResolvedProfile:
    if resolved.options.add_dirs:
        paths = prepare_directories(
            resolved.options.add_dirs,
            origins.get("add_dirs", OptionOrigin("add_dirs", "invalid_arguments")),
        )
        resolved = replace(resolved, options=replace(resolved.options, add_dirs=paths))
    _validate_native_arguments(resolved, labels, origins)
    if not resolved.options.attachments:
        return resolved
    paths = prepare_attachments(
        resolved.options.attachments,
        origins.get("attachments", OptionOrigin("attachments", "invalid_arguments")),
    )
    resolved = replace(resolved, options=replace(resolved.options, attachments=paths))
    _validate_native_arguments(resolved, labels, origins)
    return resolved


def _validate_schema_extraction(
    config: Config, parsed: RunArguments, resolved: ResolvedProfile
) -> None:
    if resolved.options.schema is not None and parsed.extract is not None:
        flags = option_flags(parsed.options)
        origins = option_origins(config, parsed.selector, parsed.options, flags)
        schema = origins.get("schema", OptionOrigin("schema")).label
        raise PratError(
            f"{parsed.extract} cannot be combined with {schema}", code="invalid_arguments"
        )


def _prepare_run_schema(
    adapter: Adapter,
    resolved: ResolvedProfile,
    origins: Mapping[str, OptionOrigin],
    resources: ExitStack,
) -> ResolvedProfile:
    if resolved.options.schema is None:
        return resolved
    origin = origins.get("schema", OptionOrigin("schema"))
    transport = adapter.schema_transport
    if transport is None:
        raise PratError(
            f"{origin.label}: {resolved.agent.label} does not support schema output",
            code=origin.code,
        )
    prepared = resources.enter_context(prepare_schema(resolved.options.schema, origin, transport))
    if adapter.validate_schema is not None:
        try:
            adapter.validate_schema(prepared)
        except PratError as error:
            raise PratError(f"{origin.label}: {error}", code=origin.code) from error
    return replace(resolved, prepared_schema=prepared)


def _notify_after_run(
    resolved: ResolvedProfile, result: NormalizedResult, environ: Mapping[str, str]
) -> None:
    notify_after_run(
        resolved.agent.label,
        resolved.options,
        result.status,
        result.duration_ms,
        environ,
        stderr_is_tty=stderr_is_tty(),
    )


def _finish_run(
    resolved: ResolvedProfile,
    result: NormalizedResult,
    state: _RunState,
    environ: Mapping[str, str],
    *,
    step: bool,
) -> None:
    payload = result_dict(result, include_summary=step)
    _emit_result(payload, state.stdout, json_mode=state.json_mode)
    _guard(lambda: _notify_after_run(resolved, result, environ), lambda _: None)


def _log_run(record: dict[str, object], invocation_cwd: Path, environ: Mapping[str, str]) -> None:
    value = environ.get(RUN_LOG_VARIABLE)
    if not value:
        return
    try:
        path = invocation_cwd / expand_home(value, environ)
    except RuntimeError:
        _warn_run_log(f"cannot write run log {value}: cannot expand '~'", environ)
        return
    try:
        append_record(path, record)
    except (OSError, ValueError) as error:
        _warn_run_log(f"cannot write run log {path}: {plain_reason(error)}", environ)


def _warn_run_log(message: str, environ: Mapping[str, str]) -> None:
    try:
        _print_diagnostic(message, "warning", environ=environ, stderr_is_tty=stderr_is_tty())
        sys.stderr.flush()
    except (AttributeError, OSError, ValueError):
        _silence_broken_stream("stderr")


def _active_template(config: Config, parsed: RunArguments) -> tuple[str, str] | None:
    if parsed.template is not None:
        template = config.templates.get(parsed.template)
        if template is None:
            raise PratError(
                f"unknown template {parsed.template!r}"
                + did_you_mean(
                    parsed.template, config.templates, "run 'prat list templates' to list choices"
                ),
                code="invalid_arguments",
            )
        return template.prompt, f"template '{parsed.template}'"
    profile = config.profiles.get(parsed.selector)
    if profile is None or profile.prompt is None:
        return None
    return profile.prompt.prompt, f"profile '{parsed.selector}' prompt"


def _bind_run_input(config: Config, parsed: RunArguments) -> tuple[str | None, BoundInput]:
    active = _active_template(config, parsed)
    template, label = active if active is not None else (None, "")
    bound = bind_run_input(
        template,
        label,
        parsed.words,
        parsed.parameters,
        parsed.prompt_source,
        selector=parsed.selector,
    )
    return template, bound


def _with_step(parsed: RunArguments, step: _StepRun | None) -> RunArguments:
    if step is None:
        return parsed
    parsed = replace(parsed, json=True, options=replace(parsed.options, notify=False))
    if step.input is None:
        return parsed
    if parsed.prompt_source is not None:
        raise PratError(
            f"provide exactly one prompt source; got {parsed.prompt_source.flag} and workflow input",
            code="invalid_arguments",
        )
    return replace(parsed, prompt_source=PromptSource("inline", step.input, "workflow input"))


@dataclass(frozen=True)
class _PreparedRun:
    resolved: ResolvedProfile
    adapter: Adapter
    template: str | None
    bound: BoundInput
    cwd: Path


def _prepare_run(
    parsed: RunArguments,
    config: Config,
    resolved: ResolvedProfile,
    invocation_cwd: Path,
    state: _RunState,
    env: tuple[tuple[str, str], ...],
) -> _PreparedRun:
    _validate_schema_extraction(config, parsed, resolved)
    fallback = OptionOrigin(f"selector {parsed.selector!r}.native_args")
    flags = option_flags(parsed.options)
    origins = option_origins(config, parsed.selector, parsed.options, flags)
    configured = option_origins(
        config, parsed.selector, replace(parsed.options, native_args=None), flags
    )
    labels = _NativeLabels(
        configured.get("native_args", fallback).label,
        origins.get("native_args", fallback).label,
        len(parsed.options.native_args or ()),
    )
    resolved = _prepare_run_paths(resolved, origins, labels)
    cwd = _run_cwd(parsed.cwd, invocation_cwd)
    template, bound = _bind_run_input(config, parsed)
    _check_stdin_context(
        parsed, bound.source, absent=template is not None or parsed.edit is not None
    )
    adapter = _run_adapter(resolved, cwd, labels, origins, env, state.version_cache)
    resolved = _prepare_run_schema(adapter, resolved, origins, state.resources)
    resolved = _prepare_run_instructions(resolved, origins)
    return _PreparedRun(resolved, adapter, template, bound, cwd)


def _check_executable(executable: str, cwd: Path, environ: Mapping[str, str]) -> None:
    problem = executable_problem(executable, cwd, environ)
    if problem is not None:
        raise PratError(problem.message, code=problem.code)


class _BuiltRun(NamedTuple):
    prepared: _PreparedRun
    invocation: Invocation
    prompt: PromptPreview


def _build_run(
    parsed: RunArguments,
    config: Config,
    invocation_cwd: Path,
    environ: Mapping[str, str],
    state: _RunState,
    *,
    stdin: TextIO | None,
) -> _BuiltRun:
    resolved = resolve_profile(
        config, parsed.selector, parsed.options, option_flags(parsed.options)
    )
    state.resolved = resolved
    origins = option_origins(config, parsed.selector)
    env = expand_env(resolved.options.env or (), origins, environ)
    prepared = _prepare_run(parsed, config, resolved, invocation_cwd, state, env)
    agent_environ = _agent_environ(environ, env)
    _check_provider_key(
        prepared.adapter,
        prepared.resolved,
        option_origins(config, parsed.selector, parsed.options, option_flags(parsed.options)),
        agent_environ,
    )
    limit_origin = _origin_text(
        config, resolved.agent.name, "max_prompt", origins.get("max_prompt")
    )
    limit = _prompt_limit(prepared.adapter, prepared.resolved, limit_origin)
    effective_limit = limit if state.check_limit else PromptLimit(sys.maxsize)
    prompt = _run_prompt(parsed, prepared, invocation_cwd, stdin=stdin, limit=effective_limit)
    _check_executable(prepared.resolved.command[0], prepared.cwd, agent_environ)
    if parsed.edit is not None:
        prompt = edit_prompt(prompt, invocation_cwd, environ, effective_limit, parsed.edit)
    invocation = _with_env(
        prepared.adapter.build(prepared.resolved, prompt), env, origins, resolved.agent, environ
    )
    preview = PromptPreview(prompt, limit, limit_origin)
    return _BuiltRun(prepared, invocation, preview)


def _step_preparer(
    config: Config, invocation_cwd: Path, environ: Mapping[str, str]
) -> StepPreparer:
    version_cache: dict[_VersionKey, str] = {}

    def prepare(
        arguments: tuple[str, ...], text: str | None, *, markers: tuple[str, ...]
    ) -> PreviewParts:
        parsed = _parsed_run(
            list(arguments), _StepRun(text, config.local_digest), invocation_cwd, environ
        )
        _validate_selected_native_arguments(config, parsed.selector)
        state = _RunState(version_cache=version_cache, check_limit=not markers)
        with state.resources:
            built = _build_run(
                parsed,
                config,
                invocation_cwd,
                environ,
                state,
                stdin=None,
            )
            _check_marked_size(built.prompt, markers)
            parts = preview_parts(
                built.prepared.resolved, built.invocation, built.prepared.cwd, built.prompt
            )
            return parts._replace(
                warnings=_agent_warnings(built.prepared.adapter, built.prepared.resolved)
            )

    return prepare


def _check_marked_size(prompt: PromptPreview, markers: tuple[str, ...]) -> None:
    encoded = {marker.encode("utf-8") for marker in markers}
    size = len(prompt.text) - sum(prompt.text.count(marker) * len(marker) for marker in encoded)
    if size > prompt.limit.size:
        raise prompt_too_large(None, prompt.limit)


def _check_stdin_context(
    parsed: RunArguments, source: PromptSource | None, *, absent: bool
) -> None:
    count = parsed.contexts.count(STDIN_CONTEXT)
    if count > 1:
        raise PratError(
            "--context - can be given once; standard input is read only once",
            code="invalid_arguments",
        )
    if count == 0:
        return
    if source is not None and (
        source.kind == "stdin" or (source.kind == "file" and source.value == "-")
    ):
        raise PratError(
            "--context -: standard input is already the prompt", code="invalid_arguments"
        )
    if source is None and not absent:
        raise PratError(
            "--context - reads standard input; give the prompt as text, --prompt TEXT or "
            "--file PATH",
            code="invalid_arguments",
        )


def _run_prompt(
    parsed: RunArguments,
    prepared: _PreparedRun,
    invocation_cwd: Path,
    *,
    stdin: TextIO | None,
    limit: PromptLimit,
) -> bytes:
    template = prepared.template
    stdin_context = STDIN_CONTEXT in parsed.contexts
    prompt = acquire_prompt(
        prepared.bound.source,
        invocation_cwd,
        None if stdin_context else stdin,
        allow_absent=template is not None or parsed.edit is not None,
        allow_blank=parsed.edit is not None,
        limit=limit,
    )
    if template is not None:
        prompt = render_template(
            template,
            prompt,
            parameters=prepared.bound.parameters,
            allow_blank=parsed.edit is not None,
            limit=limit,
        )
    return prepend_contexts(parsed.contexts, prompt, invocation_cwd, stdin, limit=limit)


def _with_env(
    invocation: Invocation,
    env: tuple[tuple[str, str], ...],
    origins: Mapping[str, OptionOrigin],
    agent: AgentSpec,
    environ: Mapping[str, str],
) -> Invocation:
    names = tuple(name for name, _ in env)
    clash = next((name for name, _ in invocation.env if name in names), None)
    if clash is not None:
        origin = origins.get(f"env.{clash}", OptionOrigin(f"env.{clash}"))
        raise PratError(
            f"{origin.label}: prat sets {clash} for {agent.label}; remove it from env",
            code=origin.code,
        )
    own = tuple(
        expand_env(((name, value),), {}, _agent_environ(environ, env))[0]
        if name in invocation.private_env
        else (name, value)
        for name, value in invocation.env
    )
    return replace(
        invocation,
        env=(*own, *env),
        private_env=(*invocation.private_env, *names),
    )


def _agent_environ(environ: Mapping[str, str], env: tuple[tuple[str, str], ...]) -> dict[str, str]:
    return {**environ, **dict(env)}


def _check_provider_key(
    adapter: Adapter,
    resolved: ResolvedProfile,
    origins: Mapping[str, OptionOrigin],
    environ: Mapping[str, str],
) -> None:
    provider = resolved.options.provider
    key = adapter.provider_key
    if provider is None or key is None or environ.get(key):
        return
    origin = origins.get("provider", OptionOrigin("provider"))
    raise PratError(
        f"{origin.label} {provider!r}: {resolved.agent.label} needs {key} set to "
        "your OpenRouter key in prat's environment or the profile's env",
        code=origin.code,
    )


def _prompt_limit(adapter: Adapter, resolved: ResolvedProfile, origin: str) -> PromptLimit:
    max_prompt = resolved.options.max_prompt
    if max_prompt is None:
        raise PratError("resolved max_prompt is missing", code="invalid_arguments")
    return prompt_limit(
        max_prompt,
        adapter.prompt_delivery,
        adapter.prompt_prefix,
        resolved.agent.label,
        origin,
        sys.platform,
    )


def _run_plan(
    parsed: RunArguments,
    prepared: _PreparedRun,
    invocation: Invocation,
    environ: Mapping[str, str],
    *,
    json_mode: bool,
    status_lines: bool,
) -> _RunPlan:
    resolved = prepared.resolved
    timeout = resolved.options.timeout
    if timeout is None:
        raise PratError("resolved timeout is missing", code="invalid_arguments")
    adapter = prepared.adapter.for_schema(resolved.options.schema is not None)
    consumer = adapter.consumer() if adapter.consumer is not None else None
    return _RunPlan(
        resolved=resolved,
        adapter=adapter,
        invocation=invocation,
        cwd=prepared.cwd,
        timeout=timeout,
        consumer=CapturingConsumer(consumer) if parsed.trace and consumer is not None else consumer,
        json_mode=json_mode,
        trace=parsed.trace,
        status_lines=status_lines,
        environ=environ,
    )


def _run_selected(
    arguments: list[str],
    invocation_cwd: Path,
    environ: Mapping[str, str],
    state: _RunState,
    step: _StepRun | None = None,
    *,
    stdin: TextIO | None = None,
) -> int:
    try:
        try:
            parsed = _parsed_run(arguments, step, invocation_cwd, environ)
        except PratError:
            refused = (
                None
                if step is not None
                else _workflow_refusal(arguments, invocation_cwd, environ, state)
            )
            if refused is not None:
                return refused
            raise
        state.json_mode = parsed.json
        state.stdin = stdin
        config = load_config(parsed.config, cwd=invocation_cwd, env=environ)
        if step is not None and config.local_digest != step.config_digest:
            raise PratError(
                f"{parsed.config or '.pratfile'}: local config changed since the workflow started"
            )
        if step is None and parsed.selector in config.workflows:
            _emit_config_warnings(
                _run_warnings(config, parsed),
                _StreamDiagnostics(),
                environ,
                stderr_is_tty=stderr_is_tty(),
            )
            _validate_selected_native_arguments(config, parsed.selector)
            prepare = _step_preparer(config, invocation_cwd, environ)
            setup = WorkflowSetup(config, invocation_cwd, environ, prepare)
            return run_workflow(arguments, parsed, setup, state.stdout)
        return _run_single(parsed, config, invocation_cwd, environ, state, step)
    except InputInterrupted as error:
        exit_code = SIGNAL_EXIT_BASE + error.signum
        payload = validation_error(
            error, "interrupted", exit_code, status="interrupted", resolved=state.resolved
        )
        if state.json_mode:
            _emit_json(payload, state.stdout)
        else:
            _print_diagnostic(error)
        return exit_code
    except PratError as error:
        payload = validation_error(
            error, error.code, error.exit_code, status="error", resolved=state.resolved
        )
        if state.json_mode:
            _emit_json(payload, state.stdout)
        else:
            _print_diagnostic(error)
        return error.exit_code


def _run_single(
    parsed: RunArguments,
    config: Config,
    invocation_cwd: Path,
    environ: Mapping[str, str],
    state: _RunState,
    step: _StepRun | None,
) -> int:
    with (
        state.resources,
        closing(_diagnostics_for(progress=parsed.progress)) as diagnostics,
    ):
        if step is None:
            _emit_config_warnings(
                _run_warnings(config, parsed),
                diagnostics,
                environ,
                stderr_is_tty=stderr_is_tty(),
            )
        _validate_selected_native_arguments(config, parsed.selector)
        built = _build_run(parsed, config, invocation_cwd, environ, state, stdin=state.stdin)
        prepared, invocation = built.prepared, built.invocation
        _emit_config_warnings(
            replace(config, warnings=_agent_warnings(prepared.adapter, prepared.resolved)),
            diagnostics,
            environ,
            stderr_is_tty=stderr_is_tty(),
        )
        if parsed.dry_run:
            _preview(
                prepared.resolved,
                invocation,
                prepared.cwd,
                state.stdout,
                json_mode=state.json_mode,
                prompt=built.prompt,
            )
            return 0
        status_lines = (
            _status_lines(progress=parsed.progress, stderr_is_tty=stderr_is_tty())
            if step is None
            else parsed.progress or step.status_lines
        )
        plan = _run_plan(
            parsed,
            prepared,
            invocation,
            environ,
            json_mode=state.json_mode,
            status_lines=status_lines,
        )
        started_at = datetime.now(UTC)
        process, result = _execute(plan, diagnostics)
        finished_at = datetime.now(UTC)
        state.process = process
    if parsed.extract:
        result = replace(result, output=extract_code(result.output))
    delivered = True
    try:
        _finish_run(plan.resolved, result, state, environ, step=step is not None)
        if environ.get(RUN_LOG_VARIABLE):
            delivered = _flush_stdout()
    finally:
        _log_run(run_record(result, started_at, finished_at), invocation_cwd, environ)
    return result.exit_code if delivered else exit_code_for(OUTPUT_IO_ERROR)


def _parsed_run(
    arguments: list[str], step: _StepRun | None, invocation_cwd: Path, environ: Mapping[str, str]
) -> RunArguments:
    return _resolve_run_paths(_with_step(_parse_run(arguments), step), invocation_cwd, environ)


def _workflow_refusal(
    arguments: list[str], invocation_cwd: Path, environ: Mapping[str, str], state: _RunState
) -> int | None:
    selector, config_option = run_selector(arguments)
    try:
        config = load_config(config_option, cwd=invocation_cwd, env=environ)
    except PratError:
        return None
    if selector is None or selector not in config.workflows:
        return None
    return refuse_flags(arguments, selector, config_option, state.stdout, json_mode=state.json_mode)


def _read_step_spec(stdin: BinaryIO, limit: int) -> tuple[list[str], _StepRun, int]:
    chunks: list[bytes] = []
    size = 0
    while size <= limit:
        try:
            chunk = stdin.read(min(65536, limit + 1 - size))
        except (OSError, ValueError) as error:
            raise PratError(
                f"cannot read workflow step spec: {plain_reason(error)}", code="invalid_arguments"
            ) from error
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    if size > limit:
        raise PratError(
            f"workflow step spec exceeds the {limit} byte limit",
            code="invalid_arguments",
        )
    try:
        spec = json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise PratError(
            f"workflow step spec is not valid JSON: {error}", code="invalid_arguments"
        ) from error
    parsed = parse_step_spec(spec)
    return (
        list(parsed.arguments),
        _StepRun(parsed.text, parsed.config_digest, parsed.status_lines),
        parsed.parent,
    )


def _step_failure(error: PratError) -> int:
    payload = validation_error(error, error.code, error.exit_code, status="error", resolved=None)
    _emit_json(payload, _StdoutLatch())
    return error.exit_code


def _step_command(
    stdin: BinaryIO,
    invocation_cwd: Path,
    environ: Mapping[str, str],
    watch_parent: Callable[[int], None],
    spec_bytes: int,
) -> int:
    try:
        arguments, step, parent = _read_step_spec(stdin, spec_bytes)
    except PratError as error:
        return _step_failure(error)
    watch_parent(parent)
    return _run_command(arguments, invocation_cwd, environ, step, stdin=None)
