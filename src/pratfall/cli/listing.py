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
    header: Sequence[str], rows: Sequence[Sequence[str]], *, cut: int, width: int | None
) -> list[str]:
    return render_table([header, *rows], cut=cut, width=width) if rows else []


def _profiles_section(config: Config, width: int | None) -> _Section:
    names = sorted(config.profile_layers)
    rows = [
        (
            name,
            config.profiles[name].agent if name in config.profiles else "",
            config.profile_layers[name].extends or "",
            _sets_text(config.profile_layers[name]),
            _from_text(config, f"profiles.{name}", config.profile_layers[name].source)
            + ("" if name in config.profiles else " (broken; prat config validate)"),
        )
        for name in names
    ]
    records = [
        _profile_record(config, name)
        if name in config.profiles
        else _broken_profile_record(config, name)
        for name in names
    ]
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
    names = sorted(config.workflows)
    rows = [
        (
            name,
            ", ".join(step.name for step in config.workflows[name].steps),
            ", ".join(workflow_parameter_names(config, config.workflows[name])),
            _from_text(config, f"workflows.{name}", config.workflows[name].source),
        )
        for name in names
    ]
    records = [_workflow_record(config, name) for name in names]
    return records, _table(("NAME", "STEPS", "PARAMETERS", "FROM"), rows, cut=1, width=width)


def _workflow_record(config: Config, name: str) -> dict[str, object]:
    workflow = config.workflows[name]
    return {
        "name": name,
        "parallel": workflow.parallel,
        "parameters": list(workflow_parameter_names(config, workflow)),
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
    templates = sorted(config.templates.items())
    records: list[dict[str, object]] = [
        {
            "name": name,
            "prompt": template.prompt,
            "source": str(template.source),
            "parameters": list(template_parameters(template.prompt)),
        }
        for name, template in templates
    ]
    rows = [
        (
            name,
            ", ".join(template_parameters(template.prompt)),
            _from_text(config, f"templates.{name}", template.source),
        )
        for name, template in templates
    ]
    return records, _table(("NAME", "PARAMETERS", "FROM"), rows, cut=1, width=None)


def _agents_section(config: Config, which: Which) -> _Section:
    records = [_agent_entry(config, agent, which) for agent in AGENTS]
    installed = {record["name"]: record["installed"] for record in records}
    rows = [(agent.name, ", ".join(agent.aliases)) for agent in AGENTS if installed[agent.name]]
    missing = [agent.name for agent in AGENTS if not installed[agent.name]]
    lines = _table(("NAME", "ALIASES"), rows, cut=1, width=None)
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
    table = None if origin is None else origin.table
    if table is not None and origin is not None and table.startswith("profiles."):
        return _located(config, table, origin.source)
    if key == "command_prefix" and agent in config.command_prefixes:
        return f"agents.{agent}"
    if table is not None and origin is not None:
        return _located(config, table, origin.source)
    return "built-in default"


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


def help_text(config: Config, selector: str) -> str:
    if selector in config.workflows:
        reject_blocked(config, selector)
        return selector_help(
            workflow_page(config, selector),
            selector,
            workflow=True,
            takes_input=_workflow_takes_input(config, selector),
        )
    page = (
        profile_page(config, selector)
        if selector in config.profiles
        else agent_page(config, selector)
    )
    agent = _selected_agent(config, selector)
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
    if selector in config.workflows:
        reject_blocked(config, selector)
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
    agent = _selected_agent(config, selector)
    profile = selector in config.profiles
    return {
        "kind": "profile" if profile else "agent",
        "name": selector,
        "entry": _profile_record(config, selector)
        if profile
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
