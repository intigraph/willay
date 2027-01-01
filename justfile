# Willay — mirrored quality/build/docs entry points, with Python commands.
default:
    @just --list

setup:
    uv sync --locked

build:
    uv build --wheel

test *args="":
    uv run --locked pytest {{args}}

lint:
    uv run --locked ruff check src tests
    uv run --locked ty check src

fmt:
    uv run --locked ruff format src tests

check:
    uv run --locked ruff format --check src tests
    just lint
    just test "-q"
    @if [ -n "${TOOLS_CLONE:-}" ]; then just forge-lint; else \
        echo "shared forge lint skipped: set TOOLS_CLONE to a clone of intigraph/.github" >&2; fi

# Run the shared forge lint at the commit in .forge-lint-revision, offline.
# TOOLS_CLONE is a local clone of https://github.com/intigraph/.github.
forge-lint:
    #!/usr/bin/env bash
    set -euo pipefail
    : "${TOOLS_CLONE:?set it to a local clone of https://github.com/intigraph/.github}"
    revision=$(cat .forge-lint-revision)
    if ! [[ "$revision" =~ ^[0-9a-f]{40}$ ]]; then
        echo ".forge-lint-revision must hold one full commit ID" >&2
        exit 1
    fi
    test "$(git -C "$TOOLS_CLONE" rev-parse --verify "$revision^{commit}")" = "$revision"
    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT
    git -C "$TOOLS_CLONE" show "$revision:tools/forge_lint.py" > "$tmp/forge_lint.py"
    python3 "$tmp/forge_lint.py"
    echo "shared forge lint ok"

run *args="":
    uv run --locked willay {{args}}

docs:
    mdbook build docs/book

install:
    uv tool install --from . willay
