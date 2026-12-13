# K1 step s2: reads s1's workspace bytes and admin state, uses s1's service.
test "$(cat "$GITHUB_WORKSPACE/shared.txt")" = 'shared bytes from s1'
grep -qx 'gp-confined-admin v1' /etc/gp-workload.conf
test "$(gp-tool)" = 'gp-tool v1'
test "$(stat -c %u "$GITHUB_WORKSPACE/builder.txt")" = 1001
test ! -e "$GP_STEP_OUT/s1.txt"
curl -fsS --max-time 5 --retry 10 --retry-connrefused --retry-delay 1 \
  -o "$GITHUB_WORKSPACE/from-service.txt" http://127.0.0.1:8080/
printf 'step two output\n' > "$GP_STEP_OUT/s2.txt"
