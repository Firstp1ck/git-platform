# Runner worker scenario: one job message, one Runner.Worker, a local double.
# The seed provides /mnt/runner (pinned release), /mnt/harness and
# /mnt/scenario/job.json; /mnt/scenario/cancel-after-ms is optional.
set -u
R=/tmp/runner
mkdir -p "$R/externals"
cp -a /mnt/runner/bin "$R/"
cp -a /mnt/runner/externals/node24 "$R/externals/"
repo=$(cat /mnt/scenario/repo-name)
cat > "$R/.runner" <<JSON
{"agentId":1,"agentName":"gp-m0-guest","poolId":1,"poolName":"m0","serverUrl":"http://actions.localhost:8080/","gitHubUrl":"http://actions.localhost:8080/fixture-owner/$repo","workFolder":"_work","disableUpdate":true,"ephemeral":true}
JSON
ldconfig -p | grep -q libicuuc || export DOTNET_SYSTEM_GLOBALIZATION_INVARIANT=1
echo "icu_invariant=${DOTNET_SYSTEM_GLOBALIZATION_INVARIANT:-0}"
[ -d /mnt/scenario/double-state ] && cp -a /mnt/scenario/double-state /tmp/double-state
[ -d /mnt/scenario/git ] && cp -a /mnt/scenario/git /tmp/git-repos
node /mnt/harness/double.mjs 8080 /tmp/diag/double.jsonl /tmp/double-state &
double_pid=$!
for _ in $(seq 1 50); do [ -s /tmp/diag/double.jsonl ] && break; sleep 0.1; done
if [ -d /mnt/scenario/workspace ]; then
  mkdir -p "$R/_work/$repo"
  cp -a /mnt/scenario/workspace "$R/_work/$repo/$repo"
fi
mkfifo /tmp/p_in /tmp/p_out
node /mnt/harness/worker-driver.mjs /tmp/p_in /tmp/p_out /mnt/scenario/job.json $(cat /mnt/scenario/cancel-after-ms 2>/dev/null) &
driver_pid=$!
echo "worker_start=$(date +%s.%N)"
"$R/bin/Runner.Worker" spawnclient 3 4 3</tmp/p_in 4<>/tmp/p_out
rc=$?
echo "worker_end=$(date +%s.%N) worker_rc=$rc"
# Stop the double and the driver before the state copy and process snapshot,
# so the diagnostics are not taken while they still write. Bounded: TERM,
# up to 5 s, then KILL; wait then only reaps.
kill -TERM "$driver_pid" "$double_pid" 2>/dev/null
for _ in $(seq 1 50); do
  kill -0 "$driver_pid" 2>/dev/null || kill -0 "$double_pid" 2>/dev/null || break
  sleep 0.1
done
kill -KILL "$driver_pid" "$double_pid" 2>/dev/null
wait "$driver_pid"; driver_rc=$?
wait "$double_pid"; double_rc=$?
echo "helpers_stopped driver_rc=$driver_rc double_rc=$double_rc"
echo "$R/_work/$repo/$repo" > /tmp/export-root
(cd "$R/_work/$repo/$repo" 2>/dev/null && find . -path ./.git -prune -o -type f -print0 | sort -z | xargs -0 -r sha256sum) > /tmp/diag/workspace-sha256.txt
cp -a "$R/_diag" /tmp/diag/runner_diag 2>/dev/null
cp -a /tmp/double-state /tmp/diag/double-state 2>/dev/null
ps -eo pid,ppid,stat,etimes,cmd > /tmp/diag/ps-after.txt
# TaskResultUtil return codes: 100 succeeded, 101 succeeded with issues,
# 102 failed, 103 canceled, 104 skipped, 105 abandoned. The guest report
# uses 0 for success so every engine shares one report contract.
case $rc in 100|101) exit 0 ;; *) exit $rc ;; esac
