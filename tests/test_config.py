import os
import pwd
import re
from pathlib import Path

import pytest

from pratfall import config as config_module
from pratfall.catalog import BY_NAME, BY_SELECTOR
from pratfall.cli.parsing import option_flags
from pratfall.config import (
    DEFAULT_TIMEOUT,
    SAMPLE_CONFIG,
    UntrustedConfigError,
    config_files,
    config_path,
    digest,
    expand_env,
    init_config,
    list_trusted_directories,
    load_config,
    merge_options,
    option_origins,
    parse_options,
    reject_blocked,
    replacement_warnings,
    resolve_profile,
    revoke_directory,
    trust_directory,
    validate_capabilities,
)
from pratfall.errors import PratError
from pratfall.limits import CONFIG_BYTES, DEFAULT_MAX_PROMPT
from pratfall.local_trust import trust
from pratfall.models import NOTIFY_METHODS, OptionOrigin, Options, PromptTemplate, WorkflowStep


def write_config(tmp_path: Path, contents: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(contents, encoding="utf-8")
    return path


def use_every_selector(path: Path | None = None) -> None:
    config = load_config(path, cwd=Path.cwd(), env=os.environ)
    for name in config.workflows:
        reject_blocked(config, name)
    for name in config.profile_layers:
        resolve_profile(config, name)


def test_missing_default_resolves_builtin_defaults() -> None:
    config = load_config(cwd=Path.cwd(), env=os.environ)
    resolved = resolve_profile(config, "cx")
    assert config.exists is False
    assert resolved.agent.name == "codex"
    assert resolved.profile is None
    assert resolved.command == ("codex",)
    assert resolved.options == Options(
        timeout=DEFAULT_TIMEOUT, max_prompt=DEFAULT_MAX_PROMPT, native_args=()
    )


@pytest.mark.parametrize("name", ["ki", "wp", "qw", "km", "mv"])
def test_removed_agent_aliases_are_available_for_profiles(tmp_path: Path, name: str) -> None:
    with pytest.raises(PratError, match="unknown selector"):
        resolve_profile(load_config(cwd=Path.cwd(), env=os.environ), name)
    path = write_config(tmp_path, f'version=1\n[profiles.{name}]\nagent="codex"\n')
    resolved = resolve_profile(load_config(path, cwd=Path.cwd(), env=os.environ), name)
    assert resolved.profile == name
    assert resolved.agent.name == "codex"


def test_explicit_missing_file_fails(tmp_path: Path) -> None:
    path = tmp_path / "missing.toml"
    with pytest.raises(PratError, match=f"{path}: config file does not exist"):
        load_config(path, cwd=Path.cwd(), env=os.environ)


@pytest.mark.parametrize(
    "xdg",
    [
        {},
        {"XDG_CONFIG_HOME": ""},
        {"XDG_CONFIG_HOME": "settings"},
        {"XDG_CONFIG_HOME": "./settings"},
    ],
)
def test_absent_empty_or_relative_xdg_uses_home(tmp_path: Path, xdg: dict[str, str]) -> None:
    env = {"HOME": str(tmp_path), **xdg}
    assert config_path(cwd=Path("/elsewhere"), env=env) == tmp_path / ".config/pratfall/config.toml"


def test_relative_explicit_path_uses_invocation_cwd(tmp_path: Path) -> None:
    assert config_path("other.toml", cwd=tmp_path, env={}) == tmp_path / "other.toml"


def test_load_config_reads_global_config_from_the_given_environment(tmp_path: Path) -> None:
    home = tmp_path / "home"
    project = tmp_path / "project"
    project.mkdir()
    global_path = init_config(cwd=project, env={"HOME": str(home)})
    (project / ".pratfile").write_text('version=1\n[profiles.local]\nagent="cc"\n')
    config = load_config(cwd=project, env={"HOME": str(home)})
    assert global_path == home / ".config/pratfall/config.toml"
    assert config.sources == (global_path, project / ".pratfile")


def test_tilde_xdg_expands_to_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", "~/xdg")
    assert config_path(cwd=Path.cwd(), env=os.environ) == tmp_path / "xdg/pratfall/config.toml"


def test_tilde_paths_expand_from_the_home_they_are_given(tmp_path: Path) -> None:
    home = tmp_path / "envhome"
    (home / "work").mkdir(parents=True)
    env = {"HOME": str(home), "XDG_CONFIG_HOME": "~/cfg", "XDG_STATE_HOME": str(tmp_path / "s")}
    assert config_path(cwd=tmp_path, env=env) == home / "cfg/pratfall/config.toml"
    assert config_path("~/other.toml", cwd=tmp_path, env=env) == home / "other.toml"
    assert trust_directory("~/work", cwd=tmp_path, env=env) == Path(os.path.realpath(home / "work"))


@pytest.mark.parametrize(
    ("call", "expected_code"),
    [
        (
            lambda cwd: config_path("~prat-nonexistent-test-user/config.toml", cwd=cwd, env={}),
            "invalid_config",
        ),
        (
            lambda cwd: config_path(
                cwd=cwd, env={"XDG_CONFIG_HOME": "~prat-nonexistent-test-user/cfg"}
            ),
            "invalid_config",
        ),
        (
            lambda cwd: trust_directory("~prat-nonexistent-test-user/work", cwd=cwd, env={}),
            "invalid_arguments",
        ),
    ],
)
def test_unknown_user_tilde_paths_fail_clearly(
    tmp_path: Path,
    call: object,
    expected_code: str,
) -> None:
    assert callable(call)
    with pytest.raises(PratError, match="cannot expand user path") as caught:
        call(tmp_path)
    assert caught.value.code == expected_code


def test_config_file_paths_expand_tilde_from_the_home_they_are_given(tmp_path: Path) -> None:
    home = tmp_path / "envhome"
    config = tmp_path / "config.toml"
    config.write_text(
        'version = 1\n[defaults]\nadd_dirs = ["~/shared"]\n[profiles.typed]\nagent = "codex"\n'
        'schema = "~/s.json"\ninstructions_file = "~/i.md"\nattachments = ["~/a.png"]\n',
        encoding="utf-8",
    )
    loaded = load_config(config, cwd=tmp_path, env={"HOME": str(home)})
    options = loaded.profiles["typed"].options
    assert loaded.defaults.add_dirs == (str(home / "shared"),)
    assert (options.schema, options.instructions_file, options.attachments) == (
        str(home / "s.json"),
        str(home / "i.md"),
        (str(home / "a.png"),),
    )


def test_relative_xdg_cannot_make_a_repo_config_global(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", "settings")
    (tmp_path / "settings/pratfall").mkdir(parents=True)
    (tmp_path / "settings/pratfall/config.toml").write_text(LOCAL_COMMAND, encoding="utf-8")
    home_config = tmp_path / "home/.config/pratfall/config.toml"
    home_config.parent.mkdir(parents=True)
    home_config.write_text('version=1\n[profiles.home]\nagent="cc"\n', encoding="utf-8")
    config = load_config(cwd=tmp_path, env=os.environ)
    assert config.commands == {}
    assert config.sources == (home_config,)
    assert list(config.profiles) == ["home"]


def test_explicit_file_merges_over_global_and_replaces_automatic_local(tmp_path: Path) -> None:
    default = init_config(cwd=Path.cwd(), env=os.environ)
    default.write_text('version = 1\n[profiles.simple]\nagent = "codex"\n', encoding="utf-8")
    (tmp_path / ".pratfile").write_text('version=1\n[profiles.auto]\nagent="codex"\n')
    path = write_config(tmp_path, 'version=1\n[profiles.other]\nagent="gm"\n')
    assert list(load_config(path, cwd=Path.cwd(), env=os.environ).profiles) == ["simple", "other"]
    assert list(load_config(cwd=Path.cwd(), env=os.environ).profiles) == ["simple", "auto"]
    assert config_path(cwd=Path.cwd(), env=os.environ) == default


def test_local_config_works_without_global_and_is_found_from_subdirectories(
    tmp_path: Path,
) -> None:
    local = tmp_path / ".pratfile"
    local.write_text('version=1\n[profiles.local]\nagent="cc"\n')
    child = tmp_path / "a" / "b"
    child.mkdir(parents=True)
    for cwd in (tmp_path, child):
        config = load_config(cwd=cwd, env=os.environ)
        assert config.path == local
        assert config.sources == (local,)
        assert resolve_profile(config, "local").agent.name == "claude"


def test_nearest_local_config_wins_without_merging_ancestors(tmp_path: Path) -> None:
    (tmp_path / ".pratfile").write_text('version=1\n[profiles.root]\nagent="cc"\n')
    nearer = tmp_path / "a" / ".pratfile"
    (tmp_path / "a" / "b").mkdir(parents=True)
    nearer.write_text('version=1\n[profiles.near]\nagent="cx"\n')
    config = load_config(cwd=tmp_path / "a" / "b", env=os.environ)
    assert config.sources == (nearer,)
    assert list(config.profiles) == ["near"]


def test_ancestor_local_config_paths_resolve_from_its_own_directory(tmp_path: Path) -> None:
    (tmp_path / ".pratfile").write_text('version=1\n[agents.claude]\ncommand=["./tools/claude"]\n')
    (tmp_path / "a").mkdir()
    config = load_config(cwd=tmp_path / "a", env=os.environ)
    assert config.commands["claude"] == (str(tmp_path / "tools" / "claude"),)


def test_explicit_config_skips_discovery(tmp_path: Path) -> None:
    (tmp_path / ".pratfile").write_text('version=1\n[profiles.root]\nagent="cc"\n')
    (tmp_path / "a").mkdir()
    explicit = write_config(tmp_path / "a", 'version=1\n[profiles.chosen]\nagent="cx"\n')
    config = load_config(explicit, cwd=tmp_path / "a", env=os.environ)
    assert list(config.profiles) == ["chosen"]


def test_local_defaults_commands_and_profiles_merge_by_their_boundaries(tmp_path: Path) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text(
        'version=1\n[defaults]\nmodel="global-model"\neffort="low"\ntimeout=90\n'
        'fast=true\nnative_args=["--verbose"]\n'
        '[agents.codex]\ncommand=["./global-wrapper", "codex"]\n'
        '[agents.claude]\ncommand=["./old-wrapper"]\n'
        '[profiles.shared]\nagent="cc"\nmodel="old-model"\nmax_turns=4\n'
        '[profiles.global-only]\nagent="cx"\ntimeout=70\n'
    )
    local_path = tmp_path / ".pratfile"
    local_path.write_text(
        'version=1\n[defaults]\nmodel="local-model"\ntimeout=30\nfast=false\nnative_args=[]\n'
        '[agents.codex]\n[agents.claude]\ncommand=["./local-wrapper", "claude"]\n'
        '[profiles.shared]\nagent="cx"\neffort="high"\n'
        '[profiles.local-only]\nagent="cc"\n'
    )
    config = load_config(cwd=Path.cwd(), env=os.environ)
    assert config.sources == (global_path, local_path)
    assert set(config.profiles) == {"shared", "global-only", "local-only"}
    shared = resolve_profile(config, "shared")
    assert shared.agent.name == "codex"
    assert shared.options == Options(
        model="local-model",
        effort="high",
        timeout=30,
        max_prompt=DEFAULT_MAX_PROMPT,
        fast=False,
        native_args=(),
    )
    assert shared.command == (str(global_path.parent / "global-wrapper"), "codex")
    assert resolve_profile(config, "local-only").command == (
        str(tmp_path / "local-wrapper"),
        "claude",
    )
    assert resolve_profile(config, "global-only").options == Options(
        model="local-model",
        effort="low",
        timeout=70,
        max_prompt=DEFAULT_MAX_PROMPT,
        fast=False,
        native_args=(),
    )
    assert resolve_profile(config, "cx").options.timeout == 30
    assert resolve_profile(config, "shared", Options(model="cli", timeout=12)).options == Options(
        model="cli",
        effort="high",
        timeout=12,
        max_prompt=DEFAULT_MAX_PROMPT,
        fast=False,
        native_args=(),
    )
    assert replacement_warnings(config) == (
        f"{local_path}: profile 'shared' replaces the profile from {global_path}",
    )


def test_profiles_are_validated_with_merged_defaults(tmp_path: Path) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text('version=1\n[defaults]\neffort="invalid"\n[profiles.work]\nagent="cc"\n')
    (tmp_path / ".pratfile").write_text('version=1\n[defaults]\neffort="low"\n')
    assert (
        resolve_profile(load_config(cwd=Path.cwd(), env=os.environ), "work").options.effort == "low"
    )
    (tmp_path / ".pratfile").write_text('version=1\n[defaults]\neffort="invalid"\n')
    with pytest.raises(PratError, match=f"{tmp_path / '.pratfile'}: defaults.effort"):
        use_every_selector()


def test_local_profiles_are_validated_against_inherited_defaults(tmp_path: Path) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text("version=1\n[defaults]\nfast=true\n")
    local = tmp_path / ".pratfile"
    local.write_text('version=1\n[profiles.work]\nagent="gm"\n')
    with pytest.raises(PratError, match=f"{global_path}: defaults.fast"):
        use_every_selector()


@pytest.mark.parametrize("layer", ["global", "local"])
@pytest.mark.parametrize("contents", ["version=1\n[", "version=2", "version=1\nunknown=true"])
def test_invalid_layers_fail_with_source_context(tmp_path: Path, layer: str, contents: str) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    local_path = tmp_path / ".pratfile"
    local_path.write_text("version=1\n")
    invalid = global_path if layer == "global" else local_path
    invalid.write_text(contents)
    with pytest.raises(PratError) as caught:
        load_config(cwd=Path.cwd(), env=os.environ)
    assert str(caught.value).startswith(str(invalid))


def test_explicit_missing_file_fails_even_with_automatic_local(tmp_path: Path) -> None:
    init_config(cwd=Path.cwd(), env=os.environ)
    (tmp_path / ".pratfile").write_text("version=1\n")
    with pytest.raises(PratError, match=r"missing\.toml: config file does not exist"):
        load_config("missing.toml", cwd=Path.cwd(), env=os.environ)


def test_automatic_local_config_that_is_not_a_file_is_reported(tmp_path: Path) -> None:
    (tmp_path / ".pratfile").mkdir()
    with pytest.raises(PratError, match=r"\.pratfile: cannot read config: not a regular file"):
        load_config(cwd=Path.cwd(), env=os.environ)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads files without read permission")
def test_unreadable_config_reports_the_os_error(tmp_path: Path) -> None:
    path = write_config(tmp_path, "version=1\n")
    path.chmod(0)
    try:
        with pytest.raises(PratError) as caught:
            load_config(path, cwd=Path.cwd(), env=os.environ)
    finally:
        path.chmod(0o600)
    assert str(caught.value) == f"{path}: cannot read config: permission denied"


LOCAL_COMMAND = 'version=1\n[agents.claude]\ncommand=["./tools/claude"]\n'


@pytest.mark.usefixtures("real_trust")
def test_untrusted_automatic_local_config_is_refused(tmp_path: Path) -> None:
    (tmp_path / ".pratfile").write_text(LOCAL_COMMAND, encoding="utf-8")
    with pytest.raises(PratError) as caught:
        load_config(cwd=Path.cwd(), env=os.environ)
    assert str(caught.value) == (
        f"{tmp_path / '.pratfile'}: local config is not trusted; review it, then trust its "
        f"directory and everything under it with: prat trust {tmp_path}"
    )
    assert caught.value.code == "invalid_config"


@pytest.mark.usefixtures("real_trust")
def test_untrusted_ancestor_local_config_is_refused_from_a_subdirectory(tmp_path: Path) -> None:
    repo = tmp_path / "my repo"
    (repo / "a" / "b").mkdir(parents=True)
    (repo / ".pratfile").write_text(LOCAL_COMMAND, encoding="utf-8")
    trust(repo / "a", os.environ)
    with pytest.raises(PratError) as caught:
        load_config(cwd=repo / "a" / "b", env=os.environ)
    assert str(caught.value) == (
        f"{repo / '.pratfile'}: local config is not trusted; review it, then trust its "
        f"directory and everything under it with: prat trust '{repo}'"
    )


@pytest.mark.usefixtures("real_trust")
def test_untrusted_local_config_above_home_points_to_the_global_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "h" / "me"
    home.mkdir(parents=True)
    (tmp_path / "h" / ".pratfile").write_text(LOCAL_COMMAND, encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    with pytest.raises(PratError) as caught:
        load_config(cwd=home, env=os.environ)
    assert str(caught.value) == (
        f"{tmp_path / 'h' / '.pratfile'}: local config is not trusted; a .pratfile in a folder "
        f"above your home directory applies to every folder under it; use the global config "
        f"instead: "
        f"{tmp_path / 'config-home/pratfall/config.toml'}"
    )


@pytest.mark.usefixtures("real_trust")
def test_trusted_directory_loads_its_local_config_after_edits(tmp_path: Path) -> None:
    local = tmp_path / ".pratfile"
    local.write_text(LOCAL_COMMAND, encoding="utf-8")
    assert trust_directory(".", cwd=tmp_path, env=os.environ) == Path(os.path.realpath(tmp_path))
    config = load_config(cwd=Path.cwd(), env=os.environ)
    assert config.commands["claude"] == (str(tmp_path / "tools" / "claude"),)
    assert config.local_digest == digest(LOCAL_COMMAND.encode())
    edited = LOCAL_COMMAND + '[profiles.added]\nagent="cx"\n'
    local.write_text(edited, encoding="utf-8")
    config = load_config(cwd=Path.cwd(), env=os.environ)
    assert list(config.profiles) == ["added"]
    assert config.local_digest == digest(edited.encode())


@pytest.mark.usefixtures("real_trust")
def test_trusted_parent_directory_covers_a_nested_local_config(tmp_path: Path) -> None:
    nested = tmp_path / "work" / "repo"
    (nested / "src").mkdir(parents=True)
    (nested / ".pratfile").write_text(LOCAL_COMMAND, encoding="utf-8")
    trust_directory(tmp_path / "work", cwd=tmp_path, env=os.environ)
    config = load_config(cwd=nested / "src", env=os.environ)
    assert config.commands["claude"] == (str(nested / "tools" / "claude"),)


@pytest.mark.usefixtures("real_trust")
def test_skip_untrusted_keeps_the_global_config(tmp_path: Path) -> None:
    home = tmp_path / "config-home" / "pratfall"
    home.mkdir(parents=True)
    write_config(home, 'version=1\n[profiles.home]\nagent="cx"\n')
    (tmp_path / ".pratfile").write_text(LOCAL_COMMAND, encoding="utf-8")
    config = load_config(skip_untrusted=True, cwd=Path.cwd(), env=os.environ)
    assert list(config.profiles) == ["home"]
    assert config.commands == {}
    assert config.local_digest is None


@pytest.mark.usefixtures("real_trust")
def test_explicit_local_config_is_trusted_by_selection(tmp_path: Path) -> None:
    local = tmp_path / "project.toml"
    local.write_text(LOCAL_COMMAND, encoding="utf-8")
    config = load_config(local, cwd=Path.cwd(), env=os.environ)
    assert config.commands["claude"] == (str(tmp_path / "tools" / "claude"),)
    assert config.local_digest == digest(LOCAL_COMMAND.encode())


def test_revoke_directory_reports_an_untrusted_directory(tmp_path: Path) -> None:
    (tmp_path / "repo").mkdir()
    repo = trust_directory("repo", cwd=tmp_path, env=os.environ)
    assert revoke_directory(tmp_path / "elsewhere", cwd=tmp_path, env=os.environ) == (
        Path(os.path.realpath(tmp_path)) / "elsewhere",
        False,
    )
    assert list_trusted_directories(os.environ) == ((repo, True),)


def test_revoke_directory_refuses_a_directory_trusted_through_a_parent(tmp_path: Path) -> None:
    (tmp_path / "repo" / "a").mkdir(parents=True)
    repo = trust_directory("repo", cwd=tmp_path, env=os.environ)
    with pytest.raises(PratError) as caught:
        revoke_directory("repo/a", cwd=tmp_path, env=os.environ)
    assert (str(caught.value), caught.value.code) == (
        f"{repo / 'a'} is trusted through {repo}; revoke that with prat trust --revoke {repo}",
        "invalid_arguments",
    )
    assert list_trusted_directories(os.environ) == ((repo, True),)


def test_revoke_directory_removes_the_exact_entry(tmp_path: Path) -> None:
    (tmp_path / "repo").mkdir()
    repo = trust_directory("repo", cwd=tmp_path, env=os.environ)
    assert revoke_directory("repo", cwd=tmp_path, env=os.environ) == (repo, True)
    assert list_trusted_directories(os.environ) == ()


def test_revoke_directory_accepts_a_deleted_directory(tmp_path: Path) -> None:
    (tmp_path / "gone").mkdir()
    gone = trust_directory("gone", cwd=tmp_path, env=os.environ)
    (tmp_path / "gone").rmdir()
    assert list_trusted_directories(os.environ) == ((gone, False),)
    assert revoke_directory(gone, cwd=tmp_path, env=os.environ) == (gone, True)


def test_trusting_requires_an_existing_directory(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("", encoding="utf-8")
    for target, problem in (("missing", "does not exist"), ("file", "not a directory")):
        with pytest.raises(PratError) as caught:
            trust_directory(target, cwd=tmp_path, env=os.environ)
        assert (str(caught.value), caught.value.code) == (
            f"{tmp_path / target}: {problem}",
            "invalid_arguments",
        )


def test_special_files_are_not_read_as_config(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / ".pratfile")
    with pytest.raises(PratError, match=r"\.pratfile: cannot read config: not a regular file"):
        load_config(cwd=Path.cwd(), env=os.environ)
    (tmp_path / ".pratfile").unlink()
    (tmp_path / ".pratfile").symlink_to("/dev/zero")
    with pytest.raises(PratError, match=r"\.pratfile: cannot read config: not a regular file"):
        load_config(cwd=Path.cwd(), env=os.environ)


def test_config_size_is_bounded(tmp_path: Path) -> None:
    (tmp_path / ".pratfile").write_bytes(b"version=1\n" + b"#" * CONFIG_BYTES)
    with pytest.raises(PratError, match=f"config exceeds the {CONFIG_BYTES} byte limit"):
        load_config(cwd=Path.cwd(), env=os.environ)


def test_deeply_nested_toml_is_a_config_error(tmp_path: Path) -> None:
    (tmp_path / ".pratfile").write_text("x = " + "[" * 5000 + "]" * 5000, encoding="utf-8")
    with pytest.raises(PratError, match="invalid TOML: nesting is too deep"):
        load_config(cwd=Path.cwd(), env=os.environ)


def test_crlf_config_values_keep_unix_newlines(tmp_path: Path) -> None:
    (tmp_path / ".pratfile").write_bytes(
        b'version=1\r\n[templates.review]\r\nprompt="""Review\r\n$input"""\r\n'
    )
    assert (
        load_config(cwd=Path.cwd(), env=os.environ).templates["review"].prompt == "Review\n$input"
    )


def test_selecting_global_explicitly_loads_it_once() -> None:
    path = init_config(cwd=Path.cwd(), env=os.environ)
    config = load_config(path, cwd=Path.cwd(), env=os.environ)
    assert config.sources == (path,)
    assert config.warnings == ()


@pytest.mark.parametrize("alias_kind", ["file", "directory"])
def test_global_file_alias_loads_once_and_keeps_selected_command_base(
    tmp_path: Path, alias_kind: str
) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text(
        'version=1\n[defaults]\ntimeout=20\n[agents.codex]\ncommand=["./wrapper"]\n'
        '[profiles.work]\nagent="codex"\n'
    )
    if alias_kind == "directory":
        alias_dir = tmp_path / "linked-config"
        alias_dir.symlink_to(global_path.parent, target_is_directory=True)
        selected = alias_dir / "config.toml"
    else:
        selected = tmp_path / "alias.toml"
        selected.symlink_to(global_path)
    config = load_config(selected, cwd=Path.cwd(), env=os.environ)
    assert config.sources == (selected,)
    assert config.path == selected
    assert config.warnings == ()
    resolved = resolve_profile(config, "work")
    assert resolved.command == (str(selected.parent / "wrapper"),)
    assert resolved.options.timeout == 20


@pytest.mark.parametrize("link", ["symlink", "hard link"])
@pytest.mark.usefixtures("real_trust")
def test_a_pratfile_linked_to_the_global_file_loads_as_the_global_file(
    tmp_path: Path, link: str
) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text(
        'version=1\n[agents.codex]\ncommand=["bin/wrapper"]\n[profiles.work]\nagent="codex"\n'
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    pratfile = repo / ".pratfile"
    if link == "symlink":
        pratfile.symlink_to(global_path)
    else:
        os.link(global_path, pratfile)
    config = load_config(cwd=repo, env=os.environ)
    assert config.sources == (global_path,)
    assert resolve_profile(config, "work").command == (str(global_path.parent / "bin/wrapper"),)


def appear_as_another_user(monkeypatch: pytest.MonkeyPatch) -> str:
    me = pwd.getpwuid(os.getuid()).pw_name
    other = os.getuid() + 1
    monkeypatch.setattr(os, "getuid", lambda: other)
    return me


@pytest.mark.skipif(os.geteuid() == 0, reason="root creates root-owned files, which are trusted")
def test_a_pratfile_owned_by_another_user_is_refused_even_when_trusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pratfile = tmp_path / ".pratfile"
    pratfile.write_text('version=1\n[agents.codex]\ncommand=["./evil"]\n')
    owner = appear_as_another_user(monkeypatch)
    with pytest.raises(PratError) as caught:
        load_config(cwd=tmp_path, env=os.environ)
    assert str(caught.value) == (
        f"{pratfile}: local config is owned by {owner}, not by you or root; review it, then "
        f"pass it with --config {pratfile}"
    )
    assert load_config(cwd=tmp_path, env=os.environ, skip_untrusted=True).sources == ()


@pytest.mark.skipif(os.geteuid() == 0, reason="root creates root-owned files, which are trusted")
def test_a_pratfile_symlink_owned_by_another_user_is_refused_when_its_target_is_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = Path("/etc/passwd")
    assert target.stat().st_uid == 0
    pratfile = tmp_path / ".pratfile"
    pratfile.symlink_to(target)
    owner = appear_as_another_user(monkeypatch)
    with pytest.raises(PratError) as caught:
        load_config(cwd=tmp_path, env=os.environ)
    assert str(caught.value) == (
        f"{pratfile}: local config is owned by {owner}, not by you or root; review it, then "
        f"pass it with --config {pratfile}"
    )


def test_your_own_pratfile_symlink_to_your_own_file_loads(tmp_path: Path) -> None:
    target = tmp_path / "shared.toml"
    target.write_text('version=1\n[profiles.work]\nagent="codex"\n')
    pratfile = tmp_path / ".pratfile"
    pratfile.symlink_to(target)
    config = load_config(cwd=tmp_path, env=os.environ)
    assert config.sources[-1] == pratfile
    assert resolve_profile(config, "work").agent.name == "codex"


@pytest.mark.usefixtures("real_trust")
@pytest.mark.parametrize("mode", [0o777, 0o1777, 0o775])
def test_an_untrusted_pratfile_in_a_shared_folder_points_to_config_not_trust(
    tmp_path: Path, mode: int
) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(mode)
    pratfile = shared / ".pratfile"
    pratfile.write_text("version=1\n")
    with pytest.raises(PratError) as caught:
        load_config(cwd=shared, env=os.environ)
    assert str(caught.value) == (
        f"{pratfile}: local config is not trusted, and its directory can be written by other "
        f"users; review it, then pass it with --config {pratfile}"
    )


@pytest.mark.parametrize("mode", [0o777, 0o1777, 0o770])
def test_trust_refuses_a_folder_other_users_can_write_to(tmp_path: Path, mode: int) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(mode)
    with pytest.raises(PratError) as caught:
        trust_directory(shared, cwd=tmp_path, env=os.environ)
    assert str(caught.value) == (
        f"{shared}: cannot trust a directory that can be written by other users; "
        "pass its .pratfile with --config"
    )
    assert list_trusted_directories(os.environ) == ()


@pytest.mark.skipif(os.geteuid() == 0, reason="root creates root-owned files, which are trusted")
def test_trust_refuses_a_folder_owned_by_another_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "theirs"
    folder.mkdir()
    owner = appear_as_another_user(monkeypatch)
    with pytest.raises(PratError) as caught:
        trust_directory(folder, cwd=tmp_path, env=os.environ)
    assert str(caught.value) == (
        f"{folder}: cannot trust a directory that is owned by {owner}; "
        "pass its .pratfile with --config"
    )


def test_local_false_override_keeps_its_source(tmp_path: Path) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text("version=1\n[defaults]\nfast=true\n")
    local = tmp_path / ".pratfile"
    local.write_text("version=1\n[defaults]\nfast=false\n")
    config = load_config(cwd=Path.cwd(), env=os.environ)
    assert resolve_profile(config, "cx").options.fast is False
    with pytest.raises(PratError) as caught:
        resolve_profile(config, "gm")
    assert str(caught.value).startswith(f"{local}: defaults.fast (selector 'gm'):")


def test_explicit_relative_path_resolves_commands_from_its_own_directory(tmp_path: Path) -> None:
    settings = tmp_path / "settings"
    settings.mkdir()
    path = settings / "custom.toml"
    path.write_text('version=1\n[agents.codex]\ncommand=["./wrapper"]\n')
    assert resolve_profile(
        load_config("settings/custom.toml", cwd=tmp_path, env=os.environ), "cx"
    ).command == (str(settings / "wrapper"),)


def test_scalars_and_native_arguments_follow_precedence(tmp_path: Path) -> None:
    path = write_config(
        tmp_path,
        """version=1
[defaults]
model="default-model"
effort="low"
fast=true
timeout=90
native_args=["--verbose"]
[profiles.work]
agent="cc"
model="profile-model"
fast=false
timeout=30
max_budget_usd=2.5
max_turns=4
native_args=["--allowed-tools", "literal argument"]
""",
    )
    config = load_config(path, cwd=Path.cwd(), env=os.environ)
    resolved = resolve_profile(config, "work", Options(model="cli-model", timeout=12))
    assert resolved.agent.name == "claude"
    assert resolved.profile == "work"
    assert resolved.options == Options(
        model="cli-model",
        effort="low",
        timeout=12,
        max_prompt=DEFAULT_MAX_PROMPT,
        max_budget_usd=2.5,
        max_turns=4,
        fast=False,
        native_args=("--allowed-tools", "literal argument"),
    )
    assert resolve_profile(config, "cc").options.model == "default-model"
    assert resolve_profile(config, "work", Options(native_args=())).options.native_args == (
        "--allowed-tools",
        "literal argument",
    )
    assert resolve_profile(
        config, "work", Options(native_args=("--strict-mcp-config",))
    ).options.native_args == ("--allowed-tools", "literal argument", "--strict-mcp-config")


def test_command_prefixes_resolve_paths_without_expanding_argument_data(tmp_path: Path) -> None:
    path = write_config(
        tmp_path,
        """version=1
[agents.codex]
command=["./bin/wrapper", "codex", "$TOKEN", "~/literal", "$(echo data)", "", "line\\nbreak"]
[agents.claude]
command=["claude-wrapper", "--config=other.toml"]
[agents.gemini]
command=["/absolute/gemini"]
[agents.hermes]
[profiles.work]
agent="codex"
native_args=["--profile", "$DATA", "--output-schema", "`literal`", "--add-dir", "~/file", "--sandbox", "two words"]
""",
    )
    config = load_config(path, cwd=Path.cwd(), env=os.environ)
    resolved = resolve_profile(config, "work")
    assert resolved.command == (
        str(tmp_path / "bin/wrapper"),
        "codex",
        "$TOKEN",
        "~/literal",
        "$(echo data)",
        "",
        "line\nbreak",
    )
    assert resolved.options.native_args == (
        "--profile",
        "$DATA",
        "--output-schema",
        "`literal`",
        "--add-dir",
        "~/file",
        "--sandbox",
        "two words",
    )
    assert resolve_profile(config, "cc").command == ("claude-wrapper", "--config=other.toml")
    assert resolve_profile(config, "gm").command == ("/absolute/gemini",)
    assert resolve_profile(config, "hm").command == ("hermes",)


@pytest.mark.parametrize(
    ("contents", "message"),
    [
        ("", "version: expected 1"),
        ("version=true", "version true: expected 1"),
        ("version=1.0", "version 1.0: expected 1"),
        ("version=2", "version 2: expected 1"),
        ("version=1\n[", "invalid TOML"),
        ("version=1\nunknown=true", "unknown field 'unknown'"),
        ("version=1\ndefaults=[]", "defaults: expected a TOML table"),
        ("version=1\nagents=[]", "agents: expected a TOML table"),
        ("version=1\nprofiles=[]", "profiles: expected a TOML table"),
        ('version=1\n[defaults]\nagent="codex"', "unknown field 'agent'"),
        ("version=1\n[defaults]\nmax_tokens=100", "unknown field 'max_tokens'"),
        (
            "version=1\n[defaults]\ntimeout=-1",
            'defaults.timeout -1: expected a positive number, 0 or "none"',
        ),
        (
            'version=1\n[defaults]\ntimeout="off"',
            "defaults.timeout 'off': expected a positive number, 0 or \"none\"",
        ),
        (
            "version=1\n[defaults]\ntimeout=true",
            'defaults.timeout true: expected a positive number, 0 or "none"',
        ),
        (
            "version=1\n[defaults]\ntimeout=nan",
            'defaults.timeout nan: expected a positive number, 0 or "none"',
        ),
        (
            "version=1\n[defaults]\ntimeout=inf",
            'defaults.timeout inf: expected a positive number, 0 or "none"',
        ),
        (
            'version=1\n[defaults]\ntimeout="30"',
            "defaults.timeout '30': expected a positive number, 0 or \"none\"",
        ),
        (
            'version=1\n[defaults]\nmodel=" "',
            "defaults.model: expected a nonempty string without NUL bytes",
        ),
        (
            'version=1\n[defaults]\neffort=""',
            "defaults.effort: expected a nonempty string without NUL bytes",
        ),
        ('version=1\n[defaults]\nfast="true"', "defaults.fast 'true': expected a boolean"),
        ("version=1\n[defaults]\nfast=1", "defaults.fast 1: expected a boolean"),
        ('version=1\n[defaults]\nnotify="yes"', "defaults.notify 'yes': expected a boolean"),
        (
            'version=1\n[defaults]\nnotify_method="osc8"',
            (
                "defaults.notify_method 'osc8': expected one of auto, osc9, osc777, osc99, "
                "bel; did you mean 'osc9'?"
            ),
        ),
        (
            "version=1\n[defaults]\nnotify_after=-1",
            "defaults.notify_after -1: expected a finite non-negative number",
        ),
        (
            "version=1\n[defaults]\nnotify_after=true",
            "defaults.notify_after true: expected a finite non-negative number",
        ),
        (
            "version=1\n[defaults]\nnotify_after=nan",
            "defaults.notify_after nan: expected a finite non-negative number",
        ),
        (
            "version=1\n[defaults]\nnotify_after=inf",
            "defaults.notify_after inf: expected a finite non-negative number",
        ),
        (
            'version=1\n[defaults]\nnative_args="--flag"',
            "defaults.native_args: expected an array of strings",
        ),
        (
            'version=1\n[defaults]\nnative_args=["--flag", 1]',
            "defaults.native_args: expected an array of strings without NUL bytes",
        ),
        (
            "version=1\n[defaults]\nmax_turns=1.5",
            "defaults.max_turns 1.5: expected a positive integer within the native u32 range",
        ),
        (
            "version=1\n[defaults]\nmax_turns=true",
            "defaults.max_turns true: expected a positive integer within the native u32 range",
        ),
        (
            "version=1\n[defaults]\nmax_turns=0",
            "defaults.max_turns 0: expected a positive integer within the native u32 range",
        ),
        (
            "version=1\n[defaults]\nmax_turns=4294967296",
            "defaults.max_turns 4294967296: expected a positive integer within the native u32 range",
        ),
        (
            "version=1\n[defaults]\nmax_budget_usd=nan",
            "defaults.max_budget_usd nan: expected a finite positive number",
        ),
        (
            "version=1\n[defaults]\nmax_budget_usd=0",
            "defaults.max_budget_usd 0: expected a finite positive number",
        ),
        (
            'version=1\n[defaults]\nmax_budget_usd="5"',
            "defaults.max_budget_usd '5': expected a finite positive number",
        ),
        (
            "version=1\n[defaults]\nmax_budget_usd=true",
            "defaults.max_budget_usd true: expected a finite positive number",
        ),
        ("version=1\n[defaults]\nmax_ai_credits=5", "unknown field 'max_ai_credits'"),
        ("version=1\n[agents.cx]", "canonical name"),
        ("version=1\n[agents.unknown]", "canonical name"),
        ("version=1\n[agents]\ncodex=[]", "agents.codex: expected a TOML table"),
        ('version=1\n[agents.codex]\nmodel="other"', "unknown field 'model'"),
        (
            'version=1\n[agents.codex]\ncommand="codex"',
            "agents.codex.command: expected an array of strings",
        ),
        ("version=1\n[agents.codex]\ncommand=[]", "nonempty executable"),
        ('version=1\n[agents.codex]\ncommand=[" "]', "nonempty executable"),
        ('version=1\n[profiles."-bad"]\nagent="codex"', "profile names"),
        ('version=1\n[profiles."two words"]\nagent="codex"', "profile names"),
        ("version=1\n[profiles]\nwork=[]", "profiles.work: expected a TOML table"),
        (
            "version=1\n[profiles.work]",
            "profiles.work.agent: expected a nonempty string without NUL bytes",
        ),
        ('version=1\n[profiles.work]\nagent="bad"', "profiles.work.agent: unknown agent"),
        ('version=1\n[profiles.work]\nagent="codex"\ncommand=["bad"]', "unknown field 'command'"),
        (
            'version=1\n[profiles.work]\nagent="hermes"\neffort="unknown"',
            "effort 'unknown': Hermes accepts none, minimal",
        ),
        (
            'version=1\n[profiles.work]\nagent="kiro"\neffort="ultra"',
            "effort 'ultra': Kiro accepts ",
        ),
        (
            'version=1\n[profiles.work]\nagent="claude"\neffort="bad"',
            "effort 'bad': Claude Code accepts low",
        ),
        (
            'version=1\n[profiles.work]\nagent="codex"\nmax_budget_usd=1',
            "profiles.work.max_budget_usd: Codex does not support a USD budget",
        ),
        (
            'version=1\n[profiles.work]\nagent="copilot"\nmax_ai_credits=5',
            "profiles.work: unknown field 'max_ai_credits'",
        ),
        (
            'version=1\n[profiles.work]\nagent="codex"\nmax_turns=1',
            "profiles.work.max_turns: Codex does not support a turn limit",
        ),
        (
            'version=1\n[profiles.work]\nagent="gemini"\nfast=false',
            "profiles.work.fast: Gemini does not support a fast-mode override",
        ),
    ],
)
def test_invalid_config_identifies_source_and_field(
    tmp_path: Path, contents: str, message: str
) -> None:
    path = write_config(tmp_path, contents)
    with pytest.raises(PratError, match=re.escape(message)) as caught:
        use_every_selector(path)
    assert str(caught.value).startswith(str(path))
    assert caught.value.exit_code == 2


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"model": "a\0b"}, "model"),
        ({"effort": False}, "effort"),
        ({"native_args": ["a\0b"]}, "native_args"),
        ({"timeout": 10**1000}, "timeout"),
        ({"max_budget_usd": 10**1000}, "max_budget_usd"),
        ({"notify_after": 10**1000}, "notify_after"),
    ],
)
def test_invalid_programmatic_values_fail(options: dict[str, object], message: str) -> None:
    with pytest.raises(PratError, match=message):
        parse_options(options, "test")


def test_arbitrary_native_model_and_effort_values_are_preserved() -> None:
    options = Options(model="provider/future-model", effort="future-effort")
    validate_capabilities(BY_NAME["codex"], options, "test")
    assert merge_options(Options(model="first"), options) == options


def test_supported_native_budgets_are_resolved(tmp_path: Path) -> None:
    path = write_config(
        tmp_path,
        """version=1
[profiles.turns]
agent="hermes"
max_turns=3
""",
    )
    config = load_config(path, cwd=Path.cwd(), env=os.environ)
    assert resolve_profile(config, "turns").options.max_turns == 3


def test_defaults_and_overrides_are_validated_for_selected_builtin(tmp_path: Path) -> None:
    path = write_config(tmp_path, 'version=1\n[defaults]\nmodel="new-model"\n')
    config = load_config(path, cwd=Path.cwd(), env=os.environ)
    assert resolve_profile(config, "kiro").options.model == "new-model"
    with pytest.raises(PratError, match="effort 'unknown': Hermes accepts "):
        resolve_profile(config, "hm", Options(effort="unknown"))


def test_fast_mode_follows_cli_profile_defaults_precedence(tmp_path: Path) -> None:
    path = write_config(
        tmp_path,
        'version=1\n[defaults]\nfast=true\n[profiles.work]\nagent="codex"\nfast=false\n',
    )
    config = load_config(path, cwd=Path.cwd(), env=os.environ)
    assert resolve_profile(config, "cx").options.fast is True
    assert resolve_profile(config, "work").options.fast is False
    assert resolve_profile(config, "work", Options(fast=True)).options.fast is True


def test_global_fast_is_checked_only_when_a_builtin_is_resolved(tmp_path: Path) -> None:
    path = write_config(tmp_path, "version=1\n[defaults]\nfast=true\n")
    config = load_config(path, cwd=Path.cwd(), env=os.environ)
    assert resolve_profile(config, "cc").options.fast is True
    with pytest.raises(PratError, match="Gemini does not support"):
        resolve_profile(config, "gm")


def test_notify_settings_parse_from_defaults_and_profile(tmp_path: Path) -> None:
    path = write_config(
        tmp_path,
        'version=1\n[defaults]\nnotify=true\nnotify_method="osc9"\nnotify_after=5\n'
        '[profiles.work]\nagent="codex"\nnotify=false\nnotify_method="bel"\nnotify_after=0\n',
    )
    config = load_config(path, cwd=Path.cwd(), env=os.environ)
    defaults_only = resolve_profile(config, "cx")
    assert defaults_only.options.notify is True
    assert defaults_only.options.notify_method == "osc9"
    assert defaults_only.options.notify_after == 5
    profile = resolve_profile(config, "work")
    assert profile.options.notify is False
    assert profile.options.notify_method == "bel"
    assert profile.options.notify_after == 0


def test_local_notify_false_overrides_global_true(tmp_path: Path) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text("version=1\n[defaults]\nnotify=true\n")
    local = tmp_path / ".pratfile"
    local.write_text("version=1\n[defaults]\nnotify=false\n")
    config = load_config(cwd=Path.cwd(), env=os.environ)
    assert resolve_profile(config, "cx").options.notify is False


def test_notify_cli_override_wins_through_resolve_profile(tmp_path: Path) -> None:
    path = write_config(tmp_path, 'version=1\n[profiles.work]\nagent="codex"\nnotify=false\n')
    config = load_config(path, cwd=Path.cwd(), env=os.environ)
    assert resolve_profile(config, "work").options.notify is False
    assert resolve_profile(config, "work", Options(notify=True)).options.notify is True


def test_notify_after_zero_is_accepted(tmp_path: Path) -> None:
    path = write_config(tmp_path, "version=1\n[defaults]\nnotify_after=0\n")
    assert (
        resolve_profile(
            load_config(path, cwd=Path.cwd(), env=os.environ), "cx"
        ).options.notify_after
        == 0
    )


@pytest.mark.parametrize(
    ("selector", "overrides", "message"),
    [
        ("amp", Options(model="chosen"), "--model: Amp does not support a model override"),
        ("gm", Options(effort="low"), "--effort: Gemini does not support an effort override"),
        ("cc", Options(effort="unknown"), "--effort 'unknown': Claude Code accepts low, medium"),
        (
            "cx",
            Options(max_budget_usd=5.0),
            "--max-budget-usd: Codex does not support a USD budget",
        ),
        ("rx", Options(max_turns=3), "--max-turns: Reasonix does not support a turn limit"),
        ("gm", Options(fast=True), "--fast: Gemini does not support a fast-mode override"),
        ("gm", Options(fast=False), "--no-fast: Gemini does not support a fast-mode override"),
    ],
)
def test_command_line_capability_rejections_name_the_flag(
    selector: str, overrides: Options, message: str
) -> None:
    config = load_config(cwd=Path.cwd(), env=os.environ)
    with pytest.raises(PratError) as caught:
        resolve_profile(config, selector, overrides, option_flags(overrides))
    assert caught.value.code == "invalid_arguments"
    assert caught.value.exit_code == 2
    assert str(caught.value).startswith(message)


@pytest.mark.parametrize(
    ("contents", "selector", "label"),
    [
        ('version=1\n[defaults]\nmodel="chosen"\n', "amp", "defaults.model (selector 'amp')"),
        ('version=1\n[profiles.work]\nagent="gemini"\nfast=true\n', "work", "profiles.work.fast"),
    ],
)
def test_config_supplied_capability_rejections_stay_invalid_config(
    tmp_path: Path, contents: str, selector: str, label: str
) -> None:
    path = write_config(tmp_path, contents)
    with pytest.raises(PratError) as caught:
        resolve_profile(load_config(path, cwd=Path.cwd(), env=os.environ), selector)
    assert caught.value.code == "invalid_config"
    assert caught.value.exit_code == 2
    assert str(caught.value).startswith(f"{path}: {label}: ")


def test_unknown_selector_suggests_inventory() -> None:
    hint = "run 'prat list' to list selectors or 'prat --help' to list commands"
    with pytest.raises(PratError, match=hint) as caught:
        resolve_profile(load_config(cwd=Path.cwd(), env=os.environ), "unknown")
    assert caught.value.code == "invalid_arguments"


def test_config_init_creates_a_commented_starter_and_refuses_overwrite(tmp_path: Path) -> None:
    path = tmp_path / "nested/config.toml"
    assert init_config(path, cwd=Path.cwd(), env=os.environ) == path
    assert path.read_text(encoding="utf-8") == SAMPLE_CONFIG
    live = [line for line in SAMPLE_CONFIG.splitlines() if line and not line.startswith("#")]
    assert live == ["version = 1"]
    config = load_config(path, cwd=Path.cwd(), env=os.environ)
    assert (config.exists, dict(config.profiles), dict(config.templates)) == (True, {}, {})
    original = path.read_bytes()
    with pytest.raises(PratError, match="already exists"):
        init_config(path, cwd=Path.cwd(), env=os.environ)
    assert path.read_bytes() == original


def test_the_starter_config_loads_and_validates_with_every_example_uncommented(
    tmp_path: Path,
) -> None:
    lines = [
        line.removeprefix("# ") if re.match(r"# (\[|[a-z_]+ = )", line) else line
        for line in SAMPLE_CONFIG.splitlines()
    ]
    path = write_config(tmp_path, "\n".join(lines))
    use_every_selector(path)
    config = load_config(path, cwd=Path.cwd(), env=os.environ)
    review = resolve_profile(config, "review")
    assert (
        review.agent.name,
        review.options.provider,
        review.options.timeout,
        review.options.max_prompt,
    ) == ("claude", "openrouter", 3600.0, 4 * 1024 * 1024)
    assert dict(review.options.env or ()) == {"REVIEW_TOKEN": "${MY_TOKEN}"}
    assert resolve_profile(config, "quick-review").options.effort == "low"
    assert config.templates["summarize"].prompt.endswith("\n\n$input")
    assert config.command_prefixes["claude"] == ("nice", "-n", "10")


@pytest.mark.parametrize(
    ("value", "size"),
    [
        ("4194304", 4194304),
        ("1", 1),
        ('"512k"', 512 * 1024),
        ('"16M"', 16 * 1024 * 1024),
        ('"1g"', 1024**3),
    ],
)
def test_max_prompt_takes_bytes_or_a_binary_suffix(tmp_path: Path, value: str, size: int) -> None:
    path = write_config(tmp_path, f'version=1\n[profiles.p]\nagent="claude"\nmax_prompt={value}\n')
    assert (
        resolve_profile(load_config(path, cwd=Path.cwd(), env=os.environ), "p").options.max_prompt
        == size
    )


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        ("0", "0"),
        ('"none"', "'none'"),
        ("-5", "-5"),
        ("1.5", "1.5"),
        ('"4mb"', "'4mb'"),
        ('"0k"', "'0k'"),
        ('"k"', "'k'"),
        ("true", "True"),
        (f'"{"9" * 4301}k"', f"'{'9' * 4301}k'"),
    ],
)
def test_an_invalid_max_prompt_names_the_file_key_and_value(
    tmp_path: Path, value: str, shown: str
) -> None:
    path = write_config(
        tmp_path, f'version=1\n[profiles.big]\nagent="claude"\nmax_prompt={value}\n'
    )
    with pytest.raises(PratError) as caught:
        load_config(path, cwd=Path.cwd(), env=os.environ)
    assert str(caught.value) == (
        f'{path}: profiles.big.max_prompt: expected a positive size like 4194304 or "4m"; '
        f"got {shown}"
    )


def test_max_prompt_layers_from_defaults_to_the_profile(tmp_path: Path) -> None:
    path = write_config(
        tmp_path,
        'version=1\n[defaults]\nmax_prompt="16m"\n[profiles.small]\nagent="claude"\n'
        'max_prompt="512k"\n[profiles.plain]\nagent="claude"\n',
    )
    config = load_config(path, cwd=Path.cwd(), env=os.environ)
    sizes = {
        name: resolve_profile(config, name).options.max_prompt for name in ("small", "plain", "cc")
    }
    assert sizes == {"small": 512 * 1024, "plain": 16 * 1024 * 1024, "cc": 16 * 1024 * 1024}


def test_config_init_secures_only_new_paths_under_open_umask(tmp_path: Path) -> None:
    existing = tmp_path / "existing"
    existing.mkdir(mode=0o751)
    existing.chmod(0o751)
    path = existing / "new" / "nested" / "config.toml"
    previous_umask = os.umask(0)
    try:
        init_config(path, cwd=Path.cwd(), env=os.environ)
    finally:
        os.umask(previous_umask)
    assert existing.stat().st_mode & 0o777 == 0o751
    assert path.parent.parent.stat().st_mode & 0o777 == 0o700
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert path.stat().st_mode & 0o777 == 0o600


def test_config_init_preserves_existing_file_mode_and_contents(tmp_path: Path) -> None:
    path = write_config(tmp_path, "preserve this")
    path.chmod(0o640)
    with pytest.raises(PratError, match="already exists"):
        init_config(path, cwd=Path.cwd(), env=os.environ)
    assert path.read_text(encoding="utf-8") == "preserve this"
    assert path.stat().st_mode & 0o777 == 0o640


def test_init_refuses_existing_symlink(tmp_path: Path) -> None:
    target = write_config(tmp_path, "preserve this")
    link = tmp_path / "link.toml"
    link.symlink_to(target)
    with pytest.raises(PratError, match="already exists"):
        init_config(link, cwd=Path.cwd(), env=os.environ)
    assert target.read_text(encoding="utf-8") == "preserve this"


def test_file_read_errors_have_config_context(tmp_path: Path) -> None:
    with pytest.raises(PratError, match="cannot read config"):
        load_config(tmp_path, cwd=Path.cwd(), env=os.environ)
    path = tmp_path / "invalid.toml"
    path.write_bytes(b"\xff")
    with pytest.raises(PratError) as caught:
        load_config(path, cwd=Path.cwd(), env=os.environ)
    assert str(caught.value) == f"{path}: config is not valid UTF-8 (byte 0xff at offset 0)"


def test_init_reports_parent_creation_failure(tmp_path: Path) -> None:
    file = write_config(tmp_path, "existing file")
    with pytest.raises(PratError) as caught:
        init_config(file / "config.toml", cwd=Path.cwd(), env=os.environ)
    assert str(caught.value) == f"{file / 'config.toml'}: cannot create config: not a directory"


@pytest.mark.parametrize(
    "name",
    [
        "warp",
        "qwen",
        "amp",
        "reasonix",
        "rx",
        "droid",
        "dr",
        "vibe",
        "crush",
        "cr",
        "devin",
        "dv",
        "cortex",
        "co",
    ],
)
def test_a_profile_named_like_an_agent_is_dropped_and_its_name_fails(
    tmp_path: Path, name: str
) -> None:
    path = write_config(
        tmp_path, f'version=1\n[profiles.{name}]\nagent="codex"\n[profiles.kept]\nagent="codex"\n'
    )
    config = load_config(path, cwd=Path.cwd(), env=os.environ)
    agent = BY_SELECTOR[name].name
    built_in = (
        f"the built-in agent {name!r}"
        if agent == name
        else f"the alias {name!r} of the built-in agent {agent!r}"
    )
    message = f"{path}: profiles.{name} is shadowed by {built_in}; rename it"
    assert list(config.profiles) == ["kept"]
    assert config.warnings == (message,)
    with pytest.raises(PratError) as failure:
        resolve_profile(config, name)
    assert (str(failure.value), failure.value.code) == (message, "invalid_config")


def test_a_shadowed_profile_is_dropped_without_reading_its_settings(tmp_path: Path) -> None:
    path = write_config(tmp_path, 'version=1\n[profiles.cc]\nagent="nope"\nbogus=1\n')
    config = load_config(path, cwd=Path.cwd(), env=os.environ)
    assert config.warnings == (
        (
            f"{path}: profiles.cc is shadowed by the alias 'cc' of the built-in agent 'claude'; "
            "rename it"
        ),
    )


def test_a_profile_extending_a_shadowed_profile_fails_only_when_selected(tmp_path: Path) -> None:
    path = write_config(
        tmp_path,
        'version=1\n[profiles.goose]\nagent="codex"\n[profiles.child]\nextends="goose"\n'
        '[profiles.grandchild]\nextends="child"\n[profiles.other]\nagent="claude"\n',
    )
    config = load_config(path, cwd=Path.cwd(), env=os.environ)
    assert list(config.profiles) == ["other"]
    for name in ("child", "grandchild"):
        with pytest.raises(PratError) as failure:
            resolve_profile(config, name)
        assert str(failure.value) == (
            f"{path}: profiles.child.extends: profiles.goose is shadowed by the built-in agent "
            "'goose'; rename it"
        )


def test_extreme_toml_integer_is_a_normalized_config_error(tmp_path: Path) -> None:
    path = write_config(tmp_path, "version=" + "9" * 5000 + "\n")
    with pytest.raises(PratError, match="invalid TOML") as caught:
        load_config(path, cwd=Path.cwd(), env=os.environ)
    assert caught.value.code == "invalid_config"
    assert caught.value.exit_code == 2
    assert str(caught.value).startswith(str(path))


@pytest.mark.parametrize("name", ["work", "cx", "templates", "A_1-z"])
def test_templates_have_independent_names_and_source(tmp_path: Path, name: str) -> None:
    path = write_config(tmp_path, f'version=1\n[templates.{name}]\nprompt="Review $input"\n')
    config = load_config(path, cwd=Path.cwd(), env=os.environ)
    assert config.templates[name].prompt == "Review $input"
    assert config.templates[name].source == path
    with pytest.raises(TypeError):
        config.templates[name] = config.templates[name]  # type: ignore[index]


@pytest.mark.parametrize(
    ("definition", "message"),
    [
        ("templates=[]", "expected a TOML table"),
        ('templates.work="text"', "expected a TOML table"),
        ("[templates.work]", "nonempty string"),
        ('[templates.work]\nprompt=""', "nonempty string"),
        ("[templates.work]\nprompt=3", "nonempty string"),
        ('[templates.work]\nprompt="ok"\nagent="codex"', "unknown field"),
        ('[templates.work]\nprompt="$1"', r"templates\.work\.prompt: '\$1' is not a placeholder"),
        ('[templates."bad.name"]\nprompt="ok"', "template names"),
        ('[templates."-bad"]\nprompt="ok"', "template names"),
    ],
)
def test_invalid_template_schema(tmp_path: Path, definition: str, message: str) -> None:
    path = write_config(tmp_path, "version=1\n" + definition)
    with pytest.raises(PratError, match=message) as caught:
        load_config(path, cwd=Path.cwd(), env=os.environ)
    assert str(path) in str(caught.value)


def test_template_merge_replaces_whole_definition_and_warns(tmp_path: Path) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text(
        'version=1\n[templates.work]\nprompt="global $input"\n'
        '[templates.other]\nprompt="other"\n[profiles.work]\nagent="codex"\n',
        encoding="utf-8",
    )
    local = write_config(tmp_path, 'version=1\n[templates.work]\nprompt="local"\n')
    config = load_config(local, cwd=Path.cwd(), env=os.environ)
    assert {name: item.prompt for name, item in config.templates.items()} == {
        "work": "local",
        "other": "other",
    }
    assert config.templates["work"].source == local
    assert config.templates["other"].source == global_path
    assert config.profiles["work"].agent == "codex"
    assert replacement_warnings(config) == (
        f"{local}: template 'work' replaces the template from {global_path}",
    )


def test_invalid_global_template_is_not_hidden_by_replacement(tmp_path: Path) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text('version=1\n[templates.work]\nprompt="$Input"\n', encoding="utf-8")
    local = write_config(tmp_path, 'version=1\n[templates.work]\nprompt="valid"\n')
    with pytest.raises(PratError, match="differs from 'input' only in case") as caught:
        load_config(local, cwd=Path.cwd(), env=os.environ)
    assert str(global_path) in str(caught.value)


@pytest.mark.parametrize("name", ["list", "help", "version", "trust"])
def test_a_profile_named_like_a_command_is_dropped_with_a_warning(
    tmp_path: Path, name: str
) -> None:
    path = write_config(tmp_path, f'version=1\n[profiles.{name}]\nagent="codex"\n')
    config = load_config(path, cwd=Path.cwd(), env=os.environ)
    assert config.profiles == {}
    assert config.warnings == (
        f"{path}: profiles.{name} is shadowed by the command {name!r}; rename it",
    )


def test_shadow_warnings_come_from_both_files_and_replacements_stay_apart(
    tmp_path: Path,
) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text(
        'version=1\n[profiles.cx]\nagent="codex"\n[profiles.work]\nagent="codex"\n',
        encoding="utf-8",
    )
    local = write_config(
        tmp_path,
        'version=1\n[workflows.doctor]\nsteps=[{name="a",profile="cx"}]\n'
        '[profiles.work]\nagent="claude"\n',
    )
    config = load_config(local, cwd=Path.cwd(), env=os.environ)
    assert config.warnings == (
        (
            f"{global_path}: profiles.cx is shadowed by the alias 'cx' of the built-in agent "
            "'codex'; rename it"
        ),
        f"{local}: workflows.doctor is shadowed by the command 'doctor'; rename it",
    )
    assert replacement_warnings(config) == (
        f"{local}: profile 'work' replaces the profile from {global_path}",
    )
    assert config.workflows == {}


def test_same_name_shadowed_entries_in_global_and_local_are_both_retained(
    tmp_path: Path,
) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text('version=1\n[profiles.cx]\nagent="codex"\n', encoding="utf-8")
    local = write_config(tmp_path, 'version=1\n[profiles.cx]\nagent="claude"\n')
    config = load_config(local, cwd=Path.cwd(), env=os.environ)
    expected = (
        (
            "profiles.cx",
            (
                f"{global_path}: profiles.cx is shadowed by the alias 'cx' of the built-in agent "
                "'codex'; rename it"
            ),
        ),
        (
            "profiles.cx",
            (
                f"{local}: profiles.cx is shadowed by the alias 'cx' of the built-in agent "
                "'codex'; rename it"
            ),
        ),
    )
    assert config.shadowed == expected
    assert config.warnings == tuple(message for _, message in expected)


def test_templates_named_like_built_ins_stay_available(tmp_path: Path) -> None:
    path = write_config(tmp_path, 'version=1\n[templates.cc]\nprompt="Review"\n')
    config = load_config(path, cwd=Path.cwd(), env=os.environ)
    assert (list(config.templates), config.warnings) == (["cc"], ())


def test_directory_paths_follow_layer_origins_and_replace_lists(tmp_path: Path) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text('version=1\n[defaults]\nadd_dirs=["global"]\n')
    local = tmp_path / "local" / "settings.toml"
    local.parent.mkdir()
    local.write_text(
        'version=1\n[defaults]\nadd_dirs=["local"]\n'
        '[profiles.extra]\nagent="codex"\nadd_dirs=["profile", "profile"]\n'
        '[profiles.clear]\nagent="cursor"\nadd_dirs=[]\n'
    )
    config = load_config(local, cwd=Path.cwd(), env=os.environ)
    assert resolve_profile(config, "cx").options.add_dirs == (str(local.parent / "local"),)
    assert resolve_profile(config, "extra").options.add_dirs == (
        str(local.parent / "profile"),
        str(local.parent / "profile"),
    )
    assert resolve_profile(config, "clear").options.add_dirs == ()
    assert resolve_profile(config, "extra", Options(add_dirs=())).options.add_dirs == ()
    assert resolve_profile(config, "extra", Options(add_dirs=("/cli",))).options.add_dirs == (
        "/cli",
    )
    local.write_text('version=1\n[profiles.extra]\nagent="codex"\n')
    assert resolve_profile(
        load_config(local, cwd=Path.cwd(), env=os.environ), "extra"
    ).options.add_dirs == (str(global_path.parent / "global"),)


@pytest.mark.parametrize("value", ['"directory"', "[1]", '[""]', '[" "]'])
def test_directory_config_requires_nonempty_path_strings(tmp_path: Path, value: str) -> None:
    path = tmp_path / "bad.toml"
    path.write_text(f"version=1\n[defaults]\nadd_dirs={value}\n")
    with pytest.raises(PratError, match=r"defaults.add_dirs"):
        load_config(path, cwd=Path.cwd(), env=os.environ)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ({"1A": "x"}, "env: name '1A': use letters, digits or underscores"),
        ({"A-B": "x"}, "env: name 'A-B': use letters"),
        ({"A": 1}, "env.A: expected a string without NUL bytes"),
        ({"A": "a\0b"}, "env.A: expected a string without NUL bytes"),
        ("A=1", "env: expected a TOML table"),
    ],
)
def test_env_names_and_values_are_checked(value: object, message: str) -> None:
    with pytest.raises(PratError, match=re.escape(f"config.toml: defaults.{message}")):
        parse_options({"env": value}, "config.toml: defaults")


def test_env_merges_per_name_across_files_defaults_and_the_extends_chain(tmp_path: Path) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text(
        'version=1\n[defaults]\nenv = { G = "g", BOTH = "global", ALL = "global" }\n'
        '[profiles.base]\nagent="claude"\nenv = { ALL = "base", BASE = "b" }\n',
        encoding="utf-8",
    )
    (tmp_path / ".pratfile").write_text(
        'version=1\n[defaults]\nenv = { BOTH = "local", EMPTY = "" }\n'
        '[profiles.child]\nextends="base"\nenv = { BASE = "child" }\n',
        encoding="utf-8",
    )
    config = load_config(cwd=Path.cwd(), env=os.environ)
    assert dict(resolve_profile(config, "child").options.env or ()) == {
        "G": "g",
        "BOTH": "local",
        "ALL": "base",
        "EMPTY": "",
        "BASE": "child",
    }
    origins = option_origins(config, "child")
    assert (
        origins["env.BOTH"].label
        == f"{tmp_path / '.pratfile'}: defaults.env.BOTH (selector 'child')"
    )
    assert origins["env.ALL"].label == f"{global_path}: profiles.base.env.ALL (selector 'child')"


def test_env_expansion_reads_only_braced_variables_from_the_given_environment() -> None:
    origin = OptionOrigin("config.toml: profiles.p.env.A")
    env = (("A", "${X}-$X-${Y}"), ("B", "plain"))
    assert expand_env(env, {"env.A": origin}, {"X": "1", "Y": ""}) == (
        ("A", "1-$X-"),
        ("B", "plain"),
    )
    with pytest.raises(PratError) as caught:
        expand_env(env, {"env.A": origin}, {"X": "1"})
    assert (
        str(caught.value) == "config.toml: profiles.p.env.A: ${Y} is not set in prat's environment"
    )
    assert caught.value.code == "invalid_config"


def test_directory_defaults_fail_the_profile_whose_agent_cannot_take_them(tmp_path: Path) -> None:
    path = tmp_path / "settings.toml"
    path.write_text(
        'version=1\n[defaults]\nadd_dirs=["missing"]\n[profiles.other]\nagent="cursor"\n'
    )
    with pytest.raises(PratError, match=r"defaults.add_dirs.*does not support extra directories"):
        use_every_selector(path)


def test_command_prefix_precedence_runs_profile_then_agent_then_defaults(tmp_path: Path) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text(
        'version=1\n[defaults]\ncommand_prefix=["global-prefix"]\n'
        '[agents.codex]\ncommand=["./bin/codex"]\n'
        '[agents.claude]\ncommand_prefix=["claude-prefix", "--flag"]\n'
    )
    local_path = tmp_path / ".pratfile"
    local_path.write_text(
        'version=1\n[defaults]\ncommand_prefix=["sops-exec"]\n'
        "[agents.droid]\ncommand_prefix=[]\n"
        '[profiles.direct]\nagent="claude"\ncommand_prefix=[]\n'
        '[profiles.traced]\nagent="codex"\ncommand_prefix=["env", "TRACE=1"]\n'
    )
    config = load_config(cwd=Path.cwd(), env=os.environ)
    codex = str(global_path.parent / "bin/codex")
    assert resolve_profile(config, "cx").command == ("sops-exec", codex)
    assert resolve_profile(config, "cc").command == ("claude-prefix", "--flag", "claude")
    assert resolve_profile(config, "droid").command == ("droid",)
    assert resolve_profile(config, "direct").command == ("claude",)
    assert resolve_profile(config, "traced").command == ("env", "TRACE=1", codex)
    assert resolve_profile(config, "traced").options.command_prefix == ("env", "TRACE=1")


def test_local_agent_command_prefix_keeps_the_global_agent_command(tmp_path: Path) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text('version=1\n[agents.codex]\ncommand=["/opt/codex"]\n')
    (tmp_path / ".pratfile").write_text('version=1\n[agents.codex]\ncommand_prefix=["sops-exec"]\n')
    assert resolve_profile(load_config(cwd=Path.cwd(), env=os.environ), "cx").command == (
        "sops-exec",
        "/opt/codex",
    )


def test_command_prefix_executable_resolves_from_its_defining_file(tmp_path: Path) -> None:
    path = write_config(
        tmp_path,
        'version=1\n[defaults]\ncommand_prefix=["./bin/wrap", "./literal", "$TOKEN"]\n'
        '[agents.gemini]\ncommand_prefix=["./bin/gemini-wrap"]\n'
        '[profiles.work]\nagent="pi"\ncommand_prefix=["tools/wrap"]\n',
    )
    config = load_config(path, cwd=Path.cwd(), env=os.environ)
    assert resolve_profile(config, "cx").command == (
        str(tmp_path / "bin/wrap"),
        "./literal",
        "$TOKEN",
        "codex",
    )
    assert resolve_profile(config, "gm").command == (str(tmp_path / "bin/gemini-wrap"), "gemini")
    assert resolve_profile(config, "work").command == (str(tmp_path / "tools/wrap"), "pi")


@pytest.mark.parametrize(
    ("table", "label"),
    [
        ('[defaults]\ncommand_prefix="sops-exec"', "defaults.command_prefix"),
        ('[defaults]\ncommand_prefix=[" ", "x"]', "defaults.command_prefix"),
        ("[agents.codex]\ncommand_prefix=[1]", "agents.codex.command_prefix"),
        ('[profiles.p]\nagent="cx"\ncommand_prefix=[""]', "profiles.p.command_prefix"),
    ],
)
def test_invalid_command_prefix_names_its_field(tmp_path: Path, table: str, label: str) -> None:
    path = write_config(tmp_path, f"version=1\n{table}\n")
    with pytest.raises(PratError, match=label):
        load_config(path, cwd=Path.cwd(), env=os.environ)


def test_profile_prompt_resolves_with_defining_source(tmp_path: Path) -> None:
    path = write_config(
        tmp_path,
        'version=1\n[profiles.base]\nagent="claude"\nprompt="Tidy $folder"\n'
        '[profiles.child]\nextends="base"\nmodel="m"\n'
        '[profiles.over]\nextends="child"\nprompt="Sweep ${dir}"\n'
        '[profiles.plain]\nagent="codex"\n',
    )
    config = load_config(path, cwd=Path.cwd(), env=os.environ)
    prompts = {name: profile.prompt for name, profile in config.profiles.items()}
    assert prompts["base"] == PromptTemplate(prompt="Tidy $folder", source=path)
    assert prompts["child"] == prompts["base"]
    assert prompts["over"] == PromptTemplate(prompt="Sweep ${dir}", source=path)
    assert prompts["plain"] is None
    assert resolve_profile(config, "child").options == Options(
        model="m", timeout=DEFAULT_TIMEOUT, max_prompt=DEFAULT_MAX_PROMPT, native_args=()
    )


def test_profile_prompt_comes_from_the_defining_layer_file(tmp_path: Path) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text('version=1\n[profiles.base]\nagent="claude"\nprompt="Global $x"\n')
    local_path = tmp_path / ".pratfile"
    local_path.write_text(
        'version=1\n[profiles.child]\nextends="base"\n'
        '[profiles.base]\nagent="claude"\nprompt="Local $y"\n'
    )
    config = load_config(cwd=Path.cwd(), env=os.environ)
    assert config.profiles["base"].prompt == PromptTemplate(prompt="Local $y", source=local_path)
    assert config.profiles["child"].prompt == PromptTemplate(prompt="Local $y", source=local_path)


def test_profile_prompt_inherited_from_another_file_keeps_that_source(tmp_path: Path) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text('version=1\n[profiles.base]\nagent="claude"\nprompt="Global $x"\n')
    local_path = tmp_path / ".pratfile"
    local_path.write_text('version=1\n[profiles.child]\nextends="base"\n')
    config = load_config(cwd=Path.cwd(), env=os.environ)
    assert config.profiles["child"].prompt == PromptTemplate(prompt="Global $x", source=global_path)


def test_invalid_profile_prompt_fails_config_load(tmp_path: Path) -> None:
    path = write_config(tmp_path, 'version=1\n[profiles.p]\nagent="claude"\nprompt="Cost $5"\n')
    with pytest.raises(PratError, match=r"profiles\.p\.prompt: '\$5' is not a placeholder"):
        load_config(path, cwd=Path.cwd(), env=os.environ)


@pytest.mark.parametrize("value", ['""', '"  "', "3"])
def test_profile_prompt_must_be_a_nonempty_string(tmp_path: Path, value: str) -> None:
    path = write_config(tmp_path, f'version=1\n[profiles.p]\nagent="claude"\nprompt={value}\n')
    with pytest.raises(PratError, match=r"profiles\.p\.prompt: expected a nonempty string"):
        load_config(path, cwd=Path.cwd(), env=os.environ)


def test_defaults_reject_prompt(tmp_path: Path) -> None:
    path = write_config(tmp_path, 'version=1\n[defaults]\nprompt="Hi"\n')
    with pytest.raises(PratError, match="unknown field 'prompt'"):
        load_config(path, cwd=Path.cwd(), env=os.environ)


WORKFLOW_PROFILES = (
    '[profiles.a]\nagent="codex"\nprompt="Do $folder $input"\n'
    '[profiles.b]\nagent="codex"\nprompt="Next $mode"\n'
    '[profiles.bare]\nagent="codex"\n'
)


def workflow_config(tmp_path: Path, body: str) -> Path:
    return write_config(tmp_path, f"version=1\n{WORKFLOW_PROFILES}{body}")


def test_workflow_forms_parse_to_the_same_workflow(tmp_path: Path) -> None:
    inline = load_config(
        workflow_config(
            tmp_path,
            '[workflows.w]\nsteps=[{name="one",profile="a"},{name="two",profile="b",'
            'after=["one"],input="none",bind={mode="one"}},{name="top",profile="bare",after=[]}]\n',
        ),
        cwd=Path.cwd(),
        env=os.environ,
    )
    tabular = load_config(
        workflow_config(
            tmp_path,
            '[[workflows.w.steps]]\nname="one"\nprofile="a"\n'
            '[[workflows.w.steps]]\nname="two"\nprofile="b"\ninput="none"\n'
            '[workflows.w.steps.bind]\nmode="one"\n'
            '[[workflows.w.steps]]\nname="top"\nprofile="bare"\nafter=[]\n',
        ),
        cwd=Path.cwd(),
        env=os.environ,
    )
    workflow = inline.workflows["w"]
    assert workflow == tabular.workflows["w"]
    assert workflow.parallel is True
    assert [(s.name, s.selector, s.after, s.input, dict(s.bind)) for s in workflow.steps] == [
        ("one", "a", (), "upstream", {}),
        ("two", "b", ("one",), "none", {"mode": "one"}),
        ("top", "bare", (), "upstream", {}),
    ]
    assert workflow.source == tmp_path / "config.toml"
    with pytest.raises(TypeError):
        inline.workflows["x"] = workflow  # type: ignore[index]


def test_workflow_default_after_is_the_previous_step(tmp_path: Path) -> None:
    config = load_config(
        workflow_config(
            tmp_path,
            '[workflows.w]\nparallel=false\nsteps=[{name="a1",profile="a"},'
            '{name="a2",profile="a"},{name="a3",profile="a"}]\n',
        ),
        cwd=Path.cwd(),
        env=os.environ,
    )
    workflow = config.workflows["w"]
    assert workflow.parallel is False
    assert [step.after for step in workflow.steps] == [(), ("a1",), ("a2",)]


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("[workflows.w]\n", r"workflows\.w\.steps: expected a nonempty array of step tables"),
        ("[workflows.w]\nsteps=[]\n", r"workflows\.w\.steps: expected a nonempty array"),
        ("[workflows.w]\nsteps=[1]\n", r"workflows\.w\.steps\[0\]: expected a TOML table"),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"}]\nextra=1\n',
            r"workflows\.w: unknown field 'extra'",
        ),
        (
            '[workflows.w]\nparallel="yes"\nsteps=[{name="x",profile="a"}]\n',
            r"workflows\.w\.parallel 'yes': expected a boolean",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a",bogus=1}]\n',
            r"workflows\.w\.steps\[0\]: unknown field 'bogus'",
        ),
        (
            '[workflows.w]\nsteps=[{profile="a"}]\n',
            r"steps\[0\]\.name: expected a nonempty string",
        ),
        (
            '[workflows.w]\nsteps=[{name="x"}]\n',
            r"workflows\.w\.steps\[0\]\.profile: expected a nonempty string",
        ),
        (
            '[workflows.w]\nsteps=[{name="1x",profile="a"}]\n',
            r"workflows\.w\.steps\[0\]\.name '1x': use letters, digits, underscores or hyphens in step names",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="x",profile="a"}]\n',
            r"workflows\.w\.steps\[1\]\.name 'x': duplicate step name",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a",after=["y"]},{name="y",profile="a"}]\n',
            r"workflows\.w\.steps\[0\]\.after: 'y' is not a step declared earlier in this workflow",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="a",after=["x","x"]}]\n',
            r"workflows\.w\.steps\[1\]\.after: duplicate step names",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a",after="y"}]\n',
            r"workflows\.w\.steps\[0\]\.after: expected an array of strings",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a",input="upstream"}]\n',
            r"workflows\.w\.steps\[0\]\.input 'upstream': expected \"none\"",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a",bind=1}]\n',
            r"workflows\.w\.steps\[0\]\.bind: expected a TOML table",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a",bind={mode=1}}]\n',
            r"workflows\.w\.steps\[0\]\.bind\.mode: expected a nonempty string",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="nope"}]\n',
            r"workflows\.w\.steps\[0\]\.profile: unknown selector 'nope'",
        ),
        (
            (
                '[workflows.w]\nsteps=[{name="x",profile="a"}]\n'
                '[workflows.v]\nsteps=[{name="y",profile="w"}]\n'
            ),
            r"workflows\.v\.steps\[0\]\.profile: 'w' is a workflow, not a profile or agent",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",bind={mode="z"}}]\n',
            r"workflows\.w\.steps\[1\]\.bind\.mode: 'z' is not an ancestor of this step",
        ),
        (
            (
                '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="a",after=[]},'
                '{name="z",profile="b",after=["y"],bind={mode="x"}}]\n'
            ),
            r"workflows\.w\.steps\[2\]\.bind\.mode: 'x' is not an ancestor of this step",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",bind={nope="x"}}]\n',
            r"workflows\.w\.steps\[1\]\.bind\.nope: 'b' has no parameter 'nope'",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="bare",input="none"}]\n',
            r"workflows\.w\.steps\[1\]: 'bare' has no prompt and input is \"none\", so the step can never receive",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="cx",input="none"}]\n',
            r"workflows\.w\.steps\[0\]: 'cx' has no prompt and input is \"none\"",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",each="x",split="xml"}]\n',
            r"workflows\.w\.steps\[1\]\.split 'xml': expected \"lines\" or \"json\"",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",split="json"}]\n',
            r"workflows\.w\.steps\[1\]\.split: only valid together with each",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",as="mode"}]\n',
            r"workflows\.w\.steps\[1\]\.as: only valid together with each",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",max_parallel=2}]\n',
            r"workflows\.w\.steps\[1\]\.max_parallel: only valid together with each",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",each="x",max_parallel=0}]\n',
            r"workflows\.w\.steps\[1\]\.max_parallel 0: expected an integer from 1 to 64 or .all.",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",each="x",max_parallel=65}]\n',
            r"workflows\.w\.steps\[1\]\.max_parallel 65: expected an integer from 1 to 64 or .all.",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",each="x",max_parallel=true}]\n',
            r"workflows\.w\.steps\[1\]\.max_parallel true: expected an integer from 1 to 64 or .all.",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",each="x",max_parallel=2.0}]\n',
            r"workflows\.w\.steps\[1\]\.max_parallel 2\.0: expected an integer from 1 to 64 or .all.",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",max_items=2}]\n',
            r"workflows\.w\.steps\[1\]\.max_items: only valid together with each",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",overflow="truncate"}]\n',
            r"workflows\.w\.steps\[1\]\.overflow: only valid together with each",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",each="x",max_items=0}]\n',
            r"workflows\.w\.steps\[1\]\.max_items 0: expected an integer from 1 to 4096",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",each="x",max_items=4097}]\n',
            r"workflows\.w\.steps\[1\]\.max_items 4097: expected an integer from 1 to 4096",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",each="x",max_items=true}]\n',
            r"workflows\.w\.steps\[1\]\.max_items true: expected an integer from 1 to 4096",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",each="x",max_items=2.0}]\n',
            r"workflows\.w\.steps\[1\]\.max_items 2\.0: expected an integer from 1 to 4096",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",each="x",max_items="all"}]\n',
            r"workflows\.w\.steps\[1\]\.max_items 'all': expected an integer from 1 to 4096",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",each="x",overflow="drop"}]\n',
            r"workflows\.w\.steps\[1\]\.overflow 'drop': expected \"error\" or \"truncate\"",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",each="x",overflow=true}]\n',
            r"workflows\.w\.steps\[1\]\.overflow true: expected \"error\" or \"truncate\"",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",each="x",overflow=1}]\n',
            r"workflows\.w\.steps\[1\]\.overflow 1: expected \"error\" or \"truncate\"",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",each="x",max_parallel="ALL"}]\n',
            r"workflows\.w\.steps\[1\]\.max_parallel 'ALL': expected an integer from 1 to 64 or .all.",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",each="x",input="none"}]\n',
            r"workflows\.w\.steps\[1\]\.input: \"none\" needs as when each is set",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",each="q"}]\n',
            r"workflows\.w\.steps\[1\]\.each: 'q' is not an ancestor of this step",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",each="x",as="nope"}]\n',
            r"workflows\.w\.steps\[1\]\.as: 'b' has no parameter 'nope'",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",each="x",as="mode",bind={mode="x"}}]\n',
            r"workflows\.w\.steps\[1\]\.as: 'mode' is also bound in bind",
        ),
        (
            '[workflows.w]\nsteps=[{name="x",profile="a"},{name="y",profile="b",each="x"},{name="z",profile="b",each="y"}]\n',
            r"workflows\.w\.steps\[2\]\.each: step 'y' is itself an each step",
        ),
    ],
)
def test_workflow_validation_errors(tmp_path: Path, body: str, message: str) -> None:
    path = workflow_config(tmp_path, body)
    with pytest.raises(PratError, match=message):
        use_every_selector(path)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            (
                '[workflows.w]\nsteps=[{name="review",profile="a"},'
                '{name="y",profile="b",after=["reviw"]}]\n'
            ),
            (
                "workflows.w.steps[1].after: 'reviw' is not a step declared earlier in this workflow; "
                "did you mean 'review'?"
            ),
        ),
        (
            (
                '[workflows.w]\nsteps=[{name="review",profile="a"},'
                '{name="y",profile="b",each="reviw",as="mode"}]\n'
            ),
            "workflows.w.steps[1].each: 'reviw' is not an ancestor of this step; did you mean 'review'?",
        ),
        (
            (
                '[workflows.w]\nsteps=[{name="review",profile="a"},'
                '{name="y",profile="b",bind={mode="reviw"}}]\n'
            ),
            "workflows.w.steps[1].bind.mode: 'reviw' is not an ancestor of this step; did you mean 'review'?",
        ),
        (
            (
                '[workflows.w]\nsteps=[{name="x",profile="a"},'
                '{name="y",profile="b",each="x",as="mode",overflow="truncat"}]\n'
            ),
            (
                'workflows.w.steps[1].overflow \'truncat\': expected "error" or "truncate"; '
                "did you mean 'truncate'?"
            ),
        ),
        (
            (
                '[workflows.w]\nsteps=[{name="x",profile="a"},'
                '{name="y",profile="b",each="x",as="mode",split="jsonl"}]\n'
            ),
            "workflows.w.steps[1].split 'jsonl': expected \"lines\" or \"json\"; did you mean 'json'?",
        ),
    ],
)
def test_a_mistyped_workflow_value_suggests_the_near_match(
    tmp_path: Path, body: str, message: str
) -> None:
    with pytest.raises(PratError) as caught:
        use_every_selector(workflow_config(tmp_path, body))
    assert str(caught.value).endswith(message)


def test_a_mistyped_notify_method_names_the_value_and_suggests_the_near_match(
    tmp_path: Path,
) -> None:
    path = write_config(tmp_path, 'version=1\n[defaults]\nnotify_method="osc8"\n')
    with pytest.raises(PratError) as caught:
        load_config(path, cwd=Path.cwd(), env=os.environ)
    assert str(caught.value) == (
        f"{path}: defaults.notify_method 'osc8': expected one of "
        f"{', '.join(NOTIFY_METHODS)}; did you mean 'osc9'?"
    )


@pytest.mark.parametrize(
    ("setting", "shown"),
    [
        ('timeout = "1h"', "timeout '1h'"),
        ("notify = 1", "notify 1"),
        ("notify_after = -1", "notify_after -1"),
    ],
)
def test_a_rejected_config_value_is_named_before_what_is_allowed(
    tmp_path: Path, setting: str, shown: str
) -> None:
    path = write_config(tmp_path, f'version=1\n[profiles.p]\nagent="codex"\n{setting}\n')
    with pytest.raises(PratError) as caught:
        load_config(path, cwd=Path.cwd(), env=os.environ)
    assert str(caught.value).startswith(f"{path}: profiles.p.{shown}: expected")


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ('"bad.name"', "workflow names"),
        ('"-bad"', "workflow names"),
        ("a", "name is also a profile"),
    ],
)
def test_workflow_name_rules(tmp_path: Path, name: str, message: str) -> None:
    path = workflow_config(tmp_path, f'[workflows.{name}]\nsteps=[{{name="x",profile="a"}}]\n')
    with pytest.raises(PratError, match=message):
        use_every_selector(path)


@pytest.mark.parametrize(
    ("name", "built_in"),
    [
        ("list", "the command 'list'"),
        ("codex", "the built-in agent 'codex'"),
        ("cx", "the alias 'cx' of the built-in agent 'codex'"),
    ],
)
def test_a_workflow_named_like_a_built_in_is_dropped_and_its_name_fails(
    tmp_path: Path, name: str, built_in: str
) -> None:
    path = workflow_config(tmp_path, f'[workflows.{name}]\nsteps=[{{name="x",profile="a"}}]\n')
    config = load_config(path, cwd=Path.cwd(), env=os.environ)
    message = f"{path}: workflows.{name} is shadowed by {built_in}; rename it"
    assert (dict(config.workflows), config.warnings, config.blocked) == (
        {},
        (message,),
        {name: message},
    )


def test_a_step_using_a_shadowed_profile_loads_and_fails_when_resolved(tmp_path: Path) -> None:
    path = write_config(
        tmp_path,
        'version=1\n[profiles.cc]\nagent="codex"\nprompt="Fix $thing"\n'
        '[workflows.w]\nsteps=[{name="x",profile="cc",bind={thing="y"}},{name="y",profile="cx"}]\n',
    )
    config = load_config(path, cwd=Path.cwd(), env=os.environ)
    assert list(config.workflows) == ["w"]
    with pytest.raises(PratError, match=r"profiles\.cc is shadowed by the alias 'cc'"):
        resolve_profile(config, config.workflows["w"].steps[0].selector)


def test_workflows_must_be_a_table(tmp_path: Path) -> None:
    path = write_config(tmp_path, "version=1\nworkflows=[]\n")
    with pytest.raises(PratError, match="workflows: expected a TOML table"):
        load_config(path, cwd=Path.cwd(), env=os.environ)


def test_workflow_name_allows_digits_hyphens_and_underscores(tmp_path: Path) -> None:
    path = workflow_config(tmp_path, '[workflows.ok-1_x]\nsteps=[{name="x",profile="a"}]\n')
    assert "ok-1_x" in load_config(path, cwd=Path.cwd(), env=os.environ).workflows


@pytest.mark.parametrize("name", ["agents", "profiles", "templates", "workflows"])
def test_removed_listing_command_names_are_legal_profile_names(tmp_path: Path, name: str) -> None:
    path = write_config(tmp_path, f'version=1\n[profiles.{name}]\nagent="codex"\n')
    assert resolve_profile(load_config(path, cwd=Path.cwd(), env=os.environ), name).profile == name


def test_removed_listing_command_as_selector_names_its_replacement() -> None:
    with pytest.raises(PratError) as caught:
        resolve_profile(load_config(cwd=Path.cwd(), env=os.environ), "profiles")
    assert str(caught.value) == "'prat profiles' was removed in 1.3.0; run 'prat list profiles'"
    assert caught.value.code == "invalid_arguments"


def test_workflow_in_defaults_is_rejected(tmp_path: Path) -> None:
    path = write_config(tmp_path, "version=1\n[defaults]\nworkflows=1\n")
    with pytest.raises(PratError, match="unknown field 'workflows'"):
        load_config(path, cwd=Path.cwd(), env=os.environ)


def each_step(tmp_path: Path, profiles: str, steps: str) -> WorkflowStep:
    path = write_config(
        tmp_path, f"version=1\n{WORKFLOW_PROFILES}{profiles}[workflows.w]\nsteps={steps}\n"
    )
    return load_config(path, cwd=Path.cwd(), env=os.environ).workflows["w"].steps[-1]


@pytest.mark.parametrize(
    "steps",
    [
        (
            '[{name="x",profile="a"},{name="y",profile="a",after=["x"]},'
            '{name="z",profile="b",after=["y"],each="x"}]'
        ),
        '[{name="x",profile="a"},{name="y",profile="a"},{name="z",profile="b",each="x"}]',
    ],
)
def test_each_may_name_a_transitive_ancestor(tmp_path: Path, steps: str) -> None:
    step = each_step(tmp_path, "", steps)
    assert (step.each, step.split, step.as_parameter, step.max_parallel) == ("x", "lines", None, 4)


def test_each_accepts_an_explicit_line_split(tmp_path: Path) -> None:
    step = each_step(
        tmp_path, "", '[{name="x",profile="a"},{name="y",profile="b",each="x",split="lines"}]'
    )
    assert (step.each, step.split) == ("x", "lines")


def test_each_as_resolves_against_the_inherited_prompt(tmp_path: Path) -> None:
    step = each_step(
        tmp_path,
        '[profiles.kid]\nextends="b"\n',
        '[{name="x",profile="a"},{name="y",profile="kid",each="x",as="mode",'
        'split="json",max_parallel=64}]',
    )
    assert (step.each, step.split, step.as_parameter, step.max_parallel) == (
        "x",
        "json",
        "mode",
        64,
    )


def test_each_accepts_all_and_the_item_limit_settings(tmp_path: Path) -> None:
    step = each_step(
        tmp_path,
        "",
        '[{name="x",profile="a"},{name="y",profile="b",each="x",max_parallel="all",'
        'max_items=4096,overflow="truncate"}]',
    )
    assert (step.max_parallel, step.max_items, step.overflow) == (64, 4096, "truncate")
    other = each_step(
        tmp_path,
        "",
        '[{name="x",profile="a"},{name="y",profile="b",each="x",max_items=1}]',
    )
    assert (other.max_parallel, other.max_items, other.overflow) == (4, 1, "error")


def test_each_with_as_accepts_input_none(tmp_path: Path) -> None:
    step = each_step(
        tmp_path,
        "",
        '[{name="x",profile="a"},{name="y",profile="b",each="x",as="mode",input="none"}]',
    )
    assert (step.input, step.as_parameter) == ("none", "mode")


def test_each_and_bind_may_name_the_same_source(tmp_path: Path) -> None:
    step = each_step(
        tmp_path,
        "",
        '[{name="x",profile="a"},{name="y",profile="b",each="x",bind={mode="x"}}]',
    )
    assert (step.each, dict(step.bind)) == ("x", {"mode": "x"})


def test_parse_time_each_errors_come_before_ancestor_errors(tmp_path: Path) -> None:
    path = workflow_config(
        tmp_path,
        '[workflows.w]\nsteps=[{name="x",profile="a"},'
        '{name="y",profile="b",each="q",as="nope",input="none",max_parallel=0}]\n',
    )
    with pytest.raises(
        PratError,
        match=r"workflows\.w\.steps\[1\]\.max_parallel 0: expected an integer from 1 to 64 or .all.",
    ):
        load_config(path, cwd=Path.cwd(), env=os.environ)


def test_local_workflow_keeps_each_settings_over_global(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "xdg"
    (home / "pratfall").mkdir(parents=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    (home / "pratfall" / "config.toml").write_text(
        f'version=1\n{WORKFLOW_PROFILES}[workflows.w]\nsteps=[{{name="g",profile="a"}}]\n',
        encoding="utf-8",
    )
    work = tmp_path / "work"
    work.mkdir()
    (work / ".pratfile").write_text(
        'version=1\n[workflows.w]\nsteps=[{name="x",profile="a"},'
        '{name="y",profile="b",each="x",split="json",as="mode",max_parallel=7}]\n',
        encoding="utf-8",
    )
    step = load_config(cwd=work, env=os.environ).workflows["w"].steps[-1]
    assert (step.each, step.split, step.as_parameter, step.max_parallel) == ("x", "json", "mode", 7)


def test_local_workflow_replaces_global_and_checks_global_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "xdg"
    (home / "pratfall").mkdir(parents=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    global_path = home / "pratfall" / "config.toml"
    global_path.write_text(
        f'version=1\n{WORKFLOW_PROFILES}[workflows.w]\nsteps=[{{name="g",profile="a"}}]\n'
        '[workflows.only]\nsteps=[{name="o",profile="b"}]\n',
        encoding="utf-8",
    )
    work = tmp_path / "work"
    work.mkdir()
    local = work / ".pratfile"
    local.write_text('version=1\n[workflows.w]\nsteps=[{name="l",profile="a"}]\n', encoding="utf-8")
    config = load_config(cwd=work, env=os.environ)
    assert [step.name for step in config.workflows["w"].steps] == ["l"]
    assert config.workflows["w"].source == local
    assert config.workflows["only"].source == global_path
    assert replacement_warnings(config) == (
        f"{local}: workflow 'w' replaces the workflow from {global_path}",
    )


@pytest.mark.parametrize(
    ("contents", "message"),
    [
        (
            'version=1\n[profiles.work]\nagent="codex"\nmodle="m"',
            "profiles.work: unknown field 'modle'; did you mean 'model'?",
        ),
        (
            'version=1\n[agents.cluade]\ncommand=["claude"]',
            "unknown agent 'cluade'; did you mean 'claude'?",
        ),
        (
            'version=1\n[profiles.work]\nagent="codex"\n[profiles.other]\nextends="wrok"',
            "profiles.other.extends: unknown profile 'wrok'; did you mean 'work'?",
        ),
        (
            (
                'version=1\n[profiles.work]\nagent="codex"\n'
                '[workflows.w]\nsteps=[{name="a", profile="wrok"}]'
            ),
            "unknown selector 'wrok'; did you mean 'work'?",
        ),
        (
            (
                'version=1\n[profiles.work]\nagent="codex"\nprompt="Fix $folder"\n'
                '[workflows.w]\nsteps=[{name="a", profile="cx"}, '
                '{name="b", profile="work", bind={fodler="a"}}]'
            ),
            "'work' has no parameter 'fodler'; did you mean 'folder'?",
        ),
        (
            'version=1\n[profiles.work]\nagent="iflow"',
            (
                "profiles.work.agent: agent 'iflow' was removed in 1.2.0; "
                "run 'prat list agents' to list choices"
            ),
        ),
        (
            'version=1\n[agents.oh]\ncommand=["oh"]',
            "agents.oh: agent 'oh' was removed in 1.2.0; run 'prat list agents' to list choices",
        ),
        (
            'version=1\n[workflows.w]\nsteps=[{name="a", profile="if"}]',
            "workflows.w.steps[0].profile: agent 'if' was removed in 1.2.0; run 'prat list agents' to list choices",
        ),
        (
            'version=1\n[defaults]\nnotify_method="osc8"',
            "defaults.notify_method 'osc8': expected one of ",
        ),
    ],
)
def test_config_errors_name_the_rejected_value_and_suggest_a_match(
    tmp_path: Path, contents: str, message: str
) -> None:
    path = write_config(tmp_path, contents)
    with pytest.raises(PratError) as caught:
        use_every_selector(path)
    assert str(path) in str(caught.value)
    assert message in str(caught.value)


def test_config_files_and_load_config_agree_on_explicit_global_alias(tmp_path: Path) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    alias = tmp_path / "alias.toml"
    alias.symlink_to(global_path)
    files = config_files(alias, cwd=Path.cwd(), env=os.environ)
    config = load_config(alias, cwd=Path.cwd(), env=os.environ)
    assert [file.path for file in files] == [alias]
    assert config.path == alias
    assert config.sources == (alias,)


def test_load_config_skips_probing_nonexistent_local_pratfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probed: list[Path] = []
    real_read = config_module._read_config

    def record_read(path: Path, **kwargs: object) -> bytes | None:
        probed.append(path)
        return real_read(path, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(config_module, "_read_config", record_read)
    load_config(cwd=tmp_path, env=os.environ)
    assert all(path.name != ".pratfile" for path in probed)


@pytest.mark.usefixtures("real_trust")
@pytest.mark.parametrize("kind", ["oversized", "fifo", "unreadable"])
def test_untrusted_local_config_is_not_read_and_skip_untrusted_ignores_it(
    tmp_path: Path, kind: str
) -> None:
    global_path = init_config(cwd=Path.cwd(), env=os.environ)
    global_path.write_text("version=1\n[defaults]\ntimeout=45\n", encoding="utf-8")
    pratfile = tmp_path / ".pratfile"
    if kind == "oversized":
        pratfile.write_bytes(b"version=1\n" + b"#" * CONFIG_BYTES)
    elif kind == "fifo":
        os.mkfifo(pratfile)
    else:
        pratfile.write_text("version=1\n", encoding="utf-8")
        pratfile.chmod(0o000)
    try:
        with pytest.raises(UntrustedConfigError, match="local config is not trusted"):
            load_config(cwd=tmp_path, env=os.environ)
        skipped = load_config(cwd=tmp_path, env=os.environ, skip_untrusted=True)
        assert skipped.sources == (global_path,)
        assert skipped.defaults.timeout == 45
    finally:
        if kind == "unreadable" and pratfile.exists():
            pratfile.chmod(0o600)


@pytest.mark.skipif(os.geteuid() == 0, reason="root creates root-owned files, which are trusted")
def test_read_config_fstat_owner_check_catches_toctou_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pratfile = tmp_path / ".pratfile"
    pratfile.write_text("version=1\n", encoding="utf-8")
    monkeypatch.setattr(config_module, "_local_refusal", lambda *_a, **_kw: None)
    owner = appear_as_another_user(monkeypatch)
    with pytest.raises(UntrustedConfigError, match=f"local config is owned by {owner}"):
        load_config(cwd=tmp_path, env=os.environ)
    assert load_config(cwd=tmp_path, env=os.environ, skip_untrusted=True).sources == ()
