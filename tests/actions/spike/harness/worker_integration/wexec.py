"""Guest executor: run one admitted launch plan in the workload and observe it.

The LaunchServer (wserver.py) decides; this module executes and observes:

1. stage: the script the supervisor hashed is copied (re-read and re-hashed,
   O_EXCL) into the workload's temp tree, and the command files are created
   empty there (cmdfiles.stage);
2. launch: posix_spawn gp-wenter --traceme step ...; gp-wenter stops itself
   as this process's tracee, its inode is checked, and the launch counts only
   at the next exec stop with the expected executable (the real
   /usr/bin/bash or the real Node binary, compared by device and inode). The
   observed /proc/PID/cmdline is recorded next to the decided argv
   (launch_exec);
3. wait: pidfd poll; a client cancel signals the step cgroup with the
   forwarded signal, a lost client or the step deadline sends SIGTERM, and
   cgroup.kill follows after the cancel grace. The supervisor's own waitpid
   result is recorded (launch_wait);
4. cleanup: the step cgroup is killed, proven empty and removed; task counts
   are sampled during the step and once more at its end, and an unreadable
   counter is counted as a read error, never as zero (launch_cleanup);
5. effects: only after verified cleanup and finished output relays are the
   command files copied back into the Worker's files (cmdfiles.copy_back).
   Otherwise the effects are withheld and named in the result.

Privileged operations go through two seams, so the offline tests can run the
same code unprivileged: CgroupOps (the job cgroup tree) and enter_argv (the
command that enters the workload). Production uses KernelCgroups and
gp-wenter step mode.
"""

import hashlib
import json
import os
import select
import signal
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import cmdfiles  # noqa: E402
import wiproto  # noqa: E402
from wiproto import Refused  # noqa: E402

import ctypes  # noqa: E402

PTRACE_TRACEME, PTRACE_CONT, PTRACE_DETACH, PTRACE_SETOPTIONS = 0, 7, 17, 0x4200
PTRACE_O_TRACEEXEC, PTRACE_O_EXITKILL, PTRACE_EVENT_EXEC = 0x10, 0x100000, 4
WALL = 0x40000000
EXEC_DEADLINE = 30
KILL_WAIT = 10
SAMPLE_SECONDS = 0.1
RELAY_JOIN = 10
UID_BASE = 100000

_libc = ctypes.CDLL(None, use_errno=True)
_libc.ptrace.argtypes = [ctypes.c_long, ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p]
_libc.ptrace.restype = ctypes.c_long


def ptrace(request, pid, data=0):
    if _libc.ptrace(request, pid, None, ctypes.c_void_p(data)) == -1:
        err = ctypes.get_errno()
        raise OSError(err, f"ptrace {request}: {os.strerror(err)}")


def waitpid_deadline(pid, options, deadline):
    """waitpid with a deadline; (0, 0) when it passes."""
    while True:
        got, status = os.waitpid(pid, options | os.WNOHANG)
        if got:
            return got, status
        if time.monotonic() >= deadline:
            return 0, 0
        time.sleep(0.005)


def read_cmdline(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            data = handle.read(65537)
    except OSError:
        return None
    if not data or len(data) > 65536 or not data.endswith(b"\0"):
        return None
    return [part.decode(errors="replace") for part in data[:-1].split(b"\0")]


def trace_exec(pid, enter, expected, deadline, on_stop=None):
    """Follow a child spawned as gp-wenter --traceme to its final exec.

    Returns (label, argv): ("ok", argv) when the exec stop shows the expected
    executable (device and inode) and the child is detached and running;
    ("exec_unverified", argv) when another executable was exec'd, the child
    still stopped; other labels when the child never got there. The caller
    kills the child on any label but "ok". on_stop(pid) runs at the final
    exec stop, after the executable matched and before the detach, while no
    instruction of the new program has run (the confinement facts).
    """
    stage = "traceme"
    while True:
        got, status = waitpid_deadline(pid, WALL, deadline)
        if got == 0:
            return "exec_deadline", None
        if os.WIFEXITED(status) or os.WIFSIGNALED(status):
            return "exited_before_exec", None
        sig, event = os.WSTOPSIG(status), status >> 16
        if stage == "traceme":
            if sig != signal.SIGSTOP:
                return "traceme_stop_missing", None
            info = os.stat(f"/proc/{pid}/exe")
            if (info.st_dev, info.st_ino) != (enter.st_dev, enter.st_ino):
                return "enter_mismatch", None
            ptrace(PTRACE_SETOPTIONS, pid, PTRACE_O_TRACEEXEC | PTRACE_O_EXITKILL)
            stage = "workload"
            ptrace(PTRACE_CONT, pid, 0)
            continue
        if sig == signal.SIGTRAP and event == PTRACE_EVENT_EXEC:
            info = os.stat(f"/proc/{pid}/exe")
            argv = read_cmdline(pid)
            if (info.st_dev, info.st_ino) != (expected.st_dev, expected.st_ino):
                return "exec_unverified", argv
            if on_stop is not None:
                on_stop(pid)
            ptrace(PTRACE_DETACH, pid, 0)
            return "ok", argv
        ptrace(PTRACE_CONT, pid, 0 if sig == signal.SIGTRAP else sig)


def _read_text(path, limit=65536):
    try:
        with open(path, "rb") as handle:
            return handle.read(limit).decode(errors="replace")
    except OSError:
        return None


def stop_facts(pid, proc="/proc"):
    """Confinement of a stopped tracee as the supervisor reads it (confined/supervisor.py confinement()).

    Read during the exec stop, so the facts describe the workload before it
    runs. A field that cannot be read is None, never a default.
    """
    base = f"{proc}/{pid}"
    status_text = _read_text(base + "/status") or ""
    status = dict(line.split(":\t", 1) for line in status_text.splitlines() if ":\t" in line)
    namespaces = ("user", "mnt", "uts", "ipc", "cgroup", "net", "pid")

    def link(path):
        try:
            return os.readlink(path)
        except OSError:
            return None
    own = {ns: link(f"{proc}/self/ns/{ns}") for ns in namespaces}
    theirs = {ns: link(f"{base}/ns/{ns}") for ns in namespaces}
    cgroup = next((line[3:] for line in (_read_text(base + "/cgroup") or "").splitlines()
                   if line.startswith("0::")), None)
    uid = status.get("Uid", "").split()
    nnp = status.get("NoNewPrivs", "").strip()

    def idmap(name):
        text = _read_text(f"{base}/{name}")
        return " ".join(text.split()) if text is not None else None
    return {"uid_map": idmap("uid_map"), "gid_map": idmap("gid_map"),
            "ns_differs": sorted(ns for ns in namespaces if own[ns] and theirs[ns] and own[ns] != theirs[ns]),
            "ns_unreadable": sorted(ns for ns in namespaces if not own[ns] or not theirs[ns]),
            "cgroup": cgroup, "no_new_privs": int(nnp) if nnp.isdigit() else None,
            "outer_uid": int(uid[0]) if uid and uid[0].isdigit() else None,
            "cap_eff": status.get("CapEff", "").strip() or None, "cap_bnd": status.get("CapBnd", "").strip() or None}


class LogBudget:
    """One stdout+stderr byte budget shared by every launch of the job (budget bytes.step_logs_total)."""

    def __init__(self, total):
        self.total = total
        self.used = 0
        self.dropped = 0
        self.lock = threading.Lock()

    def take(self, size):
        """How many of size bytes may still be forwarded; the rest is counted as dropped."""
        with self.lock:
            room = max(0, min(size, self.total - self.used))
            self.used += room
            self.dropped += size - room
            return room


class KernelCgroups:
    """Step cgroups beneath the job cgroup (cgroup v2)."""

    def __init__(self, job="/sys/fs/cgroup/gpjob"):
        self.job = job
        self.steps = job + "/steps"

    def create(self, name):
        path = f"{self.steps}/{name}"
        os.mkdir(path)
        return path

    def attach(self, path, pid):
        """gp-wenter moves itself into the cgroup before any other step; nothing to do here."""

    @staticmethod
    def _read(path):
        try:
            with open(path) as handle:
                return handle.read()
        except OSError:
            return None

    def procs(self, path):
        text = self._read(path + "/cgroup.procs")
        return None if text is None else [int(p) for p in text.split()]

    def signal(self, path, sig):
        pids = self.procs(path)
        for pid in pids or []:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        return None if pids is None else len(pids)

    def kill(self, path):
        with open(path + "/cgroup.kill", "w") as handle:
            handle.write("1")

    def populated(self, path):
        text = self._read(path + "/cgroup.events")
        if text is None:
            return None
        return "populated 1" in text

    def remove(self, path):
        os.rmdir(path)
        return not os.path.lexists(path)

    def sample(self):
        values = {}
        for key, path in (("job", self.job), ("steps", self.steps)):
            text = self._read(path + "/pids.current")
            values[key] = int(text) if text is not None and text.strip().isdigit() else None
        return values


class Window:
    """Task-count samples of one launch. A failed read is counted, never filled in."""

    def __init__(self):
        self.lock = threading.Lock()
        self.samples = 0
        self.read_errors = 0
        self.maxima = {}

    def add(self, values):
        with self.lock:
            self.samples += 1
            for key, value in values.items():
                if value is None:
                    self.read_errors += 1
                else:
                    self.maxima[key] = max(self.maxima.get(key, 0), value)


class Relay(threading.Thread):
    """Forwards one output pipe to the client within a byte budget; owns and closes fd."""

    def __init__(self, fd, number, sink, budget):
        super().__init__(daemon=True)
        self.fd, self.number, self.sink, self.budget = fd, number, sink, budget
        self.received = 0
        self.forwarded = 0
        self.error = None

    def run(self):
        try:
            while True:
                chunk = os.read(self.fd, 65536)
                if not chunk:
                    break
                self.received += len(chunk)
                room = self.budget.take(len(chunk))
                if room > 0:
                    self.forwarded += room
                    self.sink(chunk[:room], self.number)
        except OSError as error:
            self.error = f"{type(error).__name__}: {error}"[:200]
        finally:
            os.close(self.fd)


class ConfinedExecutor:
    """wserver Executor. emit(kind, **fields) writes signed records."""

    def __init__(self, layout, job_dir, emit, cgroups, enter_argv, expected_exe, uid=UID_BASE, gid=UID_BASE,
                 cancel_grace=10, log_budget=4 * 1024 * 1024, env_base=None, wtree=None, pass_fds=None,
                 home_map=None, before_launch=None, proc="/proc", after_effects=None, probe_paths=()):
        """wtree: the workload's copy of the Worker paths (JOB/wtree). The empty string is a test seam
        meaning the workload sees the Worker's own files, as an unprivileged test without mounts does.
        pass_fds: {target fd: source fd} handed to gp-wenter, e.g. the job network namespace.
        log_budget: bytes of stdout and stderr together that all launches of the job may forward.
        home_map: {inherited HOME: workload HOME}; the Worker's own HOME is not a path in the workload,
        an explicitly set HOME is kept. before_launch(): runs before each launch is staged and returns
        whether it had to recreate the action directory. after_effects(index): runs after a launch's
        effects were copied and before its result returns, so the next launch cannot have started; a
        dict it returns becomes a checkout_check record (F9). probe_paths: workspace-relative paths
        whose presence is recorded before each launch runs (cache absence before restore)."""
        self.layout = layout
        self.job = job_dir
        self.wtree = job_dir + "/wtree" if wtree is None else wtree
        self.emit = emit
        self.cgroups = cgroups
        self.enter_argv = enter_argv
        self.expected_exe = expected_exe
        self.uid, self.gid = uid, gid
        self.cancel_grace = cancel_grace
        self.logs = LogBudget(log_budget)
        self.env_base = env_base or {}
        self.pass_fds = dict(pass_fds or {})
        self.home_map = dict(home_map or {})
        self.before_launch = before_launch or (lambda: False)
        self.after_effects = after_effects or (lambda index: None)
        self.probe_paths = tuple(probe_paths)
        self.proc = proc
        self.count = 0
        # Set after a cleanup or command-file copy error: no further launch may run (wserver refuses it).
        self.halted = None

    def net_is_job(self, pid):
        """Whether the stopped tracee is in the job network namespace handed to gp-wenter; None without one."""
        import wdomain
        fd = self.pass_fds.get(wdomain.NETNS_FD)
        if fd is None:
            return None
        try:
            want = f"net:[{os.fstat(fd).st_ino}]"
            return os.readlink(f"{self.proc}/{pid}/ns/net") == want
        except OSError:
            return False

    def stage(self, plan):
        if plan["kind"] == "shell" and self.wtree:
            content = wiproto.read_regular(plan["script_path"], wiproto.MAX_SCRIPT)
            if hashlib.sha256(content).hexdigest() != plan["script_sha256"]:
                raise Refused("script_changed", plan["script_path"][:200])
            target = self.wtree + plan["script_path"]
            os.makedirs(os.path.dirname(target), mode=0o755, exist_ok=True)
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
            if self.uid is not None:
                os.chown(target, self.uid, self.gid)
        cmdfiles.stage(self.wtree, plan["command_files"], self.uid, self.gid, mkdirs=bool(self.wtree))

    def start(self, plan, sink):
        self.count += 1
        return Launch(self, plan.get("index", self.count), plan, sink)

    def launch_env(self, plan):
        """The step environment and whether HOME was mapped from the Worker's own HOME."""
        env = {**self.env_base, **plan["env"]}
        home = env.get("HOME")
        if home in self.home_map:
            env["HOME"] = self.home_map[home]
            return env, True
        return env, False

    def workspace_digest(self):
        """Digest of the workspace manifest the supervisor reads after a launch (backing directory)."""
        import wdomain
        files, complete = wdomain.workspace_manifest(self.layout.workspace_backing)
        text = json.dumps(files, sort_keys=True, separators=(",", ":")).encode()
        return {"workspace_files": len(files), "workspace_complete": complete,
                "workspace_sha256": hashlib.sha256(text).hexdigest()}


class Launch:
    """One launch from fork to cleanup. wait() returns the result the LaunchServer records in launch_end."""

    def __init__(self, executor, index, plan, sink):
        self.ex = executor
        self.index = index
        self.plan = plan
        self.initiated = None
        self.kill_at = float("inf")
        self.lock = threading.Lock()
        self.pid = None
        self.cg = None
        self.window = Window()
        self.relays = []
        self.failed = None
        self.done = threading.Event()
        self.facts = None
        self.home_mapped = False
        self.actions_recreated = None
        self.paths_present = {}
        try:
            if executor.halted:
                raise RuntimeError(f"executor halted: {executor.halted}")
            self.actions_recreated = executor.before_launch()
            backing = getattr(executor.layout, "workspace_backing", executor.layout.workspace)
            self.paths_present = {p: os.path.lexists(os.path.join(backing, p)) for p in executor.probe_paths}
            executor.stage(plan)
            self.cg = executor.cgroups.create(f"launch-{index}")
            self._spawn(sink)
        except Exception as error:
            self.failed = f"{type(error).__name__}: {error}"[:300]
        self.sampler = threading.Thread(target=self._sample_loop, daemon=True)
        self.sampler.start()

    def _sample_loop(self):
        while not self.done.wait(SAMPLE_SECONDS):
            self.window.add(self.ex.cgroups.sample())

    def _spawn(self, sink):
        ex, plan = self.ex, self.plan
        expected = os.stat(ex.expected_exe(plan))
        argv = ex.enter_argv(plan, self.cg)
        enter = os.stat(argv[0])
        env, self.home_mapped = ex.launch_env(plan)
        out_r, out_w = os.pipe2(os.O_CLOEXEC)
        err_r, err_w = os.pipe2(os.O_CLOEXEC)
        null = os.open("/dev/null", os.O_RDONLY | os.O_CLOEXEC)
        try:
            # posix_spawn, not fork: the supervisor is multi-threaded, so no Python code may run between
            # fork and exec. gp-wenter --traceme makes this process its tracer. Every other descriptor is
            # close-on-exec (PEP 446), so only 0-2 reach the step.
            pid = os.posix_spawn(argv[0], argv, env, file_actions=[
                (os.POSIX_SPAWN_DUP2, null, 0), (os.POSIX_SPAWN_DUP2, out_w, 1), (os.POSIX_SPAWN_DUP2, err_w, 2),
                *((os.POSIX_SPAWN_DUP2, src, dst) for dst, src in sorted(ex.pass_fds.items()))],
                setsigmask=(), setsigdef=(signal.SIGPIPE, signal.SIGXFSZ, signal.SIGINT, signal.SIGTERM))
        finally:
            for fd in (out_w, err_w, null):
                os.close(fd)
        self.pid = pid
        ex.cgroups.attach(self.cg, pid)
        for fd, number in ((out_r, 1), (err_r, 2)):
            relay = Relay(fd, number, sink, ex.logs)
            relay.start()
            self.relays.append(relay)
        proved = self._trace(enter, expected)
        if proved is not True:
            self.failed = proved

    def _trace(self, enter, expected):
        """Follow the child to the workload exec; True, or a failure label after killing it."""
        def on_stop(pid):
            self.facts = dict(stop_facts(pid, self.ex.proc), net_is_job=self.ex.net_is_job(pid))
        label, argv = trace_exec(self.pid, enter, expected, time.monotonic() + EXEC_DEADLINE, on_stop)
        if label == "exited_before_exec":
            self._emit_exec(False, None)
            return label
        if label not in ("ok", "exec_unverified"):
            return self._abort(label)
        self._emit_exec(label == "ok", argv)
        return True if label == "ok" else self._abort(label, emitted=True)

    def _emit_exec(self, match, argv):
        self.exec_emitted = True
        self.ex.emit("launch_exec", index=self.index, pid=self.pid, exe_match=match, argv=argv,
                     confinement=self.facts if match else None, home_mapped=self.home_mapped,
                     actions_recreated=self.actions_recreated, paths_present=dict(self.paths_present))

    def _abort(self, label, emitted=False):
        if not emitted:
            self._emit_exec(False, None)
        try:
            os.kill(self.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        return label

    # ---- control --------------------------------------------------------
    def cancel(self, name, reason="cancel"):
        sig = {"SIGINT": signal.SIGINT, "SIGTERM": signal.SIGTERM}[name]
        with self.lock:
            if self.initiated is None:
                self.initiated = reason
                self.kill_at = time.monotonic() + self.ex.cancel_grace
        if self.cg is not None:
            self.ex.cgroups.signal(self.cg, sig)

    def wait(self, deadline, poll):
        result = self._wait(deadline, poll)
        cleanup = self._cleanup()
        result.update(pid=self.pid, initiated=self.initiated)
        self.ex.emit("launch_wait", index=self.index, **{k: v for k, v in result.items()
                                                        if k in ("pid", "outcome", "code", "signal", "initiated")})
        self.ex.emit("launch_cleanup", index=self.index, **cleanup)
        for relay in self.relays:
            relay.join(RELAY_JOIN)
        result["log"] = {"stdout": self._relayed(1, "received"), "stderr": self._relayed(2, "received"),
                         "forwarded": sum(r.forwarded for r in self.relays), "job_used": self.ex.logs.used,
                         "job_dropped": self.ex.logs.dropped}
        if self.ex.logs.dropped:
            self.ex.emit("log_overflow", index=self.index, job_dropped=self.ex.logs.dropped,
                         budget=self.ex.logs.total)
        withheld = None
        if not cleanup["verified"]:
            withheld = "step cleanup not verified"
            self.ex.halted = f"launch {self.index}: {withheld}"
        elif any(r.is_alive() for r in self.relays):
            withheld = "output relay did not finish"
            self.ex.halted = f"launch {self.index}: {withheld}"
        elif self.failed:
            withheld = self.failed
        if withheld is None:
            try:
                copied = cmdfiles.copy_back(self.ex.wtree, "", self.plan["command_files"])
                failed = sorted(k for k, v in copied.items() if not isinstance(v, dict) or "error" in v)
                if failed:
                    # The Worker would read an empty or stale file as the step's output: never an effect.
                    raise RuntimeError(f"command file {failed[0]}: {copied[failed[0]].get('error')}")
                effects = dict(self.ex.workspace_digest(), command_files_copied=copied)
                checked = self.ex.after_effects(self.index)
                if checked is not None:
                    self.ex.emit("checkout_check", index=self.index, at="launch", **checked)
            except Exception as error:  # a failed copy is never partial success
                withheld = f"effects failed: {type(error).__name__}: {error}"[:300]
                self.ex.halted = f"launch {self.index}: {withheld}"
            else:
                result["command_files_copied"] = copied
                result["effects"] = effects
        result["effects_withheld"] = withheld
        return result

    def _relayed(self, number, field):
        return sum(getattr(r, field) for r in self.relays if r.number == number)

    def _wait(self, deadline, poll):
        if self.pid is None or self.failed:
            if self.pid is not None:
                try:
                    got, _ = waitpid_deadline(self.pid, WALL, time.monotonic() + KILL_WAIT)
                except ChildProcessError:
                    got = self.pid
                if got == 0:
                    self.ex.halted = f"launch {self.index}: aborted process not reaped"
                    return {"outcome": "unreaped", "error": self.failed}
            return {"outcome": "launch_failed", "error": self.failed}
        pidfd = os.pidfd_open(self.pid)
        killed = False
        try:
            poller = select.poll()
            poller.register(pidfd, select.POLLIN)
            while not poller.poll(200):
                poll()
                now = time.monotonic()
                if now >= deadline and self.initiated is None:
                    self.cancel("SIGTERM", "timeout")
                if now >= self.kill_at and not killed:
                    self.ex.cgroups.kill(self.cg)
                    killed = True
                if killed and now >= self.kill_at + KILL_WAIT:
                    break
        finally:
            os.close(pidfd)
        got, status = waitpid_deadline(self.pid, 0, time.monotonic() + KILL_WAIT)
        if got == 0:
            self.ex.halted = f"launch {self.index}: workload not reaped"
            return {"outcome": "unreaped"}
        if os.WIFEXITED(status):
            return {"outcome": "exited", "code": os.WEXITSTATUS(status)}
        return {"outcome": "signaled", "signal": os.WTERMSIG(status)}

    def _cleanup(self):
        self.window.add(self.ex.cgroups.sample())
        self.done.set()
        self.sampler.join(1)
        facts = {"verified": False, "leftover": None, "emptied": False, "removed": False, "error": None}
        if self.cg is None:
            facts["error"] = "no step cgroup"
        else:
            try:
                procs = self.ex.cgroups.procs(self.cg)
                facts["leftover"] = None if procs is None else len(procs)
                if procs:
                    self.ex.cgroups.kill(self.cg)
                end = time.monotonic() + KILL_WAIT
                while time.monotonic() < end and self.ex.cgroups.populated(self.cg) is not False:
                    time.sleep(0.05)
                facts["emptied"] = self.ex.cgroups.populated(self.cg) is False
                if facts["emptied"]:
                    facts["removed"] = self.ex.cgroups.remove(self.cg)
            except OSError as error:
                facts["error"] = f"{type(error).__name__}: {error}"[:200]
        if self.sampler.is_alive() and facts["error"] is None:
            facts["error"] = "sampler did not stop"
        facts["verified"] = facts["emptied"] and facts["removed"] and facts["leftover"] is not None \
            and facts["error"] is None
        with self.window.lock:
            facts.update(samples=self.window.samples, read_errors=self.window.read_errors,
                         sampled_max=dict(self.window.maxima))
        return facts
