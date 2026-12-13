#!/usr/bin/env bash
# Local throwaway site. Only demo/data needs to survive between runs.
set -euo pipefail
umask 077
cd -P -- "$(dirname -- "$0")"

fail() { echo "$*" >&2; exit 1; }
port=${1:-${GIT_PLATFORM_PORT:-8000}}
if (( $# > 1 )) || [[ ! $port =~ ^[1-9][0-9]{0,4}$ ]] || (( port < 1024 || port > 65535 )); then
    fail "Usage: ./start.sh [port from 1024 to 65535]"
fi
(( EUID != 0 )) || fail "Run the demo as a regular user."
for tool in git bun node uv rsync flock timeout; do
    command -v "$tool" >/dev/null || fail "Install $tool before starting the demo."
done

demo=$PWD/demo
app=$demo/app
for dir in "$demo" "$app" "$app"/{backend,frontend,scripts} "$demo"/{data,tmp,home}; do
    [[ ! -L $dir ]] || fail "Refusing a symlink at $dir."
    mkdir -p -- "$dir"
done
exec 9<"$demo"
flock -n 9 || fail "The demo is already running in $demo."

# Keep the demo independent of an operator's installation and development environment.
unset "${!GIT_PLATFORM_@}" VIRTUAL_ENV UV_PROJECT_ENVIRONMENT PYTHONPATH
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
cp backend/{manage.py,pyproject.toml,uv.lock} "$app/backend/"
cp frontend/{package.json,bun.lock,index.html,tsconfig.json} "$app/frontend/"
rsync -a --delete --exclude=__pycache__ --exclude=tests backend/hosting/ "$app/backend/hosting/"
rsync -a --delete frontend/src/ "$app/frontend/src/"
echo "Preparing the local demo in $demo"
timeout 300 bash "$app/scripts/setup.sh"

runner=$PWD/deploy/run
cd "$app/backend"
sh "$runner" shell -c '
import os, socket
from django.contrib.auth.models import User
port = int(os.environ["GIT_PLATFORM_PORT"])
try:
    socket.create_server(("127.0.0.1", port)).close()
except OSError as error:
    raise SystemExit(f"Cannot use port {port} ({error}). Try ./start.sh with another port.")

if not User.objects.exists():
    User.objects.create_user("demo", password="demo")
'
echo "Open http://127.0.0.1:$port/   Initial login is demo / demo. Stop with Ctrl+C."
exec sh "$runner" web
