# K3 step r3: runs after the limit was reached and after r1 tried to delete
# this step's neighbour. Only checks its own fresh view.
test ! -e "$GP_STEP_OUT/r2.txt"
printf 'r3 done\n' > "$GP_STEP_OUT/r3.txt"
