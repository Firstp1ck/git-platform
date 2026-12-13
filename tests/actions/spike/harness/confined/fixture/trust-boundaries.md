# Confined Linux prototype: trust boundaries

Written before any confined harness code, from the revised plan decision 4 and the [frozen profile](profile.json). This topology applies only to the confined prototype. The [M0 diagrams](../../../trust-boundaries.md) and their failed results stay as they are.

The change from M0 is where workflow code runs. In M0 it ran as guest UID 0, so it controlled every in-guest observer. Here it runs as UID 0 inside a user namespace whose IDs map to outer UIDs 100000–165535. The outer guest root, which owns process launch, waiting, limits and the record channel, never runs workflow code.

## Topology

```
 host (trusted)                         | outer guest, UID 0 (trusted: runs no workflow code)
                                        |
 host.py under t3-build                 |  supervisor.py (systemd.run from read-only seed)
   systemd scope: CPU 200%, 4 GiB,      |    |- fork + PTRACE_TRACEME -> exec gp-enter -> exec step shell
   swap 0, 512 tasks                    |    |     exec stop #2: exe dev/ino, /proc/<pid> confinement facts
   QEMU -S (paused) -nic none           |    |- waitpid: exact exit code or signal; cancel and timeout
   HMP monitor on stdin pipe            |    |- cgroup /gpjob: pids.max 512, memory 3 GiB, swap 0
     'info status' -> verify -> 'cont'  |    |     steps/<id>  docker/<container>  (cgroup.kill per step)
                                        |    |- broker thread: /run/gp-broker/sock (fixed docker argv)
   serial1 file <--- HMAC records ------+----|  writes /dev/ttyS1 only
   serial0 file <--- console telemetry -+-- kernel console, systemd
   job.img (one writable disk) ---------+-> /job: workspace, workload root, step outputs, docker data
                                        |
                                        |  dockerd + containerd (UID 0, socket 0600, userns-remap
                                        |  base 200000, vfs, no bridge, cgroupfs parent /gpjob/docker)
                                        |
                                        | ...................... workload boundary ......................
                                        |  workload (untrusted): user ns 0->100000, own mnt/uts/ipc/cgroup ns
                                        |    /usr ro, /etc /root /home /var /opt /srv /usr/local rw (persistent)
                                        |    /workspace rw shared   /gp/out rw per step   /gp/steps ro
                                        |    /proc hidepid=invisible  minimal /dev  no /sys  no ttyS1
                                        |    net: loopback of the gp-jobnet container, shared with services
                                        |    /run/gp-broker/sock -> broker (narrow named operations)
                                        |  job containers (untrusted): user 65534, cap-drop ALL, read-only,
                                        |    no-new-privileges, network container:gp-jobnet, cgroup /gpjob/docker
```

## Components and authority

| Component | Runs as | What it can do | What it cannot do |
| --- | --- | --- | --- |
| host.py | Host user, inside `t3build.slice` | Start QEMU paused, read the scope's cgroup files, send `cont` only after every host check passes, read both serial files, stop and remove everything | Read the guest disk. It never parses the job's file system. |
| supervisor.py | Outer guest UID 0 | Launch, trace, wait, signal and clean up each step; create and limit `/gpjob`; hash workspace and step output files after the step's processes are gone; sign records | Nothing in the workload can reach it; it has no host channel except the two serial ports. |
| gp-enter | Outer guest UID 0 until its final `execve` | Join the step cgroup and the job network namespace, build the workload mount tree, enter the user namespace, exec the step shell | It is traced by the supervisor from its first instruction, so no other tracer can attach. |
| broker | Thread of supervisor.py | Run fixed `docker` command lines for build, service start and stop; refuse every other request with a named reason | It has no generic passthrough to the Docker API. |
| dockerd, containerd | Outer guest UID 0 | Build images and run job containers under `/gpjob/docker` | Its socket is not mounted in the workload. Containers run remapped to base 200000. |
| Workload step | UID 0 in its user namespace | Administer its own files, users, mounts and hostname; call the broker; read and write the workspace | Signal or see outer processes, write `/gpjob` limits, open devices, load modules, reach a network |
| Job container | UID 65534, remapped | Serve on loopback of the job network namespace | Mount, escalate, use another network, exceed the job ceiling |

## Evidence rules

- **Launch.** A step counts as launched only when the kernel stops the traced child at its second `PTRACE_EVENT_EXEC`. At that point `/proc/<pid>/exe` must have the device and inode of the outer file the plan names. The confinement facts are read during the same stop, before any workload instruction runs. A byte before exec, a status pipe or EOF, workload output, a container exit and a VM shutdown do not count.
- **Wait.** `waitpid` on the supervisor's direct child gives the exit code or signal. The record says whether the supervisor sent the signal and why (cancel or timeout).
- **Effects.** The supervisor hashes `/job/workspace` and the step's output directory after `cgroup.kill` has emptied the step cgroup. At that moment no workload process runs, and no job container has a mount on either directory. The workspace digest is the state after step *k*. Files in step *k*'s output directory can come only from step *k*, because no other process ever has that mount.
- **Channel.** Records go to `/dev/ttyS1`, a port the workload has no device node for and cannot create. Each record carries the run ID, a sequence number and an HMAC with a per-run key from the seed. The host verifies them; anything on the console port is telemetry.
- **Permit.** QEMU starts with `-S`. The host reads the scope limits, the QEMU binary and arguments, storage and `info status` while the guest has executed no instruction. Only then does it send `cont`. On any mismatch it tears down without `cont`.
- **What remains trusted.** The guest kernel, the verified ISO's live root, dockerd and the seed contents. A kernel exploit from the workload would break the guest-side guarantees. The profile lists this as a production exclusion.

## Expected weaknesses to look for

- A process the step leaves behind could write the workspace after the step. The supervisor kills the step cgroup before hashing, so a leftover cannot change the recorded digest. GitHub would keep it running until the job ends; this is a declared deviation.
- BuildKit `RUN` processes must land under `/gpjob/docker`. If they do not, the job ceiling does not cover builds, and K1 or K3 fail on `run_cgroups_under_job`.
- The broker resolves the build context under the workspace, which the workload controls. It refuses symlinks and `..`, and sends the context to dockerd, which copies symlinks without following them.
