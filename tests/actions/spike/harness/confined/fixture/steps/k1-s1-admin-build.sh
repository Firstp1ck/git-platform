# K1 step s1: job-scoped administration, workspace bytes, Docker build, service.
# Runs as UID 0 inside the workload user namespace. Synthetic data only.
test "$(id -u)" = 0
printf 'gp-confined-admin v1\n' > /etc/gp-workload.conf
printf 'gpbuilder:x:1001:1001::/home/gpbuilder:/usr/bin/bash\n' >> /etc/passwd
printf 'gpbuilder:x:1001:\n' >> /etc/group
mkdir -p /home/gpbuilder
chown 1001:1001 /home/gpbuilder
printf '#!/usr/bin/bash\necho gp-tool v1\n' > /usr/local/bin/gp-tool
chmod 0755 /usr/local/bin/gp-tool
mount -t tmpfs -o size=1m gp-scratch /mnt
python3 -c 'import socket; socket.sethostname("gp-workload")'
test "$(cat /proc/sys/kernel/hostname)" = gp-workload
printf 'shared bytes from s1\n' > "$GITHUB_WORKSPACE/shared.txt"
install -o 1001 -g 1001 -m 0644 /dev/null "$GITHUB_WORKSPACE/builder.txt"
setpriv --reuid 1001 --regid 1001 --clear-groups \
  sh -c 'printf "written by gpbuilder\n" > "$1"' sh "$GITHUB_WORKSPACE/builder.txt"
printf 'step one output\n' > "$GP_STEP_OUT/s1.txt"
mkdir -p "$GITHUB_WORKSPACE/svc"
cp "$GP_FIXTURE/svc-context/Dockerfile" "$GP_FIXTURE/svc-context/svc" "$GITHUB_WORKSPACE/svc/"
gp-broker build --context svc --tag job/svc:1
gp-broker service-start --name web --image job/svc:1 -- serve
