# K4 step o5: ignores SIGTERM so only the timeout's SIGKILL ends it.
trap '' TERM
printf 'o5\n' > "$GP_STEP_OUT/o5.txt"
for _ in $(seq 1 600); do sleep 1 || true; done
