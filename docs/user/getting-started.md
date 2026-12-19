# Getting started

Pratfall needs an installed, authenticated CLI for each agent you want to use. Set up each agent
through its native instructions first; Pratfall inherits that setup.

## Install

Install with [Homebrew](https://brew.sh), which also provides Python:

```sh
brew install nielsmadan/tap/pratfall
```

Without Homebrew, install with [uv](https://docs.astral.sh/uv/) and Python 3.13+. This installs
the latest `main`; append a release tag such as `@v1.0.0` to pin a release:

```sh
uv tool install git+https://github.com/nielsmadan/pratfall
```

Then check your setup:

```sh
prat doctor
```

`doctor` lists your config files and the problems `prat config validate` finds, then the agents
installed on `PATH`, and ends with `no problems found` or the number of problems. It exits 0 when
there are none, 2 for a config problem and 127 when no agent is installed. It does not launch
agents or check credentials. Once your agent is ready, run a prompt:

```sh
prat cx "summarize this checkout"
```

Here, `cx` is the alias for Codex. Run `prat list agents` to see which agents are installed and
their aliases.

## Enable shell completion

`prat` completes subcommands, agent names and aliases, profiles, workflows, template names after
`-t`, `--param` names for the selected profile, template or workflow, effort levels for the
selected agent, provider names after `--provider`, the flags that agent supports, and file or
directory paths for options that take one. In zsh and fish, each name shows a short description.
Profiles, workflows and templates come from the global config and the nearest trusted `.pratfile` in
the current directory or a parent, or from a `--config` typed earlier on the line.

The Homebrew formula installs the completion files. Zsh loads them when Homebrew's
`share/zsh/site-functions` is on `FPATH` before `compinit` runs; bash needs the `bash-completion@2`
package; Homebrew's fish loads them on its own. See Homebrew's
[shell completion guide](https://docs.brew.sh/Shell-Completion).

With any other install, add one line to your shell rc file. In `~/.zshrc`, put it after
`compinit`:

```zsh
eval "$(prat completion zsh)"
```

In `~/.bashrc`:

```bash
eval "$(prat completion bash)"
```

For fish, write the script to fish's completions folder once; fish loads it when you first
complete `prat`:

```fish
prat completion fish > ~/.config/fish/completions/prat.fish
```

Run it again after upgrading Pratfall.

Without an argument, `prat completion` picks the shell from `$SHELL`, or bash when `$SHELL` is
unset; any other shell is refused. Only bash, fish and zsh are supported, and the command rejects
`--json`.

Completion never launches an agent, and it fails silently: an invalid config leaves only the
built-in names, so run `prat config validate` when your profiles stop appearing. Values in the
`--flag=value` form are not completed.

## Run from a checkout

To try unreleased changes, run from a source checkout with uv and prefix commands with `uv run`:

```sh
uv sync
uv run prat --help
```

To use the checkout as the `prat` command, run one of these recipes from it:

| Command | Effect |
| --- | --- |
| `just install` | Install or replace the checkout as a user-level uv tool, even at the same version. |
| `just install-editable` | Install a command that uses the source checkout directly. |
| `just uninstall` | Remove the tool installation. |

For development setup and checks, see [Contributing](../../CONTRIBUTING.md).

## Check agent versions

```sh
prat doctor --versions
```

This runs each installed agent's configured command with its version arguments: `version` for Amp,
`--version` for other agents. Each probe has empty stdin, a three-second deadline, and a 64 KiB
limit per output stream. Configured wrappers run too, so their normal side effects apply.

A failed probe appears in the VERSION column but is not counted as a problem. An interruption
stops the remaining probes, and the report ends with `check interrupted`. Version checks do not
verify authentication.

## Next steps

- [Choose an agent](agents.md) and check its supported settings.
- [Run prompts](running.md) from text, files, or pipes.
- [Create profiles](profiles.md) to reuse settings across runs and projects.
- Start from the [configuration examples](../../examples/README.md).
