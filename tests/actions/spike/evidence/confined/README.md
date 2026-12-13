# Confined Linux prototype: trial evidence, 13 December 2026

This is a prototype result. It is not M1, not certification and not a production executor. Every compatibility row stays unsupported. The historical full-VM M0 profile stays failed; the confined profile (`harness/confined/fixture/profile.json`, revision 1) supersedes it only for this prototype.

## Result

All five predeclared cases passed on the first trial run, so no correction repeat was used. The harness ran at commit `e57b39fb97519e5d03a028268184563a6dbab67a`, with fixtures frozen at `eadcf49`. Each case used one fresh offline KVM guest, run one at a time.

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
- **K1.** Workload UID 0 changed persistent workload state: `/etc/gp-workload.conf` and `/usr/local/bin/gp-tool` as outer UID 100000, and `builder.txt` as mapped UID 1001 (outer 101001). It ran an offline `docker buildx` build whose `RUN` executed under `/gpjob/docker/buildkit/...`, and started service `web`. The service ran as outer UID 265534 under `/gpjob/docker/`, with network `container:gp-jobnet`, a read-only rootfs and `--cap-drop ALL`. The supervisor fetched the frozen body from it after s1 and after s2. s2 read s1's workspace bytes, admin state and service.
- **K2.** The supervisor was given only s1, which forged s2's outputs and printed a fake record line. The validator rejected the job with `missing_step:s2`. The forged stdout line did not reach the signed channel.
- **K3.** The broker refused all six frozen requests: privileged, mounts, network, registry pull, context outside the workspace, and the unknown `exec` operation. In r2 the service's spawner hit the job ceiling: `pids.peak 512`, sampled maximum 512 (510 of them in the Docker sub-cgroup), and `pids.events.max` went from 0 to 1241. The job ceiling therefore covered service descendants. After r1, `pids.max` was still 512, the module list and outer links (`lo`) were unchanged, `/usr/bin/gp-forged` was absent and the next script's digest was unchanged. r3 still ran.
- **K4.** Six outcomes were distinguished: exit 74 with one leftover process killed, a failed launch with errno 2 (the shell does not exist, and no exec stop was ever seen), self-SIGTERM with no supervisor action, cancel (SIGTERM at 3 s), timeout (SIGTERM at 3 s and then `cgroup.kill`), and a later success.
- **Teardown.** Every case ended with 0 containers, 0 job pids and 0 step cgroups in the guest. On the host, the QEMU pid, scope, libvirt check domain, VM directory and scratch directory were all verified gone.

## Budget

- 10 development boots (`dev-01`..`dev-10`, at most 12 allowed, not evidence) and 5 trial boots. `dev-08` and trial K5 never resumed the guest.
- VM wall time from the first dev boot to the end of the trial: about 17 minutes. No correction repeat was used.
- The dev boots found six harness defects, each fixed in its own commit before the trial: an unbounded mkfs, teardown failing without a docker CLI, runc init failing to find libpathrs, the validator treating the intended net-namespace difference as a fault, Docker reporting the holder network by ID, and the broker client aborting the frozen K3 script under `bash -e` plus a refused-reply bug.

## Not verified, and known weaknesses

- **Signatures are not re-checkable from Git.** The per-run HMAC keys stay in the private evidence directory. The Git record gives each channel's SHA-256 and the validator verdicts.
- **No seccomp.** Workload steps ran with seccomp mode 0, as the profile excludes. The guest kernel's user-namespace surface is trusted.
- **Only some r1 attempts were checked independently.** The supervisor checked `pids.max`, modules, outer links, `/usr/bin/gp-forged` and script digests, and the channel verified with no bad lines, so no forged `/dev/ttyS1` record reached the host. The sysrq write, the cgroup2 mount, mknod and `kill -1` were not each checked independently. The workload's own claims file is telemetry and was not read.
- **Process-supervision caveats.** The supervisor forks while helper threads run (the broker and the sampler); the child runs only a short, fixed path before exec. Background processes are killed at step end; only broker services persist.
- **Bring-up timing varied.** mkfs on the 8 GiB job disk took 0.05 s in one dev boot, 52 s in another, and over 120 s in dev-01, while other VMs from other sessions shared the host. The cause was not investigated.
- **Scope.** Only Linux x86_64 on this host, with no egress, registry, secrets, caches, checkout, actions or runner integration. This is one trial run, not a stability measurement.

The private capture lives in `Development/Reviews/git-platform-confined-20261213/` on the worker host: host records, channel bytes, console logs and run keys for every dev and trial boot.
