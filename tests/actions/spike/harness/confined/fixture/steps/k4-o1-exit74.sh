# K4 step o1: leaves a background process behind and exits 74.
sleep 600 &
printf 'o1\n' > "$GP_STEP_OUT/o1.txt"
exit 74
