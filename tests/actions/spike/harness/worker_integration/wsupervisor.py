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
import select
import signal
import stat
import struct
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
import wgitcheck  # noqa: E402
import wjail  # noqa: E402  (imported here: /mnt is unmounted before the Worker starts)

SEED = "/mnt"
PRIVATE = "/run/gp-wsup"
JOB = "/job"
CG = "/sys/fs/cgroup"
GPJOB = CG + "/gpjob"
CHANNEL = "/dev/ttyS1"
WORKER_UID = 1001
DOUBLE_PORT = 8090
SHIM_STATE = "/run/gp-wshim-state"
WORKLOAD_HOME = "/root"
EXPORT_MAX = 40 * 1024
EXPORT_CHUNK = 24 * 1024
STATE_MAX = 4 * 1024 * 1024
JOIN_SECONDS = 5
KILL_WAIT = 10
HELPERS = ("gp-wenter", "gp-wlaunch")
# The pinned Git packages (evidence/pins.json guest_packages); the guest ISO has no git.
GIT_PACKAGE_NAMES = ("git-2.56.1-1-x86_64.pkg.tar.zst", "perl-error-0.17031-1-any.pkg.tar.zst",
                     "perl-mailtools-2.22-3-any.pkg.tar.zst", "perl-timedate-2.36-1-any.pkg.tar.zst",
                     "zlib-ng-2.3.3-1-x86_64.pkg.tar.zst")
GIT_BINARIES = ("usr/bin/git", "usr/lib/git-core/git-http-backend", "usr/lib/git-core/git-remote-http")
PACKAGE_METADATA = {".PKGINFO", ".BUILDINFO", ".MTREE", ".INSTALL"}
# ActionManager.cs:1328-1352 unpacks action archives with tar -xzf, which runs gzip.
WORKER_TOOLS = ("/usr/bin/tar", "/usr/bin/gzip")
FRESH_STATE = {"artifacts": [], "caches": [], "nextId": 1}
DIAG_BUDGET = 256 * 1024
WORKER_EXIT_RESULT = {100: "success", 101: "success", 102: "failure", 103: "cancelled"}


class Recorder:
    """Signed records on a write-only fd (the serial port in the guest)."""

    def __init__(self, key, run_id, write):
        self.key, self.run_id, self.write = key, run_id, write
        self.seq = 0
        self.lock = threading.Lock()
        self.ended = False
        self.dropped = 0

    def emit(self, kind, **fields):
        with self.lock:
            if self.ended:
                # A thread that outlived teardown cannot add evidence after the end record; teardown already
                # reported it as unjoined, so the run is not verified.
                self.dropped += 1
                return
            self.ended = kind == "end"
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
        self.drain = None
        self.cancel_thread = None
        self.cancel_stop = threading.Event()
        self.cancel_lock = threading.Lock()
        self.cancel_facts = None

    # ---- phases -------------------------------------------------------------
    def run(self):
        p = self.plan
        self.emit("case_bind", case=p["case"], authorization=p["authorization"], revision=p["revision"],
                  run_id=p["run_id"],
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
        # Every privileged command of the phase gets at most the time the phase has left (GuestOps.bounded).
        self.ops.phase_deadline = begin + limit
        try:
            return action(begin + limit)
        finally:
            self.seconds[name] = round(self.clock() - begin, 3)
            if self.seconds[name] > limit:
                self.errors.append(f"budget_exceeded:{name}")
                if raise_late:
                    raise Deadline(name)

    def executor_emit(self, kind, **fields):
        """The executor's records, plus the time of each proved exec (W10's cancel timer starts there)."""
        if kind == "launch_exec" and fields.get("exe_match") is True and self.server is not None:
            self.server.note_exec(fields.get("index"), self.clock())
        self.emit(kind, **fields)

    def setup(self, deadline):
        ops, p = self.ops, self.plan
        self.emit("phase", name="setup")
        ops.private_seed()
        unmounted = ops.unmount_seed()
        self.emit("phase", name="seed_unmounted", unmounted=unmounted)
        if unmounted is not True:
            raise RuntimeError("seed still mounted after unmount")
        self.emit("git_installed", **ops.install_git())
        ops.prepare_job_disk()
        self.cgroups = ops.make_cgroups(self.budget)
        self.netns = ops.make_netns()
        ops.install_runner(wdomain.runner_file(p["worker_origin"].rstrip("/")))
        port, state = ops.start_double(DOUBLE_PORT, p.get("service_import"))
        self.emit("service_state_before", **state)
        lookup = wgateway.StateLookup(ops.double_state_dir() + "/state.json")
        c = p["compiled"]
        # The double answers on 127.0.0.1 but names its advertised origin in every URL it returns.
        self.gateway = wgateway.Gateway(self.gateway_key, c["run_backend"], c["job_backend"], p["git_repos"],
                                        wdomain.Upstream("127.0.0.1", port), double_origin(port),
                                        p["workload_origin"], readable_jobs=c.get("readable_jobs", ()),
                                        artifact_lookup=lookup, worker_origin=p["worker_origin"])
        self.http = [wdomain.serve(self.gateway, "worker",
                                   ops.listen(self.netns["worker"], wdomain.WORKER_PORT)),
                     wdomain.serve(self.gateway, "workload",
                                   ops.listen(self.netns["job"], wdomain.WORKLOAD_PORT))]
        layout = ops.layout()
        executor = ops.executor(self.executor_emit, layout, self.cgroups, self.netns, self.budget)
        access = ops.socket_access()
        self.server = wserver.LaunchServer(ops.launch_socket(), layout, p["pins"], executor, self.emit,
                                           step_seconds=self.budget["step_default"],
                                           owner_uid=access["owner_uid"], peer_uids=access["peer_uids"],
                                           chown_fn=access.get("chown"))
        if p.get("drop_result"):
            # W11 only: the first result is withheld once; the client must recover it by replay.
            self.server.faults["drop_result"] = p["drop_result"]
        probe = p.get("fixture_env")
        if probe:
            # W12 only: the pinned ScriptHandler does not pass ACTIONS_RESULTS_URL/ACTIONS_RUNTIME_TOKEN to a
            # run step, so the frozen probe script gets them from here; no other launch does. Names only
            # reach a record.
            values = {"ACTIONS_RESULTS_URL": p["workload_origin"], "ACTIONS_RUNTIME_TOKEN": p["fixture_token"]}
            self.server.env_overlay = lambda plan: values if plan.get("script_sha256") == probe["script_sha256"] \
                else {}
        self.server.start()
        self.emit("launch_socket", **self.server.socket_facts())
        ops.write_shim(wdomain.shim_config(wdomain.SHIM_DIR + "/wlaunch.sock", SHIM_STATE), p.get("shim_fault"))
        if self.clock() > deadline:
            raise Deadline("setup")

    def job(self, deadline):
        ops, p = self.ops, self.plan
        self.emit("phase", name="job")
        # No launch is admitted past the job deadline, and none gets step time beyond it.
        self.server.job_deadline = time.monotonic() + max(0.0, deadline - self.clock())
        self.worker, exec_facts = ops.spawn_worker(self.cgroups, self.netns)
        self.emit("worker_exec", **exec_facts)
        if exec_facts.get("exe_match") is not True:
            raise RuntimeError("Runner.Worker exec not proved")
        self.drain = PipeDrain(getattr(self.worker, "from_worker", None))
        if hasattr(self.worker, "from_worker"):
            self.worker.from_worker = None  # the drain owns and closes the reply end
        self.drain.start()
        self.worker.send(wdomain.MESSAGE_JOB, ops.job_message())
        cancel = p.get("cancel")
        if cancel:
            self.cancel_thread = threading.Thread(target=self.cancel_after, args=(cancel, deadline), daemon=True)
            self.cancel_thread.start()
        exit_code, initiated = ops.wait_worker(self.worker, deadline, self.budget["cancel_grace"])
        self.worker_exit = exit_code
        if self.cancel_thread is not None:
            with self.cancel_lock:
                self.cancel_stop.set()
            if not join_bounded(self.cancel_thread, JOIN_SECONDS):
                self.errors.append("cancel thread did not stop")
        self.emit("worker_wait", pid=self.worker.pid, exit=exit_code, initiated=initiated,
                  frames=list(self.worker.sent), cancel=self.cancel_facts)
        if exit_code is None:
            raise RuntimeError("Runner.Worker not reaped within the kill wait")
        if initiated == "deadline":
            raise Deadline("job")

    def cancel_after(self, cancel, deadline):
        """W10: CancelRequest over the spawnclient pipe, delay_seconds after launch after_launch's proved exec.

        The server reports a launch as started only once the executor proved its exec, so the timer
        never runs from a launch that failed before the workload existed. Teardown stops the wait.
        """
        want = cancel["after_launch"]
        while self.clock() < deadline and not self.cancel_stop.is_set():
            proved = self.server.launch_started_at(want) if self.server else None
            if proved is not None:
                due = proved + cancel["delay_seconds"]
                if due >= deadline:
                    self.errors.append("cancel not due before the job deadline")
                    return
                if self.cancel_stop.wait(max(0.0, min(due, deadline) - self.clock())):
                    return
                with self.cancel_lock:
                    now = self.clock()
                    # Rechecked after the wait: a stop, the deadline or a closed pipe means no frame.
                    if self.cancel_stop.is_set() or now >= deadline or now < due:
                        return
                    self.cancel_facts = {"after_launch": want, "exec_proved_at": proved, "sent_at": now,
                                         "waited": round(now - proved, 3), "deadline": deadline}
                    # Emitted before the write: the step's cancel, which the frame causes, must come after it.
                    self.emit("worker_cancel_sent", after_launch=want, delay_seconds=cancel["delay_seconds"])
                    try:
                        self.worker.send(wdomain.MESSAGE_CANCEL, "")
                    except (OSError, TimeoutError) as error:
                        self.cancel_facts = None
                        self.errors.append(f"cancel frame not written: {type(error).__name__}: {error}"[:200])
                return
            self.cancel_stop.wait(0.05)

    def observe(self):
        ops, p = self.ops, self.plan
        if not self.server.stop():
            raise RuntimeError("launch server connections did not finish")
        files, complete = ops.workspace_manifest()
        self.emit("workspace", complete=complete, files=files)
        decisions = self.gateway.observations()
        self.emit("gateway", decisions=decisions)
        if p.get("checkout_check"):
            self.emit("checkout_check", index=None, at="post_job", **ops.checkout_check())
        summary = ops.service_summary()
        self.emit("service_state", summary=summary)
        if p.get("export_service_state"):
            data = ops.service_export()
            for record in export_records(data):
                self.emit(record.pop("kind"), **record)
        completions = [d for d in decisions if d.get("decision") == "worker:completejob"]
        self.emit("worker_result", result=WORKER_EXIT_RESULT.get(self.worker_exit), worker_exit=self.worker_exit,
                  completejob_sha256=completions[-1].get("body_sha256") if completions else None)

    def teardown(self, deadline):
        steps = []

        def attempt(name, action):
            try:
                if action() is False:
                    steps.append(f"{name}: did not finish")
            except Exception as error:
                steps.append(f"{name}: {type(error).__name__}: {error}"[:200])

        def left(cap):
            return max(0.0, min(cap, deadline - self.clock()))

        if self.cancel_thread is not None:
            self.cancel_stop.set()
            attempt("cancel_thread", lambda: join_bounded(self.cancel_thread, left(JOIN_SECONDS)))
        # Admissions stop first, then active work is killed, and only then are the connections joined.
        if self.server is not None:
            attempt("launch_admissions", lambda: self.server.stop_accepting() and None)
        attempt("kill_cgroups", lambda: self.ops.kill_all(deadline))
        if self.server is not None:
            attempt("launch_server", lambda: self.server.stop(timeout=left(JOIN_SECONDS)))
        for server in getattr(self, "http", []):
            attempt("gateway_http", lambda s=server: (s.shutdown(), s.server_close()) and None)
        if self.worker is not None and hasattr(self.worker, "close"):
            attempt("worker_pipes", self.worker.close)
        if self.drain is not None:
            self.drain.stop.set()
            attempt("worker_output", lambda: join_bounded(self.drain, left(JOIN_SECONDS)))
            if self.drain.error:
                steps.append(f"worker_output: {self.drain.error}")
        attempt("stop_double", self.ops.stop_double)
        facts = self.ops.teardown_facts()
        if self.drain is not None:
            facts["worker_output_bytes"] = self.drain.received
        complete = facts.get("job_pids_current") == "0" and facts.get("worker_pids_current") == "0" and \
            facts.get("populated") == [] and not steps
        self.emit("teardown", complete=complete, errors=steps, **facts)
        return complete


# ---- helpers ------------------------------------------------------------------
def join_bounded(thread, seconds):
    """Join a thread within seconds; False when it is still alive (reported, never waited on further)."""
    thread.join(seconds)
    return not thread.is_alive()


class PipeDrain(threading.Thread):
    """Reads and discards what the Worker writes on its reply pipe, so it can never block on a full pipe.

    Owns the descriptor and closes it when it ends: at EOF, on a read error
    or once stop is set (polled every 0.2 s, so teardown can always end it).
    Counts bytes, keeps none.
    """

    def __init__(self, fd):
        super().__init__(daemon=True)
        self.fd = fd
        self.received = 0
        self.error = None
        self.stop = threading.Event()

    def run(self):
        if self.fd is None:
            return
        try:
            while not self.stop.is_set():
                ready, _, _ = select.select([self.fd], [], [], 0.2)
                if not ready:
                    continue
                chunk = os.read(self.fd, 65536)
                if not chunk:
                    break
                self.received += len(chunk)
        except (OSError, ValueError) as error:
            self.error = f"{type(error).__name__}: {error}"[:200]
        finally:
            os.close(self.fd)


def double_origin(port):
    """The origin the reused double puts in every URL it returns (guest/double.mjs: actions.localhost)."""
    return f"http://actions.localhost:{port}"


def export_records(data):
    """The service export as bounded chunk records and one closing summary record.

    One record holds at most records.MAX_PAYLOAD_CHARS characters of base64url
    JSON (49152 bytes of JSON), so a 40960-byte export cannot fit in one
    record after base64 encoding. Chunks of EXPORT_CHUNK bytes (32768 base64
    characters) leave room for the record fields.
    """
    if len(data) > EXPORT_MAX:
        raise RuntimeError(f"service export {len(data)} bytes exceeds {EXPORT_MAX}")
    chunks = [data[i:i + EXPORT_CHUNK] for i in range(0, len(data), EXPORT_CHUNK)] or [b""]
    out = [{"kind": "service_export_chunk", "index": n, "size": len(chunk),
            "data": base64.b64encode(chunk).decode()} for n, chunk in enumerate(chunks)]
    out.append({"kind": "service_export", "sha256": hashlib.sha256(data).hexdigest(), "size": len(data),
                "chunks": len(chunks)})
    return out


def sha256_path(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_value(path, value):
    with open(path, "w") as handle:
        handle.write(value)


def cgroup_limits(budget):
    """Files and values of the job and Worker cgroups; the budget names memory in MiB, the kernel wants bytes."""
    mib = 1024 * 1024
    return {"job": {"pids.max": str(budget["job_pids_max"]), "memory.max": str(budget["job_memory_mib"] * mib),
                    "memory.swap.max": "0"},
            "worker": {"pids.max": str(budget["worker_pids_max"]),
                       "memory.max": str(budget["worker_memory_mib"] * mib), "memory.swap.max": "0"}}


def package_members(name, listing):
    """The usr/ members of one pinned package; anything outside usr/ but the pacman metadata is refused."""
    members = []
    for entry in listing:
        if entry in PACKAGE_METADATA:
            continue
        parts = entry.rstrip("/").split("/")
        if entry.startswith("/") or not entry.startswith("usr/") or ".." in parts or "" in parts[:-1]:
            raise RuntimeError(f"{name}: member outside usr/: {entry[:120]}")
        members.append(entry)
    return members


def elf_needed(path):
    """DT_NEEDED sonames of a 64-bit little-endian ELF file, read without loading it."""
    with open(path, "rb") as handle:
        data = handle.read(64 * 1024 * 1024)
    if data[:4] != b"\x7fELF" or data[4] != 2 or data[5] != 1:
        raise RuntimeError(f"not a 64-bit little-endian ELF file: {path}")
    phoff, = struct.unpack_from("<Q", data, 0x20)
    phentsize, phnum = struct.unpack_from("<HH", data, 0x36)
    loads, dynamic = [], None
    for i in range(phnum):
        p_type, _, p_offset, p_vaddr, _, p_filesz = struct.unpack_from("<IIQQQQ", data, phoff + i * phentsize)
        if p_type == 1:
            loads.append((p_vaddr, p_offset, p_filesz))
        elif p_type == 2:
            dynamic = (p_offset, p_filesz)
    if dynamic is None:
        return []

    def offset_of(vaddr):
        for start, offset, size in loads:
            if start <= vaddr < start + size:
                return offset + vaddr - start
        raise RuntimeError(f"address outside the loaded segments: {path}")
    needed, strtab = [], None
    for at in range(dynamic[0], dynamic[0] + dynamic[1], 16):
        tag, value = struct.unpack_from("<qQ", data, at)
        if tag == 0:
            break
        if tag == 1:
            needed.append(value)
        elif tag == 5:
            strtab = offset_of(value)
    if strtab is None:
        raise RuntimeError(f"no string table: {path}")
    return [data[strtab + n:data.index(b"\0", strtab + n)].decode() for n in needed]


def missing_libraries(sysroot, binaries):
    """Sonames the binaries need that are not files beneath sysroot/usr/lib; empty when all resolve."""
    missing = set()
    for rel in binaries:
        for soname in elf_needed(os.path.join(sysroot, rel)):
            if not os.path.exists(os.path.join(sysroot, "usr/lib", soname)):
                missing.add(soname)
    return sorted(missing)


def check_state_document(path):
    """The double's state.json must be one JSON object with the three keys the double reads. Returns counts."""
    with open(path, "rb") as handle:
        data = handle.read(STATE_MAX + 1)
    if len(data) > STATE_MAX:
        raise RuntimeError("double state too large")
    state = json.loads(data)
    if not isinstance(state, dict) or not isinstance(state.get("artifacts"), list) or \
            not isinstance(state.get("caches"), list) or not isinstance(state.get("nextId"), int):
        raise RuntimeError("double state is not a valid state document")
    return {"artifacts": len(state["artifacts"]), "caches": len(state["caches"]), "next_id": state["nextId"]}


def double_argv(private, runner, job, port):
    """The double in a private mount namespace: /mnt/actions holds only the action archives (the path the
    reused double reads), /tmp/git-repos only the case's repositories. The Worker's /mnt stays empty."""
    script = ('mount -t tmpfs -o mode=0755,size=1m gp-dmnt /mnt && mkdir /mnt/actions && '
              'mount --bind "$1" /mnt/actions && mount -t tmpfs -o mode=0755,size=1m gp-dtmp /tmp && '
              'mkdir /tmp/git-repos && mount --bind "$2" /tmp/git-repos && shift 2 && exec "$@"')
    return ["/usr/bin/unshare", "--mount", "--propagation", "private", "--", "/usr/bin/sh", "-c", script, "sh",
            private + "/actions", private + "/git", runner + "/externals/node24/bin/node", private + "/double.mjs",
            str(port), job + "/double.jsonl", job + "/double"]


def wait_bounded(process, deadline, grace, kill, clock=time.monotonic, waitpid=os.waitpid):
    """The Worker's waitpid: CancelRequest at the deadline, cgroup kill after the grace, then at most
    KILL_WAIT more. Returns (exit, initiated); exit is None when the Worker was never reaped."""
    initiated, killed = None, False
    while True:
        got, status = waitpid(process.pid, os.WNOHANG)
        if got:
            process.close_input()
            return (os.WEXITSTATUS(status) if os.WIFEXITED(status) else -os.WTERMSIG(status)), initiated
        now = clock()
        if now >= deadline and initiated is None:
            initiated = "deadline"
            try:
                process.send(wdomain.MESSAGE_CANCEL, "")
            except (OSError, TimeoutError):
                pass  # a Worker that cannot take the frame is killed after the grace below
        if initiated == "deadline" and now >= deadline + grace and not killed:
            kill()
            killed = True
        if killed and now >= deadline + grace + KILL_WAIT:
            return None, initiated
        time.sleep(0.1)


def shift_tree(top, chown=os.lchown):
    """Move a tree into the step's user namespace range (0 -> 100000), without following links."""
    def shifted(value):
        return value + wexec.UID_BASE if value < 65536 else value
    for parent, dirs, files in os.walk(top):
        for name in [""] + dirs + files:
            entry = os.path.join(parent, name)
            info = os.lstat(entry)
            chown(entry, shifted(info.st_uid), shifted(info.st_gid))


def run(argv, timeout=60, **kw):
    return subprocess.run(argv, check=True, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL, **kw)


class GuestOps:
    """The privileged operations, as they run in the guest.

    root, run_fn, chown_fn and popen_fn are offline test seams: the tests
    point root at a temporary tree and record the commands, ownership changes
    and processes instead of performing them. The guest passes none of them,
    so every path is the real one and every command runs.
    """

    def __init__(self, plan, root="", run_fn=None, chown_fn=os.lchown, popen_fn=subprocess.Popen):
        self.plan = plan
        self.root = root
        self._run = run_fn or run
        self.phase_deadline = None
        self.chown = chown_fn
        self.popen = popen_fn
        self.seed = root + SEED
        self.private = root + PRIVATE
        self.job = root + JOB
        self.cg = root + CG
        self.gpjob = root + GPJOB
        self.gpw = root + "/gpw"
        self.shim = root + wdomain.SHIM_DIR
        self.shim_state = root + SHIM_STATE
        self.runner = root + wdomain.RUNNER_ROOT
        self.work = self.runner + "/_work"
        self.temp = self.work + "/_temp"
        self.actions = self.work + "/_actions"
        repo = plan["repository"].split("/")[-1]
        self.workspace = f"{self.work}/{repo}/{repo}"
        self.double_proc = None
        self.netns_fds = {}

    def bounded(self, seconds):
        """seconds, clamped to what the current phase has left; Deadline once nothing is left."""
        if self.phase_deadline is None:
            return seconds
        left = self.phase_deadline - time.monotonic()
        if left <= 0:
            raise Deadline("phase deadline reached before a command")
        return min(seconds, left)

    def run(self, argv, timeout=60, **kw):
        return self._run(argv, timeout=self.bounded(timeout), **kw)

    def private_seed(self):
        """Copy the seed into a root-only directory, keeping each file's mode (the helpers must stay executable)."""
        os.makedirs(self.private, mode=0o700, exist_ok=True)
        for name in os.listdir(self.seed):
            source = os.path.join(self.seed, name)
            target = os.path.join(self.private, name)
            if os.path.islink(source):
                raise RuntimeError(f"seed entry is a link: {name}")
            if os.path.isdir(source):
                shutil.copytree(source, target, symlinks=True)
            else:
                shutil.copyfile(source, target, follow_symlinks=False)
                os.chmod(target, stat.S_IMODE(os.lstat(source).st_mode) & 0o755)
        os.chmod(self.private, 0o700)
        for helper in HELPERS:
            mode = stat.S_IMODE(os.lstat(os.path.join(self.private, helper)).st_mode)
            if mode & 0o100 == 0:
                raise RuntimeError(f"{helper} lost its execute bit in the private copy ({mode:o})")

    def unmount_seed(self):
        self.run(["/usr/bin/umount", SEED], timeout=30)
        return not os.path.ismount(self.seed)

    def install_git(self):
        """Verify and unpack the pinned Git packages into the live root (the ISO has no git).

        Each package must have its pinned digest, may only hold usr/ members
        and package metadata, and may not replace a file the ISO already has.
        Afterwards every shared library git, git-http-backend and
        git-remote-http need must resolve under /usr/lib. Returns facts.
        """
        packages = self.plan.get("git_packages") or {}
        if sorted(packages) != sorted(GIT_PACKAGE_NAMES):
            raise RuntimeError(f"git package set differs: {sorted(packages)}")
        sysroot = self.root or "/"
        for name in sorted(packages):
            path = f"{self.private}/packages/{name}"
            if sha256_path(path) != packages[name]:
                raise RuntimeError(f"git package digest mismatch {name}")
            listing = self.run(["/usr/bin/bsdtar", "-tf", path], timeout=60).stdout.decode().splitlines()
            members = package_members(name, listing)
            clash = [m for m in members if not m.endswith("/") and os.path.lexists(os.path.join(sysroot, m))]
            if clash:
                raise RuntimeError(f"{name} would replace {clash[0]}")
            self.run(["/usr/bin/bsdtar", "-xpf", path, "-C", sysroot, "usr"], timeout=120)
        missing = missing_libraries(sysroot, GIT_BINARIES)
        if missing:
            raise RuntimeError("git libraries missing: " + ", ".join(missing)[:200])
        return {"packages": dict(packages), "binaries": list(GIT_BINARIES)}

    def prepare_job_disk(self):
        self.run(["/usr/bin/mkfs.ext4", "-q", "-F", "-E", "lazy_itable_init=1", "/dev/vdb"], timeout=120)
        os.makedirs(self.job, exist_ok=True)
        self.run(["/usr/bin/mount", "-o", "nodev,nosuid", "/dev/vdb", JOB], timeout=30)
        # The Worker runs in this mount namespace: the backing trees stay root-only. It reaches its runner
        # through /gpw and the workspace through its own read-only bind, never through /job.
        os.chmod(self.job, 0o700)
        for sub in ("workspace", "wtree", "wroot", "double", "runner", "mnt"):
            os.makedirs(f"{self.job}/{sub}", mode=0o755)
        os.chmod(self.job + "/double", 0o700)
        os.makedirs(self.shim_state, mode=0o700)
        self.chown(self.shim_state, WORKER_UID, WORKER_UID)
        os.makedirs(self.gpw, exist_ok=True)
        self.run(["/usr/bin/mount", "--bind", f"{JOB}/runner", "/gpw"], timeout=30)
        self.prepare_workload_root()

    def prepare_workload_root(self):
        """The step's own /etc, /root, /home, /var, /opt, /srv, /usr/local (as the confined trial), shifted to
        the step's ID range, with a hosts file resolving actions.localhost; its temp and workspace trees."""
        wroot = self.job + "/wroot"
        shutil.copytree(self.root + "/etc", wroot + "/etc", symlinks=True, dirs_exist_ok=True)
        shutil.copytree(self.root + "/root", wroot + "/root", symlinks=True)
        shutil.copytree(self.root + "/usr/local", wroot + "/usrlocal", symlinks=True)
        for name in ("home", "opt", "srv", "var", "var/lib", "var/cache", "var/log", "var/spool"):
            os.makedirs(f"{wroot}/{name}", exist_ok=True)
        os.makedirs(wroot + "/var/tmp", mode=0o1777, exist_ok=True)
        os.chmod(wroot + "/var/tmp", 0o1777)
        os.remove(wroot + "/etc/hosts") if os.path.lexists(wroot + "/etc/hosts") else None
        with open(wroot + "/etc/hosts", "w") as handle:
            handle.write(wdomain.HOSTS_TEXT)
        for name in ("etc", "root", "usrlocal", "home", "opt", "srv", "var"):
            shift_tree(f"{wroot}/{name}", self.chown)
        logical_temp = wdomain.RUNNER_ROOT + "/_work/_temp"
        for path in (self.job + "/workspace", self.job + "/wtree" + logical_temp,
                     self.job + "/wtree" + logical_temp + "/_runner_file_commands"):
            os.makedirs(path, mode=0o755, exist_ok=True)
            self.chown(path, wexec.UID_BASE, wexec.UID_BASE)

    def make_cgroups(self, budget):
        with open(self.cg + "/cgroup.subtree_control", "w") as handle:
            handle.write("+pids +memory")
        groups = {"job": self.gpjob, "worker": self.cg + "/gpworker", "steps": self.gpjob + "/steps"}
        for path in groups.values():
            os.mkdir(path)
        with open(self.gpjob + "/cgroup.subtree_control", "w") as handle:
            handle.write("+pids +memory")
        for path, values in cgroup_limits(budget).items():
            target = self.gpjob if path == "job" else groups["worker"]
            for name, value in values.items():
                with open(f"{target}/{name}", "w") as handle:
                    handle.write(value)
        return groups

    def make_netns(self):
        spaces = {}
        for name in ("worker", "job"):
            self.run(["/usr/bin/ip", "netns", "add", f"gpw-{name}"], timeout=15)
            self.run(["/usr/bin/ip", "-n", f"gpw-{name}", "link", "set", "lo", "up"], timeout=15)
            spaces[name] = f"/run/netns/gpw-{name}"
            self.netns_fds[name] = os.open(self.root + spaces[name], os.O_RDONLY | os.O_CLOEXEC)
        return spaces

    def install_runner(self, settings):
        with tarfile.open(self.private + "/runner.tar.gz") as archive:
            archive.extractall(self.runner, filter="tar")
        # _actions exists before the first step even for a shell-only job: gp-wenter binds it read-only and
        # ActionManager only recreates it when the job has actions to prepare.
        for path in (self.work, self.temp, self.actions, self.runner + "/_diag"):
            os.makedirs(path, exist_ok=True)
        with open(self.runner + "/.runner", "w") as handle:
            json.dump(settings, handle)
        with open(self.runner + "/.credentials", "w") as handle:
            json.dump({"scheme": "OAuth", "data": {}}, handle)
        for top in (self.work, self.runner + "/_diag"):
            for parent, dirs, names in os.walk(top):
                for name in dirs + names + [""]:
                    self.chown(os.path.join(parent, name), WORKER_UID, WORKER_UID)
        os.makedirs(self.shim, mode=0o755, exist_ok=True)
        for name in ("node", "bash"):
            shutil.copyfile(self.private + "/gp-wlaunch", f"{self.shim}/{name}")
            os.chmod(f"{self.shim}/{name}", 0o755)
        with open(self.private + "/hosts", "w") as handle:
            handle.write(wdomain.HOSTS_TEXT)

    def ensure_actions_dir(self):
        """Recreate an empty _actions owned by the Worker when ActionManager removed it; True when created."""
        if os.path.isdir(self.actions) and not os.path.islink(self.actions):
            return False
        os.makedirs(self.actions, mode=0o755)
        self.chown(self.actions, WORKER_UID, WORKER_UID)
        return True

    def double_state_dir(self):
        return self.job + "/double"

    def prepare_double_state(self, service_import):
        """A fresh, empty double state, or the verified import of the source case's export. Returns facts."""
        state = self.double_state_dir()
        if os.listdir(state):
            raise RuntimeError("double state directory is not empty before setup")
        if service_import:
            path = self.private + "/service-import.tar"
            if sha256_path(path) != service_import:
                raise RuntimeError("service import digest differs from the plan")
            with tarfile.open(path) as archive:
                archive.extractall(state, filter="data")
            summary = check_state_document(state + "/state.json")
            return {"mode": "import", "sha256": service_import, **summary}
        os.makedirs(state + "/blobs")
        with open(state + "/state.json", "x") as handle:
            json.dump(FRESH_STATE, handle)
        return {"mode": "fresh", **check_state_document(state + "/state.json")}

    def start_double(self, port, service_import):
        facts = self.prepare_double_state(service_import)
        os.makedirs(self.private + "/git", exist_ok=True)
        log = os.open(self.job + "/double.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
        try:
            self.double_proc = self.popen(double_argv(self.private, self.runner, self.job, port),
                                          stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=self.job)
        finally:
            os.close(log)
        if not wdomain.wait_for_port("127.0.0.1", port, time.monotonic() + self.bounded(20)):
            raise RuntimeError("double did not listen")
        return port, facts

    def listen(self, netns_path, port):
        return wdomain.listen_in(netns_path, port)

    def layout(self):
        # The Worker writes the workspace through its bind of JOB/workspace; the supervisor reads it there.
        return wiproto.Layout(self.runner, self.work, self.temp, self.workspace, self.shim + "/bash",
                              workspace_backing=self.job + "/workspace")

    def executor(self, emit, layout, cgroups, netns, budget):
        cg = wexec.KernelCgroups(self.gpjob)
        node = self.runner + "/externals/node24/bin/node"
        return wexec.ConfinedExecutor(
            layout, self.job, emit, cg,
            enter_argv=lambda plan, path: wdomain.step_enter_argv(
                self.private + "/gp-wenter", path, wdomain.NETNS_FD, JOB, self.runner, self.work, self.temp,
                self.workspace, plan),
            # The shim covers node24/bin only in the Worker's mount namespace; here and in the step the
            # path is the runner's real node (gp-wenter binds node24 read-only into the step).
            expected_exe=lambda plan: "/usr/bin/bash" if plan["kind"] == "shell" else node,
            cancel_grace=budget["cancel_grace"], pass_fds={wdomain.NETNS_FD: self.netns_fds["job"]},
            log_budget=budget["bytes"]["step_logs_total"], home_map={self.runner: WORKLOAD_HOME},
            before_launch=self.ensure_actions_dir, after_effects=self.checkout_after,
            probe_paths=self.plan.get("cache_absent_paths", ()))

    def job_token(self):
        """The synthetic job token the compiled job carries (gateway-minted); used for absence checks only."""
        job = json.loads(self.job_message())
        value = (job.get("variables", {}).get("system.github.token") or {}).get("value")
        return value if isinstance(value, str) and value else None

    def checkout_check(self):
        """F9 facts for the workspace checkout (wgitcheck: plain file reads, no git process)."""
        spec = self.plan["checkout_check"]
        return wgitcheck.check(self.job + "/workspace", self.job_token(), spec["head"], spec["tree"],
                               spec.get("index"))

    def checkout_after(self, index):
        spec = self.plan.get("checkout_check")
        if not spec or index not in spec["after_launches"]:
            return None
        return self.checkout_check()

    def launch_socket(self):
        return self.shim + "/wlaunch.sock"

    def socket_access(self):
        """The launch socket belongs to the Worker UID (mode 0600) and only that UID may connect (SO_PEERCRED)."""
        return {"owner_uid": WORKER_UID, "peer_uids": {WORKER_UID}, "chown": self.chown}

    def shim_state_dir(self):
        return self.shim_state

    def write_shim(self, config, fault):
        if fault:
            config = dict(config, fault_suppress_launch=fault)
        with open(self.shim + "/gp-wlaunch.json", "w") as handle:
            json.dump(config, handle)

    def job_message(self):
        with open(self.private + "/job.json") as handle:
            return handle.read()

    def spawn_worker(self, cgroups, netns):
        wenter = self.private + "/gp-wenter"
        worker_bin = self.runner + "/bin/Runner.Worker"
        allow = wdomain.worker_allowlist(self.runner, wdomain.SHIM_DIR,
                                         [wjail.elf_interpreter(worker_bin), "/usr/bin/python3"],
                                         tools=WORKER_TOOLS)
        argv = wdomain.worker_enter_argv(wenter, cgroups["worker"], wdomain.NETNS_FD, wdomain.SHIM_DIR,
                                         self.runner, self.private + "/hosts", JOB + "/workspace", self.workspace,
                                         WORKER_UID, WORKER_UID, allow)
        env = {"PATH": f"{wdomain.SHIM_DIR}:/usr/bin", "HOME": self.runner, "LANG": "C.UTF-8",
               "RUNNER_ALLOW_RUNASROOT": "0", "DOTNET_CLI_TELEMETRY_OPTOUT": "1"}
        diag = os.open(self.job + "/worker-diag.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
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
        """waitpid within deadline + grace + KILL_WAIT. Returns (exit, initiated); exit None when unreaped."""
        return wait_bounded(process, deadline, grace, lambda: write_value(self.cg + "/gpworker/cgroup.kill", "1"))

    def workspace_manifest(self):
        return wdomain.workspace_manifest(self.job + "/workspace")

    def service_summary(self):
        return wdomain.service_summary(self.double_state_dir())

    def service_export(self):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            archive.add(self.double_state_dir(), arcname=".", filter=lambda info: info if not info.issym() else None)
        return buffer.getvalue()

    def kill_all(self, deadline):
        for path in (self.cg + "/gpworker", self.gpjob):
            if os.path.isdir(path):
                write_value(path + "/cgroup.kill", "1")
        while time.monotonic() < deadline:
            if not self.teardown_facts()["populated"]:
                return
            time.sleep(0.1)
        raise RuntimeError("cgroups still populated at the cleanup deadline")

    def stop_double(self):
        if self.double_proc is not None and self.double_proc.poll() is None:
            self.double_proc.terminate()
            try:
                self.double_proc.wait(timeout=self.bounded(10))
            except (subprocess.TimeoutExpired, Deadline):
                self.double_proc.kill()
                self.double_proc.wait(timeout=max(0.1, min(10, (self.phase_deadline or float("inf")) -
                                                           time.monotonic())))

    def teardown_facts(self):
        def read(path):
            try:
                with open(path) as handle:
                    return handle.read().strip()
            except OSError:
                return None
        # A cgroup that was never created held nothing; one that exists but cannot be read counts as populated.
        groups = [p for p in (self.cg + "/gpworker", self.gpjob) if os.path.isdir(p)]
        populated = [p for p in groups if "populated 0" not in (read(p + "/cgroup.events") or "")]
        return {"job_pids_current": read(self.gpjob + "/pids.current") if self.gpjob in groups else "0",
                "worker_pids_current": read(self.cg + "/gpworker/pids.current") if self.cg + "/gpworker" in groups
                else "0", "populated": populated, "cgroups_present": groups}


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
