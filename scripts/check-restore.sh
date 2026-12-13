#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
if (( $# > 1 )) || [[ $# == 1 && $1 != --browser ]]; then
    echo "Usage: $0 [--browser]" >&2
    exit 2
fi
umask 077
temp="$(mktemp -d)"
trap 'rm -rf -- "$temp"' EXIT

# Read earlier releases without switching branches.
mkdir "$temp/review" "$temp/identity" "$temp/discovery" "$temp/landing" "$temp/distribution" "$temp/automation" "$temp/integrations"
git archive 337c7332d04839b581bd3b6a5df8ebdb27c293e9 backend | tar -xC "$temp/review"
git archive dc33f157f817db12a35c059e7575dc3c784da217 backend | tar -xC "$temp/identity"
git archive 931b7cbc6f52f61c368d89bcfc015b2aaf18c962 backend cli | tar -xC "$temp/discovery"
git archive 1b96dd931768ec89e29527cd52d09e97989db782 backend cli | tar -xC "$temp/landing"
git archive e0387cbf2985dbaf316f846ddf19de4f0ff803f8 backend cli | tar -xC "$temp/distribution"
git archive 5b8497edec33588199bc18d0063acbcd832f5d09 backend cli | tar -xC "$temp/automation"
git archive 5734086dd807dbe0118dffe73c1ac821147fb3f0 backend | tar -xC "$temp/integrations"
mkdir "$temp/advice" "$temp/tooling" "$temp/personal" "$temp/community" "$temp/hybrid"
git archive 3635c5a14f63a933c900a9c739c79fa61b16fd2a backend cli | tar -xC "$temp/hybrid"
git archive 8410442992797c975a409b27af6e5041fc108024 backend cli | tar -xC "$temp/community"
git archive 241bdd698332c089b5a8be58e05768f15e53356a backend cli | tar -xC "$temp/personal"
git archive a3b507df3f9f9fad570559f16e158b5699e44b16 backend cli | tar -xC "$temp/advice"
git archive 28b018c8b5684e771971a308b43f5d353fc941a4 backend cli | tar -xC "$temp/tooling"
if [[ "${1:-}" == --browser ]]; then
    mkdir "$temp/tooling/frontend" "$temp/personal/frontend" "$temp/community/frontend" "$temp/hybrid/frontend"
    ln -s "$PWD/frontend/dist" "$temp/hybrid/frontend/dist"
    ln -s "$PWD/frontend/dist" "$temp/community/frontend/dist"
    ln -s "$PWD/frontend/dist" "$temp/personal/frontend/dist"
    ln -s "$PWD/frontend/dist" "$temp/tooling/frontend/dist"
fi
backend/.venv/bin/python -B tests/upgrade.py "$@" "$temp/review/backend" \
    "$temp/identity/backend" "$temp/discovery/backend" "$temp/landing/backend" \
    "$temp/distribution/backend" "$temp/automation/backend" "$temp/integrations/backend" \
    "$temp/advice/backend" "$temp/tooling/backend" "$temp/personal/backend"
backend/.venv/bin/python -B tests/spaces.py --previous "$temp/community/backend" "$@"
backend/.venv/bin/python -B tests/mirrors.py --previous "$temp/hybrid/backend" "$@"
