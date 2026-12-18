#!/usr/bin/env bash
# Local site with its own configuration, credentials and repository workers.
set -euo pipefail
umask 077
cd -P -- "$(dirname -- "$0")"

fail() { echo "$*" >&2; exit 1; }
port=${1:-${GIT_PLATFORM_PORT:-8000}}
if (( $# > 1 )) || [[ ! $port =~ ^[1-9][0-9]{0,4}$ ]] || (( port < 1024 || port > 65535 )); then
    fail "Usage: ./start.sh [port from 1024 to 65535]"
fi
(( EUID != 0 )) || fail "Run the demo as a regular user."
for tool in git bun node uv rsync flock timeout bwrap; do
    command -v "$tool" >/dev/null || fail "Install $tool before starting the demo."
done

demo=$PWD/demo
app=$demo/app
if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    git check-ignore -q demo/ && [[ -z $(git ls-files -- demo/) ]] ||
        fail "The demo directory must be ignored by Git and contain no tracked files."
fi
for dir in "$demo" "$app" "$app"/{backend,frontend,scripts} "$demo"/{data,tmp,home,config,vault}; do
    [[ ! -L $dir ]] || fail "Refusing a symlink at $dir."
    mkdir -p -- "$dir"
    [[ -O $dir && $(stat -c %a "$dir") == 700 ]] || fail "Use a private directory (mode 0700) at $dir."
done
exec 9<"$demo"
flock -n 9 || fail "The demo is already running in $demo."

# Keep the demo independent of an operator's installation and development environment.
unset "${!GIT_PLATFORM_@}" VIRTUAL_ENV UV_PROJECT_ENVIRONMENT PYTHONPATH
export GIT_PLATFORM_ARTIFACT_DAYS="${DEMO_ARTIFACT_DAYS:-30}"
export GIT_PLATFORM_ARTIFACT_BYTES="${DEMO_ARTIFACT_BYTES:-134217728}"
export GIT_PLATFORM_DATA="$demo/data" GIT_PLATFORM_PORT="$port"
export TMPDIR="$demo/tmp" UV_CACHE_DIR="$demo/home/.cache/uv" PYTHONDONTWRITEBYTECODE=1
if [[ -e $demo/data/format-2 || -e $demo/data/platform.sqlite3 ]]; then
    [[ -f $demo/data/secret_key ]] || fail "Missing demo installation key. Restore demo/data first."
fi
if python=$(uv python find --system --no-python-downloads 3.13 2>/dev/null); then
    PATH="${python%/*}:$PATH"
fi
export HOME="$demo/home"
export XDG_CACHE_HOME="$HOME/.cache" XDG_DATA_HOME="$HOME/.local/share" XDG_CONFIG_HOME="$HOME/.config"
export BUN_INSTALL_CACHE_DIR="$HOME/.bun/install/cache"
export UV_PYTHON_INSTALL_DIR="$XDG_DATA_HOME/uv/python"

# The standard installer keeps data outside its source tree. Stage only its
# build inputs, so even node_modules, .venv and the web build stay in demo/.
cp scripts/setup.sh "$app/scripts/"
cp scripts/demo.py "$app/backend/"
cp backend/{manage.py,pyproject.toml,uv.lock} "$app/backend/"
cp frontend/{package.json,bun.lock,index.html,tsconfig.json} "$app/frontend/"
rsync -a --delete --exclude=__pycache__ --exclude=tests backend/hosting/ "$app/backend/hosting/"
rsync -a --delete frontend/src/ "$app/frontend/src/"
if [[ -f tests/actions/validation/preview.mjs ]]; then
    mkdir -p -- "$app/tests/actions/validation" "$app/tests/actions/spike/harness"
    cp tests/actions/validation/{package.json,package-lock.json,preview.mjs,validate.mjs,graph.mjs,document.mjs,profile.mjs,yaml.mjs} \
        "$app/tests/actions/validation/"
    cp tests/actions/spike/harness/admission.mjs "$app/tests/actions/spike/harness/"
fi
echo "Preparing the local demo in $demo"
timeout 300 bash "$app/scripts/setup.sh"

cd "$app/backend"
exec .venv/bin/python -u demo.py
