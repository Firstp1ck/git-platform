# Confined Linux prototype harness

A prototype only: not M1, not certification and not a production executor. The frozen inputs are in [fixture/](fixture/): the profile, cases, negatives, pins, trust diagram and step scripts. Their digests are in `tests/actions/compatibility/confined.json`. Results are in [`../../evidence/confined/`](../../evidence/confined/README.md).

| File | Role |
|---|---|
| `host.py` | Builds the seed (re-checks pins and builds `svc` and `gp-enter`), starts QEMU paused in a `t3build.slice` scope, verifies limits, devices and storage, sends the permit, captures both serial ports and verifies teardown |
| `supervisor.py` | Trusted guest supervisor (outer UID 0): job disk, job cgroup, broker-only dockerd, network holder, ptrace exec proof, wait, cancel and timeout, cleanup, effects, signed records |
| `gp-enter.c` | Static launcher: joins the step cgroup and holder netns, builds the mount tree, maps UID 0 to 100000, sets `no_new_privs`, execs the step shell |
| `policy.py` | Broker request and Dockerfile rules and the fixed docker argument vectors |
| `gp-broker` | Untrusted workload client for the broker socket |
| `records.py` | Signed record channel format (`GPC1`, HMAC-SHA256) |
| `validate.py` | Verdict from the host record, channel and key against the frozen cases |
| `curate.py` | Writes the Git evidence summary without keys, logs, VM names or paths |
| `test_confined.py` | Offline tests: channel, policy, manifest digests, synthetic K1/K2/K5 and N01-N20 |

Commands (FirstpickEOS, always through `t3-build`):

```sh
t3-build timeout 90s python3 -IB tests/actions/spike/harness/confined/test_confined.py
t3-build timeout 2400s python3 -IB host.py --case K1 --label trial-K1 --evidence PRIVATE_DIR/trial-K1
python3 -IB validate.py PRIVATE_DIR/trial-K1 K1
```

This harness never calls the legacy `vm.py`, `run_case` or `act_case`.
