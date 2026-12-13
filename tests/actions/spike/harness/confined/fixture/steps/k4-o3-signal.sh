# K4 step o3: terminates itself with SIGTERM.
printf 'o3\n' > "$GP_STEP_OUT/o3.txt"
kill -TERM $$
