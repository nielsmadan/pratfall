# AGENTS.md

This file is the canonical coding-agent guidance for Pratfall.

## Project

Pratfall is a Python 3.13 CLI named `prat`. It runs one installed coding-agent command for one
prompt, selected by agent name or alias, or by a named profile from the global config or a trusted
`.pratfile`. A named workflow chains such runs, each step in its own child `prat __step` process
([ADR 0006](docs/decisions/0006-run-workflows-as-one-prat-process-per-step.md)). `README.md`
defines the public CLI and configuration contracts.

## Commands

Use `just` for repository tasks:

```sh
just check
just coverage
just build
just test
```

`just check` runs Ruff lint and formatting checks, Pylint cycle detection, strict mypy over `src`,
`tests` and `scripts`, and all tests, including the release script tests under `scripts/` and the
layering contract in `tests/test_layering.py`. That test machine-enforces the module dependency
contract: layer order, per-module import allowances, absolute internal imports, and a stdlib-only
runtime. `just check` does not measure coverage; `just coverage` is the gate for that. `just
check-static` is the same lint, cycle and type pass without the suite, so automation that also runs
`just coverage` executes the tests once rather than twice. `just setup` installs project
dependencies and repository hooks; it does not install `prat` globally. The pre-push hook runs `just
check-static`, `just coverage` and `just build` through `curtains run`, so pushing needs `curtains`
on `PATH` and lets `just release` skip checks the push already passed. `just check-dist` installs
the built wheel and sdist offline and runs the installed-command QA; CI and the release workflow
both run it. `just render-formula` renders and syntax-checks the Homebrew formula; only CI runs it.
Local tool installation is an explicit `just install` action.

## Architecture

Start with [execution and adapter boundaries](docs/execution.md). Internal modules import concrete
seams rather than the package root; `_`-prefixed imports inside `pratfall.cli` are package-private;
adapters own native protocols and the runner owns process lifecycle.

Keep the runtime standard-library only. Preserve argv-based subprocess execution, inherited native
authentication (unless a profile sets `provider` or `env`) and permissions, bounded output,
process-group cleanup, and normalized error exit codes. Do not add retries, agent or model
fallback, implicit login/install, shell interpolation, or native config changes. Settled product
promises and architectural boundaries are recorded in ADRs 0001–0014 under `docs/decisions/`.

## Conventions

- Target Python 3.13, Ruff at 100 columns, strict mypy across `src`, `tests` and `scripts`, and at
  least 80% branch coverage.
- New behavior gets observable tests in the matching `tests/test_<module>.py` file.
- Tests and release tests use fake agent/external commands and never spend inference credits.
- New code normally needs no comments or docstrings. Use names and small typed functions.
- Keep stdout for final text or one JSON result. Send progress and diagnostics to stderr.
- Write error messages in git style: lowercase first word unless it is a proper noun, an agent
  label, a flag, a path or a quoted value; no trailing period; clauses joined with `;`. Name what
  the user typed (the flag, or the config file and key, then the rejected value) before what is
  allowed, and offer a near match with `did_you_mean` from `errors.py`.
- Treat configured command prefixes and native arguments as trusted input, while keeping prompts as
  argv or stdin data without invoking a shell.
- Add a public flag or config key for a native control only when two or more agents support it
  and its value means the same on each, or when profiles pin it and runs override it (`--model`);
  otherwise document it as a native argument
  ([ADR 0007](docs/decisions/0007-add-a-public-flag-only-for-a-shared-value.md)).
- Update the README and linked Markdown guides when the CLI or config contract changes.

The [documentation map](docs/overview.md) links current guides, external contracts, and decisions.
Release details live in [docs/release.md](docs/release.md). Never run `just release`, create a tag,
publish a release, change the Homebrew tap, or install a global command unless the user explicitly
requests that action. `just release` adds each release's `CHANGELOG.md` entry from its commits.
`just demo-record` runs real agents and spends inference credits; run it only when asked. `just
demo` replays the saved take for free; see the [README demo](demo/README.md) guide.
