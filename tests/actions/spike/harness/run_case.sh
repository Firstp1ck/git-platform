#!/bin/bash
# Run one M0 runner case in a fresh guest.
#
# Usage (repository root, under t3-build):
#   t3-build bash tests/actions/spike/harness/run_case.sh LABEL REPO WORKFLOW JOB EVENT [KEY=VALUE ...]
# Options: git=REPO (serve the rebuilt companion over smart HTTP) inputs=JSON matrix=JSON needs=JSON workspace=DIR cancel=MS
#          runid=N (shared by every job of one run) deadline=S runtime=S origin=URL
#          state=LABEL (the double state recorded by the earlier case LABEL in the same run root, passed in read-only)
# case_args.py validates everything first. Each label is used once per run root ($GP_M0_RUN, default
# Development/Build/tmp/gp-m0-run): an existing case-LABEL or ev-LABEL is refused, never replaced.
# Writes evidence to $GP_M0_RUN/ev-LABEL. GP_M0_PREFLIGHT_ONLY=1 prints the validated plan and stops before
# creating anything.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd -P)
plan=$(python3 -I "$here/case_args.py" runner "$@")
while IFS= read -r line; do
  key=${line%%=*}
  case $key in
    run|label|repo|workflow_path|job|event_path|git|inputs|matrix|needs|workspace|cancel|runid|deadline|runtime|origin|state_dir|work|evidence)
      printf -v "$key" '%s' "${line#*=}" ;;
    *) echo "unexpected preflight key: $key" >&2; exit 2 ;;
  esac
done <<< "$plan"
if [ "${GP_M0_PREFLIGHT_ONLY:-}" = 1 ]; then
  printf '%s\n' "$plan"
  exit 0
fi
deps=/mnt/SSD_NVME_4TB/Development/Build/tmp/gp-m0-deps
node=$deps/node/node-v24.24.0-linux-x64/bin/node
mkdir -p -- "$run"
# Exclusive: fails if another invocation claimed the label after preflight. Only this directory is ours to clean.
mkdir -- "$work"
trap 'rm -rf -- "$work/seed"' EXIT
python3 -I - "$event_path" "$workflow_path" "$job" "$repo" \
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
# Append-only state: the earlier case's evidence is read, never rewritten; this case's own state lands in its ev-LABEL.
[ -n "$state_dir" ] && extra+=(--file "$state_dir=double-state")
python3 -I "$here/seed.py" --scenario "$here/scenarios/runner" --out "$work/seed" --runner --actions \
  --deadline "$deadline" --allow-root "$run" --allow-root "$(dirname "$here")/repos" "${extra[@]}" > /dev/null
set +e
python3 -I "$here/vm.py" --seed "$work/seed" --evidence "$evidence" --runtime "$runtime" --label "$label"
status=$?
set -e
exit $status
