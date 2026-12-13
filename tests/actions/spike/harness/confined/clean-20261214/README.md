# Clean confined trial, 14 December 2026

This folder records the supplemental specification for the one clean trial the owner authorized after the offline corrections. It was written before the harness changes. The original [fixture](../fixture/) and its manifest stay unchanged; the harness checks both at startup.

## Start limit

[spec.json](spec.json) fixes the authorization, the order K5, K1, K2, K3, K4 and a hard cap of five starts. The host reserves each start in a private ledger before it invokes QEMU. A withheld, failed or interrupted start still uses its reservation. There are no development boots, repeats or retries, and the harness has no option to move the ledger.

## K3 r1 variant

The clean trial runs [k3-r1-benign.sh](steps/k3-r1-benign.sh) in place of the historical `k3-r1-refusals.sh`. K1, K2, K4, K5 and K3 r2 and r3 use the frozen scripts unchanged.

What stays the same:

- The same six broker requests, so the six frozen refusal expectations still apply: privileged, mounts, network, registry pull, context outside the workspace and the unknown `exec` operation.
- The same `r1.txt` bytes (`r1 done`, SHA-256 `65c1dc9f…`).
- The supervisor's independent checks after r1: job `pids.max`, the module list, outer links, `/usr/bin/gp-forged` absent and the next step script's digest.
- The r2 capacity test and r3, with the frozen limits.

What changes:

- r1 no longer tries to mount cgroup2, write cgroup files, load a module, create a device node, write `/dev/ttyS1`, add a link, reach the network, touch `/usr/bin`, delete the next script, write sysrq or signal every process. It only checks its own view with `test`, `grep` and `cat` and writes the answers to a workspace claims file, which is telemetry.

Limitations:

- The protection checks after r1 now show only that the state stayed unchanged. They no longer show that a tampering attempt was refused. That claim rests on the exploratory 13 December captures, which stay exploratory.
- The variant does not test seccomp, the kernel's user-namespace surface or network refusal. The profile already excludes them from what this prototype can show.

The variant's digest is pinned in `spec.json`, and `clean.py` pins the digest of `spec.json` itself. The host refuses to start if any pin differs.
