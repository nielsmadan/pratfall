import pytest

from pratfall.adapters.registry import ADAPTERS
from pratfall.catalog import (
    AGENTS,
    BY_NAME,
    BY_SELECTOR,
    RESERVED_NAMES,
    get_agent,
    removed_command,
)
from pratfall.errors import PratError


@pytest.mark.parametrize(
    ("name", "aliases"),
    [
        ("claude", ("cc",)),
        ("codex", ("cx",)),
        ("gemini", ("gm",)),
        ("antigravity", ("ag", "agy")),
        ("copilot", ("cp",)),
        ("kimi", ()),
        ("kilo", ()),
        ("goose", ()),
        ("kiro", ()),
        ("cursor", ("cu",)),
        ("openclaw", ("claw",)),
        ("hermes", ("hm",)),
        ("opencode", ("oc",)),
        ("warp", ()),
        ("qwen", ()),
        ("amp", ()),
        ("reasonix", ("rx",)),
        ("droid", ("dr",)),
        ("vibe", ()),
        ("crush", ("cr",)),
        ("devin", ("dv",)),
        ("cortex", ("co",)),
        ("grok", ()),
        ("pi", ()),
    ],
)
def test_agent_names_and_aliases_resolve(name: str, aliases: tuple[str, ...]) -> None:
    agent = get_agent(name)
    assert agent.name == name
    assert agent.aliases == aliases
    for alias in aliases:
        assert get_agent(alias) == agent


def test_an_unknown_agent_with_no_near_match_points_to_the_list_of_choices() -> None:
    with pytest.raises(PratError) as caught:
        get_agent("zzzz")
    assert str(caught.value) == "unknown agent 'zzzz'; run 'prat list agents' to list choices"


def test_registry_has_completed_agents_and_unique_selectors() -> None:
    assert len(AGENTS) == 24
    assert set(ADAPTERS) == set(BY_NAME)
    assert len(BY_SELECTOR) == sum(len(agent.aliases) + 1 for agent in AGENTS)
    assert RESERVED_NAMES.issuperset({"list", "doctor", "config", *BY_SELECTOR})


def test_kiro_supports_current_native_model_and_effort_options() -> None:
    assert BY_NAME["kiro"].capabilities.model is True
    assert BY_NAME["kiro"].capabilities.effort_values == (
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    )


def test_only_verified_agents_support_fast_mode() -> None:
    assert {agent.name for agent in AGENTS if agent.capabilities.fast} == {"claude", "codex", "amp"}
    assert {agent.name: agent.version_args for agent in AGENTS} == {
        name: (("version",) if name == "amp" else ("--version",)) for name in BY_NAME
    }
    assert BY_NAME["amp"].aliases == ()


def test_unknown_agent_is_actionable() -> None:
    with pytest.raises(PratError, match="prat list agents"):
        get_agent("unknown")


@pytest.mark.parametrize("name", ["openhands", "oh", "iflow", "if"])
def test_retired_agents_are_rejected_with_selection_guidance(name: str) -> None:
    with pytest.raises(PratError) as caught:
        get_agent(name)
    assert str(caught.value) == (
        f"agent '{name}' was removed in 1.2.0; run 'prat list agents' to list choices"
    )


@pytest.mark.parametrize("name", ["agents", "profiles", "templates", "workflows"])
def test_removed_listing_commands_point_to_prat_list(name: str) -> None:
    assert removed_command(name) == f"'prat {name}' was removed in 1.3.0; run 'prat list {name}'"
    assert name not in RESERVED_NAMES
