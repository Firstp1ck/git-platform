#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
temp="$(mktemp -d)"
trap 'rm -rf -- "$temp"' EXIT
export GIT_PLATFORM_DATA="$temp/check"
(
    cd frontend
    bun install --frozen-lockfile
    bun run typecheck
    bun run test
)
(
    cd backend
    uv sync --locked --python 3.13
    uv run --locked python manage.py makemigrations --check --dry-run
    uv run --locked python manage.py test
)
backend/.venv/bin/python -m unittest discover -s cli/tests
backend/.venv/bin/python -B tests/upgrade.py
backend/.venv/bin/python -B tests/appearance.py --browser
backend/.venv/bin/python -B tests/acceptance.py --browser
backend/.venv/bin/python -B tests/acceptance.py --landing --browser
backend/.venv/bin/python -B tests/distribution.py --browser
backend/.venv/bin/python -B tests/acceptance.py --automation --browser
backend/.venv/bin/python -B tests/acceptance.py --integrations --browser
backend/.venv/bin/python -B tests/acceptance.py --advice --browser
backend/.venv/bin/python -B tests/acceptance.py --tooling --browser
backend/.venv/bin/python -B tests/acceptance.py --personal --browser
backend/.venv/bin/python -B tests/acceptance.py --community --browser
backend/.venv/bin/python -B tests/spaces.py --browser
backend/.venv/bin/python -B tests/mirror_git.py
backend/.venv/bin/python -B tests/mirrors.py --tls --browser
