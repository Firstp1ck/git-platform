# Worker integration: offline decision record

Date: 2026-12-14. Branch `t3/integrate-protected-worker`. Design and frozen cases at `64df010` and `0c4ea5f`; first offline layers at `b126959`; the complete launch path at `68248a3`. The round-one corrections for the first Worker review are on branch `t3/worker-integration-round-one-fixes`, based on `55f8766`.

## Answer

We can adapt the stock `Runner.Worker` 2.339.0 to the protected supervisor without a deep fork. Every step launch the Worker makes for a supported handler becomes a request to the supervisor. The Worker binary, its scheduler and its handler stack are unchanged. No source hook was needed.

All five engineering items of the earlier "Remaining work" list are now implemented: the guest executor, `gp-wenter` with the runner's tree, the Worker domain and its driver, the gateway listeners in separate network namespaces, and the seed builder and KVM launcher on the new ledger. After the round-one corrections they pass 125 offline tests (the 87 earlier tests unchanged, plus 38 new) with 0 skipped. The reused confined suite still passes its 115 tests.

**No guest has started.** Guest start count for this work: 0. No QEMU, virsh, Worker, workflow step, action, network or real ledger was used. Everything below "Verified offline" was checked with synthetic data, scripted layers, a stub QEMU and temporary ledgers. The first real evidence will come from the parent's guest trials (item 6).

Confidence: 60/100 that the first guest runs of the frozen cases pass as expected without code changes. The round-one corrections close the defects the review found, but they add privileged guest code (Git install, checkout reads, peer checks) that has also never run. The privileged guest operations (`GuestOps`, `HostOps` and the non-dry `gp-wenter` modes) have never run, and the first boot usually finds environment gaps. Confidence: 85/100 that whatever fails can be fixed inside the harness, without a Worker fork. Confidence: 90/100 that the offline checks described here are accurate, because each was run in this revision.

## Source evidence (runner 2.339.0, source at `75697f7`)

| Fact | Source | Consequence |
| --- | --- | --- |
| Step processes start in `DefaultStepHost.ExecuteAsync` through `IProcessInvoker`. | `Runner.Worker/Handlers/StepHost.cs:64-97` | One choke point for script and node handlers. |
| `IProcessInvoker` is resolved only from its `[ServiceLocator(Default=…)]` attribute. No config can swap it. | `Runner.Common/HostContext.cs:543-580` | Changing the invoker would need a source patch. We use the file the Worker executes instead. |
| With no shell key, ScriptHandler uses `Which("bash")` with format `-e {0}`. `shell: bash` uses `--noprofile --norc -e -o pipefail {0}`. The script is written to `<RUNNER_TEMP>/<guid>.sh`. | `Runner.Worker/Handlers/ScriptHandler.cs:201-352` (temp file at 284, launch at 339) | A PATH shim named `bash` receives exactly these two argv shapes (frozen `launch_templates`). |
| JavaScript actions run `externals/<nodeN>/bin/node "<entry>"`. HandlerFactory forces node24 for all of them. | `NodeScriptActionHandler.cs:127-135`, `HandlerFactory.cs:58-59` | Bind-mounting the client at `externals/node24/bin/node` catches every node action. |
| `--no-maglev` is prepended when `ACTIONS_RUNNER_DISABLE_NODE_MAGLEV` is true, and a step's env can set that. | `NodeScriptActionHandler.cs:139-144` | It does not match the template, so the launch is refused and the step fails. It is never run unchecked. |
| HashFiles starts node itself, outside any step handler. | `Runner.Worker/Expressions/HashFilesFunction.cs:76-107, 209-240` | Refused at admission. If it were reached, its entry under `bin/` is outside the allowed trees, so the supervisor would refuse it. |
| Other launch paths are ActionManager `tar` extraction, docker in ContainerOperationProvider and DockerCommandManager, RunnerPluginManager, and chmod/chown in UnixUtil. | the `IProcessInvoker` users listed above | Container jobs, docker steps and plugins are refused at admission. Landlock leaves only the runner `bin/`, the client and its interpreter, tar, gzip and the ELF loader executable. |

## Chosen adapter

1. **Launch substitution.** The Worker runs in its own mount namespace with no code change. There, `bash` (first on PATH) and `externals/node24/bin/node` are the launch client `gp-wlaunch`. If the workload uses `GITHUB_PATH` to put a `bash` ahead of the shim, the Worker's exec hits a read-only, noexec, nosymfollow workspace view and the Landlock allowlist. It fails and never runs.
2. **Supervisor decision** (`wiproto.decide`). The request must match one frozen template exactly. The supervisor reads the script or entry itself, without following any path component, and computes its digest. Node entries must be pinned. cwd must be inside the workspace. Command files must sit in the Worker's file-command directory.
3. **Exactly once.** The request ID is the idempotency key. The same ID and digest returns the stored result without a new execution; this covers a lost response, a reconnect and a replayed frame. The same ID with a different digest is refused as `request_conflict`. A second launch while one is active is refused as `launch_busy`.
4. **Cancellation.** The Worker's SIGINT and SIGTERM reach the client, which sends them as cancel frames. The supervisor signals the step and records that it started the stop (`source: client`). A client that is killed is detected by the detach grace period, and the supervisor cancels the step with `source: client_lost`.
5. **Command files.** They are staged empty in the workload with `O_EXCL|O_NOFOLLOW`. After verified cleanup they are copied back without following links, capped at 1 MiB, and the digest is recorded.
6. **Gateway.** The Worker and workload get separate listeners. The gateway signs HS256 runtime tokens, keeping the M0 scope layout the toolkit decodes. It checks artifact run scope and signs blob URLs itself. Git is read-only and limited to allowlisted repos. Legacy cache v1 and artifact v3 are refused with named decisions.
7. **Evidence.** Only records signed on the supervisor channel count. The Worker's job result is compared as a claim and never proves anything alone.

## Missing build input versus design

- The .NET SDK is no longer missing. The parent cached the SDK and NuGet feed, so the source-patch fallback can now be built. The stock adapter needs no source build, so we did not use the cache.
- The pinned parser and Node cache are present. All 12 frozen cases compile and pass both admission gates (see "Verified offline").
- Nothing in the build is missing. What remains is the parent's review and the guest trials, listed under "Remaining work".

## Unsupported, refused before execution

These are refused before execution:

- container jobs, service containers and container resources;
- `docker://` steps and local docker actions;
- plugin steps;
- hashFiles;
- runner job and container hooks;
- any shell other than bash, in workflow steps and in local composite actions;
- unpinned remote actions;
- nested `uses:` and `pre:` in local actions;
- message types other than `RunnerJobRequest`, which covers Worker service management, refresh and update messages;
- legacy cache v1 and artifact v3 protocols;
- the `--no-maglev` node form.

## Implemented launch path

One start, in order:

1. **Host, before any start is used.** `whost.py` runs preflight. Preflight is read-only and requires the parent's `approval.json`, HEAD equal to the approved revision, a clean checkout, the frozen set and pins, the ledger naming this case next, and the launcher with its tools. If preflight fails, nothing is created. Then the host compiles the case with a fresh gateway key and token interval (from the injected clock; the fixture clock remains only for frozen digests) and builds the seed (`wseed.py`).
2. **Reservation.** The ledger accepts a reservation only with its own revision and authorization and the exact run-ID prefix. There is one live ledger path and no override. From here on every path writes exactly one outcome. There are no retries and no development boots.
3. **Guest boot.** QEMU starts paused in a `t3build.slice` scope with the effective budget (setup 120 s, job 900 s, cleanup 60 s, watchdog 1260 s). W01 must observe the exact gate refusal (`host_cgroup`) and is quit while paused; any other gate result is a host error.
4. **Supervisor setup.** It copies the seed to private storage and unmounts it, so the Worker never sees the run or gateway keys. It formats the job disk, prepares the step's own `/etc` (with `actions.localhost`), `/root`, `/var` and the other roots shifted to the step's ID range, and creates cgroups (job 512 pids and 2560 MiB; Worker 128 pids and 640 MiB) and the `gpw-worker` and `gpw-job` network namespaces. It starts the pinned double on the outer loopback, then the gateway with a Worker listener on 8081 and a workload listener on 8080, each created inside its own namespace. Finally it starts the launch server and the shims.
5. **Worker.** `gp-wenter worker` builds the Worker's mount namespace, drops to UID 1001, applies Landlock and execs `Runner.Worker spawnclient 7 8`. The supervisor verifies that exec with ptrace (by inode) and sends the job frame. For W10 it also sends the cancel frame at the frozen time. The `.runner` server URL, and with it checkout's `GITHUB_SERVER_URL`, is the Worker listener. Step-visible service URLs are the workload listener.
6. **Steps.** Each launch request is checked against the templates (`wiproto`). It runs through `gp-wenter step` in its own cgroup, with its exec verified, and stdout and stderr relayed separately within the log budget. Command files are copied back only after verified cleanup.
7. **Observation and teardown.** The supervisor records the workspace manifest, gateway decisions, double state (artifacts with zip-member digests), an optional service export, and the Worker's result as a claim. Then it tears down and signs `teardown` and `end`. The host checks affirmative absence of process, scope, domain and owned files, copies the channels within limits, validates and writes the host record, verdict and outcome.

W12 alone gets `ACTIONS_RESULTS_URL` and `ACTIONS_RUNTIME_TOKEN`, injected by the supervisor because the pinned ScriptHandler does not pass them to a run step. The injection is keyed on the frozen probe script's digest. The token is minted for that run and job, and records carry only the variable names. The artifact policy mirrors `expected/transport-r3.json`: reads within the run, writes within the job.

## Verified offline (this revision)

Run: `t3-build timeout 600s python3 -IB -W error::ResourceWarning tests/actions/spike/harness/worker_integration/test_worker_integration.py`. Result after round one: 125 tests, OK, 0 skipped, with no unclosed resources (at `68248a3`: 87 tests, three repeat runs). `tests/actions/spike/harness/confined/test_confined.py`: 115 tests, OK. `git diff --stat` on `frozen/` is empty.

Everything verified at `b126959` still holds and is still tested: protocol, client and server, command files, gateway, admission, ledger, validator, Landlock. That earlier list is in Git history. New in this revision:

- **Executor** (real `gp-wenter --traceme` in `landlock-exec` mode, without privilege): separate stdout and stderr; a leftover process killed through the cgroup; cancel giving exit 9 after the grace period; timeout escalating from TERM to KILL; an exec of the wrong binary withholding all effects; read errors reported.
- **Supervisor** (fake privileged operations, a fake double and a fake Worker): the complete record sequence; the Worker's claim bound to its CompleteJob and exit; a setup over budget giving `budget_exceeded:setup` and no Worker; a failed step exec or Worker failure still ending in kill, `teardown` and `end` with success blocked; W10's cancel frame sent only after the named launch and never after the deadline.
- **Domain.** Covered: frame encoding, the `.runner` and shim config, the allowlist, the gateway served over real HTTP on a pre-bound socket (chunked and oversize bodies refused before the gateway and the connection closed), the workspace manifest never following links, and the service summary.
- **Seed.** Covered: pinned inputs copied and checked, links and mismatches refused, keys at mode 0600, the plan carrying fixture env names only for W12. A manual W02 seed build (144 MB, all four action trees and the checkout companion verified) was also run and deleted.
- **Host** (a stub QEMU that speaks HMP, real confined monitor, paused quit, watchdog, serial copy and owned-file removal, synthetic ledger):
  - W01's paused refusal, and a wrong gate result failing;
  - a withheld refusal, then an approved stub run with its outcome;
  - forged guest records stopping the sequence;
  - a failed preflight creating nothing;
  - the live ledger unreachable from the test seam.
- **Validator.** These negative controls are added: an unproved Worker exec, a mismatched wait or exit, wrong frames, host facts overriding guest claims, a launch chain without positive evidence, and the parent's reproduced record attacks (a prior conflicting `launch_end`, an end before its start, a duplicate end). W01 requires the exact paused refusal.
- **Preflight.** These cases are covered: a missing launcher (mocked), a present launcher leaving only the checkout, runner and ISO gates, the revision gate, and the fixed live directory. Preflight was never run against the live ledger.

## Round-one corrections (first Worker review)

The [first Worker review](../../../../../plans/planned/github-actions.md#first-worker-review) listed 11 checks that block the first start. Each is corrected in the harness and has offline regression checks. None changes a frozen case, limit, case order, capability or the budget. Guest start count for this round: 0.

| Check | Correction | Offline checks |
| --- | --- | --- |
| 1. Guest inputs | The seed stages the five pinned Git packages by digest. The supervisor unpacks only their `usr/` members, refuses to replace an ISO file and checks for missing libraries. The host checks the ISO hash before reservation (and, as before, after cleanup). `git_installed` is required. | `package_members` refusals; `git_not_installed` |
| 2. Setup | The private copy keeps the helpers' mode. Memory is converted from MiB to bytes once. Modules load before the seed is unmounted. `/job/mnt` exists for `/job/mnt/root`. `_actions` exists before the first step and is recreated before each launch. The seed unmount, a fresh or digest-verified imported state and the socket facts are required. | job tree modes and owners; `_actions` recreation; `setup_phases`, `seed_not_unmounted`, `service_state_not_fresh`, `service_import_unverified` |
| 3. Worker access | The launch socket belongs to UID 1001 with mode 0600, and SO_PEERCRED admits only that UID. The Worker allowlist adds `tar` and `gzip`. The double sees its archives at `/mnt/actions`. Outer `/job` is mode 0700. | unlisted peer refused before launch; `launch_socket_access` |
| 4. Action inputs and paths | `INPUT_` names keep hyphens; other names do not. Workspace files are read from the backing directory while plans keep the logical path. | the hyphenated inputs of all four pinned manifests; refusals; backing read of a local action |
| 5. Local services | Only the double's own blob URLs are re-signed; anything else becomes empty. A same-run, same-name artifact that is finalized twice is refused as `denied:artifact_ambiguous` (409); the double is unchanged. Git routes require the token's run and job. Fresh state is written explicitly. | foreign URLs blanked; ambiguity 409; Git `denied:token_scope` |
| 6. Host permit and exit | The host reads the scope's limits and requires the profile values in `t3build.slice` and disk limits within the budget. Resumed guests need the permit acknowledgement, launcher exit 0 and complete channels. W01 keeps only the deliberate 512 versus 256 refusal. | `permit_unacknowledged`, `launcher_exit_abnormal`, `serial_incomplete`, `host_limits_unproved` (999 tasks), `host_io_unproved` |
| 7. Step evidence | Worker exec before any launch and its wait after the last. The job frame is bound to the seed's job message. Both argument lists are checked against the template. Confinement is read at the exec stop. Workspace effects after each step. Cache absence (F10) and checkout facts after launches 1 and 5 and after the job (F9, `wgitcheck.py`). Cleanup values must be strict. A failed copy-back, unverified cleanup or unreaped process halts later launches. | `worker_order`, `job_frame_unbound`, `launch_template_argv`, `launch_confinement`, `cache_absence_unproved`, `checkout_unclean`, `checkout_credentials`, strict cleanup, `executor_halted`, `stop_facts` on a live process, a synthetic Git repository |
| 8. Transfers | Attempted operations must succeed, in protocol order, with both W05 list filters. The gateway records sanitized request shapes, cache versions, sizes and hashes. Finalized, stored and transferred bytes must match. An incomplete ZIP listing fails. Producers emit exactly one export in bounded chunks, and the host stores it durably before validation. | `transfer_failed` (Git 500, HEAD for GET), `transfer_order`, `transfer_bytes`, `cache_version_mismatch`, `cache_lookup_result`, `service_state_incomplete`, `service_export_*`; 40960-byte round trip and refusal above it; incomplete ZIP |
| 9. Cancellation and response loss | W10's cancel is timed from the second verified exec and must come before the deadline, then the signal and wait. W11 drops launch 1's result and requires one execution, one drop and a replay after completion; `missing_launch:2` stays the only expected failure. Threads and waits are bounded. | `cancel_unproved`, `cancel_timing`, `response_loss_unproved`; drain stop; Worker wait deadline after kill |
| 10. Resource accounting | One log budget for all steps and streams, with overflow reported. Scratch is removed and the export stored before the verdict. | shared budget arithmetic; `log_budget`, `log_overflow` |
| 11. Recovery | Outcomes bind authorization, revision, start, reservation time and run ID. Integrity faults stop; clean semantic mismatches continue. A dependent case is skipped before compile or import. A late evidence write failure records `unknown` with a stop. Saved runs can be rechecked from the hex key file, and W01 needs no compiled job. | `ledger_outcome_unbound` for each field; W04 mismatch continues and W05 skips without compiling; late failure stops; saved W02 rechecks to `pass` |

Red before: the 38 new tests were run against the base modules (`55f8766`) with only the new test file and `wgitcheck.py` added. 34 failed or errored. The 4 that passed were the three `wgitcheck` tests (a new module) and the refusal of non-input hyphenated names, which the old pattern also refused. Most validator controls errored on missing base constants rather than on the missing check, so for those rows the evidence is the new check plus the passing control, not a clean red-to-green run.

Not established by round one: every privileged path above (`install_git`, the peer check against the real Worker, the checkout reads against checkout's own output, the host scope readings) has only run against fakes. Exact phase seconds for W10's cancel on a real guest are unknown.

## Trial corrections

The parent accepted seven issues after round one, plus six smaller Neon findings that fold into them. Each correction below has an offline test at the boundary where the fault happened. No frozen case, pin, limit, plan or earlier harness changed. Guest start count for this round: 0.

| Issue | Correction | Offline checks |
| --- | --- | --- |
| 1. Helper modes | `wseed.stage_harness` sets the helpers to 0755 and everything else to 0644 before the ISO is built. Before, `gp-wlaunch` stayed at 0644, `xorriso -r` made it 0444, and `private_seed` refused it, so W02 to W12 could not start. | stage, `xorriso -as mkisofs -r -J`, `bsdtar -xpf`, then `private_seed` in a temporary root; the old 0644 staging is refused |
| 2. Host permit and bounds | Before the permit, whost requires decimal `rbps` and `wbps` within 100000000 and 50000000 bytes/s. W01 is included, and `max`, binary values or zero withhold it. A replayed W01 needs every gate, the slice, the limits and empty serial files, with only `host_cgroup` failing. The stderr and monitor drains stop on an event and are joined with a bound. Guest commands are clamped to their phase's deadline. The launch server refuses launches after the job deadline. Teardown stops admissions, kills active work, then joins with a bound. No record follows `end`. | decimal ceilings at the stub host, W01 replay controls, drain join without EOF, `GuestOps.run` clamp and `Deadline`, `job_deadline` refusal, closed admissions, no record after `end`, Worker `send` timeout |
| 3. Saved runs | `wvalidate.py <case> <run-dir>` reads the hex `run.key.json`, accepts W01 without `compile.json`, and exits 0 when as expected, 1 when not and 2 on bad input. whost uses the same code. | subprocess runs of the CLI on saved W01 and W02 runs, a wrong case and a malformed key |
| 4. Ledger binding | A reservation stores the run ID. The outcome and the run directory must match it, so `b*32` or a missing ID after `a*32` is refused. A fresh ledger gets its header only right before the reservation, so a failed preparation writes nothing. | `run_id_mismatch`, `run_dir_mismatch`, an empty ledger after a failed seed |
| 5. Step effects and cancel | A command-file error from `copy_back` withholds the step's effects and halts later launches. The validator requires `{size, sha256}` command files, hex workspace digests, and a final workspace record after the last step and the Worker's wait that equals the last step's digest. W10's cancel is not sent when it is due at or after the deadline, the time is rechecked after the wait, and `worker_cancel_sent` is emitted before the frame. `waited` must be the difference of the two clock readings. | copy-back through a symlink with real `gp-wenter`; `launch_command_files`, `workspace_order`, `workspace_inconsistent`; the fake clock (proved at 8, deadline 10, delay 3) sends nothing; swapped cancel facts |
| 6. Transfer bytes | Transferred bytes are compared with the stored blob they name. W04 needs exactly one Put Block followed by one Put Block List on one artifact blob, with the block equal to the stored blob; the block list body is not artifact data. W06 and W08 need one plain Put Blob equal to the new cache entry. W07 and W08 need one successful GET of an earlier entry before `CreateCacheEntry`. A HEAD never counts. Fixture shapes and digests come from the curated `runner-sm-produce-green-a2` and `runner-cache-1` to `-3` logs. | changed bytes or digests for W04 to W08, an extra block, a missing block list, W08's restore pointed at its new entry, a HEAD beside a failed GET |
| 7. Staged changes (F9) | After launch 1, `wgitcheck` compares the index entries and modes with the three frozen `git_blob` and mode entries of `checkout-composite` in `compatibility/manifest.json`. Trusted setup passes these entries, and no Git runs on job data. | a staged edit and a mode change in a synthetic repository give `index_matches: False` |

Neon findings folded in: the job network namespace is required at exec (`net` in `ns_differs`, and the tracee's `/proc/<pid>/ns/net` equals the netns fd handed to `gp-wenter`); `whost.integrity_fault` now stops on everything except a short list of semantic reasons, so `setup_phases`, `workspace_unobserved` and `launch_effects_unrecorded` stop the sequence while W09's and W11's expected negatives continue; strict types reject `job_dropped: false`, `untracked: false`, a null `sent_at` and a null chunk size.

Red before: the new test file was run against the base modules (`48856f6`). All 21 new tests failed or errored. Many errored because the shared fixture now calls `wvalidate.manifest_digest`, which the base lacks, so for those the evidence is the new check plus its passing control.

Not established by this round: `net_is_job`, the bounded teardown order and the clamped `bsdtar` and `stop_double` waits have only run against fakes. The transfer checks assume one artifact block; a larger artifact split into several blocks would be refused, not proved. This round used about 0.35 engineering day, so about 0.15 remain.

## Not established

- **End to end.** No guest, Worker or step has run under this adapter. `GuestOps` (mkfs, mounts, cgroups, `ip netns`, runner install, double via `unshare`), `HostOps` against real QEMU, and the non-dry `step` and `worker` modes of `gp-wenter` are untested. The step's workload root (copied `/etc` and the ID shift) is new and untested.
- **Guest image.** The review verified that the ISO contains `unshare`, `mkfs.ext4`, `ip` and `zstd` and lacks Git. The five pinned Git packages are now staged and installed by `GuestOps.install_git`, which has only run against fakes. Whether `git-http-backend` then runs in the double's namespace is unverified.
- **Checkout (W02).** We expect checkout to send the runtime token as `x-access-token` basic auth to the Worker listener, but we have not observed it.
- **Interrupt (W10).** The outcome depends on shell timing. The frozen case accepts four outcomes.
- **Step stage.** `pre:` is unsupported and refused. Main and post come from the action root, not from a supervisor observation of the stage.
- **Client interpreter.** The launch client is Python, so `/usr/bin/python3` is on the Worker's exec allowlist. That gives the Worker domain (not the workload) an interpreter.
- **Double.** It runs as root in the outer namespace, reachable only through the gateway.
- **Caches.** Key, version, finalized state and blob size and digest are summarized. Cache members are not listed: the ISO has the `zstd` tool, but the summary runs in the supervisor's Python, which has no zstd reader, and no frozen expectation names cache members.
- **Service export and import** (W04 to W05). The export now crosses the channel in two signed chunks of at most 24 KiB and has an offline round trip at the full 40960 bytes. The import into a real double has not run.
- **Guest seconds.** Setup and job seconds come from the signed supervisor record. The host measures total and cleanup.
- **Memory.** The split (job 2560 MiB, Worker 640 MiB) is from the budget and has not been measured.

## Remaining work

Item 6 belongs to the parent alone: an offline review of this revision, `approval.json` naming the reviewed revision, then the guest trials in ledger order. This worker did not start any of it. The implementation used about 3.5 of the 5 engineering days; round one used about 1 more, so about 4.5 are spent and about 0.5 remain for the guest-trial fixes. If a guest trial shows that the Worker's own scheduling or handler code must change, that triggers the stop rule.

## Alternatives and costs

| Option | Cost | Why not chosen |
| --- | --- | --- |
| Source patch: a custom `IProcessInvoker` registered at `DefaultStepHost` | About 1 day, plus a pinned source build with the parent's cached SDK and the upstream `BuildConstants` caveat | It is a fork we would have to rebase on every runner release. The stock adapter reaches the same point without one. |
| Container hooks (`ACTIONS_RUNNER_CONTAINER_HOOKS`) | Small | They apply only to container jobs and container actions, which are refused here. |
| A different engine (act or similar) | Large | Not authorized. Missing pinned tools would not justify it either. |
