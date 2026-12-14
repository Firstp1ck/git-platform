"""Guest supervisor of one Worker integration case. Runs as outer guest UID 0.

Copied into the seed as supervisor.py, so the confined trial's verified boot
line (systemd.run of /mnt/supervisor.py) and its command-line check are
reused unchanged. Standard library only.

Order of one case, every phase under the effective budget (wbudget.py):

  setup (<= setup s)   read the seed into a root-only directory and unmount
                       it (the Worker domain shares this mount namespace's
                       view until gp-wenter changes it, so no key may stay
                       readable); mount the job disk; create the job, Worker
                       and step cgroups and the worker and job network
                       namespaces; unpack the runner into RUNNER_ROOT; start
                       the double, the gateway listeners and the launch
                       server.
  job (<= job_wall s)  spawn Runner.Worker through gp-wenter worker mode,
                       prove its exec, write the job frame (and for W10 the
                       CancelRequest frame); wait for the supervisor's own
                       waitpid. At the deadline the CancelRequest is sent,
                       then the Worker cgroup is killed after the grace.
  observe              gateway decisions, the workspace manifest, the
                       double's state (and its export for a later case),
                       the Worker's exit status bound to completejob.
  teardown (<= cleanup s, always)
                       stop the launch server, kill and prove empty the
                       Worker, step and job cgroups, stop the double and
                       gateway, then the end record.

Records go to the supervisor-only serial port, signed with the run key
(confined/records.py). The first record is case_bind. Nothing a step or the
Worker prints is a record: launch facts come from the launch server and the
executor, the result from waitpid, service facts from the gateway and the
double's state as this process reads it.

Privileged operations go through an Ops object; GuestOps is the guest
implementation, the offline tests use a fake.
"""

import base64
import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import records  # noqa: E402  (confined/records.py, copied into the seed)
import wdomain  # noqa: E402
import wexec  # noqa: E402
import wiproto  # noqa: E402
import wserver  # noqa: E402
import gateway as wgateway  # noqa: E402

SEED = "/mnt"
PRIVATE = "/run/gp-wsup"
JOB = "/job"
CG = "/sys/fs/cgroup"
GPJOB = CG + "/gpjob"
CHANNEL = "/dev/ttyS1"
WORKER_UID = 1001
DOUBLE_PORT = 8090
EXPORT_MAX = 40 * 1024
DIAG_BUDGET = 256 * 1024
WORKER_EXIT_RESULT = {100: "success", 101: "success", 102: "failure", 103: "cancelled"}


class Recorder:
    """Signed records on a write-only fd (the serial port in the guest)."""

    def __init__(self, key, run_id, write):
        self.key, self.run_id, self.write = key, run_id, write
        self.seq = 0
        self.lock = threading.Lock()

    def emit(self, kind, **fields):
        with self.lock:
            record = {"kind": kind, "seq": self.seq, "run_id": self.run_id, "t": round(time.monotonic(), 3),
                      **fields}
            if kind == "end":
                record["records"] = self.seq + 1
            try:
                text = records.encode(self.key, self.run_id, self.seq, record)
            except records.RecordTooLarge as error:
                text = records.encode(self.key, self.run_id, self.seq,
                                      {"kind": "record_oversize", "seq": self.seq, "run_id": self.run_id,
                                       "record_kind": kind, "error": str(error)[:200]})
            self.write((text + "\n").encode())
            self.seq += 1


class Deadline(RuntimeError):
    pass


class Supervisor:
    def __init__(self, ops, plan, key, gateway_key, emit, clock=time.monotonic):
        self.ops, self.plan, self.key, self.gateway_key = ops, plan, key, gateway_key
        self.emit = emit
        self.clock = clock
        self.budget = plan["budget"]
        self.errors = []
        self.seconds = {}
        self.started = clock()
        self.gateway = None
        self.server = None
        self.worker = None
        self.worker_exit = None

    # ---- phases -------------------------------------------------------------
    def run(self):
        p = self.plan
        self.emit("case_bind", case=p["case"], authorization=p["authorization"], revision=p["revision"],
                  **{k: p["compiled"][k] for k in ("job_sha256", "spec_sha256", "run_backend", "job_backend")})
        try:
            self.timed("setup", self.budget["setup"], self.setup)
            self.timed("job", self.budget["job_wall"], self.job)
            self.observe()
        except Exception as error:  # every failure ends in teardown; nothing is retried
            self.errors.append(f"{type(error).__name__}: {error}"[:300])
            self.emit("supervisor_error", error=self.errors[-1], trace=traceback.format_exc()[-1500:])
        finally:
            verified = self.timed("cleanup", self.budget["cleanup"], self.teardown, raise_late=False)
            self.emit("end", teardown_verified=bool(verified) and not self.errors, errors=list(self.errors),
                      seconds=dict(self.seconds))
        return 0 if not self.errors else 1

    def timed(self, name, limit, action, raise_late=True):
        begin = self.clock()
        try:
            return action(begin + limit)
        finally:
            self.seconds[name] = round(self.clock() - begin, 3)
            if self.seconds[name] > limit:
                self.errors.append(f"budget_exceeded:{name}")
                if raise_late:
                    raise Deadline(name)

    def setup(self, deadline):
        ops, p = self.ops, self.plan
        self.emit("phase", name="setup")
        ops.private_seed()
        self.emit("phase", name="seed_unmounted", unmounted=ops.unmount_seed())
        ops.prepare_job_disk()
        self.cgroups = ops.make_cgroups(self.budget)
        self.netns = ops.make_netns()
        ops.install_runner(wdomain.runner_file(p["worker_origin"].rstrip("/")))
        port = ops.start_double(DOUBLE_PORT, p.get("service_import"))
        lookup = wgateway.StateLookup(ops.double_state_dir() + "/state.json")
        c = p["compiled"]
        self.gateway = wgateway.Gateway(self.gateway_key, c["run_backend"], c["job_backend"], p["git_repos"],
                                        wdomain.Upstream("127.0.0.1", port),
                                        f"http://127.0.0.1:{port}", p["workload_origin"],
                                        readable_jobs=c.get("readable_jobs", ()), artifact_lookup=lookup,
                                        worker_origin=p["worker_origin"])
        self.http = [wdomain.serve(self.gateway, "worker",
                                   ops.listen(self.netns["worker"], wdomain.WORKER_PORT)),
                     wdomain.serve(self.gateway, "workload",
                                   ops.listen(self.netns["job"], wdomain.WORKLOAD_PORT))]
        layout = ops.layout()
        executor = ops.executor(self.emit, layout, self.cgroups, self.netns, self.budget)
        self.server = wserver.LaunchServer(ops.launch_socket(), layout, p["pins"], executor, self.emit,
                                           step_seconds=self.budget["step_default"])
        probe = p.get("fixture_env")
        if probe:
            # W12 only: the pinned ScriptHandler does not pass ACTIONS_RESULTS_URL/ACTIONS_RUNTIME_TOKEN to a
            # run step, so the frozen probe script gets them from here; no other launch does. Names only
            # reach a record.
            values = {"ACTIONS_RESULTS_URL": p["workload_origin"], "ACTIONS_RUNTIME_TOKEN": p["fixture_token"]}
            self.server.env_overlay = lambda plan: values if plan.get("script_sha256") == probe["script_sha256"] \
                else {}
        self.server.start()
        ops.write_shim(wdomain.shim_config(ops.launch_socket(), ops.shim_state_dir()), p.get("shim_fault"))
        if self.clock() > deadline:
            raise Deadline("setup")

    def job(self, deadline):
        ops, p = self.ops, self.plan
        self.emit("phase", name="job")
        self.worker, exec_facts = ops.spawn_worker(self.cgroups, self.netns)
        self.emit("worker_exec", **exec_facts)
        if exec_facts.get("exe_match") is not True:
            raise RuntimeError("Runner.Worker exec not proved")
        self.worker.send(wdomain.MESSAGE_JOB, ops.job_message())
        cancel = p.get("cancel")
        timer = None
        if cancel:
            timer = threading.Thread(target=self.cancel_after, args=(cancel, deadline), daemon=True)
            timer.start()
        exit_code, initiated = ops.wait_worker(self.worker, deadline, self.budget["cancel_grace"])
        self.worker_exit = exit_code
        self.emit("worker_wait", pid=self.worker.pid, exit=exit_code, initiated=initiated,
                  frames=list(self.worker.sent))
        if initiated == "deadline":
            raise Deadline("job")

    def cancel_after(self, cancel, deadline):
        """W10: CancelRequest over the spawnclient pipe, delay_seconds after launch after_launch started."""
        want = cancel["after_launch"]
        while self.clock() < deadline:
            started = self.server.launch_started_at(want) if self.server else None
            if started is not None:
                time.sleep(max(0.0, started + cancel["delay_seconds"] - self.clock()))
                self.worker.send(wdomain.MESSAGE_CANCEL, "")
                self.emit("worker_cancel_sent", after_launch=want, delay_seconds=cancel["delay_seconds"])
                return
            time.sleep(0.05)

    def observe(self):
        ops, p = self.ops, self.plan
        if not self.server.stop():
            raise RuntimeError("launch server connections did not finish")
        files, complete = ops.workspace_manifest()
        self.emit("workspace", complete=complete, files=files)
        decisions = self.gateway.observations()
        self.emit("gateway", decisions=decisions)
        summary = ops.service_summary()
        self.emit("service_state", summary=summary)
        if p.get("export_service_state"):
            data = ops.service_export()
            if len(data) > EXPORT_MAX:
                raise RuntimeError(f"service export {len(data)} bytes exceeds {EXPORT_MAX}")
            self.emit("service_export", sha256=hashlib.sha256(data).hexdigest(), size=len(data),
                      data=base64.b64encode(data).decode())
        completions = [d for d in decisions if d.get("decision") == "worker:completejob"]
        self.emit("worker_result", result=WORKER_EXIT_RESULT.get(self.worker_exit), worker_exit=self.worker_exit,
                  completejob_sha256=completions[-1].get("body_sha256") if completions else None)

    def teardown(self, deadline):
        steps = []

        def attempt(name, action):
            try:
                action()
            except Exception as error:
                steps.append(f"{name}: {type(error).__name__}: {error}"[:200])

        if self.server is not None:
            attempt("launch_server", lambda: self.server.stop() or None)
        for server in getattr(self, "http", []):
            attempt("gateway_http", lambda s=server: (s.shutdown(), s.server_close()))
        attempt("kill_cgroups", lambda: self.ops.kill_all(deadline))
        attempt("stop_double", self.ops.stop_double)
        facts = self.ops.teardown_facts()
        complete = facts.get("job_pids_current") == "0" and facts.get("worker_pids_current") == "0" and \
            facts.get("populated") == [] and not steps
        self.emit("teardown", complete=complete, errors=steps, **facts)
        return complete


# ---- guest operations ---------------------------------------------------------
def shift_tree(top):
    """Move a tree into the step's user namespace range (0 -> 100000), without following links."""
    def shifted(value):
        return value + wexec.UID_BASE if value < 65536 else value
    for parent, dirs, files in os.walk(top):
        for name in [""] + dirs + files:
            entry = os.path.join(parent, name)
            info = os.lstat(entry)
            os.lchown(entry, shifted(info.st_uid), shifted(info.st_gid))


def run(argv, timeout=60, **kw):
    return subprocess.run(argv, check=True, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL, **kw)


class GuestOps:
    """The privileged operations, as they run in the guest. Not exercised offline (no guest)."""

    def __init__(self, plan):
        self.plan = plan
        self.runner = wdomain.RUNNER_ROOT
        self.work = self.runner + "/_work"
        self.temp = self.work + "/_temp"
        repo = plan["repository"].split("/")[-1]
        self.workspace = f"{self.work}/{repo}/{repo}"
        self.double_proc = None
        self.netns_fds = {}

    def private_seed(self):
        os.makedirs(PRIVATE, mode=0o700, exist_ok=True)
        for name in os.listdir(SEED):
            source = os.path.join(SEED, name)
            target = os.path.join(PRIVATE, name)
            if os.path.isdir(source):
                shutil.copytree(source, target, symlinks=True)
            else:
                shutil.copyfile(source, target, follow_symlinks=False)
        os.chmod(PRIVATE, 0o700)

    def unmount_seed(self):
        run(["/usr/bin/umount", SEED], timeout=30)
        return not os.path.ismount(SEED)

    def prepare_job_disk(self):
        run(["/usr/bin/mkfs.ext4", "-q", "-F", "-E", "lazy_itable_init=1", "/dev/vdb"], timeout=120)
        os.makedirs(JOB, exist_ok=True)
        run(["/usr/bin/mount", "-o", "nodev,nosuid", "/dev/vdb", JOB], timeout=30)
        for sub in ("workspace", "wtree", "wroot", "double", "runner", "shim-state"):
            os.makedirs(f"{JOB}/{sub}", mode=0o755)
        os.makedirs("/gpw", exist_ok=True)
        run(["/usr/bin/mount", "--bind", f"{JOB}/runner", "/gpw"], timeout=30)
        self.prepare_workload_root()

    def prepare_workload_root(self):
        """The step's own /etc, /root, /home, /var, /opt, /srv, /usr/local (as the confined trial), shifted to
        the step's ID range, with a hosts file resolving actions.localhost; its temp and workspace trees."""
        wroot = JOB + "/wroot"
        shutil.copytree("/etc", wroot + "/etc", symlinks=True, dirs_exist_ok=True)
        shutil.copytree("/root", wroot + "/root", symlinks=True)
        shutil.copytree("/usr/local", wroot + "/usrlocal", symlinks=True)
        for name in ("home", "opt", "srv", "var", "var/lib", "var/cache", "var/log", "var/spool"):
            os.makedirs(f"{wroot}/{name}", exist_ok=True)
        os.makedirs(wroot + "/var/tmp", mode=0o1777, exist_ok=True)
        os.chmod(wroot + "/var/tmp", 0o1777)
        os.remove(wroot + "/etc/hosts") if os.path.lexists(wroot + "/etc/hosts") else None
        with open(wroot + "/etc/hosts", "w") as handle:
            handle.write(wdomain.HOSTS_TEXT)
        for name in ("etc", "root", "usrlocal", "home", "opt", "srv", "var"):
            shift_tree(f"{wroot}/{name}")
        for path in (JOB + "/workspace", JOB + "/wtree" + self.temp, JOB + "/wtree" + self.temp +
                     "/_runner_file_commands"):
            os.makedirs(path, mode=0o755, exist_ok=True)
            os.chown(path, wexec.UID_BASE, wexec.UID_BASE)

    def make_cgroups(self, budget):
        with open(CG + "/cgroup.subtree_control", "w") as handle:
            handle.write("+pids +memory")
        groups = {"job": GPJOB, "worker": CG + "/gpworker", "steps": GPJOB + "/steps"}
        for name, path in groups.items():
            os.mkdir(path)
        with open(GPJOB + "/cgroup.subtree_control", "w") as handle:
            handle.write("+pids +memory")
        for path, pids, memory in ((GPJOB, budget["job_pids_max"], budget["job_memory_bytes"]),
                                   (groups["worker"], budget["worker_pids_max"], budget["worker_memory_bytes"])):
            with open(path + "/pids.max", "w") as handle:
                handle.write(str(pids))
            with open(path + "/memory.max", "w") as handle:
                handle.write(str(memory))
            with open(path + "/memory.swap.max", "w") as handle:
                handle.write("0")
        return groups

    def make_netns(self):
        spaces = {}
        for name in ("worker", "job"):
            run(["/usr/bin/ip", "netns", "add", f"gpw-{name}"], timeout=15)
            run(["/usr/bin/ip", "-n", f"gpw-{name}", "link", "set", "lo", "up"], timeout=15)
            spaces[name] = f"/run/netns/gpw-{name}"
            self.netns_fds[name] = os.open(spaces[name], os.O_RDONLY | os.O_CLOEXEC)
        return spaces

    def install_runner(self, settings):
        with tarfile.open(PRIVATE + "/runner.tar.gz") as archive:
            archive.extractall(self.runner, filter="tar")
        for path in (self.work, self.temp, self.runner + "/_diag"):
            os.makedirs(path, exist_ok=True)
        with open(self.runner + "/.runner", "w") as handle:
            json.dump(settings, handle)
        with open(self.runner + "/.credentials", "w") as handle:
            json.dump({"scheme": "OAuth", "data": {}}, handle)
        for top in (self.work, self.runner + "/_diag"):
            for root, dirs, names in os.walk(top):
                for name in dirs + names + [""]:
                    os.lchown(os.path.join(root, name), WORKER_UID, WORKER_UID)
        os.makedirs(wdomain.SHIM_DIR, mode=0o755, exist_ok=True)
        shutil.copyfile(PRIVATE + "/gp-wlaunch", wdomain.SHIM_DIR + "/node")
        shutil.copyfile(PRIVATE + "/gp-wlaunch", wdomain.SHIM_DIR + "/bash")
        for name in ("node", "bash"):
            os.chmod(f"{wdomain.SHIM_DIR}/{name}", 0o755)
        with open(PRIVATE + "/hosts", "w") as handle:
            handle.write(wdomain.HOSTS_TEXT)

    def double_state_dir(self):
        return JOB + "/double"

    def start_double(self, port, service_import):
        state = self.double_state_dir()
        if service_import:
            with tarfile.open(PRIVATE + "/service-import.tar") as archive:
                archive.extractall(state, filter="data")
        os.makedirs(PRIVATE + "/git", exist_ok=True)
        os.makedirs("/tmp/git-repos", exist_ok=True)
        log = os.open(JOB + "/double.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
        # The reused double reads action archives from /mnt/actions and repositories from /tmp/git-repos.
        # It gets both in a private mount namespace, so the Worker's view of /mnt stays empty.
        script = 'mount --bind "$1" /mnt && mount --bind "$2" /tmp/git-repos && shift 2 && exec "$@"'
        try:
            self.double_proc = subprocess.Popen(
                ["/usr/bin/unshare", "--mount", "--propagation", "private", "--", "/usr/bin/sh", "-c", script, "sh",
                 PRIVATE + "/actions", PRIVATE + "/git", self.runner + "/externals/node24/bin/node",
                 PRIVATE + "/double.mjs", str(port), JOB + "/double.jsonl", state],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=JOB)
        finally:
            os.close(log)
        if not wdomain.wait_for_port("127.0.0.1", port, time.monotonic() + 20):
            raise RuntimeError("double did not listen")
        return port

    def listen(self, netns_path, port):
        return wdomain.listen_in(netns_path, port)

    def layout(self):
        return wiproto.Layout(self.runner, self.work, self.temp, self.workspace, wdomain.SHIM_DIR + "/bash")

    def executor(self, emit, layout, cgroups, netns, budget):
        cg = wexec.KernelCgroups(GPJOB)
        node = self.runner + "/externals/node24/bin/node"
        return wexec.ConfinedExecutor(
            layout, JOB, emit, cg,
            enter_argv=lambda plan, path: wdomain.step_enter_argv(
                PRIVATE + "/gp-wenter", path, wdomain.NETNS_FD, JOB, self.runner, self.work, self.temp,
                self.workspace, plan),
            # The shim covers node24/bin only in the Worker's mount namespace; here and in the step the
            # path is the runner's real node (gp-wenter binds node24 read-only into the step).
            expected_exe=lambda plan: "/usr/bin/bash" if plan["kind"] == "shell" else node,
            cancel_grace=budget["cancel_grace"], pass_fds={wdomain.NETNS_FD: self.netns_fds["job"]})

    def launch_socket(self):
        return wdomain.SHIM_DIR + "/wlaunch.sock"

    def shim_state_dir(self):
        return JOB + "/shim-state"

    def write_shim(self, config, fault):
        if fault:
            config = dict(config, fault_suppress_launch=fault)
        with open(wdomain.SHIM_DIR + "/gp-wlaunch.json", "w") as handle:
            json.dump(config, handle)
        os.lchown(self.shim_state_dir(), WORKER_UID, WORKER_UID)

    def job_message(self):
        with open(PRIVATE + "/job.json") as handle:
            return handle.read()

    def spawn_worker(self, cgroups, netns):
        from wjail import elf_interpreter
        wenter = PRIVATE + "/gp-wenter"
        worker_bin = self.runner + "/bin/Runner.Worker"
        allow = wdomain.worker_allowlist(self.runner, wdomain.SHIM_DIR,
                                         [elf_interpreter(worker_bin), "/usr/bin/python3"])
        argv = wdomain.worker_enter_argv(wenter, cgroups["worker"], wdomain.NETNS_FD, wdomain.SHIM_DIR,
                                         self.runner, PRIVATE + "/hosts", JOB + "/workspace", self.workspace,
                                         WORKER_UID, WORKER_UID, allow)
        env = {"PATH": f"{wdomain.SHIM_DIR}:/usr/bin", "HOME": self.runner, "LANG": "C.UTF-8",
               "RUNNER_ALLOW_RUNASROOT": "0", "DOTNET_CLI_TELEMETRY_OPTOUT": "1"}
        diag = os.open(JOB + "/worker-diag.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
        process = wdomain.WorkerProcess(argv, env, pass_fds={wdomain.NETNS_FD: self.netns_fds["worker"]})
        try:
            process.start(diag, diag)
        finally:
            os.close(diag)
        label, observed = wexec.trace_exec(process.pid, os.stat(wenter), os.stat(worker_bin),
                                           time.monotonic() + wexec.EXEC_DEADLINE)
        if label != "ok":
            os.kill(process.pid, signal.SIGKILL)
        return process, {"pid": process.pid, "exe_match": label == "ok", "label": label, "argv": observed,
                         "expected_argv": argv[argv.index("--") + 1:]}

    def wait_worker(self, process, deadline, grace):
        initiated = None
        while True:
            got, status = os.waitpid(process.pid, os.WNOHANG)
            if got:
                process.close_input()
                return (os.WEXITSTATUS(status) if os.WIFEXITED(status) else -os.WTERMSIG(status)), initiated
            now = time.monotonic()
            if now >= deadline and initiated is None:
                initiated = "deadline"
                process.send(wdomain.MESSAGE_CANCEL, "")
            if initiated == "deadline" and now >= deadline + grace:
                with open(CG + "/gpworker/cgroup.kill", "w") as handle:
                    handle.write("1")
            time.sleep(0.1)

    def workspace_manifest(self):
        return wdomain.workspace_manifest(JOB + "/workspace")

    def service_summary(self):
        return wdomain.service_summary(self.double_state_dir())

    def service_export(self):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            archive.add(self.double_state_dir(), arcname=".", filter=lambda info: info if not info.issym() else None)
        return buffer.getvalue()

    def kill_all(self, deadline):
        for path in (CG + "/gpworker", GPJOB):
            if os.path.isdir(path):
                with open(path + "/cgroup.kill", "w") as handle:
                    handle.write("1")
        while time.monotonic() < deadline:
            if not self.teardown_facts()["populated"]:
                return
            time.sleep(0.1)

    def stop_double(self):
        if self.double_proc is not None and self.double_proc.poll() is None:
            self.double_proc.terminate()
            self.double_proc.wait(timeout=10)

    def teardown_facts(self):
        def read(path):
            try:
                with open(path) as handle:
                    return handle.read().strip()
            except OSError:
                return None
        # A cgroup that was never created held nothing; one that exists but cannot be read counts as populated.
        groups = [p for p in (CG + "/gpworker", GPJOB) if os.path.isdir(p)]
        populated = [p for p in groups if "populated 0" not in (read(p + "/cgroup.events") or "")]
        return {"job_pids_current": read(GPJOB + "/pids.current") if GPJOB in groups else "0",
                "worker_pids_current": read(CG + "/gpworker/pids.current") if CG + "/gpworker" in groups else "0",
                "populated": populated, "cgroups_present": groups}


def main():
    with open(SEED + "/plan.json") as handle:
        plan = json.load(handle)
    with open(SEED + "/run.key") as handle:
        key = bytes.fromhex(handle.read().strip())
    with open(SEED + "/gateway.key") as handle:
        gateway_key = bytes.fromhex(handle.read().strip())
    fd = os.open(CHANNEL, os.O_WRONLY | os.O_NOCTTY | os.O_CLOEXEC)
    import tty
    tty.setraw(fd)

    def write(data):
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]

    recorder = Recorder(key, plan["run_id"], write)
    return Supervisor(GuestOps(plan), plan, key, gateway_key, recorder.emit).run()


if __name__ == "__main__":
    sys.exit(main())
