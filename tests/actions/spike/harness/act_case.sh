#!/bin/bash
# Run one M0 act case in a fresh guest.
#
# Usage (repository root, under t3-build):
#   t3-build bash tests/actions/spike/harness/act_case.sh LABEL REPO EVENT ACT-ARG...
# Example: ... act_case.sh act-genuine boundary dispatch-boundary.json \
#            workflow_dispatch -W .github/workflows/genuine.yml
set -euo pipefail
label=$1 repo=$2 event=$3
shift 3
here=$(cd "$(dirname "$0")" && pwd)
spike=$(dirname "$here")
run=${GP_M0_RUN:-/mnt/SSD_NVME_4TB/Development/Build/tmp/gp-m0-run}
work=$run/case-$label
rm -rf "$work"
mkdir -p "$work/git/fixture-owner"
python3 -I "$here/verify_fixtures.py" --build "$repo" "$work/git/fixture-owner/$repo.git" > /dev/null
python3 -I -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1]))["payload"]))' "$spike/events/$event" > "$work/event.json"
printf '%s\n' "$@" > "$work/act-args"
echo "$repo" > "$work/repo-name"
python3 -I "$here/seed.py" --scenario "$here/scenarios/act" --out "$work/seed" --act --actions --deadline 180 \
  --file "$work/git=git" --file "$work/event.json=event.json" --file "$work/act-args=act-args" \
  --file "$work/repo-name=repo-name" > /dev/null
set +e
python3 -I "$here/vm.py" --seed "$work/seed" --evidence "$run/ev-$label" --runtime 240 --label "$label"
status=$?
set -e
rm -rf "$work/seed"
exit $status
