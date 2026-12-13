# Confined Linux prototype harness

A prototype only: not M1, not certification and not a production executor. The frozen inputs are in [fixture/](fixture/): the profile, cases, negatives, pins, trust diagram and step scripts. Their digests are in `tests/actions/compatibility/confined.json`. Results are in [`../../evidence/confined/`](../../evidence/confined/README.md).

This revision runs only the clean trial recorded in [clean-20261214/spec.json](clean-20261214/spec.json): five starts, K5, K1, K2, K3, K4, once each, with K3 using the benign r1 variant. The 15 exploratory starts of 13 December stay exploratory. Their host records use format 1, which this validator and `curate.py` refuse.

| File | Role |
|---|---|
| `clean.py` | Owns the clean-trial inputs: checks the spec pin, the frozen manifest, the exact fixture file set and the K3 variant pin, and builds the plan both host and validator use |
| `ledger.py` | Fixed, durable start ledger: exclusive files, cap of five, fixed order, refuses anything consumed, unknown, conflicting or uncertain |
| `host.py` | Reserves the start, builds the seed, starts QEMU paused in a `t3build.slice` scope, verifies limits, devices, storage and I/O, sends the acknowledged permit, runs a watchdog, copies bounded serial output, verifies teardown and records the outcome |
| `supervisor.py` | Trusted guest supervisor (outer UID 0): job disk, job cgroup, broker-only dockerd, network holder, ptrace exec proof, wait, cancel and timeout, cleanup, effects, signed records, setup/cleanup/job/log budgets |
| `gp-enter.c` | Static launcher: joins the step cgroup and holder netns, builds the mount tree, maps UID 0 to 100000, sets `no_new_privs`, execs the step shell |
| `policy.py` | Broker request and Dockerfile rules and the fixed docker argument vectors |
| `gp-broker` | Untrusted workload client for the broker socket |
| `records.py` | Signed record channel format (`GPC1`, HMAC-SHA256), 65,536-character payload limit, 4 MiB channel limit |
| `validate.py` | Verdict from the host record, channel and key against the frozen cases and the clean spec |
| `curate.py` | Writes the Git evidence summary from the ledger: whitelisted fields only, refuses private paths and keys |
| `test_confined.py` | Offline tests: channel, policy, manifest, clean controls K1-K5, N01-N20, reviewed-failure negatives, ledger, host teardown stubs, supervisor helpers |

## Commands

FirstpickEOS, always through `t3-build`, one case per call, in order. The parent runs these; nothing here has been run against a VM.

```sh
# Offline tests (no VM)
t3-build timeout 90s python3 -IB tests/actions/spike/harness/confined/test_confined.py

# Read-only preflight for the next case: inputs, ledger next start, cache pins, running guests, io.max, tools
t3-build timeout 300s python3 -IB tests/actions/spike/harness/confined/host.py --preflight --case K5

# One start. Consumes ledger start 00 before QEMU is invoked, whatever happens next.
t3-build timeout 3600s python3 -IB tests/actions/spike/harness/confined/host.py --case K5

# Re-check a finished start (read-only)
L=/mnt/SSD_NVME_4TB/Development/Reviews/git-platform-confined-20261214-clean
t3-build timeout 120s python3 -IB tests/actions/spike/harness/confined/validate.py "$L/00-K5" K5

# After the last start: the Git summary
t3-build timeout 300s python3 -IB tests/actions/spike/harness/confined/curate.py \
  tests/actions/spike/evidence/confined/clean-20261214.json --commit "$(git rev-parse HEAD)"
```

The next cases are K1, K2, K3 and K4, with start indexes 01 to 04. Run the preflight before each start. Do not start the next case unless the previous `host.py` exited 0. A refused or failed start blocks the ledger by design; the harness offers no reset.

`host.py` exits 0 when the validator passes and teardown was verified, 1 otherwise, and 2 when it refused before reserving a start. It has no option to change the ledger, label, evidence directory or case order. The private ledger directory (mode 0700) holds `authorization.json`, `NN-CASE.reserved`, `NN-CASE.outcome`, and per start `NN-CASE/` with `run.key` (0600), `host-record.json`, `verdict.json`, `channel.bin` and `console.log`. None of these go into Git.

## Budgets and bounds

- Guest: setup 120 s, cleanup 60 s, job 1800 s, 4 MiB of step logs in total. Bytes past the log budget are counted and discarded, and the overflow is recorded. Every broker Docker call is clamped to the active step's and the job's deadline.
- Host: the watchdog stops the scope at setup + job + cleanup + 180 s boot margin (2160 s), or as soon as a serial file passes 4 MiB. Systemd's `RuntimeMaxSec` stops it 30 s later as a backstop. Serial copies read at most 4 MiB + 1 byte. Helper calls all have timeouts, and QEMU's stderr is drained into a 4 KiB tail.
- Teardown: each step is isolated and its error recorded. The VM directory is deleted only after `pgrep` (exit 1, no output), `systemctl --user show` (exit 0, `not-found`/`inactive`/`dead`) and `virsh list` (exit 0, name absent) prove absence; otherwise it is kept.

## Limitations and residual gaps

- Not run against a VM. Every check here is offline. The host, the guest supervisor, the Docker path and the HMP acknowledgement are unverified until the parent's clean trial.
- The sampler reads task counts every 0.1 s and may miss short-lived processes. Only `pids.peak` and `pids.events` are complete counts.
- If the host process is killed (for example by the outer `timeout`) after reserving a start, no outcome is written and the ledger refuses every later start. This is intended and fails closed, but it costs the remaining starts.
- The guest supervisor still uses Python between `fork` and `exec` for the step launch, as in the exploratory trial: an fd shuffle, `PTRACE_TRACEME` and `SIGSTOP`. Only the service fetch moved to a fresh interpreter.
- `cont_ack` shows that QEMU returned to its monitor prompt after `cont`. It is not separate proof that the vCPUs resumed; the guest's first signed record provides that.
- The service fetch runs `nsenter` (util-linux, pinned in `guest_tools_from_iso`) and `python3` from the guest ISO, and sends the same HTTP/1.0 request as before. If either fails, `fetch_rc` is not 0 and K1 is rejected rather than passed.
- The cache files are owner-writable on this host, so read-only means opened `O_RDONLY`, attached `readonly=on`, and hashed before and after the run, not file mode.

This harness never calls the legacy `vm.py`, `run_case` or `act_case`.
