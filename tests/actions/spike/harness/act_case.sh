#!/bin/bash
# Run one M0 act case in a fresh guest.
#
# Usage (repository root, under t3-build):
#   t3-build bash tests/actions/spike/harness/act_case.sh LABEL REPO EVENT ACT-ARG...
# Example: ... act_case.sh act-genuine boundary dispatch-boundary.json \
#            workflow_dispatch -W .github/workflows/genuine.yml
# case_args.py validates everything first; an existing case-LABEL or ev-LABEL in $GP_M0_RUN is refused, never
# replaced. GP_M0_PREFLIGHT_ONLY=1 prints the validated plan and stops before creating anything.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd -P)
plan=$(python3 -I "$here/case_args.py" act "$@")
while IFS= read -r line; do
  key=${line%%=*}
  case $key in
    run|label|repo|event_path|work|evidence) printf -v "$key" '%s' "${line#*=}" ;;
    *) echo "unexpected preflight key: $key" >&2; exit 2 ;;
  esac
done <<< "$plan"
if [ "${GP_M0_PREFLIGHT_ONLY:-}" = 1 ]; then
  printf '%s\n' "$plan"
  exit 0
fi
shift 3
mkdir -p -- "$run"
# Exclusive: fails if another invocation claimed the label after preflight. Only this directory is ours to clean.
mkdir -- "$work"
trap 'rm -rf -- "$work/seed"' EXIT
mkdir -p "$work/git/fixture-owner"
python3 -I "$here/verify_fixtures.py" --build "$repo" "$work/git/fixture-owner/$repo.git" > /dev/null
python3 -I -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1]))["payload"]))' "$event_path" > "$work/event.json"
printf '%s\n' "$@" > "$work/act-args"
echo "$repo" > "$work/repo-name"
python3 -I "$here/seed.py" --scenario "$here/scenarios/act" --out "$work/seed" --act --actions --deadline 180 \
  --allow-root "$run" --file "$work/git=git" --file "$work/event.json=event.json" --file "$work/act-args=act-args" \
  --file "$work/repo-name=repo-name" > /dev/null
set +e
python3 -I "$here/vm.py" --seed "$work/seed" --evidence "$evidence" --runtime 240 --label "$label"
status=$?
set -e
exit $status
