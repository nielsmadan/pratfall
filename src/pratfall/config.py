import hashlib
import math
import os
import pwd
import re
import shlex
import stat
import tomllib
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, NamedTuple

from pratfall.catalog import (
    BY_NAME,
    BY_SELECTOR,
    MANAGEMENT_COMMANDS,
    get_agent,
    init_hint,
    removed_agent,
    removed_command,
    shadowed_by,
)
from pratfall.errors import PratError, did_you_mean, plain_reason
from pratfall.instructions import validate_instructions
from pratfall.limits import (
    CONFIG_BYTES,
    DEFAULT_MAX_PARALLEL,
    DEFAULT_MAX_PROMPT,
    MAX_PARALLEL_LIMIT,
    WORKFLOW_EACH_ITEMS,
)
from pratfall.local_trust import (
    is_trusted,
    revoke,
    trust,
    trusted_directories,
    trusted_through,
)
from pratfall.models import (
    MAX_TURNS,
    NO_TIMEOUT,
    NOTIFY_METHODS,
    PROVIDERS,
    AgentSpec,
    Config,
    NotifyMethod,
    OptionOrigin,
    Options,
    Profile,
    ProfileLayer,
    PromptTemplate,
    ResolvedProfile,
    Workflow,
    WorkflowStep,
)
from pratfall.option_paths import expand_home, home_directory, resolve_path
from pratfall.prompt_templates import template_parameters, validate_template

DEFAULT_TIMEOUT = 3600.0
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]*")
_STEP_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")
_SIZE = re.compile(r"([0-9]+)([kKmMgG])")
_SIZE_SCALES: Mapping[str, int] = MappingProxyType({"k": 1024, "m": 1024**2, "g": 1024**3})
_ENV_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_EACH_KEYS = ("split", "as", "max_parallel", "max_items", "overflow")
LOCAL_CONFIG_NAME = ".pratfile"
OPTION_FIELDS = frozenset(Options.__dataclass_fields__)


def digest(contents: bytes) -> str:
    return hashlib.sha256(contents).hexdigest()


SAMPLE_CONFIG = """# Pratfall configuration. Every setting below is commented out: uncomment what you need.
# Reference: https://github.com/nielsmadan/pratfall/blob/main/docs/user/profiles.md
version = 1

# Settings that reach every profile and agent.
# [defaults]
# timeout = 3600  # seconds; "none" or 0 = no limit
# max_prompt = "4m"  # largest prompt prat sends; a byte count or k, m, g suffix

# A profile runs one agent with its own settings: prat review "check this change".
# [profiles.review]
# agent = "claude"
# model = "MODEL-ID"
# effort = "high"
# Route the run through OpenRouter; model is then an OpenRouter id.
# provider = "openrouter"
# Environment variables for the agent; ${NAME} expands from prat's environment.
# env = { REVIEW_TOKEN = "${MY_TOKEN}" }

# A profile can extend another and override some of its settings.
# [profiles.quick-review]
# extends = "review"
# effort = "low"

# A reusable prompt: prat review -t summarize < notes.md
# [templates.summarize]
# prompt = "Summarize this in three bullet points:\\n\\n$input"

# Run an agent's command through a wrapper.
# [agents.claude]
# command_prefix = ["nice", "-n", "10"]
"""


def config_path(explicit: str | Path | None = None, *, cwd: Path, env: Mapping[str, str]) -> Path:
    xdg = env.get("XDG_CONFIG_HOME")
    try:
        if explicit is not None:
            path = expand_home(explicit, env)
        else:
            xdg_root = expand_home(xdg or "", env)
            root = xdg_root if xdg_root.is_absolute() else home_directory(env) / ".config"
            path = root / "pratfall" / "config.toml"
    except RuntimeError as error:
        requested = explicit if explicit is not None else xdg
        raise PratError(
            f"{requested or 'config path'}: cannot expand user path ({error}); "
            "use an absolute path or a valid ~user path"
        ) from error
    return Path(os.path.abspath(cwd / path))


def _table(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise PratError(f"{label}: expected a TOML table")
    return value


def _known_keys(table: dict[str, object], allowed: frozenset[str], label: str) -> None:
    unknown = sorted(table.keys() - allowed)
    if unknown:
        raise PratError(f"{label}: unknown field {unknown[0]!r}{did_you_mean(unknown[0], allowed)}")


def _string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise PratError(f"{label}: expected a nonempty string without NUL bytes")
    return value


def _validated_text(value: object, origin: OptionOrigin, noun: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise _rejected(origin, f"expected a nonempty {noun} without NUL bytes")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise _rejected(origin, f"{noun} must be valid UTF-8") from error
    return value


def validate_session_id(value: object, origin: OptionOrigin) -> str:
    return _validated_text(value, origin, "session id")


def validate_provider(value: object, origin: OptionOrigin) -> str:
    if not isinstance(value, str) or value not in PROVIDERS:
        rejected = f"{origin.label} {value!r}" if isinstance(value, str) else origin.label
        suggestion = did_you_mean(value, PROVIDERS) if isinstance(value, str) else ""
        raise PratError(
            f"{rejected}: expected one of {', '.join(PROVIDERS)}{suggestion}", code=origin.code
        )
    return value


def _naming(label: str, value: object) -> str:
    if isinstance(value, bool):
        return f"{label} {'true' if value else 'false'}"
    return f"{label} {value!r}" if isinstance(value, str | int | float) else label


def _near(value: object, choices: tuple[str, ...]) -> str:
    return did_you_mean(value, choices) if isinstance(value, str) else ""


def _number(value: object, label: str) -> float:
    expected = f"{_naming(label, value)}: expected a finite positive number"
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise PratError(expected)
    try:
        number = float(value)
    except OverflowError:
        raise PratError(expected) from None
    if not math.isfinite(number) or number <= 0:
        raise PratError(expected)
    return number


def _timeout(value: object, label: str) -> float:
    if value == "none":
        return NO_TIMEOUT
    expected = f'{_naming(label, value)}: expected a positive number, 0 or "none"'
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise PratError(expected)
    try:
        number = float(value)
    except OverflowError:
        raise PratError(expected) from None
    if not math.isfinite(number) or number < 0:
        raise PratError(expected)
    return number


def _size(value: object, label: str) -> int:
    size = _size_value(value)
    if size is None:
        raise PratError(f'{label}: expected a positive size like 4194304 or "4m"; got {value!r}')
    return size


def _size_value(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value if value > 0 else None
    match = _SIZE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    try:
        number = int(match.group(1))
    except ValueError:
        return None
    return number * _SIZE_SCALES[match.group(2).lower()] if number > 0 else None


def _integer(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= MAX_TURNS:
        raise PratError(
            f"{_naming(label, value)}: expected a positive integer within the native u32 range"
        )
    return value


def _boolean(value: object, label: str) -> bool:
    if not isinstance(value, bool):
        raise PratError(f"{_naming(label, value)}: expected a boolean")
    return value


def _nonnegative_number(value: object, label: str) -> float:
    expected = f"{_naming(label, value)}: expected a finite non-negative number"
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise PratError(expected)
    try:
        number = float(value)
    except OverflowError:
        raise PratError(expected) from None
    if not math.isfinite(number) or number < 0:
        raise PratError(expected)
    return number


def _notify_method(value: object, label: str) -> NotifyMethod:
    if not isinstance(value, str) or value not in NOTIFY_METHODS:
        allowed = ", ".join(NOTIFY_METHODS)
        suggestion = did_you_mean(value, NOTIFY_METHODS) if isinstance(value, str) else ""
        raise PratError(f"{_naming(label, value)}: expected one of {allowed}{suggestion}")
    return value


def _arguments(value: object, label: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise PratError(f"{label}: expected an array of strings")
    if any(not isinstance(item, str) or "\0" in item for item in value):
        raise PratError(f"{label}: expected an array of strings without NUL bytes")
    return tuple(value)


def _resolved_path(value: object, label: str, base: Path | None, env: Mapping[str, str]) -> str:
    path = _string(value, label)
    return path if base is None else resolve_path(path, base, OptionOrigin(label), env)


def _paths(value: object, label: str, base: Path | None, env: Mapping[str, str]) -> tuple[str, ...]:
    paths = tuple(_string(item, label) for item in _arguments(value, label))
    if base is None:
        return paths
    return tuple(resolve_path(item, base, OptionOrigin(label), env) for item in paths)


def _env(value: object, label: str) -> tuple[tuple[str, str], ...]:
    table = _table(value, label)
    for name, text in table.items():
        if ENV_NAME.fullmatch(name) is None:
            raise PratError(
                f"{label}: name {name!r}: use letters, digits or underscores, "
                "not starting with a digit"
            )
        if not isinstance(text, str) or "\0" in text:
            raise PratError(f"{label}.{name}: expected a string without NUL bytes")
    return tuple((name, str(text)) for name, text in table.items())


def expand_env(
    env: tuple[tuple[str, str], ...],
    origins: Mapping[str, OptionOrigin],
    environ: Mapping[str, str],
) -> tuple[tuple[str, str], ...]:
    return tuple(
        (name, _expanded(value, origins.get(f"env.{name}", OptionOrigin(f"env.{name}")), environ))
        for name, value in env
    )


def _expanded(value: str, origin: OptionOrigin, environ: Mapping[str, str]) -> str:
    def lookup(match: re.Match[str]) -> str:
        variable = match.group(1)
        if variable not in environ:
            raise _rejected(origin, f"${{{variable}}} is not set in prat's environment")
        return environ[variable]

    return _ENV_REFERENCE.sub(lookup, value)


type _OptionParser = Callable[[object, str, Path | None, Mapping[str, str]], object]


def _plain_option(parser: Callable[[object, str], object]) -> _OptionParser:
    return lambda value, label, _base, _env: parser(value, label)


def _origin_option(parser: Callable[[object, OptionOrigin], object]) -> _OptionParser:
    return lambda value, label, _base, _env: parser(value, OptionOrigin(label))


_OPTION_PARSERS: Mapping[str, _OptionParser] = MappingProxyType(
    {
        "schema": _resolved_path,
        "instructions": _origin_option(validate_instructions),
        "instructions_file": _resolved_path,
        "model": _plain_option(_string),
        "provider": _origin_option(validate_provider),
        "effort": _plain_option(_string),
        "timeout": _plain_option(_timeout),
        "max_prompt": _plain_option(_size),
        "max_budget_usd": _plain_option(_number),
        "max_turns": _plain_option(_integer),
        "fast": _plain_option(_boolean),
        "add_dirs": _paths,
        "attachments": _paths,
        "session_id": _origin_option(validate_session_id),
        "native_args": _plain_option(_arguments),
        "notify": _plain_option(_boolean),
        "notify_method": _plain_option(_notify_method),
        "notify_after": _plain_option(_nonnegative_number),
        "command_prefix": lambda value, label, base, _env: _command_prefix(value, label, base),
        "env": _plain_option(_env),
    }
)


def parse_options(
    table: dict[str, object],
    label: str,
    *,
    base: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Options:
    home_env = env or {}
    _known_keys(table, OPTION_FIELDS, label)
    if "instructions" in table and "instructions_file" in table:
        raise PratError(f"{label}: instructions cannot be combined with instructions_file")
    parsed: dict[str, Any] = {
        field: _OPTION_PARSERS[field](value, f"{label}.{field}", base, home_env)
        for field, value in table.items()
    }
    return Options(**parsed)


def merge_options(*layers: Options) -> Options:
    values: dict[str, Any] = {}
    env: dict[str, str] | None = None
    for layer in layers:
        values = _without_instruction_peer(values, layer) | {
            key: value for key, value in asdict(layer).items() if value is not None
        }
        if layer.env is not None:
            env = (env or {}) | dict(layer.env)
    if env is not None:
        values["env"] = tuple(env.items())
    return Options(**values)


def _without_instruction_peer[T](values: Mapping[str, T], layer: Options) -> dict[str, T]:
    replaced = {
        peer
        for field, peer in (
            ("instructions", "instructions_file"),
            ("instructions_file", "instructions"),
        )
        if getattr(layer, field) is not None
    }
    return {key: value for key, value in values.items() if key not in replaced}


def _rejected(origin: OptionOrigin, message: str) -> PratError:
    return PratError(f"{origin.label}: {message}", code=origin.code)


_BUDGETS: Mapping[str, str] = MappingProxyType(
    {
        "max_budget_usd": "a USD budget",
        "max_turns": "a turn limit",
    }
)

_CAPABILITY_SETTINGS: Mapping[str, tuple[str, str]] = MappingProxyType(
    {
        "model": ("model", "a model override"),
        "provider": ("provider", "a provider"),
        "effort": ("effort", "an effort override"),
        "schema": ("schema", "schema output"),
        "session_id": ("session_id", "a session id"),
        "fast": ("fast", "a fast-mode override"),
        "add_dirs": ("add_dirs", "extra directories"),
        "attachments": ("attachments", "attachments"),
        "instructions": ("instructions", "appended instructions"),
        "instructions_file": ("instructions", "appended instructions"),
    }
)


def validate_capabilities(
    agent: AgentSpec,
    options: Options,
    label: str,
    *,
    origins: Mapping[str, OptionOrigin] | None = None,
) -> None:
    fields = {name: OptionOrigin(f"{label}.{name}") for name in OPTION_FIELDS}
    if origins is not None:
        fields.update(origins)
    caps = agent.capabilities
    for name, (capability, phrase) in _CAPABILITY_SETTINGS.items():
        value = getattr(options, name)
        active = bool(value) if isinstance(value, tuple) else value is not None
        if active and not getattr(caps, capability):
            raise _rejected(fields[name], f"{agent.label} does not support {phrase}")
    if (
        options.effort is not None
        and caps.effort_values
        and options.effort not in caps.effort_values
    ):
        allowed = ", ".join(caps.effort_values)
        origin = fields["effort"]
        raise PratError(
            f"{origin.label} {options.effort!r}: {agent.label} accepts {allowed}",
            code=origin.code,
        )
    for field, budget in _BUDGETS.items():
        if getattr(options, field) is not None and field not in caps.budgets:
            raise _rejected(fields[field], f"{agent.label} does not support {budget}")
    if (
        options.attachments
        and caps.attachment_max_count is not None
        and len(options.attachments) > caps.attachment_max_count
    ):
        raise _rejected(
            fields["attachments"],
            f"{agent.label} accepts at most {caps.attachment_max_count} attachment(s)",
        )


def supports_setting(agent: AgentSpec, setting: str) -> bool:
    caps = agent.capabilities
    if setting in _BUDGETS:
        return setting in caps.budgets
    entry = _CAPABILITY_SETTINGS.get(setting)
    return True if entry is None else bool(getattr(caps, entry[0]))


def option_origins(
    config: Config,
    selector: str,
    overrides: Options | None = None,
    flags: Mapping[str, str] = MappingProxyType({}),
) -> dict[str, OptionOrigin]:
    origins = {
        name: OptionOrigin(
            f"{source}: defaults.{name} (selector {selector!r})", table="defaults", source=source
        )
        for name, source in config.default_sources.items()
    }
    profile = config.profiles.get(selector)
    if profile is not None:
        for layer in profile.layers:
            origins = (
                _without_instruction_peer(origins, layer.options)
                | {
                    name: _layer_origin(layer, selector, name)
                    for name, value in asdict(layer.options).items()
                    if value is not None
                }
                | {
                    f"env.{name}": _layer_origin(layer, selector, f"env.{name}")
                    for name, _ in layer.options.env or ()
                }
            )
    if overrides is not None:
        origins = _without_instruction_peer(origins, overrides) | {
            name: OptionOrigin(flags.get(name, name), "invalid_arguments")
            for name, value in asdict(overrides).items()
            if value is not None
        }
    return origins


def _with_executable(argv: tuple[str, ...], base: Path | None) -> tuple[str, ...]:
    executable = argv[0]
    if base is not None and "/" in executable and not Path(executable).is_absolute():
        executable = str(Path(os.path.abspath(base / executable)))
    return (executable, *argv[1:])


def _command_prefix(value: object, label: str, base: Path | None) -> tuple[str, ...]:
    prefix = _arguments(value, label)
    if not prefix:
        return prefix
    if not prefix[0].strip():
        raise PratError(f"{label}: expected an empty array or an executable argv prefix")
    return _with_executable(prefix, base)


def _agent_settings(
    table: dict[str, object], path: Path
) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    commands: dict[str, tuple[str, ...]] = {}
    prefixes: dict[str, tuple[str, ...]] = {}
    for name, value in table.items():
        label = f"{path}: agents.{name}"
        if name not in BY_NAME:
            unknown = removed_agent(name) or f"unknown agent {name!r}" + did_you_mean(
                name, BY_NAME, "use a canonical name from 'prat list agents'"
            )
            raise PratError(f"{label}: {unknown}")
        settings = _table(value, label)
        _known_keys(settings, frozenset({"command", "command_prefix"}), label)
        if "command_prefix" in settings:
            prefixes[name] = _command_prefix(
                settings["command_prefix"], f"{label}.command_prefix", path.parent
            )
        if "command" not in settings:
            continue
        command = _arguments(settings["command"], f"{label}.command")
        if not command or not command[0].strip():
            raise PratError(f"{label}.command: expected a nonempty executable argv prefix")
        commands[name] = _with_executable(command, path.parent)
    return commands, prefixes


def _declared_agent(value: object, label: str, *, required: bool) -> str | None:
    if value is None and not required:
        return None
    name = _string(value, f"{label}.agent")
    try:
        return get_agent(name).name
    except PratError as error:
        raise PratError(f"{label}.agent: {error}", code=error.code) from error


def _shadow_text(key: str) -> str | None:
    built_in = shadowed_by(key.partition(".")[2])
    return None if built_in is None else f"{key} is shadowed by {built_in}; rename it"


def _check_name(name: str, pattern: re.Pattern[str], label: str, kind: str) -> None:
    if pattern.fullmatch(name) is None:
        raise PratError(f"{label}: use letters, digits, underscores or hyphens in {kind} names")


def _profiles(
    table: dict[str, object], path: Path, env: Mapping[str, str]
) -> tuple[dict[str, ProfileLayer], list[tuple[str, str]]]:
    layers: dict[str, ProfileLayer] = {}
    shadowed: list[tuple[str, str]] = []
    for name, value in table.items():
        label = f"{path}: profiles.{name}"
        if (text := _shadow_text(f"profiles.{name}")) is not None:
            shadowed.append((f"profiles.{name}", f"{path}: {text}"))
            continue
        _check_name(name, _NAME, label, "profile")
        settings = _table(value, label)
        _known_keys(settings, OPTION_FIELDS | {"agent", "extends", "prompt"}, label)
        extends = (
            _string(settings["extends"], f"{label}.extends") if "extends" in settings else None
        )
        agent = _declared_agent(settings.get("agent"), label, required=extends is None)
        prompt = _profile_prompt(settings, label)
        options = parse_options(
            {
                key: val
                for key, val in settings.items()
                if key not in ("agent", "extends", "prompt")
            },
            label,
            base=path.parent,
            env=env,
        )
        layers[name] = ProfileLayer(
            name=name, agent=agent, options=options, source=path, extends=extends, prompt=prompt
        )
    return layers, shadowed


def _profile_prompt(settings: dict[str, object], label: str) -> str | None:
    if "prompt" not in settings:
        return None
    prompt = _string(settings["prompt"], f"{label}.prompt")
    validate_template(prompt, f"{label}.prompt")
    return prompt


def _chain(
    layers: Mapping[str, ProfileLayer], name: str, shadowed: Collection[str]
) -> tuple[ProfileLayer, ...]:
    chain: list[ProfileLayer] = []
    visited: list[str] = []
    seen: set[str] = set()
    current = name
    while True:
        layer = layers[current]
        chain.append(layer)
        visited.append(current)
        seen.add(current)
        if layer.extends is None:
            return tuple(reversed(chain))
        label = f"{layer.source}: profiles.{layer.name}.extends"
        shadow = _shadow_text(f"profiles.{layer.extends}")
        if shadow is not None and f"profiles.{layer.extends}" in shadowed:
            raise PratError(f"{label}: {shadow}")
        if layer.extends not in layers:
            raise PratError(
                f"{label}: unknown profile {layer.extends!r}" + did_you_mean(layer.extends, layers)
            )
        if layer.extends in seen:
            raise PratError(f"{label}: inheritance cycle: {' -> '.join((*visited, layer.extends))}")
        current = layer.extends


def _resolve_layer(
    layers: Mapping[str, ProfileLayer], name: str, shadowed: Collection[str]
) -> Profile:
    chain = _chain(layers, name, shadowed)
    agent = next(declared for layer in reversed(chain) if (declared := layer.agent) is not None)
    return Profile(
        agent=agent,
        options=merge_options(*(layer.options for layer in chain)),
        source=chain[-1].source,
        layers=chain,
        prompt=next(
            (
                PromptTemplate(prompt=declared_prompt, source=layer.source)
                for layer in reversed(chain)
                if (declared_prompt := layer.prompt) is not None
            ),
            None,
        ),
    )


def _resolve_layers(
    layers: Mapping[str, ProfileLayer], shadowed: Collection[str]
) -> tuple[dict[str, Profile], dict[str, str]]:
    profiles: dict[str, Profile] = {}
    blocked: dict[str, str] = {}
    for name in layers:
        try:
            profiles[name] = _resolve_layer(layers, name, shadowed)
        except PratError as error:
            blocked[name] = str(error)
    return profiles, blocked


def _blocked(shadowed: Sequence[tuple[str, str]]) -> dict[str, str]:
    ordered = sorted(shadowed, key=lambda item: item[0].startswith("profiles."))
    return {key.partition(".")[2]: text for key, text in ordered}


def reject_blocked(config: Config, selector: str) -> None:
    message = config.blocked.get(selector)
    if message is not None:
        raise PratError(message)


def _layer_origin(layer: ProfileLayer, selector: str, field: str) -> OptionOrigin:
    label = f"{layer.source}: profiles.{layer.name}.{field}"
    return OptionOrigin(
        label if layer.name == selector else f"{label} (selector {selector!r})",
        table=f"profiles.{layer.name}",
        source=layer.source,
    )


def _templates(table: dict[str, object], path: Path) -> dict[str, PromptTemplate]:
    templates: dict[str, PromptTemplate] = {}
    for name, value in table.items():
        label = f"{path}: templates.{name}"
        _check_name(name, _NAME, label, "template")
        settings = _table(value, label)
        _known_keys(settings, frozenset({"prompt"}), label)
        prompt = _string(settings.get("prompt"), f"{label}.prompt")
        validate_template(prompt, f"{label}.prompt")
        templates[name] = PromptTemplate(prompt=prompt, source=path)
    return templates


class _EachSettings(NamedTuple):
    each: str | None = None
    split: Literal["lines", "json"] = "lines"
    as_parameter: str | None = None
    max_parallel: int = DEFAULT_MAX_PARALLEL
    max_items: int = WORKFLOW_EACH_ITEMS
    overflow: Literal["error", "truncate"] = "error"


def _bounded_integer(value: object, ceiling: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= ceiling:
        return None
    return value


def _max_parallel(settings: dict[str, object], step_label: str) -> int:
    if "max_parallel" not in settings:
        return DEFAULT_MAX_PARALLEL
    value = settings["max_parallel"]
    if value == "all":
        return MAX_PARALLEL_LIMIT
    parallel = _bounded_integer(value, MAX_PARALLEL_LIMIT)
    if parallel is None:
        raise PratError(
            f"{_naming(f'{step_label}.max_parallel', value)}: expected an integer from 1 to "
            f'{MAX_PARALLEL_LIMIT} or "all"'
        )
    return parallel


def _max_items(settings: dict[str, object], step_label: str) -> int:
    if "max_items" not in settings:
        return WORKFLOW_EACH_ITEMS
    items = _bounded_integer(settings["max_items"], WORKFLOW_EACH_ITEMS)
    if items is None:
        rejected = _naming(f"{step_label}.max_items", settings["max_items"])
        raise PratError(f"{rejected}: expected an integer from 1 to {WORKFLOW_EACH_ITEMS}")
    return items


def _overflow(settings: dict[str, object], step_label: str) -> Literal["error", "truncate"]:
    match settings.get("overflow", "error"):
        case "error":
            return "error"
        case "truncate":
            return "truncate"
        case value:
            raise PratError(
                f'{_naming(f"{step_label}.overflow", value)}: expected "error" or "truncate"'
                + _near(value, ("error", "truncate"))
            )


def _split(settings: dict[str, object], step_label: str) -> Literal["lines", "json"]:
    match settings.get("split", "lines"):
        case "lines":
            return "lines"
        case "json":
            return "json"
        case value:
            raise PratError(
                f'{_naming(f"{step_label}.split", value)}: expected "lines" or "json"'
                + _near(value, ("lines", "json"))
            )


def _each_settings(settings: dict[str, object], step_label: str, no_input: bool) -> _EachSettings:
    if "each" not in settings:
        for key in _EACH_KEYS:
            if key in settings:
                raise PratError(f"{step_label}.{key}: only valid together with each")
        return _EachSettings()
    each = _string(settings["each"], f"{step_label}.each")
    split = _split(settings, step_label)
    as_parameter = _string(settings["as"], f"{step_label}.as") if "as" in settings else None
    max_parallel = _max_parallel(settings, step_label)
    max_items = _max_items(settings, step_label)
    overflow = _overflow(settings, step_label)
    if no_input and as_parameter is None:
        raise PratError(
            f'{step_label}.input: "none" needs as when each is set; the item is the input'
        )
    return _EachSettings(each, split, as_parameter, max_parallel, max_items, overflow)


def _workflow_step(
    value: object, label: str, index: int, previous: tuple[WorkflowStep, ...]
) -> WorkflowStep:
    settings = _table(value, f"{label}.steps[{index}]")
    name = _string(settings.get("name"), f"{label}.steps[{index}].name")
    step_label = f"{label}.steps[{index}]"
    _known_keys(
        settings,
        frozenset({"name", "profile", "after", "input", "bind", "each", *_EACH_KEYS}),
        step_label,
    )
    _check_name(name, _STEP_NAME, f"{step_label}.name {name!r}", "step")
    if any(step.name == name for step in previous):
        raise PratError(f"{step_label}.name {name!r}: duplicate step name")
    selector = _string(settings.get("profile"), f"{step_label}.profile")
    declared = {step.name for step in previous}
    if "after" in settings:
        after = tuple(
            _string(item, f"{step_label}.after")
            for item in _arguments(settings["after"], f"{step_label}.after")
        )
        if len(set(after)) != len(after):
            raise PratError(f"{step_label}.after: duplicate step names")
        for item in after:
            if item not in declared:
                raise PratError(
                    f"{step_label}.after: {item!r} is not a step declared earlier in this workflow"
                    + did_you_mean(item, declared)
                )
    else:
        after = (previous[-1].name,) if previous else ()
    no_input = settings.get("input") == "none"
    if "input" in settings and not no_input:
        raise PratError(
            f'{_naming(f"{step_label}.input", settings["input"])}: expected "none"'
            + _near(settings["input"], ("none",))
        )
    bind_table = _table(settings.get("bind", {}), f"{step_label}.bind")
    bind = {
        _string(key, f"{step_label}.bind"): _string(source, f"{step_label}.bind.{key}")
        for key, source in bind_table.items()
    }
    each = _each_settings(settings, step_label, no_input)
    return WorkflowStep(
        name=name,
        selector=selector,
        after=after,
        input="none" if no_input else "upstream",
        bind=MappingProxyType(bind),
        **each._asdict(),
    )


def _workflows(
    table: dict[str, object], path: Path
) -> tuple[dict[str, Workflow], list[tuple[str, str]]]:
    workflows: dict[str, Workflow] = {}
    shadowed: list[tuple[str, str]] = []
    for name, value in table.items():
        label = f"{path}: workflows.{name}"
        if (text := _shadow_text(f"workflows.{name}")) is not None:
            shadowed.append((f"workflows.{name}", f"{path}: {text}"))
            continue
        _check_name(name, _NAME, label, "workflow")
        settings = _table(value, label)
        _known_keys(settings, frozenset({"steps", "parallel"}), label)
        raw_steps = settings.get("steps")
        if not isinstance(raw_steps, list) or not raw_steps:
            raise PratError(f"{label}.steps: expected a nonempty array of step tables")
        steps: tuple[WorkflowStep, ...] = ()
        for index, raw in enumerate(raw_steps):
            steps = (*steps, _workflow_step(raw, label, index, steps))
        workflows[name] = Workflow(
            steps=steps,
            source=path,
            parallel=_boolean(settings["parallel"], f"{label}.parallel")
            if "parallel" in settings
            else True,
        )
    return workflows, shadowed


def _ancestors(workflow: Workflow, step: WorkflowStep) -> frozenset[str]:
    by_name = {item.name: item for item in workflow.steps}
    found: set[str] = set()
    pending = list(step.after)
    while pending:
        current = pending.pop()
        if current not in found:
            found.add(current)
            pending.extend(by_name[current].after)
    return frozenset(found)


def _step_prompt(config: Config, step: WorkflowStep) -> str | None:
    profile = config.profiles.get(step.selector)
    template = None if profile is None else profile.prompt
    return None if template is None else template.prompt


def _validate_each(
    workflow: Workflow,
    step: WorkflowStep,
    label: str,
    ancestors: frozenset[str],
    parameters: tuple[str, ...],
) -> None:
    if step.each is not None:
        if step.each not in ancestors:
            raise PratError(
                f"{label}.each: {step.each!r} is not an ancestor of this step"
                + did_you_mean(step.each, sorted(ancestors))
            )
        source = next(item for item in workflow.steps if item.name == step.each)
        if source.each is not None:
            raise PratError(f"{label}.each: step {step.each!r} is itself an each step")
    if step.as_parameter is not None:
        if step.as_parameter not in parameters:
            raise PratError(
                f"{label}.as: {step.selector!r} has no parameter {step.as_parameter!r}"
                + did_you_mean(step.as_parameter, parameters)
            )
        if step.as_parameter in step.bind:
            raise PratError(f"{label}.as: {step.as_parameter!r} is also bound in bind")


def _validate_workflow_step(
    config: Config, workflow: Workflow, step: WorkflowStep, label: str
) -> None:
    if step.selector in config.blocked:
        return
    if step.selector in config.workflows:
        raise PratError(f"{label}.profile: {step.selector!r} is a workflow, not a profile or agent")
    if step.selector not in config.profiles and step.selector not in BY_SELECTOR:
        unknown = removed_agent(
            step.selector
        ) or f"unknown selector {step.selector!r}" + did_you_mean(
            step.selector,
            [*BY_SELECTOR, *config.profiles],
            "run 'prat list' to list choices",
        )
        raise PratError(f"{label}.profile: {unknown}")
    prompt = _step_prompt(config, step)
    parameters = () if prompt is None else template_parameters(prompt)
    ancestors = _ancestors(workflow, step)
    for parameter, source in step.bind.items():
        if source not in ancestors:
            raise PratError(
                f"{label}.bind.{parameter}: {source!r} is not an ancestor of this step"
                + did_you_mean(source, sorted(ancestors))
            )
        if parameter not in parameters:
            raise PratError(
                f"{label}.bind.{parameter}: {step.selector!r} has no parameter {parameter!r}"
                + did_you_mean(parameter, parameters)
            )
    _validate_each(workflow, step, label, ancestors, parameters)
    if prompt is None and step.input == "none" and not step.bind:
        raise PratError(
            f'{label}: {step.selector!r} has no prompt and input is "none", '
            "so the step can never receive input"
        )


def _workflow_problem(config: Config, name: str, workflow: Workflow) -> str | None:
    if name in config.profile_layers:
        return (
            f"{workflow.source}: workflows.{name}: name is also a profile; "
            "choose a different workflow name"
        )
    try:
        for index, step in enumerate(workflow.steps):
            label = f"{workflow.source}: workflows.{name}.steps[{index}]"
            _validate_workflow_step(config, workflow, step, label)
    except PratError as error:
        return str(error)
    return None


def _workflow_problems(config: Config) -> dict[str, str]:
    return {
        name: problem
        for name, workflow in config.workflows.items()
        if (problem := _workflow_problem(config, name, workflow)) is not None
    }


def capability_problem(config: Config, name: str) -> PratError | None:
    profile = config.profiles.get(name)
    if profile is None:
        return None
    try:
        validate_capabilities(
            BY_NAME[profile.agent],
            merge_options(config.defaults, profile.options),
            f"{profile.source}: profiles.{name}",
            origins=option_origins(config, name),
        )
    except PratError as error:
        return error
    return None


def _read_config(
    path: Path, *, required: bool, check_owner: bool = False, skip_untrusted: bool = False
) -> bytes | None:
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError as error:
        if not required:
            return None
        raise PratError(f"{path}: config file does not exist") from error
    except OSError as error:
        raise PratError(f"{path}: cannot read config: {plain_reason(error)}") from error
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise PratError(f"{path}: cannot read config: not a regular file")
        if check_owner and info.st_uid not in {0, os.getuid()}:
            if skip_untrusted:
                return None
            raise UntrustedConfigError(_foreign_owner_message(path, _user_name(info.st_uid)))
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            contents = stream.read(CONFIG_BYTES + 1)
    except OSError as error:
        raise PratError(f"{path}: cannot read config: {plain_reason(error)}") from error
    finally:
        os.close(descriptor)
    if len(contents) > CONFIG_BYTES:
        raise PratError(f"{path}: config exceeds the {CONFIG_BYTES} byte limit")
    return contents


def _load_file(path: Path, *, required: bool, env: Mapping[str, str]) -> Config:
    contents = _read_config(path, required=required)
    return Config(path=path) if contents is None else _parse_file(path, contents, env)


def _parse_file(path: Path, raw: bytes, env: Mapping[str, str]) -> Config:
    try:
        contents = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError as error:
        byte = error.object[error.start]
        raise PratError(
            f"{path}: config is not valid UTF-8 (byte 0x{byte:02x} at offset {error.start})"
        ) from error
    try:
        table = tomllib.loads(contents)
    except (tomllib.TOMLDecodeError, ValueError) as error:
        raise PratError(f"{path}: invalid TOML: {error}") from error
    except RecursionError as error:
        raise PratError(f"{path}: invalid TOML: nesting is too deep") from error
    _known_keys(
        table,
        frozenset({"version", "defaults", "agents", "profiles", "templates", "workflows"}),
        str(path),
    )
    if type(table.get("version")) is not int or table["version"] != 1:
        raise PratError(f"{_naming(f'{path}: version', table.get('version'))}: expected 1")
    defaults = parse_options(
        _table(table.get("defaults", {}), f"{path}: defaults"),
        f"{path}: defaults",
        base=path.parent,
        env=env,
    )
    commands, prefixes = _agent_settings(_table(table.get("agents", {}), f"{path}: agents"), path)
    layers, shadowed_profiles = _profiles(
        _table(table.get("profiles", {}), f"{path}: profiles"), path, env
    )
    templates = _templates(_table(table.get("templates", {}), f"{path}: templates"), path)
    workflows, shadowed_workflows = _workflows(
        _table(table.get("workflows", {}), f"{path}: workflows"), path
    )
    shadowed = (*shadowed_profiles, *shadowed_workflows)
    return Config(
        path=path,
        exists=True,
        defaults=defaults,
        commands=MappingProxyType(commands),
        command_prefixes=MappingProxyType(prefixes),
        profile_layers=MappingProxyType(layers),
        templates=MappingProxyType(templates),
        workflows=MappingProxyType(workflows),
        sources=(path,),
        warnings=tuple(text for _, text in shadowed),
        default_sources=MappingProxyType(
            {name: path for name, value in asdict(defaults).items() if value is not None}
            | {f"env.{name}": path for name, _ in defaults.env or ()}
        ),
        shadowed=shadowed,
    )


def _merge_configs(global_config: Config, local_config: Config) -> Config:
    if not local_config.exists:
        return global_config
    collisions = sorted(global_config.profile_layers.keys() & local_config.profile_layers.keys())
    template_collisions = sorted(global_config.templates.keys() & local_config.templates.keys())
    workflow_collisions = sorted(global_config.workflows.keys() & local_config.workflows.keys())
    default_sources = _without_instruction_peer(
        global_config.default_sources, local_config.defaults
    ) | dict(local_config.default_sources)
    replaced = {
        f"{kind}.{name}": global_config.path
        for kind, names in (
            ("profiles", collisions),
            ("templates", template_collisions),
            ("workflows", workflow_collisions),
        )
        for name in names
    }
    return Config(
        path=local_config.path,
        exists=True,
        defaults=merge_options(global_config.defaults, local_config.defaults),
        commands=MappingProxyType(dict(global_config.commands) | dict(local_config.commands)),
        command_prefixes=MappingProxyType(
            dict(global_config.command_prefixes) | dict(local_config.command_prefixes)
        ),
        profile_layers=MappingProxyType(
            dict(global_config.profile_layers) | dict(local_config.profile_layers)
        ),
        templates=MappingProxyType(dict(global_config.templates) | dict(local_config.templates)),
        workflows=MappingProxyType(dict(global_config.workflows) | dict(local_config.workflows)),
        sources=global_config.sources + local_config.sources,
        warnings=global_config.warnings + local_config.warnings,
        default_sources=MappingProxyType(default_sources),
        replaced=MappingProxyType(replaced),
        shadowed=global_config.shadowed + local_config.shadowed,
    )


def replacement_warnings(config: Config, keys: Iterable[str] | None = None) -> tuple[str, ...]:
    selected = set(config.replaced) if keys is None else set(keys)
    return tuple(
        f"{config.path}: {noun} {name!r} replaces the {noun} from {source}"
        for key, source in config.replaced.items()
        if key in selected
        for kind, _, name in (key.partition("."),)
        for noun in (kind.removesuffix("s"),)
    )


def _extends_names(config: Config, name: str) -> tuple[str, ...]:
    names: list[str] = []
    current: str | None = name
    while current is not None and current not in names:
        names.append(current)
        layer = config.profile_layers.get(current)
        current = None if layer is None else layer.extends
    return tuple(names)


def used_names(config: Config, selector: str, template: str | None = None) -> frozenset[str]:
    workflow = config.workflows.get(selector)
    selectors = (selector,) if workflow is None else tuple(step.selector for step in workflow.steps)
    layers = (layer for name in selectors for layer in _extends_names(config, name))
    return frozenset(
        {
            *(f"profiles.{name}" for name in (*selectors, *layers)),
            *(() if workflow is None else (f"workflows.{selector}",)),
            *(() if template is None else (f"templates.{template}",)),
        }
    )


def _same_file(first: Path, second: Path) -> bool:
    if first == second:
        return True
    try:
        return first.samefile(second)
    except OSError:
        return False


def discover_local_config(cwd: Path) -> Path | None:
    return next(
        (
            candidate
            for directory in (cwd, *cwd.parents)
            if (candidate := directory / LOCAL_CONFIG_NAME).exists()
        ),
        None,
    )


class UntrustedConfigError(PratError):
    pass


class ConfigFile(NamedTuple):
    scope: Literal["global", "local"]
    path: Path
    exists: bool
    loaded: bool
    trusted: bool | None
    explicit: bool = False


class _SelectedConfigs(NamedTuple):
    global_path: Path
    local_path: Path | None
    explicit_global: bool


def _selected_configs(
    explicit: str | Path | None, *, cwd: Path, env: Mapping[str, str]
) -> _SelectedConfigs:
    global_path = config_path(cwd=cwd, env=env)
    if explicit is not None:
        candidate = config_path(explicit, cwd=cwd, env=env)
        if _same_file(global_path, candidate):
            return _SelectedConfigs(candidate, None, explicit_global=True)
        return _SelectedConfigs(global_path, candidate, explicit_global=False)
    discovered = discover_local_config(cwd)
    if discovered is None:
        return _SelectedConfigs(global_path, None, explicit_global=False)
    candidate = config_path(discovered, cwd=cwd, env=env)
    if _same_file(global_path, candidate):
        return _SelectedConfigs(global_path, None, explicit_global=False)
    return _SelectedConfigs(global_path, candidate, explicit_global=False)


def config_files(
    explicit: str | Path | None = None, *, cwd: Path, env: Mapping[str, str]
) -> tuple[ConfigFile, ...]:
    selected = _selected_configs(explicit, cwd=cwd, env=env)
    global_exists = selected.global_path.exists()
    files = (ConfigFile("global", selected.global_path, global_exists, global_exists, None),)
    if selected.local_path is None:
        return files
    if explicit is not None:
        exists = selected.local_path.exists()
        return (
            *files,
            ConfigFile("local", selected.local_path, exists, exists, None, explicit=True),
        )
    trusted = _foreign_owner(selected.local_path) is None and is_trusted(
        selected.local_path.parent, env
    )
    return (*files, ConfigFile("local", selected.local_path, True, trusted, trusted))


def load_config(
    explicit: str | Path | None = None,
    *,
    cwd: Path,
    env: Mapping[str, str],
    skip_untrusted: bool = False,
) -> Config:
    selected = _selected_configs(explicit, cwd=cwd, env=env)
    if selected.local_path is None:
        config = _load_file(selected.global_path, required=selected.explicit_global, env=env)
    else:
        local_path = selected.local_path
        if explicit is None:
            refusal = _local_refusal(local_path, cwd=cwd, env=env)
            if refusal is not None:
                if not skip_untrusted:
                    raise UntrustedConfigError(refusal)
                contents = None
            else:
                contents = _read_config(
                    local_path, required=False, check_owner=True, skip_untrusted=skip_untrusted
                )
        else:
            contents = _read_config(local_path, required=True)
        local = (
            Config(path=local_path) if contents is None else _parse_file(local_path, contents, env)
        )
        config = replace(
            _merge_configs(_load_file(selected.global_path, required=False, env=env), local),
            local_digest=None if contents is None else digest(contents),
            local_source=local_path if contents is not None else None,
        )
    return _resolved(config)


def _resolved(config: Config) -> Config:
    shadowed_keys = frozenset(key for key, _ in config.shadowed)
    profiles, dependents = _resolve_layers(config.profile_layers, shadowed_keys)
    config = replace(
        config,
        profiles=MappingProxyType(profiles),
        blocked=MappingProxyType(_blocked(config.shadowed) | dependents),
    )
    return replace(
        config, blocked=MappingProxyType(dict(config.blocked) | _workflow_problems(config))
    )


def load_config_files(
    paths: Iterable[Path], *, base: Path, env: Mapping[str, str]
) -> tuple[Config, tuple[tuple[Path, PratError], ...]]:
    config = Config(path=base)
    failures: list[tuple[Path, PratError]] = []
    for path in paths:
        try:
            config = _merge_configs(config, _load_file(path, required=True, env=env))
        except PratError as error:
            failures.append((path, error))
    return _resolved(config), tuple(failures)


def _foreign_owner_message(path: Path, owner: str) -> str:
    return (
        f"{path}: local config is owned by {owner}, not by you or root; review it, then "
        f"pass it with --config {shlex.quote(str(path))}"
    )


def _local_refusal(path: Path, *, cwd: Path, env: Mapping[str, str]) -> str | None:
    owner = _foreign_owner(path)
    if owner is not None:
        return _foreign_owner_message(path, owner)
    if is_trusted(path.parent, env):
        return None
    return _untrusted_message(path, cwd=cwd, env=env)


def untrustable(path: Path) -> str | None:
    owner = _foreign_owner(path)
    if owner is not None:
        return f"it is owned by {owner}"
    problem = _directory_problem(path.parent)
    return None if problem is None else f"its directory {problem}"


def _foreign_owner(path: Path) -> str | None:
    try:
        uids = (path.lstat().st_uid, path.stat().st_uid)
    except OSError:
        return None
    foreign = next((uid for uid in uids if uid not in {0, os.getuid()}), None)
    return None if foreign is None else _user_name(foreign)


def _directory_problem(directory: Path) -> str | None:
    owner = _foreign_owner(directory)
    if owner is not None:
        return f"is owned by {owner}"
    try:
        mode = directory.stat().st_mode
    except OSError:
        return None
    return "can be written by other users" if mode & (stat.S_IWGRP | stat.S_IWOTH) else None


def _user_name(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return f"uid {uid}"


def _untrusted_message(path: Path, *, cwd: Path, env: Mapping[str, str]) -> str:
    home_advice = home_pratfile_advice(path.parent, cwd=cwd, env=env)
    if home_advice is not None:
        return f"{path}: local config is not trusted; {home_advice}"
    problem = _directory_problem(path.parent)
    if problem is not None:
        return (
            f"{path}: local config is not trusted, and its directory {problem}; review it, then "
            f"pass it with --config {shlex.quote(str(path))}"
        )
    directory = shlex.quote(str(path.parent))
    return (
        f"{path}: local config is not trusted; review it, then trust its directory and everything "
        f"under it with: prat trust {directory}"
    )


def home_pratfile_advice(directory: Path, *, cwd: Path, env: Mapping[str, str]) -> str | None:
    relation = home_relation(directory, env)
    if relation is None:
        return None
    where = (
        "in your home directory" if relation == "is" else "in a folder above your home directory"
    )
    return (
        f"a .pratfile {where} applies to every folder under it; use the global config instead: "
        f"{config_path(cwd=cwd, env=env)}"
    )


def home_relation(directory: Path, env: Mapping[str, str]) -> Literal["is", "contains"] | None:
    home = Path(os.path.realpath(home_directory(env)))
    real = Path(os.path.realpath(directory))
    if real == home:
        return "is"
    return "contains" if real in home.parents else None


def trust_directory(directory: str | Path, *, cwd: Path, env: Mapping[str, str]) -> Path:
    path = _trust_path(directory, cwd, env)
    if not path.is_dir():
        missing = "not a directory" if path.exists() else "does not exist"
        raise PratError(f"{path}: {missing}", code="invalid_arguments")
    real = Path(os.path.realpath(path))
    problem = _directory_problem(real)
    if problem is not None:
        raise PratError(
            f"{real}: cannot trust a directory that {problem}; pass its .pratfile with --config",
            code="invalid_arguments",
        )
    trust(real, env)
    return real


def revoke_directory(
    directory: str | Path, *, cwd: Path, env: Mapping[str, str]
) -> tuple[Path, bool]:
    real = Path(os.path.realpath(_trust_path(directory, cwd, env)))
    if revoke(real, env):
        return real, True
    through = trusted_through(real, env)
    if through is not None:
        raise PratError(
            f"{real} is trusted through {through}; revoke that with "
            f"prat trust --revoke {shlex.quote(str(through))}",
            code="invalid_arguments",
        )
    return real, False


def list_trusted_directories(env: Mapping[str, str]) -> tuple[tuple[Path, bool], ...]:
    return tuple((path, path.is_dir()) for path in trusted_directories(env))


def _trust_path(directory: str | Path, cwd: Path, env: Mapping[str, str]) -> Path:
    try:
        return Path(os.path.abspath(cwd / expand_home(directory, env)))
    except RuntimeError as error:
        raise PratError(
            f"{directory}: cannot expand user path ({error}); "
            "use an absolute path or a valid ~user path",
            code="invalid_arguments",
        ) from error


def resolve_profile(
    config: Config,
    selector: str,
    overrides: Options | None = None,
    flags: Mapping[str, str] = MappingProxyType({}),
    *,
    check: bool = True,
) -> ResolvedProfile:
    if check:
        reject_blocked(config, selector)
    if selector in config.profiles:
        profile = config.profiles[selector]
        agent = BY_NAME[profile.agent]
        profile_name: str | None = selector
        profile_options = profile.options
    elif selector in BY_SELECTOR:
        agent = BY_SELECTOR[selector]
        profile_name = None
        profile_options = Options()
    else:
        raise PratError(
            removed_agent(selector)
            or removed_command(selector)
            or init_hint(selector)
            or f"unknown selector {selector!r}"
            + did_you_mean(
                selector,
                [*BY_SELECTOR, *MANAGEMENT_COMMANDS, *config.profiles, *config.workflows],
                "run 'prat list' to list selectors or 'prat --help' to list commands",
            ),
            code="invalid_arguments",
        )
    overrides = overrides if overrides is not None else Options()
    options = merge_options(
        Options(timeout=DEFAULT_TIMEOUT, max_prompt=DEFAULT_MAX_PROMPT, native_args=()),
        config.defaults,
        Options(command_prefix=config.command_prefixes.get(agent.name)),
        profile_options,
        replace(overrides, native_args=None),
    )
    options = replace(
        options, native_args=(*(options.native_args or ()), *(overrides.native_args or ()))
    )
    if check:
        validate_capabilities(
            agent,
            options,
            f"{config.path}: selector {selector!r}",
            origins=option_origins(config, selector, overrides, flags),
        )
    return ResolvedProfile(
        agent,
        profile_name,
        (*(options.command_prefix or ()), *config.commands.get(agent.name, agent.command)),
        options,
    )


def agent_command(config: Config, agent: AgentSpec) -> tuple[str, ...]:
    prefix = config.command_prefixes.get(agent.name, config.defaults.command_prefix)
    return (*(prefix or ()), *config.commands.get(agent.name, agent.command))


def agent_executable(config: Config, agent: AgentSpec) -> str:
    return config.commands.get(agent.name, agent.command)[0]


def init_config(explicit: str | Path | None = None, *, cwd: Path, env: Mapping[str, str]) -> Path:
    return _create_config(
        config_path(explicit, cwd=cwd, env=env), "edit it or choose another --config path"
    )


def init_local_config(*, cwd: Path, env: Mapping[str, str]) -> tuple[Path, str | None]:
    advice = home_pratfile_advice(cwd, cwd=cwd, env=env)
    if advice is not None:
        raise PratError(f"--local: {cwd}: {advice} (prat config init)", code="invalid_arguments")
    path = cwd / LOCAL_CONFIG_NAME
    applying = discover_local_config(cwd)
    home_advice = (
        None if applying is None else home_pratfile_advice(applying.parent, cwd=cwd, env=env)
    )
    if home_advice is not None:
        raise PratError(
            f"--local: {applying} already applies here; {home_advice}", code="invalid_arguments"
        )
    if applying is not None and applying != path:
        raise PratError(
            f"--local: {applying} already applies here; edit it, or run from its folder",
            code="invalid_arguments",
        )
    created = _create_config(path, "edit it")
    return created, None if is_trusted(cwd, env) else _untrusted_message(created, cwd=cwd, env=env)


def _create_config(path: Path, exists_advice: str) -> Path:
    try:
        missing = []
        parent = path.parent
        while not parent.exists():
            missing.append(parent)
            parent = parent.parent
        for directory in reversed(missing):
            directory.mkdir(mode=0o700)
    except OSError as error:
        raise PratError(f"{path}: cannot create config directory: {plain_reason(error)}") from error
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(SAMPLE_CONFIG)
    except FileExistsError as error:
        raise PratError(f"{path}: already exists; {exists_advice}") from error
    except OSError as error:
        raise PratError(f"{path}: cannot create config: {plain_reason(error)}") from error
    return path
