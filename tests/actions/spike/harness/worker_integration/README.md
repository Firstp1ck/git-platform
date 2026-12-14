# Worker integration harness

This harness adapts the stock GitHub `Runner.Worker` 2.339.0 so that every step it starts goes through the protected supervisor. The Worker binary is not modified. The frozen cases, pins, trust diagram and budget in `frozen/` were committed before any of this code existed, and the code reads them without changing them. The decision record is `../../evidence/worker_integration/decision.md`.

The [first KVM trial](../../evidence/worker_integration/trial-2026-12-14.md) at `55c8f1b` passed permit refusal and checkout with a composite action. The supervisor refused both local Node entries in W03. The ledger stopped at W04 after the artifact upload failed. The eight remaining cases did not run. Use the saved-run command below to replay the evidence. The original ledger is closed.

The [offline review](../../../../../plans/planned/github-actions.md#offline-worker-corrections-after-w04) verified the Worker's local action paths and the gateway's artifact, cache and archive URLs. The original upload exception was unavailable.

On 14 December the owner authorized a [second trial](../../../../../plans/planned/github-actions.md#second-worker-trial) of the same 12 frozen cases in a fresh ledger. The [second trial](../../evidence/worker_integration/trial2-2026-12-14.md) at `9b25e00` used all 12 starts and every case matched its frozen expectation, including W03 and W04. That ledger is complete and admits no further start.

On 14 December the owner settled the runner language on a Rust replacement (`tests/actions/spike/rust_worker/`, MIT-licensed, zero .NET files) and authorized a [third trial](../../../../../plans/planned/github-actions.md#third-worker-trial-rust-replacement). `trial.json` names the `trial3-rust` ledger and selects `"worker": "rust"` over the unchanged frozen files while keeping both earlier ledgers closed. The [third trial](../../evidence/worker_integration/trial3-rust-2026-12-14.md) at `ce7958e` used all 12 starts and every case matched its frozen expectation. That ledger is complete and admits no further start.

## Components

| File | Domain | Role |
| --- | --- | --- |
| `gp-wlaunch` | Worker | The launch client. In the Worker's mount namespace, both the `bash` PATH shim and `externals/node24/bin/node` resolve to this file. It forwards argv, cwd and env to the supervisor, relays output, turns SIGINT/SIGTERM into cancel frames and exits with the observed status. It reads its configuration from the file beside it, never from the environment. |
| `wiproto.py` | supervisor | Frame format and request checks against the runner's launch templates. It maps paths inside the fixed layout, reads scripts and node entries without following links, checks node entries against the pins, maps exit statuses, and handles idempotency (replay, conflict, busy). |
| `wserver.py` | supervisor | Unix-socket server. It runs one launch at a time. A client that reconnects with the same request ID gets the stored result and nothing runs again. A client that stays detached past the grace period has its launch cancelled. The executor is the part that plugs in. |
| `cmdfiles.py` | supervisor | Command files. They are created with `O_EXCL` in the workload, then copied back to the Worker's file only after cleanup has been verified, without following links and capped at 1 MiB. The digest of each copy is recorded. |
| `gateway.py` | supervisor | The trusted gateway in front of the local double. It keeps the Worker and workload listeners separate, verifies HS256 runtime tokens, checks artifact run scope, signs blob URLs, allows git reads only, refuses legacy cache v1 and artifact v3, and labels every decision. |
| `admission.py` | host | Second gate over the compiled job message. It refuses containers, services, docker and plugin steps, hashFiles, hooks, non-bash shells, unpinned actions, and local docker or nested actions. |
| `compile.py` | host | Builds the job message for one case with the read-only `runner-job.mjs`. It binds the gateway token and service URLs, sets the cache v2 flag, and runs `admission.py`. |
| `wjail.py` | guest | Landlock exec allowlist for the Worker process tree. |
| `gp-wenter.c` | guest | Static C entry helper, built into the seed. `step` mode enters the job's user, mount and network namespaces with the runner's tree (workspace read-write, `_actions` and `node24` read-only, its own `/etc` with `actions.localhost`). `worker` mode builds the Worker's mount namespace (shim over `node24/bin`, hosts file, read-only noexec nosymfollow workspace view), drops to UID 1001 and applies the Landlock allowlist. `--traceme` stops before setup so the supervisor can verify each exec with ptrace. |
| `wexec.py` | guest | The `wserver.Executor`: `posix_spawn` through `gp-wenter`, exec verification by inode, one cgroup per launch, separate stdout and stderr relays within the log budget, cancel with a grace period then a cgroup kill, and command-file copy-back only after verified cleanup. |
| `wdomain.py` | guest | Worker domain: ProcessChannel frames on fds 7 and 8, the `.runner` file pointing at the Worker listener, shim config, allowlist, listeners created inside a named network namespace, HTTP serving of the gateway, workspace manifest and service-state summary. |
| `wsupervisor.py` | guest | Copied into the seed as `supervisor.py`. It moves the seed to private storage and unmounts it, prepares the job disk, cgroups and the `gpw-worker` and `gpw-job` network namespaces, starts the double, gateway and launch server, drives the Worker, observes, tears down, and signs every record. `GuestOps` holds the privileged operations. |
| `wseed.py` | host | Builds the seed: pinned runner distribution, `gp-wenter`, supervisor modules, the reused `records.py` and double, the compiled job, action archives checked against the mirror manifest, companion repos, a dependency's service export by digest, the plan and per-run keys (mode 0600). |
| `whost.py` | host | Launcher of one start. It reuses the confined trial's host pieces (`confined/host.py`) unchanged and adds the ledger, the effective budget and the validator. |
| `wbudget.py`, `effective_budget.json` | host | Overlay on `frozen/budget.json` that applies the owner's stricter limits (setup 120 s) without changing the frozen file. |
| `wtrial.py`, `trial.json` | host | The trial in force. The overlay names the second trial's ledger directory and authorization over the frozen budget and cases, checked by digest. It cannot change the cap, order, retries or any case. Every reader of the frozen cases loads them through `wtrial.load_cases()`, so the ledger, plan, guest binding and verdict name one authorization. |
| `wledger.py` | host | Fresh exclusive ledger for the 12 starts. It enforces fixed order, the cap of 12, no retries, dependency skips and stop rules. A reservation must carry the ledger's revision and authorization; the live directory is the trial's and cannot be overridden. A closed trial's directory is refused. |
| `preflight.py` | host | Read-only. Verifies the frozen set and pins, checks for a clean checkout, checks that HEAD matches the revision in the parent's `approval.json`, checks ledger order and the offline-only rule, and checks that the launcher and its dependencies exist. It never creates an approval or a ledger. |
| `wgitcheck.py` | guest | F9 checkout facts from plain reads of `.git` (HEAD, commit tree, index, config) and the worktree, without running `git`. Records only booleans, counts and object IDs, never the token. |
| `wvalidate.py` | host | Verdict from verified signed records and the host record only, compared with the frozen expectation. It refuses host errors, an exceeded budget and unproved teardown, and binds the Worker's claim to the observed exec, exit and frames. |

## Commands

Run these from the repository root. Each is bounded by `timeout`.

```sh
# All offline tests (164, 0 skipped with the dependency cache present). They use
# scripted and stub layers, a real Unix socket, real gp-wenter dry runs, a stub
# QEMU that speaks HMP, synthetic ledgers and a synthetic local Git repository
# in temporary directories.
t3-build timeout 600s python3 -IB -W error::ResourceWarning \
  tests/actions/spike/harness/worker_integration/test_worker_integration.py

# The reused confined suite, unchanged by this work (115 tests).
t3-build timeout 600s python3 -IB tests/actions/spike/harness/confined/test_confined.py

# Recheck a saved run from its files. Exit 0 as expected, 1 not, 2 bad input.
# A run replays under the authorization its host record names, so captures of
# the closed first trial and of the second trial both replay.
python3 -IB tests/actions/spike/harness/worker_integration/wvalidate.py W02 <run-dir>

# Compile and admit one frozen case. out-dir must not exist.
t3-build timeout 90s python3 -IB tests/actions/spike/harness/worker_integration/compile.py \
  W02 /mnt/SSD_NVME_4TB/Development/Build/tmp/gp-wi-scratch/compile-W02
```

The integration owner uses these commands at the approved revision, once per case in order. They act on the ledger of the trial in force and need the parent's `approval.json` there, naming the reviewed revision. A further trial needs a new owner decision and a new overlay. Never reset or reuse a ledger.

```sh
# Read-only check of the next start against the live ledger.
python3 -IB tests/actions/spike/harness/worker_integration/preflight.py W01
# One start. It repeats preflight and refuses before creating anything if it fails.
python3 -IB tests/actions/spike/harness/worker_integration/whost.py W01
```

The compile tests and the custom-shell negative control need the pinned parser and Node cache under `/mnt/SSD_NVME_4TB/Development/Build/tmp/gp-m0-deps`. Without that cache they skip and say so.

## Resources of one start

- Guest: 3584 MiB RAM, 2 vCPUs, an 8 GiB sparse job disk, no NIC. Job cgroup 2560 MiB and 512 pids; Worker cgroup 640 MiB and 128 pids; no swap.
- Time: setup 120 s, job 900 s, cleanup 60 s, boot margin 180 s; the watchdog fires at 1260 s. No retries and no development boots.
- The W02 seed measured 157,900,655 bytes before packaging and 158,461,952 bytes as an ISO. The launcher removes the seed with its scratch directory.
- Host tools: `qemu-system-x86_64`, `systemd-run`, `virsh`, `~/.local/bin/t3-vm-check`, `bsdtar`, `xorriso`, `gcc` with static glibc, `git`. Preflight reports any that are missing.
- The verified guest ISO contains `unshare`, `mkfs.ext4`, `ip` and `zstd` but no Git. The seed carries the five pinned Git and dependency packages (`evidence/pins.json`), which the supervisor checks by digest, unpacks under `/usr` without replacing ISO files and checks for missing libraries before the job. W02 and W03 completed checkout with these packages.

## Rules the code keeps

- Evidence comes only from records signed with the per-run key, on the supervisor's channel. The Worker's job result is checked as a claim. Step output, forged `GPC1` lines and success text never count (W11).
- A launch that does not match a template is refused before anything runs, and the refusal is a validator reason. Examples are another shell, extra arguments, `--no-maglev`, a script outside the Worker temp directory, and a node entry outside the action and workspace trees or not in the pins.
- An unsupported protocol attempt fails certification, even when the case expects the attempt (W09).
- Raw tokens and keys never appear in records, logs or the host record; W12's fixture env is recorded by name only.
- Every wait has a deadline: server accept and read ticks, the detach grace, the client connect timeout and reconnect count, the step deadline passed to the executor, the compile and git timeouts, the cancel thread, the reply-pipe drain and the Worker wait after its kill.
- An integrity fault (unverified cleanup, missing evidence, a host or binding error) stops the sequence. A clean semantic mismatch is recorded and later independent cases continue; a case whose dependency did not pass is skipped before compile or import.
- After a launch with unverified cleanup, a failed copy-back or an unreaped process, the executor halts and the server refuses every later launch as `executor_halted`.
