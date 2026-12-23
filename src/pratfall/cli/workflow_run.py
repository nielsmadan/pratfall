import json
import os
import shlex
import sys
import time
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import NamedTuple, Protocol

from pratfall.cli.parsing import (
    RunArguments,
    _run_cwd,
    flag_setting,
    option_flags,
    refused_workflow_flag,
)
from pratfall.cli.presentation import (
    PreviewParts,
    _emit_result,
    _emit_stdout,
    _escape_controls,
    _guard,
    _internal_message,
    _print_diagnostic,
    _silence_broken_stream,
    _status_lines,
    _stderr_colour,
    _stderr_is_tty,
    _StdoutLatch,
    each_options,
    labelled,
)
from pratfall.codes import (
    INTERNAL_ERROR,
    INTERRUPTED,
    INVALID_ARGUMENTS,
    OUTPUT_IO_ERROR,
    SIGNAL_EXIT_BASE,
    exit_code_for,
)
from pratfall.config import merge_options, reject_blocked, resolve_profile
from pratfall.errors import PratError, plain_reason
from pratfall.limits import DEFAULT_MAX_PROMPT
from pratfall.models import Config, ResolvedProfile, Workflow, WorkflowStep
from pratfall.notify import encode, notification_for, send, should_notify
from pratfall.prompt_input import (
    InputInterrupted,
    PromptLimit,
    PromptSource,
    acquire_prompt,
    size_text,
)
from pratfall.prompt_templates import bind_input
from pratfall.workflow_plan import (
    InputLimit,
    WorkflowResult,
    cannot_start_result,
    consumes_input,
    early_result,
    step_parameters,
    step_problem,
    workflow_parameters,
    workflow_prompts,
    workflow_result,
)
from pratfall.workflow_supervisor import PreparedWorkflow, launch_input, step_prefix, supervise

_LAUNCHER: tuple[str, ...] = (sys.executable, "-P", "-m", "pratfall", "__step")


class StepPreparer(Protocol):
    def __call__(
        self, arguments: tuple[str, ...], text: str | None, *, markers: tuple[str, ...]
    ) -> PreviewParts: ...


class WorkflowSetup(NamedTuple):
    config: Config
    invocation_cwd: Path
    prepare_step: StepPreparer


def run_workflow(
    arguments: list[str],
    parsed: RunArguments,
    setup: WorkflowSetup,
    latch: _StdoutLatch,
    *,
    launcher: tuple[str, ...] = _LAUNCHER,
) -> int:
    return _guard(
        lambda: _run_workflow(arguments, parsed, setup, latch, launcher),
        lambda error: _internal_failure(parsed, latch, error),
    )


def _run_workflow(
    arguments: list[str],
    parsed: RunArguments,
    setup: WorkflowSetup,
    latch: _StdoutLatch,
    launcher: tuple[str, ...],
) -> int:
    config, invocation_cwd = setup.config, setup.invocation_cwd
    name = parsed.selector
    try:
        prepared = _prepare(arguments, parsed, config, invocation_cwd)
        previews, problems = _prepared_steps(prepared, config, setup.prepare_step)
    except InputInterrupted as error:
        exit_code = SIGNAL_EXIT_BASE + error.signum
        message = str(error)
        payload = early_result(name, "interrupted", INTERRUPTED, message, exit_code)
        return _emit_early(payload, message, exit_code, latch, json_mode=parsed.json)
    except PratError as error:
        message = str(error)
        payload = early_result(name, "error", error.code, message, error.exit_code)
        return _emit_early(payload, message, error.exit_code, latch, json_mode=parsed.json)
    if problems:
        return _emit_cannot_start(name, prepared.workflow, problems, latch, json_mode=parsed.json)
    if parsed.dry_run:
        try:
            _emit_dry_run(prepared, previews, latch, json_mode=parsed.json)
        except PratError as error:
            message = str(error)
            payload = early_result(name, "error", error.code, message, error.exit_code)
            return _emit_early(payload, message, error.exit_code, latch, json_mode=parsed.json)
        return 0
    started = time.monotonic()
    supervised = supervise(prepared, launcher, invocation_cwd)
    duration_ms = max(0, round((time.monotonic() - started) * 1000))
    result = workflow_result(
        name,
        prepared.workflow,
        supervised.outcomes,
        duration_ms,
        supervised.interrupted_by,
        supervised.items,
    )
    _emit_workflow(name, result, latch, json_mode=parsed.json)
    _guard(lambda: _notify(config, parsed, result), lambda _: None)
    return result.exit_code


def _prepare(
    arguments: list[str], parsed: RunArguments, config: Config, invocation_cwd: Path
) -> PreparedWorkflow:
    name = parsed.selector
    workflow = config.workflows[name]
    _reject_flags(arguments, _help_command(name, parsed.config))
    prompts = workflow_prompts(config, workflow)
    names = workflow_parameters(workflow, prompts)
    label = f"workflow '{name}'"
    consumes = consumes_input(workflow)
    if not consumes and not names and parsed.words:
        raise PratError(f"{label} takes no input; got a prompt word", code=INVALID_ARGUMENTS)
    bound = bind_input(
        names,
        label,
        parsed.words,
        parsed.parameters,
        parsed.prompt_source,
        selector=name,
    )
    if not consumes and bound.source is not None:
        given = bound.source.flag or "a prompt word"
        raise PratError(f"{label} takes no input; got {given}", code=INVALID_ARGUMENTS)
    resolved = {
        step.name: _step_profile(config, name, step, parsed)
        for step in workflow.steps
        if step.selector not in config.blocked
    }
    timeouts = {
        step: _resolved_value(profile.options.timeout, "timeout")
        for step, profile in resolved.items()
    }
    limit = max(
        (
            _resolved_value(profile.options.max_prompt, "max_prompt")
            for profile in resolved.values()
        ),
        default=DEFAULT_MAX_PROMPT,
    )
    _run_cwd(parsed.cwd, invocation_cwd)
    origin = f"largest step max_prompt in {label}"
    base = (
        _base_input(bound.source, invocation_cwd, PromptLimit(limit, origin=origin))
        if consumes
        else None
    )
    return PreparedWorkflow(
        name=name,
        workflow=workflow,
        prompts=prompts,
        values=bound.parameters,
        timeouts=timeouts,
        base=base,
        passthrough=_passthrough(parsed),
        prompt_limit=InputLimit(limit, f"{size_text(limit)} ({origin})"),
        config_digest=config.local_digest,
        status_lines=_status_lines(progress=parsed.progress),
    )


def refuse_flags(
    arguments: list[str], name: str, config: str | None, latch: _StdoutLatch, *, json_mode: bool
) -> int | None:
    try:
        _reject_flags(arguments, _help_command(name, config))
    except PratError as error:
        message = str(error)
        payload = early_result(name, "error", error.code, message, error.exit_code)
        return _emit_early(payload, message, error.exit_code, latch, json_mode=json_mode)
    return None


def _reject_flags(arguments: list[str], help_command: str) -> None:
    rejected = refused_workflow_flag(arguments)
    if rejected is not None:
        raise PratError(_rejection(rejected, help_command), code=INVALID_ARGUMENTS)


def _help_command(name: str, config: str | None) -> str:
    return shlex.join(["prat", "help", name, *(["--config", config] if config else [])])


def _rejection(flag: str, help_command: str) -> str:
    refused = f"{flag} is not supported for workflows"
    if flag == "--context":
        return f"{refused}; pass the material as the workflow's input with -f"
    if flag in {"-e", "--edit"}:
        return f"{refused}; write the input to a file and pass it with -f"
    key = flag_setting(flag)
    if key is None:
        return refused
    return f"{refused}; set {key} in the step profiles ({help_command} lists them)"


def _step_profile(
    config: Config, name: str, step: WorkflowStep, parsed: RunArguments
) -> ResolvedProfile:
    try:
        return resolve_profile(
            config, step.selector, parsed.options, option_flags(parsed.options), check=False
        )
    except PratError as error:
        raise PratError(
            f"workflow '{name}' step '{step.name}': {error}", code=error.code
        ) from error


def _resolved_value[T](value: T | None, key: str) -> T:
    if value is None:
        raise PratError(f"resolved {key} is missing", code=INVALID_ARGUMENTS)
    return value


def _base_input(
    source: PromptSource | None, invocation_cwd: Path, limit: PromptLimit
) -> str | None:
    prompt = acquire_prompt(source, invocation_cwd, sys.stdin, allow_absent=True, limit=limit)
    return prompt.decode("utf-8") or None


def _passthrough(parsed: RunArguments) -> tuple[str, ...]:
    timeout = parsed.options.timeout
    values = (
        ("--config", parsed.config),
        ("--cwd", parsed.cwd),
        ("--timeout", None if timeout is None else repr(timeout)),
    )
    switches = (("--progress", parsed.progress), ("--trace", parsed.trace))
    return (
        *(f"{flag}={value}" for flag, value in values if value is not None),
        *(flag for flag, enabled in switches if enabled),
    )


def _emit_early(
    payload: dict[str, object],
    message: str,
    exit_code: int,
    latch: _StdoutLatch,
    *,
    json_mode: bool,
) -> int:
    if json_mode:
        _emit_stdout(json.dumps(payload, ensure_ascii=False), latch)
    else:
        _print_diagnostic(message)
    return exit_code


def _prepared_steps(
    prepared: PreparedWorkflow,
    config: Config,
    prepare_step: StepPreparer,
) -> tuple[dict[str, PreviewParts], list[tuple[WorkflowStep, PratError]]]:
    previews: dict[str, PreviewParts] = {}
    problems: list[tuple[WorkflowStep, PratError]] = []
    for step in prepared.workflow.steps:
        try:
            reject_blocked(config, step.selector)
            previews[step.name] = _prepare_step(prepared, step, prepare_step)
        except PratError as error:
            problems.append((step, error))
    return previews, problems


def _prepare_step(
    prepared: PreparedWorkflow,
    step: WorkflowStep,
    prepare_step: StepPreparer,
) -> PreviewParts:
    dependencies = tuple(dict.fromkeys((*step.after, *step.bind.values())))
    outputs = {name: f"<output of {name}>" for name in dependencies}
    item = None if step.each is None else f"<item of {step.each}>"
    marked = item is not None or bool(step.bind) or (step.input == "upstream" and bool(step.after))
    text, arguments, problem = launch_input(prepared, step, item, outputs, check_size=not marked)
    if problem is not None:
        raise PratError(problem, code=INVALID_ARGUMENTS)
    markers = (*outputs.values(), *(() if item is None else (item,))) if marked else ()
    return prepare_step(arguments, text, markers=markers)


def _emit_cannot_start(
    name: str,
    workflow: Workflow,
    problems: list[tuple[WorkflowStep, PratError]],
    latch: _StdoutLatch,
    *,
    json_mode: bool,
) -> int:
    if json_mode:
        payload = cannot_start_result(name, workflow, problems)
        _emit_stdout(json.dumps(payload, ensure_ascii=False), latch)
    else:
        for failing, problem in problems:
            _print_diagnostic(
                f"workflow '{name}' cannot start: {step_problem(failing.name, problem)}"
            )
    return problems[0][1].exit_code


def _internal_failure(parsed: RunArguments, latch: _StdoutLatch, error: Exception) -> int:
    message = _internal_message(error)
    exit_code = exit_code_for(INTERNAL_ERROR)
    payload = early_result(parsed.selector, "error", INTERNAL_ERROR, message, exit_code)
    with suppress(OSError, ValueError):
        if parsed.json and not latch.emitted:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            _print_diagnostic(message)
    return exit_code


def _step_parameters(prepared: PreparedWorkflow, step: WorkflowStep) -> dict[str, str]:
    return step_parameters(step, prepared.prompts[step.selector], prepared.values)


def _emit_dry_run(
    prepared: PreparedWorkflow,
    previews: Mapping[str, PreviewParts],
    latch: _StdoutLatch,
    *,
    json_mode: bool,
) -> None:
    _emit_step_warnings(prepared, previews)
    if json_mode:
        _emit_stdout(json.dumps(_dry_run_payload(prepared, previews), ensure_ascii=False), latch)
        return
    blocks = (
        _dry_run_block(_dry_run_line(prepared, step), previews[step.name])
        for step in prepared.workflow.steps
    )
    _emit_stdout("\n\n".join(blocks), latch)


def _emit_step_warnings(prepared: PreparedWorkflow, previews: Mapping[str, PreviewParts]) -> None:
    warnings = [
        (step.name, warning)
        for step in prepared.workflow.steps
        for warning in previews[step.name].warnings
    ]
    if not warnings:
        return
    try:
        colour = _stderr_colour()
        for step_name, warning in warnings:
            sys.stderr.write(
                step_prefix(step_name) + labelled("warning", f"warning: {warning}", colour=colour)
            )
        sys.stderr.flush()
    except (AttributeError, OSError, ValueError) as error:
        _silence_broken_stream("stderr")
        raise PratError(
            f"cannot write step warnings: {plain_reason(error)}", code=OUTPUT_IO_ERROR
        ) from error


def _dry_run_block(line: str, preview: PreviewParts) -> str:
    stdin = [_indented("prompt:", 2), _indented(preview.stdin, 4)] if preview.stdin else []
    return "\n".join(
        [_escape_controls(line), *(_indented(text, 2) for text in preview.lines), *stdin]
    )


def _indented(text: str, width: int) -> str:
    return "\n".join(" " * width + line if line else "" for line in text.split("\n"))


def _dry_run_payload(
    prepared: PreparedWorkflow, previews: Mapping[str, PreviewParts]
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "workflow": prepared.name,
        "dry_run": True,
        "parameters": dict(prepared.values),
        "steps": [
            {
                "step": step.name,
                "profile": step.selector,
                "after": list(step.after),
                "input": step.input,
                "bind": dict(step.bind),
                "each": step.each,
                "split": None if step.each is None else step.split,
                "as": step.as_parameter,
                "max_parallel": None if step.each is None else step.max_parallel,
                "max_items": None if step.each is None else step.max_items,
                "overflow": None if step.each is None else step.overflow,
                "parameters": _step_parameters(prepared, step),
                "invocation": previews[step.name].payload,
            }
            for step in prepared.workflow.steps
        ],
    }


def _dry_run_line(prepared: PreparedWorkflow, step: WorkflowStep) -> str:
    line = (
        f"{step.name}: profile={step.selector} after={','.join(step.after) or 'none'} "
        f"input={step.input}"
    )
    if step.bind:
        line += " bind=" + ",".join(f"{key}:{source}" for key, source in step.bind.items())
    line += "".join(f" {option}" for option in each_options(step))
    parameters = _step_parameters(prepared, step)
    if parameters:
        line += " parameters=" + ",".join(
            f"{key}={json.dumps(value, ensure_ascii=False)}" for key, value in parameters.items()
        )
    return line


def _emit_workflow(
    name: str, result: WorkflowResult, latch: _StdoutLatch, *, json_mode: bool
) -> None:
    _emit_result(result.payload, latch, json_mode=json_mode)
    if json_mode or result.status == "success":
        return
    _print_diagnostic(_failure_line(name, result))


def _failure_line(name: str, result: WorkflowResult) -> str:
    message = result.summary or ""
    if result.status == "interrupted":
        return f"workflow '{name}': {message}"
    return f"workflow '{name}' failed at {message}"


def _notify(config: Config, parsed: RunArguments, result: WorkflowResult) -> None:
    options = merge_options(config.defaults, parsed.options)
    if not should_notify(
        options, result.status, result.duration_ms, stderr_is_tty=_stderr_is_tty()
    ):
        return
    notification = notification_for(
        f"workflow '{parsed.selector}'", result.status, result.duration_ms
    )
    send(encode(notification, options.notify_method or "auto", os.environ))
