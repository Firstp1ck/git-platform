# act scenario: pinned act 0.2.99 in host (self-hosted) mode inside the guest.
# The seed provides /mnt/act/act, /mnt/scenario/git (bare companion repo),
# /mnt/scenario/event.json and /mnt/scenario/act-args (one argument per line).
set -u
repo=$(cat /mnt/scenario/repo-name)
export HOME=/root
printf -- '-P ubuntu-latest=-self-hosted\n' > /root/.actrc
git clone -q "/mnt/scenario/git/fixture-owner/$repo.git" "/tmp/src/$repo"
cd "/tmp/src/$repo"
mapfile -t args < /mnt/scenario/act-args
echo "act_version=$(/mnt/act/act --version)"
echo "act_start=$(date +%s.%N)"
/mnt/act/act "${args[@]}" --eventpath /mnt/scenario/event.json --action-offline-mode \
  --github-instance actions.localhost --json > /tmp/diag/act.jsonl 2> /tmp/diag/act.stderr
rc=$?
echo "act_end=$(date +%s.%N) act_rc=$rc"
ws=$(find /root/.cache/act -type d -name evidence -prune -print 2>/dev/null | head -1)
if [ -n "$ws" ]; then echo "$(dirname "$ws")" > /tmp/export-root; else echo "/tmp/src/$repo" > /tmp/export-root; fi
cat /tmp/export-root
ps -eo pid,ppid,stat,etimes,cmd > /tmp/diag/ps-after.txt
exit $rc
