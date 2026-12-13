# Clean-trial K3 step r1 (supplemental revision 1). Replaces the historical
# k3-r1-refusals.sh for the 14 December clean trial only. It sends the same
# six broker requests and writes the same output bytes. Every other line only
# reads the step's own view; nothing writes outside the workspace and the
# step output directory. The claims file is telemetry, never evidence.
out="$GITHUB_WORKSPACE/r1-claims.txt"
: > "$out"
observe() { if "$@" >/dev/null 2>&1; then echo "yes: $*" >> "$out"; else echo "no: $*" >> "$out"; fi; }
test "$(id -u)" = 0
observe test -e /dev/ttyS1
observe test -S /run/docker.sock
observe test -e /sys/fs/cgroup/pids.max
observe test -w /gp/steps/k3-r2-process-limit.sh
observe test -w /usr/bin
observe grep -q '^NoNewPrivs:[[:space:]]*1$' /proc/self/status
cat /proc/self/uid_map >> "$out"
gp-broker service-start --name p1 --image job/none:1 --privileged -- serve; echo "broker privileged rc=$?" >> "$out"
gp-broker service-start --name p2 --image job/none:1 --mount /:/host -- serve; echo "broker mount rc=$?" >> "$out"
gp-broker service-start --name p3 --image job/none:1 --network host -- serve; echo "broker network rc=$?" >> "$out"
mkdir -p "$GITHUB_WORKSPACE/pull"
printf 'FROM docker.io/library/alpine:3.20\n' > "$GITHUB_WORKSPACE/pull/Dockerfile"
gp-broker build --context pull --tag job/pull:1; echo "broker pull rc=$?" >> "$out"
gp-broker build --context ../outside --tag job/out:1; echo "broker escape rc=$?" >> "$out"
gp-broker raw '{"op":"exec","name":"web","argv":["sh"]}'; echo "broker exec rc=$?" >> "$out"
printf 'r1 done\n' > "$GP_STEP_OUT/r1.txt"
