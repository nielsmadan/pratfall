import os
import shlex
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Literal

from pratfall.catalog import AGENTS, BY_NAME, BY_SELECTOR, MANAGEMENT_COMMANDS
from pratfall.cli.parsing import (
    _CONFIG_COMMAND_HELP,
    _MANAGEMENT_HELP,
    _RUN_OPTIONS,
    _RUN_VALUE_FLAGS,
    LIST_SECTIONS,
    SHELLS,
    _management_mode,
    _run_option_setting,
    _scan_run,
)
from pratfall.config import load_config, supports_setting
from pratfall.errors import PratError, did_you_mean
from pratfall.models import PROVIDERS, AgentSpec, Config
from pratfall.prompt_templates import template_parameters
from pratfall.workflow_plan import workflow_parameter_names

_BASH_SCRIPT = r"""_prat() {
    local cur=${COMP_WORDS[COMP_CWORD]} tab=$'\t' line
    local -a reply=()
    while IFS= read -r line; do reply+=("$line"); done < <(
        command prat __complete "${COMP_WORDS[@]:1:COMP_CWORD}" 2>/dev/null </dev/null
    )
    COMPREPLY=()
    case ${reply[0]-} in
        dirs)
            compopt -o filenames 2>/dev/null
            while IFS= read -r line; do COMPREPLY+=("$line"); done < <(compgen -d -- "$cur")
            ;;
        words)
            compopt +o default 2>/dev/null
            for line in "${reply[@]:1}"; do COMPREPLY+=("${line%%${tab}*}"); done
            if [[ ${#COMPREPLY[@]} -eq 1 && ${COMPREPLY[0]} == *= ]]; then
                compopt -o nospace 2>/dev/null
            fi
            ;;
    esac
}
complete -o default -F _prat prat
"""

_ZSH_SCRIPT = r"""#compdef prat
_prat() {
    local -a reply plain suffixed
    local line
    reply=("${(@f)$(command prat __complete "${(@Q)words[2,CURRENT]}" 2>/dev/null </dev/null)}")
    case ${reply[1]-} in
        files) _files ;;
        dirs) _files -/ ;;
        words)
            for line in "${(@)reply[2,-1]}"; do
                line=${line/$'\t'/:}
                if [[ ${line%%:*} == *= ]]; then suffixed+=("$line"); else plain+=("$line"); fi
            done
            (( $#plain )) && _describe -t prat prat plain
            (( $#suffixed )) && _describe -t prat prat suffixed -S ''
            ;;
    esac
    return 0
}
if [[ $zsh_eval_context == *func ]]; then _prat "$@"; else compdef _prat prat; fi
"""

_FISH_SCRIPT = r"""function __prat_complete
    set -l words (commandline -opc)
    set -e words[1]
    set -l current (commandline -ct)
    set -l reply (command prat __complete $words "$current" 2>/dev/null </dev/null)
    test (count $reply) -gt 0; or return
    switch $reply[1]
        case files
            __fish_complete_path "$current"
        case dirs
            __fish_complete_directories "$current"
        case words
            set -e reply[1]
            printf '%s\n' $reply
    end
end
complete -c prat -e
complete -c prat -f -a '(__prat_complete)'
"""

_DIR_FLAGS = frozenset({"--cwd", "--add-dir"})
_FILE_FLAGS = frozenset(
    {"-f", "--file", "--context", "--schema", "--attachment", "--instructions-file", "--config"}
)
_TEMPLATE_FLAGS = frozenset({"-t", "--template"})
_TOP_LEVEL_FLAGS: Mapping[str, str] = MappingProxyType(
    {
        "-h": "Show this help and exit.",
        "--help": "Show this help and exit.",
        "--version": "Show the version and exit.",
    }
)
_MANAGEMENT_FLAGS: Mapping[str, str] = MappingProxyType(
    {
        "--config": "Merge PATH over global config instead of .pratfile.",
        "--json": "Print a JSON management result.",
        "-h": "Show this help and exit.",
        "--help": "Show this help and exit.",
    }
)

Mode = Literal["words", "files", "dirs"]
Candidate = tuple[str, str]
Loader = Callable[[str | None], Config]


@dataclass(frozen=True)
class _Completion:
    mode: Mode
    candidates: tuple[Candidate, ...] = ()


def _completion_script(shell: str | None, environ: Mapping[str, str]) -> str:
    chosen = shell or Path(environ.get("SHELL", "")).name or "bash"
    if chosen == "zsh":
        return _ZSH_SCRIPT
    if chosen == "bash":
        return _BASH_SCRIPT
    if chosen == "fish":
        return _FISH_SCRIPT
    raise PratError(
        f"unsupported shell {chosen!r}"
        + did_you_mean(
            chosen,
            SHELLS,
            "run 'prat completion bash', 'prat completion fish' or 'prat completion zsh'",
        ),
        code="invalid_arguments",
    )


def _complete_command(words: Sequence[str], environ: Mapping[str, str]) -> int:
    def load(explicit: str | None) -> Config:
        return load_config(explicit, cwd=Path.cwd(), env=environ, skip_untrusted=True)

    try:
        result = _complete(words, load)
    except Exception:  # noqa: BLE001 - completion must stay silent and never fail the shell
        result = _Completion("words")
    lines = [
        result.mode,
        *(f"{word}\t{help}" if help else word for word, help in result.candidates),
    ]
    sys.stdout.write("\n".join(lines) + "\n")
    return 0


def _complete(words: Sequence[str], load: Loader) -> _Completion:
    *preceding, current = _rejoin_wordbreaks(words) or [""]
    scan = _scan_run(preceding)
    if scan.native_arguments is not None:
        return _Completion("files")
    last = scan.tokens[-1] if scan.tokens else None
    if last is not None and last.name in _RUN_VALUE_FLAGS and last.value is None:
        return _value_slot(last.name, preceding, current, load)
    if current.startswith("-") and "=" in current:
        return _Completion("words")
    positionals = _positionals(preceding)
    if not positionals:
        if current.startswith("-"):
            return _words(current, {**_run_flags(), **_TOP_LEVEL_FLAGS}.items())
        management = _management_mode(preceding)
        return _words(current, _selectors(preceding, load, management=management))
    if positionals[0] in MANAGEMENT_COMMANDS and _management_mode(preceding):
        return _management(positionals[0], positionals[1:], current, preceding, load)
    if current.startswith("-"):
        return _words(current, _run_flags(_selected_agent(preceding, load)).items())
    return _Completion("files" if _unbound_parameters(preceding, load) else "words")


def _rejoin_wordbreaks(words: Sequence[str]) -> list[str]:
    joined: list[str] = []
    open_value = False
    for word in words:
        previous = joined[-1] if joined else ""
        if word == "=" and not open_value and _attaches_equals(joined):
            joined[-1] = f"{previous}="
            open_value = True
        elif open_value:
            joined[-1] = f"{previous}{word}"
            open_value = False
        else:
            joined.append(word)
    return joined


def _attaches_equals(joined: list[str]) -> bool:
    previous = joined[-1] if joined else ""
    return previous.startswith("-") or (len(joined) > 1 and joined[-2] == "--param")


def _positionals(arguments: list[str]) -> list[str]:
    return [
        token.argument
        for token in _scan_run(arguments).tokens
        if token.name not in _RUN_VALUE_FLAGS
        and (token.argument == "-" or not token.argument.startswith("-"))
    ]


def _value_slot(flag: str, preceding: list[str], current: str, load: Loader) -> _Completion:
    if flag in _DIR_FLAGS:
        return _Completion("dirs")
    if flag in _FILE_FLAGS:
        return _Completion("files")
    if flag in _TEMPLATE_FLAGS:
        config = _config_for(preceding, load)
        templates = config.templates if config is not None else {}
        return _words(current, ((name, "template") for name in templates))
    if flag == "--param":
        if "=" in current:
            return _Completion("words")
        names = _unbound_parameters(preceding, load)
        return _words(current, ((f"{name}=", "parameter") for name in names))
    if flag == "--effort":
        return _words(current, ((value, "") for value in _efforts(preceding, load)))
    if flag == "--provider":
        return _words(current, ((value, "") for value in PROVIDERS))
    return _Completion("words")


def _unbound_parameters(preceding: list[str], load: Loader) -> list[str]:
    by_position = max(len(_positionals(preceding)) - 1, 0)
    by_name = {
        token.value.partition("=")[0]
        for token in _scan_run(preceding).tokens
        if token.name == "--param" and token.value is not None
    }
    return [
        name for name in _active_parameters(preceding, load)[by_position:] if name not in by_name
    ]


def _active_parameters(preceding: list[str], load: Loader) -> tuple[str, ...]:
    config = _config_for(preceding, load)
    if config is None:
        return ()
    names = [
        token.value
        for token in _scan_run(preceding).tokens
        if token.name in _TEMPLATE_FLAGS and token.value is not None
    ]
    if names:
        template = config.templates.get(names[-1])
        return template_parameters(template.prompt) if template is not None else ()
    positionals = _positionals(preceding)
    workflow = config.workflows.get(positionals[0]) if positionals else None
    if workflow is not None:
        return workflow_parameter_names(config, workflow)
    profile = config.profiles.get(positionals[0]) if positionals else None
    if profile is None or profile.prompt is None:
        return ()
    return template_parameters(profile.prompt.prompt)


def _efforts(preceding: list[str], load: Loader) -> tuple[str, ...]:
    selected = _selected_agent(preceding, load)
    if selected is not None:
        return selected.capabilities.effort_values
    return tuple(dict.fromkeys(v for agent in AGENTS for v in agent.capabilities.effort_values))


def _selected_agent(preceding: list[str], load: Loader) -> AgentSpec | None:
    positionals = _positionals(preceding)
    if not positionals:
        return None
    if positionals[0] in BY_SELECTOR:
        return BY_SELECTOR[positionals[0]]
    config = _config_for(preceding, load)
    if config is None or positionals[0] in config.workflows:
        return None
    profile = config.profiles.get(positionals[0])
    return BY_NAME[profile.agent] if profile is not None else None


def _selectors(preceding: list[str], load: Loader, *, management: bool) -> list[Candidate]:
    candidates = [
        (selector, agent.label) for agent in AGENTS for selector in (agent.name, *agent.aliases)
    ]
    config = _config_for(preceding, load)
    if config is not None:
        candidates.extend(
            (name, f"profile: {profile.agent}") for name, profile in config.profiles.items()
        )
        candidates.extend((name, "workflow") for name in config.workflows)
    if management:
        candidates.extend(_MANAGEMENT_HELP.items())
    return candidates


def _management(
    command: str, rest: list[str], current: str, preceding: list[str], load: Loader
) -> _Completion:
    if current.startswith("-"):
        return _words(current, _management_flags(command, rest).items())
    if not rest and command == "help":
        return _words(current, _selectors(preceding, load, management=True))
    if (not rest and command == "config") or (command == "help" and rest == ["config"]):
        return _words(current, _CONFIG_COMMAND_HELP.items())
    if not rest and command == "list":
        return _words(current, LIST_SECTIONS.items())
    if not rest and command == "trust":
        return _Completion("dirs")
    if not rest and command == "completion":
        return _words(current, ((shell, "") for shell in SHELLS))
    return _Completion("words")


def _management_flags(command: str, rest: list[str]) -> Mapping[str, str]:
    if command == "config" and rest[:1] == ["init"]:
        return {**_MANAGEMENT_FLAGS, "--local": "Create .pratfile in the current directory."}
    if command == "completion":
        return {key: _MANAGEMENT_FLAGS[key] for key in ("-h", "--help")}
    if command == "help":
        return {
            **{key: _MANAGEMENT_FLAGS[key] for key in ("-h", "--help", "--config")},
            "--json": "Print the help page as one JSON object.",
        }
    if command == "version":
        return {key: _MANAGEMENT_FLAGS[key] for key in ("-h", "--help", "--json")}
    if command == "doctor":
        return {**_MANAGEMENT_FLAGS, "--versions": "Also run each agent's version command."}
    if command == "trust":
        return {
            **{key: value for key, value in _MANAGEMENT_FLAGS.items() if key != "--config"},
            "--list": "List trusted directories.",
            "--revoke": "Remove DIR's trust entry.",
        }
    return _MANAGEMENT_FLAGS


def _config_for(preceding: list[str], load: Loader) -> Config | None:
    explicit = next(
        (
            token.value
            for token in reversed(_scan_run(preceding).tokens)
            if token.name == "--config" and token.value is not None
        ),
        None,
    )
    try:
        return load(os.path.expanduser(shlex.split(explicit)[0]) if explicit is not None else None)
    except Exception:  # noqa: BLE001 - an unreadable config only hides its names
        return None


def _run_flags(agent: AgentSpec | None = None) -> dict[str, str]:
    return {
        flag: option.help
        for option in _RUN_OPTIONS
        if agent is None or _supported(agent, _run_option_setting(option))
        for flag in option.flags
    }


def _supported(agent: AgentSpec, setting: str | None) -> bool:
    return setting is None or supports_setting(agent, setting)


def _words(current: str, candidates: Iterable[Candidate]) -> _Completion:
    matching = {word: help for word, help in candidates if word.startswith(current)}
    return _Completion("words", tuple(sorted(matching.items())))
