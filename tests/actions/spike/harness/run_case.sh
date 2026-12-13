#!/bin/bash
# Run one M0 runner case in a fresh guest.
#
# Usage (repository root, under t3-build):
#   t3-build bash tests/actions/spike/harness/run_case.sh LABEL REPO WORKFLOW JOB EVENT [KEY=VALUE ...]
# Options: git=REPO (serve the rebuilt companion over smart HTTP) inputs=JSON matrix=JSON needs=JSON workspace=DIR cancel=MS
#          runid=N (shared by every job of one run) deadline=S runtime=S state=DIR (double state carried between guests
#          through the host; written back after the run) origin=URL
# Writes evidence to $GP_M0_RUN/ev-LABEL (default scratch beneath Development).
set -euo pipefail
label=$1 repo=$2 workflow=$3 job=$4 event=$5
shift 5
inputs='{}' matrix=null needs='{}' workspace='' cancel='' deadline=180 runtime=240 state='' git='' runid='' origin='http://actions.localhost:8080/'
for kv in "$@"; do declare "${kv%%=*}=${kv#*=}"; done
here=$(cd "$(dirname "$0")" && pwd)
spike=$(dirname "$here")
run=${GP_M0_RUN:-/mnt/SSD_NVME_4TB/Development/Build/tmp/gp-m0-run}
deps=/mnt/SSD_NVME_4TB/Development/Build/tmp/gp-m0-deps
node=$deps/node/node-v24.24.0-linux-x64/bin/node
work=$run/case-$label
rm -rf "$work"
mkdir -p "$work"
python3 -I - "$spike/events/$event" "$spike/repos/$repo/.github/workflows/$workflow" "$job" "$repo" \
  "$inputs" "$matrix" "$needs" "$origin" "$runid" > "$work/spec.json" <<'EOF'
import json, sys
event_path, workflow, job, repo, inputs, matrix, needs, origin, run_id = sys.argv[1:]
event = json.load(open(event_path))
payload = event["payload"]
spec = {"workflow": workflow, "job": job, "eventName": event["event_name"], "event": payload,
        "repository": f"fixture-owner/{repo}", "sha": event.get("sha") or payload["after"], "ref": payload.get("ref", "refs/heads/main"),
        "serviceUrl": origin, "inputs": json.loads(inputs) or payload.get("inputs") or {},
        "needs": json.loads(needs), "runId": int(run_id) if run_id else 100 + sum(map(ord, workflow))}
if json.loads(matrix) is not None:
    spec["matrix"] = json.loads(matrix)
print(json.dumps(spec))
EOF
"$node" "$here/runner-job.mjs" "$deps/npm/node_modules" "$work/spec.json" > "$work/job.json"
echo "$repo" > "$work/repo-name"
extra=(--file "$work/job.json=job.json" --file "$work/repo-name=repo-name")
[ -n "$workspace" ] && extra+=(--file "$workspace=workspace")
[ -n "$cancel" ] && { echo "$cancel" > "$work/cancel-after-ms"; extra+=(--file "$work/cancel-after-ms=cancel-after-ms"); }
if [ -n "$git" ]; then
  mkdir -p "$work/git/fixture-owner"
  python3 -I "$here/verify_fixtures.py" --build "$git" "$work/git/fixture-owner/$git.git" > /dev/null
  extra+=(--file "$work/git=git")
fi
[ -n "$state" ] && [ -d "$state" ] && extra+=(--file "$state=double-state")
python3 -I "$here/seed.py" --scenario "$here/scenarios/runner" --out "$work/seed" --runner --actions \
  --deadline "$deadline" "${extra[@]}" > /dev/null
set +e
python3 -I "$here/vm.py" --seed "$work/seed" --evidence "$run/ev-$label" --runtime "$runtime" --label "$label"
status=$?
set -e
if [ -n "$state" ] && [ -d "$run/ev-$label/diagnostics/diag/double-state" ]; then
  rm -rf "$state"
  cp -a "$run/ev-$label/diagnostics/diag/double-state" "$state"
fi
rm -rf "$work/seed"
exit $status
