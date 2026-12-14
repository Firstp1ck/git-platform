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


def trace_exec(pid, enter, expected, deadline):
    """Follow a child spawned as gp-wenter --traceme to its final exec.

    Returns (label, argv): ("ok", argv) when the exec stop shows the expected
    executable (device and inode) and the child is detached and running;
    ("exec_unverified", argv) when another executable was exec'd, the child
    still stopped; other labels when the child never got there. The caller
    kills the child on any label but "ok".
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
            ptrace(PTRACE_DETACH, pid, 0)
            return "ok", argv
        ptrace(PTRACE_CONT, pid, 0 if sig == signal.SIGTRAP else sig)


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
        self.error = None

    def run(self):
        try:
            while True:
                chunk = os.read(self.fd, 65536)
                if not chunk:
                    break
                room = self.budget - self.received
                self.received += len(chunk)
                if room > 0:
                    self.sink(chunk[:room], self.number)
        except OSError as error:
            self.error = f"{type(error).__name__}: {error}"[:200]
        finally:
            os.close(self.fd)


class ConfinedExecutor:
    """wserver Executor. emit(kind, **fields) writes signed records."""

    def __init__(self, layout, job_dir, emit, cgroups, enter_argv, expected_exe, uid=UID_BASE, gid=UID_BASE,
                 cancel_grace=10, log_budget=4 * 1024 * 1024, env_base=None, wtree=None, pass_fds=None):
        """wtree: the workload's copy of the Worker paths (JOB/wtree). The empty string is a test seam
        meaning the workload sees the Worker's own files, as an unprivileged test without mounts does.
        pass_fds: {target fd: source fd} handed to gp-wenter, e.g. the job network namespace."""
        self.layout = layout
        self.job = job_dir
        self.wtree = job_dir + "/wtree" if wtree is None else wtree
        self.emit = emit
        self.cgroups = cgroups
        self.enter_argv = enter_argv
        self.expected_exe = expected_exe
        self.uid, self.gid = uid, gid
        self.cancel_grace = cancel_grace
        self.log_budget = log_budget
        self.env_base = env_base or {}
        self.pass_fds = dict(pass_fds or {})
        self.count = 0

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
        try:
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
        env = {**ex.env_base, **plan["env"]}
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
            relay = Relay(fd, number, sink, ex.log_budget)
            relay.start()
            self.relays.append(relay)
        proved = self._trace(enter, expected)
        if proved is not True:
            self.failed = proved

    def _trace(self, enter, expected):
        """Follow the child to the workload exec; True, or a failure label after killing it."""
        label, argv = trace_exec(self.pid, enter, expected, time.monotonic() + EXEC_DEADLINE)
        if label == "exited_before_exec":
            self._emit_exec(False, None)
            return label
        if label not in ("ok", "exec_unverified"):
            return self._abort(label)
        self._emit_exec(label == "ok", argv)
        return True if label == "ok" else self._abort(label, emitted=True)

    def _emit_exec(self, match, argv):
        self.exec_emitted = True
        self.ex.emit("launch_exec", index=self.index, pid=self.pid, exe_match=match, argv=argv)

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
        withheld = None
        if not cleanup["verified"]:
            withheld = "step cleanup not verified"
        elif any(r.is_alive() for r in self.relays):
            withheld = "output relay did not finish"
        elif self.failed:
            withheld = self.failed
        result["effects_withheld"] = withheld
        if withheld is None:
            result["command_files_copied"] = cmdfiles.copy_back(self.ex.wtree, "", self.plan["command_files"])
        return result

    def _wait(self, deadline, poll):
        if self.pid is None or self.failed:
            if self.pid is not None:
                try:
                    waitpid_deadline(self.pid, WALL, time.monotonic() + KILL_WAIT)
                except ChildProcessError:
                    pass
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
        facts["verified"] = facts["emptied"] and facts["removed"] and facts["leftover"] is not None \
            and facts["error"] is None
        with self.window.lock:
            facts.update(samples=self.window.samples, read_errors=self.window.read_errors,
                         sampled_max=dict(self.window.maxima))
        return facts
