# Worker integration: offline decision record

Date: 2026-12-14. Branch `t3/integrate-protected-worker`, based on `64df010` (feat/actions-runtime).

## Answer

We can adapt the stock `Runner.Worker` 2.339.0 to the protected supervisor without a deep fork. Every step launch the Worker makes for a supported handler becomes a request to the supervisor. The Worker binary, its scheduler and its handler stack are unchanged. The offline layers are implemented and pass 41 offline tests, including negative controls. They are the launch protocol and client, the supervisor's decision logic, the gateway, the second admission gate, the ledger, preflight, the validator and the Landlock exec allowlist.

**We are not ready to start the 12 guest runs.** The guest-side executor, the Worker-domain setup and the KVM launcher are not written. `preflight.py` refuses every start with `launcher_not_implemented`. No guest, Worker job, workflow step or action was run for this record.

Confidence: 75/100 that the adapter will run the frozen cases as expected once the guest pieces exist. Confidence: 90/100 that it needs no deep fork. The risks are listed under "Not established".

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
- What remains is engineering, not a design limit. It is listed under "Remaining work".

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

## Verified offline (this revision)

Run: `t3-build timeout 300s python3 -IB -W error::ResourceWarning tests/actions/spike/harness/worker_integration/test_worker_integration.py`. Result: 41 tests, OK, 0 skipped. Three repeat runs also passed.

- **Protocol.** Both shell templates and node entries are accepted. These are refused: extra arguments, a wrong launcher path, a script outside temp, dot segments, a bad script name, a missing file, a symlinked script, a FIFO, an oversize script, a symlinked action directory, an unpinned entry, `-e` before the entry, a cwd outside the workspace, misplaced command files, and bad env (NUL, bad names, oversize). The tests also cover frame limits, exit-status mapping and the launch table.
- **Client and server over a real Unix socket.** The client is exec'd through its shebang and nothing is executed. Covered:
  - output relay and exit status;
  - a lost response answered with no second execution;
  - replayed and conflicting raw frames;
  - a busy refusal;
  - SIGINT turned into a cancel and status 130;
  - a killed client cancelled after the grace period;
  - a refused template failing the step with nothing run;
  - env unable to redirect the client;
  - the W11 suppression fault never reaching the supervisor.
- **Command files.** Covered: staging, copy-back with digest, a planted symlink refused at staging, and a symlink, an oversize file or a FIFO refused at copy-back.
- **Gateway.**
  - Token checks: wrong key, expiry, a forged scope and `alg: none` are all refused.
  - Artifact scope: reads are allowed within the run and writes within the job.
  - Listener separation, legacy refusals, git read/write/repo/token checks, and blob URL signing are covered.
  - W12's probe gives exactly `403\n401\n`, matching the frozen probe-status digest.
- **Admission.**
  - Ten synthetic refusals and four local-action refusals are covered.
  - W02, W09 and W12 compile, bind and verify. In a separate compile run, all 12 cases compiled and were admitted, and W04 and W05 derive the frozen foreign-run ID `13c643a4…`.
  - The custom-shell workflow `process-outcomes/launch-failure` is refused as `shell_unsupported`.
- **Ledger.** Covered: fixed order, the cap of 12 with no retries, an outcome required before the next start, the stop flag, an unexpected file, a non-fresh directory, the exclusive lock, and a dependency skip that consumes no start.
- **Preflight.**
  - The frozen manifest and all reused-file pins verify.
  - An approved HEAD still fails with `launcher_not_implemented`.
  - Out-of-order and revision-mismatch problems are reported.
- **Validator.**
  - All 12 cases match their expectations when fed ideal signed observations.
  - 17 negative controls each produce the named reason: script, template, entry, outcome, command file, missing cancel source, extra launch, teardown, claim mismatch, workspace present and absent, gateway missing, forbidden, legacy, service state, refusal and conflict.
  - Forged `GPC1` lines and a wrong key are channel problems.
  - W11 stays `missing_launch:2` despite the success text.
- **Landlock.** Checked on the host kernel (Linux 7.3), with no privilege. In a forked child, a restricted exec of an allowed copy of `true` succeeds, and exec of `/usr/bin/true` fails with EACCES.

## Not established

- **End to end.** No Worker has run under this adapter. Every claim about how the Worker behaves with the shim comes from source reading.
- **Checkout (W02).** Checkout has never succeeded in any earlier trial. The gateway requires the runtime token on git requests. We expect checkout to send it as `x-access-token` basic auth through its extraheader, but we have not observed this.
- **`actions.localhost` resolution** inside the workload needs a hosts entry, and possibly an `::1` listener. Not built.
- **Interrupt (W10).** The outcome depends on shell timing. The frozen case accepts four outcomes.
- **Streams.** stdout and stderr are merged into one stream. This is a declared deviation from upstream.
- **Step stage.** The validator checks main and post only by launch order. The supervisor cannot see which stage a node launch is.
- **Client interpreter.** The client is a Python script, so `/usr/bin/python3` must be on the Worker's exec allowlist. That gives the Worker domain (not the workload) an interpreter. A static C client would remove it; this is a follow-up.
- **Memory.** The memory split (job 2560 MiB, Worker 640 MiB) is from the budget and has not been measured.

## Remaining work before any start (estimate about 2 engineering days)

1. A guest executor that implements `wserver.Executor` by subclassing the confined `Supervisor`. It needs to:
   - serve requests dynamically instead of following a plan;
   - tee step output to the log and the relay;
   - stage the workload `RUNNER_TEMP` and run the script copy;
   - map `_actions` and `externals/node24` read-only;
   - hash the workspace after the job;
   - export and import double state, with zip-member digests;
   - write the `worker_result` claim record.
2. A `gp-wenter` variant with the runner's mount tree.
3. Worker-domain setup:
   - a mount namespace with the shim and the node bind mount;
   - a read-only, noexec, nosymfollow workspace view;
   - the Landlock allowlist from `wjail.worker_allowlist`;
   - a Worker cgroup of 640 MiB and 128 pids;
   - driving the spawnclient pipe, including CancelRequest for W10.
4. Gateway plumbing: bind the workload listener inside the job network namespace, proxy to the double on the outer loopback, and sign the decisions into records.
5. A seed builder and KVM launcher that use the new ledger. They must check the approval, order, cap and offline-only rule (no NIC) before every start, with zero retries and no extra boots.
6. An offline review of all of the above. After it, the parent writes `approval.json` naming the reviewed revision. Only then can preflight pass.

This stays inside the 5-day experiment budget. If item 1 turns out to need changes to the Worker's own scheduling or handler code, that triggers the stop rule.

## Alternatives and costs

| Option | Cost | Why not chosen |
| --- | --- | --- |
| Source patch: a custom `IProcessInvoker` registered at `DefaultStepHost` | About 1 day, plus a pinned source build with the parent's cached SDK and the upstream `BuildConstants` caveat | It is a fork we would have to rebase on every runner release. The stock adapter reaches the same point without one. |
| Container hooks (`ACTIONS_RUNNER_CONTAINER_HOOKS`) | Small | They apply only to container jobs and container actions, which are refused here. |
| A different engine (act or similar) | Large | Not authorized. Missing pinned tools would not justify it either. |
