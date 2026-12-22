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

## Replace your agent scripts

`prat list` shows the installed agents with their aliases, and `prat --help` the commands and the
run syntax.

`prat cc "say hi"` prints the answer on stdout. On a terminal, stderr shows a launch line and a
finish line (see [progress and diagnostics](running.md#watch-progress-and-diagnostics)).

To convert a script that calls an agent with hand-written flags, preview the native command
Pratfall would run before replacing the call:

```sh
prat cc --model claude-opus-5 --dry-run "review this change"
```

The preview prints the resolved command and the prompt without launching anything (see
[preview a run](running.md#preview-a-run)). When it matches the script's `claude -p …` call,
replace the call with `prat cc --model claude-opus-5 "review this change"`. Other native flags go
after `--` ([pass native arguments](running.md#pass-native-arguments)).

To keep settings you repeat, write the starter config and add profiles to it:

```sh
prat config init
prat config validate
prat list
```

`prat config init` creates a commented starter with mode `0600`, prints its path, and refuses to
overwrite a file. Only `version = 1` is active; uncomment or add what you need (see [create a
profile](profiles.md#create-a-profile)). `prat config validate` checks the result, and `prat list`
shows the profiles in a Profiles section above the agents. For a project's own profiles, run
`prat config init --local` to write a `.pratfile`; see
[trust a `.pratfile`](profiles.md#trust-a-pratfile).

A mistyped selector such as `prat revew-pr` exits 2. It names the closest profile, workflow,
agent or command when there is one (`prat lst` suggests `list`). Without a near match it reads
`unknown selector 'revew-pr'; run 'prat list' to list selectors or 'prat --help' to list commands`.

Two more run options suit interactive use. `git diff | prat cc -t summarize --edit`, with the
starter config's `summarize` template uncommented, opens the composed prompt in `$VISUAL`,
`$EDITOR` or `vi` before the run starts (see [edit the prompt](running.md#edit-the-prompt)), and
`-x` prints only the first fenced code block of the answer, so
`prat cc -x "write a bash script that …" > fix.sh` saves just the script (see
[extract code](running.md#extract-code)).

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
