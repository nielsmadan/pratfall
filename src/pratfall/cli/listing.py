import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import asdict
from pathlib import Path

from pratfall.adapters.registry import ADAPTERS
from pratfall.catalog import AGENTS, BY_SELECTOR
from pratfall.cli.doctor import Which, agent_executable
from pratfall.cli.parsing import (
    _HELP_WIDTH,
    LIST_SECTIONS,
    run_option_records,
    selector_help,
    selector_usage,
)
from pratfall.cli.presentation import _escape_controls, display_width, each_options, render_table
from pratfall.config import option_origins, reject_blocked, resolve_profile, supports_setting
from pratfall.models import (
    NO_TIMEOUT,
    AgentSpec,
    Config,
    OptionOrigin,
    Options,
    ProfileLayer,
    WorkflowStep,
)
from pratfall.prompt_input import argument_prompt_limit, size_text
from pratfall.prompt_templates import template_parameters
from pratfall.workflow_plan import consumes_input, workflow_parameter_names

View = tuple[dict[str, object], list[str]]
_Section = tuple[list[dict[str, object]], list[str]]

_JSON_RENDERED_OPTIONS = frozenset(
    {
        "env",
        "native_args",
        "command_prefix",
        "add_dirs",
        "attachments",
        "instructions",
        "schema",
        "instructions_file",
        "session_id",
    }
)
_TEXT_OPTIONS = frozenset({"instructions", "native_args"})
_BLOCK_SETTINGS = frozenset({"prompt", "instructions"})
_BELOW = "(below)"
_SUPPORTED_FIELDS = (
    "model",
    "provider",
    "effort",
    "fast",
    "add_dirs",
    "attachments",
    "instructions",
    "schema",
    "session_id",
)


def list_view(config: Config, section: str | None, *, width: int | None, which: Which) -> View:
    builders: dict[str, Callable[[], _Section]] = {
        "profiles": lambda: _profiles_section(config, width),
        "workflows": lambda: _workflows_section(config, width),
        "templates": lambda: _templates_section(config),
        "agents": lambda: _agents_section(config, which),
    }
    chosen = tuple(LIST_SECTIONS) if section is None else (section,)
    built = {name: builders[name]() for name in chosen}
    payload: dict[str, object] = {name: records for name, (records, _) in built.items()}
    if section is not None:
        return payload, built[section][1] or [f"No {section} configured."]
    lines: list[str] = []
    for name, (_, table) in built.items():
        if table:
            lines.extend([*([""] if lines else []), name.capitalize(), *table])
    return payload, lines


def _table(
    header: Sequence[str],
    rows: Sequence[Sequence[str]],
    *,
    cut: int | None = None,
    width: int | None = None,
) -> list[str]:
    return render_table([header, *rows], cut=cut, width=width) if rows else []


def _profiles_section(config: Config, width: int | None) -> _Section:
    records: list[dict[str, object]] = []
    rows: list[tuple[str, str, str, str, str]] = []
    for name in sorted(config.profile_layers):
        layer = config.profile_layers[name]
        valid = name in config.profiles
        record = _profile_record(config, name) if valid else _broken_profile_record(config, name)
        records.append(record)
        suffix = "" if valid else " (broken; prat config validate)"
        rows.append(
            (
                name,
                str(record["agent"] or ""),
                str(record["extends"] or ""),
                _sets_text(layer),
                _from_text(config, f"profiles.{name}", layer.source) + suffix,
            )
        )
    return records, _table(("NAME", "AGENT", "EXTENDS", "SETS", "FROM"), rows, cut=3, width=width)


def _profile_record(config: Config, name: str) -> dict[str, object]:
    resolved = resolve_profile(config, name, check=False)
    layer = config.profile_layers[name]
    template = config.profiles[name].prompt
    return {
        "name": name,
        "agent": resolved.agent.name,
        "extends": layer.extends,
        "source": str(layer.source),
        "options": _public_options(resolved.options),
        "prompt": None if template is None else template.prompt,
        "prompt_source": None if template is None else str(template.source),
        "parameters": [] if template is None else list(template_parameters(template.prompt)),
        "error": None,
    }


def _broken_profile_record(config: Config, name: str) -> dict[str, object]:
    layer = config.profile_layers[name]
    return {
        "name": name,
        "agent": None,
        "extends": layer.extends,
        "source": str(layer.source),
        "options": None,
        "prompt": None,
        "prompt_source": None,
        "parameters": [],
        "error": config.blocked.get(name),
    }


def _public_options(options: Options) -> dict[str, object]:
    return asdict(options) | {
        "env": None if options.env is None else [name for name, _ in options.env]
    }


def _sets_text(layer: ProfileLayer) -> str:
    items = [
        key
        if key in _TEXT_OPTIONS or isinstance(value, tuple)
        else f"{key}={_setting_text(key, value)}"
        for key, value in asdict(layer.options).items()
        if value is not None
    ]
    if layer.prompt is not None:
        parameters = template_parameters(layer.prompt)
        items.append(f"prompt ({', '.join(parameters)})" if parameters else "prompt")
    return " ".join(items)


def _setting_text(key: str, value: object) -> str:
    if key == "timeout" and value == NO_TIMEOUT:
        return "none"
    if key == "max_prompt" and isinstance(value, int):
        return size_text(value)
    if key in _JSON_RENDERED_OPTIONS:
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _is_local(config: Config, source: Path | None) -> bool:
    return config.local_source is not None and source == config.local_source


def _from_text(config: Config, key: str, source: Path) -> str:
    if not _is_local(config, source):
        return "global"
    return "local, replaces global" if key in config.replaced else "local"


def _from_with_paths(config: Config, key: str, source: Path) -> str:
    replaced = config.replaced.get(key) if _is_local(config, source) else None
    paths = (source,) if replaced is None else (source, replaced)
    listed = ", ".join(_escape_controls(str(path)) for path in paths)
    return f"{_from_text(config, key, source)} ({listed})"


def _workflows_section(config: Config, width: int | None) -> _Section:
    records: list[dict[str, object]] = []
    rows: list[tuple[str, str, str, str]] = []
    for name in sorted(config.workflows):
        workflow = config.workflows[name]
        parameters = workflow_parameter_names(config, workflow)
        records.append(_workflow_record(config, name, parameters))
        rows.append(
            (
                name,
                ", ".join(step.name for step in workflow.steps),
                ", ".join(parameters),
                _from_text(config, f"workflows.{name}", workflow.source),
            )
        )
    return records, _table(("NAME", "STEPS", "PARAMETERS", "FROM"), rows, cut=1, width=width)


def _workflow_record(
    config: Config, name: str, parameters: tuple[str, ...] | None = None
) -> dict[str, object]:
    workflow = config.workflows[name]
    names = workflow_parameter_names(config, workflow) if parameters is None else parameters
    return {
        "name": name,
        "parallel": workflow.parallel,
        "parameters": list(names),
        "source": str(workflow.source),
        "steps": [
            {
                "name": step.name,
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
            }
            for step in workflow.steps
        ],
    }


def _templates_section(config: Config) -> _Section:
    records: list[dict[str, object]] = []
    rows: list[tuple[str, str, str]] = []
    for name, template in sorted(config.templates.items()):
        parameters = template_parameters(template.prompt)
        records.append(
            {
                "name": name,
                "prompt": template.prompt,
                "source": str(template.source),
                "parameters": list(parameters),
            }
        )
        rows.append(
            (
                name,
                ", ".join(parameters),
                _from_text(config, f"templates.{name}", template.source),
            )
        )
    return records, _table(("NAME", "PARAMETERS", "FROM"), rows)


def _agents_section(config: Config, which: Which) -> _Section:
    records = [_agent_entry(config, agent, which) for agent in AGENTS]
    rows = [
        (agent.name, ", ".join(agent.aliases))
        for agent, record in zip(AGENTS, records, strict=True)
        if record["installed"]
    ]
    missing = [
        agent.name for agent, record in zip(AGENTS, records, strict=True) if not record["installed"]
    ]
    lines = _table(("NAME", "ALIASES"), rows)
    return records, lines + ([f"not installed: {', '.join(missing)}"] if missing else [])


def _agent_entry(config: Config, agent: AgentSpec, which: Which) -> dict[str, object]:
    return {
        **_agent_record(config, agent),
        "installed": which(agent_executable(config, agent)) is not None,
    }


def _agent_record(config: Config, agent: AgentSpec) -> dict[str, object]:
    caps = agent.capabilities
    return {
        "name": agent.name,
        "label": agent.label,
        "aliases": list(agent.aliases),
        "command": list(config.commands.get(agent.name, agent.command)),
        "capabilities": {
            "model": caps.model,
            "effort": caps.effort,
            "effort_values": list(caps.effort_values) or None,
            "budgets": sorted(caps.budgets),
            "fast": caps.fast,
            "add_dirs": caps.add_dirs,
            "attachments": caps.attachments,
            "attachment_types": list(caps.attachment_types) or None,
            "attachment_max_count": caps.attachment_max_count,
            "instructions": caps.instructions,
            "schema": caps.schema,
            "session_id": caps.session_id,
            "reports_session_id": caps.reports_session_id,
            "provider": caps.provider,
            "argument_prompt_limit": _argument_prompt_limit(agent),
        },
    }


def _argument_prompt_limit(agent: AgentSpec) -> int | None:
    adapter = ADAPTERS[agent.name]
    if adapter.prompt_delivery != "argument":
        return None
    return argument_prompt_limit(sys.platform, adapter.prompt_prefix)


def agent_line(agent: AgentSpec) -> str:
    caps = agent.capabilities
    supported = [field for field in _SUPPORTED_FIELDS if getattr(caps, field)]
    supported.extend(sorted(caps.budgets))
    if caps.attachments:
        supported.append("attachment_types=" + "/".join(caps.attachment_types))
        if caps.attachment_max_count is not None:
            supported.append(f"attachment_max_count={caps.attachment_max_count}")
    limit = _argument_prompt_limit(agent)
    if limit is not None:
        supported.append(f"argument_prompt_limit={size_text(limit)}")
    selectors = f"{agent.name} ({', '.join(agent.aliases)})" if agent.aliases else agent.name
    return f"{selectors}: {', '.join(supported) or 'none'}"


def profile_page(config: Config, name: str) -> str:
    profile = config.profiles[name]
    layer = config.profile_layers[name]
    lines = [
        f"{name}: profile for {profile.agent}, "
        + _from_with_paths(config, f"profiles.{name}", layer.source)
    ]
    if layer.extends is not None:
        lines.append(f"extends: {layer.extends}")
    parameters = () if profile.prompt is None else template_parameters(profile.prompt.prompt)
    if parameters:
        lines.append(f"parameters: {', '.join(parameters)}")
    return "\n".join([*lines, "", *_settings_table(config, name)])


def agent_page(config: Config, selector: str) -> str:
    agent = agent_line(_selected_agent(config, selector))
    return "\n".join([agent, "", *_settings_table(config, selector)])


def _settings_table(config: Config, selector: str) -> list[str]:
    settings = [
        (key, _value_text(key, value), origin) for key, value, origin in _settings(config, selector)
    ]
    room = (
        _HELP_WIDTH
        - max(len("SETTING"), *(len(key) for key, _, _ in settings))
        - max(len("ORIGIN"), *(display_width(origin) for _, _, origin in settings))
        - 4
    )
    below = {
        key: text
        for key, text, _ in settings
        if key in _BLOCK_SETTINGS or display_width(text) > room
    }
    rows = [(key, _BELOW if key in below else text, origin) for key, text, origin in settings]
    blocks = [
        line for key, text in below.items() for line in ("", f"{key}:", *_indented_block(text))
    ]
    return [*render_table([("SETTING", "VALUE", "ORIGIN"), *rows]), *blocks]


def _value_text(key: str, value: object) -> str:
    if key in _BLOCK_SETTINGS and isinstance(value, str):
        return value
    return _setting_text(key, value)


def _indented_block(text: str) -> list[str]:
    return [
        f"  {_escape_controls(line)}" if line else ""
        for line in text.removesuffix("\n").split("\n")
    ]


def _settings(config: Config, selector: str) -> list[tuple[str, object, str]]:
    resolved = resolve_profile(config, selector)
    origins = option_origins(config, selector)
    rows: list[tuple[str, object, str]] = [
        (key, value, _origin_text(config, resolved.agent.name, key, origins.get(key)))
        for key, value in _public_options(resolved.options).items()
        if value is not None and value != ()
    ]
    profile = config.profiles.get(selector)
    if profile is not None and profile.prompt is not None:
        declaring = next(layer for layer in reversed(profile.layers) if layer.prompt is not None)
        rows.append(
            (
                "prompt",
                profile.prompt.prompt,
                _located(config, f"profiles.{declaring.name}", declaring.source),
            )
        )
    return rows


def _origin_text(config: Config, agent: str, key: str, origin: OptionOrigin | None) -> str:
    agent_prefix = key == "command_prefix" and agent in config.command_prefixes
    if (
        origin is not None
        and origin.table is not None
        and (origin.table.startswith("profiles.") or not agent_prefix)
    ):
        return _located(config, origin.table, origin.source)
    return f"agents.{agent}" if agent_prefix else "built-in default"


def _located(config: Config, table: str, source: Path | None) -> str:
    return f"{table} (local)" if _is_local(config, source) else table


def workflow_page(config: Config, name: str) -> str:
    workflow = config.workflows[name]
    parameters = workflow_parameter_names(config, workflow)
    lines = [f"{name}: workflow, " + _from_with_paths(config, f"workflows.{name}", workflow.source)]
    if parameters:
        lines.append(f"parameters: {', '.join(parameters)}")
    if not workflow.parallel:
        lines.append("parallel: false")
    rows = [
        (step.name, step.selector, ", ".join(step.after), " ".join(_step_options(step)))
        for step in workflow.steps
    ]
    return "\n".join([*lines, "", *render_table([("STEP", "PROFILE", "AFTER", "OPTIONS"), *rows])])


def _step_options(step: WorkflowStep) -> list[str]:
    options = ["input=none"] if step.input == "none" else []
    if step.bind:
        options.append("bind=" + ",".join(f"{key}:{source}" for key, source in step.bind.items()))
    return options + each_options(step)


def _selected_agent(config: Config, selector: str) -> AgentSpec:
    reject_blocked(config, selector)
    return BY_SELECTOR.get(selector) or resolve_profile(config, selector).agent


def _help_target(config: Config, selector: str) -> tuple[str, AgentSpec | None]:
    if selector in config.workflows:
        reject_blocked(config, selector)
        return "workflow", None
    agent = _selected_agent(config, selector)
    return ("profile" if selector in config.profiles else "agent"), agent


def help_text(config: Config, selector: str) -> str:
    kind, agent = _help_target(config, selector)
    if agent is None:
        return selector_help(
            workflow_page(config, selector),
            selector,
            workflow=True,
            takes_input=_workflow_takes_input(config, selector),
        )
    page = profile_page(config, selector) if kind == "profile" else agent_page(config, selector)
    return selector_help(
        page,
        selector,
        workflow=False,
        supports=lambda setting: supports_setting(agent, setting),
    )


def _workflow_takes_input(config: Config, name: str) -> bool:
    workflow = config.workflows[name]
    return consumes_input(workflow) or bool(workflow_parameter_names(config, workflow))


def help_page(config: Config, selector: str, which: Which) -> dict[str, object]:
    kind, agent = _help_target(config, selector)
    if agent is None:
        return {
            "kind": "workflow",
            "name": selector,
            "entry": _workflow_record(config, selector),
            "settings": None,
            "run_options": run_option_records(workflow=True),
            "usage": selector_usage(
                selector, workflow=True, takes_input=_workflow_takes_input(config, selector)
            ),
        }
    return {
        "kind": kind,
        "name": selector,
        "entry": _profile_record(config, selector)
        if kind == "profile"
        else _agent_entry(config, agent, which),
        "settings": [
            {
                "name": key,
                "value": list(value) if isinstance(value, tuple) else value,
                "origin": origin,
            }
            for key, value, origin in _settings(config, selector)
        ],
        "run_options": run_option_records(
            supports=lambda setting: supports_setting(agent, setting)
        ),
        "usage": selector_usage(selector, workflow=False),
    }
