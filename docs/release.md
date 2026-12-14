# Release and distribution

Releases use [curtains](https://github.com/nielsmadan/curtaincall) 2.4 or later; install it first
with `brew install nielsmadan/tap/curtaincall`. `just release` runs it with the
[release policy](../scripts/release.json): it prepares an annotated tag, atomically pushes `main`
and that tag, then prints workflow and release links and finishes. Publication runs
asynchronously; local success confirms the Git push. The
[workflow](../.github/workflows/release.yml) attaches the wheel and sdist and updates
`nielsmadan/homebrew-tap`. Pratfall is not published to PyPI.

- [Prerequisites](#prerequisites)
- [Prepare and publish](#prepare-and-publish)
- [Verify artifacts before publication](#verify-artifacts-before-publication)
- [Check installed packages locally](#check-installed-packages-locally)
- [Retry a partial publication](#retry-a-partial-publication)
- [Update Homebrew](#update-homebrew)

## Prerequisites

Run from a clean `main` checkout with full history, Git 2.45+, and one matching fetch/push
destination whose GitHub repository matches the policy. The repository and `origin/main` must
already exist; publish a new repository's initial branch as a separate explicit action. Curtains
uses Git for remote inspection and publication of the branch and tag, with Git push access to the
repository. It never fetches: the fetched `origin/main` must be an ancestor of `HEAD`, so fetch or
pull first. Every historical `vMAJOR.MINOR.PATCH` tag, not just the latest, must exist both locally
and on origin and peel to the same commit.

The workflow needs `HOMEBREW_TAP_TOKEN` as a repository Actions secret: a fine-grained PAT
restricted to write access on `nielsmadan/homebrew-tap`. The workflow can create an absent
`Formula/pratfall.rb` from the [template](../packaging/homebrew/pratfall.rb.tmpl). It renders the
placeholders only after downloading tagged GitHub source and computing its real SHA256.

## Prepare and publish

```sh
just release --dry-run
just release
just release patch
just release 0.2.0
```

`--dry-run` performs read-only Git and remote inspection. It skips the tool check and every policy
command, including the checks, and prints the proposed version and the changelog entry the release
would add. A real release runs the [configured checks](../scripts/release.json)
(`just check-static`, `just coverage` and `just build`), skipping any the pre-push hook already passed
on the same tree in the last four hours (the hook runs them through `curtains run`), before
interactive confirmation or explicit `--yes`, then verifies HEAD, checkout and remote state
still match the reviewed state.

Curtains runs the configured stages in [release.json](../scripts/release.json): they update
`pyproject.toml` and run `uv lock`, and curtains adds the release's entry to the top of
`CHANGELOG.md`. Only those three files may change. It creates a `chore: release VERSION` commit,
tags it with the annotated `vVERSION` tag and pushes `main` and the tag atomically. Failures preserve local state
for inspection; never replace a published tag. Check the linked workflow for publication success or failure. A failed
workflow leaves the remote tag in place for a retry after fixing its cause.

Every publication is a regular GitHub release carrying the wheel, sdist and Homebrew formula.

The changelog entry lists the release's breaking changes, `feat` commits and `fix`/`perf` commits;
earlier entries are never rewritten. Release, tagging, publication, tap changes and global command
installation each require explicit user authorization.

## Verify artifacts before publication

The workflow's verification job runs without write credentials. The
[Curtaincall action](https://github.com/nielsmadan/curtaincall/blob/main/docs/release.md#ci-commands)
puts `curtains` on `PATH`, and `curtains ci validate-tag` requires an annotated tag whose commit is
contained in fetched `origin/main`; tag pushes must also match the push-event commit. It
checks out the resolved commit into `release-source`, validates the semantic tag against that source's
project version, and enforces Ruff, formatting, import-cycle, strict mypy and branch-coverage checks
through `just check-static` and `just coverage`.

`just check-dist` builds the sdist and then the wheel from that sdist, installs both in isolated
environments, and runs [offline installed-package scenarios](../scripts/qa_installed.py). Every
push runs the same recipes in CI, along with `just render-formula`, which renders the Homebrew
formula from `HEAD` into `dist/formula/pratfall.rb` and syntax-checks it; the release job calls the
workflow checkout's recipes against `release-source`. The QA report,
distributions, source checksum and release notes are saved as one workflow artifact. The notes
are the version's `CHANGELOG.md` entry as tagged (`curtains ci notes`) plus a compare link.

## Check installed packages locally

Run these checks after changes to parsing, configuration, adapters, normalization, or process
cleanup. The [harness](../scripts/qa_installed.py) uses fake native commands, a restricted PATH and
disposable XDG configuration. Workflow scenarios run against both wheel and sdist installations,
covering template listings, composed prompt previews, extraction with native failure metadata and
raw traces, and a fake editor on a controlling terminal. Editor scenarios verify terminal
reads/writes, foreground ownership and attribute restoration, and temporary-file cleanup after
accepted and rejected edits. Q18 checks the bash, zsh and fish completion scripts, and that
the hidden completion callback offers agents, aliases, the management commands and configured
profiles without launching an agent. F01 runs a parallel fan-out and merge workflow through the
installed command, and F02 runs `each` steps over lines with `as` and over a JSON array with
`max_parallel = 2`, checking item results and the joined merge input.
W04–W07 also run both installations through all four public control families: exact native argv and composed prompts across eight agents, CLI/config path origins under a different
`--cwd`, layer precedence and empty-array clearing, binary attachments, and Claude/Codex/Qwen
schema text/JSON output. Schema checks retain raw trace and
accounting on native failure, observe private snapshot bytes and permissions during execution, and
check removal after the entrypoint exits. Rejection checks keep stdin open and supply an editor trap
to prove failure before input acquisition for unsupported controls, native collisions and invalid
selected resources. Editor commands and temporary paths stay inside the QA work directory. The
harness spends no inference credits. Python assertions must be enabled; `-O` and `PYTHONOPTIMIZE`
are rejected.

The harness keeps independent expected catalog values. Source parity tests under `just check`
catch drift early; installed QA compares the real `prat list agents --json` output. Transport and argv
expectations also include passthrough flags, so they are not catalog mirrors. Extend their parity
checks against adapter `build()` output rather than adding another manually synchronized table.

The offline procedure requires an available Python 3.13 interpreter, the synced development
environment, and cached Hatchling 1.32.0 plus its dependencies. From the repository root:

```sh
mkdir -p .cache
qa_root=$(mktemp -d .cache/prat-qa.XXXXXX)
mkdir -p "$qa_root/artifacts" "$qa_root/consumer"
uv venv --offline --no-python-downloads --python 3.13 "$qa_root/build-env"
uv pip install --offline --no-python-downloads \
  --python "$qa_root/build-env/bin/python" "hatchling==1.32.0"
uv build --offline --no-python-downloads --no-build-isolation \
  --python "$qa_root/build-env/bin/python" --sdist --out-dir "$qa_root/artifacts"
sdist=$(find "$qa_root/artifacts" -name '*.tar.gz' -type f)
uv build --offline --no-python-downloads --no-build-isolation \
  --python "$qa_root/build-env/bin/python" --wheel "$sdist" --out-dir "$qa_root/artifacts"
wheel=$(find "$qa_root/artifacts" -name '*.whl' -type f)
uv venv --offline --no-python-downloads --python 3.13 "$qa_root/env-wheel"
uv pip install --offline --no-python-downloads --no-deps \
  --python "$qa_root/env-wheel/bin/python" "$wheel"
uv venv --offline --no-python-downloads --python 3.13 "$qa_root/env-sdist"
uv pip install --offline --no-python-downloads \
  --python "$qa_root/env-sdist/bin/python" "hatchling==1.32.0"
uv pip install --offline --no-python-downloads --no-build-isolation --no-deps \
  --python "$qa_root/env-sdist/bin/python" "$sdist"
uv run --offline --no-python-downloads --frozen --no-sync python scripts/qa_installed.py \
  --prat "$qa_root/env-wheel/bin/prat" \
  --sdist-prat "$qa_root/env-sdist/bin/prat" \
  --wheel "$wheel" \
  --sdist "$sdist" \
  --expected-version "$(sed -n 's/^version = "\([^"]*\)"/\1/p' pyproject.toml)" \
  --base-revision "$(git rev-parse HEAD)" \
  --work-dir "$qa_root/run" \
  --output "$qa_root/results.json"
```

A missing interpreter or cache entry is a failed prerequisite. Populate caches separately with
network access, then restart the offline procedure in a new directory:

```sh
uv sync --frozen
prep_root=$(mktemp -d .cache/prat-qa-prep.XXXXXX)
uv venv --python 3.13 "$prep_root"
uv pip install --python "$prep_root/bin/python" "hatchling==1.32.0"
```

Keep the offline flags on the verification commands. Read their complete exit status and result
JSON. Matching source/archive/install runtime manifests and artifact hashes identify what was
tested. Keep results with release artifacts; remove disposable environments after checking cleanup.
See [test isolation and evidence](execution.md#test-isolation-and-evidence) for coverage boundaries.

An offline sdist installation can reuse uv's cached wheel. To check the source build itself,
preinstall the backend dependencies and add
`--no-cache --reinstall --offline --no-index --no-deps --no-build-isolation` to
`uv pip install --python ENV/bin/python SDIST`. Confirm that output reports building the sdist.

## Retry a partial publication

If the workflow or its publication helpers need repair, commit and push the fix to `main`, then run
the Release workflow from `main` with the existing tag:

```sh
gh workflow run release.yml --ref main -f tag=v0.9.0
```

In GitHub's Actions tab, the equivalent is **Release → Run workflow**, branch **main**, and tag
**v0.9.0**. The retry uses the workflow, the pinned `curtains` version and publication helpers from the
triggering `main` commit,
while tests, builds, installed-package QA, version and release notes use the
original tagged source. Manual retries from other branches are rejected. Never move or recreate
the tag to repair publication.

Use a normal rerun only when the workflow itself needs no changes: GitHub reruns retain the original
[event ref and commit](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs).

A separate minimal `contents: write` job checks out the immutable triggering ref without persisted
credentials, revalidates the tag, and consumes the verified artifact. `curtains ci publish` uses
`gh` to manage GitHub release records, draft state, and uploaded assets, which Git cannot do. It
creates a draft, uploads the assets, checks the remote tag again and then publishes. A retry
requires existing title, notes, tag, prerelease state and attached asset hashes to match. Identical
assets stay in place; missing assets are uploaded without clobbering. A matching partial draft is
published only after its assets are complete. Divergent or unverifiable state stops the workflow.

Publication verifies the remote annotated tag's peeled commit against the verified build commit.
GitHub release creation uses that existing tag with `--verify-tag`. The API's `target_commitish`
field only controls creation of a missing tag; it does not identify an existing tag's commit.
Supplying an older commit there can require workflow-write permission when workflow files differ
from `main`, which the built-in Actions token cannot have. See GitHub's
[release creation contract](https://docs.github.com/en/rest/releases/releases#create-a-release).

## Update Homebrew

The formula uses Homebrew `python@3.13` and checksummed pure-Python wheels for Hatchling and its
runtime requirements. It installs those resources first, then Pratfall with build isolation
disabled, and generates the bash, zsh and fish completion files by running `prat completion bash`, `prat
completion zsh` and `prat completion fish`. That command reads no configuration, so it works inside Homebrew's build
environment.

[`installed_version`](../scripts/render_formula.py) parses the trusted tap formula version:
an older tag cannot replace a newer formula; a same-version repair or normal upgrade can proceed.
Rendering, Ruby validation and commit creation run before the PAT-bearing final push. That command
receives its credential through a Git header, never a clone URL.
