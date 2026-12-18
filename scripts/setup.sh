#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ -z "${GIT_PLATFORM_DATA:-}" || "$GIT_PLATFORM_DATA" != /* ]]; then
    echo 'Set GIT_PLATFORM_DATA to an absolute directory outside the checkout.' >&2
    exit 2
fi
case "$(realpath -m -- "$GIT_PLATFORM_DATA")/" in
    "$PWD/"*) echo "Data must be outside the checkout." >&2; exit 2 ;;
esac
umask 077
(
    cd frontend
    bun install --frozen-lockfile
    bun run build
)
if [[ -f tests/actions/validation/package.json && ! -d tests/actions/validation/node_modules/@actions/workflow-parser ]]; then
    (
        cd tests/actions/validation
        if command -v npm >/dev/null 2>&1; then
            npm ci --omit=dev --ignore-scripts
        else
            bun install --production --no-save --ignore-scripts
        fi
    )
fi
(
    cd backend
    uv sync --locked --python 3.13
    uv run --locked python manage.py migrate --noinput
)
