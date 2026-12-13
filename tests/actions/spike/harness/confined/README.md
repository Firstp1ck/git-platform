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
| `test_confined.py` | Offline tests: channel, policy, manifest, clean controls K1-K5, N01-N20, reviewed-failure negatives, ledger durability, host start and teardown stubs, supervisor lifecycle, trial completion |

## Commands

FirstpickEOS, always through `t3-build`, one case per call, in order. The parent runs these; nothing here has been run against a VM.

```sh
# Offline tests (no VM)
t3-build timeout 90s python3 -IB -W error::ResourceWarning tests/actions/spike/harness/confined/test_confined.py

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

## Lifecycle rules

These rules came out of an offline repair of regressions the parent reproduced: K1 lost `usr/local/bin/gp-tool` behind 1,264 ISO `/etc` entries, and the archived K4 o2 launch failure had zero samples.

- Workload root: the baseline and the teardown diff use a separate full scan, bounded at 10,000 entries and the 4 MiB hash budget. A truncated or unhashed root snapshot is an error in `workload_root.changes`, never a partial diff. Per-step manifests keep the 300-entry wire limit and the `__truncated__` marker, and `record_oversize` still applies.
- Samples: every step window, including a failed launch, takes one synchronous sample in its `finally` block, with the same counts and read-error handling as the 0.1 s sampler thread, which still runs. Nothing invents a sample.
- Exec proof: the stopped step's full `/proc/PID/cmdline` is recorded as `confinement.argv`, with only the final NUL removed, and must equal the plan's exact argv. The validator also checks the phase records, the supervisor identity (`sup` = `{pid, start}`), and that exec and launch-failure pids are real and differ from the supervisor.
- Effects: hashed only after verified step cleanup, broker quiescence and a finished log drain. Otherwise `step_effects.withheld` is recorded, the job aborts and the validator rejects. A failed cleanup, an unreaped child, a post-step exception, or residue (a leftover step cgroup, an active broker request, an unfinished deadline) skips every later step.
- Teardown: the sampler and broker are joined only if they were started, Docker cleanup runs even when they were not, and the record must show `broker_joined`, `sampler_joined`, `populated == []` and, on the host side, `iso_unchanged`. Exactly one `end` record, at the end.
- K5: QEMU is invoked only after `vm_check` passes. The still-paused guest is ended with HMP `info status` (must be paused) and `quit`, and the launcher must exit 0 within 15 s. The validator requires that `shutdown` record, `qemu_exit == 0`, `timed_out is False`, an untripped watchdog and `cont_sent is False`. A crash, timeout or forced stop is never counted as a withheld permit.
- Monitor: the post-`cont` drain thread is stopped and joined (5 s) before teardown touches the monitor. If it does not stop, the monitor is dropped, the error recorded and success refused; scope cleanup stays bounded.
- Ledger: the parent directory is synced before the first reservation exists, and every entry and run directory is synced after writing. Duplicate indexes and outcomes naming another case are `conflicting_entry`. After a reservation, any failure (run directory, key, QEMU, teardown) still writes a failed outcome when it can, and scratch is removed. A refused reservation or a failed seed also removes scratch. Reservations are never released.
- Curation: `all_pass` means every collected run matches its case. `trial_complete` also needs all five cases in order and durable outcomes (teardown verified, no host errors, validator passed, matching job result). `curate.py` exits 0 only when the trial is complete.

## Limitations and residual gaps

- Not run against a VM. Every check here is offline. The host, the guest supervisor, the Docker path and the HMP acknowledgement are unverified until the parent's clean trial.
- The sampler reads task counts every 0.1 s plus once per step window, and may still miss short-lived processes. Only `pids.peak` and `pids.events` are complete counts.
- The host start path is tested only with stubs: refusal, seed, run directory, key and interrupt failures after reserve. The successful `run_reserved` path, `quit_paused` against real QEMU and the drain join are unverified until the parent's trial.
- A start that fails before QEMU runs records `teardown_verified: false`, so the ledger blocks with `previous_teardown_uncertain` even when nothing was launched. This is conservative by design.
- Residue checks look at the step cgroup tree, broker activity and supervisor state. They do not diff the workload root or the Docker state between steps.
- If the host process is killed (for example by the outer `timeout`) after reserving a start, no outcome is written and the ledger refuses every later start. This is intended and fails closed, but it costs the remaining starts.
- The guest supervisor still uses Python between `fork` and `exec` for the step launch, as in the exploratory trial: an fd shuffle, `PTRACE_TRACEME` and `SIGSTOP`. Only the service fetch moved to a fresh interpreter.
- `cont_ack` shows that QEMU returned to its monitor prompt after `cont`. It is not separate proof that the vCPUs resumed; the guest's first signed record provides that.
- The service fetch runs `nsenter` (util-linux, pinned in `guest_tools_from_iso`) and `python3` from the guest ISO, and sends the same HTTP/1.0 request as before. If either fails, `fetch_rc` is not 0 and K1 is rejected rather than passed.
- The cache files are owner-writable on this host, so read-only means opened `O_RDONLY`, attached `readonly=on`, and hashed before and after the run, not file mode.

This harness never calls the legacy `vm.py`, `run_case` or `act_case`.
