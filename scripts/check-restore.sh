#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
temp="$(mktemp -d)"
trap 'rm -rf -- "$temp"' EXIT

# Read the review, identity and discovery releases without switching branches.
mkdir "$temp/review" "$temp/identity" "$temp/discovery"
git archive 337c7332d04839b581bd3b6a5df8ebdb27c293e9 backend | tar -xC "$temp/review"
git archive dc33f157f817db12a35c059e7575dc3c784da217 backend | tar -xC "$temp/identity"
git archive 931b7cbc6f52f61c368d89bcfc015b2aaf18c962 backend cli | tar -xC "$temp/discovery"
backend/.venv/bin/python -B tests/upgrade.py "$temp/review/backend" \
    "$temp/identity/backend" "$temp/discovery/backend"
