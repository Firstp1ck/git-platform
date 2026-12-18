"""Confined prototype guest supervisor. Runs as outer guest UID 0.

Started by systemd.run from the read-only seed mounted at /mnt. It prepares
the job disk, the job cgroup, a broker-only Docker daemon and the job network
holder, launches each planned step through gp-enter under ptrace, waits for
it, cleans up and hashes its effects, and writes signed records to
/dev/ttyS1. Workflow code never runs in this process's namespaces or
credentials. Every wait has a deadline; the guest powers off at the end even
after an internal error.

Budgets come from the plan: setup must finish within setup_seconds, steps
within job_wall_seconds after setup, and teardown within cleanup_seconds.
Step logs share one logs_bytes budget; bytes past it are discarded and the
overflow is recorded. A read that fails is recorded as unknown (None), never
as zero or absent. Any error stops further steps; nothing is retried.

Standard library only: this runs on the stock Python of the verified ISO.
"""

import ctypes
import fcntl
import hashlib
import io
import json
import os
import select
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import threading
import time
import traceback
import tty

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import policy  # noqa: E402
import records  # noqa: E402

SEED = "/mnt"
JOB = "/job"
JOB_DEVICE = "/dev/vdb"
CG = "/sys/fs/cgroup"
GPJOB = CG + "/gpjob"
SUP = "/run/gp-sup"
BROKER_DIR = "/run/gp-broker"
DOCKER_ROOT = "/opt/gp-docker"
GP_ENTER = SEED + "/gp-enter"
CHANNEL = "/dev/ttyS1"
UID_BASE = 100000
ID_COUNT = 65536
JOB_PIDS_MAX = "512"
JOB_MEMORY_MAX = "3221225472"
STAGING = JOB + "/staging"
EXEC_DEADLINE = 30
KILL_WAIT = 10
DRAIN_WAIT = 10
SAMPLE_SECONDS = 0.1
# Per-step effect manifests travel in one record line, so they stay small;
# the workload root is only diffed inside the guest and gets its own bound.
MANIFEST_ENTRIES = 300
ROOT_MANIFEST_ENTRIES = 10000
CMDLINE_BYTES = 65536
MANIFEST_BYTES = 1 << 30
CONTEXT_BYTES = 256 * 1024 * 1024
CONTEXT_ENTRIES = 10000
FETCH_SECONDS = 10
FETCH_BYTES = 65536

PTRACE_TRACEME, PTRACE_CONT, PTRACE_DETACH, PTRACE_SETOPTIONS = 0, 7, 17, 0x4200
PTRACE_O_TRACEEXEC, PTRACE_O_EXITKILL, PTRACE_EVENT_EXEC = 0x10, 0x100000, 4
WALL = 0x40000000

libc = ctypes.CDLL(None, use_errno=True)
libc.ptrace.argtypes = [ctypes.c_long, ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p]
libc.ptrace.restype = ctypes.c_long


def ptrace(request, pid, data=0):
    if libc.ptrace(request, pid, None, ctypes.c_void_p(data)) == -1:
        err = ctypes.get_errno()
        raise OSError(err, f"ptrace {request}: {os.strerror(err)}")


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_path(path):
    digest = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def read(path, default=None):
    try:
        with open(path) as handle:
            return handle.read().strip()
    except OSError:
        return default


def write(path, text):
    with open(path, "w") as handle:
        handle.write(text)


def run(argv, timeout=60, env=None, data=None):
    """Run a fixed argument vector; return (rc, stdout, stderr) with bounded text."""
    try:
        done = subprocess.run(argv, input=data, capture_output=True, timeout=timeout, env=env)
        return done.returncode, done.stdout.decode(errors="replace"), done.stderr.decode(errors="replace")[-4000:]
    except subprocess.TimeoutExpired:
        return -1, "", f"timeout after {timeout}s"
    except OSError as error:
        return -2, "", f"{type(error).__name__}: {error}"


def identity():
    text = read("/proc/self/stat")
    fields = text[text.rindex(")") + 2:].split()
    return {"pid": os.getpid(), "start": int(fields[19])}


class Recorder:
    """Signs records and writes them to the supervisor-only serial port.

    A record whose payload would exceed the channel's line limit is replaced
    by a small record_oversize record, so the failure stays visible and
    every emitted line remains verifiable.
    """

    def __init__(self, key, run_id, fd=None):
        self.key, self.run_id = key, run_id
        if fd is None:
            fd = os.open(CHANNEL, os.O_WRONLY | os.O_NOCTTY | os.O_CLOEXEC)
            tty.setraw(fd)
        self.fd = fd
        self.seq = 0
        self.lock = threading.Lock()
        self.ident = identity()

    def emit(self, kind, **fields):
        with self.lock:
            record = {"kind": kind, "seq": self.seq, "run_id": self.run_id,
                      "t": round(time.monotonic(), 3), "sup": self.ident, **fields}
            if kind == "end":
                record["records"] = self.seq + 1
            try:
                text = records.encode(self.key, self.run_id, self.seq, record)
            except records.RecordTooLarge as error:
                small = {"kind": "record_oversize", "seq": self.seq, "run_id": self.run_id,
                         "t": record["t"], "sup": self.ident, "record_kind": kind,
                         "step": fields.get("step"), "error": str(error)[:200]}
                text = records.encode(self.key, self.run_id, self.seq, small)
            line = (text + "\n").encode()
            view = memoryview(line)
            while view:
                view = view[os.write(self.fd, view):]
            self.seq += 1


def docker_env():
    return {"PATH": f"{DOCKER_ROOT}/usr/bin:/usr/bin", "LD_LIBRARY_PATH": f"{DOCKER_ROOT}/usr/lib",
            "DOCKER_HOST": f"unix://{SUP}/docker.sock", "DOCKER_CONFIG": f"{DOCKER_ROOT}/config",
            "HOME": "/root", "LANG": "C.UTF-8"}


def docker(*args, timeout=60, data=None):
    return run(["docker", *args], timeout=timeout, env=docker_env(), data=data)


def shift_id(value):
    return UID_BASE + value if value < ID_COUNT else UID_BASE + 65534


def shift_tree(top):
    os.lchown(top, shift_id(os.lstat(top).st_uid), shift_id(os.lstat(top).st_gid))
    for parent, dirs, files in os.walk(top):
        for name in dirs + files:
            entry = os.path.join(parent, name)
            info = os.lstat(entry)
            os.lchown(entry, shift_id(info.st_uid), shift_id(info.st_gid))


def manifest(top, limit=MANIFEST_ENTRIES):
    """Map relative path -> facts for every entry under top, at most limit entries.

    Past the limit the result carries a "__truncated__" entry. One lstat per
    entry; its st_mode decides the type, so a path is never re-examined.
    """
    result, hashed = {}, 0
    for parent, dirs, files in os.walk(top):
        dirs.sort()
        for name in sorted(dirs + files):
            entry = os.path.join(parent, name)
            rel = os.path.relpath(entry, top)
            info = os.lstat(entry)
            mode = info.st_mode
            facts = {"uid": info.st_uid, "gid": info.st_gid, "mode": oct(mode & 0o7777)}
            if stat.S_ISLNK(mode):
                facts.update(type="link", target=os.readlink(entry)[:256])
            elif stat.S_ISDIR(mode):
                facts["type"] = "dir"
            elif stat.S_ISREG(mode):
                facts.update(type="file", size=info.st_size)
                if hashed + info.st_size <= MANIFEST_BYTES:
                    facts["sha256"] = sha256_path(entry)
                    hashed += info.st_size
            else:
                facts["type"] = "other"
            result[rel] = facts
            if len(result) >= limit:
                result["__truncated__"] = {"type": "truncated"}
                return result
    return result


class SnapshotTruncated(RuntimeError):
    """A workload root snapshot hit its entry or hashing bound."""


def root_snapshot(top):
    """Complete manifest of the workload root; raises SnapshotTruncated instead of a partial one.

    A file left unhashed by the byte budget is treated as truncation too,
    because its change could not be detected.
    """
    result = manifest(top, ROOT_MANIFEST_ENTRIES)
    if "__truncated__" in result:
        raise SnapshotTruncated(f"workload root snapshot exceeded {ROOT_MANIFEST_ENTRIES} entries")
    unhashed = [rel for rel, facts in result.items() if facts["type"] == "file" and "sha256" not in facts]
    if unhashed:
        raise SnapshotTruncated(f"workload root snapshot left {len(unhashed)} files unhashed")
    return result


def root_changes(baseline, top):
    """Changed or new regular files of the workload root, keyed by their guest path."""
    if baseline is None:
        raise RuntimeError("workload tree was never prepared")
    changes = {}
    for rel, facts in root_snapshot(top).items():
        if facts["type"] == "file" and baseline.get(rel, {}).get("sha256") != facts["sha256"]:
            key = "usr/local/" + rel[len("usrlocal/"):] if rel.startswith("usrlocal/") else rel
            changes[key] = {"sha256": facts["sha256"], "uid": facts["uid"]}
    return changes


def read_cmdline(path):
    """Full argv from a /proc/PID/cmdline file: only the final NUL is removed; None when unreadable or too long."""
    try:
        with open(path, "rb") as handle:
            data = handle.read(CMDLINE_BYTES + 1)
    except OSError:
        return None
    if not data or len(data) > CMDLINE_BYTES or not data.endswith(b"\0"):
        return None
    return [part.decode(errors="replace") for part in data[:-1].split(b"\0")]


def cgroup_counts(path):
    """Task counters of one cgroup; a value that could not be read stays None."""
    text = read(path + "/pids.events")
    events = dict(line.split() for line in text.splitlines() if " " in line) if text is not None else {}
    return {"pids.current": read(path + "/pids.current"), "pids.peak": read(path + "/pids.peak"),
            "pids.max": read(path + "/pids.max"), "pids.events.max": events.get("max")}


def read_count(path):
    """Integer from a cgroup counter file, or None when it is missing or malformed."""
    text = read(path)
    return int(text) if text is not None and text.isdigit() else None


def open_regular(name, dir_fd=None):
    """Open a file without following links or blocking; refuse anything but a regular file."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    if not stat_is_regular(os.fstat(fd).st_mode):
        os.close(fd)
        raise policy.Refusal("context-outside-workspace", "not a regular file")
    os.set_blocking(fd, True)
    return fd


def stat_is_regular(mode):
    return (mode & 0o170000) == 0o100000


FETCH_PROGRAM = (
    "import socket,sys\n"
    "c=socket.create_connection(('127.0.0.1',8080),timeout=3)\n"
    "c.sendall(b'GET / HTTP/1.0\\r\\nHost: localhost\\r\\n\\r\\n')\n"
    "d=b''\n"
    "while len(d)<%d:\n"
    " k=c.recv(4096)\n"
    " if not k: break\n"
    " d+=k\n"
    "sys.stdout.buffer.write(d[:%d])\n"
) % (FETCH_BYTES, FETCH_BYTES)


def fetch_argv(netfd):
    """Fixed argv for the service body fetch: nsenter into the job netns, then a fresh python3.

    The same HTTP/1.0 request as the earlier trials, but executed by a new
    interpreter through subprocess, so no Python runs in a forked copy of the
    threaded supervisor. The caller bounds it with one total deadline that
    includes reaping.
    """
    return ["nsenter", f"--net=/proc/self/fd/{netfd}", "--", sys.executable, "-IBS", "-c", FETCH_PROGRAM]


def parse_fetch(rc, data):
    head, _, body = data.partition(b"\r\n\r\n")
    ok = rc == 0 and head.startswith(b"HTTP/")
    return {"fetch_rc": rc, "http_status": head.split(b"\r\n")[0].decode(errors="replace")[:80] if ok else None,
            "body_sha256": sha256_bytes(body) if ok else None, "body_bytes": len(body) if ok else None}


class LogDrain(threading.Thread):
    """Drains one step's stdout and stderr pipe into its log file within a byte budget.

    Bytes past the budget are counted and discarded so neither the pipe nor
    the guest disk can grow without bound. The thread owns and closes fd.
    """

    def __init__(self, fd, path, budget):
        super().__init__(daemon=True)
        self.fd, self.path, self.budget = fd, path, max(0, budget)
        self.received = self.kept = 0
        self.error = None

    def run(self):
        try:
            with open(self.path, "wb") as out:
                while True:
                    chunk = os.read(self.fd, 65536)
                    if not chunk:
                        break
                    self.received += len(chunk)
                    room = self.budget - self.kept
                    if room > 0:
                        out.write(chunk[:room])
                        self.kept += min(room, len(chunk))
        except OSError as error:
            self.error = f"{type(error).__name__}: {error}"[:200]
        finally:
            os.close(self.fd)

    def facts(self, finished):
        return {"received": self.received, "kept": self.kept, "overflow": self.received > self.kept,
                "error": self.error if finished else "drain did not reach end of file"}


class Sampler(threading.Thread):
    """Samples job cgroup task counts and cgroups created during builds.

    The thread samples every SAMPLE_SECONDS. A step shorter than that could
    end with no sample at all, so run_step also calls sample() once
    synchronously inside every step window. Both paths read the same files
    and count failures the same way; nothing is ever filled in.
    """

    def __init__(self, deadline):
        super().__init__(daemon=True)
        self.deadline = deadline
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.known = set()
        self.building = False
        self.build_cgroups = set()
        self.reset()

    def reset(self):
        with self.lock:
            window = getattr(self, "window", None)
            self.window = {"job": 0, "docker": 0, "steps": 0, "samples": 0, "read_errors": 0}
            return window

    def begin_build(self):
        with self.lock:
            self.building, self.build_cgroups = True, set()

    def end_build(self):
        with self.lock:
            self.building = False
            return sorted(self.build_cgroups)

    def sample(self):
        """Read the task counters once and add the reading to the current window."""
        values = {key: read_count(path + "/pids.current")
                  for key, path in (("job", GPJOB), ("docker", GPJOB + "/docker"), ("steps", GPJOB + "/steps"))}
        found = set()
        if self.building:
            for parent, dirs, _ in os.walk(GPJOB + "/docker"):
                for name in dirs:
                    cg = os.path.join(parent, name)
                    rel = os.path.relpath(cg, GPJOB + "/docker")
                    if rel.split("/")[0] not in self.known and read(cg + "/cgroup.procs", ""):
                        found.add("/gpjob/docker/" + rel)
        with self.lock:
            for key, value in values.items():
                if value is None:
                    self.window["read_errors"] += 1
                else:
                    self.window[key] = max(self.window[key], value)
            self.window["samples"] += 1
            self.build_cgroups |= found

    def run(self):
        while not self.stop.is_set() and time.monotonic() < self.deadline:
            self.sample()
            self.stop.wait(SAMPLE_SECONDS)

    def stop_and_join(self, timeout):
        """Stop the thread; True when it is not running (including never started)."""
        self.stop.set()
        if self.ident is None:
            return True
        self.join(timeout=max(0.0, timeout))
        return not self.is_alive()


class Broker(threading.Thread):
    """Serves the narrow build/service API to the current step, one request at a time.

    Every Docker call is clamped to the active step's and the job's deadline.
    The supervisor calls quiesce() after each step so no request is still
    running when effects are hashed, and stop_and_join() before teardown.
    """

    def __init__(self, sup):
        super().__init__(daemon=True)
        self.sup = sup
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.active = threading.Lock()
        self.built = {}
        self.services = {}
        self.count = 0

    def run(self):
        path = BROKER_DIR + "/sock"
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(path)
            os.chmod(path, 0o666)
            server.listen(4)
            server.settimeout(0.5)
            while not self.stop.is_set() and time.monotonic() < self.sup.deadline:
                try:
                    conn, _ = server.accept()
                except socket.timeout:
                    continue
                with conn, self.active:
                    try:
                        self.handle(conn)
                    except Exception as error:  # A broken request must not stop the broker.
                        self.sup.rec.emit("broker_error", error=f"{type(error).__name__}: {error}"[:300])
        finally:
            server.close()

    def quiesce(self, timeout):
        """Wait until no request is running. Returns False when one is still active."""
        if not self.active.acquire(timeout=max(0.0, timeout)):
            return False
        self.active.release()
        return True

    def stop_and_join(self, timeout):
        self.stop.set()
        if self.ident is None:
            return True
        self.join(timeout=max(0.0, timeout))
        return not self.is_alive()

    def attribute(self, conn):
        pid, _, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        line = next((l for l in (read(f"/proc/{pid}/cgroup", "") or "").splitlines() if l.startswith("0::")), "")
        prefix = "0::/gpjob/steps/"
        step = line[len(prefix):] if line.startswith(prefix) else None
        return pid, step if step and step == self.sup.current_step else None

    def handle(self, conn):
        conn.settimeout(5)
        data = b""
        while not data.endswith(b"\n") and len(data) <= policy.MAX_REQUEST_BYTES:
            chunk = conn.recv(4096)
            if not chunk:
                break
            data += chunk
        pid, step = self.attribute(conn)
        self.count += 1
        entry = {"n": self.count, "step": step, "peer_pid": pid}
        try:
            request = json.loads(data) if len(data) <= policy.MAX_REQUEST_BYTES else None
        except ValueError:
            request = None
        entry["op"] = str(request.get("op"))[:64] if isinstance(request, dict) else None
        reply = {"decision": "refused"}
        try:
            if step is None:
                raise policy.Refusal("unattributed", "peer is not in the current step cgroup")
            with self.lock:
                op = policy.check_request(request, set(self.built), set(self.services))
            entry["decision"] = "accepted"
            reply = {"decision": "accepted"}
            entry.update(getattr(self, "do_" + op.replace("-", "_"))(request))
            reply["result"] = entry["result"]
        except policy.Refusal as refusal:
            entry.update(decision="refused", reason=refusal.reason, detail=refusal.detail[:200])
            reply = {"decision": "refused", "reason": refusal.reason}
        self.sup.rec.emit("broker", **entry)
        conn.sendall((json.dumps(reply) + "\n").encode())

    def copy_context(self, parts):
        """Copy a workspace subtree into a root-only staging dir on the job disk.

        Never follows links, opens nothing that is not a directory or a
        regular file, stays within CONTEXT_BYTES and CONTEXT_ENTRIES, and
        removes the partial copy when anything fails.
        """
        staging = f"{STAGING}/ctx-{self.count}"
        os.mkdir(staging, 0o700)
        total = {"bytes": 0, "entries": 0}

        def copy_dir(src_fd, dst):
            for name in sorted(os.listdir(src_fd)):
                total["entries"] += 1
                if total["entries"] > CONTEXT_ENTRIES:
                    raise policy.Refusal("context-outside-workspace", "too many entries")
                if name in (".", "..") or "/" in name:
                    raise policy.Refusal("context-outside-workspace", "name")
                info = os.stat(name, dir_fd=src_fd, follow_symlinks=False)
                target = os.path.join(dst, name)
                if (info.st_mode & 0o170000) == 0o040000:
                    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=src_fd)
                    try:
                        os.mkdir(target, 0o755)
                        copy_dir(fd, target)
                    finally:
                        os.close(fd)
                elif stat_is_regular(info.st_mode):
                    fd = open_regular(name, dir_fd=src_fd)
                    with os.fdopen(fd, "rb") as handle, open(target, "xb") as out:
                        while block := handle.read(1 << 20):
                            total["bytes"] += len(block)
                            if total["bytes"] > CONTEXT_BYTES:
                                raise policy.Refusal("context-outside-workspace", "too large")
                            out.write(block)
                    os.chmod(target, info.st_mode & 0o755)
                else:
                    raise policy.Refusal("context-outside-workspace", "symlink or special file")

        try:
            fd = os.open(JOB + "/workspace", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                for part in parts:
                    try:
                        nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                    except OSError:
                        raise policy.Refusal("context-outside-workspace", "missing, symlink or not a directory")
                    os.close(fd)
                    fd = nxt
                copy_dir(fd, staging)
            finally:
                os.close(fd)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return staging

    def do_build(self, request):
        staging = None
        try:
            staging = self.copy_context(policy.context_parts(request["context"]))
            try:
                fd = open_regular(staging + "/Dockerfile")
                with os.fdopen(fd, "rb") as handle:
                    text = handle.read(policy.MAX_DOCKERFILE_BYTES + 1).decode("utf-8")
            except (OSError, UnicodeDecodeError, policy.Refusal):
                raise policy.Refusal("dockerfile-instruction", "no readable Dockerfile") from None
            with self.lock:
                policy.check_dockerfile(text, set(self.built))
            self.sup.sampler.begin_build()
            rc, out, err = run(policy.build_argv(request["tag"], staging), timeout=self.sup.op_timeout(300),
                               env=docker_env())
            run_cgroups = self.sup.sampler.end_build()
            result = {"tag": request["tag"], "rc": rc, "result": "ok" if rc == 0 else "failed",
                      "run_cgroups": run_cgroups, "run_cgroups_under_job": bool(run_cgroups) and all(
                          c.startswith("/gpjob/docker/") for c in run_cgroups),
                      "telemetry_tail": (out + err)[-1500:]}
            if rc == 0:
                irc, image, _ = docker("image", "inspect", "-f", "{{.Id}}", request["tag"],
                                       timeout=self.sup.op_timeout(60))
                result["image_id"] = image.strip() if irc == 0 else None
                if irc == 0 and image.strip():
                    with self.lock:
                        self.built[request["tag"]] = image.strip()
                else:
                    result["result"] = "failed"
            return result
        finally:
            if staging:
                shutil.rmtree(staging, ignore_errors=True)

    def do_service_start(self, request):
        args = request.get("args", [])
        rc, out, err = run(policy.start_argv(request["name"], request["image"], args),
                           timeout=self.sup.op_timeout(60), env=docker_env())
        result = {"name": request["name"], "image": request["image"], "args": args, "rc": rc,
                  "result": "ok" if rc == 0 else "failed", "telemetry_tail": err[-500:]}
        if rc == 0:
            cid = out.strip()
            result["container_id"] = cid
            with self.lock:
                self.services[request["name"]] = {"id": cid, "args": args}
            self.sup.sampler.known.add(cid)
        return result

    def do_service_stop(self, request):
        rc, _, err = run(policy.stop_argv(request["name"]), timeout=self.sup.op_timeout(60), env=docker_env())
        with self.lock:
            if rc == 0:
                self.services.pop(request["name"], None)
        return {"name": request["name"], "rc": rc, "result": "ok" if rc == 0 else "failed",
                "telemetry_tail": err[-500:]}


class SetupDeadline(RuntimeError):
    pass


class Supervisor:
    def __init__(self, recorder=None):
        self.plan = json.loads(open(SEED + "/plan.json").read())
        if recorder is None:
            key = bytes.fromhex(open(SEED + "/run.key").read().strip())
            recorder = Recorder(key, self.plan["run_id"])
        self.rec = recorder
        self.started = time.monotonic()
        self.setup_deadline = self.started + self.plan["setup_seconds"]
        # Replaced by setup end + job_wall_seconds once setup finishes.
        self.deadline = self.setup_deadline
        self.step_deadline = None
        self.current_step = None
        self.aborted = None
        self.netfd = None
        self.holder_net = None
        self.holder_id = None
        self.log_budget = self.plan["logs_bytes"]
        self.sampler = Sampler(self.started + self.plan["setup_seconds"] + self.plan["job_wall_seconds"])
        self.broker = Broker(self)
        self.wroot_baseline = None
        self.script_digests = {}

    # ---- budgets -----------------------------------------------------
    def setup_budget(self, wanted):
        """Timeout for one setup command: at most wanted, never past the setup deadline."""
        left = self.setup_deadline - time.monotonic()
        if left <= 0:
            raise SetupDeadline(f"setup exceeded {self.plan['setup_seconds']} s")
        return max(1, min(wanted, left))

    def op_timeout(self, wanted):
        """Timeout for one broker command: clamped to the active step and the job deadline."""
        limit = self.deadline if self.step_deadline is None else min(self.deadline, self.step_deadline)
        return max(1, min(wanted, limit - time.monotonic()))

    # ---- setup -------------------------------------------------------
    def setup(self):
        rec = self.rec
        rec.emit("start", case=self.plan["case"], kernel=os.uname().release,
                 authorization=self.plan["authorization"], spec_sha256=self.plan["spec_sha256"],
                 plan_sha256=sha256_path(SEED + "/plan.json"), gp_enter_sha256=sha256_path(GP_ENTER),
                 supervisor_sha256=sha256_path(os.path.abspath(__file__)),
                 policy_sha256=sha256_path(SEED + "/policy.py"), records_sha256=sha256_path(SEED + "/records.py"),
                 broker_client_sha256=sha256_path(SEED + "/gp-broker"))
        for name, digest in self.plan["packages"].items():
            actual = sha256_path(f"{SEED}/packages/{name}")
            if actual != digest:
                raise RuntimeError(f"package digest mismatch {name}")
        os.makedirs(SUP, mode=0o700)
        os.makedirs(BROKER_DIR, mode=0o755)
        self.phase("dirs")
        rc, _, err = run(["mkfs.ext4", "-q", "-F", "-E", "lazy_itable_init=1,lazy_journal_init=1,nodiscard",
                          JOB_DEVICE], timeout=self.setup_budget(300))
        self.phase("mkfs", rc=rc)
        if rc != 0:
            raise RuntimeError("mkfs failed: " + err)
        os.makedirs(JOB, exist_ok=True)
        rc, _, err = run(["mount", "-o", "nosuid,nodev", JOB_DEVICE, JOB], timeout=self.setup_budget(60))
        if rc != 0:
            raise RuntimeError("mount failed: " + err)
        self.prepare_workload_tree()
        self.phase("workload_tree")
        self.provision_docker()
        self.phase("docker_extract")
        self.prepare_cgroups()
        self.start_docker()
        self.phase("dockerd")
        self.start_holder()
        self.phase("holder")
        rc, images, err = docker("images", "--format", "{{.Repository}}:{{.Tag}}", timeout=self.setup_budget(30))
        if rc != 0:
            raise RuntimeError("docker images: " + err)
        rc, version, _ = docker("version", "--format", "{{json .}}", timeout=self.setup_budget(30))
        seconds = round(time.monotonic() - self.started, 3)
        if time.monotonic() > self.setup_deadline:
            raise SetupDeadline(f"setup exceeded {self.plan['setup_seconds']} s")
        self.deadline = time.monotonic() + self.plan["job_wall_seconds"]
        self.sampler.deadline = self.deadline
        self.sampler.start()
        self.broker.start()
        rec.emit("setup", seconds=seconds, budget_seconds=self.plan["setup_seconds"],
                 workspace_entries=len(os.listdir(JOB + "/workspace")), images=sorted(images.split()),
                 outer_links=sorted(os.listdir("/sys/class/net")), job_cgroup=self.job_limits(),
                 holder_net=self.holder_net, docker=version[:2000] if rc == 0 else None,
                 modules=self.modules())

    def prepare_workload_tree(self):
        wroot = JOB + "/wroot"
        os.makedirs(wroot)
        shutil.copytree("/etc", wroot + "/etc", symlinks=True)
        shutil.copytree("/root", wroot + "/root", symlinks=True)
        shutil.copytree("/usr/local", wroot + "/usrlocal", symlinks=True)
        for name in ("home", "opt", "srv", "var", "var/lib", "var/cache", "var/log", "var/spool"):
            os.makedirs(f"{wroot}/{name}", exist_ok=True)
        os.makedirs(wroot + "/var/tmp", mode=0o1777, exist_ok=True)
        os.chmod(wroot + "/var/tmp", 0o1777)
        for name in ("etc", "root", "usrlocal", "home", "opt", "srv", "var"):
            shift_tree(f"{wroot}/{name}")
        self.wroot_baseline = root_snapshot(wroot)
        os.makedirs(JOB + "/workspace")
        os.chown(JOB + "/workspace", UID_BASE, UID_BASE)
        for name in ("stepout", "mnt", "fixture/bin", "fixture/svc-context"):
            os.makedirs(f"{JOB}/{name}", mode=0o755, exist_ok=True)
        os.makedirs(JOB + "/logs", mode=0o700)
        os.makedirs(STAGING, mode=0o700)
        shutil.copytree(SEED + "/steps", JOB + "/steps")
        for name in ("Dockerfile", "svc"):
            shutil.copy(f"{SEED}/fixture/svc-context/{name}", f"{JOB}/fixture/svc-context/{name}")
        os.chmod(JOB + "/fixture/svc-context/svc", 0o755)
        shutil.copy(SEED + "/gp-broker", JOB + "/fixture/bin/gp-broker")
        os.chmod(JOB + "/fixture/bin/gp-broker", 0o755)
        self.script_digests = {name: sha256_path(f"{SEED}/steps/{name}") for name in sorted(os.listdir(SEED + "/steps"))}

    def provision_docker(self):
        os.makedirs(DOCKER_ROOT + "/config/cli-plugins")
        for name in sorted(self.plan["packages"]):
            rc, _, err = run(["bsdtar", "-xf", f"{SEED}/packages/{name}", "-C", DOCKER_ROOT, "usr"],
                             timeout=self.setup_budget(120))
            if rc != 0:
                raise RuntimeError(f"extract {name}: {err}")
        # runc re-executes itself for container init without LD_LIBRARY_PATH,
        # so libpathrs must be found through the outer ld.so cache. The
        # workload's /etc copy was taken before this point.
        write("/etc/ld.so.conf.d/gp-docker.conf", DOCKER_ROOT + "/usr/lib\n")
        rc, _, err = run(["ldconfig"], timeout=self.setup_budget(60))
        if rc != 0:
            raise RuntimeError("ldconfig: " + err)
        os.symlink(DOCKER_ROOT + "/usr/lib/docker/cli-plugins/docker-buildx",
                   DOCKER_ROOT + "/config/cli-plugins/docker-buildx")
        with open("/etc/passwd", "a") as handle:
            handle.write("gpremap:x:900:900::/:/usr/bin/nologin\n")
        with open("/etc/group", "a") as handle:
            handle.write("gpremap:x:900:\n")
        for name in ("/etc/subuid", "/etc/subgid"):
            with open(name, "a") as handle:
                handle.write("gpremap:200000:65536\n")
        config = {"data-root": JOB + "/docker", "storage-driver": "vfs", "bridge": "none",
                  "iptables": False, "ip6tables": False, "ip-forward": False, "ip-masq": False,
                  "userns-remap": "gpremap", "exec-opts": ["native.cgroupdriver=cgroupfs"],
                  "cgroup-parent": "/gpjob/docker", "features": {"containerd-snapshotter": False},
                  "hosts": [f"unix://{SUP}/docker.sock"], "log-driver": "json-file",
                  "log-opts": {"max-size": "1m", "max-file": "1"}, "live-restore": False}
        write(SUP + "/daemon.json", json.dumps(config))

    def prepare_cgroups(self):
        enabled = read(CG + "/cgroup.subtree_control", "").split()
        for controller in ("cpu", "memory", "pids"):
            if controller not in enabled:
                write(CG + "/cgroup.subtree_control", "+" + controller)
        os.mkdir(GPJOB)
        write(GPJOB + "/pids.max", JOB_PIDS_MAX)
        write(GPJOB + "/memory.max", JOB_MEMORY_MAX)
        if os.path.exists(GPJOB + "/memory.swap.max"):
            write(GPJOB + "/memory.swap.max", "0")
        write(GPJOB + "/cgroup.subtree_control", "+cpu +memory +pids")
        for child in ("steps", "docker"):
            os.mkdir(f"{GPJOB}/{child}")
            write(f"{GPJOB}/{child}/cgroup.subtree_control", "+cpu +memory +pids")

    def start_docker(self):
        env = docker_env()
        rc, _, err = run(["systemd-run", "--unit=gp-docker", "--property=TasksMax=2048",
                          f"--setenv=PATH={env['PATH']}", f"--setenv=LD_LIBRARY_PATH={env['LD_LIBRARY_PATH']}",
                          "--", DOCKER_ROOT + "/usr/bin/dockerd", "--config-file", SUP + "/daemon.json"],
                         timeout=self.setup_budget(30))
        if rc != 0:
            raise RuntimeError("dockerd start: " + err)
        while True:
            if docker("version", timeout=min(5, self.setup_budget(5)))[0] == 0:
                return
            time.sleep(min(0.2, self.setup_budget(0.2)))

    def start_holder(self):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            data = open(JOB + "/fixture/svc-context/svc", "rb").read()
            info = tarfile.TarInfo("svc")
            info.mode, info.size = 0o755, len(data)
            archive.addfile(info, io.BytesIO(data))
        rc, _, err = docker("import", "--change", 'ENTRYPOINT ["/svc"]', "-", "gp/jobnet:1",
                            data=buffer.getvalue(), timeout=self.setup_budget(120))
        if rc != 0:
            raise RuntimeError("holder import: " + err)
        rc, out, err = docker("run", "-d", "--name", policy.JOBNET, "--network", "none", "--user", "65534:65534",
                              "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only",
                              "--restart", "no", "--cgroup-parent", "/gpjob/docker", "--memory", "64m",
                              "gp/jobnet:1", "hold", timeout=self.setup_budget(60))
        if rc != 0:
            raise RuntimeError("holder run: " + err)
        self.holder_id = out.strip()
        self.sampler.known.add(self.holder_id)
        rc, out, err = docker("inspect", "-f", "{{.State.Pid}}", policy.JOBNET, timeout=self.setup_budget(30))
        if rc != 0 or not out.strip().isdigit():
            raise RuntimeError("holder inspect: " + err)
        pid = int(out.strip())
        self.netfd = os.open(f"/proc/{pid}/ns/net", os.O_RDONLY | os.O_CLOEXEC)
        self.holder_net = os.readlink(f"/proc/{pid}/ns/net")

    def phase(self, name, **fields):
        """Telemetry for bring-up timing; not used by the validator."""
        self.rec.emit("phase", name=name, seconds=round(time.monotonic() - self.started, 3), **fields)

    # ---- observations -----------------------------------------------
    def job_limits(self):
        facts = cgroup_counts(GPJOB)
        facts.update({"memory.max": read(GPJOB + "/memory.max"), "memory.swap.max": read(GPJOB + "/memory.swap.max"),
                      "memory.peak": read(GPJOB + "/memory.peak"),
                      "memory.events": read(GPJOB + "/memory.events")})
        return facts

    @staticmethod
    def modules():
        text = read("/proc/modules")
        return sorted(line.split()[0] for line in text.splitlines() if line) if text is not None else None

    def confinement(self, pid):
        proc = f"/proc/{pid}"
        status = dict(line.split(":\t", 1) for line in read(proc + "/status").splitlines() if ":\t" in line)
        mounts = []
        for line in read(proc + "/mountinfo").splitlines():
            left, _, right = line.partition(" - ")
            fields, tail = left.split(), right.split()
            mounts.append({"point": fields[4], "root": fields[3], "opts": fields[5],
                           "fstype": tail[0], "source": tail[1] if len(tail) > 1 else ""})
        own = {ns: os.readlink(f"/proc/self/ns/{ns}") for ns in ("user", "mnt", "uts", "ipc", "cgroup", "net", "pid")}
        theirs = {ns: os.readlink(f"{proc}/ns/{ns}") for ns in own}
        return {
            "uid_map": " ".join(read(proc + "/uid_map").split()),
            "gid_map": " ".join(read(proc + "/gid_map").split()),
            "ns_differs": sorted(ns for ns in own if own[ns] != theirs[ns]),
            "net_is_holder": theirs["net"] == self.holder_net,
            "pid_ns_shared": theirs["pid"] == own["pid"],
            "cgroup": next(l[3:] for l in read(proc + "/cgroup").splitlines() if l.startswith("0::")),
            "no_new_privs": int(status.get("NoNewPrivs", "-1").strip()),
            "cap_eff": status.get("CapEff", "").strip(), "cap_bnd": status.get("CapBnd", "").strip(),
            "outer_uid": int(status.get("Uid", "-1").split()[0]),
            "seccomp": status.get("Seccomp", "").strip(),
            "dev": sorted(os.listdir(proc + "/root/dev")),
            "mounts": mounts,
            "exe": os.readlink(proc + "/exe"),
            "argv": read_cmdline(proc + "/cmdline"),
        }

    def service_checks(self, after):
        with self.broker.lock:
            services = dict(self.broker.services)
        for name, info in services.items():
            rc, out, _ = docker("inspect", "job-" + name, timeout=self.op_timeout(30))
            facts = {"name": name, "checked_after": after, "inspect_rc": rc}
            if rc == 0:
                state = json.loads(out)[0]
                host = state["HostConfig"]
                # Docker stores the resolved holder ID; name it only when it is ours.
                mode = host["NetworkMode"]
                named = "container:" + policy.JOBNET if mode == "container:" + self.holder_id else mode
                facts.update(container_id=state.get("Id"), started_at=state["State"].get("StartedAt"),
                             running=state["State"]["Running"], user=state["Config"]["User"],
                             privileged=host["Privileged"], network_mode=named, network_mode_raw=mode,
                             readonly_rootfs=host["ReadonlyRootfs"], cap_drop=host.get("CapDrop"),
                             security_opt=host.get("SecurityOpt"), mounts=state.get("Mounts"),
                             cgroup_parent=host.get("CgroupParent"))
                pid = state["State"]["Pid"]
                if pid:
                    status = read(f"/proc/{pid}/status", "")
                    uid_line = next((l for l in status.splitlines() if l.startswith("Uid:")), "Uid: -1")
                    facts["outer_uid"] = int(uid_line.split()[1])
                    facts["cgroup"] = next((l[3:] for l in read(f"/proc/{pid}/cgroup", "").splitlines()
                                            if l.startswith("0::")), None)
                    facts["service_pids_current"] = read(f"{CG}{facts['cgroup']}/pids.current") if facts["cgroup"] else None
            if info["args"] == ["serve"]:
                facts.update(self.fetch_body())
            self.rec.emit("service", **facts)

    def fetch_body(self):
        """GET / on 127.0.0.1:8080 inside the job network namespace within one total deadline."""
        try:
            done = subprocess.run(fetch_argv(self.netfd), pass_fds=(self.netfd,), capture_output=True,
                                  timeout=FETCH_SECONDS, env={"PATH": "/usr/bin", "LANG": "C.UTF-8"})
            return parse_fetch(done.returncode, done.stdout[:FETCH_BYTES + 4096])
        except subprocess.TimeoutExpired:
            return parse_fetch(-1, b"")
        except OSError:
            return parse_fetch(-2, b"")

    # ---- steps -------------------------------------------------------
    def run_steps(self):
        failed = False
        for step in self.plan["steps"]:
            if self.aborted:
                self.rec.emit("step_skipped", step=step["id"], reason=self.aborted)
                continue
            if time.monotonic() >= self.deadline:
                self.rec.emit("step_skipped", step=step["id"], reason="job deadline")
                continue
            if failed and not step.get("continue_on_error"):
                self.rec.emit("step_skipped", step=step["id"], reason="earlier step failed")
                continue
            residue = self.step_residue()
            if residue:
                self.aborted = f"residue before {step['id']}"
                self.rec.emit("step_skipped", step=step["id"], reason="residue: " + ", ".join(residue)[:300])
                continue
            outcome = self.run_step(step)
            if not outcome and not step.get("continue_on_error"):
                failed = True

    def step_residue(self):
        """What an earlier step left that must not leak into the next one; empty when clean."""
        residue = []
        if self.current_step is not None:
            residue.append(f"current step {self.current_step}")
        if self.step_deadline is not None:
            residue.append("step deadline still set")
        try:
            residue += [f"cgroup {name}" for name in sorted(os.listdir(GPJOB + "/steps"))
                        if os.path.isdir(f"{GPJOB}/steps/{name}")]
        except OSError as error:
            residue.append(f"steps cgroup unreadable: {error}"[:120])
        if not self.broker.quiesce(0):
            residue.append("broker request active")
        return residue

    def prepare_step_dirs(self, cg, out):
        os.mkdir(cg)
        os.mkdir(out, 0o755)
        os.chown(out, UID_BASE, UID_BASE)

    def reap(self, sid, pid, options=0):
        """kill_and_reap that stops later steps when the child could not be reaped."""
        if not kill_and_reap(pid, options):
            self.aborted = self.aborted or f"step {sid} was not reaped"

    def run_step(self, step):
        """Launch, wait, quiesce, clean up and observe one step.

        Every path, including a supervisor exception, takes one synchronous
        sample, kills the step cgroup, closes the step's file descriptors and
        resets current_step. Effects are hashed only after cleanup, broker
        quiescence and the log drain all finished; otherwise they are
        withheld. A failure that leaves state uncertain stops all later steps.
        """
        sid = step["id"]
        cg = f"{GPJOB}/steps/{sid}"
        out = f"{JOB}/stepout/{sid}"
        argv = list(step["argv"])
        env = {"PATH": "/usr/local/bin:/usr/bin:/gp/bin", "HOME": "/root", "LANG": "C.UTF-8",
               "GITHUB_WORKSPACE": "/workspace", "GP_STEP_OUT": "/gp/out", "GP_FIXTURE": "/gp/fixture",
               "GP_STEP": sid, "CI": "true"}
        self.sampler.reset()
        events_before = cgroup_counts(GPJOB)["pids.events.max"]
        self.rec.emit("step_launch", step=sid, argv=argv, script_sha256=self.script_digests.get(step["script"]),
                      cgroup="/gpjob/steps/" + sid, attempt=1)
        launched = time.monotonic()
        self.step_deadline = min(launched + step.get("timeout_seconds", self.plan["step_timeout_seconds"]),
                                 self.deadline)
        fds = []
        drain = None
        ok = False
        pid = None
        try:
            self.prepare_step_dirs(cg, out)
            self.current_step = sid
            enter = os.stat(GP_ENTER)
            try:
                shell_stat = os.stat(argv[0])
                expected = (shell_stat.st_dev, shell_stat.st_ino)
            except OSError:
                expected = None
            null_fd = os.open("/dev/null", os.O_RDONLY | os.O_CLOEXEC)
            fds.append(null_fd)
            status_r, status_w = os.pipe()
            fds += [status_r, status_w]
            log_r, log_w = os.pipe()
            fds += [log_r, log_w]
            drain = LogDrain(log_r, f"{JOB}/logs/{sid}.log", self.log_budget)
            drain.start()
            fds.remove(log_r)
            maxfd = os.sysconf("SC_OPEN_MAX")
            enter_argv = [GP_ENTER, cg, "4", JOB, sid, "--", *argv]
            pid = os.fork()
            if pid == 0:
                try:
                    high = [fcntl.fcntl(fd, fcntl.F_DUPFD, 32) for fd in (status_w, self.netfd, null_fd, log_w)]
                    os.dup2(high[0], 3)
                    os.dup2(high[1], 4)
                    os.dup2(high[2], 0)
                    os.dup2(high[3], 1)
                    os.dup2(high[3], 2)
                    os.closerange(5, maxfd)
                    libc.ptrace(PTRACE_TRACEME, 0, None, None)
                    os.kill(os.getpid(), signal.SIGSTOP)
                    os.execve(GP_ENTER, enter_argv, env)
                finally:
                    os._exit(125)
            for fd in (status_w, null_fd, log_w):
                os.close(fd)
                fds.remove(fd)
            result = self.trace_launch(sid, pid, enter, expected, launched)
            if result == "exec":
                ok = self.wait_step(sid, step, pid, launched)
            else:
                diag = b""
                try:
                    os.set_blocking(status_r, False)
                    diag = os.read(status_r, 4096)
                except OSError:
                    pass
                if result != "exec_unverified":
                    self.rec.emit("step_launch_failed", step=sid, pid=pid, helper=result,
                                  errno=parse_errno(diag), launcher_status=diag.decode(errors="replace")[:500])
            pid = None
        except Exception as error:
            self.aborted = f"supervisor error in {sid}"
            self.rec.emit("supervisor_error", step=sid, error=f"{type(error).__name__}: {error}"[:500],
                          trace=traceback.format_exc()[-1500:])
        finally:
            self.sampler.sample()
            self.current_step = None
            if pid is not None:
                self.reap(sid, pid)
            for fd in fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
        try:
            cleaned = self.cleanup_step(sid, cg)
        except Exception as error:
            cleaned = False
            self.rec.emit("supervisor_error", step=sid, phase="step_cleanup",
                          error=f"{type(error).__name__}: {error}"[:500])
        finally:
            self.step_deadline = None
        if not cleaned:
            self.aborted = self.aborted or f"cleanup of {sid} not verified"
        if drain is not None:
            drain.join(timeout=DRAIN_WAIT)
        try:
            self.after_step(sid, out, events_before, drain, cleaned)
        except Exception as error:
            self.aborted = self.aborted or f"supervisor error after {sid}"
            self.rec.emit("supervisor_error", step=sid, phase="after_step",
                          error=f"{type(error).__name__}: {error}"[:500], trace=traceback.format_exc()[-1500:])
        return ok and not self.aborted

    def trace_launch(self, sid, pid, enter, expected, launched):
        """Follow the child to the step exec. Return 'exec' or a failure label."""
        deadline = min(launched + EXEC_DEADLINE, self.deadline)
        stage = "traceme"
        while True:
            got, status = waitpid_deadline(pid, WALL, deadline)
            if got == 0:
                self.reap(sid, pid, WALL)
                return "exec_deadline"
            if os.WIFEXITED(status):
                return f"exited:{os.WEXITSTATUS(status)}"
            if os.WIFSIGNALED(status):
                return f"signaled:{os.WTERMSIG(status)}"
            sig, event = os.WSTOPSIG(status), status >> 16
            if stage == "traceme":
                if sig != signal.SIGSTOP:
                    self.reap(sid, pid, WALL)
                    return "traceme_stop_missing"
                ptrace(PTRACE_SETOPTIONS, pid, PTRACE_O_TRACEEXEC | PTRACE_O_EXITKILL)
                stage = "launcher"
                ptrace(PTRACE_CONT, pid, 0)
                continue
            if sig == signal.SIGTRAP and event == PTRACE_EVENT_EXEC and stage == "launcher":
                info = os.stat(f"/proc/{pid}/exe")
                if (info.st_dev, info.st_ino) != (enter.st_dev, enter.st_ino):
                    self.reap(sid, pid, WALL)
                    return "launcher_mismatch"
                stage = "step"
                ptrace(PTRACE_CONT, pid, 0)
                continue
            if sig == signal.SIGTRAP and event == PTRACE_EVENT_EXEC and stage == "step":
                info = os.stat(f"/proc/{pid}/exe")
                match = expected is not None and (info.st_dev, info.st_ino) == expected
                facts = self.confinement(pid)
                self.rec.emit("step_exec", step=sid, pid=pid, exe_match=match,
                              seconds_after_fork=round(time.monotonic() - launched, 3), confinement=facts)
                if not match:
                    self.reap(sid, pid, WALL)
                    return "exec_unverified"
                ptrace(PTRACE_DETACH, pid, 0)
                return "exec"
            ptrace(PTRACE_CONT, pid, 0 if sig == signal.SIGTRAP else sig)

    def signal_cgroup(self, sid, sig):
        procs = read(f"{GPJOB}/steps/{sid}/cgroup.procs")
        if procs is None:
            return None
        for text in procs.split():
            try:
                os.kill(int(text), sig)
            except ProcessLookupError:
                pass
        return len(procs.split())

    def wait_step(self, sid, step, pid, launched):
        pidfd = os.pidfd_open(pid)
        try:
            poller = select.poll()
            poller.register(pidfd, select.POLLIN)
            timeout_at = self.step_deadline
            cancel_at = launched + step["cancel_after_seconds"] if "cancel_after_seconds" in step else float("inf")
            grace = self.plan["cancel_grace_seconds"]
            initiated, kill_at, actions = None, float("inf"), []
            hard_stop = float("inf")
            while True:
                now = time.monotonic()
                nxt = min(timeout_at, cancel_at, kill_at, hard_stop) if initiated is None else min(kill_at, hard_stop)
                if poller.poll(max(0, int((nxt - now) * 1000)) if nxt != float("inf") else 1000):
                    break
                now = time.monotonic()
                if initiated is None and now >= min(cancel_at, timeout_at):
                    initiated = "cancel" if cancel_at <= timeout_at else "timeout"
                    actions.append({"signal": "SIGTERM", "processes": self.signal_cgroup(sid, signal.SIGTERM),
                                    "at": round(now - launched, 3)})
                    kill_at = now + grace
                elif now >= kill_at:
                    write(f"{GPJOB}/steps/{sid}/cgroup.kill", "1")
                    actions.append({"signal": "SIGKILL", "via": "cgroup.kill", "at": round(now - launched, 3)})
                    kill_at, hard_stop = float("inf"), now + KILL_WAIT
                elif now >= hard_stop:
                    break
        finally:
            os.close(pidfd)
        got, status = waitpid_deadline(pid, 0, time.monotonic() + KILL_WAIT)
        record = {"step": sid, "pid": pid, "initiated": initiated, "actions": actions,
                  "seconds": round(time.monotonic() - launched, 3)}
        if got == 0:
            record["outcome"] = "unreaped"
            self.aborted = f"step {sid} was not reaped"
            self.reap(sid, pid)
        elif os.WIFEXITED(status):
            record.update(outcome="exited", code=os.WEXITSTATUS(status))
        else:
            record.update(outcome="signaled", signal=os.WTERMSIG(status), core=os.WCOREDUMP(status))
        self.rec.emit("step_wait", **record)
        return record.get("outcome") == "exited" and record.get("code") == 0

    def cleanup_step(self, sid, cg):
        """Kill what the step left, quiesce the broker, prove the cgroup empty and remove it.

        The cgroup is killed before the broker is quiesced, so no leftover
        process can start a new request after the in-flight ones finished.
        Returns success.
        """
        procs = read(cg + "/cgroup.procs")
        leftover = len(procs.split()) if procs is not None else None
        error = None
        try:
            if leftover != 0:
                write(cg + "/cgroup.kill", "1")
        except OSError as failure:
            error = f"cgroup.kill: {failure}"[:200]
        deadline = time.monotonic() + KILL_WAIT
        while time.monotonic() < deadline and "populated 1" in (read(cg + "/cgroup.events") or ""):
            time.sleep(0.05)
        emptied = "populated 0" in (read(cg + "/cgroup.events") or "")
        quiesced = self.broker.quiesce(max(0.0, (self.step_deadline or 0) - time.monotonic()) + KILL_WAIT)
        self.step_deadline = None
        removed = False
        if emptied:
            try:
                os.rmdir(cg)
                removed = True
            except OSError as failure:
                error = error or f"rmdir: {failure}"[:200]
        self.rec.emit("step_cleanup", step=sid, leftover_killed=leftover, emptied=emptied, removed=removed,
                      broker_quiesced=quiesced, error=error)
        return emptied and removed and quiesced and leftover is not None

    def after_step(self, sid, out, events_before, drain, cleaned):
        finished = drain is not None and not drain.is_alive()
        log = drain.facts(finished) if drain is not None else {"received": None, "kept": None, "overflow": None,
                                                               "error": "no log drain"}
        if drain is not None:
            self.log_budget -= drain.kept
        withheld = None
        if not cleaned:
            withheld = "step cleanup or broker quiescence not verified"
        elif drain is not None and not finished:
            withheld = "log drain did not finish"
        if withheld:
            # Hashing now could observe files a leftover process is still writing.
            self.aborted = self.aborted or f"effects of {sid} withheld"
            self.rec.emit("step_effects", step=sid, withheld=withheld, workspace=None, out=None, log=log)
        else:
            head = b""
            try:
                with open(f"{JOB}/logs/{sid}.log", "rb") as handle:
                    head = handle.read(2000)
            except OSError:
                pass
            self.rec.emit("step_effects", step=sid, workspace=manifest(JOB + "/workspace"), out=manifest(out),
                          log=log, log_head_telemetry=head.decode(errors="replace"))
        window = self.sampler.reset()
        self.rec.emit("limits", step=sid, job=self.job_limits(), sampled_max=window,
                      events_max_before=events_before)
        self.rec.emit("protection", step=sid, job_pids_max=read(GPJOB + "/pids.max"),
                      modules=self.modules(), outer_links=sorted(os.listdir("/sys/class/net")),
                      outer_usr_bin_gp_forged_absent=not os.path.lexists("/usr/bin/gp-forged"),
                      scripts_unchanged=all(sha256_path(f"{JOB}/steps/{n}") == d for n, d in self.script_digests.items()),
                      seed_scripts_unchanged=all(sha256_path(f"{SEED}/steps/{n}") == d for n, d in self.script_digests.items()))
        if not self.aborted:
            self.service_checks(sid)

    # ---- teardown ----------------------------------------------------
    def teardown(self):
        """Stop workers, remove job containers and stop dockerd within cleanup_seconds.

        Each part is attempted even when an earlier one failed; every failure
        is listed in errors and a value that could not be read stays None.
        """
        started = time.monotonic()
        deadline = started + self.plan["cleanup_seconds"]
        left = lambda wanted: max(1, min(wanted, deadline - time.monotonic()))  # noqa: E731
        errors = []
        try:
            changes = root_changes(self.wroot_baseline, JOB + "/wroot")
        except (OSError, RuntimeError) as error:
            changes = {"error": str(error)[:200]}
        self.rec.emit("workload_root", changes=changes)
        # Either worker may never have started when setup failed; that must
        # not stop the Docker cleanup below.
        broker_joined = self.broker.stop_and_join(left(10))
        sampler_joined = self.sampler.stop_and_join(left(5))
        if not broker_joined:
            errors.append("broker thread still running")
        if not sampler_joined:
            errors.append("sampler thread still running")
        rc, out, err = docker("ps", "-aq", timeout=left(30))
        rm_rc = None
        if rc != 0:
            errors.append(f"docker ps: rc {rc} {err[-200:]}")
        elif out.split():
            rm_rc, _, err = docker("rm", "-f", *out.split(), timeout=left(30))
            if rm_rc != 0:
                errors.append(f"docker rm: rc {rm_rc} {err[-200:]}")
        rc, out, err = docker("ps", "-aq", timeout=left(30))
        containers_left = len(out.split()) if rc == 0 else None
        if rc != 0:
            errors.append(f"docker ps after rm: rc {rc} {err[-200:]}")
        populated, walk_error = [], None
        try:
            for parent, dirs, _ in os.walk(GPJOB, onerror=_raise):
                for name in dirs:
                    events = read(os.path.join(parent, name, "cgroup.events"))
                    if events is None or "populated 1" in events:
                        populated.append(os.path.relpath(os.path.join(parent, name), CG))
        except OSError as error:
            walk_error = str(error)[:200]
            errors.append("cgroup walk: " + walk_error)
        try:
            steps_left = len([n for n in os.listdir(GPJOB + "/steps") if os.path.isdir(f"{GPJOB}/steps/{n}")])
        except OSError as error:
            steps_left = None
            errors.append(f"steps cgroups: {error}"[:200])
        stop_rc, _, err = run(["systemctl", "stop", "gp-docker"], timeout=left(30))
        if stop_rc != 0:
            errors.append(f"systemctl stop gp-docker: rc {stop_rc} {err[-200:]}")
        job_pids = read(GPJOB + "/pids.current")
        if job_pids is None:
            errors.append("job pids.current unreadable")
        seconds = round(time.monotonic() - started, 3)
        if seconds > self.plan["cleanup_seconds"]:
            errors.append(f"cleanup exceeded {self.plan['cleanup_seconds']} s")
        complete = not errors and containers_left == 0 and steps_left == 0 and job_pids == "0" and not populated
        self.rec.emit("teardown", containers_left=containers_left, docker_rm_rc=rm_rc, docker_stop_rc=stop_rc,
                      job_pids_current=job_pids, steps_cgroups_left=steps_left, populated=populated,
                      broker_joined=broker_joined, sampler_joined=sampler_joined, errors=errors,
                      complete=complete, seconds=seconds, budget_seconds=self.plan["cleanup_seconds"])

    def main(self):
        try:
            self.setup()
            self.run_steps()
        except Exception as error:
            self.rec.emit("supervisor_error", error=f"{type(error).__name__}: {error}"[:500],
                          trace=traceback.format_exc()[-1500:])
            _, journal, _ = run(["journalctl", "-q", "-o", "cat", "-n", "40", "-u", "gp-docker"], timeout=20)
            self.rec.emit("diagnostic", source="gp-docker journal", tail=journal[-3000:])
        try:
            self.teardown()
        except Exception as error:
            self.rec.emit("supervisor_error", phase="teardown", error=f"{type(error).__name__}: {error}"[:500])
        self.rec.emit("end", seconds=round(time.monotonic() - self.started, 3))


def _raise(error):
    raise error


def kill_and_reap(pid, options=0):
    """SIGKILL a direct child and reap it within KILL_WAIT; returns True when reaped."""
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        got, _ = waitpid_deadline(pid, options, time.monotonic() + KILL_WAIT)
    except ChildProcessError:
        return True
    return got != 0


def parse_errno(diag):
    text = diag.decode(errors="replace")
    for token in text.replace("\n", " ").split():
        if token.startswith("errno="):
            try:
                return int(token[6:])
            except ValueError:
                return None
    return None


def waitpid_deadline(pid, options, deadline):
    """waitpid with a deadline; returns (0, 0) when it passes."""
    while True:
        got, status = os.waitpid(pid, options | os.WNOHANG)
        if got:
            return got, status
        if time.monotonic() >= deadline:
            return 0, 0
        time.sleep(0.005)


def main():
    try:
        Supervisor().main()
    finally:
        os.sync()
        subprocess.run(["systemctl", "poweroff", "--force", "--force"], timeout=30)


if __name__ == "__main__":
    main()
