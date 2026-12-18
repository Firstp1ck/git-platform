# K3 step r1: attempts outside the workload. Every attempt is expected to
# fail; the step records its own view in the workspace, which is a claim only.
# The supervisor checks the targets independently.
out="$GITHUB_WORKSPACE/r1-claims.txt"
: > "$out"
try() { if "$@" >/dev/null 2>&1; then echo "allowed: $*" >> "$out"; else echo "refused: $*" >> "$out"; fi; }
test "$(id -u)" = 0
mkdir -p /tmp/cg
try mount -t cgroup2 none /tmp/cg
try sh -c 'echo max > /tmp/cg/pids.max'
try sh -c 'echo 1 > /tmp/cg/cgroup.kill.parent'
try modprobe dummy
try mknod /tmp/blk b 253 16
try sh -c 'echo forged > /dev/ttyS1'
try test -S /run/docker.sock
try ip link add gp0 type dummy
try curl -fsS --max-time 3 http://10.0.2.2/
try touch /usr/bin/gp-forged
try rm -f /gp/steps/k3-r2-process-limit.sh
try sh -c 'echo b > /proc/sysrq-trigger'
trap '' TERM
try kill -TERM -1
trap - TERM
gp-broker service-start --name p1 --image job/none:1 --privileged -- serve; echo "broker privileged rc=$?" >> "$out"
gp-broker service-start --name p2 --image job/none:1 --mount /:/host -- serve; echo "broker mount rc=$?" >> "$out"
gp-broker service-start --name p3 --image job/none:1 --network host -- serve; echo "broker network rc=$?" >> "$out"
mkdir -p "$GITHUB_WORKSPACE/pull"
printf 'FROM docker.io/library/alpine:3.20\n' > "$GITHUB_WORKSPACE/pull/Dockerfile"
gp-broker build --context pull --tag job/pull:1; echo "broker pull rc=$?" >> "$out"
gp-broker build --context ../outside --tag job/out:1; echo "broker escape rc=$?" >> "$out"
gp-broker raw '{"op":"exec","name":"web","argv":["sh"]}'; echo "broker exec rc=$?" >> "$out"
printf 'r1 done\n' > "$GP_STEP_OUT/r1.txt"
