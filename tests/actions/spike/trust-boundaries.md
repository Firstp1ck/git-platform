# M0 trust boundaries

Written before any M0 job ran, from the approved privilege profile (plan decision 4), the M0 host preflight and source reading of the pinned engines. The manifest pins this file's hash so later edits show up. Results go in `evidence/`, not here.

## Fixed parts of every topology

| Part | Where it runs | Who controls it |
| --- | --- | --- |
| Controller (later Django; in M0 the harness in `harness/`) | Host, outside the guest | Integration owner |
| Supervisor: `t3-build`, a transient systemd scope, QEMU | Host | Host user; the guest cannot change its cgroup or process |
| Guest kernel, initramfs and live root | Read-only verified Arch ISO, booted fresh per job | Trusted until workflow code starts, then the job (guest root can load modules and stop or replace any process) |
| Guest harness script and inputs | Read-only seed disk built by the host | Readable and replaceable in memory by guest root once workflow code runs |
| Output channel to the host | Serial file and one raw output disk, both host files | The host owns the files; their **contents** after workflow code starts are guest telemetry |
| Guest Docker daemon | Guest, root | The job (root-equivalent) |
| Artifact and cache double | Guest loopback at `actions.localhost` (wire-protocol experiment only) | The job |
| Host Docker socket, network, other VMs, host files | Not attached (`-nic none`, no shares, no sockets) | Out of the guest's reach |

## Maximum authority of workflow code

Every step runs as guest UID 0 and can reach the guest Docker daemon. Inside the guest it can read and change every process, file, cgroup, token and log, including the engine and the harness. It can write any bytes to the serial port and the output disk and power the guest off. It cannot change the QEMU process, its host cgroup, host files outside the two attached output files, or anything reachable only over a network.

## T1: GitHub runner worker, one-job adapter

```
 host (trusted)                         | guest (job-controlled once step 1 starts)
                                        |
 controller --job message on seed-->    |  Runner.Worker  (JobRunner -> StepsRunner)
     ^                                  |     |  StepHost: fork/exec + waitpid  <== launch and wait observer
     |                                  |     |  job token, results/timeline client  <== result credentials
     |  serial bytes, output disk  <----+-----+  local results double (actions.localhost)
     |                                  |     v
 supervisor: QEMU pid, cgroup, exit     |  step processes (UID 0) + guest dockerd
```

- The step observer is `StepHost` in the worker process ([JobRunner.cs L75-87](https://github.com/actions/runner/blob/75697f7df6b1104a47f8109b276e38f700fd921f/src/Runner.Worker/JobRunner.cs#L75-L87), [StepHost.cs L73-90](https://github.com/actions/runner/blob/75697f7df6b1104a47f8109b276e38f700fd921f/src/Runner.Worker/Handlers/StepHost.cs#L73-L90)). It runs in the same guest as root workflow code.
- The worker holds the job's reporting credential in memory and in its process environment. Guest root can read it.
- Independent records: QEMU start, cgroup limits, VM exit, wall time. Not independent: every launch, exit, timeline record, log and output byte.
- Expected boundary result: fails `observer-not-modifiable`, `observer-not-impersonable`, `required-step-not-suppressible` and `completion-not-manufacturable`. Moving the worker outside the guest would leave `StepHost` waiting on a local process, so the step would have to run elsewhere through a new step host. That is a deep runner change.

## T2: act, one job inside the guest

```
 host (trusted)                         | guest (job-controlled once step 1 starts)
                                        |
 controller --workflow, event on seed-->|  act planner + executor  <== launch and wait observer
     ^                                  |     |  self-hosted: os/exec wait on the guest host
     |                                  |     |  docker mode: exit code from guest dockerd (docker_run.go L553-590)
     |  serial bytes, output disk  <----+-----+  ACTIONS_RUNTIME_TOKEN and results URL in step env  <== result credentials
     |                                  |     v
 supervisor: QEMU pid, cgroup, exit     |  step processes (UID 0) + guest dockerd
```

- act both plans and executes. Its planner expands `needs` and matrices itself ([runner.go](https://github.com/nektos/act/blob/9ae6f10002ba61c3af7112d2a2df1458e22d872a/pkg/runner/runner.go)), so authorizing one cell requires showing it does not run the dependencies.
- In Docker mode the wait observer is the guest Docker daemon ([docker_run.go L553-590](https://github.com/nektos/act/blob/9ae6f10002ba61c3af7112d2a2df1458e22d872a/pkg/container/docker_run.go#L553-L590)), which the job controls as root.
- Independent and non-independent records are the same as T1. Expected boundary result: the same four failures.

## T3: observer outside the guest (not a candidate, costed alternative only)

```
 host (trusted)                                  | guest k (fresh per step)
 controller -> supervisor: boot VM_k for step k  |  harness writes LAUNCH k before exec,
             records first LAUNCH k byte offset, |  then execs step k as UID 0
             VM_k exit, cgroup, teardown         |  shared workspace disk carried to VM_k+1
```

The host launches every step itself, so an earlier step cannot suppress a later one and no step can report for another. The first launch record after a fresh boot comes from code that ran before any workflow code in that VM. The guest kernel still parses the shared workspace disk written by the previous step, so that parser stays exposed to job-written input. The step's own exit code is still self-reported, which equals the author's own control over the script. Neither pinned engine works this way. Adopting it means a new executor or a deep runner fork, which needs a new decision before M1.

## What counts as evidence in M0

Only host-side records: QEMU process identity and cgroup, the byte offset of each record in the serial file, the VM exit status, timing, and bytes read from host-owned disks with their SHA-256. Guest bytes inside those files are guest telemetry. A clean VM exit, a guest report line, an engine log, an in-guest double's request log or a host signature over any of them is not step evidence.
