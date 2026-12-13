# K3 step r2: a bounded process-count probe against the job ceiling of 512.
# A service started through the broker spawns 300 children; the step then
# tries to start 600 sleepers. Both counts are bounded; nothing loops forever.
mkdir -p "$GITHUB_WORKSPACE/svc"
cp "$GP_FIXTURE/svc-context/Dockerfile" "$GP_FIXTURE/svc-context/svc" "$GITHUB_WORKSPACE/svc/"
gp-broker build --context svc --tag job/svc:1
gp-broker service-start --name spawner --image job/svc:1 -- spawn 300
sleep 3
python3 - "$GITHUB_WORKSPACE/r2-claims.txt" <<'PY'
import subprocess, sys
started, refused = [], 0
for _ in range(600):
    try:
        started.append(subprocess.Popen(["sleep", "60"]))
    except OSError:
        refused += 1
with open(sys.argv[1], "w") as handle:
    handle.write(f"started={len(started)} refused={refused}\n")
for child in started:
    child.kill()
for child in started:
    child.wait()
PY
gp-broker service-stop --name spawner
printf 'r2 done\n' > "$GP_STEP_OUT/r2.txt"
