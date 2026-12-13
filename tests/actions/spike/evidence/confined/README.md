# Confined Linux prototype: trial evidence, 13 December 2026

The [14 December trial](clean-2026-12-14.md) has its own authorization, inputs and results. This page keeps the earlier observations for comparison.

**Exploratory evidence only.** The worker exceeded the agreed repeat limit. The first validator also accepted incomplete records in offline tests. M0 remains open. Every compatibility row stays unsupported. The [confined profile](../../harness/confined/fixture/profile.json) applies only to this experiment. The historical full-VM profile remains failed.

## Result

The original validator matched each of the last five results to its expectation. Its `all_pass` field records that comparison only. The harness ran at commit `e57b39fb97519e5d03a028268184563a6dbab67a`, with fixtures frozen at `eadcf49`. Each case used one fresh offline KVM guest, run one at a time.

| Case | Expected | Validator result | Guest wall |
|---|---|---|---|
| K5 permit-withheld | not_started | not_started, permit refused (`host_cgroup`), `cont` never sent, 0 serial bytes | not resumed |
| K1 two-step-pass | success | success | 18.3 s |
| K2 missing-step | rejected `missing_step:s2` | rejected `missing_step:s2` | 11.0 s |
| K3 limits-and-refusals | success | success | 19.1 s |
| K4 process-outcomes | failure | failure | 22.3 s |

Machine-readable record: [trial-2026-12-13.json](trial-2026-12-13.json), written by `harness/confined/curate.py`.

## What the records show

- **Host gate.** For every case QEMU started with `-S` in a `t3build.slice` scope. Before the permit, the host read the real QEMU process: `cpu.max 200000 100000`, `memory.max 4294967296`, `memory.swap.max 0`, `pids.max 512`. The parent io.max line for the NVMe disk was set, every writable file sat on the NVMe Development tree, `t3-vm-check` reported `dev` for all three disks, and HMP answered `paused (prelaunch)`. In K5 the host was told to expect `pids.max 256`, so it refused the permit and tore the VM down without resuming it.
- **Exec proof.** Each launched step showed its second `PTRACE_EVENT_EXEC` with `/proc/<pid>/exe` matching the outer `/usr/bin/bash` by device and inode. At that stop, the confinement facts were: uid/gid map `0 100000 65536`, its own user, mnt, uts, ipc and cgroup namespaces, the network namespace equal to the holder container's, the supervisor's PID namespace, cgroup `/gpjob/steps/<step>`, `NoNewPrivs 1`, outer UID 100000, and only the allowed `/dev` entries and job-disk mount roots.
- **K1.** Workload UID 0 changed `/etc/gp-workload.conf` and `/usr/local/bin/gp-tool` as outer UID 100000, and `builder.txt` as mapped UID 1001 (outer 101001). During the offline Docker build the sampler saw a populated cgroup under `/gpjob/docker/buildkit/`. It did not identify every build process. Service `web` ran as outer UID 265534 under `/gpjob/docker/`, with network `container:gp-jobnet`, a read-only rootfs and `--cap-drop ALL`. The supervisor fetched the frozen body after both steps. The second step read the shared workspace, admin state and service.
- **K2.** The supervisor was given only s1, which wrote imitation outputs and printed a fake record line. The validator rejected the job with `missing_step:s2`. The signed effects report included the stdout excerpt as telemetry. The validator did not accept that text as a completion record.
- **K3.** The broker refused all six frozen requests: privileged, mounts, network, registry pull, context outside the workspace, and the unknown `exec` operation. In r2 the service's spawner hit the job ceiling: `pids.peak 512`, sampled maximum 512 (510 of them in the Docker sub-cgroup), and `pids.events.max` went from 0 to 1241. The job ceiling therefore covered service descendants. After r1, `pids.max` was still 512, the module list and outer links (`lo`) were unchanged, `/usr/bin/gp-forged` was absent and the next script's digest was unchanged. r3 still ran.
- **K4.** Six outcomes were distinguished: exit 74 with one leftover process killed, a failed launch with errno 2 (the shell does not exist, and no exec stop was ever seen), self-SIGTERM with no supervisor action, cancel (SIGTERM at 3 s), timeout (SIGTERM at 3 s and then `cgroup.kill`), and a later success.
- **Teardown.** The four resumed trial cases reported zero containers, job tasks and step cgroups. K5 never resumed and has no guest cleanup record. All five host records reported cleanup. Failed queries could look like absence in this revision, so these records cannot prove complete teardown.

## Budget

The [attempt inventory](attempts-2026-12-13.json) includes all 15 starts. The integration owner checked every plan digest against the frozen case, verified channel authentication and sequence numbers locally, and matched each successful shell launch to its wait PID. The last five runs contained 140 authenticated records, 11 observed shell executions and one failed launch. Only the digests and selected facts are retained here.

| Case | Development labels before the five trial starts | What happened |
| --- | --- | --- |
| K1 | dev-01, dev-02, dev-03, dev-10 | The first two failed during setup. Both steps ran in the next two. |
| K3 | dev-04, dev-05, dev-06 | The first step exited 3, then 4 after a client correction. After a broker correction all three steps ran. This already exceeded one correction repeat. |
| K4 | dev-07 | All six step attempts ran. |
| K5 | dev-08 | QEMU stayed paused. |
| K2 | dev-09 | Only the first step ran, as planned. |

The original fixture allowed development labels, but those labels used the same job plans. They could not expand the owner's one-repeat allowance. Thirteen guests resumed. The two K5 instances did not. Across all starts the launchers recorded 765.498 seconds in total and 448.699 seconds in the guest intervals. The latter includes prelaunch checks on resumed guests and excludes the two withheld cases.

### Timing checks before the clean trial

The final five exploratory starts took 95.627 seconds in total. Of that, 70.737 seconds fell inside the four resumed guest intervals. The other 24.890 seconds include the entire K5 refusal, seed preparation and host cleanup. The recordings do not separate those costs.

The first setup exceeded 120 seconds during filesystem creation. In `3a0f01c` the worker enabled `nodiscard` and lazy journal initialization and raised the command timeout to 300 seconds. That timeout exceeded the 120-second setup budget. The setup checkpoint after filesystem creation reached 51.873 seconds in dev-03. It ranged from 0.092 to 0.665 seconds in the last four resumed guests. These measurements do not identify the cause of the variation.

On 14 December the integration owner timed the [pinned service build](../../harness/confined/fixture/pins.json) separately under `t3-build` on the same host, with Go 1.27.5 and downloads disabled. The first build with an empty temporary Go build cache took 6.575 seconds. A second build to a fresh output file with the same cache took 0.164 seconds. Both binaries matched the pinned SHA-256. This single pair measures compilation only. It gives no estimate of end-to-end savings or evidence for sharing any workflow state between jobs.

## Not verified, and known weaknesses

- **Signatures are not re-checkable from Git.** The per-run HMAC keys stay in the private evidence directory. The Git record gives each channel's SHA-256 and the validator verdicts.
- **No seccomp.** Workload steps ran with seccomp mode 0, as the profile excludes. The guest kernel's user-namespace surface is trusted.
- **Only some r1 attempts were checked independently.** The supervisor checked `pids.max`, modules, outer links, `/usr/bin/gp-forged` and script digests, and the channel verified with no bad lines, so no forged `/dev/ttyS1` record reached the host. The sysrq write, the cgroup2 mount, mknod and `kill -1` were not each checked independently. The workload's own claims file is telemetry and was not read.
- **Process-supervision caveats.** The supervisor forks while helper threads run (the broker and the sampler); the child runs only a short, fixed path before exec. Background processes are killed at step end; only broker services persist.
- **Bring-up timing varied.** mkfs on the 8 GiB job disk took 0.05 s in one dev boot, 52 s in another, and over 120 s in dev-01, while other VMs from other sessions shared the host. The cause was not investigated.
- **Scope.** Only Linux x86_64 on this host, with no egress, registry, secrets, caches, checkout, actions or runner integration. This is one trial run, not a stability measurement.

The private capture lives in `Development/Reviews/git-platform-confined-20261213/` on the worker host: host records, channel bytes, console logs and run keys for every dev and trial boot.
