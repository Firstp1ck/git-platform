# Worker integration harness (offline part)

This harness adapts the stock GitHub `Runner.Worker` 2.339.0 so that every step it starts goes through the protected supervisor. The Worker binary is not modified. The frozen cases, pins, trust diagram and budget in `frozen/` were committed before any of this code existed, and the code reads them without changing them. The decision record is `../../evidence/worker_integration/decision.md`.

This revision can only be checked offline. Nothing here starts a guest, the Worker, a workflow step or an action. `preflight.py` refuses every start with `launcher_not_implemented`.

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
| `wjail.py` | guest (planned) | Landlock exec allowlist for the Worker process tree. |
| `wledger.py` | host | Fresh exclusive ledger for the 12 starts. It enforces fixed order, the cap of 12, no retries, dependency skips and stop rules. |
| `preflight.py` | host | Verifies the frozen set and pins, checks for a clean checkout, checks that HEAD matches the approved revision, checks ledger order and the offline-only rule, and checks that a launcher exists. |
| `wvalidate.py` | host | Verdict from verified signed records only, compared with the frozen expectation. |

## Commands

Run these from the repository root. Each is bounded by `timeout`.

```sh
# All offline tests (41). They use a scripted executor, a real Unix socket for
# the client, a forked Landlock check, and the read-only compiler cache.
t3-build timeout 300s python3 -IB -W error::ResourceWarning \
  tests/actions/spike/harness/worker_integration/test_worker_integration.py

# Compile and admit one frozen case. This is a compile only; out-dir must not exist.
t3-build timeout 90s python3 -IB tests/actions/spike/harness/worker_integration/compile.py \
  W02 /mnt/SSD_NVME_4TB/Development/Build/tmp/gp-wi-offline/compile-W02

# Preflight. It refuses with launcher_not_implemented in this revision. Pass a
# scratch ledger directory so the real ledger path is never created.
t3-build timeout 60s python3 -IB tests/actions/spike/harness/worker_integration/preflight.py \
  W01 --ledger-dir /mnt/SSD_NVME_4TB/Development/Build/tmp/gp-wi-offline/ledger-probe
```

The compile test and the custom-shell negative control need the pinned parser and Node cache under `/mnt/SSD_NVME_4TB/Development/Build/tmp/gp-m0-deps`. Without that cache they skip and say so.

## Rules the code keeps

- Evidence comes only from records signed with the per-run key, on the supervisor's channel. The Worker's job result is checked as a claim. Step output, forged `GPC1` lines and success text never count (W11).
- A launch that does not match a template is refused before anything runs, and the refusal is a validator reason. Examples are another shell, extra arguments, `--no-maglev`, a script outside the Worker temp directory, and a node entry outside the action and workspace trees or not in the pins.
- An unsupported protocol attempt fails certification, even when the case expects the attempt (W09).
- Every wait has a deadline: server accept and read ticks, the detach grace, the client connect timeout and reconnect count, the step deadline passed to the executor, and the compile and git timeouts.
