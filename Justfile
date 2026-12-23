# Pratfall one-shot coding-agent runner.

[private]
default:
    @just --list

setup:
    @uv sync --all-groups
    @lefthook install
    @just doctor

doctor:
    #!/usr/bin/env bash
    set -uo pipefail
    fail=0
    need() {
        if command -v "$1" >/dev/null 2>&1; then
            printf '  ok       %s\n' "$1"
        else
            printf '  MISSING  %-12s %s\n' "$1" "$2"
            fail=1
        fi
    }
    need uv "install: https://docs.astral.sh/uv/getting-started/installation/"
    need just "install: https://github.com/casey/just#installation"
    need lefthook "install: brew install lefthook"
    need curtains "install: brew install nielsmadan/tap/curtaincall"
    if [ -f "$(git rev-parse --git-path hooks/pre-commit)" ]; then
        printf '  ok       git hooks\n'
    else
        printf '  MISSING  %-12s run: just setup\n' 'git hooks'
        fail=1
    fi
    [ "$fail" -eq 0 ] && printf 'Everything in place.\n'
    exit "$fail"

test:
    @uv run pytest tests/ scripts/ -q

# Run the suite with branch coverage against pyproject's fail_under, writing coverage.xml.
coverage:
    @mkdir -p .cache
    @uv run pytest tests/ scripts/ -q --cov --cov-report=term-missing --cov-report=html --cov-report=xml --basetemp=.cache/pytest

lint:
    @uv run ruff check

lint-imports:
    @uv run pylint src/pratfall

format:
    @uv run ruff format

typecheck:
    @uv run mypy

check-static:
    @uv run ruff check
    @uv run ruff format --check
    @uv run pylint src/pratfall
    @uv run mypy

check: check-static
    @uv run pytest tests/ scripts/ -q

build:
    @rm -rf dist build
    @uv build --sdist
    @uv build --wheel dist/pratfall-*.tar.gz

# Build, install the wheel and sdist offline into fresh environments and run the installed-command QA.
check-dist base_revision="": build
    #!/usr/bin/env bash
    set -euo pipefail
    version=$(uv version --short)
    base_revision={{quote(base_revision)}}
    base_revision=${base_revision:-$(git rev-parse HEAD)}
    wheel="dist/pratfall-${version}-py3-none-any.whl"
    sdist="dist/pratfall-${version}.tar.gz"
    for archive in "$wheel" "$sdist"; do
        if [ ! -f "$archive" ]; then
            echo "check-dist: $archive was not built" >&2
            exit 1
        fi
    done
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    mkdir -p .cache/release
    uv venv --quiet --python 3.13 "$work/env-wheel"
    uv pip install --quiet --offline --no-deps --python "$work/env-wheel/bin/python" "$wheel"
    uv venv --quiet --python 3.13 "$work/env-sdist"
    uv pip install --quiet --offline --no-deps --python "$work/env-sdist/bin/python" "$sdist"
    qa_script="scripts/qa_installed.py"
    if [ ! -f "$qa_script" ]; then
        qa_script={{quote(justfile_directory() / "scripts" / "qa_installed.py")}}
    fi
    uv run python "$qa_script" \
        --prat "$work/env-wheel/bin/prat" \
        --sdist-prat "$work/env-sdist/bin/prat" \
        --wheel "$wheel" \
        --sdist "$sdist" \
        --expected-version "$version" \
        --base-revision "$base_revision" \
        --work-dir "$work/installed-qa" \
        --output .cache/release/qa-installed.json

# Render dist/formula/pratfall.rb from HEAD's source archive and syntax-check it.
render-formula:
    #!/usr/bin/env bash
    set -euo pipefail
    name=pratfall
    formula="dist/formula/$name.rb"
    mkdir -p dist/formula
    rm -f "$formula"
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    version=$(uv version --short)
    archive="$PWD/dist/formula/$name-$version.tar.gz"
    git archive --format=tar.gz --prefix="$name-$version/" -o "$archive" HEAD
    sha256=$(python3 -c '
    import hashlib, sys
    with open(sys.argv[1], "rb") as f:
        print(hashlib.sha256(f.read()).hexdigest())
    ' "$archive")
    python3 {{quote(justfile_directory() / "scripts" / "render_formula.py")}} "$version" "$sha256" "$work/$name.rb" > /dev/null
    awk -v url="file://$archive" -v version="$version" '
        /^  url / && !found { print "  url \"" url "\""; print "  version \"" version "\""; found = 1; next }
        { print }
        END { if (!found) { print "render-formula: no url line in the rendered formula" > "/dev/stderr"; exit 1 } }
    ' "$work/$name.rb" > "$formula"
    command -v ruby >/dev/null || { echo "render-formula: ruby is required to syntax-check $formula" >&2; exit 1; }
    ruby -c "$formula"

install:
    @uv tool install --reinstall --force .
    @echo "Installed: $(command -v prat)"

install-editable:
    @uv tool install --reinstall --force --editable .
    @echo "Installed (editable): $(command -v prat)"

uninstall:
    @uv tool uninstall pratfall

clean:
    @rm -rf dist build .pytest_cache .cache/pytest htmlcov .coverage .coverage.* coverage.xml

# Run the demo's commands with real agents and save their output to demo/takes
demo-record:
    demo/record.sh

# Render assets/demo.gif by replaying the take saved by demo-record
demo:
    #!/usr/bin/env bash
    set -euo pipefail
    command -v vhs >/dev/null || { echo "install vhs first"; exit 1; }
    [ -x /usr/bin/jq ] || { echo "the replay needs /usr/bin/jq (macOS 15 or later)"; exit 1; }
    [ -f demo/takes/script.sha256 ] || { echo "no take recorded; run just demo-record first"; exit 1; }
    script=$(sed -n '/^# commands:begin$/,/^# commands:end$/p' demo/demo.tape |
        sed -n 's/^Type `\(.*\)`$/\1/p')
    [ "$(printf '%s' "$script" | shasum -a 256 | cut -c1-64)" = "$(cat demo/takes/script.sha256)" ] ||
        { echo "demo.tape changed since the take was recorded; run just demo-record"; exit 1; }
    case "$(vhs --version)" in
        *0.12.0*) echo "vhs 0.12.0 writes no output; upgrade to 0.12.1 or later"; exit 1 ;;
    esac
    export PRAT_DEMO_DIR="$PWD/demo" PRAT_DEMO_MARKER="$PWD/.cache/demo-replayed"
    rm -f .cache/demo.mp4 "$PRAT_DEMO_MARKER" "$PRAT_DEMO_MARKER.missing"
    vhs demo/demo.tape
    if [ -f "$PRAT_DEMO_MARKER.missing" ]; then
        echo "no recorded take for:"; cat "$PRAT_DEMO_MARKER.missing"; echo "run just demo-record first"; exit 1
    fi
    [ -f "$PRAT_DEMO_MARKER" ] || { echo "the replay shim never ran"; exit 1; }
    ffmpeg -y -loglevel error -i .cache/demo.mp4 -vf \
        "mpdecimate=hi=64*2:lo=64:frac=0.1,scale=1000:-1:flags=lanczos,split[a][b];[a]palettegen=stats_mode=diff:max_colors=64[p];[b][p]paletteuse=diff_mode=rectangle:dither=none" \
        -final_delay 500 assets/demo.gif
    echo "Wrote assets/demo.gif ($(du -h assets/demo.gif | cut -f1))"

[positional-arguments]
release *args:
    @curtains "$@"
