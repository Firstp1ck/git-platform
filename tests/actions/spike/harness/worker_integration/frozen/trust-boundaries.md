# Worker integration: trust boundaries

Written on 14 December 2026 before any Worker integration code, from the owner's decision to adapt GitHub's Worker to the [confined supervisor](../../confined/fixture/trust-boundaries.md) and from runner 2.339.0 source at `75697f7`. The confined topology stays as it is. This file adds a third domain, the Worker, between the trusted supervisor and the untrusted workload.

## The integration point

The stock `Runner.Worker` from the pinned 2.339.0 release runs unmodified. Every supported step process starts in `DefaultStepHost.ExecuteAsync`, which hands a file name, one argument string, a working directory and an environment to `ProcessInvoker` (`src/Runner.Worker/Handlers/StepHost.cs:64-97`). Two handlers reach it for the frozen subset:

- `ScriptHandler` resolves the shell with `WhichUtil.Which("bash", ..., prependPath)` and writes the script to `RUNNER_TEMP/<uuid>.sh` (`ScriptHandler.cs:201-352`).
- `NodeScriptActionHandler` uses the fixed path `externals/node24/bin/node` and the quoted entry file (`NodeScriptActionHandler.cs:129-150`). `HandlerFactory` forces `node24` for every JavaScript action (`HandlerFactory.cs:56-60`).

The Worker runs in its own mount namespace. There the file the Worker executes as `bash` and the file at `externals/node24/bin/node` are both the launch client `gp-wlaunch`. No Worker binary or distribution file changes. The client forwards the exact argument vector, working directory and environment to the supervisor over a Unix socket and relays the supervisor's stream frames and observed result back as its own output and exit status. The supervisor launches the real `/usr/bin/bash` or the real Node binary inside the workload with the same ptrace exec proof, wait, cleanup and effect hashing the confined trial used.

A source patch at `DefaultStepHost` would remove the namespace substitution. It needs a source build and a maintained fork patch, so it stays a fallback.

## Topology

```
 host (trusted)                 | outer guest UID 0 (trusted, runs no workflow code)
                                |
 host launcher under t3-build   |  supervisor (confined supervisor.py + worker extension)
   scope: CPU 200%, 4 GiB,      |    owns: job cgroup /gpjob, ptrace exec proof, waitpid, cancel,
   swap 0, 512 tasks            |          step cleanup, effects, command-file copy, HMAC records
   QEMU -S, -nic none           |    /run/gp-wsup/sock (0600, owner gpworker, SO_PEERCRED checked)
   HMP: info status -> cont     |    gateway (trusted protocol front) and the reused double.mjs:
                                |      outer lo:8081  Worker routes (action download, job completion)
   serial1 <-- HMAC records ----+--    jobnet lo:8080 workload routes (artifact v4/v5, cache v2, git read)
   serial0 <-- console ---------+--  state on the outer disk only; exported as signed records
                                |
                                | ................. Worker boundary (separate outer UID) ...........
                                |  Worker domain, outer UID gpworker, cgroup /gpworker
                                |    stock Runner.Worker spawnclient + worker-driver.mjs
                                |    own mount ns: bash and externals/node24/bin/node -> gp-wlaunch
                                |      workspace: read-only, nosymfollow, noexec view
                                |      RUNNER_TEMP, _actions, _diag: Worker-owned, never mapped rw
                                |    Landlock: may execute only the .NET runtime files, tar, gzip
                                |      and gp-wlaunch; no Docker binary, socket or daemon
                                |    no access to serial ports, the record key or /gpjob limits
                                |
                                | ................. workload boundary (unchanged) ..................
                                |  workload: user ns 0 -> 100000, no_new_privs, job netns (lo only)
                                |    workspace rw at the Worker's workspace path
                                |    RUNNER_TEMP rw: the workload's own copy, staged by the supervisor
                                |    _actions and externals/node24 read-only at the Worker's paths
                                |    broker socket only; no Worker files, no supervisor socket
```

## Components and authority

| Component | Runs as | What it can do | What it cannot do |
| --- | --- | --- | --- |
| Host launcher | Host user in `t3build.slice` | Reserve a start, build the seed, start QEMU paused, check limits, send or withhold `cont`, read both serial files, verify teardown | Read the guest disk or trust any guest text |
| Supervisor | Outer guest UID 0 | Validate each launch request against the admitted plan, stage the script and command files, launch, trace, wait, signal, clean up, hash effects, copy command files back, sign records | Nothing in the Worker or workload domain can write its records or key |
| Gateway and double | Outer guest UID 0, own state on the outer disk | Serve Worker routes on outer loopback and workload routes on job loopback; verify signed runtime tokens; refuse legacy protocols and foreign runs with a named decision; record every decision | The workload cannot reach the Worker routes; the Worker cannot reach the workload listener |
| Worker | Outer UID `gpworker` | Schedule steps, evaluate expressions, conditions, outputs, `continue-on-error`, pre, main and post, download and extract the pinned actions, read local action manifests through the read-only view | Execute anything except its runtime, `tar`, `gzip` and the launch client; write the workspace; reach Docker; write records |
| Launch client | Outer UID `gpworker`, child of the Worker | Forward one launch, relay streams, forward SIGINT and SIGTERM as cancel requests, exit with the observed status | Launch anything itself; its exit code is never evidence |
| Workload step | UID 0 in its user namespace | As in the confined profile | Reach the Worker's temp directory, the supervisor socket, the Worker listener or the gateway state |

## Evidence rules

- **Launch, wait, cleanup and effects** follow the [confined rules](../../confined/fixture/trust-boundaries.md#evidence-rules) unchanged. A step counts as launched only at the supervisor's second `PTRACE_EVENT_EXEC` with the expected executable.
- **Binding to the Worker request.** Each launch record carries the request ID, the request digest, the Worker-supplied argument vector, the executed argument vector, the template it matched and the digest of the staged script or entry file. The validator compares that ordered list with the frozen expected launches. The Worker's view of which step ran is never used.
- **Worker result.** The job completion the Worker sends to the gateway is recorded as a claim. It never satisfies a check. W11 requires a rejection while that claim says success.
- **Command files.** Before launch the supervisor creates empty workload copies of `GITHUB_OUTPUT`, `GITHUB_ENV`, `GITHUB_PATH`, `GITHUB_STATE` and `GITHUB_STEP_SUMMARY` with `O_EXCL | O_NOFOLLOW`. After verified step cleanup it reads each copy with `O_NOFOLLOW`, requires a regular file under 1 MiB and writes the bytes into the Worker's own file. Their digests are recorded. A symlink, oversize file or missing file stops the job.
- **Replays.** A repeated request ID with the same digest returns the stored result and starts nothing. The same ID with a different digest is refused. A launch request while another is active is refused.
- **Gateway decisions** are signed by the supervisor at teardown, together with the exported state for dependent cases.

## What this boundary does not establish

- The Worker interprets workload data: stdout workflow commands, command files and local action manifests. A Worker compromise could change which launches it requests. The validator still compares launches with the frozen expectation, so it cannot turn a missing or extra launch into a pass. It could produce wrong logs and wrong job results.
- `hashFiles()` starts Node directly in the Worker (`HashFilesFunction.cs:76-107` and `209-240`). In this namespace that reaches the launch client, which the supervisor refuses. Admission refuses `hashFiles` before compiling a job.
- Container jobs, service containers, Docker actions (`ContainerActionHandler`, `ContainerOperationProvider`), plugin actions, job hooks and container hooks are refused at admission. The Landlock policy also blocks any Docker execution from the Worker domain.
- Stdout and stderr reach the Worker as one stream. The relay keeps line order but cannot keep the original stream for each line.
- Trusted components still include the guest kernel, the verified ISO, dockerd, the seed and the supervisor. Windows and macOS are not covered.
