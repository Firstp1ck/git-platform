# Worker integration: offline decision record

Date: 2026-12-14. Branch `t3/integrate-protected-worker`. Design and frozen cases at `64df010` and `0c4ea5f`; first offline layers at `b126959`; the complete launch path in the commit that adds this revision of the record.

## Answer

We can adapt the stock `Runner.Worker` 2.339.0 to the protected supervisor without a deep fork. Every step launch the Worker makes for a supported handler becomes a request to the supervisor. The Worker binary, its scheduler and its handler stack are unchanged. No source hook was needed.

All five engineering items of the earlier "Remaining work" list are now implemented: the guest executor, `gp-wenter` with the runner's tree, the Worker domain and its driver, the gateway listeners in separate network namespaces, and the seed builder and KVM launcher on the new ledger. They pass 87 offline tests with 0 skipped. The reused confined suite still passes its 115 tests.

**No guest has started.** Guest start count for this work: 0. No QEMU, virsh, Worker, workflow step, action, network or real ledger was used. Everything below "Verified offline" was checked with synthetic data, scripted layers, a stub QEMU and temporary ledgers. The first real evidence will come from the parent's guest trials (item 6).

Confidence: 65/100 that the first guest runs of the frozen cases pass as expected without code changes. The privileged guest operations (`GuestOps`, `HostOps` and the non-dry `gp-wenter` modes) have never run, and the first boot usually finds environment gaps. Confidence: 85/100 that whatever fails can be fixed inside the harness, without a Worker fork. Confidence: 90/100 that the offline checks described here are accurate, because each was run in this revision.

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

Run: `t3-build timeout 600s python3 -IB -W error::ResourceWarning tests/actions/spike/harness/worker_integration/test_worker_integration.py`. Result: 87 tests, OK, 0 skipped, with no unclosed resources. Three repeat runs also passed. `tests/actions/spike/harness/confined/test_confined.py`: 115 tests, OK. `git diff --stat` on `frozen/` is empty.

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

## Not established

- **End to end.** No guest, Worker or step has run under this adapter. `GuestOps` (mkfs, mounts, cgroups, `ip netns`, runner install, double via `unshare`), `HostOps` against real QEMU, and the non-dry `step` and `worker` modes of `gp-wenter` are untested. The step's workload root (copied `/etc` and the ID shift) is new and untested.
- **Guest image.** The guest ISO must contain `unshare`, `git-http-backend`, `mkfs.ext4` and `ip`. This has not been checked.
- **Checkout (W02).** We expect checkout to send the runtime token as `x-access-token` basic auth to the Worker listener, but we have not observed it.
- **Interrupt (W10).** The outcome depends on shell timing. The frozen case accepts four outcomes.
- **Step stage.** `pre:` is unsupported and refused. Main and post come from the action root, not from a supervisor observation of the stage.
- **Client interpreter.** The launch client is Python, so `/usr/bin/python3` is on the Worker's exec allowlist. That gives the Worker domain (not the workload) an interpreter.
- **Double.** It runs as root in the outer namespace, reachable only through the gateway.
- **Caches.** Only key and finalized state are summarized. Cache members are not, because `zstd` is not in the guest.
- **Service export and import** (W04 to W05). The host stores the export by the digest in the signed record, and the seed carries it by that digest. Neither path has an offline test of its own.
- **Guest seconds.** Setup and job seconds come from the signed supervisor record. The host measures total and cleanup.
- **Memory.** The split (job 2560 MiB, Worker 640 MiB) is from the budget and has not been measured.

## Remaining work

Item 6 belongs to the parent alone: an offline review of this revision, `approval.json` naming the reviewed revision, then the guest trials in ledger order. This worker did not start any of it. The implementation used about 3.5 of the 5 engineering days. If a guest trial shows that the Worker's own scheduling or handler code must change, that triggers the stop rule.

## Alternatives and costs

| Option | Cost | Why not chosen |
| --- | --- | --- |
| Source patch: a custom `IProcessInvoker` registered at `DefaultStepHost` | About 1 day, plus a pinned source build with the parent's cached SDK and the upstream `BuildConstants` caveat | It is a fork we would have to rebase on every runner release. The stock adapter reaches the same point without one. |
| Container hooks (`ACTIONS_RUNNER_CONTAINER_HOOKS`) | Small | They apply only to container jobs and container actions, which are refused here. |
| A different engine (act or similar) | Large | Not authorized. Missing pinned tools would not justify it either. |
