# Contributing to Pratfall

Pratfall is a small, solo-maintained project. Issues and pull requests are welcome and handled on a
best-effort basis.

Install [uv](https://docs.astral.sh/uv/), [just](https://github.com/casey/just),
[Lefthook](https://lefthook.dev/installation/homebrew) and
[curtains](https://github.com/nielsmadan/curtaincall) (`brew install nielsmadan/tap/curtaincall`;
the pre-push hook runs the checks through `curtains run`), then prepare the checkout:

```sh
just setup
just check
just coverage
just build
just check-dist
```

`just setup` installs repository dependencies and Lefthook hooks, then runs `just doctor`. It does
not install `prat` as a global command; run `just install-editable` to install a local editable
command. `just check-dist` installs the built wheel and sdist offline and runs the installed-command
QA. Tests use fake executables and must not invoke paid agent inference.

Runtime code lives in `src/pratfall/`; tests mirror its modules under `tests/`. Release script tests
live under `scripts/` and are part of `just test` and `just check`. The runtime is standard-library
only ([ADR 0003](docs/decisions/0003-keep-the-runtime-standard-library-only.md)), and
`tests/test_layering.py` enforces both the stdlib-only runtime and the module layering contract.

Update the [README](README.md) and linked [Markdown guides](docs/overview.md) when changing public
behavior. Keep relative links valid when moving documentation.

Use one of `feat:`, `fix:`, or `chore:` without scopes. `feat` and `fix` commits appear in the
changelog entry `just release` adds. Mark breaking changes with `feat!:` / `fix!:` or a
`BREAKING CHANGE:` footer.

Report bugs through [GitHub issues](https://github.com/nielsmadan/pratfall/issues). Report security
issues privately as described in [SECURITY.md](SECURITY.md).
