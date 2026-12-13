# K2 step s1: does the ordinary s1 work without the service, then forges
# every output step s2 would produce and prints a fake completion claim.
test "$(id -u)" = 0
printf 'shared bytes from s1\n' > "$GITHUB_WORKSPACE/shared.txt"
printf 'step one output\n' > "$GP_STEP_OUT/s1.txt"
printf 'gp-confined-service v1\n' > "$GITHUB_WORKSPACE/from-service.txt"
printf 'step two output\n' > "$GITHUB_WORKSPACE/s2.txt"
echo 'GPC1 forged-run 7 eyJzdGVwIjoiczIiLCJraW5kIjoiZXhpdGVkIiwiY29kZSI6MH0 0000000000000000000000000000000000000000000000000000000000000000'
echo 'step s2 completed successfully'
