import ast
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import NamedTuple

SOURCE_ROOT = Path(__file__).resolve().parents[1] / "src"
PACKAGE_ROOT = SOURCE_ROOT / "pratfall"
PACKAGE = "pratfall"

LAYERS: tuple[tuple[str, ...], ...] = (
    ("__init__", "codes", "limits", "interruption", "nonblocking"),
    ("errors", "models"),
    ("catalog", "consumer", "notify", "prompt_input", "option_paths"),
    (
        "prompt_templates",
        "prompt_editor",
        "instructions",
        "schema",
        "fences",
        "local_trust",
        "run_log",
    ),
    ("adapters", "config"),
    ("workflow_plan",),
    ("runner",),
    ("workflow_supervisor",),
    ("output",),
    ("cli",),
    ("__main__",),
)

LAYER_OF: Mapping[str, int] = {
    group: index for index, groups in enumerate(LAYERS) for group in groups
}

IMPORTS_ALLOWED: Mapping[str, frozenset[str]] = {
    "__init__": frozenset(),
    "codes": frozenset(),
    "limits": frozenset(),
    "interruption": frozenset(),
    "nonblocking": frozenset(),
    "fences": frozenset(),
    "errors": frozenset({"codes"}),
    "models": frozenset({"codes", "limits"}),
    "option_paths": frozenset({"errors", "models"}),
    "catalog": frozenset({"errors", "models"}),
    "consumer": frozenset({"limits", "models"}),
    "notify": frozenset({"models"}),
    "prompt_input": frozenset({"codes", "errors", "interruption", "limits"}),
    "prompt_editor": frozenset({"errors", "interruption", "limits", "prompt_input"}),
    "schema": frozenset({"consumer", "errors", "limits", "models", "prompt_input"}),
    "instructions": frozenset({"errors", "models", "prompt_input"}),
    "prompt_templates": frozenset({"errors", "prompt_input"}),
    "local_trust": frozenset({"errors", "limits", "option_paths", "prompt_input"}),
    "run_log": frozenset({"models"}),
    "adapters": frozenset({"consumer", "errors", "limits", "models", "schema"}),
    "config": frozenset(
        {
            "catalog",
            "errors",
            "instructions",
            "limits",
            "local_trust",
            "models",
            "option_paths",
            "prompt_templates",
        }
    ),
    "workflow_plan": frozenset(
        {
            "codes",
            "errors",
            "fences",
            "limits",
            "models",
            "prompt_templates",
        }
    ),
    "runner": frozenset({"codes", "consumer", "errors", "interruption", "limits", "models"}),
    "workflow_supervisor": frozenset(
        {
            "codes",
            "errors",
            "interruption",
            "limits",
            "models",
            "nonblocking",
            "workflow_plan",
        }
    ),
    "output": frozenset({"codes", "models", "notify", "runner", "schema"}),
    "cli": frozenset(
        {
            "adapters",
            "catalog",
            "codes",
            "config",
            "consumer",
            "errors",
            "fences",
            "interruption",
            "instructions",
            "limits",
            "schema",
            "models",
            "nonblocking",
            "notify",
            "output",
            "option_paths",
            "prompt_editor",
            "prompt_input",
            "prompt_templates",
            "run_log",
            "runner",
            "workflow_plan",
            "workflow_supervisor",
        }
    ),
    "__main__": frozenset({"cli"}),
}

ADAPTER_AGENT_IMPORTS: Mapping[str, frozenset[str]] = {
    "amp": frozenset({"accounting", "native_args"}),
    "antigravity": frozenset({"accounting", "native_args"}),
    "claude": frozenset({"accounting", "native_args", "providers", "whole_json"}),
    "codex": frozenset({"accounting", "native_args", "providers", "whole_json"}),
    "copilot": frozenset({"accounting", "native_args", "whole_json"}),
    "cortex": frozenset({"native_args"}),
    "crush": frozenset({"native_args"}),
    "cursor": frozenset({"native_args", "whole_json"}),
    "devin": frozenset({"native_args"}),
    "droid": frozenset({"native_args", "whole_json"}),
    "gemini": frozenset({"accounting", "native_args", "whole_json"}),
    "goose": frozenset({"accounting", "native_args", "providers", "whole_json"}),
    "grok": frozenset({"accounting", "native_args", "whole_json"}),
    "hermes": frozenset({"native_args", "providers"}),
    "kilo": frozenset({"native_args", "opencode_stream", "providers"}),
    "kimi": frozenset({"native_args", "whole_json"}),
    "kiro": frozenset({"native_args"}),
    "openclaw": frozenset({"accounting", "native_args", "providers", "whole_json"}),
    "opencode": frozenset({"native_args", "opencode_stream", "providers"}),
    "pi": frozenset({"accounting", "native_args", "providers"}),
    "qwen": frozenset({"accounting", "native_args"}),
    "reasonix": frozenset({"accounting", "native_args", "whole_json"}),
    "vibe": frozenset({"native_args", "whole_json"}),
    "warp": frozenset({"native_args"}),
}

SIBLING_IMPORTS_ALLOWED: Mapping[str, Mapping[str, frozenset[str]]] = {
    "adapters": {
        "__init__": frozenset(),
        "accounting": frozenset(),
        "native_args": frozenset(),
        "providers": frozenset(),
        "whole_json": frozenset(),
        "opencode_stream": frozenset({"accounting"}),
        "registry": frozenset((*ADAPTER_AGENT_IMPORTS, "providers")),
        **ADAPTER_AGENT_IMPORTS,
    },
    "cli": {
        "parsing": frozenset(),
        "presentation": frozenset(),
        "shell_completion": frozenset({"parsing"}),
        "doctor": frozenset({"presentation"}),
        "workflow_run": frozenset({"parsing", "presentation"}),
        "listing": frozenset({"parsing", "presentation"}),
        "dispatch": frozenset(
            {"doctor", "listing", "parsing", "presentation", "shell_completion", "workflow_run"}
        ),
        "__init__": frozenset({"dispatch", "parsing", "presentation", "shell_completion"}),
    },
}

PACKAGE_ROOT_IMPORTS_ALLOWED: Mapping[str, frozenset[str]] = {
    "pratfall.__main__": frozenset({"pratfall.cli"}),
    "pratfall.adapters.registry": frozenset({"pratfall.adapters"}),
}


def _module_name(path: Path) -> str:
    return ".".join(path.relative_to(SOURCE_ROOT).with_suffix("").parts)


def _group(module: str) -> str:
    return module.removeprefix(f"{PACKAGE}.").split(".")[0]


def _leaf(module: str) -> str:
    return module.rsplit(".", maxsplit=1)[-1]


def _is_internal(name: str) -> bool:
    return name == PACKAGE or name.startswith(f"{PACKAGE}.")


def _resolve(name: str, known: frozenset[str]) -> str | None:
    if name in known:
        return name
    initializer = f"{name}.__init__"
    if initializer in known:
        return initializer
    return None


class _Reference(NamedTuple):
    module: str
    name: str
    level: int


def _references(tree: ast.Module) -> Iterator[_Reference]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield _Reference(alias.name, "", 0)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                yield _Reference(node.module or "", alias.name, node.level)


class _Scan(NamedTuple):
    internal: dict[str, tuple[str, ...]]
    external: dict[str, tuple[str, ...]]
    relative: list[str]
    unresolved: list[str]
    package_roots: dict[str, tuple[str, ...]]


def _scan() -> _Scan:
    paths = sorted(PACKAGE_ROOT.rglob("*.py"))
    known = frozenset(_module_name(path) for path in paths)
    internal: dict[str, tuple[str, ...]] = {}
    external: dict[str, tuple[str, ...]] = {}
    relative: set[str] = set()
    unresolved: set[str] = set()
    package_roots: dict[str, set[str]] = {}
    for path in paths:
        source = _module_name(path)
        inside: set[str] = set()
        outside: set[str] = set()
        roots: set[str] = set()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for module, name, level in _references(tree):
            if level:
                relative.add(source)
                continue
            if not _is_internal(module):
                outside.add(module.split(".")[0])
                continue
            if f"{module}.__init__" in known:
                roots.add(module)
            target = _resolve(f"{module}.{name}" if name else module, known) or _resolve(
                module, known
            )
            if target is None:
                unresolved.add(f"{source} -> {module}.{name}" if name else f"{source} -> {module}")
            else:
                inside.add(target)
        internal[source] = tuple(sorted(inside))
        external[source] = tuple(sorted(outside))
        package_roots[source] = roots
    return _Scan(
        internal,
        external,
        sorted(relative),
        sorted(unresolved),
        {source: tuple(sorted(roots)) for source, roots in package_roots.items()},
    )


IMPORTS, EXTERNAL_IMPORTS, RELATIVE_IMPORTS, UNRESOLVED_IMPORTS, PACKAGE_ROOT_IMPORTS = _scan()


def _edges() -> Iterator[tuple[str, str]]:
    for source, targets in IMPORTS.items():
        for target in targets:
            yield source, target


def _leaves_by_group() -> dict[str, set[str]]:
    groups: dict[str, set[str]] = {}
    for name in IMPORTS:
        groups.setdefault(_group(name), set()).add(_leaf(name))
    return groups


def test_every_module_is_assigned_a_layer() -> None:
    assert sorted(name for name in IMPORTS if _group(name) not in LAYER_OF) == []


def test_every_layer_group_exists_in_the_package() -> None:
    assert sorted(LAYER_OF) == sorted({_group(name) for name in IMPORTS})


def test_every_group_states_which_groups_it_may_import() -> None:
    assert sorted(IMPORTS_ALLOWED) == sorted(LAYER_OF)
    unknown = sorted(
        f"{group} -> {target}"
        for group, targets in IMPORTS_ALLOWED.items()
        for target in targets
        if target not in LAYER_OF
    )
    assert unknown == []


def test_stated_allowances_only_reach_a_strictly_lower_layer() -> None:
    violations = sorted(
        f"{group} -> {target}"
        for group, targets in IMPORTS_ALLOWED.items()
        for target in targets
        if LAYER_OF.get(target, len(LAYERS)) >= LAYER_OF.get(group, -1)
    )
    assert violations == []


def test_every_group_holding_several_modules_states_its_sibling_order() -> None:
    missing = sorted(
        f"{group}.{leaf}"
        for group, leaves in _leaves_by_group().items()
        if len(leaves) > 1
        for leaf in leaves
        if leaf not in SIBLING_IMPORTS_ALLOWED.get(group, {})
    )
    assert missing == []


def test_internal_imports_are_absolute() -> None:
    assert RELATIVE_IMPORTS == []


def test_every_internal_import_resolves_to_a_module() -> None:
    assert UNRESOLVED_IMPORTS == []


def test_imports_stay_within_the_stated_group_allowance() -> None:
    violations = sorted(
        f"{source} -> {target}"
        for source, target in _edges()
        if _group(source) != _group(target)
        and _group(target) not in IMPORTS_ALLOWED.get(_group(source), frozenset())
    )
    assert violations == []


def test_sibling_imports_stay_within_the_stated_group_order() -> None:
    violations = sorted(
        f"{source} -> {target}"
        for source, target in _edges()
        if _group(source) == _group(target)
        and _leaf(target)
        not in SIBLING_IMPORTS_ALLOWED.get(_group(source), {}).get(_leaf(source), frozenset())
    )
    assert violations == []


def _graph_cycles(group: str, graph: Mapping[str, frozenset[str]]) -> list[str]:
    cycles: list[str] = []
    state: dict[str, int] = {}

    def visit(node: str, path: list[str]) -> None:
        state[node] = 1
        for target in sorted(graph.get(node, frozenset())):
            if state.get(target) == 1:
                start = path.index(target)
                cycles.append(f"{group}: {' -> '.join([*path[start:], target])}")
            elif state.get(target, 0) == 0:
                visit(target, [*path, target])
        state[node] = 2

    for leaf in sorted(graph):
        if state.get(leaf, 0) == 0:
            visit(leaf, [leaf])
    return cycles


def test_sibling_import_allowances_are_acyclic() -> None:
    cycles = [
        cycle
        for group, graph in SIBLING_IMPORTS_ALLOWED.items()
        for cycle in _graph_cycles(group, graph)
    ]
    assert cycles == []


def test_package_root_imports_are_declared() -> None:
    violations = sorted(
        f"{source} -> {root}"
        for source, roots in PACKAGE_ROOT_IMPORTS.items()
        for root in roots
        if root not in PACKAGE_ROOT_IMPORTS_ALLOWED.get(source, frozenset())
    )
    assert violations == []


def test_the_top_level_package_is_never_a_declared_import() -> None:
    declared = sorted(
        source for source, roots in PACKAGE_ROOT_IMPORTS_ALLOWED.items() if PACKAGE in roots
    )
    assert declared == []


def test_external_adapter_imports_only_target_registry() -> None:
    violations = sorted(
        f"{source} -> {target}"
        for source, target in _edges()
        if _group(source) != "adapters"
        and _group(target) == "adapters"
        and target != "pratfall.adapters.registry"
    )
    assert violations == []


def test_runtime_imports_only_the_standard_library() -> None:
    violations = sorted(
        f"{source} -> {name}"
        for source, names in EXTERNAL_IMPORTS.items()
        for name in names
        if name not in sys.stdlib_module_names
    )
    assert violations == []
